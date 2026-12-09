"""What ``try`` and the wizard say about language runtimes (#2964, part of #2857).

Two different questions, asked at the two moments each can be answered:

    step 0, before a repository is named    which runtimes this host gives a reviewer. None of
        them blocks a turn (what does is ``host_ready``'s to say, and stops there), so each is
        one line of information: found and where, or not there and what that means for a
        review of a repository that uses it (``_means``: judged by reading, not built or
        tested, unless the reviewer's own check finds one).
    after staging, before the sandbox       which runtimes *this* repository uses, read from
        the staged tree's root, against what the turn will mount. One it uses and the host has
        none of is said before the model is spent, not found out from a thinner review.

Both read what the turn itself goes by: ``runtime_detect.turn_paths`` for what is mounted, and
``toolchain_notes.used`` for what the checkout uses, which is what the reviewer is told at the
start of its turn. So the person and the reviewer are told the same thing. Neither is a
refusal: a reviewer without the runtime judges that part by reading.

Not mounted is not the same as not there. A seat's PATH also holds the venv's ``bin``, the
``bin`` of every other runtime that is mounted, and the system's, and a Node installed under
``/usr`` is deliberately not mounted because the sandbox already sees it
(``runtime_detect.recorded_node``). So each runtime is in one of three states: mounted, found
on a seat's PATH (``on_path``), or neither. Only the last is called none, and even then the
reviewer is told to check for itself, so the warning says that and does not promise the part
goes unbuilt.

"On a seat's PATH" is answered for the sandbox, not for this host. The PATH is the sandbox's
own (``contained._sandbox_path``), each directory on it is a mount of a host directory, and a
link is followed the way the sandbox would follow it: an absolute target is a path inside the
sandbox, so one that points outside every mount is a command the reviewer cannot run, however
well it resolves here. Anything this cannot place counts as not found, which only means the
qualified warning is printed.

On macOS a seat runs on the host's own paths, but not on all of them: Seatbelt denies by
default and lets a seat read the roots the turn is given and a few system trees
(``native_backend``, ``seatbelt.profile``). So there the host's lookup finds the command, and
it counts only when the file it finally is lies inside what a seat may read.

Where a runtime is needed for every turn (Rust on macOS, ``runtime_detect.rust_required``) it
is not optional and is not listed as such: it is said as needed, and there. In an installed loop the
same gap fails ``doctor`` unless the loop waives it; ``try`` has no loop to waive anything in.

The wording for a runtime that is not there is ``toolchains.WITHOUT``, which ``setup`` prints
too. Nothing here calls GitHub or writes anything.
"""
from __future__ import annotations

import os
import pathlib
import sys

from .. import contained, runtime_detect, toolchain_notes, toolchains
from .try_output import _line

# The system directories a sandbox binds at their own paths (``contained``): sandbox path -> host.
SYSTEM = {"/usr": "/usr", "/bin": "/bin", "/lib": "/lib", "/lib64": "/lib64",
          "/etc/alternatives": "/etc/alternatives"}
HOPS = 40             # links followed for one command before it counts as not found


def _mounts(mounted: dict, settings: dict) -> dict[str, str]:
    """Sandbox path -> host directory, for everything a command on a seat's PATH can live in.
    A mount's source is taken resolved, as bubblewrap binds it."""
    runtime = str(settings["runtime"])        # bound at its own path, so host paths into it hold
    roots = {"/opt/venv": settings["venv"], "/opt/code": settings["source"], runtime: runtime,
             **SYSTEM}
    for (root, mount) in contained._toolchains(mounted.get("rust"), mounted.get("node"),
                                               mounted.get("go")):
        roots[mount] = root
    return {mount: os.path.realpath(root) for mount, root in roots.items()}


def _host(path: str, mounts: dict) -> pathlib.Path | None:
    """The host file behind sandbox ``path``, or ``None`` when no mount holds it."""
    for mount in sorted(mounts, key=len, reverse=True):
        if path == mount or path.startswith(mount + "/"):
            return pathlib.Path(mounts[mount] + path[len(mount):])
    return None


