#!/usr/bin/env python3
"""Pages of a release's range that do not agree with each other are not a whole range (#3241).

GitHub pages a comparison, and a target that moves between two page reads gives pages cut
from two different ranges: a commit twice, another total, another starting point. Counting
what was read let 100 commits and a repeat pass for 101, with no gap.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History, sha  # noqa: E402
from diaktoros import release_notes  # noqa: E402

LOOP = {"repo": REPO, "id": "w"}
DISAGREE = ("the pages of the range do not agree (a commit given twice, or a total or a starting "
            "point that changed between pages): the target may have moved while it was read, "
            "and the range is not taken as whole")
NO_TARGET = "the target's own commit was not among those read: no entry is listed"


class Pages(unittest.TestCase):
    def setUp(self):
        self.h = History()
        self.change: dict = {}          # compare page -> what to do to its answer
        self.leads: dict = {}           # "A...B" -> GitHub's answer on whether A leads to B

    def get(self, path: str):
        if path.endswith("?per_page=1"):                # is the chain's end before the start?
            self.h.asked.append(path)
            return self.leads.get(path.rsplit("/", 1)[1].split("?")[0], (None, "HTTP 404"))
        data, error = self.h.get(path)
        page = re.search(r"/compare/.*&page=(\d+)\Z", path)
        if page and int(page.group(1)) in self.change and isinstance(data, dict):
            data = self.change[int(page.group(1))](dict(data))
        return data, error

    def collect(self, pulls: int) -> tuple:
        for n in range(1, pulls + 1):
            self.h.pull(n, f"pr {n}")
        self.h.asked.clear()
        data = release_notes.collect(LOOP, None, TAG, None, self.get)
        gaps = [gap for gap in data["gaps"] if not gap.startswith("no run ledger")]
        return data, [e["number"] for e in data["pulls"]], gaps

    def test_a_commit_given_twice_is_not_the_missing_one(self):
        # The issue's case: 101 commits, and page two repeats the 100th where the 101st was.
        def repeat(answer):
            return {**answer, "commits": [self.h.commits[100]]}
        self.change[2] = repeat
        data, numbers, gaps = self.collect(101)
        self.assertEqual((numbers, gaps), ([], [DISAGREE, NO_TARGET]))
        self.assertEqual(data["to"]["sha"], self.h.pulls[101]["merge_commit_sha"],
                         "the target is asked for, never taken to be the last commit read")

    def test_a_repeat_beside_every_commit_keeps_the_entries_and_says_so(self):
        def and_again(answer):
            return {**answer, "commits": [self.h.commits[100], *answer["commits"]]}
        self.change[2] = and_again
        data, numbers, gaps = self.collect(130)
        self.assertEqual((numbers, gaps), (list(range(130, 0, -1)), [DISAGREE]))
        self.assertEqual(sum("/commits/main" in p for p in self.h.asked), 1)

    def test_a_total_or_a_starting_point_that_changes_between_pages(self):
        for name, change in (
                ("total", lambda answer: {**answer, "total_commits": 131}),
                ("base", lambda answer: {**answer, "merge_base_commit": {"sha": sha(999)}})):
            with self.subTest(name):
                self.setUp()
                self.change[2] = change
                _data, numbers, gaps = self.collect(130)
                self.assertEqual(gaps[0], DISAGREE)
                self.assertNotIn("130 were read", " ".join(gaps), "one gap says it")
                self.assertEqual(numbers[0], 130, "the target was asked for and found")

    def test_a_history_rewritten_between_pages_with_the_same_count_and_start(self):
        # Review F1: page one from the history before a force-push, page two and the target
        # from the one after. 130 commits each, one merge base, no commit twice.
        def before(answer):
            def old(commit_sha):
                return commit_sha if commit_sha == sha(1) else "f" + commit_sha[1:]
            return {**answer, "commits": [
                {**c, "sha": old(c["sha"]),
                 "parents": [{"sha": old(p["sha"])} for p in c["parents"]]}
                for c in answer["commits"]]}
        self.change[1] = before
        data, numbers, gaps = self.collect(130)
        oldest, unread = self.h.pulls[101]["merge_commit_sha"], self.h.pulls[100]["merge_commit_sha"]
        self.assertEqual(numbers, list(range(130, 100, -1)))
        self.assertEqual(gaps, [f"the commits before {oldest[:7]} do not lead back to where the "
                                "range starts: the target may have been rewritten while it was "
                                "read, and older entries may be missing"])
        self.assertEqual([p.rsplit("/", 1)[1] for p in self.h.asked if p.endswith("?per_page=1")],
                         [f"{unread}...{sha(1)}?per_page=1"])
        self.assertEqual(data["to"]["sha"], self.h.pulls[130]["merge_commit_sha"])

    def test_a_chain_that_ends_before_the_start_is_whole_and_one_that_cannot_be_asked_is_not(self):
        # A tag on a branch that was merged in: the target's own line passes the commit the
        # tag's branch left from, which is before the merge base and rightly not in the range.
        def tag_on_a_branch(answer):
            return {**answer, "merge_base_commit": {"sha": sha(999)}}
        self.change[1] = tag_on_a_branch
        self.leads[f"{sha(1)}...{sha(999)}"] = ({"status": "ahead"}, "")
        _data, numbers, gaps = self.collect(3)
        self.assertEqual((numbers, gaps), ([3, 2, 1], []))
        self.assertEqual(sum(p.endswith("?per_page=1") for p in self.h.asked), 1)
        for answer in (({"status": "diverged"}, ""), ({"status": "behind"}, ""), (None, "HTTP 502")):
            self.leads[f"{sha(1)}...{sha(999)}"] = answer
            gaps = [g for g in release_notes.collect(LOOP, None, TAG, None, self.get)["gaps"]
                    if not g.startswith("no run ledger")]
            self.assertEqual(len(gaps), 1, answer)
            self.assertIn("do not lead back to where the range starts", gaps[0])

    def test_more_commits_than_the_total_says_is_not_whole_either(self):
        self.h.total = 129
        _data, numbers, gaps = self.collect(130)
        self.assertEqual(gaps, ["the range has 129 commits and 130 were read"])
        self.assertEqual((numbers[0], sum("/commits/main" in p for p in self.h.asked)), (130, 1))

    def test_an_empty_range_does_not_read_the_closed_pull_requests(self):
        data, numbers, gaps = self.collect(0)
        self.assertEqual((numbers, gaps, data["to"]["sha"]), ([], [], self.h.commits[0]["sha"]))
        self.assertEqual([p for p in self.h.asked if "pulls?state=closed" in p], [])


if __name__ == "__main__":
    unittest.main()
