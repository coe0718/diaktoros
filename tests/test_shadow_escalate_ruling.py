"""#1004 part 2: a shadow block against the reviewer's approval goes for a ruling.

With ``shadow.escalate`` on, when the reviewer approved a head and the shadow review there
requested changes, the head is sent to the adjudicator once (``gate.shadows.shadow_escalation``,
from the shadow's finish and the watchdog sweep). The adjudicator's prompt says the head is approved
and carries the shadow review. ACCEPT overrules it: the hold lifts, ``ready`` and ``explain`` treat
the approval as standing. REJECT keeps the hold, and part 3 hands the upheld findings to the fixer
(test_shadow_upheld_fix).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import explain, gate, run_supervisor, stale_approval, state as state_mod  # noqa: E402
from diaktoros import watch_mode  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402

APPROVED = [{"id": 9, "state": "APPROVED", "commit_id": fg.HEAD,
             "submitted_at": "2026-01-01T00:00:00Z", "user": {"login": "reviewer", "id": 2}}]


class Base(fg.Base):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "shadow": {"profile": "critic", "every": 1, "escalate": True},
                     "adjudicator": {"route": "one-breach"}}
        self.db = run_supervisor.production_ledger()
        run_supervisor.Supervisor(self.db)
        self.n = 0

    def shadow(self, verdict, body="F1: a.py:1: leaks the token", head=fg.HEAD, at=None):
        self.n += 1
        now = time.time() + self.n if at is None else at
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES(?,?,?,?,?,?,?,0,?,?,?)",
                        (f"s{self.n}", f"d{self.n}", fg.REPO, 7, head, "shadow", "succeeded",
                         f"t{self.n}", now, now))
            con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                        "authorized,denial,held,created) VALUES(?,?,?,?,?,?,?,1,'',0,?)",
                        (f"s{self.n}", fg.REPO, 7, head, "deepseek-x", verdict, body, now))

    def ruled(self, verdict, head=fg.HEAD, shadow_run=None):
        """A ruling row; ``shadow_run`` is the shadow review it was shown (None: a ruling
        recorded before #1112, read by time)."""
        self.n += 1
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,shadow_run) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (f"r{self.n}", fg.REPO, 7, head, "breach:1", verdict, "because",
                         time.time() + self.n, time.time() + self.n, shadow_run))

    def mark_escalated(self, by="shadow", status="adjudicating"):
        marker = {"pr": 7, "head": fg.HEAD, "rounds": 1, "cap": 3, "reason": "r", "at": "now",
                  "status": status, "escalated": {"by": by, "at": "now", "reason": "r"}}
        self.st.breach.parent.mkdir(parents=True, exist_ok=True)
        state_mod._atomic_write(self.st.breach, {f"{fg.REPO}#7": marker})
        return marker


class Trigger(Base):
    def escalate(self, reviews=APPROVED, loop=None):
        with mock.patch.object(gate, "breach", return_value="new") as breach:
            outcome = gate.shadows.shadow_escalation(loop or self.loop, self.st, 7, fg.HEAD,
                                                     reviews, db=self.db)
        return outcome, breach

    def test_a_shadow_block_on_an_approved_head_goes_for_a_ruling_once(self):
        self.shadow("REQUEST_CHANGES")
        outcome, breach = self.escalate()
        self.assertEqual(outcome, "new")
        args, kwargs = breach.call_args
        # PR, head, and rounds of at least 1: the breach turn key is breach:<rounds>, and the
        # adjudicator's eligibility refuses rounds < 1 (shadow review of #1103).
        self.assertEqual((args[2], args[3], args[4]), (7, fg.HEAD, 1))
        self.assertEqual(kwargs["escalated"]["by"], gate.SHADOW_ESCALATION)
        self.mark_escalated()
        self.assertEqual(self.escalate()[0], "already")

    def test_nothing_goes_when_any_condition_is_missing(self):
        self.shadow("REQUEST_CHANGES")
        changes = [{**APPROVED[0], "state": "CHANGES_REQUESTED"}]
        off = {**self.loop, "shadow": {"profile": "critic", "every": 1}}
        for name, call, want in (
                ("escalate off", dict(loop=off), "off"),
                ("no adjudicator", dict(loop={**self.loop, "adjudicator": {}}), "no adjudicator"),
                ("reviewer blocked too", dict(reviews=changes), "not approved"),
                ("reviews unreadable", dict(reviews=None), "reviews unreadable")):
            with self.subTest(name):
                outcome, breach = self.escalate(**call)
                self.assertEqual(outcome, want)
                breach.assert_not_called()
        self.shadow("APPROVE")                                # the newest shadow review agrees
        self.assertEqual(self.escalate()[0], "shadow agrees")

    def flag_stale(self, head=fg.HEAD):
        """The watchdog's #473 finding, as ``stale_approval.sweep`` leaves it in the watch file."""
        watch = self.st.watch()
        watch[stale_approval.KEY] = {"7": {"head": head, "why": "tests is red", "at": time.time()}}
        self.st.watch_save(watch)

    def test_a_stale_approval_sends_nothing(self):
        # #1117: ``ready`` and ``explain`` deny an approval a stale check no longer backs, and
        # the ruling prompt calls the head approved: the same test decides it here.
        self.shadow("REQUEST_CHANGES")
        self.flag_stale()
        self.assertTrue(stale_approval.is_stale(self.st.watch(), 7, fg.HEAD))
        outcome, breach = self.escalate()
        self.assertEqual(outcome, "not approved")
        breach.assert_not_called()

    def test_a_stale_approval_at_another_head_does_not_hold_this_one(self):
        self.shadow("REQUEST_CHANGES")
        self.flag_stale(head="b" * 40)
        outcome, breach = self.escalate()
        self.assertEqual(outcome, "new")
        breach.assert_called_once()


