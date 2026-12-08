#!/usr/bin/env python3
"""``shield.bounded`` and a timer that was already running (#2920; review round 3 on #2960).

An embedding process may have its own ITIMER_REAL deadline. ``bounded`` borrows the timer for
a rollback step, and must hand it back with the time spent taken off: restarted with what it
had left when the step began, every step would push that deadline later by its own length.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import signal
import sys
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros.cli import shield  # noqa: E402


class Timers(unittest.TestCase):
    def setUp(self):
        self.fired = []
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(
            signal.SIGALRM, lambda *_: self.fired.append(time.monotonic())))
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        self.theirs = signal.getsignal(signal.SIGALRM)

    def spend(self, seconds: float) -> float:
        """A bounded step that takes ``seconds`` and is not ended; when it finished."""
        with shield.bounded(30):
            self.assertIsNot(signal.getsignal(signal.SIGALRM), self.theirs)
            time.sleep(seconds)
        self.assertIs(signal.getsignal(signal.SIGALRM), self.theirs)
        return time.monotonic()

    def test_an_alarm_due_during_the_step_fires_as_it_ends_not_late_by_its_length(self):
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        ended = self.spend(0.3)
        self.assertEqual(len(self.fired), 1, "it fired on the way out of the block")
        self.assertLess(abs(self.fired[0] - ended), 0.05)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        time.sleep(0.2)
        self.assertEqual(len(self.fired), 1, "once")

    def test_an_alarm_not_yet_due_keeps_its_deadline(self):
        started = time.monotonic()
        signal.setitimer(signal.ITIMER_REAL, 0.6)
        self.spend(0.2)
        left = signal.getitimer(signal.ITIMER_REAL)[0]
        self.assertEqual(self.fired, [])
        self.assertTrue(0.2 < left < 0.42, left)          # 0.4 left, not the 0.6 it began with
        time.sleep(left + 0.1)
        self.assertEqual(len(self.fired), 1)
        self.assertLess(self.fired[0] - started, 0.75)

    def test_a_repeating_timer_fires_for_what_it_missed_and_keeps_its_beat(self):
        signal.setitimer(signal.ITIMER_REAL, 0.2, 0.2)    # due at 0.2, 0.4, 0.6, ...
        self.spend(0.5)
        due, every = signal.getitimer(signal.ITIMER_REAL)
        self.assertEqual(len(self.fired), 1, "one alarm for the ticks missed, on the way out")
        self.assertEqual(every, 0.2)
        self.assertTrue(0 < due < 0.17, due)              # the 0.6 tick: about 0.1 away, not 0.2
        time.sleep(due + 0.05)
        self.assertEqual(len(self.fired), 2)

    def test_a_blocked_alarm_stays_blocked_and_pending_for_whoever_blocked_it(self):
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        self.spend(0.3)
        self.assertIn(signal.SIGALRM, signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        self.assertEqual((self.fired, signal.SIGALRM in signal.sigpending()), ([], True))
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        self.assertEqual(len(self.fired), 1)

    def test_with_no_timer_running_none_is_left_running(self):
        self.spend(0.01)
        self.assertEqual((signal.getitimer(signal.ITIMER_REAL), self.fired), ((0.0, 0.0), []))


if __name__ == "__main__":
    unittest.main()
