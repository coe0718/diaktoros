"""A backup of a live install is of one moment (#1053).

Two halves. While ``backup.create`` copies the install it holds new work off: ``migrate.paused``
answers for a backup's copy as for a migration, and the gate, claim and one-shot checks read it.
A turn already running cannot be paused, so ``restore`` settles the restored ledger: a launched
run is uncertain (checked on GitHub, never replayed) and named in the report, and a claimed one
goes back to pending.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import json
import os
import sqlite3
import sys
import threading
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
            seen["gate"] = gate_failures._paused_now()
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
        with backup_pause.copying():
            out = one_shot_action.drain_confirmed({}, "reviewer", [])
        self.assertEqual(out["outcomes"][0]["why"], "a backup holds the install")


class NoStateYet(unittest.TestCase):
    def test_an_admission_in_a_home_with_no_state_creates_none(self):
        # A claim against another ledger (a test's, an isolated seat's) held the lock in the
        # production state directory and created it; a later reader then made an empty ledger
        # there. With no state directory there is nothing for a backup to copy.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(migrate, "marker_path",
                                  return_value=Path(tmp) / "state" / "migrate.marker"):
            with migrate.admitting() as held:
                self.assertIsNone(held)
            self.assertEqual(os.listdir(tmp), [])


class Races(tb.Base):
    """#1053 review: the interleavings a point-in-time check let through."""

    def later(self, enter, seen: dict, key: str):
        """Start ``enter`` (a context manager factory) in a thread; note when its block began."""
        ready = threading.Event()

        def body():
            with enter():
                seen[key] = time.monotonic()
                ready.set()
        thread = threading.Thread(target=body)
        thread.start()
        self.addCleanup(thread.join, 10)
        return thread, ready

    def test_another_backups_sweep_never_removes_a_lock_its_owner_has_not_taken_yet(self):
        # F1: a competing backup's sweep between the lock file's creation and its flock.
        folder = migrate.copy_locks()
        real_write = os.write

        def write_then_swept(fd, data):
            done = real_write(fd, data)
            backup_pause._sweep(folder)
            return done
        with mock.patch.object(backup_pause.os, "write", write_then_swept):
            with backup_pause.copying():
                self.assertEqual(len(os.listdir(folder)), 1)
                self.assertTrue(migrate.paused()["backup"], "the copy is seen")
        self.assertEqual(os.listdir(folder), [])

    def test_a_crashed_unpublished_lock_is_swept_once_old(self):
        folder = migrate.copy_locks()
        folder.mkdir(parents=True, exist_ok=True)
        young, old = folder / ".1-young.lock", folder / ".2-old.lock"
        young.write_text("{}")
        old.write_text("{}")
        past = time.time() - backup_pause.UNPUBLISHED_S - 5
        os.utime(old, (past, past))
        backup_pause._sweep(folder)
        self.assertEqual(sorted(os.listdir(folder)), [".1-young.lock"])

    def test_a_backup_that_starts_during_a_claims_commit_copies_after_it(self):
        # F2: the claim's check is held through its commit; a backup starting then waits.
        from diaktoros.run_supervisor import claim_reads
        seen = {}
        worker = mock.MagicMock(production_config=False, capacity={"fixer": 1})
        worker._connect.return_value.__enter__.return_value.execute.return_value.fetchall\
            .return_value = [{"id": "r1", "seat": "fixer", "repo": "o/r", "pr": 1}]

        def commit(row, read):
            thread, _ready = self.later(backup_pause.copying, seen, "copy")
            time.sleep(0.4)            # the backup is waiting now, its lock up
            self.assertTrue(migrate.paused()["backup"])
            seen["commit"] = time.monotonic()
            return "claimed"
        worker._claim_commit.side_effect = commit
        with mock.patch.object(claim_reads.merge_hold, "fences", return_value={}), \
                mock.patch.object(claim_reads.claims, "claim_order", side_effect=lambda c: c):
            self.assertEqual(claim_reads.ClaimReads._claim(worker), "claimed")
        for _ in range(100):
            if "copy" in seen:
                break
            time.sleep(0.05)
        self.assertGreater(seen["copy"], seen["commit"], "the copy began after the commit")

    def test_a_backup_that_starts_during_the_claims_reads_stops_the_commit(self):
        from diaktoros.run_supervisor import claim_reads
        worker = mock.MagicMock(production_config=False, capacity={"fixer": 1})
        worker._connect.return_value.__enter__.return_value.execute.return_value.fetchall\
            .return_value = [{"id": "r1", "seat": "fixer", "repo": "o/r", "pr": 1}]
        copy = backup_pause.copying()

        def order(candidates):
            copy.__enter__()           # the backup's lock goes up while the reads run
            return candidates
        try:
            with mock.patch.object(claim_reads.merge_hold, "fences", return_value={}), \
                    mock.patch.object(claim_reads.claims, "claim_order", side_effect=order):
                self.assertIsNone(claim_reads.ClaimReads._claim(worker))
        finally:
            copy.__exit__(None, None, None)
        worker._claim_commit.assert_not_called()

    def test_a_backup_that_starts_during_a_gate_run_copies_after_it(self):
        from diaktoros.gate import pause
        seen = {}

        def main():
            self.later(backup_pause.copying, seen, "copy")
            time.sleep(0.4)
            seen["gate"] = time.monotonic()
        self.assertIsNone(pause.run_admitted(main))
        for _ in range(100):
            if "copy" in seen:
                break
            time.sleep(0.05)
        self.assertGreater(seen["copy"], seen["gate"])

    def test_a_gate_run_while_a_backup_copies_does_not_run(self):
        from diaktoros.gate import pause
        main = mock.Mock()
        with backup_pause.copying():
            self.assertTrue(pause.run_admitted(main)["backup"])
        main.assert_not_called()

    def test_a_backup_waits_only_so_long_for_work_already_starting(self):
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.2), migrate.admitting():
            with self.assertRaises(backup.BackupError) as caught:
                backup.create(self.root / "b.tar.gz")
        self.assertIn("still starting", str(caught.exception))
        self.assertFalse((self.root / "b.tar.gz").exists())
        self.assertIsNone(migrate.paused(), "its lock went with it")


