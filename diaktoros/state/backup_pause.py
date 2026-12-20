"""Whether ``backup.create`` may snapshot the install now, given ``migrate``'s pause (#1054,
#2322). Split out of ``backup``, which is over the size cap.

While the marker exists (a migrate or restore holds it, or one died holding it) records may be
half moved, and they are only safe under the pause: an archive of them restored later would come
back with no marker, and the loop would run on them unpaused (#1054). Checking the marker only
before the archive's first byte left a window: a migrate that wrote its marker during the write,
or that started and even finished during it, had moved records under a backup that still wrote
``migrating: None`` into its manifest, which ``restore`` takes for a clean archive (#2322).

So a backup holds ``migrate``'s lock shared for its whole write (``held_off``). ``migrate.hold``
takes the same lock exclusive and without waiting, so a migrate or restore that starts while a
backup is being written refuses (``MigrationBusy``) and moves nothing, and a backup that starts
while one holds it refuses here. ``migrate``'s and ``restore``'s own backups (``held``) are taken
under their exclusive hold and take nothing. A lock that cannot be taken for any other reason
(no ``flock`` on the filesystem, ``ENOLCK``) refuses the backup: ``migrate.hold`` refuses the same.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import stat
import time

from . import backup, migrate


def refuse(held: bool) -> None:
    """Raise ``backup.BackupError`` with ``migrate.snapshot_refusal``'s reason while the marker
    exists, unless the caller holds it itself (``held``: ``migrate``'s and ``restore``'s own
    backups, which record what an interrupted run left as ``half_moved`` instead). The marker is
    read once: read twice, it could go between the test and the message."""
    why = "" if held else migrate.snapshot_refusal()
    if why:
        raise backup.BackupError(why)


@contextlib.contextmanager
def held_off(held: bool):
    """Keep any migrate or restore from starting until the block ends, and refuse (``refuse``)
    if one holds the install now; ``held`` takes nothing (see the module docstring)."""
    if held:
        yield
        return
    path = migrate.lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:        # a migrate or restore holds it, its marker maybe not yet
            raise backup.BackupError(migrate.snapshot_refusal() or (
                "a migration or restore is starting; back up once it has finished")) from None
        except OSError as exc:         # fail closed: unlocked, a migrate could run mid-write
            raise backup.BackupError(f"could not lock {path} to keep a migrate or restore out "
                                     f"while backing up ({exc}); nothing was written") from exc
        refuse(False)
        yield
    finally:
        os.close(fd)                   # closing the descriptor releases the lock


ADMIT_WAIT_S = 900.0    # past this, a backup stops waiting for work already starting
UNPUBLISHED_S = 60.0    # an unpublished lock this old, and unheld, is a crashed backup's


@contextlib.contextmanager
def copying():
    """Hold new work off while ``backup.create`` copies the install (#1053): no gate run,
    claim or one-shot action starts while this backup's lock in ``migrate.copy_locks`` is held
    (``migrate.paused``), so the files and the ledger are of one moment except for turns already
    running, which ``restore`` marks uncertain. Each backup has a lock of its own, so two backups
    never wait on each other. A lock that cannot be taken refuses the backup.

    The lock is made under a hidden name, taken, and only then renamed into place, so another
    backup's sweep never finds it unheld (#1053 review, F1: swept between its creation and its
    lock, a backup copied with no pause anyone could see). With it up, the backup waits for
    every start already past its pause check (``migrate.admitting``) before copying (F2)."""
    folder = migrate.copy_locks()
    folder.mkdir(parents=True, exist_ok=True)
    _sweep(folder)
    name = f"{os.getpid()}-{secrets.token_hex(4)}.lock"
    hidden, path = folder / f".{name}", folder / name
    fd = os.open(hidden, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    try:
        try:
            os.write(fd, json.dumps({"pid": os.getpid(), "started": time.time()}).encode())
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.rename(hidden, path)
        except OSError as exc:         # fail closed: unpaused, the copy could be fuzzy again
            raise backup.BackupError(f"could not lock {path} to hold new work off while "
                                     f"backing up ({exc}); nothing was written") from exc
        _wait_out_admissions()
        yield
    finally:
        try:
            with contextlib.suppress(OSError):  # left behind, it is unheld: swept next time
                path.unlink(missing_ok=True)   # still held: no check reads it as free meanwhile
                hidden.unlink(missing_ok=True)
        finally:
            os.close(fd)


def _wait_out_admissions() -> None:
    """Wait until no start that passed its pause check before this backup's lock went up is
    still writing what it starts (``migrate.admitting``); refuse the backup past
    ``ADMIT_WAIT_S`` (a gate's run is the longest of them) or when it cannot be asked. A start
    made before the state directory existed holds the home, or with no home its nearest parent,
    instead (F7), so each of them is waited out too, but one this process may pass through and
    not read is skipped: no start can hold it either (``migrate._hold_nearest``, F8).

    Those holds end with the start, and a start takes one only while the state directory is
    missing (``_hold_nearest`` looks again once held). So once a backup has waited them all out
    with the state directory it opened still there, no start holds one or can take one until
    the directory goes, and ``migrate.ADMISSION_SEAL`` (made in that directory, gone with it)
    says so: later backups wait on the admission lock alone, so a lock another program keeps
    on ``/`` or ``/home`` stops none of them (#3204)."""
    until = time.monotonic() + ADMIT_WAIT_S
    lock = migrate.admission_path()
    _wait_out(lock, os.O_CREAT | os.O_RDWR, until)
    if _sealed(lock.parent / migrate.ADMISSION_SEAL):
        return
    try:
        state = os.open(lock.parent, os.O_RDONLY)  # the seal goes here, not in a later one
    except OSError:
        state = None                            # unsealed: the next backup waits them out too
    try:
        for home in migrate.admission_homes():
            _wait_out(home, os.O_RDONLY, until, unreadable_ok=True)
        if state is not None:
            with contextlib.suppress(OSError):  # one already there is left as it is
                os.close(os.open(migrate.ADMISSION_SEAL, os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                                 0o600, dir_fd=state))
    finally:
        if state is not None:
            os.close(state)


def _sealed(path) -> bool:
    """Whether ``path`` is a seal: an empty regular file. ``backup`` archives a lock-named file
    holding data, so a restore can bring one back from anywhere; an empty one it never archives,
    so only a backup in this state directory made it (#3207 review F2). A file holding data is
    not one, and is never written: it is the user's."""
    try:
        facts = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(facts.st_mode) and facts.st_size == 0


def _wait_out(path, flags: int, until: float, unreadable_ok: bool = False) -> None:
    """Take ``path`` exclusive, polling until ``until``, and let it go at once; with
    ``unreadable_ok`` (a directory), a ``path`` this process may not open is left alone.

    Held exclusive by another process, ``path`` is not waited on: a start holds its lock shared
    from its pause check to its end, and no shared hold can stand beside an exclusive one, so no
    start that began before this backup's lock went up holds it still (#3204: another program's
    lock on ``/`` held every backup for ``ADMIT_WAIT_S``, then refused it)."""
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        if unreadable_ok and isinstance(exc, PermissionError):
            return
        raise backup.BackupError(f"could not open {path} to wait for work already starting "
                                 f"({exc}); nothing was written") from exc
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return                 # none in flight; closing releases it at once
            except BlockingIOError:
                if _held_exclusive(fd):
                    return             # held exclusive elsewhere: no start holds it now
                if time.monotonic() >= until:
                    raise backup.BackupError(_still_held(path, unreadable_ok)) from None
                time.sleep(0.05)
            except OSError as exc:
                raise backup.BackupError(f"could not lock {path} to wait for work already "
                                         f"starting ({exc}); nothing was written") from exc
    finally:
        os.close(fd)


def _held_exclusive(fd: int) -> bool:
    """Whether another process holds ``fd``'s file exclusive now: a shared hold is refused. A
    shared hold this takes is let go at once; one it cannot ask about counts as not exclusive,
    so the wait goes on."""
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    fcntl.flock(fd, fcntl.LOCK_UN)
    return False


def _still_held(path, directory: bool) -> str:
    """The refusal once ``path`` is still held past ``ADMIT_WAIT_S``, naming it: a directory
    may be held by any program, not only by a start (#3204)."""
    who = ("; a start made before the state directory existed holds it, or another program "
           "does" if directory else "")
    return ("work that started before this backup was still starting after "
            f"{ADMIT_WAIT_S:.0f}s ({path} is still locked{who}); nothing was written, back up "
            "again")


def _sweep(folder) -> None:
    """Remove the copy locks no backup holds (each crashed backup leaves one). A hidden one is
    a lock not yet taken, and is left alone until ``UNPUBLISHED_S`` old (F1)."""
    for name in os.listdir(folder):
        if name.startswith("."):
            try:
                if time.time() - os.stat(folder / name).st_mtime < UNPUBLISHED_S:
                    continue
            except OSError:
                continue
        try:
            fd = os.open(folder / name, os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (folder / name).unlink(missing_ok=True)
        except OSError:
            pass                       # held: a backup is copying; or unremovable: harmless
        finally:
            os.close(fd)
