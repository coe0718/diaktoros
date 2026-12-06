"""#2621, review F5 on #2905: ``base_merge`` keeps a reason cut to ``WHY_MAX`` characters, so a
long base name's workflow decline is kept cut; it is still read, said and named whole, and a
reason that is not a decline (a conflict, cut or not) is never taken for one."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest

from test_base_merge import Base
from diaktoros import base_merge, behind_declined, safe_push  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
