"""#2698: an agreeing shadow escalation is retired at a head the reviewer no longer approves too.

A ruling run that finds the shadow review agreeing fails, and a gate pass over the head drops
its escalation (#2688 review F1, ``gate.shadow_retired``). That pass ran only after
``shadow_escalation``'s approval guards, and the watchdog sweep makes it only at an approved
head: once the reviewer requested changes at the same head (a ``review --reconsider`` turn), or
its approval went stale, the marker stayed ``awaiting-adjudication`` on a run with nothing to
rule on, so ``ready`` and ``explain`` reported a parked escalation, the sweep a stall, and the
change request's own fixer gate silenced it as escalated. Now the retirement goes first in
``shadow_escalation`` and in the fixer gate's escalation check, and the sweep makes it at an
unapproved head before it retries a failed wake there (which would re-arm the failed run) or
scans it for stalls. It still drops only that marker: this head's shadow escalation, awaiting
its ruling or its delivery, whose round's ruling run failed finding the review agreeing. Real
worker finish, gate pass, fixer gate, sweep, ``ready`` and ``explain``, on a real run ledger.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_shadow_escalate_ruling as ser  # noqa: E402
import test_shadow_escalate_superseded as ses  # noqa: E402
from diaktoros import gate, gh, ready, state as state_mod, watch_mode  # noqa: E402
from scripts import watchdog  # noqa: E402

CHANGES = [{**ser.APPROVED[0], "id": 10, "state": "CHANGES_REQUESTED",
            "submitted_at": "2026-01-01T00:01:00Z"}]
PARKED = "parked awaiting adjudication"


class Unapproved(ser.Base):
    claim, flag_stale = ser.Between.claim, ser.Trigger.flag_stale
    reviewer, superseded = ses.Superseded.reviewer, ses.Superseded.superseded
    own_review, run_turn = ses.Superseded.own_review, ses.Superseded.run_turn
    claim_id, adjudicator_row = ses.Superseded.claim_id, ses.Superseded.adjudicator_row

    def setUp(self):
        super().setUp()
        # The ruling run found the shadow review agreeing, and the real finish failed it.
        self.superseded()
        self.own_review("APPROVE", "agrees now")
        self.run_turn(lambda: None)
        row = self.adjudicator_row()
        self.assertEqual((row["state"], row["turn_key"]), ("failed", "breach:1"))
        self.marker = self.st.breach_get(7)
        self.assertEqual(self.marker["status"], "awaiting-adjudication")

    def gate_pass(self, reviews, loop=None, head=fg.HEAD):
        return gate.shadows.shadow_escalation(loop or self.loop, self.st, 7, head, reviews,
                                              db=self.db)

    def ready_says(self, reviews):
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            return ready.assess(self.loop, self.st, pr, reviews, None, None)

    def explain_says(self, reviews):
        from diaktoros import explain
        hold = gate.shadows.shadow_hold(self.loop, 7, fg.HEAD, db=self.db,
                                        marker=self.st.breach_get(7))
        facts = {"pr": fg.LIVE, "reviews": reviews, "armed": True, "read_at": 0, "shadow_hold": hold}
        return explain.explain(self.loop, self.st, 7, facts)["blockers"]

    def test_a_change_request_at_the_head_retires_it(self):
        self.assertTrue([w for w in self.ready_says(CHANGES)                  # before the pass
                         if w.startswith(f"escalated: {PARKED}")])
        self.assertTrue([b for b in self.explain_says(CHANGES) if b.startswith("escalated:")])
        self.assertEqual(self.gate_pass(CHANGES), "not approved")
        self.assertEqual(self.st.breach_get(7), {})
        self.assertFalse([w for w in self.ready_says(CHANGES) if w.startswith("escalated:")])
        self.assertFalse([b for b in self.explain_says(CHANGES) if b.startswith("escalated:")])

    def test_a_stale_approval_retires_it(self):
        self.flag_stale()
        self.assertEqual(self.gate_pass(ser.APPROVED), "not approved")
        self.assertEqual(self.st.breach_get(7), {})

    def test_every_other_early_answer_retires_it_too(self):
        off = {**self.loop, "shadow": {"profile": "critic", "every": 1}}
        for name, call, want in (
                ("escalate off", dict(reviews=CHANGES, loop=off), "off"),
                ("no adjudicator", dict(reviews=CHANGES, loop={**self.loop, "adjudicator": {}}),
                 "no adjudicator"),
                ("reviews unreadable", dict(reviews=None), "reviews unreadable")):
            with self.subTest(name):
                self.write(self.marker)
                self.assertEqual(self.gate_pass(**call), want)
                self.assertEqual(self.st.breach_get(7), {})

    def write(self, marker):
        state_mod._atomic_write(self.st.breach, {f"{fg.REPO}#7": marker})

    def run_is(self, state, error):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state=?, error=? WHERE seat='adjudicator'", (state, error))

    def test_any_other_marker_or_run_is_left_alone(self):
        agrees = self.adjudicator_row()["error"]
        other = "b" * 40
        for name, marker, run, head in (
                ("another head's", {**self.marker, "head": other}, ("failed", agrees), other),
                ("a pass over another head", self.marker, ("failed", agrees), other),
                ("its run still pending", self.marker, ("pending", None), fg.HEAD),
                ("its run still running", self.marker, ("running", None), fg.HEAD),
                ("its run failed otherwise", self.marker, ("failed", "child exit 7"), fg.HEAD),
                ("a ruling already out", {**self.marker, "status": "adjudicating"},
                 ("failed", agrees), fg.HEAD),
                ("a later round's", {**self.marker, "rounds": 2}, ("failed", agrees), fg.HEAD),
                ("a dispute's", {**self.marker, "escalated": {"by": "dispute", "at": "now"}},
                 ("failed", agrees), fg.HEAD)):
            with self.subTest(name):
                self.write(marker)
                self.run_is(*run)
                self.gate_pass(CHANGES, head=head)
                self.assertEqual(self.st.breach_get(7), marker)

    run_gate = fg.GateHold.run_gate                 # the change request's own fixer gate

    def test_the_change_requests_own_gate_retires_it_and_answers_the_verdict(self):
        enqueue, _notify = self.run_gate()
        self.assertEqual(self.st.breach_get(7), {})
        enqueue.assert_not_called()                  # push is off here: the fix is held for it,
        self.assertEqual(self.st.queue_items("fixer")[f"{fg.REPO}#7"]["head"], fg.HEAD)
        self.set_push(True)                          # ...and with it on, queued at once
        self.write(self.marker)
        enqueue, _notify = self.run_gate()
        self.assertEqual(enqueue.call_args.args[1:4], ("fixer", 7, fg.HEAD))
        self.assertEqual(self.st.breach_get(7), {})

    def sweep(self, reviews):
        """One real sweep of the loop with ``reviews`` at the PR's head."""
        with mock.patch.object(watch_mode, "TEST", True), \
                mock.patch.object(gate, "hooks_armed", return_value=True), \
                mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
                mock.patch.object(gh, "open_prs", return_value=[fg.LIVE]), \
                mock.patch.object(gh, "pr", return_value=dict(fg.LIVE)), \
                mock.patch.object(gh, "reviews", return_value=reviews), \
                mock.patch.object(watchdog, "retry_pending_breaches"), \
                mock.patch.object(watchdog.routes, "fire"), \
                mock.patch.object(watchdog.observer, "notify"), \
                mock.patch.object(watchdog.observer, "retry", return_value=0), \
                mock.patch.object(watchdog.observer, "flush"):
            return "\n".join(watchdog.sweep_loop(self.loop, self.st))

    def test_the_sweep_retires_it_at_a_change_request_and_reports_no_stall(self):
        self.sweep([])                                       # arms the loop: heads snapshot
        self.write(self.marker)
        out = self.sweep(CHANGES)
        self.assertEqual(self.st.breach_get(7), {})
        self.assertNotIn(PARKED, out)

    def retry(self, reviews):
        """The sweep's pending-delivery retry, through the real breach delivery and enqueue."""
        from diaktoros import observer, run_supervisor
        sup = run_supervisor.Supervisor(self.db, fixture_mode=True)
        with mock.patch.object(gate, "isolated_supervisor", return_value=sup), \
                mock.patch.object(run_supervisor.Supervisor, "_spawn"), \
                mock.patch.object(gh, "pr", return_value=dict(fg.LIVE)), \
                mock.patch.object(gh, "reviews", return_value=reviews), \
                mock.patch.object(observer, "notify", return_value=True):
            watchdog.retry_pending_breaches(self.loop, self.st, [fg.LIVE], [])

    def test_a_failed_wake_is_retired_not_sent_again_at_a_change_request(self):
        # Its first wake failed, so it is delivery-pending: the sweep retries those before its
        # stall scan, and would re-arm the failed run for a ruling with nothing to rule on.
        self.write({**self.marker, "status": "delivery-pending"})
        self.retry(CHANGES)
        self.assertEqual(self.st.breach_get(7), {})
        self.assertEqual(self.adjudicator_row()["state"], "failed")
        self.write(pending := {**self.marker, "status": "delivery-pending"})
        self.run_is("failed", "child exit 7")                # nothing says it agrees: sent again
        self.retry(CHANGES)
        self.assertEqual(self.adjudicator_row()["state"], "pending")
        self.assertNotEqual(self.st.breach_get(7), {})
        self.assertEqual(self.st.breach_get(7)["head"], pending["head"])

    def test_the_sweep_still_reports_a_marker_it_must_keep(self):
        self.sweep([])
        self.run_is("failed", "child exit 7")                # nothing says it agrees
        self.write(self.marker)
        self.assertIn(PARKED, self.sweep(CHANGES))
        self.assertEqual(self.st.breach_get(7), self.marker)


if __name__ == "__main__":
    unittest.main()
