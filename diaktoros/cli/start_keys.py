"""Where the wizard's review step saves a token the person typed, and how (#2965).

One file per account, ``$HERMES_HOME/keys/<login>-pat``, written once and never over anything.
What is checked is the place as well as the file (#3016 review, F1): a token is a credential
the loop will act with, so it is saved only into a directory that is this user's own and
closed to everyone else, and an existing file is taken as that token only if it is a regular
file of this user's, closed to everyone else, holding exactly it. Anything else is refused with
what to change, and nothing is corrected here: a directory or file someone else could write is
theirs to have changed already.

Every check and the write go through one open handle on the directory, so what was checked is
what is written into, whatever a path is swapped for meanwhile. The loop reads the token by
its path afterwards, so the way to the directory is checked too (``_way``): nothing on it may
be replaceable by anyone but this user or root.
"""
from __future__ import annotations

import grp
import os
import pathlib
import pwd
import stat

from .. import config

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SLACK = 16                      # whitespace a token file may carry around its token


def destination(login: str) -> pathlib.Path:
    return config.home() / "keys" / f"{login}-pat"


def _mine_alone(gid: int) -> bool:
    """Whether ``gid`` is this user's own group with nobody else in it: the private group
    most Linux systems give each user, where the usual umask (002) leaves a home's directories
    group-writable and that lets nobody else in. Unknown is no: a group this cannot look up,
    or that names or is the primary group of anyone else, is treated as shared."""
    try:
        me = pwd.getpwuid(os.getuid())
        if gid != me.pw_gid or any(name != me.pw_name for name in grp.getgrgid(gid).gr_mem):
            return False
        return not any(user.pw_gid == gid and user.pw_uid != me.pw_uid for user in pwd.getpwall())
    except KeyError:
        return False


def _way(path: pathlib.Path) -> str:
    """Why someone else could put another directory where ``path`` is, or "".

    The loop reads the token by this path, later, not through the handle it was written by
    (#3016 review, F5). So every directory on the way has to be one only this user or root can
    change: owned by one of them, and not writable by other, or by a group that is not this
    user's alone (``_mine_alone``), unless it is sticky (``/tmp``: nobody renames what is not
    theirs, and the next directory down is checked for whose it is). A link on the way must
    be this user's or root's as well, is followed as the loop will follow it, and where it
    leads is walked from the root again. What is not there yet ends the walk: it is made
    inside a directory that passed."""
    me, links = os.getuid(), 0
    todo = list(pathlib.Path(os.path.abspath(path)).parts)
    here = pathlib.Path(todo.pop(0))
    while True:
        try:
            info = os.stat(here)
        except OSError as exc:
            return f"{here} cannot be inspected ({exc.strerror or exc})"
        if info.st_uid not in (0, me):
            return f"{here} is owned by uid {info.st_uid}, not by you ({me}) or root"
        open_to = info.st_mode & 0o002 or (info.st_mode & 0o020 and not _mine_alone(info.st_gid))
        if open_to and not info.st_mode & stat.S_ISVTX:
            return (f"{here} is mode {info.st_mode & 0o777:03o}: group or other can write it, "
                    f"so they can replace what is in it (chmod go-w {here})")
        if not todo:
            return ""
        child = here / todo.pop(0)
        try:
            entry = os.lstat(child)
        except FileNotFoundError:
            return ""
        except OSError as exc:
            return f"{child} cannot be inspected ({exc.strerror or exc})"
        if not stat.S_ISLNK(entry.st_mode):
            here = child                  # the next directory down
            continue
        # A link is its owner's to point elsewhere, also in a sticky directory, where nobody
        # else could have replaced a directory in its place (#3016 review, round 4).
        if entry.st_uid not in (0, me):
            return (f"{child} is a link owned by uid {entry.st_uid}, not by you ({me}) or "
                    "root: its owner can point it somewhere else")
        links += 1
        if links > 16:
            return f"{path} goes through too many links"
        parts = pathlib.Path(os.path.normpath(here / os.readlink(child))).parts
        here, todo = pathlib.Path(parts[0]), [*parts[1:], *todo]


