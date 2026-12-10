"""#2999 (#2996 review F11): Ctrl-C inside init's route step, then a rebind before the rollback.

``init_routes.write`` caught only ``Exception``, so a Ctrl-C inside the route writes left the
rebind lock with ``receipt.ours`` unset. The interrupt rollback runs later, after the lock is let
go, and read the unset receipt as "all of it is init's": it put the snapshot from before init back
unconditionally, over a rebind another loop sharing the App route had completed in between. The
route step now notes what it had written before the interrupt leaves the lock.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_route_rebind_app as shared  # noqa: E402
import test_route_rebind_init as single  # noqa: E402
from diaktoros import route_intent  # noqa: E402
from diaktoros.cli import init_routes  # noqa: E402

APP, OLD, NEW = shared.APP, single.OLD, single.NEW


class InterruptedRouteStep(unittest.TestCase):
    """``self.a`` is being installed and Ctrl-C lands inside its route step, after the App route's
    registry write; ``self.b`` already shares the App's route."""

    write, live = shared.SharedAppRoute.write, shared.SharedAppRoute.live
    rebind_through_b, interrupted = single.LaterStep.rebind_through_b, single.LaterStep.interrupted
    assert_rebind_kept = single.LaterStep.assert_rebind_kept

    def setUp(self):
        shared.SharedAppRoute.setUp(self)
        route_intent.path(self.a).unlink()           # a first install: no record of its own yet
        self.receipt = init_routes.Receipt([APP])

        def install():
            self.write(NEW)
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            init_routes.write(self.a, self.receipt, install, self.fail)
        self.assertEqual(self.live()["events"], NEW)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = pathlib.Path(tmp.name) / "widgets.json"
        self.config.write_text("{}")

    def test_the_rollback_keeps_a_rebind_completed_after_the_interrupt(self):
        self.rebind_through_b()
        self.assert_rebind_kept(self.interrupted())

    def test_the_rollback_takes_back_what_the_interrupted_step_wrote(self):
        out = self.interrupted()
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assertEqual(self.live()["events"], OLD)
        self.assertEqual(route_intent.load(self.b)[APP]["events"], OLD)
        self.assertEqual(route_intent.heal(self.b), [])
        self.assertEqual(self.live()["events"], OLD)
        self.assertNotIn(APP, route_intent.load(self.a) or {})


if __name__ == "__main__":
    unittest.main()
