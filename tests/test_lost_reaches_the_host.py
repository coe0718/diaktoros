"""What a gate lost is in the loop's own log, not only on a stderr Hermes throws away
(#3131, #3159 review F1).

Hermes discards the stderr of a script that exits 0, and a gate that answers exits 0. So
``util.lost``'s line, written to stderr alone, was never seen on the one path this change was
for: the reviewer gate deciding a review while a handoff's record could not be cleared.

Here the real ``gate_reviewer.main`` decides the fixer's handoff with the handoff record
unreadable, its stderr goes nowhere, and the line is read back from the loop's real
``watchdog.log`` on disk. The gate's answer is the one it gives when nothing fails.

Round 2 (F2): that log has a lock, and a writer stalled inside it must not stall the gate or
a cleanup. The lock is held here for real while the gate decides and a seat is released.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import fcntl
import io
import os
import pathlib
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_bounce as tb  # noqa: E402
from diaktoros import bounce, state as state_mod, util  # noqa: E402
from diaktoros.run_supervisor import claims  # noqa: E402

LINE = "lost: a handoff's record was not cleared: OSError"
SECRET = "text of the error that must not be logged"


class TheGate(tb.Home):
    def decide(self, *, broken: bool):
        """The fixer's own request at a ready head through the real gate, stderr discarded:
        what it printed, and whether it sent the review."""
        real = state_mod.LoopState.kv_get

        def kv_get(st, path, default):
            if broken and pathlib.Path(path).name == bounce.HANDOFFS:
                raise OSError(SECRET)
            return real(st, path, default)

        with mock.patch.object(state_mod.LoopState, "kv_get", kv_get), \
                contextlib.redirect_stderr(io.StringIO()):          # Hermes: exit 0, stderr gone
            out, review, queued, _release = tb.through_gate(
                self.loop, self.st, tb.payload("review_requested", "fixer"), "")
        return out, review.call_count, queued.call_count

    def log(self) -> str:
        return self.st.log.read_text() if self.st.log.exists() else ""

    def test_a_handoff_record_the_gate_could_not_clear_is_in_the_loops_log(self):
        whole = self.decide(broken=False)
        self.assertEqual(whole[1:], (1, 0))                          # the review is sent
        self.assertNotIn("lost:", self.log())
        self.assertEqual(self.decide(broken=True), whole)            # and is sent all the same
        said = [line for line in self.log().splitlines() if "lost:" in line]
        self.assertEqual(len(said), 1, said)
        self.assertTrue(said[0].endswith(LINE), said)
        self.assertNotIn(SECRET, self.log())


class TheLogsLockHeld(TheGate):
    test_a_handoff_record_the_gate_could_not_clear_is_in_the_loops_log = None

    WAIT_S = 0.3

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(util, "LOST_NOTE_WAIT_S", self.WAIT_S))
        self.st.note("the log exists")

    @contextlib.contextmanager
    def held(self):
        """Another writer inside the log's lock, and not coming out."""
        fd = os.open(self.st.dir / state_mod.LOG_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def within(self, seconds: float, act):
        """What ``act`` returned, having returned within ``seconds``: not left waiting."""
        got = []
        worker = threading.Thread(target=lambda: got.append(act()), daemon=True)
        worker.start()
        worker.join(seconds)
        self.assertFalse(worker.is_alive(), "still waiting on the log's lock")
        return got[0]

    def test_the_gate_decides_while_the_logs_lock_stays_held(self):
        whole = self.decide(broken=False)
        with self.held():
            answer = self.within(10, lambda: self.decide(broken=True))
            self.assertEqual(answer, whole)                      # the review is sent all the same
        self.assertNotIn("lost:", self.log())                    # the line was dropped, not waited for
        self.decide(broken=True)                                 # the lock free again: it is said
        self.assertIn(LINE, self.log())

    def test_a_seat_is_released_while_the_logs_lock_stays_held(self):
        st = mock.Mock(wraps=self.st)
        st.release_if.side_effect = OSError(SECRET)
        with self.held():
            self.assertIsNone(self.within(10, lambda: claims.release_seat(
                (st, "fixer", "k", tb.HEAD, None, "run-1", 1), "failed")))
        self.assertEqual(st.release_if.call_count, 1)
        self.assertNotIn("lost:", self.log())

    def test_a_note_with_a_bound_waits_that_long_and_no_longer(self):
        with self.held():
            began = time.monotonic()
            self.within(10, lambda: self.st.note("bounded", wait_s=self.WAIT_S))
            waited = time.monotonic() - began
            self.assertGreaterEqual(waited, self.WAIT_S)         # it did wait for the lock
            self.assertLess(waited, self.WAIT_S + 5)
        self.assertNotIn("bounded", self.log())
        # A writer that comes out within the bound is waited for: the line is written.
        with self.held():
            writer = threading.Thread(target=lambda: self.st.note("after a short wait", wait_s=5))
            writer.start()
            time.sleep(0.1)
        writer.join(10)
        self.assertIn("after a short wait", self.log())


if __name__ == "__main__":
    unittest.main()
