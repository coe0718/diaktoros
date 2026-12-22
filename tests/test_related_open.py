"""Related open issues on every filing (#487, decided 2026-12-14: links only).

Before the host files an issue for a seat, one repository search over the open issues, on the
finding's title words and first cited file, adds the best few matches as links. A failed search
adds nothing and never stops the filing; a search's own rate limit never reads as the token's.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import time
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import broker, gh, gh_calls, related_open, shadow_issues  # noqa: E402
from diaktoros.broker import filing as broker_filing  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
import test_shadow_issues as shadows  # noqa: E402

LINE = related_open.line       # the real one: the shadow fixture stubs it out

REPO, HEAD = "acme/widgets", "a" * 40
LOOP = {"repo": REPO, "read_token": "reader"}
TITLE = "Watchdog recheck drops the uncertain review post"
BODY = "The sweep at `diaktoros/watch_sweep.py:120` never reads the review back."


def answer(*numbers, pr=(), closed=()):
    items = [{"number": n, "state": "closed" if n in closed else "open",
              **({"pull_request": {}} if n in pr else {})} for n in numbers]
    return {"total_count": len(items), "items": items}, ""


def query(path: str) -> str:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["q"][0]


class Terms(unittest.TestCase):
    def test_the_cited_file_then_the_titles_distinctive_words(self):
        self.assertEqual(related_open.terms(TITLE, BODY),
                         ['"watch_sweep.py"', "watchdog", "recheck", "drops", "uncertain", "review"])

    def test_common_short_and_numeric_words_are_left_out(self):
        self.assertEqual(related_open.terms("Fix the bug in 2024 when this is set", "no place"),
                         [])
        self.assertEqual(related_open.terms("Retry retry RETRY backoff", ""), ["retry", "backoff"])

    def test_one_query_over_the_repositorys_open_issues(self):
        q = query(related_open.search_path(REPO, TITLE, BODY))
        self.assertTrue(q.startswith(f"repo:{REPO} is:issue is:open "), q)
        self.assertEqual(q.count(" OR "), 5, q)          # GitHub's most: five operators

    def test_nothing_to_search_on_is_no_search(self):
        self.assertIsNone(related_open.search_path(REPO, "Fix this", "no place"))


class Line(unittest.TestCase):
    def line(self, result, named="", loop=LOOP, repo=REPO):
        with mock.patch.object(gh, "fetch", return_value=result) as fetch:
            got = related_open.line(loop, repo, TITLE, BODY, named=named)
        return got, fetch

    def test_the_best_open_issues_are_linked(self):
        got, fetch = self.line(answer(41, 52, 63, 74))
        self.assertIn("Open issues that may be related: #41, #52, #63 (", got)
        self.assertNotIn("#74", got)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.kwargs["login"], "reader")
        self.assertTrue(fetch.call_args.args[1].startswith("/search/issues?"))

    def test_pull_requests_closed_issues_and_the_already_named_are_skipped(self):
        got, _ = self.line(answer(5, 41, 52, 63, 74, pr=(41,), closed=(52,)),
                           named="May be the same finding as #5 (same place: `x.py:1`).")
        self.assertIn("related: #63, #74 (", got)

    def test_a_failed_or_empty_search_adds_nothing(self):
        for result in ((None, "HTTP 422 Validation Failed"), (None, ""), answer()):
            with self.subTest(result=result):
                self.assertEqual(self.line(result)[0], "")
        with mock.patch.object(gh, "fetch", side_effect=gh.GateBudgetExceeded("spent")):
            self.assertEqual(related_open.line(LOOP, REPO, TITLE, BODY), "")
        with mock.patch.object(gh, "fetch", side_effect=OSError("down")):
            self.assertEqual(related_open.line(LOOP, REPO, TITLE, BODY), "")

    def test_an_answer_of_any_other_shape_adds_nothing(self):
        # Review of #3161, F2: {"items": 7} raised TypeError before the issue POST.
        for data in ({"items": 7}, {"items": [7, "x", None, {"number": "8"}]}, {"items": None},
                     [], "text", 7, {"total_count": 1}):
            with self.subTest(data=data):
                self.assertEqual(self.line((data, ""))[0], "")

    def test_the_search_takes_a_budget_of_its_own_and_leaves_the_writes(self):
        # Review of #3161, F1: never more than SEARCH_S, and in a sweep's budget only what is
        # left past RESERVE_S for the issue's own write.
        seen = []

        def fetch(*_a, **_k):
            seen.append(gh.remaining())
            return answer(41)
        cases = ((None, related_open.SEARCH_S), (100.0, related_open.SEARCH_S),
                 (related_open.RESERVE_S + 4, 4.0))
        for budget, most in cases:
            with self.subTest(budget=budget), mock.patch.object(gh, "fetch", side_effect=fetch):
                seen.clear()
                if budget is None:
                    self.assertTrue(related_open.line(LOOP, REPO, TITLE, BODY))
                else:
                    with gh.gate_scope(time.monotonic() + budget):
                        self.assertTrue(related_open.line(LOOP, REPO, TITLE, BODY))
                        self.assertGreater(gh.remaining(), budget - 1)     # its own is untouched
                [left] = seen
                self.assertLessEqual(left, most)
                self.assertGreater(left, most - 1)

    def test_with_no_room_past_the_writes_reserve_there_is_no_search(self):
        with mock.patch.object(gh, "fetch", return_value=answer(41)) as fetch, \
                gh.gate_scope(time.monotonic() + related_open.RESERVE_S + 0.5):
            self.assertEqual(related_open.line(LOOP, REPO, TITLE, BODY), "")
        fetch.assert_not_called()

    def test_no_reader_or_another_repository_is_never_searched(self):
        for loop, repo in (({"repo": REPO}, REPO), (LOOP, "other/repo")):
            with self.subTest(loop=loop, repo=repo):
                got, fetch = self.line(answer(41), loop=loop, repo=repo)
                self.assertEqual(got, "")
                fetch.assert_not_called()


class Filings(unittest.TestCase):
    """All three seats' filings carry the line, after #2809's, before the host's footer."""

    def filed(self, file, result):
        issue = {"number": 101, "labels": [{"name": "bug"}]}
        with mock.patch.object(broker, "_write", return_value=(issue, "")) as write, \
                mock.patch.object(broker, "_audit"), \
                mock.patch.object(broker, "_signed", side_effect=lambda _l, text, *_a: text), \
                mock.patch.object(gh, "fetch", return_value=result):
            file()
        posts = [c for c in write.call_args_list if c.args[1] == f"/repos/{REPO}/issues"]
        self.assertEqual(len(posts), 1, write.call_args_list)
        return posts[0].kwargs["body"]["body"]

    def filings(self):
        common = dict(repo=REPO, number=7, head=HEAD, title=TITLE, body=BODY, labels=["bug"],
                      depth=1, related="May be the same finding as #5 (same place: `x.py:1`).")
        return {"reviewer": lambda: broker_filing.file_issue(LOOP, login="review", **common),
                "shadow": lambda: broker_filing.file_shadow_issue(LOOP, model="m", **common),
                "adjudicator": lambda: broker_filing.file_ruling_issue(LOOP, verdict="ACCEPT",
                                                                       **common)}

    def test_each_seats_filing_links_the_open_issues_found(self):
        for seat, file in self.filings().items():
            with self.subTest(seat=seat):
                text = self.filed(file, answer(5, 41, 52))
                self.assertIn("Open issues that may be related: #41, #52 (", text)
                self.assertLess(text.index("May be the same finding as #5"),
                                text.index("Open issues that may be related"))
                self.assertLess(text.index("Open issues that may be related"),
                                text.index("\n---\nFiled by"))

    def test_a_failed_or_malformed_search_still_files(self):
        for (seat, file), result in ((f, r) for f in self.filings().items()
                                     for r in ((None, "HTTP 503"), ({"items": 7}, ""))):
            with self.subTest(seat=seat, result=result):
                text = self.filed(file, result)
                self.assertNotIn("Open issues that may be related", text)
                self.assertIn("May be the same finding as #5", text)


