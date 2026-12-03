"""What to tell an operator whose repository needs a runtime this host does not record: the
version the repository asks for, and the command that installs it here.

Only a suggestion. Nothing in this module downloads, installs or runs anything (that is #2838);
it reads at most one small file per missing runtime from the base branch and prints text.

Everything read from the repository is untrusted, and it ends up in a line an operator may paste
into a shell. So a version is taken only when it matches ``_VERSION`` (digits and dots, or a Rust
channel name), and anything else is treated as "the repository does not say".
"""
from __future__ import annotations

import base64
import platform
import re
import shutil
from urllib.parse import quote

# A release number (1.81, 1.81.0, 22.11.0) or a Rust channel, optionally dated. Nothing a shell
# would read as more than one word.
_VERSION = re.compile(r"(?:\d{1,4}(?:\.\d{1,4}){0,2}|(?:stable|beta|nightly)(?:-\d{4}-\d{2}-\d{2})?)\Z")
_MAX_FILE = 64 * 1024

# Per runtime: the root files that can name a version, in the order they win, and how to find it
# in each. The first group of the pattern is the version.
_SOURCES = {
    "rust": (("rust-toolchain.toml", r'^\s*channel\s*=\s*"([^"\s]+)"'),
             ("rust-toolchain", r"^\s*([^\s\[#]\S*)\s*$")),
    "node": ((".nvmrc", r"^\s*v?(\S+)\s*$"), (".node-version", r"^\s*v?(\S+)\s*$")),
    "go": (("go.mod", r"^toolchain\s+go(\S+)\s*$"), ("go.mod", r"^go\s+(\S+)\s*$")),
}

# The distribution packages, by the package manager found on this host. They need root, and they
# install the distribution's version, so they are offered only when the repository names none.
_PACKAGES = {
    "apt-get": {"rust": "apt-get install cargo rustc", "node": "apt-get install nodejs",
                "go": "apt-get install golang-go"},
    "dnf": {"rust": "dnf install cargo rust", "node": "dnf install nodejs",
            "go": "dnf install golang"},
    "pacman": {"rust": "pacman -S rust", "node": "pacman -S nodejs", "go": "pacman -S go"},
    "zypper": {"rust": "zypper install cargo rust", "node": "zypper install nodejs",
               "go": "zypper install go"},
    "apk": {"rust": "apk add cargo rust", "node": "apk add nodejs", "go": "apk add go"},
    "brew": {"rust": "brew install rust", "node": "brew install node", "go": "brew install go"},
}
_ARCH = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


def clean_version(text) -> str:
    """``text`` when it is a version this module will print, else ``""``."""
    text = str(text or "").strip()
    return text if _VERSION.match(text) else ""


def parse_version(key: str, name: str, text: str) -> str:
    """The version ``name``'s content asks for, for runtime ``key``; ``""`` when it names none
    or names something this module will not print."""
    for source, pattern in _SOURCES.get(key, ()):
        if source != name:
            continue
        found = re.search(pattern, text, re.M)
        if found and clean_version(found.group(1)):
            return clean_version(found.group(1))
    return ""


def wanted_version(loop: dict, key: str, names) -> str:
    """The version the base branch asks for, read from the first of ``key``'s version files that
    ``names`` (the root listing) holds. ``""`` when none says, or GitHub could not be read: a
    hint without a version is still a hint."""
    from . import gh
    have, seen = set(names), set()
    for name, _ in _SOURCES.get(key, ()):
        if name not in have or name in seen:
            continue
        seen.add(name)
        data, error = gh.fetch(loop, f"/repos/{loop['repo']}/contents/{quote(name)}"
                                     f"?ref={quote(str(loop.get('base') or ''), safe='')}")
        if error or not isinstance(data, dict) or data.get("encoding") != "base64":
            continue
        try:
            raw = base64.b64decode(str(data.get("content") or ""), validate=False)[:_MAX_FILE]
        except ValueError:
            continue
        version = parse_version(key, name, raw.decode("utf-8", errors="replace"))
        if version:
            return version
    return ""


def package_manager() -> str:
    """The first package manager this module knows that is on PATH, or ``""``."""
    return next((name for name in _PACKAGES if shutil.which(name)), "")


def _pinned(key: str, version: str) -> str:
    """How to get exactly ``version``: the project's own release, never a distribution package."""
    if key == "rust":
        return (f"rustup toolchain install {version}" if shutil.which("rustup") else
                f"install rustup from https://rustup.rs, then `rustup toolchain install {version}`")
    arch = _ARCH.get(platform.machine().lower(), "")
    if key == "go" and arch and version.count(".") == 2:
        return (f"unpack https://go.dev/dl/go{version}.linux-{arch}.tar.gz into a directory of "
                "its own (check its sha256 against https://go.dev/dl/)")
    if key == "go":
        return f"install Go {version} from https://go.dev/dl/ into a directory of its own"
    return (f"install Node {version} from https://nodejs.org/dist/ into a directory of its own "
            "(check its SHASUMS256.txt)")


def install_hint(key: str, version: str = "", manager: str | None = None) -> str:
    """One line: how to install runtime ``key`` on this host. With a ``version`` the repository
    asks for, the project's own release of exactly that; without one, the host's package manager
    (as root) when it is known, else the project's download page."""
    version = clean_version(version)
    if version:
        return _pinned(key, version)
    manager = package_manager() if manager is None else manager
    package = _PACKAGES.get(manager, {}).get(key)
    if package:
        return f"as root: `{package}`"
    return {"rust": "install rustup from https://rustup.rs",
            "node": "install Node from https://nodejs.org/en/download",
            "go": "install Go from https://go.dev/dl/"}.get(key, "")
