"""A new install does not inherit the last one's pause (#3063).

The pause flag lives in the loop's state directory, which outlives `uninstall`. Since #3024 a
loop that `setup` installed held and never started leaves a pause there as a matter of course,
and a plain `init` of the same id then came up paused while saying it was armed at install.

Two halves. A plain `init` on the sweep arms the loop over whatever is there. And `uninstall`
removes the flag (with the arming time and the held-as id beside it): they are somebody's word
about the install that is gone, not part of the loop's record, which stays without `--purge`.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_held_as as held_as  # noqa: E402
from diaktoros import app_ingress, config, watch_sweep_ingress  # noqa: E402


class Base(held_as.HeldAs):
    def file(self) -> pathlib.Path:
        return self.state().dir / app_ingress.FILE

    def uninstall(self, *extra) -> str:
        rc, out = self.run_cli(["uninstall", "--loop", "widgets", *extra])
        self.assertEqual(rc, 0, out)
        return out


class ArmedAtInstall(Base):
    def born(self, left: dict) -> str:
        """A plain `init` on the sweep over ``left``; armed, with a boundary of its own."""
        self.left(left)
        before = time.time()
        rc, out = self.run_cli(self.argv("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)
        flag = self.flag()
        self.assertIs(flag["paused"], False, out)
        self.assertGreaterEqual(flag[watch_sweep_ingress.KEY], before)
        self.assertFalse(flag.get("held_as"))
        self.assertNotIn("⚠️ paused", out)
        self.assertNotIn("could not be armed", out)
        return out

    def test_over_a_held_install_that_was_never_started(self):
        self.born({"paused": True, "held_as": "run-1", "sweep_armed_at": None})

    def test_over_an_operators_pause_and_an_old_boundary(self):
        self.born({"paused": True, "sweep_armed_at": 5.0})

    def test_over_a_flag_nobody_can_read(self):
        self.left({})
        self.file().write_text("{not json")
        rc, out = self.run_cli(self.argv("--ingress", "sweep"))
        self.assertEqual((rc, self.flag()["paused"]), (0, False), out)

    def test_end_to_end_held_never_started_uninstalled_installed_again(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.uninstall()
        self.install("--ingress", "sweep")
        self.assertEqual(watch_sweep_ingress.snapshot(self.state())[0], False)

    def test_a_flag_that_cannot_be_written_is_said_and_the_loop_is_not_called_armed(self):
        self.left({"paused": True})
        with mock.patch.object(app_ingress, "set_paused", side_effect=OSError("disk full")):
            rc, out = self.run_cli(self.argv("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)                     # installed; what it is, is said
        self.assertIn("  ⚠️ the loop could not be armed at install: its pause flag could not be "
                      "written, so it may be paused", out)
        self.assertIn("`hermes dk arm --loop widgets` starts it", out)
        self.assertIs(self.flag()["paused"], True)

    def test_a_flag_that_does_not_read_back_armed_is_said_too(self):
        for read in ((True, 5.0), (None, None), (False, None)):
            with self.subTest(read=read), \
                    mock.patch.object(watch_sweep_ingress, "snapshot", return_value=read):
                self.assertFalse(watch_sweep_ingress.born_armed(
                    {"id": "widgets", "state_dir": str(self.state().dir)}))

    def test_set_moving_a_loop_onto_the_sweep_keeps_its_pause(self):
        """`mark_armed` still keeps the flag: that loop exists, and its pause is about it."""
        self.install()                                   # on repo hooks
        self.left({"paused": True})
        loop = {**config.load_id("widgets"), "ingress": "sweep"}
        self.assertTrue(watch_sweep_ingress.mark_armed(loop))
        self.assertIs(self.flag()["paused"], True)
        self.assertIsInstance(self.flag()[watch_sweep_ingress.KEY], float)


class Uninstall(Base):
    def test_it_removes_the_flag_and_keeps_the_rest_of_the_state_directory(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        record = self.state().dir / "findings.json"
        record.write_text("{}")
        out = self.uninstall()
        self.assertIn(f"pause flag removed: {self.file()} (with its arming time; they were this "
                      "install's)", out)
        self.assertFalse(self.file().exists())
        self.assertTrue(record.exists())                 # the loop's record: --purge's to remove
        self.assertIn(f"state kept: {self.state().dir}", out)

    def test_with_no_flag_it_says_nothing_and_makes_no_directory(self):
        self.install()                                   # on repo hooks: no flag was written
        made = self.state().dir.exists()
        out = self.uninstall()
        self.assertNotIn("pause flag", out)
        self.assertEqual(self.state().dir.exists(), made)

    def test_keep_config_keeps_it_since_the_loop_is_still_configured(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        out = self.uninstall("--keep-config")
        self.assertNotIn("pause flag", out)
        self.assertEqual(json.loads(self.file().read_text())["held_as"], "run-1")

    def test_a_flag_that_cannot_be_removed_is_named_and_does_not_fail_the_uninstall(self):
        self.install("--ingress", "sweep", "--held")
        with mock.patch.object(pathlib.Path, "unlink", self.only(self.file())):
            out = self.uninstall()
        self.assertIn("pause flag NOT removed (", out)
        self.assertIn(f"may start paused. Remove it by hand: rm -- {self.file()}", out)
        self.assertFalse(self.loop_file().exists())

    def only(self, path: pathlib.Path):
        """``Path.unlink`` that fails for ``path`` alone."""
        real = pathlib.Path.unlink

        def unlink(this, *args, **kwargs):
            if this == path:
                raise PermissionError(13, "Permission denied")
            return real(this, *args, **kwargs)
        return unlink

    def test_purge_still_removes_the_whole_directory(self):
        self.install("--ingress", "sweep", "--held")
        out = self.uninstall("--purge")
        self.assertNotIn("pause flag", out)
        self.assertFalse(self.state().dir.exists())


for _class in (ArmedAtInstall, Uninstall):
    for _name in dir(held_as.HeldAs):                      # the fixtures' own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del Base, _class                                           # not collected a second time

if __name__ == "__main__":
    unittest.main()
