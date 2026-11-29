"""#2670: a decline never posted counts for nothing even when withdrawing its row fails.

When a decline's answers comment is definitely not posted (authorization denied, or its answers
record could not be written, so no POST), the broker withdraws the decline row it wrote before
the POST (``ci_decline.forget``). That delete is best effort. Here it fails (the ledger locked),
through the real broker on a real socket (``test_ci_decline``'s conflict harness), and the row
stays: ``explain`` still names no decline, the supervisor counts no write record, ``retry``
re-arms the run, and the re-armed run's own decline is recorded and posted once. A re-armed run
that answers otherwise (a dispute) drops the stale row as its answers are recorded.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ci_decline as decline_tests  # noqa: E402
from diaktoros import ci_decline  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

base = decline_tests.base
WHY = decline_tests.CONFLICT_WHY
REAL_FORGET = ci_decline.forget


def failing_forget(db, run_id):
    """The real ``forget``, its DELETE failing as a locked ledger fails it."""
    locked = types.SimpleNamespace(LOCK_WAIT_S=ledger.LOCK_WAIT_S, connect=mock.Mock(
        side_effect=sqlite3.OperationalError("database is locked")))
    with mock.patch.object(ci_decline, "ledger", locked):
        REAL_FORGET(db, run_id)
    locked.connect.assert_called_once()


class UnpostedDecline(decline_tests.ConflictDecline):
    def test_a_decline_left_behind_by_a_failed_withdrawal_counts_for_nothing(self):
        denied = mock.patch.object(base.broker_ipc.broker, "authorize",
                                   side_effect=base.broker_ipc.broker.BrokerDenied("not the fixer"))
        unrecorded = mock.patch.object(Supervisor, "begin_answers",
                                       side_effect=RuntimeError("ledger busy"))
        for name, patch in (("denied", denied), ("unrecorded", unrecorded)):
            with self.subTest(outcome=name):
                self.setUp()
                with patch, mock.patch.object(ci_decline, "forget", side_effect=failing_forget), \
                        self.serving() as server:
                    refused = self.decline(server, "needs-a-person", WHY)
                    self.assertIn(f"answers comment {name}", refused["error"])
                    self.assertFalse(server.completed)
                self.assertEqual(len(self.declines()), 1)        # the withdrawal failed
                self.assertEqual((self.fake.posts(), self.notices), ([], []))
                self.assertEqual(self.explained(), [])           # no "waits for a person"
                self.assertEqual(self.person(), "")
                self.assertEqual(self.finish(), ("failed", None))   # no write record
                self.assertEqual(Supervisor(self.db).retry(self.run_id), "pending")
                self.re_armed_decline_posts_once()

    def test_a_re_armed_run_that_disputes_instead_leaves_no_decline(self):
        """Vex round 1 F1: the stale row must not count once the re-armed run's own answers (a
        dispute here) replace the 'denied' record: not at the head, in explain or as a record."""
        denied = mock.patch.object(base.broker_ipc.broker, "authorize",
                                   side_effect=base.broker_ipc.broker.BrokerDenied("not the fixer"))
        with denied, mock.patch.object(ci_decline, "forget", side_effect=failing_forget), \
                self.serving() as server:
            self.assertFalse(self.decline(server, "needs-a-person", WHY)["ok"])
        self.assertEqual(self.finish(), ("failed", None))
        self.assertEqual(Supervisor(self.db).retry(self.run_id), "pending")
        self.relaunch()
        with self.serving() as server:
            disputed = self.send(server, {"operation": "request_review", "body": WHY,
                                          "verdict": "DISPUTE"})
            self.assertEqual(disputed["result"]["answers"], "posted", disputed)
        self.assertEqual((len(self.fake.posts()), self.declines(), self.notices), (1, [], []))
        self.assertIsNone(ci_decline.at_head(self.db, base.REPO, 7, base.HEAD))
        self.assertEqual((self.explained(), self.person()), ([], ""))
        with Supervisor(self.db)._connect() as con:
            self.assertEqual(decline_tests.run_supervisor.write_records(con, self.run_id),
                             "dispute recorded")

    def relaunch(self):
        """The worker launches the re-armed run."""
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running',launch_intent=1 WHERE id=?",
                        (self.run_id,))

    def re_armed_decline_posts_once(self):
        """The worker launches the re-armed run, which declines again: recorded and posted once."""
        self.relaunch()
        with self.serving() as server:
            answered = self.decline(server, "needs-a-person", WHY)
            self.assertEqual(answered["result"]["answers"], "posted", answered)
            self.assertTrue(server.completed)
        self.assertEqual(len(self.fake.posts()), 1)
        self.assertEqual([tuple(r) for r in self.declines()],
                         [(self.run_id, 7, base.HEAD, "needs-a-person", WHY)])
        self.assertEqual(len(self.notices), 1)
        [line] = self.explained()
        self.assertIn("waits for a person to merge the base", line)
        with Supervisor(self.db)._connect() as con:
            self.assertEqual(decline_tests.run_supervisor.write_records(con, self.run_id),
                             "conflict-resolution decline recorded")


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed classes run in their own modules."""
    suite = unittest.TestSuite()
    for name in sorted(vars(UnpostedDecline)):
        if name.startswith("test_"):
            suite.addTest(UnpostedDecline(name))
    return suite


if __name__ == "__main__":
    unittest.main()
