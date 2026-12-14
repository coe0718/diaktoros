"""The wizard's "fix" step on the real ``setup --add-fixer`` and ``fixer-push`` (#2966, slice 3).

tests/test_start_fix.py records those verbs. Here they run, on the loop the wizard's review
step really installed (``test_start_review_setup``'s fixture): what the step is handed back is
the loop as it is on disk, read by the step's own read-back.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_start_review_setup as installed  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402

t = installed.t
PROFILE = "fixer-profile"


class Fix(installed.Step):
    def setUp(self):
        super().setUp()
        self.fixer = t.SEAT_PATS[1].read_text().strip()
        self.whose[self.fixer] = t.FIXER
        self.reviewed = ["y", self.reviewer, "", "y"]

    def test_the_loop_it_installed_gets_the_fixer_it_asked_for_and_pushes_stay_off(self):
        code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y", ""])
        self.assertEqual(code, 0, out)
        loop = config.load_id("widgets")
        seat = loop["seats"]["fixer"]
        self.assertEqual((config.loop_seats(loop), loop["fixers"], seat["login"], seat["profile"]),
                         (("reviewer", "fixer"), [t.FIXER], t.FIXER, PROFILE))
        self.assertEqual(loop["tokens"][t.FIXER], str(self.keys / f"{t.FIXER}-pat"))
        self.assertEqual(loop["review_only"], [t.READ_LOGIN])      # theirs: still review-only
        self.assertFalse(config.unattended_fixer_push_enabled(loop))
        self.assertFalse(app_ingress.paused(state_mod.state_for(loop)))   # reviewing throughout
        self.assertEqual(self.ran, ["doctor", "selftest"] * 2)     # the install's, then the seat's
        self.assertIn("The fixer is in place and fixer pushes are OFF", out)
        self.assertIn("Fixer pushes stay off, and the loop goes on only reviewing.", out)
        self.assertNotIn(self.fixer, out)
        self.assertEqual(self.left, [])

    def test_yes_to_pushes_turns_them_on_for_that_loop(self):
        code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual(code, 0, out)
        self.assertTrue(config.unattended_fixer_push_enabled(config.load_id("widgets")), out)
        self.assertIn("Fixer pushes are on.", out)

    def test_no_to_the_fixer_leaves_the_loop_as_the_review_step_made_it(self):
        code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "n"])
        self.assertEqual(code, 0, out)
        loop = config.load_id("widgets")
        self.assertEqual((config.loop_seats(loop), loop["fixers"]), (("reviewer",), []))
        self.assertEqual(self.saved(), sorted(f"{who}-pat" for who in (t.READ_LOGIN, t.REVIEWER)))
        self.assertEqual(self.ran, ["doctor", "selftest"])

    def test_a_later_run_is_told_the_command_that_adds_one(self):
        self.step(self.reviewed)
        self.prompts.clear()
        code, out = self.step(["y"])
        self.assertEqual((code, self.prompts), (0, []), out)
        self.assertIn("so there is nothing for the wizard to install", out)
        self.assertIn("It only reviews; to give it a fixer: `hermes dk setup --add-fixer --repo "
                      f"{t.REPO} --id widgets`.", out)


for _name in dir(installed.Step):                          # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Fix):
        setattr(Fix, _name, None)

if __name__ == "__main__":
    unittest.main()
