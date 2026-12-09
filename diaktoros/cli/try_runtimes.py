"""What ``try`` and the wizard say about language runtimes (#2964, part of #2857).

Two different questions, asked at the two moments each can be answered:

    step 0, before a repository is named    which runtimes this host gives a reviewer. None of
        them blocks a turn (what does is ``host_ready``'s to say, and stops there), so each is
        one line of information: found and where, or not there and what that means.
    after staging, before the sandbox       which runtimes *this* repository uses, read from
        the staged tree's root, against what the turn will mount. One it uses and the host has
        none of is said before the model is spent, not found out from a thinner review.

Both read what the turn itself goes by: ``runtime_detect.turn_paths`` for what is mounted, and
``toolchain_notes.used`` for what the checkout uses, which is what the reviewer is told at the
start of its turn. So the person and the reviewer are told the same thing. Neither is a
refusal: a reviewer without the runtime judges that part by reading.

Not mounted is not the same as not there. A seat's PATH also holds the venv's ``bin`` and the
system's (``contained``), and a Node installed under ``/usr`` is deliberately not mounted
because the sandbox already sees it (``runtime_detect.recorded_node``). So each runtime is in
one of three states: mounted, found on a seat's PATH (``on_path``), or neither. Only the last
is called none, and even then the reviewer is told to check for itself, so the warning says
that and does not promise the part goes unbuilt.

Where a runtime is needed for every turn (Rust on macOS, ``runtime_detect.rust_required``) it
is not optional and is not listed as such: it is said as needed, and there. In an installed loop the
same gap fails ``doctor`` unless the loop waives it; ``try`` has no loop to waive anything in.

The wording for a runtime that is not there is ``toolchains.WITHOUT``, which ``setup`` prints
too. Nothing here calls GitHub or writes anything.
"""
from __future__ import annotations

import pathlib
import shutil

from .. import runtime_detect, toolchain_notes, toolchains
from .try_output import _line

SYSTEM = ("/usr/bin", "/bin")         # on every seat's PATH, mounted or not (``contained``)


def _seat_dirs(settings: dict) -> list[str]:
    """The directories on a seat's PATH that are not a mounted runtime: the venv's and the
    system's."""
    return [str(pathlib.Path(settings["venv"]) / "bin"), *SYSTEM]


def on_path(key: str, settings: dict) -> str:
    """Where a seat would find this runtime's command with nothing mounted for it, or ``""``."""
    return shutil.which(toolchains.REGISTRY[key].binary,
                        path=":".join(_seat_dirs(settings))) or ""


def _state(key: str, mounted: dict, settings: dict) -> tuple[str, str]:
    """``("mounted", root)``, ``("path", command)`` or ``("none", "")``."""
    if mounted.get(key):
        return "mounted", str(mounted[key])
    found = on_path(key, settings)
    return ("path", found) if found else ("none", "")


def _none(key: str) -> str:
    return (f"{toolchains.WITHOUT[key]}; no `{toolchains.REGISTRY[key].binary}` was found on a "
            "seat's PATH either")


def host(settings: dict, redact) -> list[str]:
    """Step 0's lines: each runtime the registry knows, as a turn here would have it. One that
    every turn needs on this platform is said first, apart from the optional ones."""
    mounted = runtime_detect.turn_paths(settings)
    needed = ["rust"] if runtime_detect.rust_required() else []
    lines = [f"  needed for every turn on this platform, and there: "
             f"{toolchains.REGISTRY[key].label} at {_line(redact, mounted.get(key))}"
             for key in needed]
    lines.append("  optional runtimes (none is needed to run a turn; each matters only for a "
                 "repository that uses it):")
    for key, entry in toolchains.REGISTRY.items():
        if key in needed:
            continue
        state, where = _state(key, mounted, settings)
        lines.append({
            "mounted": f"    ✓ {entry.label}: {_line(redact, where)}",
            "path": f"    ✓ {entry.label}: {_line(redact, where)} (on a seat's PATH; nothing "
                    "extra is mounted)",
            "none": f"    – {entry.label}: none. {_none(key)}"}[state])
    return lines


def staged(checkout: pathlib.Path, settings: dict, redact) -> list[str]:
    """The lines for the runtimes the staged tree uses; none when it uses none of them."""
    mounted, lines = runtime_detect.turn_paths(settings), []
    for key in toolchain_notes.used(checkout):
        entry = toolchains.REGISTRY[key]
        marker = next(name for name in entry.markers
                      if toolchain_notes._regular(pathlib.Path(checkout) / name) is not None)
        uses = f"this repository uses {entry.label} ({marker})"
        state, where = _state(key, mounted, settings)
        lines.append({
            "mounted": f"  {uses}: the reviewer has {_line(redact, where)}",
            "path": f"  {uses}: nothing extra is mounted, and the reviewer's PATH has "
                    f"{_line(redact, where)}",
            "none": f"  ! {uses} and none was found for the reviewer: {_none(key)}. The review "
                    f"still runs. The reviewer checks for itself (`{toolchain_notes._ASK[key]}`); "
                    f"if that does not answer, the {entry.label} part is judged by reading, not "
                    f"by building or testing it. `hermes dk setup --{key} PATH` records one."}[state])
    return lines
