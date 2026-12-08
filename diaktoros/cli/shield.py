"""Holding Ctrl-C off while something is taken back (#2920).

A rollback that is itself interrupted leaves more behind than the step it was undoing. So the
few places that take writes back after an interrupt do it under ``shielded``: for the block,
Ctrl-C is held off, and the handler that was there is put back after it. The caller then
re-raises the interrupt it caught, so one Ctrl-C still stops the command.

It cannot trap the operator, and a rollback under it ends on its own. What runs there is
short when all is well (file writes, and GitHub calls that each have a timeout), but it can
wait on a lock another process holds, and that wait has no end of its own. Two things give
it one:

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

    The alarm handler, the signal mask and a timer that was already running are put back.
    Off the main thread nothing can be bounded this way, and the block just runs."""
    def expired(_signum, _frame):
        raise Stalled(f"not finished after {seconds:g}s")
    try:
        previous = signal.signal(signal.SIGALRM, expired)
    except ValueError:
        yield
        return
    mask = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})   # an inherited block
    running = signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL if previous is None else previous)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if running[0]:
            signal.setitimer(signal.ITIMER_REAL, *running)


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
