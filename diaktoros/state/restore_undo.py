"""How a ``hermes dk restore`` puts a file in place and takes a failed one back (#1049, #3535).

Each step refuses or preserves a file that another program made at a target meanwhile: a name is
only ever given with a hard link, which refuses one that is taken, and what is taken away is
moved aside and looked at before it goes. The run ledger keeps its file: its rows are put in last
(``put_rows``). ``backup`` stages the files and keeps the journal.
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import signal
import sqlite3
import threading

from .. import util
from ..gate.failures import _fsync_dir
from . import restore_settle
from .ledger import LOCK_WAIT_S, read_only
from .restore_checks import as_found, require_same, written_meanwhile

FOREIGN = "another program wrote it"


def require_links(staged: list[tuple[pathlib.Path, pathlib.Path]]) -> None:
    """Fail, before any live file is moved, where a staged file or the live one it replaces
    cannot be hard linked: the restore could not go in, or the original not go back."""
    for tmp, target in staged:
        probe = target.with_name(f".restore-link-{os.getpid()}")
        for path in (tmp, target):
            with contextlib.suppress(FileNotFoundError, FileExistsError):
                _link(path, probe)
                probe.unlink()


def _link(path: pathlib.Path, new: pathlib.Path) -> None:
    os.link(path, new, follow_symlinks=False)


def put_new(staged: pathlib.Path, target: pathlib.Path) -> None:
    """Give the ``staged`` file the name ``target`` as well; unlike a rename this refuses a file
    that is there, so one made after every check is not overwritten either."""
    try:
        _link(staged, target)
    except FileExistsError:
        raise written_meanwhile(target) from None


@contextlib.contextmanager
def _ctrl_c_after():
    """Yields what holds a Ctrl-C back from there on, until the block ends: what is done and the
    note of it are one step. By its handler, which Python runs in the main thread: a signal mask
    is one thread's, and any other thread of the process would take the signal for it."""
    handler, held = signal.getsignal(signal.SIGINT), []
    if not callable(handler) or threading.current_thread() is not threading.main_thread():
        yield lambda: None                 # nothing is raised here
        return
    try:
        yield lambda: signal.signal(signal.SIGINT, lambda *args: held.append(args))
    finally:
        signal.signal(signal.SIGINT, handler)
        if held:
            handler(*held[0])


def swap_in(staged: list[tuple[pathlib.Path, pathlib.Path]],
            undo: list[tuple[pathlib.Path, pathlib.Path | None]],
            found: dict | None = None) -> None:
    """Put each staged file in place, journalling in ``undo`` how to take it back: a live file it
    displaces is renamed aside first, as ``(path, aside)``; a path that did not exist is ``(path,
    None)``. The staged file stays, for ``roll_back``."""
    for tmp, target in staged:
        with _ctrl_c_after() as hold:
            hold()
            aside = util.set_aside(target, "pre-restore") if os.path.lexists(target) else None
            undo.append((target, aside))
        if aside:
            require_same(target, aside, found)
        put_new(tmp, target)


def require_untouched(undo: list, found: dict | None) -> None:
    """Raise unless each file that was set aside is still as ``found``: a program that had it open
    can write to it there. The rollback then puts it back, with what was written."""
    for path, aside in undo:
        if aside:
            require_same(path, aside, found)


def make_ready(staged: pathlib.Path, target: pathlib.Path) -> list[dict]:
    """Settle the ``staged`` copy (``restore_settle.settle``, whose runs are returned), give it the
    page size of the ledger at ``target``, which SQLite cannot change in a WAL one, and read it
    back: once its rows are in, there is no way back to a whole ledger."""
    from . import backup  # noqa: PLC0415 - it imports this module
    settled = restore_settle.settle(staged)
    _fit(staged, target)
    problem = restore_settle.ledger_problem(staged)
    if problem:
        raise backup.BackupError(f"{target}: {problem}")
    return settled


