"""Read a Python project's pins into the packages to fetch (#669 step 4, #3201).

The file is pull-request text, so everything here is a check on it
(docs/dependency-prefetch-design.md):

- **Which file.** The first the repository's root has of ``uv.lock``, ``poetry.lock`` and
  ``pdm.lock``, else the first of ``REQUIREMENTS`` that pins anything (tests' and developers'
  files before ``requirements.txt``). Regular files only, read without following a link, within
  a byte and an entry bound. One that cannot be read is a ``LockfileRefused`` with a reason this
  module wrote, never a crash.
- **For one interpreter.** A lock serves every system at once. What a marker definitely excludes
  on the ``Target`` is left out, silently: it is not needed there.
- **Pinned.** ``name==version`` and nothing looser. A lock always is.
- **From PyPI, by name and version.** A URL in the file is never used, not even PyPI's own:
  ``wheels`` asks the index for the version's files.
- **Hashes.** The file's own, sha256. ``Pin.hashes`` is None when it gives none, and PyPI's
  published digest is then used. One that lists only a source distribution's is not "none".
- **Refused, each named with its reason** (``Refused``): git and other VCS sources, URLs, local
  paths and editable installs, other indexes, requirements not pinned, included files (which are
  not read), local versions (``+cu121``: PyPI has none), and one name locked at two versions for
  the target. A requirements file that names another index has that line refused, and each
  pin with no hash of its own too: it may be that index's package, and PyPI's of the same name would be swapped in for it
  (dependency confusion). With its hash, only the same bytes can be.
- **The project itself is not a package to fetch.** A ``uv.lock`` lists the project and its
  workspace members; they are in the checkout.
- **Everything the project can ask for**, since tests need it: every group and extra. The one
  exception is groups and extras a ``uv.lock`` says conflict: they cannot be installed together,
  so each is left out, and named.

One package refused does not stop the rest: Python's coverage is told package by package.
Reasons are this module's own words, and a package is named only when its name is a plain one.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import posixpath
import re
import stat
import tomllib

from .markers import MarkerRefused, Target, may_hold

LOCKS = ("uv.lock", "poetry.lock", "pdm.lock")
REQUIREMENTS = (
    "requirements-dev.txt", "requirements_dev.txt", "dev-requirements.txt",
    "requirements-test.txt", "requirements_test.txt", "test-requirements.txt",
    "requirements/dev.txt", "requirements/development.txt", "requirements/test.txt",
    "requirements/tests.txt", "requirements/testing.txt", "requirements.txt")
PYPI = "https://pypi.org/simple"
MAX_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_SAME_NAME = 100                    # entries of one name; the most in the sample is 5
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?\Z")
_VERSION = re.compile(r"(?:\d{1,9}!)?\d{1,18}(?:\.\d{1,18}){0,19}(?:[-_.]?[A-Za-z]{1,8}[-_.]?\d{0,18})"
                      r"{0,3}(?P<local>\+[A-Za-z0-9._-]{1,64})?\Z", re.ASCII)
_SHA256 = re.compile(r"sha256:([0-9a-fA-F]{64})\Z")
_REQUIREMENT = re.compile(r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?P<rest>.*)\Z")
_VCS = re.compile(r"(?:git|hg|svn|bzr)\+", re.IGNORECASE)
_UNUSUAL = "a package with an unusual name"

NOT_PINNED = "not pinned to one version with =="
VCS = "a git or other version-control source"
URL = "a URL source"
LOCAL = "a local path"
EDITABLE = "an editable install"
OTHER_INDEX = "from an index that is not PyPI"
NAMES_INDEX = "an index that is not PyPI, which is not asked"
MARKER = "a marker that cannot be read"
CONFLICT = "left out, as the project says it cannot be installed together with another"
ONLY_SOURCE = "only a source distribution, and installing it would run its build"


class LockfileRefused(ValueError):
    """The file was not read; ``str()`` is a short reason this module wrote."""


@dataclass(frozen=True)
class Pin:
    """One package to fetch. ``name`` is normalized; ``hashes`` are the sha256 the file accepts
    (hex), or None when it gives none and PyPI's own is used."""
    name: str
    version: str
    hashes: frozenset[str] | None = None

    @property
    def label(self) -> str:
        return f"{self.name}=={self.version}"


@dataclass(frozen=True)
class Refused:
    """What will not be served: ``entry`` names it, ``reason`` says why."""
    entry: str
    reason: str


