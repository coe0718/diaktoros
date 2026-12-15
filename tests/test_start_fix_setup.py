"""The wizard's "fix" step on the real ``setup --add-fixer`` and ``fixer-push`` (#2966, slice 3).

tests/test_start_fix.py records those verbs. Here they run, on the loop the wizard's review
step really installed (``test_start_review_setup``'s fixture): what the step is handed back is
the loop as it is on disk, read by the step's own read-back.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_start_review_setup as installed  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import start_fix, start_review  # noqa: E402

t = installed.t
PROFILE = "fixer-profile"


class Fix(installed.Step):
    def setUp(self):
        super().setUp()
        self.fixer = t.SEAT_PATS[1].read_text().strip()
        self.whose[self.fixer] = t.FIXER
        self.reviewed = ["y", self.reviewer, "", "y"]
        # Hermes is not here to ask for the profile's model (tests/test_start_fix_checks.py).
        self.enterContext(mock.patch.object(start_fix, "_has_model", return_value=True))

    def edited(self) -> bytes:
        """The loop changed under the wizard, as `set` would: whose pull requests it reviews."""
        path = t.LOOPS_DIR / "widgets.json"
        path.write_text(json.dumps({**json.loads(path.read_text()),
                                    "review_only": ["someone-else"]}, indent=2))
        return path.read_bytes()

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
        self.assertEqual((code, self.left, self.prompts[-1]), (0, [], "Add the fixer? [y/N]:"), out)
        loop = config.load_id("widgets")
        self.assertEqual((config.loop_seats(loop), loop["fixers"]), (("reviewer",), []))
        self.assertEqual(self.saved(), sorted(f"{who}-pat" for who in (t.READ_LOGIN, t.REVIEWER)))
        self.assertEqual(self.ran, ["doctor", "selftest"])

    def test_a_loop_changed_while_the_person_answered_gets_no_fixer(self):
        """Review of #3111, F1. Told "read-acct's stay review-only", the person answers; the
        loop is changed before their yes. The seat is not added to that other loop."""
        changed = {}

        class Whose(dict):
            def __getitem__(names, token):          # GitHub is asked whose the fixer's token is:
                if token == self.fixer:             # the offer has begun, nothing is added yet
                    changed["now"] = self.edited()
                return dict.__getitem__(names, token)
        self.whose = Whose(self.whose)
        code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual(code, 2, out)
        self.assertIn("the loop is not as it was when this change was confirmed", out)
        self.assertEqual((t.LOOPS_DIR / "widgets.json").read_bytes(), changed["now"])
        self.assertFalse(config.has_fixer(config.load_id("widgets")))
        self.assertNotIn("Turn on fixer pushes now? [y/N]:", self.prompts)
        self.assertEqual(self.left, ["y"])

    def test_a_loop_changed_while_it_was_being_started_is_not_offered_a_fixer(self):
        real = start_review._started

        def started(*args):
            code = real(*args)
            self.edited()                           # read back as asked, then changed
            return code
        with mock.patch.object(start_review, "_started", side_effect=started):
            code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y"])
        self.assertEqual((code, self.left[0]), (1, "y"), out)
        self.assertIn("The loop was changed by something else while it was being started. See "
                      "`hermes dk status --loop widgets`.", out)
        self.assertNotIn("Add a fixer", out)
        self.assertFalse(config.has_fixer(config.load_id("widgets")))

    def test_a_loop_changed_after_the_fixer_was_added_does_not_get_pushes_turned_on(self):
        changed, ask = {}, start_fix._pushes

        def then_pushes(*args):                     # read back, and before the last question
            changed["now"] = self.edited()
            return ask(*args)
        with mock.patch.object(start_fix, "_pushes", side_effect=then_pushes):
            code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual((code, self.left), (2, []), out)
        self.assertIn("refused: the loop is not as it was when this change was confirmed", out)
        self.assertIn("Fixer pushes were not turned on", out)
        self.assertEqual((t.LOOPS_DIR / "widgets.json").read_bytes(), changed["now"])
        self.assertFalse(config.unattended_fixer_push_enabled(config.load_id("widgets")))

    def test_a_loop_changed_between_the_add_and_its_read_back_is_not_offered_pushes(self):
        real = start_fix._in_place

        def read_back(*args):
            self.edited()
            return real(*args)
        with mock.patch.object(start_fix, "_in_place", side_effect=read_back):
            code, out = self.step([*self.reviewed, "y", self.fixer, PROFILE, "y", "y"])
        self.assertEqual((code, self.left), (1, ["y"]), out)
        self.assertIn("something other than its fixer has changed since this step showed it "
                      "to you", out)
        self.assertFalse(config.unattended_fixer_push_enabled(config.load_id("widgets")))

    def test_a_later_run_is_told_the_command_that_adds_one(self):
        self.step(self.reviewed)
        self.prompts.clear()
        code, out = self.step(["y"])
        self.assertEqual((code, self.prompts), (0, []), out)
        self.assertIn("so there is nothing for the wizard to install", out)
        self.assertIn("It only reviews; to give it a fixer, `hermes dk start` offers that once "
                      "it has asked for the repository, or by hand: `hermes dk setup --add-fixer "
                      f"--repo {t.REPO} --id widgets`.", out)


for _name in dir(installed.Step):                          # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Fix):
        setattr(Fix, _name, None)

if __name__ == "__main__":
    unittest.main()
