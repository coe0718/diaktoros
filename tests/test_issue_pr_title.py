"""#3340: a PR the fixer opens for an issue ends its title with the issue's number.

The host writes it, from the run's own issue numbers, whatever title the model chose.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest
from unittest import mock

from diaktoros import broker
from diaktoros.broker import issue_prs
from diaktoros.cli import update as cli_update


class Title(unittest.TestCase):
    def test_the_title_ends_in_the_issues_it_fixes_once(self):
        for title, numbers, want in (
                ("Fix the typo", [12], "Fix the typo (#12)"),
                ("Fix the typo (#12)", [12], "Fix the typo (#12)"),
                ("Fix the typo(#12) ", [12], "Fix the typo (#12)"),
                ("Fix two things", [12, 13], "Fix two things (#12, #13)"),
                ("Fix two things (#12)", [12, 13], "Fix two things (#12, #13)"),
                ("Fix two things (#13,#12)", [12, 13], "Fix two things (#12, #13)"),
                ("Follow-up (#9)", [12], "Follow-up (#9) (#12)"),        # another's number stays
                # Review of #3343, F1: the issue's own number leaves any group it is in.
                ("Undo it (#12, #9)", [12], "Undo it (#9) (#12)"),
                ("Undo it (#9, #12, #13)", [12, 13], "Undo it (#9) (#12, #13)"),
                ("Fix (#12) (#12)", [12], "Fix (#12)"),
                ("Fix (#12) (#9)", [12], "Fix (#9) (#12)"),
                ("Fix (#12) the typo", [12], "Fix the typo (#12)"),
                ("Fix ( #12 , #9 )", [12], "Fix (#9) (#12)"),
                # Round 2, F2: text right after a group that goes is never joined to what precedes.
                ("Fix (#12)foo", [12], "Fix foo (#12)"),
                ("Fix(#12)`foo`", [12], "Fix `foo` (#12)"),
                ("Fix(#12)(#13)foo", [12, 13], "Fix foo (#12, #13)"),
                ("(#12)foo", [12], "foo (#12)"),
                ("Fix (#12), then foo", [12], "Fix, then foo (#12)"),
                ("Fix (#12, #9)foo", [12], "Fix (#9)foo (#12)"),
                # #3350: markdown emphasis, a link or a bracket keeps its separator too.
                ("Fix (#12)*one*", [12], "Fix *one* (#12)"),
                ("Fix (#12)_one_", [12], "Fix _one_ (#12)"),
                ("Fix (#12)[docs](u)", [12], "Fix [docs](u) (#12)"),
                ("Fix (#12)(see)", [12], "Fix (see) (#12)"),
                ("Fix (#12)-ish", [12], "Fix -ish (#12)"),
                ("Fix (#12).", [12], "Fix. (#12)"),
                ("Fix (#12)!", [12], "Fix! (#12)"),
                ("(Fix (#12))", [12], "(Fix) (#12)"),
                ("Fix (#12)(#9)foo", [12], "Fix (#9)foo (#12)"),
                ("Fix #12: the typo", [12], "Fix #12: the typo (#12)"),
                ("Fix the typo (#120)", [12], "Fix the typo (#120) (#12)"),
                ("(#12)", [12], "(#12)")):
            with self.subTest(title=title, numbers=numbers):
                self.assertEqual(issue_prs.issue_pr_title(title, numbers), want)

    def test_a_batch_pr_is_opened_with_every_number(self):
        sent = []

        def write(loop, path, method, body, login):
            sent.append(body)
            return {"number": 30, "head": {"ref": "b"}}, ""
        with mock.patch.object(broker, "_write", side_effect=write), \
                mock.patch.object(broker, "_audit"), \
                mock.patch.object(issue_prs, "label_issue_pr"), \
                mock.patch.object(broker, "_signed", side_effect=lambda _l, text, *_a: text):
            issue_prs.open_issue_pr({"repo": "o/r", "base": "main"}, repo="o/r", number=12,
                                    branch="b", title="Fix two things", body="x", login="fix",
                                    batch=(13,))
        self.assertEqual(sent[0]["title"], "Fix two things (#12, #13)")

    def test_update_still_names_the_pr_and_drops_the_issue_numbers(self):
        for subject in ("Merge pull request #40 from a/b\n\nFix two things (#12, #13)",
                        "Fix two things (#12, #13) (#40)", "Fix two things (#12) (#40)"):
            with self.subTest(subject=subject):
                self.assertEqual(cli_update.merged_prs([{"commit": {"message": subject}}]),
                                 [(40, "Fix two things")])


if __name__ == "__main__":
    unittest.main()
