"""#3346: a quiet pass keeps the issue check's record instead of reading every issue again.

The reads are GraphQL POSTs, which are never conditional, so each costs a query. With triage on,
the quiet pass's fingerprint holds the repository's newest issue activity: an issue that closes
or reopens moves it and makes the run a full sweep. A quiet run therefore means no issue changed
since the last full sweep, whose record stands, as long as it read every listed issue. Real
sweeps over ``test_closed_issue_sweep``'s fixture; only GitHub's answers are faked.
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
import test_closed_issue_sweep as tcs  # noqa: E402
import test_watch_quiet as twq  # noqa: E402
from diaktoros import config, gh, open_issues  # noqa: E402
from scripts import watchdog  # noqa: E402

ISSUES = "/issues?state=all&sort=updated&direction=desc&per_page=1"


class QuietRecord(tcs.ClosedIssueSweep):
    def setUp(self):
        super().setUp()
        self.newest = [{"number": 21, "updated_at": "2026-12-10T09:00:00Z"}]

        def api(loop, path, *a, **k):
            return self.newest if path.endswith(ISSUES) else None
        for patch in (mock.patch.object(config, "triage_enabled", return_value=True),
                      mock.patch.object(watchdog.triage_sweep, "sweep", return_value=[]),
                      mock.patch.object(gh, "api", side_effect=api)):
            patch.start()
            self.addCleanup(patch.stop)
        self.run_row(20, "issue_fixer", "failed")
        self.run_row(21, "triage", "failed")
        self.issues = {20: "closed", 21: "open"}

    def test_a_quiet_pass_reads_no_issue_and_keeps_the_full_sweeps_record(self):
        prs = [twq.pr(7)]
        self.assertTrue(self.run_once(prs), "a full sweep")
        self.assertEqual(sorted(self.read), [20, 21])
        record = self.st.watch()["open_issues"]
        self.assertIs(record["whole"], True)
        self.assertEqual(self.listed(), ([21], [20]))
        self.read.clear()
        self.assertFalse(self.run_once(prs), "a quiet pass")
        self.assertEqual(self.read, [], "no issue read again")
        self.assertEqual(self.st.watch()["open_issues"], record)
        self.assertEqual(self.listed(), ([21], [20]))
        # Issue 21 closes: its activity is the newest, so the next run is full and reads it.
        self.issues[21] = "closed"
        self.newest = [{"number": 21, "updated_at": "2026-12-10T09:30:00Z"}]
        self.assertTrue(self.run_once(prs))
        self.assertEqual(sorted(self.read), [20, 21])
        self.assertEqual(self.listed(), ([], [20, 21]))

    def test_a_record_with_a_failed_read_is_read_again_by_a_quiet_pass(self):
        prs = [twq.pr(7)]
        self.failing = True
        self.assertTrue(self.run_once(prs))
        self.assertIs(self.st.watch()["open_issues"]["whole"], False)
        self.assertEqual(self.listed(), ([20, 21], []), "unknown: none hidden")
        self.failing, self.read = False, []
        self.assertFalse(self.run_once(prs), "a quiet pass")
        self.assertEqual(sorted(self.read), [20, 21])
        self.assertEqual(self.listed(), ([21], [20]))
        self.read.clear()
        self.assertFalse(self.run_once(prs))
        self.assertEqual(self.read, [], "whole now: kept")

    def full_then_quiet(self, between):
        """A full sweep, then ``between()``, then a quiet pass: the issues the quiet pass read."""
        prs = [twq.pr(7)]
        self.assertTrue(self.run_once(prs), "a full sweep")
        between()
        self.read.clear()
        self.assertFalse(self.run_once(prs), "a quiet pass")
        return sorted(self.read)

    def test_an_issue_with_no_node_is_read_again_by_a_quiet_pass(self):
        # Review of #3356, F1: an issue the query answered no node for is unknown, so the record
        # is not whole; once it reads closed, the next quiet pass sees it.
        self.issues[20] = None

        def closes():
            self.assertIs(self.st.watch()["open_issues"]["whole"], False, "#20 was unknown")
            self.assertFalse(open_issues.unchanged(self.loop, self.st.watch()))
            self.issues[20] = "closed"
        self.assertEqual(self.full_then_quiet(closes), [20, 21])
        self.assertEqual(self.listed(), ([21], [20]))

    def test_an_unreadable_ledger_is_not_a_whole_record(self):
        # F2: a ledger the full sweep could not read is no issue runs checked, not none to check.
        from diaktoros.run_supervisor import views
        failing = mock.patch.object(views, "attention_view", side_effect=OSError("locked"))
        failing.start()
        self.addCleanup(mock.patch.stopall)

        def recovers():
            record = self.st.watch()["open_issues"]
            self.assertEqual((record["whole"], record["checked"]), (False, []), "not whole")
            failing.stop()
            self.assertFalse(open_issues.unchanged(self.loop, self.st.watch()))
        self.assertEqual(self.full_then_quiet(recovers), [20, 21])
        self.assertEqual(self.listed(), ([21], [20]))

    def test_a_run_the_record_did_not_check_is_read_by_a_quiet_pass(self):
        # F3: a new run on an issue already closed, with no issue activity to show it.
        self.issues[22] = "closed"

        def added():
            record = self.st.watch()["open_issues"]
            self.assertEqual((record["whole"], record["checked"]), (True, [20, 21]))
            self.assertTrue(open_issues.unchanged(self.loop, self.st.watch()), "before the run")
            self.run_row(22, "issue_fixer", "failed")
            self.assertFalse(open_issues.unchanged(self.loop, self.st.watch()), "after it")
        self.assertEqual(self.full_then_quiet(added), [20, 21, 22])
        self.assertEqual(self.listed(), ([21], [20, 22]))

    def test_only_a_whole_record_from_the_last_full_sweep_on_with_triage_stands(self):
        now = time.time()
        whole = {"at": now, "closed": [20], "next": 0, "until": 0, "whole": True,
                 "checked": [20, 21]}
        quiet = {"at": now, "print": "x"}
        self.assertTrue(open_issues.unchanged(self.loop, {"open_issues": whole, "quiet": quiet}))
        for what, watch in (
                ("no full sweep", {"open_issues": whole}),
                ("older than it", {"open_issues": {**whole, "at": now - 1}, "quiet": quiet}),
                ("a record from before #3346", {"open_issues": {k: v for k, v in whole.items()
                                                                if k != "whole"}, "quiet": quiet}),
                ("not whole", {"open_issues": {**whole, "whole": False}, "quiet": quiet}),
                ("a pass is on", {"open_issues": {**whole, "next": 5, "until": 9}, "quiet": quiet}),
                ("malformed", {"open_issues": {**whole, "closed": ["20"]}, "quiet": quiet}),
                ("a run it did not check", {"open_issues": {**whole, "checked": [20]},
                                            "quiet": quiet}),
                ("no checked list", {"open_issues": {k: v for k, v in whole.items()
                                                     if k != "checked"}, "quiet": quiet}),
                ("a run newer than it", {"open_issues": {**whole, "at": now - 200},
                                         "quiet": {**quiet, "at": now - 200}})):
            with self.subTest(what):
                self.assertFalse(open_issues.unchanged(self.loop, watch))
        with mock.patch.object(config, "triage_enabled", return_value=False):
            self.assertFalse(open_issues.unchanged(self.loop, {"open_issues": whole,
                                                               "quiet": quiet}))


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed fixture's runs stay in their modules."""
    suite = unittest.TestSuite()
    for name in sorted(vars(QuietRecord)):
        if name.startswith("test_"):
            suite.addTest(QuietRecord(name))
    return suite


if __name__ == "__main__":
    unittest.main()
