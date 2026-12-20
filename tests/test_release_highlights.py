#!/usr/bin/env python3
"""The highlights of a draft of release notes are the pull requests a maintainer labelled
``release-highlight`` (#3154, third cut): listed first, and nothing else chooses one."""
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
INTRO = ("Chosen by the `release-highlight` label. Each is listed again under its kind below, "
         "and counted there.")


class Highlights(unittest.TestCase):
    def setUp(self):
        self.h = History()

    def notes(self) -> tuple:
        data = release_notes.collect(LOOP, None, TAG, None, self.h.get)
        return data, release_notes_text.markdown(data)

    def test_labelled_pull_requests_are_listed_first_and_again_under_their_kind(self):
        self.h.pull(1, "gate: a fix", labels=["bug"])
        self.h.pull(2, "sweep: no webhook needed", labels=["enhancement", "Release-Highlight"])
        self.h.pull(3, "tidy")
        self.h.pull(4, "fix: batches", labels=["bug", "release-highlight"])
        data, text = self.notes()
        self.assertEqual({e["number"]: e["highlight"] for e in data["pulls"]},
                         {1: False, 2: True, 3: False, 4: True})
        head, block = text.split("\n\n## Highlights (2)\n")
        self.assertNotIn("## ", head, "the block is the first section, under the counts")
        block, rest = block.split("\n\n## ", 1)
        lines = block.split("\n")
        self.assertEqual(lines[:2], [INTRO, ""])
        self.assertEqual(re.findall(r"#\d+(?=\])", block), ["#2", "#4"], "in number order")
        for line in lines[2:]:                  # the same line as under its kind, word for word
            self.assertEqual(text.count(line), 2, line)
        # Counted under their kinds, once: the header's counts are of the lines below the block.
        self.assertIn("- 4 pull requests.\n- By kind: 1 feature, 2 fixes, 1 other change.", head)
        self.assertTrue(rest.startswith("Features (1)\n"), rest[:40])

    def test_nothing_but_the_label_makes_a_highlight(self):
        self.h.pull(1, "release-highlight: the title says so", labels=["enhancement"],
                    body="release-highlight")
        self.h.pull(2, "breaking!: a big one", labels=["highlight", "release-highlights"])
        self.h.pull(3, "the one that is labelled", labels=["release-highlight"])
        data, text = self.notes()
        self.assertEqual({e["number"]: e["highlight"] for e in data["pulls"]},
                         {1: False, 2: False, 3: True})
        block = text.split("\n## Highlights (1)\n")[1].split("\n\n## ")[0]
        self.assertEqual(re.findall(r"#\d+(?=\])", block), ["#3"])

    def test_a_highlight_reverted_within_the_range_is_not_one(self):
        self.h.pull(1, "gate: a feature", labels=["enhancement", "release-highlight"])
        self.h.pull(2, "something else", labels=["release-highlight"], body="Reverts #1")
        self.h.pull(3, "still standing", labels=["release-highlight"])
        text = self.notes()[1]
        self.assertIn("- 1 pull request, 2 more reverted within the range.", text)
        block = text.split("\n## Highlights (1)\n")[1].split("\n\n## ")[0]
        self.assertEqual(re.findall(r"#\d+(?=\])", block), ["#3"], "the reverted pair is not")
        self.assertEqual(text.count("- gate: a feature ("), 1, "listed as reverted, only there")

    def test_with_none_labelled_there_is_no_block(self):
        self.h.pull(1, "gate: a feature", labels=["enhancement"])
        self.h.pull(2, "one that is", labels=["release-highlight"])
        self.assertIn("## Highlights (1)", self.notes()[1])
        self.h = History()
        self.h.pull(1, "gate: a feature", labels=["enhancement"])
        self.assertNotIn("Highlights", self.notes()[1])


if __name__ == "__main__":
    unittest.main()
