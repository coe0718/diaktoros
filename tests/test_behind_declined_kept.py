"""#2621: which pair a decline is kept for, and how it is read back.

Review F5 on #2905: ``base_merge`` keeps a reason cut to ``WHY_MAX`` characters, so a long base
name's workflow decline is kept cut; it is still read, said and named whole, and a reason that is
not a decline (a conflict, cut or not) is never taken for one.

Review F6 (rounds 3 and 4): the sweep reads the base tip, then the merge fetches the base again;
when the base moved between the two reads, the decline is kept and said for the tip actually
merged, not the one the sweep read first, and a review-only push refused at a tip its dry merge
did not see is assessed again, not settled. F7: the notice keeps the cause at a long base name."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import unittest

from test_base_merge import Base
import test_behind_declined as declined   # its classes by module: not collected twice
from unittest import mock

from diaktoros import base_merge, behind_declined, config, gh, merge_check, observer, ready  # noqa: E402
from diaktoros import review_only_conflict, safe_push, watch_conflicts  # noqa: E402

DECLINED_AT_MAIN = f"main {safe_push.WORKFLOWS}"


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

    def test_the_posted_status_keeps_the_whole_cause_at_a_long_base(self):
        # F3 (round 6): the status's middle cut takes no part of the cause at a long base name.
        base_merge._remember(self.st, {}, f"7:{self.head}:{self.tip}", self.whole)
        live = {**self.live, "base": {**self.live["base"], "sha": self.tip}}
        state, summary = merge_check.decide(ready._mergeability(self.loop, self.st, live, live))
        posted = []
        with mock.patch.object(config, "reviewer_is_app", return_value=False), \
                mock.patch.object(gh, "api", side_effect=lambda *a, **kw: posted.append(kw["body"])
                                  or {"context": merge_check.NAME}):
            merge_check.post(self.loop, 7, self.head, state, summary)
        text = posted[0]["description"]
        self.assertLessEqual(len(text), merge_check.STATUS_DESCRIPTION_MAX)
        self.assertIn("the base changed workflow files the host can't push: a maintainer updates "
                      "it on GitHub", text)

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


class ReviewOnlyPush(Base):
    """F6 (round 4): the review-only push fetches the base again, after the dry merge."""

    A, B = "a" * 40, "b" * 40
    FACTS = {"fork": False, "branch": "feat", "clean": True, "merged": [], "conflicted": [],
             "workflows": False, "error": "", "tip": "a" * 40}

    def sweep(self, refused_at, sweeps=2, assess=None):
        refuse = mock.Mock(side_effect=safe_push.NotClean(DECLINED_AT_MAIN, tip=refused_at))
        with mock.patch.object(config, "review_only_update", return_value=True), \
                mock.patch.object(config, "unattended_fixer_push_enabled", return_value=True), \
                mock.patch.object(base_merge, "in_flight", return_value=""), \
                mock.patch.object(base_merge, "TurnHold"), \
                mock.patch.object(review_only_conflict, "assess",
                                  side_effect=assess or (lambda *a, **kw: dict(self.FACTS))), \
                mock.patch.object(safe_push, "update_branch", refuse), \
                mock.patch.object(observer, "notify"):
            for _ in range(sweeps):
                watch_conflicts._review_only_next(self.loop, self.st, 7, self.head, "owner",
                                                  self.A, {7: {"mergeable_state": "behind"}})
        return refuse.call_count

    def test_a_refusal_at_a_tip_the_dry_merge_did_not_see_is_tried_again(self):
        self.assertEqual(self.sweep(self.B), 2)           # not settled for the clean tip
        facts, tried, retry = self.st.review_only_conflict(7, self.head, self.A, True)
        self.assertTrue(retry)
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.A), "")

    def test_a_retryable_entry_from_before_the_tip_was_kept_is_tried_again_too(self):
        # F6 (round 5): an entry cached before assess reported its tip has none in its facts.
        legacy = {k: v for k, v in self.FACTS.items() if k != "tip"}
        self.st.review_only_conflict_set(7, self.head, self.A, True, legacy,
                                         "the broker refused", retry=True)
        never = mock.Mock(side_effect=AssertionError("assessed again"))
        self.assertEqual(self.sweep(self.B, assess=never), 2)
        self.assertTrue(self.st.review_only_conflict(7, self.head, self.A, True)[2])

    def test_a_refusal_at_the_dry_merged_tip_stays_settled(self):
        self.assertEqual(self.sweep(self.A), 1)
        self.assertFalse(self.st.review_only_conflict(7, self.head, self.A, True)[2])


class Outcome(unittest.TestCase):
    """F7: the notice keeps the cause within its bound, whatever the base name's length."""

    def test_a_long_base_name_is_cut_not_the_cause(self):
        for base in ("main", "release/" + "x" * 240):
            text = behind_declined.outcome({"base": base})
            self.assertLessEqual(len(text), behind_declined.OUTCOME_MAX)
            self.assertIn(safe_push.WORKFLOWS, text)
            self.assertTrue(text.startswith(base[:100]))


if __name__ == "__main__":
    unittest.main()