class Hold(Base):
    def hold(self, marker):
        return gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)

    def test_the_hold_follows_the_ruling(self):
        self.shadow("REQUEST_CHANGES")
        marker = self.mark_escalated()
        self.assertIn("waiting for its ruling", self.hold(marker)[0])
        self.ruled("REJECT")
        self.assertIn("upheld the shadow review", self.hold(marker)[0])   # #1004 part 3
        self.ruled("ACCEPT")                                  # the newest ruling wins
        held, note = self.hold(marker)
        self.assertEqual(held, "")
        self.assertIn("overruled the shadow review", note)

    def test_an_accept_never_overrules_a_newer_shadow_review(self):
        # Review on #1103 (F2): a ruling answers the review it was shown; a newer dissent at the
        # same head is not overruled by it.
        self.shadow("REQUEST_CHANGES")
        marker = self.mark_escalated()
        self.ruled("ACCEPT")
        self.assertEqual(self.hold(marker)[0], "")
        self.shadow("REQUEST_CHANGES")                      # a re-review dissents again
        self.assertIn("waiting for its ruling", self.hold(marker)[0])
        self.assertFalse(gate.shadows.shadow_overruled(self.loop, marker, fg.HEAD, db=self.db))

    def test_another_escalation_or_head_is_not_this_shadows(self):
        self.shadow("REQUEST_CHANGES")
        self.ruled("ACCEPT")
        dispute = self.mark_escalated(by="dispute")
        self.assertIn("holds the PR until you decide", self.hold(dispute)[0])
        self.assertTrue(gate.shadows.shadow_overruled(self.loop, self.mark_escalated(), fg.HEAD,
                                              db=self.db))
        self.assertFalse(gate.shadows.shadow_overruled(self.loop, dispute, fg.HEAD, db=self.db))
        self.assertFalse(gate.shadows.shadow_overruled(self.loop, self.mark_escalated(), "b" * 40,
                                               db=self.db))


