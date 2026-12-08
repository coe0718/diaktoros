"""Holding Ctrl-C off while something is taken back (#2920).

A rollback that is itself interrupted leaves more behind than the step it was undoing. So the
few places that take writes back after an interrupt do it under ``shielded``: for the block,
Ctrl-C is held off, and the handler that was there is put back after it. The caller then
re-raises the interrupt it caught, so one Ctrl-C still stops the command.

It cannot trap the operator, and a rollback under it ends on its own. What runs there is
short when all is well, but it can wait on something with no end of its own: a lock another
process holds, or a read that never returns. A GitHub call's timeout does not cover that
either, since it starts only once the request is sent. Two things give every wait an end:

    ``bounded``    a step that does not finish in its time is ended by a timer, with
                   ``Stalled``, whether or not anyone is at the keyboard. This is the bound.
    ``GRACE``      past it, a Ctrl-C is delivered again, as ``KeyboardInterrupt``, out of
                   whatever the block is waiting in. Before that it is dropped, not queued.

Neither touches the lock a step waits on: every other writer takes it as before.

One window is left that this cannot close, between the first interrupt being raised and the
block being entered; a Ctrl-C there ends the command with nothing taken back, and the install
marker (``config.install_marker``) is what covers that.

A leaf module: ``cli.common`` uses it (through ``hook_rollback``), so it imports nothing of
the package.
"""
from __future__ import annotations

import contextlib
import signal
import time

GRACE = 10.0          # seconds a rollback is given before Ctrl-C can end it


class Stalled(Exception):
    """A step under ``bounded`` did not finish in its time, and was ended."""


@contextlib.contextmanager
def bounded(seconds: float):
    """End the block with ``Stalled`` if it is still running after ``seconds``: a timer
    (SIGALRM) raises it out of whatever the block is waiting in, a blocking lock included.

    The process may have its own use for the alarm, and gets all of it back: the handler, the
    signal mask, and a timer that was already running with the time spent here taken off it
    (one that came due during the block fires as the block ends, not late by the block's
    length, and a repeating one keeps its beat). An alarm that is not this timer's, one that
    was pending behind a block or sent meanwhile, is not taken for a stall: it is handed to
    their handler as the block ends, or left pending if they had it blocked. Whose it is, is
    read from the timer and not from a clock: this one is one-shot, so while it still has
    time left an alarm cannot be its own, however close to the limit it lands (#2961).
    Off the main thread nothing can be bounded this way, and the block just runs."""
    state = {"started": None, "over": False, "owed": False}

    def expired(_signum, _frame):
        if state["over"]:
            return                            # this timer's, after the block had finished
        if state["started"] is None or signal.getitimer(signal.ITIMER_REAL)[0] > 0:
            state["owed"] = True              # this timer has not run out: theirs
            return
        raise Stalled(f"not finished after {seconds:g}s")
    try:
        previous = signal.signal(signal.SIGALRM, expired)
    except ValueError:
        yield
        return
    mask, theirs = signal.pthread_sigmask(signal.SIG_BLOCK, set()), (0.0, 0.0)
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})   # an inherited block
        theirs = signal.setitimer(signal.ITIMER_REAL, seconds)
        state["started"] = time.monotonic()
        yield
    finally:
        state["over"] = True
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        spent = time.monotonic() - (state["started"] or time.monotonic())
        _resume(theirs, spent, state["owed"])


def _resume(theirs: tuple, spent: float, owed: bool) -> None:
    """Put back the timer ``(due in, every)`` that was running ``spent`` seconds ago, then
    deliver the alarm they are ``owed``. Delivery is last: their handler may raise, and the
    timer must already be running again when it does."""
    due, every = theirs
    if due and spent < due:
        signal.setitimer(signal.ITIMER_REAL, due - spent, every)
    elif due:
        owed = True                           # it came due meanwhile
        if every:
            signal.setitimer(signal.ITIMER_REAL, every - (spent - due) % every, every)
    if owed:
        signal.raise_signal(signal.SIGALRM)


@contextlib.contextmanager
def shielded(grace: float = GRACE):
    """Hold Ctrl-C off for the block, for at most ``grace`` seconds. Off the main thread
    nothing is changed: Python delivers Ctrl-C to the main thread only, and only it may set a
    handler."""
    started = time.monotonic()

    def held(_signum, _frame):
        if time.monotonic() - started >= grace:
            raise KeyboardInterrupt       # the rollback has stalled: this is the way out
    try:
        previous = signal.signal(signal.SIGINT, held)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        # ``None`` is a handler that was not set from Python, which cannot be put back as it
        # was. The default is: Ctrl-C must never be left held after the block.
        signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)
