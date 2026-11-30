"""#2809: one duplicate check for every seat's follow-up, across every head of its PR.

The six pairs are real (titles and first cites as filed). #2731/#2733 is dropped; #2730/#2732,
#2742/#2746 and #2787/#2798 are filed with a line naming the first; #2775/#2776 and #2663/#2664
are different findings at one place, both filed, so an over-broad matcher turns this red. Each
shape runs through the real sweep: a ruling at a second head, a shadow after the reviewer, and
the reviewer itself.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import filing_match, run_supervisor  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
import test_filed_issues as reviewer  # noqa: E402
import test_ruling_issues as rulings  # noqa: E402
import test_shadow_issues as shadows  # noqa: E402

PAIRS = {   # (first, second): (first's title, its cite, second's title, its cite, outcome)
    (2731, 2733): ("runs_view CLOSED_SQL: no test fails when the created-after-listing guard is "
                   "removed", "diaktoros/run_supervisor/views.py:236-237",
                   "No test fails when CLOSED_SQL's created-after-listing guard is removed "
                   "(status/Desktop path)", "diaktoros/run_supervisor/views.py:236-237",
                   "duplicate"),
    (2730, 2732): ("explain/status CLI: closed-PR rows fill the 100 cap before they are split "
                   "off, hiding an open PR's failure", "diaktoros/cli/operations.py:377",
                   "status/explain CLI caps the ledger before dropping closed-PR rows, hiding "
                   "open-PR failures (#1364 follow-up)", "diaktoros/cli/operations.py:377", "band"),
    (2742, 2746): ("Occupied issue-fix holder reports an invalid retry command",
                   "diaktoros/run_supervisor/turns.py:904-905",
                   "A superseded issue fix tells the operator to run `hermes dk retry <id>`, a "
                   "form the CLI refuses", "diaktoros/run_supervisor/turns.py:905", "band"),
    (2787, 2798): ("pidpin ps fallback runs up to 5 s under the worker's gate, past the 1 s "
                   "GATE_WAIT", "diaktoros/workers.py:284",
                   "signal_lingerer's ps fallback can hold the gate past GATE_WAIT, ending a "
                   "waking worker unsignalled", "diaktoros/workers.py:282-289", "band"),
    (2775, 2776): ("explain: a red-held review whose CI passed but whose PR now conflicts is "
                   "called settled, nothing to do", "tools/explain_red_ci.py:26-33",
                   "explain: past the CI wait, the settled step says no required check is "
                   "cancelled or missing when one is", "tools/explain_red_ci.py:31-33", "band"),
    (2663, 2664): ("review_kick.prune: fixed first-20 candidate slice starves later closed PRs; "
                   "no test pins PRUNE_CONFIRMS_PER_SWEEP", "diaktoros/review_kick.py:128",
                   "review_kick.prune: a PR reopened during the batch of confirmation reads "
                   "loses its handoff entry", "diaktoros/review_kick.py:128-139", "band"),
}
DIFFERENT = {(2775, 2776), (2663, 2664)}    # two findings at one place: never dropped
LATER = "b" * 40


def body(cite):
    return f"Evidence: `{cite}` does it wrong."


class Matcher(unittest.TestCase):
    def test_each_measured_pair_stands_as_the_issue_says(self):
        for pair, (title, cite, again, again_cite, outcome) in PAIRS.items():
            with self.subTest(pair):
                got = filing_match.standing(again, filing_match.cited(body(again_cite)),
                                            filing_match.key(title), cite)
                self.assertEqual(got, outcome)

    def test_without_the_same_place_none_of_them_matches(self):
        for pair, (title, _, again, _, _) in PAIRS.items():
            with self.subTest(pair):
                self.assertIsNone(filing_match.standing(again, filing_match.cited("x.py:9000"),
                                                        filing_match.key(title), "x.py:1"))

    def test_a_bare_name_names_no_one_file_but_a_path_with_a_directory_does(self):
        bare, deep = filing_match.cited("at __init__.py:12"), ("pkg/other/__init__.py", 12, 12)
        self.assertFalse(filing_match.same_place(bare, deep))
        self.assertTrue(filing_match.same_place(("other/__init__.py", 12, 12), deep))
        self.assertFalse(filing_match.same_place(("x/views.py", 3, 3), ("y/views.py", 3, 3)))

    def test_a_range_past_the_cap_is_its_first_line(self):
        wide = ("turns.py", 1, 1 + filing_match.RANGE_CAP)
        self.assertFalse(filing_match.same_place(wide, ("turns.py", 300, 300)))
        self.assertTrue(filing_match.same_place(wide, ("turns.py", 1, 2)))
        capped = ("turns.py", 1, filing_match.RANGE_CAP)          # at the cap: a range still
        self.assertTrue(filing_match.same_place(capped, ("turns.py", 30, 30)))

    def test_the_kept_place_is_the_first_cite(self):
        self.assertEqual(filing_match.place("see a/b.py:9-3 then c.py:1"), "a/b.py:3-9")
        self.assertIsNone(filing_match.place("no cite at https://x.io/a.py:1"))


class Ruling(unittest.TestCase):
    """An adjudicator's follow-up at a second head, after its own at the first was filed."""
    setUp = rulings.FilePending.setUp
    recorded = rulings.FilePending.recorded
    file = rulings.FilePending.file
    state = rulings.FilePending.state

    def ask(self, title, cite, head):
        run = self.recorded(title)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET head=? WHERE id=?", (head, run))
            con.execute("UPDATE rulings SET head=? WHERE run_id=?", (head, run))
            con.execute("UPDATE shadow_issues SET head=?, body=? WHERE run_id=?",
                        (head, body(cite), run))
        return run

    def test_the_four_duplicates_and_the_two_different_pairs(self):
        for pair, (title, cite, again, again_cite, outcome) in PAIRS.items():
            with self.subTest(pair):
                self.setUp()
                self.ask(title, cite, rulings.HEAD)
                (first,), _ = self.file()
                later = self.ask(again, again_cite, LATER)
                filed, posts = self.file()
                if outcome == "duplicate":
                    self.assertEqual((filed, self.state(later)), ([], "duplicate"))
                    continue
                self.assertEqual(len(filed), 1)
                link = f"May be the same finding as #{first} (same place: `{cite}`)."
                self.assertIn(link, posts[0][1]["body"])
                self.assertLess(posts[0][1]["body"].index(link), posts[0][1]["body"].index("---"))
        self.assertTrue(DIFFERENT <= {p for p, v in PAIRS.items() if v[4] == "band"})


