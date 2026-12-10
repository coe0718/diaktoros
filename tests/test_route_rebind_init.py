"""#2996 review F6: a later init step's rollback of a shared App route.

init's route step records the App route it writes in every sharing loop's intent record. A later
step (the gate shims, the repo hooks, Ctrl-C) then took the install back by restoring a snapshot
of the registry read before the lock, outside it, and forgetting only this loop's record. The
other loop kept the failed install's entry, and its next heal put that entry back live; and a
rebind completed in between was undone. The rollback now runs under the lock and takes back
only what is still init's (``cli.init_routes``).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import tempfile
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_route_rebind_app as shared  # noqa: E402
from diaktoros import prompts, route_intent, route_rebind, routes  # noqa: E402
from diaktoros.cli import common as cli_common, init_interrupt, init_routes, install  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402
from diaktoros.gate import shims as gate_shims  # noqa: E402

APP, OLD, OTHER = shared.APP, ["pull_request"], "dk-gadgets-extra"
NEW, NEWER = ["pull_request", "issues"], ["pull_request", "issues", "push"]


class LaterStep(unittest.TestCase):
    """``self.a`` is being installed; ``self.b`` already shares the App's route."""

    write, live = shared.SharedAppRoute.write, shared.SharedAppRoute.live

    def setUp(self):
        shared.SharedAppRoute.setUp(self)
        route_intent.path(self.a).unlink()           # a first install: no record of its own yet
        self.receipt = init_routes.Receipt([APP])
        init_routes.write(self.a, self.receipt, lambda: (self.write(NEW), [APP])[1],
                          self.route_step_failed)  # init's route step, as ``_init_write`` runs it
        self.assertEqual(route_intent.load(self.b)[APP]["events"], NEW)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = pathlib.Path(tmp.name) / "widgets.json"
        self.config.write_text("{}")

    def route_step_failed(self):
        self.fail("init's route step failed")

    def rebind_through_b(self):
        """Another loop completes a rebind of the shared route after init's route step."""
        with route_rebind.rebinding(self.b):
            self.write(NEWER)
            route_intent.record_live(self.b, [APP])

    def failed_shims(self) -> tuple:
        out = io.StringIO()
        with mock.patch.object(gate_shims, "install", side_effect=OSError("disk full")), \
                mock.patch.object(gate_shims, "remove"), contextlib.redirect_stdout(out):
            code = install._init_install_shims(self.a, self.config, None, self.receipt, [APP])
        return code, out.getvalue()

    def failed_hooks(self) -> tuple:
        out = io.StringIO()
        args = types.SimpleNamespace(hooks=True, admin_token=None, arm=False)
        with mock.patch.object(cli_common, "_install_hooks", side_effect=RuntimeError("no hooks")), \
                contextlib.redirect_stdout(out):
            code = install._init_install_hooks(args, self.a, self.config, None, self.receipt, [APP])
        return code, out.getvalue()

    def interrupted(self) -> str:
        """Ctrl-C's rollback (``init_interrupt.take_back``) with the loop still marked."""
        marker = pathlib.Path(self.config.parent / "marker")
        marker.write_text("")
        was = {"intent": init_interrupt.ABSENT, "shims": {}}
        out = io.StringIO()
        with mock.patch.object(install_marker, "path", return_value=marker), \
                contextlib.redirect_stdout(out):
            init_interrupt.take_back(self.a, self.receipt, was, hooks_as=None, hooking=False)
        return out.getvalue()

    def assert_back_before_init(self):
        self.assertEqual(self.live()["events"], OLD)
        self.assertEqual(route_intent.load(self.b)[APP]["events"], OLD)
        self.assertEqual(route_intent.heal(self.b), [])  # nothing of the failed install to put back
        self.assertEqual(self.live()["events"], OLD)
        self.assertNotIn(APP, route_intent.load(self.a) or {})  # the loop being installed

    def assert_rebind_kept(self, out: str):
        self.assertEqual(self.live()["events"], NEWER)
        self.assertEqual(route_intent.load(self.b)[APP]["events"], NEWER)
        self.assertEqual(route_intent.heal(self.b), [])
        self.assertEqual(self.live()["events"], NEWER)
        self.assertIn(f"route {APP}: rebound since init wrote it, so left as it is", out)

    def test_a_failed_shim_step_takes_the_shared_record_back_with_the_route(self):
        code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assert_back_before_init()

    def test_a_failed_hook_step_takes_the_shared_record_back_with_the_route(self):
        code, out = self.failed_hooks()
        self.assertEqual(code, 2, out)
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assert_back_before_init()

    def test_an_interrupt_takes_the_shared_record_back_with_the_route(self):
        out = self.interrupted()
        self.assertNotIn("ROLLBACK FAILED", out)
        self.assert_back_before_init()

    def test_a_failed_shim_step_keeps_a_rebind_completed_since(self):
        self.rebind_through_b()
        code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assert_rebind_kept(out)

    def test_a_failed_hook_step_keeps_a_rebind_completed_since(self):
        self.rebind_through_b()
        code, out = self.failed_hooks()
        self.assertEqual(code, 2, out)
        self.assert_rebind_kept(out)

    def test_an_interrupt_keeps_a_rebind_completed_since(self):
        self.rebind_through_b()
        self.assert_rebind_kept(self.interrupted())

    def assert_left_together(self, out: str):
        """A sharing record not put back keeps the App route with it, and says so: the two
        agree, so the next heal (the read back) puts nothing of init's back unreported."""
        self.assertIn("ROLLBACK FAILED", out)
        self.assertRegex(out, f"could NOT put back .*gadgets.*route {APP} left as init wrote it")
        self.assertEqual(route_intent.load(self.b)[APP]["events"], NEW)
        self.assertEqual(self.live()["events"], NEW)
        self.assertEqual(route_intent.heal(self.b), [])
        self.assertEqual(self.live()["events"], NEW)

    def test_a_take_back_that_cannot_write_a_record_says_so(self):
        with mock.patch.object(route_intent, "atomic_write", side_effect=OSError("read-only")):
            code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        self.assert_left_together(out)

    def test_a_sharing_record_that_cannot_be_read_just_then_fails_the_take_back(self):
        """Round 6, F8: an unreadable sharing record was skipped as if moved, after the registry
        was put back; once it read again, that loop's heal put init's entry back live."""
        real = route_intent.load

        def load(loop):
            if loop["id"] == "gadgets":
                raise route_intent.IntentError("gadgets record is unreadable (EIO)")
            return real(loop)

        with mock.patch.object(route_intent, "load", load):
            code, out = self.failed_shims()             # the read fails only during the rollback
        self.assertEqual(code, 2, out)
        self.assert_left_together(out)

    def other_route(self) -> dict:
        return routes.new_route(OTHER, profile="default", prompt=prompts.APP_EVENTS,
                                events=["push"], script="gate_app.py", deliver="telegram",
                                host=shared.HOST)

    def test_a_later_rebind_of_another_route_in_a_sharing_record_is_kept(self):
        """Round 5, F7: the take-back put the sharing record's whole bytes back, so a rebind of
        another of that loop's routes after init's route step lost its record."""
        with route_rebind.rebinding(self.b):
            route_intent.record(self.b, {OTHER: self.other_route()})
        code, out = self.failed_shims()
        self.assertEqual(code, 2, out)
        record = route_intent.load(self.b)
        self.assertEqual(record[APP]["events"], OLD)    # init's entry is taken back
        self.assertEqual(record[OTHER]["deliver"], "telegram")   # the later rebind is kept
        self.assertEqual(self.live()["events"], OLD)

    def test_a_later_forget_of_another_route_in_a_sharing_record_is_kept(self):
        with route_rebind.rebinding(self.b):
            route_intent.record(self.b, {OTHER: self.other_route()})
        self.receipt = init_routes.Receipt([APP])        # init's route step, after that record
        init_routes.write(self.a, self.receipt, lambda: (self.write(NEWER), [APP])[1],
                          self.route_step_failed)
        route_intent.forget(self.b, [OTHER])             # the operator retires it since
        code, out = self.failed_hooks()
        self.assertEqual(code, 2, out)
        record = route_intent.load(self.b)
        self.assertNotIn(OTHER, record)
        self.assertEqual(record[APP]["events"], NEW)     # back to what it was before this init

if __name__ == "__main__":
    unittest.main()
