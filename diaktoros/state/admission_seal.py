"""The seal a backup leaves once no start can hold a directory in place of the admission lock
(#3204). Split out of ``backup_pause`` to keep it under the size cap.

A start holds the home, or with no home its nearest parent, instead of ``migrate.admission_path``
only while the state directory is missing (``migrate._hold_nearest``). So once one backup has
waited all of those out, no start holds one or can take one until the state directory goes, and
later backups need wait on the admission lock alone: a lock another program keeps on ``/`` or
``/home`` then holds none of them.

A file's name or content proves nothing: one could be the user's, or restored from an archive
into a state directory no backup sealed (#3207 review F2), and a device and inode number recorded
in it can be those of a new file once the old one is gone. So the seal is a hard link to the
admission lock itself, made in the state directory the backup opened before it waited: it counts
only while both names are the one file now. A file a restore or a copy writes is a file of its
own, and the admission lock goes with its directory.

Each seal has a name no other file has (``PREFIX`` and a random part, made with ``link``, which
never replaces a file), so no file of the user's is ever read as one, replaced or left out of an
archive (review round 3). ``backup`` leaves the link out (``is_seal``): it is the admission lock,
empty. What a seal cannot show is who made it: an empty link of this shape that someone makes by
hand to the empty lock reads as one, as any scaffolding remade by hand reads as the plugin's.
"""
from __future__ import annotations

import contextlib
import os
import secrets
import stat

from . import migrate

PREFIX = "admission.homes-clear."


def _empty(lock: os.stat_result) -> bool:
    """The admission lock is an empty regular file: the plugin never writes it. One holding data
    is not ours, and no name of it is a seal or left out of an archive (#3207 review round 4)."""
    return stat.S_ISREG(lock.st_mode) and lock.st_size == 0


def is_seal(path) -> bool:
    """Whether ``path`` is a seal: a name of ``PREFIX``'s that is the admission lock beside it."""
    name = os.fspath(path)
    if not os.path.basename(name).startswith(PREFIX):
        return False
    try:
        lock = os.stat(os.path.join(os.path.dirname(name), migrate.ADMISSION_LOCK),
                       follow_symlinks=False)
        return _empty(lock) and os.path.samestat(os.stat(name, follow_symlinks=False), lock)
    except OSError:
        return False


def sealed(state: int) -> bool:
    """Whether the directory open at ``state`` holds a seal."""
    try:
        lock = os.stat(migrate.ADMISSION_LOCK, dir_fd=state, follow_symlinks=False)
        if not _empty(lock) or lock.st_nlink < 2:
            return False
        with os.scandir(state) as entries:
            return any(entry.name.startswith(PREFIX)
                       and os.path.samestat(entry.stat(follow_symlinks=False), lock)
                       for entry in entries)
    except OSError:
        return False


def seal(state: int) -> None:
    """Seal the directory open at ``state``. Best effort: an unsealed directory only means the
    next backup waits the directories out again."""
    with contextlib.suppress(OSError):
        if not _empty(os.stat(migrate.ADMISSION_LOCK, dir_fd=state, follow_symlinks=False)):
            return                             # not ours: no second name for it
        os.link(migrate.ADMISSION_LOCK, PREFIX + secrets.token_hex(8), src_dir_fd=state,
                dst_dir_fd=state, follow_symlinks=False)
