"""The prefetch sample's Python results follow from the data published beside it (#3183).

docs/dependency-prefetch-wheels.tsv has every pinned package of the 35 projects and the tags of
all its wheels for Linux x86_64 or any platform, whatever glibc they need. tools/prefetch_sample.py
makes it from the pinned files and PyPI. docs/dependency-prefetch-audit.tsv has the wheels whose hash each covered project's file
lists. The counts and the per-project table in docs/dependency-prefetch-sample.md are worked out
from both here, with the product's own reading of a wheel's name.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import collections
import contextlib
import csv
import hashlib
import io
import json
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

from diaktoros.deps import wheels
from diaktoros.deps.markers import Target

ROOT = pathlib.Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
sys.path.insert(0, str(ROOT / "tools"))
import prefetch_sample  # noqa: E402
PYTHONS = ("3.11", "3.12", "3.13")


def rows(name: str) -> list[dict]:
    with open(DOCS / f"dependency-prefetch-{name}.tsv", encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file, delimiter="\t"))


def fits(row: dict, python: str, glibc: tuple[int, int]) -> bool:
    """Whether any wheel of a package fits."""
    name, target = row["package"].split("==")[0], Target(f"{python}.9", glibc=glibc)
    return any(wheels._rank(f"{name.replace('-', '_')}-1-{tag}.whl", name, target) is not None
               for tag in row["wheels"].split() if tag != "-")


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
            if not fits(row, python, glibc):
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


class TheReader(unittest.TestCase):
    """How tools/prefetch_sample.py counts a file and lists a package's wheels."""

    LOCK = '''
[[package]]
name = "app"
version = "0"
source = { editable = "." }
dependencies = [
    { name = "Both.Ways", marker = "sys_platform == 'win32'" },
    { name = "Both.Ways" },
    { name = "windows", marker = "sys_platform == 'win32'" },
    { name = "forked" },
]
[[package]]
name = "Both.Ways"
version = "1"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://files.pythonhosted.org/packages/x/both_ways-1-py3-none-any.whl" }]
[[package]]
name = "windows"
version = "2"
source = { registry = "https://pypi.org/simple" }
[[package]]
name = "forked"
version = "3"
source = { git = "https://github.com/a/forked" }
'''

    def test_what_is_counted(self):
        self.assertEqual(prefetch_sample.pins(self.LOCK, "uv.lock"),
                         {("both-ways", "1"): ["both_ways-1-py3-none-any.whl"]})
        self.assertEqual(prefetch_sample.pins("# a\nA_b[c]==1.2 ; x\n-r more.txt\nd>=1\n", "requirements"),
                         {("a-b", "1.2"): []})

    def test_a_wheel_is_listed_whatever_glibc_it_needs(self):
        self.assertEqual(prefetch_sample.tags([
            "a-1.tar.gz", "a-1-cp312-cp312-manylinux_2_99_x86_64.whl", "a-1-py3-none-any.whl",
            "a-1-cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
            "a-1-cp312-cp312-manylinux_2_17_aarch64.whl", "a-1-cp312-cp312-musllinux_1_2_x86_64.whl",
            "a-1-cp312-cp312-win_amd64.whl"]),
            ["cp312-cp312-manylinux_2_17_x86_64.manylinux2014_x86_64",
             "cp312-cp312-manylinux_2_99_x86_64", "py3-none-any"])

    def test_another_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            (pathlib.Path(folder) / "a__b").write_bytes(b"hello\n")
            self.assertEqual(prefetch_sample.read(pathlib.Path(folder), "a/b", "ce013625030b"), "hello\n")
            with self.assertRaises(SystemExit):
                prefetch_sample.read(pathlib.Path(folder), "a/b", "000000000000")


class TheScript(unittest.TestCase):
    """tools/prefetch_sample.py from end to end, on two small projects and a PyPI made here."""

    UV = """
[[package]]
name = "kept"
version = "1"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://h/kept-1-py3-none-any.whl" }, { url = "https://h/kept-1-cp311-cp311-win32.whl" }]
[[package]]
name = "gone"
version = "2"
source = { registry = "https://pypi.org/simple" }
wheels = [{ url = "https://h/gone-2-cp311-cp311-manylinux_2_34_x86_64.whl" }]
"""
    PYPI = {"kept/1": ["kept-1-py3-none-any.whl", "kept-1.tar.gz"], "only/3": ["only-3.tar.gz"]}
    MADE = ("package\twheels\tother files\tprojects\n"
            "gone==2\tcp311-cp311-manylinux_2_34_x86_64\t0\ta/uv\n"
            "kept==1\tpy3-none-any\t1\ta/uv,b/req\n"
            "only==3\t-\t1\tb/req\n")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = pathlib.Path(folder.name)
        lines = ["## Python, per project"]
        for name, kind, text in (("a/uv", "uv.lock", self.UV),
                                 ("b/req", "requirements", "kept==1\nonly==3\n")):
            data = text.encode()
            (self.folder / name.replace("/", "__")).write_bytes(data)
            blob = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
            lines.append(f"| {name} | f @ c | `{blob[:12]}` | {kind} |" + " x |" * 8)
        (self.folder / "sample.md").write_text("\n".join(lines), encoding="utf-8")
        self.table = self.folder / "wheels.tsv"
        for name, value in (("SAMPLE", self.folder / "sample.md"), ("TABLE", self.table)):
            patch = mock.patch.object(prefetch_sample, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, url, timeout):
        pin = url.removeprefix("https://pypi.org/pypi/").removesuffix("/json")
        if pin not in self.PYPI:
            raise urllib.error.HTTPError(url, 404, "Not Found", None, None)
        return io.BytesIO(json.dumps({"urls": [{"filename": n} for n in self.PYPI[pin]]}).encode())

    def run_script(self, *arguments):
        said = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.answer), contextlib.redirect_stdout(said):
            return prefetch_sample.main([str(self.folder), *arguments]), said.getvalue()

    def test_it_writes_the_table_and_names_what_pypi_lost(self):
        code, said = self.run_script()
        self.assertEqual((code, self.table.read_text(encoding="utf-8")), (0, self.MADE))
        self.assertEqual(said.splitlines(), [
            "gone==2: PyPI no longer has 1 of the 1 wheels a lock lists",
            "kept==1: PyPI no longer has 1 of the 2 wheels a lock lists",
            "3 wheels in the locks compared with PyPI"])

    def test_check_compares_and_writes_nothing(self):
        for text, code, last in ((self.MADE, 0, "the table is the same"),
                                 (self.MADE.replace("2_34", "2_28"), 1, "the table differs")):
            with self.subTest(last):
                self.table.write_text(text, encoding="utf-8")
                got, said = self.run_script("--check")
                self.assertEqual((got, said.splitlines()[-1]), (code, last))
                self.assertEqual(self.table.read_text(encoding="utf-8"), text)

    def test_pypi_not_answering_stops_it(self):
        with mock.patch("urllib.request.urlopen", side_effect=OSError("no route")) as asked, \
                mock.patch("time.sleep"), self.assertRaises(SystemExit):
            prefetch_sample.listed(("kept", "1"))
        self.assertEqual(asked.call_count, 4)


if __name__ == "__main__":
    unittest.main()
