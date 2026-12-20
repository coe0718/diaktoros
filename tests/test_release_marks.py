#!/usr/bin/env python3
"""What in a pull request's description is a mark, for a draft of release notes (#3154).

The first run of ``hermes dk release`` on a real host listed #3179, the pull request that
added the command, under Breaking changes and as "reverts other/repo#1": its description
explains those marks. A description is Markdown, and three review rounds of #3186 each found
another construct (a fence, a comment, a code span) that fooled a reader of it. So only one
thing is read from a description: its first line, when that line is the whole reference.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import release_notes, release_notes_text  # noqa: E402

LOOP = {"repo": REPO, "id": "w"}


class Marks(unittest.TestCase):
    def setUp(self):
        self.h = History()

    def revert_of_1(self, body: str, title: str = "guide: about reverts") -> tuple:
        """#1, and #2 with ``body``: what #2 reverts, and the draft's count line."""
        self.h = History()
        self.h.pull(1, "gate: a feature")
        self.h.pull(2, title, body=body)
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        reverts = {e["number"]: e["reverts"] for e in data["pulls"]}[2]
        return reverts, release_notes_text.markdown(data).splitlines()[4]

    WHOLE = (None, "- 2 pull requests.")
    UNDONE = (1, "- 0 pull requests, 2 more reverted within the range.")

    def test_what_a_description_is_read_for(self):
        # One test, so that each case is seen beside the others: on the base every one of the
        # "prose" descriptions below was read as a revert of #1.
        reverts = (
            "Reverts #1", "Reverts acme/widgets#1\r\n\r\nWhy it had to go.\r\n",
            "\n\nReverts #1.\n", "Reverts ACME/Widgets#1  \nmore",
            # Under a template's comments, whole lines of them (review of #3186, F3).
            "<!-- example -->\nReverts #1", "<!-- what -->  <!-- why -->\n\nReverts #1\n",
            "<!-- example:\n```\n-->\nReverts #1\n", "  <!--\nmany\nlines\n-->  \n\nReverts #1",
            "   <!-- three spaces is still a comment -->\nReverts #1", "   <!--\na\n-->\nReverts #1",
            "<!-- a -->\rReverts #1\rmore", "<!-- a -->\t \n \t\nReverts #1")
        prose = (
            "- **F2:** `Reverts other/repo#1` is not a revert of this repository's #1.",
            "with #1, #2 `Reverts #1`, all left the changes.",
            "What this does.\n\nReverts #1\n",                     # not the first line of text
            "- Reverts #1", "> Reverts #1", " Reverts #1", "    Reverts #1", "`Reverts #1`",
            "Reverts #1 and then some", "Reverts #1, #2", "Reverts other/repo#1",
            "```\nReverts #1\n```\n", "~~~\nReverts #1\n",
            "<!-- explanation -->Reverts #1", "<!--\nReverts #1\n-->",
            "<!-- a\nlong one -->Reverts #1", "<!-- never closed\nReverts #1\n",
            "<!-- a --> text <!-- b -->\nReverts #1", "<!-- a -->\n```\nReverts #1\n```",
            "<!-- a\nlong one --> text\nReverts #1", "<!-- a --> text\n-->\nReverts #1",
            # Indented as code, a comment is quoted text and ends the search (F8).
            "    <!-- sample -->\nReverts #1", "\t<!-- sample -->\nReverts #1",
            "    <!-- a\nb -->\nReverts #1", "\t<!--\nb\n-->\nReverts #1",
            " \t<!-- sample -->\nReverts #1",
            # Only a line feed or a carriage return ends a line, and only spaces and tabs are blank.
            "<!-- a -->\fReverts #1", "<!-- a -->\u2028Reverts #1", "words\x0bReverts #1",
            "\f\nReverts #1", "<!-- a\n-->\f\nReverts #1", "<!-- a -->\f\nReverts #1",
            "Re<!-- explanation -->verts #1", "Reverts <!-- explanation -->#1",
            "Write ``<!--`` as text.\nReverts #1", "`example\nReverts #1\n`", "")
        for body in reverts:
            with self.subTest(reverts=body):
                self.assertEqual(self.revert_of_1(body), self.UNDONE)
        for body in prose:
            with self.subTest(prose=body):
                self.assertEqual(self.revert_of_1(body), self.WHOLE)
        # A revert whose description gives no such line is still paired by its title.
        self.assertEqual(self.revert_of_1("What this does.\n\nReverts #1\n",
                                          title='Revert "gate: a feature"'), self.UNDONE)

    def test_a_reverts_line_below_the_first_is_a_hint_in_the_gaps_never_a_pairing(self):
        # #3190: a hand-written revert with prose above `Reverts #N` and a title of its own was
        # listed as a second change with nothing to say it may undo the first.
        self.h.pull(1, "gate: a feature")
        self.h.pull(2, "docs: x", body="Write ``<!--`` as text.\nReverts #1")
        self.h.pull(3, "gate: undone", body="Why.\r\n\r\nReverts ACME/Widgets#4\r\n")
        self.h.pull(4, "gate: a second feature")
        self.h.pull(5, "gate: no hint", body="Why.\nReverts other/repo#1\nReverts #99\n"
                    "Reverts #5\n`Reverts #1`\n- Reverts #1\nReverts #1, #4\n    Reverts #4")
        self.h.pull(6, 'Revert "gate: a second feature"', body="Why.\nReverts #1")  # paired: #4
        self.h.pull(7, "gate: read", body="Reverts #6\n\nReverts #1")      # first line read
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        self.assertEqual({e["number"]: e["reverts"] for e in data["pulls"]},
                         {1: None, 2: None, 3: None, 4: None, 5: None, 6: 4, 7: 6})
        self.assertNotIn("reverts_hint", data["pulls"][0])
        hints = [gap for gap in data["gaps"] if "may revert" in gap]
        self.assertEqual(hints, [                     # in the range's order, newest first
            "#3 may revert #4 (a `Reverts #4` line below its first line was not read): check "
            "before publishing",
            "#2 may revert #1 (a `Reverts #1` line below its first line was not read): check "
            "before publishing"])
        text = release_notes_text.markdown(data)
        self.assertIn(f"- {hints[1]}\n", text)
        # Both stay listed as changes: the hint pairs and removes nothing.
        self.assertIn("docs: x", text)
        self.assertIn("gate: a feature", text)

    def test_a_breaking_change_is_a_label_or_the_title_never_the_description(self):
        self.h.pull(1, "release: explains its marks", body=(
            "BREAKING CHANGE: a footer, as a commit would write it\n\n"
            "- **Kinds:** breaking (`breaking` label, `BREAKING CHANGE`, `!:`).\n"))
        self.h.pull(2, "config!: rename a key")
        self.h.pull(3, "gate: labelled", labels=["Breaking"])
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        self.assertEqual({e["number"]: e["kind"] for e in data["pulls"]},
                         {1: "other", 2: "breaking", 3: "breaking"})
        text = release_notes_text.markdown(data)
        self.assertIn("## Breaking changes (2)\n", text)
        self.assertRegex(text, r"## Other changes \(1\)\n- release: explains its marks ")

    def test_a_backports_original_is_its_first_line_or_not_said(self):
        self.h.pull(1, "gate: one", labels=["backport"], body="Backport of other/repo#7\n\nWhy.")
        self.h.pull(2, "gate: two", labels=["backport"], body="It is a Backport of #7\n\nBackport of #7\n")
        self.h.pull(3, "gate: three", body="Backport of #7")       # not marked a backport
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        self.assertEqual({e["number"]: (e["backport"], e["backport_of"]) for e in data["pulls"]},
                         {1: (True, "other/repo#7"), 2: (True, None), 3: (False, None)})
        text = release_notes_text.markdown(data)
        self.assertIn("· backport of other/repo#7\n", text)
        self.assertRegex(text, r"- gate: two .* · backport\n")


