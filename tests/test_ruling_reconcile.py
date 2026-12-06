"""A ruling comment whose POST outcome is unknown is settled from the PR (#2909): found by the
adjudicator's login and the run id ``ruling_comment_body`` writes, on a real run ledger."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from contextlib import closing
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import gh, ruling_reconcile  # noqa: E402
from diaktoros.broker import ruling_comment  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

REPO, HEAD, NOW = "acme/widgets", "a" * 40, 100_000.0


def comment(cid, login, run_id):
    text = ruling_comment.ruling_comment_body(
        "REJECT", "src/x.rs:1 panics.", head=HEAD, turn_key="breach:3", run_id=run_id, cap=3)
    return {"id": cid, "user": {"login": login}, "body": text}


class Reconcile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = str(pathlib.Path(tmp.name) / "runs.sqlite")
        Supervisor(self.db)
        self.loop = {"id": "w", "repo": REPO, "cap": 3, "seats": {"adjudicator": {"login": "Adj"}}}
        self.listing = {7: [], 8: []}
        self.reads = []

        def read(loop, number):
            self.reads.append(number)
            got = self.listing.get(number)
            return (None, "HTTP 502") if got is None else (list(got), "")
        for patch in (mock.patch.object(gh, "issue_comments_read", side_effect=read),
                      mock.patch.object(gh, "api", side_effect=AssertionError("no writes"))):
            patch.start()
            self.addCleanup(patch.stop)

    def ruling(self, run_id, comment_state="uncertain", pr=7, at=NOW - 60, run_state=None):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,comment,comment_error) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, REPO, pr, HEAD, "breach:3", "REJECT", "b", at, at,
                         comment_state, "POST outcome unknown: timeout"))
            if run_state:
                con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,"
                            "turn_key,created,updated) VALUES(?,?,?,?,?,'adjudicator',?,0,?,?,?)",
                            (run_id, f"d-{run_id}", REPO, pr, HEAD, run_state, "breach:3", at, at))

    def row(self, run_id):
        [row] = Supervisor(self.db).rulings(run_id=run_id)
        return row["comment"], row["comment_id"], row["comment_error"]

    def sweep(self, now=NOW):
        return ruling_reconcile.sweep(self.loop, now=now, db=self.db)

    def test_a_comment_on_the_pr_with_the_run_id_is_adopted(self):
        self.ruling("r1")
        self.listing[7] = [comment(50, "adj", "r0"),               # another run's ruling
                           comment(51, "someone", "r1"),           # another login, same text
                           comment(52, "adj", "r1"), comment(53, "adj", "r1")]
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.row("r1"), ("posted", 52, ""))       # the oldest, login case aside

    def test_no_comment_is_recorded_not_posted_only_after_the_settle_window(self):
        self.ruling("r1", at=NOW - 60)
        self.listing[7] = [comment(51, "someone", "r1"), comment(50, "adj", "r0")]
        self.assertEqual(self.sweep(), 0)                          # GitHub's listing may lag
        self.assertEqual(self.row("r1")[0], "uncertain")
        self.assertEqual(self.sweep(now=NOW - 60 + ruling_reconcile.SETTLE_S), 1)
        state, cid, why = self.row("r1")
        self.assertEqual((state, cid), ("denied", None))
        self.assertIn("no comment by Adj with run r1", why)

    def test_an_unreadable_pr_leaves_it_for_the_next_sweep(self):
        self.ruling("r1", at=NOW - 10 * ruling_reconcile.SETTLE_S)
        self.listing[7] = None
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.row("r1")[0], "uncertain")

    def test_a_posting_comment_is_read_only_once_its_run_has_ended(self):
        self.ruling("live", comment_state="posting", run_state="running")
        self.ruling("dead", comment_state="posting", run_state="failed", pr=8)
        self.listing[8] = [comment(60, "adj", "dead")]
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.reads, [8])
        self.assertEqual(self.row("live")[0], "posting")
        self.assertEqual(self.row("dead"), ("posted", 60, ""))

    def test_each_pr_is_read_once_and_settled_rulings_are_left_alone(self):
        self.ruling("r1")
        self.ruling("r2")
        self.ruling("r3", comment_state="posted")
        self.ruling("r4", comment_state="denied")
        self.listing[7] = [comment(70, "adj", "r1"), comment(71, "adj", "r2")]
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.reads, [7])
        self.assertEqual([self.row(r)[:2] for r in ("r1", "r2")], [("posted", 70), ("posted", 71)])
        self.assertEqual(self.sweep(), 0)

    def test_with_no_adjudicator_login_nothing_is_read(self):
        self.ruling("r1", at=NOW - 10 * ruling_reconcile.SETTLE_S)
        self.loop["seats"] = {}
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.row("r1")[0], "uncertain")

    def test_the_watchdog_settles_it_before_the_merge_check_reads_it(self):
        from types import SimpleNamespace
        from scripts import watchdog
        order = []
        c = SimpleNamespace(loop=self.loop, st=mock.Mock(), prs=[], watch={})
        with mock.patch.object(watchdog.ruling_reconcile, "sweep",
                               side_effect=lambda *a, **k: order.append("reconcile")), \
                mock.patch.object(watchdog.merge_check, "refresh",
                                  side_effect=lambda *a, **k: order.append("check")), \
                mock.patch.object(watchdog.ci_fix, "sweep"), \
                mock.patch.object(watchdog.stale_approval, "sweep"), \
                mock.patch.object(watchdog.ruled_approval, "sweep"), \
                mock.patch.object(watchdog.main_check, "sweep"), \
                mock.patch.object(watchdog.ready, "sweep"), \
                mock.patch.object(watchdog.conflict_person, "prune"), \
                mock.patch.object(watchdog.escalate_pending, "prune", return_value=[]), \
                mock.patch.object(watchdog.review_kick, "prune", return_value=[]):
            watchdog._best_effort_sweeps(c)
        self.assertEqual(order, ["reconcile", "check"])


if __name__ == "__main__":
    unittest.main()
