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
import fcntl
import io
import json
import os
import shlex
import re
import sqlite3
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config, findings, one_shot_action, operator_commands  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402
from diaktoros.run_supervisor import ledger_schema  # noqa: E402
from diaktoros.state import backup, backup_pause, migrate, restore_settle  # noqa: E402


def real_ledger(path: Path, rows) -> None:
    """A run ledger with the real schema and ``rows`` of ``(id, state, push_intent)``, or with a
    fourth item, the row's PID (this process's otherwise)."""
    path.unlink(missing_ok=True)
    con = sqlite3.connect(path)
    try:
        con.executescript(ledger_schema.SCHEMA)
        ledger_schema.migrate(con)
        now = time.time()
        for n, (run, state, push, *pid) in enumerate(rows):
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, owner, "
                        "lease, pid, created, updated, push_intent) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (run, f"d-{run}", "owner/one", 7 + n, "a" * 40, "fixer", state, "w1",
                         now + 600, pid[0] if pid else os.getpid(), now + n, now, push))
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

    def test_a_first_backup_waits_out_an_admission_made_before_the_state_directory(self):
        # F7: admitted with no state directory, a start held no lock; a first backup made the
        # directory, took the admission lock at once and copied while that start still ran.
        # Round 6: the same with no home either (a fresh HERMES_HOME, the loop configured
        # elsewhere), where holding the home itself could not be done.
        import tempfile
        for home in ("", "fresh-home/nested"):
            with self.subTest(home=home or "the home exists"), \
                    tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(migrate, "marker_path", return_value=(
                        Path(tmp) / home / "state" / "migrate.marker")), \
                    mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3):
                with migrate.admitting() as held:
                    self.assertIsNone(held)
                    self.assertEqual(os.listdir(tmp), [])
                    with self.assertRaisesRegex(backup.BackupError, "still starting"):
                        with backup_pause.copying():
                            self.fail("the backup copied while an admitted start still ran")
                with backup_pause.copying():
                    self.assertTrue(migrate.paused()["backup"])


    @unittest.skipIf(os.geteuid() == 0, "root reads a directory whatever its mode")
    def test_a_parent_that_can_be_passed_but_not_read_never_stops_a_backup(self):
        # F8: every parent of the home was opened to wait on, so one with execute but not read
        # permission refused every backup of an install that was fully reachable. Neither a start
        # nor a backup can hold such a directory, so both pass it by.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            passage = Path(tmp) / "passage"
            (passage / "installed" / "state").mkdir(parents=True)
            passage.chmod(0o300)
            try:
                with mock.patch.object(migrate, "marker_path", return_value=(
                        passage / "installed" / "state" / "migrate.marker")):
                    with backup_pause.copying():
                        self.assertTrue(migrate.paused()["backup"])
                # With no home yet, the start holds the next directory up it can read, which the
                # backup still waits out.
                with mock.patch.object(migrate, "marker_path", return_value=(
                        passage / "fresh" / "state" / "migrate.marker")), \
                        mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3):
                    with migrate.admitting() as held:
                        self.assertIsNone(held)
                        self.assertFalse((passage / "fresh").exists())
                        with self.assertRaisesRegex(backup.BackupError, "still starting"):
                            with backup_pause.copying():
                                self.fail("the backup copied while an admitted start still ran")
                    with backup_pause.copying():
                        self.assertTrue(migrate.paused()["backup"])
            finally:
                passage.chmod(0o700)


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

    def test_a_pause_check_in_flight_never_makes_a_backup_refuse(self):
        # #3193: a pause check that had the unpublished lock open, shared, at the instant its
        # backup took it. The check is stopped mid-read here by keeping what it opened open.
        real_flock, held, checks = fcntl.flock, [], []

        def taken_during_a_check(fd, how):
            if how & fcntl.LOCK_EX and not checks:      # the backup's take of its own lock
                checks.append(fd)
                with mock.patch.object(migrate.os, "close", held.append):
                    self.assertIsNone(migrate.backup_copying(), "not published yet: no pause")
            return real_flock(fd, how)
        self.addCleanup(lambda: [os.close(fd) for fd in held])
        with mock.patch.object(backup_pause.fcntl, "flock", taken_during_a_check):
            with backup_pause.copying():
                self.assertTrue(migrate.paused()["backup"], "the copy is seen once published")
        self.assertEqual(os.listdir(migrate.copy_locks()), [])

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

    PAUSE_WAIT_S = 60.0     # a loaded runner took more than 4 s to publish a lock (#3205)

    def pause_up(self, copy=None, wait_s: float | None = None) -> None:
        """Wait for a backup's pause, and fail in words if none comes: within ``wait_s``, or
        sooner once the thread ``copy`` that was to raise it has ended (#3193)."""
        until = time.monotonic() + (self.PAUSE_WAIT_S if wait_s is None else wait_s)
        while not migrate.paused() and time.monotonic() < until and (
                copy is None or copy.is_alive()):
            time.sleep(0.02)
        self.assertTrue((migrate.paused() or {}).get("backup"), "the copy's lock is up")

    def test_a_pause_that_never_comes_fails_in_words(self):
        with self.assertRaisesRegex(AssertionError, "the copy's lock is up"):
            self.pause_up(wait_s=0.05)                  # no copy at all: the wait runs out
        ended = threading.Thread(target=lambda: None)
        ended.start()
        ended.join()
        began = time.monotonic()
        with self.assertRaisesRegex(AssertionError, "the copy's lock is up"):
            self.pause_up(ended)                        # its copy died: no waiting it out
        self.assertLess(time.monotonic() - began, self.PAUSE_WAIT_S / 2)
        with backup_pause.copying():
            self.pause_up()                             # and a pause that is up passes

    def test_a_healthy_copy_that_publishes_late_is_waited_for(self):
        # #3205: a loaded runner published a lock after more than the 4 seconds this once
        # waited. On a clock of the test's own, so nothing really sleeps: the pause comes up
        # 4.8 s in, from a copy that is alive throughout.
        now = [100.0]
        clock = types.SimpleNamespace(monotonic=lambda: now[0],
                                      sleep=lambda s: now.__setitem__(0, now[0] + s))
        alive = mock.Mock(is_alive=lambda: True)
        with mock.patch.object(sys.modules[__name__], "time", clock), \
                mock.patch.object(migrate, "paused",
                                  lambda: {"backup": True} if now[0] >= 104.8 else None):
            self.pause_up(alive)
            self.assertGreaterEqual(now[0], 104.8, "it waited for the pause")
            now[0] = 100.0
            with self.assertRaisesRegex(AssertionError, "the copy's lock is up"):
                self.pause_up(alive, wait_s=4.0)        # the old wait gives up on it

    def test_a_redrive_deferred_into_the_fallback_ledger_is_not_spent(self):
        # Round 3, F3: the real gate records a deferral in the host's fallback ledger, not the
        # loop's. The re-drive is run by the real wrapper, as a child, while a backup's copy
        # waits on the watchdog's admission (its lock published, so the child sees the pause).
        # The fallback's own sweep runs too, before the refund on every other pass (its
        # duplicate check then resolves the deferral first) and after it otherwise.
        from diaktoros import config
        from diaktoros.gate import failures
        home = failures.loop_ledger(config.all_loops()[0])
        spare = failures.fallback_ledger()
        self.assertNotEqual(home.path, spare.path)
        scripts, ran = self.root / "scripts", self.root / "gate-ran"
        scripts.mkdir()
        repo_root = Path(__file__).resolve().parents[1]
        (scripts / "gate_reviewer.py").write_text(
            f"import sys\nsys.path.insert(0, {str(repo_root)!r})\n"
            "from diaktoros.gate import failures\n"
            "def gate():\n"
            f"    with open({str(ran)!r}, 'a') as out:\n"
            "        out.write('ran\\n')\n"
            "failures.run('gate_reviewer', gate)\n")
        raw = json.dumps({"action": "opened", "repository": {"full_name": "owner/one"},
                          "pull_request": {"number": 7, "head": {"sha": "a" * 40}}})
        key = failures.fingerprint("gate_reviewer", raw)
        home.record(key, {"gate": "gate_reviewer", "kind": "crash", "repo": "owner/one", "pr": 7,
                          "head": "a" * 40, "error_type": "X", "error": "x",
                          "redrivable": True}, raw)
        real = failures.redrive
        quiet = {"cooldown_s": 0, "emit": lambda line: None}
        passes = []

        def under_a_copy(lg, k, gate, d):
            seen = {}
            thread, _ready = self.later(backup_pause.copying, seen, "copy")
            self.pause_up(thread)
            outcome = real(lg, k, gate, d)
            if len(passes) % 2:          # the fallback's sweep gets there before the refund
                failures.sweep(spare, "h", scripts, **quiet)
            passes.append(thread)
            return outcome
        with mock.patch.object(failures, "redrive", side_effect=under_a_copy):
            for _ in range(failures.MAX_REDRIVES + 2):
                with migrate.admitting():
                    failures.sweep(home, "h", scripts, **quiet)
                passes[-1].join(10)
                failures.sweep(spare, "h", scripts, **quiet)
        self.assertEqual(len(passes), failures.MAX_REDRIVES + 2, "re-driven every sweep")
        self.assertFalse(ran.exists(), "no gate ran during a copy")
        self.assertEqual(home.current(key).get("redrives"), 0, "none spent")
        copy = spare.entries()[key]
        self.assertEqual((copy["kind"], copy["resolved"], copy.get("duplicate_of")),
                         (failures.DEFERRED, True, str(home.path)))
        failures.sweep(home, "h", scripts, **quiet)        # no copy now: the gate runs
        self.assertEqual(ran.read_text(), "ran\n")
        self.assertTrue(home.current(key)["resolved"])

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
                          f"wrote on GitHub{operator_commands.native_step()}, then: "
                          + operator_commands.reconcile(self.db, run), text)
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
        self.assertEqual(review_posts.RESTORED, review_posts.UNKNOWN + restore_settle.IN_FLIGHT)
        self.assertEqual(states(self.db)["r-rev"], ("uncertain", review_posts.RESTORED))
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
                      "gone, which a restored run may never show. Check what it wrote on GitHub"
                      f"{operator_commands.native_step()}, then: "
                      + operator_commands.reconcile(self.db, "r-rev"), text)
        self.assertIn("ACTION NEEDED — 2 uncertain run(s) hold their seats (owner/one fixer, "
                      "owner/one reviewer)", text)
        self.assertEqual(code, 1)

    def restored_with_commands(self, rows, platform="linux"):
        """Restore an archive of ``rows`` (``real_ledger``'s) on ``platform``; return the text
        and each run's printed command, its REASON filled in."""
        real_ledger(self.db, rows)
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        with mock.patch.object(operator_commands, "sys",
                               mock.Mock(platform=platform, executable=sys.executable)):
            _code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        commands = {}
        for line in text.splitlines():
            if line.startswith("restore: run ") and ", then: HERMES_HOME=" in line:
                command = line.split(", then: ", 1)[1].replace("REASON", "checked")
                commands[line.split()[2]] = command
        return text, commands

    def test_the_printed_command_settles_a_restored_run_with_no_launch_intent(self):
        # Round 3, F5: a claim snapshotted before its launch has no PID and no launch intent;
        # the command restore prints for it, run as printed, settles it.
        import subprocess
        text, commands = self.restored_with_commands(
            [("r-claim", "claimed", None, None), ("r-run", "running", None, None)], sys.platform)
        self.assertEqual(sorted(commands), ["r-claim", "r-run"], text)
        bare = {k: v for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "HERMES_HOME", "DIAKTOROS_CONFIG_DIR")}
        for run, command in sorted(commands.items()):
            done = subprocess.run(["bash", "-c", command], cwd=self.root, capture_output=True,
                                  text=True, timeout=60,
                                  env=bare)
            self.assertEqual((done.returncode, done.stdout.strip()), (0, "reconciled"),
                             done.stderr[-800:])
            self.assertEqual(states(self.db)[run][0], "failed")

    def test_a_restore_stopped_after_its_commit_is_finished_by_what_it_says(self):
        """#4113: its runs are uncertain by then, and it never printed their commands. The restore
        it names was refused for them, as was every other way out."""
        import subprocess
        real_ledger(self.db, [("r-claim", "claimed", None, None), ("r-run", "running", None, None)])
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        with mock.patch.object(cli.lifecycle.routes, "restore_entries",
                               side_effect=OSError(28, "No space left on device")):
            code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        self.assertEqual(code, 2, text)
        self.assertIn(f"stays paused until you run `hermes dk restore {out} --force`", text)
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        commands = [line.split(", then: ")[1].replace("REASON", "checked")
                    for line in text.splitlines() if ", then: " in line]
        self.assertEqual(len(commands), 2, text)
        bare = {k: v for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "HERMES_HOME", "DIAKTOROS_CONFIG_DIR")}
        for command in commands:
            subprocess.run(["bash", "-c", command], cwd=self.root, capture_output=True, text=True,
                           timeout=60, env=bare, check=True)
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual((code, migrate.paused()), (1, None), text)       # 1: uncertain again

    def test_only_an_uncertain_run_gets_a_command_in_the_refusal(self):
        """#4118: one in flight is waited for, and a finished one has nothing to settle."""
        real_ledger(self.db, [])
        out = self.root / "b.tar.gz"
        backup.create(out)
        real_ledger(self.db, [(f"r-{state}", state, None) for state in (
            "uncertain", "claimed", "running", "failed", "done")])
        code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertEqual(re.findall(r"\br-\w+", text), ["r-uncertain"] * 2, text)  # line, command

    def test_the_printed_command_survives_a_ledger_path_a_shell_would_split(self):
        # Round 4, F5: the path was interpolated bare, so a space split it into arguments and a
        # shell character ran. The command restore prints (``command``, as settled_lines prints
        # it), pasted into a shell, settles the run. The odd path is a symlink to the real ledger
        # because restore itself refuses one; the command only has to carry it whole.
        import subprocess
        self.restored_with_commands([("r-claim", "claimed", None, None)])
        odd = self.root / "my ledgers; $(touch pwned) 'q'"
        odd.symlink_to(self.db.parent, target_is_directory=True)
        printed = operator_commands.reconcile(odd / self.db.name, "r-claim").replace("REASON", "checked")
        bare = {k: v for k, v in os.environ.items()
                if k not in ("PYTHONPATH", "HERMES_HOME", "DIAKTOROS_CONFIG_DIR")}
        done = subprocess.run(["bash", "-c", printed],
                              cwd=self.root, capture_output=True, text=True, timeout=60,
                              env=bare)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "reconciled"),
                         done.stderr[-800:])
        self.assertEqual(states(self.db)["r-claim"][0], "failed")
        self.assertFalse((self.root / "pwned").exists(), "nothing in the path ran")

    def test_on_macos_the_command_carries_the_native_acknowledgement(self):
        from diaktoros import run_supervisor
        from diaktoros.run_supervisor import recovery
        text, commands = self.restored_with_commands([("r-run", "running", None, None)],
                                                     platform="darwin")
        self.assertIn("on macOS, also stop its native processes (or reboot), which the command "
                      "attests, then: ", text)
        command = shlex.split(commands["r-run"])[5:]     # after the three settings, python, -P
        self.assertEqual(command[-1], "--acknowledge-native-descendants-stopped")
        with mock.patch.object(recovery, "sys", mock.Mock(platform="darwin")):
            with mock.patch.object(sys, "argv", ["x", *command[2:-1]]), \
                    self.assertRaisesRegex(ValueError, "native descendants"):
                run_supervisor.main()           # without the acknowledgement: refused
            with mock.patch.object(sys, "argv", ["x", *command[2:]]), \
                    contextlib.redirect_stdout(io.StringIO()) as said:
                run_supervisor.main()
        self.assertEqual(said.getvalue().strip(), "reconciled")
        self.assertEqual(states(self.db)["r-run"][0], "failed")

    def test_a_restored_run_whose_pid_is_live_or_an_unmarked_one_is_still_refused(self):
        # The command takes the operator's word only for the missing launch intent of a row a
        # restore marked: a live PID still blocks, and so does an ordinary row with no intent.
        from diaktoros.run_supervisor import Supervisor
        _text, commands = self.restored_with_commands([("r-live", "running", None),
                                                       ("r-gone", "running", None, None)])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE runs SET error='lost worker' WHERE id='r-gone'")
        con.commit()
        con.close()
        sup = Supervisor(self.db, existing_only=True)
        with self.assertRaisesRegex(ValueError, "worker PID exists"):
            sup.reconcile_uncertain("r-live", reason="checked", acknowledge_no_live_worker=True,
                                    acknowledge_native_descendants_stopped=True)      # macOS asks
        with self.assertRaisesRegex(ValueError, "missing launch intent"):
            sup.reconcile_uncertain("r-gone", reason="checked", acknowledge_no_live_worker=True,
                                    acknowledge_native_descendants_stopped=True)
        self.assertEqual([states(self.db)[r][0] for r in ("r-live", "r-gone")],
                         ["uncertain", "uncertain"])

    def test_a_restored_reviewer_holds_its_slot(self):
        # Round 3, F6: read back like a lost review post, but it keeps its reviewer slot, as
        # restore says: with one slot, another PR's review waits.
        from diaktoros import seat_holds
        from diaktoros.run_supervisor import claim_reads, review_posts
        real_ledger(self.db, [("r-rev", "running", None), ("r-next", "pending", None)])
        con = sqlite3.connect(self.db)
        con.execute("UPDATE runs SET seat='reviewer', generation='g1'")
        con.execute("INSERT INTO review_receipts (run_id, state, generation, principal_id, "
                    "created, attempt) VALUES ('r-rev', 'claimed', 'g1', 1, 0, 'att-1')")
        con.commit()
        con.close()
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.wipe()
        _code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=False)
        self.assertIn("r-rev for owner/one#7 (reviewer) was in flight when the backup was "
                      "taken: now uncertain and holding its seat.", text)
        self.assertEqual([r["id"] for r in seat_holds.occupants(self.db, "owner/one", "reviewer")],
                         ["r-rev"])
        self.assertFalse(review_posts.frees_seat(review_posts.RESTORED))
        self.assertTrue(review_posts.frees_seat(review_posts.UNKNOWN + "lost"))
        worker = mock.Mock()
        worker._capacity_for.return_value = 1
        con = sqlite3.connect(self.db)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute("SELECT * FROM runs WHERE id='r-next'").fetchone()
            self.assertTrue(claim_reads.ClaimReads._blocked(worker, con, row),
                            "PR 8's review waits behind the restored one")
            con.execute("UPDATE runs SET error=? WHERE id='r-rev'",
                        (review_posts.UNKNOWN + "lost",))
            self.assertFalse(claim_reads.ClaimReads._blocked(worker, con, row),
                             "a lost post (#1927) still holds only its PR")
        finally:
            con.close()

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

    def test_a_turn_that_ends_during_the_copy_loses_no_finding_without_a_word(self):
        """#3173: the ledger is snapshotted before the files are read. The other way round, this
        turn's review would be finished in the ledger and its findings nowhere, without a word.
        #4142: and before they are listed, or a loop's first findings file is not in the list."""
        loop = config.load_id("one")
        st, kept = state_mod.state_for(loop), self.state / "findings.json"
        snapshot, out = backup._snapshot_ledger, self.root / "b.tar.gz"

        def it_ends():
            findings.record(loop, 7, "a" * 40, "F1 [correctness]: x.py:1: wrong\n", review=99)
            with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE runs SET state='succeeded'")
        before, after = (lambda *a: (it_ends(), snapshot(*a))), (lambda *a: (snapshot(*a), it_ends()))
        for first in (True, False):
            for ends, state in ((before, "succeeded"), (after, "uncertain")):
                with self.subTest(first_findings=first, run=state):
                    kept.unlink(missing_ok=True)
                    out.unlink(missing_ok=True)
                    if not first:
                        st.findings_put(3, {"findings": {}, "last_head": "b" * 40, "last_review": 1})
                    real_ledger(self.db, [("r-rev", "running", None)])
                    with mock.patch.object(backup, "_snapshot_ledger", ends):
                        backup.create(out)
                    kept.unlink()                    # what is there afterwards is the archive's
                    self.db.unlink()
                    _code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
                    self.assertEqual(states(self.db)["r-rev"][0], state)
                    self.assertEqual("run r-rev for owner/one#7 (fixer) was in flight" in text,
                                     state == "uncertain", text)
                    self.assertEqual(st.findings_get(7).get("last_review"), 99, text)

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
