"""The fixer's gate and a fix that is already out, and a decision nothing came of (#2966,
slice 1; review of #3084: F9, F10, F11).

On a sweep loop no fix turn is the sweep's own to queue, so whatever is left unanswered goes
back to the gate, with every decision the gate makes: a verdict it would not look at while a
fix was out, once that fix has ended; a verdict it decided to fix when no turn was scheduled.
tests/test_sweep_fixer_gate.py has the fixture and the gate's other answers.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_fixer_gate as gated  # noqa: E402
from diaktoros import escalate_pending, fix_retry, verdict_delivery  # noqa: E402

verdict = gated.verdict


class Waits(gated.TheGateDecides):
    def out(self) -> str:
        """A fix turn is out at this head."""
        key = f"fix:7:{fg.HEAD}"
        self.st.inflight(key, record=True)
        return key

    def test_a_fix_already_out_is_waited_for_and_is_not_a_failing_gate(self):
        """Review of #3084, F9 and F10: the gate looked no further than the fix that is out.
        Not decided, so it sees the verdict again; not failing, so nothing says it is, however
        long the fix runs."""
        self.out()
        self.decided(verdict(), owed=True)
        self.assertIn(f"a fix run for head {fg.HEAD[:7]} is already out", self.said)
        self.assertTrue(verdict_delivery.waiting(self.loop, 7, 5, fg.HEAD))
        self.aged(3600)                             # an hour on
        said = self.swept(self.reviews, grace_s=36000)
        self.assertNotIn("not decided after", said)
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.enqueue.assert_not_called()

    def aged(self, seconds: float) -> list:
        path = verdict_delivery._path(self.loop, 7)
        entry = json.loads(path.read_text())
        path.write_text(json.dumps([*entry[:3], entry[3] - seconds, entry[4]]))
        return entry

    def no_gate_after_the_fix(self, taken: bool):
        """Review of #3084, F12. The gate said it was waiting; the fix ended; no gate runs
        again. Its old answer is not believed past the fix's own mark, and the verdict is owed
        a decision from then: said once that has gone on fifteen minutes, not at once for the
        hour the fix ran."""
        key = self.out()
        self.decided(verdict(), owed=True)
        self.st.inflight_clear(key)
        self.aged(3600)
        self.fire = lambda *a, **k: taken
        self.assertNotIn("not decided after", self.swept(self.reviews, grace_s=36000))
        self.assertFalse(verdict_delivery.waiting(self.loop, 7, 5, fg.HEAD))
        self.assertLess(verdict_delivery.owed_minutes(self.loop, 7, 5, fg.HEAD), 1)
        self.aged(16 * 60)
        self.assertIn("not decided after", self.swept(self.reviews, grace_s=36000))
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_the_wait_ends_with_the_fix_when_the_gateway_refuses_from_then_on(self):
        self.no_gate_after_the_fix(taken=False)

    def test_the_wait_ends_with_the_fix_when_the_gateway_takes_and_loses_it(self):
        self.no_gate_after_the_fix(taken=True)

    def test_a_wait_that_cannot_be_recorded_as_over_is_not_believed_either(self):
        key = self.out()
        self.decided(verdict(), owed=True)
        self.st.inflight_clear(key)
        self.aged(3600)
        self.fire = lambda *a, **k: False
        with mock.patch.object(verdict_delivery, "wait_over", side_effect=OSError("disk full")):
            self.assertIn("not decided after", self.swept(self.reviews, grace_s=36000))

    def test_a_gate_that_stops_waiting_without_deciding_starts_the_time_owed_again(self):
        token = verdict_delivery.owe(self.loop, 7, 5, fg.HEAD)
        verdict_delivery.concluded(self.loop, 7, token, decided=False, now_waiting=True)
        since = self.aged(3600)[3]
        verdict_delivery.concluded(self.loop, 7, token, decided=False, now_waiting=True)
        self.assertGreater(verdict_delivery.owed_minutes(self.loop, 7, 5, fg.HEAD), 59)
        verdict_delivery.wait_over(self.loop, 7, 6, fg.HEAD)        # another verdict's: not its
        self.assertTrue(verdict_delivery.waiting(self.loop, 7, 5, fg.HEAD))
        verdict_delivery.concluded(self.loop, 7, token, decided=False)   # say GitHub was down
        self.assertLess(verdict_delivery.owed_minutes(self.loop, 7, 5, fg.HEAD), 1)
        self.aged(600)
        verdict_delivery.concluded(self.loop, 7, token, decided=False)   # and again: no restart
        verdict_delivery.wait_over(self.loop, 7, 5, fg.HEAD)             # nor by a late sweep
        self.assertGreater(verdict_delivery.owed_minutes(self.loop, 7, 5, fg.HEAD), 9)
        self.assertGreaterEqual(json.loads(verdict_delivery._path(self.loop, 7).read_text())[3],
                                since - 600 - 1)

    def test_a_verdict_waited_on_is_checked_for_a_ruling_once_that_fix_has_ended(self):
        """F10: a new verdict at the head of a fix that is still out names the PR's own work.
        The fix ends without a push. The gate, not a fix turn, answers the verdict."""
        key = self.out()
        self.decided(verdict("F1: needs a PR first: #7 must land before this can\n"), owed=True)
        self.breach.assert_not_called()
        self.st.inflight_clear(key)
        self.swept(self.reviews)                    # TEST mode: no wait on anything
        self.assertIn("a blocking finding names #7", self.breach.call_args.args[5])
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.enqueue.assert_not_called()
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_an_escalation_asked_for_while_a_fix_is_out_is_the_gates_when_it_ends(self):
        """F11: there is no enqueue of the sweep's own for it to race with. A request recorded
        at any moment waits for the gate, which takes it at the next delivery."""
        key = self.out()
        self.reviews = [verdict()]
        with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue", return_value="enqueued") as retry:
            self.swept(self.reviews)
            escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
            self.swept(self.reviews)
            self.st.inflight_clear(key)             # the fix ended without a push
            self.swept(self.reviews)
            self.assertEqual((len(self.sent), self.queued, retry.call_count), (3, [], 0))
        self.enqueue.assert_not_called()
        self.assertEqual(self.breach.call_args.args[5], "escalated: stuck on scope")
        self.assertIsNone(escalate_pending.get(self.st, 7))

    def test_a_decision_nothing_came_of_is_made_again_by_the_gate_not_the_sweep(self):
        """The gate chose a fix turn and its enqueue scheduled nothing. Later an escalation is
        asked for. The verdict goes back to the gate, which now sends it for a ruling."""
        self.enqueue.return_value = "not scheduled"
        self.decided(verdict())
        self.enqueue.assert_called_once()
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.swept(self.reviews)                    # the sweep finds no turn: back to the gate
        self.swept(self.reviews)
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.enqueue.assert_called_once()
        self.assertEqual(self.breach.call_args.args[5], "escalated: stuck on scope")


for _name in dir(gated.TheGateDecides):                    # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Waits):
        setattr(Waits, _name, None)

if __name__ == "__main__":
    unittest.main()
