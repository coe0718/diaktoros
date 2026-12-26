"""The CLI package (#676, #715): every command is the one ``cli`` dispatches, with no second copy
in ``cli/__init__.py``, and no command module imports the package back.

``cli/__init__.py`` is the parser (``register_cli``); each command lives in a submodule
(``cli/reports.py``, ...), re-exported by the package so ``cli.cmd_stats`` is
``cli.reports.cmd_stats``. Callers import submodules under their old names
(``from .cli import common as cli_common``).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import ast
import importlib
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import cli  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "diaktoros" / "cli"
MODULES = ("reports", "operations", "lifecycle", "install", "setup_command", "checks", "settings",
           "set_command", "apply_command", "triage_command", "identity_command", "update",
           "try_command", "start_command", "fix_command", "release_command", "redrive_command")
SHARED = ("common", "route_sync", "set_adjudication", "host_lock", "triage_bound", "shown_loop", "set_routes", "seat_flags", "merge_check_off",
          "try_output", "prompts", "start_target", "setup_fixer", "start_review", "start_fix", "start_finish", "start_finish_triage", "start_finish_webhooks", "start_finish_webhooks_undo", "hooks_made", "start_declined", "start_fix_later", "start_fix_paused", "as_seen", "start_keys", "start_loop", "setup_sweep",
          "init_held", "setup_add_fixer", "start_profile", "start_resume", "shield", "init_interrupt", "init_routes", "hook_rollback", "try_runtimes",
          "setup_steps", "set_host_notice")  # helpers: no commands, never import cli
# Parser-only modules (#1457): an add_* registrar and no cmd_*, so no verb of their own to check
# in MODULES, but they import the command modules and so get the same import guard.
PARSERS = ("set_parser", "setup_parser")


def _defined(path: pathlib.Path) -> set[str]:
    return {node.name for node in ast.parse(path.read_text()).body
            if isinstance(node, (ast.FunctionDef, ast.ClassDef))}


class Split(unittest.TestCase):
    def test_each_moved_command_is_the_one_cli_dispatches(self):
        in_cli = _defined(PACKAGE / "__init__.py")
        for name in MODULES:
            module = importlib.import_module(f"diaktoros.cli.{name}")
            commands = sorted(n for n in _defined(PACKAGE / f"{name}.py")
                              if n.startswith("cmd_"))
            self.assertTrue(commands, name)
            for command in commands:
                with self.subTest(module=name, command=command):
                    self.assertIs(getattr(cli, command), getattr(module, command))
                    self.assertNotIn(command, in_cli, "a second copy is left in cli.py")

    def test_the_parser_dispatches_to_the_moved_code(self):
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
        for name in MODULES:
            module = importlib.import_module(f"diaktoros.cli.{name}")
            for command in (n for n in dir(module) if n.startswith("cmd_")):
                verb = command[4:].replace("_", "-")
                with self.subTest(verb=verb):
                    # behind the named-launch refusal (#2944, test_named_launch)
                    self.assertIs(verbs[verb].get_default("func").__wrapped__, getattr(module, command))

    def test_shared_helpers_have_one_binding(self):
        # cli calls them as cli_common.<name>: a second binding in cli would let a test's patch
        # reach some callers and silently miss others.
        from diaktoros.cli import common as cli_common
        for name in _defined(PACKAGE / "common.py"):
            with self.subTest(helper=name):
                self.assertFalse(hasattr(cli, name), f"cli binds {name}: call cli_common.{name}")
                self.assertTrue(callable(getattr(cli_common, name)))

    def test_no_test_patches_a_command_on_cli(self):
        # The parser dispatches each module's own cmd_*: a patch on cli's re-export would never
        # be called by `hermes dk <verb>`, so it would silently test nothing.
        pattern = re.compile(r"""patch\.object\(\s*cli\s*,\s*["']cmd_|["']diaktoros\.cli\.cmd_""")
        for path in sorted((ROOT / "tests").rglob("*.py")):
            with self.subTest(file=path.name):
                self.assertIsNone(pattern.search(path.read_text()), "patch it in its module")

    def test_setup_helpers_have_one_home(self):
        # setup moved out of install.py (#1349): a leftover copy there, or a test that assigns
        # _ask on install, would reach no caller (setup reads its own module's helpers).
        from diaktoros.cli import install as cli_install
        moved = _defined(PACKAGE / "setup_command.py")
        from diaktoros.cli import setup_command
        for name in sorted(moved):
            with self.subTest(name=name):
                self.assertFalse(hasattr(cli_install, name), f"install binds {name}")
        # ... and setup calls install's helpers as cli_install.<name>, so a patch there reaches it.
        for name in sorted(_defined(PACKAGE / "install.py")):
            with self.subTest(name=name):
                self.assertFalse(hasattr(setup_command, name), f"setup_command binds {name}")
        reach = re.compile(r"\b(?:cli_install|install)\.(%s)\b" % "|".join(sorted(moved)))
        for path in sorted([*(ROOT / "tests").rglob("*.py"), *(ROOT / "diaktoros").rglob("*.py")]):
            with self.subTest(file=path.name):
                self.assertIsNone(reach.search(path.read_text()), "use setup_command.<name>")

    def test_the_setup_parser_has_one_home(self):
        # setup's parser left setup_command at its size limit, as set's left set_command (#1457):
        # cli registers setup_parser.add_setup, and no copy is left in the command module.
        from diaktoros.cli import setup_command, setup_parser
        parser = _defined(PACKAGE / "setup_parser.py")
        self.assertIn("add_setup", parser)
        for name in sorted(parser):
            with self.subTest(name=name):
                self.assertFalse(hasattr(setup_command, name), f"setup_command binds {name}")
        self.assertIn(setup_parser.add_setup, cli._COMMANDS)

    def test_every_cli_module_is_listed(self):
        # A new cli module must join one of the lists above (#1457), or none of these guards
        # ever reads it. A module in a subpackage is named by its path ("sub/mod"), which no
        # list holds, so a subpackage fails here until the guards learn to read it (#2063).
        listed = set(MODULES + SHARED + PARSERS)
        for path in sorted(PACKAGE.rglob("*.py")):
            name = path.relative_to(PACKAGE).with_suffix("").as_posix()
            if name != "__init__":
                with self.subTest(module=name):
                    self.assertIn(name, listed, "add it to MODULES, SHARED or PARSERS")

    def test_the_listing_guard_fails_on_a_subpackage_module_and_passes_without_one(self):
        # #2063: drive the guard itself on a package copy; its old top-level glob passed this.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            package = pathlib.Path(tmp)
            for name in ("__init__", *MODULES, *SHARED, *PARSERS):
                (package / f"{name}.py").write_text("")
            self.assertEqual(self.listing_failures(package), [])
            (package / "sub").mkdir()
            for name in ("__init__", "rogue"):
                (package / "sub" / f"{name}.py").write_text("")
            failures = self.listing_failures(package)
        self.assertEqual(len(failures), 2)
        self.assertTrue(any("sub/rogue" in f for f in failures), failures)

    @staticmethod
    def listing_failures(package: pathlib.Path) -> list[str]:
        from unittest import mock
        result = unittest.TestResult()
        with mock.patch.object(sys.modules[__name__], "PACKAGE", package):
            Split("test_every_cli_module_is_listed").run(result)
        return [str(test) for test, _ in result.failures + result.errors]

    def test_no_command_module_imports_the_package(self):
        # A submodule may import its siblings (`from . import common`), never the package's own
        # names (`from . import cmd_status`, `from .. import cli`): that is the cycle back to
        # register_cli, and a second binding of whatever it imports.
        submodules = set(MODULES + SHARED + PARSERS)
        for name in MODULES + SHARED + PARSERS:
            tree = ast.parse((PACKAGE / f"{name}.py").read_text())
            for node in ast.walk(tree):
                if not isinstance(node, ast.ImportFrom):
                    continue
                names = {alias.name for alias in node.names}
                with self.subTest(module=name, line=node.lineno):
                    if node.level == 1 and node.module is None:
                        self.assertLessEqual(names, submodules, "imports the package's names")
                    self.assertFalse(node.level == 2 and node.module is None and "cli" in names)
                    self.assertNotEqual(node.module, "diaktoros.cli")
                    self.assertFalse(node.level == 0 and node.module == "diaktoros"
                                     and "cli" in names)


if __name__ == "__main__":
    unittest.main()