class TitleKindsAndAreas(unittest.TestCase):
    """The second cut of #3154, from the first real run: 105 of 237 pull requests had no kind
    label, docs PRs sat under Other, and one area had two headings."""

    def setUp(self):
        self.h = History()

    def notes(self) -> tuple[dict, str]:
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        return data, release_notes_text.markdown(data)

    def test_with_no_kind_label_the_titles_prefix_decides_and_the_line_says_so(self):
        titles = {1: "docs: a page", 2: "Doc: another", 3: "fix: a bug", 4: "feat: a thing",
                  5: "tests: a guard", 6: "CI: a job", 7: "ruff: a rule", 8: "refactor: tidy",
                  9: "Split gate.main into named steps", 10: "gate: no known prefix",
                  11: "Splitting hairs", 12: "chore!: a breaking chore"}
        for number, title in titles.items():
            self.h.pull(number, title)
        self.h.pull(13, "docs: labelled a feature", labels=["enhancement"])      # a label wins
        self.h.pull(14, "tests: labelled a fix", labels=["bug"])
        data, text = self.notes()
        got = {e["number"]: (e["kind"], e["kind_by_title"]) for e in data["pulls"]}
        self.assertEqual(got, {
            1: ("docs", True), 2: ("docs", True), 3: ("fix", True), 4: ("feature", True),
            5: ("internal", True), 6: ("internal", True), 7: ("internal", True),
            8: ("internal", True), 9: ("internal", True), 10: ("other", False),
            11: ("other", False), 12: ("breaking", False),
            13: ("feature", False), 14: ("fix", False)})
        self.assertIn("- By kind: 1 breaking change, 2 features, 2 fixes, 2 documentation, "
                      "5 internal changes, 2 other changes.", text)
        self.assertIn("- 9 of these had no label for their kind (feature, fix, documentation) "
                      "and were sorted by the title's prefix; each says so.", text)
        self.assertEqual(text.count(" · kind from its title\n"), 9)
        for heading in ("Breaking changes (1)", "Features (2)", "Fixes (2)", "Documentation (2)",
                        "Internal changes (5)", "Other changes (2)"):     # the summary's counts
            self.assertEqual(text.count(f"\n## {heading}\n"), 1, heading)
        self.assertRegex(text, r"- docs: a page .* · kind from its title\n")
        self.assertNotRegex(text, r"- docs: labelled a feature .* kind from its title")

    def test_internal_changes_are_listed_in_full_inside_a_block_to_open(self):
        self.h.pull(1, "tests: a guard")
        self.h.pull(2, "tests: another")
        self.h.pull(3, "gate: a change", labels=["enhancement"])
        text = self.notes()[1]
        block = text.split("## Internal changes (2)\n")[1].split("\n## ")[0]
        # One blank line after the summary, which Markdown inside the block needs, and no more.
        self.assertTrue(block.startswith("<details><summary>Tests, CI, lint and refactors: open "
                                         "to list them</summary>\n\n### tests\n- "), block[:120])
        self.assertTrue(block.rstrip().endswith("</details>"))
        self.assertEqual(block.count("\n- "), 2)
        self.assertEqual(text.count("<details>"), 1)              # and only that section
        self.h.pull(4, "gate: unmarked")
        self.h.pulls[2]["labels"] = [{"name": "bug"}]             # one left sorted by its title
        self.assertIn("- 1 of these had no label for its kind (feature, fix, documentation) "
                      "and was sorted by the title's prefix; each says so.", self.notes()[1])

    def test_one_area_has_one_heading(self):
        for number, title in ((1, "hermes dk start: a step"), (2, "start: another"),
                              (3, "Desktop: a view"), (4, "Desktop retry: a rule"),
                              (5, "Desktop retry: its pair"), (6, "broker cli: one"),
                              (7, "broker cli: two"), (8, "issue fix: alone"),
                              # An area really named "other" is not the heading over the
                              # pull requests that share none (review of #3187, F2).
                              (9, "other: a"), (10, "other thing: b"), (11, "standalone")):
            self.h.pull(number, title, labels=["enhancement"])
        data, text = self.notes()
        self.assertEqual({e["number"]: e["area"] for e in data["pulls"] if e["number"] < 3},
                         {1: "start", 2: "start"})
        features = text.split("## Features (11)\n")[1].split("\n## ")[0]
        self.assertEqual(re.findall(r"^### .*|#\d+(?=\])", features, re.M),
                         ["### broker cli", "#6", "#7", "### desktop", "#3", "#4", "#5",
                          "### other", "#9", "#10", "### start", "#1", "#2",
                          "### (no shared area)", "#8", "#11"])

    def test_the_larger_part_with_no_shared_area_is_the_list_and_has_no_heading(self):
        for number, title in ((1, "wizard: a"), (2, "wizard: b"), (3, "gate: alone"),
                              (4, "no prefix"), (5, "try: alone")):
            self.h.pull(number, title, labels=["bug"])
        fixes = self.notes()[1].split("## Fixes (5)\n")[1].split("\n## ")[0]
        self.assertTrue(fixes.startswith("- gate: alone"), fixes[:60])
        self.assertEqual(re.findall(r"^### .*|#\d+(?=\])|^$", fixes, re.M)[:7],
                         ["#3", "#4", "#5", "", "### wizard", "#1", "#2"])
        self.assertNotIn("no shared area", fixes)

    def test_the_summary_counts_the_lines_below_and_names_who_to_thank(self):
        self.h.pull(1, "gate: a change", author="acme")           # the repository's owner
        self.h.pull(2, "docs: a fix", author="zoe")
        self.h.pull(3, "docs: another", author="Amy")
        data, text = self.notes()
        self.assertIn("- Outside contributors: @Amy, @zoe.\n", text)
        self.assertNotIn("Loop turns", text)                      # none recorded: no line
        self.assertIn("- Maintainers' accounts: 1 (@acme 1). Told by: the author is a "
                      "maintainer's account: the maintainer, or an agent working as them.", text)
        self.assertIn("Made: 1 under maintainers' accounts, 2 by outside contributors.",
                      release_notes_text.announce(data))
        self.h = History()
        text = self.notes()[1]
        self.assertNotIn("By kind", text)                         # nothing merged: no summary
        self.assertNotIn("Outside contributors", text)


if __name__ == "__main__":
    unittest.main()
