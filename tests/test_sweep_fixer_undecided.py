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
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_wakes_fixer as delivery  # noqa: E402
from diaktoros import verdict_delivery, watch_sweep_ingress  # noqa: E402

LATE = (watch_sweep_ingress.UNDECIDED_AFTER_MIN + 1) * 60


class Undecided(delivery.Base):
    def aged(self, seconds: float):
        """The delivery record, as if the verdict had been owed that long."""
        path = verdict_delivery._path(self.loop, 7)
        entry = json.loads(path.read_text())
        path.write_text(json.dumps([*entry[:3], entry[3] - seconds]))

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


for _name in dir(delivery.Base):                           # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Undecided):
        setattr(Undecided, _name, None)

if __name__ == "__main__":
    unittest.main()