class Shadow(unittest.TestCase):
    """A shadow review's request at the head the reviewer filed from (#2742 / #2746)."""
    setUp = shadows.FilePending.setUp
    recorded = shadows.FilePending.recorded
    reviewer_filed = shadows.FilePending.reviewer_filed
    file = shadows.FilePending.file
    state = shadows.FilePending.state

    def reviewer_at(self, title, cite, issue):
        self.reviewer_filed(title)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE filed_issues SET place=?, issue_number=? WHERE run_id='r'",
                        (filing_match.place(body(cite)), issue))

    def ask(self, title, cite):
        run = self.recorded(title)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE shadow_issues SET body=? WHERE run_id=?", (body(cite), run))
        return run

    def test_in_the_band_it_is_filed_with_the_link(self):
        title, cite, again, again_cite, _ = PAIRS[(2742, 2746)]
        self.reviewer_at(title, cite, 2742)
        run = self.ask(again, again_cite)
        filed, posts = self.file()
        self.assertEqual((len(filed), self.state(run)), (1, "posted"))
        self.assertIn("May be the same finding as #2742", posts[0][1]["body"])

    def test_above_the_band_it_is_not_filed(self):
        title, cite, again, again_cite, _ = PAIRS[(2731, 2733)]
        self.reviewer_at(title, cite, 2731)
        run = self.ask(again, again_cite)
        self.assertEqual(self.file(), ([], []))
        self.assertEqual(self.state(run), "duplicate")

    def test_at_another_place_it_is_filed_without_a_link(self):
        title, _, again, _, _ = PAIRS[(2731, 2733)]
        self.reviewer_at(title, "elsewhere.py:1", 2731)
        self.ask(again, "diaktoros/run_supervisor/views.py:236")
        filed, posts = self.file()
        self.assertEqual(len(filed), 1)
        self.assertNotIn("May be the same finding", posts[0][1]["body"])