class Between(Base):
    """#1112: a second shadow review that lands during the adjudicator's turn, before its ruling
    row is written, was not shown to it, so its ACCEPT must not overrule that review. Driven
    through the real launch (``_prepare_launch``, which reads the review it shows and puts its
    run id in the broker scope) and the real broker ``ruling`` operation."""

    def claim(self):
        """The adjudicator's launch, as the worker does it; returns its broker scope."""
        from diaktoros import gh, ci, issue_facts
        from diaktoros.run_supervisor import pr_facts
        marker = self.mark_escalated(status="awaiting-adjudication")
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{fg.REPO}:7:{fg.HEAD}:adjudicator:breach:1", fg.REPO, 7, fg.HEAD,
                    "adjudicator", turn_key="breach:1")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=? "
                        "WHERE seat='adjudicator'", (time.time(),))
        row = sup.get(f"{fg.REPO}:7:{fg.HEAD}:adjudicator:breach:1")
        turn = run_supervisor._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        pr = {**fg.LIVE, "head": {"sha": fg.HEAD, "ref": "fix-7"}}
        with mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(ci, "read", return_value=None), \
                mock.patch.object(ci, "section", return_value=""), \
                mock.patch.object(pr_facts, "pr_record", return_value="RECORD"), \
                mock.patch.object(pr_facts, "adjudication_state",
                                  return_value=("ok", {"reviews": list(APPROVED),
                                                       "marker": marker})):
            launch = sup._prepare_launch(turn)
        return launch, row

    def rule(self, scope, verdict="ACCEPT"):
        from diaktoros import config, observer
        from diaktoros.broker import ipc as broker_ipc
        raw = b'{"operation":"ruling"}'
        request = {"operation": "ruling", "verdict": verdict, "body": "style, not defects",
                   **({"kind": "disagreement"} if verdict == "REJECT" else {})}     # #2793
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(observer, "notify", return_value=True):
            server = broker_ipc.RunBroker(self.loop, scope, self.st.dir)
            return server._ruling(raw, request)

    def test_a_second_review_during_the_turn_is_not_overruled_by_its_accept(self):
        self.shadow("REQUEST_CHANGES", body="F1: the first review", at=time.time() - 100)
        launch, _row = self.claim()
        self.assertIn("F1: the first review", launch.prompt)
        # The review its prompt showed is on the scope, so the ruling records it.
        self.assertEqual(getattr(launch.scope, "shadow_run", None), "s1")
        self.shadow("REQUEST_CHANGES", body="F2: lands mid-turn", at=time.time())
        self.assertEqual(self.rule(launch.scope), {"accepted": True})
        marker = self.st.breach_get(7)
        held, _note = gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)
        self.assertIn("waiting for its ruling", held)            # s2 was never shown
        self.assertFalse(gate.shadows.shadow_overruled(self.loop, marker, fg.HEAD, db=self.db))
        # ...and the sweep sends s2 for a ruling of its own, as the next round.
        from diaktoros import gh
        with mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate.observer, "notify"), \
                mock.patch.object(gate, "wake_adjudicator", return_value=True) as wake:
            outcome = gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD, APPROVED,
                                                     db=self.db)
        self.assertEqual((outcome, [c.args[3] for c in wake.call_args_list]), ("new", [2]))

    def test_an_unreadable_shadow_review_at_launch_waits_instead_of_ruling_on_none(self):
        """#1145: launched with the ledger unreadable, the ruling would answer no review, its
        ACCEPT would record '' and the sweep would send the same review again as round 2. The
        launch is retried instead, so no ruling is made on nothing."""
        self.shadow("REQUEST_CHANGES", body="F1: the first review", at=time.time() - 100)
        with mock.patch.object(turn_prompts, "newest_shadow_review", return_value=None):
            with self.assertRaises(run_supervisor.RetryableError) as caught:
                self.claim()
        self.assertTrue(run_supervisor.retryable(caught.exception))
        # Once the ledger reads again, the launch shows the review and records its run id.
        launch, _row = self.claim()
        self.assertIn("F1: the first review", launch.prompt)
        self.assertEqual(getattr(launch.scope, "shadow_run", None), "s1")

    def test_explain_and_ready_keep_a_second_review_parked_after_the_first_ones_accept(self):
        # #1144: explain's ruled/parked read (and ready's escalation line) count the ACCEPT
        # against the shown review only, as the shadow hold does: s2 still awaits its ruling.
        from diaktoros import ready
        self.shadow("REQUEST_CHANGES", body="F1: the first review", at=time.time() - 100)
        launch, _row = self.claim()
        self.shadow("REQUEST_CHANGES", body="F2: lands mid-turn", at=time.time())
        self.assertEqual(self.rule(launch.scope), {"accepted": True})
        marker = self.st.breach_get(7)
        hold = gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)
        facts = {"pr": fg.LIVE, "reviews": APPROVED, "armed": True, "read_at": 0,
                 "shadow_hold": hold}
        report = explain.explain(self.loop, self.st, 7, facts)
        self.assertTrue(any(b.startswith("escalated:") for b in report["blockers"]),
                        report["blockers"])
        self.assertFalse(any(b.startswith("ruled:") for b in report["blockers"]),
                         report["blockers"])
        self.assertIsNone(explain._ruled(self.loop, 7, fg.HEAD, marker))
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            why = ready.assess(self.loop, self.st, pr, APPROVED, None, None)
        self.assertTrue(any(w.startswith("escalated: parked awaiting adjudication") for w in why), why)
        self.assertFalse(any("ruled ACCEPT" in w for w in why), why)

    def explain_and_ready(self):
        """explain's blockers and ready's reasons at the head, through their entry points."""
        from diaktoros import ready
        marker = self.st.breach_get(7)
        hold = gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)
        facts = {"pr": fg.LIVE, "reviews": APPROVED, "armed": True, "read_at": 0,
                 "shadow_hold": hold}
        report = explain.explain(self.loop, self.st, 7, facts)
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            why = ready.assess(self.loop, self.st, pr, APPROVED, None, None)
        return marker, report["blockers"], why

    def test_the_ruling_that_answers_the_review_counts_over_a_newer_one_for_another(self):
        # #2506 review: the ruling that answers the newest dissent (s2's REJECT) is the one
        # reported, though a later ACCEPT of s1 (an earlier review) is the newest at the head.
        self.shadow("REQUEST_CHANGES", body="F1: the first review", at=time.time() - 100)
        self.shadow("REQUEST_CHANGES", body="F2: the second review", at=time.time() - 50)
        self.mark_escalated()
        self.ruled("REJECT", shadow_run="s2")
        self.ruled("ACCEPT", shadow_run="s1")                    # newer, for another review
        marker, blockers, why = self.explain_and_ready()
        self.assertEqual(explain._ruled(self.loop, 7, fg.HEAD, marker), "REJECT")
        self.assertTrue(any(b.startswith("ruled: the adjudicator ruled REJECT") for b in blockers),
                        blockers)
        self.assertTrue(any("the adjudicator ruled REJECT" in w for w in why), why)
        self.assertFalse(any("ACCEPT" in w for w in [*blockers, *why]), (blockers, why))

    def test_an_accept_that_answers_the_review_unparks_over_a_newer_one_for_another(self):
        # The other order: s2's ACCEPT overrules it, and a newer REJECT of s1 does not re-park.
        self.shadow("REQUEST_CHANGES", body="F1: the first review", at=time.time() - 100)
        self.shadow("REQUEST_CHANGES", body="F2: the second review", at=time.time() - 50)
        self.mark_escalated()
        self.ruled("ACCEPT", shadow_run="s2")
        self.ruled("REJECT", shadow_run="s1")                    # newer, for another review
        marker, blockers, why = self.explain_and_ready()
        self.assertEqual(explain._ruled(self.loop, 7, fg.HEAD, marker), "ACCEPT")
        self.assertFalse(any(b.startswith(("ruled:", "escalated:")) for b in blockers), blockers)
        self.assertFalse(any(w.startswith("escalated:") for w in why), why)

    def test_an_accept_of_the_review_it_was_shown_still_overrules_it(self):
        self.shadow("REQUEST_CHANGES", at=time.time() - 100)
        launch, _row = self.claim()
        self.assertEqual(self.rule(launch.scope), {"accepted": True})
        marker = self.st.breach_get(7)
        self.assertEqual(
            gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)[0], "")
        self.assertTrue(gate.shadows.shadow_overruled(self.loop, marker, fg.HEAD, db=self.db))

    def test_a_ruling_from_before_the_column_reads_by_time(self):
        self.shadow("REQUEST_CHANGES")
        marker = self.mark_escalated()
        self.ruled("ACCEPT")                                     # shadow_run NULL
        self.assertEqual(
            gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)[0], "")

    def drop_column(self):
        """The rulings table as a ledger from before #1112 has it: no shadow_run column."""
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("ALTER TABLE rulings DROP COLUMN shadow_run")
            self.assertNotIn("shadow_run", {r[1] for r in con.execute("PRAGMA table_info(rulings)")})

    def test_the_rulings_ddl_has_no_inline_comment(self):
        # sqlite keeps the CREATE TABLE text verbatim; a "--" comment inside it makes some
        # SQLite builds fail ALTER TABLE ... DROP COLUMN ("incomplete input"), which is how
        # this suite's drop_column helper (and an operator's own repair) rebuilds an old ledger.
        run_supervisor.Supervisor(self.db)
        with closing(sqlite3.connect(self.db)) as con:
            sql = con.execute("SELECT sql FROM sqlite_master WHERE name='rulings'").fetchone()[0]
        self.assertNotIn("--", sql)

    def test_a_ledger_without_the_column_is_read_by_time(self):
        # gate.shadows._rulings_at's OperationalError fallback: no column reads as NULL (time rule).
        self.shadow("REQUEST_CHANGES")
        marker = self.mark_escalated()
        self.ruled("ACCEPT")
        self.drop_column()
        held, note = gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)
        self.assertEqual(held, "")
        self.assertIn("overruled the shadow review", note)
        self.shadow("REQUEST_CHANGES")                           # a newer dissent still holds
        self.assertIn("waiting for its ruling",
                      gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)[0])

    def test_the_migration_adds_the_column_so_an_old_ledger_can_record_a_ruling(self):
        # A ledger created before #1112: the launch happened, then the file is upgraded by a
        # create=True Supervisor, then the broker records the ruling with the run id it was shown.
        self.shadow("REQUEST_CHANGES", at=time.time() - 100)
        launch, _row = self.claim()
        self.drop_column()
        run_supervisor.Supervisor(self.db)                       # the migration under test
        with closing(sqlite3.connect(self.db)) as con:
            self.assertIn("shadow_run", {r[1] for r in con.execute("PRAGMA table_info(rulings)")})
        self.assertEqual(self.rule(launch.scope), {"accepted": True})
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT shadow_run FROM rulings").fetchall(), [("s1",)])
        marker = self.st.breach_get(7)
        self.assertTrue(gate.shadows.shadow_overruled(self.loop, marker, fg.HEAD, db=self.db))


