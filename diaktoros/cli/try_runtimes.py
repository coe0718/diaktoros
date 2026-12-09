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
refusal: a reviewer without the runtime judges that part by reading. In an installed loop the
same gap fails ``doctor`` unless the loop waives it; ``try`` has no loop to waive anything in.

The wording for a runtime that is not there is ``toolchains.WITHOUT``, which ``setup`` prints
too. Nothing here calls GitHub or writes anything.
"""
from __future__ import annotations

import pathlib

from .. import runtime_detect, toolchain_notes, toolchains
from .try_output import _line


def host(settings: dict, redact) -> list[str]:
    """Step 0's lines: each optional runtime the registry knows, as a turn here would have it."""
    mounted = runtime_detect.turn_paths(settings)
    lines = ["  optional runtimes (none is needed to run a turn; each matters only for a "
             "repository that uses it):"]
    for key, entry in toolchains.REGISTRY.items():
        there = mounted.get(key)
        lines.append(f"    ✓ {entry.label}: {_line(redact, there)}" if there else
                     f"    – {entry.label}: none. {toolchains.WITHOUT[key]}")
    return lines


def staged(checkout: pathlib.Path, settings: dict, redact) -> list[str]:
    """The lines for the runtimes the staged tree uses; none when it uses none of them."""
    mounted, lines = runtime_detect.turn_paths(settings), []
    for key in toolchain_notes.used(checkout):
        entry = toolchains.REGISTRY[key]
        marker = next(name for name in entry.markers
                      if toolchain_notes._regular(pathlib.Path(checkout) / name) is not None)
        if mounted.get(key):
            lines.append(f"  this repository uses {entry.label} ({marker}): the reviewer has "
                         f"{_line(redact, mounted[key])}")
        else:
            lines.append(
                f"  ! this repository uses {entry.label} ({marker}) and this host gives the "
                f"reviewer none: {toolchains.WITHOUT[key]}. The review still runs; the "
                f"{entry.label} part is judged by reading, not by building or testing it. "
                f"`hermes dk setup --{key} PATH` records one.")
    return lines
