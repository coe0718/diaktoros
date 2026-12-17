"""A backup of a live install is of one moment (#1053).

Two halves. While ``backup.create`` copies the install it holds new work off: ``migrate.paused``
answers for a backup's copy as for a migration, and the gate, claim and one-shot checks read it.
A turn already running cannot be paused, so ``restore`` settles the restored ledger: a launched
run is uncertain (checked on GitHub, never replayed) and named in the report, and a claimed one
goes back to pending.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, one_shot_action  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402
from diaktoros.run_supervisor import ledger_schema  # noqa: E402
from diaktoros.state import backup, backup_pause, migrate, restore_settle  # noqa: E402


def real_ledger(path: Path, rows) -> None:
    """A run ledger with the real schema and ``rows`` of ``(id, state, push_intent)``."""
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    try:
        con.executescript(ledger_schema.SCHEMA)
        ledger_schema.migrate(con)
        now = time.time()
        for n, (run, state, push) in enumerate(rows):
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, owner, "
                        "lease, pid, created, updated, push_intent) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run, f"d-{run}", "owner/one", 7 + n, "a" * 40, "fixer", state, "w1",
                         now + 600, os.getpid(), now + n, now, push))
        con.commit()
    finally:
        con.close()


def states(path: Path) -> dict:
    con = sqlite3.connect(path)
    try:
        return {r[0]: (r[1], r[2]) for r in con.execute("SELECT id, state, error FROM runs")}
    finally:
        con.close()


class Pause(tb.Base):
    def test_new_work_is_held_off_while_the_copy_runs_and_only_then(self):
        seen = {}
        real = backup._add_files

        def spy(*a, **k):
            seen["paused"] = migrate.paused()
            seen["gate"] = gate_failures._migration()
            return real(*a, **k)
        self.assertIsNone(migrate.paused())
        with mock.patch.object(backup, "_add_files", spy):
            backup.create(self.root / "b.tar.gz")
        self.assertEqual((seen["paused"]["backup"], seen["paused"]["pid"]), (True, os.getpid()))
        self.assertTrue(seen["gate"] and seen["gate"]["backup"])
        self.assertIn("a backup is copying the install", migrate.describe(seen["paused"]))
        self.assertEqual(migrate.holder(seen["paused"]), "a backup")
        self.assertIsNone(migrate.paused())               # released with the copy

    def test_two_backups_copy_at_once_and_the_hold_ends_with_the_last(self):
        with backup_pause.copying():
            with backup_pause.copying():
                self.assertEqual(len(os.listdir(migrate.copy_locks())), 2)
            self.assertTrue(migrate.paused()["backup"])       # the first still copies
        self.assertIsNone(migrate.paused())
        self.assertEqual(os.listdir(migrate.copy_locks()), [])

    def test_a_crashed_backups_lock_holds_nothing_off_and_is_swept(self):
        folder = migrate.copy_locks()
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "999-dead.lock").write_text('{"pid": 999}')  # no one holds it
        self.assertIsNone(migrate.paused())
        with backup_pause.copying():
            self.assertNotIn("999-dead.lock", os.listdir(folder))

    def test_a_backup_taken_under_the_migrate_marker_takes_no_copy_lock(self):
        with mock.patch.object(backup_pause, "copying", side_effect=AssertionError("taken")):
            backup.create(self.root / "b.tar.gz", held=True)

    def test_a_claim_starts_nothing_while_a_backup_copies(self):
        from diaktoros.run_supervisor import claim_reads
        worker = mock.Mock()
        with backup_pause.copying():
            self.assertIsNone(claim_reads.ClaimReads._claim(worker))
        worker._connect.assert_not_called()

    def test_a_review_asked_for_while_a_backup_copies_starts_nothing(self):
        lines = []
        with backup_pause.copying(), mock.patch.object(one_shot_action.gh, "pr") as pr:
            code = one_shot_action._review({}, mock.Mock(pr=7), emit=lines.append)
        self.assertEqual(code, 2)
        pr.assert_not_called()
        self.assertIn("a backup holds the install — nothing started", lines[0])


    def test_a_drain_asked_for_while_a_backup_copies_is_refused(self):
        with backup_pause.copying(), \
                mock.patch.object(one_shot_action, "_snapshot_shape", return_value=True):
            self.assertEqual(one_shot_action._drain_refusal({}, "reviewer", {}),
                             "a backup holds the install")


class Settle(tb.Base):
    ROWS = [("r-run", "running", None), ("r-launch", "launching", None),
            ("r-push", "running", 123.0), ("r-claim", "claimed", None),
            ("r-pend", "pending", None), ("r-done", "done", None)]

    def test_restore_marks_the_runs_in_flight_uncertain_and_names_them(self):
        real_ledger(self.db, self.ROWS)
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        got = states(self.db)
        self.assertEqual({k: v[0] for k, v in got.items()},
                         {"r-run": "uncertain", "r-launch": "uncertain", "r-push": "uncertain",
                          "r-claim": "pending", "r-pend": "pending", "r-done": "done"})
        self.assertEqual(got["r-run"][1], restore_settle.IN_FLIGHT)
        self.assertEqual(got["r-push"][1], restore_settle.PUSH_IN_FLIGHT)
        self.assertIn("restore: 3 run(s) in flight when the backup was taken are now uncertain",
                      text)
        self.assertIn("r-run, r-launch, r-push", text)

    def test_the_archive_itself_is_left_as_taken(self):
        real_ledger(self.db, self.ROWS)
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        self.db.unlink()
        self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual(states(self.db)["r-run"][0], "uncertain")   # settled again, from "running"

    def test_a_ledger_from_before_push_intent_still_settles(self):
        real_ledger(self.db, [("r-run", "running", None)])
        con = sqlite3.connect(self.db)
        con.execute("ALTER TABLE runs DROP COLUMN push_intent")
        con.commit()
        con.close()
        self.assertEqual(restore_settle.settle(self.db), ["r-run"])
        self.assertEqual(states(self.db)["r-run"], ("uncertain", restore_settle.IN_FLIGHT))

    def test_a_file_that_is_not_the_run_ledger_is_left_alone(self):
        self.assertEqual(restore_settle.settle(self.db), [])     # Base's bare runs table
        con = sqlite3.connect(self.db)
        try:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM runs WHERE state='done'"
                                         ).fetchone()[0], 298)
        finally:
            con.close()


if __name__ == "__main__":
    unittest.main()
