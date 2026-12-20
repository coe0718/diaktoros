"""#3204: a backup waits on the home and its parents only for starts, not for other programs.

Before copying, a backup waited for an exclusive lock on the admission lock and on the home and
every parent of it up to ``/`` (#1053 F7). Any program holding a lock on one of them for its own
reasons held every backup for ``ADMIT_WAIT_S`` and then refused it, saying work was starting.
Now a lock held exclusive elsewhere is passed (no start's shared hold can stand beside it), and
once one backup has waited every directory out, the seal beside the admission lock lets later
backups wait on the lock alone. The refusal names what it waited on.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import fcntl
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from diaktoros.state import backup, backup_pause, migrate


@contextlib.contextmanager
def held(path: Path, how: int):
    """``path`` (a directory) locked ``how`` through another open file, as another program would."""
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(fd, how)
        yield
    finally:
        os.close(fd)


class AdmissionHomes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name)
        self.home = self.top / "home"
        self.home.mkdir()
        patch = mock.patch.object(migrate, "marker_path",
                                  return_value=self.home / "state" / "migrate.marker")
        patch.start()
        self.addCleanup(patch.stop)
        self.seal = self.home / "state" / migrate.ADMISSION_SEAL

    def backup_waits(self, wait: float = 0.3) -> float:
        """Seconds a backup took to get past its waits, ``ADMIT_WAIT_S`` set to ``wait``."""
        began = time.monotonic()
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", wait), backup_pause.copying():
            self.assertTrue(migrate.paused()["backup"])
        return time.monotonic() - began

    def test_another_programs_exclusive_lock_on_a_parent_never_holds_a_backup(self):
        # The issue's container: a program held a write flock on ``/``; the first backup waited
        # ``ADMIT_WAIT_S`` and refused. No start can hold a directory held exclusive.
        with held(self.top, fcntl.LOCK_EX), held(self.home, fcntl.LOCK_EX):
            self.assertLess(self.backup_waits(wait=30), 5)
        self.assertTrue(self.seal.exists(), "every directory was waited out")

    def test_a_shared_lock_on_a_parent_holds_only_a_backup_before_the_seal(self):
        # A shared hold may be a start's made before the state directory existed (F7), so an
        # unsealed backup still waits it out, and refuses naming it; once sealed, none waits.
        with held(self.top, fcntl.LOCK_SH):
            with self.assertRaises(backup.BackupError) as caught:
                self.backup_waits()
            self.assertFalse(self.seal.exists(), "a refused backup seals nothing")
        why = str(caught.exception)
        self.assertIn("still starting", why)
        self.assertIn(str(self.top), why)
        self.assertIn("another program", why)
        self.backup_waits()
        self.assertTrue(self.seal.exists())
        with held(self.top, fcntl.LOCK_SH), held(self.home, fcntl.LOCK_SH):
            self.assertLess(self.backup_waits(wait=30), 5)

    def test_a_sealed_backup_still_waits_out_a_start_on_the_admission_lock(self):
        self.backup_waits()
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3), migrate.admitting() as held_:
            self.assertIsNone(held_)
            with self.assertRaises(backup.BackupError) as caught:
                with backup_pause.copying():
                    self.fail("the backup copied while an admitted start still ran")
        self.assertIn(str(migrate.admission_path()), str(caught.exception))
        self.assertNotIn("another program", str(caught.exception))

    def test_a_start_that_finds_the_state_directory_made_holds_the_admission_lock(self):
        # The seal says no start holds a directory while the state directory stands. A start
        # that found no state directory, then held the home just after a backup made it, would
        # break that: held, it looks again and takes the admission lock instead.
        self.backup_waits()                     # sealed, the state directory made
        real_open = migrate.os.open
        missed = []

        def open_(path, *args, **kw):
            if Path(path) == migrate.admission_path() and not missed:
                missed.append(path)             # the start's look, before the directory came
                raise FileNotFoundError(path)
            return real_open(path, *args, **kw)
        with mock.patch.object(migrate.os, "open", open_), \
                mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3), migrate.admitting():
            self.assertEqual(len(missed), 1)
            with self.assertRaisesRegex(backup.BackupError, "still starting"):
                with backup_pause.copying():
                    self.fail("the backup copied while an admitted start still ran")

    def test_a_start_refused_the_home_is_never_admitted_by_a_later_hold(self):
        # #3207 review F1: refused, the home was returned unheld and taken again by the caller.
        # A backup that made and sealed the state directory in between then skipped it.
        real_flock, home_ino, done = fcntl.flock, self.home.stat().st_ino, []

        def flock(fd, how):
            if not done and how & fcntl.LOCK_SH and os.fstat(fd).st_ino == home_ino:
                done.append(fd)
                self.backup_waits()            # a whole first backup, sealed, in the gap
                raise BlockingIOError(11, "held by another program")
            return real_flock(fd, how)
        with mock.patch.object(migrate.fcntl, "flock", flock), migrate.admitting() as held_:
            self.assertTrue(done)
            self.assertTrue(self.seal.exists())
            self.assertTrue(held_, "refused, the start starts nothing")
        self.assertLess(self.backup_waits(wait=30), 5)

    def test_a_seal_named_file_holding_data_is_no_seal_and_is_kept(self):
        # #3207 review F2: a lock-named file holding data is archived, so one can be restored
        # into a state directory no backup sealed; it proves nothing.
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3), migrate.admitting() as held_:
            self.assertIsNone(held_)            # holds the home: no state directory yet
            self.seal.parent.mkdir()
            self.seal.write_text("restored\n")
            with self.assertRaisesRegex(backup.BackupError, "still starting"):
                with backup_pause.copying():
                    self.fail("the backup copied while an admitted start still ran")
        self.backup_waits()
        self.assertEqual(self.seal.read_text(), "restored\n")
        self.assertFalse(backup._transient(self.seal, self.seal.parent), "it is archived")

    def test_a_start_with_no_state_directory_still_holds_the_home(self):
        fd = migrate._hold_nearest()
        try:
            self.assertEqual(os.fstat(fd).st_ino, self.home.stat().st_ino)
        finally:
            os.close(fd)

    def test_the_seal_is_never_archived(self):
        # Restored into a home whose state directory is new, a seal would skip a start's hold.
        self.assertIn(migrate.ADMISSION_SEAL, backup._LOCK_NAMES)
        self.backup_waits()
        self.assertTrue(backup._transient(self.seal, self.seal.parent))


if __name__ == "__main__":
    unittest.main()
