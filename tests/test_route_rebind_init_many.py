"""#2996 review F9: init's take-back across several loops sharing an App route.

init's route step records the App route it writes in every sharing loop's intent record, and a
later step's failure takes those records back. The take-back put each readable record back in
turn; when a later one could not be read or written, the route was left as init wrote it (F8),
but the records already put back held the old entry, so their next heal put it back live over
the route, and the loops' heals could then undo one another. Now the records are put back all or
none (``cli.init_routes._put_back_shared``).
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
from diaktoros import config, route_intent  # noqa: E402
from diaktoros.cli import init_routes  # noqa: E402

APP, OLD, NEW = shared.APP, single.OLD, single.NEW


class ManySharing(unittest.TestCase):
    """``self.a`` is being installed; ``self.b`` (gadgets) and ``self.c`` (gizmos) share its
    App's route. The take-back reaches gadgets first (sorted); the old one reached gizmos first."""

    write, live = shared.SharedAppRoute.write, shared.SharedAppRoute.live
    failed_shims, route_step_failed = single.LaterStep.failed_shims, single.LaterStep.route_step_failed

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
        self.receipt = init_routes.Receipt([APP])
        init_routes.write(self.a, self.receipt, lambda: (self.write(NEW), [APP])[1],
                          self.route_step_failed)
        for loop in (self.b, self.c):
            self.assertEqual(route_intent.load(loop)[APP]["events"], NEW)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = pathlib.Path(tmp.name) / "widgets.json"
        self.config.write_text("{}")

    def sharing(self):
        return (self.b, self.c)

    def assert_all_agree(self, events, out: str):
        """Every sharing record holds the route as it is live, so no heal of any of them puts
        anything back, however many times or in whatever order they run."""
        for loop in self.sharing():
            self.assertEqual(route_intent.load(loop)[APP]["events"], events, loop["id"])
        self.assertEqual(self.live()["events"], events)
        for loop in self.sharing() + tuple(reversed(self.sharing())):
            self.assertEqual(route_intent.heal(loop), [], loop["id"])
        self.assertEqual(self.live()["events"], events)

    def unreadable_during_rollback(self, failing: str) -> str:
        real = route_intent.load

        def load(loop):
            if loop["id"] == failing:
                raise route_intent.IntentError(f"{failing} record is unreadable (EIO)")
            return real(loop)

        with mock.patch.object(route_intent, "load", load):
            code, out = self.failed_shims()          # the read fails only during the rollback
        self.assertEqual(code, 2, out)
        self.assertIn("ROLLBACK FAILED", out)
        self.assertRegex(out, f"could NOT put back .*{failing}.*route {APP} left as init wrote "
                              "it, to match them")
        return out

    def test_an_unreadable_record_read_last_leaves_every_record_with_the_route(self):
        out = self.unreadable_during_rollback("gizmos")   # after gadgets was readable
        self.assert_all_agree(NEW, out)

    def test_an_unreadable_record_read_first_leaves_every_record_with_the_route(self):
        out = self.unreadable_during_rollback("gadgets")  # the old order put gizmos back first
        self.assert_all_agree(NEW, out)

    def failing_write(self, failing: str, *, undo_too: bool = False):
        """``_write`` fails for ``failing``'s record (and, with ``undo_too``, for every write
        after that), so the take-back fails midway through putting the records back."""
        real, broken = route_intent._write, []

        def write(target, loop, entries, written=None):
            if loop["id"] == failing or (undo_too and broken):
                broken.append(loop["id"])
                raise OSError(f"{loop['id']}: read-only file system")
            return real(target, loop, entries, written)

        return mock.patch.object(route_intent, "_write", write)

    def test_a_write_that_fails_midway_sets_the_records_put_back_to_init_again(self):
        with self.failing_write("gizmos"):                 # gadgets is written first
            code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assertRegex(out, f"could NOT put back .*gizmos.*route {APP} left as init wrote it, "
                              "to match them")
        self.assertNotIn("gadgets", out)
        self.assert_all_agree(NEW, out)

    def test_a_midway_failure_whose_undo_fails_too_says_the_records_disagree(self):
        with self.failing_write("gizmos", undo_too=True):
            code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assertRegex(out, "gadgets.*could not be set to init's again")
        self.assertIn(f"route {APP} left as init wrote it, but the records disagree on it", out)
        self.assertNotIn("to match them", out)

    def test_every_readable_record_is_put_back_with_the_route(self):
        code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assert_all_agree(OLD, out)
        self.assertNotIn(APP, route_intent.load(self.a) or {})


if __name__ == "__main__":
    unittest.main()
