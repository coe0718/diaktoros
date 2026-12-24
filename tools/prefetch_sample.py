#!/usr/bin/env python3
"""Make docs/dependency-prefetch-wheels.tsv: the wheels behind the prefetch sample (#3183).

    python3 tools/prefetch_sample.py FILES [--check]

``FILES`` holds the 35 pinned Python files of docs/dependency-prefetch-sample.md, each saved as
``OWNER__REPO`` (the document says how to read one by its git blob). Each is checked against the
blob the document gives, so a different file is refused. Its packages are counted by the
document's rule, and PyPI's JSON API is asked for the files of every version. ``--check`` compares
with the table in docs/ and exits 1 on a difference, instead of writing it. Either way it names the
versions that have lost a wheel on PyPI since a lock listed it. Nothing is installed.

Reads PyPI only, with the standard library. Not part of the plugin: nothing in diaktoros/ imports it.
"""
from __future__ import annotations

import argparse
import collections
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import pathlib
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from diaktoros.deps.markers import Target, may_hold  # noqa: E402
from diaktoros.deps.python_lock import normalized  # noqa: E402

SAMPLE = ROOT / "docs" / "dependency-prefetch-sample.md"
TABLE = ROOT / "docs" / "dependency-prefetch-wheels.tsv"
HEAD = "package\twheels\tother files\tprojects\n"
TARGETS = [Target(f"3.{minor}.9") for minor in (11, 12, 13, 14)]
# The sample was counted without reading these, so what they guard is counted.
UNREAD = ("'emscripten'", "<= '3.11'", "!= 'CPython'")
_PIN = re.compile(r"([A-Za-z0-9][\w.-]*)(?:\[[^\]]*\])?==([^\s;]+)")
_FITS = re.compile(r"manylinux\w*_x86_64\Z|any\Z")


def projects() -> list[tuple[str, str, str]]:
    """Each Python project of the sample: its name, blob and kind of file."""
    text = SAMPLE.read_text(encoding="utf-8").split("## Python, per project", 1)[1]
    rows = ([cell.strip() for cell in line.strip("|").split("|")] for line in text.splitlines())
    return [(row[0], row[2].strip("`"), row[3]) for row in rows if len(row) == 12 and "/" in row[0]]


def read(folder: pathlib.Path, project: str, blob: str) -> str:
    data = (folder / project.replace("/", "__")).read_bytes()
    found = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    if not found.startswith(blob):
        raise SystemExit(f"{project}: the file is blob {found[:12]}, not {blob}")
    return data.decode("utf-8")


def excluded(marker: str | None) -> bool:
    """Whether a marker can't hold on Linux CPython 3.11 or later."""
    return bool(marker) and not any(part in marker for part in UNREAD) \
        and all(may_hold(marker, target) is False for target in TARGETS)


def pins(text: str, kind: str) -> dict[tuple[str, str], list[str]]:
    """The packages counted in one file, by name and version, with the PyPI wheels a lock lists (a
    mirror's are its own builds, so they are left out)."""
    if "requirements" in kind:
        found = (_PIN.match(line.strip()) for line in text.splitlines())
        return {(normalized(pin[1]), pin[2]): [] for pin in found if pin}
    packages = tomllib.loads(text)["package"]
    if "uv" not in kind:
        return {(normalized(package["name"]), package["version"]):
                [entry["file"] for entry in package["files"]] for package in packages}
    edges = collections.defaultdict(list)
    for package in packages:
        groups = [package.get("dependencies", [])]
        for table in ("optional-dependencies", "dev-dependencies"):
            groups += package.get(table, {}).values()
        for edge in (edge for group in groups for edge in group):
            edges[edge["name"]].append(edge.get("marker"))
    index = re.compile(r"https://pypi\.org/" + (r"|https://pypi\." if "mirror" in kind else ""))
    counted = {}
    for package in packages:
        wanted = edges[package["name"]]
        if index.match(package["source"].get("registry", "")) \
                and not (wanted and all(map(excluded, wanted))):
            wheels = [] if "mirror" in kind else package.get("wheels", [])
            counted[normalized(package["name"]), package["version"]] = [
                wheel["url"].rsplit("/", 1)[1] for wheel in wheels]
    return counted


def listed(pin: tuple[str, str]) -> list[str] | None:
    """The names of the files PyPI has for a version; None when it no longer has the version."""
    url = "https://pypi.org/pypi/{}/{}/json".format(*pin)
    for wait in (1, 3, 9, None):
        try:
            with urllib.request.urlopen(url, timeout=30) as answer:
                return [file["filename"] for file in json.load(answer)["urls"]]
        except (OSError, ValueError) as why:
            if isinstance(why, urllib.error.HTTPError):
                why.close()
                if why.code == 404:
                    return None
            if wait is None:
                raise SystemExit(f"{url}: {why}") from why
            time.sleep(wait)


def tags(files: list[str]) -> list[str]:
    """The tag part of every wheel for Linux x86_64 or for any platform, whatever its glibc."""
    wheels = (name[:-4].split("-", 2)[2] for name in files if name.endswith(".whl"))
    return sorted(tag for tag in wheels
                  if any(map(_FITS.match, tag.rsplit("-", 1)[1].split("."))))


def table(folder: pathlib.Path) -> str:
    """The whole table, made from the pinned files in ``folder`` and PyPI."""
    users, locked = collections.defaultdict(list), collections.defaultdict(set)
    for project, blob, kind in projects():
        for pin, wheels in pins(read(folder, project, blob), kind).items():
            users[pin].append(project)
            locked[pin].update(name for name in wheels if name.endswith(".whl"))
    order = sorted(users)
    with ThreadPoolExecutor(16) as pool:
        answers = list(pool.map(listed, order))
    made = HEAD
    for pin, files in zip(order, answers, strict=True):
        if gone := locked[pin] - set(files or ()):
            print("{}=={}: PyPI no longer has {} of the {} wheels a lock lists".format(
                *pin, len(gone), len(locked[pin])))
        if files is None:                               # the version is gone: only the lock knows
            files = sorted(locked[pin])
        fit = tags(files)
        made += "\t".join(("==".join(pin), " ".join(fit) or "-", str(len(files) - len(fit)),
                           ",".join(users[pin]))) + "\n"
    print(f"{sum(map(len, locked.values()))} wheels in the locks compared with PyPI")
    return made


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", type=pathlib.Path)
    parser.add_argument("--check", action="store_true")
    options = parser.parse_args(arguments)
    made = table(options.files)
    if not options.check:
        TABLE.write_text(made, encoding="utf-8")
        return 0
    same = made == TABLE.read_text(encoding="utf-8")
    print("the table is the same" if same else "the table differs")
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
