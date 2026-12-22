"""Read an npm ``package-lock.json`` into the packages to fetch (#669 step 2, #3199).

The lockfile is pull-request text, so everything here is a check on it
(docs/dependency-prefetch-design.md):

- **Format.** ``lockfileVersion`` 2 or 3, read from its ``packages`` map, within a byte and an
  entry bound. A malformed or oversized lockfile is a ``LockfileRefused`` with a reason this
  module wrote, never a crash.
- **Not fetched, because they are the project's own or come inside another package:** the root
  entry, workspace folders (keys outside ``node_modules/``), workspace links (``link: true`` to
  a folder inside the repository, reached without a symlink) and bundled entries
  (``inBundle`` under a package that is fetched, with no source of its own that is refused).
- **Fetched by name and version, from the public registry only.** The tarball URL is built
  here (``tarball_url``), never taken from the lockfile; an entry's ``resolved`` may only say
  the same thing. An entry with no ``resolved`` is fetched by its name and version.
- **Mirrors** (maintainer decision on #3199). An HTTPS ``resolved`` on another host whose path
  ends in this package's tarball path is a mirror's copy: fetched from the public registry by
  name and version like any other, but only with the lockfile's own integrity. Filled from
  the public registry, a private registry's package of the same name would be swapped for the
  public one (dependency confusion).
- **Refused, each named with its reason** (``Refused``): git, file and other non-registry
  sources, plain HTTP, another host's URL for some other tarball, a mirror entry without its
  own integrity, a registry URL with another port, user info or package, links that leave the
  repository, names and versions that are not plain, an integrity that is not usable, and
  one name and version locked with two different integrities.
- **Integrity.** The lockfile's; an entry without one gets the registry's published integrity
  for that exact version (``fill_integrity`` with ``registry_integrity``, which reads it
  through ``fetch.fetch_document``). A registry hash is as trustworthy as a lockfile's: the
  registry is fixed.
- **Install scripts.** Packages marked ``hasInstallScript`` are kept and listed
  (``NpmLock.scripts``), bundled ones too (``NpmLock.bundled``, not fetched): the sandbox
  installs with ``--ignore-scripts``, and the seat is told.

Reasons are this module's own words. An entry is named by its lockfile key only when the key
is made of plain package-name characters; otherwise it is "an entry with an unusual key".
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import posixpath
import re
import stat
from urllib.parse import urlsplit

from . import fetch

REGISTRY = "registry.npmjs.org"
LOCKFILE = "package-lock.json"
MAX_LOCKFILE_BYTES = 64 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_METADATA_BYTES = 4 * 1024 * 1024
# npm's own name rule (validate-npm-package-name), capitals allowed for old packages.
_NAME = re.compile(r"(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*\Z", re.IGNORECASE)
_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?\Z")
_KEY = re.compile(r"[A-Za-z0-9@._~/+-]{1,400}\Z")
_GIT = ("git+", "git:", "github:", "gitlab:", "bitbucket:", "gist:")
_UNUSUAL = "an entry with an unusual key"
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z")


class LockfileRefused(ValueError):
    """The lockfile was not read; ``str()`` is a short reason this module wrote."""


@dataclass(frozen=True)
class NpmPackage:
    """One package to fetch: ``integrity`` is an SRI string, or None until filled."""
    name: str
    version: str
    integrity: str | None
    install_script: bool = False
    optional: bool = False
    os: tuple[str, ...] = ()
    cpu: tuple[str, ...] = ()

    @property
    def url(self) -> str:
        return tarball_url(self.name, self.version)


@dataclass(frozen=True)
class Refused:
    """An entry that will not be fetched: ``entry`` names it, ``reason`` says why."""
    entry: str
    reason: str
    optional: bool = field(default=False, compare=False)      # npm installs without it


@dataclass(frozen=True)
class NpmLock:
    """``packages`` are fetched. ``bundled`` come inside one of them and are not fetched; they
    are kept only when they have an install script, so the seat is told about it too."""
    packages: tuple[NpmPackage, ...]
    refused: tuple[Refused, ...]
    bundled: tuple[NpmPackage, ...] = ()

    @property
    def scripts(self) -> tuple[NpmPackage, ...]:
        """The packages, fetched or bundled, whose install scripts will not run: one per name
        and version, though it is both fetched and bundled inside another (#3298)."""
        listed: dict[tuple[str, str], NpmPackage] = {}
        for package in self.packages + self.bundled:
            if package.install_script:
                listed.setdefault((package.name, package.version), package)
        return tuple(listed.values())


def tarball_url(name: str, version: str) -> str:
    """The public registry's tarball URL for ``name`` at ``version`` (both already plain)."""
    return f"https://{REGISTRY}/{name}/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"


def metadata_url(name: str, version: str) -> str:
    """The registry's metadata for one version; a scope's slash is escaped, as npm does."""
    return f"https://{REGISTRY}/{name.replace('/', '%2f')}/{version}"


def read_lockfile_at(checkout: Path, *, max_bytes: int = MAX_LOCKFILE_BYTES) -> NpmLock | None:
    """Read ``checkout/package-lock.json``: None when there is none.

    The file is pull-request text: it is opened without following a link, must be a regular
    file, and is read only up to ``max_bytes``."""
    data = _read_at(checkout, max_bytes)
    return None if data is None else read_lockfile(data, checkout=checkout, max_bytes=max_bytes)


def read_document_at(checkout: Path) -> tuple[dict, NpmLock]:
    """``read_lockfile_at`` with the document it read, for ``install_copy``: one read of the
    file, so both are of the same bytes. No lockfile is a ``LockfileRefused``."""
    data = _read_at(checkout, MAX_LOCKFILE_BYTES)
    if data is None:
        raise LockfileRefused("the head has no package-lock.json")
    lock = read_lockfile(data, checkout=checkout)
    return json.loads(data), lock


def install_copy(doc: dict, lock: NpmLock) -> bytes:
    """The lockfile the sandbox installs from: ``doc`` with each of ``lock``'s packages at its
    registry URL and with its one integrity, the shape ``npm ci --offline`` accepts for an
    entry. Everything else about an entry stays. The v2 format's second listing
    (``dependencies``) is left out: npm reads ``packages``, and it would still say the original."""
    locked = {(p.name, p.version): p for p in lock.packages}
    entries = {}
    for key, entry in doc["packages"].items():
        if (_under_node_modules(key) and isinstance(entry, dict)
                and entry.get("link") is not True and entry.get("inBundle") is not True):
            name = entry.get("name", key.rsplit("node_modules/", 1)[-1])
            package = _locked(locked, name, entry.get("version"))
            if package is not None:
                entry = {**entry, "resolved": package.url}
                if package.integrity is not None:
                    entry["integrity"] = package.integrity
        entries[key] = entry
    copy = {key: value for key, value in doc.items() if key != "dependencies"}
    return json.dumps({**copy, "lockfileVersion": 3, "packages": entries}, indent=2).encode()


def _locked(locked: dict, name, version) -> NpmPackage | None:
    return locked.get((name, version)) if isinstance(name, str) and isinstance(version, str) else None


def _read_at(checkout: Path, max_bytes: int) -> bytes | None:
    try:
        fd = os.open(Path(checkout) / LOCKFILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise LockfileRefused("the lockfile is a link or cannot be opened") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LockfileRefused("the lockfile is not a regular file")
        return handle.read(max_bytes + 1)


def read_lockfile(data: bytes, *, checkout: Path | None = None,
                  max_bytes: int = MAX_LOCKFILE_BYTES, max_entries: int = MAX_ENTRIES) -> NpmLock:
    """The packages ``data`` (a ``package-lock.json``) locks, and the entries refused.

    A workspace link is checked against the folders of ``checkout``; with no checkout to
    check it against, it is refused."""
    if len(data) > max_bytes:
        raise LockfileRefused(f"the lockfile is larger than {max_bytes} bytes")
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        raise LockfileRefused("the lockfile is not valid JSON") from None
    if not isinstance(doc, dict):
        raise LockfileRefused("the lockfile is not a JSON object")
    version = doc.get("lockfileVersion")
    if type(version) is not int or version not in (2, 3):
        raise LockfileRefused("the lockfile is not lockfileVersion 2 or 3")
    entries = doc.get("packages")
    if not isinstance(entries, dict):
        raise LockfileRefused("the lockfile has no packages map")
    if len(entries) > max_entries:
        raise LockfileRefused(f"the lockfile has more than {max_entries} entries")
    return _collect(entries, checkout)


def _collect(entries: dict, checkout: Path | None) -> NpmLock:
    """Each entry read, then one package per name and version."""
    found: dict[tuple[str, str], NpmPackage] = {}
    keys: dict[tuple[str, str], list[str]] = {}
    refused: list[Refused] = []
    bundled: dict[tuple[str, str], NpmPackage] = {}
    for key, entry in entries.items():
        if not _under_node_modules(key):
            continue                        # the root and workspace folders: the project's own
        outcome = _entry(key, entry, entries, checkout)
        if isinstance(outcome, Refused):
            refused.append(replace(outcome, optional=isinstance(entry, dict)
                                   and entry.get("optional") is True))
        elif isinstance(outcome, _Bundled):
            bundled.setdefault((outcome.package.name, outcome.package.version), outcome.package)
        elif outcome is not None:
            at = (outcome.name, outcome.version)
            keys.setdefault(at, []).append(_named(key))
            found[at] = _merged(found.get(at), outcome)
    conflicts = [at for at, package in found.items() if package is _CONFLICT]
    for at in conflicts:
        del found[at]
        refused.extend(Refused(key, "the same name and version is locked with two different "
                                    "integrities") for key in keys[at])
    return NpmLock(tuple(found.values()), tuple(refused), tuple(bundled.values()))


@dataclass(frozen=True)
class _Bundled:
    """``_entry``: a bundled package with an install script, listed but not fetched."""
    package: NpmPackage


def _under_node_modules(key: str) -> bool:
    return key.startswith("node_modules/") or "/node_modules/" in key


def _entry(key: str, entry, entries: dict,
           checkout: Path | None) -> NpmPackage | Refused | _Bundled | None:
    """One ``node_modules`` entry: the package to fetch, a refusal, a bundled package with an
    install script, or None (comes with another)."""
    if isinstance(entry, dict) and entry.get("link") is True:     # first: no flag hides it
        return _link(_named(key), entry.get("resolved"), checkout)
    if isinstance(entry, dict) and entry.get("inBundle") is True:
        return _bundled(key, entry, entries)
    return _package(key, entry)


def _bundled(key: str, entry: dict, entries: dict) -> Refused | _Bundled | None:
    """A bundled entry comes inside the tarball of the package it sits under: only under one
    the lockfile fetches, and a source of its own is checked like any entry's (the flag is
    pull-request text, never a way past a refusal)."""
    parent = key
    while True:
        if "/node_modules/" not in parent:
            return Refused(_named(key), "a bundled entry with no package to come inside")
        parent = parent.rsplit("/node_modules/", 1)[0]
        above = entries.get(parent)
        if not isinstance(above, dict) or above.get("link") is True:
            return Refused(_named(key), "a bundled entry with no package to come inside")
        if above.get("inBundle") is not True:
            break
    if not _under_node_modules(parent) or not isinstance(_package(parent, above), NpmPackage):
        # A workspace folder or a refused entry is no tarball for this one to come inside.
        return Refused(_named(key), "a bundled entry with no package to come inside")
    if entry.get("resolved") is None and entry.get("hasInstallScript") is not True:
        return None
    outcome = _package(key, entry)         # a source, or a name and version to tell the seat
    if isinstance(outcome, Refused):
        return outcome
    return _Bundled(outcome) if outcome.install_script else None


def _package(key: str, entry) -> NpmPackage | Refused:
    """One entry fetched by name and version, or refused."""
    named = _named(key)
    if not isinstance(entry, dict):
        return Refused(named, "the entry is not an object")
    name = entry.get("name", key.rsplit("node_modules/", 1)[-1])
    if not isinstance(name, str) or len(name) > 214 or not _NAME.match(name):
        return Refused(named, "not a plain package name")
    version = entry.get("version")
    if not isinstance(version, str) or len(version) > 256 or not _VERSION.match(version):
        return Refused(named, "not a registry version")
    why = _source(entry.get("resolved"), name, version)
    if why not in (None, _MIRROR):
        return Refused(named, why)
    integrity = entry.get("integrity")
    if integrity is not None and not _usable(integrity):
        return Refused(named, "an integrity that is not usable")
    if why == _MIRROR and integrity is None:
        # Not filled from the public registry: a private registry's package of the same name
        # would be swapped for the public one (dependency confusion).
        return Refused(named, "a tarball from another registry without its own integrity")
    return NpmPackage(name, version, integrity, entry.get("hasInstallScript") is True,
                      entry.get("optional") is True, _strings(entry.get("os")),
                      _strings(entry.get("cpu")))


def _link(named: str, resolved, checkout: Path | None) -> Refused | None:
    """A workspace link to a folder inside the repository comes with it; one that leaves it,
    or whose target is not a folder reached without a symlink, is refused."""
    if not isinstance(resolved, str) or not resolved:
        return Refused(named, "a link with no target")
    written = resolved.replace("\\", "/")
    target = posixpath.normpath(written)
    if target.startswith("/") or target == ".." or target.startswith("../") or ":" in target:
        return Refused(named, "a link that leaves the repository")
    if checkout is None or not _folder_inside(Path(checkout), written):
        return Refused(named, "a link whose target is not a folder inside the repository")
    return None


def _folder_inside(checkout: Path, target: str) -> bool:
    """Whether ``target``, as written, names a folder under ``checkout``: each component is
    opened in turn, never through a symlink (which could lead anywhere), and ``..`` steps back
    to the folder already opened, so a symlink it would cancel is still walked (and refused)."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        opened = [os.open(checkout, os.O_RDONLY | os.O_DIRECTORY)]
    except OSError:
        return False
    try:
        for part in (p for p in target.split("/") if p not in ("", ".")):
            if part == "..":
                if len(opened) == 1:
                    return False
                os.close(opened.pop())
                continue
            try:
                opened.append(os.open(part, flags, dir_fd=opened[-1]))
            except (OSError, ValueError):               # ValueError: a NUL in the name
                return False
        return True
    finally:
        for fd in opened:
            os.close(fd)


_MIRROR = "mirror"                          # ``_source``: another registry's copy of the tarball


def _source(resolved, name: str, version: str) -> str | None:
    """Why ``resolved`` is not the public registry's tarball for ``name``@``version``; None if
    it is, or ``_MIRROR`` for the same tarball path on another HTTPS host (a mirror's copy)."""
    if resolved is None:
        return None                         # fetched by name and version
    if not isinstance(resolved, str):
        return "a source that is not a URL"
    lowered = resolved.lower()
    if lowered.startswith(_GIT):
        return "a git source"
    if lowered.startswith("file:"):
        return "a local file or directory source"
    if lowered.startswith("http://"):
        return "a source that is not HTTPS"
    if not lowered.startswith("https://"):
        return "a source that is not the public registry"
    try:
        parts = urlsplit(resolved)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError:
        return "a source that is not the public registry"
    if host != REGISTRY and not _HOST.match(host):
        return "a source that is not the public registry"
    if host != REGISTRY:
        # Fetched from the public registry by name and version, never from this URL: its own
        # integrity must match the public bytes (#3199, maintainer decision).
        if any(parts.path.endswith(path) for path in _tarball_paths(name, version)):
            return _MIRROR
        return "a tarball from another registry that is not this package's"
    if port not in (None, 443) or parts.username or parts.password:
        return "a registry URL with another port or user info"
    if parts.query or parts.fragment or parts.path not in _tarball_paths(name, version):
        return "a registry URL that names another package or version"
    return None


def _tarball_paths(name: str, version: str) -> set[str]:
    """The registry's tarball path for ``name``@``version``, with a scope's slash as written
    by npm or escaped (``@scope%2fname``), as some older lockfiles have it."""
    tail = f"/-/{name.rsplit('/', 1)[-1]}-{version}.tgz"
    return {f"/{name}{tail}", f"/{name.replace('/', '%2f')}{tail}",
            f"/{name.replace('/', '%2F')}{tail}"}


def _usable(integrity) -> bool:
    try:
        fetch.parse_integrity(integrity)
    except fetch.FetchRefused:
        return False
    return isinstance(integrity, str)


def _strings(value) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str) and len(item) <= 64)


def _named(key) -> str:
    return key if isinstance(key, str) and _KEY.match(key) and ".." not in key else _UNUSUAL


_CONFLICT = NpmPackage("", "", None)        # marks one name and version locked two ways


def _merged(earlier: NpmPackage | None, later: NpmPackage) -> NpmPackage:
    """One name and version found at two keys: one package, required if either needs it."""
    if earlier is None:
        return later
    if earlier is _CONFLICT:
        return _CONFLICT
    if None not in (earlier.integrity, later.integrity) and earlier.integrity != later.integrity:
        return _CONFLICT
    return replace(earlier, integrity=earlier.integrity or later.integrity,
                   install_script=earlier.install_script or later.install_script,
                   optional=earlier.optional and later.optional)


def fill_integrity(lock: NpmLock, lookup) -> NpmLock:
    """Each package without an integrity gets ``lookup(name, version)``'s (an SRI string; a
    ``fetch.FetchRefused`` says why there is none). One it cannot get is refused."""
    packages, refused = [], list(lock.refused)
    for package in lock.packages:
        if package.integrity is not None:
            packages.append(package)
            continue
        try:
            integrity = lookup(package.name, package.version)
            fetch.parse_integrity(integrity)
        except fetch.FetchRefused as why:
            refused.append(Refused(f"{package.name}@{package.version}",
                                   f"no integrity in the lockfile, and none from the registry: "
                                   f"{why}", optional=package.optional))
            continue
        packages.append(replace(package, integrity=integrity))
    return NpmLock(tuple(packages), tuple(refused), lock.bundled)


def registry_integrity(name: str, version: str, *, deadline: float,
                       max_bytes: int = MAX_METADATA_BYTES) -> str:
    """The integrity the public registry publishes for ``name`` at ``version``: its
    ``dist.integrity``, else its ``dist.shasum`` as a sha1 integrity. Read through
    ``fetch.fetch_document`` under ``deadline``; any failure is a ``fetch.FetchRefused``."""
    body = fetch.fetch_document(metadata_url(name, version), allowed=frozenset({REGISTRY}),
                                max_bytes=max_bytes, deadline=deadline)
    try:
        doc = json.loads(body)
    except (ValueError, RecursionError):
        raise fetch.FetchRefused("the registry's metadata is not valid JSON") from None
    if not isinstance(doc, dict) or doc.get("name") != name or doc.get("version") != version:
        raise fetch.FetchRefused("the registry's metadata is for another package or version")
    dist = doc.get("dist") if isinstance(doc.get("dist"), dict) else {}
    integrity, shasum = dist.get("integrity"), dist.get("shasum")
    if isinstance(integrity, str):
        fetch.parse_integrity(integrity)
        return integrity
    if isinstance(shasum, str):
        return fetch.sri_from_hex("sha1", shasum)
    raise fetch.FetchRefused("the registry publishes no integrity for this version")
