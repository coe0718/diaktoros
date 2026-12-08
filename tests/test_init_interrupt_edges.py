#!/usr/bin/env python3
"""Issue #2920, the edges of an interrupted ``init``'s rollback (review round 1 on #2960).

``test_init_interrupt``'s fixture. These are the cases where "take everything back" would be
the wrong thing to do, or cannot be finished: the install had already finished, a file was
there before the install, the config cannot be removed, the rollback itself is ended.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import shlex
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_init_interrupt as base  # noqa: E402
from diaktoros import config, routes  # noqa: E402
from diaktoros.cli import common as cli_common, init_interrupt  # noqa: E402
from test_shield import HOLD  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402
from diaktoros.gate import shims as gate_shims  # noqa: E402

LOOP_ID, LOOP_FILE, after = base.LOOP_ID, base.LOOP_FILE, base.after
UNFINISHED = "It is marked unfinished and is not run."


def config_cannot_be_removed():
    """The loop's config refuses to be unlinked; every other file is removed as usual."""
    real = pathlib.Path.unlink

    def unlink(self, *args, **kwargs):
        if self == LOOP_FILE:
            raise PermissionError(13, "config cannot be removed")
        return real(self, *args, **kwargs)
    return patch.object(pathlib.Path, "unlink", unlink)


