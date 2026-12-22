"""npm, end to end on the host: fetch what a lockfile pins, for an offline install (#669, #3200).

The host never runs npm, and never unpacks a tarball. It reads ``package-lock.json`` as data
(``npm``), fetches each package from the public registry by name and version (``fetch``, hash
checked), and writes two things the sandbox mounts read-only at ``contained.NPM_MOUNT``:

- **The tarballs, where npm itself looks for them.** npm finds a package it has an integrity for
  by that hash alone, in ``_cacache/content-v2/<algorithm>/<hex>`` (cacache's content store). So a
  file the fetcher verified and named by its hash is a cache hit, with no index and no
  ``npm cache add``. The name comes from the hash, never from the lockfile's text.
- **One directory a head**, ``heads/<id>``: the install's copy of the lockfile, in which every
  entry has the public registry's URL and an integrity (the shape ``npm ci --offline`` accepts:
  docs/dependency-prefetch-design.md), and ``install``, the script the seat runs. ``<id>`` is the
  hash of both, so two turns never write over each other's.

**All or nothing.** ``npm ci`` installs every package or none, so one required package that
cannot be served makes the outcome UNAVAILABLE, naming it. An ``optional`` one may be missing: npm
goes on without it. One meant for another system (``os``, ``cpu``) is not fetched at all.

**Bounded.** The time is the prefetch's, shared with Rust's. The bytes are the cache's cap
(``common.cache_cap``; npm's cache and the crate cache each get it), and it covers everything
published: tarballs, each head's lockfile copy and script, and the directories they need. It is
enforced before anything is written: ``_Room`` sets the head's own files aside, then hands each
download the most it may write, and what is handed out never exceeds what is left. When earlier
heads left too little, the fetch is tried once more in a new, empty cache generation.

**A generation keeps its path for life** (``npm-<number>``, the newest is the one in use). A turn is
handed that path at its prefetch and mounts it later, after another turn may have started a new
generation: renaming the old one would mount the other head's packages (#3349 review). An older
generation is deleted once no turn holds it.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import os
from pathlib import Path
import platform
import sys
import tempfile
import threading
import time

from . import common, fetch, npm

WORKERS = 16
MAX_TARBALL = 256 * common.MiB
SHARE = 32 * common.MiB                # what a download may write before it asks for more
BLOCK = 4096                           # disk space goes in these: a small file takes a whole one
AROUND = 3 * BLOCK                     # a tarball's last, part-filled block and its two directories
NAMED = 5                              # packages a reason names, before "and N more"
SCRIPTS_NAMED = 20                     # packages with a skipped install script the seat is told
SERVED = "served"                      # the part of the cache the sandbox mounts
GENERATION = "npm-"                     # ... and a number that only grows
CONTENT = "_cacache/content-v2"
SYSTEM_NPM = Path("/usr/bin/npm")       # the sandbox mounts /usr, and its PATH has /usr/bin
_CPU = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64", "arm64": "arm64"}

# Run by the seat, in the sandbox. The checkout's lockfile is put back however the install ends,
# so a fixer never publishes the host's copy. Flags, not the project's .npmrc, decide where npm
# looks and that no script runs. `--allow-remote`: a scope's own registry in .npmrc makes npm call
# the public URL "remote" and refuse it; with no network, only what is in the cache is there
# either way. A read-only checkout (the adjudicator's) is copied first. It counts as installed
# only while a mark outside the copy, written once `npm ci` succeeded there, and the copy's
# node_modules are both there: the checkout can never bring the mark along, a failed copy or
# install leaves none (it is removed before anything else), and removing the copy or its
# node_modules means installing again (#3351). The copy is ours: it is made writable, so a
# read-only directory in the checkout can be installed into and removed (#3366).
INSTALL = r"""#!/bin/sh
# Written by the Diaktoros host: installs this head's npm packages offline.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
work=${1:-/work}
mark=
if [ ! -w "$work" ]; then
    mark=/target/npm-installed
    if [ -e "$mark" ] && [ -d /target/npm-work/node_modules ]; then
        echo "already installed in /target/npm-work"; exit 0
    fi
    rm -f "$mark"
    if [ -e /target/npm-work ]; then chmod -R u+w /target/npm-work; rm -rf /target/npm-work; fi
    mkdir /target/npm-work
    cp -R "$work"/. /target/npm-work
    chmod -R u+w /target/npm-work
    work=/target/npm-work
