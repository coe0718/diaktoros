"""#2944: Diaktoros refuses to run from a named Hermes launch profile, for now.

Started as ``hermes -p X dk ...``, ``$HERMES_HOME`` is ``<root>/profiles/X``. Hermes keeps its
profiles under ``<root>/profiles``, Diaktoros under its launch home, so the two disagree about
every seat profile. Sharing them properly is #3172. Until then every command refuses with what to
run instead, and every profile lookup refuses too: a gate, or a worker a parent started, inherits
the parent's ``HERMES_HOME`` and resolves profiles through the same two functions.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import argparse
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from harness.fixture import parser_for, run_cli

from diaktoros import config
from diaktoros.config import launch

ROOT = pathlib.Path(__file__).resolve().parents[1]


def leaves(parser: argparse.ArgumentParser):
    """Every (command path, parser) that runs something."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from (((name, *path), p) for path, p in leaves(child))
    if parser.get_default("func") is not None:
        yield (), parser


class NamedLaunch(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(tempfile.mkdtemp(dir=os.environ.get("TMPDIR"))) / "hermes"
        self.named = self.root / "profiles" / "work"
        self.named.mkdir(parents=True)

    def env(self, home: pathlib.Path):
        return mock.patch.dict(os.environ, {"HERMES_HOME": str(home)})

    def test_only_a_profile_under_profiles_is_named(self):
        self.assertEqual(launch.named(self.named), "work")
        self.assertEqual(launch.named(self.root), "")
        self.assertEqual(launch.named(self.root / "custom"), "")
        self.assertEqual(launch.named(self.root / "profiles" / ".deleted"), "")

    def native(self) -> pathlib.Path:
        """A user home for this test: ``Path.home()`` and the gates' HOME point at it."""
        user = self.root.parent / "user"
        user.mkdir()
        patcher = mock.patch.dict(os.environ, {"HOME": str(user)})
        patcher.start()
        self.addCleanup(patcher.stop)
        return user / ".hermes"

    def agrees_with_hermes(self, native: pathlib.Path, home: pathlib.Path) -> None:
        """Named exactly when Hermes's own root for ``home`` is not ``home`` (CI's pinned Hermes)."""
        try:
            from hermes_constants import _hermes_root_of
        except ImportError:
            return
        self.assertEqual(bool(launch.named(home)), _hermes_root_of(native, home) != home, home)

    def test_an_alias_inside_the_native_home_to_a_profile_is_named(self):
        # Review F9: ~/.hermes/work-alias -> ~/.hermes/profiles/work passed as a default launch,
        # though Hermes resolves it into ~/.hermes, and the App dispatcher dropped a delivery.
        native = self.native()
        (native / "profiles" / "work").mkdir(parents=True)
        alias = native / "work-alias"
        alias.symlink_to(native / "profiles" / "work", target_is_directory=True)
        self.assertEqual(launch.named(alias), "work")
        self.assertEqual(launch.named(native), "")
        self.agrees_with_hermes(native, alias)
        with self.env(alias), self.assertRaises(config.ConfigError):
            config.profiles_root()
        done = self.run_entry([str(ROOT / "scripts" / "gate_app.py")], alias, stdin="{}")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertNotIn("[SILENT]", done.stdout)

    def test_a_native_home_symlinked_to_any_directory_stays_default(self):
        # Review F10: ~/.hermes -> storage/profiles/my-default is the default root to Hermes; a
        # selector that read the target's shape refused every default launch.
        native = self.native()
        target = self.root.parent / "storage" / "profiles" / "my-default"
        target.mkdir(parents=True)
        native.symlink_to(target, target_is_directory=True)
        self.assertEqual(launch.named(native), "")
        self.agrees_with_hermes(native, native)
        with self.env(native):
            self.assertEqual(config.profile_dir("reviewer"), native / "profiles" / "reviewer")
        done = self.run_entry([str(ROOT / "scripts" / "gate_app.py")], native, stdin="{}")
        self.assertEqual((done.returncode, done.stdout), (0, "[SILENT]\n"), done.stderr)
        # A named profile under that symlinked root is still named.
        (target / "profiles" / "work").mkdir(parents=True)
        self.assertEqual(launch.named(native / "profiles" / "work"), "work")

    def spawned_worker(self, hermes_home: pathlib.Path) -> subprocess.CompletedProcess:
        """Run the worker the real ``Supervisor._spawn`` starts for ``hermes_home``, with the
        argv, environment and working directory it builds (Popen captured, then the worker run
        to its end)."""
        from diaktoros.run_supervisor import Supervisor
        sup = Supervisor(self.root.parent / "ledger.sqlite", fixture_mode=True,
                         fixture_command=[sys.executable, "-c", "pass"], hermes_home=hermes_home)
        seen = {}

        def popen(args, env=None, cwd=None, **_kw):
            seen.update(args=args, env=env, cwd=cwd)
            return mock.MagicMock()
        with mock.patch("diaktoros.run_supervisor.subprocess.Popen", side_effect=popen):
            sup._spawn()
        return subprocess.run(seen["args"], env=seen["env"], cwd=seen["cwd"], capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)

    def test_a_worker_for_a_symlinked_native_home_is_not_refused(self):
        # Review round 6, F10: _spawn gives the worker HOME and HERMES_HOME both set to the
        # resolved launch home, so the worker took ~ -> storage/profiles/my-default for a custom
        # root's named profile and refused every turn its default-launch parent queued.
        native = self.native()
        target = self.root.parent / "storage" / "profiles" / "my-default"
        target.mkdir(parents=True)
        native.symlink_to(target, target_is_directory=True)
        with self.env(native):
            done = self.spawned_worker(native)
        self.assertNotIn("refused", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])

    def test_a_worker_for_a_named_profile_is_refused(self):
        native = self.native()
        work = native / "profiles" / "work"
        work.mkdir(parents=True)
        with self.env(work):
            done = self.spawned_worker(work)
        self.assertEqual(done.returncode, 2, done.stderr[-800:])
        self.assertIn("run supervisor refused: Diaktoros was started from the named Hermes "
                      "profile 'work'", done.stderr)

    def test_a_worker_for_a_custom_root_aliased_to_a_profile_is_not_refused(self):
        # Review round 7, F10: a custom default root that is an alias of <root>/profiles/<name>
        # is its own root as written, but _spawn hands the worker the resolved home, which reads
        # as the named profile, so the worker refused every turn its parent queued.
        self.native()
        alias = self.root.parent / "work-alias"
        alias.symlink_to(self.named, target_is_directory=True)
        with self.env(alias):
            self.assertEqual(launch.named(alias), "")
            done = self.spawned_worker(alias)
        self.assertNotIn("refused", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        with self.env(self.named):
            done = self.spawned_worker(self.named)
        self.assertEqual(done.returncode, 2, done.stderr[-800:])
        self.assertIn("named Hermes profile 'work'", done.stderr)

    def test_a_worker_for_a_relative_custom_root_alias_is_not_refused(self):
        # Review round 9, F13: HERMES_HOME=work-alias, relative to the parent's directory, was
        # handed down as written; the worker runs in the plugin root, where it named nothing, so
        # the handoff was ignored and the resolved home read as the profile 'work'.
        self.native()
        (self.root.parent / "work-alias").symlink_to(self.named, target_is_directory=True)
        here = os.getcwd()
        os.chdir(self.root.parent)
        self.addCleanup(os.chdir, here)
        with self.env(pathlib.Path("work-alias")):
            self.assertEqual(launch.named(pathlib.Path("work-alias")), "")
            done = self.spawned_worker(None)
        self.assertNotIn("refused", done.stderr)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        with self.env(pathlib.Path("hermes") / "profiles" / "work"):
            done = self.spawned_worker(None)
        self.assertEqual(done.returncode, 2, done.stderr[-800:])
        self.assertIn("named Hermes profile 'work'", done.stderr)

    def test_outside_the_native_home_a_root_is_read_as_written(self):
        # A custom root (Docker): Hermes takes <root>/profiles/<name> as written, and any other
        # HERMES_HOME as its own root, so an alias there is a root of its own, not a profile.
        self.native()
        alias = self.root / "work-alias"
        alias.symlink_to(self.named, target_is_directory=True)
        self.assertEqual(launch.named(self.named), "work")
        self.assertEqual(launch.named(alias), "")

    def test_a_custom_root_profile_spelled_with_dot_dot_is_named(self):
        # Review round 8, F11: <root>/profiles/x/../work was read as written, its parent "..",
        # so every guard passed it, and the App gate dropped a delivery silently. Hermes applies
        # the ".." first, as the OS does (a ".." after a symlink climbs the link's target).
        self.native()
        (self.root / "profiles" / "x").mkdir()
        link = self.root / "link"
        link.symlink_to(self.root / "profiles" / "x", target_is_directory=True)
        dotted = self.root / "profiles" / "x" / ".." / "work"
        for home, name in ((dotted, "work"), (link / ".." / "work", "work"),
                           (self.named / "sub" / "..", "work"),
                           (self.root / "profiles" / "work" / "..", ""),
                           (self.root / "other" / ".." / "custom", "")):
            with self.subTest(home=str(home)):
                self.assertEqual(launch.named(home), name)
                self.agrees_with_hermes(self.root.parent / "user" / ".hermes", home)
        done = self.run_entry([str(ROOT / "scripts" / "gate_app.py")], dotted, stdin="{}")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("named Hermes profile 'work'", done.stderr)
        self.assertNotIn("[SILENT]", done.stdout)
        custom = self.root.parent / "elsewhere"
        custom.mkdir()
        control = self.run_entry([str(ROOT / "scripts" / "gate_app.py")],
                                 self.root / ".." / "elsewhere", stdin="{}")
        self.assertEqual((control.returncode, control.stdout), (0, "[SILENT]\n"), control.stderr)

    def test_a_handed_down_home_counts_only_where_it_resolves_to_the_launch_home(self):
        # Review round 8, F12: the handoff (as_launched) may only respell the worker's own home.
        # One resolving anywhere else is ignored, so it cannot pass a named launch as default.
        from diaktoros import envnames
        alias = self.root.parent / "work-alias"
        alias.symlink_to(self.named, target_is_directory=True)
        handed = envnames.name(launch.LAUNCH_ENV)
        with mock.patch.dict(os.environ, {handed: str(self.root)}):
            self.assertEqual(launch.named(self.named), "work")
            done = self.run_entry([str(ROOT / "scripts" / "gate_app.py")], self.named, stdin="{}")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertIn("named Hermes profile 'work'", done.stderr)
        with mock.patch.dict(os.environ, {handed: str(alias)}):
            self.assertEqual(launch.named(self.named), "")
            self.assertEqual(launch.named(self.root / "profiles" / "x"), "x")

    def test_profile_lookups_refuse_a_named_launch_default_included(self):
        # What a gate or a spawned worker resolves through: refused, with what to run instead.
        with self.env(self.named):
            for lookup in (config.profiles_root, lambda: config.profile_dir("reviewer"),
                           lambda: config.profile_dir("default"), lambda: config.profile_dir("")):
                with self.assertRaises(config.ConfigError) as caught:
                    lookup()
                self.assertIn("`hermes -p default dk ...`", str(caught.exception))
        with self.env(self.root):
            self.assertEqual(config.profile_dir("reviewer"), self.root / "profiles" / "reviewer")
            self.assertEqual(config.profile_dir("default"), self.root)

    def test_profile_exists_refuses_a_named_launch_for_any_name(self):
        # Review F7: "default" and an invalid name answered before the refusal.
        with self.env(self.named):
            for name in ("default", "", "not a name!", "reviewer"):
                with self.subTest(name=name), self.assertRaises(config.ConfigError):
                    config.profile_exists(name)
        with self.env(self.root):
            self.assertTrue(config.profile_exists("default"))
            self.assertFalse(config.profile_exists("not a name!"))

    def tree(self) -> list[str]:
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))

    def run_entry(self, argv, home, stdin=""):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env.update(HERMES_HOME=str(home), PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, *argv], input=stdin, capture_output=True,
                              text=True, cwd=str(ROOT / "scripts"), env=env, timeout=120)

    def test_a_gate_from_a_named_launch_refuses_before_it_reads_or_writes(self):
        # Review F8: the real gate script, as the gateway runs it.
        before = self.tree()
        for gate in ("gate_reviewer.py", "gate_fixer.py", "gate_triage.py",
                     "gate_adjudicator.py"):
            with self.subTest(gate=gate):
                done = self.run_entry([str(ROOT / "scripts" / gate)], self.named,
                                      stdin='{"action": "opened", "number": 7}')
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("refused: Diaktoros was started from the named Hermes profile "
                              "'work'", done.stderr)
                self.assertNotIn("[SILENT]", done.stdout)
        self.assertEqual(self.tree(), before, "nothing recorded, queued or claimed")

    def test_the_app_dispatcher_and_host_scripts_refuse_before_reading_anything(self):
        # Review round 3, F8: gate_app read stdin, loaded the loop and could record a refusal or
        # a pause decision (or drop silently) before any gate refused. The watchdog (cron) and
        # cleanup read config too. observe.py reads no config or state: it only filters.
        before = self.tree()
        for argv, stdin in ((["gate_app.py"], "{}"),
                            (["gate_app.py"], '{"action": "opened", "repository": '
                                              '{"full_name": "acme/widgets"}}'),
                            (["watchdog.py", "--loop", "x"], ""),
                            (["cleanup.py", "--loop", "x", "--sweep"], "")):
            with self.subTest(argv=argv, stdin=stdin):
                done = self.run_entry([str(ROOT / "scripts" / argv[0]), *argv[1:]], self.named,
                                      stdin=stdin)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("refused: Diaktoros was started from the named Hermes profile "
                              "'work'", done.stderr)
                self.assertNotIn("[SILENT]", done.stdout)
        self.assertEqual(self.tree(), before)

    def test_the_run_supervisor_from_a_named_launch_refuses_before_any_claim(self):
        db = self.named / "runs.sqlite"
        before = self.tree()
        for operation in ("sweep", "_production-worker", "status"):
            with self.subTest(operation=operation):
                done = self.run_entry(["-m", "diaktoros.run_supervisor", operation, str(db)],
                                      self.named)
                self.assertEqual(done.returncode, 2, done.stderr)
                self.assertIn("run supervisor refused", done.stderr)
        self.assertEqual(self.tree(), before)
        self.assertFalse(db.exists())

    def test_from_the_default_launch_the_entries_are_not_refused(self):
        gate = self.run_entry([str(ROOT / "scripts" / "gate_reviewer.py")], self.root,
                              stdin="{}")
        sup = self.run_entry(["-m", "diaktoros.run_supervisor", "status",
                              str(self.root / "missing.sqlite")], self.root)
        app = self.run_entry([str(ROOT / "scripts" / "gate_app.py")], self.root, stdin="{}")
        self.assertEqual((app.returncode, app.stdout), (0, "[SILENT]\n"), app.stderr)
        for done in (gate, sup, app):
            self.assertNotIn("refused: Diaktoros was started", done.stderr)
        self.assertIn("no ledger was created", sup.stderr)

    def test_every_command_is_refused_before_it_runs_from_a_named_launch(self):
        parser = parser_for(None)
        found = list(leaves(parser))
        self.assertGreater(len(found), 30, "the walk found the commands")
        for path, sub in found:
            func = sub.get_default("func")
            with self.subTest(command=" ".join(path) or "(bare)"):
                self.assertTrue(hasattr(func, "__wrapped__"), "behind the refusal")
                with self.env(self.named), mock.patch.object(
                        launch, "refusal", wraps=launch.refusal) as said:
                    code, out = run_cli(argparse.Namespace(func=func))
                self.assertEqual((code, out), (2, launch.refusal("work") + "\n"), "only that")
                said.assert_called_once_with("work")

    def test_from_the_default_launch_the_command_runs(self):
        ran = []
        from diaktoros import cli
        guarded = cli._refusing_named_launch(lambda args: ran.append(args) or 0)
        with self.env(self.root):
            self.assertEqual(run_cli(argparse.Namespace(func=guarded)), (0, ""))
        self.assertEqual(len(ran), 1)


if __name__ == "__main__":
    unittest.main()