class LaunchStamp(Base):
    """#1767, review F4 on #2600: the real adjudicator launch (``_prepare_launch`` through
    ``_prepare_verdict_launch``) stamps the marker it starts with its own attempt, so the end
    of that attempt can hand it back. Without the stamp, ``recover``'s handback of a lost,
    cancelled attempt refuses the marker and the retried ruling cannot start."""

    claim = Between.claim       # the adjudicator's real launch, as the worker does it

    def test_the_real_launch_stamps_its_marker_and_a_lost_cancel_hands_it_back(self):
        import subprocess
        from diaktoros.run_supervisor import claims
        # A shadow escalation's ruling launches only with the review it answers (#1145).
        self.shadow("REQUEST_CHANGES", at=time.time() - 100)
        launch, row = self.claim()
        self.assertIsNotNone(launch)
        marker = self.st.breach_get(7)
        self.assertEqual(marker["status"], "adjudicating")
        self.assertEqual(marker.get(state_mod.BREACH_ATTEMPT),
                         claims.attempt_of(row["id"], row["launch_intent"]))
        # The worker dies after launch; an operator cancels; the sweep ends the run.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET pid=?, lease=? WHERE id=?",
                        (child.pid, time.time() - 60, row["id"]))
        sup = run_supervisor.Supervisor(self.db)
        sup._spawn = lambda: None
        self.assertEqual(sup.cancel(row["id"])["state"], "stopping")
        sup.recover()
        self.assertEqual(sup.get(row["delivery"])["state"], "cancelled")
        self.assertEqual(self.st.breach_get(7)["status"], "awaiting-adjudication")
        self.assertIsNotNone(self.st.breach_start(7, fg.HEAD, 1), "the retry's ruling can start")