@dataclass(frozen=True)
class PythonLock:
    """What ``file`` pins for one target."""
    file: str
    pins: tuple[Pin, ...]
    refused: tuple[Refused, ...] = ()


def normalized(name: str) -> str:
    """A project's one name on PyPI: lower case, with every run of ``-_.`` a single dash."""
    return re.sub(r"[-_.]+", "-", name).lower()


def read_at(checkout: Path, target: Target, *, max_bytes: int = MAX_BYTES) -> PythonLock | None:
    """What ``checkout`` pins for ``target``: None when it has no file this module reads.

    A requirements file with no pin at all is passed over for the next one; when none has any,
    the first one found is returned, with what it says refused."""
    for name in LOCKS:
        data = _read(checkout, name, max_bytes)
        if data is not None:
            return read_lock(name, data, target)
    first = None
    for name in REQUIREMENTS:
        data = _read(checkout, name, max_bytes)
        if data is not None:
            read, pinned = _requirements(name, data, target)
            if pinned:
                return read
            first = first or read
    return first


def _read(checkout: Path, name: str, max_bytes: int) -> bytes | None:
    """One file under the checkout: no component of its path is followed as a link."""
    folder, _, base = name.rpartition("/")
    opened = None
    try:
        opened = os.open(checkout, os.O_RDONLY | os.O_DIRECTORY)
        if folder:
            inner = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=opened)
            os.close(opened)
            opened = inner
        fd = os.open(base, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=opened)
    except FileNotFoundError:
        return None
    except OSError:
        if folder:                         # ``requirements`` is a file, or a link
            return None
        raise LockfileRefused(f"{name} is a link or cannot be opened") from None
    finally:
        if opened is not None:
            os.close(opened)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LockfileRefused(f"{name} is not a regular file")
        data = handle.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise LockfileRefused(f"{name} is larger than {max_bytes} bytes")
    return data


class _Found:
    """The pins and refusals of one file, one version a name."""

    def __init__(self, file: str, target: Target):
        self.file, self.target = file, target
        self.never: frozenset[str] = frozenset()      # extras no marker here is asked for with
        self.pins: dict[str, dict[str, Pin]] = {}
        self.refused: dict[Refused, None] = {}

    def refuse(self, entry: str, reason: str) -> None:
        self.refused[Refused(entry, reason)] = None

    def applies(self, entry: str, marker) -> bool:
        """Whether an entry with ``marker`` is needed here; refused when that cannot be read."""
        if marker is None:
            return True
        try:
            return may_hold(marker, self.target, self.never) is not False
        except MarkerRefused:
            self.refuse(entry, MARKER)
            return False

    def pin(self, name, version, hashes: frozenset[str] | None) -> None:
        entry = _label(name, version)
        if entry == _UNUSUAL or version is None:
            return self.refuse(entry, "not a plain package name and version")
        if _VERSION.match(version)["local"]:
            return self.refuse(entry, "a local version, which PyPI does not have")
        if hashes is not None and not hashes:
            return self.refuse(entry, ONLY_SOURCE)
        versions = self.pins.setdefault(normalized(name), {})
        earlier = versions.get(version)
        if earlier is not None and earlier.hashes and hashes:
            hashes = hashes | earlier.hashes
        elif earlier is not None:
            hashes = earlier.hashes or hashes
        versions[version] = Pin(normalized(name), version, hashes)

    def done(self) -> PythonLock:
        pins = []
        for versions in self.pins.values():
            if len(versions) == 1:
                pins.extend(versions.values())
                continue
            for pin in versions.values():
                self.refuse(pin.label, "pinned at more than one version for this Python")
        return PythonLock(self.file, tuple(pins), tuple(self.refused))


def _label(name, version=None) -> str:
    """How a package is named to people: only by a plain name (and version)."""
    if not isinstance(name, str) or not _NAME.match(name):
        return _UNUSUAL
    if version is None:
        return normalized(name)
    if not isinstance(version, str) or not _VERSION.match(version):
        return _UNUSUAL
    return f"{normalized(name)}=={version}"


# Locks ------------------------------------------------------------------------------------------

