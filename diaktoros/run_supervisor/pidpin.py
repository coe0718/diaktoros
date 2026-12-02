"""Signal a process by its identity, not only by its PID (#2448).

``os.kill(pid, sig)`` names a number: if the process that held it has died and been reaped, and
the PID has been given to another process, the signal goes to that one. ``pinned(pid)`` takes
hold of the process that holds ``pid`` at the moment it is called, and its ``send`` signals that
process or nothing:

* Where the kernel has pidfds (Linux 5.3+), the pin is a pidfd (``os.pidfd_open``, or the
  ``pidfd_open`` syscall through ctypes where this Python lacks it), and ``send`` is
  ``pidfd_send_signal``: a process that has exited is never signalled, whoever has its PID now.
  This closes the window.
* Without pidfds, the pin is the process's start time (``_start_time``), read again just before
  ``os.kill``: a different start time, or none, sends nothing. This narrows the window to the
  two steps of the recheck and the send, but does not close it. The start time comes from
  ``/proc/<pid>/stat`` (``run_supervisor._pid_start_ticks``, in clock ticks) where that can be
  read, and otherwise from ``ps -o lstart=`` (macOS and the BSDs, which have no ``/proc``). The
  recheck asks the source the pin used. ``ps`` gives the time to the second, so a PID given to
  a new process within the same second as the pinned one started reads the same; where PIDs
  are handed out in turn, as macOS does, that takes a full wrap of the PID space in a second.
* Without any of them (no pidfds, no readable ``/proc/<pid>/stat`` and no ``ps`` that answers,
  e.g. Linux with pidfd_open denied by seccomp and ``/proc`` hidden), nothing pins the process,
  so ``send`` sends nothing: it fails closed rather than signal a bare number. There a lingering
  worker cannot be ended through ``workers.signal_lingerer``; a test's ``wait_for_workers`` then
  kills it past its timeout and fails, as it does for a worker on a filesystem without ``flock``.
  Such a host is outside what the tests that need a signal to land support: ``can_pin`` says
  whether this host has a source, and those tests skip without one (#2788).

The pin may be read slowly (``ps`` is a process to start), so ``workers.signal_lingerer`` pins
before it takes the worker's gate, and bounds the recheck it makes under the gate with
``send``'s ``within`` (#2787): a recheck that does not answer within it is no identity, and
sends nothing.
"""
from __future__ import annotations

import contextlib
import ctypes
import errno
import os
import signal
import subprocess
import sys

from .. import run_supervisor

# The generic syscall numbers, the same on every Linux architecture but alpha (#2448).
_SYS_PIDFD_SEND_SIGNAL = 424
_SYS_PIDFD_OPEN = 434
PS_TIMEOUT = 5.0                            # seconds a ``ps`` read may take, unless bounded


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


def _ps_start(pid: int, timeout: float = PS_TIMEOUT) -> str | None:
    """The start time ``ps -o lstart=`` gives for ``pid`` (to the second), or None when no
    process holds it or no ``ps`` answers within ``timeout`` seconds; for systems without
    ``/proc`` (#2448 F3)."""
    try:
        out = subprocess.run(['ps', '-o', 'lstart=', '-p', str(int(pid))], capture_output=True,
                             text=True, timeout=timeout, env={**os.environ, 'LC_ALL': 'C'})
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    start = out.stdout.strip()
    return start if out.returncode == 0 and start else None


def _start_time(pid: int, source: str | None = None,
                timeout: float = PS_TIMEOUT) -> tuple[str, object] | None:
    """The start time of the process holding ``pid`` as ``(source, value)``, or None when no
    source can say (``ps`` within ``timeout`` seconds). ``source`` names the one to ask (a
    recheck asks the pin's); by default ``/proc`` is asked first, then ``ps``."""
    if source in (None, 'proc'):
        ticks = run_supervisor._pid_start_ticks(pid)
        if ticks is not None:
            return ('proc', ticks)
        if source == 'proc':
            return None
    start = _ps_start(pid, timeout)
    return None if start is None else ('ps', start)


class Pinned:
    """The process that held ``pid`` when it was pinned; see the module's docstring."""

    def __init__(self, pid: int, fd: int | None, started: tuple[str, object] | None):
        self.pid, self.fd, self.started = pid, fd, started

    def send(self, sig: int, within: float = PS_TIMEOUT) -> bool:
        """Signal the pinned process, and say whether it was sent. Never another process that
        has its PID now: with neither a pidfd nor a start time, nothing is sent. The recheck of
        a start time is given ``within`` seconds: one that takes longer is no identity, and
        nothing is sent (#2787), so a caller that holds a lock someone waits for can bound it."""
        if self.fd is not None:
            return _pidfd_send(self.fd, sig)
        if self.started is None:
            return False                    # no identity was pinned: fail closed (#2448 F2)
        if _start_time(self.pid, self.started[0], within) != self.started:
            return False                    # exited, its PID now names another, or no answer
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
    started = _start_time(pid) if fd is None else None
    try:
        yield Pinned(pid, fd, started)
    finally:
        if fd is not None:
            os.close(fd)


def can_pin() -> bool:
    """Whether some source here can pin a process (#2788): a pidfd, a readable
    ``/proc/<pid>/stat`` or a ``ps`` that answers, asked of this process. Without one ``send``
    sends nothing (#2448 F2), so no lingering worker can be ended here: the tests that need a
    signal to land skip on such a host rather than fail. The send itself is not relaxed."""
    with pinned(os.getpid()) as me:
        return me is not None and (me.fd is not None or me.started is not None)
