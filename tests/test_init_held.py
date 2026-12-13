"""`init --held`: a loop on the sweep installed paused, for `setup` to start (#3017).

`init` on its own arms a sweep loop at birth. `setup` arms only after its checks pass, so the
`init` it runs holds the loop: paused, with no arming time, until `arm`.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_one_seat_init as one_seat  # noqa: E402
from diaktoros import app_ingress, config, watch_sweep_ingress  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402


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

    def test_on_repo_hooks_it_changes_nothing(self):
        out = self.install("--held")
        self.assertNotIn("held:", out)
        self.assertFalse(app_ingress.paused(state_mod.state_for(config.load_id("widgets"))))

    def test_held_and_armed_at_once_is_refused_by_the_parser_for_being_both(self):
        """Not for `--held` being unknown, which a parser without it says as well (F4)."""
        def error(_parser, message):
            raise ValueError(message)
        with mock.patch.object(argparse.ArgumentParser, "error", error), \
                self.assertRaisesRegex(ValueError, "^argument --held: not allowed with "
                                                   "argument --arm$"):
            self.run_cli(self.argv("--hooks", "--arm", "--held"))
        self.assertFalse(self.loop_file().exists())


class Died(BaseException):
    """The process ends: no handler in the install catches this."""


class PartOfTheInstall(Held):
    """#3024 review F1, F2: held before the install finishes, or not installed at all."""

    def state(self):
        return state_mod.state_for({"id": "widgets", "repo": "acme/widgets",
                                    "state_dir": str(config.default_state_dir("widgets"))})

    def paused(self):
        return app_ingress.pause_flag(self.state())

    def once(self, how):
        """The marker's removal stops with ``how`` the first time: after the hold, before the
        install has finished. Taking the install back removes it for real."""
        remove, calls = install_marker._remove, []

        def stop(marker):
            calls.append(marker)
            if len(calls) == 1:
                raise how
            return remove(marker)
        return mock.patch.object(install_marker, "_remove", stop)

    def gone(self, out: str):
        self.assertFalse(self.loop_file().exists(), out)
        self.assertEqual(install_marker.state("widgets"), "")
        self.assertEqual(config.all_loops(), [])
        self.assertIs(self.paused(), False)              # and a later `init` is not born paused

    def test_the_loop_is_paused_while_its_install_is_still_marked(self):
        """The interleaving: whoever reads between any two steps sees it refused or paused."""
        seen, remove, write = [], install_marker._remove, app_ingress.set_paused

        def writes(st, value, **also):
            seen.append(("pause", value, install_marker.state("widgets")))
            return write(st, value, **also)

        def removes(marker):
            seen.append(("marker removed", self.paused(), self.loop_file().exists()))
            return remove(marker)
        with mock.patch.object(app_ingress, "set_paused", writes), \
                mock.patch.object(install_marker, "_remove", removes):
            self.install("--ingress", "sweep", "--held")
        self.assertEqual(seen, [("pause", True, "unfinished"), ("marker removed", True, True)])

    def test_a_hold_that_cannot_be_written_takes_the_install_back(self):
        with mock.patch.object(app_ingress, "set_paused", side_effect=OSError("disk full")):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 2, out)
        self.assertIn("init --held stopped: the pause flag could not be written (disk full). "
                      "What it had written was taken back (", out)
        self.assertIn("nothing is installed", out)
        self.assertNotIn("held: paused", out)
        self.gone(out)

    def test_a_hold_that_does_not_read_back_takes_the_install_back(self):
        with mock.patch.object(watch_sweep_ingress, "snapshot", return_value=(False, None)):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 2, out)
        self.assertIn("init --held stopped: the pause flag was written and does not read back "
                      "as set.", out)
        self.gone(out)

    def test_a_flag_that_cannot_be_read_is_not_written_over(self):
        self.state().dir.mkdir(parents=True, exist_ok=True)
        (self.state().dir / app_ingress.FILE).write_text("{not json")
        rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 2, out)
        self.assertIn("the pause flag in its state directory cannot be read", out)
        self.assertEqual((self.state().dir / app_ingress.FILE).read_text(), "{not json")
        self.assertFalse(self.loop_file().exists())

    def test_ctrl_c_after_the_hold_takes_it_back_with_the_rest(self):
        with self.once(KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.gone("")

    def test_a_pause_that_was_there_before_is_left_when_the_install_is_taken_back(self):
        app_ingress.set_paused(self.state(), True)
        with self.once(KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertFalse(self.loop_file().exists())
        self.assertIs(self.paused(), True)

    def test_a_death_before_the_hold_leaves_a_loop_nothing_runs(self):
        with mock.patch.object(app_ingress, "set_paused", side_effect=Died), \
                self.assertRaises(Died):
            self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertTrue(self.loop_file().exists())       # written, and not paused:
        self.assertIs(self.paused(), False)
        self.assertEqual(install_marker.state("widgets"), "unfinished")
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.load_id("widgets")                    # so it is refused wherever it would run

    def test_a_death_after_the_hold_leaves_it_paused_as_well_as_refused(self):
        with mock.patch.object(install_marker, "_remove", side_effect=Died), \
                self.assertRaises(Died):
            self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual((install_marker.state("widgets"), self.paused()), ("unfinished", True))


if __name__ == "__main__":
    unittest.main()
