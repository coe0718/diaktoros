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
from diaktoros import release_notes, release_notes_text, release_notes_who  # noqa: E402

LOOP = {"repo": REPO, "id": "w", "fixers": ["fix-bot"], "reviewers": ["rev-bot"],
        "operator_agents": ["Drey-Agent"], "maintainers": ["Maint"], "read_token": "reader-bot"}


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
        self.assertEqual(self.h.asked.count(f"/repos/{REPO}/commits/{direct}/pulls"), 1)
        self.assertEqual(data["gaps"], [])
        # The merge's second parent (the PR's own commit) is in the range and is not an entry.
        self.assertEqual(len(self.h.side), 1)
        self.assertEqual(data["to"], {"ref": "main", "sha": direct, "tag": False, "release": None})
        self.assertEqual([(c["names"], c["checked"]) for c in data["direct"]], [(None, True)])
        self.assertEqual([e["url"] for e in data["pulls"]],
                         [f"https://github.com/{REPO}/pull/102", f"https://github.com/{REPO}/pull/101"])

    def test_kinds_and_areas_come_from_explicit_marks(self):
        self.h.pull(1, "config!: rename a key", labels=["bug"])
        self.h.pull(2, "wizard: a step", labels=["enhancement", "maintainer"])
        self.h.pull(3, "no prefix here", labels=["bug"])
        self.h.pull(4, "docs: a page", labels=["documentation"])
        self.h.pull(5, "tidy", body="BREAKING CHANGE: a description is not read for one")
        self.h.pull(6, "tests: nothing marked")
        got = {e["number"]: (e["kind"], e["area"]) for e in self.collect()["pulls"]}
        self.assertEqual(got, {1: ("breaking", "config"), 2: ("feature", "wizard"),
                               3: ("fix", ""), 4: ("docs", "docs"), 5: ("other", ""),
                               6: ("internal", "tests")})

    def test_a_revert_is_paired_with_what_it_reverts_and_a_backport_is_marked(self):
        self.h.pull(103, "fix: a bug", labels=["bug"])
        self.h.pull(104, 'Revert "fix: a bug"', body="Reverts #103")
        self.h.pull(105, "gate: by title")
        self.h.pull(106, 'Revert "gate: by title"')                  # names no number
        self.h.pull(107, 'Revert "something older"', body=f"Reverts {REPO}#12")   # not in range
        self.h.pull(108, "[backport] fix: a bug", labels=["backport"], body="Backport of #90")
        self.h.pull(109, "Backport the thing", body="backports other/repo#90")
        self.h.pull(110, "gate: reverted by its full name")
        self.h.pull(111, "undo it", body=f"Reverts {REPO.upper()}#110")
        got = {e["number"]: e for e in self.collect()["pulls"]}
        self.assertEqual({n: (e["reverts"], e["reverts_ref"], e["reverted_by"])
                          for n, e in got.items() if n not in (108, 109)},
                         {103: (None, None, 104), 104: (103, "#103", None),
                          105: (None, None, 106), 106: (105, "#105", None),
                          107: (12, "#12", None), 110: (None, None, 111), 111: (110, "#110", None)})
        self.assertEqual([(got[n]["backport"], got[n]["backport_of"]) for n in (108, 109, 103)],
                         [(True, "#90"), (True, "other/repo#90"), (False, None)])

    def test_another_repositorys_number_is_not_this_repositorys_pull_request(self):
        # Review of #3179, F2: `Reverts other/repo#1` is not a revert of this repository's #1.
        self.h.pull(1, "gate: stays a change")
        self.h.pull(2, "undo a dependency's change", body="Reverts other/repo#1")
        got = {e["number"]: e for e in self.collect()["pulls"]}
        self.assertEqual([(e["reverts"], e["reverts_ref"], e["reverted_by"]) for e in
                          (got[1], got[2])], [(None, None, None), (None, "other/repo#1", None)])
        text = release_notes_text.markdown(self.collect())
        self.assertIn("- 2 pull requests.", text)
        self.assertNotIn("Reverted within the range", text)
        self.assertIn("· reverts other/repo#1", text)

    def test_a_revert_by_title_is_matched_on_the_titles_github_has_not_the_redacted_ones(self):
        # Review of #3179, F5: two titles that differ only in a secret are the same text once
        # redacted, and the revert was paired with the wrong one.
        secrets = {"AlphaSecret": "[REDACTED]", "BetaSecret": "[REDACTED]"}

        def redact(text):
            for secret, mask in secrets.items():
                text = text.replace(secret, mask)
            return text
        self.h.pull(1, "fix: BetaSecret")
        self.h.pull(2, "fix: AlphaSecret")
        self.h.pull(3, 'Revert "fix: AlphaSecret"')
        self.h.pull(4, "gate: titled alike")
        self.h.pull(5, "gate: titled alike")
        self.h.pull(6, 'Revert "gate: titled alike"')
        self.h.pull(7, "config AlphaSecret!: a breaking mark after a secret")
        self.h.pull(8, "AlphaSecret: a prefix that is a secret", labels=["bug"])
        data = release_notes.collect(LOOP, self.db, TAG, None, self.h.get, redact)
        marks = {e["number"]: (e["kind"], e["area"]) for e in data["pulls"] if e["number"] > 6}
        self.assertEqual(marks, {7: ("breaking", ""), 8: ("fix", "")})   # read before redaction
        secrets.update(AlphaSecret="MASKED")              # a mask that could pass for a prefix
        masked = release_notes.collect(LOOP, self.db, TAG, None, self.h.get, redact)["pulls"]
        self.assertEqual([(e["title"], e["area"]) for e in masked if e["number"] == 8],
                         [("MASKED: a prefix that is a secret", "")])
        secrets.update(AlphaSecret="[REDACTED]")
        data["pulls"] = [e for e in data["pulls"] if e["number"] < 7]
        got = {e["number"]: (e["title"], e["reverts"], e["reverted_by"]) for e in data["pulls"]}
        self.assertEqual(got, {1: ("fix: [REDACTED]", None, None), 2: ("fix: [REDACTED]", None, 3),
                               3: ('Revert "fix: [REDACTED]"', 2, None),
                               4: ("gate: titled alike", None, None),
                               5: ("gate: titled alike", None, None),
                               6: ('Revert "gate: titled alike"', None, None)})
        self.assertEqual(data["gaps"], ["#6 reverts by title, and 2 pull requests in the range "
                                        "have that title: it is not paired with either"])
        changes, undone = release_notes_text.split(data)
        self.assertEqual(([e["number"] for e in changes], [e["number"] for e in undone]),
                         ([6, 5, 4, 1], [3, 2]))
        self.assertNotIn("Secret", str(data))                 # the unredacted titles end there
        self.assertTrue(all("raw_title" not in e for e in data["pulls"]))

    def stand(self) -> tuple:
        data = self.collect()
        changes, undone = release_notes_text.split(data)
        return sorted(e["number"] for e in changes), sorted(e["number"] for e in undone), data

    def test_a_change_whose_revert_was_reverted_stands(self):
        # Review of #3179, F6: #1, #2 reverts #1, #3 reverts #2. #1 is in the release.
        self.h.pull(1, "gate: a feature", labels=["enhancement"])
        self.h.pull(2, "undo it", body="Reverts #1")
        self.h.pull(3, "put it back", body="Reverts #2")
        changes, undone, data = self.stand()
        self.assertEqual((changes, undone), ([1], [2, 3]))
        facts = {e["number"]: (e["reverted_by"], e["restored"], e["cancels"]) for e in data["pulls"]}
        self.assertEqual(facts, {1: (None, [2], False), 2: (3, [], True), 3: (None, [], True)})
        text = release_notes_text.markdown(data)
        self.assertIn("- 1 pull request, 2 more reverted within the range.", text)
        self.assertRegex(text, r"## Features \(1\)\n- gate: a feature .* · reverted by #2, which "
                               r"was reverted in turn: it stands\n")
        self.assertRegex(text, r"- undo it .* · reverts #1 · reverted by #3\n- put it back .* · "
                               r"reverts #2\n")
        self.assertIn("acme/widgets: 1 pull request since v1.0.0 (1 feature).",
                      release_notes_text.announce(data))
        self.h.pull(4, "undo it again", body="Reverts #3")          # and reverted once more
        self.assertEqual(self.stand()[:2], ([], [1, 2, 3, 4]))
        self.h.pull(5, "and back", body="Reverts #4")
        self.assertEqual(self.stand()[:2], ([1], [2, 3, 4, 5]))

    def test_one_standing_revert_among_several_undoes_the_change_and_a_ring_is_a_gap(self):
        self.h.pull(1, "gate: a feature")
        self.h.pull(2, "undo it", body="Reverts #1")
        self.h.pull(3, "put it back", body="Reverts #2")
        self.h.pull(4, "undo it another way", body="Reverts #1")    # this one stands
        changes, undone, data = self.stand()
        self.assertEqual((changes, undone), ([], [1, 2, 3, 4]))
        self.assertEqual([(e["reverted_by"], e["restored"]) for e in data["pulls"]
                          if e["number"] == 1], [(4, [])])
        self.h = History()
        self.h.pull(9, "names itself", body="Reverts #9")           # not a revert of anything
        own = self.stand()
        self.assertEqual((own[0], own[1], own[2]["gaps"]), ([9], [], []))
        self.h = History()
        self.h.pull(1, "each names the other", body="Reverts #2")
        self.h.pull(2, "each names the other, too", body="Reverts #1")
        ring = self.collect()                                       # it ends, and says so
        self.assertEqual([gap for gap in ring["gaps"] if "ring" in gap],
                         ["#1 is in a ring of reverts: which of them stand could not be told"])

    def test_who_made_it_and_the_evidence(self):
        self.h.pull(301, "a", author="Drey-Agent")
        self.h.pull(302, "b", author="fix-bot")
        self.h.pull(303, "c", author="alice")                 # a stranger to the loop
        self.h.pull(307, "g", author="Maint")                 # a listed maintainer
        self.h.pull(308, "h", author="Acme")                  # the repository's owner
        self.h.pull(309, "i", author="reader-bot")            # the operator's own login
        self.h.pull(310, "j", author="maint", labels=["Agent-Authored"])
        self.h.pull(311, "k", author="Drey-Agent", labels=["agent-authored"])   # a loop agent first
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
        account = "the author is a maintainer's account: the maintainer, or an agent working as them"
        self.assertEqual(got, {
            301: ("agent", agent, {}), 302: ("agent", agent, {}),
            303: ("outside", "the author is neither the loop's account nor a maintainer's",
                  {"reviewer": 2, "fixer": 1}),
            307: ("maintainer", account, {}), 308: ("maintainer", account, {}),
            309: ("maintainer", account, {}),
            310: ("marked", "the pull request is labelled agent-authored", {}),
            311: ("agent", agent, {}),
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
                             [("agent", {}), ("outside", {})])
            self.assertEqual(data["gaps"], ["no run ledger: agent work is told from the author "
                                            "and the `agent-authored` label alone, and turn "
                                            "counts are missing"])
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:   # closed, not only committed
            con.execute("DROP TABLE issue_fixes")
        with mock.patch.object(release_notes_who, "IN_BATCH", 1):     # two reads: said once
            older = self.collect()
        self.assertEqual([(e["number"], e["who"], e["turns"]) for e in older["pulls"]],
                         [(301, "agent", {}), (306, "outside", {"reviewer": 1})])
        self.assertEqual(older["gaps"], ["this ledger has no issue-fix records: a PR the issue "
                                         "fixer opened is told from its author and the "
                                         "`agent-authored` label alone"])


if __name__ == "__main__":
    unittest.main()
