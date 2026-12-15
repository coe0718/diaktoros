"""The wizard's "fix" step: its own checks, each on its own (#2966, slice 3).

The read-back after ``setup --add-fixer``; the token's place, looked at before the person is
asked; the token kept out of what is printed; and the step asking nothing when nobody is there
to answer. The step from the keyboard is tests/test_start_fix.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_fix as fix  # noqa: E402
from diaktoros.cli import start_fix, try_command  # noqa: E402

FIX, REVIEWED, ADD = fix.FIX, fix.REVIEWED, fix.ADD


class InPlace(unittest.TestCase):
    """The read-back after ``setup --add-fixer``: the loop that was shown, plus the fixer that
    was asked for, and nothing else (review of #3111, F1)."""
    WAS = {"id": "widgets", "repo": "acme/widgets", "review_only": ["mona"], "fixers": [],
           "tokens": {"mona": "/k/mona-pat"}, "seats": {"reviewer": {"login": "vex-bot"}}}
    NOW = {**WAS, "fixers": ["Fix-Bot"],
           "tokens": {"mona": "/k/mona-pat", "Fix-Bot": "/k/fix-bot-pat"},
           "seats": {"reviewer": {"login": "vex-bot"},
                     "fixer": {"login": "fix-bot", "profile": "fixer"}}}

    def differs(self, was=None, **changed) -> str:
        now = json.dumps({**self.NOW, **changed}).encode()
        with mock.patch.object(start_fix.as_seen, "read", return_value=now):
            said, judged = start_fix._in_place("widgets", json.dumps(was or self.WAS).encode(),
                                               "fix-bot", pathlib.Path("/k/fix-bot-pat"), "fixer")
        self.assertEqual(judged, now)               # what pushes are then bound to
        return said

    def test_the_loop_that_was_shown_with_the_fixer_asked_for_is_in_place(self):
        self.assertEqual(self.differs(), "")

    def test_each_way_it_can_differ_is_named(self):
        fixer, other = self.NOW["seats"]["fixer"], "something other than its fixer has changed"
        for changed, said in (
                ({"seats": {**self.NOW["seats"], "fixer": {**fixer, "login": "other"}}},
                 "its fixer is other, not fix-bot"),
                ({"seats": {"reviewer": {"login": "vex-bot"}}}, "its fixer is nobody, not fix-bot"),
                ({"fixers": ["fix-bot", "other"]},
                 "it fixes the pull requests of fix-bot, other, not fix-bot's alone"),
                ({"seats": {**self.NOW["seats"], "fixer": {**fixer, "profile": "default"}}},
                 "its fixer runs as profile default, not fixer"),
                ({"tokens": {"mona": "/k/mona-pat", "fix-bot": "/elsewhere"}},
                 "the fixer's token file is not the one this step named"),
                ({"unattended_fixer_push": True}, "fixer pushes are already on"),
                ({"review_only": ["someone-else"]}, other),             # Vex's probe
                ({"repo": "acme/other"}, other),
                ({"seats": {"reviewer": {"login": "another"}, "fixer": fixer}}, other),
                ({"tokens": {"mona": "/k/swapped", "fix-bot": "/k/fix-bot-pat"}}, other),
                ({"adjudicator": {"profile": "x"}}, other)):
            self.assertIn(said, self.differs(**changed), changed)
        for changed in ({"unattended_fixer_push": True}, {"review_only": ["x"]}):
            self.assertNotIn("its fixer is", self.differs(**changed))   # and only what differs

    def test_a_file_that_is_not_a_loop_is_not_in_place(self):
        for now in (b"", b"{not json", b"[]", b'{"seats": 1, "tokens": {}, "fixers": []}'):
            with mock.patch.object(start_fix.as_seen, "read", return_value=now):
                said, judged = start_fix._in_place("widgets", b"{}", "fix-bot",
                                                   pathlib.Path("/k"), "fixer")
            self.assertEqual((said[:17], judged), ("it cannot be read", now), now)


class Before(fix.Fix):
    def test_a_place_that_cannot_hold_the_token_ends_it_before_the_person_is_asked(self):
        def taken():                                # someone else's file where it would go
            (self.keys / "fix-bot-pat").write_text("another token\n")
            (self.keys / "fix-bot-pat").chmod(0o600)
            return "fixer"
        code, out = self.start(typed=[*REVIEWED, "y", FIX, taken, "y"])
        self.assertEqual((code, self.after_review()), (2, []), out)
        self.assertNotIn(ADD, self.asked())
        self.assertIn("is already there and holds something else", out)
        self.assertIn("Nothing was changed and no token was saved.", out)
        self.assertEqual(self.saved()["fix-bot-pat"], "another token\n")

    def test_a_profile_with_no_model_is_hermes_to_give_one_before_anything_is_changed(self):
        self.modelless = {"fixer"}
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", ""])
        self.assertEqual((code, self.after_review(), self.made), (0, [self.add()], ["fixer"]), out)
        self.assertIn("profile fixer cannot run the fixer yet: profile fixer has no model", out)
        self.assertLess(out.index("cannot run the fixer yet"), out.index("This gives the loop"))
        self.setups.clear()
        self.prompts.clear()
        self.profiles.add("refused")                    # there, no model, and Hermes is declined
        self.modelless = {"refused"}
        (self.keys / "fix-bot-pat").unlink()
        code, out = self.start("--fixer-profile", "refused", typed=[*REVIEWED, "y", FIX, "y"])
        self.assertEqual((code, self.after_review()), (2, []), out)
        self.assertNotIn(ADD, self.asked())
        self.assertNotIn("fix-bot-pat", self.saved())

    def test_a_profile_hermes_ran_for_and_left_without_a_model_is_still_not_one(self):
        self.picks = False                          # its commands exit 0; no model was chosen
        for name, there in (("fixer", True), ("brand-new", False)):
            self.setups.clear(), self.prompts.clear(), self.made.clear()
            self.modelless = {name}
            code, out = self.start("--fixer-profile", name, typed=[*REVIEWED, "y", FIX, "y"])
            self.assertEqual((code, self.after_review(), self.made), (2, [], [name]), out)
            self.assertEqual(name in self.profiles, True)
            self.assertNotIn(ADD, self.asked())
            self.assertEqual(out.count(f"profile {name} cannot run the fixer yet"), 2 if there else 1)

    def test_ctrl_c_once_the_loop_is_being_installed_says_where_to_look_not_that_nothing_is(self):
        """Review of #3111, F3. Before the install it is still true that nothing was."""
        code, out = self.start(typed=[*REVIEWED[:-1], KeyboardInterrupt])
        self.assertEqual((code, self.setups), (130, []), out)
        self.assertIn("nothing was installed by this command.", out)
        for upto in ([], ["y", FIX], ["y", FIX, "fixer"], ["y", FIX, "fixer", "y"]):
            self.setups.clear()
            for path in self.keys.glob("fix-bot-pat"):
                path.unlink()
            code, out = self.start(typed=[*REVIEWED, *upto, KeyboardInterrupt])
            self.assertEqual(code, 130, out)
            self.assertNotIn("nothing was installed by this command", out)
            self.assertIn("Stopped. This command had begun installing or changing the loop "
                          "[widgets], and it may be installed and reviewing now, with or without "
                          "a fixer: `hermes dk status --loop widgets` says what is there.", out)

    def test_the_typed_token_is_made_known_to_the_redactor_before_github_is_asked(self):
        order, redact = [], mock.Mock()
        redact.add_file.side_effect = lambda path: order.append(("redact", path.read_text()))
        args = argparse.Namespace(fixer_token="", fixer_profile="")
        scratch = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(start_fix.try_target, "login",
                               side_effect=lambda *_a: order.append(("github", "")) or "fix-bot"), \
                mock.patch.object(start_fix.start_target, "unwritable", return_value=""), \
                mock.patch("diaktoros.cli.start_command._typed", return_value=FIX):
            found = start_fix._fixer(args, "acme/widgets", {}, scratch, redact)
        self.assertEqual((found[1], order), ("fix-bot", [("redact", FIX), ("github", "")]))

    def test_with_nobody_to_answer_it_asks_nothing_and_changes_nothing(self):
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=AssertionError("asked")), \
                contextlib.redirect_stdout(out):
            code = start_fix.offer(argparse.Namespace(), "acme/widgets",
                                   {"reader": "mona", "reviewer": "vex-bot", "profile": "default",
                                    "seen": b""},
                                   "mona", pathlib.Path("/nowhere"), try_command.redactor(), False)
        self.assertEqual(code, 0)
        self.assertIn("Stopping here is fine: the loop goes on reviewing", out.getvalue())


for _name in dir(fix.Fix):                                 # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Before):
        setattr(Before, _name, None)

if __name__ == "__main__":
    unittest.main()