class Reviewer(reviewer.Base):
    def file(self, server, title, cite):
        return self.send(server, title=title, body=body(cite), labels=["bug"])

    def test_its_second_filing_of_one_finding_is_refused_and_names_the_first(self):
        title, cite, again, again_cite, _ = PAIRS[(2731, 2733)]
        _, run_id = self.run_row()
        server = self.broker(run_id)
        self.assertEqual(self.file(server, title, cite)["result"]["issue"], 301)
        answer = self.file(server, again, again_cite)
        self.assertFalse(answer["ok"])
        self.assertIn("already filed from this PR as #301", answer["error"])
        self.assertEqual(len(self.posts), 1)

    def test_in_the_band_its_second_is_filed_with_the_link(self):
        title, cite, again, again_cite, _ = PAIRS[(2730, 2732)]
        _, run_id = self.run_row()
        server = self.broker(run_id)
        self.file(server, title, cite)
        self.assertTrue(self.file(server, again, again_cite)["ok"])
        self.assertIn("May be the same finding as #301", self.posts[1][0]["body"])
        self.assertNotIn("May be the same finding", self.posts[0][0]["body"])


class Wiring(unittest.TestCase):
    """The list reaches the reviewer's prompt, and the adjudicator's where it files issues."""
    setUp = shadows.FilePending.setUp
    reviewer_filed = shadows.FilePending.reviewer_filed

    def prompt(self, seat, files=False):
        import test_required_checks as trc
        from diaktoros import ci, config, gh, issue_facts
        from diaktoros.run_supervisor import turn_prompts
        loop = config.normalize({**trc.raw(), "id": "w"})
        row = {"seat": seat, "repo": shadows.REPO, "pr": 7, "head": "a" * 40}
        change = mock.Mock(record="CHANGE-RECORD", diff="", description="")
        marker = {"rounds": 3, "reason": "3/3 verdicts, no approval"}
        with mock.patch.object(gh, "api", return_value=None), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(gh, "reviews_read", return_value=([], "")), \
                mock.patch.object(gh, "review_comments_read", return_value=([], "")), \
                mock.patch.object(ci, "read", return_value=None), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch("diaktoros.ci_tests.read", return_value={}), \
                mock.patch("diaktoros.ci_fix.fix_history", return_value=""), \
                mock.patch("diaktoros.ci_fix.still_red", return_value=""), \
                mock.patch.object(turn_prompts, "reproduction_section", return_value=""), \
                mock.patch("diaktoros.run_supervisor.pr_facts.pr_record", return_value="REC"), \
                mock.patch.object(config, "adjudicator_file_issues", return_value=files), \
                mock.patch.object(run_supervisor, "production_ledger", return_value=self.db):
            return str(turn_prompts.isolated_prompt(loop, row, [], marker, change))

    def section(self):
        row = {"repo": shadows.REPO, "pr": 7, "seat": "reviewer"}
        with mock.patch.object(run_supervisor, "production_ledger", return_value=self.db):
            return filing_match.already_filed_section({}, row)

    def test_the_issues_filed_from_the_pr_are_listed_and_none_says_nothing(self):
        self.assertEqual(self.section(), "")
        self.reviewer_filed("Lock leaks\non retry")
        self.assertEqual(self.section(), "")                   # no number yet: not listed
        with ledger.connect(self.db) as con:
            con.execute("UPDATE filed_issues SET issue_number=41, place='a/b.py:3'")
        text = self.section()
        self.assertIn("## Issues already filed from this PR", text)
        self.assertIn("\n- #41 Lock leaks on retry (`a/b.py:3`)", text)
        self.assertIn("name its number instead", text)

    def test_the_seats_that_file_get_it_and_no_other(self):
        self.reviewer_filed("Lock leaks")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE filed_issues SET issue_number=41")
        self.assertIn("\n- #41 Lock leaks", self.prompt("reviewer"))
        self.assertIn("\n- #41 Lock leaks", self.prompt("adjudicator", files=True))
        self.assertNotIn("#41 Lock leaks", self.prompt("adjudicator"))
        self.assertNotIn("#41 Lock leaks", self.prompt("fixer"))

if __name__ == "__main__":
    unittest.main()
