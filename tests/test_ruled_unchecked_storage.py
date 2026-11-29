"""#2769 review round 4, F7: a wait on the broker's check whose state write fails.

``LoopState.kv_set`` swallows a failed write, so a wait the sweep could not record was pending for
good with no cause on the merge check, and a passed check whose clear failed left its old start
to refuse the next failure too soon. Both writes are strict now and refuse the step at once with
that cause. The real sweep runs (``test_ruled_unchecked``'s fixture, the App's mint failing); only
the write of ``ruled-unchecked.json`` fails, then storage comes back and a new ACCEPT acts afresh.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ruled_unchecked as unchecked_tests  # noqa: E402
from diaktoros import broker, ruled_unchecked, run_supervisor  # noqa: E402
from diaktoros.state import LoopState  # noqa: E402

CAUSE, FULL = "could not mint a token for reader", "No space left on device"
STRICT = LoopState.kv_set_strict


class Storage(unchecked_tests.Unchecked):
    def disk_full(self):
        """Only ruled-unchecked.json's writes fail, as the probe's disk-full injection did."""
        def write(st, path, data):
            if path.name == ruled_unchecked.FILE:
                raise OSError(28, FULL)
            return STRICT(st, path, data)
        return mock.patch.object(LoopState, "kv_set_strict", autospec=True, side_effect=write)

    def denial(self):
        return [line for line in self.merge_check_lines() if "was not made" in line]

    def newest(self):
        """The new ACCEPT's own record, or None while it writes nothing."""
        rows = run_supervisor.Supervisor(self.db).ruled_approvals(unchecked_tests.sweep_tests.fg.REPO,
                                                                 7, unchecked_tests.sweep_tests.fg.HEAD)
        return next((row for row in rows if row["ruling"] == f"r{self.n}"), None)

    def a_new_accept_waits_then_approves(self):
        """Recovery: storage is back, and a new ACCEPT acts afresh on a wait of its own."""
        self.ruled("ACCEPT")
        with self.mint_fails(times=1):
            self.sweep()
            self.assertIsNone(self.newest())               # waits: not refused on an old start
            self.assertEqual(self.entry()["ruling"], f"r{self.n}")
            self.assertGreater(self.entry()["since"], time.time() - 60)
            self.sweep()
        self.assertEqual(self.newest()["approve"], "posted")
        self.assertIsNone(self.entry())

    def test_a_wait_that_cannot_be_recorded_is_refused_with_its_cause(self):
        with self.mint_fails(), self.disk_full():
            self.assertEqual(self.sweep(), [7])
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        for words in ("the wait could not be recorded", FULL, "so it has no bound", CAUSE):
            self.assertIn(words, row["error"])
        self.assertIsNone(self.entry())                    # nothing was stored...
        [line] = self.denial()                             # ...and the merge check names why
        self.assertIn("could not be recorded", line)
        self.a_new_accept_waits_then_approves()

    def test_a_passed_check_that_cannot_clear_its_wait_is_refused(self):
        old = time.time() - ruled_unchecked.WAIT_MAX_S + 120
        with self.mint_fails():
            self.sweep()
        self.entry(since=old, last=time.time() - 60)       # a wait started 58 minutes ago
        with self.disk_full():
            self.assertEqual(self.sweep(), [7])            # the check passes; the clear fails
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("the broker's check passed, but its earlier wait could not be cleared",
                      row["error"])
        self.assertIn(FULL, row["error"])
        self.assertNotIn("60 minutes or more", row["error"])   # no false refusal on the old start
        [line] = self.denial()
        self.assertIn("could not be cleared", line)
        self.assertEqual(self.entry()["since"], old)       # kept, but only for the old ruling
        self.a_new_accept_waits_then_approves()

    def test_a_refusal_whose_clear_fails_keeps_its_own_reason(self):
        # A refused step's wait is never shown, so its failed clear is logged, not raised over
        # the refusal's own reason.
        with self.mint_fails():
            self.sweep()
        with self.disk_full(), mock.patch.object(broker, "authorize_adjudicator",
                                                 side_effect=broker.BrokerDenied("no token file")):
            self.assertEqual(self.sweep(), [7])
        row = self.row()
        self.assertEqual((row["approve"], row["error"]), ("denied", "no token file"))
        self.assertTrue(any("could not be cleared" in line for line in self.logged), self.logged)
        [line] = self.denial()
        self.assertIn("no token file", line)

    # Round 5: F8, a wait file that is there but unreadable; F9, a state lock not taken.
    def corrupt(self, text):
        path = ruled_unchecked._store(self.loop)[1]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def no_lock(self):
        return mock.patch.object(LoopState, "locked", side_effect=OSError(28, FULL))

    def test_an_unreadable_wait_file_refuses_a_passed_checks_clear(self):
        # F8: read as empty, it hid this PR's 58-minute-old start from the clear.
        with self.mint_fails():
            self.sweep()
        self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S + 120, last=time.time() - 60)
        path_text = ruled_unchecked._store(self.loop)[1].read_text()[:-9]
        path = self.corrupt(path_text)
        self.assertEqual(self.sweep(), [7])                # the check passes; the clear can't read
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("its earlier wait could not be cleared (JSONDecodeError", row["error"])
        self.assertNotIn("60 minutes or more", row["error"])
        self.assertEqual(path.read_text(), path_text)       # nothing overwritten
        path.unlink()
        self.a_new_accept_waits_then_approves()

    def test_an_unreadable_or_malformed_wait_file_keeps_other_prs_entries(self):
        # F8: a failure recorded over an unreadable file would have written only this PR's entry.
        other = {"head": "h", "ruling": "q", "step": "approve", "why": "w",
                 "since": time.time() - 600, "last": time.time() - 60}
        for text in ('{"8": ' + json.dumps(other) + ', "9": "junk"}', '{"8": ' + json.dumps(other)):
            with self.subTest(text=text[-12:]):
                self.setUp()
                path = self.corrupt(text)
                with self.mint_fails():
                    self.assertEqual(self.sweep(), [7])
                row = self.row()
                self.assertEqual(row["approve"], "denied")
                self.assertIn("the wait could not be recorded", row["error"])
                self.assertIn(CAUSE, row["error"])
                self.assertEqual(path.read_text(), text)    # PR 8's entry is still there
                [line] = self.denial()
                self.assertIn("could not be recorded", line)

    def unreadable(self, error, read=False):
        """``os.lstat`` (what ``lexists`` and ``Path.lstat`` call) fails with ``error`` for the wait
        file only, and with ``read`` its ``read_text`` too: a metadata error, not a missing file."""
        real_lstat, real_read = os.lstat, Path.read_text

        def lstat(path, *a, **kw):
            if os.fspath(path).endswith(ruled_unchecked.FILE):
                raise error
            return real_lstat(path, *a, **kw)

        def read_text(path, *a, **kw):
            if path.name == ruled_unchecked.FILE:
                raise error
            return real_read(path, *a, **kw)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(os, "lstat", side_effect=lstat))
        if read:
            stack.enter_context(mock.patch.object(Path, "read_text", autospec=True,
                                                  side_effect=read_text))
        return stack

    def test_a_metadata_error_is_not_a_missing_file_for_the_clear(self):
        # Round 6's F8: lexists is False on EACCES, so the clear skipped a 58-minute-old start.
        with self.mint_fails():
            self.sweep()
        self.entry(since=time.time() - ruled_unchecked.WAIT_MAX_S + 120, last=time.time() - 60)
        with self.unreadable(PermissionError(13, "Permission denied")):
            self.assertEqual(self.sweep(), [7])             # the check passes; the clear can't stat
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("its earlier wait could not be cleared (PermissionError", row["error"])
        self.assertNotIn("60 minutes or more", row["error"])

    def test_a_read_error_is_not_a_missing_file_for_the_wait(self):
        # Round 6's F8: an EIO read is refused, never read as empty and written over PR 8's entry.
        path = self.corrupt('{"8": {"head": "h", "ruling": "q", "step": "approve", "why": "w", '
                            f'"since": {time.time() - 600}, "last": {time.time() - 60}}}}}')
        text = path.read_text()
        with self.mint_fails(), self.unreadable(OSError(5, "Input/output error"), read=True):
            self.assertEqual(self.sweep(), [7])
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("the wait could not be recorded (OSError", row["error"])
        self.assertIn(CAUSE, row["error"])
        self.assertEqual(path.read_text(), text)

    def test_a_lock_not_taken_refuses_the_wait_and_the_clear_with_the_cause(self):
        # F9: the lock's OSError escaped the handler, so the sweep logged it and wrote nothing.
        with self.mint_fails(), self.no_lock():
            self.assertEqual(self.sweep(), [7])
        self.assertIn("the wait could not be recorded (OSError", self.row()["error"])
        self.assertIsNone(self.entry())
        self.ruled("ACCEPT")
        with self.mint_fails():
            self.sweep()                                   # the new ACCEPT's wait is recorded
        self.assertEqual(self.entry()["ruling"], f"r{self.n}")
        with self.no_lock():
            self.assertEqual(self.sweep(), [7])
        self.approve.assert_not_called()
        self.assertIn("its earlier wait could not be cleared (OSError", self.newest()["error"])
        self.assertEqual(self.newest()["approve"], "denied")


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed classes run in their own modules."""
    suite = unittest.TestSuite()
    for name in sorted(vars(Storage)):
        if name.startswith("test_"):
            suite.addTest(Storage(name))
    return suite


if __name__ == "__main__":
    unittest.main()
