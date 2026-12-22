"""The Desktop's Retry when two recorded heads share their seven-character display form.

``page_targets`` judges each row by its full recorded head and the page joins each row by its
ledger row: only the newest head offers Retry, and an older row whose short head looks the same
says which head the retry targets. The response carries the same fields as before.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import time
import unittest

from diaktoros import config, desktop_api
from diaktoros.state import ledger
from test_desktop_retry import MALFORMED, Fixture

FIRST = "1234567" + "a" * 33
SECOND = "1234567" + "b" * 33
FIELDS = {"pr", "seat", "head", "state", "why", "since", "retry"}


class CollidingShortHeads(Fixture):
    def pair(self, older: str, newer: str, seat: str = "reviewer", pr: int = 7) -> tuple:
        at = time.time()
        old = self.row("failed", seat=seat, pr=pr, head=older, created=at - 20, updated=at - 20)
        new = self.row("failed", seat=seat, pr=pr, head=newer, created=at - 10, updated=at - 10)
        return old, new

    def verdicts(self) -> list[dict]:
        runs = self.now()["runs"]
        for run in runs:
            self.assertEqual(set(run), FIELDS)
        return [run["retry"] for run in runs]          # newest first

    def test_only_the_newest_head_offers_retry_in_either_order(self):
        for older, newer in ((FIRST, SECOND), (SECOND, FIRST)):
            with self.subTest(newer=newer[7]):
                self.setUp()
                self.pair(older, newer)
                new, old = self.verdicts()
                self.assertEqual(new, {"eligible": True, "head": newer, "reason": "",
                                       "target": "head"})
                self.assertFalse(old["eligible"])
                self.assertEqual(old["head"], newer)
                self.assertIn("not the newest run for this PR: retry targets " + newer,
                              old["reason"])

    def test_the_retry_is_confirmed_against_the_full_target(self):
        old, new = self.pair(FIRST, SECOND)
        with self.assertRaises(desktop_api.Conflict):
            self.retry(pr=7, head=FIRST)
        self.assertEqual(self.state_of(old["id"])["state"], "failed")
        self.retry(pr=7, head=SECOND)
        self.assertEqual(self.state_of(new["id"])["state"], "pending")
        self.assertEqual(self.state_of(old["id"])["state"], "failed")

    def test_runs_at_one_full_head_share_the_eligible_verdict(self):
        _old, new = self.pair(FIRST, SECOND)
        with ledger.connect(self.db) as con:         # a second turn key at the newest head
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, error, "
                        "retry_at, turn_key, created, updated) SELECT 'again', 'd-again', repo, "
                        "pr, head, seat, state, error, retry_at, 'turn-again', created + 1, "
                        "updated + 1 FROM runs WHERE id=?", (new["id"],))
        verdicts = self.verdicts()
        self.assertEqual([v["eligible"] for v in verdicts], [True, True, False])
        self.assertEqual({v["head"] for v in verdicts}, {SECOND})

    def test_a_distinct_short_head_is_still_named_by_seven_characters(self):
        other = "7654321" + "c" * 33
        self.pair(other, SECOND)
        _new, old = self.verdicts()
        self.assertTrue(old["reason"].endswith("retry targets " + SECOND[:7]))

    def test_a_malformed_head_and_an_issue_seat_keep_their_rules(self):
        self.row("failed", pr=8, head=MALFORMED)
        self.row("failed", seat="triage", pr=12, head=config.TRIAGE_HEAD)
        runs = {run["pr"]: run for run in self.now()["runs"]}
        self.assertEqual((runs[8]["head"], runs[8]["retry"]["head"]), ("", ""))
        self.assertFalse(runs[8]["retry"]["eligible"])
        self.assertEqual(runs[12]["retry"], {"eligible": True, "head": config.TRIAGE_HEAD,
                                             "reason": "", "target": "issue"})


if __name__ == "__main__":
    unittest.main()
