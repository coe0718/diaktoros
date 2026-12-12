"""`init --held`: a loop on the sweep installed paused, for `setup` to start (#3017).

`init` on its own arms a sweep loop at birth. `setup` arms only after its checks pass, so the
`init` it runs holds the loop: paused, with no arming time, until `arm`.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_one_seat_init as one_seat  # noqa: E402
from diaktoros import app_ingress, config, watch_sweep_ingress  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import install  # noqa: E402


class Held(one_seat.Base):
    def flag(self) -> tuple:
        """``(paused, arming time)`` as the sweep reads them."""
        return watch_sweep_ingress.snapshot(state_mod.state_for(config.load_id("widgets")))

    def test_on_its_own_init_arms_a_sweep_loop_at_birth(self):
        out = self.install("--ingress", "sweep")
        paused, at = self.flag()
        self.assertEqual(paused, False)
        self.assertIsNotNone(at)
        self.assertNotIn("held", out)

    def test_held_it_is_paused_with_no_arming_time_and_says_so(self):
        out = self.install("--ingress", "sweep", "--held")
        self.assertEqual(self.flag(), (True, None))
        self.assertIn("  held: paused until `hermes dk arm --loop widgets`; the watchdog "
                      "delivers nothing for it yet", out)
        self.assertNotIn("could not be recorded", out)

    def test_arm_starts_a_held_loop_and_only_then_is_its_boundary_set(self):
        self.install("--ingress", "sweep", "--held")
        rc, out = self.run_cli(["arm", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)
        paused, at = self.flag()
        self.assertEqual(paused, False)
        self.assertIsNotNone(at)                    # pull requests opened from the arming on

    def test_a_hold_that_cannot_be_written_fails_the_install_and_says_it_is_live(self):
        with mock.patch.object(install.app_ingress, "set_paused", side_effect=OSError("disk")):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 1, out)
        self.assertIn("  ❌ --held: the pause flag could not be written, so this loop is live. "
                      "Hold it: `hermes dk arm --loop widgets --pause`", out)

    def test_a_hold_that_does_not_read_back_fails_the_install_too(self):
        with mock.patch.object(install.app_ingress, "pause_flag", return_value=None):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 1, out)
        self.assertIn("--held: the pause flag could not be written, so this loop is live", out)

    def test_on_repo_hooks_it_changes_nothing(self):
        out = self.install("--held")
        self.assertNotIn("held:", out)
        self.assertFalse(app_ingress.paused(state_mod.state_for(config.load_id("widgets"))))

    def test_held_and_armed_at_once_is_refused_by_the_parser(self):
        with self.assertRaises(SystemExit) as stopped, mock.patch("sys.stderr"):
            self.run_cli(self.argv("--hooks", "--arm", "--held"))
        self.assertEqual(stopped.exception.code, 2)
        self.assertFalse(self.loop_file().exists())


if __name__ == "__main__":
    unittest.main()
