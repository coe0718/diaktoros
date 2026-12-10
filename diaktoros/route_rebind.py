"""A rebind's registry write and its intent record, as one step the self-heal cannot split (#1419).

Every plugin command that rebinds a route writes the gateway's registry first and records its
intent (``route_intent.record`` / ``record_live``) after, outside the registry lock. A heal
between the two saw a registry newer than the record and put the old entry back, and the
rebinder then recorded that old entry as live: the rebind was lost, old secret and old profile.

So a rebinder holds this loop's rebind lock (``rebinding``) from before its registry write until
its record is written, and ``route_intent.heal`` restores only while it can take that lock without
waiting (``quiet``). A heal that finds a rebind under way skips this sweep; the next one compares
the registry with the record the rebind wrote. One lock order: rebind lock, then the registry lock
(``routes._transact``), then the record's lock (``route_intent._lock``). The heal never waits on
the rebind lock, so a rebind that waits on a network call (a hook patch, a ping) holds up no
sweep and cannot deadlock one. Within this process a rebind may nest (the lock is re-entrant
per thread); a heal in the same process opens its own descriptor and is kept out like any other.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import threading

from .util import register_lock

LOCK = register_lock("route-intent.json.rebind.lock")    # beside the intent record
_held = threading.local()


def _open(loop: dict) -> int:
    from . import route_intent
    target = route_intent.path(loop)
    target.parent.mkdir(parents=True, exist_ok=True)
    return os.open(target.with_name(LOCK), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                   0o600)


@contextlib.contextmanager
def rebinding(loop: dict):
    """Hold ``loop``'s rebind lock across a route rebind: its registry write through its intent
    record. A loop with no state directory keeps no record, so there is nothing to hold."""
    key = str(loop.get("state_dir") or "")
    depth = getattr(_held, "depth", {})
    _held.depth = depth
    if not key or depth.get(key):
        depth[key] = depth.get(key, 0) + 1
        try:
            yield
        finally:
            depth[key] -= 1
        return
    fd = _open(loop)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        depth[key] = 1
        try:
            yield
        finally:
            depth[key] = 0
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def quiet(loop: dict):
    """For a heal: yields True while it holds ``loop``'s rebind lock, taken without waiting, or
    False when a rebind holds it (the heal then writes nothing this sweep)."""
    fd = _open(loop)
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
