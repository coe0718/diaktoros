"""A loop whose install has not finished: being installed now, or stopped partway (#2923).

``init`` installs a loop in steps (config, routes, shims, hooks). If it dies between them (a
closed terminal, a kill, a crash, a power cut, Ctrl-C) the config is on disk, and everything
that reads configs used to take the loop for installed: ``setup`` kept it "as it is" and never
finished it, and a gate would serve it with whatever routes and hooks it had.

So ``init`` leaves a marker file beside the config, ``<id>.installing``, made before its first
write and removed after its last step, and holds an OS lock on it while it runs. A reader that
finds the marker refuses the loop (``config.load_id`` raises, so every reader does):

* lock held: another process is installing it right now;
* lock free: that process is gone and the install did not finish.

No handler has to run for this to work: a process that dies drops its lock, and the marker is
still there. The way out of an unfinished install is the inverse of ``init``: ``uninstall``
takes back what is there and removes the marker with the config; then ``init`` can run again.
``setup`` offers both. Nothing tries to finish an install in place.

The process that is installing or removing a loop must still be able to load it; ``_OPEN`` holds
the ids this process is doing that for. It is per process on purpose: nobody else is let in.

A marker with no config beside it marks nothing (there is no loop to refuse) and the next
``init`` of that id reuses it.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib

SUFFIX = ".installing"
_OPEN: set[str] = set()


class Busy(Exception):
    """Another process holds the marker: it is installing this loop now."""


def _dir() -> pathlib.Path:
    from . import config_dir
    return config_dir()


def path(loop_id: str) -> pathlib.Path:
    return _dir() / f"{loop_id}{SUFFIX}"


def state(loop_id: str) -> str:
    """``""`` (not marked), ``"installing"`` (its lock is held) or ``"unfinished"``.

    A marker that cannot be opened as a plain file (a symlink, no permission) is "unfinished":
    what cannot be read is not a reason to run the loop."""
    try:
        fd = os.open(path(loop_id), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    except OSError:
        return "unfinished"
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return "unfinished"
    except OSError:
        return "installing"
    finally:
        os.close(fd)


def refusal(loop_id: str) -> str:
    """Why ``loop_id`` must not be loaded, or ``""``. Asked by ``config.load_id``."""
    found = "" if loop_id in _OPEN else state(loop_id)
    if found == "installing":
        return (f"loop {loop_id!r} is being installed by another process right now; it is not "
                "run until that finishes")
    if found:
        return (f"loop {loop_id!r}: its install did not finish, so it is not run. Take it back "
                f"with `hermes dk uninstall --loop {loop_id}` and install it again (`hermes dk "
                "setup` offers both)")
    return ""


@contextlib.contextmanager
def install(loop_id: str):
    """Mark ``loop_id`` as being installed for the block; yields ``finished``, to call after the
    last step. Leaving without that call keeps the marker when the config exists (the install
    stopped partway) and removes it when the config does not (nothing was left behind, or it
    was all taken back). Raises ``Busy`` when another process is installing the same loop."""
    _dir().mkdir(parents=True, exist_ok=True)
    marker = path(loop_id)
    fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Busy(loop_id) from None
    done: list[bool] = []
    _OPEN.add(loop_id)
    try:
        yield lambda: done.append(True)
    finally:
        _OPEN.discard(loop_id)
        if done or not (_dir() / f"{loop_id}.json").exists():
            marker.unlink(missing_ok=True)
        os.close(fd)


@contextlib.contextmanager
def removing(loop_id: str):
    """Let this process load ``loop_id`` though its install did not finish, to take it back;
    the marker goes when the config has gone. A loop another process is installing right now
    stays refused."""
    from . import _names_one_file
    mine = _names_one_file(loop_id) and state(loop_id) == "unfinished"
    if mine:
        _OPEN.add(loop_id)
    try:
        yield
    finally:
        _OPEN.discard(loop_id)
        if mine and not (_dir() / f"{loop_id}.json").exists():
            path(loop_id).unlink(missing_ok=True)
