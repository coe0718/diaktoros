"""`setup --new` installs the loop or stops, and a loop that cannot be held is not installed
(#3024 review: F2, F3, F5).

`setup` keeps a loop that is already there and goes on to its checks and its arm step. That is
right for a person re-running it, and wrong for a caller that then acts on "the loop this run
installed": the wizard starts the loop itself, and must never start one that somebody else
installed and is holding. With `--new`, status 0 means this run installed it.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_setup as base  # noqa: E402
import test_setup_no_fixer as no_fixer  # noqa: E402
import test_start_review_setup as wizard  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import setup_command  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402


def meanwhile(test, other, when=lambda argv: True):
    """``setup_command._verb`` patched so that ``other()`` happens once, just before the first
    verb ``when`` picks: somebody else's command landing between two of this run's steps."""
    real, done = setup_command._verb, []

    def verb(*argv):
        if not done and when(argv):
            done.append(argv)
            with mock.patch.object(setup_command, "_verb", real):
                other()
        return real(*argv)
    patched = mock.patch.object(setup_command, "_verb", verb)
    patched.start()
    test.addCleanup(patched.stop)


class New(no_fixer.NoFixer):
    def sweep(self, *extra) -> tuple[int, str]:
        return self.setup_cli(*self.flags("--ingress", "sweep", *extra))

    def held(self) -> bool:
        return app_ingress.paused(state_mod.state_for(config.load_id(base.LOOP_ID)))

    def test_with_no_loop_there_it_installs_one_as_setup_does(self):
        rc, out = self.sweep("--new")
        self.assertEqual((rc, self.held(), self.ran), (0, True, ["doctor", "selftest"]), out)

    def test_a_loop_that_is_there_is_refused_not_kept(self):
        self.sweep()
        before, self.ran[:] = base.LOOP_FILE.read_bytes(), []
        rc, out = self.sweep("--new", "--arm")
        self.assertEqual((rc, self.ran), (2, []), out)           # no check run, nothing armed
        self.assertIn(f"   ❌ loop {base.LOOP_ID!r} is already there, and --new installs one or "
                      f"stops. Nothing was changed; see `hermes dk status --loop {base.LOOP_ID}`",
                      out)
        self.assertNotIn("kept as it is", out)
        self.assertEqual((base.LOOP_FILE.read_bytes(), self.held()), (before, True))
        rc, out = self.sweep("--arm")                            # without it: kept, as before
        self.assertEqual((rc, self.ran[-1]), (0, "arm"), out)
        self.assertIn("kept as it is", out)

    def test_one_that_appears_after_setup_looked_is_refused_by_init(self):
        """Under the install lock, where `init` looks again: `setup` stops on its status."""
        def other():
            rc, out = self.sweep()
            self.assertEqual(rc, 0, out)
            self.ran.clear()
        meanwhile(self, other, lambda argv: argv[0] == "init" and "--dry-run" not in argv)
        rc, out = self.sweep("--new", "--arm")
        self.assertEqual((rc, self.ran), (2, []), out)
        self.assertIn(f"refused: loop {base.LOOP_ID!r} already exists", out)
        self.assertIn("setup stopped: init failed", out)
        self.assertTrue(self.held())                             # the other's, as they left it

    def test_a_loop_that_cannot_be_held_stops_setup_with_nothing_installed(self):
        """F2, end to end: no check runs on a live loop, and nothing says "before arming"."""
        with mock.patch.object(app_ingress, "set_paused", side_effect=OSError("disk full")):
            rc, out = self.sweep("--arm")
        self.assertEqual((rc, self.ran), (2, []), out)
        self.assertIn("init --held stopped: the pause flag could not be written (disk full)", out)
        self.assertIn("setup stopped: init failed", out)
        self.assertNotIn("stopped before arming", out)
        self.assertNotIn("setup complete", out)
        self.assertFalse(base.LOOP_FILE.exists())
        self.assertEqual(install_marker.state(base.LOOP_ID), "")


class TheWizard(wizard.Step):
    """F3, F5: it starts the loop its own `setup` installed, and no other."""

    def paused(self) -> bool:
        return app_ingress.paused(state_mod.state_for(config.load_id("widgets")))

    def test_the_same_loop_installed_and_held_by_someone_else_meanwhile_is_not_started(self):
        """It matches everything the read-back compares. Its owner is holding it."""
        def other(argv=()):
            rc = setup_command._verb(*[part for part in argv if part != "--new"])
            self.assertEqual((rc, self.paused(), self.ran), (0, True, ["doctor", "selftest"]))
            self.ran.clear()
        real = setup_command._verb

        def verb(*argv):                     # the wizard's own command, run first by another
            if argv[0] == "setup" and "--new" in argv:
                with mock.patch.object(setup_command, "_verb", real):
                    other(argv)
            return real(*argv)
        with mock.patch.object(setup_command, "_verb", verb):
            code, out = self.step(["y", self.reviewer, "", "y"])
        self.assertEqual((code, self.ran), (2, []), out)
        self.assertTrue(self.paused(), "the wizard started a loop it did not install")
        self.assertIn("is already there, and --new installs one or stops", out)
        self.assertIn("The install did not finish", out)
        self.assertNotIn("armed:", out)
        self.assertNotIn("The loop is installed", out)

    def test_the_command_it_shows_for_a_rerun_is_one_that_may_pick_up(self):
        self.fail_check = "doctor"
        _code, out = self.step(["y", self.reviewer, "", "y"])
        shown = out[out.index("picks up from the token files: `"):]
        self.assertIn("hermes dk setup --no-fixer", shown)
        self.assertNotIn("--new", shown)


for _class, _base in ((New, no_fixer.NoFixer), (TheWizard, wizard.Step)):
    for _name in dir(_base):                               # the fixtures' own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class, _base              # or the loader collects both a second time

if __name__ == "__main__":
    unittest.main()
