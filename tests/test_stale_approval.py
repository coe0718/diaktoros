"""#473: an approval goes stale when a required check at the approved head is red, cancelled or
missing past its wait. Driven through the watchdog sweep (the enforcing entry point) and
``explain``; one notice per PR and head; a new head clears it; an unapproved PR is never flagged."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import pathlib
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import ci, explain, stale_approval, state as state_mod  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402
from diaktoros import watch_mode  # noqa: E402
from scripts import watchdog  # noqa: E402

H1, H2 = "a" * 40, "b" * 40


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def review(state: str, head: str, at: float) -> dict:
    return {"id": 1, "state": state, "commit_id": head, "submitted_at": iso(at),
            "user": {"login": "rev"}}


class Stale(unittest.TestCase):
    def setUp(self):
        # #2677: the fixtures' clock is read per test, not per import. The sweep reads the real
        # clock, so an import-time ``self.now`` drifts from it by however long the suite has run.
        self.now = time.time()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.loop = {"id": "w", "repo": "acme/widgets", "base": "main", "cap": 3,
                     "read_token": "rev", "reviewers": ["rev"], "reviewer_seat": "rev",
                     "fixers": ["fix"], "review_only": [], "required_checks": ["tests"],
                     "state_dir": str(pathlib.Path(self.tmp.name) / "state"), "cooldown_h": 6,
                     "ttl_min": 45, "inflight_ttl_min": 10,
                     "seats": {"reviewer": {"route": "w-review"}, "fixer": {"route": "w-fix"}}}
        self.st = state_mod.state_for(self.loop)
        self.notices: list = []
        watch = self.st.watch()               # an already-armed loop: a first sweep only snapshots
        watch["armed_since"] = self.now - 86400
        self.st.watch_save(watch)

    def pr(self, head=H1):
        return {"number": 7, "draft": False, "user": {"login": "fix"}, "title": "t",
                "base": {"ref": "main", "sha": "c" * 40}, "head": {"sha": head},
                "created_at": iso(self.now - 9999)}

    def sweep(self, ci_state, reviews, head=H1):
        with mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(watchdog.gate, "hooks_read", return_value=(True, "")), \
             mock.patch.object(watchdog.gh, "open_prs", return_value=[self.pr(head)]), \
             mock.patch.object(watchdog.gh, "pr", return_value=self.pr(head)), \
             mock.patch.object(watchdog.gh, "reviews", return_value=reviews), \
             mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(watchdog.gate_shims, "heal", return_value=[]), \
             mock.patch.object(watchdog.gate_shims, "heal_watchdog_shim", return_value=[]), \
             mock.patch.object(watchdog.gate, "resume_isolated"), \
             mock.patch.object(watchdog.ci_fix, "sweep"), \
             mock.patch.object(watchdog.main_check, "sweep"), \
             mock.patch.object(watchdog.observer, "retry", return_value=0), \
             mock.patch.object(watchdog.observer, "flush"), \
             mock.patch.object(watchdog.observer, "notify",
                               side_effect=lambda *a, **kw: self.notices.append((a, kw))), \
             mock.patch.object(ci, "read", return_value=ci_state):
            watchdog.sweep_loop(self.loop, self.st)
        return [n for n in self.notices if n[0][2] == "stale_approval"]

    def approved(self, head=H1, age=3600):
        return [review("APPROVED", head, self.now - age)]

    def test_red_flags_once_per_head_and_explain_shows_it(self):
        red = ci.CIState(failed=["tests"])
        got = self.sweep(red, self.approved())
        self.assertEqual(len(got), 1)
        self.assertIn("is red", got[0][1]["outcome"])
        self.assertTrue(stale_approval.is_stale(self.st.watch(), 7, H1))
        facts = {"pr": self.pr(), "reviews": self.approved(), "armed": True, "read_at": self.now}
        with mock.patch.object(gate_failures, "open_for", return_value=[]):
            report = explain.explain(self.loop, self.st, 7, facts)
        self.assertIn("approval at aaaaaaa is stale", report["stale_approval"])
        self.assertIn(report["stale_approval"], report["blockers"])

    def explain(self):
        facts = {"pr": self.pr(), "reviews": self.approved(), "armed": True, "read_at": self.now}
        with mock.patch.object(gate_failures, "open_for", return_value=[]):
            return explain.explain(self.loop, self.st, 7, facts)

    def test_explain_next_does_not_recommend_merging_a_stale_approved_head(self):
        self.sweep(ci.CIState(failed=["tests"]), self.approved())
        nxt = self.explain()["next"]
        self.assertNotIn("a human merges it", nxt["action"])
        self.assertEqual(nxt["kind"], "operator")
        self.assertIn("is stale", nxt["action"])
        self.assertIn("do not merge", nxt["action"])

    def test_explain_next_still_says_a_human_merges_a_healthy_approved_head(self):
        self.sweep(ci.CIState(passed=["tests"]), self.approved())
        nxt = self.explain()["next"]
        self.assertEqual(nxt["kind"], "none")
        self.assertIn("a human merges it", nxt["action"])

    def test_the_notice_is_not_repeated_on_the_next_sweep(self):
        red = ci.CIState(failed=["tests"])
        self.sweep(red, self.approved())
        self.assertTrue(stale_approval.is_stale(self.st.watch(), 7, H1))
        # observer.notify dedups by (pr, head, event, identity): same identity both sweeps
        got = self.sweep(red, self.approved())
        self.assertEqual({n[1]["identity"] for n in got}, {"stale_approval"})
        self.assertEqual({n[0][4] for n in got}, {H1})

    def test_cancelled_flags(self):
        got = self.sweep(ci.CIState(cancelled=["tests"]), self.approved())
        self.assertEqual(len(got), 1)
        self.assertIn("cancelled", got[0][1]["outcome"])

    def test_missing_flags_only_past_its_wait(self):
        empty = ci.CIState(passed=["lint"])
        self.assertEqual(self.sweep(empty, self.approved(age=60)), [])
        self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H1))
        got = self.sweep(empty, self.approved(age=3600))
        self.assertEqual(len(got), 1)
        self.assertIn("never reported", got[0][1]["outcome"])

    def carried(self, approved_age: float, merged_age: float, moved: bool = False,
                number: int = 7) -> list:
        """An approval at H1 the host's base merge carried to H2 (#1785): the reviewer approved
        ``approved_age`` ago, the merge made H2 ``merged_age`` ago. ``moved``: as GitHub reports
        it after a clean merge, the approval itself at H2 (#2402). ``number``: the PR the merge
        record names."""
        from diaktoros import base_merge
        base_merge._record(self.st, H2, {"number": number, "from": H1, "review": 1,
                                         "base": "c" * 40, "at": self.now - merged_age})
        approval = review("APPROVED", H2 if moved else H1, self.now - approved_age)
        approval["pull_request_url"] = "https://api.github.com/repos/acme/widgets/pulls/7"
        return [approval]

    def test_an_approval_github_moved_to_the_merged_head_waits_from_the_merge_too(self):
        # Review of #2540, F1: after a clean base merge GitHub reports the approval itself at the
        # new head, so ``carried`` finds nothing at the old one. The merge record still dates it.
        empty = ci.CIState(passed=["lint"])
        moved = self.carried(approved_age=7200, merged_age=60, moved=True)
        self.assertEqual(self.sweep(empty, moved, head=H2), [])
        got = self.sweep(empty, self.carried(approved_age=7200, merged_age=3600, moved=True),
                         head=H2)
        self.assertEqual(len(got), 1)
        self.assertIn("never reported", got[0][1]["outcome"])

    def test_a_new_approval_at_the_merged_head_keeps_its_own_time(self):
        # A genuine approval at H2, submitted after the merge, is another review: it never takes
        # the carried one's merge time, however old the merge is.
        self.carried(approved_age=7200, merged_age=3600, moved=True)
        fresh = {**review("APPROVED", H2, self.now - 60), "id": 2,
                 "pull_request_url": "https://api.github.com/repos/acme/widgets/pulls/7"}
        self.assertEqual(self.sweep(ci.CIState(passed=["lint"]), [fresh], head=H2), [])

    def test_a_merge_record_for_another_pr_dates_nothing_here(self):
        stale = self.carried(approved_age=7200, merged_age=60, moved=True, number=8)
        got = self.sweep(ci.CIState(passed=["lint"]), stale, head=H2)
        self.assertEqual(len(got), 1)

    def test_a_carried_approval_waits_from_the_merge_not_the_old_approval(self):
        # #2291: a head the host just made has no CI yet. The old approval is hours old, but the
        # missing check's wait starts when the merge carried it to this head.
        empty = ci.CIState(passed=["lint"])
        self.assertEqual(self.sweep(empty, self.carried(approved_age=7200, merged_age=60), head=H2),
                         [])
        self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H2))
        # Past the wait from the merge, the missing check does make it stale.
        got = self.sweep(empty, self.carried(approved_age=7200, merged_age=3600), head=H2)
        self.assertEqual(len(got), 1)
        self.assertIn("never reported", got[0][1]["outcome"])
        self.assertTrue(stale_approval.is_stale(self.st.watch(), 7, H2))

    def test_a_carried_approval_still_goes_stale_at_once_on_red(self):
        # Only the missing-check wait moves: a red check at the carried head is stale at once.
        got = self.sweep(ci.CIState(failed=["tests"]), self.carried(approved_age=7200, merged_age=60),
                         head=H2)
        self.assertEqual(len(got), 1)
        self.assertIn("is red", got[0][1]["outcome"])

    def test_green_or_running_or_unreadable_is_not_flagged(self):
        for state in (ci.CIState(passed=["tests"]), ci.CIState(pending=["tests"]), None):
            self.assertEqual(self.sweep(state, self.approved()), [])

    def test_green_clears_a_recorded_finding(self):
        self.sweep(ci.CIState(failed=["tests"]), self.approved())
        self.sweep(ci.CIState(passed=["tests"]), self.approved())
        self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H1))

    def test_a_new_head_clears_it(self):
        self.sweep(ci.CIState(failed=["tests"]), self.approved())
        self.sweep(ci.CIState(passed=["tests"]), [], head=H2)
        self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H1))
        self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H2))

    def test_an_unapproved_pr_is_never_flagged(self):
        red = ci.CIState(failed=["tests"])
        for reviews in ([], [review("CHANGES_REQUESTED", H1, self.now - 60)],
                        [review("COMMENTED", H1, self.now - 60)],
                        [review("APPROVED", H2, self.now - 60)]):   # approval of another head
            self.assertEqual(self.sweep(red, reviews), [])
            self.assertFalse(stale_approval.is_stale(self.st.watch(), 7, H1))

    def test_assess_unit(self):
        self.assertEqual(stale_approval.assess(self.loop, ci.CIState(passed=["tests"]), 0, self.now), "")
        self.assertEqual(stale_approval.assess(self.loop, None, 0, self.now), "")


class StaleLateInALongSuite(Stale):
    """#2677: every ``Stale`` test with the clock an hour past the module's import, the state a
    long suite run reaches. The fixtures must date themselves from the test's clock, not the
    import's, or an approval placed a minute ago reads as an hour old to the sweep."""

    def setUp(self):
        real = time.time
        clock = mock.patch.object(time, "time", side_effect=lambda: real() + 3600)
        clock.start()
        self.addCleanup(clock.stop)
        super().setUp()


if __name__ == "__main__":
    unittest.main()
