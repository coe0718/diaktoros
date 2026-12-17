"""Profiles are where Hermes keeps them, also when launched from a named profile (#2944).

Hermes's root holds the default profile and ``profiles/<name>``; ``$HERMES_HOME`` is the launch
profile's home. ``config.profile_dir``/``profiles_root`` follow the root, as Hermes's
``get_default_hermes_root`` finds it; what the plugin keeps stays under the launch home.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from diaktoros import config, go_root
from diaktoros.config import hermes_layout


class Layout(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="layout-")).resolve()
        self.user = self.tmp / "user"            # $HOME: the native home is user/.hermes
        self.native = self.user / ".hermes"
        (self.native / "profiles").mkdir(parents=True)

    def at(self, home, **extra):
        return mock.patch.dict(os.environ, {"HOME": str(self.user), "HERMES_HOME": str(home),
                                            **extra})

    def test_from_the_default_launch_nothing_moves(self):
        with self.at(self.native):
            self.assertEqual(config.hermes_root(), self.native)
            self.assertEqual(config.profile_dir("default"), self.native)
            self.assertEqual(config.profile_dir("reviewer"), self.native / "profiles" / "reviewer")

    def test_from_a_named_profile_under_the_native_home_profiles_are_the_roots(self):
        launch = self.native / "profiles" / "x"
        launch.mkdir()
        with self.at(launch):
            self.assertEqual(config.home(), launch)                 # the plugin's own place
            self.assertEqual(config.profiles_root(), self.native / "profiles")
            self.assertEqual(config.profile_dir("reviewer"), self.native / "profiles" / "reviewer")
            self.assertEqual(config.profile_dir("default"), self.native)   # Hermes's default
            self.assertEqual(config.profile_dir(""), self.native)

    def test_a_custom_root_outside_the_native_home(self):
        root = self.tmp / "srv" / "hermes"
        launch = root / "profiles" / "x"
        launch.mkdir(parents=True)
        with self.at(launch):
            self.assertEqual(config.profiles_root(), root / "profiles")
            self.assertEqual(config.profile_dir("default"), root)
        with self.at(root):
            self.assertEqual(config.profiles_root(), root / "profiles")

    def test_a_data_dir_suffix_names_another_native_home(self):
        other = self.user / ".hermes-dev"
        launch = other / "profiles" / "x"
        launch.mkdir(parents=True)
        with self.at(launch, HERMES_DATA_DIR_SUFFIX="-dev"):
            self.assertEqual(hermes_layout.native_home(), other)
            self.assertEqual(config.hermes_root(), other)

    def test_a_profile_made_under_the_root_exists_from_a_named_launch(self):
        launch = self.native / "profiles" / "x"
        made = self.native / "profiles" / "rev"
        for home in (launch, made):
            home.mkdir()
            (home / "config.yaml").write_text("model: {}\n")
        with self.at(launch):
            self.assertTrue(config.profile_exists("rev"))
            self.assertFalse((launch / "profiles").exists())

    def test_a_go_root_inside_the_hermes_root_is_refused_from_a_named_launch(self):
        launch = self.tmp / "srv" / "hermes" / "profiles" / "x"
        launch.mkdir(parents=True)
        other = launch.parent / "y" / "go"
        other.mkdir(parents=True)
        with self.at(launch):
            self.assertIn("which holds credentials", go_root.unsafe(other))


if __name__ == "__main__":
    unittest.main()
