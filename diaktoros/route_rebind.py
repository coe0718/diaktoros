"""A rebind's registry write and its intent record, as one step the self-heal cannot split (#1419).

Every plugin command that rebinds a route writes the gateway's registry first and records its
intent (``route_intent.record`` / ``record_live``) after, outside the registry lock. A heal
between the two saw a registry newer than the record and put the old entry back, and the
rebinder then recorded that old entry as live: the rebind was lost, old secret and old profile.

So a rebinder holds the rebind lock (``rebinding``) from before its registry write until its
record is written, and ``route_intent.heal`` reads, adopts and restores only while it holds the
same lock, taken without waiting (``quiet``); a heal that finds a rebind under way writes nothing
that sweep, and says so when it found drift. The lock is the host's, beside the route registry,
not one loop's: an App's route is shared by every loop it delivers for (#1239), so another loop's
heal must keep out of a rebind just as this one's does (#2996 review F1).

One lock order: the rebind lock, then the registry lock (``routes._transact``), then a record's
lock (``route_intent._lock``). The heal never waits on the rebind lock, so a rebind that waits on
a network call (a hook patch) holds up no sweep and cannot deadlock one. Within this process a
rebind may nest (the lock is re-entrant per thread); a heal in the same process opens its own
descriptor and is kept out like any other.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import threading

_held = threading.local()


def _lock_path() -> pathlib.Path:
    from . import hostdirs, routes
    subs = routes.subs_path()
    hostdirs.ensure(subs.parent)
    return subs.with_name(subs.name + ".rebind.lock")


def _open() -> int:
    fd = os.open(_lock_path(), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def rebinding(loop: dict):
    """Hold the rebind lock across a rebind of ``loop``'s routes: its registry write through its
    intent record (and every other loop's record of a route it shares, ``route_intent.record``)."""
    if getattr(_held, "depth", 0):
        _held.depth += 1
        try:
            yield
        finally:
            _held.depth -= 1
        return
    fd = _open()
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _held.depth = 1
        try:
            yield
        finally:
            _held.depth = 0
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def quiet():
    """For a heal: yields True while it holds the rebind lock, taken without waiting, or False
    when a rebind holds it (the heal then writes nothing this sweep)."""
    fd = _open()
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
