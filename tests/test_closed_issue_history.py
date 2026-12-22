"""#2709: runs on closed issues leave ledger:attention, status, explain and the Desktop.

The issue seats' runs (``triage``, ``issue_fixer``) are keyed by issue number, so the watchdog
checks the issues of the listed issue runs and records ``open_issues`` next to ``open_prs``; the
views judge those runs by it. An issue not checked, or a stale or missing record, hides nothing;
an uncertain run, or one created after the record, always stays.

The ledger and the loop's watch state live in a temporary HERMES_HOME; GitHub is faked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import itertools
import re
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

    def record(self, prs=(), closed=(), age=0, raw=None):
        """Save a listing of ``prs`` and an issue record reading ``closed`` closed, ``age``
        seconds ago, or ``raw``; the fresh listing."""
        st = state_mod.state_for(self.loop)
        watch = st.watch()
        now = time.time()
        watch["open_prs"] = {"at": now, "numbers": list(prs)}
        watch["open_issues"] = raw if raw is not None else {
            "at": now - age, "closed": sorted(closed), "next": 0,
            "until": 0}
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
        self.run_row(20, "issue_fixer", "failed", "turn exited with status 3")
        now = time.time()

        def damaged(closed=(20,), **more):    # issue 20 recorded closed, beside the damage
            return {"raw": {"at": now, "closed": list(closed), "next": 0, "until": 0,
                            **more}}
        for name, kw in (("stale", {"closed": [20], "age": views.WATCH_INTERVAL_S + 60}),
                         ("missing", {"raw": {}}),
                         ("no closed list", {"raw": {"at": now, "next": 0, "until": 0}}),
                         ("closed not a list", {"raw": {"at": now, "closed": {"20": now},
                                                        "next": 0, "until": 0}}),
                         ("a bool time", damaged(at=True)),
                         ("an infinite time", damaged(at=float("inf"))),
                         ("a string number", damaged([20, "1"])),        # #3307 review, F3
                         ("a bool number", damaged([20, True])),
                         ("a float number", damaged([20, 1.0])),
                         ("a zero number", damaged([20, 0])),
                         ("a pair, as round 2 wrote", damaged([[20, now]])),
                         ("no cursor", {"raw": {"at": now, "closed": [20], "until": 0}}),
                         ("a string cursor", damaged(next="20")),        # round 2, F3
                         ("a bool cursor", damaged(next=True)),
                         ("a negative cursor", damaged(next=-1)),
                         ("no pass end", {"raw": {"at": now, "closed": [20], "next": 0}}),
                         ("a string pass end", damaged(until="20"))):
            with self.subTest(name):
                self.record(**kw)
                live, history, _unknown = self.rows()
                self.assertEqual(([r["pr"] for r in live], history), ([20], []))
        self.record(**damaged())
        self.assertEqual([r["pr"] for r in self.rows()[1]], [20], "the control: well formed")

    def test_a_run_created_after_the_record_stays(self):
        listing = self.record(closed=[20])
        self.run_row(20, "issue_fixer", "failed", created=listing["issues"]["at"] + 5)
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
                   "issues": {"at": at + 3, "closed": set()}}
        number = 0
        for state, seat, standing, when in itertools.product(
                ("failed", "uncertain"),
                ("fixer", "reviewer", "issue_fixer", "triage"), ("open", "closed", "unchecked"),
                (at - 10, at + 1, at + 10)):
            number += 1
            issue = seat in ("issue_fixer", "triage")
            if issue and standing == "closed":
                listing["issues"]["closed"].add(number)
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
        """``open_issues.record`` into ``watch`` with GitHub answering each issue ``states[n]``
        ('open' or 'closed'; None: no node for it); returns (the record, the issues each query
        read). A query reading an issue in ``self.failing`` fails whole."""
        queries = []

        def fetch(loop, path, method="GET", body=None, login=None):
            self.assertEqual((path, method, login), ("/graphql", "POST", "reader"))
            self.assertEqual(body["variables"], {"owner": "acme", "name": "widgets"})
            asked = [int(n) for n in re.findall(r"i(\d+): issue\(number: \1\)", body["query"])]
            queries.append(asked)
            if set(asked) & getattr(self, "failing", set()):
                return None, "HTTP 502"
            nodes = {f"i{n}": ({"state": states[n].upper()} if states.get(n) else None)
                     for n in asked}
            return {"data": {"repository": nodes}}, ""
        watch = {} if watch is None else watch
        with mock.patch.object(gh, "fetch", side_effect=fetch), \
                mock.patch.object(config, "host_path", return_value=self.db):
            open_issues.record(self.loop, watch, at)
        return watch["open_issues"], queries

    def test_the_check_reads_only_listed_issue_runs_issues(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "triage", "waiting", "held: ci")
        self.run_row(22, "issue_fixer", "uncertain", "worker lost")      # never hidden: not read
        self.run_row(23, "reviewer", "failed", "conflict")               # a PR: not read
        self.run_row(30, "issue_fixer", "failed", "x")                   # no node for it
        record, queries = self.check({20: "closed", 21: "open", 30: None})
        # No node for #30: unknown, so not whole (review of #3356, F1).
        self.assertEqual(record, {"at": 50.0, "closed": [20], "next": 0, "until": 0,
                                  "whole": False, "checked": [20, 21, 30]})
        self.assertEqual(queries, [[20, 21, 30]], "one query")

    def test_no_issue_run_reads_nothing(self):
        record, queries = self.check({})
        self.assertEqual((record, queries), ({"at": 50.0, "closed": [], "next": 0,
                                              "until": 0, "whole": True, "checked": []}, []))

    def test_every_listed_issue_is_read_every_sweep_up_to_the_bound(self):
        # Round 2, F1: a closed issue's run leaves the views on the NEXT sweep, past one batch.
        everyone = range(1, open_issues.BATCH + 52)
        for number in everyone:
            self.run_row(number, "issue_fixer", "failed", "x")
        watch = {}
        for at in (50.0, 60.0):
            record, queries = self.check(dict.fromkeys(everyone, "closed"), watch, at)
            self.assertEqual([len(q) for q in queries], [open_issues.BATCH, 51])
            self.assertEqual(record, {"at": at, "closed": list(everyone), "next": 0,
                                      "until": 0, "whole": True, "checked": list(everyone)})
        self.assertGreaterEqual(open_issues.BATCH * open_issues.MAX_BATCHES, 1000)

    def test_past_the_bound_every_issue_is_read_in_turn_however_many_arrive(self):
        # Round 2, F1: 60 listed, 50 read a sweep, 40 new issue runs every sweep. Read newest
        # first, issues 1-10 would wait forever; in number order from the cursor, each is read.
        watch, last, read_when = {}, 0, {}
        with mock.patch.object(open_issues, "BATCH", 25), \
                mock.patch.object(open_issues, "MAX_BATCHES", 2):
            for sweep in range(6):
                arriving = 60 if sweep == 0 else 40
                for number in range(last + 1, last + arriving + 1):
                    self.run_row(number, "issue_fixer", "failed", "x")
                last += arriving
                _record, queries = self.check({}, watch, at=50.0 + sweep)
                self.assertEqual(sum(map(len, queries)), 50, "the bound")
                for number in sum(queries, []):
                    read_when.setdefault(number, sweep)
        self.assertEqual([n for n in range(1, 61) if read_when.get(n, 99) > 2], [],
                         "the first 60 all read within three sweeps")
        self.assertEqual(read_when[1], 0)

    def test_an_issue_already_read_gets_another_turn_however_many_arrive(self):
        # Round 4, F1: as many arrive every sweep as one reads, all numbered higher. A cursor
        # that only moves on never comes back to issue 1; a pass ends where it began listing.
        watch, last, reads = {}, 0, {}
        with mock.patch.object(open_issues, "BATCH", 5), \
                mock.patch.object(open_issues, "MAX_BATCHES", 2):
            for sweep in range(16):
                arriving = 11 if sweep == 0 else 10
                for number in range(last + 1, last + arriving + 1):
                    self.run_row(number, "issue_fixer", "failed", "x")
                last += arriving
                record, queries = self.check({1: "closed"}, watch, at=50.0 + sweep)
                turn = sum(queries, [])
                self.assertEqual((len(turn), len(set(turn))), (10, 10), "the bound, no issue twice")
                self.assertEqual(1 in record["closed"], 1 in turn)
                for number in turn:
                    reads.setdefault(number, []).append(sweep)
        self.assertEqual(reads[1], [0, 1, 3, 7, 15], "a turn in every pass")
        self.assertEqual([n for n in range(1, 12) if len(reads.get(n, [])) < 3], [])

    def test_a_pass_reads_every_issue_once_before_any_a_second_time(self):
        for number in range(1, 26):
            self.run_row(number, "issue_fixer", "failed", "x")
        watch, order = {}, []
        with mock.patch.object(open_issues, "BATCH", 5), \
                mock.patch.object(open_issues, "MAX_BATCHES", 2):
            for sweep in range(5):                                   # 50 reads: two passes
                order += sum(self.check({}, watch, at=50.0 + sweep)[1], [])
        self.assertEqual(order, [*range(1, 26)] * 2)

    def test_a_failed_read_is_unknown_not_what_was_last_read(self):
        # Round 2, F5: a reopened issue whose next read fails is no longer called closed.
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "issue_fixer", "failed", "x")
        watch = {}
        self.check({20: "closed", 21: "closed"}, watch, at=50.0)
        self.failing = {20}
        record, _queries = self.check({20: "closed", 21: "closed"}, watch, at=60.0)
        self.assertEqual(record["closed"], [], "the whole query failed: both unknown")
        self.failing = set()
        record, _queries = self.check({20: None, 21: "open"}, watch, at=70.0)
        self.assertEqual(record["closed"], [], "no node, or reopened: not closed")

    def test_a_failed_read_after_a_closed_one_shows_the_run_in_both_views(self):
        self.run_row(20, "issue_fixer", "failed", "x", created=time.time() - 50)
        for failing, live in ((set(), []), ({20}, [20])):
            self.failing = failing
            watch = state_mod.state_for(self.loop).watch()
            self.check({20: "closed"}, watch, at=time.time())
            self.record(raw=watch["open_issues"])
            self.assertEqual([r["pr"] for r in self.rows()[0]], live)   # rows(): SQL agrees

    def test_a_damaged_record_is_never_carried_into_the_next(self):
        # Round 2, F3: nothing but the cursor is reused, and a damaged cursor starts over.
        self.run_row(20, "issue_fixer", "failed", "x")
        self.failing = {20}
        for old in ({"at": 1.0, "closed": [20, "1"], "next": 0},
                    {"at": 1.0, "closed": [[20, 1.0]], "tried": [[20, 1.0]]},
                    {"at": 1.0, "closed": [20], "next": "junk", "until": 0},
                    {"at": 1.0, "closed": [20], "next": 20, "until": None}, "junk"):
            with self.subTest(old=old):
                record, queries = self.check({20: "closed"}, {"open_issues": old}, at=60.0)
                self.assertEqual((record, queries),
                                 ({"at": 60.0, "closed": [], "next": 0, "until": 0,
                                   "whole": False, "checked": [20]}, [[20]]))

    def test_an_unreadable_ledger_checks_nothing(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        Path(self.db).write_bytes(b"not a database" * 100)
        record, queries = self.check({20: "closed"})
        self.assertEqual((record["closed"], queries), ([], []))

    # -- its budget (#3307 review, F2) -------------------------------------------------------------

    def test_the_reads_run_on_their_own_budget_and_stop_at_its_end(self):
        for number in range(1, 9):
            self.run_row(number, "issue_fixer", "failed", "x")
        seen = []

        def slow(loop, path, method="GET", body=None, login=None):
            gh._budgeted(method, path)    # the real per-call budget check, then a slow answer
            seen.append(gh.remaining())
            time.sleep(0.2)
            asked = re.findall(r"i(\d+):", body["query"])
            return {"data": {"repository": {f"i{n}": {"state": "CLOSED"} for n in asked}}}, ""
        watch = {}
        gh.begin_gate(time.monotonic() + 600)
        self.addCleanup(gh.end_gate)
        with mock.patch.object(gh, "fetch", side_effect=slow), \
                mock.patch.object(config, "host_path", return_value=self.db), \
                mock.patch.object(open_issues, "BATCH", 2), \
                mock.patch.object(open_issues, "CHECK_S", 0.5), \
                mock.patch.object(open_issues, "MIN_ROOM_S", 0.1):
            open_issues.record(self.loop, watch, 50.0)
        self.assertLessEqual(len(seen), 3, "stopped at the check's own end")
        self.assertTrue(seen and all(left <= 0.5 for left in seen), seen)
        self.assertGreater(gh.remaining(), 590, "the sweep's own budget is its own again")
        self.assertEqual(gh.failed_calls(), [], "none of its failures are the sweep's")
        record = watch["open_issues"]
        self.assertEqual(len(record["closed"]), 2 * len(seen), "what it read is kept")
        self.assertEqual(record["next"], record["closed"][-1], "the next sweep goes on from there")

    def test_a_sweep_short_of_time_reads_none_and_keeps_its_place(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        gh.begin_gate(time.monotonic() + open_issues.RESERVE_S + 1)
        self.addCleanup(gh.end_gate)
        watch = {"open_issues": {"at": 1.0, "closed": [20], "next": 7, "until": 30}}
        record, queries = self.check({20: "closed"}, watch)
        self.assertEqual((queries, record), ([], {"at": 50.0, "closed": [], "next": 7, "until": 30,
                                                     "whole": False, "checked": [20]}))

    def test_anything_a_read_raises_ends_the_reads_never_the_sweep(self):
        self.run_row(20, "issue_fixer", "failed", "x")
        self.run_row(21, "issue_fixer", "failed", "x")
        for raised in (gh.GateBudgetExceeded("slow"), RuntimeError("bug")):
            with self.subTest(type(raised).__name__):
                answers = iter([({"data": {"repository": {"i20": {"state": "CLOSED"}}}}, ""),
                                raised])

                def fetch(loop, path, method="GET", body=None, login=None, answers=answers):
                    answer = next(answers)
                    if isinstance(answer, BaseException):
                        raise answer
                    return answer
                watch = {}
                with mock.patch.object(gh, "fetch", side_effect=fetch), \
                        mock.patch.object(config, "host_path", return_value=self.db), \
                        mock.patch.object(open_issues, "BATCH", 1):
                    open_issues.record(self.loop, watch, 50.0)
                self.assertEqual(watch["open_issues"], {"at": 50.0, "closed": [20], "next": 20,
                                                        "until": 21, "whole": False,
                                                        "checked": [20, 21]})

    def test_the_query_names_each_issue_once_by_number(self):
        self.assertEqual(open_issues.query([3, 17]),
                         "query($owner: String!, $name: String!) { repository(owner: $owner, "
                         "name: $name) { i3: issue(number: 3) { state } "
                         "i17: issue(number: 17) { state } } }")


class NoNumber(unittest.TestCase):
    def test_a_run_with_no_number_is_never_closed_as_in_sql(self):
        # SQL's ``NULL NOT IN (...)`` is not true, so ``closed_history`` must not say closed.
        listing = {"at": 10.0, "numbers": set(),
                   "issues": {"at": 10.0, "closed": {None}}}
        for seat in ("fixer", "issue_fixer"):
            with self.subTest(seat=seat):
                self.assertFalse(views.closed_history(
                    {"state": "failed", "seat": seat, "pr": None, "created": 1.0}, listing))


if __name__ == "__main__":
    unittest.main()
