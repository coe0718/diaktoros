"""#2621: which pair a decline is kept for, and how it is read back.

Review F5 on #2905: ``base_merge`` keeps a reason cut to ``WHY_MAX`` characters, so a long base
name's workflow decline is kept cut; it is still read, said and named whole, and a reason that is
not a decline (a conflict, cut or not) is never taken for one.

Review F6 (round 3): the sweep reads the base tip, then the merge fetches the base again; when the
base moved between the two reads, the decline is kept and said for the tip actually merged, not
the one the sweep read first."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest

from test_base_merge import Base
import test_behind_declined as declined   # its classes by module: not collected twice
from diaktoros import base_merge, behind_declined, ready, safe_push  # noqa: E402


class LongBase(Base):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "base": "release/" + "x" * 132}     # 140 characters
        self.whole = f"{self.loop['base']} {safe_push.WORKFLOWS}"

    def test_a_cut_decline_is_read_said_and_named_whole(self):
        base_merge._remember(self.st, {}, f"7:{self.head}:{self.tip}", self.whole)
        kept = self.st.kv_get(self.st.dir / base_merge.TRIED, {})[f"7:{self.head}:{self.tip}"]
        self.assertLess(len(kept), len(self.whole))
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.tip),
                         self.whole)
        self.assertEqual(self.update(), "")       # the kept pair: not tried again, but said
        [(args, kw)] = [(a, kw) for a, kw in self.notices if a[2] == "held"]
        self.assertEqual(kw["identity"], f"behind:{self.head}:{self.tip}")
        self.assertIn("scope cannot carry", kw["outcome"])

    def test_another_reason_is_not_a_decline(self):
        for why in ("3 file(s) conflict: a.py", self.whole[:150], self.whole + "!", None):
            self.assertEqual(behind_declined.said(self.loop, why), "")
        self.assertEqual(behind_declined.said(self.loop, self.whole), self.whole)


class MovedBetweenReads(declined.WorkflowsBase):
    def test_the_decline_is_kept_for_the_tip_the_merge_fetched(self):
        merged, self.tip = self.tip, self.clean_tip   # the sweep read the clean tip; main moved
        self.assertEqual(self.update(), "")
        tried = self.st.kv_get(self.st.dir / base_merge.TRIED, {})
        self.assertEqual(list(tried), [f"7:{self.head}:{merged}"])
        self.assertEqual(self.held(), [f"behind:{self.head}:{merged}"])
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, merged), declined.DECLINED)
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.clean_tip), "")
        clean = self.read(tip=self.clean_tip)         # the clean tip is never said to be declined
        self.assertEqual(ready._mergeability(self.loop, self.st, clean, clean),
                         [(ready.FAILURE, ready.BEHIND)])

    def test_a_review_only_dry_merge_is_kept_for_its_own_tip(self):
        case = declined.ReviewOnly("test_a_conflicted_one_goes_to_the_conflict_notice_instead")
        case.head, case.loop, case.st = self.head, self.loop, self.st
        moved = "u" * 40
        facts = {**declined.ReviewOnly.FACTS, "tip": moved}
        self.assertEqual(case.next(facts), [f"behind:{self.head}:{moved}"])
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, moved), declined.DECLINED)
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, declined.ReviewOnly.TIP), "")


if __name__ == "__main__":
    unittest.main()