class SweepBudget(unittest.TestCase):
    """Review of #3161, F1, through the shadow sweep's claim and the real budget check: a search
    that runs out its own time leaves the POST its reserve, and a POST the budget stops before
    it is sent is released, not left to settle as an unknown."""
    setUp = shadows.FilePending.setUp
    recorded = shadows.FilePending.recorded
    state = shadows.FilePending.state

    def sweep(self, budget, search=None, lost=False, mint=None):
        posts = []

        def write(loop, path, method, body, login):
            gh._budgeted(method, path)            # the real check every request makes first
            if mint:                              # the real request, its App token minting
                stub = gh.envnames.get
                with mock.patch.object(gh, "token", side_effect=mint), \
                        mock.patch.object(gh.envnames, "get", side_effect=lambda k, d=None:
                                          None if k == "GH_STUB" else stub(k, d)):
                    gh._request(loop, path, method, body, login, 30.0)
            posts.append(path)
            if lost:                              # sent, and its answer lost past the deadline
                time.sleep(max(0.0, gh.remaining()) + 0.01)
                gh._outcome(method, path, gh.Response(None, "TimeoutError: lost response"))
            return {"number": 2746, "labels": [{"name": x} for x in body["labels"]]}, ""
        with mock.patch.object(related_open, "line", LINE), \
                mock.patch.object(gh, "fetch", side_effect=search or (lambda *a, **k: answer())), \
                mock.patch.object(gh, "reviews", return_value=shadows.APPROVED), \
                mock.patch.object(gh, "pr", return_value={"number": 7, "head": {"ref": "fix-7"}}), \
                mock.patch.object(broker, "_write", side_effect=write), \
                mock.patch.object(broker, "_audit"), \
                gh.gate_scope(time.monotonic() + budget):
            filed = shadow_issues.file_pending(self.loop, db=self.db)
        return filed, posts

    def filings(self, run):
        with ledger.connect(self.db) as con:
            return con.execute("SELECT state FROM filed_issues WHERE run_id=?", (run,)).fetchall()

    def test_a_search_that_runs_out_its_time_leaves_the_post_its_reserve(self):
        def slow(*_a, **_k):                      # a search that hangs to its own deadline
            time.sleep(max(0.0, gh.remaining()))
            gh._budgeted("GET", "/search/issues")
        run = self.recorded("Watchdog recheck drops the uncertain review post")
        filed, posts = self.sweep(related_open.RESERVE_S + 1.2, search=slow)
        self.assertEqual(filed, [2746])
        self.assertEqual(posts, [f"/repos/{shadows.REPO}/issues"])
        self.assertEqual(self.state(run), "posted")

    def test_a_post_the_budget_stops_is_released_and_filed_later(self):
        run = self.recorded("Watchdog recheck drops the uncertain review post")
        with self.assertRaises(gh.GateBudgetExceeded):
            self.sweep(-1.0)
        self.assertEqual(self.state(run), "recorded")              # not posting, not uncertain
        self.assertEqual(self.filings(run), [])                    # its filed_issues row released
        filed, _ = self.sweep(600.0)
        self.assertEqual((filed, self.state(run)), ([2746], "posted"))

    def test_a_budget_spent_minting_the_app_token_releases_the_post(self):
        # #3163: the App mint (signing, waiting on its lock) runs out the budget with a plain
        # GateBudgetExceeded before the POST is built. Nothing was sent: released, filed later.
        def mint(*_a):
            raise gh.GateBudgetExceeded("time budget spent waiting for an App token being minted")
        run = self.recorded("Watchdog recheck drops the uncertain review post")
        with self.assertRaises(gh.GateBudgetExceeded):    # the sweep still ends, as spent
            self.sweep(600.0, mint=mint)
        self.assertEqual((self.state(run), self.filings(run)), ("recorded", []))
        filed, _ = self.sweep(600.0)
        self.assertEqual((filed, self.state(run)), ([2746], "posted"))

    def test_a_post_sent_and_lost_at_the_deadline_stays_unknown(self):
        # Round 2: a POST that reached GitHub and timed out at the deadline may have landed. It
        # is not released to be filed again (a duplicate); its claim stays for the uncertain path.
        run = self.recorded("Watchdog recheck drops the uncertain review post")
        with self.assertRaises(gh.GateBudgetExceeded) as raised:
            self.sweep(1.0, lost=True)           # too little room to search
        self.assertNotIsInstance(raised.exception, gh.GateBudgetSpent)
        self.assertNotEqual(self.state(run), "recorded")
        self.assertNotEqual(self.filings(run), [])                 # the claim is kept
        filed, posts = self.sweep(600.0)
        self.assertEqual((filed, posts), ([], []))                 # never sent a second time


