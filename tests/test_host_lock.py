"""Every command that changes a loop holds the host's install lock (#3407).

``uninstall`` runs wholly inside that lock and takes no other, so it is the one lock that keeps
an uninstall and a change to the same loop apart. Here: no change begins while it is held by
another process (as an uninstall holds it), a second process is told "busy" from inside each
change, a run that only shows is not refused, and a new place that writes a loop's config has
to be named below. tests/test_set_if_config.py has the adjudication change's own.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import importlib
import json
import pathlib
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import cli, config  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.cli import host_lock, setup_command  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402
import test_gate_shims as tgs  # noqa: E402
import test_set_if_config as bound  # noqa: E402
import test_setup_add_fixer as adds  # noqa: E402

CLI = pathlib.Path(cli.__file__).resolve().parent
WRITE = re.compile(r"(?<!def )\b_(?:write|restore)_config(?:_locked)?\(")
# Each file under diaktoros/cli that writes a loop's config, and what holds the lock around it:
# the commands that reach it (each must be ``host_lock.exclusive``), or the text that takes the
# lock there. A new file that writes one fails this test until it is named, with its lock.
WRITERS = {
    "apply_command.py": ("cmd_apply",),
    "identity_command.py": ("cmd_fixer_push", "cmd_identity"),
    "triage_command.py": ("cmd_triage",),
    "set_command.py": ("cmd_set",),
    "set_adjudication.py": ("set_command.cmd_set",),
    "set_routes.py": ("set_command.cmd_set",),
    "setup_add_fixer.py": "host_lock.held(lambda: _commit(loop, updated, seen))",
    "lifecycle.py": ("cmd_migrate",),                 # `restore` takes it itself, below
    "install.py": "with install_marker.held(make_dir=True):",
    # The wizard's webhooks undo takes an address back off a loop that had none (#3487).
    "start_finish_webhooks_undo.py": "host_lock.held(change)",
    "common.py": "def _write_config(",                # the writers themselves
}
VERBS = ("set", "apply", "triage", "identity", "fixer-push", "migrate")
TRIAGE = ("triage", "--loop", "widgets", "--enable", "--triage-profile", "arbiter", "--author",
          "Owner", "--labels", "bug,docs,P1", "--fix-label", "agent-fix", "--maintainer", "owner")


class Named(unittest.TestCase):
    def test_every_file_that_writes_a_loops_config_is_named_with_its_lock(self):
        found = {path.name for path in CLI.glob("*.py") if WRITE.search(path.read_text())}
        self.assertEqual(found, set(WRITERS))
        for name, how in WRITERS.items():
            with self.subTest(file=name):
                if isinstance(how, str):
                    self.assertIn(how, (CLI / name).read_text())
                    continue
                for command in how:
                    module, _, function = command.rpartition(".")
                    module = importlib.import_module(f"diaktoros.cli.{module or name[:-3]}")
                    self.assertTrue(getattr(getattr(module, function), "host_locked", False),
                                    f"{command} does not hold the host's install lock")
        self.assertIn("with install_marker.held(make_dir=True):", (CLI / "lifecycle.py").read_text())

    def test_the_verbs_as_registered_are_the_locked_ones_behind_the_launch_refusal(self):
        class Ctx:
            def register_cli_command(self, name, summary, setup, **kwargs):
                if name == "dk":
                    self.setup = setup
        ctx = Ctx()
        cli.register_cli(ctx, settings={})
        parser = argparse.ArgumentParser(prog="hermes dk")
        ctx.setup(parser)
        verbs = next(a for a in parser._actions
                     if isinstance(a, argparse._SubParsersAction)).choices
        for verb in VERBS:
            with self.subTest(verb=verb):
                func = verbs[verb].get_default("func")
                self.assertTrue(func.__wrapped__.host_locked)      # #2944's wrapper is outside
                self.assertFalse(hasattr(func.__wrapped__, "__wrapped__"))


class Held(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"

    def held_elsewhere(self) -> None:
        process = bound.other("sys.stdin.readline()")      # until this test lets it go
        self.addCleanup(process.communicate, "\n")
        self.assertEqual(process.stdout.readline(), "held\n")

    def test_while_an_uninstall_runs_no_command_changes_a_loop(self):
        before = self.file.read_bytes()
        self.held_elsewhere()
        changes = (("set", "--loop", "widgets", "--cap", "7"),
                   ("fixer-push", "--loop", "widgets", "--enable", "--acknowledge-pr-race"),
                   ("identity", "--loop", "widgets", "--seat", "reviewer", "--pat", "x=/nope"),
                   ("apply", "--loop", "widgets"), TRIAGE, ("migrate",))
        for argv in changes:
            with self.subTest(verb=argv[0]), patch.object(install_marker, "TRIES", 1):
                rc, out = self.run_cli(list(argv), settings={"cap": 9})
                self.assertEqual((rc, out.strip()), (2, host_lock.BUSY))
                self.assertEqual(self.file.read_bytes(), before)

    def test_a_run_that_only_shows_is_not_refused(self):
        self.held_elsewhere()
        with patch.object(install_marker, "TRIES", 1):
            rc, out = self.run_cli(["triage", "--loop", "widgets"])
            self.assertEqual(rc, 0, out)
            self.assertNotIn("refused", out)
            rc, out = self.run_cli(["apply", "--loop", "widgets", "--dry-run"],
                                   settings={"cap": 9})
            self.assertNotIn(host_lock.BUSY, out)

    def test_while_a_command_changes_a_loop_no_uninstall_begins(self):
        real, said = cli_common._write_config_locked, []

        def then_an_uninstall_tries(*args, **kwargs):
            said.append(bound.other("pass").communicate(timeout=30)[0])
            return real(*args, **kwargs)
        changes = (("set", "--loop", "widgets", "--cap", "7"),
                   ("apply", "--loop", "widgets"), TRIAGE)
        for argv in changes:
            with self.subTest(verb=argv[0]):
                said.clear()
                before = self.file.read_bytes()
                with patch.object(cli_common, "_write_config_locked",
                                  side_effect=then_an_uninstall_tries):
                    rc, out = self.run_cli(list(argv), settings={"cap": 9})
                self.assertEqual(rc, 0, out)
                self.assertNotEqual(self.file.read_bytes(), before, "nothing was written")
                self.assertTrue(said, "the change wrote no config")
                self.assertEqual(set(said), {"busy\n"}, "an uninstall began inside the change")
                self.assertEqual(bound.other("pass").communicate(timeout=30)[0], "held\n")


class AddFixer(adds.AddFixer):
    def test_setup_add_fixer_and_an_uninstall_keep_each_other_out(self):
        file = config.config_dir() / f"{adds.base.LOOP_ID}.json"
        before = file.read_bytes()
        process = bound.other("sys.stdin.readline()")
        self.addCleanup(process.kill)
        self.assertEqual(process.stdout.readline(), "held\n")
        with patch.object(install_marker, "TRIES", 1):
            rc, out = self.add()
        self.assertEqual(rc, 2, out)
        self.assertIn(host_lock.BUSY, out)
        self.assertEqual(file.read_bytes(), before)
        process.communicate("\n")
        real, said = cli_common._write_config_locked, []

        def then_an_uninstall_tries(*args, **kwargs):
            said.append(bound.other("pass").communicate(timeout=30)[0])
            return real(*args, **kwargs)
        with patch.object(cli_common, "_write_config_locked", side_effect=then_an_uninstall_tries):
            rc, out = self.add()
        self.assertEqual(rc, 0, out)
        self.assertEqual(said, ["busy\n"], "an uninstall began inside the change")

    def test_a_loop_taken_back_while_the_question_was_read_is_refused_not_a_crash(self):
        # Review F1: the lock is held from the write, not from the question. An uninstall that
        # finished in between left no config, and the add raised FileNotFoundError.
        from diaktoros.cli import setup_add_fixer
        lid, real = adds.base.LOOP_ID, setup_add_fixer._agree
        file, gone = config.config_dir() / f"{lid}.json", []

        def then_taken_back(*args, **kwargs):
            gone.append(setup_command._verb("uninstall", "--loop", lid))     # the real uninstall
            return real(*args, **kwargs)
        with patch.object(setup_add_fixer, "_agree", side_effect=then_taken_back):
            rc, out = self.add()
        self.assertEqual((gone, file.exists()), ([0], False), out)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"[{lid}] is no longer installed: it was taken back while this was being "
                      "confirmed. Nothing was added", out)
        self.assertNotIn("Traceback", out)
        self.assertFalse(file.exists(), "the add wrote a config for a loop that was removed")


class FixerPush(tgs.Base):
    def test_fixer_push_and_an_uninstall_keep_each_other_out(self):
        self.install("acme/widgets")
        file = config.config_dir() / "widgets.json"
        real, said = cli_common._write_config_locked, []

        def then_an_uninstall_tries(*args, **kwargs):
            said.append(bound.other("pass").communicate(timeout=30)[0])
            return real(*args, **kwargs)
        for switch, on in ((("--enable", "--acknowledge-pr-race"), True), (("--disable",), False)):
            with self.subTest(switch=switch[0]):
                said.clear()
                with patch.object(cli_common, "_write_config_locked",
                                  side_effect=then_an_uninstall_tries):
                    rc, out = self.run_cli(["fixer-push", "--loop", "widgets", *switch])
                self.assertEqual(rc, 0, out)
                self.assertEqual(said, ["busy\n"], "an uninstall began inside the change")
                self.assertIs(config.unattended_fixer_push_enabled(config.load_id("widgets")), on)
                self.assertEqual(json.loads(file.read_bytes())["id"], "widgets")
                self.assertEqual(bound.other("pass").communicate(timeout=30)[0], "held\n")


if __name__ == "__main__":
    unittest.main()
