"""Holding Ctrl-C off while something is taken back (#2920).

A rollback that is itself interrupted leaves more behind than the step it was undoing. So the
few places that take writes back after an interrupt do it under ``shielded``: for the block,
Ctrl-C is held off, and the handler that was there is put back after it. The caller then
re-raises the interrupt it caught, so one Ctrl-C still stops the command.

It cannot trap the operator. What runs under it is short when all is well (file writes, and
GitHub calls that each have a timeout), but it can wait on a lock another process holds, and
that wait has no end of its own. So the hold has one: after ``GRACE`` seconds a Ctrl-C is
delivered again, as ``KeyboardInterrupt``, out of whatever the block is waiting in. Before
that it is dropped, not queued.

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
