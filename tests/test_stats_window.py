"""``stats.collect`` keeps to its window (#3310): every part of the report counts the runs
created in ``[since, until)``, as ``stats.ledger`` already did, and newer rows are skipped before
any grouping or limit."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from diaktoros import gh, stats
from diaktoros.run_supervisor import Supervisor

REPO = "acme/widgets"
LOOP = {"repo": REPO, "id": "widgets"}
TIMES = (9.0, 10.0, 19.0, 20.0, 21.0)
TRACE = json.dumps([{"kept": None, "of": None, "in": 10}])
LEGACY = ("CREATE TABLE runs (id TEXT, repo TEXT, seat TEXT, state TEXT, pr INTEGER, head TEXT, "
          "created REAL, launch_intent REAL, updated REAL, error TEXT, tokens_in INTEGER, "
          "tokens_out INTEGER, cost REAL)")


class Window(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def ledger(self) -> Path:
        """Five succeeded reviewer turns, one at each of TIMES, each of 10 tokens in, 1 out and
        5 cached, on its own PR (the PR number is the time)."""
        db = self.dir / "runs.sqlite"
        sup = Supervisor(db)
        for at in TIMES:
            sup.enqueue(f"d{at}", REPO, int(at), "a" * 40, "reviewer")
        with closing(sqlite3.connect(db)) as con, con:
            for at in TIMES:
                con.execute("UPDATE runs SET created=?, state='succeeded', model='m', "
                            "tokens_in=10, tokens_out=1, cache_read=5, requests=? "
                            "WHERE delivery=?", (at, TRACE, f"d{at}"))
        return db

    def legacy(self) -> Path:
        """A ledger from before the model, cache, trace and receipt columns and tables."""
        db = self.dir / "legacy.sqlite"
        with closing(sqlite3.connect(db)) as con, con:
            con.execute(LEGACY)
            for at in TIMES:
                con.execute("INSERT INTO runs VALUES (?,?,'reviewer','succeeded',?,?,?,NULL,"
                            "NULL,NULL,10,1,NULL)", (f"r{at}", REPO, int(at), "a" * 40, at))
        return db

    def test_the_full_report_counts_only_the_window(self):
        db = self.ledger()
        report = stats.collect(LOOP, db, 10, False, now=20)
        self.assertEqual((report["since"], report["until"]), (10, 20))
        self.assertEqual(report["turns"]["reviewer"]["turns"], 2)
        (usage,) = report["usage"]
        self.assertEqual((usage["turns"], usage["tokens_in"], usage["tokens_out"],
                          usage["cache_read"], usage["cached_of"]), (2, 20, 2, 10, 20))
        self.assertEqual([row["pr"] for row in report["cache_turns"]], [10, 19])
        self.assertIn("2 requests in 2 turns", report["request_cache"][0])
        for kind in ("prompt_rev", "model", "thinking"):
            self.assertEqual(sum(g["turns"] for g in report["revisions"][kind].values()), 2)
        self.assertEqual(report["revisions"]["model"]["m"]["seats"], {"reviewer": 2})
        desktop = stats.turns_report(LOOP, db, 10, now=20)
        self.assertEqual(desktop["turns"], report["turns"])

    def test_adjacent_windows_count_a_row_at_the_boundary_once(self):
        db = self.ledger()
        early = stats.collect(LOOP, db, 0, False, now=20)
        late = stats.collect(LOOP, db, 20, False, now=30)
        self.assertEqual([r["pr"] for r in early["cache_turns"]], [9, 10, 19])
        self.assertEqual([r["pr"] for r in late["cache_turns"]], [20, 21])
        self.assertEqual(early["usage"][0]["tokens_in"] + late["usage"][0]["tokens_in"], 50)
        self.assertEqual(early["turns"]["reviewer"]["turns"] + late["turns"]["reviewer"]["turns"],
                         5)

    def test_a_capped_list_skips_newer_turns_before_its_limit(self):
        db = self.ledger()
        rows = stats.cache_by_turn(db, REPO, 0, limit=2, until=20)
        self.assertEqual([r["pr"] for r in rows], [10, 19])
        self.assertEqual([r["pr"] for r in stats.cache_by_turn(db, REPO, 0, limit=2)], [20, 21],
                         "with no upper bound, as before")

    def test_an_empty_window(self):
        report = stats.collect(LOOP, self.ledger(), 30, False, now=40)
        self.assertEqual((report["turns"], report["usage"], report["cache_turns"]), ({}, [], []))
        self.assertNotIn("request_cache", report)
        self.assertEqual(report["revisions"]["model"], {})

    def test_a_ledger_without_the_optional_columns(self):
        db = self.legacy()
        report = stats.collect(LOOP, db, 10, False, now=20)
        self.assertEqual(report["turns"]["reviewer"]["turns"], 2)
        (usage,) = report["usage"]
        self.assertEqual((usage["model"], usage["turns"], usage["tokens_in"]), ("unknown", 2, 20))
        self.assertEqual(report["revisions"]["model"]["unknown"]["turns"], 2,
                         "no receipts table: the fallback read is bounded too")
        self.assertNotIn("cache_turns", report)
        self.assertNotIn("request_cache", report)

    def test_the_ledger_is_read_only(self):
        db = self.ledger()
        before = db.read_bytes()
        stats.collect(LOOP, db, 10, False, now=20)
        self.assertEqual(db.read_bytes(), before)


class GithubWindow(unittest.TestCase):
    def pr(self, number: int, at: float) -> dict:
        from datetime import datetime, timezone
        return {"number": number, "user": {"login": "coder"}, "state": "open", "merged_at": None,
                "created_at": datetime.fromtimestamp(at, timezone.utc).strftime(
                    "%Y-%m-%dT%H:%M:%SZ")}

    def test_newer_prs_are_skipped_and_do_not_end_the_paging(self):
        now = 1_800_000_000.0
        # Page 1 is all newer than the window's end; page 2 holds the window and goes past it.
        pages = {1: [self.pr(1000 - n, now + 100 - n) for n in range(100)],
                 2: [self.pr(500, now - 50), self.pr(499, now - 5000)]}

        def api(loop, path, method="GET", body=None, login=None):
            if "/reviews" in path:
                return []
            return pages.get(int(path.rsplit("&page=", 1)[1]), [])
        with mock.patch.object(gh, "api", side_effect=api), \
                mock.patch.object(gh, "reviews_read", return_value=([], "")):
            got = stats.github(LOOP, now - 1000, now)
        self.assertEqual((got["opened"], got["capped"], got["partial"]), (1, False, False))

    def test_the_note_says_which_outcomes_are_read_now(self):
        notes, _tables = stats._github_parts({
            "opened": 1, "merged": 0, "open": 1, "partial": False, "capped": False,
            "authors": {}, "changes_requested_rounds": {}, "open_to_merge": {}, "reviewers": {}})
        self.assertIn("merges, open PRs and reviews as of now", notes[0], "#3335")


if __name__ == "__main__":
    unittest.main()
