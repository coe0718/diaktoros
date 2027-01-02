"""Small shared helpers. No third-party imports anywhere in this package."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import math
import os
import re
from pathlib import Path
import secrets
import sys
import time
import urllib.parse
from typing import NoReturn
from . import envnames

# What every line the plugin logs starts with. ``trace`` and ``review`` read a gate's reasons back
# by it, so they also accept the prefix from before the rename (#425), in logs already written.
LOG_PREFIX = "[diaktoros]"
LOG_PREFIXES = (LOG_PREFIX, "[review-loop]")


# Every temp file ``atomic_write`` (and the route registry) makes is ``.<name>.<8 chars>`` plus this
# suffix, and holds a ``flock`` while its writer is live (``hold_temp``). The name only narrows
# which files ``backup`` probes; what it leaves out is a file whose lock a writer holds
# (``temp_in_use``), never a file by its name, so a user's file of any name is kept (#1651).
TEMP_SUFFIX = ".dktmp"
_TEMP_NAME = re.compile(r"^\..+\.[a-z0-9_]{8}" + re.escape(TEMP_SUFFIX) + "$")

# The flock files the plugin's writers keep in a state directory, each registered by its writer
# through ``register_lock``. ``backup`` leaves out exactly these; tests/test_backup.py scans the
# package and ``scripts/`` for lock names that are neither registered here nor listed as living
# elsewhere, and for places that build a lock name at runtime, each of which it lists by hand.
LOCK_NAMES: set[str] = set()

# A PR, issue or finding number as state files store it: at most this many ASCII digits.
NUMBER_DIGITS_MAX = 18


def ref_path(name) -> str:
    """A branch, tag or ref name as it goes into a GitHub request path. Git allows ``#``, ``%``
    and ``?`` in a name; raw in a URL a ``#`` starts the fragment, and the request is for another
    ref. ``/`` is kept: GitHub takes ``heads/a/b`` as written."""
    return urllib.parse.quote(str(name), safe="/")


def plain_number(text) -> int | None:
    """``text`` read as a number when it is plain ASCII digits, at most ``NUMBER_DIGITS_MAX`` of
    them, else None. ``str.isdigit`` also takes '²', which ``int`` refuses, and ``int`` refuses a
    run past 4,300 digits: either, as a state file's key, would crash its reader (#2589)."""
    if not (isinstance(text, str) and 0 < len(text) <= NUMBER_DIGITS_MAX and text.isascii()
            and text.isdigit()):
        return None
    return int(text)

def register_lock(name: str) -> str:
    """Record ``name`` as a flock file a plugin writer creates in a state directory; return it."""
    LOCK_NAMES.add(name)
    return name


def is_temp_name(name: str) -> bool:
    """Is ``name`` a temp file of ``atomic_write``: the half-written file of a live writer?"""
    return bool(_TEMP_NAME.match(name))


def hold_temp(fd: int) -> None:
    """Mark the temp file open as ``fd`` as a live writer's: hold an exclusive ``flock`` on it until
    ``fd`` is closed. The writer calls this right after ``mkstemp`` and closes ``fd`` only once the
    file is renamed into place (or removed), so a held temp is proof that a writer is mid-write.
    A filesystem without ``flock`` leaves the temp unmarked (``backup`` then archives it: litter)."""
    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_EX)


def temp_in_use(path) -> bool:
    """Is the temp-shaped file at ``path`` held by a live writer (or already gone)? The proof is
    the writer's ``flock`` (``hold_temp``), not the name: a file of this shape that nobody holds
    is a user's file or a crashed writer's leftover, and ``backup`` keeps it (#1651). Never waits."""
    try:
        held = flock_held(path)
    except FileNotFoundError:
        return True               # renamed away since the listing: nothing to archive
    return held is True           # unprobeable: not proven a writer's, so keep it


def flock_held(path) -> bool | None:
    """Does another process hold a ``flock`` on ``path`` right now? ``None`` when it cannot be
    probed (an open or ``flock`` error); ``FileNotFoundError`` when there is no such file. Never
    waits, and lets go at once of the shared lock a probe of a free file takes."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        raise
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)              # also drops a shared lock just taken
    return False


# What ``flock`` answers on a filesystem that has none. ``ENOLCK`` is not here: it also means the
# kernel ran out of locks, so it is a failure, as it is for ``onboarding_record`` and ``backup``.
_NO_FLOCK = (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP)


class DirectoryLockError(OSError):
    """``directory_locked`` could not take its lock: ``flock`` failed, and not for want of support
    on the filesystem. Raised before the caller's block runs, so nothing in it has happened."""


