"""What the host tells a seat about the registry runtimes its checkout uses (``toolchains``).

Two rules, both learned in review:

* **Only what the host did.** "The host mounts no Go here" is the host's to say. "You cannot
  build" is not: a seat's PATH also holds /usr/bin and the venv. So a missing runtime is told as
  a host fact, with the command that settles it, and the seat goes by what that shows (#2836
  review, F2).
* **Attempt, then report.** Nothing here tells a seat a build will fail. A Go module that needs
  only the standard library builds offline; so does a vendored one. The seat runs what runs,
  says what did not, and never claims a build or a test it did not run (#2837 review, F3, F4).

Rust has its own note (``deps.seat_note``): its dependencies are prefetched and its toolchain
is probed. This module covers the runtimes with neither: Go and Node.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import toolchains

_MAX_MANIFEST = 256 * 1024
_REQUIRE = re.compile(r"^[ \t]*require\b", re.M)
# How a seat asks each runtime whether it is there.
_ASK = {"go": "go version", "node": "node --version", "rust": "cargo --version"}


def _regular(path: Path) -> bytes | None:
    """A regular, non-link file's first ``_MAX_MANIFEST`` bytes; ``None`` when it is not one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            import stat
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            return handle.read(_MAX_MANIFEST)
    except OSError:
        return None


def used(checkout: Path) -> list[str]:
    """The registry keys whose marker is a regular file at the checkout's root."""
    return [key for key, entry in toolchains.REGISTRY.items()
            if any(_regular(Path(checkout) / marker) is not None for marker in entry.markers)]


def go_modules(checkout: Path) -> str:
    """``"vendored"``, ``"none"`` (``go.mod`` requires no module) or ``"unvendored"``, for the
    head's root module. Anything unreadable is ``"unvendored"``: the cautious reading."""
    checkout = Path(checkout)
    if _regular(checkout / "vendor" / "modules.txt") is not None:
        return "vendored"
    manifest = _regular(checkout / "go.mod")
    if manifest is None:
        return "unvendored"
    return "unvendored" if _REQUIRE.search(manifest.decode("utf-8", errors="replace")) else "none"


def _go_mounted(checkout: Path) -> str:
    start = ("- Go: mounted read-only at /opt/go. The sandbox has no network and the host "
             "fetched no modules (GOPROXY=off, GOTOOLCHAIN=local). ")
    state = go_modules(checkout)
    if state == "vendored":
        what = "This head vendors its modules (vendor/modules.txt), so its builds run offline. "
    elif state == "none":
        what = ("This head's go.mod requires no modules, so it needs only the standard library "
                "and its builds run offline. ")
    else:
        what = ("This head's go.mod requires modules that are not vendored: a package that "
                "imports one fails with a missing-module error, which is the sandbox, not the "
                "PR. Packages that need only the standard library still build and test. ")
    return (start + what + "Run the builds and tests that apply (`go build ./...`, `go vet ./...`, "
            "`go test ./...`, or scoped to the packages the change touches) and report what "
            "actually happened; say plainly which ones could not run and why.")


def _absent(key: str, waived: bool) -> str:
    label = toolchains.REGISTRY[key].label
    why = (f"the operator waived {label} for this loop, so the host mounts none"
           if waived else f"the host mounts no {label} for this turn")
    return (f"- {label}: {why}. Confirm it before relying on it: run `{_ASK[key]}`. If it "
            "answers, build and test offline and go by what that shows, not by this note. Only "
            "if it does not answer does the rest of this note apply.")


_UNBUILT = {
    "fixer": ("  Then you cannot build or test your fix here: check it by reading, and say in "
              "your published answers that it is unbuilt."),
    "adjudicator": ("  Then neither seat could build either. Rule on what can be shown from the "
                    "code; a finding or answer that rests only on the missing build is not "
                    "evidence either way."),
}
_UNBUILT_REVIEW = ("  Then judge by reading the code and the diff. That the build could not run is "
                   "not by itself a finding and not by itself a reason to request changes: say "
                   "plainly in your review what you could not run, and base the verdict on what "
                   "you can show from the code.")


def seat_note(loop: dict, checkout: Path, mounted: dict, role: str) -> str:
    """The runtimes part of the host's note, ``""`` when the checkout uses none of them.
    ``mounted`` is what this turn's sandbox mounts, by registry key (``None``: not mounted).
    Rust is said here only when it is waived: otherwise ``deps.seat_note`` says it."""
    waived = toolchains.waived(loop)
    lines = []
    for key in used(checkout):
        if key == "rust" and key not in waived:
            continue
        if mounted.get(key) is None:
            lines.append(_absent(key, key in waived))
            lines.append(_UNBUILT.get(role, _UNBUILT_REVIEW))
        elif key == "go":
            lines.append(_go_mounted(checkout))
    return "\n".join(["Runtimes (host-checked before this turn):", *lines]) if lines else ""
