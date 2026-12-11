"""Quiet passes for every loop, and for one with issue work (#2991, the maintainer's decision).

One watchdog job sweeps every loop. Shortened for a sweep loop, it must not make the webhook
loops beside it read every pull request every two minutes, so they get the quiet pass too. Two
things a pull-request listing cannot show keep it honest: a requested review whose webhook may
have been lost (the sweep delivers it after a wait), and, with triage on, the issues.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_ingress_sweep as tis  # noqa: E402
import test_watch_quiet as twq  # noqa: E402
from diaktoros import config, gh, watch_mode, watch_quiet  # noqa: E402
from scripts import watchdog  # noqa: E402

pr, NEW_HEAD = twq.pr, tis.NEW_HEAD


def stamp(seconds_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds_ago))
ISSUES = "/issues?state=all&sort=updated&direction=desc&per_page=1"


class Every(twq.Quiet):
    def webhooks(self):
        """The loop on repo hooks, past the first sweep that only looks."""
        self.ingress("repo-hooks")
        self.ARMED = True                 # its hooks read active (the fixture has none to read)
        self.run_once([pr(7)])            # its first sweep only looks, and is not measured from
        self.assertNotIn(watch_quiet.KEY, self.st.watch())

    def test_a_webhook_loop_gets_quiet_passes_and_a_change_still_brings_a_full_sweep(self):
        self.webhooks()
        self.assertFalse(self.full_then([pr(7)]))
        self.assertFalse(self.run_once([pr(7)]))
        self.assertTrue(self.run_once([pr(7, at="2026-12-10T10:05:00Z")]), "a review, a comment")
        self.assertFalse(self.run_once([pr(7, at="2026-12-10T10:05:00Z")]))
        self.assertTrue(self.run_once([pr(7, at="2026-12-10T10:05:00Z"), pr(8, head=NEW_HEAD)]))

    def test_a_webhook_loops_pending_request_keeps_every_run_full(self):
        """Its webhook may have been lost: the sweep delivers the request itself after a wait
        (#532). That wait is a clock, so no run is quiet while the request stands."""
        self.webhooks()
        asked = [pr(7, requested=True)]
        for _run in range(3):
            self.assertTrue(self.run_once(asked))
        other = [pr(7, requested_reviewers=[{"login": "someone-else"}])]
        self.assertFalse(self.full_then(other), "somebody else's request is not its wait")

    def test_a_sweep_loops_pending_request_is_quiet_once_delivered_and_decided(self):
        asked = [pr(7, requested=True)]
        self.assertTrue(self.run_once(asked))
        self.assertEqual(len(self.kicks), 1)
        self.assertFalse(self.run_once(asked), "delivered at once: nothing is waiting on a clock")

    # -- with triage on, the issues are part of what can change ------------------------------------

    def triaging(self, newest):
        """Triage on, with GitHub answering ``newest`` to the one issues read. The patches."""
        self.asked = []

        def api(loop, path, *a, **k):
            if path.endswith(ISSUES):
                self.asked.append(path)
                return newest() if callable(newest) else newest
            return None
        return (mock.patch.object(config, "triage_enabled", return_value=True),
                mock.patch.object(watchdog.triage_sweep, "sweep", return_value=[]),
                mock.patch.object(gh, "api", side_effect=api))

    def test_with_triage_on_issue_activity_brings_a_full_sweep(self):
        state = {"newest": [{"number": 40, "updated_at": "2026-12-10T09:00:00Z"}]}
        a, b, c = self.triaging(lambda: state["newest"])
        with a, b, c:
            self.assertFalse(self.full_then([pr(7)]))
            self.assertEqual(self.asked, [f"/repos/owner/one{ISSUES}"] * 3, "one read a run")
            for what, newest in (
                    ("a reply on that issue", [{"number": 40, "updated_at": "2026-12-10T09:30:00Z"}]),
                    ("a new issue", [{"number": 41, "updated_at": "2026-12-10T09:30:00Z"}]),
                    ("its only issue gone", [])):
                with self.subTest(what=what):
                    state["newest"] = newest
                    self.assertTrue(self.run_once([pr(7)]))
                    self.assertFalse(self.run_once([pr(7)]))

    def test_issues_that_cannot_be_read_are_not_called_unchanged(self):
        for unread in (None, {"message": "Bad credentials"}, ["not an issue"],
                       [{"number": "40", "updated_at": "2026-12-10T09:00:00Z"}],
                       [{"number": 40, "updated_at": None}], [{"number": 40}],
                       [{"number": 40, "updated_at": "not-a-timestamp"}],      # Vex's F3
                       [{"number": 40, "updated_at": ""}],
                       [{"number": 40, "updated_at": "2999-01-01T00:00:00Z"}]):
            with self.subTest(answer=unread):
                a, b, c = self.triaging(unread)
                with a, b, c:
                    self.assertIsNone(watch_quiet.fingerprint(
                        self.st, [pr(7)], watch_quiet._issues(self.loop)))
                    self.assertTrue(self.run_once([pr(7)]))
                    self.assertTrue(self.run_once([pr(7)]))
                    self.assertNotIn(watch_quiet.KEY, self.st.watch())
        self.assertIsNone(watch_quiet.fingerprint(self.st, [pr(7)], None))

    # Each record a sweep keeps while something is unresolved, named here and not read from the
    # module: dropping one from ``watch_quiet.STANDING`` must fail its own case (Vex's F4).
    RECORDS = ("alerts", "github_alerts", "gate_failure_covered", "stacked_wait", "stale_approvals")

    def test_what_the_last_sweep_left_standing_keeps_every_run_full(self):
        """A stall alert's mark must be dropped by the run that no longer sees the stall, or
        the same stall returning would be taken for the standing one and not alerted. Each
        record alone, over a listing that is otherwise a quiet pass."""
        for key in self.RECORDS:
            with self.subTest(standing=key):
                watch = self.st.watch()
                for other in self.RECORDS:
                    watch.pop(other, None)
                watch.pop(watch_quiet.KEY, None)
                self.st.watch_save(watch)
                self.assertTrue(self.run_once([pr(7)]))
                self.assertFalse(self.run_once([pr(7)]), "the baseline: quiet without the record")
                watch = self.st.watch()
                self.assertFalse([other for other in self.RECORDS if watch.get(other)])
                self.st.watch_save({**watch, key: {"queue:reviewer:owner/one#7": 1.0}})
                self.assertTrue(self.run_once([pr(7)]), f"{key} alone keeps the run full")
        self.assertEqual(set(watch_quiet.STANDING), set(self.RECORDS), "and no record unlisted here")

    def test_with_triage_off_no_issue_is_read_and_none_is_in_the_fingerprint(self):
        with mock.patch.object(gh, "api", side_effect=AssertionError("no issue is its work")):
            self.assertEqual(watch_quiet._issues(self.loop), [])
        plain = watch_quiet.fingerprint(self.st, [pr(7)])
        self.assertEqual(plain, watch_quiet.fingerprint(self.st, [pr(7)], []))
        with_issue = watch_quiet.fingerprint(self.st, [pr(7)], [40, "2026-12-01T00:00:00Z"])
        self.assertTrue(with_issue and with_issue != plain)

    # -- a second is not a moment: timestamps must settle (Vex's F1) -----------------------------

    def test_an_issue_updated_in_the_last_minute_keeps_runs_full_so_a_tie_cannot_hide(self):
        """GitHub returns one newest issue, stamped to the second. Another issue changing in
        that same second would leave the answer as it was. So while that second could still be
        the current one there is no fingerprint: every run is full, through the watchdog."""
        state = {"newest": [{"number": 40, "updated_at": stamp(30)}]}
        a, b, c = self.triaging(lambda: state["newest"])
        with a, b, c:
            for _run in range(3):         # #41 may change in #40's second during any of these
                self.assertTrue(self.run_once([pr(7)]))
            self.assertNotIn(watch_quiet.KEY, self.st.watch())
            state["newest"] = [{"number": 40, "updated_at": stamp(watch_quiet.SETTLE_S + 30)}]
            self.assertFalse(self.full_then([pr(7)]), "settled: a later change has a later second")
            state["newest"] = [{"number": 41, "updated_at": stamp(watch_quiet.SETTLE_S + 30)}]
            self.assertTrue(self.run_once([pr(7)]), "and the same second on another issue is seen")

    def test_a_pull_request_updated_in_the_last_minute_keeps_runs_full_too(self):
        fresh = [pr(7, at=stamp(30))]
        for _run in range(3):
            self.assertTrue(self.run_once(fresh))
        self.assertNotIn(watch_quiet.KEY, self.st.watch())
        self.assertFalse(self.full_then([pr(7, at=stamp(watch_quiet.SETTLE_S + 30))]))
        now = 1_800_000_000.0
        for age, settled in ((0, False), (watch_quiet.SETTLE_S - 1, False),
                             (watch_quiet.SETTLE_S, True), (-5, False)):
            at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - age))
            self.assertIs(watch_quiet._settled(at, now), settled, age)
        for junk in ("not-a-timestamp", "", None, 7):
            self.assertIs(watch_quiet._settled(junk, now), False)
            self.assertIsNone(watch_quiet.fingerprint(self.st, [pr(7, at=junk)]))

    # -- test mode (Vex's F2) -------------------------------------------------------------------

    def test_in_test_mode_no_run_is_quiet_and_nothing_is_kept_to_measure_from(self):
        """Test mode zeroes every wait and cooldown: each sweep acts now. An unchanged listing
        that would be a quiet pass is a full sweep there, and leaves no quiet record."""
        prs = [pr(7)]
        self.assertFalse(self.full_then(prs))
        self.assertIn(watch_quiet.KEY, self.st.watch())
        with mock.patch.object(watch_mode, "TEST", True), \
                mock.patch.object(gh, "_RECORD_FAILURES", False), \
                mock.patch.object(gh, "open_prs", return_value=prs), \
                mock.patch.object(gh, "pr", side_effect=lambda loop, number: prs[0]), \
                mock.patch.object(gh, "reviews", return_value=[]), \
                mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
                mock.patch.object(watchdog, "_recover", wraps=watchdog._recover) as full:
            watchdog.sweep_loop(self.loop, self.st)
            self.assertEqual(full.call_count, 1, "a full sweep")
            self.assertNotIn(watch_quiet.KEY, self.st.watch())
            watchdog.sweep_loop(self.loop, self.st)
            self.assertEqual(full.call_count, 2)
        self.assertNotIn(watch_quiet.KEY, self.st.watch())


for _name in dir(twq.Quiet):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Every):
        setattr(Every, _name, None)

if __name__ == "__main__":
    unittest.main()
