"""#670 (review of #3092, F6): ``pr_infra_rerun`` through every CLI path to the loop file, and
the sweep's re-run obeying what was written there.

``init --pr-infra-rerun``, ``set --pr-infra-rerun`` and ``setup --pr-infra-rerun`` (handed to
init) each persist the value; the loop then loaded from its file re-runs an infrastructure red
head's failed jobs when it is on, and posts nothing when it is off.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from test_ci_infra import HEAD, State  # noqa: E402
from diaktoros import ci_infra, config, gh, main_flake  # noqa: E402
from diaktoros.cli import setup_command as cli_setup  # noqa: E402

KEY = "pr_infra_rerun"
LOOP_ID = "infrarerun"
LOOP_FILE = t.LOOPS_DIR / f"{LOOP_ID}.json"
FOUND = {"tests": {"job": 55, "run": 900, "attempt": 1, "step": "Install bubblewrap"}}


class Cli(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={})
        (t.LOOPS_DIR / "widgets.json").unlink(missing_ok=True)   # one loop per repo
        LOOP_FILE.unlink(missing_ok=True)
        self.addCleanup(LOOP_FILE.unlink, missing_ok=True)

    def cli(self, *argv, settings=None):
        return t.run_cli(t.parser_for(settings).parse_args(list(argv)))

    def init(self, *extra, settings=None):
        return self.cli("init", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST,
                        "--reviewer", t.REVIEWER, "--fixer", t.FIXER,
                        "--reviewer-profile", "reviewer-profile",
                        "--fixer-profile", "fixer-profile",
                        "--token", f"{t.REVIEWER}={t.SEAT_PATS[0]}",
                        "--token", f"{t.FIXER}={t.SEAT_PATS[1]}", *t.READER_ARGS, *extra,
                        settings=settings)

    def written(self):
        return json.loads(LOOP_FILE.read_text()).get(KEY)

    def posts(self) -> int:
        """The re-run POSTs the sweep makes at an infrastructure red head, for the loop as
        loaded from its file now (who re-runs is given: only the flag is under test)."""
        loop = config.by_repo(t.REPO)
        self.assertIsNotNone(loop)
        posted = []
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(main_flake, "rerun_login", return_value="boss"), \
                mock.patch.object(gh, "last_error", return_value=""), \
                mock.patch.object(gh, "api",
                                  side_effect=lambda *_a, method="GET", **_k: posted.append(
                                      method == "POST")):
            ci_infra.act(loop, State(tmp), 7, HEAD, FOUND)
        return sum(posted)

    def test_init_and_set_move_it_and_the_sweep_obeys(self):
        rc, out = self.init()
        self.assertEqual(rc, 0, out)
        self.assertIs(self.written(), True)                     # on by default
        self.assertEqual(self.posts(), 1)
        for value, want, posts in (("off", False, 0), ("on", True, 1)):
            with self.subTest(value=value):
                rc, out = self.cli("set", "--loop", LOOP_ID, "--pr-infra-rerun", value)
                self.assertEqual(rc, 0, out)
                self.assertIs(self.written(), want)
                self.assertEqual(self.posts(), posts)

    def test_init_takes_the_flag_else_the_plugin_setting(self):
        rc, out = self.init("--pr-infra-rerun", "off")
        self.assertEqual(rc, 0, out)
        self.assertIs(self.written(), False)
        self.assertEqual(self.posts(), 0)
        LOOP_FILE.unlink()
        rc, out = self.init(settings={KEY: False})
        self.assertEqual(rc, 0, out)
        self.assertIs(self.written(), False)
        self.assertEqual(self.posts(), 0)

    def test_setup_hands_init_the_flag(self):
        for value in ("on", "off"):
            args = t.parser_for({}).parse_args(["setup", "--repo", t.REPO,
                                                "--pr-infra-rerun", value])
            argv, _ = cli_setup._setup_init_argv(args, t.REPO, LOOP_ID, interactive=False)
            self.assertIn(f"--pr-infra-rerun={value}", argv)
        args = t.parser_for({}).parse_args(["setup", "--repo", t.REPO])
        argv, _ = cli_setup._setup_init_argv(args, t.REPO, LOOP_ID, interactive=False)
        self.assertFalse([a for a in argv if a.startswith("--pr-infra-rerun")])


if __name__ == "__main__":
    unittest.main()
