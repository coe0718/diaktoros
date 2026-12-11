"""Quiet passes for every loop, and for one with issue work (#2991, the maintainer's decision).

One watchdog job sweeps every loop. Shortened for a sweep loop, it must not make the webhook
loops beside it read every pull request every two minutes, so they get the quiet pass too. Two
things a pull-request listing cannot show keep it honest: a requested review whose webhook may
have been lost (the sweep delivers it after a wait), and, with triage on, the issues.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_ingress_sweep as tis  # noqa: E402
import test_watch_quiet as twq  # noqa: E402
from diaktoros import config, gh, watch_quiet  # noqa: E402
from scripts import watchdog  # noqa: E402

pr, NEW_HEAD = twq.pr, tis.NEW_HEAD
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
                       [{"number": 40, "updated_at": None}], [{"number": 40}]):
            with self.subTest(answer=unread):
                a, b, c = self.triaging(unread)
                with a, b, c:
                    self.assertIsNone(watch_quiet._issues(self.loop))
                    self.assertTrue(self.run_once([pr(7)]))
                    self.assertTrue(self.run_once([pr(7)]))
                    self.assertNotIn(watch_quiet.KEY, self.st.watch())
        self.assertIsNone(watch_quiet.fingerprint(self.st, [pr(7)], None))

    def test_what_the_last_sweep_left_standing_keeps_every_run_full(self):
        """A stall alert's mark must be dropped by the run that no longer sees the stall, or
        the same stall returning would be taken for the standing one and not alerted."""
        self.assertFalse(self.full_then([pr(7)]))
        for key in watch_quiet.STANDING:
            with self.subTest(standing=key):
                watch = self.st.watch()
                self.st.watch_save({**watch, key: {"queue:reviewer:owner/one#7": 1.0}})
                self.assertTrue(self.run_once([pr(7)]))

    def test_with_triage_off_no_issue_is_read_and_none_is_in_the_fingerprint(self):
        with mock.patch.object(gh, "api", side_effect=AssertionError("no issue is its work")):
            self.assertEqual(watch_quiet._issues(self.loop), [])
        plain = watch_quiet.fingerprint(self.st, [pr(7)])
        self.assertEqual(plain, watch_quiet.fingerprint(self.st, [pr(7)], []))
        self.assertNotEqual(plain, watch_quiet.fingerprint(self.st, [pr(7)], [40, "2026"]))


for _name in dir(twq.Quiet):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(Every):
        setattr(Every, _name, None)

if __name__ == "__main__":
    unittest.main()