class Edges(base.Interrupt):
    def uninstall_as_printed(self, out: str, expect: str):
        printed = next(line.strip() for line in out.splitlines() if "dk uninstall" in line)
        self.assertEqual(printed, f"hermes dk uninstall --loop {LOOP_ID}{expect}")
        rc, gone = t.run_cli(t.parser_for(None).parse_args(shlex.split(printed)[2:]))
        self.assertEqual((rc, LOOP_FILE.exists(), self.world()["hooks"]), (0, False, []), gone)

    def test_once_the_marker_is_gone_nothing_is_undone_and_the_loop_is_installed(self):
        """F1: Ctrl-C right after the marker's removal used to roll a finished install back
        with no marker. With the config then refusing to go, that left an unmarked half of a
        loop, which setup kept as installed."""
        for name, also in (("the rollback could run", None),
                           ("the config could not be removed", config_cannot_be_removed)):
            with self.subTest(name), after(install_marker, "_remove"):
                if also:
                    with also():
                        rc, out = self.setup_cli(*self.flags(*self.ADMIN))
                else:
                    rc, out = self.setup_cli(*self.flags(*self.ADMIN))
                self.assertEqual(rc, 130, out)
                self.assertIn("\ninit interrupted after the install had finished: the loop is "
                              "installed.\n", out)
                self.assertIn("Run it again to go on", out)
                for absent in ("taken back", "ROLLBACK FAILED", UNFINISHED, "uninstall"):
                    self.assertNotIn(absent, out)
                # Whole, and not marked: its routes, its shims and its hooks are all there.
                loop = config.load_id(LOOP_ID)
                self.assertEqual(install_marker.state(LOOP_ID), "")
                self.assertTrue(all(routes.route(name) for name in cli_common._routes_of(loop).values()))
                self.assertEqual([gate_shims.state(gate_shims.home_for(profile), script)[0]
                                  for profile, script in gate_shims.wanted(loop)], ["ok", "ok"])
                self.assertEqual(len(self.world()["hooks"]), 2)
                rc, out = self.setup_cli(*self.flags(*self.ADMIN))
                self.assertEqual(rc, 0, out)
                t.run_cli(t.parser_for(None).parse_args(
                    ["uninstall", "--loop", LOOP_ID, *self.ADMIN]))

    def test_a_config_that_cannot_be_removed_stays_marked_and_setup_names_the_uninstall(self):
        """The real unlink failing, partway through: the rest is undone, the loop stays marked
        and is refused, and the command setup prints takes it back."""
        with self.posting(2), config_cannot_be_removed():
            rc, out = self.setup_cli(*self.flags(*self.ADMIN))
        self.assertEqual((rc, install_marker.state(LOOP_ID)), (130, "unfinished"), out)
        self.assertIn("ROLLBACK FAILED — inspect before retrying: config: [Errno 13] config "
                      "cannot be removed\n", out)
        self.assertIn(UNFINISHED, out)
        self.assertEqual(self.world()["hooks"], [], "the hooks were still removed")
        with self.assertRaisesRegex(config.ConfigError, "did not finish"):
            config.load_id(LOOP_ID)
        rc, kept = self.setup_cli(*self.flags(*self.ADMIN), "--yes")
        self.assertNotEqual(rc, 0, "setup does not keep it as an installed loop")
        self.uninstall_as_printed(out, f" --admin-token {t.FIXER}")

    def test_a_gate_shim_that_was_there_before_is_never_removed(self):
        """F2: the rollback removed every shim the loop wants, also ones it had not written:
        Ctrl-C before the config was even written deleted two shims that were already there."""
        self.assertEqual(self.setup_cli(*self.flags())[0], 0)      # for the shims' paths
        loop = config.load_id(LOOP_ID)
        paths = sorted(gate_shims.state(gate_shims.home_for(profile), script)[1]
                       for profile, script in gate_shims.wanted(loop))
        current = {path: path.read_bytes() for path in paths}
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        self.assertFalse(any(path.exists() for path in paths))
        older = {path: body + b"# an older release wrote this\n" for path, body in current.items()}
        cases = (("current, before the config", current, 0o700,
                  lambda: patch.object(cli_common, "_write_config", side_effect=KeyboardInterrupt)),
                 ("current, after the shim step", current, 0o700,
                  lambda: after(gate_shims, "install")),
                 ("an older one the install rewrote", older, 0o750,
                  lambda: after(gate_shims, "install")))
        for name, there, mode, interrupt in cases:
            for path, body in there.items():
                path.write_bytes(body)
                path.chmod(mode)
            with self.subTest(name), interrupt():
                rc, out = self.setup_cli(*self.flags())
                self.assertEqual((rc, LOOP_FILE.exists()), (130, False), out)
                self.assertEqual({path: (path.read_bytes(), path.stat().st_mode & 0o777)
                                  for path in paths},
                                 {path: (body, mode) for path, body in there.items()})
        for path in paths:
            path.unlink()

    def test_a_rollback_ended_by_ctrl_c_says_what_was_not_undone_and_the_loop_stays_marked(self):
        """F3: past the shield's grace a Ctrl-C ends a rollback that is waiting (here on the
        route registry). ``test_shield`` holds that lock for real; this is what init then says
        and leaves."""
        with after(gate_shims, "install"), patch.object(
                routes, "restore_entries", side_effect=KeyboardInterrupt):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual((rc, install_marker.state(LOOP_ID)), (130, "unfinished"), out)
        self.assertIn("\ninit interrupted, and its rollback was stopped: Ctrl-C ended it after "
                      "more than 10s, on routes. NOT UNDONE: routes, route intent, config. The "
                      "loop is still marked unfinished.\n", out)
        self.assertIn(UNFINISHED, out)
        self.assertNotIn("nothing is installed", out)
        self.uninstall_as_printed(out, "")

    def test_a_rollback_stuck_behind_a_held_lock_ends_by_itself_with_no_second_ctrl_c(self):
        """Round 2, F3: a later Ctrl-C could end a stalled rollback, but with nobody there it
        waited for good, holding init and the install lock. Here another process really holds
        the route registry's lock, taken once the install is past its own route writes, and
        nothing is sent: the step is ended on its own, and what is left is a marked loop."""
        lock = routes.subs_path().with_name(routes.subs_path().name + ".lock")
        real, holders = gate_shims.install, []

        def then_the_lock_is_taken(loop, *args, dry_run=False, **kwargs):
            lines = real(loop, *args, dry_run=dry_run, **kwargs)
            if dry_run:
                return lines
            holder = subprocess.Popen([sys.executable, "-c", HOLD, str(lock)],
                                      stdout=subprocess.PIPE, text=True)
            holders.append(holder)
            self.addCleanup(holder.wait)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline(), "held\n")
            holder.stdout.close()
            raise KeyboardInterrupt
        started = time.monotonic()
        with patch.object(gate_shims, "install", then_the_lock_is_taken), \
                patch.object(init_interrupt, "STEP_LIMIT", 0.5):
            rc, out = self.setup_cli(*self.flags())
        self.assertLess(time.monotonic() - started, 30)
        self.assertIsNone(holders[0].poll(), "the lock was held throughout: nothing let go")
        self.assertEqual((rc, install_marker.state(LOOP_ID)), (130, "unfinished"), out)
        self.assertIn("\ninit interrupted, and its rollback was stopped: routes was not finished "
                      "after 0.5s. NOT UNDONE: routes, route intent, config. The loop is still "
                      "marked unfinished.\n", out)
        self.assertIn(UNFINISHED, out)
        self.assertEqual((signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)),
                         (signal.SIG_DFL, (0.0, 0.0)))
        self.assertIs(signal.getsignal(signal.SIGINT), base.HANDLER)
        holders[0].kill()
        holders[0].wait()
        self.uninstall_as_printed(out, "")


for _name in dir(base.Interrupt):      # each module runs its own tests
    if _name.startswith("test_") and _name not in vars(Edges):
        setattr(Edges, _name, None)

if __name__ == "__main__":
    unittest.main()