def read_lock(file: str, data: bytes, target: Target) -> PythonLock:
    """The packages a ``uv.lock``, ``poetry.lock`` or ``pdm.lock`` pins for ``target``."""
    try:
        doc = tomllib.loads(data.decode())
    except (ValueError, RecursionError):
        raise LockfileRefused(f"{file} is not valid TOML") from None
    packages = doc.get("package", [])
    if not isinstance(packages, list) or not all(isinstance(entry, dict) for entry in packages):
        raise LockfileRefused(f"{file} has no list of packages")
    if len(packages) > MAX_ENTRIES:
        raise LockfileRefused(f"{file} has more than {MAX_ENTRIES} entries")
    metadata = doc.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    found = _Found(file, target)
    if file == "uv.lock":
        if type(doc.get("version")) is not int or doc["version"] != 1:
            raise LockfileRefused("uv.lock is not lock version 1")
        _uv(doc, packages, found)
    elif file == "poetry.lock":
        if not _text(metadata.get("lock-version")).startswith("2."):
            raise LockfileRefused("poetry.lock is not lock version 2")
        _poetry(packages, found)
    else:
        if not _text(metadata.get("lock_version")).startswith("4."):
            raise LockfileRefused("pdm.lock is not lock version 4")
        _pdm(packages, found)
    return found.done()


def _uv(doc: dict, packages: list[dict], found: _Found) -> None:
    """What the project's packages lead to: every extra and group of the project and its
    workspace members, and of any other package the extras it is asked for with."""
    graph = _Graph(doc, packages, found)
    for index in graph.reached():
        entry = packages[index]
        source = entry.get("source")
        if index in graph.own:
            continue                        # the project itself: it is in the checkout
        label = _label(entry.get("name"), entry.get("version"))
        if label == _UNUSUAL:
            label = _label(entry.get("name"))              # a local package may have no version
        why = _uv_source(source)
        if why is not None:
            found.refuse(label, why)
            continue
        found.pin(entry.get("name"), entry.get("version"), _hashes(entry.get("wheels"), None))


def _uv_source(source) -> str | None:
    """Why a package is not PyPI's, or None."""
    if not isinstance(source, dict):
        return "no source"
    if "git" in source:
        return VCS
    if "url" in source:
        return URL
    if "editable" in source:
        return EDITABLE
    if any(kind in source for kind in ("path", "directory", "virtual")):
        return LOCAL
    return None if _is_pypi(source.get("registry")) else OTHER_INDEX


def _is_pypi(index) -> bool:
    return isinstance(index, str) and index.rstrip("/") == PYPI


class _Graph:
    """A ``uv.lock``'s packages and the edges between them that apply on the target."""

    def __init__(self, doc: dict, packages: list[dict], found: _Found):
        self.packages, self.found = packages, found
        self.forks: dict[int, bool] = {}               # each entry's ``here``, told once
        self.named: dict[str, list[int]] = {}
        for index, entry in enumerate(packages):
            if isinstance(entry.get("name"), str):
                self.named.setdefault(entry["name"], []).append(index)
        if any(len(same) > MAX_SAME_NAME for same in self.named.values()):
            raise LockfileRefused(f"uv.lock has more than {MAX_SAME_NAME} entries of one name")
        manifest = doc.get("manifest")
        members = _list(manifest.get("members") if isinstance(manifest, dict) else None)
        members = {name for name in members if _text(name)}
        self.own = {index for index, entry in enumerate(packages)
                    if _own(entry.get("source"), _text(entry.get("name")) in members)}
        self.conflicts = {
            (item.get("package"), table, item.get(key))
            for group in _list(doc.get("conflicts")) for item in _list(group)
            if isinstance(item, dict) and isinstance(item.get("package"), str)
            for key, table in (("extra", "optional-dependencies"), ("group", "dev-dependencies"))
            if isinstance(item.get(key), str)}
        # As uv spells them in this lock's markers.
        found.never = frozenset(
            f"{'extra' if table == 'optional-dependencies' else 'group'}-{len(package)}-{package}-"
            f"{name}" for package, table, name in self.conflicts)

    def reached(self) -> list[int]:
        """The packages needed here, in the file's order. With no project in the file (a script's
        lock), every one."""
        if not self.own:
            return list(range(len(self.packages)))
        queue = [(index, part) for index in self.own for part in self.parts(index)]
        seen = set(queue)
        while queue:
            index, part = queue.pop()
            for state in self.edges(index, part):
                if state not in seen:
                    seen.add(state)
                    queue.append(state)
        return sorted({index for index, _ in seen})

    def parts(self, index: int) -> list[tuple[str, str]]:
        """Each table of dependencies one of the project's own packages has, but those that
        conflict with another."""
        found, package = [("dependencies", "")], _text(self.packages[index].get("name"))
        for table, kind in (("optional-dependencies", "extra"), ("dev-dependencies", "group")):
            groups = self.packages[index].get(table)
            for name in groups if isinstance(groups, dict) else ():
                if (package, table, name) not in self.conflicts:
                    found.append((table, name))
                    continue
                named = name if _NAME.match(name) else "with an unusual name"
                self.found.refuse(f"{_label(package)}'s {kind} {named}", CONFLICT)
        return found

    def edges(self, index: int, part: tuple[str, str]):
        """The (package, table) states one table of one package leads to."""
        table, name = part
        listed = self.packages[index].get(table)
        if name:
            listed = listed.get(name) if isinstance(listed, dict) else None
        for edge in _list(listed):
            if not isinstance(edge, dict) or not isinstance(edge.get("name"), str) or \
                    not self.found.applies(_label(edge["name"]), edge.get("marker")):
                continue
            extras = [extra for extra in _list(edge.get("extra")) if isinstance(extra, str)]
            for to in self.candidates(edge):
                yield to, ("dependencies", "")
                for extra in extras:
                    yield to, ("optional-dependencies", extra)

    def candidates(self, edge: dict) -> list[int]:
        """The entries an edge means: it names a version or a source when there are several, and
        an entry's own ``resolution-markers`` say which systems it is for."""
        to = [index for index in self.named.get(edge["name"], ())
              if all(edge.get(key) in (None, self.packages[index].get(key))
                     for key in ("version", "source"))]
        return to if len(to) < 2 else [index for index in to if self.here(index)]

    def here(self, index: int) -> bool:
        if index not in self.forks:
            self.forks[index] = self.fork_applies(index)
        return self.forks[index]

    def fork_applies(self, index: int) -> bool:
        forks = self.packages[index].get("resolution-markers")
        if not isinstance(forks, list) or not forks:
            return True
        entry = _label(self.packages[index].get("name"))
        return any([self.found.applies(entry, marker) for marker in forks])


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _text(value) -> str:
    """A string, or "" for a value of any other type. Never ``str()``: that raises for a very
    large integer, which TOML allows in hex."""
    return value if isinstance(value, str) else ""


