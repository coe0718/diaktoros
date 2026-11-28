"""Signal a process by its identity, not only by its PID (#2448).

``os.kill(pid, sig)`` names a number: if the process that held it has died and been reaped, and
the PID has been given to another process, the signal goes to that one. ``pinned(pid)`` takes
hold of the process that holds ``pid`` at the moment it is called, and its ``send`` signals that
process or nothing:

* Where the kernel has pidfds (Linux 5.3+), the pin is a pidfd (``os.pidfd_open``, or the
  ``pidfd_open`` syscall through ctypes where this Python lacks it), and ``send`` is
  ``pidfd_send_signal``: a process that has exited is never signalled, whoever has its PID now.
  This closes the window.
* Without pidfds, the pin is the process's start time (``run_supervisor._pid_start_ticks``,
  read from ``/proc/<pid>/stat``), read again just before ``os.kill``: a different start time,
  or none, sends nothing. This narrows the window to the two steps of the recheck and the send,
  but does not close it.
* Without either (no pidfds and no readable ``/proc/<pid>/stat`` when pinned, e.g. macOS, or
  Linux with pidfd_open denied and the first ``/proc`` read failing), nothing pins the process,
  so ``send`` sends nothing: it fails closed rather than signal a bare number. There a lingering
  worker cannot be ended through ``workers.signal_lingerer``; a test's ``wait_for_workers`` then
  kills it past its timeout and fails, as it does for a worker on a filesystem without ``flock``.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import signal
import sys

from .. import run_supervisor

# The generic syscall numbers, the same on every Linux architecture but alpha (#2448).
_SYS_PIDFD_SEND_SIGNAL = 424
_SYS_PIDFD_OPEN = 434


def _libc():
    """The C library, for the pidfd syscalls this Python does not wrap; None off Linux."""
    if not sys.platform.startswith('linux'):
        return None
    try:
        return ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None


def _pidfd_open(pid: int) -> int | None:
    """A pidfd for the process holding ``pid`` now, or None when pidfds are unavailable here.
    Raises ``ProcessLookupError`` when no process holds ``pid``."""
    if hasattr(os, 'pidfd_open'):
        try:
            return os.pidfd_open(pid)
        except ProcessLookupError:
            raise
        except OSError:
            return None
    libc = _libc()
    if libc is None:
        return None
    fd = libc.syscall(ctypes.c_long(_SYS_PIDFD_OPEN), ctypes.c_long(pid), ctypes.c_long(0))
    if fd >= 0:
        return fd
    if ctypes.get_errno() == errno.ESRCH:
        raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
    return None                             # ENOSYS, EPERM under seccomp, ...: no pidfds


def _pidfd_send(fd: int, sig: int) -> bool:
    """Send ``sig`` to the process of pidfd ``fd``; False when it has exited, or on any error."""
    if hasattr(signal, 'pidfd_send_signal'):
        try:
            signal.pidfd_send_signal(fd, sig)
            return True
        except OSError:
            return False
    libc = _libc()
    if libc is None:
        return False
    return libc.syscall(ctypes.c_long(_SYS_PIDFD_SEND_SIGNAL), ctypes.c_long(fd),
                        ctypes.c_long(sig), ctypes.c_void_p(None), ctypes.c_long(0)) == 0


class Pinned:
    """The process that held ``pid`` when it was pinned; see the module's docstring."""

    def __init__(self, pid: int, fd: int | None, ticks: int | None):
        self.pid, self.fd, self.ticks = pid, fd, ticks

    def send(self, sig: int) -> bool:
        """Signal the pinned process, and say whether it was sent. Never another process that
        has its PID now: with neither a pidfd nor a start time, nothing is sent."""
        if self.fd is not None:
            return _pidfd_send(self.fd, sig)
        if self.ticks is None:
            return False                    # no identity was pinned: fail closed (#2448 F2)
        if run_supervisor._pid_start_ticks(self.pid) != self.ticks:
            return False                    # exited, or its PID now names another process
        try:
            os.kill(self.pid, sig)
        except OSError:
            return False
        return True


@contextlib.contextmanager
def pinned(pid: int):
    """Pin the process holding ``pid`` for the ``with`` block: a ``Pinned``, or None when no
    process holds ``pid`` now."""
    try:
        fd = _pidfd_open(pid)
    except ProcessLookupError:
        yield None
        return
    ticks = run_supervisor._pid_start_ticks(pid) if fd is None else None
    try:
        yield Pinned(pid, fd, ticks)
    finally:
        if fd is not None:
            os.close(fd)