class SearchLimit(unittest.TestCase):
    """A spent search limit (30 a minute) is not a spent token: the gates' reads go on."""

    def setUp(self):
        for kept in (gh_calls._counts, gh_calls._limits, gh_calls._seen, gh_calls._limited):
            kept.clear()
            self.addCleanup(kept.clear)
        # Each test its own count files: a flush in one (every ``FLUSH_EVERY`` calls, counted
        # across the whole run) would leave its spent limit for the next to read as a sibling's.
        import tempfile
        files = tempfile.TemporaryDirectory()
        self.addCleanup(files.cleanup)
        patch = mock.patch.object(gh_calls, "directory", lambda home=None: pathlib.Path(files.name))
        patch.start()
        self.addCleanup(patch.stop)

    def spent(self, resource):
        start, reset = time.time() - 1, str(int(time.time()) + 60)
        headers = {"x-ratelimit-limit": "30", "x-ratelimit-remaining": "0",
                   "x-ratelimit-used": "30", "x-ratelimit-reset": reset,
                   "x-ratelimit-resource": resource}
        gh_calls.record("reader", "GET", "/search/issues?q=x", gh_calls.outcome(
            "/search/issues?q=x", 403, headers=headers), headers)
        return gh_calls.limited_until("reader", start)

    def test_this_process_never_reads_its_own_flushed_limit_back(self):
        # Review of #3355, F1: the flake's cause outside the fixture. A spent core limit flushed
        # to this process's own count file, then dropped from memory (as each test's setUp
        # drops it), came back from that file as a sibling's and held a search-limited read.
        pending = gh_calls._pending
        self.addCleanup(setattr, gh_calls, "_pending", pending)
        with mock.patch.object(gh_calls, "_writable", return_value=True):
            gh_calls._pending = gh_calls.FLUSH_EVERY - 1
            self.assertIsNotNone(self.spent("core"))
        self.assertIn(gh_calls._name, [f.name for f in gh_calls.directory().glob("*.json")])
        for kept in (gh_calls._limits, gh_calls._seen, gh_calls._limited):
            kept.clear()
        self.assertIsNone(self.spent("search"))

    def test_a_sibling_file_one_test_leaves_never_reaches_the_next(self):
        # Review of #3355, round 2: the fixture itself. Another process's count file with a
        # spent core limit counts within the test that has it, and the next test, in a
        # directory of its own, never sees it.
        import json
        sibling = gh_calls.directory() / "sibling.json"
        sibling.write_text(json.dumps({"limits": {"reader": {
            "limit": "30", "remaining": "0", "used": "30", "reset": str(int(time.time()) + 60),
            "resource": "core", "at": time.time()}}}))
        self.assertIsNotNone(gh_calls.limited_until("reader", time.time() - 1))
        after = SearchLimit("test_a_spent_search_limit_holds_nothing")
        after.setUp()
        try:
            self.assertNotEqual(gh_calls.directory(), sibling.parent)
            after.test_a_spent_search_limit_holds_nothing()
        finally:
            after.doCleanups()

    def test_a_spent_search_limit_holds_nothing(self):
        self.assertIsNone(self.spent("search"))

    def test_a_spent_core_limit_still_does(self):
        self.assertIsNotNone(self.spent("core"))

    def test_a_limit_one_test_flushes_never_reaches_the_next(self):
        # Review of #3354, F1: make the core limit's call the one that flushes, then run the
        # search test as the suite would next. Sharing one count directory, it read the flushed
        # core limit as a sibling's and called the search limit spent.
        pending = gh_calls._pending
        self.addCleanup(setattr, gh_calls, "_pending", pending)
        with mock.patch.object(gh_calls, "_writable", return_value=True):
            gh_calls._pending = gh_calls.FLUSH_EVERY - 1
            self.assertIsNotNone(self.spent("core"))
        self.assertTrue(list(gh_calls.directory().glob("*.json")), "the flush wrote its file")
        after = SearchLimit("test_a_spent_search_limit_holds_nothing")
        after.setUp()
        try:
            after.test_a_spent_search_limit_holds_nothing()
        finally:
            after.doCleanups()


if __name__ == "__main__":
    unittest.main()
