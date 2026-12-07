#!/usr/bin/env python3
"""Issue #215: ``hermes dk setup`` — a first install in one command, safe to re-run.

The runtime paths are detected on a fabricated host layout (a uv-style Python alias, a venv, a
Hermes checkout, a rustup toolchain); the loop is installed through the real ``init`` on the
harness fixture (stub GitHub, temp HOME); the scheduler is a fake ``hermes``. ``doctor``,
``selftest`` and ``arm`` are replaced by recorders here: each has its own suite, and what this
one proves is the order, the stop on a failed check, and that a re-run changes nothing.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from test_shared_watchdog_job import FakeHermes  # noqa: E402
from diaktoros import cli, config, runtime_detect  # noqa: E402
from diaktoros.cli import checks as cli_checks  # noqa: E402

LOOP_ID = "setupwidgets"
LOOP_FILE = t.LOOPS_DIR / f"{LOOP_ID}.json"


def onboarding_path(loop: dict) -> pathlib.Path:
    from diaktoros import onboarding
    return onboarding.path(loop)


def host_layout(root: pathlib.Path) -> dict[str, pathlib.Path]:
    """A Hermes checkout, its venv, a uv-style Python install and a rust toolchain."""
    python = root / "uv" / "python"
    real = python / "cpython-3.11.13-linux-x86_64-gnu"
    (real / "bin").mkdir(parents=True)
    (real / "bin" / "python3.11").write_text("")
    (python / "cpython-3.11-linux-x86_64-gnu").symlink_to(real.name)   # uv's minor-version alias
    source = root / "hermes-agent"
    (source / ".git").mkdir(parents=True)
    (source / "run_agent.py").write_text("")
    venv = source / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(python / "cpython-3.11-linux-x86_64-gnu" / "bin"
                                         / "python3.11")
    (venv / "bin" / "hermes").write_text("")
    rust = root / "rustup" / "toolchains" / "stable-x86_64-unknown-linux-gnu"
    (rust / "bin").mkdir(parents=True)
    # A pair that runs: where there is a sandbox, setup's live toolchain checks ask it which
    # cargo and rustc a seat runs (``runtime:rust:seat``, #2841), and an empty file is a
    # recorded toolchain that does not run.
    for tool in ("cargo", "rustc"):
        (rust / "bin" / tool).write_text("#!/bin/sh\nexit 0\n")
        (rust / "bin" / tool).chmod(0o755)
    return {"source": source, "venv": venv, "runtime": python, "rust": rust}


@patch.object(sys, "platform", "linux")
class Detection(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.paths = host_layout(self.root)

    def test_runtime_is_the_directory_holding_both_the_alias_and_the_install(self):
        self.assertEqual(runtime_detect.runtime_for(self.paths["venv"]), self.paths["runtime"])
        settings = {key: str(value) for key, value in self.paths.items()}
        self.assertEqual(runtime_detect.problems(settings), {})
        # The install the alias resolves to is not enough: the venv's link names the alias.
        settings["runtime"] = str(self.paths["runtime"] / "cpython-3.11.13-linux-x86_64-gnu")
        self.assertIn("outside", runtime_detect.problems(settings)["runtime"])

    def test_a_plain_interpreter_gives_its_install_root(self):
        venv = self.root / "plain-venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").write_text("")
        self.assertEqual(runtime_detect.runtime_for(venv), venv)

    def runtime_advice(self, venv: pathlib.Path, runtime: pathlib.Path) -> tuple[str, str]:
        """``selftest.check_runtime``'s FAIL (detail, fix) for ``runtime:runtime`` (#788)."""
        from diaktoros import selftest
        settings = {key: str(value) for key, value in self.paths.items()}
        settings.update(venv=str(venv), runtime=str(runtime))
        file = self.root / "runtime.json"
        file.write_text(json.dumps(settings))
        file.chmod(0o600)
        report = selftest.Report(out=io.StringIO())
        selftest.check_runtime(report, file)
        row = next(r for r in report.results if r[1] == "runtime:runtime")
        self.assertEqual(row[2], selftest.FAIL, row)
        return row[3], row[4]

    def test_selftest_advises_the_install_root_runtime_for_derives(self):
        # <root>/usr/bin/python3: the install is <root>/usr, one level above bin/, not its parent.
        system = self.root / "sys" / "usr"
        (system / "bin").mkdir(parents=True)
        (system / "bin" / "python3").write_text("")
        venv = self.root / "outside-venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(system / "bin" / "python3")
        (venv / "bin" / "hermes").write_text("")
        _, fix = self.runtime_advice(venv, self.paths["runtime"])
        self.assertEqual(runtime_detect.runtime_for(venv), system)
        self.assertIn(f"set runtime to {system} ", fix)

    def test_selftest_never_advises_the_filesystem_root(self):
        from unittest.mock import patch as mock_patch
        # runtime_for returns None when the literal and resolved link targets share no root but
        # "/" (e.g. /bin/python3 -> /usr/bin/python3.14). It is mocked to None here to exercise
        # the report's no-directory branch; the report must still render and must not name "/".
        # /usr/bin/python3 is not such a target (runtime_for derives /usr): the sibling test
        # above asserts the real derivation without mocking it.
        for target in ("/bin/python3", "/python3"):
            with self.subTest(target=target), \
                    mock_patch("diaktoros.selftest._interpreter_outside", return_value=target), \
                    mock_patch.object(runtime_detect, "runtime_for", return_value=None):
                _, fix = self.runtime_advice(self.paths["venv"], self.paths["runtime"])
                self.assertNotIn("set runtime to / ", fix)
                self.assertNotIn("set runtime to None", fix)

    def test_runtime_for_is_none_only_when_the_common_root_is_the_filesystem_root(self):
        # Real runtime_for, faked link targets: /bin/python3 -> /usr/bin/python3.14 shares only
        # "/", while /usr/bin/python3 -> /usr/bin/python3.14 shares /usr.
        venv = self.paths["venv"]
        for literal, expected in (("/bin/python3", None), ("/usr/bin/python3", pathlib.Path("/usr"))):
            with self.subTest(literal=literal), \
                    patch.object(runtime_detect.os, "readlink", return_value=literal), \
                    patch.object(runtime_detect.os.path, "realpath",
                                 return_value="/usr/bin/python3.14"), \
                    patch.object(runtime_detect.Path, "is_symlink", return_value=True):
                self.assertEqual(runtime_detect.runtime_for(venv), expected)

    def test_rustups_default_toolchain_wins_and_the_proxy_never_counts(self):
        rustup = self.root / "rustup"
        nightly = rustup / "toolchains" / "nightly-x86_64-unknown-linux-gnu"
        (nightly / "bin").mkdir(parents=True)
        (nightly / "bin" / "cargo").write_text("")
        with patch.dict(os.environ, {"RUSTUP_HOME": str(rustup), "PATH": "/nonexistent"}):
            self.assertEqual(runtime_detect._rust(), self.paths["rust"])   # stable-* before others
            (rustup / "settings.toml").write_text('default_toolchain = "nightly"\n')
            self.assertEqual(runtime_detect._rust(), nightly)
        with patch.dict(os.environ, {"RUSTUP_HOME": str(self.root / "none"),
                                     "PATH": str(self.root / ".cargo" / "bin")}):
            proxy = self.root / ".cargo" / "bin" / "cargo"
            proxy.parent.mkdir(parents=True)
            proxy.write_text("#!/bin/sh\n")
            proxy.chmod(0o755)
            self.assertIsNone(runtime_detect._rust())

    def test_a_packaged_install_finds_the_checkouts_own_venv(self):
        """The `hermes` command runs on a bundled Python outside any venv (a packaged install):
        the venv is the checkout's `venv/` (preferred over a developer's `.venv/`), and the
        runtime is computed from it (first live setup, 2026-10-03)."""
        venv = self.paths["venv"]
        (self.paths["source"] / ".venv" / "bin").mkdir(parents=True)
        (self.paths["source"] / ".venv" / "bin" / "python").write_text("")
        (self.paths["source"] / ".venv" / "bin" / "hermes").write_text("")
        bundled = self.root / "tools" / "python"
        (bundled / "bin").mkdir(parents=True)
        with patch.object(runtime_detect.sys, "prefix", str(bundled)), \
                patch.object(runtime_detect.shutil, "which", return_value=None), \
                patch.object(runtime_detect, "_source", return_value=self.paths["source"]), \
                patch.object(runtime_detect, "_rust", return_value=self.paths["rust"]):
            found = runtime_detect.detect()
        self.assertEqual(found["venv"], str(venv))
        self.assertEqual(found["runtime"], str(self.paths["runtime"]))
        self.assertEqual(runtime_detect.problems(found), {})

    def test_each_wrong_path_is_named(self):
        bad = {"source": str(self.root), "venv": str(self.root), "runtime": str(self.root / "x"),
               "rust": str(self.root)}
        self.assertEqual(set(runtime_detect.problems(bad)), {"source", "venv", "runtime", "rust"})
        self.assertEqual(set(runtime_detect.problems({})), set(runtime_detect.HOST_KEYS))