def _own(source, member: bool) -> bool:
    """Whether a package is the project (the root) or a workspace member inside the checkout."""
    if not isinstance(source, dict):
        return False
    path = source.get("editable", source.get("virtual", source.get("directory")))
    if not isinstance(path, str):
        return False
    path = posixpath.normpath(path)
    return path == "." or member and not path.startswith(("/", "../")) and path != ".."


def _poetry(packages: list[dict], found: _Found) -> None:
    """Every group and extra. An entry's ``markers`` is one marker, or one for each group."""
    for entry in packages:
        label = _label(entry.get("name"), entry.get("version"))
        markers = entry.get("markers")
        needed = [found.applies(label, marker) for marker in
                  (markers.values() if isinstance(markers, dict) else [markers])]
        if not any(needed):
            continue
        source = entry.get("source")
        if source is not None:
            source = source if isinstance(source, dict) else {}
            kind = source.get("type")
            why = {"git": VCS, "url": URL, "file": LOCAL, "directory": LOCAL}.get(
                kind if isinstance(kind, str) else "", OTHER_INDEX)
            if why is not OTHER_INDEX or not _is_pypi(source.get("url")):
                found.refuse(label, why)
                continue
        found.pin(entry.get("name"), entry.get("version"), _hashes(entry.get("files"), "file"))


def _pdm(packages: list[dict], found: _Found) -> None:
    """Every group. A package with extras has a second entry, merged with the first."""
    for entry in packages:
        label = _label(entry.get("name"), entry.get("version"))
        if not found.applies(label, entry.get("marker")):
            continue
        why = next((why for key, why in (
            ("git", VCS), ("hg", VCS), ("svn", VCS), ("bzr", VCS), ("url", URL),
            ("editable", EDITABLE), ("path", LOCAL)) if entry.get(key)), None)
        if why is not None:
            found.refuse(label, why)
            continue
        found.pin(entry.get("name"), entry.get("version"), _hashes(entry.get("files"), "file"))


def _hashes(files, named: str | None) -> frozenset[str] | None:
    """The sha256 of each wheel a lock lists: None when it lists no hash at all, and empty when
    it lists files but no wheel. ``named`` is the key with a file's name, or None for a list of
    wheels only."""
    files = [file for file in files if isinstance(file, dict)] if isinstance(files, list) else []
    wheels = [file for file in files if named is None or _text(file.get(named)).endswith(".whl")]
    found = [_SHA256.match(_text(file.get("hash"))) for file in wheels]
    if wheels and not any(found):
        return None
    if not wheels and not files and named is not None:
        return None
    return frozenset(match[1].lower() for match in found if match)