class Eligibility(Base):
    """The adjudicator's own claim check (``pr_facts.adjudication_state``), not a mock: the
    shadow review of #1103 found every shadow escalation was superseded there before it could
    rule (rounds 0, approved at the head, a review-only author)."""

    def state(self, reviews, author="fixer", marker_by="shadow", rounds=1):
        from diaktoros import gh
        from diaktoros.run_supervisor import pr_facts
        marker = self.mark_escalated(by=marker_by, status="awaiting-adjudication")
        marker["rounds"] = rounds
        self.st.breach.parent.mkdir(parents=True, exist_ok=True)
        state_mod._atomic_write(self.st.breach, {f"{fg.REPO}#7": marker})
        pr = {**fg.LIVE, "head": {"sha": fg.HEAD, "ref": "fix-7"}, "user": {"login": author}}
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "seat": "adjudicator",
               "turn_key": f"breach:{rounds}", "id": "r1", "created": time.time()}
        loop = {**self.loop, "review_only": ["boss"]}
        with mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "reviews", return_value=list(reviews)), \
                mock.patch.object(pr_facts, "effective_reviews",
                                  side_effect=lambda loop, row, reviews, db=None: reviews):
            return pr_facts.adjudication_state(loop, row)[0]

    def test_a_shadow_escalation_on_an_approved_head_is_eligible(self):
        self.assertEqual(self.state(APPROVED), "ok")
        self.assertEqual(self.state(APPROVED, author="boss"), "ok")     # review-only author

    def test_other_escalations_keep_their_rules(self):
        changes = [{**APPROVED[0], "state": "CHANGES_REQUESTED"}]
        self.assertEqual(self.state(APPROVED, marker_by="dispute"), "superseded")
        self.assertEqual(self.state(changes, marker_by="dispute"), "ok")
        self.assertEqual(self.state(changes), "superseded")      # the approval is gone: moot
        self.assertEqual(self.state(APPROVED, author="boss", marker_by="dispute"), "superseded")
        self.assertEqual(self.state(APPROVED, rounds=0), "superseded")

    def test_the_trigger_and_the_claim_agree_end_to_end(self):
        # The trigger's real breach marker, then the real claim check on it.
        from diaktoros import gh
        self.shadow("REQUEST_CHANGES")
        with mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate, "wake_adjudicator", return_value=True), \
                mock.patch.object(gate.observer, "notify"):
            self.assertEqual(gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD,
                                                            APPROVED, db=self.db), "new")
        marker = self.st.breach_get(7)
        from diaktoros.run_supervisor import pr_facts
        pr = {**fg.LIVE, "head": {"sha": fg.HEAD, "ref": "fix-7"}}
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "seat": "adjudicator",
               "turn_key": f"breach:{marker['rounds']}", "id": "r1", "created": time.time()}
        with mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "reviews", return_value=list(APPROVED)), \
                mock.patch.object(pr_facts, "effective_reviews",
                                  side_effect=lambda loop, row, reviews, db=None: reviews):
            self.assertEqual(pr_facts.adjudication_state(self.loop, row)[0], "ok")


    def test_a_review_only_authors_head_goes_for_a_ruling(self):
        # breach()'s own live-head check, not just the claim's: a review-only PR's shadow
        # escalation is written and woken, while other escalations stay the fixer's.
        from diaktoros import gh
        self.shadow("REQUEST_CHANGES")
        loop = {**self.loop, "review_only": ["boss"]}
        live = {**fg.LIVE, "user": {"login": "Boss"}}
        with mock.patch.object(gh, "pr", return_value=live), \
                mock.patch.object(gate, "wake_adjudicator", return_value=True) as wake, \
                mock.patch.object(gate.observer, "notify"):
            self.assertEqual(gate.breach(loop, self.st, 7, fg.HEAD, 1, "r",
                                         escalated={"by": "dispute"}), "stale")
            self.assertEqual(gate.shadows.shadow_escalation(loop, self.st, 7, fg.HEAD, APPROVED,
                                                    db=self.db), "new")
        wake.assert_called_once()
        self.assertEqual(self.st.breach_get(7)["status"], "awaiting-adjudication")