fi
cd "$work"
kept=$(mktemp -d)
cp package-lock.json "$kept/package-lock.json"
restore() { cp "$kept/package-lock.json" "$work/package-lock.json"; rm -rf "$kept"; }
trap restore EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
cp "$here/package-lock.json" package-lock.json
npm ci --offline --ignore-scripts --cache "$here/../.." --logs-dir "$kept/logs" \
    --userconfig /dev/null --replace-registry-host never --allow-remote all \
    --include dev --include optional --no-audit --no-fund --no-update-notifier
[ -z "$mark" ] || { mkdir -p node_modules; : > "$mark"; }
echo "installed in $work"
"""


class _TooBig(Exception):
    """The cache's cap was reached."""


class _Room:
    """The bytes left under the cap, handed out so that concurrent downloads never exceed it."""

    def __init__(self, left: int, deadline: float):
        self._left, self._out, self._deadline = left, 0, deadline
        self._changed = threading.Condition()

    def take(self, want: int) -> int:
        """The most one download may write: ``want``, or all that is left once no other
        download holds any (one that finishes gives back what it did not use)."""
        with self._changed:
            while self._left < want and self._out:
                wait = self._deadline - time.monotonic()
                if wait <= 0:
                    raise fetch.FetchRefused("the prefetch ran out of time")
                self._changed.wait(wait)
            granted = min(want, self._left)
            if granted <= 0:
                raise _TooBig
            self._left -= granted
            self._out += 1
            return granted

    def set_aside(self, size: int) -> None:
        """Keep ``size`` bytes for what is written later; ``_TooBig`` when they are not left."""
        with self._changed:
            if size > self._left:
                raise _TooBig
            self._left -= size

    def give_back(self, unused: int) -> None:
        with self._changed:
            self._left += unused
            self._out -= 1
            self._changed.notify_all()


def _unavailable(reason: str, **more) -> common.Prefetch:
    return common.Prefetch("npm", common.UNAVAILABLE, reason, **more)


def _list(names, most: int = NAMED) -> str:
    names = list(names)
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def _matches(allowed: tuple[str, ...], value: str) -> bool:
    """npm's ``os``/``cpu`` rule: a ``!name`` excludes, and any plain names are the only ones."""
    if "!" + value in allowed:
        return False
    plain = [name for name in allowed if not name.startswith("!")]
    return not plain or value in plain or "any" in plain


def _for_this_sandbox(package: npm.NpmPackage) -> bool:
    machine = platform.machine().lower()
    return _matches(package.os, "linux") and _matches(package.cpu, _CPU.get(machine, machine))


def _content(integrity: str) -> tuple[Path, str]:
    """Where npm looks for the content of ``integrity``, under the mounted cache."""
    parsed = fetch.parse_integrity(integrity)
    digest = parsed.digest.hex()
    return Path(CONTENT) / parsed.algorithm / digest[:2] / digest[2:4], digest[4:]


def _has_npm(node: Path | None) -> bool:
    """Whether a sandbox has an ``npm``: the recorded Node's, else the host's /usr one."""
    return any(os.access(path, os.X_OK) for path in (
        *([Path(node) / "bin" / "npm"] if node else []), SYSTEM_NPM))


