"""Closed-PR ledger rows leave before the cap on every reader, and the SQL rule that drops them
(``views.CLOSED_SQL``) says what ``views.closed_history`` says.

#2730: ``status``/``explain`` (``_print_ledger_runs``) read the ledger with the watchdog's fresh
listing, so 100 newer rows on closed PRs never hide an open PR's failure, and the closed rows
are counted from their own uncapped read.
#2731: a run created after the listing was read is unknown, not closed, in SQL as in Python.

The ledger and the loop's watch state live in a temporary HERMES_HOME; nothing reaches GitHub.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import itertools
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import cli, config, desktop_api, run_supervisor  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.run_supervisor import Supervisor, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

HEAD = "a" * 40
REPO = "acme/widgets"


class LedgerClosedRows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        home = Path(self.tmp.name)
        loops = home / "review-loops.d"
        loops.mkdir()
        raw = {"id": "widgets", "repo": REPO, "base": "main", "cap": 3,
               "fixers": ["dev"], "reviewers": ["reviewer"], "reviewer_seat": "reviewer",
               "seats": {"reviewer": {"profile": "r", "route": "review"},
                         "fixer": {"profile": "f", "route": "fix"}},
               "state_dir": str(home / "state"), "tokens": {}, "read_token": "reader",
               "host": "http://127.0.0.1:9"}
        (loops / "widgets.json").write_text(json.dumps(raw))
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(home),
                                           "DIAKTOROS_CONFIG_DIR": str(loops)})
        env.start()
        self.addCleanup(env.stop)
        self.loop = config.load_id("widgets")
        self.db = home / "state" / "diaktoros-runs.sqlite"
        self.sup = Supervisor(self.db, fixture_mode=True, fixture_command=["true"])
        self.sup._spawn = lambda: None
        self.clock = time.time() - 1000

    def run_row(self, pr, seat, state, error=None, created=None):
        """A run of ``seat`` on ``pr`` in ``state``, one second after the last unless
        ``created`` says when."""
        self.clock += 1
        when = self.clock if created is None else created
        run_id = f"run{self.clock:.0f}"
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,turn_key,state,error,created,"
                        "updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, f"d-{run_id}", REPO, pr, HEAD, seat, run_id, state, error,
                         when, when))
        return run_id

    def record_listing(self, numbers):
        st = state_mod.state_for(self.loop)
        watch = st.watch()
        watch["open_prs"] = {"at": time.time(), "numbers": list(numbers)}
        st.watch_save(watch)
        return views.fresh_listing(views.open_listing(self.loop))

    def printed(self, pr=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rows = cli.operations._print_ledger_runs(self.loop, pr, "", limit=10)
        return rows, out.getvalue()

    # -- #2730: the CLI reads with the listing, so the cap never hides an open PR's failure --------

    def test_status_lists_an_open_prs_failure_behind_more_than_a_cap_of_closed_rows(self):
        self.run_row(7, "fixer", "failed", "conflict needs a person")
        for pr in range(100, 100 + views.RUNS_CAP + 5):
            self.run_row(pr, "reviewer", "waiting", "held: ci")
        listing = self.record_listing([7])
        self.assertEqual([(r["pr"], r["state"]) for r in self.sup.status(REPO, listing=listing)],
                         [(7, "failed")])
        rows, text = self.printed()
        self.assertEqual([(r["pr"], r["state"]) for r in rows], [(7, "failed")])
        self.assertIn("fixer #7 @ aaaaaaa failed", text)
        # Counted from their own uncapped read: every closed row, past the cap too.
        self.assertIn(f"{views.RUNS_CAP + 5} waiting turn(s) on closed PRs or issues, history (#100, ",
                      text)
        self.assertNotIn("more:", text)

    def test_explain_of_a_closed_pr_prints_every_history_row_and_its_post_listing_failure(self):
        # One PR's own rows are the mixed ledger explain reads: more than a cap of rows from
        # before the listing (history) and a failure created after it (unknown, so listed).
        for n in range(views.RUNS_CAP + 5):
            self.run_row(7, "reviewer", "waiting", f"held: ci {n}")
        self.run_row(9, "reviewer", "uncertain", "worker lost")
        self.record_listing([])
        self.run_row(7, "fixer", "failed", "conflict needs a person", created=time.time() + 50)
        rows, text = self.printed(7)
        self.assertEqual([(r["pr"], r["state"]) for r in rows], [(7, "failed")])
        self.assertIn("fixer #7 @ aaaaaaa failed", text)
        # Every history row, past the cap too: the old capped read printed only 100.
        self.assertEqual(text.count("PR #7 is not open (merged or closed): history"), views.RUNS_CAP + 5)
        self.assertIn("held: ci 0; PR #7 is not open", text)
        rows, text = self.printed(9)
        self.assertEqual([(r["pr"], r["state"]) for r in rows], [(9, "uncertain")])
        self.assertNotIn("history", text)

    # -- #2731: CLOSED_SQL's created-after-listing guard -----------------------------------------

    def test_a_failure_created_after_the_listing_stays_in_status_and_the_desktop(self):
        # An open PR's older failure, then more than a cap of closed rows, then the listing,
        # then a failure on an unlisted PR: unknown, not closed, so every reader keeps it, and
        # the CLI keeps the open failure behind the closed rows too.
        self.run_row(7, "fixer", "failed", "conflict needs a person")
        for pr in range(100, 100 + views.RUNS_CAP + 5):
            self.run_row(pr, "reviewer", "waiting", "held: ci")
        listing = self.record_listing([7])
        self.run_row(8, "fixer", "failed", "conflict needs a person", created=time.time() + 50)
        self.assertEqual([(r["pr"], r["state"]) for r in self.sup.status(REPO, listing=listing)],
                         [(7, "failed"), (8, "failed")])
        with self.sup._connect() as con:
            self.assertEqual([r["pr"] for r in views.open_runs(con, self.loop)], [7, 8])
        with mock.patch.object(run_supervisor, "production_ledger", return_value=self.db):
            self.assertEqual([r["state"] for r in desktop_api.pr_view("widgets", 8)["stuck"]],
                             ["failed"])
        rows, text = self.printed()
        self.assertEqual([r["pr"] for r in rows], [7, 8])
        self.assertIn(f"{views.RUNS_CAP + 5} waiting turn(s) on closed PRs or issues, history", text)

    def test_closed_sql_and_closed_history_agree_over_a_table_of_rows(self):
        at = self.clock + 1000
        listing = {"at": at, "numbers": set()}
        states = (("failed", "conflict"), ("waiting", "held: ci"), ("uncertain", "worker lost"),
                  ("cancelled", run_supervisor.POLICY_CANCELLATIONS[0]))
        seats = ("fixer", "reviewer", "issue_fixer", "triage")
        pr = 0
        for (state, error), seat, listed, when in itertools.product(
                states, seats, (True, False), (at - 10, at, at + 10)):
            pr += 1
            if listed:
                listing["numbers"].add(pr)
            self.run_row(pr, seat, state, error, created=when)
        with self.sup._connect() as con:
            everything = views.runs_view(con, REPO)
            kept = views.runs_view(con, REPO, listing=listing)
            closed = views.runs_view(con, REPO, listing=listing, closed=True)
        self.assertEqual(len(everything), pr)
        python = {r["id"] for r in everything if views.closed_history(r, listing)}
        self.assertEqual({r["id"] for r in closed}, python)
        self.assertEqual({r["id"] for r in kept}, {r["id"] for r in everything} - python)
        # Both kinds are in the table: closed rows, and rows kept only by the created guard.
        self.assertTrue(python)
        self.assertTrue(any(r["created"] > at and r["pr"] not in listing["numbers"]
                            and r["state"] != "uncertain" and r["seat"] in ("fixer", "reviewer")
                            for r in kept))


if __name__ == "__main__":
    unittest.main()
