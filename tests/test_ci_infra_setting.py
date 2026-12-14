"""#670 (review of #3092, F6, F7): ``pr_infra_rerun`` and ``ci_setup_steps`` through every
path to the loop file, and the sweep obeying what was written there.

``init``, ``set`` and the real ``setup`` (which runs init) each persist the values; the loop then
loaded from its file re-runs an infrastructure red head's failed jobs when ``pr_infra_rerun`` is
on and posts nothing when it is off, and counts a failed step as setup only when its exact name
is in ``ci_setup_steps``.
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
import test_setup as ts  # noqa: E402  (its Setup fixture, borrowed below, not re-run)
from test_ci_infra import HEAD, INSTALL, TESTS, State, red  # noqa: E402
from diaktoros import ci_infra, config, gh, main_flake  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402

KEY = "pr_infra_rerun"
LOOP_ID = "infrarerun"
LOOP_FILE = t.LOOPS_DIR / f"{LOOP_ID}.json"
FOUND = {"tests": {"job": 55, "run": 900, "attempt": 1, "step": "Install bubblewrap"}}
STEPS = ["Install bubblewrap", "Install ruff (lint)"]


def posts(test, loop) -> int:
    """The re-run POSTs the sweep makes at an infrastructure red head for ``loop`` (who re-runs
    is given: only the flag is under test)."""
    posted = []
    with tempfile.TemporaryDirectory() as tmp, \
            mock.patch.object(main_flake, "rerun_login", return_value="boss"), \
            mock.patch.object(gh, "last_error", return_value=""), \
            mock.patch.object(gh, "api", side_effect=lambda *_a, method="GET", **_k: posted.append(
                method == "POST")):
        ci_infra.act({**loop, "state_dir": tmp}, State(tmp), 7, HEAD, FOUND)
    return sum(posted)


def setup_red(loop) -> bool:
    """Whether ``loop`` reads a job that failed in ``Install bubblewrap`` as infrastructure."""
    def api(_loop, path, **_kw):
        if "/jobs/" in path:
            return INSTALL
        return {"head_sha": HEAD, "head_repository": {"full_name": loop["repo"]}}
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(gh, "api", side_effect=api):
        return bool(ci_infra.classify({**loop, "state_dir": tmp}, HEAD, red({TESTS: 55}), [TESTS]))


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

    def written(self, key=KEY):
        return json.loads(LOOP_FILE.read_text()).get(key)

    def steps(self):
        """The loop file's ``ci_setup_steps``; left out when it is the default, none."""
        return self.written("ci_setup_steps") or []

    def loaded(self):
        loop = config.by_repo(t.REPO)
        self.assertIsNotNone(loop)
        return loop

    def posts(self) -> int:
        """The sweep's re-run POSTs for the loop as loaded from its file now."""
        return posts(self, self.loaded())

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

    def test_init_set_and_the_form_move_the_setup_steps_and_classification_obeys(self):
        # F7: none listed by default, so a failed `Install bubblewrap` is a test step.
        rc, out = self.init()
        self.assertEqual((rc, self.steps()), (0, []), out)
        self.assertFalse(setup_red(self.loaded()))
        rc, out = self.cli("set", "--loop", LOOP_ID, *[f"--ci-setup-step={n}" for n in STEPS])
        self.assertEqual((rc, self.steps()), (0, STEPS), out)
        self.assertTrue(setup_red(self.loaded()))
        rc, out = self.cli("set", "--loop", LOOP_ID, "--ci-setup-step", "Install ruff (lint)")
        self.assertEqual(self.steps(), ["Install ruff (lint)"], out)   # replaces
        self.assertFalse(setup_red(self.loaded()))
        rc, out = self.cli("set", "--loop", LOOP_ID, "--no-ci-setup-steps")
        self.assertEqual((rc, self.steps()), (0, []), out)
        rc, out = self.cli("set", "--loop", LOOP_ID, "--ci-setup-step", "a", "--ci-setup-step", "a")
        self.assertNotEqual(rc, 0)
        self.assertIn("unique step names", out)
        self.assertEqual(self.steps(), [])                # refused: unchanged
        LOOP_FILE.unlink()
        rc, out = self.init("--ci-setup-step", "Install bubblewrap")
        self.assertEqual(self.steps(), ["Install bubblewrap"], out)
        LOOP_FILE.unlink()
        rc, out = self.init(settings={"ci_setup_steps": "Install bubblewrap, Install ruff (lint)"})
        self.assertEqual((rc, self.steps()), (0, STEPS), out)
        self.assertTrue(setup_red(self.loaded()))
        applied = settings_form.apply_settings(self.loaded(), {"ci_setup_steps": "Install ruff (lint)"})
        self.assertEqual(applied["ci_setup_steps"], ["Install ruff (lint)"])


