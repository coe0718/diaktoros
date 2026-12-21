#!/usr/bin/env python3
"""An ``internal`` label says a change is not for the readers of the release notes, and beats
the kind labels that came with its issue (#3154, third cut): the first real drafts listed a
lint setting and a CI rebalance under Features, because each carried ``enhancement``."""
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


class Internal(unittest.TestCase):
    def test_internal_beats_every_kind_label_but_breaking(self):
        h = History()
        h.pull(1, "ruff: bugbear on", labels=["enhancement", "internal"])
        h.pull(2, "a flaky test", labels=["Internal", "bug"])
        h.pull(3, "how the suite is laid out", labels=["documentation", "internal"])
        h.pull(4, "the old flag is gone", labels=["internal", "breaking"])
        h.pull(5, "a real feature", labels=["enhancement"])
        h.pull(6, "only internal", labels=["internal"])
        h.pull(7, "a feature that fixes", labels=["bug", "enhancement"])    # the order below it
        h.pull(8, "a fix with its docs", labels=["documentation", "bug"])   # is as it was
        data = release_notes.collect(LOOP, None, TAG, None, h.get)
        self.assertEqual({e["number"]: (e["kind"], e["kind_by_title"]) for e in data["pulls"]},
                         {1: ("internal", False), 2: ("internal", False), 3: ("internal", False),
                          4: ("breaking", False), 5: ("feature", False), 6: ("internal", False),
                          7: ("feature", False), 8: ("fix", False)})
        text = release_notes_text.markdown(data)
        self.assertIn("- By kind: 1 breaking change, 2 features, 1 fix, 4 internal changes.", text)
        block = text.split("## Internal changes (4)\n")[1].split("</details>")[0]
        # Not only tests, CI, lint and refactors are folded here, so the summary names none (#3275).
        self.assertTrue(block.startswith("<details><summary>Open to list them</summary>\n"))
        self.assertEqual(re.findall(r"#\d+(?=\])", block), ["#1", "#2", "#3", "#6"])
        self.assertNotIn("kind from its title", block, "a label said so, not a title")
        features = text.split("## Features (2)\n")[1].split("\n\n## ")[0]
        self.assertEqual(re.findall(r"#\d+(?=\])", features), ["#5", "#7"])


if __name__ == "__main__":
    unittest.main()
