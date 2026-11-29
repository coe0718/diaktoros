"""#511: both seats read the closing issue and its maintainers' comments; the broker checks the
reviewer's Requirements section. GitHub is mocked; nothing real is touched."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import gh, issue_facts  # noqa: E402
from diaktoros.run_supervisor import issue_inputs  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402

LOOP = {"repo": "acme/w", "id": "l", "base": "main", "read_token": "read",
        "triage": {"maintainers": ["Boss"]}}


def comment(login, body):
    return {"user": {"login": login}, "body": body, "created_at": "2026-01-01T00:00:00Z"}


class Fake:
    """PR 7 closes #5; #9 exists; #5 has a maintainer's and a stranger's comment."""

    def __init__(self, pr_body="Fixes #5"):
        self.pr_body = pr_body

    def api(self, loop, path, **kw):
        if path.endswith("/pulls/7"):
            return {"number": 7, "body": self.pr_body}
        for n in (5, 9):
            if path.endswith(f"/issues/{n}"):
                return {"number": n, "title": f"T{n}", "body": f"BODY{n} Done when: x"}
        return None

    def comments(self, loop, number):
        return [comment("boss", "MAINTAINER-REQ"), comment("stranger", "STRANGER-TEXT")], ""


class IssueFacts(unittest.TestCase):
    def setUp(self):
        self.fake = Fake()
        for target, repl in ((gh, "api"), (gh, "issue_comments_read")):
            fn = self.fake.api if repl == "api" else self.fake.comments
            patch = mock.patch.object(target, repl, side_effect=fn)
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("reviews_read", "review_comments_read"):   # #515: the PR's other comments
            patch = mock.patch.object(gh, name, return_value=([], ""))
            patch.start()
            self.addCleanup(patch.stop)

    def test_section_has_body_and_maintainer_comment_but_not_a_strangers(self):
        text = issue_facts.section(LOOP, 7)
        self.assertIn("BODY5", text)
        self.assertIn("MAINTAINER-REQ", text)
        self.assertNotIn("STRANGER-TEXT", text)

    def test_pr_closing_no_issue_is_unaffected(self):
        # #2311: no issue facts and no Requirements check, but the maintainers' PR comments.
        self.fake.pr_body = "just a change"
        text = issue_facts.section(LOOP, 7)
        self.assertIn("Maintainers' comments on the PR #7", text)
        self.assertIn("MAINTAINER-REQ", text)
        self.assertNotIn("STRANGER-TEXT", text)
        self.assertNotIn("closed by this PR", text)
        self.assertNotIn("BODY", text)
        self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", "looks good"), "")

    def test_pr_closing_no_issue_without_maintainer_comments_has_no_section(self):
        # #2311: a stranger's comment alone still adds nothing.
        self.fake.pr_body = "just a change"
        only_stranger = ([comment("stranger", "STRANGER-TEXT")], "")
        with mock.patch.object(gh, "issue_comments_read", return_value=only_stranger):
            self.assertEqual(issue_facts.section(LOOP, 7), "")
        with mock.patch.object(gh, "issue_comments_read", return_value=([], "")):
            self.assertEqual(issue_facts.section(LOOP, 7), "")

    def test_pr_closing_no_issue_keeps_the_newest_comments_only(self):
        # #2311: the same newest-COMMENTS_MAX bound as on a PR that closes an issue.
        self.fake.pr_body = "just a change"
        many = [comment("boss", f"NOTE-{i:03d}") for i in range(issue_facts.COMMENTS_MAX + 2)]
        with mock.patch.object(gh, "issue_comments_read", return_value=(many, "")):
            text = issue_facts.section(LOOP, 7)
        self.assertNotIn("NOTE-001", text)
        self.assertIn(f"NOTE-{issue_facts.COMMENTS_MAX + 1:03d}", text)

    def test_pr_closing_no_issue_names_the_unread_source(self):
        # #2311 (review F1): the PR-comments note names which source failed, both when another
        # source was read and when nothing was; the referenced-issues warning does not.
        self.fake.pr_body = "just a change"
        note = "The maintainers' review bodies on the PR could not be read for this turn."
        with mock.patch.object(gh, "reviews_read", return_value=(None, "boom")):
            partial = issue_facts.section(LOOP, 7)
            with mock.patch.object(gh, "issue_comments_read", return_value=([], "")):
                nothing = issue_facts.section(LOOP, 7)
        for label, text in (("partial", partial), ("nothing", nothing)):
            with self.subTest(label):
                self.assertIn("Maintainers' comments on the PR #7", text)
                self.assertIn(note, text)
                self.assertNotIn("STRANGER-TEXT", text)
        self.assertIn("MAINTAINER-REQ", partial)
        self.assertNotIn("MAINTAINER-REQ", nothing)

    def test_missing_requirements_section_is_refused(self):
        self.assertIn("Requirements", issue_facts.check(LOOP, 7, "REQUEST_CHANGES", "F1: a.py: x"))

    def test_approve_with_not_met_is_refused_but_request_changes_passes(self):
        body = "## Requirements\n- item one: met (tests/a.py::t)\n- item two: not met\n"
        self.assertIn("not met", issue_facts.check(LOOP, 7, "APPROVE", body))
        self.assertEqual(issue_facts.check(LOOP, 7, "REQUEST_CHANGES", body), "")

    def test_all_met_approves(self):
        body = "Requirements\n- one: met (a.py:3)\n- two: met (test_x)\n"
        self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_deferred_needs_an_existing_issue(self):
        ok = "## Requirements\n- one: deferred to #9\n"
        self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", ok), "")
        bad = "## Requirements\n- one: deferred to #404\n"
        self.assertIn("#404", issue_facts.check(LOOP, 7, "APPROVE", bad))

    def test_unreadable_pr_refuses_rather_than_skipping(self):
        with mock.patch.object(gh, "api", return_value=None):
            self.assertIn("could not read", issue_facts.check(LOOP, 7, "APPROVE", "x"))

    def test_a_heading_with_a_note_after_it_is_accepted(self):
        # #2199: shadow turns lost their last steps to these exact headings being refused.
        for heading in ("## Requirements (all met)", "## Requirements — met", "## Requirements - met",
                        "**Requirements:** all met", "**Requirements** (all met)",
                        "**Requirements:**", "Requirements: met"):
            with self.subTest(heading):
                body = f"{heading}\n- one: met (a.py:3)\n"
                self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_a_heading_with_two_notes_is_accepted(self):
        # #2276: a parenthetical plus a dash or colon note.
        for heading in ("## Requirements (all met) — evidence below",
                        "## Requirements (all met): see below", "**Requirements** (2) - met"):
            with self.subTest(heading):
                body = f"{heading}\n- one: met (a.py:3)\n"
                self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_an_unmarked_item_on_an_approve_is_refused(self):
        # #2309 (3a): one met line no longer carries a bare item line through.
        body = "## Requirements\n- one: met (a.py:3)\n- two: the export flag\n"
        reason = issue_facts.check(LOOP, 7, "APPROVE", body)
        self.assertIn("- two: the export flag", reason)
        self.assertIn("nothing was written", reason)
        for verdict in ("REQUEST_CHANGES", "COMMENT"):
            self.assertEqual(issue_facts.check(LOOP, 7, verdict, body), "")

    def test_an_indented_list_is_read_from_its_own_first_item(self):
        # Review on #2573 (F2): a list indented as a whole is still top level; nested evidence
        # under it still needs no status.
        body = "## Requirements\n  - one: met\n  - two: export flag\n"
        self.assertIn("- two: export flag", issue_facts.check(LOOP, 7, "APPROVE", body))
        body = "## Requirements\n  - one: met\n      - evidence: tests/a.py\n"
        self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_a_separate_later_list_is_read_from_its_own_first_item(self):
        # Second review on #2573 (F2): a later list after prose may be indented two spaces and
        # is still top level; nested evidence after a blank line still needs no status.
        body = "## Requirements\n- first: met\n\nMore requirements:\n  - second: export flag\n"
        self.assertIn("- second: export flag", issue_facts.check(LOOP, 7, "APPROVE", body))
        for body in ("## Requirements\n- first: met\n\n  - evidence: tests/a.py\n",
                     "## Requirements\n- first: met\n\n  Checked by hand:\n\n  - evidence: a\n",
                     "## Requirements\n- first: met\nlazy text\n  - evidence: tests/a.py\n"):
            with self.subTest(body):
                self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_nesting_is_read_from_each_items_own_content_column(self):
        # Third review on #2573 (F2): two spaces under `1. item` (content at column 3) nest nothing.
        body = "## Requirements\n1. first: met\n  - second: export flag\n"
        self.assertIn("- second: export flag", issue_facts.check(LOOP, 7, "APPROVE", body))
        body = "## Requirements\n- first: met\n-\n  second: missing\n"  # a bare marker (4th)
        self.assertIn("second: missing", issue_facts.check(LOOP, 7, "APPROVE", body))
        # F4: a dedenting item is a new level; a tab gap counts from its marker's column (5th).
        for body in ("## Requirements\n  - first: met\n- second: met\n  - evidence: tests/a.py\n",
                     "## Requirements\n1. first: met\n   - evidence: tests/a.py\n2. two: met\n",
                     "## Requirements\n-   first: met\n    - evidence: tests/a.py\n",
                     "## Requirements\n-\n  first: met\n  - evidence: tests/a.py\n",
                     "## Requirements\n-\tfirst: met\n    - evidence: tests/a.py\n"):
            with self.subTest(body):
                self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_a_section_with_no_status_names_its_unmarked_item(self):
        # Review on #2573 (F3): #2309 asks which line, also when no item has a status.
        for verdict in ("APPROVE", "REQUEST_CHANGES"):
            reason = issue_facts.check(LOOP, 7, verdict, "## Requirements\n- export flag\n")
            self.assertIn("- export flag", reason)
            self.assertIn("no item marked", reason)

    def test_the_last_status_on_a_line_counts(self):
        # #2309 (3b): `met? no — not met` is `not met`.
        body = "## Requirements\n- one: met (a.py:3)\n- two: met? no — not met\n"
        self.assertIn("`not met` requirement", issue_facts.check(LOOP, 7, "APPROVE", body))

    def test_a_fully_marked_section_with_prose_and_evidence_passes(self):
        # Guard: an intro line, nested evidence and a closing remark are not requirement items.
        body = ("## Requirements (all met)\nChecked against the issue:\n- one: met\n"
                "  - evidence: tests/a.py::t\n1. two: deferred to #9\n\nLooks good overall.\n")
        self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")

    def test_a_sentence_is_still_not_a_heading(self):
        for line in ("Requirements are met.", "Requirements-based tests pass", "The Requirements",
                     "- Requirements: met"):
            with self.subTest(line):
                body = f"{line}\n- one: met (a.py:3)\n"
                reason = issue_facts.check(LOOP, 7, "APPROVE", body)
                self.assertIn("## Requirements", reason)


