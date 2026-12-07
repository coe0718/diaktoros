"""#2937 review: a confirmed drain's start is the gate's acknowledgement, and nothing looser.

F1: another event replaces the claimed entry while the gate enqueues, queues its own same-head
run and removes its replacement; the gate's ``pending`` is that run's, never this claim's. Round
2: another gate that read the same claimed entry arms its run first and this gate, finding that
run ``pending``, removes the entry; a consumed entry does not make that run this claim's. F2:
an acknowledgement whose run id could not be read is not a named start. F3: a 2xx without an
acknowledgement still spends the free slot, so a second request is never sent past it.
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

from diaktoros import config, drain_ack, run_supervisor  # noqa: E402


def armed(loop, seat, number, head, *, turn_key="", settle=0.0):
    """``gate.enqueue_isolated`` on a workerless fixture-mode ledger: a new row is pending, so a
    second submit at the same identity re-arms it (``pending``, a scheduled outcome)."""
    delivery = f"{loop['repo']}:{number}:{head}:{seat}" + (f":{turn_key}" if turn_key else "")
    return run_supervisor.Supervisor(run_supervisor.production_ledger(), fixture_mode=True).submit(
        delivery, loop["repo"], number, head, seat, turn_key=turn_key)


class Races(Fixture):
    def test_an_entry_replaced_during_the_gates_enqueue_is_not_started(self):
        def enqueue_racing(loop, seat, number, head, **kwargs):
            # Between the gate's read of the queue and its enqueue: a direct event replaces
            # the claim, schedules its own run at this head and removes its replacement.
            self.st.queue_add("reviewer", self.key, t.HEAD_A, "url", "a direct event")
            armed(self.loop, "reviewer", 7, t.HEAD_A)
            self.st.queue_pop("reviewer", self.key)
            return armed(loop, seat, number, head, **kwargs)
        with mock.patch.object(run_supervisor.Supervisor, "_spawn"):
            result = self.drain(enqueue=enqueue_racing)
        self.assertTrue(self.run_id(), "the direct event's run is in the ledger at this head")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("another request replaced or removed this claim", result["outcomes"][0]["why"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "partial", 0))
        self.assertEqual(self.acks(), {})

    def test_a_run_another_gate_armed_first_is_not_this_claims_start(self):
        # #2937 round 2, F1: both gates read the claimed entry; the other one arms the run and
        # has not yet removed the entry when this gate's enqueue finds the run pending.
        def other_gate_first(loop, seat, number, head, **kwargs):
            self.assertEqual(armed(self.loop, "reviewer", 7, t.HEAD_A), "enqueued")
            return armed(loop, seat, number, head, **kwargs)
        with mock.patch.object(run_supervisor.Supervisor, "_spawn"):
            result = self.drain(enqueue=other_gate_first)
        self.assertTrue(self.run_id(), "the other gate's run is in the ledger at this head")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("was already pending, armed by another event; this claim armed nothing new",
                      result["outcomes"][0]["why"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "partial", 0))
        self.assertEqual(self.st.queue_items("reviewer"), {}, "this gate consumed the entry")
        self.assertEqual(self.acks(), {})

    def test_an_acknowledgement_without_a_run_id_is_uncertain_not_started(self):
        with mock.patch.object(drain_ack, "_run_id", return_value=None):
            result = self.drain()
        [entry] = result["outcomes"]
        self.assertEqual(entry["outcome"], "uncertain")
        self.assertIn("its run id could not be read", entry["why"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "unknown", 0))
        self.assertEqual(self.acks(), {}, "the drain took its acknowledgement")

    def test_a_2xx_without_an_acknowledgement_spends_the_only_free_slot(self):
        t.reset(prs={"7": t.pr(7), "8": t.pr(8)})
        self.st.queue_add("reviewer", self.key, t.HEAD_A, f"https://github.com/{t.REPO}/pull/7",
                          "seat busy")
        self.st.queue_add("reviewer", f"{t.REPO}#8", t.HEAD_A,
                          f"https://github.com/{t.REPO}/pull/8", "seat busy")
        with mock.patch.object(config, "seat_concurrency", return_value=1):
            result = self.drain(enqueue=lambda *a, **k: "duplicate failed")
        self.assertEqual(self.fired, ["drain-review-7"], "one free slot: one request sent")
        outcomes = {o["key"]: o for o in result["outcomes"]}
        self.assertEqual(outcomes[self.key]["outcome"], "not started")
        self.assertEqual(outcomes[f"{t.REPO}#8"]["outcome"], "left")
        self.assertIn("the free slots are used", outcomes[f"{t.REPO}#8"]["why"])
        self.assertEqual((result["status"], result["started"]), ("partial", 0))


if __name__ == "__main__":
    unittest.main()
