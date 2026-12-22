"""Choosing a wheel for each Python pin (#3201): the tags that fit, the hash, what has none, and
the published audit's own wheels."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import csv
import json
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deps_fetch as tdf  # noqa: E402

from diaktoros.deps import fetch, python_lock, wheels  # noqa: E402
from diaktoros.deps.markers import Target  # noqa: E402
from diaktoros.deps.python_lock import Pin, PythonLock, Refused  # noqa: E402
from diaktoros.deps.wheels import File, Wheel  # noqa: E402

PY312, PY313 = Target("3.12.7"), Target("3.13.2")
AUDIT = Path(__file__).resolve().parents[1] / "docs" / "dependency-prefetch-audit.tsv"
A, B = "a" * 64, "b" * 64


def file(tags, sha=A, requires=None, name="pkg-1.0"):
    return File(f"{name}-{tags}", f"https://x/{tags}", sha, requires)


def sdist(sha=B):
    return File("pkg-1.0.tar.gz", "https://x/s", sha)


class Choose(unittest.TestCase):
    def choose(self, *files, target=PY312, hashes=None):
        return wheels.choose(Pin("pkg", "1.0", hashes), files, target)

    def test_only_a_wheel_that_fits_is_served(self):
        for tags, fits in (
                ("py3-none-any.whl", True), ("py2.py3-none-any.whl", True),
                ("py2-none-any.whl", False), ("py313-none-any.whl", False),
                ("py312-none-any.whl", True), ("py311-none-any.whl", True),
                ("cp312-cp312-manylinux_2_17_x86_64.whl", True),
                ("cp312-cp312-manylinux_2_28_x86_64.whl", True),
                ("cp312-cp312-manylinux_2_34_x86_64.whl", False),       # a newer glibc
                ("cp312-cp312-manylinux_2_34_x86_64.manylinux2014_x86_64.whl", True),
                ("cp312-cp312-manylinux1_x86_64.whl", True),
                ("cp312-cp312-musllinux_1_2_x86_64.whl", False),
                ("cp312-cp312-manylinux_2_17_aarch64.whl", False),
                ("cp312-cp312-macosx_11_0_arm64.whl", False), ("cp312-cp312-win_amd64.whl", False),
                ("cp312-cp312-linux_x86_64.whl", False),
                ("cp311-cp311-manylinux2014_x86_64.whl", False),
                ("cp313-cp313-manylinux2014_x86_64.whl", False),
                ("cp312-cp312t-manylinux2014_x86_64.whl", False),        # free-threaded
                ("cp39-abi3-manylinux2014_x86_64.whl", True),
                ("cp313-abi3-manylinux2014_x86_64.whl", False),
                ("cp312-none-any.whl", True), ("cp311-none-any.whl", False),
                ("pp310-pypy310_pp73-manylinux2014_x86_64.whl", False),
                ("py3-none-manylinux2014_x86_64.whl", True), ("nonsense.whl", False),
                # #3361: tags pip never tries.
                ("cp312-abi3-any.whl", False), ("cp312-cp312-any.whl", False),
                ("cp31-abi3-manylinux2014_x86_64.whl", False)):
            with self.subTest(tags):
                got = self.choose(file(tags), sdist())
                self.assertIs(isinstance(got, Wheel), fits)
                if not fits:
                    self.assertEqual(got, Refused(
                        "pkg==1.0", "no wheel for CPython 3.12 on Linux x86_64"))

    def test_the_most_specific_wheel_wins_whatever_the_order(self):
        ranked = [file(tags) for tags in (
            "cp312-cp312-manylinux_2_28_x86_64.whl", "cp312-cp312-manylinux2014_x86_64.whl",
            "cp312-abi3-manylinux2014_x86_64.whl", "cp39-abi3-manylinux_2_28_x86_64.whl",
            "py3-none-manylinux2014_x86_64.whl", "cp312-none-any.whl", "py312-none-any.whl",
            "2-py3-none-any.whl", "1-py3-none-any.whl", "py3-none-any.whl",
            "py311-none-any.whl")]
        while ranked:
            self.assertEqual(self.choose(*reversed(ranked)).file, ranked[0])
            self.assertEqual(self.choose(*ranked).file, ranked.pop(0))

    def test_py3_ranks_above_an_older_py3x_as_pip_does(self):
        # #3361: on 3.12, pip tries py312, then py3, then py311, ...; both orders of the files.
        for target, files, best in (
                (PY312, ("py3-none-any.whl", "py311-none-any.whl"), "py3-none-any.whl"),
                (PY312, ("py3-none-any.whl", "py312-none-any.whl"), "py312-none-any.whl"),
                (PY313, ("py3-none-any.whl", "py311-none-any.whl"), "py3-none-any.whl")):
            for order in (files, files[::-1]):
                with self.subTest(target=target.python, order=order):
                    got = self.choose(*map(file, order), target=target)
                    self.assertEqual(got.file.name, f"pkg-1.0-{best}")

    def test_the_order_is_pips_own(self):
        # #3361: every fitting tag ranks as packaging.tags.sys_tags orders it for CPython 3.12.
        try:
            from pip._vendor.packaging import tags
        except ImportError:
            self.skipTest("pip's packaging is not importable here")
        platforms = ["manylinux_2_28_x86_64", "manylinux_2_17_x86_64", "manylinux2014_x86_64"]
        pips = [str(tag) for tag in (*tags.cpython_tags((3, 12), platforms=platforms),
                                     *tags.compatible_tags((3, 12), "cp312", platforms))]
        keys = [wheels._rank(f"pkg-1.0-{tag}.whl", "pkg", PY312)[0] for tag in pips]
        self.assertEqual(len(set(keys)), len(keys), "no two of pip's tags tie")
        self.assertEqual(sorted(pips[::-1], key=lambda tag: keys[pips.index(tag)], reverse=True),
                         pips)

    def test_a_tag_pip_prefers_wins_over_a_higher_build(self):
        # Review of #3363, F2: the build number only breaks a tie between equal tags.
        modern = file("1-cp312-cp312-manylinux_2_17_x86_64.whl")
        legacy = file("2-cp312-cp312-manylinux2014_x86_64.whl")
        for order in ((modern, legacy), (legacy, modern)):
            with self.subTest(first=order[0].name):
                self.assertEqual(self.choose(*order).file, modern)

    def test_the_target_decides(self):
        files = [file(f"cp3{minor}-cp3{minor}-manylinux_2_17_{machine}.whl")
                 for minor in (12, 13) for machine in ("x86_64", "aarch64")]
        for target, name in ((PY312, "cp312-cp312-manylinux_2_17_x86_64"),
                             (PY313, "cp313-cp313-manylinux_2_17_x86_64"),
                             (Target("3.13.2", "aarch64"), "cp313-cp313-manylinux_2_17_aarch64")):
            self.assertEqual(self.choose(*files, target=target).file.name, f"pkg-1.0-{name}.whl")
        self.assertIsInstance(self.choose(*files, target=Target("3.12.7", glibc=None)), Refused)

    def test_the_hash_is_the_files_own_or_pypis(self):
        best, other = file("cp312-cp312-manylinux2014_x86_64.whl", A), file("py3-none-any.whl", B)
        self.assertEqual(self.choose(best, other).file, best)
        self.assertEqual(self.choose(best, other).integrity, fetch.sri_from_hex("sha256", A))
        self.assertEqual(self.choose(best, other, hashes=frozenset({B})).file, other)
        self.assertEqual(self.choose(best, sdist(), hashes=frozenset({B})).reason,
                         "no wheel for CPython 3.12 on Linux x86_64 has a hash the file lists")

    def test_what_has_no_wheel_says_which_kind_of_none(self):
        self.assertEqual(self.choose(sdist()).reason, python_lock.ONLY_SOURCE)
        self.assertEqual(self.choose().reason, "PyPI lists no file for it")
        self.assertEqual(self.choose(file("py3-none-any.whl", requires=">=3.13")).reason,
                         "no wheel that accepts Python 3.12.7")
        self.assertIsInstance(self.choose(file("py3-none-any.whl", name="other-1.0")), Refused)

    def test_a_strange_requires_python_does_not_stop_the_rest(self):
        lock = PythonLock("uv.lock", (Pin("pkg", "1.0"), Pin("src", "2.0")))
        for wanted in ("==" + "9" * 5000 + ".*", ">=3.12.po\u017ft1"):
            got = wheels.cover(lock, PY312, lambda pin, wanted=wanted: (
                (file("py3-none-any.whl", requires=wanted),) if pin.name == "pkg" else (sdist(),)))
            self.assertEqual([wheel.pin.label for wheel in got.wheels], ["pkg==1.0"])
            self.assertEqual(got.refused, (Refused("src==2.0", python_lock.ONLY_SOURCE),))

    def test_coverage_is_told_package_by_package(self):
        lock = PythonLock("uv.lock", (Pin("pkg", "1.0"), Pin("src", "2.0"), Pin("gone", "3.0")),
                          (Refused("vcs==1.0", python_lock.VCS),))

        def lookup(pin):
            if pin.name == "gone":
                raise fetch.FetchRefused("the server answered 404")
            return (file("py3-none-any.whl"),) if pin.name == "pkg" else (sdist(),)
        got = wheels.cover(lock, PY312, lookup)
        self.assertEqual([wheel.pin.label for wheel in got.wheels], ["pkg==1.0"])
        self.assertEqual(got.refused, (
            Refused("vcs==1.0", python_lock.VCS), Refused("src==2.0", python_lock.ONLY_SOURCE),
            Refused("gone==3.0", "PyPI's index did not answer for it: the server answered 404")))

    def test_the_audits_wheels_are_accepted_for_the_interpreters_it_names(self):
        with AUDIT.open(newline="") as handle:
            rows = [row for row in csv.DictReader(handle, delimiter="\t") if row["wheel"] != "-"]
        self.assertGreater(len(rows), 1500)
        for row in rows:
            name, version = row["package"].split("==")
            pin = Pin(python_lock.normalized(name), version, frozenset({row["sha256"]}))
            only = (File(row["wheel"], "https://x/y", row["sha256"]),)
            for target in (PY312, PY313):
                if target.python.rsplit(".", 1)[0] in row["python"].split(","):
                    got = wheels.choose(pin, only, Target(target.python, glibc=(2, 39)))
                    self.assertIsInstance(got, Wheel, (row, target))


class Index(tdf.FetchCase):
    """``release_files`` against the loopback registry."""

    def entry(self, name, sha=A, url=None, **more):
        return {"filename": name, "digests": {"sha256": sha}, "size": 7,
                "url": url or f"https://files.pythonhosted.org/packages/ab/cd/{'e' * 60}/{name}",
                **more}

    def ask(self, body):
        self.registry.serve("/pypi/pkg/1.0/json",
                            body if isinstance(body, bytes) else json.dumps(body).encode())
        return wheels.release_files(Pin("pkg", "1.0"), deadline=time.monotonic() + 20)

    def test_the_versions_files_are_read_by_name_and_version(self):
        name = "pkg-1.0-py3-none-any.whl"
        [got] = self.ask({"urls": [self.entry(name, requires_python=">=3.8")]})
        self.assertEqual((got.name, got.sha256, got.requires_python, got.size), (name, A, ">=3.8", 7))
        self.assertEqual([path for path, _ in self.registry.seen], ["/pypi/pkg/1.0/json"])

    def test_a_file_elsewhere_or_without_a_sha256_or_a_size_is_left_out(self):
        good = f"https://files.pythonhosted.org/packages/ab/cd/{'e' * 60}/"
        name = "p-1.whl"
        self.assertEqual(self.ask({"urls": [
            self.entry(name, url="https://evil.example/packages/p-1.whl"),
            self.entry(name, url="http" + good[5:] + name), self.entry(name, url=good + "q-1.whl"),
            self.entry(name, url=good + name + "?x"), self.entry("../p", url=good + "../p"),
            self.entry(name, sha="A" * 64), self.entry(name, sha=None),
            {"filename": name}, {**self.entry(name), "digests": None},
            *({**self.entry(name), "size": size} for size in (None, 0, -1, "7", True, 7.0))]}), ())

    def test_an_answer_in_another_form_is_a_refusal(self):
        for body in (b"{", b"[]", b"{}", {"urls": None}, {"urls": ["x"]}, {"urls": [None]},
                     b"[" * 100_000):
            with self.subTest(str(body)[:20]), self.assertRaises(fetch.FetchRefused):
                self.ask(body)


if __name__ == "__main__":
    unittest.main()