def linked(*nodes):
    """A GraphQL answer listing ``closingIssuesReferences`` as ``(number, nameWithOwner)``."""
    return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": [
        {"number": n, "repository": {"nameWithOwner": repo}} for n, repo in nodes]}}}}}


class ClosingReferences(unittest.TestCase):
    """#2310: GitHub's closingIssuesReferences first, the body's closing references (``#N``,
    ``owner/repo#N``, the issue URL, this repository only) as the fallback."""

    def closing(self, body, graphql=None):
        calls = []

        def api(loop, path, method="GET", body=None, login=None):
            calls.append((path, method, body, login))
            if path == "/graphql":
                return graphql
            return {"number": 7, "body": pr_body} if path.endswith("/pulls/7") else None
        pr_body = body
        with mock.patch.object(gh, "api", side_effect=api):
            return issue_facts.closing_numbers(LOOP, 7), calls

    def test_each_body_form_is_found_and_another_repositorys_is_not(self):
        for body, want in (("Fixes #5", [5]), ("Closes acme/w#5", [5]),
                           ("Resolves ACME/W#5", [5]),
                           ("fixes https://github.com/acme/w/issues/5", [5]),
                           ("Fixes other/w#5", []), ("Fixes acme/ww#5", []),
                           ("Fixes https://github.com/other/w/issues/5", []),
                           ("Fixes https://github.com/acme/w/pull/5", []),
                           ("Fixes acme/w#55x", [])):
            with self.subTest(body):
                self.assertEqual(self.closing(body)[0], want)
                self.assertEqual(issue_facts.closing_references("acme/w", body), want)

    def test_a_ui_linked_issue_is_found_with_one_reader_query(self):
        numbers, calls = self.closing("no reference at all",
                                      linked((12, "acme/w"), (13, "other/w")))
        self.assertEqual(numbers, [12])                     # another repository's never counts
        queries = [c for c in calls if c[0] == "/graphql"]
        self.assertEqual(len(queries), 1)
        _, method, body, login = queries[0]
        self.assertEqual((method, login), ("POST", "read"))
        self.assertIn(f"closingIssuesReferences(first:{issue_facts.REFERENCED_MAX})",
                      body["query"])
        self.assertEqual(body["variables"], {"owner": "acme", "name": "w", "number": 7})

    def test_a_failed_graphql_read_falls_back_to_the_body(self):
        for answer in (None, {"errors": [{"message": "nope"}]}, {"data": None}):
            with self.subTest(answer):
                self.assertEqual(self.closing("Closes acme/w#5", answer)[0], [5])

    def test_linked_and_body_references_merge_in_order(self):
        self.assertEqual(self.closing("Fixes #5", linked((12, "acme/w"), (5, "acme/w")))[0],
                         [12, 5])

    def test_the_requirements_check_applies_to_a_ui_linked_issue(self):
        def api(loop, path, method="GET", body=None, login=None):
            if path == "/graphql":
                return linked((12, "acme/w"))
            return {"number": 7, "body": "just a change"} if path.endswith("/pulls/7") else None
        with mock.patch.object(gh, "api", side_effect=api):
            self.assertIn("#12", issue_facts.check(LOOP, 7, "APPROVE", "looks good"))