def _directory(path: pathlib.Path, make: bool) -> tuple[int | None, str]:
    """``(open handle, "")`` on a directory that is safe to hold a token, ``(None, "")`` when
    it is not there and ``make`` is off, else ``(None, why not)``."""
    unsafe = _way(path.parent)            # the directory itself is checked below, harder
    if unsafe:
        return None, (f"a token cannot be saved under {path.parent}, where someone else could "
                      f"swap it for theirs: {unsafe}")
    try:
        if make:
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass                      # checked below like any that was already there
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW)
    except FileNotFoundError:
        return None, ""
    except OSError as exc:                # a link, a file, or one that cannot be opened
        return None, (f"{path} is not a directory this can use ({exc.strerror or exc}): it "
                      "must be a real directory of your own, not a link")
    info = os.fstat(fd)
    wrong = ""
    if info.st_uid != os.getuid():
        wrong = f"{path} is owned by uid {info.st_uid}, not you ({os.getuid()})"
    elif info.st_mode & 0o077:
        wrong = (f"{path} is mode {info.st_mode & 0o777:03o}: group or other can get into it "
                 f"(chmod 700 {path})")
    if wrong:
        os.close(fd)
        return None, wrong
    return fd, ""


def _there(fd: int, to: pathlib.Path, value: str) -> str | None:
    """``None`` when no file is at ``to``; "" when the file there is safely this token; else
    why it cannot be used."""
    try:
        held = os.open(to.name, os.O_RDONLY | _NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return (f"{to} is already there and is not a file this can use "
                f"({exc.strerror or exc}); nothing was written over it")
    with os.fdopen(held, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            return f"{to} is already there and is not a regular file"
        if info.st_uid != os.getuid():
            return f"{to} is already there, owned by uid {info.st_uid}, not you ({os.getuid()})"
        if info.st_mode & 0o077:
            return (f"{to} is already there with mode {info.st_mode & 0o777:03o}: group or "
                    f"other can read it (chmod 600 {to}, if it is yours)")
        # The whole file, as the loop will read it (``gh.token`` strips it): a file that only
        # starts with this token is another credential (#3016 review, F3). A longer file is
        # not read further than it takes to know that.
        if file.read(len(value.encode()) + _SLACK + 1).decode("utf-8", "replace").strip() != value \
                or info.st_size > len(value.encode()) + _SLACK:
            return (f"{to} is already there and holds something else. Nothing was written "
                    "over it: move it away, or give the token as a file")
    return ""


def check(value: str, to: pathlib.Path) -> str:
    """Why ``value`` cannot be saved at ``to``, or "": asked before the person is, and nothing
    is created. A directory that is not there yet is fine: ``save`` makes it."""
    fd, wrong = _directory(to.parent, make=False)
    if fd is None:
        return wrong
    try:
        return _there(fd, to, value) or ""
    finally:
        os.close(fd)


def save(value: str, to: pathlib.Path) -> str:
    """Save ``value`` at ``to``, mode 0600. "" when it is there (now, or already and safely
    the same token), else what stopped it; never written over a file that is there."""
    fd, wrong = _directory(to.parent, make=True)
    if fd is None:
        return wrong or f"could not make {to.parent}"
    try:
        there = _there(fd, to, value)
        if there is not None:
            return there
        try:
            new = os.open(to.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600,
                          dir_fd=fd)
        except OSError as exc:            # it appeared since the look above: not written over
            return f"could not write {to}: {exc.strerror or exc}"
        with os.fdopen(new, "w") as out:
            out.write(value + "\n")
            out.flush()
            os.fsync(out.fileno())
        return ""
    finally:
        os.close(fd)
