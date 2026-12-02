"""``workers.signal_lingerer`` with a slow identity source (#2787).

Without pidfds or ``/proc`` (macOS), ``pidpin`` pins a worker by the start time ``ps`` gives,
and ``ps`` is a process to start: it can be slow. A worker leaving its wait waits at most
``workers.GATE_WAIT`` for its gate and then ends itself in the wait (#1842), so a ``ps`` read
under the gate that takes longer had the worker end itself while ``signal_lingerer`` reported
that nothing was sent. The pin is now read before the gate is taken, and the recheck under it
is bounded inside ``GATE_WAIT``: what ``signal_lingerer`` returns is what became of the worker.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import fcntl
import os
from pathlib import Path
import signal
import tempfile
import time
import unittest
from unittest.mock import patch

from diaktoros.run_supervisor import pidpin, workers
import test_worker_wait

SLOW = workers.GATE_WAIT + 0.5          # a ps slower than a leaving worker waits for its gate
STARTED = "Sat Nov 28 10:00:00 2026"    # what the slow ps says of the worker, every time
NO_PS = "diaktoros.run_supervisor.pidpin._ps_start"
# A worker with the real GATE_WAIT that leaves its wait on '<db>.wake', then goes to work.
LEAVES = ("import os, sys, time; from pathlib import Path\n"
          "from diaktoros.run_supervisor import workers\n"
          "with workers.lingering(Path(sys.argv[1])):\n"
          "    print('marked', flush=True)\n"
          "    while not os.path.exists(sys.argv[1] + '.wake'): time.sleep(0.01)\n"
          "print('working', flush=True); time.sleep(60)")


def locked(path: Path) -> bool:
    """Whether someone holds the lock on ``path`` (a missing file is not locked)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)                    # drops the probe's own lock, if it took one


class SlowIdentitySource(unittest.TestCase):
    setUp, start = test_worker_wait.EndLingeringWorkers.setUp, test_worker_wait.EndLingeringWorkers.start

    def slow_ps(self, proc, woken):
        """A ``_ps_start`` that takes ``SLOW`` seconds, or gives up at its ``timeout`` with no
        answer as the real one does. Asked while the signaler holds the worker's gate, it first
        has the worker leave its wait, so the worker waits on the gate for as long as it reads."""
        gate = Path(str(workers.linger_mark(self.db, proc.pid)) + ".end")
        wake = Path(str(self.db) + ".wake")

        def read(pid, timeout=5.0):
            if not woken and locked(gate):
                woken.append(time.monotonic())
                wake.touch()
            time.sleep(min(SLOW, timeout))
            return STARTED if timeout >= SLOW else None
        return read

    def test_what_signal_lingerer_returns_is_what_became_of_a_worker_leaving_under_a_slow_ps(self):
        proc = self.start(LEAVES, str(self.db))
        self.assertEqual(proc.stdout.readline().strip(), "marked")
        woken = []
        with test_worker_wait.no_proc(), patch(NO_PS, self.slow_ps(proc, woken)):
            sent = workers.signal_lingerer(self.db, proc.pid, signal.SIGTERM)
        self.assertTrue(woken, "the worker never tried to leave while the gate was held")
        Path(str(self.db) + ".wake").touch()            # a worker still in its wait leaves now
        ended = proc.stdout.readline().strip() == ""    # EOF: it ended in its wait; else at work
        self.assertEqual(sent, ended, f"signal_lingerer said {sent}, but the worker "
                                      f"{'ended in its wait' if ended else 'went to work'}")
        if ended:
            self.assertEqual(proc.wait(10), -signal.SIGTERM)


class BoundedRecheck(unittest.TestCase):
    """The real ``ps`` read honours the bound: a ``ps`` that hangs is cut off at ``within``."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ps = Path(tmp.name) / "ps"
        ps.write_text("#!/bin/sh\nexec sleep 30\n")
        ps.chmod(0o755)
        path = os.pathsep.join([tmp.name, os.environ.get("PATH", "")])
        patcher = patch.dict(os.environ, {"PATH": path})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_recheck_that_ps_does_not_answer_in_time_sends_nothing(self):
        # Pinned through ps (no pidfd): this process, which the kills below would be sent to.
        process = pidpin.Pinned(os.getpid(), None, ("ps", STARTED))
        sent, real_kill = [], os.kill

        def recording_kill(pid, sig):
            if pid == os.getpid():
                sent.append(sig)
            return real_kill(pid, sig)                  # the hung ps is still killed at its bound
        start = time.monotonic()
        with patch.object(os, "kill", recording_kill):
            self.assertFalse(process.send(0, within=workers.GATE_WAIT / 4))
        self.assertLess(time.monotonic() - start, workers.GATE_WAIT)
        self.assertEqual(sent, [], "a signal was sent with no identity read in time")


if __name__ == "__main__":
    unittest.main()
