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


if __name__ == "__main__":
    unittest.main()
