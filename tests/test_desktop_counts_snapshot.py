"""#3038 and #3039: the Desktop's overview and pacing reads do only the work they show.

#3038: the overview (the status chip and the cross-loop block) keeps only each loop's counts, so
it asks ``stats.now`` for them with ``page=False``: the same filter, clock and GROUP BY, and no
page of rows read or formatted.

#3039: ``pacing.seats`` read the pacing file twice per seat, once for holds and once more for the
review-only pool, each read its own moment. It now reads it once per call.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

from diaktoros import config, desktop_api, pacing, run_supervisor, stats
from diaktoros.state import ledger
from diaktoros.run_supervisor import Supervisor
from diaktoros.run_supervisor import POLICY_CANCELLATIONS

REPO = "acme/widgets"
NOW = 1_800_000_000.0


class CountsWithoutAPage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.db = pathlib.Path(temp.name) / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.n = 0

    def row(self, state, updated, error=None, seat="reviewer", repo=REPO):
        self.n += 1
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.enqueue(f"d{self.n}", repo, 300 + self.n, "a" * 40, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, updated=?, error=? WHERE delivery=?",
                        (state, updated, error, f"d{self.n}"))

    def every_kind(self):
        for i in range(stats.NOW_PAGE + 7):              # more than one page
            self.row("running", NOW - i)
        for state in ("claimed", "launching", "pending", "uncertain"):
            self.row(state, NOW - 50)
        self.row("waiting", NOW - 60, "held: waiting for CI on aaaaaaa")
        self.row("waiting", NOW - 61, "waiting for a slot")
        self.row("failed", NOW - 600)                    # a recent failure counts
        self.row("failed", NOW - 3 * 86400)              # an old one does not
        self.row("cancelled", NOW - 70, next(iter(POLICY_CANCELLATIONS)), seat="fixer")
        self.row("cancelled", NOW - 71, "operator cancel")
        self.row("running", NOW - 5, seat="shadow")      # never counted
        self.row("running", NOW - 5, repo="acme/other")  # another repo

    def test_the_counts_are_nows_counts(self):
        self.every_kind()
        full = stats.now(self.db, REPO, at=NOW)
        counts = stats.now(self.db, REPO, at=NOW, page=False)
        self.assertEqual(counts["counts"], full["counts"])
        self.assertEqual(counts["total"], full["total"])
        self.assertEqual(counts["counts"], {"running": stats.NOW_PAGE + 9, "pending": 1,
                                            "uncertain": 1, "waiting": 1, "held": 1,
                                            "failed": 1, "cancelled": 1})
        self.assertEqual((counts["runs"], counts["truncated"]), ([], False))
        self.assertTrue(full["truncated"])

    def test_no_page_is_read_or_formatted(self):
        self.every_kind()
        seen = []
        real = stats.read_only

        def traced(db):
            con = real(db)
            con.set_trace_callback(seen.append)
            return con
        with mock.patch.object(stats, "read_only", side_effect=traced), \
             mock.patch.object(stats, "_now_run") as formatted:
            stats.now(self.db, REPO, at=NOW, page=False)
        formatted.assert_not_called()
        self.assertEqual(len(seen), 1)
        self.assertIn("GROUP BY", seen[0])
        self.assertNotIn("ORDER BY", seen[0])

    def test_no_ledger_is_still_none(self):
        self.assertIsNone(stats.now(self.db.with_name("missing.sqlite"), REPO, page=False))

    def test_the_overview_asks_for_counts_alone(self):
        self.every_kind()
        loop = {"id": "widgets", "repo": REPO}
        with mock.patch.object(config, "readable_loops", return_value=([loop], [])), \
             mock.patch.object(run_supervisor, "production_ledger", return_value=self.db), \
             mock.patch.object(stats, "now", wraps=stats.now) as now, \
             mock.patch.object(stats, "_now_run") as formatted:
            [widgets] = desktop_api.overview_view()["loops"]
        self.assertEqual(now.call_args.kwargs, {"page": False})
        formatted.assert_not_called()
        self.assertEqual(widgets["counts"], stats.now(self.db, REPO)["counts"])
        self.assertEqual(widgets["needs_you"], 1)


class SeatsReadThePacingFileOnce(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HERMES_HOME": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.loop = {"id": "w", "repo": REPO,
                     "seats": {"reviewer": {"profile": "vex", "daily_turns": 4},
                               "fixer": {"profile": "drey"}},
                     "adjudicator": {"profile": "default"}, "read_token": "coe0718"}

    def seats(self, loop=None, now=None):
        with mock.patch.object(pacing, "_load", wraps=pacing._load) as load:
            view = pacing.seats(loop or self.loop, now=now)
        self.assertEqual(load.call_count, 1)
        return view

    def test_one_read_for_every_seat_and_hold(self):
        pacing.count_turn("w", "reviewer")
        pacing.count_tokens("w", "fixer", 700)
        pacing.hold("claude|api|drey", time.time() + 600, "429")
        view = self.seats()
        self.assertEqual(view["seats"]["reviewer"]["turns"], 1)
        self.assertEqual(view["seats"]["fixer"]["tokens"], 700)
        self.assertEqual([hold["profile"] for hold in view["holds"]], ["drey"])

    def test_the_review_only_pool_is_found_in_the_same_read(self):
        pacing.count_turn("w", pacing.REVIEW_ONLY_SEAT)
        view = self.seats()
        self.assertEqual(view["seats"][pacing.REVIEW_ONLY_SEAT]["turns"], 1)

    def test_a_second_call_sees_the_file_as_it_is_then(self):
        self.assertEqual(self.seats()["seats"]["reviewer"]["turns"], 0)
        pacing.count_turn("w", "reviewer")
        self.assertEqual(self.seats()["seats"]["reviewer"]["turns"], 1)

    def test_each_side_of_local_midnight_reads_its_own_day(self):
        # Vex F1: a fixed clock either side of midnight; both counters and the granted
        # review-only pool (shown only on a day it has turns) follow the day asked about.
        midnight = pacing.next_midnight(NOW)
        before, after = midnight - 60, midnight + 60
        pacing.count_turn("w", "reviewer", now=before)
        pacing.count_turn("w", "reviewer", now=before)
        pacing.count_tokens("w", "fixer", 700, now=before)
        pacing.count_turn("w", pacing.REVIEW_ONLY_SEAT, now=before)
        pacing.count_turn("w", "reviewer", now=after)
        pacing.count_tokens("w", "fixer", 50, now=after)
        late, early = self.seats(now=before)["seats"], self.seats(now=after)["seats"]
        self.assertEqual((late["reviewer"]["turns"], late["fixer"]["tokens"]), (2, 700))
        self.assertEqual(late[pacing.REVIEW_ONLY_SEAT]["turns"], 1)
        self.assertEqual((early["reviewer"]["turns"], early["fixer"]["tokens"]), (1, 50))
        self.assertNotIn(pacing.REVIEW_ONLY_SEAT, early)
        self.assertEqual(self.seats(now=after + 86400)["seats"]["reviewer"]["turns"], 0)

    def test_malformed_counts_read_as_zero_as_before(self):
        day = time.strftime("%Y-%m-%d")
        pacing.path().parent.mkdir(parents=True, exist_ok=True)
        pacing.path().write_text('{"turns": {"%s": {"w|reviewer": true, "w|fixer": "3"}},'
                                 ' "tokens": {"%s": []}}' % (day, day))
        view = self.seats()
        self.assertEqual(view["seats"]["reviewer"]["turns"], 0)
        self.assertEqual(view["seats"]["fixer"]["turns"], 0)
        self.assertEqual(view["seats"]["fixer"]["tokens"], 0)
        self.assertEqual(pacing.turns_today("w", "reviewer"), 0)
        self.assertEqual(pacing.tokens_today("w", "fixer"), 0)


if __name__ == "__main__":
    unittest.main()
