"""The wizard's "fix" step: its own checks, each on its own (#2966, slice 3).

The read-back after ``setup --add-fixer``; the token's place, looked at before the person is
asked; the token kept out of what is printed; and the step asking nothing when nobody is there
to answer. The step from the keyboard is tests/test_start_fix.py.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import io
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_fix as fix  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros.cli import start_fix, try_command  # noqa: E402

FIX, REVIEWED, ADD = fix.FIX, fix.REVIEWED, fix.ADD


class InPlace(unittest.TestCase):
    """The read-back after ``setup --add-fixer``, which keeps a seat that is already there."""

    def differs(self, **changed) -> str:
        loop = {"id": "widgets", "fixers": ["Fix-Bot"], "unattended_fixer_push": False,
                "tokens": {"mona": "/k/mona-pat", "fix-bot": "/k/fix-bot-pat"},
                "seats": {"fixer": {"login": "fix-bot", "profile": "fixer"}}, **changed}
        with mock.patch.object(start_fix.config, "load_id", return_value=loop):
            return start_fix._in_place("widgets", "fix-bot", pathlib.Path("/k/fix-bot-pat"), "fixer")

    def test_the_fixer_asked_for_with_pushes_off_is_in_place(self):
        self.assertEqual(self.differs(), "")

    def test_each_way_it_can_differ_is_named(self):
        for changed, said in (
                ({"seats": {"fixer": {"login": "other", "profile": "fixer"}}},
                 "its fixer is other, not fix-bot"),
                ({"seats": {}}, "its fixer is nobody, not fix-bot"),
                ({"fixers": ["fix-bot", "other"]},
                 "it fixes the pull requests of fix-bot, other, not fix-bot's alone"),
                ({"seats": {"fixer": {"login": "fix-bot", "profile": "default"}}},
                 "its fixer runs as profile default, not fixer"),
                ({"tokens": {"fix-bot": "/elsewhere"}},
                 "the fixer's token file is not the one this step named"),
                ({"unattended_fixer_push": True}, "fixer pushes are already on")):
            self.assertIn(said, self.differs(**changed), changed)

    def test_a_loop_that_does_not_load_is_not_in_place(self):
        with mock.patch.object(start_fix.config, "load_id",
                               side_effect=config.ConfigError("gone")):
            self.assertEqual(start_fix._in_place("widgets", "fix-bot", pathlib.Path("/k"), "fixer"),
                             "it does not load (gone)")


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

    def test_the_typed_token_is_made_known_to_the_redactor_before_github_is_asked(self):
        order, redact = [], mock.Mock()
        redact.add_file.side_effect = lambda path: order.append(("redact", path.read_text()))
        args = argparse.Namespace(fixer_token="", fixer_profile="")
        scratch = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        with mock.patch.object(start_fix.try_target, "login",
                               side_effect=lambda *_a: order.append(("github", "")) or "fix-bot"), \
                mock.patch("diaktoros.cli.start_command._typed", return_value=FIX):
            found = start_fix._fixer(args, "acme/widgets", {}, scratch, redact)
        self.assertEqual((found[1], order), ("fix-bot", [("redact", FIX), ("github", "")]))

    def test_with_nobody_to_answer_it_asks_nothing_and_changes_nothing(self):
        out = io.StringIO()
        with mock.patch("builtins.input", side_effect=AssertionError("asked")), \
                contextlib.redirect_stdout(out):
            code = start_fix.offer(argparse.Namespace(), "acme/widgets",
                                   {"reader": "mona", "reviewer": "vex-bot", "profile": "default"},
                                   "mona", pathlib.Path("/nowhere"), try_command.redactor(), False)
        self.assertEqual(code, 0)
        self.assertIn("Stopping here is fine: the loop goes on reviewing", out.getvalue())


for _name in dir(fix.Fix):                                 # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Before):
        setattr(Before, _name, None)

if __name__ == "__main__":
    unittest.main()
