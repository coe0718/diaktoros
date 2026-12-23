"""Python, end to end on the host: fetch the wheels a project pins, for an offline install
(#669 step 5, #3202).

The host never runs pip, and never opens a wheel. It reads the project's lock or requirements file
as data (``python_lock``) for the Python the seat's sandbox runs (``interpreter``), asks PyPI for
each version's files and picks the wheel that fits (``wheels``), and fetches it hash-checked
(``fetch``). The sandbox mounts two things read-only at ``contained.PYTHON_MOUNT``:

- **The wheels**, ``wheels/<file name>``, where ``pip --find-links`` looks.
- **One directory a head**, ``heads/<id>``: ``requirements.txt``, every served package with the
  one hash it may have; ``not-served.txt``, every other one with its reason; and ``install``, the
  script the seat runs. ``<id>`` is the hash of all three, so two turns never write over each
  other's.

**Package by package.** What has no usable wheel is named and left out, and the rest is served:
the install is given the whole list and told not to look for more (``--no-deps``). So one package
that needs a build does not cost a seat all the others.

**Bounded.** The time is shared with the other prefetches. The bytes are the cache's cap
(``common.cache_cap``, its own for each ecosystem). PyPI says how large each file is, so what fits
is decided before anything is written, the head's own files first, and no download may be larger
than it was said to be.
When earlier heads left too little room, a new generation is started (``generations``). A head
larger than the whole cap gets its smaller packages, and the others are named.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib

from . import common, fetch, python_lock, wheels
from .generations import Generations
from .interpreter import PIP_WHEEL
from .markers import Target, python_allowed

WORKERS = 16
MAX_PINS = 4000
BLOCK = 4096                           # disk space goes in these: a small file takes a whole one
MAX_PYPROJECT = 1024 * 1024
UNPACKED = 4                           # a wheel's files take up to about this many times its size
NAMED = 5                              # packages a reason names, before "and N more"
SEAT_NAMED = 20                        # ... and what the seat is told; the file has them all
SERVED = "served"                      # the part of the cache the sandbox mounts
CACHES = Generations("python")
# Refused for where it comes from, not for what PyPI has: the host's deliberate boundary.
BOUNDARY = frozenset({python_lock.VCS, python_lock.URL, python_lock.LOCAL, python_lock.EDITABLE,
                      python_lock.OTHER_INDEX, python_lock.NAMES_INDEX})

# Run by the seat, in the sandbox. `-I`: neither the checkout nor the seat's own code (PYTHONPATH)
# can stand in for a module of venv or pip. `--isolated`: no pip setting from the environment or a
# file. pip runs from the wheel Python carries, as ensurepip runs it, but without its TLS store: a
# distribution's pip reads the system's certificates from /etc as it starts, and the sandbox has
# none (nor a network to use them on).
#
# Nothing that was there is ever deleted or replaced. It installs only into a directory it has just
# made: the next free name, when none was given. A token in that directory says it is that one, so
# a failed install removes it and never another put in its place. A finished one is known by the
# same token in /tmp, where the checkout cannot bring one along.
INSTALL = r"""#!/bin/sh
# Written by the Diaktoros host: installs this head's Python packages offline.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
asked=${1:-@PLACE@}
case $asked in /*) ;; *) asked=$(pwd)/$asked ;; esac
asked=${asked%/}
how() { echo "run Python as: PYTHONPATH=/work:/work/src $1/bin/python (for example -m pytest)"; }
record() { echo "/tmp/python-deps.$(printf %s "$1" | cksum | tr -dc 0-9)"; }
installed() {
    [ -x "$1/bin/python" ] && [ -f "$1/.diaktoros" ] &&
        [ "$(cat "$(record "$1")" 2>/dev/null)" = "$here $(cat "$1/.diaktoros")" ]
}
mkdir -p "$(dirname "$asked")"
venv=$asked
number=1
until mkdir "$venv" 2>/dev/null; do
    if installed "$venv"; then echo "already installed in $venv"; how "$venv"; exit 0; fi
    if [ ! -e "$venv" ] && [ ! -L "$venv" ]; then echo "cannot make $venv" >&2; exit 2; fi
    if [ $# -gt 0 ]; then
        echo "$venv is already there, so it is left alone: give a directory that is not" >&2; exit 2
    fi
    number=$((number + 1))
    venv=$asked-$number
done
token=$(mktemp -u XXXXXXXXXXXXXXXX)
echo "$token" > "$venv/.diaktoros"
undo() { if [ "$(cat "$venv/.diaktoros" 2>/dev/null)" = "$token" ]; then rm -rf "$venv"; fi; }
trap undo EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
python3 -I -m venv --without-pip "$venv"
"$venv/bin/python" -I - --isolated --disable-pip-version-check --no-input --no-cache-dir \
    install --no-index --find-links "$here/../../wheels" --require-hashes --no-deps \
    --only-binary :all: --no-compile --quiet -r "$here/requirements.txt" <<'PIP'
@PIP_WHEEL@
import runpy, sys
sys.path.insert(0, pip)
sys.modules["pip._vendor.truststore"] = None
runpy.run_module("pip", run_name="__main__", alter_sys=True)
PIP
echo "$here $token" > "$(record "$venv")"
trap - EXIT
echo "installed @COUNT@ packages in $venv"
how "$venv"
"""


def is_python(checkout: Path) -> bool:
    """Whether the head has a file at one of the places the reader looks."""
    return any(os.path.lexists(Path(checkout) / name)
               for name in (*python_lock.LOCKS, *python_lock.REQUIREMENTS))


def _unavailable(reason: str, **more) -> common.Prefetch:
    return common.Prefetch("python", common.UNAVAILABLE, reason, **more)


def _said(refused, most: int) -> str:
    """Packages not served, each with its reason: at most ``most``, then how many more."""
    named = [f"{item.entry} ({item.reason})" for item in refused[:most]]
    more = len(refused) - len(named)
    return "; ".join(named) + (f"; and {more} more" if more else "")


def _project_accepts(checkout: Path, target: Target) -> bool:
    """Whether ``pyproject.toml``'s own ``requires-python`` admits the seat's Python. True when
    it has none that can be read: the packages then decide."""
    try:
        doc = tomllib.loads(common._read_regular(checkout / "pyproject.toml",
                                                 MAX_PYPROJECT).decode())
    except (OSError, ValueError, RecursionError):
        return True
    project = doc.get("project")
    return python_allowed(project.get("requires-python") if isinstance(project, dict) else None,
                          target)


def prefetch_python(checkout: Path, cache_parent: Path | None, target: Target | str | None,
                    timeout: float = common.FETCH_TIMEOUT,
                    cap: int | None = None) -> common.Prefetch | None:
    """Fetch a staged head's wheels into the newest generation under ``cache_parent``.

    ``target`` is the seat's Python, or why it could not be told (``interpreter``). ``None`` when
    the head has none of the files ``python_lock`` reads. Never raises for a reason the pull
    request controls: that is an UNAVAILABLE outcome. A READY one holds the cache."""
    deadline = time.monotonic() + timeout
    checkout = Path(checkout)
    if not is_python(checkout):
        return None
    if sys.platform == "darwin":
        return _unavailable("the macOS sandbox does not serve Python packages yet")
    if not isinstance(target, Target):
        return _unavailable(target or "the host was not told which Python this sandbox runs")
    if not _project_accepts(checkout, target):
        return _unavailable("the project's pyproject.toml does not accept this sandbox's Python "
                            f"{target.python}")
    try:
        lock = python_lock.read_at(checkout, target)
    except python_lock.LockfileRefused as why:
        return _unavailable(str(why))
    if lock is None:                             # e.g. ``requirements`` is a link
        return None
    if not lock.pins:
        if not lock.refused:
            return _unavailable(f"{lock.file} pins no package for this sandbox's Python")
        return _unavailable(f"{lock.file} pins nothing the host serves: "
                            + _said(lock.refused, NAMED),
                            boundary=all(item.reason in BOUNDARY for item in lock.refused))
    if len(lock.pins) > MAX_PINS:
        return _unavailable(f"{lock.file} pins more than {MAX_PINS} packages")
    if cache_parent is None:
        return _unavailable("the host dependency cache is unusable (it must be a private 0700 "
                            "directory under the loop's state_dir)")
    coverage = _cover(lock, target, deadline)
    cap = common.cache_cap() if cap is None else cap
    parent = Path(cache_parent)
    fetching = common._lock(parent / common.FETCH_LOCK, deadline)
    if fetching is None:
        return _unavailable("another prefetch for this repository did not finish in time")
    try:
        return _locked(parent, lock.file, target, coverage, deadline, cap)
    finally:
        os.close(fetching)


def _cover(lock: python_lock.PythonLock, target: Target, deadline: float) -> wheels.Coverage:
    """``wheels.cover``, with PyPI asked about many packages at once."""
    def ask(pin):
        try:
            return wheels.release_files(pin, deadline=deadline)
        except fetch.FetchRefused as why:
            return why
    with ThreadPoolExecutor(WORKERS, thread_name_prefix="python-prefetch") as pool:
        answers = dict(zip(lock.pins, pool.map(ask, lock.pins), strict=True))

    def lookup(pin):
        if isinstance(answers[pin], fetch.FetchRefused):
            raise answers[pin]
        return answers[pin]
    return wheels.cover(lock, target, lookup)


def _blocks(size: int) -> int:
    return -(-size // BLOCK) * BLOCK


def _fit(cache: Path | None, wanted: tuple[wheels.Wheel, ...], room: int):
    """(there already, to download, does not fit): the smallest are taken first, so that as many
    packages as possible are served. ``cache`` is None for an empty one."""
    there, fetched, over = [], [], []
    for wheel in sorted(wanted, key=lambda wheel: (wheel.file.size, wheel.file.name)):
        if cache is not None and (cache / SERVED / "wheels" / wheel.file.name).is_file():
            there.append(wheel)
        elif _blocks(wheel.file.size) <= room:
            room -= _blocks(wheel.file.size)
            fetched.append(wheel)
        else:
            over.append(wheel)
    return there, fetched, over


@dataclass(frozen=True)
class _Plan:
    """What one cache generation can serve of a head: wheels there already, wheels to download,
    those that do not fit; and whether the head's own files do."""
    there: list
    fetched: list
    over: list
    fits: bool


def _plan(cache: Path | None, coverage: wheels.Coverage, cap: int) -> _Plan:
    """The head's own files come first, at their largest: every package in both lists, with a
    long reason. They take no room when this very head was written before, so a head that nearly
    fills the cache does not start a new generation each turn. ``cache`` is None for an empty
    one."""
    whole = _head_files(coverage.wheels, [*coverage.refused, *(
        python_lock.Refused(wheel.pin.label, "x" * 200) for wheel in coverage.wheels)])
    own = sum(_blocks(len(data)) for data in whole.values()) + 8 * BLOCK
    room = cap - own - (0 if cache is None else common._usage(cache))
    there, fetched, over = _fit(cache, coverage.wheels, room)
    written = cache is not None and _head_at(
        cache, _head_files(there, [*coverage.refused, *_past(over, cap)])).is_dir()
    return _Plan(there, fetched, over, room >= 0 or written)


def _past(over: list, cap: int) -> list[python_lock.Refused]:
    limit = f"past the host cache's {common.human_bytes(cap)} limit"
    return [python_lock.Refused(wheel.pin.label, limit) for wheel in over]


def _locked(parent: Path, file: str, target: Target, coverage: wheels.Coverage, deadline: float,
            cap: int) -> common.Prefetch:
    """``prefetch_python`` under the repository's fetch lock."""
    in_use = CACHES.drop_older(parent)
    cache = CACHES.newest(parent)
    plan = _plan(cache, coverage, cap)
    if (plan.over or not plan.fits) and not in_use:
        fresh = _plan(None, coverage, cap)       # earlier heads may have taken the room
        if fresh.fits and (not plan.fits or len(fresh.over) < len(plan.over)):
            cache, plan = CACHES.new(parent), fresh
    held = ("; an older cache is still in use by a running turn, so it cannot be replaced yet"
            if in_use and (plan.over or not plan.fits) else "")
    if not plan.fits:
        return _unavailable(f"{file}: its packages would exceed the host cache's "
                            f"{common.human_bytes(cap)} limit{held}")
    (cache / SERVED / "wheels").mkdir(mode=0o700, parents=True, exist_ok=True)
    failed = _download(cache, plan.fetched, deadline)
    served = [wheel for wheel in (*plan.there, *plan.fetched) if wheel.pin not in failed]
    refused = [*coverage.refused, *(python_lock.Refused(pin.label, why)
                                    for pin, why in failed.items()), *_past(plan.over, cap)]
    if not served:
        return _unavailable(f"{file}: none of its packages could be served: "
                            + _said(refused, NAMED) + held)
    install = _write_head(cache, _head_files(served, refused))
    hold = common._Hold(common.hold(cache))
    CACHES.drop_older(parent)
    reason = (f"{file}: {len(served)} package{'' if len(served) == 1 else 's'} served for CPython "
              f"3.{target.minor}")
    if refused:
        reason += f", {len(refused)} not: {_said(refused, NAMED)}{held}"
    return common.Prefetch("python", common.READY, reason, cache=cache, install=install,
                           not_served=_said(refused, SEAT_NAMED), hold=hold)


def _download(cache: Path, wanted: list[wheels.Wheel], deadline: float) -> dict:
    """Fetch each wheel into ``cache``; why not, by pin, for those that failed."""
    pending: list[threading.Event] = []          # refusals whose writer may still be running

    def one(wheel: wheels.Wheel) -> str | None:
        try:
            fetch.fetch(wheel.file.url, wheel.integrity, cache / SERVED / "wheels",
                        wheel.file.name, allowed=frozenset({wheels.FILES}),
                        max_bytes=wheel.file.size, deadline=deadline)
            return None
        except fetch.FetchRefused as why:
            if not why.settled.is_set():
                pending.append(why.settled)
            return str(why)
        except OSError:
            return "the host cache could not be written"
    with ThreadPoolExecutor(WORKERS, thread_name_prefix="python-prefetch") as pool:
        results = list(zip(wanted, pool.map(one, wanted), strict=True))
    if pending:
        common.hold_until(cache, pending)
    return {wheel.pin: why for wheel, why in results if why is not None}


def _head_files(served, refused) -> dict[str, bytes]:
    """A head's own files, by name."""
    from .. import contained
    large = sum(wheel.file.size for wheel in served) * UNPACKED > contained.SCRATCH_SIZE // 2
    # The scratch is small; the build target's tmpfs is the checkout's, or one of its own.
    place = "$CARGO_TARGET_DIR/python-deps" if large else "/tmp/python-deps"
    lines = sorted(f"{wheel.pin.label} --hash=sha256:{wheel.file.sha256}\n" for wheel in served)
    return {"requirements.txt": "".join(lines).encode(),
            "not-served.txt": "".join(f"{item.entry}: {item.reason}\n"
                                      for item in refused).encode(),
            "install": INSTALL.replace("@PIP_WHEEL@", PIP_WHEEL.strip()).replace(
                "@PLACE@", place).replace("@COUNT@", str(len(served))).encode()}


def _head_at(cache: Path, files: dict[str, bytes]) -> Path:
    """Where a head with these files is: its name is their hash."""
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(f"{name}:{len(data)}:".encode() + data)
    return cache / SERVED / "heads" / digest.hexdigest()[:32]


def _write_head(cache: Path, files: dict[str, bytes]) -> str:
    """Write a head's files, whole or not at all; the install script's path under the mount."""
    made = _head_at(cache, files)
    made.parent.mkdir(mode=0o700, exist_ok=True)
    if not made.is_dir():                        # one fetch at a time a repository: no race
        new = Path(tempfile.mkdtemp(prefix=".new-", dir=made.parent))
        for name, data in files.items():
            (new / name).write_bytes(data)
        new.rename(made)
    return f"heads/{made.name}/install"
