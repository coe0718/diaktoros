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

``uninstall`` holds the same lock for as long as it takes the loop back, so an ``init`` of the
same id cannot start until the marker it would lock has been removed with its file; and a lock
only counts when it is on the file the path still names (``_hold`` checks, and tries again).

The process that is installing or removing a loop must still be able to load it; ``_OPEN`` holds
the ids this process is doing that for. It is per process on purpose: nobody else is let in.

A marker with no config beside it marks nothing (there is no loop to refuse) and the next
``init`` of that id reuses it.
"""
from __future__ import annotations

import contextlib
import contextvars
import fcntl
import os
import pathlib
import time

SUFFIX = ".installing"
_OPEN: set[str] = set()
# True while ``config.all_loops`` reads: it lists what exists, and one loop's install must not
# stop every other loop. Where a loop would be run, the refusal is asked for again outside it.
_LISTING: contextvars.ContextVar[bool] = contextvars.ContextVar("dk_listing_loops", default=False)


class Busy(Exception):
    """Another process holds the marker: it is installing this loop now."""


class Unusable(Exception):
    """The marker is there but is not a file that can be locked (a symlink, no permission)."""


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
    found = "" if loop_id in _OPEN or _LISTING.get() else state(loop_id)
    if found == "installing":
        return (f"loop {loop_id!r} is being installed or taken back by another process right "
                "now; it is not run until that finishes")
    if found:
        return (f"loop {loop_id!r}: its install did not finish, so it is not run. Take it back "
                f"with `hermes dk uninstall --loop {loop_id}` and install it again (`hermes dk "
                "setup` offers both)")
    return ""


WAIT, TRIES = 0.05, 40      # a reader's look at the marker takes its lock for a moment


def _locked(marker: pathlib.Path, create: bool) -> int:
    """An exclusive lock on the marker file: its descriptor, or ``Busy``. Without ``create``, a
    marker that is not there raises ``FileNotFoundError``."""
    if create:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    else:
        fd = os.open(marker, os.O_WRONLY | os.O_NOFOLLOW)
    for _attempt in range(TRIES):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except OSError:
            time.sleep(WAIT)
    os.close(fd)
    raise Busy(marker.name)


def _hold(loop_id: str, create: bool) -> int:
    """``_locked``, on the file ``path(loop_id)`` names *now*. Between opening a marker and
    locking it, the process that held it may have removed it: the lock is then on a file nobody
    else can see, and would exclude nobody. So the two are compared, and it is done again."""
    marker = path(loop_id)
    for _attempt in range(TRIES):
        fd = _locked(marker, create)
        try:
            named = os.stat(marker, follow_symlinks=False)
            if (named.st_dev, named.st_ino) == (os.fstat(fd).st_dev, os.fstat(fd).st_ino):
                return fd
        except FileNotFoundError:
            pass
        os.close(fd)
        if not create:
            raise FileNotFoundError(marker)
    raise Busy(loop_id)


@contextlib.contextmanager
def listing():
    """For ``config.all_loops``: within the block ``refusal`` is "" for every loop."""
    token = _LISTING.set(True)
    try:
        yield
    finally:
        _LISTING.reset(token)


@contextlib.contextmanager
def install(loop_id: str):
    """Mark ``loop_id`` as being installed for the block; yields ``finished``, to call after the
    last step. Leaving without that call keeps the marker when the config exists (the install
    stopped partway) and removes it when the config does not (nothing was left behind, or it
    was all taken back). Raises ``Busy`` when another process is installing the same loop, or
    taking it back."""
    _dir().mkdir(parents=True, exist_ok=True)
    marker = path(loop_id)
    try:
        fd = _hold(loop_id, create=True)
    except OSError as exc:
        raise Unusable(f"{marker}: {exc.strerror or exc}") from None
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
    """Let this process load ``loop_id`` though its install did not finish, to take it back.

    The marker's lock is held for the whole block, so no ``init`` of the same id can begin
    until this has ended, and the marker is removed (when the config has gone) while that lock
    is still held: never one a newer installer has taken. A loop with no marker is not touched,
    and one another process is installing right now stays refused.

    A marker that is not a lockable file (a symlink, no permission) still marks the loop
    unfinished, and this is still the way out of it: the take-back goes ahead without a lock,
    which costs nothing, because ``install`` refuses such a marker too (``Unusable``) and so no
    install can begin beside it. The marker itself is removed, never followed."""
    from . import _names_one_file
    fd, mine = None, False
    if _names_one_file(loop_id):
        try:
            fd = _hold(loop_id, create=False)
            mine = True
        except (FileNotFoundError, Busy):
            pass
        except OSError:
            mine = True
    if mine:
        _OPEN.add(loop_id)
    try:
        yield
    finally:
        _OPEN.discard(loop_id)
        if mine and not (_dir() / f"{loop_id}.json").exists():
            with contextlib.suppress(OSError):
                path(loop_id).unlink(missing_ok=True)
        if fd is not None:
            os.close(fd)
