"""What is said of a loop whose pause flag cannot be read stands as sentences of its own, after
the pushes sentence, never joined to it with "and" or "but" (#3138)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest
from unittest import mock

from diaktoros import config
from diaktoros.cli import setup_add_fixer, start_fix_paused

UNKNOWN = ("Whether the loop is paused cannot be read. A paused loop {} nothing until it is "
           "armed: `hermes dk status --loop w` says whether it is, and `hermes dk arm --loop w` "
           "arms it.")


class Unknown(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(start_fix_paused, "_paused", return_value=None))
        self.enterContext(mock.patch.object(config, "load_id", return_value={"id": "w"}))
        self.enterContext(mock.patch.object(config, "fixer_push_enable_command",
                                            return_value="hermes dk fixer-push --loop w --enable"))

    def pushes(self, on: bool) -> str:
        with mock.patch.object(config, "unattended_fixer_push_enabled", return_value=on):
            return setup_add_fixer._pushes("w")

    def test_pushes_off(self):
        self.assertEqual(self.pushes(False), "Fixer pushes are OFF, so nothing is fixed yet. "
                         + UNKNOWN.format("reviews")
                         + " To turn them on: hermes dk fixer-push --loop w --enable")

    def test_pushes_on(self):
        self.assertEqual(self.pushes(True), "Fixer pushes are ON for this loop. "
                         + UNKNOWN.format("reviews and fixes")
                         + " To turn them off: hermes dk fixer-push --loop w --disable")

    def test_the_fix_step(self):
        self.assertEqual(start_fix_paused.after("w", "fix-bot", False),
                         "Fixer pushes stay off. " + UNKNOWN.format("reviews"))
        self.assertEqual(start_fix_paused.after("w", "fix-bot", True),
                         "Fixer pushes are on. " + UNKNOWN.format("reviews and fixes"))


if __name__ == "__main__":
    unittest.main()
