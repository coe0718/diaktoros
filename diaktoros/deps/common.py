"""What every dependency prefetcher shares: the outcome, the host cache, its byte cap and holds.

The cache is per repository, private (0700) under the loop's state directory. Bounded in bytes as
well as packages (a PR chooses the lockfile, so it chooses how much the host downloads): the whole
cache is capped at ``cache_cap()`` (2 GiB unless ``DIAKTOROS_CRATE_CACHE_GIB`` says otherwise),
and the cap is enforced *while* a fetch runs (``bounded_run``'s ``stop``). A cache that outgrew
the cap is replaced by a new generation, and deleted once no turn still holds it (``generations``).
Fetches for one repository are serialized by a lock file (``FETCH_LOCK``), and a turn holds a
shared lock (``hold``) on the cache generation it mounts until its sandbox has exited.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import fcntl
import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import threading
import time
from .. import envnames

READY, UNAVAILABLE = "ready", "unavailable"

FETCH_TIMEOUT = 300            # the whole prefetch: waiting for another, fetching, a retry
MAX_OUTPUT = 64 * 1024
MiB = 1024 ** 2
GIB = 1024 ** 3
# The crate cache's byte cap: a host limit (disk), so an environment setting of the process that
# runs the supervisor, like the sandbox size caps; forwarded to the detached worker by
# ``run_supervisor.HOST_LIMIT_ENV``. Sized from a real lockfile: one workspace's 224 crates.io
# crates are a 263 MB cache, so 2 GiB holds several generations of a large workspace.
CAP_ENV = envnames.name("CRATE_CACHE_GIB")
DEFAULT_CAP_GIB = 2
POLL = 0.2                     # how often the cache is measured while cargo runs
IN_USE = ".in-use"             # a turn's shared lock on the cache generation it mounts
FETCH_LOCK = "fetch.lock"      # serializes one repository's prefetches (in the deps directory)
STOPPED = "stopped"            # ``bounded_run``: the ``stop`` predicate ended the run


@dataclass(frozen=True)
class Prefetch:
    """One ecosystem's outcome: what the sandbox mounts and what the seat is told."""
    ecosystem: str
    status: str                       # READY or UNAVAILABLE
    reason: str                       # short, host-written; never raw tool output
    cache: Path | None = None         # host directory mounted read-only when READY
    detail: str = field(default="", compare=False)   # bounded tool output tail, for operators
    boundary: bool = False            # refused by policy (a source the host will not fetch)
    seconds: float = field(default=0.0, compare=False)            # how long the prefetch took
    hold: "_Hold | None" = field(default=None, compare=False, repr=False)  # see ``release``
    install: str = ""                 # npm, Python: the install script, under its mount
    scripts: str = ""                 # npm: the packages whose install scripts do not run
    not_served: str = ""              # Python: the packages left out, each with its reason

    @property
    def ready(self) -> bool:
        return self.status == READY


class _Hold:
    """A turn's shared lock on the cache generation it mounts; closing it is idempotent."""

    def __init__(self, fd: int):
        self.fd: int | None = fd

    def close(self) -> None:
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _cap_setting() -> tuple[int, str | None]:
    raw = (envnames.get("CRATE_CACHE_GIB") or "").strip()
    if not raw:
        return DEFAULT_CAP_GIB, None
    try:
        value = int(raw)
        if not 1 <= value <= 1024:
            raise ValueError("outside 1..1024")
    except ValueError as exc:
        return DEFAULT_CAP_GIB, (f"{CAP_ENV}={raw!r} ignored ({exc}); using "
                                 f"{DEFAULT_CAP_GIB} GiB")
    return value, None


def cache_cap() -> int:
    """The crate cache's byte cap: ``DIAKTOROS_CRATE_CACHE_GIB`` (1-1024), else 2 GiB.

    Read at each prefetch. A value nobody can parse keeps the default rather than taking an
    unattended loop down, and ``refused_cap_override`` names it so selftest can say so.
    """
    return _cap_setting()[0] * GIB


def refused_cap_override() -> str | None:
    return _cap_setting()[1]


