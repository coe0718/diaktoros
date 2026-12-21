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

    def record(self, prs=(), closed=(), age=0, closed_age=0, raw=None):
        """Save a listing of ``prs`` and an issue record reading ``closed`` closed, ``age``
        seconds ago (each issue ``closed_age`` before that), or ``raw``; the fresh listing."""
        st = state_mod.state_for(self.loop)
        watch = st.watch()
        now = time.time()
        watch["open_prs"] = {"at": now, "numbers": list(prs)}
        watch["open_issues"] = raw if raw is not None else {
            "at": now - age, "closed": [[n, now - age - closed_age] for n in sorted(closed)],
            "tried": []}
        st.watch_save(watch)
        return views.fresh_listing(views.open_listing(self.loop))

    def rows(self):
        """(live, history, unknown) as Python splits them; the SQL pre-cap filter agrees."""
        live, history, unknown = views.split_history(
            views.read_only_view(self.db, REPO, None), self.loop)
        listing = views.fresh_listing(views.open_listing(self.loop))
        if listing is not None:
            kept = views.read_only_view(self.db, REPO, None, listing=listing)
            gone = views.read_only_view(self.db, REPO, None, listing=listing, closed=True)
            self.assertEqual(sorted(r["id"] for r in kept), sorted(r["id"] for r in live))
            self.assertEqual(sorted(r["id"] for r in gone), sorted(r["id"] for r in history))
        return live, history, unknown

    def test_a_failed_issue_run_on_a_closed_issue_is_history(self):
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        self.run_row(21, "triage", "failed", "turn exited with status 3")
        self.run_row(22, "issue_fixer", "failed", "turn exited with status 3")
        self.run_row(23, "issue_fixer", "uncertain", "worker lost")      # closed, but uncertain
        self.run_row(24, "issue_fixer", "failed", "turn exited with status 3")  # not checked
        self.record(closed=[20, 21, 23])
        live, history, unknown = self.rows()
        self.assertEqual(sorted(r["pr"] for r in history), [20, 21])
        self.assertEqual(sorted(r["pr"] for r in live), [22, 23, 24])
        self.assertFalse(unknown)
        _rows, text = self.printed()
        self.assertIn("turn(s) on closed PRs or issues, history (#20, #21)", text)
        _rows, text = self.printed(20)
        self.assertIn("issue #20 is not open (merged or closed): history", text)

    def test_a_stale_missing_or_malformed_record_hides_nothing(self):
        now = time.time()                 # created before even the oldest read below
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3",
                     created=now - 2 * views.ISSUE_TRUST_S)

        def damaged(*extra):              # issue 20 well recorded closed, beside ``extra``
            return {"raw": {"at": now, "closed": [[20, now], *extra], "tried": []}}
        for name, kw in (("stale", {"closed": [20], "age": views.WATCH_INTERVAL_S + 60}),
                         ("read too long ago", {"closed": [20],
                                                "closed_age": views.ISSUE_TRUST_S + 60}),
                         ("missing", {"raw": {}}),
                         ("no closed list", {"raw": {"at": now, "tried": []}}),
                         ("a bool time", {"raw": {"at": True, "closed": [[20, now]]}}),
                         ("a string number", damaged(["1", now])),       # #3307 review, F3
                         ("a short pair", damaged([1])),
                         ("a long pair", damaged([1, now, now])),
                         ("a bool number", damaged([True, now])),
                         ("a string time", damaged([1, "now"])),
                         ("a bool time in a pair", damaged([1, True])),
                         ("an infinite time", damaged([1, float("inf")])),
                         ("not a pair", damaged({"1": now}))):
            with self.subTest(name):
                self.record(**kw)
                live, history, _unknown = self.rows()
                self.assertEqual(([r["pr"] for r in live], history), ([20], []))
        self.record(raw=damaged()["raw"])
        self.assertEqual([r["pr"] for r in self.rows()[1]], [20], "the control: well formed")

    def test_a_run_created_after_the_record_stays(self):
        listing = self.record(closed=[20])
        self.run_row(20, "issue_fixer", "failed", created=listing["issues"]["closed"][20] + 5)
        live, history, _unknown = self.rows()
        self.assertEqual(([r["pr"] for r in live], history), ([20], []))

    def test_an_open_issue_does_not_keep_a_closed_pr_run_with_its_number(self):
        self.run_row(20, "reviewer", "failed", "conflict")
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        self.record(prs=[])
        live, history, _unknown = self.rows()
        self.assertEqual([r["seat"] for r in history], ["reviewer"])
        self.assertEqual([r["seat"] for r in live], ["issue_fixer"])

    def test_closed_sql_and_closed_history_agree_with_an_issue_record(self):
        at = self.clock + 1000
        listing = {"at": at, "numbers": set(),
                   "issues": {"at": at + 3, "closed": {}}}
        number = 0
        for state, seat, standing, when in itertools.product(
                ("failed", "uncertain"),
                ("fixer", "reviewer", "issue_fixer", "triage"), ("open", "closed", "unchecked"),
                (at - 10, at + 1, at + 10)):
            number += 1
            issue = seat in ("issue_fixer", "triage")
            if issue and standing == "closed":
                listing["issues"]["closed"][number] = at + 3
            if standing == "open" and not issue:
                listing["numbers"].add(number)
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
        self.assertFalse(any(r["pr"] not in listing["issues"]["closed"]
                             for r in everything if r["id"] in python
                             and r["seat"] in ("issue_fixer", "triage")))
        self.assertNotIn(("issue_fixer", at + 10), judged, "created after its issue was read")

    # -- the watchdog's check --------------------------------------------------------------------

    def check(self, states, watch=None, at=50.0):
        """``open_issues.record`` into ``watch`` with each issue's read answering ``states[n]``
        (a state, or None for a failed read); returns (the record, the issues read in order)."""
        read = []

        def fetch(loop, path, **kw):
            read.append(int(path.rsplit("/", 1)[1]))
            state = states.get(read[-1])
            return ({"state": state}, "") if state else (None, "HTTP 502")
        watch = {} if watch is None else watch
        with mock.patch.object(gh, "fetch", side_effect=fetch), \
                mock.patch.object(config, "host_path", return_value=self.db):
            open_issues.record(self.loop, watch, at)
        return watch["open_issues"], read

    def test_the_check_reads_only_listed_issue_runs_issues(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "triage", "waiting", "held: ci")
        self.run_row(22, "issue_fixer", "uncertain", "worker lost")      # never hidden: not read
        self.run_row(23, "reviewer", "failed", "conflict")               # a PR: not read
        self.run_row(30, "issue_fixer", "failed", "x")                   # its read fails
        record, read = self.check({20: "closed", 21: "open", 30: None})
        self.assertEqual(record, {"at": 50.0, "closed": [[20, 50.0]],
                                  "tried": [[20, 50.0], [21, 50.0], [30, 50.0]]})
        self.assertEqual(read, [30, 21, 20], "the newest runs' first")

    def test_no_issue_run_reads_nothing(self):
        record, read = self.check({})
        self.assertEqual((record, read), ({"at": 50.0, "closed": [], "tried": []}, []))

    def test_every_closed_issue_is_read_in_its_turn(self):
        # #3307 review, F1: closed issues' runs stay in the ledger, so the newest ones must not
        # take every sweep's reads: one past the bound is read on the next sweep, and a closed
        # issue keeps being read again (it may reopen), in turn.
        for number in range(1, open_issues.MAX_CHECKED + 2):
            self.run_row(number, "issue_fixer", "failed", "x")
        everyone = range(1, open_issues.MAX_CHECKED + 2)
        watch = {}
        record, read = self.check(dict.fromkeys(everyone, "closed"), watch, at=50.0)
        self.assertEqual(read, list(everyone)[:0:-1], "the newest first, to the bound")
        self.assertNotIn(1, dict(map(tuple, record["closed"])))
        record, read = self.check(dict.fromkeys(everyone, "closed"), watch, at=60.0)
        self.assertEqual(read[0], 1, "never read before: first")
        self.assertEqual(len(read), open_issues.MAX_CHECKED)
        self.assertEqual(sorted(dict(map(tuple, record["closed"]))), list(everyone))
        self.check({}, watch, at=70.0)
        self.assertEqual(dict(map(tuple, watch["open_issues"]["tried"]))[1], 60.0,
                         "read last sweep, so it waits while the one left over is read")

    def test_a_failing_read_goes_to_the_back(self):
        for number in (1, 2, 3):
            self.run_row(number, "issue_fixer", "failed", "x")
        watch = {}
        with mock.patch.object(open_issues, "MAX_CHECKED", 2):
            _record, first = self.check({1: "closed", 2: "closed", 3: None}, watch, at=50.0)
            _record, second = self.check({1: "closed", 2: "closed", 3: None}, watch, at=60.0)
        self.assertEqual((first, second), ([3, 2], [1, 3]), "issue 1 is not starved by 3")

    def test_a_reopened_issue_is_open_at_once_and_a_failed_read_keeps_the_last(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "issue_fixer", "failed", "x")
        watch = {}
        self.check({20: "closed", 21: "closed"}, watch, at=50.0)
        record, _read = self.check({20: "open", 21: None}, watch, at=60.0)
        self.assertEqual(record["closed"], [[21, 50.0]], "21 as last read, from its own time")

    def test_an_issue_no_longer_listed_leaves_the_record(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        watch = {"open_issues": {"at": 1.0, "closed": [[20, 1.0], [99, 1.0]],
                                 "tried": [[20, 1.0], [99, 1.0], ["junk", 1.0]]}}
        record, _read = self.check({20: "closed"}, watch)
        self.assertEqual(record, {"at": 50.0, "closed": [[20, 50.0]], "tried": [[20, 50.0]]})

    def test_an_unreadable_ledger_checks_nothing(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        Path(self.db).write_bytes(b"not a database" * 100)
        record, read = self.check({20: "closed"})
        self.assertEqual((record["closed"], read), ([], []))

    # -- its budget (#3307 review, F2) -------------------------------------------------------------

    def test_the_reads_run_on_their_own_budget_and_stop_at_its_end(self):
        for number in (1, 2, 3, 4):
            self.run_row(number, "issue_fixer", "failed", "x")
        seen = []

        def slow(loop, path, **kw):       # the real per-call budget check, then a slow answer
            gh._budgeted("GET", path)
            seen.append(gh.remaining())
            time.sleep(0.2)
            return {"state": "closed"}, ""
        watch = {}
        gh.begin_gate(time.monotonic() + 600)
        self.addCleanup(gh.end_gate)
        with mock.patch.object(gh, "fetch", side_effect=slow), \
                mock.patch.object(config, "host_path", return_value=self.db), \
                mock.patch.object(open_issues, "CHECK_S", 0.5), \
                mock.patch.object(open_issues, "MIN_ROOM_S", 0.1):
            open_issues.record(self.loop, watch, 50.0)
        self.assertLessEqual(len(seen), 3, "stopped at the check's own end")
        self.assertTrue(seen and all(left <= 0.5 for left in seen), seen)
        self.assertGreater(gh.remaining(), 590, "the sweep's own budget is its own again")
        self.assertEqual(gh.failed_calls(), [], "none of its failures are the sweep's")
        self.assertEqual(len(watch["open_issues"]["closed"]), len(seen), "what it read is kept")

    def test_a_sweep_short_of_time_reads_none_and_records_what_it_had(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        watch = {"open_issues": {"at": 1.0, "closed": [[20, 1.0]], "tried": [[20, 1.0]]}}
        gh.begin_gate(time.monotonic() + open_issues.RESERVE_S + 1)
        self.addCleanup(gh.end_gate)
        record, read = self.check({20: "open"}, watch)
        self.assertEqual((read, record["closed"]), ([], [[20, 1.0]]))

    def test_anything_a_read_raises_ends_the_reads_never_the_sweep(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "issue_fixer", "failed", "x")
        for raised in (gh.GateBudgetExceeded("slow"), RuntimeError("bug")):
            with self.subTest(type(raised).__name__):
                answers = iter([({"state": "closed"}, ""), raised])

                def fetch(loop, path, answers=answers, **kw):
                    answer = next(answers)
                    if isinstance(answer, BaseException):
                        raise answer
                    return answer
                watch = {}
                with mock.patch.object(gh, "fetch", side_effect=fetch), \
                        mock.patch.object(config, "host_path", return_value=self.db):
                    open_issues.record(self.loop, watch, 50.0)
                self.assertEqual(watch["open_issues"]["closed"], [[21, 50.0]])


class NoNumber(unittest.TestCase):
    def test_a_run_with_no_number_is_never_closed_as_in_sql(self):
        # SQL's ``NULL NOT IN (...)`` is not true, so ``closed_history`` must not say closed.
        listing = {"at": 10.0, "numbers": set(),
                   "issues": {"at": 10.0, "closed": {None: 10.0}}}
        for seat in ("fixer", "issue_fixer"):
            with self.subTest(seat=seat):
                self.assertFalse(views.closed_history(
                    {"state": "failed", "seat": seat, "pr": None, "created": 1.0}, listing))


if __name__ == "__main__":
    unittest.main()
