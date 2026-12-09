"""The language runtimes a seat's sandbox can be given, and which of them a repository needs.

One table (``REGISTRY``) instead of a runtime wired in by hand: each entry names the runtime-file
key that records the host's install, the files at a repository's root that mean the repository
uses it, and the binary a recorded install must hold. ``rust`` and ``node`` were here before the
table; ``go`` is the first entry added through it. Adding a runtime is an entry here, a detector
in ``runtime_detect`` and its mount in ``contained``.

The runtime file says what this *host* has; every entry is optional there. What a *loop* needs is
read from its repository (``repo_needs``): a marker at the root of the base branch. A runtime the
repository needs and the host does not record fails that loop's ``doctor`` (``check``), unless the
loop waives it (``toolchains_waived``): then seats review that language by reading, as they are
told at the start of the turn.

Only the root is read. A monorepo whose manifests all sit in subdirectories needs nothing by this
rule; that is a known limit, not a guess at which subdirectory matters.
"""
from __future__ import annotations

from typing import NamedTuple


class Toolchain(NamedTuple):
    key: str                    # the runtime file's key, and the ``setup --<key>`` flag
    label: str
    markers: tuple[str, ...]    # root file names that mean "this repository uses it"
    binary: str                 # ``<root>/bin/<binary>`` must exist in a recorded install


REGISTRY = {
    "rust": Toolchain("rust", "Rust", ("Cargo.toml",), "cargo"),
    "node": Toolchain("node", "Node", ("package.json",), "node"),
    "go": Toolchain("go", "Go", ("go.mod",), "go"),
}


# What recording none of a runtime means for a seat, as ``setup`` and ``try`` both say it. It
# claims only what the host does: /usr/bin stays on a seat's PATH (#2836 review, F2).
WITHOUT = {
    "rust": "nothing is mounted at /opt/rust; seats run only a cargo already on their PATH "
            "(the venv, a recorded Node or /usr)",
    "node": "no extra Node runtime",
    "go": "nothing is mounted at /opt/go; seats run only a go already on their PATH "
          "(the venv, a recorded Node or /usr)",
}


def needed(names) -> list[str]:
    """The registry keys whose marker is among ``names`` (a repository root's file names)."""
    have = set(names)
    return [key for key, entry in REGISTRY.items() if have.intersection(entry.markers)]


def check_waived(value, where: str) -> list[str]:
    """``toolchains_waived``: registry keys, lowercased, unique, in registry order."""
    from . import config
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise config.ConfigError(f"{where}: 'toolchains_waived' must be a list of runtime names")
    names = {item.strip().lower() for item in value if item.strip()}
    unknown = sorted(names - set(REGISTRY))
    if unknown:
        raise config.ConfigError(f"{where}: 'toolchains_waived' names {', '.join(unknown)}; "
                                 f"known runtimes: {', '.join(REGISTRY)}")
    return [key for key in REGISTRY if key in names]


def set_waived(args, loop: dict, changes: dict, refused) -> None:
    """``set --waive-toolchain`` / ``--no-waived-toolchains``: the loop's ``toolchains_waived``
    into ``changes`` when it differs; a bad name prints the refusal and raises ``refused``."""
    from . import config
    clear = getattr(args, "no_waived_toolchains", False)
    if getattr(args, "waive_toolchain", None) is None and not clear:
        return
    try:
        names = check_waived([] if clear else args.waive_toolchain, "--waive-toolchain")
    except config.ConfigError as exc:
        print(f"refused: {exc}")
        raise refused from None
    if names != waived(loop):
        changes["toolchains_waived"] = names


def waived(loop: dict) -> list[str]:
    names = loop.get("toolchains_waived")
    return [key for key in REGISTRY if key in names] if isinstance(names, list) else []


# What GitHub's contents API calls an entry that can be a manifest. A root ``go.mod`` that is a
# link is still a repository that uses Go (#2850); a directory or a submodule of that name is not.
_MANIFEST_TYPES = ("file", "symlink")


def repo_root(loop: dict) -> tuple[list[str] | None, str]:
    """``(names, "")``: the names of the files and links at the root of the loop's base branch,
    read with the reader's token; ``(None, why)`` when GitHub could not be read. Never a guess."""
    from urllib.parse import quote
    from . import gh
    listing, error = gh.fetch(loop, f"/repos/{loop['repo']}/contents/"
                                    f"?ref={quote(str(loop.get('base') or ''), safe='')}")
    if error or not isinstance(listing, list):
        return None, gh.one_line(error or "the root listing was not a list")
    for item in listing:
        if not (isinstance(item, dict) and isinstance(item.get("name"), str) and item["name"]
                and isinstance(item.get("type"), str)):
            return None, "the root listing has an entry that is not a named, typed item"
    return [item["name"] for item in listing if item["type"] in _MANIFEST_TYPES], ""


def repo_needs(loop: dict) -> tuple[list[str] | None, str]:
    """``(keys, "")`` for the runtimes the loop's base branch needs (``repo_root``'s markers)."""
    names, error = repo_root(loop)
    return (None, error) if names is None else (needed(names), "")


def recorded(settings: dict) -> list[str]:
    """The registry keys the runtime file records an install for."""
    return [key for key in REGISTRY if isinstance(settings.get(key), str) and settings[key]]


def missing(needs: list[str], settings: dict, loop: dict) -> list[str]:
    """What the repository needs that the host does not record and the loop does not waive."""
    have, skip = recorded(settings), waived(loop)
    return [key for key in needs if key not in have and key not in skip]


def waive_command(loop: dict, keys) -> str:
    """One ``set`` command that waives ``keys`` *as well as* what the loop already waives.
    ``--waive-toolchain`` replaces the list, so a command naming only the new runtime would
    drop the others, and one command per runtime would undo each other (#2847)."""
    names = set(waived(loop)) | set(keys)
    flags = " ".join(f"--waive-toolchain {key}" for key in REGISTRY if key in names)
    return f"hermes dk set --loop {loop.get('id') or '<id>'} {flags}"
