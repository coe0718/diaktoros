"""On a loop the sweep is the only ears of, a change request reaches the fixer without the
wait a webhook is given (#2966, slice 1).

The sweep already queues the fix turn a change request is owed when no webhook queued one
(#2759, ``watchdog._rescued_fix``), once the verdict and the head have stood fifteen minutes:
the time GitHub's own event is given to arrive. On ``ingress: sweep`` none is coming, so the
wait was only delay. A pause still stops it.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import time
import types
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fix_rescue as rescue  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import app_ingress, watch_sweep_ingress  # noqa: E402

NEW = 60          # a verdict a minute old: a webhook loop's sweep still leaves it to the gate


class OnTheSweep(rescue.SweepQueuesIt):
    def fresh(self):
        return [rescue.asked(at=time.time() - NEW)]

    def test_a_webhook_loop_still_waits_for_the_verdicts_own_event(self):
        """The control: same verdict, same head just seen, nothing queued."""
        self.arm(grace_s=36000)
        self.sweep_fix(self.fresh(), grace_s=36000)
        self.assertEqual(self.queued, [])

    def test_a_sweep_loop_queues_the_fix_at_the_first_sweep_that_sees_the_verdict(self):
        self.loop["ingress"] = "sweep"
        self.sweep_fix(self.fresh(), grace_s=36000)
        self.assertEqual(self.queued, [(7, fg.HEAD)])
        self.sweep_fix(self.fresh(), grace_s=36000)
        self.assertEqual(self.queued, [(7, fg.HEAD)], "once: the turn at the head answers it")

    def test_a_pause_that_lands_during_the_sweep_queues_nothing(self):
        """A paused loop is not swept at all; this is the pause the sweep's start did not see
        (``watch_mode.TEST`` reads every loop as armed, as that start would have)."""
        self.loop["ingress"] = "sweep"
        app_ingress.set_paused(self.st, True)
        self.sweep_fix(self.fresh())
        self.assertEqual(self.queued, [])
        app_ingress.set_paused(self.st, False)
        self.sweep_fix(self.fresh())
        self.assertEqual(self.queued, [(7, fg.HEAD)])

    def test_what_the_sweep_is_told(self):
        sweep = types.SimpleNamespace(loop=self.loop, st=self.st)
        self.assertIsNone(watch_sweep_ingress.fix_now(sweep))        # a webhook loop: its wait
        self.loop["ingress"] = "sweep"
        self.assertIs(watch_sweep_ingress.fix_now(sweep), True)      # no flag: armed
        app_ingress.set_paused(self.st, True)
        self.assertIs(watch_sweep_ingress.fix_now(sweep), False)
        (self.st.dir / app_ingress.FILE).write_text("{not json")
        self.assertIs(watch_sweep_ingress.fix_now(sweep), False)     # unreadable is not armed


for _name in dir(rescue.SweepQueuesIt):                    # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(OnTheSweep):
        setattr(OnTheSweep, _name, None)

if __name__ == "__main__":
    unittest.main()
