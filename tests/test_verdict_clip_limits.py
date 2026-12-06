"""#2894: ``verdict_clip.clip`` never returns more than its limit, on any branch, and a cut by
bytes keeps as much of the text as its real note leaves room for, rather than a fixed reserve
that could leave no text at all."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest

from diaktoros.run_supervisor import pr_facts, verdict_clip
from test_verdict_clip import HEAD, LOOP, REPO, review

ONE = "F1 [correctness]: x.py:1: P1. " + "a" * 3000                     # one long finding
BODIES = {"one finding": ONE,
          "several": ONE + "\n\nF2 [test]: b\n\n-F3: c\n\nF" + "9" * 70 + " [c]: d",
          "no findings": "x" * 3000,
          "multi-byte": "F1 [c]: " + "é" * 2000}


class Limits(unittest.TestCase):
    def test_no_branch_outgrows_its_limit(self):
        for name, body in BODIES.items():
            for limit in [-100, -5, -1, *range(0, 400, 7), 1000, 2048]:
                with self.subTest(name, limit=limit):                   # below 0 counts as 0 (#2898)
                    self.assertLessEqual(len(verdict_clip.clip(body, limit).encode()), max(limit, 0))

    def test_a_cut_by_bytes_keeps_text_ahead_of_its_note(self):
        out = verdict_clip.clip(ONE, 300)
        self.assertTrue(out.startswith("F1 [correctness]: x.py:1: P1. aaaa"))
        self.assertTrue(out.endswith(
            "[…truncated by the host: F1 is cut short here; the rest of this text is left out]"))
        self.assertGreater(out.count("a"), 150)          # most of the room is the finding's text

    def test_a_limit_too_small_for_any_note_is_a_bare_cut(self):
        self.assertEqual(verdict_clip.clip("x" * 50, 10), "x" * 10)
        self.assertEqual(verdict_clip.clip(ONE, 40), ONE[:25] + " […truncated]")


class Record(unittest.TestCase):
    def test_a_full_record_spends_its_room_on_the_verdicts(self):
        # Review on #2896, F1: each item reserves only an '(empty)' body (7 bytes), not a clip's
        # old 16-byte tail, so those bytes go to the verdicts, and each older one keeps its floor.
        reviews = [review("x" * 20000, r, HEAD, f"2026-11-2{r}T00:00:00Z") for r in range(1, 7)]
        seen = []
        record = pr_facts.pr_record(LOOP, {"repo": REPO, "pr": 7}, reviews, [], seen)
        self.assertEqual(seen, [6, 5, 4, 3, 2, 1])
        self.assertLessEqual(len(record.encode()), pr_facts.RECORD_BYTES)
        note = "[…truncated by the host: {} earlier verdict(s) or answer(s) are left out]"
        unused = pr_facts.RECORD_BYTES - len(record.encode())
        self.assertLessEqual(unused, len(note.format(pr_facts.RECORD_BYTES).encode()) + 7 * 6)
        for older in record.split("### ")[1:3]:                  # the two oldest verdicts
            self.assertEqual(older.count("x"), pr_facts.RECORD_ITEM_FLOOR - len(" […truncated]".encode()))
            self.assertTrue(older.rstrip().endswith("x […truncated]"))
        self.assertIn("2026-11-21", record.split("### ")[1].splitlines()[0])


if __name__ == "__main__":
    unittest.main()
