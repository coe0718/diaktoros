"""The optional Go runtime (``toolchains.REGISTRY["go"]``): which host directory may be a Go
root, what is mounted, and whether a seat can really run it.

Three rules, each one a way a recorded root turned out not to be what it said (#2837 review, F1
and F2; #2836 review before it):

* **The directory is judged, not its spelling.** A recorded path is resolved first. What is
  checked and what is mounted are that one real directory, so a link to a home or a credential
  store is that home, and is refused.
* **No links between the root and its binary.** The root is mounted at ``/opt/go``, under
  another name. A link out of it, or an absolute link back into it, runs on the host and dangles
  in the seat. So ``bin`` is a real directory and ``bin/go`` a real, executable file. No Go
  distribution ships either as a link; a wrapper that does is refused with the reason.
* **Verified means it ran in the sandbox.** ``seat_version`` runs ``go version`` in a sandbox
  mounted as a turn's is and requires the seat's PATH to find this root's binary. ``doctor``
  reports that, never the host's opinion of the file.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

KEY = "go"
SYSTEM_GO = Path("/usr/local/go/bin/go")   # the upstream tarball's documented home
_VERSION = re.compile(r"go version (go\S{1,40}) \S{1,40}\Z")
# ``seat_version``'s reason when no sandbox ran at all. That is the sandbox's fault, which its
# own checks report; it says nothing about this root either way.
NOT_STARTED = "a seat's sandbox could not be started to run it"


def canonical(value: str) -> Path | None:
    """The real directory a recorded ``go`` names (every link resolved), or ``None``."""
    try:
        return Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def problem(value: object) -> str:
    """Why a recorded ``go`` would not give seats Go; ``""`` when it would, or none is recorded
    (absent or ``""``). The rules of this module's docstring, on the canonical root."""
    from . import runtime_detect
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        return 'must be a string: a Go install root, or "" for none'
    root = canonical(value)
    if root is None or not root.is_dir():
        return f"{value} does not exist"
    if runtime_detect._node_root_is_unsafe(root):
        return f"{root} is a home directory or credential store, never a Go root"
    directory, binary = root / "bin", root / "bin" / "go"
    if directory.is_symlink() or binary.is_symlink():
        return (f"{binary} is reached through a link; the root is mounted at /opt/go, where a "
                "link out of it (or back to its host path) dangles. Record the real install root")
    if not binary.is_file():
        return f"{binary} does not exist"
    if not os.access(binary, os.X_OK):
        return f"{binary} is not executable"
    return ""


def recorded(settings: dict) -> Path | None:
    """The Go root a turn's sandbox mounts at ``/opt/go``: the canonical directory the runtime
    file's ``go`` names. ``None`` when none is recorded, and also when the recorded one is not
    usable (``problem``): Go is optional, so that is a logged note and a turn without Go, and a
    root that must not be mounted is never mounted. ``setup`` and ``doctor`` fail it."""
    from . import util
    value = settings.get(KEY) or ""
    why = problem(value)
    if why:
        util.log(f"the runtime file's go is not mounted: {why}; re-run `hermes dk setup`")
        return None
    return canonical(value) if value else None


def detect() -> Path | None:
    """The host's Go install root: ``SYSTEM_GO``'s, else the ``go`` on PATH, each resolved to
    its real tree (a distribution's ``/usr/bin/go`` links into ``/usr/lib/go-*``). Only a root
    ``problem`` accepts; the first that it does."""
    found = shutil.which("go")
    for binary in (SYSTEM_GO, *([Path(found)] if found else [])):
        try:
            real = binary.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        root = real.parent.parent
        if real.parent.name == "bin" and real.name == "go" and not problem(str(root)):
            return root
    return None


def seat_version(settings: dict) -> tuple[str, str]:
    """``(version, "")`` when ``go version`` runs in a sandbox mounted as a turn's is and the
    seat's PATH finds the recorded root's binary; ``("", why)`` otherwise. Never raises."""
    from . import contained, runtime_detect
    root = recorded(settings)
    if root is None:
        return "", "no usable Go root is recorded"
    native = sys.platform == "darwin"
    expected = str(root / "bin" / "go") if native else contained.GO_MOUNT + "/bin/go"
    mounts = {key: Path(settings.get(key) or "/usr") for key in ("venv", "runtime")}
    mounts.update(rust=runtime_detect.recorded_rust(settings),
                  node=runtime_detect.recorded_node(settings), go=root)
    try:
        with tempfile.TemporaryDirectory(prefix="dk-go-") as tmp:
            base = Path(tmp)
            for name in ("code", "home", "work"):
                (base / name).mkdir(mode=0o700)
            (base / "query.txt").write_text("go version\n")
            done = contained.run(code=base / "code", home=base / "home", checkout=base / "work",
                                 query=base / "query.txt", timeout=30, **mounts,
                                 entry=["/bin/sh", "-c", "command -v go && exec go version"])
    except Exception as exc:
        return "", f"{NOT_STARTED} ({type(exc).__name__})"
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    found, _, version = (out or "").strip().partition("\n")
    if found and found != expected:
        return "", f"a seat's PATH finds {found} first, not this one ({expected})"
    match = _VERSION.match(version.strip())
    if done.returncode != 0 or not match:
        err = done.stderr.decode(errors="replace") if isinstance(done.stderr, bytes) else done.stderr
        last = ((err or "").strip().splitlines() or [""])[-1][:160]
        return "", ("`go version` did not run in a seat's sandbox "
                    f"(rc {done.returncode}{': ' + last if last else ''})")
    return match.group(1), ""
