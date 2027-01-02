"""#3842: a restore puts the run ledger's rows into the live file, as one SQLite transaction.

It used to swap the file, and a program that had the old one open could write to a deleted ledger
or put old pages in the restored one. Uses the ``test_restore_undo_covers`` fixture, and other
processes: SQLite's locks do not show inside one.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
import test_restore_undo_covers as covers  # noqa: E402
from diaktoros import cli, config, util  # noqa: E402
from diaktoros.state import backup, migrate, restore_settle, restore_undo  # noqa: E402

LIVE, SAVED = covers.LIVE, covers.SAVED
INSERT, EMPTY = "INSERT INTO late VALUES (99)", "PRAGMA wal_checkpoint(TRUNCATE)"
MADE = [f"DROP TABLE IF EXISTS {name}" for name in ("new", "a", "b")]    # what a test added
PROGRAM = (
    "import sqlite3, sys\ncon = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=0)\n"
    "for line in sys.stdin:\n    try:\n        con.execute(line).fetchall()\n"
    "        print('ok', flush=True)\n    except sqlite3.Error as exc:\n"
    "        print(exc, flush=True)\ncon.close()\n")


class Ledger(covers.Fixture):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(restore_undo, "LOCK_WAIT_S", 0.05)
        patch.start()
        self.addCleanup(patch.stop)

    def sql(self, *statements: str) -> list:
        """What the last of ``statements`` answers, on a connection of its own."""
        with contextlib.closing(sqlite3.connect(self.db, isolation_level=None)) as con:
            return [con.execute(statement).fetchall() for statement in statements][-1]

    def save(self, rows=(), mode="WAL") -> None:
        """An archive whose table ``late`` holds ``rows``."""
        self.sql(f"PRAGMA journal_mode={mode}", "CREATE TABLE IF NOT EXISTS late (x)", *MADE,
                 "DELETE FROM late", *(f"INSERT INTO late VALUES ({row})" for row in rows))
        self.archive.unlink(missing_ok=True)
        backup.create(self.archive)

    def live(self, rows=(), mode="WAL") -> None:
        """The live install as it is before the restore: other rows, another queue, no pause."""
        migrate.marker_path().unlink(missing_ok=True)
        self.sql(f"PRAGMA journal_mode={mode}", *MADE, "DELETE FROM late",
                 *(f"INSERT INTO late VALUES ({row})" for row in rows))
        self.queue.write_text(LIVE)

    @contextlib.contextmanager
    def another_program(self, *first: str):
        """Another process that has the ledger open: yields what runs a statement there."""
        with subprocess.Popen([sys.executable, "-c", PROGRAM, str(self.db)], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
            def run(statement: str) -> str:
                print(statement, file=other.stdin, flush=True)
                return other.stdout.readline().strip()
            for statement in first:
                self.assertEqual(run(statement), "ok")
            yield run

    def assert_is(self, rows: list, queue: str) -> None:
        """The ledger holds ``rows`` and is whole, the queue is ``queue``, nothing is left over."""
        self.assertEqual([x for x, in self.sql("SELECT x FROM late")], rows)
        self.assertEqual(self.sql("PRAGMA integrity_check"), [("ok",)])
        self.assertEqual(self.queue.read_text(), queue)
        self.assertEqual([p.name for p in self.home.rglob(".*restore-*")], [])


class AnotherProgram(Ledger):
    def test_a_connection_that_was_open_goes_on_with_the_restored_rows(self):
        """#3842, #3833: used before the restore or not, and with the restored ledger in use, so
        that its ``-wal`` holds page 1. It reported a commit that was lost, or put old pages over
        the restored rows."""
        for saved in ("WAL", "DELETE"):
            self.save(range(3000), saved)
            for live in ("WAL", "DELETE"):
                for first in ((), ("SELECT * FROM late",)):
                    with self.subTest(archive=saved, live=live, first=first):
                        self.live([1], live)
                        inode = self.db.stat().st_ino
                        with self.another_program(*first) as old:
                            code, text = self.restore()
                            self.assertEqual(code, 0, text)
                            with self.another_program("CREATE TABLE new (x)"):
                                self.assertEqual(old("INSERT INTO late VALUES (9999)"), "ok")
                        self.assert_is([*range(3000), 9999], SAVED)
                        self.assertEqual(self.db.stat().st_ino, inode)

    def restore_used(self, at: int, use, fails: bool) -> tuple[int, str, bool]:
        """Restore, with ``use`` called before step ``at`` of ``put_files``: each look at a file,
        link, open of a ledger and page copied, and the start of a rollback. ``fails``: at the
        last look, which is under the ledger's lock."""
        steps, looks, connect, put_files = [], [], sqlite3.connect, backup.put_files

        def before(real):
            def call(*a, **kw):
                if len(steps) == at:
                    use()
                steps.append(real)
                return real(*a, **kw)
            return call

        class Stepped(sqlite3.Connection):
            def backup(self, target, *, progress=None, **kw):
                super().backup(target, progress=progress and before(progress), **kw)

        def look(*a, real=restore_undo.require_untouched):
            looks.append(a)
            if fails and len(looks) == 2:
                raise OSError(28, "No space left on device")
            real(*a)

        def put(*a):
            with mock.patch.object(restore_undo, "require_untouched", before(look)), \
                    mock.patch.object(sqlite3, "connect", before(
                        lambda *a, **kw: connect(*a, factory=Stepped, **kw))), \
                    mock.patch.multiple(
                        restore_undo, require_same=before(restore_undo.require_same),
                        put_new=before(restore_undo.put_new),
                        roll_back=before(restore_undo.roll_back)):
                return put_files(*a)
        with mock.patch.object(backup, "put_files", put):
            return *self.restore(), len(steps) > at

    def test_the_ledger_used_at_any_step_of_the_restore_loses_no_row(self):
        """#3838, #3870, #3892, #3894: a commit was reported, and was in no file afterwards."""
        self.save()
        for first, uses in (((), [INSERT]), ((EMPTY,), [INSERT, EMPTY]),
                            (("PRAGMA locking_mode=EXCLUSIVE",), [INSERT]),
                            (("CREATE TABLE a (x)", "CREATE TABLE b (x)"),
                             ["PRAGMA journal_mode=DELETE"])):
            for fails in (False, True):
                codes = set()
                for at in range(60):
                    with self.subTest(first=first, uses=uses, fails=fails, at=at):
                        self.live([1])
                        said = []
                        with self.another_program(*first) as run:
                            code, text, reached = self.restore_used(
                                at, lambda run=run, uses=uses, said=said: said.extend(map(run, uses)),
                                fails)
                            after = run("INSERT INTO late VALUES (98)")
                        late = [99] if uses[0] == INSERT and said[:1] == ["ok"] else []
                        self.assertEqual(after, "ok")
                        self.assertIn(code, (0, 2), text)
                        self.assertNotIn("could not be undone", text)
                        if fails:
                            self.assertEqual(code, 2, text)
                        self.assert_is([1, *late, 98] if code else [*late, 98],
                                       LIVE if code else SAVED)
                        codes.add(code)
                    for old in self.undo_archives():
                        old.unlink()
                    if not reached:
                        break
                self.assertFalse(reached)
                self.assertEqual(codes, {2} if fails else {0, 2})

    def test_a_transaction_open_across_the_restore_stops_it(self):
        """#3869, #3893: its commit was reported afterwards, and in no file."""
        self.save()
        for mode in ("WAL", "DELETE"):
            with self.subTest(mode=mode):
                self.live([1], mode)
                with self.another_program("BEGIN IMMEDIATE", INSERT) as run:
                    code, text = self.restore()
                    self.assertEqual((code, run("COMMIT")), (2, "ok"), text)
                self.assertIn(f"another program has {self.db} locked; run restore again when", text)
                self.assert_is([1, 99], LIVE)

    def test_what_another_program_puts_in_a_ledger_that_was_not_there_is_kept(self):
        """An empty one is put there for the rows to go in, and SQLite clears what an old one left."""
        self.save([1])
        real = restore_undo.put_rows
        for commits in (False, True):
            with self.subTest(commits=commits):
                self.live([2])
                with contextlib.closing(sqlite3.connect(self.db)) as con:
                    con.execute("INSERT INTO late VALUES (3)")
                    con.commit()
                    wal = Path(f"{self.db}-wal").read_bytes()
                self.assertGreater(len(wal), 0)
                self.db.unlink()
                Path(f"{self.db}-wal").write_bytes(wal)

                def put(*a, commits=commits):
                    if commits:
                        self.sql("CREATE TABLE late (x)", INSERT)
                    real(*a)
                with mock.patch.object(restore_undo, "put_rows", put):
                    code, text = self.restore()
                self.assertEqual(code, 2 if commits else 0, text)
                self.assertEqual("another program wrote it" in text, commits)
                self.assert_is([99] if commits else [1], LIVE if commits else SAVED)


