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
own, and the admission lock goes with its directory. Empty like the lock, under a registered
name, the link is never archived.
"""
from __future__ import annotations

import contextlib
import os
import stat

from ..util import register_lock
from . import migrate

NAME = register_lock("admission.homes-clear")


def _facts(name: str, state: int):
    return os.stat(name, dir_fd=state, follow_symlinks=False)


def sealed(state: int) -> bool:
    """Whether the directory open at ``state`` holds a seal: ``NAME`` is the admission lock."""
    try:
        seal, lock = _facts(NAME, state), _facts(migrate.ADMISSION_LOCK, state)
    except OSError:
        return False
    return stat.S_ISREG(lock.st_mode) and os.path.samestat(seal, lock)


def seal(state: int) -> None:
    """Seal the directory open at ``state``. An empty file at ``NAME`` (a seal whose lock was
    removed, or scaffolding restored by an older version) is replaced; one holding data is the
    user's, left as it is, and nothing is sealed. Best effort: an unsealed directory only means
    the next backup waits the directories out again."""
    with contextlib.suppress(OSError):
        try:
            there = _facts(NAME, state)
        except FileNotFoundError:
            there = None
        if there is not None:
            if not stat.S_ISREG(there.st_mode) or there.st_size:
                return                         # the user's
            os.unlink(NAME, dir_fd=state)
        os.link(migrate.ADMISSION_LOCK, NAME, src_dir_fd=state, dst_dir_fd=state,
                follow_symlinks=False)