def _runs(path: str, mounts: dict) -> pathlib.Path | None:
    """The host file a seat would execute for sandbox ``path``; ``None`` when it is not there,
    not executable, or the sandbox could not reach it.

    The path is resolved one component at a time, in the sandbox's namespace: each is looked
    at through the mount that holds it, and a link there, a directory's as much as the
    command's own, is followed to where it points *inside the sandbox*. So a link to a host
    path the sandbox does not have at that path leads nowhere, even when the host file sits
    inside some mount's source."""
    todo, done, hops = [part for part in path.split("/") if part], "", 0
    while todo:
        part = todo.pop(0)
        if part == ".":
            continue
        if part == "..":
            done = done.rsplit("/", 1)[0]
            continue
        real = _host(f"{done}/{part}", mounts)
        if real is None:
            if any(mount.startswith(f"{done}/{part}/") for mount in mounts):
                done = f"{done}/{part}"       # a directory the sandbox makes above a mount
                continue
            return None
        if not real.is_symlink():
            done = f"{done}/{part}"
            continue
        hops += 1
        if hops > HOPS:
            return None
        target = os.readlink(real)
        if target.startswith("/"):
            done = ""
        todo = [piece for piece in target.split("/") if piece] + todo
    real = _host(done, mounts)
    return real if real is not None and real.is_file() and os.access(real, os.X_OK) else None


# macOS: the system trees every native seat may read, and the part of them on its PATH
# (``seatbelt.profile``, ``native_backend._layout``).
NATIVE_READS = ("/System", "/usr/lib", "/usr/share", "/usr/bin", "/bin")
NATIVE_PATH = ("/usr/bin", "/bin")


def _native(binary: str, mounted: dict, settings: dict) -> str:
    """macOS: the first ``binary`` on a native seat's PATH whose real file the seat may read."""
    given = [root for root in (mounted.get("go"), mounted.get("node"), settings["venv"],
                               mounted.get("rust")) if root]          # the PATH's own order
    reads = [os.path.realpath(root) for root in
             (*given, settings["source"], settings["runtime"], *NATIVE_READS)]
    for directory in (*(f"{root}/bin" for root in given), *NATIVE_PATH):
        found = os.path.join(directory, binary)
        real = os.path.realpath(found)
        if (os.path.isfile(real) and os.access(real, os.X_OK)
                and any(real == root or real.startswith(root + os.sep) for root in reads)):
            return found
    return ""


def on_path(key: str, mounted: dict, settings: dict) -> str:
    """Where a seat would find this runtime's command with nothing mounted for it: the host
    path of the first one on its PATH that it can run, or ``""``."""
    binary = toolchains.REGISTRY[key].binary
    try:
        if sys.platform == "darwin":
            return _native(binary, mounted, settings)
        mounts = _mounts(mounted, settings)
        for directory in contained._sandbox_path(mounted.get("rust"), mounted.get("node"),
                                                 mounted.get("go")).split(":"):
            if _runs(f"{directory}/{binary}", mounts) is not None:
                return str(_host(f"{directory}/{binary}", mounts))
    except (OSError, RuntimeError, ValueError):   # a tree this cannot read: not found, and the
        pass                                      # qualified warning is what is printed
    return ""


def _state(key: str, mounted: dict, settings: dict) -> tuple[str, str]:
    """``("mounted", root)``, ``("path", command)`` or ``("none", "")``."""
    if mounted.get(key):
        return "mounted", str(mounted[key])
    found = on_path(key, mounted, settings)
    return ("path", found) if found else ("none", "")


def _none(key: str) -> str:
    return (f"{toolchains.WITHOUT[key]}; no `{toolchains.REGISTRY[key].binary}` was found on a "
            "seat's PATH either")


def _means(key: str) -> str:
    """What having none of a runtime means for a review, said the same way before a repository
    is chosen and after one is staged. It is conditional on the reviewer's own check: this
    host's look at a seat's PATH is a model, and the reviewer's is the real thing."""
    entry = toolchains.REGISTRY[key]
    return (f"reviewer checks for itself (`{toolchain_notes._ASK[key]}`); if that does not "
            f"answer, the {entry.label} part is judged by reading, not by building or testing it")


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
            "none": f"    – {entry.label}: none. {_none(key)}. For a repository that uses "
                    f"{entry.label}, the {_means(key)}."}[state])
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
                    f"still runs. The {_means(key)}. `hermes dk setup --{key} PATH` records "
                    "one."}[state])
    return lines