class TheCopy(Ledger):
    def test_the_archives_page_size_does_not_matter(self):
        for size in (1024, 65536):
            self.sql("PRAGMA journal_mode=DELETE", f"PRAGMA page_size={size}", "VACUUM")
            self.save([1, 2])
            self.sql("PRAGMA journal_mode=DELETE", "PRAGMA page_size=4096", "VACUUM")
            for mode in ("WAL", "DELETE"):
                with self.subTest(size=size, mode=mode):
                    self.live([3], mode)
                    code, text = self.restore()
                    self.assertEqual(code, 0, text)
                    self.assert_is([1, 2], SAVED)
                    self.assertEqual(self.sql("PRAGMA page_size"), [(4096,)])

    def test_a_copy_that_is_damaged_once_it_is_ready_writes_nothing(self):
        """After its commit there is no way back, so it is read again after each change to it."""
        self.save([1])
        for owner, name, step in ((restore_settle, "settle", restore_settle.settle),
                                  (restore_undo, "_fit", restore_undo._fit)):
            def damage(copy, *a, real=step):
                answer = real(copy, *a)
                with copy.open("r+b") as file:
                    file.seek(-4096, os.SEEK_END)
                    file.write(b"\xff" * 4096)
                return answer
            with self.subTest(name):
                self.live([2])
                with mock.patch.object(owner, name, damage):
                    code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assertIn(f"cannot restore: {self.db}: the ledger snapshot", text)
                self.assertIn("nothing was written", text)
                self.assertIsNone(migrate.migrating())
                self.assert_is([2], LIVE)

    def test_the_rows_are_on_disk_when_they_are_committed(self):
        """A power loss: the connection syncs whatever SQLite was built to do, as the supervisor's
        does, and the other files and their names are on disk before."""
        self.save([1])
        self.live([2])
        connect, sync, levels, synced = sqlite3.connect, os.fsync, [], set()

        class Lax(sqlite3.Connection):
            def backup(self, target, **kw):
                levels.append((*target.execute("PRAGMA synchronous").fetchone(),
                               {self_queue, self_state} <= synced))
                super().backup(target, **kw)

        def lax(*a, **kw):
            con = connect(*a, factory=Lax, **kw)
            con.execute("PRAGMA synchronous=OFF")
            return con

        def fsync(fd):
            at = os.fstat(fd)
            synced.add((at.st_dev, at.st_ino))
            sync(fd)
        real = restore_undo.put_rows

        def put(*a):
            nonlocal self_queue
            self_queue = self.queue.stat().st_dev, self.queue.stat().st_ino
            with mock.patch.object(sqlite3, "connect", lax):
                real(*a)
        self_queue, self_state = None, (self.state.stat().st_dev, self.state.stat().st_ino)
        with mock.patch.object(restore_undo, "put_rows", put), mock.patch.object(os, "fsync", fsync):
            code, text = self.restore()
        self.assertEqual((code, levels), (0, [(2, True)]), text)

    def test_an_archive_of_a_ledger_without_a_table_is_looked_at_before_its_commit(self):
        """Its one page would be copied and committed in one step. ``auto_vacuum=FULL`` cut it back
        to one (#4116): the live rows went, and the restore said that nothing had changed."""
        real = restore_undo.put_rows
        for auto in ("NONE", "FULL", "INCREMENTAL"):
            with self.subTest(auto):
                self.sql(*(f"DROP TABLE {name}" for name, in self.sql(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")),
                    "PRAGMA journal_mode=WAL", f"PRAGMA auto_vacuum={auto}", "VACUUM")
                self.assertEqual(self.sql("PRAGMA page_count"), [(1,)])
                self.archive.unlink(missing_ok=True)
                backup.create(self.archive)
                self.sql("CREATE TABLE late (x)")
                self.live([1])
                with mock.patch.object(restore_undo, "put_rows",
                                       lambda *a: (self.sql(INSERT), real(*a))):
                    code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assert_is([1, 99], LIVE)
                code, text = self.restore()
                self.assertEqual((code, self.sql("SELECT name FROM sqlite_master")), (0, []), text)

    def on_disk(self) -> tuple[int, str, list]:
        """Restore, and what was not synced to disk by then when the rows commit: the undo archive,
        and the parent of it and of each directory made on the way."""
        sync, mkdir, real = os.fsync, os.mkdir, restore_undo.put_rows
        late, made = [], []

        def at(path):
            seen = os.stat(path)
            return seen.st_dev, seen.st_ino

        def make(path, *a, **kw):
            mkdir(path, *a, **kw)
            if not Path(path).is_relative_to(tempfile.gettempdir()) or self.root in Path(path).parents:
                made.append(Path(path))
                late.append(at(Path(path).parent))

        def fsync(fd):
            sync(fd)
            late[:] = [path for path in late if path != at(fd)]

        class Live(sqlite3.Connection):
            def backup(live, *a, **kw):
                left.extend(late)
                super().backup(*a, **kw)

        def put(*a):
            connect = sqlite3.connect
            with mock.patch.object(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Live, **kw)):
                real(*a)
        left, create = [], backup._open_new

        def new(*a):
            fd, out = create(*a)
            late.extend([at(out), at(out.parent)])
            return fd, out
        with mock.patch.object(os, "fsync", fsync), mock.patch.object(os, "mkdir", make), \
                mock.patch.object(backup, "_open_new", new), \
                mock.patch.object(restore_undo, "put_rows", put):
            code, text = self.restore()
        self.made = made
        return code, text, left

    def test_what_undoes_it_and_every_new_directory_are_on_disk_when_the_rows_commit(self):
        """#4117: after a power loss the rows are the archive's for good, so the one copy of the
        old ones has to be there, and so has each directory on the way to what was put back."""
        self.save([1])
        whole, inner = self.archive, self.root / "inner.tar.gz"     # one with no file right in the
        tb.rewrite_manifest(whole, inner, lambda manifest: manifest.update(    # home, which syncs it
            files=[e for e in manifest["files"] if Path(e["path"]).parent != self.home]))
        backup.backups_dir().mkdir(exist_ok=True)
        for archive, gone in ((inner, [self.home / "state"]), (whole, [self.home / "state"]),
                              (whole, [self.state.parent, backup.backups_dir()]),
                              (whole, [self.home, config.config_dir()])):
            self.archive = archive
            with self.subTest(archive.name, gone=[path.name for path in gone]):
                if self.db.parent.is_dir():
                    self.live([2])
                for path in gone:
                    shutil.rmtree(path, ignore_errors=True)
                code, text, late = self.on_disk()
                self.assertEqual((code, late), (0, []), text)
                self.assertTrue(set(gone) <= set(self.made), self.made)
                self.assertEqual(self.sql("SELECT x FROM late"), [(1,)])

    def test_an_archive_that_lists_two_ledgers_is_refused(self):
        good = self.root / "good.tar.gz"
        backup.create(good)
        tb.rewrite_manifest(good, self.archive, lambda manifest: next(
            entry for entry in manifest["files"] if entry["path"] == str(self.queue)).update(
                kind="ledger"))
        with mock.patch.object(backup, "verify", return_value=(1, [])):
            code, text = self.restore()
        self.assertEqual(code, 2, text)
        self.assertIn("lists more than one run ledger; nothing was written", text)

    def test_a_hard_link_and_the_mode_of_the_ledger_are_kept(self):
        """#3850: the link's file was blanked."""
        self.save([1])
        self.live([2])
        link = self.root / "link.sqlite"
        os.link(self.db, link)
        self.db.chmod(0o640)
        self.assertEqual(self.restore()[0], 0)
        self.assertTrue(link.samefile(self.db))
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o640)
        self.assert_is([1], SAVED)

    def test_a_ledger_behind_a_symlink_is_not_written(self):
        """There from the start, or put there at the last moment; also one that leads nowhere."""
        self.save([1])
        elsewhere, real = self.root / "elsewhere.sqlite", restore_undo.put_rows
        for when in ("before", "late", "late, dangling"):
            with self.subTest(when):
                self.live([2])

                def link(when=when):
                    if "dangling" in when:
                        self.db.rename(self.root / "kept.sqlite")
                    else:
                        self.db.rename(elsewhere)
                    self.db.symlink_to(elsewhere)

                def put(*a, link=link):
                    link()
                    real(*a)
                if when == "before":
                    link()
                    code, text = self.restore()
                    self.assertIn("behind a symlink", text)
                    self.assertIn("nothing was written", text)
                else:
                    with mock.patch.object(restore_undo, "put_rows", put):
                        code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assertTrue(self.db.is_symlink())
                self.assertEqual(self.db.exists(), "dangling" not in when)
                self.db.unlink()
                (elsewhere if elsewhere.exists() else self.root / "kept.sqlite").rename(self.db)
                self.assert_is([2], LIVE)


