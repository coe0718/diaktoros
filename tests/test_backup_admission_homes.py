"""#3204: another program's exclusive lock on the home or a parent never holds a backup.

Before copying, a backup waits for an exclusive lock on the admission lock and on the home and
every parent of it up to ``/`` (#1053 F7). A program holding a lock on one of them for its own
reasons held every backup for ``ADMIT_WAIT_S`` and then refused it, saying work was starting.
A lock held exclusive elsewhere is now passed (no start's shared hold can stand beside it), and
a refusal names the path it waited on.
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
    """``path`` locked ``how`` through another open file, as another program would."""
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

    def backup_waits(self, wait: float = 0.3) -> float:
        """Seconds a backup took to get past its waits, ``ADMIT_WAIT_S`` set to ``wait``."""
        began = time.monotonic()
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", wait), backup_pause.copying():
            self.assertTrue(migrate.paused()["backup"])
        return time.monotonic() - began

    def test_another_programs_exclusive_lock_on_the_home_or_a_parent_never_holds_a_backup(self):
        # The issue's container: a program held a write flock on ``/``; every backup waited
        # ``ADMIT_WAIT_S`` and refused. No start can hold a directory held exclusive.
        with held(self.top, fcntl.LOCK_EX), held(self.home, fcntl.LOCK_EX):
            self.assertLess(self.backup_waits(wait=30), 5)

    def test_a_shared_lock_on_a_parent_still_holds_a_backup_and_the_refusal_names_it(self):
        # A shared hold may be a start's made before the state directory existed (F7), so it is
        # still waited out; the refusal says which directory, and that another program may hold it.
        with held(self.top, fcntl.LOCK_SH):
            with self.assertRaises(backup.BackupError) as caught:
                self.backup_waits()
        why = str(caught.exception)
        self.assertIn("still starting", why)
        self.assertIn(str(self.top), why)
        self.assertIn("another program", why)
        self.assertLess(self.backup_waits(wait=30), 5)

    def test_a_backup_still_waits_out_a_start_on_the_admission_lock(self):
        self.backup_waits()                     # the state directory made
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3), migrate.admitting() as held_:
            self.assertIsNone(held_)
            with self.assertRaises(backup.BackupError) as caught:
                with backup_pause.copying():
                    self.fail("the backup copied while an admitted start still ran")
        self.assertIn(str(migrate.admission_path()), str(caught.exception))
        self.assertNotIn("another program", str(caught.exception))

    def test_a_backup_still_waits_out_a_start_holding_the_home(self):
        # F7 as before: with no state directory, a start holds the home, shared.
        with mock.patch.object(backup_pause, "ADMIT_WAIT_S", 0.3), migrate.admitting() as held_:
            self.assertIsNone(held_)
            with self.assertRaisesRegex(backup.BackupError, "still starting"):
                with backup_pause.copying():
                    self.fail("the backup copied while an admitted start still ran")


if __name__ == "__main__":
    unittest.main()