class Prompts(unittest.TestCase):
    def test_issue_fix_prompt_shows_maintainer_comments_not_strangers(self):
        fake = Fake()
        issue = {"number": 5, "state": "open", "user": {"login": "o"}, "title": "T5",
                 "body": "BODY5", "labels": [], "html_url": "https://github.com/acme/w/issues/5"}
        with mock.patch.object(issue_inputs, "issue_fix_issue", return_value=issue), \
                mock.patch.object(issue_inputs, "issue_fix_dependencies"), \
                mock.patch.object(gh, "issue_comments_read", side_effect=fake.comments):
            text = turn_prompts.issue_fix_prompt(LOOP, {"repo": "acme/w", "pr": 5, "head": "c" * 40})
        self.assertIn("MAINTAINER-REQ", text)
        self.assertNotIn("STRANGER-TEXT", text)
        self.assertLess(text.index("BODY5"), text.index("MAINTAINER-REQ"))

    def test_fixer_round_prompt_carries_the_closing_issue_facts(self):
        # #511: isolated_prompt (fixer, fix round) appends the same issue section.
        fake = Fake()
        row = {"seat": "fixer", "repo": "acme/w", "pr": 7, "head": "a" * 40}
        change = pr_facts.PRChange("RECORD", "DIFF")
        loop = {**LOOP, "cap": 3, "seats": {}}
        with mock.patch.object(gh, "api", side_effect=fake.api), \
                mock.patch.object(gh, "issue_comments_read", side_effect=fake.comments), \
                mock.patch("diaktoros.gate.verdicts", return_value=[{}]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value=None), \
                mock.patch("diaktoros.gh.pr_url", return_value="https://github.com/acme/w/pull/7"), \
                mock.patch("diaktoros.ci.read", return_value=None), \
                mock.patch("diaktoros.ci.section", return_value=""):
            text = turn_prompts.isolated_prompt(loop, row, [], change=change)
        self.assertIn("BODY5", text)
        self.assertIn("MAINTAINER-REQ", text)
        self.assertNotIn("STRANGER-TEXT", text)

    def no_issue_prompt(self, seat):
        """#2311: the seat's prompt on PR 7 whose body closes no issue."""
        fake = Fake("a docs cleanup, no issue")
        row = {"seat": seat, "repo": "acme/w", "pr": 7, "head": "a" * 40}
        loop = {**LOOP, "cap": 3, "seats": {}}
        with mock.patch.object(gh, "api", side_effect=fake.api), \
                mock.patch.object(gh, "issue_comments_read", side_effect=fake.comments), \
                mock.patch.object(gh, "reviews_read", return_value=([], "")), \
                mock.patch.object(gh, "review_comments_read", return_value=([], "")), \
                mock.patch("diaktoros.gate.verdicts", return_value=[{}]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value=None), \
                mock.patch("diaktoros.gh.pr_url", return_value="https://github.com/acme/w/pull/7"), \
                mock.patch("diaktoros.ci.read", return_value=None), \
                mock.patch("diaktoros.ci.section", return_value=""):
            return turn_prompts.isolated_prompt(loop, row, [], change=pr_facts.PRChange("RECORD", "DIFF"))

    def test_pr_closing_no_issue_shows_maintainer_comment_to_both_seats(self):
        for seat in ("reviewer", "fixer"):
            with self.subTest(seat):
                text = self.no_issue_prompt(seat)
                self.assertIn("Maintainers' comments on the PR #7", text)
                self.assertIn("MAINTAINER-REQ", text)
                self.assertNotIn("STRANGER-TEXT", text)

    def test_656_fixture_deferral_in_pr_comment_is_visible_and_accepted_by_the_broker(self):
        # #666/#656: split into #658 lives only in a maintainer's PR comment. The seat sees it,
        # and the broker's check accepts `deferred to #658` (issue exists) but not a made-up one.
        base = Fake().api

        def api(loop, path, **kw):
            if path.endswith("/issues/658"):
                return {"number": 658, "title": "split", "body": "x", "state": "open"}
            return base(loop, path, **kw)

        def comments(loop, number):
            if number == 7:
                return [comment("boss", "PR-DEFERRAL digest coverage split into #658")], ""
            return [], ""
        with mock.patch.object(gh, "api", side_effect=api), \
                mock.patch.object(gh, "issue_comments_read", side_effect=comments):
            self.assertIn("split into #658", issue_facts.section(LOOP, 7))
            body = "## Requirements\n- digest coverage: deferred to #658\n"
            self.assertEqual(issue_facts.check(LOOP, 7, "APPROVE", body), "")
            bad = "## Requirements\n- digest coverage: deferred to #999\n"
            self.assertIn("#999", issue_facts.check(LOOP, 7, "APPROVE", bad))

    def test_reviewer_prompt_carries_maintainer_pr_comment_not_a_strangers(self):
        # #666: a deferral posted on the PR (#656) reaches the reviewer; a stranger's does not.
        fake = Fake()

        def comments(loop, number):
            if number == 7:
                return [comment("boss", "PR-DEFERRAL split into #658"),
                        comment("stranger", "PR-STRANGER-TEXT")], ""
            return [], ""
        row = {"seat": "reviewer", "repo": "acme/w", "pr": 7, "head": "a" * 40}
        loop = {**LOOP, "cap": 3, "seats": {}}
        with mock.patch.object(gh, "api", side_effect=fake.api), \
                mock.patch.object(gh, "issue_comments_read", side_effect=comments), \
                mock.patch("diaktoros.gate.verdicts", return_value=[{}]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value=None), \
                mock.patch("diaktoros.gh.pr_url", return_value="https://github.com/acme/w/pull/7"), \
                mock.patch("diaktoros.ci.read", return_value=None), \
                mock.patch("diaktoros.ci.section", return_value=""):
            text = turn_prompts.isolated_prompt(loop, row, [], change=pr_facts.PRChange("RECORD", "DIFF"))
        self.assertIn("PR-DEFERRAL", text)
        self.assertIn("Maintainers' comments on the PR #7", text)
        self.assertNotIn("PR-STRANGER-TEXT", text)


if __name__ == "__main__":
    unittest.main()