@patch.object(sys, "platform", "linux")
class Setup(unittest.TestCase):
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
        # The harness's own loop configures the same repo; setup refuses a second loop for a
        # repo (#63), and this is a first install.
        (t.LOOPS_DIR / "widgets.json").unlink(missing_ok=True)
        LOOP_FILE.unlink(missing_ok=True)
        self.addCleanup(LOOP_FILE.unlink, missing_ok=True)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.paths = host_layout(self.root)
        self.runtime_file = runtime_detect.path()
        self.runtime_file.unlink(missing_ok=True)
        self.addCleanup(self.runtime_file.unlink, missing_ok=True)
        self.hermes = FakeHermes(config.home())
        for stale in (self.hermes.log, config.home() / "cron" / "jobs.json"):
            stale.unlink(missing_ok=True)
            self.addCleanup(stale.unlink, missing_ok=True)
        env = patch.dict(os.environ, {"DIAKTOROS_HERMES": str(self.hermes.bin)})
        env.start()
        self.addCleanup(env.stop)
        # Nothing on this machine is detected: every host path comes from the flags.
        detect = patch.object(runtime_detect, "detect", return_value={})
        detect.start()
        self.addCleanup(detect.stop)
        self.ran: list[str] = []
        self.fail_check = ""

    def recorder(self, verb):
        def run(args):
            self.ran.append(verb)
            return 1 if verb == self.fail_check else 0
        return run

    def setup_cli(self, *extra, settings=None) -> tuple[int, str]:
        with patch.object(cli_checks, "cmd_doctor", self.recorder("doctor")), \
                patch.object(cli_checks, "cmd_selftest", self.recorder("selftest")), \
                patch.object(cli_checks, "cmd_arm", self.recorder("arm")):
            parser = t.parser_for(settings)
            return t.run_cli(parser.parse_args(["setup", *extra]))

    def flags(self, *extra) -> list[str]:
        return ["--yes", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST,
                "--reviewer", t.REVIEWER, "--fixer", t.FIXER,
                "--reviewer-profile", "reviewer-profile", "--fixer-profile", "fixer-profile",
                "--reviewer-token", str(t.SEAT_PATS[0]), "--fixer-token", str(t.SEAT_PATS[1]),
                "--read-token", t.READ_LOGIN, "--read-token-file", str(t.READ_PAT),
                *[f"--{key}={value}" for key, value in self.paths.items()], *extra]

    def interrupted(self, module=None, step: str = "_install_routes"):
        """Setup with Ctrl-C at ``module.<step>`` of the real init (default: the route step):
        ``(rc, out, route names)``."""
        from diaktoros.cli import common as cli_common
        def stop(*_args, dry_run=False, **_kw):          # init's dry run comes first: let it by
            if dry_run:
                return []
            raise KeyboardInterrupt
        with patch.object(module or cli_common, step, side_effect=stop):
            rc, out = self.setup_cli(*self.flags())
        raw = json.loads(LOOP_FILE.read_text())
        return rc, out, [seat["route"] for seat in raw["seats"].values() if seat.get("route")]

    def test_init_interrupted_after_its_config_is_written_leaves_a_loop_nothing_runs(self):
        """Ctrl-C partway through init leaves the config on disk. It is marked unfinished
        (#2923): every reader refuses it, and what setup prints says how it is taken back."""
        from diaktoros import routes
        from diaktoros.config import install_marker
        from diaktoros.cli import common as cli_common
        from diaktoros.gate import shims as gate_shims
        steps = {"routes": (cli_common, "_install_routes", False),    # last: routes written by then
                 "shims": (gate_shims, "install", True)}
        for step, (module, name, routed) in steps.items():
            with self.subTest(step):
                rc, out, names = self.interrupted(module, name)
                self.assertEqual(rc, 130, out)
                self.assertTrue(names)
                self.assertEqual([bool(routes.route(name)) for name in names], [routed] * len(names))
                self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
                self.assertIn("It is marked unfinished and is not run.", out)
                self.assertIn(f"\n  hermes dk uninstall --loop {LOOP_ID}\nthen run setup again.", out)
                self.assertNotIn("Traceback", out)
                # Every reader goes through the loader, and the loader refuses it.
                with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
                    config.load_id(LOOP_ID)
                with self.assertRaisesRegex(config.ConfigError, "unattended writes denied"):
                    config.loop_for_repo(t.REPO)                     # the wake path
                self.assertIn(LOOP_ID, [name for name, _why in config.readable_loops()[1]])
                rc, said = t.run_cli(t.parser_for(None).parse_args(["doctor", "--loop", LOOP_ID]))
                self.assertEqual(rc, 2)
                self.assertIn("its install did not finish", said)
                # The advice by hand works: uninstall clears it, marker included.
                rc, gone = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
                self.assertEqual((rc, LOOP_FILE.exists(), install_marker.state(LOOP_ID)),
                                 (0, False, ""), gone)
                self.assertEqual([bool(routes.route(name)) for name in names], [False] * len(names))

    def test_a_rerun_offers_to_take_an_unfinished_install_back_and_never_does_it_unasked(self):
        from diaktoros import routes
        from diaktoros.config import install_marker
        rc, out, names = self.interrupted()
        # --yes answers an install's questions, not whether to remove one.
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 2, out)
        self.assertIn(f"loop {LOOP_ID!r} was being installed and the install did not finish", out)
        self.assertIn(f"take it back with `hermes dk uninstall --loop={LOOP_ID}`, then run setup "
                      "again", out)
        self.assertNotIn("kept as it is", out)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.assertTrue(LOOP_FILE.exists(), "nothing was removed")
        # At a terminal: no leaves it; yes takes it back and installs the whole loop.
        at_terminal = [flag for flag in self.flags() if flag != "--yes"]
        asked = []

        def answer(reply):
            def read(prompt=""):
                asked.append(prompt.strip())
                return reply if "Take it back" in prompt else ""
            return read
        with patch("builtins.input", side_effect=answer("n")), \
                patch.object(sys.stdin, "isatty", return_value=True):
            rc, out = self.setup_cli(*at_terminal)
        self.assertEqual((rc, install_marker.state(LOOP_ID)), (2, "unfinished"), out)
        self.assertEqual(asked[0], "Take it back and install it again? [Y/n]:")
        with patch("builtins.input", side_effect=answer("y")), \
                patch.object(sys.stdin, "isatty", return_value=True):
            rc, out = self.setup_cli(*at_terminal)
        self.assertEqual(rc, 0, out)
        self.assertEqual(install_marker.state(LOOP_ID), "")
        self.assertTrue(all(routes.route(name) for name in names), out)
        self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_dry_run_on_an_unfinished_install_asks_nothing_and_removes_nothing(self):
        """#2938 review F4: the take-back ran before the dry-run check, so `setup --dry-run`
        answered yes removed the hooks, routes and config."""
        from diaktoros import routes
        from diaktoros.cli import setup_command
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims
        rc, out, names = self.interrupted(gate_shims, "install")       # routes are written
        before = (LOOP_FILE.read_text(), [routes.route(name) for name in names])
        self.assertTrue(all(before[1]))
        real, ran, asked = setup_command._verb, [], []
        at_terminal = [flag for flag in self.flags() if flag != "--yes"]
        with patch("builtins.input", side_effect=lambda prompt="": asked.append(prompt) or "y"), \
                patch.object(sys.stdin, "isatty", return_value=True), patch.object(
                setup_command, "_verb", side_effect=lambda *a: ran.append(a[0]) or real(*a)):
            rc, out = self.setup_cli(*at_terminal, "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn(f"would ask whether to take it back (`hermes dk uninstall --loop={LOOP_ID}`) "
                      "and install it again; a dry run changes nothing", out)
        self.assertEqual((ran, [q for q in asked if "Take it back" in q]), ([], []))
        self.assertEqual((LOOP_FILE.read_text(), [routes.route(name) for name in names]), before)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_an_unfinished_loop_of_another_repository_is_not_offered_for_removal(self):
        """#2938 review F5: the take-back came before the check that the loop is this
        repository's, so the same id with another --repo offered to remove someone else's."""
        from diaktoros.cli import setup_command
        from diaktoros.config import install_marker
        self.interrupted()
        before = LOOP_FILE.read_text()
        elsewhere = ["acme/elsewhere" if flag == t.REPO else flag for flag in self.flags()
                     if flag != "--yes"]
        self.assertIn("acme/elsewhere", elsewhere)
        real, ran, asked = setup_command._verb, [], []
        with patch("builtins.input", side_effect=lambda prompt="": asked.append(prompt) or "y"), \
                patch.object(sys.stdin, "isatty", return_value=True), patch.object(
                setup_command, "_verb", side_effect=lambda *a: ran.append(a[0]) or real(*a)):
            rc, out = self.setup_cli(*elsewhere)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"loop {LOOP_ID!r} serves {t.REPO}, not acme/elsewhere — pass --id to name "
                      "a new loop", out)
        self.assertNotIn("Take it back", "".join(asked) + out)
        self.assertEqual((ran, LOOP_FILE.read_text(), install_marker.state(LOOP_ID)),
                         ([], before, "unfinished"))
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_backup_of_an_unfinished_install_restores_it_unfinished(self):
        """#2938 review F6: the archive held the config and not its marker, so a restore
        brought the half-made loop back as one that loads and runs."""
        import tempfile
        from diaktoros.config import install_marker
        from diaktoros.state import backup
        self.interrupted()
        marker = install_marker.path(LOOP_ID)
        with tempfile.TemporaryDirectory() as temp:
            out = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(out)
            manifest = backup.read_manifest(out)
            listed = [entry["path"] for entry in manifest["files"]]
            self.assertIn(str(marker), listed)
            self.assertLess(listed.index(str(marker)), listed.index(str(LOOP_FILE)),
                            "the marker is put back before the config it marks")
            LOOP_FILE.unlink()
            marker.unlink()
            backup.put_files(out, manifest)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.load_id(LOOP_ID)
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.by_repo(t.REPO)
        rc, gone = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        self.assertEqual((rc, LOOP_FILE.exists(), marker.exists()), (0, False, False), gone)

    def restored(self, archive) -> str:
        """Delete the loop's files, put ``archive`` back, and say how the loop then stands."""
        from diaktoros.config import install_marker
        from diaktoros.state import backup
        manifest = backup.read_manifest(archive)
        listed = [entry["path"] for entry in manifest["files"]]
        marker = install_marker.path(LOOP_ID)
        self.assertIn(str(marker), listed)
        self.assertNotIn(str(marker), manifest["skipped"])
        self.assertLess(listed.index(str(marker)), listed.index(str(LOOP_FILE)))
        LOOP_FILE.unlink()
        marker.unlink(missing_ok=True)
        backup.put_files(archive, manifest)
        self.assertTrue(marker.is_file() and not marker.is_symlink(), "a plain marker is put back")
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.by_repo(t.REPO)
        return install_marker.state(LOOP_ID)

    def test_a_backup_marks_an_unfinished_loop_whose_marker_is_a_symlink(self):
        """#2938 review F6: the loader refuses a loop whose marker is a symlink, but the backup
        left that marker out, so a restore brought the loop back loadable."""
        import tempfile
        from diaktoros.config import install_marker
        from diaktoros.state import backup
        self.interrupted()
        marker = install_marker.path(LOOP_ID)
        with tempfile.TemporaryDirectory() as temp:
            elsewhere = pathlib.Path(temp) / "elsewhere"
            elsewhere.write_text("not ours")
            marker.unlink()
            marker.symlink_to(elsewhere)
            self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
            archive = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(archive)
            self.assertEqual(self.restored(archive), "unfinished")
            self.assertEqual(elsewhere.read_text(), "not ours")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_backup_marks_a_loop_whose_install_finished_while_it_was_being_written(self):
        """The other half of F6: the marker was listed, then gone by the time the archive read
        it (the install finished), and the config went in without one. What was unfinished when
        the backup looked is unfinished in the archive."""
        import tempfile
        from diaktoros.config import install_marker
        from diaktoros.state import backup
        self.interrupted()
        real = backup._listed_files

        def listed_then_finished(loops):
            files = real(loops)
            install_marker.path(LOOP_ID).unlink()        # the installer finishes, just now
            return files
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            with patch.object(backup, "_listed_files", side_effect=listed_then_finished):
                backup.create(archive)
            self.assertEqual(install_marker.state(LOOP_ID), "")
            self.assertEqual(self.restored(archive), "unfinished")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_loop_whose_marker_is_a_symlink_can_still_be_taken_back(self):
        """#2938 review F7: the loader refused it and named uninstall, and uninstall could not
        load it either. Now uninstall takes it back and removes the link, not what it points at."""
        import tempfile
        from diaktoros import routes
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims
        for via in ("uninstall", "setup"):
            with self.subTest(via), tempfile.TemporaryDirectory() as temp:
                rc, out, names = self.interrupted(gate_shims, "install")
                marker = install_marker.path(LOOP_ID)
                elsewhere = pathlib.Path(temp) / "elsewhere"
                elsewhere.write_text("not ours")
                marker.unlink()
                marker.symlink_to(elsewhere)
                with self.assertRaisesRegex(config.ConfigError, "hermes dk uninstall --loop"):
                    config.load_id(LOOP_ID)
                if via == "uninstall":
                    rc, out = t.run_cli(t.parser_for(None).parse_args(
                        ["uninstall", "--loop", LOOP_ID]))
                    self.assertEqual(rc, 0, out)
                    self.assertFalse(LOOP_FILE.exists())
                else:
                    at_terminal = [flag for flag in self.flags() if flag != "--yes"]
                    yes = lambda prompt="": "y" if "Take it back" in prompt else ""  # noqa: E731
                    with patch("builtins.input", side_effect=yes), \
                            patch.object(sys.stdin, "isatty", return_value=True):
                        rc, out = self.setup_cli(*at_terminal)
                    self.assertEqual(rc, 0, out)
                    self.assertTrue(all(routes.route(name) for name in names), out)
                    self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)
                self.assertFalse(os.path.lexists(marker), "the link is removed")
                self.assertEqual(elsewhere.read_text(), "not ours", "and never followed")
                t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_marker_left_with_no_loop_does_not_stop_an_install_and_is_not_followed(self):
        import tempfile
        from diaktoros.config import install_marker
        marker = install_marker.path(LOOP_ID)
        with tempfile.TemporaryDirectory() as temp:
            elsewhere = pathlib.Path(temp) / "elsewhere"
            elsewhere.write_text("not ours")
            marker.symlink_to(elsewhere)
            self.addCleanup(lambda: os.path.lexists(marker) and marker.unlink())
            rc, out = self.setup_cli(*self.flags())
            self.assertEqual(rc, 0, out)
            self.assertFalse(os.path.lexists(marker), "the install used it and removed it")
            self.assertEqual(elsewhere.read_text(), "not ours")
            self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)

    def test_an_install_that_finished_while_this_one_waited_is_not_written_over(self):
        """#2938 review F12: init checked that the loop did not exist before it took the lock.
        Another init could finish in between; this one then wrote over it and, when a later
        step failed, took the other's config "back". The checks are now made under the lock."""
        from diaktoros import routes
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims
        real, waited = install_marker.held, []

        def held(make_dir=False):
            if make_dir and not waited:               # this init is about to take the lock:
                waited.append(True)                   # the other one runs to its end first
                rc, out = self.setup_cli(*self.flags())
                self.assertEqual(rc, 0, out)
                waited.append(LOOP_FILE.read_text())
            return real(make_dir)
        real_shims = gate_shims.install

        def fail_for_the_late_one(loop, dry_run=False, **kw):
            if dry_run or len(waited) < 2:
                return real_shims(loop, dry_run=dry_run, **kw)
            raise OSError("disk full")                # only a write by the late init reaches this
        with patch.object(install_marker, "held", side_effect=held), \
                patch.object(gate_shims, "install", side_effect=fail_for_the_late_one):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: loop {LOOP_ID!r} already exists", out)
        self.assertNotIn("taken back", out)
        self.assertEqual(LOOP_FILE.read_text(), waited[1], "the finished install is as it was")
        loop = config.load_id(LOOP_ID)
        self.assertTrue(all(routes.route(seat["route"]) for seat in loop["seats"].values()))
        self.assertEqual(install_marker.state(LOOP_ID), "")

    def test_setup_names_a_lock_it_cannot_use_when_a_loop_needs_taking_back(self):
        """#2938 review F11: with something other than a file at the lock's path, setup on an
        unfinished loop raised instead of saying what init and uninstall say."""
        from diaktoros.config import install_marker
        lock = t.LOOPS_DIR / install_marker.LOCK
        self.interrupted()
        kept = lock.read_bytes()
        lock.unlink()
        os.mkfifo(lock)
        try:
            at_terminal = [flag for flag in self.flags() if flag != "--yes"]
            with patch("builtins.input", return_value="y"), \
                    patch.object(sys.stdin, "isatty", return_value=True):
                asked = self.setup_cli(*at_terminal)
            dry = self.setup_cli(*self.flags(), "--dry-run")
        finally:
            lock.unlink()
            lock.write_bytes(kept)
        self.assertEqual(asked[0], 2, asked[1])
        self.assertIn(f"it cannot be taken back yet: {lock} is not a regular file. Remove that, "
                      "then run setup again", asked[1])
        self.assertNotIn("Take it back", asked[1])
        self.assertNotIn("Traceback", asked[1] + dry[1])
        self.assertTrue(LOOP_FILE.exists())
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_backup_holds_each_config_and_its_marker_as_they_were_at_one_moment(self):
        """#2938 review F10: the backup noted "not marked" when it listed a finished loop and
        read the config later. Removed and installed again in between, the archive held the
        new, unfinished config with no marker. Both are now read at once, under the lock."""
        import tarfile
        import tempfile
        from diaktoros.config import install_marker
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        finished = LOOP_FILE.read_bytes()
        real = backup._listed_files

        def listed_then_replaced(loops):
            files = real(loops)
            t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
            LOOP_FILE.write_text("{}")                 # a new install that stopped partway
            install_marker.path(LOOP_ID).touch()
            return files
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            with patch.object(backup, "_listed_files", side_effect=listed_then_replaced):
                backup.create(archive)
            manifest = backup.read_manifest(archive)
            listed = {entry["path"]: entry["member"] for entry in manifest["files"]}
            self.assertNotIn(str(install_marker.path(LOOP_ID)), listed)
            with tarfile.open(archive) as tar:
                self.assertEqual(tar.extractfile(listed[str(LOOP_FILE)]).read(), finished,
                                 "the config of the moment it was listed, not the later one")
        install_marker.path(LOOP_ID).unlink()
        LOOP_FILE.unlink()

    def test_a_backup_takes_a_loops_config_and_its_routes_at_one_moment(self):
        """#2938 review F13: the lock was let go between reading the configs and reading the
        routes. A loop removed there was archived as a finished config with no routes, and
        restored as a loop that loads and has no gates. The lock is now held across both."""
        import subprocess
        import tempfile
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        names = [seat["route"] for seat in config.load_id(LOOP_ID)["seats"].values()]
        real, tried = backup._manifest, []
        removal = (f"import sys\nsys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})\n"
                   "from diaktoros.config import install_marker\n"
                   f"with install_marker.removing({LOOP_ID!r}):\n    print('removing')\n")

        def between(loops, skipped, half_moved):          # configs are read; routes are not yet
            tried.append(subprocess.run([sys.executable, "-c", removal], capture_output=True,
                                        text=True, env=dict(os.environ), timeout=120))
            return real(loops, skipped, half_moved)
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            with patch.object(backup, "_manifest", side_effect=between):
                backup.create(archive)
            manifest = backup.read_manifest(archive)
        self.assertEqual(len(tried), 1)
        self.assertIn("Busy", tried[0].stderr, "an uninstall there has to wait")
        self.assertEqual(tried[0].stdout, "")
        self.assertIn(str(LOOP_FILE), [entry["path"] for entry in manifest["files"]])
        self.assertEqual([name in manifest["routes"] for name in names], [True] * len(names))

    def test_a_restore_puts_files_and_routes_back_as_one_step_nothing_installs_inside(self):
        """#2938 review F15: restore held the lock while it put files back and let it go
        before the routes. A loop removed and installed again in that gap kept its new config
        and got the archive's older routes."""
        import subprocess
        import tempfile
        from diaktoros import routes
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        names = [seat["route"] for seat in config.load_id(LOOP_ID)["seats"].values()]
        archived = {name: routes.route(name) for name in names}
        real, tried = backup.put_files, []
        removal = (f"import sys\nsys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})\n"
                   "from diaktoros.config import install_marker\n"
                   f"with install_marker.removing({LOOP_ID!r}):\n    print('removing')\n")

        def files_then_a_removal(archive, manifest):       # files are back; routes are not yet
            done = real(archive, manifest)
            tried.append(subprocess.run([sys.executable, "-c", removal], capture_output=True,
                                        text=True, env=dict(os.environ), timeout=120))
            return done
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(archive)
            with patch.object(backup, "put_files", side_effect=files_then_a_removal):
                rc, out = t.run_cli(t.parser_for(None).parse_args(
                    ["restore", str(archive), "--force"]))
        self.assertEqual(len(tried), 1, out)
        self.assertIn("Busy", tried[0].stderr, "an uninstall there has to wait")
        self.assertEqual(tried[0].stdout, "")
        self.assertIn("route entr(ies) put back", out)
        self.assertEqual({name: routes.route(name) for name in names}, archived)
        self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)

    def test_a_restore_command_is_refused_with_nothing_written_while_a_loop_is_installed(self):
        import subprocess
        import tempfile
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(archive)
            before = LOOP_FILE.read_bytes()
            LOOP_FILE.write_bytes(before + b" ")
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 f"import sys, time\nsys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})"
                 "\nfrom diaktoros.config import install_marker\n"
                 "with install_marker.held():\n    print('held', flush=True)\n    time.sleep(600)\n"],
                stdout=subprocess.PIPE, text=True, env=dict(os.environ))
            self.addCleanup(holder.communicate)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline(), "held\n")
            made = sorted(pathlib.Path(temp).iterdir())
            rc, out = t.run_cli(t.parser_for(None).parse_args(["restore", str(archive), "--force"]))
            self.assertNotEqual(rc, 0, out)
            self.assertIn("a loop is being installed or removed on this host right now", out)
            self.assertEqual(LOOP_FILE.read_bytes(), before + b" ", "nothing was put back")
            self.assertEqual(sorted(pathlib.Path(temp).iterdir()), made)
            LOOP_FILE.write_bytes(before)

    def test_a_backup_and_a_restore_are_refused_while_a_loop_is_being_installed(self):
        import subprocess
        import tempfile
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        with tempfile.TemporaryDirectory() as earlier:
            made = pathlib.Path(earlier) / "earlier.tar.gz"
            backup.create(made)
            before = LOOP_FILE.read_bytes()
            self._refused_while_held(backup, made, before, subprocess, tempfile)

    def _refused_while_held(self, backup, made, before, subprocess, tempfile):
        holder = subprocess.Popen(
            [sys.executable, "-c",
             f"import sys, time\nsys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})\n"
             "from diaktoros.config import install_marker\n"
             "with install_marker.held():\n    print('held', flush=True)\n    time.sleep(600)\n"],
            stdout=subprocess.PIPE, text=True, env=dict(os.environ))
        self.addCleanup(holder.communicate)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline(), "held\n")
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            with self.assertRaisesRegex(backup.BackupError, "being installed or removed"):
                backup.create(archive)
            self.assertFalse(archive.exists())
            LOOP_FILE.write_bytes(before + b" ")              # so a restore would change it
            with self.assertRaisesRegex(backup.NothingWritten, "being installed or removed"):
                backup.put_files(made, backup.read_manifest(made))
            self.assertEqual(LOOP_FILE.read_bytes(), before + b" ", "nothing was put back")
            holder.kill()
            holder.wait(timeout=30)
            backup.create(archive)
            self.assertTrue(archive.exists())
            backup.put_files(made, backup.read_manifest(made))
            self.assertEqual(LOOP_FILE.read_bytes(), before)

    def test_an_install_whose_marker_cannot_be_removed_says_so_and_the_loop_is_not_run(self):
        import shutil
        from diaktoros.config import install_marker
        marker = install_marker.path(LOOP_ID)
        marker.mkdir()
        (marker / "something").write_text("x")              # not empty: it cannot be removed
        self.addCleanup(shutil.rmtree, marker, True)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 2, out)
        self.assertIn(f"the install finished, but its marker could not be removed ({marker}: ",
                      out)
        self.assertIn("The loop is not run until that is removed by hand.", out)
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.load_id(LOOP_ID)
        rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        self.assertEqual((rc, LOOP_FILE.exists()), (1, False), out)
        self.assertIn(f"install marker NOT removed ({marker}: ", out)
        shutil.rmtree(marker)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)

    def test_a_lock_that_is_not_a_file_refuses_init_and_uninstall_with_what_to_remove(self):
        import contextlib
        from diaktoros.config import install_marker
        lock = t.LOOPS_DIR / install_marker.LOCK

        @contextlib.contextmanager
        def a_pipe_where_the_lock_goes():                # opening a pipe to write would hang
            kept = lock.read_bytes() if lock.is_file() else None
            lock.unlink(missing_ok=True)
            os.mkfifo(lock)
            try:
                yield
            finally:
                lock.unlink()
                if kept is not None:
                    lock.write_bytes(kept)
        said = f"refused: {lock} is not a regular file. Remove it, then run this again"
        with a_pipe_where_the_lock_goes():
            rc, out = self.setup_cli(*self.flags())                   # init
        self.assertEqual(rc, 2, out)
        self.assertIn(said, out)
        self.assertEqual((LOOP_FILE.exists(), install_marker.state(LOOP_ID)), (False, ""))
        self.interrupted()
        with a_pipe_where_the_lock_goes():
            rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        self.assertEqual(rc, 2, out)
        self.assertIn(said, out)
        self.assertTrue(LOOP_FILE.exists(), "nothing was removed without the lock")
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_while_an_install_or_removal_is_running_setup_does_not_offer_the_take_back(self):
        from diaktoros.config import install_marker
        self.interrupted()
        held = install_marker._lock()
        at_terminal = [flag for flag in self.flags() if flag != "--yes"]
        try:
            with patch("builtins.input", return_value="y"), \
                    patch.object(sys.stdin, "isatty", return_value=True):
                rc, out = self.setup_cli(*at_terminal)
            removed = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        finally:
            os.close(held)
        self.assertEqual(rc, 2, out)
        self.assertIn("an `init` or `uninstall` is running on this host right now. Wait for it, "
                      "then run setup again", out)
        self.assertNotIn("Take it back", out)
        self.assertEqual(removed[0], 2, removed[1])
        self.assertIn("refused: another `init` or `uninstall` is running on this host right now",
                      removed[1])
        self.assertTrue(LOOP_FILE.exists())
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_restores_closing_doctor_names_an_unfinished_loop_and_does_not_call_it_verified(self):
        """#2938 review F9: restore gave its listing of loops straight to its doctor step,
        which ran the checks on an unfinished loop's config and could report every check
        verified for a loop nothing is allowed to run."""
        import tempfile
        from diaktoros.state import backup, migrate
        self.interrupted()
        lines = migrate.doctor_step(config.all_loops())
        mine = [line for line in lines if line.startswith(f"doctor: {LOOP_ID}:")]
        self.assertEqual(len(mine), 1, lines)
        self.assertIn("NOT INSTALLED — loop 'setupwidgets': its install did not finish", mine[0])
        self.assertNotIn("doctor: every check verified", lines)
        with tempfile.TemporaryDirectory() as temp:              # and through the command
            archive = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(archive)
            rc, out = t.run_cli(t.parser_for(None).parse_args(["restore", str(archive), "--force"]))
        self.assertIn(f"doctor: {LOOP_ID}: NOT INSTALLED — ", out)
        self.assertNotIn("doctor: every check verified", out)
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.load_id(LOOP_ID)
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_a_backup_of_finished_loops_holds_no_marker(self):
        import tempfile
        from diaktoros.state import backup
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        with tempfile.TemporaryDirectory() as temp:
            archive = pathlib.Path(temp) / "backup.tar.gz"
            backup.create(archive)
            listed = [entry["path"] for entry in backup.read_manifest(archive)["files"]]
        self.assertIn(str(LOOP_FILE), listed)
        self.assertEqual([path for path in listed if path.endswith(".installing")], [])

    def at_the_take_back_prompt(self, change):
        """Setup at a terminal on an unfinished loop, answering yes after ``change()`` has
        run while the question is on screen: ``(rc, out)``."""
        at_terminal = [flag for flag in self.flags() if flag != "--yes"]
        asked = []

        def answer(prompt=""):
            if "Take it back" in prompt and not asked:
                asked.append(prompt)
                change()
                return "y"
            return ""
        with patch("builtins.input", side_effect=answer), \
                patch.object(sys.stdin, "isatty", return_value=True):
            got = self.setup_cli(*at_terminal)
        self.assertEqual(len(asked), 1, got[1])
        return got

    def test_yes_to_taking_back_one_install_does_not_remove_the_one_put_in_its_place(self):
        """#2938 review F16: the answer was to a question about the unfinished install that
        was there before the prompt. Taken back and replaced by a finished install meanwhile,
        the yes removed the replacement, routes and all."""
        from diaktoros import routes
        from diaktoros.config import install_marker
        self.interrupted()
        replaced = {}

        def another_operator():
            rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
            self.assertEqual(rc, 0, out)
            rc, out = self.setup_cli(*self.flags())
            self.assertEqual(rc, 0, out)
            replaced["config"] = LOOP_FILE.read_bytes()
            replaced["routes"] = {seat["route"]: routes.route(seat["route"])
                                  for seat in config.load_id(LOOP_ID)["seats"].values()}
        rc, out = self.at_the_take_back_prompt(another_operator)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"loop {LOOP_ID!r} is no longer the unfinished install you were asked "
                      "about (it was taken back or replaced meanwhile). Nothing was removed.", out)
        self.assertEqual(LOOP_FILE.read_bytes(), replaced["config"])
        self.assertEqual({name: routes.route(name) for name in replaced["routes"]},
                         replaced["routes"])
        self.assertTrue(all(replaced["routes"].values()))
        self.assertEqual(install_marker.state(LOOP_ID), "")
        self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)

    def test_yes_to_one_unfinished_install_does_not_remove_another_unfinished_one(self):
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims
        self.interrupted()
        later = {}

        def another_operator():                     # taken back, and a new install stops partway
            rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
            self.assertEqual(rc, 0, out)
            self.interrupted(gate_shims, "install")
            later["seen"] = install_marker.seen(LOOP_ID)
        rc, out = self.at_the_take_back_prompt(another_operator)
        self.assertEqual(rc, 2, out)
        self.assertIn("is no longer the unfinished install you were asked about", out)
        self.assertEqual(install_marker.seen(LOOP_ID), later["seen"], "the later one is untouched")
        self.assertIsNotNone(later["seen"])
        rc, out = self.at_the_take_back_prompt(lambda: None)       # asked about this one: taken
        self.assertEqual(rc, 0, out)
        self.assertEqual(install_marker.state(LOOP_ID), "")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_yes_while_another_removal_holds_the_lock_removes_nothing(self):
        import subprocess
        from diaktoros.config import install_marker
        self.interrupted()
        before = install_marker.seen(LOOP_ID)
        holders = []

        def another_operator():                     # starts an install or removal: holds the lock
            holder = subprocess.Popen(
                [sys.executable, "-c",
                 f"import sys, time\nsys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})"
                 "\nfrom diaktoros.config import install_marker\n"
                 "with install_marker.held():\n    print('held', flush=True)\n    time.sleep(600)\n"],
                stdout=subprocess.PIPE, text=True, env=dict(os.environ))
            self.addCleanup(holder.communicate)
            self.addCleanup(holder.kill)
            self.assertEqual(holder.stdout.readline(), "held\n")
            holders.append(holder)
        rc, out = self.at_the_take_back_prompt(another_operator)
        self.assertEqual(rc, 2, out)
        self.assertIn("setup stopped: nothing was removed", out)
        self.assertEqual(install_marker.seen(LOOP_ID), before)
        holders[0].kill()
        holders[0].wait(timeout=30)
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def competitor(self) -> dict:
        """Another operator, as a second process running the real commands to their end: take
        the loop back, and if that worked install it again. The exit code of each (``None``
        for an install that was never reached)."""
        import subprocess
        init = ["init", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST,
                "--reviewer", t.REVIEWER, "--fixer", t.FIXER,
                "--reviewer-profile", "reviewer-profile", "--fixer-profile", "fixer-profile",
                "--token", f"{t.REVIEWER}={t.SEAT_PATS[0]}",
                "--token", f"{t.FIXER}={t.SEAT_PATS[1]}", *t.READER_ARGS]
        script = f"""
import argparse, contextlib, io, json, sys
sys.path.insert(0, {str(pathlib.Path(__file__).parents[1])!r})
from diaktoros import cli

class Context:
    def register_cli_command(self, name, help_text, setup, description="", **kw):
        self.setup = setup
    def register_skill(self, *args, **kw):
        pass

def dk(argv):
    context = Context()
    cli.register_cli(context, settings=None)
    parser = argparse.ArgumentParser(prog="hermes dk")
    context.setup(parser)
    parsed, said = parser.parse_args(argv), io.StringIO()
    with contextlib.redirect_stdout(said):
        return parsed.func(parsed), said.getvalue()

removed, said = dk(["uninstall", "--loop", {LOOP_ID!r}])
installed = dk({init!r}) if removed == 0 else (None, "")
print(json.dumps({{"uninstall": removed, "init": installed[0], "said": said + installed[1]}}))
"""
        done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                              env=dict(os.environ), timeout=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def test_nothing_replaces_the_loop_between_the_recheck_and_its_removal(self):
        """#2938 review F17: the recheck and the removal are one step under the lock. Without
        that, another operator could take the loop back and install a replacement after the
        recheck had passed, and setup's removal would then delete the replacement.

        Setup is stopped right after its recheck says yes. A second process then runs the real
        uninstall and, if that works, the real init, to their end. What is asserted is what
        happened, not what was printed: the competitor did not get in, and the loop setup then
        removed is the one it asked about."""
        from diaktoros.cli import setup_command
        from diaktoros.config import install_marker
        self.interrupted()
        asked = install_marker.seen(LOOP_ID)
        self.assertIsNotNone(asked)
        real_check, real_verb, seen = setup_command._asked_about, setup_command._verb, {}

        def recheck(loop_id, repo, was):
            still = real_check(loop_id, repo, was)
            if still and "competitor" not in seen:
                seen["competitor"] = self.competitor()
                seen["after competitor"] = install_marker.seen(LOOP_ID)
            return still

        def verb(*argv):
            if argv[0] == "uninstall":
                seen["removing"] = install_marker.seen(LOOP_ID)
            return real_verb(*argv)
        with patch.object(setup_command, "_asked_about", side_effect=recheck), \
                patch.object(setup_command, "_verb", side_effect=verb):
            rc, out = self.at_the_take_back_prompt(lambda: None)
        got = seen["competitor"]
        self.assertEqual((got["uninstall"], got["init"]), (2, None), got["said"])
        self.assertEqual(seen["after competitor"], asked, "it changed nothing")
        self.assertEqual(seen["removing"], asked, "what setup removed is what it asked about")
        self.assertEqual(rc, 0, out)
        self.assertEqual(install_marker.state(LOOP_ID), "")
        self.assertEqual(config.load_id(LOOP_ID)["repo"], t.REPO)
        # Once the take-back is over, the same competitor does get in, with the same commands.
        later = self.competitor()
        self.assertEqual((later["uninstall"], later["init"]), (0, 0), later["said"])
        self.assertEqual(install_marker.state(LOOP_ID), "")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_an_unfinished_install_that_cannot_be_taken_back_stops_setup(self):
        from diaktoros.cli import setup_command
        from diaktoros.config import install_marker
        self.interrupted()
        at_terminal = [flag for flag in self.flags() if flag != "--yes"]
        real = setup_command._verb
        with patch("builtins.input", return_value="y"), \
                patch.object(sys.stdin, "isatty", return_value=True), patch.object(
                setup_command, "_verb",
                side_effect=lambda *argv: 2 if argv[0] == "uninstall" else real(*argv)):
            rc, out = self.setup_cli(*at_terminal)
        self.assertEqual(rc, 2, out)
        self.assertIn("the unfinished install could not be taken back", out)
        self.assertNotIn("init dry run", out)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_an_install_that_finishes_or_is_taken_back_by_init_leaves_no_marker(self):
        from diaktoros.cli import common as cli_common
        from diaktoros.config import install_marker
        with patch.object(cli_common, "_install_routes", side_effect=RuntimeError("registry")):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 2, out)                           # init's own rollback: all gone
        self.assertEqual((LOOP_FILE.exists(), install_marker.path(LOOP_ID).exists()), (False, False))
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertEqual((LOOP_FILE.exists(), install_marker.path(LOOP_ID).exists()), (True, False))
        rc, out = self.setup_cli(*self.flags())
        self.assertIn(f"loop {LOOP_ID!r} is configured — kept as it is", out)

    def test_a_shim_that_cannot_be_written_takes_the_install_back(self):
        """#2938 review F2: init used to go on past a failed shim step and call the loop
        installed. A loop without its shims has routes the gateway cannot run."""
        from diaktoros import routes
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims
        real, wrote = gate_shims.install, []

        def fail(loop, dry_run=False, **kw):
            if dry_run:
                return real(loop, dry_run=True, **kw)
            wrote.extend(real(loop, **kw))               # the shims are written, then it fails
            raise OSError("disk full")
        hooked = []
        with patch.object(gate_shims, "install", side_effect=fail), patch.object(
                __import__("diaktoros.cli.common", fromlist=["x"]), "_install_hooks",
                side_effect=lambda *a, **k: hooked.append(a) or []):
            rc, out = self.setup_cli(*self.flags("--admin-token", t.FIXER))
        self.assertEqual(rc, 2, out)
        self.assertTrue(wrote)
        self.assertIn("gate shim install FAILED: disk full\n"
                      "  shims, routes and config taken back; fix the above and re-run init", out)
        self.assertEqual(hooked, [], "no hook was created for a loop that was taken back")
        self.assertEqual((LOOP_FILE.exists(), install_marker.path(LOOP_ID).exists()), (False, False))
        self.assertFalse([name for name in (f"{LOOP_ID}-review", f"{LOOP_ID}-fix")
                          if routes.route(name)])
        self.assertFalse([line for line in wrote if "wrote" in line
                          and pathlib.Path(line.split()[-1]).exists()], wrote)
        rc, out = self.setup_cli(*self.flags())                  # and nothing is in the way
        self.assertEqual(rc, 0, out)

    def test_a_shim_failure_whose_routes_cannot_be_restored_says_so(self):
        from diaktoros import routes
        from diaktoros.config import install_marker
        from diaktoros.gate import shims as gate_shims

        def fail(loop, dry_run=False, **kw):
            if dry_run:
                return []
            raise OSError("disk full")
        with patch.object(gate_shims, "install", side_effect=fail), \
                patch.object(routes, "restore_entries", side_effect=OSError("registry locked")):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 2, out)
        self.assertIn("ROLLBACK FAILED — inspect before retrying: routes: registry locked", out)
        # Each part is taken back on its own: the config still went, so there is no loop to
        # mark, and the routes the message names are what is left to inspect.
        self.assertEqual((LOOP_FILE.exists(), install_marker.path(LOOP_ID).exists()), (False, False))

    def test_another_loops_unfinished_install_does_not_block_uninstall_doctor_or_arm(self):
        """#2938 review F3: uninstall reads every loop to see whether a route is shared. An
        unfinished sibling made that raise, after hooks and the job were already gone."""
        from diaktoros.config import install_marker
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        other = t.LOOPS_DIR / "othermarked.json"
        other.write_text(json.dumps({**json.loads(LOOP_FILE.read_text()), "id": "othermarked",
                                     "repo": "acme/other"}))
        marker = install_marker.path("othermarked")
        marker.touch()
        for path in (other, marker):
            self.addCleanup(path.unlink, missing_ok=True)
        for verb in (["doctor"], ["arm", "--pause"]):            # acting on every loop: refused
            rc, out = t.run_cli(t.parser_for(None).parse_args(verb))
            self.assertEqual(rc, 2, out)
            self.assertIn("loop 'othermarked': its install did not finish", out)
        rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))
        self.assertEqual((rc, LOOP_FILE.exists()), (0, False), out)
        rc, out = t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", "othermarked"]))
        self.assertEqual((rc, other.exists(), marker.exists()), (0, False, False), out)

    def test_init_refuses_a_loop_whose_install_did_not_finish_with_what_to_do(self):
        self.interrupted()
        rc, out = t.run_cli(t.parser_for(None).parse_args(
            ["init", "--repo", t.REPO, "--id", LOOP_ID, "--host", t.HOST, "--reviewer", t.REVIEWER,
             "--fixer", t.FIXER, "--reviewer-profile", "reviewer-profile",
             "--fixer-profile", "fixer-profile", "--token", f"{t.REVIEWER}={t.SEAT_PATS[0]}",
             "--token", f"{t.FIXER}={t.SEAT_PATS[1]}", *t.READER_ARGS]))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: loop {LOOP_ID!r}: its install did not finish", out)
        self.assertIn(f"`hermes dk uninstall --loop {LOOP_ID}`", out)
        self.assertNotIn("use `hermes dk set`", out)
        t.run_cli(t.parser_for(None).parse_args(["uninstall", "--loop", LOOP_ID]))

    def test_init_interrupted_while_creating_hooks_names_the_admin_uninstall_needs(self):
        """With a hook admin, init was creating hooks: the command setup prints must carry that
        login, since uninstall removes the hooks with it. The command is run as printed."""
        import shlex
        from diaktoros import gh
        world = lambda: json.loads(t.WORLD_FILE.read_text())  # noqa: E731
        t.WORLD_FILE.write_text(json.dumps({**world(), "hooks": []}))
        real, posts = gh.api, []

        def api(loop, path, *args, **kwargs):
            if kwargs.get("method") == "POST" and path.endswith("/hooks"):
                posts.append(kwargs.get("login"))
                if len(posts) == 2:
                    raise KeyboardInterrupt
            return real(loop, path, *args, **kwargs)
        admin = ("--admin-token", t.FIXER)
        with patch.object(gh, "api", api):
            rc, out = self.setup_cli(*self.flags(*admin))
        self.assertEqual((rc, posts), (130, [t.FIXER, t.FIXER]), out)
        self.assertEqual(len(world()["hooks"]), 1, "one hook was created before the interrupt")
        self.assertTrue(LOOP_FILE.exists())
        printed = next(line.strip() for line in out.splitlines() if "dk uninstall" in line)
        self.assertEqual(printed, f"hermes dk uninstall --loop {LOOP_ID} --admin-token {t.FIXER}")
        rc, gone = t.run_cli(t.parser_for(None).parse_args(shlex.split(printed)[2:]))
        self.assertEqual((rc, LOOP_FILE.exists(), world()["hooks"]), (0, False, []), gone)
        rc, out = self.setup_cli(*self.flags(*admin))
        self.assertEqual((rc, len(world()["hooks"])), (0, 2), out)
        t.run_cli(t.parser_for(None).parse_args(shlex.split(printed)[2:]))

    def test_init_interrupted_before_it_writes_anything_is_safe_to_run_again(self):
        from diaktoros.cli import common as cli_common
        with patch.object(cli_common, "_write_config", side_effect=KeyboardInterrupt):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual((rc, LOOP_FILE.exists()), (130, False), out)
        self.assertIn("Run it again to go on", out)
        self.assertNotIn("uninstall", out)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)

    def shim_jobs(self):
        return [job for job in self.hermes.jobs if job.get("name") == cli.SHARED_JOB_NAME]

    def test_a_first_install_does_every_step_in_order_and_does_not_arm_unasked(self):
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        written = json.loads(self.runtime_file.read_text())
        self.assertEqual(written, {key: str(value) for key, value in self.paths.items()})
        self.assertEqual(self.runtime_file.stat().st_mode & 0o777, 0o600)
        loop = config.load_id(LOOP_ID)
        self.assertEqual((loop["repo"], loop["read_token"]), (t.REPO, t.READ_LOGIN))
        self.assertEqual(len(self.shim_jobs()), 1, self.hermes.jobs)
        self.assertEqual(self.ran, ["doctor", "selftest"])
        self.assertIn("not armed", out)
        # init's own next steps no longer tell the operator to hand-write the runtime file.
        self.assertNotIn("create the runtime file", out)

    def ci_webhook_install(self, value: str, form: bool):
        """Review on #1992 (F3): ``setup --ci-webhook`` reaches the loop it writes over the
        settings form's value, and the fixer's route carries ``check_suite`` exactly when on."""
        from diaktoros import routes
        rc, out = self.setup_cli(*self.flags(f"--ci-webhook={value}"),
                                 settings={"ci_webhook": form})
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        return loop["ci_webhook"], routes.route(loop["seats"]["fixer"]["route"])["events"]

    def test_setup_forwards_ci_webhook_on(self):
        self.assertEqual(self.ci_webhook_install("on", form=False),
                         (True, ["pull_request_review", "check_suite"]))

    def test_setup_forwards_ci_webhook_off_over_a_form_that_turns_it_on(self):
        self.assertEqual(self.ci_webhook_install("off", form=True), (False, ["pull_request_review"]))

    def comment_webhook_install(self, value: str, form: bool) -> bool:
        """#680: ``setup --comment-webhook`` reaches the loop it writes over the form's value."""
        rc, out = self.setup_cli(*self.flags(f"--comment-webhook={value}"),
                                 settings={"comment_webhook": form})
        self.assertEqual(rc, 0, out)
        return config.load_id(LOOP_ID)["comment_webhook"]

    def test_setup_forwards_comment_webhook_on(self):
        self.assertIs(self.comment_webhook_install("on", form=False), True)

    def test_setup_forwards_comment_webhook_off_over_a_form_that_turns_it_on(self):
        self.assertIs(self.comment_webhook_install("off", form=True), False)

    def protection_webhook_install(self, value: str, form: bool) -> tuple[bool, list]:
        """#683: ``setup --protection-webhook`` reaches the loop it writes over the form's value,
        and the reviewer's repo hook carries the protection events only when on."""
        rc, out = self.setup_cli(*self.flags(f"--protection-webhook={value}"),
                                 settings={"protection_webhook": form})
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        return loop["protection_webhook"], config.hook_events(loop, "reviewer")

    def test_setup_forwards_protection_webhook_on(self):
        self.assertEqual(self.protection_webhook_install("on", form=False),
                         (True, ["pull_request", *config.PROTECTION_EVENTS]))

    def test_setup_forwards_protection_webhook_off_over_a_form_that_turns_it_on(self):
        self.assertEqual(self.protection_webhook_install("off", form=True), (False, ["pull_request"]))

    def test_a_re_run_reports_and_changes_nothing(self):
        self.assertEqual(self.setup_cli(*self.flags())[0], 0)
        before = (LOOP_FILE.read_bytes(), self.runtime_file.read_bytes(), self.hermes.jobs)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertEqual((LOOP_FILE.read_bytes(), self.runtime_file.read_bytes(),
                          self.hermes.jobs), before)
        self.assertIn("in place — nothing to change", out)
        self.assertIn("is configured — kept", out)
        self.assertIn("already scheduled", out)
        creates = [c for c in self.hermes.calls if c[:2] == ["cron", "create"]]
        self.assertEqual(len(creates), 1, creates)

    def test_a_failed_check_stops_before_arming_even_with_arm(self):
        for failing in ("doctor", "selftest"):
            with self.subTest(failing=failing):
                self.ran, self.fail_check = [], failing
                rc, out = self.setup_cli(*self.flags("--arm"))
                self.assertEqual(rc, 1, out)
                self.assertNotIn("arm", self.ran)
                self.assertIn("setup stopped before arming", out)
                # #1618: the stop also prints the onboard summary (the same printer `onboard` uses).
                self.assertIn(f"[{LOOP_ID}] onboarding for {t.REPO}", out)
                self.assertIn("unattended fixer pushes: off", out)

    def test_arm_runs_only_after_a_clean_pass_when_asked(self):
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, ["doctor", "selftest", "arm"])

    # -- #1698: the stops in step 2 and arm's exit code ----------------------------------------

    def test_declining_the_install_stops_with_nothing_installed(self):
        from diaktoros.cli import setup_command
        asked = []

        def agree(question, default, interactive, unattended):
            asked.append(question)
            return question != "Install this loop?"
        with patch.object(setup_command, "_agree", agree):
            rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 1, out)
        self.assertIn("Install this loop?", asked)
        self.assertIn("setup stopped: nothing installed", out)
        self.assertFalse(LOOP_FILE.exists())
        self.assertEqual(self.ran, [])

    def test_an_existing_loop_that_does_not_load_stops_setup(self):
        LOOP_FILE.write_text("{not json")
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"loop {LOOP_ID!r} exists but does not load", out)
        self.assertEqual(self.ran, [])

    def test_a_failed_init_stops_setup(self):
        from diaktoros.cli import setup_command
        real = setup_command._verb

        def verb(*argv):
            if argv and argv[0] == "init" and "--dry-run" not in argv:
                return 2
            return real(*argv)
        with patch.object(setup_command, "_verb", verb):
            rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 2, out)
        self.assertIn("setup stopped: init failed", out)
        self.assertFalse(LOOP_FILE.exists())
        self.assertEqual(self.ran, [])

    def test_setup_returns_arms_exit_code(self):
        self.fail_check = "arm"
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.ran, ["doctor", "selftest", "arm"])
        self.assertIn("arm was not confirmed", out)

    def test_the_merge_check_step_runs_after_the_checks_and_before_arming(self):
        # #1163 M2c: step 5 offers the loop's ruleset; it never stops setup.
        from diaktoros.cli import setup_command as cli_setup
        seen = []
        with patch.object(cli_setup, "_setup_merge_check",
                          side_effect=lambda args, loop, admin, interactive: (
                              self.ran.append("merge-check"),
                              seen.append((args.protect, loop["id"], interactive)))):
            rc, out = self.setup_cli(*self.flags("--arm", "--protect"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, ["doctor", "selftest", "merge-check", "arm"])
        self.assertEqual(seen, [(True, LOOP_ID, False)])

    def test_a_broken_path_is_repaired_and_the_model_overrides_kept(self):
        override = {"model": "m", "upstream": "https://api.example/v1/chat/completions",
                    "key_file": "/k"}
        stale = {**{key: str(value) for key, value in self.paths.items()},
                 "rust": str(self.root / "moved"), "seats": {"reviewer": override}}
        self.runtime_file.write_text(json.dumps(stale))
        self.runtime_file.chmod(0o600)
        argv = [a for a in self.flags() if not a.startswith(
            tuple(f"--{key}=" for key in (*runtime_detect.HOST_KEYS, "rust")))]
        with patch.object(runtime_detect, "detect", return_value={"rust": str(self.paths["rust"])}):
            rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 0, out)
        written = json.loads(self.runtime_file.read_text())
        self.assertEqual(written["rust"], str(self.paths["rust"]))
        self.assertEqual(written["source"], str(self.paths["source"]))
        self.assertEqual(written["seats"], {"reviewer": override})
        self.assertIn("(detected)", out)
        self.assertIn("(kept)", out)

    def test_a_given_venv_brings_its_own_runtime(self):
        """Only --venv given: the runtime is derived from that venv, not left for --runtime."""
        argv = [a for a in self.flags() if not a.startswith("--runtime=")]
        rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.runtime_file.read_text())["runtime"],
                         str(self.paths["runtime"]))
        self.assertIn("(detected)", out)

    def test_the_runtime_follows_the_chosen_venv_not_detection(self):
        """#242: detection points at another venv's runtime; --venv names this one. The runtime
        written is the given venv's, whatever order HOST_KEYS lists the keys in."""
        other = self.root / "elsewhere-python"
        (other / "bin").mkdir(parents=True)
        argv = [a for a in self.flags() if not a.startswith("--runtime=")]
        for keys in (runtime_detect.HOST_KEYS, ("source", "runtime", "venv", "rust")):
            with self.subTest(order=keys):
                self.runtime_file.unlink(missing_ok=True)
                with patch.object(runtime_detect, "HOST_KEYS", keys), \
                        patch.object(runtime_detect, "detect", return_value={"runtime": str(other)}):
                    rc, out = self.setup_cli(*argv)
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(self.runtime_file.read_text())["runtime"],
                                 str(self.paths["runtime"]))

    def test_a_path_that_cannot_be_found_is_named_and_nothing_is_armed(self):
        argv = [a for a in self.flags("--arm") if not a.startswith("--source=")]
        with patch.object(runtime_detect, "detect", return_value={}):
            rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --source PATH", out)
        self.assertFalse(self.runtime_file.exists(), "a partial runtime file is never written")
        self.assertNotIn("arm", self.ran)

    def test_rust_is_optional_given_kept_detected_or_none(self):
        """A host with no Rust toolchain still sets up: ``rust`` is recorded only when given,
        kept or detected, and ``--rust ""`` records none. A given path with no ``bin/cargo`` is
        still refused, so a typo is never a silent "no Rust"."""
        bare = [a for a in self.flags() if not a.startswith("--rust=")]

        def setup(*argv, detected=None):
            with patch.object(runtime_detect, "detect", return_value=detected or {}):
                rc, out = self.setup_cli(*argv)
            written = json.loads(self.runtime_file.read_text()) if self.runtime_file.exists() else None
            return rc, out, written
        rc, out, written = setup(*bare)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("rust", written)
        self.assertIn("rust     none", out)
        rc, out, written = setup(*bare, detected={"rust": str(self.paths["rust"])})
        self.assertEqual((rc, written["rust"]), (0, str(self.paths["rust"])), out)
        self.assertIn(f"rust     {self.paths['rust']} (detected)", out)
        rc, out, written = setup(*bare)
        self.assertEqual(written["rust"], str(self.paths["rust"]), "a recorded toolchain is kept")
        self.assertIn(f"rust     {self.paths['rust']} (kept)", out)
        rc, out, written = setup(*bare, "--rust=")
        self.assertEqual((rc, written["rust"]), (0, ""), out)
        rc, out, written = setup(*bare, f"--rust={self.root / 'no-such-toolchain'}")
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --rust PATH", out)
        self.assertEqual(written["rust"], "", "a refused path leaves the file as it was")

    def test_a_recorded_rust_that_broke_is_reported_never_dropped(self):
        """#2836 review, F1: a recorded toolchain that lost its bin/cargo, with nothing detected
        to replace it, must stop setup. Writing the file without ``rust`` would turn a host that
        builds Rust into one that reads it, with no operator choice and no failing check."""
        toolchain = self.root / "was-rust"
        (toolchain / "bin").mkdir(parents=True)
        (toolchain / "bin" / "cargo").write_text("")
        bare = [a for a in self.flags() if not a.startswith("--rust=")]

        def setup(*argv, detected=None):
            with patch.object(runtime_detect, "detect", return_value=detected or {}):
                rc, out = self.setup_cli(*argv)
            return rc, out, json.loads(self.runtime_file.read_text())
        rc, out, written = setup(*bare, f"--rust={toolchain}")
        self.assertEqual((rc, written["rust"]), (0, str(toolchain)), out)
        (toolchain / "bin" / "cargo").unlink()
        before = self.runtime_file.read_text()
        rc, out, written = setup(*bare)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{toolchain}/bin/cargo does not exist", out)
        self.assertIn("pass --rust PATH", out)
        self.assertNotIn("rust     none", out)
        self.assertEqual(self.runtime_file.read_text(), before, "nothing is written")
        rc, out, written = setup(*bare, detected={"rust": str(self.paths["rust"])})
        self.assertEqual((rc, written["rust"]), (0, str(self.paths["rust"])),
                         "a detected toolchain replaces the broken one")
        (toolchain / "bin" / "cargo").write_text("")
        setup(*bare, f"--rust={toolchain}")
        (toolchain / "bin" / "cargo").unlink()
        rc, out, written = setup(*bare, "--rust=")
        self.assertEqual((rc, written["rust"]), (0, ""), "only the operator's \"\" records none")

    def test_go_is_optional_and_a_recorded_one_that_broke_is_reported(self):
        """The registry's ``go`` goes through the same helper as ``rust``: none is fine, a given
        root is recorded, and one that lost its bin/go stops setup instead of being dropped."""
        go = (self.root / "go").resolve()
        (go / "bin").mkdir(parents=True)
        (go / "bin" / "go").write_text("#!/bin/sh\n")
        (go / "bin" / "go").chmod(0o755)
        (go / "VERSION").write_text("go1.23.4\n")

        def setup(*extra):
            with patch.object(runtime_detect, "detect", return_value={}):
                rc, out = self.setup_cli(*self.flags(*extra))
            return rc, out, json.loads(self.runtime_file.read_text())
        rc, out, written = setup()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("go", written)
        self.assertIn("go       none", out)
        rc, out, written = setup(f"--go={go}")
        self.assertEqual((rc, written["go"]), (0, str(go)), out)
        (go / "bin" / "go").unlink()
        rc, out, written = setup()
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --go PATH", out)
        self.assertEqual(written["go"], str(go), "nothing is written")
        rc, out, written = setup("--go=")
        self.assertEqual((rc, written["go"]), (0, ""), out)

    def test_node_is_recorded_given_detected_or_kept(self):
        """#1149: the runtime file records the Node seats get, found here in the operator's
        environment; the worker never looks for it. A re-run refreshes it: ``--node``, else what
        is detected now, else the recorded one while it still works. ``--node ""`` is none."""
        def install(name):
            node = self.root / name
            (node / "bin").mkdir(parents=True)
            (node / "bin" / "node").write_text("#!/bin/sh\necho v22.0.0\n")
            (node / "bin" / "node").chmod(0o755)
            return node
        old, new = install("node-v20"), install("node-v22")

        def setup(*extra, detected=None):
            with patch.object(runtime_detect, "detect", return_value=detected or {}):
                rc, out = self.setup_cli(*self.flags(*extra))
            written = json.loads(self.runtime_file.read_text()) if self.runtime_file.exists() else None
            return rc, out, written
        rc, out, written = setup(detected={"node": str(old)})
        self.assertEqual((rc, written["node"]), (0, str(old)), out)
        self.assertIn(f"node     {old} (detected)", out)
        rc, out, written = setup(detected={"node": str(new)})
        self.assertEqual(written["node"], str(new), "a re-run records the Node detected now")
        rc, out, written = setup()
        self.assertEqual(written["node"], str(new), "one detection can't find is kept while it works")
        self.assertIn(f"node     {new} (kept)", out)
        rc, out, written = setup("--node=", detected={"node": str(new)})
        self.assertEqual((rc, written["node"]), (0, ""), out)
        self.assertIn("node     none (given)", out)
        rc, out, written = setup(detected={"node": str(new)})
        self.assertEqual(written["node"], str(new), "none is given each run, not kept over detection")
        link = self.root / "node-link"
        link.symlink_to(old)
        rc, out, written = setup(f"--node={link}")
        self.assertEqual(written["node"], str(old.resolve()), "a given path is recorded as its real directory")
        before = self.runtime_file.read_bytes()
        rc, out, _ = setup(f"--node={self.root / 'absent'}")
        self.assertEqual(rc, 1, out)
        self.assertIn("pass --node PATH", out)
        self.assertEqual(self.runtime_file.read_bytes(), before, "nothing written")

    def test_dry_run_writes_nothing(self):
        rc, out = self.setup_cli(*self.flags("--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("would write", out)
        self.assertFalse(self.runtime_file.exists())
        self.assertFalse(LOOP_FILE.exists())
        self.assertEqual(self.hermes.jobs, [])
        self.assertEqual(self.ran, [])
        self.assertNotIn("3. The watchdog", out)          # stops after init's dry run

    def test_a_dry_run_over_an_existing_loop_stops_at_the_watchdog(self):
        self.assertEqual(self.setup_cli(*self.flags())[0], 0)
        self.ran.clear()
        rc, out = self.setup_cli(*self.flags("--dry-run"))
        self.assertEqual(rc, 0, out)
        self.assertIn("would schedule the shared watchdog job (15m", out)
        self.assertEqual(self.ran, [])                     # no checks, no arm
        self.assertNotIn("4. Checks", out)

    def test_init_refusing_the_answers_stops_setup(self):
        argv = [a for a in self.flags() if a not in ("--read-token", t.READ_LOGIN)]
        rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 2, out)
        self.assertIn("init refused the answers", out)
        self.assertFalse(LOOP_FILE.exists())
        self.assertEqual(self.ran, [])

    def test_a_loop_id_serving_another_repository_is_refused(self):
        self.assertEqual(self.setup_cli(*self.flags())[0], 0)
        argv = self.flags()
        argv[argv.index(t.REPO)] = "acme/other"
        rc, out = self.setup_cli(*argv)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"serves {t.REPO}", out)

    def test_questions_default_to_the_settings_form(self):
        settings = {"reviewer_login": t.REVIEWER, "fixer_login": t.FIXER,
                    "reviewer_profile": "reviewer-profile", "fixer_profile": "fixer-profile",
                    "reviewer_token_file": str(t.SEAT_PATS[0]),
                    "fixer_token_file": str(t.SEAT_PATS[1]), "host": t.HOST}
        for pat in t.SEAT_PATS:
            pat.chmod(0o600)          # the settings form's token files are checked private
        typed = {"repository": t.REPO, "reader login": t.READ_LOGIN,
                 f"token file for {t.READ_LOGIN}": str(t.READ_PAT)}
        asked: list[str] = []

        def answer(prompt=""):           # Enter (the default) for everything else
            asked.append(prompt)
            return next((value for key, value in typed.items() if key in prompt), "")
        tty = io.StringIO()
        tty.isatty = lambda: True
        with patch("builtins.input", answer), \
                patch.object(sys, "stdin", tty), \
                patch.object(runtime_detect, "detect",
                             return_value={k: str(v) for k, v in self.paths.items()}):
            rc, out = self.setup_cli("--id", LOOP_ID, settings=settings)
        self.assertEqual(rc, 0, out)
        loop = config.load_id(LOOP_ID)
        self.assertEqual(loop["seats"]["reviewer"]["profile"], "reviewer-profile")
        self.assertEqual(loop["host"], t.HOST)
        self.assertIn("not armed", out)          # the arm question defaults to no
        self.assertTrue(any("Arm the repo hooks" in q for q in asked), asked)
        self.assertTrue(any(f"[{t.REVIEWER}]" in q for q in asked), asked)   # the form's default

    # -- #1618: setup resumes from the onboarding record ------------------------------------

    def installed(self):
        """A finished first install, then the seats and the hooks pinned for the record."""
        from diaktoros import onboarding, seat_model
        self.assertEqual(self.setup_cli(*self.flags())[0], 0)
        self.hooks = "armed"
        for target, value in (
                (seat_model, ("resolve_seat", lambda loop, seat, settings, resolver=None:
                              seat_model.SeatInference(seat, "p", "profile", "prov", "model-a",
                                                       "https://api.example/v1/chat/completions",
                                                       "k" * 12))),
                (onboarding, ("_hook_state", lambda loop: self.hooks))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ran.clear()
        return config.load_id(LOOP_ID)

    def record(self, loop, stage, status="passed"):
        from diaktoros import onboarding
        return onboarding.record(loop, stage, status, f"hermes dk {stage}", f"{stage} ok",
                                 runtime_file=self.runtime_file,
                                 hook_state=lambda _loop: self.hooks)

    def record_checks(self, loop):
        for stage, status in (("identities", "passed"), ("loop", "passed"),
                              ("model", "skipped")):
            self.record(loop, stage, status)

    def test_a_current_record_skips_doctor_and_selftest_and_says_so(self):
        loop = self.installed()
        self.record_checks(loop)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, [])
        self.assertIn("skipped doctor and selftest --no-model", out)
        self.assertIn("identities passed, loop passed, model skipped", out)
        # The end of setup is the onboard summary, the same function `onboard` prints with.
        self.assertIn(f"[{LOOP_ID}] onboarding for {t.REPO}", out)
        self.assertIn("next: hermes dk selftest --loop " + LOOP_ID, out)

    def test_a_current_record_still_checks_what_the_repository_needs(self):
        """#2837 review, F5: a current record skips ``doctor``, and with it the only check of what
        the repository needs. A base branch that has gained a ``go.mod`` (or a record older than
        the check) must still stop setup before arming."""
        from diaktoros import doctor
        from diaktoros.doctor import toolchain_checks
        loop = self.installed()
        self.record_checks(loop)

        def found(status):
            return patch.object(toolchain_checks, "check", return_value=[
                doctor.Check("toolchains:repo", status, "acme/widgets needs Go (go.mod at its "
                             "root), which this host does not record", "hermes dk setup --go PATH")])
        with found(doctor.MISMATCH) as checked:
            rc, out = self.setup_cli(*self.flags("--arm"))
        checked.assert_called_once()
        self.assertEqual(rc, 1, out)
        self.assertEqual(self.ran, [], "doctor itself is still skipped")
        self.assertIn("❌ toolchains:repo — acme/widgets needs Go", out)
        self.assertIn("fix: hermes dk setup --go PATH", out)
        self.assertIn("setup stopped before arming", out)
        self.assertNotIn("arm", self.ran)
        with found(doctor.UNKNOWN):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, "a root GitHub could not show is a warning, not a stop: " + out)
        self.assertIn("⚠️ toolchains:repo", out)
        with found(doctor.VERIFIED):
            rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertIn("the repository's runtimes were checked again", out)

    def test_a_partial_record_resumes_at_the_first_stage_it_does_not_cover(self):
        loop = self.installed()
        self.record(loop, "identities")
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, ["doctor", "selftest"])
        self.assertIn("starting at the loop stage (not_attempted)", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_failed_stage_is_not_skipped(self):
        loop = self.installed()
        self.record(loop, "identities")
        self.record(loop, "loop", "failed")
        self.record(loop, "model", "skipped")
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (failed)", out)

    def test_a_changed_fingerprint_restarts_at_the_stale_stage(self):
        loop = self.installed()
        self.record_checks(loop)
        # The runtime file feeds the loop stage's fingerprint (identities does not read it).
        data = json.loads(self.runtime_file.read_text())
        data["seats"] = {"reviewer": {"model": "changed"}}
        self.runtime_file.write_text(json.dumps(data))
        self.runtime_file.chmod(0o600)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (stale: loop fingerprint changed", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_changed_loop_setting_reruns_doctor_and_selftest(self):
        # #1714: a `set` of the gateway host leaves the runtime file and profiles as they were.
        loop = self.installed()
        self.record_checks(loop)
        data = json.loads(LOOP_FILE.read_text())
        data["host"] = "https://elsewhere.example"
        LOOP_FILE.write_text(json.dumps(data))
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (stale: loop fingerprint changed", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_rotated_token_in_the_same_file_reruns_doctor_and_selftest(self):
        # #1714: the same path, new contents.
        loop = self.installed()
        self.record_checks(loop)
        token_file = pathlib.Path(loop["tokens"][t.READ_LOGIN])
        original = token_file.read_bytes()
        self.addCleanup(token_file.write_bytes, original)
        token_file.write_text("ghp_" + "R" * 36)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the identities stage (stale: identities fingerprint changed",
                      out)
        self.assertNotIn("skipped doctor", out)

    def test_a_failed_hook_signature_recheck_is_rerun_by_the_next_setup(self):
        # #1714 review F2: selftest after a host change records the loop stage with the hook
        # signature check that failed; the next setup must run doctor and selftest again.
        from diaktoros import onboarding
        loop = self.installed()
        self.record_checks(loop)
        checks = [(name, "pass") for name in onboarding.required_checks("loop", loop)]
        onboarding.record(loop, "loop", "passed", "hermes dk selftest", "loop",
                          checks=checks + [("hooks:signature", "fail")],
                          runtime_file=self.runtime_file)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (failed)", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_failed_watchdog_check_is_rerun_by_the_next_setup(self):
        # #1718: a selftest --no-model that failed only on a step-6 host check (here the
        # watchdog's cron job) records the loop stage failed, so setup runs step 4 again.
        from diaktoros import onboarding
        loop = self.installed()
        self.record_checks(loop)
        checks = [(name, "pass") for name in onboarding.required_checks("loop", loop)]
        onboarding.record(loop, "loop", "passed", "hermes dk selftest", "loop",
                          checks=checks + [("cron:job", "fail")],
                          runtime_file=self.runtime_file)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (failed)", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_loop_entry_from_before_the_wider_scope_is_rerun_by_the_next_setup(self):
        # #2588 F1: a loop entry an older diaktoros wrote (no rules hash; a cron:job FAIL then
        # was dropped and the stage read passed) must not let setup skip step 4 after upgrade.
        from diaktoros import onboarding
        loop = self.installed()
        self.record_checks(loop)
        data = json.loads(onboarding.path(loop).read_text())
        data["stages"]["loop"].pop("rules", None)
        onboarding.path(loop).write_text(json.dumps(data))
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (stale: loop was recorded under other rules", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_loop_entry_judged_under_a_different_rules_hash_is_rerun_by_setup(self):
        # #2588 F3: an entry that carries a rules hash, but not this version's (its stage's
        # rules changed since it was written), must not let setup skip step 4 either.
        from diaktoros import onboarding
        loop = self.installed()
        self.record_checks(loop)
        data = json.loads(onboarding.path(loop).read_text())
        self.assertEqual(data["stages"]["loop"]["rules"], onboarding.rules("loop"))
        data["stages"]["loop"]["rules"] = onboarding._digest(["older", "rules"])
        onboarding.path(loop).write_text(json.dumps(data))
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the loop stage (stale: loop was recorded under other rules", out)
        self.assertNotIn("skipped doctor", out)

    def test_a_failed_seat_check_of_no_model_is_rerun_by_the_next_setup(self):
        # #2588 F2: selftest --no-model asks for model skipped; a seat:* FAIL in that run must
        # not leave a skipped model that setup reads as covering step 4.
        from diaktoros import onboarding
        loop = self.installed()
        self.record_checks(loop)
        onboarding.record(loop, "model", "skipped", "hermes dk selftest --no-model", "model",
                          checks=[("seat:fixer", "fail")], runtime_file=self.runtime_file)
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertIn("starting at the model stage (failed)", out)
        self.assertNotIn("skipped doctor", out)

    def test_an_armed_record_skips_arm_even_with_arm_and_a_changed_hook_state_runs_it(self):
        loop = self.installed()
        self.record_checks(loop)
        self.record(loop, "armed")
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, [])
        self.assertIn("skipped arm: armed in the onboarding record", out)
        self.hooks = "paused"                     # the hooks were paused since
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(self.ran, ["arm"], out)
        self.assertIn("starting at the armed stage (stale: ", out)

    def _record_live_turn_then_armed(self):
        """identities/loop/model, ``live_turn`` at PR 7 head ``aaaa``, then ``armed``; the PR
        head is read through ``self.head`` (#1713)."""
        from diaktoros import onboarding
        loop = self.installed()
        self.head = "a" * 40
        patcher = patch.object(onboarding, "_live_head", lambda _loop, number: self.head)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.record_checks(loop)
        onboarding.record(loop, "live_turn", "passed", "hermes dk selftest", "turn ok",
                          pr=(7, self.head), runtime_file=self.runtime_file)
        self.record(loop, "armed")
        return loop

    def test_a_stale_live_turn_alone_does_not_re_arm_unchanged_hooks(self):
        from diaktoros import onboarding
        loop = self._record_live_turn_then_armed()
        self.head = "b" * 40                      # the PR moved on since the live turn
        rows = onboarding.inspect(loop, runtime_file=self.runtime_file)
        self.assertEqual((rows["live_turn"]["status"], rows["armed"]["status"]),
                         ("stale", "stale"))   # onboard still shows the cascade
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, [], out)
        self.assertIn("skipped arm: armed in the onboarding record", out)
        self.hooks = "paused"                     # the hooks' own change still re-arms
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(self.ran, ["arm"], out)
        self.assertIn("starting at the armed stage (stale: live_turn is stale", out)

    def test_an_invalidated_armed_behind_a_stale_live_turn_still_re_arms(self):
        """F1 of the review on #2571: ``live_turn`` re-recorded against another head marks
        ``armed`` invalidated; the hooks still match, but that ``armed`` was shown against the
        old live turn, so a later stale ``live_turn`` must not let setup skip ``arm``."""
        from diaktoros import onboarding
        loop = self._record_live_turn_then_armed()
        self.head = "c" * 40
        onboarding.record(loop, "live_turn", "passed", "hermes dk selftest", "turn ok",
                          pr=(7, self.head), runtime_file=self.runtime_file)
        self.head = "b" * 40                      # and then the PR moved on again
        rows = onboarding.inspect(loop, runtime_file=self.runtime_file)
        self.assertEqual((rows["live_turn"]["status"], rows["armed"]["status"],
                          rows["armed"]["cause"], rows["armed"]["own"]),
                         ("stale", "stale", "live_turn", "stale"))
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.ran, ["arm"], out)
        self.assertNotIn("skipped arm", out)
        self.assertIn("starting at the armed stage (stale: live_turn is stale", out)

    def test_an_earlier_stale_check_stage_still_re_arms(self):
        self._record_live_turn_then_armed()
        self.head = "b" * 40
        data = json.loads(LOOP_FILE.read_text())    # the loop stage goes stale too (#1714)
        data["host"] = "https://elsewhere.example"
        LOOP_FILE.write_text(json.dumps(data))
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(self.ran, ["doctor", "selftest", "arm"], out)
        self.assertIn("starting at the armed stage (stale: loop is stale", out)

    def test_a_dry_run_over_a_current_record_writes_nothing(self):
        loop = self.installed()
        self.record_checks(loop)
        self.record(loop, "armed")
        files = [LOOP_FILE, self.runtime_file, onboarding_path(loop)]
        before = [(f.read_bytes(), f.stat().st_mtime_ns) for f in files]
        jobs = list(self.hermes.jobs)
        rc, out = self.setup_cli(*self.flags("--dry-run", "--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual([(f.read_bytes(), f.stat().st_mtime_ns) for f in files], before)
        self.assertEqual((self.ran, self.hermes.jobs), ([], jobs))
        # It stops before steps 4 to 6: no summary is printed and the record is not even read.
        self.assertNotIn("onboarding for", out)
        self.assert_a_dry_run_reads_no_record()

    def assert_a_dry_run_reads_no_record(self):
        """Run ``setup --dry-run --arm`` and fail if it read the onboarding record. Every read
        goes through handlers that catch Exception (``_resume_rows``, ``_print_onboarding``),
        so a raising stub would be swallowed (#1719): count the calls instead."""
        from diaktoros import onboarding
        with patch.object(onboarding, "inspect", wraps=onboarding.inspect) as inspect:
            self.assertEqual(self.setup_cli(*self.flags("--dry-run", "--arm"))[0], 0)
        self.assertEqual(inspect.call_args_list, [], "a --dry-run read the onboarding record")

    def test_the_dry_run_record_guard_catches_a_read_before_the_dry_run_exit(self):
        # #2590 review F1: inject the read #1719 describes (``_resume_rows`` ahead of the
        # dry-run return in ``_setup_watchdog``) and prove the guard fails on it. The old
        # guard (``inspect`` raising AssertionError) passed here: the handler swallowed it.
        from diaktoros.cli import setup_command
        loop = self.installed()
        self.record_checks(loop)
        self.record(loop, "armed")
        original = setup_command._setup_watchdog

        def read_first(args, loop_id, interactive):
            setup_command._resume_rows(config.load_id(loop_id))
            return original(args, loop_id, interactive)

        with patch.object(setup_command, "_setup_watchdog", read_first):
            with self.assertRaisesRegex(self.failureException, "read the onboarding record"):
                self.assert_a_dry_run_reads_no_record()
        self.assert_a_dry_run_reads_no_record()     # without the injected read it passes

    def test_resuming_leaves_unattended_fixer_push_as_it_was(self):
        loop = self.installed()
        self.record_checks(loop)
        self.record(loop, "armed")
        bytes_before = LOOP_FILE.read_bytes()
        pushing = config.unattended_fixer_push_enabled(loop)
        rc, out = self.setup_cli(*self.flags("--arm"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(LOOP_FILE.read_bytes(), bytes_before)
        self.assertEqual(config.unattended_fixer_push_enabled(config.load_id(LOOP_ID)), pushing)
        self.assertFalse(pushing)
        self.assertIn("unattended fixer pushes: off", out)

    def test_without_a_record_every_step_runs_and_the_summary_names_the_next_command(self):
        self.installed()
        rc, out = self.setup_cli(*self.flags())
        self.assertEqual(self.ran, ["doctor", "selftest"], out)
        self.assertNotIn("skipped", out)
        self.assertIn("next: hermes dk selftest", out)
        # #1712: a first install has nothing to resume, so no "starting at" stage line.
        self.assertIn("no onboarding record yet: running every check", out)
        self.assertNotIn("starting at the identities stage (not_attempted)", out)

    def test_without_a_terminal_it_asks_for_yes(self):
        tty = io.StringIO()
        tty.isatty = lambda: False
        with patch.object(sys, "stdin", tty):
            rc, out = self.setup_cli("--repo", t.REPO)
        self.assertEqual(rc, 2, out)
        self.assertIn("pass --yes", out)
        self.assertFalse(self.runtime_file.exists())


if __name__ == "__main__":
    unittest.main()
