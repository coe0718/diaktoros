"""A loop whose install has not finished: being installed now, or stopped partway (#2923).

``init`` installs a loop in steps (config, routes, shims, hooks). If it dies between them (a
closed terminal, a kill, a crash, a power cut, Ctrl-C) the config is on disk, and everything
that reads configs used to take the loop for installed: ``setup`` kept it "as it is" and never
finished it, and a gate would serve it with whatever routes and hooks it had.

Two things, kept apart on purpose:

* **The marker**, ``<id>.installing`` beside the config. ``init`` makes it before its first
  write and removes it after its last step. A loop is marked when anything at all is at that
  path: the marker is never opened, read, locked or followed, so it does not matter what kind
  of thing it is. A marked loop is refused wherever it would be run (``refusal``). No handler
  has to run for this: a process that dies leaves the marker where it is.

* **The lock**, one file for the host (``install.lock`` in the same directory), held by
  ``init`` while it installs and by ``uninstall`` while it removes. It is never deleted, so
  there is no moment at which two processes hold "the" lock on two different files. One
  install or removal at a time is the whole rule; a second one is told to wait (``Busy``).

The way out of an unfinished install is the inverse of ``init``: ``uninstall`` takes back what
is there and removes the marker with the config; then ``init`` can run again. ``setup`` offers
both. Nothing tries to finish an install in place.

The process that is installing or removing a loop must still be able to load it; ``_OPEN``
holds the ids this process is doing that for. It is per process: nobody else is let in.

A marker with no config beside it marks nothing, and the next ``init`` of that id uses it.
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import os
import pathlib
import stat
import time

from ..util import register_lock

SUFFIX = ".installing"
LOCK = register_lock("install.lock")
WAIT, TRIES = 0.05, 40          # how long a second install or removal waits before "busy"
_OPEN: set[str] = set()
# True while ``config.all_loops`` reads: it lists what exists, and one loop's install must not
# stop every other loop. Where a loop would be run, the refusal is asked for again outside it.
_LISTING: contextvars.ContextVar[bool] = contextvars.ContextVar("dk_listing_loops", default=False)


class Busy(Exception):
    """Another process on this host is installing or removing a loop right now."""


class Unusable(Exception):
    """The lock (or a marker that had to be made) is not something this can use."""


def _dir() -> pathlib.Path:
    from . import config_dir
    return config_dir()


def path(loop_id: str) -> pathlib.Path:
    return _dir() / f"{loop_id}{SUFFIX}"


def state(loop_id: str) -> str:
    """``"unfinished"`` when the loop is marked, else ``""``. Whatever is at the marker's path
    marks it: a file, a link (to anything, or nothing), a directory, a pipe."""
    return "unfinished" if os.path.lexists(path(loop_id)) else ""


def seen(loop_id: str) -> tuple | None:
    """What identifies this unfinished install of ``loop_id``, or ``None`` when it is not one:
    the marker that was made for it (which file, and when) and the config as written. For
    whoever asks a person about an unfinished loop and acts on the answer later: the same
    value then, read with the lock held, means it is still the install that was asked about."""
    try:
        marker = os.lstat(path(loop_id))
        with open(_dir() / f"{loop_id}.json", "rb") as config:
            return marker.st_dev, marker.st_ino, marker.st_mtime_ns, config.read()
    except OSError:
        return None


def refusal(loop_id: str) -> str:
    """Why ``loop_id`` must not be run, or ``""``. Asked by ``config.load_id`` and ``by_repo``."""
    if loop_id in _OPEN or _LISTING.get() or not state(loop_id):
        return ""
    return (f"loop {loop_id!r}: its install did not finish, so it is not run. Take it back with "
            f"`hermes dk uninstall --loop {loop_id}` and install it again (`hermes dk setup` "
            "offers both). If an install of it is still running, wait for that instead")


@contextlib.contextmanager
def listing():
    """For ``config.all_loops``: within the block ``refusal`` is "" for every loop."""
    token = _LISTING.set(True)
    try:
        yield
    finally:
        _LISTING.reset(token)


def _lock() -> int:
    """The host's install lock, held: its descriptor. ``Busy`` when another process keeps it
    past the wait; ``Unusable`` when what is at its path is not a plain file."""
    name = _dir() / LOCK
    for _attempt in range(TRIES):
        try:
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError as exc:
            raise Unusable(f"{name} cannot be opened as a lock ({exc.strerror or exc})") from None
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise Unusable(f"{name} is not a regular file")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            named = os.stat(name, follow_symlinks=False)     # still the file at that path?
            if (named.st_dev, named.st_ino) == (os.fstat(fd).st_dev, os.fstat(fd).st_ino):
                return fd
        except OSError:
            pass                    # held by another process, or removed under us: again
        os.close(fd)
        time.sleep(WAIT)
    raise Busy(str(name))


def busy() -> bool:
    """Whether another process is installing or removing a loop on this host right now.
    ``Unusable`` (the lock's path holds something that is not a plain file) is the caller's."""
    try:
        with held():
            return False
    except Busy:
        return True


_HELD = 0       # how many ``held`` blocks this process is inside: the lock is taken once


@contextlib.contextmanager
def held(make_dir: bool = False):
    """Hold the host's install lock for the block: no ``init`` or ``uninstall`` begins or ends
    a write meanwhile. For whoever must see a config and its marker as they are together
    (``init`` checking what exists before it writes, ``backup`` reading them). Raises ``Busy``
    or ``Unusable``. A block inside another in the same process holds the one lock. With no
    directory of loops there is nothing to hold, unless ``make_dir`` (``init``) makes it."""
    global _HELD
    if make_dir:
        try:
            _dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise Unusable(f"{_dir()} cannot be made ({exc.strerror or exc})") from None
    fd = _lock() if not _HELD and _dir().is_dir() else None
    _HELD += 1
    try:
        yield
    finally:
        _HELD -= 1
        if fd is not None:
            os.close(fd)


def _remove(marker: pathlib.Path) -> str:
    """Remove the marker itself, whatever it is and without following it: ``""``, or why not."""
    try:
        os.unlink(marker)
    except FileNotFoundError:
        pass
    except OSError:
        try:
            os.rmdir(marker)        # a directory; only an empty one goes
        except OSError as exc:
            return f"{marker}: {exc.strerror or exc}"
    return ""


@contextlib.contextmanager
def marked(loop_id: str):
    """Mark ``loop_id`` for the block, inside ``held``; yields ``finished``, to call after the
    last step: it removes the marker and returns ``""``, or why the marker is still there (the
    loop then stays refused). Leaving without it keeps the marker when the config exists (the
    install stopped partway) and removes it when the config does not (nothing was left behind,
    or it was all taken back). ``Unusable`` when the marker cannot be made."""
    marker = path(loop_id)
    done: list[bool] = []

    def finished() -> str:
        why = _remove(marker)
        done.append(not why)
        return why
    made = not os.path.lexists(marker)          # one left by an earlier install is used as it is
    try:
        if made:
            os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        # The marker has to outlast a power cut that the config after it survives: its
        # directory entry is on disk before the first write of the install begins. The config
        # is written with its own directory sync, after its rename; without this one, that
        # sync could be the first to carry the marker too, and a cut before it could keep the
        # config and lose the marker (#2938 review F14).
        directory = os.open(marker.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except OSError as exc:
        if made:
            _remove(marker)
        raise Unusable(f"{marker} cannot be made to last ({exc.strerror or exc})") from None
    _OPEN.add(loop_id)
    try:
        yield finished
    finally:
        _OPEN.discard(loop_id)
        if not done and not (_dir() / f"{loop_id}.json").exists():
            _remove(marker)


@contextlib.contextmanager
def install(loop_id: str):
    """``held`` and ``marked`` together, for an install that has nothing to check in between."""
    with held(make_dir=True), marked(loop_id) as finished:
        yield finished


@contextlib.contextmanager
def removing(loop_id: str):
    """Hold the lock while ``loop_id`` is removed, and let this process load it though its
    install did not finish: taking that back is what ``uninstall`` is for. Yields a list that
    holds, afterwards, why the marker could not be removed (empty when it was, or when there
    was none). The marker goes only when the config has gone, and while the lock is still
    held, so never from under an install that began later. Raises ``Busy`` or ``Unusable``."""
    from . import _names_one_file
    named = _names_one_file(loop_id)
    left: list[str] = []
    with held():
        if named:
            _OPEN.add(loop_id)
        try:
            yield left
        finally:
            _OPEN.discard(loop_id)
            if named and state(loop_id) and not (_dir() / f"{loop_id}.json").exists():
                if why := _remove(path(loop_id)):
                    left.append(why)
