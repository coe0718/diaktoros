"""The prefetch sample's Python results follow from the data published beside it (#3183).

docs/dependency-prefetch-wheels.tsv has every pinned package of the 35 projects and, per
interpreter, the tag of its wheel that needs the oldest glibc: when that one doesn't fit, none
does. docs/dependency-prefetch-audit.tsv has the wheels whose hash each covered project's file
lists. The counts and the per-project table in docs/dependency-prefetch-sample.md are worked out
from both here, with the product's own reading of a wheel's name.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import collections
import csv
import pathlib
import re
import unittest

from diaktoros.deps import wheels
from diaktoros.deps.markers import Target

DOCS = pathlib.Path(__file__).resolve().parent.parent / "docs"
PYTHONS = ("3.11", "3.12", "3.13")


def rows(name: str) -> list[dict]:
    with open(DOCS / f"dependency-prefetch-{name}.tsv", encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file, delimiter="\t"))


def fits(package: str, tag: str, python: str, glibc: tuple[int, int]) -> bool:
    name = package.split("==")[0]
    return tag != "-" and wheels._rank(
        f"{name.replace('-', '_')}-1-{tag}.whl", name, Target(f"{python}.9", glibc=glibc)) is not None


def published() -> dict[str, list[str]]:
    """The cells of the sample's Python table, by project."""
    text = (DOCS / "dependency-prefetch-sample.md").read_text(encoding="utf-8")
    table = text.split("## Python, per project", 1)[1]
    cells = ([cell.strip() for cell in line.strip("|").split("|")] for line in table.splitlines())
    return {row[0]: row for row in cells if len(row) == 12 and "/" in row[0]}


def missing(glibc: tuple[int, int]) -> dict[str, dict[str, set[str]]]:
    """Per project and interpreter, the packages with no wheel that fits."""
    found: dict = collections.defaultdict(lambda: {python: set() for python in PYTHONS})
    for row in rows("wheels"):
        for python in PYTHONS:
            if not fits(row["package"], row[python], python, glibc):
                for project in row["projects"].split(","):
                    found[project][python].add(row["package"])
    return found


def yes(held: bool) -> str:
    return "yes" if held else "no"


class PublishedSample(unittest.TestCase):
    def setUp(self):
        self.table = published()
        self.pins = collections.defaultdict(set)
        for row in rows("wheels"):
            for project in row["projects"].split(","):
                self.pins[project].add(row["package"])

    def test_the_counts(self):
        self.assertEqual(len(self.table), 35)
        self.assertEqual({name: f"{len(pins)}/{len(pins)}" for name, pins in self.pins.items()},
                         {name: row[5] for name, row in self.table.items()})
        self.assertEqual(sum(map(len, self.pins.values())), 5463)

    def test_each_project_at_the_baseline(self):
        without, listed = missing((2, 28)), collections.defaultdict(set)
        for row in rows("audit"):
            for python in row["python"].split(","):
                if row["wheel"] != "-" and wheels._rank(
                        row["wheel"], row["package"].split("==")[0], Target(f"{python}.9")) is not None:
                    listed[row["repo"], python].add(row["package"])
        for name, row in self.table.items():
            with self.subTest(project=name):
                gone, elsewhere = without[name], row[7] != "-"
                self.assertEqual(set(re.findall(r"(\S+==\S+) \(", row[6])),
                                 set.intersection(*gone.values()))
                served = [not elsewhere and not gone[python] for python in PYTHONS]
                own = any(listed[name, python] == self.pins[name] for python in PYTHONS)
                self.assertEqual(row[8:], [yes(not elsewhere and row[6] == "-"), yes(own),
                                           yes(any(served)), " / ".join(map(yes, served))])

    def test_what_the_baseline_takes(self):
        def lost(glibc):
            return {(project, package) for project, gone in missing(glibc).items()
                    for package in set.intersection(*gone.values())}
        newest = lost((2, 99))
        self.assertEqual(lost((2, 28)) - newest, {
            ("wagtail/wagtail", "semgrep==1.187.0"),
            ("pydantic/pydantic-ai", "smolmachines==1.22.2"),
            ("posthog/posthog", "stpyv8==13.1.201.22")})
        self.assertEqual((len(newest), len(lost((2, 28)))), (51, 54))
        self.assertEqual(missing((2, 34)), missing((2, 99)))


if __name__ == "__main__":
    unittest.main()