class _Head:
    """One head's fetch into ``cache``: what was served, and what was not and why."""

    def __init__(self, cache: Path, deadline: float, room: _Room):
        self.cache, self.deadline, self.room = cache, deadline, room
        self.pending: list[threading.Event] = []     # refusals whose writer may still be running
        self.full = False

    def integrity(self, package: npm.NpmPackage) -> str | fetch.FetchRefused:
        try:
            return npm.registry_integrity(package.name, package.version, deadline=self.deadline)
        except fetch.FetchRefused as why:
            return why

    def tarball(self, package: npm.NpmPackage) -> str | None:
        """Fetch one package unless it is there; None, or why it is not served."""
        if self.full:
            return "the cache's size limit"
        directory, name = _content(package.integrity)
        directory = self.cache / SERVED / directory
        if (directory / name).is_file():
            return None
        try:
            why = self._download(package, directory, name, SHARE)
            if isinstance(why, fetch.TooLarge):        # rare: again, with the most a file may be
                why = self._download(package, directory, name, MAX_TARBALL)
        except _TooBig:
            self.full = True
            return "the cache's size limit"
        return None if why is None else str(why)

    def _download(self, package: npm.NpmPackage, directory: Path, name: str,
                  want: int) -> fetch.FetchRefused | None:
        """One download of at most ``want`` bytes; ``_TooBig`` when the room left is less, and
        the file is larger than that."""
        try:
            granted = self.room.take(want + AROUND)
        except fetch.FetchRefused as why:
            return why
        if granted <= AROUND:
            self.room.give_back(granted)
            raise _TooBig
        used = 0
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            written = fetch.fetch(package.url, package.integrity, directory, name,
                                  allowed=frozenset({npm.REGISTRY}), max_bytes=granted - AROUND,
                                  deadline=self.deadline)
            used = min(written.stat().st_size + AROUND, granted)
            return None
        except fetch.FetchRefused as why:
            if not why.settled.is_set():
                self.pending.append(why.settled)
                used = granted                       # it may still land: never handed out again
            if isinstance(why, fetch.TooLarge) and granted < want + AROUND:
                raise _TooBig from None
            return why
        except OSError:
            return fetch.FetchRefused("the host cache could not be written")
        finally:
            self.room.give_back(granted - used)


@dataclass(frozen=True)
class _Served:
    """What one head's fetch came to."""
    lock: npm.NpmLock                    # with every integrity it has
    copy: bytes                          # the install's lockfile, its room set aside
    missing: dict[str, str]              # required and not served: why, by ``name@version``
    without: list[str]                   # optional, for this system, and not served
    served: int
    elsewhere: int                       # optional, for another system: not fetched


def _serve(head: _Head, doc: dict, lock: npm.NpmLock) -> "_Served":
    """Fetch ``lock``'s packages for this sandbox; ``_TooBig`` when not even the head's own files
    fit. Those come first, so an optional package never takes the room they need, and so do the
    required packages, all of them before any optional one (#3362): an optional download that
    fills the cache leaves the required ones served, whatever the lockfile's order."""
    wanted = [p for p in lock.packages if not p.optional or _for_this_sandbox(p)]
    with ThreadPoolExecutor(WORKERS, thread_name_prefix="npm-prefetch") as pool:
        bare = [p for p in wanted if p.integrity is None]
        found = {(p.name, p.version): got for p, got in zip(bare, pool.map(head.integrity, bare),
                                                            strict=True)}

        def lookup(name: str, version: str) -> str:
            got = found.get((name, version))
            if got is None:
                raise fetch.FetchRefused("not needed on this system")
            if isinstance(got, fetch.FetchRefused):
                raise got
            return got
        filled = npm.fill_integrity(lock, lookup)
        copy = npm.install_copy(doc, filled)
        head.room.set_aside(_head_size(head.cache, copy))
        keep = {(p.name, p.version) for p in wanted}
        ready = [p for p in filled.packages if (p.name, p.version) in keep]
        why = {}
        for part in ([p for p in ready if not p.optional], [p for p in ready if p.optional]):
            why.update(zip(part, pool.map(head.tarball, part), strict=True))
    missing = {f"{p.name}@{p.version}": reason for p, reason in why.items()
               if reason is not None and not p.optional}
    missing.update((r.entry, r.reason) for r in filled.refused if not r.optional)
    unneeded = {f"{p.name}@{p.version}" for p in lock.packages if (p.name, p.version) not in keep}
    without = [f"{p.name}@{p.version}" for p, reason in why.items()
               if reason is not None and p.optional]
    without += [r.entry for r in filled.refused if r.optional and r.entry not in unneeded]
    return _Served(filled, copy, missing, without, list(why.values()).count(None), len(unneeded))


