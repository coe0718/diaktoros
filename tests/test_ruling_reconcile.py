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

    def ruling(self, run_id, comment_state="uncertain", pr=7, at=NOW - 60, run_state=None,
               login="Adj"):
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,comment,comment_error,comment_login,comment_since) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, REPO, pr, HEAD, "breach:3", "REJECT", "b", at, at,
                         comment_state, "POST outcome unknown: timeout", login, at))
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

    def test_the_login_it_posted_as_is_matched_even_once_the_seat_has_none(self):
        self.ruling("r1")
        self.loop["seats"] = {}
        self.listing[7] = [comment(54, "adj", "r1")]
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.row("r1")[:2], ("posted", 54))

    def test_unreadable_prs_never_starve_a_later_ruling(self):
        # #2925 review F1: twenty older rulings on an unreadable PR held the bounded query.
        for n in range(ruling_reconcile.LIMIT):
            self.ruling(f"old{n:02}", at=NOW - 3600 + n)
        self.listing[7] = None
        self.ruling("late", pr=8)
        self.listing[8] = [comment(80, "adj", "late")]
        self.sweep()
        self.sweep(now=NOW + 1)
        self.assertEqual(self.row("late"), ("posted", 80, ""))
        self.assertEqual({self.row(f"old{n:02}")[0] for n in range(ruling_reconcile.LIMIT)},
                         {"uncertain"})

    def test_a_dead_runs_posting_comment_gets_the_whole_window_from_then(self):
        # #2925 review F2: a long POST's 'posting' row is old; its window starts when the sweep
        # finds the run ended, so a listing that lags is not read as "never posted".
        self.ruling("dead", comment_state="posting", run_state="failed",
                    at=NOW - 10 * ruling_reconcile.SETTLE_S)
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(self.row("dead")[0], "uncertain")
        self.assertEqual(self.sweep(now=NOW + ruling_reconcile.SETTLE_S - 1), 0)
        self.listing[7] = [comment(90, "adj", "dead")]            # the listing caught up
        self.assertEqual(self.sweep(now=NOW + ruling_reconcile.SETTLE_S - 1), 1)
        self.assertEqual(self.row("dead"), ("posted", 90, ""))

    def test_the_login_the_post_went_out_as_is_the_one_matched(self):
        # #2925 review F3: the adjudicator's login changed after the POST.
        self.loop["seats"]["adjudicator"]["login"] = "new-adj"
        self.ruling("r1", login="old-adj")
        self.ruling("r2", login="old-adj", at=NOW - ruling_reconcile.SETTLE_S)
        self.listing[7] = [comment(91, "new-adj", "r1"), comment(92, "old-adj", "r1"),
                           comment(93, "new-adj", "r2")]
        self.assertEqual(self.sweep(), 2)
        self.assertEqual(self.row("r1"), ("posted", 92, ""))
        state, _, why = self.row("r2")
        self.assertEqual(state, "denied")
        self.assertIn("no comment by old-adj with run r2", why)

    def test_a_ruling_without_its_posting_login_is_left_unknown(self):
        # From before comment_login (#2925 review F3, F5): the login it went out as is unknown,
        # so today's login's comment naming its run is no evidence (the identity may have
        # changed), and no comment is none either.
        self.loop["seats"]["adjudicator"]["login"] = "new-adj"
        self.ruling("r1", login=None, at=NOW - 10 * ruling_reconcile.SETTLE_S)
        self.ruling("r2", login=None)
        self.ruling("r3", login="")
        self.listing[7] = [comment(95, "new-adj", "r2"), comment(96, "new-adj", "r3")]
        self.assertEqual(self.sweep(now=NOW + 10 * ruling_reconcile.SETTLE_S), 0)
        self.assertEqual(self.reads, [])
        self.assertEqual([self.row(r)[:2] for r in ("r1", "r2", "r3")],
                         [("uncertain", None)] * 3)

    def test_notice_writes_never_restart_the_settle_window(self):
        # #2925 review F6: a failing operator transport moves the ruling's `updated` on every
        # delivery attempt; the window runs from when the comment's outcome became unknown.
        self.ruling("r1", at=NOW - 5000)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('r1','d-r1',?,7,?,'adjudicator','succeeded',0,"
                        "'breach:3',?,?)", (REPO, HEAD, NOW - 5000, NOW - 5000))

        def failing(_message):
            raise OSError("operator transport down")
        for _ in range(3):
            with self.assertRaises(OSError):
                Supervisor(self.db).notify(failing)
        [row] = Supervisor(self.db).rulings(run_id="r1")
        self.assertGreater(row["updated"], NOW)                    # moved by each attempt
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.row("r1")[0], "denied")

    def test_a_read_that_settles_nothing_leaves_the_rulings_feed_order_alone(self):
        # #2928: the requeue records when the PR was read (`comment_checked`), never `updated`.
        # `updated` is the row's last change (a feed try, a notice claim, a comment state) and
        # orders the outbox's recovery of pending feed notices; a read is none of those (#2981).
        self.ruling("r1", at=NOW - 60)
        self.ruling("r2", at=NOW - 60, pr=8)
        self.listing[8] = None                                       # unreadable
        self.assertEqual(self.sweep(), 0)
        for run_id in ("r1", "r2"):
            [row] = Supervisor(self.db).rulings(run_id=run_id)
            self.assertEqual((row["comment_checked"], row["updated"]), (NOW, NOW - 60))

    def test_a_lost_runs_posting_comment_waits_for_the_worker(self):
        # #2925 review F4: 'uncertain' quarantines a lost lease without proving the worker gone,
        # so its broker may still record the POST's outcome; the sweep leaves it alone.
        self.ruling("leased", comment_state="posting", run_state="uncertain",
                    at=NOW - 10 * ruling_reconcile.SETTLE_S)
        self.assertEqual(self.sweep(now=NOW + 10 * ruling_reconcile.SETTLE_S), 0)
        self.assertEqual(self.reads, [])
        Supervisor(self.db).ruling_status("leased", comment="posted", comment_id=99)
        self.assertEqual(self.row("leased")[:2], ("posted", 99))

    def test_an_older_ledger_gains_the_columns_and_only_new_rulings_are_matched(self):
        with closing(sqlite3.connect(self.db)) as con, con:
            for column in ("comment_login", "comment_checked", "comment_since"):
                con.execute(f"ALTER TABLE rulings DROP COLUMN {column}")
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,comment) VALUES('r1',?,7,?,'breach:3','REJECT','b',?,?,"
                        "'uncertain')", (REPO, HEAD, NOW, NOW))
        Supervisor(self.db)                                        # the migration under test
        self.ruling("r2")
        self.listing[7] = [comment(96, "adj", "r1"), comment(97, "adj", "r2")]
        self.assertEqual(self.sweep(), 1)
        self.assertEqual(self.row("r1")[:2], ("uncertain", None))  # its login is unknown
        self.assertEqual(self.row("r2")[:2], ("posted", 97))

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
