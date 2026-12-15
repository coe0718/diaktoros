"""#1927: uncertain turns that fill a seat are named, with how to settle them.

On 2026-12-15 two uncertain reviewer runs held both reviewer slots: eight reviews waited about
3.7 hours, ``status`` showed only the queue, and ``explain`` of the first said ``blocked: nothing``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import config, seat_holds
from diaktoros.cli import operations
from diaktoros.run_supervisor import Supervisor
from diaktoros.state import ledger

LOOP = {"id": "l", "repo": "o/r", "seats": {"reviewer": {"concurrency": 2}}}


class SeatHolds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "ledger.sqlite"
        self.sup = Supervisor(self.db, fixture_mode=True, fixture_command=["true"],
                              capacity={"reviewer": 2, "fixer": 1})

    def run_at(self, pr, state, seat="reviewer", age=0.0):
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.enqueue(f"d{pr}", "o/r", pr, f"{pr:x}".rjust(40, "a"), seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, updated=? WHERE delivery=?",
                        (state, time.time() - age, f"d{pr}"))
            return con.execute("SELECT id FROM runs WHERE delivery=?", (f"d{pr}",)).fetchone()[0]

    def printed(self, call, *args):
        out = io.StringIO()
        with mock.patch.object(operations, "_ledger_path", return_value=self.db), \
                mock.patch.object(operations, "_head_runs", return_value=[]), \
                contextlib.redirect_stdout(out):
            call(*args)
        return out.getvalue()

    def explain(self, pr):
        report = {"blockers": [], "head": "h", "next": {"action": "wait for a reviewer slot"}}
        return self.printed(operations._print_held, LOOP, pr, report)

    def test_a_seat_full_of_uncertain_turns_is_the_queued_prs_blocker(self):
        old = self.run_at(3007, "uncertain", age=4 * 86400)
        new = self.run_at(3117, "uncertain", age=5 * 3600)
        self.run_at(3127, "pending")
        text = self.explain(3127)
        self.assertNotIn("nothing — no guard", text)
        self.assertIn("blocked:    the reviewer seat is full (2 of 2 slots in use); 2 are held "
                      "by uncertain turns", text)
        self.assertIn(f"#3007 @ aaaaaaa run {old} (uncertain 4d)", text)
        self.assertIn(f"run {new} (uncertain 5h)", text)
        self.assertIn(f"python -m diaktoros.run_supervisor reconcile {self.db} RUN_ID --reason "
                      "REASON --acknowledge-no-live-worker", text)
        status = self.printed(operations._print_ledger_runs, LOOP, None, "  ", 10)
        self.assertIn("queue 1 of 1: reviewer #3127", status)
        self.assertIn("  held: the reviewer seat is full", status)

    def test_only_the_uncertain_turns_are_named_beside_a_running_one(self):
        self.run_at(1, "running")
        stuck = self.run_at(2, "uncertain")
        self.run_at(3, "pending")
        line = seat_holds.full_seat(LOOP, self.db, "reviewer")
        self.assertIn("1 is held by uncertain turn", line)
        self.assertIn(f"run {stuck}", line)
        self.assertNotIn("#1 @", line)

    def test_a_free_slot_or_a_seat_full_of_live_turns_blocks_nothing_here(self):
        self.run_at(1, "uncertain")
        self.run_at(3, "pending")
        self.assertIsNone(seat_holds.full_seat(LOOP, self.db, "reviewer"))
        self.assertIn("nothing — no guard", self.explain(3))
        self.run_at(2, "running")
        self.assertIsNotNone(seat_holds.full_seat(LOOP, self.db, "reviewer"))
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running' WHERE pr=1")
        self.assertIsNone(seat_holds.full_seat(LOOP, self.db, "reviewer"))

    def test_another_seat_or_repo_is_not_this_seats_hold(self):
        self.run_at(1, "uncertain", seat="fixer")
        self.run_at(2, "pending")
        self.assertIsNone(seat_holds.full_seat(LOOP, self.db, "reviewer"))
        self.assertIsNotNone(seat_holds.full_seat(LOOP, self.db, "fixer"))
        self.assertIsNone(seat_holds.full_seat({**LOOP, "repo": "o/other"}, self.db, "fixer"))

    def test_the_uncertain_notice_says_it_holds_a_slot(self):
        row = {"repo": "o/r", "pr": 3117, "head": "a" * 40, "seat": "reviewer", "id": "r1"}
        current = {"state": "uncertain", "error": "TurnDenied: x", "detail": None, "retries": 0}
        with mock.patch.object(config, "by_repo", return_value=LOOP):
            text = Supervisor._notice_message(row, current, "review receipt claimed")
            failed = Supervisor._notice_message(row, {**current, "state": "failed"}, None)
        self.assertIn("this run holds one of the 2 reviewer slots in this repo", text)
        self.assertNotIn("holds one", failed)

    def test_a_run_still_uncertain_a_day_on_gets_one_more_notice(self):
        # Vex, round 1, F3: once, even with a free slot (one uncertain run of a 2-slot seat).
        run = self.run_at(3007, "uncertain")
        sent = []
        with mock.patch.object(config, "by_repo", return_value=LOOP):
            self.assertEqual(self.sup.notify(sent.append), 1)          # its notice, at once
            self.assertEqual(self.sup.notify(sent.append), 0)
            with ledger.connect(self.db) as con:                       # four days on
                ago = time.time() - 4 * 86400
                con.execute("UPDATE runs SET updated=?", (ago,))
                con.execute("UPDATE operator_notices SET delivered=?", (ago,))

            def refused(message):
                raise OSError("outbox down")
            with self.assertRaises(OSError):                           # tried again later
                self.sup.notify(refused)
            self.assertEqual(self.sup.notify(sent.append), 1)
            self.assertEqual(self.sup.notify(sent.append), 0)          # once
        self.assertTrue(sent[1].startswith("⏳ Diaktoros worker still uncertain after 4d: "
                                           "https://github.com/o/r/pull/3007 seat=reviewer"))
        self.assertIn(f"run={run}", sent[1])
        self.assertIn("this run holds one of the 2 reviewer slots", sent[1])
        self.assertIn(f"reconcile DB {run} --reason REASON --acknowledge-no-live-worker",
                      sent[1])

    def test_no_later_notice_for_a_settled_or_recent_run(self):
        self.run_at(1, "uncertain")
        settled = self.run_at(2, "uncertain")
        with mock.patch.object(config, "by_repo", return_value=LOOP):
            self.assertEqual(self.sup.notify(lambda m: None), 2)
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state='succeeded' WHERE id=?", (settled,))
                con.execute("UPDATE operator_notices SET delivered=?",
                            (time.time() - 3600,))                     # an hour: not yet
            self.assertEqual(self.sup.notify(lambda m: None), 0)
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET updated=?", (time.time() - 2 * 86400,))
                con.execute("UPDATE operator_notices SET delivered=?",
                            (time.time() - 2 * 86400,))
            self.assertEqual(self.sup.notify(lambda m: None), 1)       # run 1 only


if __name__ == "__main__":
    unittest.main()
