"""Holding Ctrl-C off while something is taken back (#2920).

A rollback that is itself interrupted leaves more behind than the step it was undoing. So the
few places that take writes back after an interrupt do it under ``shielded``: SIGINT is ignored
for the block and the handler that was there is put back after it. The caller then re-raises
the interrupt it caught, so one Ctrl-C still stops the command; a second one during the
rollback is dropped.

This cannot trap the operator: what runs under it is bounded (file writes, and GitHub calls
that each have a timeout). It leaves one window it cannot close, between the interrupt being
raised and this block being entered; a Ctrl-C there ends the command with nothing taken back,
and the install marker (``config.install_marker``) is what covers that.

A leaf module: ``cli.common`` uses it, so it imports nothing of the package.
"""
from __future__ import annotations

import contextlib
import signal


@contextlib.contextmanager
def shielded():
    """Ignore SIGINT for the block. Off the main thread nothing is changed: Python delivers
    Ctrl-C to the main thread only, and only it may set a handler."""
    try:
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
    except ValueError:
        yield
        return
    try:
        yield
    finally:
        # ``None`` is a handler that was not set from Python, which cannot be put back as it
        # was. The default is: Ctrl-C must never be left ignored after the block.
        signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)
