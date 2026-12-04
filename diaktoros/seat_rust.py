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


class _Unconfirmed:
    """``seat_tools``' answer when a toolchain is recorded and the seat's PATH finds a cargo or
    rustc that runs but that the host cannot show to be a file it knows."""


UNCONFIRMED = _Unconfirmed()

# Asked inside the sandbox, because only there is the answer true: which cargo and which rustc
# does the seat's PATH find, each on its own, and does each one run? Four rounds of review on
# #2836 (F2, F4, F5, F6) were each a way the host's own reading of the filesystem differed from
# the mount namespace's: a venv mounted under another name, a link in a parent directory, an
# earlier cargo shadowing a later toolchain. The host no longer reads; it asks, and then
# checks by content that the file it would run is the file the sandbox ran.
_SEAT_PROBE = ('c=$(command -v cargo) && r=$(command -v rustc) '
               '&& "$c" --version >/dev/null 2>&1 && "$r" --version >/dev/null 2>&1 '
               '&& sha256sum "$c" "$r"')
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


def seat_tools(venv: Path, runtime: Path, node: Path | None = None,
               rust: Path | None = None) -> Tools | _Unconfirmed | None:
    """The cargo and rustc a seat runs, as host paths; ``None`` when the sandbox gave no pair
    that runs. A pair that runs but that the host cannot show to be the same files is ``None``
    with nothing recorded (``NO_TOOLCHAIN`` says so) and ``UNCONFIRMED`` with ``rust`` recorded.

    A recorded toolchain is asked about too, not assumed (#2841): /opt/venv/bin is ahead of
    /opt/rust/bin on a seat's PATH, so a cargo in the Hermes venv is the one the seat runs, and
    the host fetched with the recorded one.

    ``_SEAT_PROBE`` runs in a sandbox mounted as the turn's is (the same venv, runtime, Node
    and recorded toolchain). It resolves each tool through the seat's PATH, runs each, and prints
    each one's digest. The host names the two paths on its side and takes them only if the
    files there have those digests. So the host fetches with exactly the cargo the seat will
    run: a READY prefetch is never about a different one.

    Never raises: a sandbox that cannot start, a probe that times out and an answer the host
    cannot confirm are all "none", which the seat is told to confirm.
    """
    from . import contained
    if rust and sys.platform == "darwin":
        # The native backend mounts nothing under /opt names, so its answer is in host paths
        # this function cannot check against a mount. No answer: the recorded one is used.
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="dk-rust-") as tmp:
            base = Path(tmp)
            for name in ("code", "home", "work"):
                (base / name).mkdir(mode=0o700)
            (base / "query.txt").write_text("which cargo and rustc\n")
            done = contained.run(code=base / "code", home=base / "home", checkout=base / "work",
                                 query=base / "query.txt", venv=Path(venv), runtime=Path(runtime),
                                 rust=rust, node=node, checkout_writable=False,
                                 timeout=_PROBE_TIMEOUT, entry=["/bin/sh", "-c", _SEAT_PROBE])
    except Exception:  # no sandbox, no answer: the seat confirms
        return None
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    lines = (out or "").splitlines()
    if done.returncode != 0 or len(lines) != 2:
        return None
    mounts = {"/opt/venv": Path(venv), **({contained.NODE_MOUNT: Path(node)} if node else {}),
              **({contained.RUST_MOUNT: Path(rust)} if rust else {})}
    found = [_same_file(line, mounts) for line in lines]
    return Tools(*found) if all(found) else UNCONFIRMED if rust else None
