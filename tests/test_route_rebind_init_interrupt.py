"""#2999 (#2996 review F11): Ctrl-C inside init's route step, then a rebind before the rollback.

``init_routes.write`` caught only ``Exception``, so a Ctrl-C inside the route writes left the
rebind lock with ``receipt.ours`` unset. The interrupt rollback runs later, after the lock is let
go, and read the unset receipt as "all of it is init's": it put the snapshot from before init back
unconditionally, over a rebind another loop sharing the App route had completed in between. The
route step now notes what it had written before the interrupt leaves the lock, from a strict read
of the registry: one it cannot read just then leaves everything counted as init's (#3001 review F1).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_route_rebind_app as shared  # noqa: E402
import test_route_rebind_init as single  # noqa: E402
from diaktoros import config, route_intent, routes  # noqa: E402
from diaktoros.cli import init_routes  # noqa: E402

APP, OLD, NEW, NEWER = shared.APP, single.OLD, single.NEW, single.NEWER


class InterruptedRouteStep(unittest.TestCase):
    """``self.a`` is being installed and Ctrl-C lands inside its route step, after the App route's
    registry write; ``self.b`` (gadgets) and ``self.c`` (gizmos) already share the App's route.
    The interrupt rollback removes ``self.a`` (its config, and its record back to none)."""

    write, live = shared.SharedAppRoute.write, shared.SharedAppRoute.live
    rebind_through_b, interrupted = single.LaterStep.rebind_through_b, single.LaterStep.interrupted

    def setUp(self):
        shared.SharedAppRoute.setUp(self)
        self.c = dict(self.b, id="gizmos", repo="acme/gizmos",
                      state_dir=str(pathlib.Path(self.b["state_dir"]).with_name("gizmos")))
        self.assertEqual(config.app_route(self.c), config.app_route(self.b))
        patcher = mock.patch.object(route_intent.config, "all_loops",
                                    return_value=[self.a, self.b, self.c])
        patcher.start()
        self.addCleanup(patcher.stop)
        route_intent.record(self.c, {APP: route_intent.load(self.b)[APP]})
        route_intent.path(self.a).unlink()           # a first install: no record of its own yet
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = pathlib.Path(tmp.name) / "widgets.json"
        self.config.write_text("{}")

    def interrupt_route_step(self, after_write=None):
        """init's route step, with Ctrl-C after its App registry write (and ``after_write``)."""
        self.receipt = init_routes.Receipt([APP])

        def install():
            self.write(NEW)
            if after_write:
                after_write()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            init_routes.write(self.a, self.receipt, install, self.fail)
        self.assertEqual(self.live()["events"], NEW)

    def assert_settled(self, events):
        """The live route and each sharing record hold ``events``, no heal moves anything, and
        the rolled-back loop's own record is back to none (it is being removed)."""
        for loop in (self.b, self.c):
            self.assertEqual(route_intent.load(loop)[APP]["events"], events, loop["id"])
        self.assertEqual(self.live()["events"], events)
        for loop in (self.b, self.c, self.b):
            self.assertEqual(route_intent.heal(loop), [], loop["id"])
        self.assertEqual(self.live()["events"], events)
        self.assertNotIn(APP, route_intent.load(self.a) or {})

    def test_the_rollback_keeps_a_rebind_completed_after_the_interrupt(self):
        self.interrupt_route_step()
        self.rebind_through_b()                     # shares into gizmos' record too
        out = self.interrupted()
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assertIn(f"route {APP}: rebound since init wrote it, so left as it is", out)
        self.assert_settled(NEWER)

    def test_the_rollback_takes_back_what_the_interrupted_step_wrote(self):
        self.interrupt_route_step()
        self.assertNotIn("ROLLBACK FAILED", self.interrupted())
        self.assert_settled(OLD)

    def test_a_registry_unreadable_at_the_interrupt_is_not_read_as_empty(self):
        """#3001 review F1: ``routes.all_routes`` reads an unreadable registry as empty, so the
        step noted nothing written and the rollback left init's route live, ahead of the sharing
        records, for their next heal to put back. Unread, all of it counts as init's."""
        real, broken = pathlib.Path.read_bytes, []

        def read_bytes(path):
            if broken and path == routes.subs_path():
                raise OSError(5, "Input/output error")
            return real(path)

        with mock.patch.object(pathlib.Path, "read_bytes", read_bytes):
            self.interrupt_route_step(after_write=lambda: broken.append(True))
        self.assertIsNone(self.receipt.ours)
        self.assertNotIn("ROLLBACK FAILED", self.interrupted())
        self.assert_settled(OLD)


if __name__ == "__main__":
    unittest.main()
