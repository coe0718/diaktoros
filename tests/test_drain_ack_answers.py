"""#2937 review, round 2: the gate's answer to a confirmed drain's claim, when it is no start.

F4: a gate that refuses early (a head waiting for a person's approval) records its reason for
the claim (``drain_ack.decline``), so the drain reports that reason and puts the entry back in
the queue unclaimed, rather than calling it an unverified POST. A gate that recorded nothing
still leaves the unverified mark. F5: an acknowledgement that cannot be written leaves the turn
scheduled and unheld, and is never reported as a start; neither is one the drain cannot remove.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from test_drain_ack import Fixture  # noqa: E402

from diaktoros import drain, drain_ack  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.gate import decisions  # noqa: E402


class EarlyRefusal(Fixture):
    def test_the_gates_reason_is_reported_and_the_entry_goes_back_unclaimed(self):
        self.st.human_hold_set(7, t.HEAD_A, "protected workflow")
        before = self.st.queue_items("reviewer")[self.key]
        result = self.drain()
        refused, left = result["outcomes"]
        self.assertEqual((refused["outcome"], left["outcome"]), ("not started", "left"))
        self.assertIn(f"the gate answered the request for head {t.HEAD_A[:7]}: head "
                      f"{t.HEAD_A[:7]} waits for a person's approval (human_paths: protected "
                      "workflow)", refused["why"])
        self.assertIn("back in the queue, no longer claimed", left["why"])
        self.assertEqual(self.st.queue_items("reviewer")[self.key], before)
        self.assertNotIn("manual reconciliation", str(result["outcomes"]))
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "partial", 0))
        self.assertEqual(self.acks(), {}, "the drain took the gate's answer")

    def test_a_gate_that_recorded_no_answer_leaves_an_unverified_post(self):
        self.st.human_hold_set(7, t.HEAD_A, "protected workflow")
        with mock.patch.object(drain_ack, "decline", side_effect=OSError("disk full")):
            result = self.drain()
        refused, left = result["outcomes"]
        self.assertEqual(refused["outcome"], "not started")
        self.assertIn("the gate did not acknowledge this claim; the gate left the claim queued",
                      refused["why"])
        self.assertIn("manual reconciliation required", left["why"])
        self.assertEqual(self.st.queue_items("reviewer")[self.key]["reason"],
                         drain.ROUTE_UNCERTAIN)


class AckFailures(Fixture):
    def test_an_acknowledgement_not_written_leaves_the_turn_scheduled_and_unheld(self):
        with mock.patch.object(drain_ack, "acknowledge", side_effect=OSError("disk full")):
            result = self.drain()
        self.assertTrue(self.run_id(), "the gate's turn is scheduled")
        self.assertEqual(self.st.queue_items("reviewer"), {}, "consumed, not held")
        self.assertEqual(decisions.read(self.loop)[-1]["decision"], "accepted")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("did not acknowledge this claim; the entry left the queue without it",
                      result["outcomes"][0]["why"])
        self.assertEqual(self.acks(), {}, "no answer was written for the claim")

    def test_an_acknowledgement_the_drain_cannot_remove_is_not_a_start(self):
        real = state_mod.LoopState.kv_set_strict
        def no_removal(st, path, data):
            if path.name == drain_ack.FILE and not data:     # ``take``: the record popped
                raise OSError("read-only state dir")
            return real(st, path, data)
        with mock.patch.object(state_mod.LoopState, "kv_set_strict", no_removal):
            result = self.drain()
        self.assertTrue(self.run_id(), "the gate's turn is scheduled")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        [record] = self.acks().values()
        self.assertIs(record["started"], True, "the acknowledgement stays, never read twice")


if __name__ == "__main__":
    unittest.main()
