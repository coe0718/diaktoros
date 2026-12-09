"""#2868: after an adjudicator ruling on a review-only PR, nothing still describes it as before.

``explain``'s escalation line names the ruling, not ``adjudicating … since``; its next step says
where the ruling's comment is as the ledger stores it, never that it is on the PR when it is not;
and the merge check leads with the ruling, ahead of the change request it ruled on, still red.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_round as rr  # noqa: E402
import test_shadow_escalate_ruling as ruling  # noqa: E402
from diaktoros import ci, explain, gh, merge_check, ready  # noqa: E402

AUTHOR = "owner-human"
PR = {**fg.LIVE, "user": {"login": AUTHOR}, "mergeable": True, "mergeable_state": "clean"}
READ_IT = "read it with `python -m diaktoros.run_supervisor rulings DB`"


class Ruled(ruling.Base):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "review_only": [AUTHOR]}
        self.mark_escalated(by="operator")

    def ruled(self, comment="posted", cid=None, error=None):
        """An ACCEPT ruling at the head with its PR comment's state; its time."""
        self.n += 1
        at = time.time() + self.n
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,comment,comment_id,comment_error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"r{self.n}", fg.REPO, 7, fg.HEAD, "breach:1", "ACCEPT", "because", at,
                         at, comment, cid, error))
        return at

    def report(self) -> dict:
        with mock.patch.object(gh, "pr", return_value=PR):
            return explain.explain(self.loop, self.st, 7, {
                "pr": PR, "reviews": rr.changes(3), "armed": True, "read_at": 0})


class Explain(Ruled):
    def test_the_escalation_line_names_the_ruling_once_it_is_recorded(self):
        self.assertIn("adjudicating at head aaaaaaa since now", self.report()["escalation"])
        at = self.ruled("posted", 991)
        line = self.report()["escalation"]
        self.assertTrue(line.startswith("ruled ACCEPT at head aaaaaaa at "
                                        + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))),
                        line)
        self.assertNotIn("adjudicating", line)

    def test_the_next_step_says_where_the_rulings_comment_is(self):
        link = "https://github.com/owner/one/pull/7#issuecomment-991"
        for comment, cid, error, want in (
                ("posted", 991, None, f"(its comment is on the PR: {link})"),
                ("denied", None, "HTTP 403", f"not posted on the PR (HTTP 403); {READ_IT}"),
                ("pending", None, None, "not posted on the PR (not attempted: delivery "
                                        f"interrupted); {READ_IT}"),
                ("none", None, None, f"not posted on the PR; {READ_IT}"),
                ("uncertain", 994, None, "the comment's POST outcome is unknown; check the PR"),
                ("posting", None, None, "the comment's POST outcome is unknown; check the PR")):
            with self.subTest(comment):
                self.ruled(comment, cid, error)                 # the newest ruling at the head
                action = self.report()["next"]["action"]
                self.assertIn("your decision: the adjudicator ruled ACCEPT at head aaaaaaa", action)
                self.assertIn(want, action)
                if comment != "posted":
                    self.assertNotIn("is on the PR", action)


class MergeCheck(Ruled):
    def test_the_check_leads_with_the_ruling_and_stays_red(self):
        self.ruled("posted", 991)
        with mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            kinds = ready.assess_kinds(self.loop, self.st, PR, rr.changes(3),
                                       ci.CIState(passed=["tests"]), PR)
        texts = [text for _kind, text in kinds]
        self.assertTrue(texts[0].startswith("changes requested at head aaaaaaa"), texts)
        state, summary = merge_check.decide(kinds)
        self.assertEqual(state, merge_check.FAILURE)
        first = summary.split("\n\n", 1)[1].splitlines()[0]
        self.assertTrue(first.startswith("- escalated: the adjudicator ruled ACCEPT at head "
                                         "aaaaaaa; a person decides"), summary)
        self.assertIn("- changes requested at head aaaaaaa", summary)


class Order(unittest.TestCase):
    def test_only_a_ruling_moves_ahead_and_nothing_else_changes(self):
        asked = "changes requested at head aaaaaaa (8 of 3 verdicts) — review cap reached"
        ruled = ready.RULED + "ACCEPT at head aaaaaaa; a person decides"
        kinds = [(ready.FAILURE, asked), (ready.PENDING, "ci"), (ready.FAILURE, ruled)]
        state, summary = merge_check.decide(kinds)
        self.assertEqual(state, merge_check.FAILURE)
        self.assertEqual(summary.split("\n\n", 1)[1].splitlines()[:2], [f"- {ruled}", f"- {asked}"])
        self.assertEqual(merge_check.decide(kinds[:2])[1].split("\n\n", 1)[1].splitlines()[0],
                         f"- {asked}")


if __name__ == "__main__":
    unittest.main()