class Watchdog(tb.Base):
    """#1053 review, F3: the watchdog honours a backup's copy as it does a migration."""

    later = Races.later

    def test_the_watchdog_sweeps_nothing_while_a_backup_copies(self):
        import argparse
        watchdog = one_shot_action._script("watchdog")
        args = argparse.Namespace(drain=False, loop=None)
        with mock.patch.object(watchdog, "_run") as swept:
            with backup_pause.copying(), mock.patch("builtins.print") as said:
                watchdog.run(args, 60)
            swept.assert_not_called()
            self.assertIn("a backup is copying the install", said.call_args.args[0])
            watchdog.run(args, 60)
            swept.assert_called_once()

    def test_a_backup_that_starts_during_a_sweep_copies_after_it(self):
        # Round 2, F3: the pause check was not a barrier around the sweep.
        import argparse
        watchdog = one_shot_action._script("watchdog")
        seen = {}

        def sweep(args, budget):
            thread, _ready = self.later(backup_pause.copying, seen, "copy")
            time.sleep(0.4)            # the backup is waiting now, its lock up
            self.assertTrue(migrate.paused()["backup"])
            seen["sweep done"] = time.monotonic()
        with mock.patch.object(watchdog, "_run", side_effect=sweep):
            watchdog.run(argparse.Namespace(drain=False, loop=None), 60)
        for _ in range(100):
            if "copy" in seen:
                break
            time.sleep(0.05)
        self.assertGreater(seen["copy"], seen["sweep done"], "the copy began after the sweep")

    def test_a_redrive_the_gate_defers_for_a_backup_is_not_spent(self):
        # Round 2, F3: a backup that starts after the re-drive is claimed makes the gate defer;
        # the re-drive is given back, and the next sweep after the copy drives it again.
        from diaktoros.gate import failures
        ledger = failures.Ledger(self.root / "gate-ledger")
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "gate_reviewer.py").write_text("")
        entry = {"gate": "gate_reviewer", "kind": "crash", "repo": "owner/one", "pr": 7,
                 "head": "a" * 40, "error_type": "X", "error": "x", "redrivable": True}
        ledger.record("k1", entry, '{"x": 1}')
        driven = []

        def deferred(lg, key, gate, d):        # the child gate saw the copy and deferred
            driven.append("deferred")
            lg.record(key, {**entry, "kind": failures.DEFERRED}, '{"x": 1}')
            return "re-driven — failed again (exit 0)"
        with mock.patch.object(failures, "redrive", side_effect=deferred):
            for _ in range(failures.MAX_REDRIVES + 2):
                failures.sweep(ledger, "h", scripts, cooldown_s=0, emit=lambda line: None)
        self.assertEqual(ledger.current("k1").get("redrives"), 0, "none spent")
        self.assertEqual(len(driven), failures.MAX_REDRIVES + 2)

        def delivered(lg, key, gate, d):
            driven.append("delivered")
            lg.resolve(key, "delivered")
            return "re-driven — completed"
        with mock.patch.object(failures, "redrive", side_effect=delivered):
            failures.sweep(ledger, "h", scripts, cooldown_s=0, emit=lambda line: None)
        self.assertEqual(driven[-1], "delivered")
        self.assertTrue(ledger.current("k1")["resolved"])

    def test_a_failed_delivery_is_not_redriven_during_a_long_copy_and_is_after(self):
        from diaktoros.gate import failures
        ledger = failures.Ledger(self.root / "gate-ledger")
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "gate_reviewer.py").write_text("")
        entry = {"gate": "gate_reviewer", "kind": "crash", "repo": "owner/one", "pr": 7,
                 "head": "a" * 40, "error_type": "X", "error": "x", "redrivable": True}
        ledger.record("k1", entry, '{"x": 1}')
        driven = []
        with mock.patch.object(failures, "redrive",
                               side_effect=lambda lg, key, gate, d: driven.append(key) or "ok"):
            with backup_pause.copying():
                for _ in range(5):     # sweep after sweep through a long copy
                    failures.sweep(ledger, "h", scripts, cooldown_s=0, emit=lambda line: None)
            self.assertEqual((driven, ledger.current("k1").get("redrives") or 0), ([], 0))
            failures.sweep(ledger, "h", scripts, cooldown_s=0, emit=lambda line: None)
        self.assertEqual((driven, ledger.current("k1")["redrives"]), (["k1"], 1))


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
                          "r-claim": "uncertain", "r-pend": "pending", "r-done": "done"})
        self.assertEqual(got["r-run"][1], restore_settle.IN_FLIGHT)
        self.assertEqual(got["r-push"][1], restore_settle.PUSH_IN_FLIGHT)
        for run, pr in (("r-run", 7), ("r-launch", 8), ("r-push", 9), ("r-claim", 10)):
            self.assertIn(f"restore: run {run} for owner/one#{pr} (fixer) was in flight when the "
                          "backup was taken: now uncertain and holding its seat. Check what it "
                          "wrote on GitHub, then: python -m diaktoros.run_supervisor reconcile "
                          f"{self.db} {run} --reason REASON --acknowledge-no-live-worker", text)
        self.assertEqual(code, 1, "action needed")
        self.assertTrue(text.rstrip().endswith(
            "restore: ACTION NEEDED — 4 uncertain run(s) hold their seats (owner/one fixer): "
            "nothing more runs in those seats until each is settled with the command printed "
            "above for it"), text[-400:])

    def test_an_in_flight_review_post_is_read_back_by_the_watchdog(self):
        # F5: a reviewer run with a claimed receipt gets the mark the readback looks for.
        from diaktoros.run_supervisor import review_posts
        real_ledger(self.db, [("r-rev", "running", None), ("r-fix", "running", None)])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE runs SET seat='reviewer', generation='g1' WHERE id='r-rev'")
        con.execute("INSERT INTO review_receipts (run_id, state, generation, principal_id, "
                    "created, attempt) VALUES ('r-rev', 'claimed', 'g1', 1, 0, 'att-1')")
        con.commit()
        con.close()
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        self.assertEqual(states(self.db)["r-rev"],
                         ("uncertain", review_posts.UNKNOWN + restore_settle.IN_FLIGHT))
        sup = mock.Mock()
        sup._connect.side_effect = lambda: contextlib.closing(sqlite3.connect(self.db))
        self.assertEqual([row[0] for row in review_posts.held(sup, "owner/one")], ["r-rev"])
        # Round 2, F5: the readback is no promise. It runs only once the worker is proven gone,
        # which a restored row never shows (its PID is the archive's): the real sweep reads
        # nothing and the run stays held. So it has its command and counts as action needed.
        from diaktoros import review_settle
        with mock.patch.object(review_settle, "_read_back",
                               side_effect=AssertionError("read before the worker was gone")):
            for _ in range(3):
                self.assertEqual(review_settle.sweep({"id": "one", "repo": "owner/one"}, []), [])
        self.assertEqual(states(self.db)["r-rev"][0], "uncertain")
        self.assertIn("restore: run r-rev for owner/one#7 (reviewer) was in flight when the backup "
                      "was taken: now uncertain and holding its seat. The watchdog tries to read "
                      "its review back on GitHub, but only once it can prove the run's worker "
                      "gone, which a restored run may never show. Check what it wrote on GitHub, "
                      "then: python -m diaktoros.run_supervisor reconcile "
                      f"{self.db} r-rev --reason REASON --acknowledge-no-live-worker", text)
        self.assertIn("ACTION NEEDED — 2 uncertain run(s) hold their seats (owner/one fixer, "
                      "owner/one reviewer)", text)
        self.assertEqual(code, 1)

    def test_nothing_needs_doing_says_no_action(self):
        real_ledger(self.db, [("r-pend", "pending", None)])
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        self.assertNotIn("ACTION NEEDED", text)
        self.assertNotIn("in flight", text)

    def test_a_restored_queue_entry_the_ledger_already_finished_is_listed(self):
        # F4: the one cross-file mismatch restore lists (the broader check is #3173).
        real_ledger(self.db, [("r-ok", "succeeded", None)])
        (self.state / "pending.json").write_text(json.dumps(
            {"fixer": {"owner/one#7": {"head": "a" * 40}, "owner/one#8": {"head": "b" * 40}}}))
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertIn("restore: mismatch — one's fixer queue holds #7 @ aaaaaaa, which run r-ok "
                      "already finished; check it before the queue starts it again", text)
        self.assertNotIn("#8 @", text)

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
        self.assertEqual(restore_settle.settle(self.db), [
            {"id": "r-run", "seat": "fixer", "repo": "owner/one", "pr": 7, "readback": False}])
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