def _head_name(copy: bytes) -> str:
    return hashlib.sha256(len(copy).to_bytes(8, "big") + copy + INSTALL.encode()).hexdigest()[:32]


def _head_size(cache: Path, copy: bytes) -> int:
    """The disk space ``_write_head`` will take: nothing for a head that is already there."""
    if (cache / SERVED / "heads" / _head_name(copy)).is_dir():
        return 0
    files = sum(-(-len(data) // BLOCK) * BLOCK for data in (copy, INSTALL.encode()))
    return files + 3 * BLOCK                     # its directory, heads/ and the hash's own


def _write_head(cache: Path, copy: bytes) -> str:
    """Write the head's lockfile copy and install script; its path under the mount."""
    name = _head_name(copy)
    heads = cache / SERVED / "heads"
    heads.mkdir(mode=0o700, exist_ok=True)
    if not (heads / name).is_dir():              # one fetch at a time a repository: no race
        made = Path(tempfile.mkdtemp(prefix=".new-", dir=heads))
        (made / "package-lock.json").write_bytes(copy)
        (made / "install").write_bytes(INSTALL.encode())
        made.rename(heads / name)                # whole or absent, whatever ends the host
    return f"heads/{name}/install"


def _attempt(cache: Path, doc: dict, lock: npm.NpmLock, deadline: float, cap: int):
    """One try into ``cache``: a Prefetch without its hold, or ``common.STOPPED`` at the cap."""
    (cache / SERVED / CONTENT).mkdir(mode=0o700, parents=True, exist_ok=True)
    before = common._paths(cache)
    head = _Head(cache, deadline, _Room(cap - common._usage(cache), deadline))
    try:
        got = _serve(head, doc, lock)
    except _TooBig:                              # before any download: nothing was written
        return common.STOPPED
    missing, without = got.missing, got.without
    if head.pending:
        _hold_until(cache, head.pending)
    if head.full and missing:
        if not head.pending:
            common._discard_new(cache, before)
        return common.STOPPED
    if missing:
        first = next(iter(missing))
        rest = len(missing) - 1
        return _unavailable(
            f"{first} was not served: {missing[first]}"
            + (f"; nor were {_list(list(missing)[1:])}" if rest else "")
            + ". npm installs every required package or none")
    install = _write_head(cache, got.copy)
    scripts = [f"{p.name}@{p.version}" for p in got.lock.scripts
               if not p.optional or _for_this_sandbox(p)]
    reason = f"package-lock.json's npm packages are served ({got.served})"
    if got.elsewhere:
        reason += f", {got.elsewhere} optional for other systems left out"
    if without:
        reason += f", {len(without)} optional ones not served ({_list(without)})"
    if scripts:
        reason += f", {len(scripts)} with an install script that does not run"
    return common.Prefetch("npm", common.READY, reason, cache=cache, install=install,
                           scripts=_list(scripts, SCRIPTS_NAMED))


def _hold_until(cache: Path, pending: list[threading.Event]) -> None:
    """Keep the cache generation held until writers a deadline left running have ended."""
    held = common._Hold(common.hold(cache))

    def wait() -> None:
        for event in pending:
            event.wait()
        held.close()
    threading.Thread(target=wait, name="npm-prefetch-settle", daemon=True).start()


def prefetch_npm(checkout: Path, cache_parent: Path | None, node: Path | None,
                 timeout: float = common.FETCH_TIMEOUT,
                 cap: int | None = None) -> common.Prefetch | None:
    """Fetch a staged head's npm packages into the newest generation under ``cache_parent``.

    ``None`` when the head has no ``package-lock.json`` at its root. Never raises for a reason
    the pull request controls: that is an UNAVAILABLE outcome. A READY one holds the cache."""
    deadline = time.monotonic() + timeout
    checkout = Path(checkout)
    if not os.path.lexists(checkout / npm.LOCKFILE):
        return None
    if sys.platform == "darwin":
        return _unavailable("the macOS sandbox does not serve npm packages yet")
    if os.path.lexists(checkout / "npm-shrinkwrap.json"):
        return _unavailable("the head has an npm-shrinkwrap.json, which npm uses instead of its "
                            "package-lock.json, and the host reads only the latter")
    if not _has_npm(node):
        return _unavailable("this sandbox has no npm the host knows of (`hermes dk setup --node "
                            "PATH` records a Node that has one)")
    try:
        doc, lock = npm.read_document_at(checkout)
    except npm.LockfileRefused as why:
        return _unavailable(str(why))
    if cache_parent is None:
        return _unavailable("the host dependency cache is unusable (it must be a private 0700 "
                            "directory under the loop's state_dir)")
    refused = [r for r in lock.refused if not r.optional]
    if refused:                            # nothing is downloaded for an install that cannot work
        return _unavailable(f"{refused[0].entry} is {refused[0].reason}"
                            + (f"; {_list(r.entry for r in refused[1:])} refused too"
                               if refused[1:] else "")
                            + ". npm installs every required package or none", boundary=True)
    cap = common.cache_cap() if cap is None else cap
    parent = Path(cache_parent)
    fetching = common._lock(parent / common.FETCH_LOCK, deadline)
    if fetching is None:
        return _unavailable("another prefetch for this repository did not finish in time")
    try:
        return _locked(parent, doc, lock, deadline, cap)
    finally:
        os.close(fetching)


def _generations(parent: Path) -> list[Path]:
    """The cache generations there are, the newest last."""
    return sorted((path for path in parent.glob(GENERATION + "*")
                   if path.is_dir() and not path.is_symlink()
                   and path.name.removeprefix(GENERATION).isdecimal()),
                  key=lambda path: int(path.name.removeprefix(GENERATION)))


def _new_generation(parent: Path) -> Path:
    """An empty generation, newer than every other whatever the clock says."""
    last = [int(path.name.removeprefix(GENERATION)) for path in _generations(parent)[-1:]]
    made = parent / f"{GENERATION}{max([time.time_ns(), *(number + 1 for number in last)])}"
    made.mkdir(mode=0o700)
    return made


def _drop_older(parent: Path) -> bool:
    """Delete every generation but the newest that no turn holds; whether one is still held."""
    for generation in _generations(parent)[:-1]:
        if not common._held(generation):
            common._rmtree(generation)
    return len(_generations(parent)) > 1


def _locked(parent: Path, doc: dict, lock: npm.NpmLock, deadline: float,
            cap: int) -> common.Prefetch:
    """``prefetch_npm`` under the repository's fetch lock."""
    in_use = _drop_older(parent)
    cache = (_generations(parent) or [None])[-1] or _new_generation(parent)
    earlier = any(path.is_file() for path in (cache / SERVED).rglob("*"))
    outcome = _attempt(cache, doc, lock, deadline, cap)
    if outcome is common.STOPPED and earlier:
        if in_use:
            return _over(cap, "; the previous cache is still in use by a running turn, so it "
                              "cannot be replaced yet")
        cache = _new_generation(parent)
        outcome = _attempt(cache, doc, lock, deadline, cap)
        if outcome is common.STOPPED or not outcome.ready:
            common._rmtree(cache)           # this head alone does not fit: the old one stays
    if outcome is common.STOPPED:
        return _over(cap)
    if outcome.ready:
        outcome = replace(outcome, hold=common._Hold(common.hold(cache)))
    _drop_older(parent)
    return outcome


def _over(cap: int, why: str = "") -> common.Prefetch:
    return _unavailable("the npm packages would exceed the host cache's "
                        f"{common.human_bytes(cap)} limit{why}")
