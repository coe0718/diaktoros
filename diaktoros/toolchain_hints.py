"""What to tell an operator whose repository needs a runtime this host does not record: the
version the repository names, and how to install it here.

Only a suggestion. Nothing in this module downloads, installs or runs anything (that is #2838);
it reads at most one small file per missing runtime from the base branch and prints text.

Three rules, each learned in review of the code this sits on (#2836, #2837):

* **Untrusted text never reaches a command.** Everything read from the repository ends up in a
  line an operator may paste into a shell. A version is taken only when it matches ``_VERSION``
  (digits and dots, or a Rust channel name); anything else is "the repository does not say".
* **Say what was read, and where.** A version is given with the file and line it came from. A
  ``go`` line is a minimum, and is said to be one. A file the host did not read to the end is
  not judged.
* **Suggest only what is known to work here.** A Go root is mounted whole at ``/opt/go`` and
  must be a Go distribution outside every credential store (``go_root``). Only the upstream
  tarball is known to satisfy that, so that is the only Go suggestion. A package manager that
  refuses to run as root is not prefixed "as root".
"""
from __future__ import annotations

import base64
import platform
import re
import shutil
import tomllib
from urllib.parse import quote

# A release number (1.81, 1.81.0, 22.11.0) or a Rust channel, optionally dated. Nothing a shell
# would read as more than one word.
_VERSION = re.compile(r"(?:\d{1,4}(?:\.\d{1,4}){0,2}|(?:stable|beta|nightly)(?:-\d{4}-\d{2}-\d{2})?)\Z")
_MAX_FILE = 256 * 1024
_GO_DIRECTIVE = {"toolchain": re.compile(r"^toolchain[ \t]+go(\S+)[ \t]*(?://.*)?$", re.M),
                 "go": re.compile(r"^go[ \t]+(\S+)[ \t]*(?://.*)?$", re.M)}
# The root files that can name a version, per runtime, in the order they win.
_FILES = {"rust": ("rust-toolchain.toml", "rust-toolchain"),
          "node": (".nvmrc", ".node-version"), "go": ("go.mod",)}

# Distribution packages for the runtimes whose distribution layout is known to work when mounted,
# by the package manager found on this host: ``(command, needs root)``. They install the
# distribution's version, so they are offered only when the repository names none.
_PACKAGES = {
    "apt-get": {"rust": "apt-get install cargo rustc", "node": "apt-get install nodejs"},
    "dnf": {"rust": "dnf install cargo rust", "node": "dnf install nodejs"},
    "pacman": {"rust": "pacman -S rust", "node": "pacman -S nodejs"},
    "apk": {"rust": "apk add cargo rust", "node": "apk add nodejs"},
    "brew": {"rust": "brew install rust", "node": "brew install node"},
}
_NOT_AS_ROOT = ("brew",)        # Homebrew refuses to run as root
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
_GO_WHERE = ("into a directory of its own, not inside ~/.hermes or another credential store "
             "(check its sha256 against https://go.dev/dl/)")


def clean_version(text) -> str:
    """``text`` when it is a version this module will print, else ``""``."""
    text = str(text or "").strip()
    return text if _VERSION.match(text) else ""


def _first_line(text: str) -> str:
    """The first line that is neither blank nor a ``#`` comment, without a leading ``v``."""
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            return line[1:] if line[:1] in "vV" and line[1:2].isdigit() else line
    return ""


def _rust_channel(text: str, legacy: bool) -> str:
    """``[toolchain] channel`` of a rust-toolchain file. The extensionless legacy file may be
    that TOML or a single line naming the channel."""
    try:
        table = tomllib.loads(text).get("toolchain")
        if isinstance(table, dict) and isinstance(table.get("channel"), str):
            return table["channel"]
        return ""
    except (tomllib.TOMLDecodeError, RecursionError, ValueError):
        return _first_line(text) if legacy else ""


def parse_version(key: str, name: str, text: str) -> tuple[str, str]:
    """``(version, where)``: the version ``name``'s content names for runtime ``key`` and the
    words that say where it was read; ``("", "")`` when it names none this module will print."""
    if key == "rust":
        return clean_version(_rust_channel(text, name == "rust-toolchain")), name
    if key == "node":
        return clean_version(_first_line(text)), name
    if key == "go":
        for directive, pattern in _GO_DIRECTIVE.items():
            found = pattern.search(text)
            version = clean_version(found.group(1)) if found else ""
            if version:
                return version, (f"go.mod's `{directive}` line"
                                 + (", a minimum" if directive == "go" else ""))
    return "", ""


def wanted_version(loop: dict, key: str, names) -> tuple[str, str]:
    """``(version, where)`` for the version the base branch names, read from the first of
    ``key``'s version files that ``names`` (the root listing) holds. ``("", "")`` when none
    says, GitHub could not be read, or the file is longer than the host reads: a hint without
    a version is still a hint, and a file read in part is not judged."""
    from . import gh
    have = set(names)
    for name in _FILES.get(key, ()):
        if name not in have:
            continue
        data, error = gh.fetch(loop, f"/repos/{loop['repo']}/contents/{quote(name)}"
                                     f"?ref={quote(str(loop.get('base') or ''), safe='')}")
        if error or not isinstance(data, dict) or data.get("encoding") != "base64":
            continue
        try:
            raw = base64.b64decode(str(data.get("content") or ""), validate=False)
        except ValueError:
            continue
        if len(raw) > _MAX_FILE:
            continue
        version, where = parse_version(key, name, raw.decode("utf-8", errors="replace"))
        if version:
            return version, where
    return "", ""


def package_manager() -> str:
    """The first package manager this module knows that is on PATH, or ``""``."""
    return next((name for name in _PACKAGES if shutil.which(name)), "")


def _go(version: str) -> str:
    arch = _ARCH.get(platform.machine().lower(), "")
    if version.count(".") == 2 and arch and platform.system() == "Linux":
        return f"unpack https://go.dev/dl/go{version}.linux-{arch}.tar.gz {_GO_WHERE}"
    which = f"Go {version}" if version else "Go"
    return f"unpack the {which} archive for this machine from https://go.dev/dl/ {_GO_WHERE}"


def install_hint(key: str, version: str = "", manager: str | None = None) -> str:
    """One line: how to install runtime ``key`` on this host. Go: always the upstream archive.
    Rust and Node with a ``version``: the project's own release of exactly that; without one:
    the host's package manager when it is known, else the project's download page."""
    version = clean_version(version)
    if key == "go":
        return _go(version)
    if version and key == "rust":
        return (f"rustup toolchain install {version}" if shutil.which("rustup") else
                f"install rustup from https://rustup.rs, then `rustup toolchain install {version}`")
    if version:
        return f"install Node {version} from https://nodejs.org/en/download"
    manager = package_manager() if manager is None else manager
    package = _PACKAGES.get(manager, {}).get(key)
    if package:
        return f"`{package}`" if manager in _NOT_AS_ROOT else f"as root: `{package}`"
    return {"rust": "install rustup from https://rustup.rs",
            "node": "install Node from https://nodejs.org/en/download"}.get(key, "")
