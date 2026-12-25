"""The claim of a pending run (#758), split out of ``turns`` at its size ceiling (#2870): the claim
reads (``_claim_read_*``), the merge-only move (#2743), the limit and blocked waits and
``_claim_commit``.

``ClaimReads`` is a mixin of ``turns.ClaimAndLaunch``, like ``turn_holds.TurnHolds``, so
``Supervisor`` inherits it and a test's ``patch.object(Supervisor, ...)`` works as before, with
one binding. The claim's state, ``_ClaimRead``, stays in ``turns`` with the other state classes and
is read through that module at call time (as are ``turns``' other helpers), and the package's names
through the package (``run_supervisor.X``), so a patch on either still reaches this code.
"""
from __future__ import annotations

import time
import uuid

from .. import claimant, merge_only, ruled_round, run_supervisor, token_refused, util
from . import claims, merge_hold, pr_facts, review_posts, waits
from . import turns as _turns


def _limit_wait_began(error) -> float | None:
    """When a row's rate-limit wait began, from its recorded reason (#2608), or None."""
    text = str(error or '')
    marker = f'{run_supervisor.LIMIT_SINCE} '
    if marker not in text:
        return None
    rest = text.split(marker, 1)[1].split()
    return util.iso_epoch(rest[0].rstrip(';')) if rest else None


def _limit_note(until, started: float, reset: float) -> str:
    """A rate-limited claim read's note (#2608): GitHub's reset; when the wait's bound comes
    first, that the read is at the bound, before the reset (#2613 review, F7); and since when the
    limit has been waited for. With no read due for the limit (``until`` None: past the bound, or
    an ordinary failure between limited ones) only that start, so the bound holds."""
    def hm(at):
        return time.strftime('%H:%MZ', time.gmtime(at))
    since = (f'{run_supervisor.LIMIT_SINCE} '
             f'{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started))}')
    if until is None:
        return since
    note = f'{run_supervisor.LIMIT_WAIT} at {hm(reset)}'
    if until < reset:     # the bound, before the reset (one inside the margin is after it, F7)
        note += f', read again at {hm(until)} ({run_supervisor.LIMIT_BOUND})'
    return f'{note}; {since}'


def _claim_read_reason(read_error: str) -> str:
    """A failed claim-time read's recorded reason, naming the claimant (#1337): a failure from a
    copy of the plugin older than the install names the process that made it."""
    return f'{run_supervisor.CLAIM_READ_FAILED}: {read_error} [{claimant.identity()}]'


