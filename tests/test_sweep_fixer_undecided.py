"""A change request the fixer's gate has not decided is said, after a while (#2966; review of
#3084, F7).

While a delivered verdict is undecided the sweep does nothing else with the pull request: it
keeps delivering, and queues no fix turn of its own. That is safe, and it must not be silent
for ever. A gateway that refuses the event, or takes it and loses it, runs no gate, so no gate
failure is recorded anywhere; the pull request's own stall is the only place it can show.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_wakes_fixer as delivery  # noqa: E402
from diaktoros import app_ingress, fix_rescue, fix_retry, state  # noqa: E402
from diaktoros import verdict_delivery, watch_sweep_ingress  # noqa: E402

LATE = (watch_sweep_ingress.UNDECIDED_AFTER_MIN + 1) * 60
APP = "app-webhook"


class Undecided(delivery.Base):
    def aged(self, seconds: float):
        """The delivery record, as if the verdict had been owed that long."""
        path = verdict_delivery._path(self.loop, 7)
        entry = json.loads(path.read_text())
        path.write_text(json.dumps([*entry[:3], entry[3] - seconds, entry[4]]))

    def stalled(self, **how) -> bool:
        return watch_sweep_ingress.UNDECIDED in self.swept(**how)

    def test_a_gateway_that_keeps_refusing_is_said_once_the_verdict_has_waited(self):
        self.gateway = False
        self.assertFalse(self.stalled())            # just delivered: the gate has its time
        self.assertFalse(self.stalled())
        self.aged(LATE)
        self.assertTrue(self.stalled())
        self.assertEqual((len(self.sent), self.queued), (3, []))    # still delivering, safely

    def test_an_event_the_gateway_took_and_no_gate_decided_is_said_too(self):
        self.assertFalse(self.stalled())            # taken; the gate never runs
        self.aged(LATE)
        self.assertTrue(self.stalled())

    def test_it_stops_being_said_when_the_gate_decides(self):
        self.swept()
        self.aged(LATE)
        self.decide()
        self.assertFalse(self.stalled())

    def test_the_wait_is_from_the_first_delivery_not_the_last(self):
        self.swept()
        self.aged(LATE - 120)                       # not yet
        self.assertFalse(self.stalled())
        self.aged(180)                              # and redelivering did not restart it
        self.assertTrue(self.stalled())
        self.assertAlmostEqual(verdict_delivery.owed_minutes(self.loop, 7, 5, fg.HEAD),
                               (LATE + 60) / 60, delta=1)
        self.assertIsNone(verdict_delivery.owed_minutes(self.loop, 7, 6, fg.HEAD))

    def test_a_paused_loop_is_not_stalled_by_it(self):
        self.swept()
        self.aged(LATE)
        with mock.patch.object(watch_sweep_ingress, "snapshot", return_value=(True, None)):
            self.assertFalse(self.stalled())

    def test_a_delivery_record_that_cannot_be_written_is_said_at_once(self):
        with mock.patch.object(verdict_delivery, "owe", side_effect=OSError("disk full")):
            said = self.swept()
        self.assertIn(watch_sweep_ingress.UNRECORDED, said)
        self.assertEqual((self.sent, self.queued), ([], []))


class OnlyWhileArmed(delivery.Base):
    """Review of #3084, F2. A sweep loop has no enqueue of the sweep's own left to pause. A
    loop on an App's webhook has both, and its pause is the same flag: read and queued in one
    step under the state lock, which ``arm --pause`` takes to write it."""

    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "ingress": APP, "ingress_app": "an-app[bot]"}   # in memory
        app_ingress.set_paused(self.st, False)                # armed: its flag says so
        self.arm()                                            # the head is known

    def pausing(self, answer):
        """Stands in for the last thing either enqueue reads before it queues."""
        def read(*args, **kwargs):
            app_ingress.set_paused(self.st, True)
            return answer
        return read

    def test_a_pause_after_the_last_read_queues_no_owed_turn(self):
        with mock.patch.object(watch_sweep_ingress, "back_to_the_gate",
                               side_effect=self.pausing(False)) as read:
            self.swept()
        self.assertEqual((read.call_count, self.sent, self.queued), (1, [], []))
        app_ingress.set_paused(self.st, False)
        self.swept()
        self.assertEqual((self.sent, len(self.queued)), ([], 1))

    def test_a_pause_after_the_last_read_queues_no_retry_of_a_turn_out_of_steps(self):
        with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_rescue, "owed", return_value=False), \
                mock.patch.object(fix_retry, "queue", return_value="enqueued") as queue:
            with mock.patch.object(fix_retry, "cap_room", side_effect=self.pausing(True)) as read:
                self.swept()
            self.assertEqual((read.call_count, queue.call_count), (1, 0))
            app_ingress.set_paused(self.st, False)
            with mock.patch.object(fix_retry, "cap_room", return_value=True):
                self.swept()
            self.assertEqual(queue.call_count, 1)

    def test_the_read_and_the_enqueue_are_one_step_under_the_state_lock(self):
        sweep, seen = types.SimpleNamespace(loop=self.loop, st=self.st), []

        def queue():
            seen.append(bool(state._HELD.paths.get(str(self.st.dir / state.STATE_LOCK))))
            return "enqueued"
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        app_ingress.set_paused(self.st, True)
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue),
                         "not queued: the loop is paused")
        sweep.loop = {**self.loop, "ingress": "repo-hooks"}  # no flag on repo hooks: always
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        self.assertEqual(seen, [True, False])


for _class in (Undecided, OnlyWhileArmed):
    for _name in dir(delivery.Base):                       # the fixture's own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
