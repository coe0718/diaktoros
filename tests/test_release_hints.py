#!/usr/bin/env python3
"""A ``Reverts #N`` line below a description's first line, in a draft of release notes (#3190).

It is never read as a revert (#3186 reads the first line only). When nothing else paired the
pull request, it is a hint in the gaps, for the editor to check: never a pairing, never a
removal. A line that Markdown quotes (a fence, a comment, a code span) is an example and gives
no hint (#3274), and a number too long to be a pull request's is prose (#3270 review F1).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import release_notes, release_notes_text  # noqa: E402
from diaktoros.release_notes_entry import named  # noqa: E402

LOOP = {"repo": REPO, "id": "w"}


def hint(a: int, b: int) -> str:
    return (f"#{a} may revert #{b} (a `Reverts #{b}` line below its first line was not read): "
            "check before publishing")


class Hints(unittest.TestCase):
    def draft(self, *pulls) -> tuple:
        h = History()
        for number, title, body in pulls:
            h.pull(number, title, body=body)
        data = release_notes.collect(LOOP, None, TAG, None, h.get)
        return data, [gap for gap in data["gaps"] if "may revert" in gap]

    def test_a_later_reverts_line_is_a_hint_in_the_gaps_never_a_pairing(self):
        # #3190: a hand-written revert with prose above `Reverts #N` and a title of its own was
        # listed as a second change with nothing to say it may undo the first.
        data, hints = self.draft(
            (1, "gate: a feature", ""),
            (2, "docs: x", "Write ``<!--`` as text.\nReverts #1"),
            (3, "gate: undone", "Why.\r\n\r\nReverts ACME/Widgets#4\r\n"),
            (4, "gate: a second feature", ""),
            (5, "gate: no hint", "Why.\nReverts other/repo#1\nReverts #99\nReverts #5\n"
                                 "`Reverts #1`\n- Reverts #1\nReverts #1, #4\n    Reverts #4"),
            (6, 'Revert "gate: a second feature"', "Why.\nReverts #1"),    # paired with #4
            (7, "gate: read", "Reverts #6\n\nReverts #1"))                # first line read
        self.assertEqual({e["number"]: e["reverts"] for e in data["pulls"]},
                         {1: None, 2: None, 3: None, 4: None, 5: None, 6: 4, 7: 6})
        self.assertNotIn("reverts_hint", data["pulls"][0])
        self.assertEqual(hints, [hint(3, 4), hint(2, 1)])     # in the range's order, newest first
        text = release_notes_text.markdown(data)
        self.assertIn(f"- {hint(2, 1)}\n", text)
        self.assertIn("docs: x", text)                       # both stay listed: nothing removed
        self.assertIn("gate: a feature", text)

    def test_a_line_markdown_quotes_is_an_example_and_gives_no_hint(self):
        quoted = ("Example:\n```\nReverts #1\n```", "Example:\n~~~~ text\nReverts #1\n~~~\n",
                  "Example:\n<!--\nReverts #1\n-->", "Example `code\nReverts #1\n`",
                  "Example ``code ` still\nReverts #1\n``", "<!-- open `\nReverts #1\n-->",
                  "Unclosed `\n\nReverts #1", "Never closed <!--\n\nReverts #1",
                  "```\nnot closed by ~~~\n~~~\nReverts #1", "````\n```\nReverts #1\n",
                  "``` info with ` is no fence, so an open span\nReverts #1\n",
                  # #3270 review F3: an escaped backtick opens nothing, so the next one does.
                  "Literal \\` then `example\nReverts #1\n`", "\\\\`a\nReverts #1\n`",
                  "`a\\` then `b\nReverts #1\n`",
                  # Nothing carries from line to line, so after what may have opened a fence,
                  # a span, a comment or raw HTML, no later line hints: lost, never added.
                  "```\nexample\n```\nReverts #1", "~~~\nx\n~~~~\nReverts #1",
                  "<!--\n`\n-->\nWhy.\nReverts #1", "<pre>\nReverts #1\n</pre>",
                  "<code>\nReverts #1", "Why <b>\nReverts #1", "> Why\nReverts #1",
                  "> Why\nmore\nReverts #1",
                  # #3278: a quote inside a list item takes the next line in too.
                  "- > quoted\nReverts #1", "1. > quoted\nReverts #1", "* - > a\nReverts #1",
                  "- a\n  > b\nReverts #1", "- a\n      > b\nReverts #1", "10) > a\nReverts #1")
        for body in quoted:
            with self.subTest(quoted=body):
                self.assertEqual(self.draft((1, "gate: a", ""), (2, "docs: b", body))[1], [])
        bare = ("<!-- a -->\nWhy.\nReverts #1", "> quoted\n\nReverts #1",
                "`a` and ``b``\nReverts #1",
                "A ``<!--`` in a span.\nReverts #1", "--> stray\nReverts #1",
                "Literal \\` only\nReverts #1", "\\<!-- not a comment\nReverts #1",
                "`a\\`\nReverts #1", "`a\\` and \\`\nReverts #1",
                "Why <!-- a \\-->\nReverts #1", "- > quoted\n\nReverts #1", "- item\nReverts #1")
        for body in bare:
            with self.subTest(bare=body):
                self.assertEqual(self.draft((1, "gate: a", ""), (2, "docs: b", body))[1],
                                 [hint(2, 1)])

    def test_a_number_too_long_for_a_pull_request_is_prose_and_the_draft_still_comes(self):
        # #3270 review F1: int() refuses over 4,300 digits, and the whole draft was lost.
        long = "9" * 5000
        data, hints = self.draft((1, "gate: a", ""), (2, "docs: b", f"prose\nReverts #{long}"),
                                 (3, "docs: c", f"Reverts #{long}"),
                                 (4, "gate: d", f"Backport of #{long}"))
        self.assertEqual(hints, [])
        self.assertEqual([e["reverts_ref"] for e in data["pulls"]], [None] * 4)
        self.assertIn("- 4 pull requests.", release_notes_text.markdown(data))
        self.assertIsNone(named(f"Merge pull request #{long} from x/y"))
        self.assertIsNone(named(f"subject (#{long})"))
        self.assertEqual(named("subject (#123456789)"), 123456789)

    def test_leading_zeroes_are_not_length_and_the_reference_is_read_as_before(self):
        # #3270 review F2: a bound on the spelling dropped `Reverts #0000000001`, which is #1.
        zeros = "0" * 5000
        data, hints = self.draft((1, "gate: a", ""), (2, "docs: b", "Reverts #0000000001"),
                                 (3, "gate: c", ""), (4, "docs: d", f"prose\nReverts #{zeros}3"),
                                 (5, "gate: a backport", f"Backport of #{zeros}1"))
        self.assertEqual({e["number"]: (e["reverts"], e["backport_of"]) for e in data["pulls"]},
                         {1: (None, None), 2: (1, None), 3: (None, None), 4: (None, None),
                          5: (None, "#1")})
        self.assertEqual(hints, [hint(4, 3)])
        self.assertEqual(named("Merge pull request #0000000001 from x/y"), 1)
        self.assertEqual(named(f"subject (#{zeros}1)"), 1)
        self.assertIsNone(named("subject (#1000000000)"))
        # Review F2 (round 3): ``\\d`` and ``int()`` read any script's digits, zeroes too.
        arabic = "\u0660" * 9 + "\u0661"                        # ten Arabic-Indic digits: #1
        data, _ = self.draft((1, "gate: a", ""), (2, "docs: b", f"Reverts #{arabic}"))
        self.assertEqual({e["number"]: e["reverts"] for e in data["pulls"]}, {1: None, 2: 1})
        self.assertEqual(named(f"subject (#{arabic})"), 1)

if __name__ == "__main__":
    unittest.main()