# Requirements files -----------------------------------------------------------------------------

def read_requirements(file: str, data: bytes, target: Target) -> PythonLock:
    """The packages a requirements file pins for ``target``."""
    return _requirements(file, data, target)[0]


def _requirements(file: str, data: bytes, target: Target) -> tuple[PythonLock, bool]:
    """... and whether it pins anything at all, for any system."""
    try:
        text = data.decode("utf-8-sig")
    except ValueError:
        raise LockfileRefused(f"{file} is not UTF-8 text") from None
    found, pinned, other_index, bare, count = _Found(file, target), False, False, [], 0
    for number, line in _logical(text):
        count += 1
        if count > MAX_ENTRIES:
            raise LockfileRefused(f"{file} has more than {MAX_ENTRIES} entries")
        at = f"{file} line {number}"
        if line.startswith("-"):
            other_index = _option(at, line, found) or other_index
            continue
        got = _requirement(at, line, found)
        if got is not None:
            pinned = True
            name, version, hashes, marker = got
            if not found.applies(_label(name, version), marker):
                continue
            if hashes is None:
                bare.append((name, version))
            else:
                found.pin(name, version, hashes)
    for name, version in bare:
        if other_index:
            found.refuse(_label(name, version), "no hash of its own, in a file that names an "
                                                "index that is not PyPI")
        else:
            found.pin(name, version, None)
    return found.done(), pinned


def _logical(text: str):
    """(line number, requirement or option): continued lines joined and comments dropped, as pip
    does."""
    start, held = 0, []
    for number, line in enumerate(text.splitlines(), 1):
        start = start or number
        comment = line.lstrip().startswith("#")
        if line.endswith("\\") and not comment:
            held.append(line[:-1])
            continue
        whole = "".join([*held, " " if comment else "", line])
        whole = re.sub(r"(?:^|\s)#.*", "", whole).strip()
        if whole:
            yield start, whole
        start, held = 0, []
    if whole := re.sub(r"(?:^|\s)#.*", "", "".join(held)).strip():
        yield start, whole


def _option(at: str, line: str, found: _Found) -> bool:
    """One option line: refused when it asks for something to install, or names an index that is
    not PyPI (then True)."""
    if line.startswith("--"):
        name, value = (re.split(r"[\s=]+", line, maxsplit=1) + [""])[:2]
    else:
        name, value = line[:2], line[2:].strip()
    if name in ("-e", "--editable"):
        found.refuse(at, EDITABLE)
    elif name in ("-r", "--requirement"):
        found.refuse(at, "another requirements file, which is not read")
    elif name in ("-f", "--find-links") or \
            name in ("-i", "--index-url", "--extra-index-url") and not _is_pypi(value.strip()):
        found.refuse(at, NAMES_INDEX)
        return True
    return False


def _requirement(at: str, line: str, found: _Found):
    """(name, version, hashes, marker) of a pinned requirement; None when it was refused."""
    wanted, *options = re.split(r"(?<!\s)\s+--(?=\w)", line)    # one start for each run of spaces
    if _VCS.match(wanted):
        return found.refuse(at, VCS)
    parts = _REQUIREMENT.match(wanted)
    if "://" in wanted.split(";")[0] or parts and parts["rest"].startswith("@"):
        return found.refuse(_label(parts["name"]) if parts and parts["rest"].startswith("@")
                            else at, VCS if _VCS.search(wanted) else URL)
    if parts is None or parts["rest"][:1] in ("/", "\\") or \
            re.search(r"\.(?:whl|zip|tar\.\w+|tgz)\s*(?:;|\Z)", wanted):
        return found.refuse(at, LOCAL)
    version, _, marker = parts["rest"].partition(";")
    version = version.strip()
    if version.startswith("(") and version.endswith(")"):
        version = version[1:-1].strip()
    version = version[2:].strip() if re.match(r"==(?!=)", version) else ""
    if not _VERSION.match(version):
        return found.refuse(_label(parts["name"]), NOT_PINNED)
    given = [re.split(r"[\s=]+", option, maxsplit=1)[-1].strip() for option in options
             if re.match(r"hash[\s=]", option)]
    hashes = frozenset(match[1].lower() for match in map(_SHA256.match, given) if match)
    if given and not hashes:
        return found.refuse(_label(parts["name"], version), "hashed, but not with a sha256")
    return parts["name"], version, hashes or None, marker.strip() or None
