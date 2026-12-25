"""The operator notices (#1349, moved out of the core): the alert for a run that ends failed or
uncertain (``notify``, claim-before-send, one per run) with its wording (``_notice_message``,
``_dispute_message``, ``_ruling_message``), the observer's ``failed`` notice
(``failure_notice``), and its ``ruling`` notice (``ruling_feed``, recovered by the drain, #2755).

``OperatorNotices`` is a mixin: ``Supervisor`` inherits it, so ``Supervisor(db).notify(...)`` and
a test's ``patch.object(Supervisor, ...)`` work as before, with one binding. It uses the
``_connect()`` ``Supervisor`` provides, and the package's names through the package
(``run_supervisor.X``), so a test patching ``run_supervisor.X`` still reaches this code.
"""
from __future__ import annotations

import sqlite3
import time

from .. import provider_refusal, ruled_round, run_supervisor, token_refused
from . import stall_notices, views


FEED_YOU = "you — the adjudicator never merges"
FEED_FIXER = "fixer — it answers the upheld shadow review; the adjudicator never merges"
FEED_RULED = "fixer — its ruled round does the ruling's list; the adjudicator never merges"
FEED_SPENT = "you — this PR's ruled round is spent; the adjudicator never merges"


def feed_clause(row) -> str:
    """The feed's ``ruling`` clause for the ruling's PR comment (#2755): a posted one's link, or
    how far it got; nothing when no adjudicator identity is configured."""
    if row['comment'] == 'posted':
        return (f" · comment https://github.com/{row['repo']}/pull/{row['pr']}"
                f"#issuecomment-{row['comment_id']}")
    return {'denied': ' · PR comment not posted',
            'pending': ' · PR comment not attempted (delivery interrupted)',
            'posting': ' · PR comment POST outcome unknown',
            'uncertain': ' · PR comment POST outcome unknown'}.get(row['comment'], '')


