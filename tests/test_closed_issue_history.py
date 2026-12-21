"""#2709: runs on closed issues leave ledger:attention, status, explain and the Desktop.

The issue seats' runs (``triage``, ``issue_fixer``) are keyed by issue number, so the watchdog
checks the issues of the listed issue runs and records ``open_issues`` next to ``open_prs``; the
views judge those runs by it. An issue not checked, or a stale or missing record, hides nothing;
an uncertain run, or one created after the record, always stays.

The ledger and the loop's watch state live in a temporary HERMES_HOME; GitHub is faked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import itertools
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ledger_closed_rows as closed_rows  # noqa: E402

from diaktoros import config, gh, open_issues  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.run_supervisor import views  # noqa: E402


REPO = closed_rows.REPO


class ClosedIssueRuns(unittest.TestCase):
    # The fixture only: LedgerClosedRows's own tests run in their module, not again here.
    setUp = closed_rows.LedgerClosedRows.setUp
    run_row = closed_rows.LedgerClosedRows.run_row
    printed = closed_rows.LedgerClosedRows.printed

    def record(self, prs=(), open_=(), closed=(), age=0, raw=None):
        st = state_mod.state_for(self.loop)
        watch = st.watch()
        watch["open_prs"] = {"at": time.time(), "numbers": list(prs)}
        watch["open_issues"] = raw if raw is not None else {
            "at": time.time() - age, "checked": sorted({*open_, *closed}), "numbers": list(open_)}
        st.watch_save(watch)
        return views.fresh_listing(views.open_listing(self.loop))

    def rows(self):
        return views.split_history(views.read_only_view(self.db, REPO, None), self.loop)

    def test_a_failed_issue_run_on_a_closed_issue_is_history(self):
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        self.run_row(21, "triage", "failed", "turn exited with status 3")
        self.run_row(22, "issue_fixer", "failed", "turn exited with status 3")
        self.run_row(23, "issue_fixer", "uncertain", "worker lost")      # closed, but uncertain
        self.run_row(24, "issue_fixer", "failed", "turn exited with status 3")  # not checked
        self.record(open_=[22], closed=[20, 21, 23])
        live, history, unknown = self.rows()
        self.assertEqual(sorted(r["pr"] for r in history), [20, 21])
        self.assertEqual(sorted(r["pr"] for r in live), [22, 23, 24])
        self.assertFalse(unknown)
        _rows, text = self.printed()
        self.assertIn("turn(s) on closed PRs or issues, history (#20, #21)", text)
        _rows, text = self.printed(20)
        self.assertIn("issue #20 is not open (merged or closed): history", text)

    def test_a_stale_missing_or_malformed_record_hides_nothing(self):
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        for name, kw in (("stale", {"closed": [20], "age": views.WATCH_INTERVAL_S + 60}),
                         ("missing", {"raw": {}}),
                         ("no checked list", {"raw": {"at": time.time(), "numbers": []}})):
            with self.subTest(name):
                self.record(**kw)
                live, history, _unknown = self.rows()
                self.assertEqual(([r["pr"] for r in live], history), ([20], []))

    def test_a_run_created_after_the_record_stays(self):
        listing = self.record(closed=[20])
        self.run_row(20, "issue_fixer", "failed", created=listing["issues"]["at"] + 5)
        live, history, _unknown = self.rows()
        self.assertEqual(([r["pr"] for r in live], history), ([20], []))

    def test_an_open_issue_does_not_keep_a_closed_pr_run_with_its_number(self):
        self.run_row(20, "reviewer", "failed", "conflict")
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        self.record(prs=[], open_=[20])
        live, history, _unknown = self.rows()
        self.assertEqual([r["seat"] for r in history], ["reviewer"])
        self.assertEqual([r["seat"] for r in live], ["issue_fixer"])

    def test_closed_sql_and_closed_history_agree_with_an_issue_record(self):
        at = self.clock + 1000
        listing = {"at": at, "numbers": set(),
                   "issues": {"at": at + 3, "checked": set(), "numbers": set()}}
        number = 0
        for state, seat, standing, when in itertools.product(
                ("failed", "uncertain"),
                ("fixer", "reviewer", "issue_fixer", "triage"), ("open", "closed", "unchecked"),
                (at - 10, at + 1, at + 10)):
            number += 1
            issue = seat in ("issue_fixer", "triage")
            if issue and standing != "unchecked":
                listing["issues"]["checked"].add(number)
            if standing == "open":
                (listing["issues"]["numbers"] if issue else listing["numbers"]).add(number)
            self.run_row(number, seat, state, "held: ci", created=when)
        with self.sup._connect() as con:
            everything = views.runs_view(con, REPO)
            kept = views.runs_view(con, REPO, listing=listing)
            closed = views.runs_view(con, REPO, listing=listing, closed=True)
        python = {r["id"] for r in everything if views.closed_history(r, listing)}
        self.assertEqual(len(everything), number, "under runs_view's cap, or the sets differ")
        self.assertEqual({r["id"] for r in closed}, python)
        self.assertEqual({r["id"] for r in kept}, {r["id"] for r in everything} - python)
        # Issue rows are judged by the issue record's own time: created at +1 is closed for an
        # issue (checked at +3) and kept for a PR (listed at +0); an unchecked issue never is.
        judged = {(r["seat"], r["created"]) for r in everything if r["id"] in python}
        self.assertIn(("issue_fixer", at + 1), judged)
        self.assertNotIn(("fixer", at + 1), judged)
        self.assertFalse(any(r["pr"] not in listing["issues"]["checked"]
                             for r in everything if r["id"] in python
                             and r["seat"] in ("issue_fixer", "triage")))

    # -- the watchdog's check --------------------------------------------------------------------

    def check(self, states):
        """``open_issues.record`` with each issue's read answering ``states[n]`` (a state, or
        None for a failed read); returns (the record, the paths read)."""
        paths = []

        def fetch(loop, path, **kw):
            paths.append(path)
            state = states.get(int(path.rsplit("/", 1)[1]))
            return ({"state": state}, "") if state else (None, "HTTP 502")
        watch = {}
        with mock.patch.object(gh, "fetch", side_effect=fetch), \
                mock.patch.object(config, "host_path", return_value=self.db):
            open_issues.record(self.loop, watch, 50.0)
        return watch["open_issues"], paths

    def test_the_check_reads_only_listed_issue_runs_issues(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "triage", "waiting", "held: ci")
        self.run_row(22, "issue_fixer", "uncertain", "worker lost")      # never hidden: not read
        self.run_row(23, "reviewer", "failed", "conflict")               # a PR: not read
        self.run_row(30, "issue_fixer", "failed", "x")                   # its read fails
        record, paths = self.check({20: "closed", 21: "open", 30: None})
        self.assertEqual(record, {"at": 50.0, "checked": [20, 21], "numbers": [21]})
        self.assertEqual(sorted(paths), [f"/repos/{REPO}/issues/{n}" for n in (20, 21, 30)])

    def test_no_issue_run_reads_nothing_and_the_bound_keeps_the_newest(self):
        record, paths = self.check({})
        self.assertEqual((record, paths), ({"at": 50.0, "checked": [], "numbers": []}, []))
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "issue_fixer", "failed", "x")
        with mock.patch.object(open_issues, "MAX_CHECKED", 1):
            record, paths = self.check({20: "closed", 21: "closed"})
        self.assertEqual((record["checked"], paths), ([21], [f"/repos/{REPO}/issues/21"]))

    def test_an_unreadable_ledger_checks_nothing(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        Path(self.db).write_bytes(b"not a database" * 100)
        record, paths = self.check({20: "closed"})
        self.assertEqual((record["checked"], paths), ([], []))


class NoNumber(unittest.TestCase):
    def test_a_run_with_no_number_is_never_closed_as_in_sql(self):
        # SQL's ``NULL NOT IN (...)`` is not true, so ``closed_history`` must not say closed.
        listing = {"at": 10.0, "numbers": set(),
                   "issues": {"at": 10.0, "checked": {None}, "numbers": set()}}
        for seat in ("fixer", "issue_fixer"):
            with self.subTest(seat=seat):
                self.assertFalse(views.closed_history(
                    {"state": "failed", "seat": seat, "pr": None, "created": 1.0}, listing))


class SweepPaths(unittest.TestCase):
    def test_both_sweep_paths_record_it(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        import watchdog
        src = Path(watchdog.__file__).read_text()
        self.assertEqual(src.count("open_issues.record(loop, c.watch, c.now)"), 2,
                         "the quiet pass and the full sweep")


if __name__ == "__main__":
    unittest.main()
