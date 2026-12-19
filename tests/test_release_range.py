#!/usr/bin/env python3
"""Reading the range for a draft of release notes (#3154): which reads are made, where they
stop, and that a read that fails or stops short is a gap, never a wrong entry.

Review of #3179: F1 (the closed list's cutoff is where the range starts, and a commit the
list misses is asked about on its own), #3180 (a release that could not be read is not "no
release") and #3181 (a range with a part missing does not start its chain just anywhere).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from release_fixture import REPO, TAG, History  # noqa: E402
from diaktoros import release_notes, release_notes_text  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "fixers": ["fix-bot"], "reviewers": ["rev-bot"]}
NO_LEDGER = ("no run ledger: agent work is told from the author and the `agent-authored` label "
             "alone, and turn counts are missing")


class Reads(unittest.TestCase):
    def setUp(self):
        self.h = History()

    def collect(self, to=None) -> dict:
        self.h.asked.clear()
        data = release_notes.collect(LOOP, None, TAG, to, self.h.get)
        data["gaps"] = [gap for gap in data["gaps"] if gap != NO_LEDGER]
        return data

    def numbers(self, data) -> list:
        return [e["number"] for e in data["pulls"]]

    def asked(self, piece: str) -> int:
        return sum(piece in path for path in self.h.asked)

    def sha7(self, number: int) -> str:
        return self.h.pulls[number]["merge_commit_sha"][:7]

    def test_a_commit_the_closed_list_misses_is_asked_about_whatever_its_subject(self):
        self.h.pull(201, "a: numbered subject")
        self.h.pull(202, "b: its own subject", subject="custom squash subject")
        self.h.pull(203, "c: cannot be asked about", subject="another custom subject")
        self.h.pull(204, "d: listed")
        picked = self.h.commit("cherry-pick of the fix (#204)")          # names it; not its merge
        part = self.h.commit("a rebased commit")
        self.h.belongs[part] = 204                                       # GitHub: part of #204
        self.h.unlisted, self.h.unreadable = {201, 202, 203}, {203}
        data = self.collect()
        self.assertEqual(self.numbers(data), [204, 202, 201])
        self.assertEqual([(c["sha"], c["names"], c["checked"]) for c in data["direct"]],
                         [(part, 204, True), (picked, 204, True),
                          (self.h.pulls[203]["merge_commit_sha"], None, False)])
        self.assertEqual(data["gaps"], [f"{self.sha7(203)}: its pull request, if it has one, "
                                        "could not be read (HTTP 502)"])
        text = release_notes_text.markdown(data)
        self.assertIn(f"- `{part[:7]}` a rebased commit · @bob · part of or names #204, not its "
                      "merge commit\n", text)
        self.assertIn(f"- `{self.sha7(203)}` another custom subject · @alice · not checked for a "
                      "pull request\n", text)
        with mock.patch.object(release_notes, "COMMIT_READS_MAX", 2):
            capped = self.collect()
        self.assertEqual(self.asked("/pulls") - self.asked("pulls?state"), 2)
        self.assertEqual(self.numbers(capped), [204])
        self.assertEqual([c["checked"] for c in capped["direct"]], [True, True, False, False, False])
        self.assertEqual(capped["gaps"], ["3 commits not in the closed list were not asked about "
                                          "(more than 2 were): listed as direct commits, not checked"])

    def test_a_pull_request_merged_between_the_tag_and_its_publication_is_found(self):
        # F1. Tag (merge base) Nov 22, merge Nov 23, release published Nov 24, and a full page
        # of unrelated closed PRs updated after the merge. The cutoff is the merge base.
        self.h.base_date = "2026-11-22T00:00:00Z"
        self.h.pull(1, "gate: merged before the release was published",
                    subject="custom squash subject", at="2026-11-23T00:00:00Z")
        self.h.newer = (100, "2026-11-23T12:00:00Z")
        data = self.collect()
        self.assertEqual((self.numbers(data), data["direct"], data["gaps"]), ([1], [], []))
        self.assertEqual((self.asked("pulls?state=closed"), self.asked("/commits/")), (2, 0))
        with mock.patch.object(release_notes, "PR_PAGES_MAX", 1):        # the list stops short:
            data = self.collect()                                        # the commit is asked
        self.assertEqual((self.numbers(data), data["direct"], data["gaps"]), ([1], [], []))
        self.assertEqual(self.asked(f"/commits/{self.h.pulls[1]['merge_commit_sha']}/pulls"), 1)

    def test_the_closed_list_is_read_no_further_than_the_range_or_the_cap(self):
        self.h.pull(1, "a")
        self.h.pull(2, "b")
        self.h.newer = (98, "2026-12-05T00:00:00Z")       # a full page, none older than the range
        self.h.old = 450
        self.collect()
        self.assertEqual(self.asked("pulls?state=closed"), 1)   # every commit matched: no more
        self.h.newer, self.h.unlisted = (199, "2026-12-05T00:00:00Z"), {1}
        self.collect()                         # #1 is never listed: the merge base's date stops it
        self.assertEqual(self.asked("pulls?state=closed"), 3)
        self.h.release = None                  # the release's date was never what stopped it
        self.collect()
        self.assertEqual(self.asked("pulls?state=closed"), 3)
        self.h.newer = (900, "2026-12-05T00:00:00Z")
        with mock.patch.object(release_notes, "PR_PAGES_MAX", 4):
            self.assertEqual(self.numbers(self.collect()), [2, 1])       # #1 by its commit
        self.assertEqual(self.asked("pulls?state=closed"), 4)

    def test_nothing_since_the_tag_is_an_empty_draft_at_the_tags_commit(self):
        data = self.collect()
        self.assertEqual((data["pulls"], data["direct"], data["gaps"]), ([], [], []))
        self.assertEqual(data["to"]["sha"], self.h.commits[0]["sha"])
        self.assertIn("- 0 pull requests.", release_notes_text.markdown(data))

    def test_a_long_range_is_read_page_by_page_and_matched_across_list_pages(self):
        for n in range(1, 131):
            self.h.pull(n, f"pr {n}")
        data = self.collect()
        self.assertEqual((self.numbers(data), data["gaps"]), (list(range(130, 0, -1)), []))
        self.assertEqual([p.rsplit("=", 1)[1] for p in self.h.asked if "/compare/" in p], ["1", "2"])
        self.assertEqual((self.asked("pulls?state=closed"), self.asked("/commits/")), (2, 0))

    def test_what_the_tag_and_the_target_are_and_a_release_that_could_not_be_read(self):
        self.h.pull(1, "a")
        self.assertEqual(self.collect()["since"]["release"],
                         {"kind": "published", "published_at": "2026-11-24T01:50:39Z"})
        for release, kind in (({"draft": True}, "draft"), ({"prerelease": True}, "prerelease")):
            self.h.release = release
            self.assertEqual(self.collect()["since"]["release"]["kind"], kind)
        self.h.release = None
        data = self.collect()                                    # a 404: a tag with no release
        self.assertEqual((data["since"]["release"], data["gaps"]), (None, []))
        self.h.releases["v1.1.0"] = {"published_at": "2026-12-10T00:00:00Z"}
        self.assertEqual(self.collect(to="v1.1.0")["to"]["release"]["kind"], "published")
        self.assertIsNone(self.collect(to="some-branch")["to"]["release"])
        self.h.fail = {"/releases/tags/": "HTTP 502"}            # #3180: not "no release"
        data = self.collect(to="v1.1.0")
        self.assertEqual([data["since"]["release"]["kind"], data["to"]["release"]["kind"]],
                         ["unknown", "unknown"])
        self.assertEqual(data["gaps"], [
            f"the release for {TAG} could not be read (HTTP 502): whether it is published is not known",
            "the release for v1.1.0 could not be read (HTTP 502): whether it is published is not known"])
        text = release_notes_text.markdown(data)
        self.assertIn(f"- Since: `{TAG}`, a tag whose release could not be read (see Gaps).", text)
        self.assertRegex(text, r"- To: `v1\.1\.0` at `\w{7}`; whether it is a published release "
                               r"could not be read \(see Gaps\)\.")
        self.h.fail = {"/git/ref/tags/": "HTTP 502"}
        with self.assertRaisesRegex(release_notes.UnknownTag, r"no tag 'v1.0.0' in acme/widgets "
                                                              r"\(HTTP 502\)"):
            self.collect()

    def test_a_range_with_a_part_missing_does_not_start_its_chain_just_anywhere(self):
        # #3181. Page 1 ends with the merge's side commit and page 2 fails: the last commit read
        # is a pull request's own commit, not the target.
        self.h.pull(1, "a: squash")
        self.h.pull(2, "b: merge", merge=True)
        self.h.order = [self.h.commits[1], self.h.side[0], self.h.commits[2]]
        self.h.total = 250                                 # so that there is a page 2 to fail
        self.h.fail = {"&page=2": "HTTP 502", "&page=3": "HTTP 502"}
        whole = self.collect()                             # the target is among those read
        self.assertEqual((self.numbers(whole), whole["direct"]), ([2, 1], []))
        self.assertEqual(whole["gaps"], ["page 2 of the range could not be read (HTTP 502)",
                                         "page 3 of the range could not be read (HTTP 502)",
                                         "the range has 250 commits and 3 were read"])
        self.h.order = [self.h.commits[1], self.h.side[0]]         # the target itself unread
        data = self.collect()
        self.assertEqual((data["pulls"], data["direct"]), ([], []))
        self.assertEqual(data["gaps"][-1], "the target's own commit was not among those read: "
                                           "no entry is listed")
        self.assertEqual(self.asked(f"/repos/{REPO}/commits/main"), 1)
        # Round 2: the target is the commit GitHub gave for it, not the merge base or the last
        # commit read, in the facts, the notes and the announcement's link.
        target = self.h.commits[-1]["sha"]
        self.assertEqual(data["to"]["sha"], target)
        self.assertIn(f"- To: `main` at `{target[:7]}`, not a published release",
                      release_notes_text.markdown(data))
        self.assertIn(f"/compare/{TAG}...{target[:7]}\n", release_notes_text.announce(data))
        self.h.fail[f"/repos/{REPO}/commits/main"] = "HTTP 502"       # and when it is not known
        data = self.collect()
        self.assertEqual(data["to"]["sha"], "")
        self.assertIn("- To: `main` at a commit that could not be read (see Gaps), not a "
                      "published release", release_notes_text.markdown(data))
        self.assertIn(f"/compare/{TAG}...main\n", release_notes_text.announce(data))

    def test_a_missing_page_in_the_middle_keeps_the_newest_and_says_where_it_stops(self):
        for n in range(1, 251):
            self.h.pull(n, f"pr {n}")
        self.h.fail = {"&page=2": "HTTP 502"}
        data = self.collect()
        self.assertEqual(self.numbers(data), list(range(250, 200, -1)))
        self.assertEqual(data["gaps"], [
            "page 2 of the range could not be read (HTTP 502)",
            "the range has 250 commits and 150 were read",
            f"the commits before {self.sha7(201)} were not read: older entries are missing"])
        self.assertEqual(data["to"]["sha"], self.h.pulls[250]["merge_commit_sha"])

    def test_reads_that_fail_or_stop_at_a_cap_are_gaps(self):
        for n in range(1, 131):
            self.h.pull(n, f"pr {n}")
        with mock.patch.object(release_notes, "COMPARE_PAGES_MAX", 1):   # the oldest 100 only
            data = self.collect()
        self.assertEqual((self.asked("/compare/"), data["pulls"]), (1, []))
        self.assertEqual(data["to"]["sha"], self.h.pulls[130]["merge_commit_sha"])
        self.assertEqual(data["gaps"], ["the range has 130 commits and 100 were read",
                                        "the target's own commit was not among those read: no "
                                        "entry is listed"])
        self.h.fail = {"pulls?state=closed": "HTTP 502"}
        with mock.patch.object(release_notes, "COMMIT_READS_MAX", 200):
            data = self.collect()
        self.assertEqual(data["gaps"], ["page 1 of the closed pull requests could not be read "
                                        "(HTTP 502)"])
        self.assertEqual(self.numbers(data), list(range(130, 0, -1)))    # each by its commit
        self.h.fail = {"/compare/": "HTTP 502", f"/repos/{REPO}/commits/main": "HTTP 502"}
        data = self.collect()
        self.assertEqual((data["pulls"], data["gaps"]), ([], [
            "page 1 of the range could not be read (HTTP 502)",
            "the target's own commit was not among those read (HTTP 502): no entry is listed"]))
        self.h.fail = {f"/repos/{REPO}": "HTTP 502"}                     # every read
        with self.assertRaises(release_notes.UnknownTag):
            self.collect()


if __name__ == "__main__":
    unittest.main()
