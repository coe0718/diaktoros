"""An unreadable ledger is an error to ``ruled_approvals``, never "not acted" (#3344).

``views.ruled_approvals`` read the ledger through the non-strict reader, which answers None (no
ledger) for any path ``Path.is_file`` rejects: on Python 3.14 that is also a ledger under a
parent directory that cannot be searched (the ``PermissionError`` is swallowed), and on any
version a path that is not a regular file. ``([], "")`` means the adjudicator has not acted, so
``ready.acting`` reported nothing to hold. Only "no such file" is an absent ledger now; any other
lookup failure is the read's error.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_approval_sweep as sweep_tests  # noqa: E402
from diaktoros import gate, ready  # noqa: E402
from diaktoros.run_supervisor import Supervisor, views  # noqa: E402


class View(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_an_absent_ledger_has_not_acted(self):
        self.assertEqual(views.ruled_approvals(self.root / "runs.sqlite", fg.REPO, 7, fg.HEAD),
                         ([], ""))

    def test_a_directory_at_the_ledger_path_is_an_error(self):
        rows, error = views.ruled_approvals(self.root, fg.REPO, 7, fg.HEAD)
        self.assertEqual(rows, [])
        self.assertIn("OSError", error)

    @unittest.skipIf(os.geteuid() == 0, "root searches a directory whatever its mode")
    def test_a_ledger_under_an_unsearchable_parent_is_an_error(self):
        parent = self.root / "locked"
        parent.mkdir()
        db = parent / "runs.sqlite"
        Supervisor(db)                                  # a real, initialised ledger
        self.assertEqual(views.ruled_approvals(db, fg.REPO, 7, fg.HEAD), ([], ""))
        parent.chmod(0)
        self.addCleanup(parent.chmod, 0o700)
        rows, error = views.ruled_approvals(db, fg.REPO, 7, fg.HEAD)
        self.assertEqual(rows, [])
        self.assertIn("PermissionError", error)


class Acting(sweep_tests.Base):
    def test_an_unreadable_record_keeps_the_check_red(self):
        self.ruled("ACCEPT")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        with mock.patch("diaktoros.run_supervisor.production_ledger", return_value=temp.name), \
                mock.patch.object(gate, "is_ruled_approval", return_value=True):
            lines = ready.acting(self.loop, 7, fg.HEAD, [sweep_tests.DISMISSED, sweep_tests.TUCK],
                                 sweep_tests.TUCK)
        self.assertTrue(lines and lines[0][0] == ready.FAILURE, lines)
        self.assertIn("the record of acting on the ACCEPT can't be read", lines[0][1])


if __name__ == "__main__":
    unittest.main()
