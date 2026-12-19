#!/usr/bin/env python3
"""A mark in a pull request's description is a line that begins with it (#3154).

The first run of ``hermes dk release`` on a real host listed #3179, the pull request that
added the command, under Breaking changes and as "reverts other/repo#1": its description
explains those marks, and the words were found anywhere in it.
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

    def test_a_description_that_talks_about_marks_is_not_marked(self):
        # Found on the first real run: #3179, which added this command, was listed under
        # Breaking changes and as "reverts other/repo#1", for explaining both in its body.
        self.h.pull(1, "gate: a change")
        self.h.pull(2, "release: explains its marks", labels=["backport"], body=(
            "- **Kinds:** breaking (`breaking` label, `BREAKING CHANGE`, `!:`).\n"
            "- **F2:** `Reverts other/repo#1` is not a revert of this repository's #1.\n"
            "- with #1, #2 `Reverts #1`, all left the changes. Backport of #1 too.\n"
            "> Reverts #1\n"
            "  BREAKING CHANGE: indented, so quoted code\n"
            "Not BREAKING CHANGE: mid-line\n"))
        self.h.pull(3, "gate: marked for real", labels=["backport"], body=(
            "What this does.\r\n\r\nBREAKING-CHANGE: the flag is gone\r\n"
            "Reverts #1\r\nBackport of other/repo#7\r\n"))
        got = {e["number"]: (e["kind"], e["reverts_ref"], e["cancels"], e["backport_of"])
               for e in release_notes.collect(LOOP, None, TAG, None, self.h.get)["pulls"]}
        self.assertEqual(got, {1: ("other", None, False, None), 2: ("other", None, False, None),
                               3: ("breaking", "#1", True, "other/repo#7")})
        text = release_notes_text.markdown(release_notes.collect(LOOP, None, TAG, None, self.h.get))
        # #2 is the one change: #3 really reverts #1, and that pair is not counted.
        self.assertIn("- 1 pull request, 2 more reverted within the range.", text)
        self.assertIn("## Other changes (1)\n- release: explains its marks", text)
        self.assertNotIn("## Breaking changes", text)
        self.assertNotIn("reverts other/repo#1", text)

    def test_an_example_in_a_code_block_or_a_comment_is_not_a_mark(self):
        # Review of #3186, F1: column-zero lines inside a fence were three real marks, and the
        # draft said "0 pull requests, 2 more reverted" for a feature and a docs PR.
        self.h.pull(1, "gate: a feature", labels=["enhancement"])
        self.h.pull(2, "guide: how the marks are written", labels=["backport"], body=(
            "An example:\n\n```\nBREAKING CHANGE: example only\nReverts #1\nBackport of #9\n```\n"
            "~~~~text\nReverts #1\n```\nBREAKING CHANGE: still inside: ``` does not close ~~~~\n"
            "~~~\nReverts #1\n~~~~~\n"
            "   ```python\nReverts #1\n   ```\n"
            "~~~\n```\nReverts #1\n~~~\n"                        # ``` does not close ~~~
            "<!-- a template's hint:\nReverts #1\nBREAKING CHANGE: say what breaks\n-->\n"
            "Backport of #7\n"                                    # a real one, outside them all
            "<!-- never closed\nReverts #1\n"))
        self.h.pull(3, "gate: fenced to the end", body=(
            "```\n```python is no closing fence\nReverts #1\n```\n```\nnever closed\nReverts #1\n"))
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        got = {e["number"]: (e["kind"], e["reverts_ref"], e["backport_of"], e["reverted_by"])
               for e in data["pulls"]}
        self.assertEqual(got, {1: ("feature", None, None, None), 2: ("other", None, "#7", None),
                               3: ("other", None, None, None)})
        text = release_notes_text.markdown(data)
        self.assertIn("- 3 pull requests.\n", text)
        self.assertNotIn("Reverted within the range", text)
        self.assertNotIn("## Breaking changes", text)
        self.assertIn("· backport of #7\n", text)
        # A real mark after a block that closed is still a mark.
        self.h.pull(4, "undo the feature", body="```\nan example\n```\nReverts #1\n"
                                                "BREAKING CHANGE: the feature is gone\n")
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        last = {e["number"]: (e["kind"], e["reverts"], e["cancels"]) for e in data["pulls"]}[4]
        self.assertEqual(last, ("breaking", 1, True))
        self.assertIn("- 2 pull requests, 2 more reverted within the range.",
                      release_notes_text.markdown(data))

    def revert_of_1(self, body: str) -> tuple:
        """#1, and #2 with ``body``: whether #2 reverts #1, and the draft's count line."""
        self.h = History()
        self.h.pull(1, "gate: a feature")
        self.h.pull(2, "guide: about reverts", body=body)
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        reverts = {e["number"]: e["reverts"] for e in data["pulls"]}[2]
        return reverts, release_notes_text.markdown(data).splitlines()[4]

    def test_comments_and_fences_are_read_in_the_order_they_are_written(self):
        whole, undone = (None, "- 2 pull requests."), (1, "- 0 pull requests, 2 more reverted "
                                                          "within the range.")
        cases = {
            # Review of #3186, F2: what follows a comment did not begin the line.
            "<!-- explanation -->Reverts #1": whole,
            "<!-- a\nlong one -->Reverts #1": whole,
            "<!-- a --> <!-- b -->Reverts #1": whole,
            "Reverts #1 <!-- a note after a real mark -->": undone,
            # F3: a fence-looking line inside a comment opens nothing.
            "<!-- example:\n```\n-->\nReverts #1\n": undone,
            "<!--\n~~~\nReverts #1\n-->\nsome text\n": whole,
            "<!-- example -->\nReverts #1": undone,              # the review's control
            # And the other way: a comment opener inside a fence is code.
            "```\n<!--\n```\nReverts #1\n": undone,
            "```\n<!--\nReverts #1\n```\n-->\n": whole,
            # In a line's code span it is text, and swallows nothing after it.
            "Write `<!--` to open one.\nReverts #1\n": undone,
            "An odd ` then <!-- hidden\nReverts #1\n": undone,
            "Two `spans` then <!-- hidden\nReverts #1\n-->": whole,
            "x <!-- ` --> `y` <!-- hidden\nReverts #1\n-->": whole,   # a comment's ` opens no span
            "<!-->\nReverts #1\n": undone,                       # the shortest comments, closed
            "<!--->\nReverts #1\n": undone,
        }
        for body, expected in cases.items():
            with self.subTest(body=body):
                self.assertEqual(self.revert_of_1(body), expected)


if __name__ == "__main__":
    unittest.main()
