"""Which cargo and rustc a seat's sandbox really runs (#2836, #2841).

Split out of ``deps`` (the file-size ratchet): ``deps.prepare`` asks here before it fetches, so
the host fetches crates with exactly the pair the seat will build with. ``doctor`` asks too.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import tempfile
from typing import NamedTuple


class Tools(NamedTuple):
    """The host paths of the cargo and rustc a seat runs. Two paths, not one root: a seat's PATH
    resolves each on its own, so they can come from different places (#2836 review, F6)."""
    cargo: Path
    rustc: Path


class _Outcome:
    """A ``seat_tools`` answer that is not a pair. Falsy, so ``tools or fallback`` and
    ``if tools`` read as they did when the only such answer was ``None``."""

    def __init__(self, name: str) -> None:
        self.name = name

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return self.name


# The seat's PATH finds a cargo and a rustc that run, and the host cannot show either to be a
# file it knows: it must not fetch with some other pair and call the result this seat's.
UNCONFIRMED = _Outcome("UNCONFIRMED")
# The question was not answered: the sandbox did not start, the probe timed out, or what came
# back was not an answer. Nothing is known, so nothing may be claimed (#2855 review, F1): a
# probe that times out is followed by a turn that starts normally and finds another cargo.
NO_ANSWER = _Outcome("NO_ANSWER")

# Asked inside the sandbox, because only there is the answer true: which cargo and which rustc
# does the seat's PATH find, each on its own, and does each one run? Four rounds of review on
# #2836 (F2, F4, F5, F6) were each a way the host's own reading of the filesystem differed from
# the mount namespace's: a venv mounted under another name, a link in a parent directory, an
# earlier cargo shadowing a later toolchain. The host no longer reads; it asks, and then
# checks by content that the file it would run is the file the sandbox ran.
_FOUND = ('c=$(command -v cargo) && r=$(command -v rustc) '
          '&& "$c" --version >/dev/null 2>&1 && "$r" --version >/dev/null 2>&1 && ')
# ``NO_PAIR`` is the probe's own word for "this PATH has no cargo and rustc that both run", so a
# sandbox that answered "none" is told apart from one that did not answer.
NO_PAIR = "dk-no-pair"
_SEAT_PROBE = _FOUND + 'sha256sum "$c" "$r" || echo ' + NO_PAIR
# The native macOS backend has no mount namespace: a seat's paths are the host's own, so a path
# names the same file on both sides and there is nothing for a digest to settle.
_NATIVE_PROBE = _FOUND + 'printf "%s\\n" "$c" "$r" || echo ' + NO_PAIR
_PROBE_LINE = re.compile(r"([0-9a-f]{64}) [ *](/[^\n]*)\Z")
_MAX_TOOL_BYTES = 1 << 30
_PROBE_TIMEOUT = 30
# Sandbox paths that are the same file on the host: ``contained.command`` binds these at their
# own path. Anything else a seat's PATH can name is under a mount ``_host_path`` knows.
_SAME_PATH = ("/usr/", "/bin/", "/lib/", "/lib64/")


def _host_path(inside: str, mounts: dict[str, Path]) -> Path | None:
    """The host path of the sandbox's ``inside``, or ``None`` when the host cannot name it."""
    if not inside.startswith("/") or "/../" in inside or any(ord(ch) < 32 for ch in inside):
        return None
    for mount, host in mounts.items():
        if inside.startswith(mount + "/"):
            return host / inside[len(mount) + 1:]
    return Path(inside) if inside.startswith(_SAME_PATH) else None


def _sha256(path: Path) -> str:
    """The file's sha256, or ``""`` when it is not a readable regular file of a sane size."""
    import hashlib
    import stat
    digest, left = hashlib.sha256(), _MAX_TOOL_BYTES
    try:
        with open(path, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            while chunk := handle.read(min(1 << 20, left)):
                digest.update(chunk)
                left -= len(chunk)
                if left <= 0:
                    return ""
    except OSError:
        return ""
    return digest.hexdigest()


def _same_file(line: str, mounts: dict[str, Path]) -> Path | None:
    """The host path of one probe line (``<sha256>  <sandbox path>``), only when the host can
    name that path and the file there has that digest. A path that means one file in the sandbox
    and another on the host (a link written in the sandbox's own names) is not the same file."""
    found = _PROBE_LINE.match(line)
    host = _host_path(found.group(2), mounts) if found else None
    return host if host is not None and _sha256(host) == found.group(1) else None


def _native_file(line: str, roots: list[Path]) -> Path | None:
    """One native probe line (a path) as a host path: a regular file under a root the turn
    reads, or under the system prefixes. Anything else is not a file the host can name."""
    if not line.startswith("/") or "/../" in line or any(ord(ch) < 32 for ch in line):
        return None
    path = Path(line)
    inside = line.startswith(_SAME_PATH) or any(path.is_relative_to(root) for root in roots)
    return path if inside and path.is_file() else None


def ask(entry: list[str], venv: Path, runtime: Path, node: Path | None, go: Path | None,
        rust: Path | None):
    """Run ``entry`` in a sandbox mounted as a turn's is, with an empty checkout. ``stdout`` is
    text. Raises what ``contained.run`` does."""
    from . import contained
    with tempfile.TemporaryDirectory(prefix="dk-seat-") as tmp:
        base = Path(tmp)
        for name in ("code", "home", "work"):
            (base / name).mkdir(mode=0o700)
        (base / "query.txt").write_text("which tools run here\n")
        done = contained.run(code=base / "code", home=base / "home", checkout=base / "work",
                             query=base / "query.txt", venv=Path(venv), runtime=Path(runtime),
                             rust=rust, node=node, go=go, checkout_writable=False,
                             timeout=_PROBE_TIMEOUT, entry=entry)
    if isinstance(done.stdout, bytes):
        done.stdout = done.stdout.decode(errors="replace")
    return done


def seat_tools(venv: Path, runtime: Path, node: Path | None = None, go: Path | None = None,
               rust: Path | None = None) -> Tools | _Outcome | None:
    """The cargo and rustc a seat runs, as host paths, or why there is no such pair:

    * ``Tools``: the pair, each file confirmed to be the one the sandbox ran;
    * ``None``: the sandbox answered, and its PATH has no cargo and rustc that both run;
    * ``UNCONFIRMED``: a pair runs there that the host cannot show to be files it knows;
    * ``NO_ANSWER``: the sandbox did not answer. Every one but ``Tools`` is falsy.

    A recorded toolchain is asked about too, not assumed (#2841): /opt/venv/bin is ahead of
    /opt/rust/bin on a seat's PATH, so a cargo in the Hermes venv is the one the seat runs, and
    the host fetched with the recorded one.

    The probe runs in a sandbox mounted as the turn's is: the same venv, runtime, Node, Go and
    recorded toolchain, because every one of them is a directory on the seat's PATH and any of
    them can hold a cargo (#2855 review, F4). It resolves each tool through that PATH and runs
    each. Under bubblewrap it prints each one's digest, and the host takes a path only if its
    own file there has that digest. The native macOS backend has no mount namespace, so the
    paths it prints are the host's own. So the host fetches with exactly the cargo the seat
    will run: a READY prefetch is never about a different one.

    Never raises.
    """
    from . import contained
    native = sys.platform == "darwin"
    try:
        done = ask(["/bin/sh", "-c", _NATIVE_PROBE if native else _SEAT_PROBE], venv, runtime,
                   node, go, rust)
    except Exception:
        return NO_ANSWER
    lines = (done.stdout or "").splitlines()
    if done.returncode == 0 and lines[-1:] == [NO_PAIR]:
        return None
    if done.returncode != 0 or len(lines) != 2:
        return NO_ANSWER
    mounted = {"/opt/venv": venv, contained.NODE_MOUNT: node, contained.GO_MOUNT: go,
               contained.RUST_MOUNT: rust}
    mounts = {inside: Path(host) for inside, host in mounted.items() if host}
    found = ([_native_file(line, list(mounts.values())) for line in lines] if native
             else [_same_file(line, mounts) for line in lines])
    return Tools(*found) if all(found) else UNCONFIRMED
