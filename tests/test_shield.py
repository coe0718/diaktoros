#!/usr/bin/env python3
"""``cli.shield``: Ctrl-C held off for a rollback, never for good, never left held (#2920)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import routes  # noqa: E402
from diaktoros.cli import init_interrupt, shield  # noqa: E402

HOLD = ("import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('held', flush=True)\ntime.sleep(60)\n")


class Shield(unittest.TestCase):
    def setUp(self):
        self.addCleanup(signal.signal, signal.SIGINT, signal.getsignal(signal.SIGINT))

    def test_ctrl_c_in_the_block_is_dropped_and_the_handler_is_back_after_it(self):
        raised = []
        signal.signal(signal.SIGINT, lambda *_: raised.append("after"))
        mine = signal.getsignal(signal.SIGINT)
        with shield.shielded():
            self.assertIsNot(signal.getsignal(signal.SIGINT), mine)
            os.kill(os.getpid(), signal.SIGINT)
        self.assertEqual(raised, [], "the one sent during the block is not delivered later")
        self.assertIs(signal.getsignal(signal.SIGINT), mine)
        os.kill(os.getpid(), signal.SIGINT)
        self.assertEqual(raised, ["after"])

    def test_past_the_grace_ctrl_c_ends_the_block_and_the_handler_is_still_put_back(self):
        mine = signal.getsignal(signal.SIGINT)
        with self.assertRaises(KeyboardInterrupt), shield.shielded(grace=0.05):
            os.kill(os.getpid(), signal.SIGINT)          # inside the grace: dropped
            time.sleep(0.1)
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(5)                                # never slept through
        self.assertIs(signal.getsignal(signal.SIGINT), mine)
        self.assertGreaterEqual(shield.GRACE, 5, "long enough for a rollback's GitHub calls")

    def test_a_rollback_waiting_on_a_lock_another_process_holds_can_be_ended(self):
        """Review F3 on #2960: ``routes.restore_entries`` takes a lock with no timeout. With
        Ctrl-C ignored outright, a stalled holder trapped the operator until it let go."""
        lock = routes.subs_path().with_name(routes.subs_path().name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", HOLD, str(lock)],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline(), "held\n")
        holder.stdout.close()
        sent = []

        def operator():                                  # Ctrl-C early, and again later
            for wait in (0.2, 0.6):
                time.sleep(wait)
                sent.append(time.monotonic())
                os.kill(os.getpid(), signal.SIGINT)
        threading.Thread(target=operator, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(KeyboardInterrupt), shield.shielded(grace=0.5):
            routes.restore_entries({"no-such-route": None})
        self.assertEqual(len(sent), 2, "the first was held off; the second got it out")
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNone(holder.poll(), "the lock was still held: nothing released it")

    def test_a_step_waiting_on_a_held_lock_is_ended_by_itself_and_the_alarm_is_put_back(self):
        """Round 2, F3 on #2960: no signal is sent here. The timer alone ends the wait."""
        lock = routes.subs_path().with_name(routes.subs_path().name + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", HOLD, str(lock)],
                                  stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline(), "held\n")
        holder.stdout.close()
        mine = signal.signal(signal.SIGALRM, lambda *_: None)
        self.addCleanup(signal.signal, signal.SIGALRM, mine)
        theirs = signal.getsignal(signal.SIGALRM)
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})       # inherited blocked
        self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, {signal.SIGALRM})
        started = time.monotonic()
        with self.assertRaisesRegex(shield.Stalled, "not finished after 0.3s"), \
                shield.shielded(), shield.bounded(0.3):
            routes.restore_entries({"no-such-route": None})
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNone(holder.poll(), "the lock was still held: nothing released it")
        self.assertIs(signal.getsignal(signal.SIGALRM), theirs)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertIn(signal.SIGALRM, signal.pthread_sigmask(signal.SIG_BLOCK, set()))

    def test_a_step_that_finishes_in_time_is_not_ended_and_a_running_timer_goes_on(self):
        fired = []
        self.addCleanup(signal.signal, signal.SIGALRM,
                        signal.signal(signal.SIGALRM, lambda *_: fired.append(1)))
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        signal.setitimer(signal.ITIMER_REAL, 0.4)
        with shield.bounded(5):
            time.sleep(0.01)
        self.assertGreater(signal.getitimer(signal.ITIMER_REAL)[0], 0, "theirs was put back")
        time.sleep(0.6)
        self.assertEqual(fired, [1])

    def test_the_handler_is_put_back_when_the_block_raises(self):
        mine = signal.getsignal(signal.SIGINT)
        with self.assertRaises(RuntimeError), shield.shielded():
            raise RuntimeError
        self.assertIs(signal.getsignal(signal.SIGINT), mine)

    def test_a_handler_not_set_from_python_becomes_the_default_never_held(self):
        real = signal.signal
        with patch.object(signal, "signal", side_effect=lambda number, handler: (
                real(number, handler), None)[1]):
            with shield.shielded():
                pass
        self.assertIs(signal.getsignal(signal.SIGINT), signal.SIG_DFL)

    def test_off_the_main_thread_nothing_is_changed_and_the_block_still_runs(self):
        mine, ran = signal.getsignal(signal.SIGINT), []

        def work():
            with shield.shielded():
                ran.append(signal.getsignal(signal.SIGINT))
        thread = threading.Thread(target=work)
        thread.start()
        thread.join()
        self.assertEqual(ran, [mine])