@contextlib.contextmanager
def directory_locked(path, wait_s: float, holder: str):
    """Hold an exclusive ``flock`` on the directory ``path`` itself while the caller reads and
    rewrites a file in it, so two overlapping writers never both start from the old file. It adds
    no lock file to the directory, and serializes only writers that take it too. The wait is
    bounded: past ``wait_s`` it raises ``TimeoutError`` naming ``holder``. A holder that dies frees
    it. Raises ``FileNotFoundError`` when the directory does not exist. On a filesystem without
    ``flock`` (``_NO_FLOCK``) the lock does not take and writers are not serialized; any other
    ``flock`` error raises ``DirectoryLockError``, so no caller writes unserialized by accident."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        until = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise TimeoutError(f"{holder} held {path} past {wait_s:g}s") from None
                time.sleep(0.02)
            except OSError as exc:
                if exc.errno not in _NO_FLOCK:
                    raise DirectoryLockError(exc.errno, f"could not lock the directory "
                                             f"({exc.strerror})", str(path)) from exc
                break           # no flock on this filesystem: not serialized (above)
        yield
    finally:
        os.close(fd)            # closing the descriptor releases the flock


def write_all(fd: int, data: bytes | memoryview, failure: str = "short write") -> None:
    """Write all of ``data`` to ``fd``: ``os.write`` may take less than it is given, so loop on the
    rest. A write that makes no progress raises ``OSError(failure)`` rather than spin."""
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(failure)
        view = view[written:]


def atomic_write(path, data: str | bytes, *, mode: int = 0o600, permit=None,
                 before_replace=None) -> None:
    """Publish ``data`` to ``path`` whole or not at all, and durably before returning: a temp file
    beside it (``mode`` from creation, never wider), fsync, ``before_replace()`` (a last check,
    which may raise to publish nothing), ``os.replace``, then fsync of the directory, so the new
    name survives a crash. The temp file never outlives a failure. The one home of the rule.
    ``permit(fd)``, when given, sets the permissions in place of ``mode``: it gets the temp file
    empty and with no access but its owner's, before any data is in it."""
    import tempfile
    path = Path(path)
    view = data.encode() if isinstance(data, str) else data
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=TEMP_SUFFIX, dir=path.parent)
    try:
        try:
            hold_temp(fd)         # held until the rename: a backup sees a live writer's temp
            if permit is None:
                os.fchmod(fd, mode)
            else:
                permit(fd)
            write_all(fd, view, f"short write to {path}")
            os.fsync(fd)
            if before_replace is not None:
                before_replace()
            os.replace(temp, path)
            temp = None
        finally:
            os.close(fd)
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temp is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp)


def sync_dir(folder) -> None:
    """Return once the names in directory ``folder`` are on disk. One that this process may write
    to and not read, or on a filesystem that syncs no directory, cannot be synced by itself: the
    whole system is, then (``sync(2)``, which a Mac does not wait for), and nothing fails that
    only wrote there."""
    try:
        fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EINVAL, errno.ENOTSUP):
            raise
        os.sync()


def make_dirs(folder: Path) -> None:
    """Make ``folder`` and its missing parents, each new name on disk when this returns: what is
    put there is still to be found after a power loss (#4117)."""
    if not folder.is_dir():
        make_dirs(folder.parent)
        folder.mkdir(exist_ok=True)
        sync_dir(folder.parent)


def rename_new(src, dst) -> None:
    """Rename ``src`` to ``dst`` only if nothing is there (``FileExistsError``), as one atomic step:
    ``os.rename`` replaces a file. ``OSError`` with ``ENOSYS``, ``EINVAL`` or ``ENOTSUP`` where
    the system or the filesystem has no such rename."""
    import ctypes
    libc, darwin = ctypes.CDLL(None, use_errno=True), sys.platform == "darwin"
    rename = getattr(libc, "renamex_np" if darwin else "renameat2", None)
    if rename is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    names = os.fsencode(src), os.fsencode(dst)
    path, at, flags = ctypes.c_char_p, ctypes.c_int, ctypes.c_uint
    rename.argtypes, rename.restype = (path, path, flags) if darwin else (at, path, at, path, flags), at
    # RENAME_EXCL, and RENAME_NOREPLACE from AT_FDCWD.
    if rename(*names, 4) if darwin else rename(-100, names[0], -100, names[1], 1):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), os.fspath(src), None, os.fspath(dst))