class Stopped(Ledger):
    """The other files are in, and the ledger's rows are not, or just are."""

    def setUp(self):
        super().setUp()
        self.save([1])
        self.live([2])
        self.again = f"`hermes dk restore {self.archive} --force`"

    def killed(self, **kw) -> None:
        """A restore in another process, killed (as by a power loss) before the rows go in."""
        pid = os.fork()
        if not pid:
            with mock.patch.object(restore_undo, "put_rows",
                                   lambda *a: os.kill(os.getpid(), signal.SIGKILL)):
                self.restore(**kw)
            os._exit(1)
        self.assertEqual(os.waitpid(pid, 0)[1], signal.SIGKILL)
        self.assertEqual(self.queue.read_text(), SAVED)
        self.assertEqual(self.sql("SELECT x FROM late"), [(2,)])

    def test_a_restore_that_was_killed_stays_paused_and_says_what_to_do(self):
        self.killed()
        self.assertTrue(migrate.dead(migrate.paused()))
        said = migrate.describe(migrate.paused())
        self.assertIn("a restore", said)
        self.assertIn(f"Run {self.again} to finish it", said)
        self.assertNotIn("migrate", said)

    def test_migrate_does_not_lift_the_pause_of_a_restore_that_was_killed(self):
        self.killed()
        held = migrate.migrating()
        code, text = self.run_cmd(cli.cmd_migrate, dry_run=False)
        self.assertEqual((code, migrate.migrating()), (2, held), text)
        self.assertIn(self.again, text)

    def test_the_restore_it_names_finishes_it(self):
        self.killed()
        code, text = self.restore()
        self.assertEqual((code, migrate.paused()), (0, None), text)
        self.assertEqual(self.sql("SELECT x FROM late"), [(1,)])

    def test_its_pre_restore_backup_undoes_it(self):
        self.killed()
        code, text = self.restore(self.undo_archives()[0])
        self.assertEqual((code, migrate.paused()), (0, None), text)
        self.assertEqual((self.queue.read_text(), self.sql("SELECT x FROM late")), (LIVE, [(2,)]))

    def test_a_backup_of_a_half_restored_install_comes_back_as_paused_as_it_was(self):
        self.killed()
        self.assertEqual(self.restore()[0], 0)
        half = max(self.undo_archives(), key=lambda path: path.stat().st_mtime_ns)
        code, text = self.restore(half)
        self.assertEqual(code, 1, text)
        self.assertIn(f"run {self.again}", text)
        self.assertIn(self.again, migrate.describe(migrate.paused()))

    def test_rows_that_cannot_go_in_leave_everything_as_it_was(self):
        """SQLite's own error, in the copy: this one refuses another page size in a WAL ledger."""
        self.sql("PRAGMA journal_mode=DELETE", "PRAGMA page_size=8192", "VACUUM",
                 "PRAGMA journal_mode=WAL")
        with self.another_program("SELECT * FROM late") as run:
            with mock.patch.object(restore_undo, "_fit"):
                code, text = self.restore()
            self.assertEqual(code, 2, text)
            self.assertEqual(run(INSERT), "ok")
        self.assert_is([2, 99], LIVE)
        self.assertIsNotNone(migrate.paused())
        self.assertIn(f"the install stays paused until you run {self.again}", text)

    def test_a_commit_that_fails_takes_everything_back(self):
        """The disk fills as the last page goes in, and a file of the copy's own is left."""
        connect, real = sqlite3.connect, restore_undo.put_rows

        class Full(sqlite3.Connection):
            def backup(self, target, *, progress, **kw):
                def step(status, remaining, total):
                    progress(status, remaining, total)
                    if remaining == 1:
                        raise sqlite3.OperationalError("database or disk is full")
                super().backup(target, progress=step, **kw)

        def put(staged, *a):
            Path(f"{staged}-journal").touch()
            with mock.patch.object(sqlite3, "connect",
                                   lambda *a, **kw: connect(*a, factory=Full, **kw)):
                real(staged, *a)
        with mock.patch.object(restore_undo, "put_rows", put):
            code, text = self.restore()
        self.assertEqual(code, 2, text)
        self.assertIn("database or disk is full; the install stays paused", text)
        self.assert_is([2], LIVE)

    def test_an_empty_ledger_put_there_for_the_rows_is_taken_out_again(self):
        """Also one that SQLite wrote to and emptied: nothing of another program's is in it."""
        self.db.unlink()

        def put(_staged, target, *a):
            os.utime(target, (1, 1))
            raise OSError(28, "No space left on device")
        with mock.patch.object(restore_undo, "put_rows", put):
            code, text = self.restore()
        self.assertEqual((code, self.db.exists()), (2, False), text)
        self.assertNotIn("could not be undone", text)

    def test_an_interrupt_as_the_rows_go_in_leaves_all_old_or_all_new(self):
        """#4109: a Ctrl-C at each moment around the last page and the commit. It was taken for
        committed a little early: the archive's files stayed beside the old ledger. With another
        thread in the process, which takes a signal this one has masked."""
        end = threading.Event()
        threading.Thread(target=end.wait, daemon=True).start()
        self.addCleanup(end.set)
        handler = signal.getsignal(signal.SIGINT)
        connect, real = sqlite3.connect, restore_undo.put_rows
        last, done = (lambda status, left: left == 1), (lambda status, left: status == sqlite3.SQLITE_DONE)
        for when, late, new in ((last, False, False), (last, True, True), (done, False, True),
                                (done, True, True)):
            class Interrupted(sqlite3.Connection):
                def backup(self, target, *, progress, when=when, late=late, **kw):
                    def step(status, left, total):
                        if when(status, left) and not late:
                            os.kill(os.getpid(), signal.SIGINT)
                        progress(status, left, total)
                        if when(status, left) and late:
                            os.kill(os.getpid(), signal.SIGINT)
                    super().backup(target, progress=step, **kw)

            def put(*a, kind=Interrupted):
                with mock.patch.object(sqlite3, "connect",
                                       lambda *a, **kw: connect(*a, factory=kind, **kw)):
                    real(*a)
            with self.subTest(at="the commit" if when is done else "the last page", late=late):
                self.live([2])
                with mock.patch.object(restore_undo, "put_rows", put), \
                        self.assertRaises(KeyboardInterrupt):
                    self.restore()
                self.assert_is(*(([1], SAVED) if new else ([2], LIVE)))
                self.assertEqual(bool(migrate.migrating()["restore"]), new)
                self.assertIs(signal.getsignal(signal.SIGINT), handler)

    def test_a_restore_in_another_thread_goes_through(self):
        """No signal handler may be set there, and no Ctrl-C comes."""
        done = []
        other = threading.Thread(target=lambda: done.append(self.restore()))
        other.start()
        other.join()
        self.assertEqual(done[0][0], 0, done)
        self.assert_is([1], SAVED)

    def test_the_command_that_finishes_it_allows_the_directories_this_one_was_allowed(self):
        """#4110: a loop's state directory outside the home."""
        away = self.root / "away dir"
        self.state.rename(away)
        self.config.write_text(json.dumps({**json.loads(self.config.read_text()),
                                           "state_dir": str(away)}))
        self.state, self.queue = away, away / "queue.json"
        self.queue.write_text(SAVED)
        self.save([1])
        self.live([2])
        self.killed(allow_state_dir=[str(away)])
        [command] = re.findall("`(hermes dk restore .*?)`", migrate.describe(migrate.paused()))
        parser = argparse.ArgumentParser()
        cli.lifecycle.add_restore(parser.add_subparsers())
        args = parser.parse_args(shlex.split(command)[2:])
        self.assertEqual(args.allow_state_dir, [str(away)])
        code, text = self.restore(args.file, allow_state_dir=args.allow_state_dir)
        self.assertEqual((code, migrate.paused()), (0, None), text)


