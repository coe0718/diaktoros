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

    def test_only_a_whole_record_from_the_last_full_sweep_on_with_triage_stands(self):
        whole = {"at": 100.0, "closed": [20], "next": 0, "until": 0, "whole": True}
        quiet = {"at": 100.0, "print": "x"}
        self.assertTrue(open_issues.unchanged(self.loop, {"open_issues": whole, "quiet": quiet}))
        for what, watch in (
                ("no full sweep", {"open_issues": whole}),
                ("older than it", {"open_issues": {**whole, "at": 99.0}, "quiet": quiet}),
                ("a record from before #3346", {"open_issues": {k: v for k, v in whole.items()
                                                                if k != "whole"}, "quiet": quiet}),
                ("not whole", {"open_issues": {**whole, "whole": False}, "quiet": quiet}),
                ("a pass is on", {"open_issues": {**whole, "next": 5, "until": 9}, "quiet": quiet}),
                ("malformed", {"open_issues": {**whole, "closed": ["20"]}, "quiet": quiet})):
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