def prefix_beside(path: Path, role: str) -> str:
    """``.<name>.<role>-``, for a file made beside ``path``. Only 100 bytes of ``path``'s own name
    are in it, so with a short random end it fits wherever ``path`` itself does."""
    return f".{os.fsencode(path.name)[:100].decode(errors='ignore')}.{role}-"


def set_aside(path: Path, role: str) -> Path:
    """Move ``path`` to an unpredictable name beside it (``prefix_beside``) and return that. It
    never replaces a file, whenever one appears at the name: another name is taken instead. Where
    there is no such rename it refuses: any other way has a moment in which a file can be lost."""
    for _ in range(100):
        aside = path.with_name(prefix_beside(path, role) + secrets.token_hex(4))
        try:
            rename_new(path, aside)
        except FileExistsError:
            continue
        except OSError as exc:
            if exc.errno not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise
            raise OSError(exc.errno, "this filesystem cannot rename a file without the risk of "
                          "replacing another; move it aside yourself and try again", str(path)) from exc
        return aside
    raise FileExistsError(errno.EEXIST, "no free name to move it aside to", str(path))


def append_keeping(path, line: str, keep: int, lock) -> None:
    """Append ``line`` to ``path``, then cut the file back to its last ``keep`` lines (#2302).

    Both steps run under an exclusive ``flock`` on ``lock`` (a registered lock file beside it),
    so a line another writer appends cannot fall between the prune's read and its replace. The
    prune is an ``atomic_write``: a crash leaves the old file or the pruned one, never half.
    Shared by the append-only records pruned by line count (``gate_decisions``, ``corpus``)."""
    path = Path(path)
    fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with open(path, "a", encoding="utf-8") as out:
            out.write(line)
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        if len(lines) > keep:
            atomic_write(path, "".join(lines[-keep:]))
    finally:
        os.close(fd)


def logged(lines) -> list[str]:
    """What each of ``lines`` the plugin logged says, without its prefix (either spelling)."""
    return [line.split("] ", 1)[1] for line in lines
            if line.startswith(tuple(f"{prefix} " for prefix in LOG_PREFIXES))]

# The test suite's leak recorder for child processes (tests/leakguard.py). Only that guard sets
# DIAKTOROS_LEAK_LOG, and only this checkout's own file is ever loaded: the variable is a
# switch and a log path, never a code path. With it unset, every helper below returns its
# input unchanged, so a production child's argv, script and environment are byte-identical.
_LEAK_SITE = Path(__file__).resolve().parents[1] / "tests" / "leaksite" / "sitecustomize.py"


# A gate run in-process (#1046): its log lines, ``silence`` answer and decision recorder belong
# to the call, not the process, so two calls in one host never see each other's.
_GATE_CALL: contextvars.ContextVar = contextvars.ContextVar("diaktoros_gate_call", default=None)


@contextlib.contextmanager
def gate_call():
    """Run a gate's code as a call (#1046): within it, ``log`` lines are collected (not written
    to stderr), ``silence`` prints nothing, and ``set_decision_recorder`` binds only this call.
    Yields ``{"logs": [...], "recorder": None, "holds": [...]}``. Context-local, so concurrent
    calls on other threads each have their own."""
    call = {"logs": [], "recorder": None, "holds": []}
    token = _GATE_CALL.set(call)
    try:
        yield call
    finally:
        _GATE_CALL.reset(token)


def note_gate_hold(seat: str, key: str, entry: dict | None, reason: str) -> None:
    """Note that a gate call held its turn instead of queuing it (#1369), in the call's
    ``holds`` as ``{"seat", "key", "entry", "reason"}``. ``entry`` is the queue row this call
    wrote, or ``None`` when a newer row (another event's) was there and was left alone, so the
    in-process caller only ever removes its own row. Outside a gate call nothing is kept."""
    call = _GATE_CALL.get()
    if call is not None:
        call["holds"].append({"seat": seat, "key": key, "reason": reason,
                              "entry": dict(entry) if isinstance(entry, dict) else None})