class Again(Base):
    """#1111 (review on #1103): after the ruling, a newer shadow dissent at the same head goes
    for its own ruling, as the next round, instead of waiting on one nothing would request."""

    def escalate(self):
        from diaktoros import gh
        with mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate.observer, "notify"), \
                mock.patch.object(gate, "wake_adjudicator", return_value=True) as wake:
            outcome = gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD, APPROVED,
                                                     db=self.db)
        return outcome, [c.args[3] for c in wake.call_args_list]

    def claim(self, rounds):
        from diaktoros import gh
        from diaktoros.run_supervisor import pr_facts
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "seat": "adjudicator",
               "turn_key": f"breach:{rounds}", "id": "r1", "created": time.time()}
        pr = {**fg.LIVE, "head": {"sha": fg.HEAD, "ref": "fix-7"}}
        with mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "reviews", return_value=list(APPROVED)), \
                mock.patch.object(pr_facts, "effective_reviews",
                                  side_effect=lambda loop, row, reviews, db=None: reviews):
            return pr_facts.adjudication_state(self.loop, row)[0]

    def test_a_dissent_after_the_ruling_goes_for_the_next_one(self):
        self.shadow("REQUEST_CHANGES")
        self.assertEqual(self.escalate(), ("new", [1]))
        self.assertIsNotNone(self.st.breach_start(7, fg.HEAD, 1))   # the adjudicator's turn
        self.ruled("ACCEPT")                                        # turn key breach:1
        self.assertEqual(self.escalate(), ("already", []))          # no newer dissent
        self.assertEqual(gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db,
                                          marker=self.st.breach_get(7))[0], "")
        self.shadow("REQUEST_CHANGES")                              # a re-review dissents
        self.assertEqual(self.escalate(), ("new", [2]))
        marker = self.st.breach_get(7)
        self.assertEqual((marker["rounds"], marker["status"]), (2, "awaiting-adjudication"))
        self.assertIn("again", marker["reason"])
        self.assertEqual(self.claim(2), "ok")                       # its own turn is claimable
        self.assertEqual(self.claim(1), "superseded")
        self.assertEqual(self.escalate(), ("already", []))          # once per dissent
        self.assertIn("waiting for its ruling",
                      gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db, marker=marker)[0])

    def test_a_ruling_still_out_is_not_doubled(self):
        self.shadow("REQUEST_CHANGES")
        self.escalate()
        self.st.breach_start(7, fg.HEAD, 1)
        self.shadow("REQUEST_CHANGES")              # lands while the first ruling is out
        self.assertEqual(self.escalate(), ("already", []))
        self.assertEqual(self.st.breach_get(7)["rounds"], 1)

class Retry(Base):
    """A failed adjudicator wake is retried by the next check (#1103's shadow review): the
    sweep's delivery retry skips approved heads, and every shadow escalation is at one."""

    def test_a_failed_wake_is_sent_again(self):
        from diaktoros import gh
        self.shadow("REQUEST_CHANGES")
        with mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate.observer, "notify"):
            with mock.patch.object(gate, "wake_adjudicator", return_value=False):
                self.assertEqual(gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD,
                                                        APPROVED, db=self.db), "new")
            self.assertEqual(self.st.breach_get(7)["status"], "delivery-pending")
            with mock.patch.object(gate, "wake_adjudicator", return_value=True) as wake:
                self.assertEqual(gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD,
                                                        APPROVED, db=self.db), "retry")
                self.assertEqual(gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD,
                                                        APPROVED, db=self.db), "already")
        wake.assert_called_once()
        self.assertEqual(self.st.breach_get(7)["status"], "awaiting-adjudication")

    def test_another_escalations_pending_wake_is_left_to_its_own_retry(self):
        self.shadow("REQUEST_CHANGES")
        self.mark_escalated(by="dispute", status="delivery-pending")
        with mock.patch.object(gate, "breach") as breach:
            self.assertEqual(gate.shadows.shadow_escalation(self.loop, self.st, 7, fg.HEAD,
                                                            APPROVED, db=self.db), "already")
        breach.assert_not_called()

class Explain(Base):
    def report(self):
        facts = {"pr": fg.LIVE, "reviews": APPROVED, "armed": True, "read_at": 0,
                 "shadow_hold": ("", "")}
        return explain.explain(self.loop, self.st, 7, facts)

    def test_an_overruled_shadow_escalation_reads_as_approved(self):
        self.mark_escalated()
        with mock.patch.object(explain, "_ruled", return_value="ACCEPT"):
            report = self.report()
        self.assertFalse(any(b.startswith(("ruled:", "escalated:")) for b in report["blockers"]),
                         report["blockers"])
        self.assertIn("a human merges it", report["next"]["action"])

    def test_a_disputes_accept_still_leaves_the_decision_to_the_operator(self):
        self.mark_escalated(by="dispute")
        with mock.patch.object(explain, "_ruled", return_value="ACCEPT"):
            report = self.report()
        self.assertTrue(any(b.startswith("ruled:") for b in report["blockers"]), report["blockers"])


class Ready(Base):
    def test_ready_does_not_park_an_overruled_shadow_escalation(self):
        from diaktoros import ready
        self.mark_escalated()
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", "")), \
                mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            with mock.patch.object(gate.shadows, "shadow_overruled", return_value=False):
                parked = ready.assess(self.loop, self.st, pr, APPROVED, None, None)
            with mock.patch.object(gate.shadows, "shadow_overruled", return_value=True):
                free = ready.assess(self.loop, self.st, pr, APPROVED, None, None)
        self.assertIn("escalated: parked awaiting adjudication", parked)
        self.assertNotIn("escalated: parked awaiting adjudication", free)