def human_bytes(value: int) -> str:
    """A size in the largest binary unit it reaches, to at most two decimals ("16 KiB",
    "263.21 MiB", "2 GiB"); under 1 KiB, in bytes."""
    value = int(value)
    for unit, name in ((GIB, "GiB"), (MiB, "MiB"), (1024, "KiB")):
        if value >= unit:
            return f"{value / unit:.2f}".rstrip("0").rstrip(".") + f" {name}"
    return f"{value} byte{'' if value == 1 else 's'}"


def hold(cache: Path) -> int:
    """Take a shared lock on a cache generation, for as long as a turn may read it."""
    fd = os.open(Path(cache) / IN_USE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    return fd


def _held(generation: Path) -> bool:
    """Whether any turn still holds this cache generation (a shared ``IN_USE`` lock)."""
    try:
        fd = os.open(generation / IN_USE, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def hold_until(cache: Path, pending: list[threading.Event]) -> None:
    """Keep a cache generation held until writers a deadline left running have ended."""
    held = _Hold(hold(cache))

    def wait() -> None:
        for event in pending:
            event.wait()
        held.close()
    threading.Thread(target=wait, name="prefetch-settle", daemon=True).start()


def _usage(root: Path) -> int:
    """Disk bytes under ``root`` (allocated blocks, like ``du``); symlinks are not followed."""
    total, stack = 0, [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        total += entry.stat(follow_symlinks=False).st_blocks * 512
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                    except FileNotFoundError:
                        continue
        except (FileNotFoundError, NotADirectoryError):
            continue
    return total


def _paths(root: Path) -> set[str]:
    found, stack = set(), [str(root)]
    while stack:
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    found.add(os.path.relpath(entry.path, root))
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except (FileNotFoundError, NotADirectoryError):
            continue
    return found


def _rmtree(path: Path) -> None:
    def force(_func, target, _exc):
        try:
            os.chmod(os.path.dirname(target), 0o700)
            os.chmod(target, 0o700)
        except OSError:
            pass
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target, ignore_errors=True)
        else:
            try:
                os.unlink(target)
            except OSError:
                pass
    shutil.rmtree(path, onerror=force)


def _discard_new(root: Path, before: set[str]) -> None:
    """Remove everything under ``root`` that was not there before: what a stopped fetch added."""
    removed = None
    for relative in sorted(_paths(root) - before):
        if removed is not None and relative.startswith(removed + os.sep):
            continue
        path = root / relative
        if path.is_dir() and not path.is_symlink():
            _rmtree(path)
            removed = relative
        else:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


def _lock(path: Path, deadline: float) -> int | None:
    """An exclusive lock on ``path``, waiting no later than ``deadline``; None if it never came."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.2)


def cache_root(loop: dict) -> Path:
    """The per-repository host cache: private, under the loop's own state directory."""
    from ..config import state_dir
    root = state_dir(loop) / "deps"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.is_symlink() or root.stat().st_mode & 0o077:
        raise PermissionError(f"{root} must be a private (0700) directory")
    return root


def _read_regular(path: Path, limit: int) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(limit + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > limit:
        raise ValueError("too large")
    return data



def bounded_run(argv: list[str], *, env: dict, cwd: Path, timeout: float,
                limit: int = MAX_OUTPUT, stop=None,
                poll: float = POLL) -> tuple[int | str | None, str]:
    """Run with a scratch environment; keep the last ``limit`` bytes; kill the group on timeout.

    Returns ``(returncode, tail)``; ``returncode`` is ``None`` when the deadline passed, and
    ``STOPPED`` when ``stop()`` (checked about every ``poll`` seconds while it runs) said to end it.
    A slow ``stop`` is checked less often, never more than a third of the time.
    """
    process = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True)
    output = bytearray()
    deadline = time.monotonic() + timeout
    check = time.monotonic() + poll
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    return None, output[-limit:].decode(errors="replace")
                if stop is not None and now >= check:
                    if stop():
                        return STOPPED, output[-limit:].decode(errors="replace")
                    spent = time.monotonic() - now
                    check = time.monotonic() + max(poll, 3 * spent)
                wait = remaining if stop is None else max(min(remaining, check - now), 0.01)
                for key, _ in selector.select(wait):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    output.extend(chunk)
                    del output[:-limit]
        try:
            return process.wait(timeout=max(deadline - time.monotonic(), 0.1)), \
                output[-limit:].decode(errors="replace")
        except subprocess.TimeoutExpired:
            return None, output[-limit:].decode(errors="replace")
    finally:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait()
        process.stdout.close()