def in_gate_call() -> bool:
    """Whether this code runs inside a ``gate_call`` (an in-process gate, #1046)."""
    return _GATE_CALL.get() is not None


def set_decision_recorder(recorder) -> None:
    """Record every later ``silence(reason)``: for this gate call when one is running, for the
    whole process otherwise (a gate script)."""
    global _DECISION_RECORDER
    call = _GATE_CALL.get()
    if call is not None:
        call["recorder"] = recorder
    else:
        _DECISION_RECORDER = recorder


def log(message: str, quiet: bool = False) -> None:
    """Diagnostics go to stderr always — a gate's stdout is a protocol, not a console. Inside a
    ``gate_call`` they are the call's, collected instead."""
    if not quiet:
        call = _GATE_CALL.get()
        if call is not None:
            call["logs"].append(f"{LOG_PREFIX} {message}")
        else:
            print(f"{LOG_PREFIX} {message}", file=sys.stderr)


def leak_guard() -> str | None:
    """The leak log when tests/leakguard.py runs this process, else None."""
    log = envnames.get("LEAK_LOG")
    return log if log and _LEAK_SITE.is_file() else None


def leak_guard_env(env: dict, *, pythonpath: bool = True) -> dict:
    """Under the guard only: carry the recorder into a child whose environment is scrubbed.

    ``pythonpath`` puts the recorder's directory first on the child's ``PYTHONPATH``; a child
    started with ``-E`` ignores that, and loads it through ``leak_guard_code`` instead.
    """
    log = leak_guard()
    if log:
        env[envnames.name("LEAK_LOG")] = log
        if pythonpath:
            site = str(_LEAK_SITE.parent)
            env["PYTHONPATH"] = site + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


def leak_guard_code(code: str) -> str:
    """Under the guard only: ``code`` (a ``-c`` program or a script body) loads the recorder
    first, by absolute path, so it works under ``-E -s`` where no path variable is read."""
    if not leak_guard():
        return code
    return ("import importlib.util as _lg\n"
            f"_lg_s = _lg.spec_from_file_location('sitecustomize', {str(_LEAK_SITE)!r})\n"
            "_lg_m = _lg.module_from_spec(_lg_s)\n"
            "__import__('sys').modules['sitecustomize'] = _lg_m\n"
            "_lg_s.loader.exec_module(_lg_m)\n"
            "del _lg, _lg_s, _lg_m\n" + code)


# Set by ``gate.context``: called with (reason, decision) so a declining gate leaves a record
# (#209). Best effort: whatever it does, the answer below is unchanged.
_DECISION_RECORDER = None


def silence(reason: str = "", decision: str = "declined") -> NoReturn:
    """The gate's "nothing to do" answer. The route adapter renders nothing for this.

    Typed ``NoReturn`` on purpose: every guard reads as "silence, *then* we know the event
    is ours", and the type checker needs to agree that the code after it is reachable only
    for events that passed.
    """
    call = _GATE_CALL.get()
    recorder = call["recorder"] if call is not None else _DECISION_RECORDER
    if reason:
        log(reason)
        if recorder is not None:
            try:
                recorder(reason, decision)
            except BaseException:  # noqa: BLE001, S110 - never change the gate's answer
                pass
    if call is None:
        print("[SILENT]")     # the route's answer; a gate call (#1046) has no route
    raise SystemExit(0)


def human(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} GB"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


LOST_NOTE_WAIT_S = 1.0     # the longest ``lost`` waits for a loop's log lock


def lost(what: str, exc: BaseException, where=None) -> None:
    """Say that something best-effort was lost, where the code went on without it (#3131).

    For an ``except`` that must not change what its caller does: a record not written, a claim
    not released, a turn not queued. Before this each was silent, and what it lost showed up
    later as something else. The line names what was lost and the error's type, never its
    text: several callers sit in the broker, beside credentials and text an agent wrote.

    Said twice. To the log (stderr, or the gate call's lines), and, given ``where`` (the loop,
    or its ``LoopState``), to that loop's own log, ``watchdog.log``, through ``LoopState.note``: Hermes
    discards the stderr of a script that exits 0, which is every gate that answers and the
    sweep, so the first alone is not seen there (#3159 review F1). ``note`` takes its own leaf
    lock, so it is still written when what failed was the state lock. It waits for that lock
    ``LOST_NOTE_WAIT_S`` at most and then drops the line: a stalled log writer must not hold
    up the gate or the cleanup this is called from (F2).

    It never raises, since its callers are the places that must not."""
    line = f"{what}: {type(exc).__name__}"
    try:
        log(line)
    except Exception:  # noqa: S110  the log itself failed: the loop's log below may still say so
        pass
    try:
        if where is not None:
            if not callable(getattr(where, "note", None)):
                from . import state                  # lazy: state imports this module
                where = state.state_for(where)
            where.note(f"lost: {line}", wait_s=LOST_NOTE_WAIT_S)
    except Exception:  # noqa: S110  nowhere left to say so
        pass


