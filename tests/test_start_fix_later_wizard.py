"""Where ``hermes dk start`` offers the fix step for a loop that is already here (#3107): once
the repository is known, before the first token is asked for and before any review turn.

On ``test_start_fix``'s fixture: the keyboard is a list and the verbs are recorded. The loop
that is "here" is stood in for; the real one is tests/test_start_fix_later.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_command as base  # noqa: E402
import test_start_fix as fix  # noqa: E402
from diaktoros.cli import as_seen, start_fix_later  # noqa: E402

FIX, TOKEN = fix.FIX, fix.TOKEN
ASK = "Add a fixer to it? [y/N]:"
SEEN = b'{"the loop": "as it was shown"}'
LOOP = {"id": "by-hand", "repo": "acme/widgets", "read_token": "mona", "ingress": "sweep",
        "review_only": ["mona"], "fixers": [], "reviewers": ["vex-bot"],
        "seats": {"reviewer": {"login": "vex-bot", "profile": "default"}}}


class Wizard(fix.Fix):
    def setUp(self):
        super().setUp()
        self.here = (LOOP, SEEN)
        self.enterContext(mock.patch.object(start_fix_later, "reviewing",
                                            side_effect=lambda _repo: self.here))
        self.enterContext(mock.patch.object(start_fix_later.state_mod, "state_for"))
        self.enterContext(mock.patch.object(start_fix_later.app_ingress, "pause_flag",
                                            return_value=False))

    def added(self) -> tuple:
        return ("setup", "--yes", "--add-fixer", "--repo=acme/widgets", "--id=by-hand",
                "--fixer=fix-bot", "--fixer-profile=fixer",
                f"--fixer-token={self.keys / 'fix-bot-pat'}",
                f"--if-config={as_seen.digest(SEEN)}")

    def test_it_is_asked_right_after_the_repository_and_nothing_else_is_asked_first(self):
        code, out = self.start(typed=["acme/widgets", "y", FIX, "fixer", "y", ""])
        self.assertEqual((code, self.setups), (0, [self.added()]), out)    # bound to what was shown
        self.assertEqual(self.asked(), [base.REPO_Q, ASK, fix.FIX_Q, fix.PROFILE_Q, fix.ADD,
                                        fix.PUSH])
        self.assertNotIn("answer", self.turn.seen)          # no review turn was spent
        self.assertNotIn("Step 1.", out[out.index("This host already has a loop"):])
        self.assertIn("mona's stay review-only", out)
        self.assertEqual(sorted(self.saved()), ["fix-bot-pat"])            # the reader's: never asked
        self.assertIsNotNone(self.settings["fixer"])        # its model asked for as on this host

    def test_the_same_account_as_the_loops_reader_or_reviewer_is_still_refused(self):
        self.accounts[fix.REV] = "vex-bot"
        code, out = self.start(typed=["acme/widgets", "y", TOKEN, fix.REV, FIX, "fixer", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertIn("that is mona's token, the account the loop reads GitHub as.", out)
        self.assertIn("that is vex-bot's token, the account the loop reviews as.", out)

    def test_the_reviewers_profile_comes_from_the_loop(self):
        code, out = self.start(typed=["acme/widgets", "y", FIX, "default", "fixer", "n"])
        self.assertEqual(code, 0, out)
        self.assertIn("default is the reviewer's profile.", out)

    def test_a_no_goes_on_with_the_wizard_as_it_always_went(self):
        code, out = self.start(typed=["acme/widgets", "n", TOKEN, "7", "n"])
        self.assertEqual((code, self.setups), (0, []), out)
        self.assertEqual(self.asked()[:4], [base.REPO_Q, ASK, base.TOKEN_Q, base.PR_Q])
        self.assertIn("Going on with one review, which changes nothing here.", out)
        self.assertIn("== the review it would post:", out)

    def test_no_such_loop_or_yes_on_the_command_line_and_it_is_not_asked(self):
        self.here = None
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
        self.assertEqual((code, ASK in self.asked()), (0, False), out)
        self.here, self.terminal = (LOOP, SEEN), False
        self.prompts.clear()
        code, out = self.start("--yes", "--repo", "acme/widgets", "--pr", "7",
                               env={"GH_TOKEN": TOKEN})
        self.assertEqual((code, self.prompts, self.setups), (0, [], []), out)
        self.assertNotIn("This host already has a loop", out)

    def test_ctrl_c_before_anything_is_changed_still_says_nothing_was(self):
        for upto in ([], ["y"], ["y", FIX, "fixer"]):
            code, out = self.start(typed=["acme/widgets", *upto, KeyboardInterrupt])
            self.assertEqual((code, self.setups), (130, []), out)
            self.assertIn("nothing was installed by this command.", out)
        code, out = self.start(typed=["acme/widgets", "y", FIX, "fixer", "y", KeyboardInterrupt])
        self.assertEqual((code, self.setups), (130, [self.added()]), out)   # and once it is, where
        self.assertIn("had begun installing or changing the loop [by-hand]", out)       # to look


for _name in dir(fix.Fix):                                 # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Wizard):
        setattr(Wizard, _name, None)

if __name__ == "__main__":
    unittest.main()