class PutBack(unittest.TestCase):
    """What an interrupted init puts back for a file it may have written."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = pathlib.Path(temp.name) / "gate_reviewer.py"

    def test_absent_before_is_removed_and_there_before_is_put_back_bytes_and_mode(self):
        was = init_interrupt._was(self.file)
        self.assertIs(was, init_interrupt.ABSENT)
        init_interrupt._put_back(self.file, was)                  # never written: nothing to do
        self.file.write_bytes(b"written by the install")
        init_interrupt._put_back(self.file, was)
        self.assertFalse(self.file.exists())
        self.file.write_bytes(b"someone's own")
        self.file.chmod(0o640)
        was = init_interrupt._was(self.file)
        for change in (lambda: self.file.write_bytes(b"written by the install"),
                       self.file.unlink, lambda: None):
            change()
            init_interrupt._put_back(self.file, was)
            self.assertEqual((self.file.read_bytes(), self.file.stat().st_mode & 0o777),
                             (b"someone's own", 0o640))

    def test_what_is_not_a_regular_file_is_never_removed_replaced_or_followed(self):
        other = self.file.with_name("elsewhere")
        other.write_bytes(b"not ours")
        for make in (self.file.mkdir, lambda: self.file.symlink_to(other)):
            make()
            was = init_interrupt._was(self.file)
            self.assertIs(was, init_interrupt.UNREAD)
            init_interrupt._put_back(self.file, was)
            init_interrupt._put_back(self.file, init_interrupt.ABSENT)   # nor when it came later
            self.assertTrue(os.path.lexists(self.file))
            self.assertEqual(other.read_bytes(), b"not ours")
            self.file.rmdir() if self.file.is_dir() and not self.file.is_symlink() \
                else self.file.unlink()

    def test_what_could_not_be_read_before_is_left_whatever_is_there_now(self):
        self.file.write_bytes(b"there now")
        init_interrupt._put_back(self.file, init_interrupt.UNREAD)
        self.assertEqual(self.file.read_bytes(), b"there now")

    def test_an_unreadable_record_only_has_this_installs_routes_forgotten(self):
        with patch.object(init_interrupt.route_intent, "forget") as forget:
            init_interrupt._restore_intent({"id": "x"}, init_interrupt.UNREAD, ["r1", "r2"])
        forget.assert_called_once_with({"id": "x"}, ["r1", "r2"])


if __name__ == "__main__":
    unittest.main()
