#!/usr/bin/env python3
"""``shield.bounded`` and a timer that was already running (#2920; review round 3 on #2960).

An embedding process may have its own ITIMER_REAL deadline. ``bounded`` borrows the timer for
a rollback step, and must hand it back with the time spent taken off: restarted with what it
had left when the step began, every step would push that deadline later by its own length.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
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

    def test_a_repeating_deadline_whose_handler_raises_is_still_running_after_it(self):
        """Round 4, F4: the missed alarm was delivered before the timer was set again, so a
        handler that raises (as a deadline's does) left no timer at all."""
        class Deadline(Exception):
            pass

        def raises(*_):
            self.fired.append(time.monotonic())
            raise Deadline
        signal.signal(signal.SIGALRM, raises)
        signal.setitimer(signal.ITIMER_REAL, 0.2, 0.2)
        with self.assertRaises(Deadline), shield.bounded(30):
            time.sleep(0.5)
        due, every = signal.getitimer(signal.ITIMER_REAL)
        self.assertEqual((len(self.fired), every), (1, 0.2))
        self.assertTrue(0 < due < 0.17, due)
        self.assertIs(signal.getsignal(signal.SIGALRM), raises)
        with self.assertRaises(Deadline):
            time.sleep(due + 0.1)                         # the next tick still comes
        self.assertEqual(len(self.fired), 2)

    def test_an_alarm_already_pending_behind_a_block_is_theirs_and_not_a_stall(self):
        """Round 4, F5: unblocking delivered it to this timer's handler before the block
        began. That raised a stall at once, and left the handler and the mask changed."""
        signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})
        self.addCleanup(signal.pthread_sigmask, signal.SIG_UNBLOCK, {signal.SIGALRM})
        signal.raise_signal(signal.SIGALRM)
        self.assertIn(signal.SIGALRM, signal.sigpending())
        ran = []
        with shield.bounded(1):
            ran.append(signal.getsignal(signal.SIGALRM))
        self.assertEqual(len(ran), 1, "the block ran: nothing had stalled")
        self.assertIs(signal.getsignal(signal.SIGALRM), self.theirs)
        self.assertIn(signal.SIGALRM, signal.pthread_sigmask(signal.SIG_BLOCK, set()))
        self.assertEqual((self.fired, signal.SIGALRM in signal.sigpending()), ([], True))
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
        self.assertEqual(len(self.fired), 1, "theirs, once they unblock it")

    def test_an_alarm_sent_from_elsewhere_during_the_step_goes_to_their_handler_after(self):
        with shield.bounded(30):
            os.kill(os.getpid(), signal.SIGALRM)
            time.sleep(0.01)
            self.assertEqual(self.fired, [], "not while this timer has the handler")
        self.assertEqual(len(self.fired), 1)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_an_alarm_from_elsewhere_just_before_the_limit_is_still_theirs(self):
        """#2961: whose alarm it was, was decided by the clock, with 50 ms of slack. One sent
        from elsewhere in those last 50 ms was taken for the stall timer: a step that was
        about to finish was ended, and their handler never ran."""
        with shield.bounded(0.3):
            ends = time.monotonic() + 0.29
            while time.monotonic() < ends - 0.01:         # busy: a sleep would be restarted
                pass
            os.kill(os.getpid(), signal.SIGALRM)          # 20 ms before the limit
            while time.monotonic() < ends:
                pass
            self.assertEqual(self.fired, [])
        self.assertEqual(len(self.fired), 1, "the step finished, and the alarm reached them")
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_this_timers_own_alarm_still_ends_a_step_that_stalls(self):
        started = time.monotonic()
        with self.assertRaisesRegex(shield.Stalled, "not finished after 0.2s"), \
                shield.bounded(0.2):
            time.sleep(5)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual((self.fired, signal.getitimer(signal.ITIMER_REAL)), ([], (0.0, 0.0)))
        self.assertIs(signal.getsignal(signal.SIGALRM), self.theirs)
        with shield.bounded(30):
            own = signal.getsignal(signal.SIGALRM)
        own(signal.SIGALRM, None)             # its alarm arriving late, in the cleanup: ignored
        self.assertEqual(self.fired, [])

    def test_with_no_timer_running_none_is_left_running(self):
        self.spend(0.01)
        self.assertEqual((signal.getitimer(signal.ITIMER_REAL), self.fired), ((0.0, 0.0), []))


if __name__ == "__main__":
    unittest.main()