def login_key(login) -> str:
    """The one folding rule for "which mapped login is this" (#1210): two spellings are one
    login when their keys are equal. ``casefold``, the rule ``login_entry``, ``case_clash`` and
    ``check_apps`` already applied, so a lookup, a check and a form that writes a key agree on
    every spelling, not only on ASCII ones (where ``lower`` and ``casefold`` never differ).

    It is for comparing logins, never for validating one: ``config.APP_LOGIN`` is ASCII-only and
    is matched against ``lower()``, because folding turns ``ß`` into ``ss`` and would accept a
    login GitHub cannot have.

    It is for the credential maps (``tokens``, ``apps``) and the forms and commands that read or
    write their keys. The other login comparisons stay on ``lower()``, by design (#1940): the
    seat checks in ``config.credentials`` and the gate's author checks compare a login with the
    allowlists the loader stores lowercased (``fixers``, ``reviewers``, ``review_only``,
    ``lists._check_logins``) or with the login GitHub answers; ``init``'s and ``setup``'s login
    comparisons pick a seat out of those same allowlists; and ``verify_credentials``' lowered
    ``tokens`` dict runs after ``case_clash`` (which folds) has refused two keys that fold alike.
    Moving one of them alone would compare a folded login with a lowered list, two rules for one
    question. GitHub logins are ASCII, where ``lower`` and ``casefold`` agree, so neither rule
    changes what a real login matches."""
    return str(login).casefold()


def login_entry(table, login: str | None):
    """``table``'s entry for ``login`` (a ``tokens`` or ``apps`` map): the exact key first, then
    any case, as validation matches logins; None when there is none. GitHub logins are
    case-insensitive, so a seat spelled ``Rev-Bot`` finds the ``rev-bot`` token (#1474)."""
    if not login or not isinstance(table, dict):
        return None
    if login in table:
        return table[login]
    folded = login_key(login)
    return next((v for k, v in table.items() if login_key(k) == folded), None)


def finite_time(value) -> float | None:
    """A JSON-read epoch as a finite float, or None when it is not a time.

    The one numeric reading of a stored time: only a plain ``int`` or ``float`` (never a bool)
    that is finite. ``json.loads`` keeps an integer literal as an ``int``, and ``math.isfinite``
    converts it to a float first, raising ``OverflowError`` for one past the float range
    (#1828, #1839): that is an unreadable time, not an error out of the reader.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def iso_at(when: float) -> str:
    """A local mark's epoch as the same UTC ISO-8601 GitHub stamps its own timestamps with.

    One spelling for every timestamp a report shows means an operator can compare them without
    wondering which clock wrote which line.
    """
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)) if when else ""


def iso_epoch(value) -> float | None:
    """An ISO-8601 timestamp as epoch seconds, or None when there is none or it is unreadable.
    ``Z`` and any offset are honoured; a stamp with no zone is UTC, as GitHub's are, never the
    host's local time. The one reading of a timestamp (C3): the copies dropped offsets or read a
    zoneless stamp as local time."""
    from datetime import datetime, timezone
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def epoch(iso: str | None) -> float:
    """``iso_epoch``, with 0.0 for a missing or unreadable stamp (the watchdog's clocks)."""
    return iso_epoch(iso) or 0.0


def age_min(iso: str | None) -> float | None:
    """Minutes since ``iso``, or None when it is missing or unreadable (#563).

    Never 0 for a bad clock: a stall decision that read an unreadable time as "just now" would
    never fire. Callers treat None as past any grace and say the time was unreadable."""
    t = epoch(iso)
    return (time.time() - t) / 60 if t else None