class NothingChanged(Ledger):
    """Review of #4108, F1: a restore that stops with the live install as it was keeps the pause,
    as any, but it need not be finished to end it."""

    def setUp(self):
        super().setUp()
        self.save([1])
        self.live([2])
        self.before = self.unchanged()

    def unchanged(self) -> dict:
        now = self.install()
        for path in (*self.undo_archives(), migrate.marker_path(), f"{self.db}-wal", f"{self.db}-shm"):
            now.pop(str(path), None)             # a read makes the last two, with nothing in them
        return now

    def stop(self, where, name, error) -> None:
        with mock.patch.object(where, name, side_effect=error):
            try:
                code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.said = text
            except KeyboardInterrupt:
                self.said = migrate.describe(migrate.paused())

    def assert_migrate_ends_the_pause(self) -> None:
        self.assertIn(f"run `hermes dk restore {self.archive} --force`, or `hermes dk migrate` to go "
                      "on without it", self.said)
        self.assertNotIn("some files", migrate.describe(migrate.paused()))
        self.archive.unlink()                    # also with no archive left to put back
        with mock.patch.object(cli.lifecycle, "_migrate", return_value=0):
            code, text = self.run_cmd(cli.cmd_migrate, dry_run=False)
        self.assertEqual((code, migrate.paused()), (0, None), text)
        self.assertEqual(self.unchanged() == self.before, True)      # a diff would be megabytes
        self.assert_is([2], LIVE)

    def test_stopped_in_its_reads_or_its_own_backup_or_put_back_whole(self):
        for where, name, error in (
                (backup, "verify", KeyboardInterrupt), (backup, "create", KeyboardInterrupt),
                (restore_undo, "make_ready", KeyboardInterrupt),
                (restore_undo, "put_rows", KeyboardInterrupt),
                (restore_undo, "put_rows", OSError(28, "No space left on device"))):
            with self.subTest(name, error=error):
                self.save([1])
                self.live([2])
                self.before = self.unchanged()
                self.stop(where, name, error)
                self.assert_migrate_ends_the_pause()

    def test_a_ctrl_c_as_a_live_file_is_set_aside_puts_it_back(self):
        """It came before the move was noted, and left the install without that file."""
        real = util.set_aside

        def then(*a):
            aside = real(*a)
            os.kill(os.getpid(), signal.SIGINT)
            return aside
        self.stop(util, "set_aside", then)
        self.assert_migrate_ends_the_pause()

    def test_what_could_not_be_put_back_has_to_be_finished(self):
        with mock.patch.object(restore_undo, "roll_back", return_value=["queue.json"]):
            self.stop(restore_undo, "put_rows", OSError(28, "No space left on device"))
        self.assertIn(f"stays paused until you run `hermes dk restore {self.archive} --force`\n",
                      self.said)
        self.assertEqual(self.run_cmd(cli.cmd_migrate, dry_run=False)[0], 2)

    def test_a_restore_left_half_done_before_it_is_still_to_be_finished(self):
        """Stopped early, or refused: the marker goes on naming the one before."""
        first = {"pid": 1, "started": 1, "restore": ["/first.tar.gz"]}
        for stop in ((backup, "verify", KeyboardInterrupt), (backup, "verify", OSError(5, "I/O error")),
                     (restore_undo, "put_rows", KeyboardInterrupt)):
            with self.subTest(stop):
                migrate.rewrite(first)
                self.stop(*stop)
                self.assertIn("`hermes dk restore /first.tar.gz --force` to finish it",
                              migrate.describe(migrate.paused()))
                self.assertEqual(self.run_cmd(cli.cmd_migrate, dry_run=False)[0], 2)

    def test_a_ctrl_c_as_the_marker_is_rewritten_leaves_it_as_it_was(self):
        """#4114: before the first live write, yet it said that files may be the archive's."""
        real, done = migrate.rewrite, []

        def then(info):
            real(info)
            if not done:
                done.append(True)
                os.kill(os.getpid(), signal.SIGINT)
        self.stop(migrate, "rewrite", then)
        self.assertTrue(done)
        self.assert_migrate_ends_the_pause()

    def test_a_marker_that_cannot_be_rewritten_stops_it_before_it_writes(self):
        self.stop(migrate, "rewrite", OSError(28, "No space left on device"))
        self.assertIn("No space left on device; nothing was written", self.said)
        self.assertIsNone(migrate.paused())
        self.assertEqual(self.unchanged() == self.before, True)

    def test_what_a_restore_says_to_run_is_what_its_marker_says(self):
        """Review of #4108, F2: it was worded from the archive's own record, options included."""
        odd = self.root / "odd.tar.gz"
        for record, said in (({"restore": ["/b.gz", "--allow-state-dir", "/x"]},
                              "`hermes dk restore /b.gz --force`"),
                             ({"untouched": ["/b.gz", "--allow-state-dir", "/x"]}, "`hermes dk migrate`")):
            with self.subTest(record):
                self.live([2])
                odd.unlink(missing_ok=True)
                tb.rewrite_manifest(self.archive, odd, lambda manifest, record=record: manifest.update(
                    migrating={"pid": 1, "started": 1, **record}))
                code, text = self.restore(odd)
                self.assertEqual(code, 1, text)
                self.assertIn(f"marker; run {said} to finish", text)
                self.assertNotIn("--allow-state-dir", text)
                self.assertIn(said.strip("`"), migrate.describe(migrate.paused()) + migrate.finish(
                    migrate.migrating()))

    def test_a_marker_an_archive_brings_names_no_directory_to_allow(self):
        """An archive is input from outside: what it says to run asks for that again."""
        for half, said in ((["/a b.tar.gz", "--allow-state-dir", "/x"], "`hermes dk restore '/a b.tar.gz' --force`"),
                           (7, "`hermes dk migrate`"), ("/a", "`hermes dk migrate`")):
            with self.subTest(half):
                migrate.keep_paused({"pid": 1, "started": 1, "restore": half})
                self.assertEqual(migrate.finish(migrate.migrating()), said)


if __name__ == "__main__":
    unittest.main()
