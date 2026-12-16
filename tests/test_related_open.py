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
from diaktoros import broker, gh, gh_calls, related_open  # noqa: E402
from diaktoros.broker import filing as broker_filing  # noqa: E402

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

    def test_a_failed_search_still_files(self):
        for seat, file in self.filings().items():
            with self.subTest(seat=seat):
                text = self.filed(file, (None, "HTTP 503"))
                self.assertNotIn("Open issues that may be related", text)
                self.assertIn("May be the same finding as #5", text)


class SearchLimit(unittest.TestCase):
    """A spent search limit (30 a minute) is not a spent token: the gates' reads go on."""

    def setUp(self):
        for kept in (gh_calls._counts, gh_calls._limits, gh_calls._seen, gh_calls._limited):
            kept.clear()
            self.addCleanup(kept.clear)

    def spent(self, resource):
        start, reset = time.time() - 1, str(int(time.time()) + 60)
        headers = {"x-ratelimit-limit": "30", "x-ratelimit-remaining": "0",
                   "x-ratelimit-used": "30", "x-ratelimit-reset": reset,
                   "x-ratelimit-resource": resource}
        gh_calls.record("reader", "GET", "/search/issues?q=x", gh_calls.outcome(
            "/search/issues?q=x", 403, headers=headers), headers)
        return gh_calls.limited_until("reader", start)

    def test_a_spent_search_limit_holds_nothing(self):
        self.assertIsNone(self.spent("search"))

    def test_a_spent_core_limit_still_does(self):
        self.assertIsNotNone(self.spent("core"))


if __name__ == "__main__":
    unittest.main()
