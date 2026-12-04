"""The optional Go runtime (``toolchains.REGISTRY["go"]``): which host directory may be a Go
root, what is mounted, and whether a seat can really run it.

Three rules, each one a way a recorded root turned out not to be what it said (#2837 review, F1
and F2; #2836 review before it):

* **The directory is judged, not its spelling.** A recorded path is resolved first. What is
  checked and what is mounted are that one real directory, so a link to a home or a credential
  store is that home, and is refused.
* **It must be a Go distribution, somewhere a seat may see** (``go_root``). Go's root is always
  bound whole at ``/opt/go``, so what else the directory holds is the question: ``/`` would be
  the entire host, and a profile directory its credentials (#2837 review, F9, F10).
* **No links between the root and its binary.** The root is mounted at ``/opt/go``, under
  another name. A link out of it, or an absolute link back into it, runs on the host and dangles
  in the seat. So ``bin`` is a real directory and ``bin/go`` a real, executable file. No Go
  distribution ships either as a link; a wrapper that does is refused with the reason.
* **Verified means it built in the sandbox.** ``seat_version`` runs ``go version`` in a sandbox
  mounted as a turn's is, requires the seat's PATH to find this root's binary, and then builds a
  program that imports only the standard library. ``go version`` needs the binary alone; a build
  needs the root's ``src`` and ``pkg/tool`` too, and a root whose ``src`` is a link that dangles
  at ``/opt/go`` passed the first and failed every seat's build (#2851). ``doctor`` reports
  that, never the host's opinion of the files.
"""
from __future__ import annotations

import re
import shutil
import sys
import tempfile
from pathlib import Path

from . import go_root

KEY = "go"
SYSTEM_GO = Path("/usr/local/go/bin/go")   # the upstream tarball's documented home
_VERSION = re.compile(r"go version (go\S{1,40}) \S{1,40}\Z")
# ``seat_version``'s reason when no sandbox ran at all. That is the sandbox's fault, which its
# own checks report; it says nothing about this root either way.
NOT_STARTED = "a seat's sandbox could not be started to run it"
# What the sandbox is asked. Three lines of answer on stdout: which ``go`` the PATH finds, what
# it says it is, and ``BUILT`` last, once a one-file program importing ``fmt`` compiled and
# linked (to /dev/null: nothing is run or kept). A failed build ends with the compiler's own
# lines instead. The scratch is the sandbox's TMPDIR, where the Go caches already live.
BUILT = "dk-go-built"
PROBE = """command -v go && go version || exit
cd "${TMPDIR:-/tmp}" && mkdir -p dk-go-probe && cd dk-go-probe || exit 96
printf 'package main\\n\\nimport "fmt"\\n\\nfunc main() { fmt.Println("ok") }\\n' > main.go || exit 96
go build -o /dev/null main.go 2>&1 || exit
echo """ + BUILT + "\n"
# The runtime and ``fmt`` compile cold: about five seconds on two cores, bounded generously.
PROBE_TIMEOUT = 120


def _line(text: str) -> str:
    """One line of a tool's output, fit to quote in a report: printable, at most 160."""
    return "".join(ch for ch in text if ch.isprintable())[:160]


def canonical(value: str) -> Path | None:
    """The real directory a recorded ``go`` names (every link resolved), or ``None``."""
    try:
        return Path(value).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def problem(value: object) -> str:
    """Why a recorded ``go`` would not give seats Go; ``""`` when it would, or none is recorded
    (absent or ``""``). The rules of this module's docstring, on the canonical root."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        return 'must be a string: a Go install root, or "" for none'
    root = canonical(value)
    if root is None or not root.is_dir():
        return f"{value} does not exist"
    return (go_root.unsafe(root) or go_root.not_a_distribution(root)
            or go_root.binary_problem(root))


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


def _resolved(binary: Path) -> Path | None:
    try:
        return binary.resolve(strict=True)
    except (OSError, RuntimeError):
        return None


def detect() -> Path | None:
    """The host's Go install root: ``SYSTEM_GO``'s, else the ``go`` on PATH, each resolved to
    its real tree (a distribution's ``/usr/bin/go`` links into ``/usr/lib/go-*``). Only a root
    ``problem`` accepts; the first that it does."""
    found = shutil.which("go")
    for binary in (SYSTEM_GO, *([Path(found)] if found else [])):
        real = _resolved(binary)
        if real is None:
            continue
        root = real.parent.parent
        if real.parent.name == "bin" and real.name == "go" and not problem(str(root)):
            return root
    return None


def seat_version(settings: dict) -> tuple[str, str]:
    """``(version, "")`` when, in a sandbox mounted as a turn's is, the seat's PATH finds the
    recorded root's binary, ``go version`` runs and a standard-library-only program builds
    (``PROBE``); ``("", why)`` otherwise. Never raises."""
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
                                 query=base / "query.txt", timeout=PROBE_TIMEOUT, **mounts,
                                 entry=["/bin/sh", "-c", PROBE])
    except Exception as exc:
        return "", f"{NOT_STARTED} ({type(exc).__name__})"
    out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
    found, version, *rest = [*(out or "").strip().splitlines(), "", ""]
    said = [line for line in rest if line.strip()]
    if found and found != expected:
        return "", f"a seat's PATH finds {found} first, not this one ({expected})"
    match = _VERSION.match(version.strip())
    if not match:
        err = done.stderr.decode(errors="replace") if isinstance(done.stderr, bytes) else done.stderr
        last = _line(((err or "").strip().splitlines() or [""])[-1])
        return "", ("`go version` did not run in a seat's sandbox "
                    f"(rc {done.returncode}{': ' + last if last else ''})")
    if done.returncode != 0 or said[-1:] != [BUILT]:
        # ``BUILT`` is printed only after the build exits zero, so it is the last line or the
        # build failed. Lines before it are the compiler's own (a warning does not unbuild it).
        first = _line(said[0]) if said and said[0] != BUILT else ""
        return "", (f"{match.group(1)} runs in a seat's sandbox, but a program importing only "
                    "the standard library did not build there, so no seat could build with "
                    f"this root (rc {done.returncode}{': ' + first if first else ''})")
    return match.group(1), ""
