"""Whether someone else could put another file where a path is (#3016, #3026).

A credential is read by its path, every time it is used. A file that is private (the owner's,
closed to group and other) is not enough: whoever can write a directory on the way to it can
move that directory aside and put their own in its place, with a file that looks just as
private, and the reader then acts with their credential. So the way is checked as well as the
file, as ssh checks the way to ``authorized_keys``.

The rule, for every directory from the root to the path: owned by this user or root, and not
writable by group or other unless it is sticky (``/tmp``: nobody renames what is not theirs,
and the next directory down is checked for whose it is). Group write is refused whoever is in
the group: that a group has one member cannot be established, since an account from a directory
service can hold it as its primary group and be in no list (#3016 review, round 5). A link on
the way must be this user's or root's too (its owner can repoint it, also in a sticky
directory), is followed as the kernel follows it, and where it leads is walked from the root
again. Everything on the way has to exist.

Only owners and mode bits are read. Access granted by an ACL is not seen.
"""
from __future__ import annotations

import os
import pathlib
import shlex
import stat

LINKS = 16


def _open_to_others(here: pathlib.Path, me: int) -> tuple[str, str]:
    """``(why, fix)``: why someone other than this user or root can change what is at
    ``here``, and the command that settles it when there is one; ``("", "")`` when nobody can."""
    try:
        info = os.stat(here)
    except OSError as exc:
        return f"{here} cannot be inspected ({exc.strerror or exc})", ""
    if info.st_uid not in (0, me):
        return f"{here} is owned by uid {info.st_uid}, not by you ({me}) or root", ""
    if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
        fix = f"chmod go-w {shlex.quote(str(here))}"       # a command to copy: quoted
        return (f"{here} is mode {info.st_mode & 0o777:03o}: group or other can write it, so "
                f"they can replace what is in it. If it is yours alone: {fix}", fix)
    return "", ""


def walk(path) -> tuple[str, str]:
    """``(why, fix)`` for the way to ``path``, ``path`` itself included: why someone else
    could replace something on it, and the one command that settles that when there is one.
    ``("", "")`` when the path is this user's (or root's) all the way."""
    me, links = os.getuid(), 0
    # Not ``abspath`` or ``normpath``: they drop ``x/..`` by spelling, and where ``x`` is a
    # link the kernel goes to the parent of what it points at, a directory this would then
    # never have looked at. ``here`` is only ever a real entry reached from the root, so its
    # ``..`` is its parent by spelling as well, and each name is taken one at a time.
    todo = list(pathlib.Path(os.getcwd(), path).parts)
    here = pathlib.Path(todo.pop(0))
    while True:
        wrong = _open_to_others(here, me)
        if wrong[0] or not todo:
            return wrong
        name = todo.pop(0)
        if name == "..":
            here = here.parent
            continue
        child = here / name
        try:
            entry = os.lstat(child)
        except FileNotFoundError:
            return f"{child} is not there", ""
        except OSError as exc:
            return f"{child} cannot be inspected ({exc.strerror or exc})", ""
        if not stat.S_ISLNK(entry.st_mode):
            here = child                  # the next one down
            continue
        if entry.st_uid not in (0, me):
            return (f"{child} is a link owned by uid {entry.st_uid}, not by you ({me}) or "
                    "root: its owner can point it somewhere else"), ""
        links += 1
        if links > LINKS:
            return f"{path} goes through too many links", ""
        target = pathlib.Path(os.readlink(child))
        if target.is_absolute():          # from the root again; else on from this directory
            here, target = pathlib.Path(target.anchor), target.relative_to(target.anchor)
        todo = [*target.parts, *todo]


def way(path) -> str:
    """Why someone else could replace something on the way to ``path``, or ""."""
    return walk(path)[0]
