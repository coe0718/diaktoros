"""What the host tells a seat about the registry runtimes its checkout uses (``toolchains``).

Two rules, both learned in review:

* **Only what the host did.** "The host mounts no Go here" is the host's to say. "You cannot
  build" is not: a seat's PATH also holds /usr/bin and the venv. So a missing runtime is told as
  a host fact, with the command that settles it, and the seat goes by what that shows (#2836
  review, F2).
* **Attempt, then report.** Nothing here tells a seat a build will fail, or that one will
  succeed. The seat runs what applies, says what did not run, and never claims a build or a
  test it did not run (#2837 review, F3, F4).
* **Facts, not verdicts.** What the host read from a manifest is said as what it read, with
  what it did not check. It never decides whose fault a failure is: a missing-module error can
  be this sandbox's missing network, or a PR that removed a vendor tree or broke ``go.mod``. And
  it never speaks for a runtime it is not describing: an absent Node says nothing about Go
  (#2837 review, F8).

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
    """A regular, non-link file's bytes, at most ``_MAX_MANIFEST + 1`` of them (so a caller can
    tell a file it did not read to the end); ``None`` when it is not one."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            import stat
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            return handle.read(_MAX_MANIFEST + 1)
    except OSError:
        return None


def used(checkout: Path) -> list[str]:
    """The registry keys whose marker is a regular file at the checkout's root."""
    return [key for key, entry in toolchains.REGISTRY.items()
            if any(_regular(Path(checkout) / marker) is not None for marker in entry.markers)]


def go_modules(checkout: Path) -> str:
    """What the host can read about the root module, as one fact: ``"vendor-file"`` (a
    ``vendor/modules.txt`` exists), ``"no-require"`` (``go.mod`` has no ``require`` directive),
    ``"require"`` (it has one, and there is no vendor file), ``"too-large"`` (``go.mod`` is
    longer than the host reads, so "no require" cannot be said of it: #2848) or
    ``"unreadable"``. A reading of two files, not a verdict: nothing is resolved, and a vendor
    file's contents are not looked at."""
    checkout = Path(checkout)
    if _regular(checkout / "vendor" / "modules.txt") is not None:
        return "vendor-file"
    manifest = _regular(checkout / "go.mod")
    if manifest is None:
        return "unreadable"
    if _REQUIRE.search(manifest[:_MAX_MANIFEST].decode("utf-8", errors="replace")):
        return "require"            # true of the whole file, however long it is
    return "too-large" if len(manifest) > _MAX_MANIFEST else "no-require"


_GO_READ = {
    "vendor-file": "a vendor/modules.txt exists (its contents, and whether it agrees with go.mod, "
                   "were not checked)",
    "no-require": "go.mod has no `require` directive",
    "require": "go.mod has `require` directives and there is no vendor/modules.txt",
    "too-large": "go.mod is longer than the 256 KiB the host reads, and that part has no "
                 "`require` directive; the rest was not read",
    "unreadable": "go.mod could not be read as a regular file",
}


def _go_mounted(checkout: Path) -> str:
    return ("- Go: mounted read-only at /opt/go. The sandbox has no network and the host fetched "
            "no modules (GOPROXY=off, GOTOOLCHAIN=local). What the host read at this head's "
            f"root, and checked no further: {_GO_READ[go_modules(checkout)]}. Run the builds and "
            "tests that apply (`go build ./...`, `go vet ./...`, `go test ./...`, or scoped to "
            "the packages the change touches) and report what actually happened, with the "
            "command. If one fails, read the error before saying why: the host has not decided "
            "whether a failure is this sandbox's missing network or the change itself, and a "
            "change can also remove a vendor tree or break go.mod. Say plainly which commands "
            "could not run.")


def _absent(key: str, waived: bool) -> str:
    label = toolchains.REGISTRY[key].label
    why = (f"the operator waived {label} for this loop, so the host mounts none"
           if waived else f"the host mounts no {label} for this turn")
    return (f"- {label}: {why}. Confirm it before relying on it: run `{_ASK[key]}`. If it "
            "answers, build and test offline and go by what that shows, not by this note. Only "
            "if it does not answer does the rest of this note apply.")


# What follows only if the seat's own check finds the runtime absent, and only for that runtime's
# part of the change: another runtime in the same checkout is described on its own line.
_UNBUILT = {
    "fixer": ("  Then the {label} part of your fix cannot be built or tested here: check that part "
              "by reading, and say in your published answers that it is unbuilt. This says "
              "nothing about any other runtime in this note."),
    "adjudicator": ("  Then neither seat could build the {label} part either. Rule on what can "
                    "be shown from the code; a finding or answer that rests only on that missing "
                    "build is not evidence either way. This says nothing about any other "
                    "runtime in this note."),
}
_UNBUILT_REVIEW = ("  Then judge the {label} part by reading the code and the diff. That it could "
                   "not be built here is not by itself a finding and not by itself a reason to "
                   "request changes: say plainly in your review what you could not run, and base "
                   "the verdict on what you can show. This says nothing about any other runtime "
                   "in this note.")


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
            lines.append(_UNBUILT.get(role, _UNBUILT_REVIEW).format(
                label=toolchains.REGISTRY[key].label))
        elif key == "go":
            lines.append(_go_mounted(checkout))
    return "\n".join(["Runtimes (host-checked before this turn):", *lines]) if lines else ""
