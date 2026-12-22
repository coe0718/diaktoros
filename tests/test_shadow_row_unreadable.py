"""A shadow's findings snapshot survives a ledger whose parent cannot be searched (#3341).

``snapshot_shadow`` keeps the first snapshot once its shadow row is in the run ledger and takes a
new one (``replace``) only when no row is there. ``shadow_row_exists`` checked the ledger with
``Path.exists``, which on Python 3.14 answers False for a ledger under a parent directory that
cannot be searched, so a redelivered reviewer turn replaced an existing shadow's snapshot with the
live findings: a later shadow verdict was judged against findings the shadow never saw. Only "no
such file" is an absent ledger; any other lookup failure raises and replaces nothing.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_selftest as ts  # noqa: E402
from diaktoros import gate, state as state_mod  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

LIVE = {"findings": {"F1": {"state": "open", "text": "a.py:1: x", "at": time.time()}},
        "last_head": ts.HEAD}


class UnreadableLedger(unittest.TestCase):
    setUp = ts.NoWriteBrokerTests.setUp

    def queued_shadow(self) -> Path:
        """A real ledger holding a queued shadow row of #7 at the head, in its own directory."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        parent = Path(temp.name) / "locked"
        parent.mkdir()
        db = parent / "runs.sqlite"
        sup = Supervisor(db, fixture_mode=True)
        sup._spawn = lambda: None
        sup.enqueue(f"acme/widgets:7:{ts.HEAD}:shadow", "acme/widgets", 7, ts.HEAD, "shadow")
        return db

    @unittest.skipIf(os.geteuid() == 0, "root searches a directory whatever its mode")
    def test_a_redelivery_under_an_unsearchable_parent_keeps_the_existing_snapshot(self):
        loop = {**self.fx.loop, "shadow": {"profile": "shadow", "every": 1}}
        st = state_mod.state_for(loop)
        db = self.queued_shadow()
        st.shadow_findings_put(7, ts.HEAD, {})               # the snapshot it was queued with
        st.findings_put(7, LIVE)                             # live findings, since then
        db.parent.chmod(0)
        self.addCleanup(db.parent.chmod, 0o700)
        with mock.patch("diaktoros.run_supervisor.production_ledger", return_value=db):
            with self.assertRaises(PermissionError):
                gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=db)
            self.assertFalse(gate.shadows.snapshot_shadow(loop, 7, ts.HEAD, db=db))
        self.assertEqual(st.shadow_findings_get(7, ts.HEAD), {})   # never the live findings
        db.parent.chmod(0o700)
        self.assertTrue(gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=db))

    def test_a_redelivery_keeps_the_snapshot_when_the_lookup_fails_as_on_3_14(self):
        # Review of #3352, F1: the same redelivery on any interpreter and user. The ledger's
        # lookup fails with ``PermissionError`` (its parent cannot be searched), and
        # ``Path.exists`` swallows it, as Python 3.14's does.
        loop = {**self.fx.loop, "shadow": {"profile": "shadow", "every": 1}}
        st = state_mod.state_for(loop)
        db = self.queued_shadow()
        st.shadow_findings_put(7, ts.HEAD, {})
        st.findings_put(7, LIVE)
        real_stat, real_lstat = os.stat, os.lstat

        def locked(real):
            def stat(path, *a, **k):
                if Path(path) == db:
                    raise PermissionError(13, "Permission denied", str(path))
                return real(path, *a, **k)
            return stat
        with mock.patch("os.stat", locked(real_stat)), mock.patch("os.lstat", locked(real_lstat)), \
                mock.patch.object(Path, "exists", lambda self, **_k: os.path.exists(self)), \
                mock.patch("diaktoros.run_supervisor.production_ledger", return_value=db):
            self.assertFalse(db.exists(), "the lookup failure reads as absent, as on 3.14")
            with self.assertRaises(PermissionError):
                gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=db)
            self.assertFalse(gate.shadows.snapshot_shadow(loop, 7, ts.HEAD, db=db))
        self.assertEqual(st.shadow_findings_get(7, ts.HEAD), {})   # never the live findings
        self.assertTrue(gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=db))

    def test_an_absent_ledger_is_no_row(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "runs.sqlite"
        self.assertFalse(gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=db))

    def test_a_directory_at_the_ledger_path_raises(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with self.assertRaises(OSError):
            gate.shadows.shadow_row_exists("acme/widgets", 7, ts.HEAD, db=Path(temp.name))


if __name__ == "__main__":
    unittest.main()