class SetupWritesTheLoop(unittest.TestCase):
    """F6: the real ``setup`` (it runs init) writes both settings to the loop file, and the
    loop loaded from it is what the sweep obeys. ``test_setup.Setup``'s fixture is borrowed,
    not subclassed, so its own tests are not run again here."""
    setUpClass = ts.Setup.__dict__["setUpClass"]
    tearDownClass = ts.Setup.__dict__["tearDownClass"]
    setUp = ts.Setup.setUp
    recorder = ts.Setup.recorder
    setup_cli = ts.Setup.setup_cli
    flags = ts.Setup.flags

    def run_setup(self, *extra):
        rc, out = self.setup_cli(*self.flags(*extra))
        self.assertEqual(rc, 0, out)
        raw = json.loads(ts.LOOP_FILE.read_text())
        return raw, config.by_repo(t.REPO)

    def test_setup_writes_the_rerun_off_and_the_sweep_posts_nothing(self):
        raw, loop = self.run_setup("--pr-infra-rerun", "off")
        self.assertIs(raw[KEY], False)
        self.assertEqual(posts(self, loop), 0)

    def test_setup_writes_the_rerun_on_and_the_setup_steps_and_the_sweep_obeys(self):
        raw, loop = self.run_setup("--pr-infra-rerun", "on",
                                   *[f"--ci-setup-step={n}" for n in STEPS])
        self.assertEqual((raw[KEY], raw["ci_setup_steps"]), (True, STEPS))
        self.assertEqual(posts(self, loop), 1)
        self.assertTrue(setup_red(loop))

    def test_setup_with_neither_takes_the_plugin_settings(self):
        rc, out = self.setup_cli(*self.flags(), settings={KEY: False,
                                                          "ci_setup_steps": "Install bubblewrap"})
        self.assertEqual(rc, 0, out)
        raw = json.loads(ts.LOOP_FILE.read_text())
        self.assertEqual((raw[KEY], raw["ci_setup_steps"]), (False, ["Install bubblewrap"]))
        loop = config.by_repo(t.REPO)
        self.assertEqual(posts(self, loop), 0)
        self.assertTrue(setup_red(loop))

# This repository's own loop (diaktoros) sets ``ci_setup_steps`` to these, by the maintainer's
# decision on #670 (review of #3092, F7, F11): the install steps ci.yml runs before any test.
THIS_LOOP = ("Install bubblewrap",
             "Install bubblewrap and allow unprivileged user namespaces",
             "Install locked Desktop cache test dependency (no lifecycle scripts)")


class ThisRepositorysLoop(unittest.TestCase):
    """The names this loop is set to are ci.yml's real install steps, letter for letter, and
    every step that installs from apt is one of them: a renamed step fails here, not silently
    in the classifier."""

    def setUp(self):
        text = (pathlib.Path(__file__).resolve().parents[1] / ".github" / "workflows"
                / "ci.yml").read_text()
        self.steps = []
        for block in text.split("\n      - ")[1:]:
            if block.startswith("name: "):
                self.steps.append((block.splitlines()[0][len("name: "):].strip(), block))

    def test_every_listed_name_is_a_ci_step_exactly(self):
        names = {name for name, _ in self.steps}
        for name in THIS_LOOP:
            self.assertIn(name, names)

    def test_every_apt_install_step_is_listed(self):
        apt = {name for name, block in self.steps if "tools/apt_install.sh" in block}
        self.assertTrue(apt)
        self.assertLessEqual(apt, set(THIS_LOOP))

    def test_the_listed_steps_only_install(self):
        for name, block in self.steps:
            if name in THIS_LOOP:
                run = block.split("run:", 1)[1]
                self.assertRegex(run, r"tools/apt_install\.sh|npm ci --ignore-scripts", name)
                self.assertNotRegex(run, r"unittest|run_tests|pytest|run_desktop", name)

    def test_the_form_value_reads_back_as_this_list(self):
        # As the settings form and the loop-file check read it, the comma-separated value and
        # the list both come back as exactly these three names.
        from diaktoros.config import lists
        self.assertEqual(lists.check_ci_setup_steps(
            lists.split_check_names(", ".join(THIS_LOOP)), "settings"), list(THIS_LOOP))
        self.assertEqual(lists.check_ci_setup_steps(list(THIS_LOOP), "loop"), list(THIS_LOOP))


if __name__ == "__main__":
    unittest.main()
