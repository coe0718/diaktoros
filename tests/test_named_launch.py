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
import tempfile
import unittest
from unittest import mock

from harness.fixture import parser_for, run_cli

from diaktoros import config
from diaktoros.config import launch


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