class ClaimReads:
    """The claim methods of :class:`~diaktoros.run_supervisor.turns.ClaimAndLaunch`."""

    def _claim(self):
        # A migration holds the install (#431): no run starts under names being moved, nor
        # while a backup copies it (#1053). The pending rows wait where they are; the worker
        # that finds nothing here exits as usual.
        from ..state import migrate
        if migrate.paused() is not None:
            return None
        # Code older than the install never claims (#1337): a process that loaded the plugin
        # before a reinstall leaves the pending rows to a worker on the installed code.
        if self.production_config and (why := claimant.stale()):
            util.log(f"claim refused: {why} ({claimant.identity()})")
            return None
        # Snapshot candidates without taking a writer lock. A slow GitHub read
        # must not block unrelated enqueues, heartbeats, or receipt commits.
        with self._connect() as con:
            candidates = con.execute("SELECT * FROM runs WHERE state='pending' "
                                     "ORDER BY created,id").fetchall()
            fences = merge_hold.fences(con, time.time())    # before any read (#2468)
        for row in claims.claim_order(candidates):
            if (self.production_config and row['seat'] in self.capacity
                    and self._unstartable(row)):
                continue        # #2609: no GitHub read for a row that cannot start now
            if (self.production_config and row['seat'] in self.capacity
                    and self._ci_poll(row)):
                waits.note(self, row['id'])     # why it waits, once per reason (#2080)
                continue        # still held for CI: the light poll re-timed it (#1648)
            read = _turns._ClaimRead(fence=fences.get((row['repo'], row['pr']), (0, False)),
                              since=time.time())
            # One row's claim is one decision: its merge-only reads agree (#2757 review, F5).
            with merge_only.decision():
                if self.production_config and row['seat'] == 'reviewer':
                    self._claim_read_reviewer(row, read)
                if self.production_config and row['seat'] == run_supervisor.SHADOW:
                    self._claim_read_shadow(row, read)
                if row['seat'] not in self.capacity:
                    continue  # a worker spawned with another seat set never claims this row
                if self.production_config:
                    self._claim_read_live(row, read)
                # The check above was before the reads: checked again, and held through the
                # commit, a backup that started meanwhile copies after it (#1053 review, F2).
                with migrate.admitting() as held:
                    if held is not None:
                        return None
                    claimed = self._claim_commit(row, read)
                    if claimed is None and read.follow_run:
                        claimed = self._claim_followed(read.follow_run, fences)
            if claimed is not None:
                return claimed
            waits.note(self, row['id'])         # a claim read that failed backs off (#2080)
        return None

    def _move_to_merge_only(self, con, row, read: _turns._ClaimRead) -> None:
        """#2743: the PR's head only merged its base since this fix round was queued, and the change
        request stands there, so the round moves to it, inside the claim's transaction. A round
        already at that head with the same key answers instead: a live or finished one as it is,
        a cancelled or failed one that never wrote re-armed (#2757 review, F3), and this one
        retires. ``read.follow_run`` is the round left to read at the new head, if any."""
        now = time.time()
        there = con.execute("SELECT id, state FROM runs WHERE repo=? AND pr=? AND head=? AND seat=? "
                            "AND turn_key IS ?", (row['repo'], row['pr'], read.follow, row['seat'],
                                                  row['turn_key'])).fetchone()
        if there is None:
            con.execute("UPDATE runs SET head=?, updated=? WHERE id=?", (read.follow, now, row['id']))
            read.follow_run = row['id']
            return
        con.execute("UPDATE runs SET state='cancelled', error=?,updated=? WHERE id=?",
                    (f"fixer round moved to the merge-only head {read.follow[:7]}", now, row['id']))
        if (there['state'] in run_supervisor.REARMABLE
                and run_supervisor.write_evidence(con, there['id']) is None):
            self._rearm(con, there['id'], reset=True)
            read.follow_run = there['id']

    def _claim_followed(self, run_id: str, fences: dict):
        """A fix round moved to a merge-only head (#2743) is read again there, once, in this claim;
        moved again meanwhile, it waits for the next claim's reads."""
        with self._connect() as con:
            row = con.execute("SELECT * FROM runs WHERE id=? AND state='pending'", (run_id,)).fetchone()
        if row is None:
            return None
        read = _turns._ClaimRead(fence=fences.get((row['repo'], row['pr']), (0, False)), since=time.time())
        self._claim_read_live(row, read)
        return None if read.follow else self._claim_commit(row, read)

    def _claim_read_reviewer(self, row, read: _turns._ClaimRead) -> None:
        """A reviewer row's claim-time read: the PR's state and head, its review generation,
        and whether a review at this head already answers the turn."""
        from .. import config, gh
        from ..review_receipt import ReceiptDenied, generation_for
        try:
            loop = config.by_repo(row['repo'])
            if loop is None:
                read.unavailable = 'loop not configured'
                return
            pr = gh.api(loop, f"/repos/{row['repo']}/pulls/{row['pr']}",
                        login=loop['read_token'])
            # gh.api answers None for any failed read (a 502 included): that is a
            # read to retry, never a verdict on the PR (#53). A closed PR or a moved
            # head retires this turn (a reopen/redelivery re-arms it); a draft waits
            # for ready, as the fixer's claim does.
            if not isinstance(pr, dict) or pr.get('number') != row['pr']:
                read.read_error = 'PR unreadable (GitHub read failed)'
            elif pr.get('state') == 'closed':
                read.superseded = 'PR closed before the review started'
            elif (pr.get('head') or {}).get('sha') != row['head']:
                read.superseded = run_supervisor.REVIEW_HEAD_MOVED
            elif pr.get('state') != 'open' or pr.get('draft') is not False:
                read.retry_read = True
            else:
                read.generation = generation_for(pr, loop, row['pr'], row['head'])
                # A review at this exact head already answers the turn (e.g. one
                # posted in the GitHub UI): a second would spend another round.
                # The same-head retarget's fresh-review turn exists to review
                # again at this head, so it is exempt.
                # A dispute re-review (#894) exists to review again at this head, too, and so
                # does a maintainer's reconsider (#1334).
                if not str(row['turn_key'] or '').startswith(('retarget:', run_supervisor.DISPUTE_KEY,
                                                             run_supervisor.RECONSIDER_KEY)):
                    from .. import gate
                    reviews = pr_facts.effective_reviews(loop, row, gh.reviews(loop, row['pr']),
                                                         self.db)
                    if not isinstance(reviews, list):
                        read.read_error = 'reviews or receipts unreadable (GitHub read failed)'
                    else:
                        answered = [r for r in gate.reviews_at_head(reviews, loop, row['head'])
                                    if gh.review_state(r) in ('APPROVED', 'CHANGES_REQUESTED')]
                        # #2743: a change request carried over a merge-only head answers it too,
                        # and an undecided carry waits rather than review it (#2757 review, F5).
                        answered = answered or merge_only.carried(loop, reviews, row['head'])
                        if answered:
                            who = gate.reviewer_login(answered[-1]) or 'a reviewer'
                            read.superseded = f'superseded: reviewed at this head by {who}'
                        elif merge_only.undecided(loop, reviews, row['head']):
                            read.read_error = merge_only.UNDECIDED_WHY
        except ReceiptDenied as exc:
            read.unavailable = f'review generation unavailable: {exc}'
        except Exception as exc:
            read.read_error = f'{type(exc).__name__}: {exc}'[:200]

    def _claim_read_live(self, row, read: _turns._ClaimRead) -> None:
        """The production claim's live reads, in order: an escalated head, a maintainer's
        hold, the adjudicator's facts, the fixer's verdict. Each may add to ``read``."""
        if row['seat'] in ('reviewer', 'fixer') and not read.superseded:
            self._claim_read_escalated(row, read)
        if row['seat'] in claims.PR_HOLD_SEATS and not read.superseded:
            # A maintainer holds this PR (#477): the row waits, pending, like a draft's, and
            # starts after release. An unreadable hold is not "not held": it waits too.
            from .. import config, pr_hold
            try:
                hold_loop = config.by_repo(row['repo'])
                if hold_loop is not None:
                    hold, hold_error = pr_hold.read(hold_loop, row['pr'])
                    read.retry_read = read.retry_read or bool(hold)
                    read.read_error = read.read_error or hold_error
            except Exception as exc:
                read.read_error = read.read_error or f'{type(exc).__name__}: {exc}'[:200]
        if row['seat'] == 'adjudicator':
            self._claim_read_adjudicator(row, read)
        if row['seat'] == 'fixer':
            self._claim_read_fixer(row, read)
        if row['seat'] == 'issue_fixer' and not read.superseded:
            # A prerequisite declared after the row was queued (#775): it waits, pending, and
            # starts once the dependency is merged or waived. Unreadable holds too.
            from .. import config, issue_deps
            try:
                dep_loop = config.by_repo(row['repo'])
                if dep_loop is not None and issue_deps.hold_reason(dep_loop, row['pr']):
                    read.retry_read = True
            except Exception:
                read.retry_read = True

    def _claim_read_escalated(self, row, read: _turns._ClaimRead) -> None:
        """The operator escalated this head (#459): it waits for a ruling, so a review or fix
        queued for it is retired (``read.superseded``), as a spent cap would have stopped it.
        A local read (the breach marker). The full claim asks it, and so does the CI light
        poll (``_ci_poll``, #1708), which sends an escalated row to the full claim."""
        from .. import config, gate, state as state_mod
        try:
            escalated_loop = config.by_repo(row['repo'])
            marker = (state_mod.state_for(escalated_loop).breach_get(row['pr'])
                      if escalated_loop is not None else None)
            # A head the sweep escalated because of a dispute (#894) still takes the
            # maintainer's requested re-review: an approval then supersedes the ruling.
            rereview = (str(row['turn_key'] or '').startswith(run_supervisor.DISPUTE_KEY)
                        and ((marker or {}).get('escalated') or {}).get('by') == 'dispute')
            # Nor is the fix of a shadow review the adjudicator upheld (#1004 part 3): that
            # ruling is why it exists, and its marker stays at the head. Whether the ruling
            # still stands is _claim_read_fixer's (upheld_shadow_ruling).
            upheld = (row['seat'] == 'fixer'
                      and str(row['turn_key'] or '').startswith(run_supervisor.SHADOW_FIX_KEY)
                      and ((marker or {}).get('escalated') or {}).get('by')
                      == gate.SHADOW_ESCALATION)
            # Nor is a ruled round (#2793): the adjudicator's unfinished-work REJECT at this head
            # is why it exists. Its ruling must still stand (the PR's newest, at this head).
            ruled = (row['seat'] == 'fixer' and escalated_loop is not None
                     and str(row['turn_key'] or '').startswith(run_supervisor.RULED_KEY)
                     and ruled_round.current_key(escalated_loop, row['pr'], row['head'],
                                                 db=self.db) == row['turn_key'])
            if (escalated_loop is not None and not rereview and not upheld and not ruled
                    and gate.escalated(marker, row['head'])):
                read.superseded = 'escalated to adjudication at this head'
        except Exception as exc:
            read.read_error = read.read_error or f'{type(exc).__name__}: {exc}'[:200]

    def _claim_read_adjudicator(self, row, read: _turns._ClaimRead) -> None:
        from .. import config
        try:
            status, _ = pr_facts.adjudication_state(config.by_repo(row['repo']), row, self.db)
            read.superseded = 'adjudication superseded' if status == 'superseded' else None
            if status == 'retry':
                read.read_error = 'adjudication facts unreadable (GitHub read failed)'
            read.retry_read = read.retry_read or status == 'wait'   # keep a hold's wait (#728)
        except Exception as exc:
            read.read_error = f'{type(exc).__name__}: {exc}'[:200]

    def _claim_read_fixer(self, row, read: _turns._ClaimRead) -> None:
        """A fixer row's claim-time read: its push admission, the PR's state and head, and
        whether the latest effective verdict at this head still asks for changes."""
        from .. import bounce, ci_fix, config, fix_retry, gh, gate
        try:
            loop = config.by_repo(row['repo'])
            if loop is None:
                read.read_error = 'loop not configured'
                return
            if row['push_admitted'] != 1:
                read.refused = run_supervisor.FIXER_NOT_ADMITTED
                return
            if not config.unattended_fixer_push_enabled(loop):
                read.refused = run_supervisor.FIXER_PUSH_REVOKED
                return
            pr = gh.api(loop, f"/repos/{row['repo']}/pulls/{row['pr']}",
                        login=loop['read_token'])
            if not isinstance(pr, dict) or not isinstance(pr.get('head'), dict):
                read.read_error = 'PR unreadable (GitHub read failed)'
            elif pr['head'].get('sha') != row['head'] or pr.get('state') == 'closed':
                new = pr['head'].get('sha')
                # #2743: a head that only merged the base since this round was queued keeps the
                # change request it answers (``merge_only``), so the round moves to it.
                plain = not any(str(row['turn_key'] or '').startswith(k) for k in (
                    run_supervisor.SHADOW_FIX_KEY, run_supervisor.CONFLICT_KEY,
                    run_supervisor.RULED_KEY))
                follows = (merge_only.leads_to(loop, new, row['head'])
                           if pr.get('state') == 'open' and plain
                           and not ci_fix.is_ci_fix(row['turn_key'])
                           and not bounce.is_bounce(row['turn_key']) else False)
                if follows is None:     # a read failed: retried and bounded, never decided (F1)
                    read.read_error = 'merge-only check unreadable (GitHub read failed)'
                elif follows:
                    read.follow = new
                else:
                    read.superseded = run_supervisor.FIX_VERDICT_SUPERSEDED
            elif pr.get('state') != 'open' or pr.get('draft') is not False:
                read.retry_read = True
            elif str(row['turn_key'] or '').startswith(run_supervisor.SHADOW_FIX_KEY):
                # #1004 part 3: no reviewer verdict either (the head is approved); the
                # adjudicator's upholding ruling is its work order, and it must still stand.
                ruled = gate.shadows.upheld_shadow_ruling(loop, row['pr'], row['head'], db=self.db)
                if ruled is None or row['turn_key'] != f"{run_supervisor.SHADOW_FIX_KEY}{int(ruled)}":
                    read.superseded = 'upheld shadow ruling no longer current'
            elif ruled_round.stale(loop, row, self.db):    # #2793: its ruling must still stand
                read.superseded = 'ruled round no longer current'
            elif str(row['turn_key'] or '').startswith(run_supervisor.CONFLICT_KEY):
                # #303: a conflict turn answers no verdict (the PR may be approved, or
                # unreviewed); the worker checks the merge itself before launch. #1907: but a
                # change request at the head is the fixer's first: the row waits for it.
                read.retry_read = read.retry_read or bool(_turns._conflict_waits(loop, row))
            elif ci_fix.is_ci_fix(row['turn_key']) or bounce.is_bounce(row['turn_key']):
                # #306: nor does a CI-fix turn; the worker re-reads CI before launch. #2795: nor
                # a bounce turn, whose reason the launch re-reads.
                pass
            else:
                reviews = pr_facts.effective_reviews(loop, row, gh.reviews(loop, row['pr']),
                                                     self.db)
                if not isinstance(reviews, list):
                    read.read_error = 'reviews or receipts unreadable (GitHub read failed)'
                else:
                    latest = gate.latest_effective_review_at_head(reviews, loop, row['head'])
                    if latest is None:
                        # Read fine, and no effective verdict yet (a receipt still
                        # landing after a retarget): a wait, like a draft.
                        read.retry_read = True
                    elif not fix_retry.current(row, latest):
                        read.superseded = run_supervisor.FIX_VERDICT_SUPERSEDED
        except Exception as exc:
            read.read_error = f'{type(exc).__name__}: {exc}'[:200]

    def _claim_read_failed(self, con, row, current, error: str, now: float,
                           since: float = 0.0) -> None:
        """Settle a row whose claim-time read failed, and commit. Bounded like a failed turn
        (#53): back off, then fail with the reason and a notice. Pre-write, so `retry` (or a
        new event) re-arms it. A read the reader's spent rate limit refused waits for the reset
        instead, spending no attempt (#2608, ``_limit_wait``)."""
        if since and (refused := token_refused.since(since)):
            # #3371: no attempt spent; the row waits for that login's token.
            con.execute("UPDATE runs SET state='waiting', retry_at=?, error=?, updated=? "
                        "WHERE id=?", (now + token_refused.POLL_S,
                                       token_refused.hold_line(refused[0]), now, row['id']))
            con.execute('COMMIT')
            self._refresh_check(None, row, 'waiting')
            return
        self.held_for_ci = True     # this worker lingers to schedule the retry (#1302)
        until, started, reset = self._limit_wait(row, current, now, since)
        # The limit's note leads the reason (#2613 review, F8): every bounded output of it (the
        # wait line, ready's turn note) keeps it, and its start rides on, so the bound holds.
        reason = _claim_read_reason(error if started is None
                                    else f'{_limit_note(until, started, reset)} — {error}')
        if until is not None:
            # #2608: the read App ran out of calls. Not a fault of this run: it waits for the
            # reset, spending no attempt (a 35-minute outage outlasted the whole backoff).
            con.execute("UPDATE runs SET state='waiting', retry_at=?, error=?, updated=? "
                        "WHERE id=?", (until, reason, now, row['id']))
            con.execute('COMMIT')
            self._refresh_check(None, row, 'waiting')
            return
        retries = (current['retries'] or 0) + 1
        if retries < run_supervisor.MAX_RETRIES:
            con.execute("UPDATE runs SET state='waiting', retries=?, retry_at=?, "
                        "error=?, updated=? WHERE id=?",
                        (retries, now + run_supervisor.backoff(retries), reason, now, row['id']))
        else:
            con.execute("UPDATE runs SET state='failed', retries=?, retry_at=NULL, "
                        "error=?, updated=? WHERE id=?",
                        (retries, f'retry limit ({retries} attempts): {reason}'[:600],
                         now, row['id']))
        con.execute('COMMIT')
        # #1786: a read that failed for good ends the shadow; a backed-off one is still open.
        self._refresh_check(None, row, 'waiting' if retries < run_supervisor.MAX_RETRIES
                                   else 'failed')
        if retries >= run_supervisor.MAX_RETRIES:
            self._bounce_failed_at_claim(row)

    @staticmethod
    def _limit_wait(row, current, now: float, since: float) -> tuple:
        """``(when to read again, when the limit wait began, the reset)`` for a failed claim read that the
        reader's spent rate limit explains (``gh_calls.limited_until``: a limited answer in this
        claim, or the reader's recorded headers); when it doesn't, only the start of an earlier
        limit wait, which the counted read keeps. The wait
        began at the first limited failure, carried in the row's reason. Past ``LIMIT_WAIT_MAX``
        from then the read is ``(None, began, reset)``: it counts as any other failed read, so a limit
        that never comes back still ends through the backoff and retry limit. The read again is
        never later than that bound, however far the reset."""
        from .. import config, gh_calls
        loop = config.by_repo(row['repo'])
        login = str((loop or {}).get('read_token') or '')
        reset = gh_calls.limited_until(login, since, now) if login else None
        began = _limit_wait_began(current['error'])
        if reset is None:
            # An ordinary failure between limited ones keeps the wait's start (#2613 review,
            # F9): otherwise the next limit would start a fresh bound.
            return None, began, None
        started = began or now
        if now - started >= run_supervisor.LIMIT_WAIT_MAX:
            return None, started, reset
        return min(reset + run_supervisor.LIMIT_MARGIN_S,
                   started + run_supervisor.LIMIT_WAIT_MAX), started, reset

    def _blocked(self, con, row) -> bool:
        """Whether ``row`` cannot start now: its PR is occupied by another non-shadow turn, or
        its seat is at capacity in its repo. A shadow turn (#218) neither occupies the PR nor
        waits for it: it writes nothing, so the real reviewer and fixer never queue behind it,
        and it never queues behind them. Capacity is per repo and seat: another repo's rows
        never consume it, nor does a reviewer run whose review post is unknown, which holds only
        its own PR (#1927, ``review_posts``)."""
        occupied = row['seat'] != run_supervisor.SHADOW and con.execute(
            "SELECT 1 FROM runs WHERE repo=? AND pr=? AND " + run_supervisor.NOT_SHADOW + " "
            "AND (state IN ('claimed','launching','running','uncertain') "
            "OR push_intent IS NOT NULL)", (row['repo'], row['pr'])).fetchone()
        used = con.execute("SELECT COUNT(*) FROM runs WHERE repo=? AND seat=? AND "
                           "state IN ('claimed','launching','running','uncertain') AND NOT "
                           + review_posts.SEAT_FREE,
                           (row['repo'], row['seat'])).fetchone()[0]
        return bool(occupied) or used >= self._capacity_for(row['repo'], row['seat'])

    def _unstartable(self, row) -> bool:
        """Whether ``row`` cannot start now (``_blocked``, read without the writer lock). Such a
        row costs no GitHub read (#2609): it stays pending for the worker a freed slot starts,
        and the commit's locked check still decides."""
        with self._connect() as con:
            return self._blocked(con, row)

    def _claim_commit(self, row, read: _turns._ClaimRead):
        """Settle one candidate under the writer lock from what its read found: claim it
        (returning ``(id, owner)``), retire it, back it off, or leave it pending (None)."""
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            current = con.execute("SELECT * FROM runs WHERE id=?", (row['id'],)).fetchone()
            # Another claimant, recovery, or a changed generation invalidates
            # the read; never bind a resolved receipt to different row terms.
            if current is None or dict(current) != dict(row):
                con.execute("COMMIT")
                return None
            if read.follow:
                self._move_to_merge_only(con, row, read)
                con.execute('COMMIT')
                return None
            if read.refused:
                # Not a capacity question: this row can never publish, so it never waits.
                con.execute("UPDATE runs SET state='cancelled', error=?,updated=? WHERE id=?",
                            (read.refused, time.time(), row['id']))
                con.execute('COMMIT')
                self._refresh_check(None, row, 'cancelled')     # #2326
                return None
            # Recheck both capacity and PR occupancy under the writer lock (``_blocked``).
            if self._blocked(con, row):
                con.execute("COMMIT")
                return None
            now = time.time()
            if read.superseded:
                con.execute("UPDATE runs SET state='cancelled', error=?,updated=? WHERE id=?",
                            (read.superseded, now, row['id']))
                con.execute('COMMIT')
                # #1786: a shadow retired at its claim (off, moved head, closed PR) never
                # arrives; the merge check must stop waiting for it.
                self._refresh_check(None, row, 'cancelled')
                return None
            if read.read_error:
                self._claim_read_failed(con, row, current, read.read_error, now, read.since)
                return None
            if read.retry_read:
                con.execute('COMMIT')
                return None
            if read.unavailable:
                con.execute("UPDATE runs SET state='failed', attempts=attempts+1, "
                            "error=?,updated=? WHERE id=?", (read.unavailable, now, row['id']))
                con.execute("COMMIT")
                self._refresh_check(None, row, 'failed')        # #2326
                return None
            if merge_hold.spanned(con, row['repo'], row['pr'], now, read.fence):
                # #2468: a host merge push holds (or held) the PR: claimed now, the turn could
                # start at the head the push moves, so it waits for its next claim's reads.
                self.held_for_ci = True     # this worker lingers to schedule the retry (#1302)
                con.execute("UPDATE runs SET state='waiting', retry_at=?, error=?, updated=? "
                            "WHERE id=?", (now + merge_hold.WAIT_S, merge_hold.WAITING, now, row['id']))
                con.execute('COMMIT')
                self._refresh_check(None, row, 'waiting')       # its new reason shows (#2562)
                return None
            owner = uuid.uuid4().hex
            con.execute("UPDATE runs SET state='claimed', attempts=attempts+1, "
                        "owner=?, lease=?, updated=?, generation=? WHERE id=?",
                        (owner, now + self.lease_seconds, now, read.generation, row['id']))
            con.execute("COMMIT")
            return row['id'], owner
