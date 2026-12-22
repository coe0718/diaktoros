"""Choose the wheel to fetch for each Python pin (#669 step 4, #3201).

``release_files`` asks PyPI's index for the files of one version, by name and version, and takes
from the answer only files at PyPI's own file host. ``choose`` picks the one pip would: of the
wheels whose tags fit the ``Target``, whose ``Requires-Python`` admits it and whose sha256 the
pin accepts, the most specific. Nothing here opens a wheel: its name says what it fits.

**No wheel, no install.** A source distribution runs its build backend when it is installed, so
a package that has nothing else, or no wheel for this system, is named with that reason and not
served. The others still are.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from . import fetch
from .markers import Target, python_allowed
from .python_lock import ONLY_SOURCE, Pin, PythonLock, Refused, normalized

INDEX = "pypi.org"
FILES = "files.pythonhosted.org"
MAX_METADATA_BYTES = 8 * 1024 * 1024
_URL = re.compile(r"https://files\.pythonhosted\.org/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/"
                  r"(?P<file>[A-Za-z0-9][A-Za-z0-9._+!-]{0,199})\Z")
_WHEEL = re.compile(r"(?P<name>[^-]+)-[^-]+(?:-(?P<build>\d+)[^-]*)?-(?P<python>[^-]+)-(?P<abi>[^-]+)"
                    r"-(?P<platform>[^-]+)\.whl\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MANYLINUX = re.compile(r"manylinux_(\d{1,3})_(\d{1,3})_(\w+)\Z")
_OLD_MANYLINUX = {"manylinux1": (2, 5), "manylinux2010": (2, 12), "manylinux2014": (2, 17)}


@dataclass(frozen=True)
class File:
    """One file of a version, as PyPI's index lists it."""
    name: str
    url: str
    sha256: str
    requires_python: str | None = None
    size: int = 0


@dataclass(frozen=True)
class Wheel:
    """The file to fetch for a pin, and the hash it must have."""
    pin: Pin
    file: File

    @property
    def integrity(self) -> str:
        return fetch.sri_from_hex("sha256", self.file.sha256)


@dataclass(frozen=True)
class Coverage:
    """What is served and what is not, package by package."""
    wheels: tuple[Wheel, ...]
    refused: tuple[Refused, ...]


def release_url(name: str, version: str) -> str:
    """PyPI's metadata for one version (both already plain)."""
    return f"https://{INDEX}/pypi/{name}/{version}/json"


def release_files(pin: Pin, *, deadline: float,
                  max_bytes: int = MAX_METADATA_BYTES) -> tuple[File, ...]:
    """The files PyPI has for ``pin``, read through ``fetch.fetch_document`` under ``deadline``;
    any failure is a ``fetch.FetchRefused``. A file elsewhere, or without a sha256 or a size, is
    left out."""
    body = fetch.fetch_document(release_url(pin.name, pin.version), allowed=frozenset({INDEX}),
                                max_bytes=max_bytes, deadline=deadline)
    try:
        listed = json.loads(body)["urls"]
        return tuple(file for file in map(_file, listed) if file is not None)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise fetch.FetchRefused("PyPI's metadata is not in the known form") from None


def _file(entry: dict) -> File | None:
    url, digests = entry.get("url"), entry.get("digests")
    at = _URL.match(url) if isinstance(url, str) else None
    digest = digests.get("sha256") if isinstance(digests, dict) else None
    size = entry.get("size")
    if at is None or at["file"] != entry.get("filename") or not isinstance(digest, str) \
            or not _SHA256.match(digest) or type(size) is not int or size <= 0:
        return None
    requires = entry.get("requires_python")
    return File(at["file"], url, digest, requires if isinstance(requires, str) else None, size)


def choose(pin: Pin, files: tuple[File, ...], target: Target) -> Wheel | Refused:
    """The best wheel of ``files`` for ``pin`` on ``target``, or why there is none."""
    wheels = [file for file in files if file.name.endswith(".whl")]
    if not wheels:
        return Refused(pin.label, ONLY_SOURCE if files else "PyPI lists no file for it")
    ranked = [(rank, file.name, file) for file in wheels
              if (rank := _rank(file.name, pin.name, target)) is not None]
    where = f"CPython 3.{target.minor} on Linux {target.machine}"
    if not ranked:
        return Refused(pin.label, f"no wheel for {where}")
    ranked = [found for found in ranked if python_allowed(found[2].requires_python, target)]
    if not ranked:
        return Refused(pin.label, f"no wheel that accepts Python {target.python}")
    if pin.hashes is not None:
        ranked = [found for found in ranked if found[2].sha256 in pin.hashes]
        if not ranked:
            return Refused(pin.label, f"no wheel for {where} has a hash the file lists")
    return Wheel(pin, max(ranked, key=lambda found: found[:2])[2])


def cover(lock: PythonLock, target: Target, lookup) -> Coverage:
    """Every pin's wheel, or its reason beside the file's own refusals. ``lookup(pin)`` gives the
    version's files (``release_files``); a ``fetch.FetchRefused`` it raises is that pin's reason."""
    wheels, refused = [], list(lock.refused)
    for pin in lock.pins:
        try:
            found = choose(pin, lookup(pin), target)
        except fetch.FetchRefused as why:
            found = Refused(pin.label, f"PyPI's index did not answer for it: {why}")
        (wheels if isinstance(found, Wheel) else refused).append(found)
    return Coverage(tuple(wheels), tuple(refused))


def _rank(filename: str, name: str, target: Target) -> tuple | None:
    """How well a wheel fits, higher first as pip orders tags; None when it does not. A name may
    list several tags for each part (``py2.py3-none-any``): the best combination counts."""
    parts = _WHEEL.match(filename)
    if parts is None or normalized(parts["name"]) != name:
        return None
    platforms = [fit for tag in parts["platform"].split(".")
                 if (fit := _platform(tag, target)) is not None]
    pythons = [fit for python in parts["python"].split(".") for abi in parts["abi"].split(".")
               if (fit := _python(python, abi, target)) is not None]
    if not platforms or not pythons:
        return None
    return max(pythons), max(platforms), int(parts["build"] or 0)


def _python(python: str, abi: str, target: Target) -> tuple[int, int] | None:
    """How well an interpreter and ABI tag fit CPython 3.``target.minor``: built for it, then for
    its stable ABI (the newest first), then plain Python."""
    found = re.match(r"(cp|py)(\d)(\d{0,2})\Z", python)
    if found is None or found[2] != "3":
        return None
    minor = int(found[3] or 0)
    if minor > target.minor:
        return None
    if found[1] == "cp":
        if minor == target.minor and abi == f"cp3{minor}":
            return 4, minor
        if abi == "abi3" and found[3]:
            return 3, minor
        return (2, minor) if abi == "none" and minor == target.minor else None
    return (1, minor) if abi == "none" else None


def _platform(tag: str, target: Target) -> tuple[int, int] | None:
    """How well a platform tag fits: the newest glibc the system has, down to ``any``."""
    if tag == "any":
        return 0, 0
    found = _MANYLINUX.match(tag)
    if found is not None:
        needs, machine = (int(found[1]), int(found[2])), found[3]
    else:
        old, _, machine = tag.partition("_")
        needs = _OLD_MANYLINUX.get(old)
    if needs is None or machine != target.machine or target.glibc is None:
        return None
    return needs if needs[0] == target.glibc[0] and needs <= target.glibc else None