class Prompt(Base):
    def test_the_ruling_prompt_says_the_head_is_approved_and_carries_the_shadow_review(self):
        self.shadow("REQUEST_CHANGES", body="F1: gate.py:187: uncertain holds forever")
        situation = turn_prompts.adjudication_situation({"escalated": {"by": "shadow"}})
        self.assertIn("**approved** this head", situation)
        self.assertNotIn("none an approval", situation)
        self.assertIn("budget is spent", turn_prompts.adjudication_situation({}))
        self.assertIn("pushed nothing", turn_prompts.adjudication_situation(
            {"escalated": {"by": "dispute"}}))
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD}
        text = turn_prompts.shadow_review_section(self.loop, row)
        self.assertIn("## Second review", text)
        self.assertIn("deepseek-x", text)
        self.assertIn("F1: gate.py:187: uncertain holds forever", text)


class Wiring(Base):
    def test_the_adjudicators_prompt_includes_the_shadow_review(self):
        from diaktoros import ci, gh, issue_facts
        from diaktoros.run_supervisor import pr_facts
        self.shadow("REQUEST_CHANGES", body="F1: gate.py:187: uncertain holds forever")
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "seat": "adjudicator"}
        marker = self.mark_escalated()
        with mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(ci, "read", return_value=None), \
                mock.patch.object(ci, "section", return_value=""), \
                mock.patch.object(pr_facts, "pr_record", return_value="RECORD"):
            text = turn_prompts.isolated_prompt(self.loop, row, list(APPROVED), marker=marker)
            plain = turn_prompts.isolated_prompt(self.loop, row, list(APPROVED),
                                                 marker={**marker, "escalated": {"by": "dispute"}})
        self.assertIn("**approved** this head", text)
        self.assertIn("F1: gate.py:187: uncertain holds forever", text)
        self.assertNotIn("## Second review", plain)

    def test_the_escalation_notice_names_the_shadow(self):
        from diaktoros import gh
        with mock.patch.object(gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate, "wake_adjudicator", return_value=True), \
                mock.patch.object(gate.observer, "notify") as notify:
            outcome = gate.breach(self.loop, self.st, 7, fg.HEAD, 0, "r",
                                  escalated={"by": gate.SHADOW_ESCALATION, "at": "now",
                                             "reason": "r"})
        self.assertEqual(outcome, "new")
        self.assertIn("shadow review requested changes", notify.call_args.kwargs["outcome"])


