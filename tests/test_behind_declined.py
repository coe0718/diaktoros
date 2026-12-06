"""#2621: a behind PR the host will not bring up to date, because the base changed workflow files,
says so in ``ready`` (and so the merge check), in ``explain`` and in one notice per head and tip.

The reason is read from the records the two update paths already keep, so a decline recorded
before the reader existed is said too (review F1 on #2905), and only at the pair the reader read
(F6); a long base name's cut record is read too (F5) in ``test_behind_declined_kept``."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import time
import unittest
from unittest import mock

from test_base_merge import Base, git
from diaktoros import base_merge, behind_declined, config, explain, merge_check  # noqa: E402
from diaktoros import observer, ready, review_only_conflict, safe_push, watch_conflicts  # noqa: E402
from diaktoros import gh  # noqa: E402

DECLINED = f"main {safe_push.WORKFLOWS}"


class WorkflowsBase(Base):
    """``update_behind`` meets a base that changed ``.github/workflows``."""

    def setUp(self):
        super().setUp()
        self.clean_tip = self.tip                      # main before the workflow change
        self.add_to_main(".github/workflows/ci.yml", "on: push\n")

    def add_to_main(self, path, text=None):
        """Write ``path`` on main, or remove it with no ``text``; push, and keep the new tip."""
        target = self.src / path
        if text is None:
            target.unlink()
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        git("-C", str(self.src), "add", "-A")
        git("-C", str(self.src), "commit", "-qm", f"change {path}")
        self.tip = git("-C", str(self.src), "rev-parse", "HEAD")
        git("-C", str(self.src), "push", "-q", self.remote, "main")

    def held(self):
        return [kw["identity"] for args, kw in self.notices if args[2] == "held"]

    def read(self, tip=""):
        """The single-PR read, its base sha at ``tip`` (the current one by default)."""
        return {**self.live, "base": {**self.live["base"], "sha": self.tip if tip == "" else tip}}


class Workflows(WorkflowsBase):
    def test_each_sweep_at_a_declined_pair_says_it_and_a_new_tip_says_it_again(self):
        self.assertEqual(self.update(), "")
        self.assertEqual(self.remote_head(), self.head)
        self.assertIn(safe_push.WORKFLOWS,
                      behind_declined.reason(self.loop, self.st, 7, self.head, self.tip))
        first = f"behind:{self.head}:{self.tip}"
        self.assertEqual(self.held(), [first])
        self.update()           # the same pair: not tried again; the observer keeps the once
        self.assertEqual(self.held(), [first, first])
        self.add_to_main("d.py", "d\n")
        self.update()
        self.assertEqual(self.held(), [first, first, f"behind:{self.head}:{self.tip}"])
        self.assertEqual(self.remote_head(), self.head)

    def test_a_decline_recorded_before_the_reader_existed_is_read_and_said(self):
        # F1: an install that declined this pair before #2621 holds only base_merge's record.
        self.st.kv_set(self.st.dir / base_merge.TRIED, {f"7:{self.head}:{self.tip}": DECLINED})
        with mock.patch.object(safe_push, "update_branch") as push:
            self.assertEqual(self.update(), "")
        push.assert_not_called()
        self.assertEqual(self.held(), [f"behind:{self.head}:{self.tip}"])
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.tip), DECLINED)

    def test_ready_and_the_posted_status_name_it_and_a_new_head_clears_it(self):
        self.update()
        live = self.read()
        [(kind, said)] = ready._mergeability(self.loop, self.st, live, live)
        self.assertEqual(kind, ready.FAILURE)
        self.assertTrue(said.startswith(ready.BEHIND + "; the base changed workflow files"))
        # F3: the PAT reviewer's commit status, 140 characters with its middle cut.
        state, summary = merge_check.decide([(kind, said)])
        posted = []
        with mock.patch.object(config, "reviewer_is_app", return_value=False), \
                mock.patch.object(gh, "api", side_effect=lambda *a, **kw: posted.append(kw["body"])
                                  or {"context": merge_check.NAME}):
            merge_check.post(self.loop, 7, self.head, state, summary)
        text = posted[0]["description"]
        self.assertLessEqual(len(text), merge_check.STATUS_DESCRIPTION_MAX)
        for words in ("behind", "changed workflow files the host can't push",
                      "a maintainer updates it on GitHub"):
            self.assertIn(words, text)
        moved = {**live, "head": {**live["head"], "sha": "f" * 40}}
        self.assertEqual(ready._mergeability(self.loop, self.st, moved, moved),
                         [(ready.FAILURE, ready.BEHIND)])

    def test_a_reverted_workflow_change_is_not_said_and_the_next_sweep_updates_it(self):
        # F6: the decline holds at its pair only; a base tip the host has not tried says nothing.
        self.update()
        declined_at = self.tip
        self.add_to_main(".github/workflows/ci.yml")           # reverted: no workflow change now
        plain = [(ready.FAILURE, ready.BEHIND)]
        for live in (self.read(), self.read(tip=None)):        # the new tip, and no base sha read
            self.assertEqual(ready._mergeability(self.loop, self.st, live, live), plain)
            self.assertEqual(behind_declined.line(self.loop, self.st, 7, self.head,
                                                  behind_declined.tip_of(live)), "")
        old = self.read(tip=declined_at)                       # the pair it declined still is
        self.assertNotEqual(ready._mergeability(self.loop, self.st, old, old), plain)
        self.assertTrue(self.update())
        self.assertNotEqual(self.remote_head(), self.head)


class Explain(WorkflowsBase):
    """F2: ``explain`` names it as a blocker, and its next step is the update, not a merge."""

    LOCAL = {"held": {}, "queued_seat": "", "queued_reason": "", "inflight_review": False,
             "inflight_fix": False, "marker": {}, "parked": False, "delivery_status": "",
             "capacity": {"reviewer": (0, 1), "fixer": (0, 1)}, "stale_queues": [],
             "seat": "", "queue": "", "inflight": "", "escalation": "", "sweep": ""}

    def explain(self, state="behind"):
        loop = {**self.loop, "reviewer_seat": "reviewer", "grace_min": 1, "marker_grace_min": 1,
                "cooldown_h": 1, "ttl_min": 30, "inflight_ttl_min": 30,
                "seats": {"reviewer": {"login": "rev", "route": "w-review"},
                          "fixer": {"login": "fix", "route": "w-fix"}}}
        pr = {**self.read(), "mergeable_state": state, "title": "Fix widget",
              "created_at": "2020-01-01T00:00:00Z"}
        facts = {"pr": pr, "reviews": list(self.reviews), "armed": True, "read_at": time.time()}
        with mock.patch.object(explain, "_explain_state", return_value=self.LOCAL), \
                mock.patch("diaktoros.ci_decline.line", return_value=""):
            return explain.explain(loop, self.st, 7, facts)

    def test_an_approved_declined_head_is_updated_by_a_maintainer_not_merged(self):
        self.update()
        result = self.explain()
        self.assertTrue(any("the host cannot bring it up to date" in b for b in result["blockers"]))
        self.assertEqual(result["next"]["kind"], "operator")
        self.assertIn("pulls/7/update-branch", result["next"]["action"])
        self.assertNotIn("human merges", result["next"]["action"])

    def test_a_pr_no_longer_behind_reads_as_before(self):
        self.update()
        result = self.explain(state="clean")
        self.assertFalse(any("cannot bring it up to date" in b for b in result["blockers"]))
        self.assertNotIn("update-branch", result["next"]["action"])


class Ordinary(Base):
    def test_a_behind_pr_the_host_updates_says_nothing_new(self):
        self.assertTrue(self.update())
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.tip), "")
        self.assertEqual(ready._mergeability(self.loop, self.st, self.live, self.live),
                         [(ready.FAILURE, ready.BEHIND)])
        self.assertNotIn("held", [args[2] for args, _kw in self.notices])

    def test_the_carry_still_reads_a_declined_head_as_only_behind(self):
        said = ready.BEHIND + "; the base changed workflow files the host can't push: ..."
        with mock.patch.object(ready, "assess_kinds", return_value=[(ready.FAILURE, said)]), \
                mock.patch("diaktoros.ci.read"):
            review, why = base_merge.source(self.loop, self.st, self.head, self.live,
                                            self.reviews, self.reviews)
        self.assertEqual((review["id"], why), (11, ""))


class ReviewOnly(Base):
    """``review_only_update`` meets the same base."""

    FACTS = {"fork": False, "clean": True, "merged": [], "conflicted": [], "workflows": True,
             "error": ""}
    TIP = "t" * 40

    def next(self, facts, live_state="behind", assess=None, busy="", tip=TIP, read_tip=None):
        notices, update = [], mock.Mock(return_value=("", "the base changed workflow files"))
        with mock.patch.object(config, "review_only_update", return_value=True), \
                mock.patch.object(base_merge, "in_flight", return_value=busy), \
                mock.patch.object(watch_conflicts, "base_tip",
                                  side_effect=read_tip or (lambda loop: self.TIP)), \
                mock.patch.object(review_only_conflict, "assess",
                                  side_effect=assess or (lambda *a, **kw: dict(facts))), \
                mock.patch.object(review_only_conflict, "update", update), \
                mock.patch.object(observer, "notify",
                                  side_effect=lambda *a, **kw: notices.append((a, kw))):
            watch_conflicts._review_only_next(self.loop, self.st, 7, self.head, "owner", tip,
                                              {7: {"mergeable_state": live_state}})
        self.pushed = update.called
        return [kw["identity"] for args, kw in notices if args[2] == "held"]

    def cache(self):
        """The cache a pre-#2621 sweep wrote at (head, TIP)."""
        self.st.review_only_conflict_set(7, self.head, self.TIP, True, dict(self.FACTS),
                                         "the base changed workflow files")

    def test_a_behind_review_only_pr_is_said_and_read_from_the_cache(self):
        self.assertEqual(self.next(self.FACTS), [f"behind:{self.head}:{self.TIP}"])
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.TIP),
                         DECLINED)
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, "u" * 40), "")

    def test_a_pair_cached_before_the_reader_existed_is_said_without_assessing(self):
        # F1: the cache a pre-#2621 sweep wrote; a cached pair is not assessed again.
        self.cache()
        never = mock.Mock(side_effect=AssertionError("assessed again"))
        self.assertEqual(self.next(self.FACTS, assess=never), [f"behind:{self.head}:{self.TIP}"])

    def test_a_cached_decline_is_said_while_a_turn_waits_and_nothing_is_pushed(self):
        # F1 (round 2): the push waits for the turn; the known cause does not.
        self.cache()
        never = mock.Mock(side_effect=AssertionError("assessed while busy"))
        for tip in (self.TIP, None):                 # a tip handed in, or read for the cache
            self.assertEqual(self.next(self.FACTS, assess=never, tip=tip,
                                       busy="a reviewer turn is waiting"),
                             [f"behind:{self.head}:{self.TIP}"])
            self.assertFalse(self.pushed)

    def test_a_waiting_turn_with_nothing_cached_reads_no_tip_and_says_nothing(self):
        unread = mock.Mock(side_effect=AssertionError("base tip read"))
        self.assertEqual(self.next(self.FACTS, busy="a reviewer turn is waiting", tip=None,
                                   read_tip=unread), [])
        self.cache()                                 # cached at TIP; the base has since moved
        self.assertEqual(self.next(self.FACTS, busy="a reviewer turn is waiting", tip=None,
                                   read_tip=lambda loop: "u" * 40), [])

    def test_a_conflicted_one_goes_to_the_conflict_notice_instead(self):
        self.assertEqual(self.next(self.FACTS, live_state="dirty"), [])

    def test_a_dry_merge_that_conflicts_is_no_workflow_decline_though_github_said_behind(self):
        # F8 (round 6): GitHub's behind read, then a fetched tip that conflicts and adds workflows.
        both = {**self.FACTS, "clean": False, "conflicted": ["a.py"]}
        self.assertEqual(self.next(both), [])
        self.assertEqual(behind_declined.reason(self.loop, self.st, 7, self.head, self.TIP), "")


if __name__ == "__main__":
    unittest.main()
