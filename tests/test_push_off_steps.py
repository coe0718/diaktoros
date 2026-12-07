"""With unattended fixer pushes off, ``explain`` tells three states apart (#1506).

1. A queued push-off hold: enabling pushes, then the sweep or a drain, starts the run.
2. A fixer turn that already started (a lock, an in-flight mark, a ledger turn): it cannot
   publish. The worker cancels it before launch, or the broker refuses its push. Once pushes are
   on, a turn with a run in the ledger that ``retry`` offers is re-armed by ``hermes dk retry``;
   a lock or in-flight mark with no run behind it has nothing to retry, so the changes-requested
   review is re-delivered to the fixer gate (or ``hermes dk escalate`` at a spent cap). At a spent
   cap too: it is no "the fixer pushes a fix".
3. No work order at all: nothing starts one by itself, so after enabling the verdict is
   re-delivered to the fixer gate.

A queue entry the gate declined (a terminal turn) is no push-off hold: the drain leaves it. When
``retry`` offers a run at the head (a failed or policy-cancelled one), ``hermes dk retry`` re-arms
it; otherwise ``retry`` has nothing to re-arm and the fix is by hand. Each state is run through
the sweep or the drain after enabling.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, explain, gate, run_supervisor  # noqa: E402
from diaktoros import watch_mode  # noqa: E402

PUSHES_A_FIX = "the fixer pushes a fix"


class Steps(fg.Base):
    def report(self, held=None, inflight_fix=False, queued="", verdicts=1, seat="fixer", parked=False):
        local = {"held": held or {}, "queued_seat": seat if queued else "",
                 "queued_reason": queued, "inflight_review": False, "inflight_fix": inflight_fix,
                 "marker": {}, "parked": parked, "delivery_status": "",
                 "capacity": {"reviewer": (0, 1), "fixer": (0, 1)}, "stale_queues": [],
                 "seat": "", "queue": "", "inflight": "", "escalation": "", "sweep": ""}
        self.loop["adjudicator"] = {"route": "one-breach"}
        with mock.patch.object(explain, "_explain_state", return_value=local):
            return explain.explain(self.loop, self.st, 7, {
                "pr": fg.LIVE, "reviews": [fg.verdict(rid) for rid in range(1, verdicts + 1)],
                "armed": True, "read_at": time.time()})

    def retry(self):
        return f"hermes dk retry --loop {self.loop['id']} --pr 7 --seat fixer"


class PushOff(Steps):
    def test_a_started_fixer_turn_cannot_publish_and_names_what_re_arms_it(self):
        self.set_push(False)
        held = {"fixer": {"head": fg.HEAD, "at": time.time()}}
        queued = mock.patch.object(run_supervisor.views, "turn_state", side_effect=lambda db, repo, pr,
                                   head, seat: "pending" if seat == "fixer" else None)
        redeliver = "re-deliver the changes-requested review event for head aaaaaaa to the fixer gate"
        # #1510 review F4: a lock or a mark with no run in the ledger has nothing for retry to
        # re-arm; a fresh delivery is the recovery there, the retry only for a ledgered run.
        for name, kw, ledger, recovery in (("held", {"held": held}, None, redeliver),
                                           ("in flight", {"inflight_fix": True}, None, redeliver),
                                           ("in the ledger", {}, queued, self.retry())):
            with self.subTest(name), ledger or contextlib.nullcontext():
                report = self.report(**kw)
                step = report["next"]
                self.assertEqual(step["kind"], "operator")
                self.assertNotIn(PUSHES_A_FIX, step["action"])
                self.assertIn(config.fixer_push_enable_command(self.loop), step["action"])
                self.assertIn(recovery, step["action"])
                self.assertNotIn(self.retry() if recovery == redeliver else redeliver, step["action"])
                self.assertNotIn("starts the fix run", step["action"])   # the sweep drains a queue
                self.assertTrue(any("cannot publish" in b for b in report["blockers"]), report)
                self.assertFalse([b for b in report["blockers"] if "starts no fixer turn" in b])

    def test_at_the_spent_cap_a_started_turn_is_no_promised_push(self):
        self.set_push(False)
        with mock.patch.object(run_supervisor.views, "turn_state", side_effect=lambda db, repo, pr,
                               head, seat: "running" if seat == "fixer" else None):
            report = self.report(inflight_fix=True, verdicts=3)
        self.assertEqual(report["next"]["kind"], "operator")
        self.assertNotIn(PUSHES_A_FIX, report["next"]["action"])
        self.assertIn(self.retry(), report["next"]["action"])
        self.assertIn("with the cap spent, its push then goes for a ruling", report["next"]["action"])
        self.assertTrue(any("cannot publish" in b for b in report["blockers"]), report)
        # No run behind the mark: nothing to retry, and the cap verdict is no work order (#1494),
        # so escalate is the step once pushes are on, never a re-delivery (#1510 review F4).
        bare = self.report(inflight_fix=True, verdicts=3)["next"]["action"]
        self.assertNotIn(self.retry(), bare)
        self.assertNotIn("re-deliver", bare)
        self.assertIn(f"hermes dk escalate --loop {self.loop['id']} --pr 7", bare)
        self.set_push(True)                                   # pushes on: the push is next again
        self.assertEqual(self.report(inflight_fix=True, verdicts=3)["next"]["kind"], "fixer-push")

    def test_a_queued_hold_is_started_by_the_sweep_or_a_drain(self):
        self.set_push(False)
        step = self.report(queued=config.fixer_push_hold_reason(self.loop))["next"]
        self.assertEqual(step["kind"], "operator")
        self.assertIn("the next watchdog sweep (or `hermes dk drain", step["action"])
        self.assertNotIn(self.retry(), step["action"])

    def test_a_capacity_queued_fixer_entry_is_no_push_off_hold(self):
        # Shadow on #1510: every fixer queue entry got the hold's "the next sweep or drain starts
        # it"; only a FIXER_PUSH_HOLD entry does. A capacity entry waits for a slot as well.
        self.set_push(False)
        step = self.report(queued="waiting for a slot")["next"]
        self.assertEqual(step["kind"], "operator")
        self.assertNotIn("then starts the fix run", step["action"])
        self.assertIn("when a fixer slot frees", step["action"])
        self.assertIn("waiting for a slot", step["action"])
        self.assertIn(config.fixer_push_enable_command(self.loop), step["action"])

    def test_no_work_order_is_re_delivered_after_enabling(self):
        self.set_push(False)
        report = self.report()
        step = report["next"]
        self.assertEqual(step["kind"], "operator")
        self.assertIn("no fixer work order", step["action"])
        self.assertIn("re-deliver the changes-requested review event for head aaaaaaa", step["action"])
        self.assertNotIn("starts the fix run", step["action"])
        self.assertTrue(any("starts no fixer turn" in b for b in report["blockers"]))


class AfterEnabling(Steps):
    """What really happens once pushes are back on, for the states explain names (#1510 review:
    a started turn and a declined one are each run through the sweep or the drain)."""

    production = fg.SupervisorAdmission.production

    def sweep(self, verdicts=1):
        with mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(gate, "hooks_armed", return_value=True), \
             mock.patch.object(fg.watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(fg.gh, "open_prs", return_value=[fg.LIVE]), \
             mock.patch.object(fg.gh, "reviews",
                               return_value=[fg.verdict(rid) for rid in range(1, verdicts + 1)]), \
             mock.patch.object(fg.watchdog, "retry_pending_breaches"), \
             mock.patch.object(fg.watchdog.routes, "fire") as fire, \
             mock.patch.object(gate, "breach") as breach, \
             mock.patch.object(fg.watchdog.observer, "notify") as notify, \
             mock.patch.object(fg.watchdog.observer, "retry", return_value=0), \
             mock.patch.object(fg.watchdog.observer, "flush"):
            fg.watchdog.sweep_loop(self.loop, self.st)
        return fire, breach, notify

    def started_turn(self, verdicts):
        """An admitted fixer turn, then pushes off: explain names the retry, the claim cancels
        it, and once pushes are on the sweep re-delivers nothing; the retry re-arms it."""
        self.set_push(True)
        sup = self.production()
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("run", fg.REPO, 7, fg.HEAD, "fixer", require_push_admission=True)
        self.set_push(False)
        step = self.report(verdicts=verdicts)["next"]          # pending in the ledger: started
        self.assertEqual(step["kind"], "operator")
        self.assertNotIn(PUSHES_A_FIX, step["action"])
        self.assertIn(self.retry(), step["action"])
        with mock.patch.object(fg.gh, "api"):
            self.assertIsNone(sup._claim())
        self.assertEqual(sup.get("run")["error"], run_supervisor.FIXER_PUSH_REVOKED)
        self.set_push(True)
        fire, breach, notify = self.sweep(verdicts)
        fire.assert_not_called()                               # no re-delivery to the fixer
        breach.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(sup.get("run")["state"], "cancelled")
        with mock.patch.object(sup, "_spawn"):
            sup.retry(sup.get("run")["id"])
        self.assertEqual(sup.get("run")["state"], "pending")

    def test_below_the_cap_a_started_turn_needs_the_retry(self):
        self.started_turn(1)

    def test_at_the_spent_cap_a_started_turn_needs_the_retry_too(self):
        self.started_turn(3)

    def test_a_lock_or_mark_with_no_run_is_recovered_by_a_fresh_delivery_not_retry(self):
        # #1510 review F4, after enabling: retry has nothing, the sweep delivers nothing, and the
        # re-delivered verdict is what the fixer gate admits.
        from diaktoros import retry_action
        sup = self.production()                                # a ledger with no run at all
        for kw in ({"held": {"fixer": {"head": fg.HEAD, "at": time.time()}}}, {"inflight_fix": True}):
            self.set_push(False)
            step = self.report(**kw)["next"]
            self.assertNotIn(self.retry(), step["action"])
            self.assertIn("re-deliver the changes-requested review event", step["action"])
        self.set_push(True)
        with sup._connect() as con:
            self.assertIn("no isolated run on record", retry_action.plan(con, fg.REPO, 7, "fixer")["message"])
        fire, _, _ = self.sweep()
        fire.assert_not_called()
        enqueue, _ = fg.GateHold.run_gate(self)                 # the re-delivered verdict starts it
        enqueue.assert_called_once()

    def test_an_ended_turn_names_a_re_delivery_only_when_intake_re_arms_it(self):
        # Shadow on #1510: an uncertain turn was sent a re-delivery the ledger refuses. #1514
        # review: a pre-write failure, and a superseded cancellation, are re-armed by a redelivery
        # though retry offers the second nothing; the rules differ, so each is read on its own and
        # checked here against the real ``submit``.
        refused = "a redelivered verdict is a duplicate the ledger refuses"
        redeliver = "re-deliver the changes-requested review event for head aaaaaaa"
        cases = (("uncertain", "", False, False),
                 ("failed", "", True, True),
                 ("cancelled", run_supervisor.FIXER_NOT_ADMITTED, False, True),
                 ("cancelled", "fixer verdict superseded", True, False),
                 ("succeeded", "", False, False))
        for state, error, rearmed, retried in cases:
            with self.subTest(state=state, error=error):
                sup, _ = self.ledgered(state, error)
                self.set_push(False)
                report = self.report()
                action = report["next"]["action"]
                self.assertEqual(redeliver in action, rearmed, action)
                self.assertEqual(refused in action, not rearmed, action)
                self.assertEqual(self.retry() in action, retried, action)
                self.assertNotIn("no run", action)
                if state == "uncertain":
                    self.assertIn("reconcile it first", action)
                # Shadow on 2ef4ac8: the blocker beside it said the verdict "starts no fixer turn".
                self.assertFalse([b for b in report["blockers"] if "starts no fixer turn" in b])
                ended = [b for b in report["blockers"] if f"is {state} with no fix pushed" in b]
                self.assertEqual(len(ended), 1, report["blockers"])
                self.assertEqual(refused in ended[0], not rearmed and not retried, ended[0])
                self.set_push(True)
                with mock.patch.object(sup, "_spawn"):
                    outcome = sup.submit("again", fg.REPO, 7, fg.HEAD, "fixer")
                self.assertEqual(outcome == "rearmed", rearmed, outcome)   # the rule explain read
                with sup._connect() as con:
                    con.execute("DELETE FROM runs")

    def test_an_ended_turn_names_unstick_only_when_retry_re_arms_it(self):
        # Review of #2760, F5: "unstick re-arms it" was said of a turn retry refuses.
        for state, error, offered in (("failed", "", True),
                                      ("cancelled", "fixer verdict superseded", False),
                                      ("succeeded", "", False)):
            with self.subTest(state=state):
                sup, _ = self.ledgered(state, error)
                self.set_push(True)
                ended = [b for b in self.report()["blockers"]
                         if f"is {state} with no fix pushed" in b]
                self.assertEqual(len(ended), 1, ended)
                self.assertEqual("hermes dk unstick" in ended[0], offered, ended[0])
                # #2025: and a maintainer's comment re-arms exactly what unstick would.
                self.assertEqual("a maintainer's comment on the PR re-arms it" in ended[0],
                                 offered, ended[0])
                self.assertEqual("nothing restarts it by itself" in ended[0], not offered,
                                 ended[0])
                with sup._connect() as con:
                    con.execute("DELETE FROM runs")

    def test_with_pushes_on_an_ended_turn_is_no_run_that_did_not_start(self):
        # #2077: below the cap with pushes on, a failed or cancelled fixer turn at the head got
        # "the fixer gate did not start one" and a step to re-deliver "after checking why its run
        # did not start". The gate did start it; the step is the ledger's own recovery.
        redeliver = "re-deliver the changes-requested review event for head aaaaaaa"
        for state, error, rearmed in (("failed", "", True),
                                      ("cancelled", run_supervisor.OPERATOR_CANCEL, False)):
            with self.subTest(state=state):
                sup, _ = self.ledgered(state, error)
                self.set_push(True)
                report = self.report()
                step = report["next"]
                self.assertEqual(step["kind"], "fixer-retry", step)
                self.assertNotIn("did not start", step["action"])
                self.assertIn(f"the fixer turn at head aaaaaaa is {state} with no fix pushed",
                              step["action"])
                self.assertIn(self.retry(), step["action"])      # the plan offers both rows
                self.assertEqual(redeliver in step["action"], rearmed, step["action"])
                self.assertFalse([b for b in report["blockers"] if "did not start" in b],
                                 report["blockers"])
                self.assertTrue([b for b in report["blockers"]
                                 if f"is {state} with no fix pushed" in b], report["blockers"])
                with mock.patch.object(sup, "_spawn"):       # the rule the step read: submit's
                    outcome = sup.submit("again", fg.REPO, 7, fg.HEAD, "fixer")
                self.assertEqual(outcome == "rearmed", rearmed, outcome)
                with sup._connect() as con:
                    con.execute("DELETE FROM runs")

    def two_rows(self, gate_state, other_key, other_state):
        """A fixer row of another turn at this head (``other_key``), newer than the gate's verdict
        turn (``gate_state``; None for no verdict turn at all) — the shape of #1615 and #1659."""
        sup = self.production()
        with mock.patch.object(sup, "_spawn"):
            if gate_state:
                sup.enqueue("run", fg.REPO, 7, fg.HEAD, "fixer")
            sup.enqueue("other", fg.REPO, 7, fg.HEAD, "fixer", turn_key=other_key)
        with sup._connect() as con:
            con.execute("UPDATE runs SET state=?, error='', push_admitted=1, updated=1 "
                        "WHERE turn_key=''", (gate_state or "",))
            con.execute("UPDATE runs SET state=?, error='', push_admitted=1, updated=2 "
                        "WHERE turn_key=?", (other_state, other_key))
        return sup

    def test_a_redelivery_is_named_by_the_verdict_turn_it_is_decided_on(self):
        # #1615: a failed verdict turn and a newer uncertain shadow-fix turn at one head. The step
        # showed the shadow turn's state and promised a redelivery re-arms "the turn", dropping
        # the reconcile caution; the real ``submit`` re-arms the verdict turn, not that one.
        sup = self.two_rows("failed", f"{run_supervisor.SHADOW_FIX_KEY}1", "uncertain")
        self.set_push(False)
        report = self.report()
        action = report["next"]["action"]
        self.assertIn("the shadow-fix fixer turn at head aaaaaaa is uncertain", action)
        self.assertIn("re-arms the verdict turn (failed), not the shadow-fix fixer turn", action)
        self.assertNotIn("the ledger re-arms the turn for it", action)
        self.assertIn("for the shadow-fix fixer turn: reconcile it first", action)
        ended = [b for b in report["blockers"] if "is uncertain with no fix pushed" in b]
        self.assertEqual(len(ended), 1, report["blockers"])
        self.assertIn("the shadow-fix fixer turn at head aaaaaaa", ended[0])
        self.assertIn("re-arms the verdict turn (failed) once the loop opts in, not the "
                      "shadow-fix fixer turn", ended[0])
        self.set_push(True)
        with mock.patch.object(sup, "_spawn"):
            self.assertEqual(sup.submit("again", fg.REPO, 7, fg.HEAD, "fixer"), "rearmed")
        with sup._connect() as con:                 # the shadow-fix turn is left as it was
            self.assertEqual(con.execute("SELECT state FROM runs WHERE turn_key=?", (
                f"{run_supervisor.SHADOW_FIX_KEY}1",)).fetchone()[0], "uncertain")

    def test_a_redelivery_with_no_verdict_turn_starts_a_fresh_one(self):
        # #1659 (folded into #1615): only a CI-fix row at the head. explain said a redelivered
        # verdict "is a duplicate the ledger refuses"; the real ``submit`` enqueues a fresh turn.
        sup = self.two_rows(None, "cifix:1", "uncertain")
        self.set_push(False)
        report = self.report()
        action = report["next"]["action"]
        self.assertNotIn("duplicate the ledger refuses", action)
        self.assertIn("the CI-fix fixer turn at head aaaaaaa is uncertain", action)
        self.assertIn("re-deliver the changes-requested review event for head aaaaaaa", action)
        self.assertIn("starts a fresh verdict turn (none is at this head yet); the CI-fix fixer "
                      "turn is not re-armed", action)
        self.assertIn("for the CI-fix fixer turn: reconcile it first", action)
        ended = [b for b in report["blockers"] if "is uncertain with no fix pushed" in b]
        self.assertEqual(len(ended), 1, report["blockers"])
        self.assertNotIn("duplicate the ledger refuses", ended[0])
        self.assertIn("starts a fresh verdict turn once the loop opts in", ended[0])
        self.set_push(True)
        with mock.patch.object(sup, "_spawn"):
            self.assertEqual(sup.submit("again", fg.REPO, 7, fg.HEAD, "fixer"), "enqueued")

    def test_a_pending_verdict_turn_is_no_refused_redelivery(self):
        # #2437: a pending verdict turn beside a newer failed shadow-fix turn. The step said a
        # redelivered verdict "is a duplicate the ledger refuses"; the real ``submit`` answers
        # ``pending`` and wakes a worker for it.
        sup = self.two_rows("pending", f"{run_supervisor.SHADOW_FIX_KEY}1", "failed")
        self.set_push(False)
        report = self.report()
        ended = [b for b in report["blockers"] if "is failed with no fix pushed" in b]
        self.assertEqual(len(ended), 1, report["blockers"])
        for text in (report["next"]["action"], ended[0]):
            self.assertNotIn("duplicate the ledger refuses", text)
        self.assertIn("a redelivered verdict re-arms nothing: the verdict turn at this head is "
                      "already pending, and submit only wakes a worker for it (the shadow-fix "
                      "fixer turn is not it)", report["next"]["action"])
        self.set_push(True)
        with mock.patch.object(sup, "_spawn") as spawn:
            self.assertEqual(sup.submit("again", fg.REPO, 7, fg.HEAD, "fixer"), "pending")
        spawn.assert_called_once()

    def test_at_the_spent_cap_a_redelivery_starts_no_fix_rather_than_being_refused(self):
        # #2439: at the spent cap a failed verdict turn read "a redelivered verdict is a duplicate
        # the ledger refuses". The ledger would re-arm it, but the fixer gate never submits the
        # cap's verdict: it hands it to adjudication (#1494).
        gate_fixer = fg.gate_fixer
        self.ledgered("failed")
        self.set_push(False)
        report = self.report(verdicts=3)
        ended = [b for b in report["blockers"] if "is failed with no fix pushed" in b]
        self.assertEqual(len(ended), 1, report["blockers"])
        for text in (report["next"]["action"], ended[0]):
            self.assertNotIn("duplicate the ledger refuses", text)
        self.assertIn("a redelivered verdict starts no fix: at the spent cap the fixer gate "
                      "hands it to adjudication instead", report["next"]["action"])
        self.set_push(True)                                    # the gate, as the step says
        payload = {"action": "submitted", "repository": {"full_name": fg.REPO},
                   "pull_request": fg.LIVE, "review": fg.verdict(3) | {"state": "changes_requested"}}
        with mock.patch.object(gate_fixer.sys, "stdin", fg.io.StringIO(fg.json.dumps(payload))), \
             contextlib.redirect_stdout(fg.io.StringIO()), contextlib.redirect_stderr(fg.io.StringIO()), \
             mock.patch.object(gate_fixer.gh, "pr", return_value=fg.LIVE), \
             mock.patch.object(gate_fixer.gate, "fetch_reviews",
                               return_value=[fg.verdict(rid) for rid in (1, 2, 3)]), \
             mock.patch.object(gate_fixer.gate, "drain_seat"), \
             mock.patch.object(gate_fixer.gate, "breach", return_value="new") as breach, \
             mock.patch.object(gate, "enqueue_isolated") as enqueue, \
             mock.patch.object(gate_fixer.observer, "notify"):
            with self.assertRaises(SystemExit):
                gate_fixer.main()
        enqueue.assert_not_called()
        breach.assert_called_once()

    def shadow_beside_failed_verdict(self):
        """#2410 review: a failed verdict turn and a newer uncertain shadow-fix turn, and the
        rows the real retry plan re-arms there (the verdict turn only)."""
        from diaktoros import retry_action
        sup = self.two_rows("failed", f"{run_supervisor.SHADOW_FIX_KEY}1", "uncertain")
        with sup._connect() as con:
            plan = retry_action.plan(con, fg.REPO, 7, "fixer")
        self.assertEqual([(r["turn_key"], r["state"]) for r in plan["rearmable"]], [("", "failed")])
        return sup, plan

    def assert_retry_names_its_rows(self, sup, plan, text):
        """The retry clause names the verdict turn it re-arms and not the shown shadow-fix turn,
        and the real ``Supervisor.retry`` agrees: the verdict turn re-armed, the shadow left."""
        self.assertNotIn("re-arms it", text)
        self.assertIn("re-arms the verdict turn (failed)", text)
        self.set_push(True)                          # the step's "once the loop opts in"
        with mock.patch.object(sup, "_spawn"):
            sup.retry(plan["rearmable"][0]["id"])
        with sup._connect() as con:
            states = dict(con.execute("SELECT turn_key, state FROM runs").fetchall())
        self.assertEqual(states[""], "pending")
        self.assertEqual(states[f"{run_supervisor.SHADOW_FIX_KEY}1"], "uncertain")

    def test_a_retry_beside_another_turn_names_the_rows_it_re_arms(self):
        # #2410 review F2 (no mark): the step said the shadow-fix turn is not re-armed by the
        # redelivery, then "(or retry ... re-arms it)" — retry re-arms the verdict turn only.
        sup, plan = self.shadow_beside_failed_verdict()
        self.set_push(False)
        action = self.report()["next"]["action"]
        self.assertIn(f"(or `{self.retry()}` re-arms the verdict turn (failed), not the shadow-fix "
                      "fixer turn)", action)
        self.assert_retry_names_its_rows(sup, plan, action.split(f"(or `{self.retry()}`")[1])

    def test_a_retry_under_a_live_mark_beside_another_turn_names_the_rows_it_re_arms(self):
        # #2410 review F2 (live mark): blocker "retry re-arms it once the loop opts in" and step
        # "re-arms it now", both of the shown shadow-fix turn, which retry leaves uncertain.
        sup, plan = self.shadow_beside_failed_verdict()
        self.st.inflight(f"fix:7:{fg.HEAD}", record=True)
        self.set_push(False)
        report = self.report(inflight_fix=True)
        action = report["next"]["action"]
        self.assertIn(f"`{self.retry()}` re-arms the verdict turn (failed) now, not the shadow-fix "
                      "fixer turn — or", action)
        self.assertIn("for the shadow-fix fixer turn: reconcile it first", action)
        ended = [b for b in report["blockers"] if "is uncertain with no fix pushed" in b]
        self.assertEqual(len(ended), 1, report["blockers"])
        self.assertIn("retry re-arms the verdict turn (failed) once the loop opts in, not the "
                      "shadow-fix fixer turn", ended[0])
        self.assert_retry_names_its_rows(sup, plan, ended[0].split("— retry")[1])

    def test_a_declined_entry_beside_an_uncertain_other_turn_keeps_the_reconcile_caution(self):
        # #2410 review F1: with pushes on, the declined fixer entry's step named the recovery
        # (redelivery or retry of the verdict turn) with no reconcile caution for the uncertain
        # shadow-fix turn, which retry's own plan reports as "may have written".
        sup, plan = self.shadow_beside_failed_verdict()
        self.assertIn("may have written", " ".join(plan["blocked"].values()))
        self.set_push(True)
        declined = gate.declined_reason("fixer", "duplicate failed")
        action = self.report(queued=declined)["next"]["action"]
        self.assertIn("the gate declined the fixer turn", action)
        self.assertIn("for the shadow-fix fixer turn: reconcile it first", action)
        self.assertIn("re-arms the verdict turn (failed), not the shadow-fix fixer turn", action)
        self.assert_retry_names_its_rows(sup, plan, action.split(f"(or `{self.retry()}`")[1])

    def test_a_retry_of_another_turn_beside_an_uncertain_verdict_turn_names_it(self):
        # #2410 review F2 (inverse): the newer, shown row is the verdict turn (no key), uncertain;
        # retry's plan re-arms only an older failed shadow-fix turn. Step and blocker said retry
        # "re-arms it" (the uncertain verdict turn) and dropped the reconcile caution for it.
        from diaktoros import retry_action
        shadow = f"{run_supervisor.SHADOW_FIX_KEY}1"
        sup = self.two_rows("uncertain", shadow, "failed")
        with sup._connect() as con:              # the verdict turn is the newer row, shown
            con.execute("UPDATE runs SET updated=3 WHERE turn_key=''")
            plan = retry_action.plan(con, fg.REPO, 7, "fixer")
        self.assertEqual([(r["turn_key"], r["state"]) for r in plan["rearmable"]], [(shadow, "failed")])
        self.assertIn("may have written", " ".join(plan["blocked"].values()))
        for marked in (False, True):
            with self.subTest(marked=marked):
                if marked:
                    self.st.inflight(f"fix:7:{fg.HEAD}", record=True)
                self.set_push(False)
                report = self.report(inflight_fix=marked)
                action = report["next"]["action"]
                self.assertIn("the fixer turn at head aaaaaaa is uncertain", action)
                self.assertIn("for the verdict turn: reconcile it first", action)
                self.assertIn(f"`{self.retry()}` re-arms the shadow-fix fixer turn (failed), not "
                              "the verdict turn", action)
                self.assertNotIn("re-arms it", action)
                ended = [b for b in report["blockers"] if "is uncertain with no fix pushed" in b]
                self.assertEqual(len(ended), 1, report["blockers"])
                self.assertIn("retry re-arms the shadow-fix fixer turn (failed) once the loop opts "
                              "in, not the verdict turn", ended[0])
                self.assertNotIn("re-arms it", ended[0])
                if marked:
                    self.st.inflight_clear(f"fix:7:{fg.HEAD}")
        self.set_push(True)                      # the real retry re-arms the shadow row only
        with mock.patch.object(sup, "_spawn"):
            sup.retry(plan["rearmable"][0]["id"])
        with sup._connect() as con:
            states = dict(con.execute("SELECT turn_key, state FROM runs").fetchall())
        self.assertEqual(states, {"": "uncertain", shadow: "pending"})

    def test_a_lock_or_mark_over_an_ended_run_follows_the_ledger_not_the_mark(self):
        # #1510 review F5: a mark or lock can outlive its run (the state package keeps them until
        # cleared or expired); the started-turn step promised retry for a row retry has nothing for.
        held = {"fixer": {"head": fg.HEAD, "at": time.time()}}
        for state, kw, expect in (("succeeded", {"inflight_fix": True}, "nothing to retry — fixer succeeded"),
                                  ("uncertain", {"held": held}, "reconcile it first"),
                                  ("failed", {"inflight_fix": True}, self.retry())):
            for verdicts in (1, 3):
                with self.subTest(state=state, verdicts=verdicts):
                    sup, _ = self.ledgered(state)
                    self.set_push(False)
                    action = self.report(verdicts=verdicts, **kw)["next"]["action"]
                    self.assertIn(expect, action)
                    self.assertNotIn(PUSHES_A_FIX, action)
                    # Only a pre-write failure below the cap is re-armed by a redelivery (#1514);
                    # at the cap the fixer gate starts no fix (#1494).
                    self.assertEqual("re-deliver" in action, state == "failed" and verdicts == 1, action)
                    if state != "failed":
                        self.assertNotIn(self.retry(), action)
                    with sup._connect() as con:
                        con.execute("DELETE FROM runs")

    def test_a_live_in_flight_mark_holds_the_re_delivery_until_it_expires(self):
        # #1510 review F6/F7: the fixer gate silences a re-delivery while the head's fix mark
        # stands, so the step names the wait; with the mark gone the same delivery is enqueued.
        self.production()                                      # a ledger with no run at all
        mark = f"fix:7:{fg.HEAD}"
        self.st.inflight(mark, record=True)
        self.set_push(False)
        action = self.report(inflight_fix=True)["next"]["action"]
        self.assertIn("refuses a re-delivery while the in-flight fix mark", action)
        self.assertIn(f"ttl {self.st.minutes('inflight_ttl_min'):g}m", action)
        self.assertIn("once it has expired, re-deliver the changes-requested review event", action)
        self.assertNotIn(self.retry(), action)
        self.set_push(True)
        enqueue, _ = fg.GateHold.run_gate(self)
        enqueue.assert_not_called()                            # the mark holds the gate
        self.st.inflight_clear(mark)
        enqueue, _ = fg.GateHold.run_gate(self)
        enqueue.assert_called_once()
        # A bare lock holds nothing: the plain re-delivery, no wait named.
        self.set_push(False)
        bare = self.report(held={"fixer": {"head": fg.HEAD, "at": time.time()}})["next"]["action"]
        self.assertNotIn("in-flight fix mark", bare)
        self.assertIn("re-deliver the changes-requested review event", bare)

    def test_a_live_mark_over_an_ended_turn_holds_its_re_delivery_but_not_its_retry(self):
        # #1514 review F3: an ended turn intake re-arms was promised the redelivery at once, but
        # the gate drops it while the head's mark stands; a retry is not held by the mark.
        mark = f"fix:7:{fg.HEAD}"
        waits = "once it has expired, re-deliver the changes-requested review event"
        for state, error, retried in (("cancelled", "fixer verdict superseded", False),
                                      ("failed", "", True)):
            with self.subTest(state=state):
                sup, _ = self.ledgered(state, error)
                self.st.inflight(mark, record=True)
                self.set_push(False)
                report = self.report(inflight_fix=True)
                action = report["next"]["action"]
                self.assertIn(waits, action)
                self.assertEqual("re-arms it now — or the fixer gate refuses" in action, retried, action)
                self.assertEqual(self.retry() in action, retried, action)
                ended = [b for b in report["blockers"] if f"is {state} with no fix pushed" in b]
                self.assertIn("the in-flight fix mark expires", ended[0])
                self.assertEqual(ended[0].endswith("(a redelivered verdict waits until the in-flight "
                                                   "fix mark expires)"), retried, ended[0])
                self.set_push(True)
                enqueue, _ = fg.GateHold.run_gate(self)
                enqueue.assert_not_called()                    # the mark holds the gate
                self.st.inflight_clear(mark)
                enqueue, _ = fg.GateHold.run_gate(self)
                enqueue.assert_called_once()
                with sup._connect() as con:
                    con.execute("DELETE FROM runs")

    def test_the_sweep_starts_no_verdict_without_a_work_order(self):
        self.set_push(True)
        fire, _, _ = self.sweep()                               # no queue entry, no run
        self.assertFalse([c for c in fire.call_args_list if c.args[1] == "pull_request_review"])

    def drain(self):
        def delivered(*_args, **_kw):                          # the gate enqueues and pops it
            self.st.queue_pop("fixer", f"{fg.REPO}#7")
            return True
        with mock.patch.object(fg.watchdog.routes, "fire", side_effect=delivered) as fire, \
             mock.patch.object(fg.gh, "pr", return_value=fg.LIVE), \
             mock.patch.object(fg.gh, "reviews", return_value=[fg.verdict()]):
            return fg.watchdog.drain(self.loop, self.st, "fixer", quiet=True), fire

    def test_a_queued_hold_is_started_by_the_drain(self):
        gate.hold_fixer_push_off(self.loop, self.st, 7, fg.HEAD)
        self.set_push(True)
        started, fire = self.drain()
        self.assertEqual(started, 1)
        self.assertEqual(fire.call_args.args[1], "pull_request_review")

    def test_an_uncertain_route_entry_is_no_automatic_start(self):
        # #1512: an unverified route POST was promised the next sweep or drain; the drain
        # leaves it for manual reconciliation, so explain names that hold instead.
        from diaktoros import drain as drain_mod
        self.set_push(False)
        reason = drain_mod.ROUTE_UNCERTAIN
        report = self.report(queued=reason)
        action = report["next"]["action"]
        self.assertNotIn("then starts the fix run", action)
        self.assertNotIn("slot frees", action)
        self.assertIn("safety hold", action)
        self.assertFalse([b for b in report["blockers"] if "no capacity" in b], report["blockers"])
        self.st.queue_add("fixer", f"{fg.REPO}#7", fg.HEAD, "url", reason)
        self.set_push(True)
        self.assertIn("safety hold", self.report(queued=reason)["next"]["action"])
        started, fire = self.drain()                           # what the step says: left as is
        self.assertEqual(started, 0)
        fire.assert_not_called()
        self.assertEqual(self.st.queue_items("fixer")[f"{fg.REPO}#7"]["reason"], reason)

    def test_a_stale_head_entry_is_dropped_unless_its_post_is_unverified(self):
        # #2281: a queue entry for an older head read "the watchdog drops it", but the drain
        # checks an unverified route POST before the stale-head drop and leaves that one as is.
        from diaktoros import drain as drain_mod
        self.set_push(True)
        key, old = f"{fg.REPO}#7", "0" * 40
        for reason, dropped in ((drain_mod.ROUTE_UNCERTAIN, False), ("waiting for a slot", True)):
            with self.subTest(reason=reason):
                self.st.queue_add("fixer", key, old, "url", reason)
                blockers = explain.explain(self.loop, self.st, 7, {
                    "pr": fg.LIVE, "reviews": [fg.verdict()], "armed": True,
                    "read_at": time.time()})["blockers"]
                stale = [b for b in blockers if b.startswith("fixer queue targets head 0000000")]
                self.assertEqual(len(stale), 1, blockers)
                self.assertEqual("the watchdog drops it" in stale[0], dropped, stale[0])
                started, fire = self.drain()                   # what the blocker says
                self.assertEqual(started, 0)
                fire.assert_not_called()
                self.assertEqual(key in self.st.queue_items("fixer"), not dropped)
                if not dropped:
                    self.assertIn("unverified route POST", stale[0])
                    self.assertIn("leaves as is at any head", stale[0])
                    self.st.queue_pop("fixer", key)

    def ledgered(self, state, error="", seat="fixer"):
        """A ``seat`` turn (the fixer's by default) at this head in ``state``, and the queue entry
        the gate declined it with."""
        sup = self.production()
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("run", fg.REPO, 7, fg.HEAD, seat)
        with sup._connect() as con:
            # A policy error means the row was never admitted (its redelivery is refused).
            con.execute("UPDATE runs SET state=?, error=?, push_admitted=?", (state, error, 0 if error else 1))
        return sup, gate.declined_reason(seat, f"duplicate {state}")

    def test_a_declined_fixer_turn_is_left_by_the_drain_so_explain_names_the_retry(self):
        # #1510 review: a declined entry read as a push-off hold, promising the sweep or a drain.
        sup, declined = self.ledgered("failed")
        report = self.report(queued=declined)
        step = report["next"]
        self.assertFalse([b for b in report["blockers"] if "starts no fixer turn" in b])
        # The failed row behind the declined entry is the blocker here; a declined entry with no
        # row at all gets its own (the ended turn is classified first, in step and blocker alike).
        self.assertTrue(any("is failed with no fix pushed" in b for b in report["blockers"]), report["blockers"])
        with sup._connect() as con:
            con.execute("DELETE FROM runs")
        bare = self.report(queued=declined)["blockers"]
        self.assertTrue(any("declined the fixer turn" in b for b in bare), bare)
        self.assertFalse([b for b in bare if "starts no fixer turn" in b])
        self.assertFalse([b for b in bare if "no capacity" in b], bare)   # shadow on 9896f2a
        self.assertEqual(step["kind"], "operator")
        self.assertNotIn("starts the fix run", step["action"])
        self.assertIn(self.retry(), step["action"])
        self.st.queue_add("fixer", f"{fg.REPO}#7", fg.HEAD, "url", declined)
        self.set_push(True)
        started, fire = self.drain()
        self.assertEqual(started, 0)
        fire.assert_not_called()
        self.assertTrue(gate.is_declined_hold(self.st.queue_items("fixer")[f"{fg.REPO}#7"]))

    def test_a_declined_turn_retry_would_refuse_is_not_offered_the_retry(self):
        # #1510 review F3: a declined `duplicate succeeded` was told to retry, which says
        # "nothing to retry"; explain now asks the same plan the retry runs.
        from diaktoros import retry_action
        for state, why in (("succeeded", "nothing to retry — fixer succeeded"),
                           ("uncertain", "may have written")):
            with self.subTest(state):
                sup, declined = self.ledgered(state)
                step = self.report(queued=declined)["next"]
                self.assertNotIn(self.retry(), step["action"])
                self.assertIn(why, step["action"])
                self.assertIn("fix it by hand, push, and re-request review", step["action"])
                with sup._connect() as con:
                    self.assertEqual(retry_action.plan(con, fg.REPO, 7, "fixer")["rearmable"], [])
                with sup._connect() as con:
                    con.execute("DELETE FROM runs")


    def test_a_declined_entry_beside_a_live_lock_or_mark_is_no_capacity(self):
        # #1614: with a fixer lock or a live fix mark at the head, the push-off branch names
        # the started turn, and the declined queue entry still read as "no capacity".
        declined = gate.declined_reason("fixer", "duplicate failed")
        held = {"fixer": {"head": fg.HEAD, "at": time.time()}}
        for ledger in (False, True):          # a lock/mark with no run (the issue's probe), or a row
            if ledger:
                self.ledgered("failed")
            for push in (False, True):
                for name, kw in (("held lock", {"held": held}), ("live mark", {"inflight_fix": True})):
                    with self.subTest(name, push=push, ledger=ledger):
                        self.set_push(push)
                        blockers = self.report(queued=declined, **kw)["blockers"]
                        if not push and not ledger:
                            self.assertTrue(any("cannot publish" in b for b in blockers), blockers)
                        self.assertFalse([b for b in blockers if "no capacity" in b], blockers)
                        self.assertTrue([b for b in blockers if "gate declined the fixer turn" in b],
                                        blockers)

    def test_a_declined_entry_with_pushes_on_is_no_capacity_wait(self):
        # #1613: with pushes on, the entry the real gate declined read as "no capacity" and
        # promised a freed fixer slot would start it; the drain leaves it as is.
        self.set_push(True)
        key = f"{fg.REPO}#7"
        self.st.queue_add("fixer", key, fg.HEAD, "url", "waiting for a slot")
        fg.GateHold.run_gate(self, outcome="duplicate failed")
        declined = self.st.queue_items("fixer")[key]["reason"]
        self.assertTrue(gate.is_declined_hold({"reason": declined}))
        report = self.report(queued=declined)                  # no ledger row: a fresh delivery
        self.assertFalse([b for b in report["blockers"] if "no capacity" in b], report["blockers"])
        self.assertTrue(any("declined the fixer turn" in b for b in report["blockers"]))
        self.assertNotIn("slot frees", report["next"]["action"])
        self.assertIn("re-deliver the changes-requested review event", report["next"]["action"])
        self.ledgered("failed")                                # a failed row: retry re-arms it
        report = self.report(queued=declined)
        self.assertFalse([b for b in report["blockers"] if "no capacity" in b], report["blockers"])
        self.assertNotIn("slot frees", report["next"]["action"])
        self.assertIn(self.retry(), report["next"]["action"])
        started, fire = self.drain()                           # what the step says: drain leaves it
        self.assertEqual(started, 0)
        fire.assert_not_called()

    def test_a_declined_entry_under_a_live_fix_mark_is_no_capacity_wait(self):
        # #1613: pushes off with an in-flight fix mark (push_off_held false) took the same path.
        self.set_push(False)
        declined = gate.declined_reason("fixer", "duplicate failed")
        blockers = self.report(queued=declined, inflight_fix=True)["blockers"]
        self.assertFalse([b for b in blockers if "no capacity" in b], blockers)

    def test_a_declined_entry_under_a_live_fix_names_the_fix_already_out(self):
        # #2078: with pushes on (no push-off step first) and no ledger row, a live fix mark makes
        # the fix live: the fixer turn already out answers the verdict, not a re-delivery.
        self.set_push(True)
        declined = gate.declined_reason("fixer", "duplicate failed")
        step = self.report(queued=declined, inflight_fix=True)["next"]
        self.assertEqual(step["kind"], "fixer-push", step)
        self.assertIn("the fixer turn already out answers the verdict", step["action"])
        self.assertIn("the gate declined the fixer turn for head aaaaaaa", step["action"])
        self.assertNotIn("re-deliver", step["action"])

    def test_a_reviewer_queue_entry_is_no_fixer_work_order(self):
        # Shadow review on #1510: the last queue entry read is any seat's, so a declined or
        # waiting reviewer entry was named a declined fixer turn, or a hold the drain starts.
        self.set_push(False)
        for reason in (gate.declined_reason("reviewer", "duplicate completed"), "waiting for a slot"):
            with self.subTest(reason):
                step = self.report(queued=reason, seat="reviewer")["next"]
                self.assertIn("no fixer work order", step["action"])
                self.assertNotIn("declined the fixer turn", step["action"])
                self.assertNotIn("starts the fix run", step["action"])

    def test_a_declined_queue_entry_is_never_reported_as_a_capacity_wait(self):
        # #1610: a declined entry is a terminal answer the drain leaves (gate.is_declined_hold);
        # outside the push-off branch (pushes on, or a reviewer entry) it read as "no capacity",
        # and the next step promised a freed slot would start it.
        for push, seat in ((True, "fixer"), (True, "reviewer"), (False, "reviewer")):
            with self.subTest(push=push, seat=seat):
                self.set_push(push)
                report = self.report(queued=gate.declined_reason(seat, "duplicate failed"), seat=seat)
                self.assertFalse([b for b in report["blockers"] if "no capacity" in b], report["blockers"])
                self.assertTrue(any(f"the gate declined the {seat} turn" in b
                                    for b in report["blockers"]), report["blockers"])
                if push:   # with pushes off, the push-off step for the verdict comes first
                    self.assertNotIn("slot frees", report["next"]["action"])
                    self.assertIn(f"the gate declined the {seat} turn", report["next"]["action"])
                    self.assertIn("nothing to re-arm", report["next"]["action"])
        # A real capacity entry still reads as one.
        self.set_push(True)
        report = self.report(queued="waiting for a slot")
        self.assertTrue(any("no capacity" in b for b in report["blockers"]), report["blockers"])
        self.assertIn("slot frees", report["next"]["action"])

    def test_a_declined_fixer_turn_retry_would_rearm_is_named_with_pushes_on(self):
        # #1610: the step names the same retry the ledger's plan offers, as with pushes off.
        self.set_push(True)
        sup, declined = self.ledgered("failed")
        report = self.report(queued=declined)
        self.assertFalse([b for b in report["blockers"] if "no capacity" in b], report["blockers"])
        self.assertIn(self.retry(), report["next"]["action"])
        self.assertNotIn("slot frees", report["next"]["action"])

    def test_a_declined_reviewer_turn_names_the_reviewer_retry_its_ledger_offers(self):
        # #2075 review F2: the step asks the plan for the queue entry's own seat, so a rearmable
        # reviewer row is named as the reviewer's retry, never read off the fixer's (empty) rows.
        self.set_push(True)
        sup, declined = self.ledgered("failed", seat="reviewer")
        action = self.report(queued=declined, seat="reviewer")["next"]["action"]
        self.assertIn(f"hermes dk retry --loop {self.loop['id']} --pr 7 --seat reviewer", action)
        self.assertNotIn("nothing to re-arm", action)
        self.assertNotIn("slot frees", action)

    def test_a_parked_pr_still_explains_its_declined_fixer_entry(self):
        # #2075 review F1: parked for a ruling, the push-off blocker is skipped, so it cannot be
        # the declined entry's story; the declined blocker is (and still no "no capacity").
        self.set_push(False)
        declined = gate.declined_reason("fixer", "duplicate failed")
        with mock.patch.object(gate, "escalated", return_value=True):
            blockers = self.report(queued=declined, parked=True)["blockers"]
        self.assertTrue(any(b.startswith("escalated: the PR is parked") for b in blockers), blockers)
        self.assertTrue(any("the gate declined the fixer turn" in b for b in blockers), blockers)
        self.assertFalse([b for b in blockers if "no capacity" in b], blockers)


if __name__ == "__main__":
    unittest.main()
