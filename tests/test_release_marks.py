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


if __name__ == "__main__":
    unittest.main()
