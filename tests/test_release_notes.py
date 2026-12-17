#!/usr/bin/env python3
"""The facts a draft of release notes is made from (#3154): what merged since a tag, once
each, with who made it and what could not be read."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import pathlib
import sqlite3
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_stats as ts  # noqa: E402
from release_fixture import REPO, TAG, History, sha  # noqa: E402
from diaktoros import release_notes, release_notes_who  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "fixers": ["fix-bot"], "reviewers": ["rev-bot"],
        "operator_agents": ["Drey-Agent"]}


class Facts(ts.Ledger):
    for _name in [n for n in dir(ts.Ledger) if n.startswith("test")]:      # not its base's
        locals()[_name] = None
    del _name

    def setUp(self):
        super().setUp()
        self.h = History()

    def collect(self, db="ledger", to=None, loop=LOOP):
        return release_notes.collect(loop, self.db if db == "ledger" else db, TAG, to, self.h.get)

    def numbers(self, data):
        return [e["number"] for e in data["pulls"]]

    def test_merges_squashes_and_direct_commits_are_each_listed_once(self):
        self.h.pull(101, "gate: a merge", merge=True)
        self.h.pull(102, "report: a squash", labels=["enhancement"])
        direct = self.h.commit("typo fix")
        self.h.pulls[900] = {"number": 900, "title": "closed, not merged", "merged_at": None,
                             "merge_commit_sha": sha(2), "updated_at": "2026-12-02T00:00:00Z"}
        self.h.pulls[901] = {**self.h.pulls[101], "number": 901, "merge_commit_sha": sha(7777)}
        data = self.collect()
        self.assertEqual(self.numbers(data), [102, 101])            # newest first, once each
        self.assertEqual([(c["sha"], c["subject"], c["login"]) for c in data["direct"]],
                         [(direct, "typo fix", "bob")])
        self.assertEqual(data["gaps"], [])
        # The merge's second parent (the PR's own commit) is in the range and is not an entry.
        self.assertEqual(len(self.h.side), 1)
        self.assertEqual(data["to"], {"ref": "main", "sha": direct, "release": None})
        self.assertEqual([e["url"] for e in data["pulls"]],
                         [f"https://github.com/{REPO}/pull/102", f"https://github.com/{REPO}/pull/101"])

    def test_kinds_and_areas_come_from_explicit_marks(self):
        self.h.pull(1, "config!: rename a key", labels=["bug"])
        self.h.pull(2, "wizard: a step", labels=["enhancement", "maintainer"])
        self.h.pull(3, "no prefix here", labels=["bug"])
        self.h.pull(4, "docs: a page", labels=["documentation"])
        self.h.pull(5, "tidy", body="BREAKING CHANGE: the flag is gone")
        self.h.pull(6, "tests: nothing marked")
        got = {e["number"]: (e["kind"], e["area"]) for e in self.collect()["pulls"]}
        self.assertEqual(got, {1: ("breaking", "config"), 2: ("feature", "wizard"),
                               3: ("fix", ""), 4: ("docs", "docs"), 5: ("breaking", ""),
                               6: ("other", "tests")})

    def test_a_revert_is_paired_with_what_it_reverts_and_a_backport_is_marked(self):
        self.h.pull(103, "fix: a bug", labels=["bug"])
        self.h.pull(104, 'Revert "fix: a bug"', body="Reverts #103")
        self.h.pull(105, "gate: by title")
        self.h.pull(106, 'Revert "gate: by title"')                  # names no number
        self.h.pull(107, 'Revert "something older"', body=f"Reverts {REPO}#12")   # not in range
        self.h.pull(108, "[backport] fix: a bug", labels=["backport"], body="Backport of #90")
        self.h.pull(109, "Backport the thing")
        got = {e["number"]: e for e in self.collect()["pulls"]}
        self.assertEqual({n: (e["reverts"], e["reverted_by"]) for n, e in got.items() if n < 108},
                         {103: (None, 104), 104: (103, None), 105: (None, 106), 106: (105, None),
                          107: (12, None)})
        self.assertEqual([(got[n]["backport"], got[n]["backport_of"]) for n in (108, 109, 103)],
                         [(True, 90), (True, None), (False, None)])

    def test_a_pull_request_missing_from_the_listing_is_read_alone_or_is_a_gap(self):
        self.h.pull(201, "a: found alone")
        self.h.pull(202, "b: cannot be read")
        self.h.pull(203, "c: another commit names it")
        named = self.h.commit("cherry-pick of the fix (#203)")       # not 203's merge commit
        self.h.unlisted = {201, 202}
        self.h.unreadable = {202}
        data = self.collect()
        self.assertEqual(self.numbers(data), [203, 201])
        self.assertEqual([(c["sha"], c["names"]) for c in data["direct"]],
                         [(named, 203), (self.h.pulls[202]["merge_commit_sha"], 202)])
        self.assertEqual(data["gaps"], [f"#202: named by {self.h.pulls[202]['merge_commit_sha'][:7]}, "
                                        "could not be read (HTTP 404)"])
        self.assertEqual(self.h.asked.count(f"/repos/{REPO}/pulls/201"), 1)
        with mock.patch.object(release_notes, "SINGLE_READS_MAX", 1):
            self.h.asked.clear()
            capped = self.collect()
        self.assertEqual(sum("/pulls/2" in path and "?" not in path for path in self.h.asked), 1)
        self.assertIn("more than 1 pull requests were missing from the listing", capped["gaps"][-1])

    def test_who_made_it_and_the_evidence(self):
        self.h.pull(301, "a", author="Drey-Agent")
        self.h.pull(302, "b", author="fix-bot")
        self.h.pull(303, "c", author="alice")
        self.h.pull(304, "d", author="dependabot[bot]", bot=True)
        self.h.pull(305, "e", author="")
        self.h.pull(306, "f", author="alice")                 # the ledger: the issue fixer opened it
        self.proposal(600, "pr", 306, ts.NOW)
        self.proposal(601, "comment", 303, ts.NOW)            # explained in a comment: opened nothing
        self.turn(303, "reviewer", ts.NOW)
        self.turn(303, "reviewer", ts.NOW)
        self.turn(303, "fixer", ts.NOW)
        self.turn(303, "fixer", ts.NOW, launched=False)       # never launched: not a turn
        self.turn(303, "reviewer", ts.NOW, repo="other/repo")
        got = {e["number"]: (e["who"], e["why"], e["turns"]) for e in self.collect()["pulls"]}
        agent = "the author is one of the loop's agent accounts"
        self.assertEqual(got, {
            301: ("agent", agent, {}), 302: ("agent", agent, {}),
            303: ("human", "the author is not one of the loop's accounts",
                  {"reviewer": 2, "fixer": 1}),
            304: ("bot", "GitHub marks the author a bot", {}),
            305: ("unattributed", "no author was read", {}),
            306: ("agent", "the loop's issue fixer opened it (ledger)", {})})

    def test_no_ledger_or_an_older_one_is_a_gap_and_the_author_alone_decides(self):
        self.h.pull(306, "f", author="alice")
        self.h.pull(301, "a", author="drey-agent")
        self.proposal(600, "pr", 306, ts.NOW)
        self.turn(306, "reviewer", ts.NOW)
        for db in (None, self.db.parent / "absent.sqlite"):
            data = self.collect(db=db)
            self.assertEqual([(e["who"], e["turns"]) for e in data["pulls"]],
                             [("agent", {}), ("human", {})])
            self.assertEqual(data["gaps"], ["no run ledger: agent work is told from the author "
                                            "alone, and turn counts are missing"])
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:   # closed, not only committed
            con.execute("DROP TABLE issue_fixes")
        with mock.patch.object(release_notes_who, "IN_BATCH", 1):     # two reads: said once
            older = self.collect()
        self.assertEqual([(e["number"], e["who"], e["turns"]) for e in older["pulls"]],
                         [(301, "agent", {}), (306, "human", {"reviewer": 1})])
        self.assertEqual(older["gaps"], ["this ledger has no issue-fix records: a PR the issue "
                                         "fixer opened is told from its author alone"])

    def test_the_tag_and_the_target_say_what_they_are(self):
        self.h.pull(1, "a")
        self.assertEqual(self.collect()["since"]["release"],
                         {"kind": "published", "published_at": "2026-11-24T01:50:39Z"})
        for release, kind in (({"draft": True}, "draft"), ({"prerelease": True}, "prerelease")):
            self.h.release = release
            self.assertEqual(self.collect()["since"]["release"]["kind"], kind)
        self.h.release = None
        self.assertIsNone(self.collect()["since"]["release"])       # a tag, with no release
        self.h.releases["v1.1.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        self.assertEqual(self.collect(to="v1.1.0")["to"]["release"]["kind"], "published")
        self.assertIsNone(self.collect(to="some-branch")["to"]["release"])
        with self.assertRaisesRegex(release_notes.UnknownTag, "no tag 'v1.0.0' in acme/widgets"):
            self.h.fail = {f"/repos/{REPO}/git/ref/tags/"}
            self.collect()

    def test_reads_that_fail_or_stop_short_are_gaps(self):
        for n in range(1, 4):
            self.h.pull(n, f"pr {n}")
        self.h.total = 250                                           # GitHub says more than it gave
        self.assertEqual(self.collect()["gaps"],
                         ["the range has 250 commits and 3 were read, oldest first: the notes "
                          f"stop at {self.h.commits[-1]['sha'][:7]}, short of the target"])
        del self.h.total
        self.h.fail = {f"/repos/{REPO}/pulls?state=closed"}
        data = self.collect()
        self.assertEqual(data["gaps"][0], "page 1 of the closed pull requests could not be read "
                                          "(HTTP 502)")
        self.assertEqual(self.numbers(data), [3, 2, 1])              # each then read on its own
        self.h.fail = {f"/repos/{REPO}/compare/"}
        data = self.collect()
        self.assertEqual((data["pulls"], data["gaps"]),
                         ([], ["page 1 of the range could not be read (HTTP 502)"]))
        self.h.fail = {f"/repos/{REPO}"}                             # every read but the tag's
        with self.assertRaises(release_notes.UnknownTag):
            self.collect()

    def test_a_long_range_is_read_page_by_page_and_matched_across_list_pages(self):
        for n in range(1, 131):
            self.h.pull(n, f"pr {n}")
        data = self.collect()
        self.assertEqual(self.numbers(data), list(range(130, 0, -1)))
        self.assertEqual(data["gaps"], [])
        pages = [p for p in self.h.asked if "/compare/" in p]
        self.assertEqual([p.rsplit("=", 1)[1] for p in pages], ["1", "2"])
        self.assertEqual(sum("pulls?state=closed" in p for p in self.h.asked), 2)

    def listed_pages(self) -> int:
        return sum("pulls?state=closed" in p for p in self.h.asked)

    def test_the_closed_list_is_read_no_further_than_the_tag_or_the_cap(self):
        self.h.pull(1, "a")
        self.h.pull(2, "b")
        self.h.old, plain = 450, self.h.get
        self.h.get = self.newer_filler(plain)  # full pages, none older than the tag
        self.collect()
        self.assertEqual(self.listed_pages(), 1)    # every commit matched: no further page
        self.h.get = plain
        self.h.asked.clear()
        self.h.unlisted, self.h.unreadable = {1}, {1}
        self.collect()                         # #1 is never found: only the tag's date stops it
        self.assertEqual(self.listed_pages(), 1)
        self.h.asked.clear()
        self.h.release = None                  # no release date: the merge base's date does
        self.collect()
        self.assertEqual(self.listed_pages(), 1)
        for pr in self.h.pulls.values():       # nothing older than the tag in sight: the cap
            pr["updated_at"] = "2026-10-01T00:00:00Z"
        with mock.patch.object(release_notes, "PR_PAGES_MAX", 3):
            self.h.asked.clear()
            self.h.get = self.newer_filler(self.h.get)
            self.collect()
        self.assertEqual(self.listed_pages(), 3)

    def newer_filler(self, get):
        """The closed list with every entry updated after the tag: nothing says "stop"."""
        def answer(path):
            data, error = get(path)
            if "pulls?state=closed" in path and isinstance(data, list):
                data = [{**pr, "updated_at": "2026-12-05T00:00:00Z"} for pr in data]
            return data, error
        return answer

    def test_the_range_is_read_no_further_than_its_cap_and_says_so(self):
        for n in range(1, 131):
            self.h.pull(n, f"pr {n}")
        with mock.patch.object(release_notes, "COMPARE_PAGES_MAX", 1):
            data = self.collect()
        self.assertEqual(sum("/compare/" in p for p in self.h.asked), 1)
        self.assertEqual(data["gaps"], ["the range has 130 commits and 100 were read, oldest "
                                        f"first: the notes stop at {data['to']['sha'][:7]}, short "
                                        "of the target"])
        self.assertEqual(data["to"]["sha"], self.h.pulls[100]["merge_commit_sha"])
        self.assertEqual(self.numbers(data), list(range(100, 0, -1)))   # the oldest hundred read


if __name__ == "__main__":
    unittest.main()