def _fit(staged: pathlib.Path, target: pathlib.Path) -> None:
    con = sqlite3.connect(staged, isolation_level=None)    # private new file
    with contextlib.closing(con):
        if os.path.lexists(target):
            with contextlib.closing(read_only(target)) as live:
                [size] = live.execute("PRAGMA page_size").fetchone()
            if con.execute("PRAGMA page_size").fetchone() != (size,):
                con.execute("PRAGMA journal_mode=DELETE")
                con.execute(f"PRAGMA page_size={size}")
                con.execute("VACUUM")
        if con.execute("PRAGMA page_count").fetchone() == (1,):    # no table: two pages at least,
            con.execute("PRAGMA auto_vacuum=NONE")                 # so that ``put_rows`` looks
            con.execute("VACUUM")                                  # before it commits; FULL would
            con.execute("CREATE TABLE t (x)")                      # cut the second one off (#4116)
            con.execute("DROP TABLE t")


def put_rows(staged: pathlib.Path, target: pathlib.Path, undo: list, found: dict | None,
             committed: list) -> None:
    """Replace what the ledger ``target`` holds with what the ``staged`` one does, in the live file
    and as one SQLite transaction (its backup API, #3842): a program that has it open, used or
    not, stays on that file and under SQLite's own locks, so it can neither write to a deleted
    ledger nor put old pages in the restored one. Under the write lock, before anything is
    written, the ledger and the files set aside (``undo``) must be as ``found``. ``committed`` is
    filled when the transaction has committed; whatever is raised before leaves the ledger as it
    was. A Ctrl-C from the last page on waits until both are done (#4109)."""
    from . import backup  # noqa: PLC0415 - it imports this module
    looked = []

    def step(status: int, remaining: int, _total: int) -> None:
        if status & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise backup.BackupError(f"another program has {target} locked; run restore again "
                                     "when it is done, or closed")
        if not looked:
            looked.append(True)
            for path in (target, pathlib.Path(f"{target}-wal")):
                if path in (found or ()):
                    require_same(path, path, found, wal=path != target)
            require_untouched(undo, found)
        if remaining == 1:                 # the next step copies it, and commits
            hold()
        if status == sqlite3.SQLITE_DONE:
            committed.append(True)
    for folder in {path.parent for path, _ in undo}:       # their new names, before the commit:
        # one that cannot be synced stops it here, as later steps would fail there (#4119)
        _fsync_dir(folder)
    source = sqlite3.connect(staged)                       # private new file
    with contextlib.closing(source), contextlib.closing(sqlite3.connect(
            f"{target.as_uri()}?mode=rw", uri=True, timeout=LOCK_WAIT_S)) as live:
        live.execute("PRAGMA synchronous=FULL")            # as the supervisor: a commit is on disk
        with _ctrl_c_after() as hold:
            source.backup(live, pages=1, progress=step)


def _take_out(tmp: pathlib.Path, target: pathlib.Path, made: tuple | None) -> bool:
    """Remove the restored file from ``target``: True when it, as it was ``made``, or nothing was
    there. What another program put there, or wrote to it, goes back, and the answer is False. It
    is moved to ``tmp`` first, so what is looked at is what is removed."""
    tmp.unlink()
    try:
        os.rename(target, tmp)
    except FileNotFoundError:
        return True
    ours = as_found(tmp) == made
    if not ours:
        _link(tmp, target)
    os.unlink(tmp)
    return ours


def roll_back(undo: list[tuple[pathlib.Path, pathlib.Path | None]],
              staged: list[tuple[pathlib.Path, pathlib.Path]], made: dict) -> list[str]:
    """Undo ``swap_in``'s journal, newest target first: each displaced file goes back, each target
    that did not exist before is removed. A target another program made, or wrote
    since it was put in place (``made``: each staged file's ``as_found`` before that), stays.
    Returns what could not be put back, as text; a file that could go nowhere is named there with
    where it is kept, and taken off ``staged``, whose files the caller removes."""
    left = []
    for entry, (target, aside) in reversed(list(zip(staged, undo, strict=False))):
        tmp, _ = entry
        try:
            why = "" if _take_out(tmp, target, made[tmp]) else FOREIGN
        except OSError as exc:
            staged.remove(entry)
            why = f"{exc}; what was there is at {tmp}" if os.path.lexists(tmp) else str(exc)
        try:
            if not why and aside:
                _link(aside, target)
                aside.unlink()
        except OSError as exc:
            why = str(exc)
        if why:
            left.append(f"{target} ({why}{f'; the original is at {aside}' if aside else ''})")
    return left