class CallSites(Base):
    """Both places that run the check: the shadow's finish and the watchdog sweep."""

    def sweep(self):
        from diaktoros import gh, pr_hold
        from scripts import watchdog
        with mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(gate, "hooks_armed", return_value=True), \
             mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(gh, "open_prs", return_value=[fg.LIVE]), \
             mock.patch.object(gh, "pr", return_value=fg.LIVE), \
             mock.patch.object(gh, "reviews", return_value=list(APPROVED)), \
             mock.patch.object(pr_hold, "read", return_value=(None, "")), \
             mock.patch.object(watchdog, "retry_pending_breaches"), \
             mock.patch.object(watchdog.routes, "fire"), \
             mock.patch.object(watchdog.observer, "notify"), \
             mock.patch.object(watchdog.observer, "retry", return_value=0), \
             mock.patch.object(watchdog.observer, "flush"):
            watchdog.sweep_loop(self.loop, self.st)

    def test_the_sweep_checks_an_approved_head(self):
        calls = []
        with mock.patch.object(gate.shadows, "shadow_escalation",
                               side_effect=lambda *a, **k: calls.append(a[2:4]) or "new"):
            self.sweep()                                      # first sweep: snapshot only
            self.sweep()
        self.assertIn((7, fg.HEAD), calls)

    def test_the_sweep_sends_a_stale_approval_nowhere(self):
        # #1117, through the enforcing entry point: the sweep reads the finding the last sweep
        # left in the watch file. The same sweep sends the head when the approval stands.
        self.shadow("REQUEST_CHANGES")
        with mock.patch.object(gate, "breach", return_value="new") as breach:
            self.sweep()                                      # first sweep: snapshot only
            self.sweep()
            self.assertIn((7, fg.HEAD), [c.args[2:4] for c in breach.call_args_list])
            breach.reset_mock()
            self.st.breach.unlink(missing_ok=True)
            watch = self.st.watch()
            watch[stale_approval.KEY] = {"7": {"head": fg.HEAD, "why": "tests is red", "at": 1.0}}
            self.st.watch_save(watch)
            with mock.patch.object(stale_approval, "sweep"):  # keep the finding for this sweep
                self.sweep()
            breach.assert_not_called()

    def test_the_shadows_finish_checks_once_its_review_is_recorded(self):
        import test_shadow as ts
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        with mock.patch.object(run_supervisor.Supervisor, "_shadow_escalation") as hook:
            turn.run_shadow([{"verdict": "REQUEST_CHANGES", "body": "F1: a.py:1: x",
                              "authorized": True, "denial": ""}])
        hook.assert_called_once()
        with mock.patch.object(run_supervisor.Supervisor, "_shadow_escalation") as hook:
            turn.setUp()
            turn.run_shadow([], rc=1)                         # nothing recorded: no check
        hook.assert_not_called()


    def test_the_shadows_finish_refreshes_the_merge_check(self):
        import test_shadow as ts
        from diaktoros import merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        with mock.patch.object(run_supervisor.Supervisor, "_shadow_escalation"), \
                mock.patch.object(merge_check, "refresh_quietly") as refresh:
            turn.run_shadow([{"verdict": "REQUEST_CHANGES", "body": "F1: a.py:1: x",
                              "authorized": True, "denial": ""}])
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[1], 8)               # the shadowed PR

    def test_a_shadow_that_fails_without_a_submission_refreshes_the_merge_check(self):
        # #1786: a failed shadow (model error, timeout) can no longer arrive, so the check that
        # says "waiting on the shadow review" is refreshed at once, not at the next sweep.
        import test_shadow as ts
        from diaktoros import merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        with mock.patch.object(merge_check, "refresh_quietly") as refresh:
            _, row = turn.run_shadow([], rc=1)
        self.assertEqual(row["state"], "failed", row)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[1], 8)               # only the shadow's own PR

    def test_a_shadow_held_for_ci_does_not_refresh_the_merge_check(self):
        # Still open (waiting): the ledger reads the same as before, so nothing to refresh.
        import test_shadow as ts
        from diaktoros import ci, merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        with mock.patch.object(merge_check, "refresh_quietly") as refresh:
            _, row = turn.run_shadow([], checks=ci.CIState(pending=["tests"]))
        self.assertEqual(row["state"], "waiting", row)
        refresh.assert_not_called()

    def test_a_shadow_cancelled_after_its_launch_step_refreshes_the_merge_check(self):
        # #1786: red CI retires the shadow in the turn (cancelled, before any launch).
        import test_shadow as ts
        from diaktoros import ci, merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        with mock.patch.object(merge_check, "refresh_quietly") as refresh:
            _, row = turn.run_shadow([], checks=ci.CIState(failed=["tests"]))
        self.assertEqual(row["state"], "cancelled", row)
        refresh.assert_called_once()

    def test_a_shadow_cancelled_at_its_claim_refreshes_the_merge_check(self):
        # #1786: the claim retires a shadow whose head moved or whose PR closed.
        import test_shadow as ts
        from diaktoros import gh, merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        sup = turn.queue_shadow()
        # Its reviewer turn is done (#753 refreshes the check for a reviewer's claim too).
        turn.reviewer_is(sup, ("confirmed", "APPROVED"), "succeeded")
        closed = {"number": 8, "state": "closed", "draft": False,
                  "head": {"sha": ts.HEAD, "ref": "fix-8"}}
        with mock.patch.object(ts.config, "by_repo", return_value=turn.loop), \
                mock.patch.object(gh, "api", return_value=closed), \
                mock.patch.object(merge_check, "refresh_quietly") as refresh:
            self.assertIsNone(sup._claim())
        row = sup.get(f"acme/widgets:8:{ts.HEAD}:shadow")
        self.assertEqual(row["state"], "cancelled", row)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[1], 8)

    def _claim_with_unreadable_pr(self, retries):
        """A queued shadow with ``retries`` behind it whose claim-time PR read fails; returns
        its row after the claim and the refresh mock."""
        import sqlite3
        from contextlib import closing
        import test_shadow as ts
        from diaktoros import gh, merge_check
        turn = ts.ProductionTurn("run")
        turn.setUp()
        self.addCleanup(turn.doCleanups)
        sup = turn.queue_shadow()
        turn.reviewer_is(sup, ("confirmed", "APPROVED"), "succeeded")     # as above (#753)
        delivery = f"acme/widgets:8:{ts.HEAD}:shadow"
        with closing(sqlite3.connect(sup.db)) as con, con:
            con.execute("UPDATE runs SET retries=? WHERE delivery=?", (retries, delivery))
        with mock.patch.object(ts.config, "by_repo", return_value=turn.loop), \
                mock.patch.object(gh, "api", return_value=None), \
                mock.patch.object(merge_check, "refresh_quietly") as refresh:
            self.assertIsNone(sup._claim())
        return sup.get(delivery), refresh

    def test_a_shadow_whose_claim_read_fails_for_good_refreshes_the_merge_check(self):
        # #1786: the retry limit ends the shadow at its claim; the check stops waiting for it.
        from diaktoros import run_supervisor
        row, refresh = self._claim_with_unreadable_pr(run_supervisor.MAX_RETRIES - 1)
        self.assertEqual(row["state"], "failed", row)
        refresh.assert_called_once()
        self.assertEqual(refresh.call_args.args[1], 8)               # only the shadow's own PR

    def test_a_shadow_whose_claim_read_is_backed_off_does_not_refresh_the_merge_check(self):
        # Still open (waiting to retry): the ledger reads the same, so nothing to refresh.
        row, refresh = self._claim_with_unreadable_pr(0)
        self.assertEqual(row["state"], "waiting", row)
        refresh.assert_not_called()

if __name__ == "__main__":
    unittest.main()
