"""The wizard checks that the reviewer's and the fixer's account can push, before it installs
anything (#3113).

Both tokens must be able to write to the repository, and the wizard said so without looking.
An account that was never added there was found out by the loop's first review or first push.
On ``test_start_fix``'s fixture: GitHub's answer for each account is ``self.push``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_fix as fix  # noqa: E402
from diaktoros import try_target  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

FIX, REV, REVIEWED = fix.FIX, fix.REV, fix.REVIEWED
TO_REVIEWER = [*fix.review.TO_TRY, "y"]
OTHER = "ghp_another_reviewers_token_000000000000"
NO = ("{0} cannot write to acme/widgets: GitHub says that account has no push access there. "
      "Add {0} to the repository with write access, then give its token again")
UNSAID = ("GitHub did not say whether {0} can write to acme/widgets, so that is not checked "
          "here: make sure it can.")


class PushAccess(fix.Fix):
    def test_a_reviewer_whose_account_cannot_push_is_refused_before_anything_is_installed(self):
        self.push["vex-bot"] = False
        self.accounts[OTHER] = "rex-bot"
        code, out = self.start(typed=[*TO_REVIEWER, REV, OTHER, "", "y"])
        self.assertEqual(code, 0, out)
        self.assertIn(NO.format("vex-bot"), out)
        self.assertEqual(self.asked()[4:6], [fix.review.REV_Q] * 2)       # asked again
        self.assertIn("--reviewer=rex-bot", self.setups[0])
        self.assertNotIn("vex-bot-pat", self.saved())

        self.setups.clear()
        code, out = self.start(typed=[*TO_REVIEWER, REV, REV, REV, "", "y"])
        self.assertEqual((code, self.setups), (2, []), out)                # three tries end it

    def test_a_fixer_whose_account_cannot_push_is_refused_before_anything_is_changed(self):
        self.push["fix-bot"] = False
        code, out = self.start(typed=[*REVIEWED, "y", FIX, FIX, FIX, "fixer", "y"])
        self.assertEqual((code, self.after_review()), (2, []), out)
        self.assertEqual(out.count(NO.format("fix-bot")), 3)
        self.assertNotIn(fix.PROFILE_Q, self.asked())
        self.assertNotIn("fix-bot-pat", self.saved())

    def test_accounts_that_can_push_go_on_and_nothing_is_said_of_it(self):
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", ""])
        self.assertEqual((code, self.after_review()), (0, [self.add()]), out)
        self.assertNotIn("can write to", out)
        self.assertNotIn("cannot write to", out)

    def test_an_answer_that_says_nothing_either_way_is_said_and_is_not_a_refusal(self):
        self.push.update({"vex-bot": None, "fix-bot": None})
        code, out = self.start(typed=[*REVIEWED, "y", FIX, "fixer", "y", ""])
        self.assertEqual((code, self.after_review()), (0, [self.add()]), out)
        for login in ("vex-bot", "fix-bot"):
            self.assertIn(UNSAID.format(login), out)

    def test_a_repository_github_will_not_show_the_token_is_a_refusal_with_its_reason(self):
        self.push["fix-bot"], self.status = "denied", 403
        code, out = self.start(typed=[*REVIEWED, "y", FIX])
        self.assertEqual((code, self.after_review()), (2, []), out)
        self.assertIn("can't tell whether fix-bot can write to acme/widgets: GitHub refused "
                      "this token", out)

    def test_the_first_token_only_reads_and_is_not_asked_to_push(self):
        self.push["mona"] = False
        code, out = self.start(typed=[*REVIEWED, ""])
        self.assertEqual(code, 0, out)
        self.assertIn("The loop is installed.", out)


class CanPush(unittest.TestCase):
    def test_only_githubs_own_true_or_false_is_an_answer(self):
        for answer, said in (({"permissions": {"push": True}}, True),
                             ({"permissions": {"push": False, "admin": True}}, False),
                             ({"permissions": {"push": "yes"}}, None), ({"permissions": {}}, None),
                             ({"permissions": [True]}, None), ({}, None), ([], None), ("x", None)):
            with mock.patch.object(try_target.trusted_fetch, "_json", return_value=answer) as read:
                self.assertIs(try_target.can_push("/k/t", "acme/widgets"), said, answer)
            self.assertEqual(read.call_args.args[1], "/repos/acme/widgets")

    def test_a_name_that_is_not_a_repository_is_never_sent(self):
        with mock.patch.object(try_target.trusted_fetch, "_json") as read:
            for name in ("acme", "acme/widgets/../x", "acme/wid gets", ""):
                with self.assertRaises(FetchDenied):
                    try_target.can_push("/k/t", name)
        read.assert_not_called()


for _name in dir(fix.Fix):                                 # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(PushAccess):
        setattr(PushAccess, _name, None)

if __name__ == "__main__":
    unittest.main()