class OperatorNotices:
    """The operator-notice methods of :class:`~diaktoros.run_supervisor.Supervisor`."""

    def ruling_next_turn(self, run_id: str) -> str:
        """The observer feed's next-turn clause for a recorded ruling (#2495): the fixer exactly
        when the ruling notice says the fixer answers (``_fixer_answers``), otherwise you."""
        try:
            rows = self.rulings(run_id=run_id)
        except Exception:
            rows = []
        ruled = self._ruled_round(rows[0]) if rows else None     # #2793
        if ruled:
            return FEED_RULED if ruled == 'fixer' else FEED_SPENT
        return FEED_FIXER if rows and self._fixer_answers(rows[0]) else FEED_YOU

    def ruling_feed(self, loop: dict, run_id: str) -> bool:
        """The observer feed's ``ruling`` notice, sent after the PR comment so it can say how that
        went (#2755). It carries the fact (verdict, counts, the comment), never the model's reason
        text, and its key is the ruling's turn, so a second call never sends it twice.

        A failure before the observer recorded the notice leaves the ruling ``pending`` for the
        outbox drain to send again (``_recover_ruling_feeds``, #2902): nothing else would retry
        it. Any other unsent notice is settled: a deliberate no-send, or one the observer's own
        sweep retries. True when the ruling's notice is settled, False when it is left pending."""
        from .. import observer, ruling_terms, state as state_mod
        [row] = self.rulings(run_id=run_id)
        turn_key = row['turn_key']
        rounds = turn_key.split(':', 1)[1] if turn_key.startswith('breach:') else '?'
        cap = ruled_round.cap(loop, int(row['pr']), row['head'], db=self.db)    # #2793
        try:
            sent = observer.notify(loop, state_mod.state_for(loop), 'ruling', int(row['pr']),
                                   row['head'], identity=turn_key,
                                   outcome=(f"{row['verdict']}{ruling_terms.notice_clause(row)}"
                                            f" · {rounds}/{cap} verdicts" + feed_clause(row)),
                                   next_turn=self.ruling_next_turn(run_id),   # #2495
                                   strict=True)
        except observer.NotRecorded:
            return False
        self.ruling_status(run_id, observer='sent' if sent else 'unsent')
        return True

    def _recover_ruling_feeds(self) -> None:
        """The feed notice of a ruling whose run ended or was lost first (a crash mid-delivery),
        sent once by the outbox drain, saying how far the comment got (#2755).

        It runs first in :meth:`notify` and never raises, so a failing operator transport cannot
        starve it; a ruling stays pending, and is tried again on the next drain, until it is
        handed to the observer (which dedupes it by its turn) or its loop is gone.

        A drain takes the 20 least recently tried, and a try that leaves one pending moves it to
        the back (its ``updated``), so rulings that keep failing (a loop whose observer ledger is
        broken) never starve a later one (#2922 review F1)."""
        from .. import config
        try:
            with self._connect() as con:
                rows = con.execute(
                    "SELECT x.run_id,x.repo FROM rulings x LEFT JOIN runs r ON r.id=x.run_id "
                    "WHERE x.observer='pending' AND COALESCE(r.state,'') NOT IN "
                    "('claimed','launching','running') ORDER BY x.updated,x.run_id LIMIT 20"
                ).fetchall()
        except Exception:
            return
        for row in rows:
            settled = False
            try:
                loop = config.by_repo(row['repo'])
                if loop:
                    settled = self.ruling_feed(loop, row['run_id'])
                else:
                    self.ruling_status(row['run_id'], observer='skipped')
                    settled = True
            except Exception:  # noqa: S110
                pass     # a transient read: still pending, so the next drain tries again
            if not settled:
                try:
                    self.ruling_status(row['run_id'])     # changes nothing but its `updated`
                except Exception:  # noqa: S110  the same transient ledger: the next drain tries again
                    pass

    def _dispute_message(self, row) -> str:
        comment = row['comment']
        # Still 'posting' when the notice goes out (its run ended): the outcome is unknown.
        if comment == 'posting':
            comment = 'uncertain'
        body = row['body'].strip()
        if len(body) > 1500:
            body = body[:1500] + (" […truncated; the full answers are the fixer's PR comment]"
                                  if comment == 'posted' else " […truncated]")
        status = {'posted': f"posted on the PR (comment {row['comment_id']})",
                  'denied': f"not posted ({row['comment_error'] or 'authorization denied'})",
                  }.get(comment, 'POST outcome unknown — inspect the PR before any repost')
        return (f"🛑 Diaktoros fixer disputed the review: "
                f"https://github.com/{row['repo']}/pull/{row['pr']} head={row['head']} "
                f"run={row['run_id']}. Fixer's PR comment: {status}. The fixer found no defect "
                "and pushed nothing; the reviewer "
                f"was not re-requested. Decide: {views.dispute_choices(self._loop_id(row), row['pr'])}"
                "; or fix it by hand. Fixer's evidence (model output, not verified by the loop):\n"
                + body)

    def _ruling_message(self, row) -> str:
        body = row['body'].strip()
        if len(body) > 1500:
            body = body[:1500] + ' […truncated; read the full ruling with `python -m ' \
                'diaktoros.run_supervisor rulings DB`]'
        comment = {'pending': 'not attempted (delivery interrupted)',
                   'none': 'not posted (no adjudicator GitHub identity configured)',
                   'denied': f"not posted ({row['comment_error'] or 'authorization denied'})",
                   'posting': 'POST outcome unknown — inspect the PR before any repost',
                   'posted': (f"posted on the PR: https://github.com/{row['repo']}/pull/"
                              f"{row['pr']}#issuecomment-{row['comment_id']}"),     # #2755
                   'uncertain': 'POST outcome unknown — inspect the PR before any repost'
                   }.get(row['comment'], row['comment'])
        return (f"⚖️ Diaktoros adjudicator ruling {row['verdict']}: "
                f"https://github.com/{row['repo']}/pull/{row['pr']} head={row['head']} "
                f"run={row['run_id']} ({row['turn_key']}). PR comment: {comment}. "
                "The adjudicator never merges, pushes or reviews; "
                + self._next_words(row) +
                f"Reason as written by the adjudicator (model output, not verified by the loop):\n"
                f"{body}" + self._terms(row))

    @staticmethod
    def _terms(row) -> str:
        """A REJECT's kind and next-round list as stored (#2793 review F1): the outbox is the one
        delivery that never fails, so it carries the items the comment may not have."""
        from .. import ruling_terms
        try:
            kind = row['kind']
        except (KeyError, IndexError):
            return ''
        text = ruling_terms.comment_text(kind, ruling_terms.loaded(row))
        return f"\n\n{text}" if text else ''

    def _next_words(self, row) -> str:
        """Who acts on the ruling, as the notice says it: the fixer on an upheld shadow review or
        in a ruled round (#2793), otherwise you, saying so when the PR's ruled round is spent."""
        ruled = self._ruled_round(row)
        if ruled == 'fixer':
            return ("it ruled the work unfinished, so the fixer does the list below in one extra "
                    "round, once for this PR, and that head is reviewed. ")
        if self._fixer_answers(row):
            return ("it upheld the shadow review, so the fixer answers its findings and the fixed "
                    "head is reviewed fresh. ")
        return ("this PR's ruled round is spent, so " if ruled else "") + "the decision is yours. "

    def _ruled_round(self, row) -> str | None:
        """This ruling's ruled round (``ruled_round.standing``, #2793): ``fixer`` while it is the
        fixer's, ``spent`` when the PR's went to an earlier ruling; None for any other ruling, one
        no longer the newest, or when it cannot be read (the decision is then yours). The fixer's
        only while the PR is still open at the ruled head when the notice goes out (the outbox
        may send late) and its turn has not ended unanswered (#2959 review F4), as
        ``_fixer_answers`` reads an upheld review's fix."""
        try:
            from .. import config, gh
            loop = config.by_repo(row['repo'])
            found = ruled_round.standing(loop, int(row['pr']), row['head'], db=self.db) if loop else None
            if not found or found[1]['run'] != str(row['run_id']):
                return None
            if found[0] == 'spent':
                return 'spent'
            live = gh.pr(loop, int(row['pr']))
            if (not isinstance(live, dict) or live.get('state') != 'open'
                    or (live.get('head') or {}).get('sha') != row['head']):
                return None
            key = ruled_round.key_for(found[1]['run'])
            return None if ruled_round.turn_ended(loop, int(row['pr']), key, db=self.db) else 'fixer'
        except Exception:
            return None

    def _fixer_answers(self, row) -> bool:
        """Whether this ruling hands its findings to the fixer (#2258), by the rules ``ready`` and
        ``explain`` use (``gate.shadows.fixer_takes_upheld``, #1353; ``shadow.escalate`` either
        way, as the fix is queued either way, #2269): this REJECT the ruling that upholds the
        head's newest shadow review (``gate.shadows.upheld_shadow_ruling``: a newer review landing
        during the turn supersedes it), and a PR the fixer answers
        (``gate.shadows.fixer_answers_upheld``), still open at the ruled head when the notice goes
        out (the outbox may send late, and the fixer's claim supersedes a moved or closed PR:
        #2491 review F3), whose shadow-fix turn has not ended unanswered with no sweep re-arming
        it (``gate.shadows.shadow_fix_turn``, #2563). False when any of that cannot be read, that
        turn's ledger row included (``strict``: unreadable is not "no turn yet", #2599): the
        operator is then told the decision is theirs."""
        if row['verdict'] != 'REJECT' or 'shadow_run' not in row.keys() or not row['shadow_run']:
            return False
        try:
            from .. import config, gate, gh
            loop = config.by_repo(row['repo'])
            if not loop:
                return False
            live = gh.pr(loop, int(row['pr']))
            if (not isinstance(live, dict) or live.get('state') != 'open'
                    or (live.get('head') or {}).get('sha') != row['head']):
                return False
            ruled = gate.shadows.upheld_shadow_ruling(loop, int(row['pr']), row['head'], db=self.db)
            if (ruled is None or ruled != float(row['created'])
                    or not gate.shadows.fixer_answers_upheld(loop, int(row['pr']))):
                return False
            state, how, _key = gate.shadows.shadow_fix_turn(loop, int(row['pr']), row['head'],
                                                            db=self.db, strict=True)
            return not (state and not how)
        except Exception:
            return False

    @staticmethod
    def _loop_id(row) -> str:
        """The loop a run's repository belongs to, for the commands a notice names; ``LOOP``
        when the config cannot be read (a notice must go out even then)."""
        try:
            from .. import config
            return (config.by_repo(row['repo']) or {}).get('id') or 'LOOP'
        except Exception:
            return 'LOOP'

    @staticmethod
    def _notice_message(row, current, wrote: str | None) -> str:
        loop_id = OperatorNotices._loop_id(row)
        kind = "issues" if row['seat'] in ('triage', 'issue_fixer') else "pull"
        head = (f"⚠️ Diaktoros worker {current['state']}: "
                f"https://github.com/{row['repo']}/{kind}/{row['pr']} "
                f"seat={row['seat']} head={row['head']} run={row['id']}. "
                f"Reason: {current['error'] or 'worker outcome unavailable'}.")
        if current['detail']:
            head += f"\nTurn output (tail):\n{run_supervisor.tail(current['detail'], run_supervisor.DETAIL_SHOWN_BYTES)}\n"
        if str(current['error'] or '').startswith(run_supervisor.REVIEWED_PR_INELIGIBLE):
            return (head + " The review exists on GitHub and the PR changed under it; it is not "
                    "counted as a clean verdict and this run is final (never retried or "
                    "replayed). Inspect the PR and dismiss or keep the review as appropriate.")
        if wrote is None:
            # Nothing reached GitHub: the host's write-ahead records for this run are empty.
            return (head + f" No external write was made ({current['retries'] or 0} failed "
                    "attempts on record). Fix the cause if it is not transient, then re-arm it: "
                    f"`hermes dk retry --loop {loop_id} --pr {row['pr']} --seat {row['seat']}` "
                    f"(or `python -m diaktoros.run_supervisor retry DB {row['id']}`); a "
                    "redelivered webhook for this head also re-arms it.")
        if current['state'] == 'uncertain':
            head += OperatorNotices._holds_note(row, current['error'])
        return (head + f" Possible external write ({wrote}). "
                "Do not replay this turn or release its seat based on a lease alone. "
                "Inspect the worker PID and external GitHub writes; use "
                "`python -m diaktoros.run_supervisor status DB` and "
                "`python -m diaktoros.run_supervisor reconcile DB RUN_ID "
                "--reason REASON --acknowledge-no-live-worker` only after "
                "establishing no worker remains. Failed writes require "
                "manual inspection before any new turn."
                + (f" Issue fix: `hermes dk continue --loop {loop_id} --run {row['id']}` "
                   "inspects GitHub and finishes only the missing stage (never pushes); "
                   f"a maintainer may reply `continue {row['id']}`."
                   if row['seat'] == 'issue_fixer' else ""))

    @staticmethod
    def _holds_note(row, error: str | None = None) -> str:
        """What the uncertain run keeps (#1927): one of its seat's slots, with the seat's size
        when its loop's config can be read, or only its PR (``seat_holds.holds_note``)."""
        from .. import config, seat_holds
        try:
            loop = config.by_repo(row['repo']) or {}
        except Exception:
            loop = {}
        return seat_holds.holds_note(loop, row['seat'], error)

    def notify(self, deliver) -> int:
        """One bounded alert per failed/uncertain run, retried if delivery fails.

        The callback must return only after its transport acknowledges delivery.
        A crash between acknowledgement and the SQLite commit can duplicate a
        notice; the stable run ID lets the receiving operator deduplicate it.
        """
        self._recover_ruling_feeds()
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute("INSERT OR IGNORE INTO operator_notices(run_id,state,created) "
                        "SELECT id,'pending',? FROM runs WHERE state IN ('failed','uncertain') "
                        "AND " + run_supervisor.NOT_SHADOW,
                        (time.time(),))
            con.execute('COMMIT')
            rows = con.execute("SELECT r.id,r.repo,r.pr,r.head,r.seat,r.state,r.error "
                               "FROM operator_notices n JOIN runs r ON r.id=n.run_id "
                               "WHERE n.state='pending' ORDER BY n.created,n.run_id LIMIT 20").fetchall()
        count = 0
        for row in rows:
            message = None
            with self._connect() as con:
                con.execute('BEGIN IMMEDIATE')
                pending = con.execute("SELECT 1 FROM operator_notices WHERE run_id=? "
                                      "AND state='pending'", (row['id'],)).fetchone()
                if pending:
                    current = con.execute("SELECT state,error,detail,retries FROM runs WHERE id=?",
                                          (row['id'],)).fetchone()
                    if current is None or current['state'] not in ('failed', 'uncertain'):
                        con.execute("UPDATE operator_notices SET state='resolved' WHERE run_id=?",
                                    (row['id'],))
                        con.execute('COMMIT')
                        continue
                    message = self._notice_message(row, current, run_supervisor.write_evidence(con, row['id']))
                    # Claim durably before calling a potentially slow transport.
                    # A crash while sending is ambiguous: leave it for an operator,
                    # rather than replaying a possibly acknowledged notification.
                    con.execute("UPDATE operator_notices SET state='sending' "
                                "WHERE run_id=? AND state='pending'", (row['id'],))
                con.execute('COMMIT')
            if not pending:
                continue
            try:
                deliver(message)
            except Exception:
                with self._connect() as con:
                    con.execute("UPDATE operator_notices SET state='pending' "
                                "WHERE run_id=? AND state='sending'", (row['id'],))
                raise
            with self._connect() as con:
                con.execute("UPDATE operator_notices SET state='delivered', delivered=? "
                            "WHERE run_id=? AND state='sending'", (time.time(), row['id']))
            count += 1
        # Facts about the ledger itself (it vanished and was recreated): once each.
        with self._connect() as con:
            events = con.execute("SELECT id FROM ledger_events WHERE state='pending' "
                                 "ORDER BY id LIMIT 20").fetchall()
        for event in events:
            with self._connect() as con:
                con.execute('BEGIN IMMEDIATE')
                row = con.execute("SELECT * FROM ledger_events WHERE id=? AND state='pending'",
                                  (event['id'],)).fetchone()
                if row is not None:
                    con.execute("UPDATE ledger_events SET state='sending' WHERE id=?", (row['id'],))
                con.execute('COMMIT')
            if row is None:
                continue
            try:
                deliver(row['message'])
            except Exception:
                with self._connect() as con:
                    con.execute("UPDATE ledger_events SET state='pending' WHERE id=? "
                                "AND state='sending'", (row['id'],))
                raise
            with self._connect() as con:
                con.execute("UPDATE ledger_events SET state='delivered',delivered=? WHERE id=? "
                            "AND state='sending'", (time.time(), row['id']))
            count += 1
        count += stall_notices.notify(self, deliver)      # still uncertain a day on (#1927)
        count += self._notify_rulings(deliver)
        count += self._notify_disputes(deliver)
        return count

    def _notify_disputes(self, deliver) -> int:
        """The disputes part of :meth:`notify`, moved out whole (#2755, size ratchet)."""
        count = 0
        # A fixer's dispute reaches the operator exactly once (#401): claim, send, never replay.
        with self._connect() as con:
            # Not while the comment POST is unanswered and its run is still live: the notice
            # must not lead the comment. A run that ended 'posting' is sent, as uncertain.
            disputes = con.execute(
                "SELECT d.run_id FROM disputes d LEFT JOIN runs r ON r.id=d.run_id "
                "WHERE d.notice='pending' AND NOT (d.comment='posting' AND r.state IN "
                f"({','.join('?' * len(run_supervisor.ACTIVE))})) ORDER BY d.created,d.run_id LIMIT 20",
                run_supervisor.ACTIVE).fetchall()
        for dispute in disputes:
            with self._connect() as con:
                con.execute('BEGIN IMMEDIATE')
                row = con.execute("SELECT * FROM disputes WHERE run_id=? AND notice='pending'",
                                  (dispute['run_id'],)).fetchone()
                if row is not None:
                    con.execute("UPDATE disputes SET notice='sending' WHERE run_id=?",
                                (row['run_id'],))
                con.execute('COMMIT')
            if row is None:
                continue
            try:
                deliver(self._dispute_message(row))
            except Exception:
                with self._connect() as con:
                    con.execute("UPDATE disputes SET notice='pending' WHERE run_id=? "
                                "AND notice='sending'", (row['run_id'],))
                raise
            with self._connect() as con:
                con.execute("UPDATE disputes SET notice='delivered',notice_delivered=? "
                            "WHERE run_id=? AND notice='sending'", (time.time(), row['run_id']))
            count += 1
        return count

    def _notify_rulings(self, deliver) -> int:
        """The rulings part of :meth:`notify` (moved out whole for #2755's hold)."""
        count = 0
        # Every ruling reaches the operator here, whatever the observer feed's configuration,
        # mute or event filter: the feed is best effort, this outbox is the guaranteed path.
        # Same claim-before-send rule as above: a crash mid-send is left 'sending', never replayed.
        with self._connect() as con:
            # Not while the PR comment is undecided and its run can still deliver it: the notice
            # must carry the comment's outcome, its link included (#2755). A run that ended, or
            # was lost ('uncertain'), releases it, which reads interrupted or POST unknown.
            rulings = con.execute(
                "SELECT x.run_id FROM rulings x LEFT JOIN runs r ON r.id=x.run_id "
                "WHERE x.notice='pending' AND NOT (x.comment IN ('pending','posting') AND "
                "COALESCE(r.state,'') IN ('claimed','launching','running')) "
                "ORDER BY x.created,x.run_id LIMIT 20").fetchall()
        for ruling in rulings:
            with self._connect() as con:
                con.execute('BEGIN IMMEDIATE')
                row = con.execute("SELECT * FROM rulings WHERE run_id=? AND notice='pending'",
                                  (ruling['run_id'],)).fetchone()
                if row is not None:
                    con.execute("UPDATE rulings SET notice='sending',updated=? WHERE run_id=?",
                                (time.time(), row['run_id']))
                con.execute('COMMIT')
            if row is None:
                continue
            try:
                deliver(self._ruling_message(row))
            except Exception:
                with self._connect() as con:
                    con.execute("UPDATE rulings SET notice='pending' WHERE run_id=? "
                                "AND notice='sending'", (row['run_id'],))
                raise
            with self._connect() as con:
                con.execute("UPDATE rulings SET notice='delivered',notice_delivered=?,updated=? "
                            "WHERE run_id=? AND notice='sending'",
                            (time.time(), time.time(), row['run_id']))
            count += 1
        return count

    def failure_notice(self, run_id: str, state: str | None) -> None:
        """The observer's ``failed`` notice (#231): a run's first failed attempt, and its end.

        The watchdog's operator outbox reports a run that ends failed or uncertain; this feed
        also says so the moment the first attempt fails, while the run still waits to retry,
        instead of after every retry is spent. One notice per run per kind (its first failure,
        its terminal state). A hold — the seat's daily cap reached, or its provider's usage
        window closed — is not a failure, but a silent one looked exactly like a turn still
        running (live, 2026-10-04): it gets its own ``held`` notice, once per hold, with when it
        resumes and how to run it sooner. A fix turn that ended without a write says what moves
        its change request on (#2789, ``fix_retry.failed_tail``). Facts only: the host-written
        error, never the turn's own output. Best effort.
        """
        if state not in ("waiting", "failed", "uncertain"):
            return
        try:
            with self._connect() as con:
                row = con.execute("SELECT repo,pr,head,seat,error,retries,retry_at FROM runs "
                                  "WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return
            event = "failed"
            if state == "waiting" and str(row["error"] or "").startswith(run_supervisor.CI_HOLD):
                if " — conflicts with " in str(row["error"]):
                    # A merge conflict waits on a person too: GitHub runs no CI until it is
                    # resolved and the loop cannot do it here. Once per run, not per poll.
                    event, kind = "held", "held:ci-conflict"
                    outcome = (f"{row['seat']} {row['error']} — the review starts once the "
                               "conflict is resolved and CI passes; the loop cannot resolve it here")
                elif "cancelled" not in str(row["error"]):
                    return               # the normal wait for CI (#241): status and explain show it
                else:
                    # Cancelled checks wait on a person (#363): say so once per run, not per poll.
                    event, kind = "held", "held:ci-cancelled"
                    outcome = (f"{row['seat']} {row['error']} — the review starts once they pass; "
                               "the loop cannot re-run CI itself")
            elif state == "waiting" and str(row["error"] or "").startswith("held:"):
                # A pacing hold (#219, #247): the run waits without spending a retry.
                event, kind = "held", token_refused.notice_kind(row)
                outcome = f"{row['seat']} {row['error']}"
                flag = run_supervisor.hold_remedy(row["seat"], str(row["error"] or ""))
                if flag:
                    outcome += (f" · to run it sooner, raise the cap (`{flag}`), then `retry "
                                f"--pr {row['pr']} --seat {row['seat']}`")
                elif run_supervisor.account_hold(str(row["error"] or "")):
                    # A closed account (#619): reopened by hand once it is usable again.
                    outcome += (f" · to run it sooner once the account is usable again, "
                                f"`retry --seat {row['seat']} --clear-hold`")
            elif state == "waiting":
                if (row["retries"] or 0) != 1:
                    return               # a later retry: the first one was already reported
                when = (time.strftime("%H:%M", time.localtime(row["retry_at"]))
                        if row["retry_at"] else "soon")
                outcome = (f"{row['seat']} attempt 1 failed: {row['error']} — retrying at "
                           f"{when}, up to {provider_refusal.attempts(row['error'])} attempts")
                kind = "first"
            else:
                outcome = f"{row['seat']} {state}: {row['error']}"
                kind = state
            from .. import config, fix_retry, observer, state as state_mod
            loop = config.by_repo(row["repo"])
            if loop is None:
                return
            tail = ""
            if state == "failed":
                try:
                    with self._connect() as con:
                        tail = fix_retry.failed_tail(con, run_id, loop)
                except sqlite3.Error:
                    pass                 # the failure is still said, without what comes next
            observer.notify(loop, state_mod.state_for(loop), event, row["pr"], row["head"],
                            identity=f"{run_id}:{kind}", outcome=outcome[:400] + tail,
                            issue=row["seat"] in ("triage", "issue_fixer"))
        except Exception:  # noqa: S110
            pass                         # a notice never changes the run
