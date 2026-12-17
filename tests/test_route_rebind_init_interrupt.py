"""#2999 (#2996 review F11): Ctrl-C inside init's route step, then a rebind before the rollback.

``init_routes.write`` caught only ``Exception``, so a Ctrl-C inside the route writes left the
rebind lock with ``receipt.ours`` unset. The interrupt rollback runs later, after the lock is let
go, and read the unset receipt as "all of it is init's": it put the snapshot from before init back
unconditionally, over a rebind another loop sharing the App route had completed in between. The
route step now notes what it had written before the interrupt leaves the lock, from a strict read
of the registry (#3001 review F1). If it cannot read it just then, the rollback judges the App
route by the sharing records, and reports it when they cannot say (#3001 review F3, F4). The
rollback reads the registry strictly too: one it cannot read fails it, rather than reading as a
route missing before init (#3001 round 3).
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

    def interrupt_route_step(self, after_write=None, mend=None):
        """init's route step, with Ctrl-C after its App registry write (and ``after_write``);
        ``mend`` runs once the interrupt has left the step."""
        self.receipt = init_routes.Receipt([APP])

        def install():
            self.write(NEW)
            if after_write:
                after_write()
            raise KeyboardInterrupt

        with self.assertRaises(KeyboardInterrupt):
            init_routes.write(self.a, self.receipt, install, self.fail)
        if mend:
            mend()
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

    def interrupt_unreadable(self):
        """The registry unreadable from the App route's write until the interrupt has left the
        step (a directory in its place), for every way of reading it (#3001 review F4)."""
        subs, aside = routes.subs_path(), routes.subs_path().with_name("aside")

        def broken():
            subs.rename(aside)
            subs.mkdir()
            self.assertEqual(routes.all_routes(), {})        # the old read: "nothing written"
            with self.assertRaises(OSError):
                routes._parse_for_write(subs, subs.read_bytes())

        self.interrupt_route_step(after_write=broken, mend=lambda: (subs.rmdir(), aside.rename(subs)))
        self.assertIsNone(self.receipt.ours)

    def test_a_registry_unreadable_at_the_interrupt_is_not_read_as_empty(self):
        """#3001 review F1: ``routes.all_routes`` reads an unreadable registry as empty, so the
        step noted nothing written and the rollback left init's route live, ahead of the sharing
        records, for their next heal to put back. Unread, the sharing records still at the route
        from before init say the live one is init's."""
        self.interrupt_unreadable()
        self.assertNotIn("ROLLBACK FAILED", self.interrupted())
        self.assert_settled(OLD)

    def test_a_rebind_after_an_unread_interrupt_is_kept(self):
        """#3001 review F3: unread, the rollback put the route from before init back over a
        rebind completed since. Both sharing records hold the live route: it was rebound."""
        self.interrupt_unreadable()
        self.rebind_through_b()
        out = self.interrupted()
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assertIn(f"route {APP}: rebound since init wrote it, so left as it is", out)
        self.assert_settled(NEWER)

    def test_an_unread_interrupt_the_records_cannot_settle_is_reported(self):
        """Unread, with the sharing records disagreeing, the route is left as it is, and said."""
        self.interrupt_unreadable()
        route_intent.record(self.c, {APP: dict(self.live(), events=NEWER)})
        out = self.interrupted()
        self.assertIn("ROLLBACK FAILED", out)
        self.assertIn(f"could NOT tell whether route {APP} is still init's", out)
        self.assertEqual(self.live()["events"], NEW)


    def fail_next_registry_read(self, skip=0) -> list:
        """The read of the registry after the next ``skip`` fails, either way it is read.
        Holds the reads left to skip; empty once one has failed."""
        subs, armed = routes.subs_path(), [skip]
        for method in ("read_text", "read_bytes"):
            def read(path, *args, _real=getattr(pathlib.Path, method),   # noqa: B008  this turn's
                     **kwargs):
                if armed and path == subs and armed[0]:
                    armed[0] -= 1
                elif armed and path == subs:
                    armed.clear()
                    raise OSError(5, "Input/output error")
                return _real(path, *args, **kwargs)
            patcher = mock.patch.object(pathlib.Path, method, read)
            patcher.start()
            self.addCleanup(patcher.stop)
        return armed

    def test_an_unreadable_rollback_read_is_not_a_route_missing_before_init(self):
        """#3001 round 3: with no route before init, an unread interrupt, a rebind since and the
        rollback's own read failing, ``routes.route`` read the live route as missing, the same as
        before init, and the rollback deleted the rebind, reporting success."""
        routes.restore_entries({APP: None})             # no App route before init
        self.interrupt_unreadable()
        self.assertIsNone(self.receipt.held[APP])
        self.rebind_through_b()
        armed = self.fail_next_registry_read()
        out = self.interrupted()
        self.assertEqual(armed, [])
        self.assertIn("ROLLBACK FAILED", out)
        self.assertIn("could NOT read the route registry", out)
        self.assert_settled(NEWER)

    def test_an_unreadable_rollback_read_leaves_the_routes_and_says_so(self):
        """The same failure with the step's writes noted: nothing is put back, and it is said."""
        self.interrupt_route_step()
        armed = self.fail_next_registry_read()
        out = self.interrupted()
        self.assertEqual(armed, [])
        self.assertIn("could NOT read the route registry", out)
        self.assertEqual(self.live()["events"], NEW)


    def test_the_step_reads_the_registry_strictly_too(self):
        """Unread at the step's start, a live route was held as missing; unread after its
        writes, as "init wrote nothing". Either now fails the step, undone under the lock."""
        armed = self.fail_next_registry_read()
        with self.assertRaises(OSError):
            init_routes.write(self.a, init_routes.Receipt([APP]), self.fail, self.fail)
        self.assertEqual(armed, [])
        undone = []

        def install():
            self.write(NEW)
            armed.append(0)
            return [APP]

        with self.assertRaises(OSError):
            init_routes.write(self.a, init_routes.Receipt([APP]), install, lambda: undone.append(1))
        self.assertEqual((armed, undone), ([], [1]))


    def test_the_step_records_what_it_read_strictly(self):
        """#3001 round 4: recording read the registry a third time, best-effort, so a failure on
        that read alone recorded and shared nothing while the step succeeded, for a sharing
        loop's heal to undo the install."""
        def install():
            self.write(NEW)
            self.armed = self.fail_next_registry_read(skip=1)    # the read after the strict one
            return [APP]

        init_routes.write(self.a, init_routes.Receipt([APP]), install, self.fail)
        self.armed.clear()
        for loop in (self.a, self.b, self.c):
            self.assertEqual(route_intent.load(loop)[APP]["events"], NEW, loop["id"])
        for loop in (self.b, self.c):
            self.assertEqual(route_intent.heal(loop), [], loop["id"])
        self.assertEqual(self.live()["events"], NEW)


if __name__ == "__main__":
    unittest.main()
