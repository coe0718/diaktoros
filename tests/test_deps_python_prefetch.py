"""Python prefetch end to end (#3202): a loopback PyPI, the real fetcher, and, where this host has
them, the real pip in the real sandbox with no network.

``Served`` runs everywhere: what is fetched, refused and said. ``RealInstall`` needs bubblewrap
and a Python that can make a virtual environment: it proves pip accepts what ``Served`` only
looks at.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deps  # noqa: E402
import test_deps_fetch as tdf  # noqa: E402

from diaktoros import contained, deps  # noqa: E402
from diaktoros.deps import common, interpreter, python_prefetch, wheels  # noqa: E402
from diaktoros.deps.markers import Target  # noqa: E402

PY312 = Target("3.12.7")


def wheel(name: str, version: str, body: str | None = None, **files) -> bytes:
    """A pure-Python wheel with one module, whose ``WHERE`` says which package it came from."""
    out, info = io.BytesIO(), f"{name}-{version}.dist-info"
    given = {f"{name}.py": body or f"WHERE = {f'{name}=={version}'!r}\n",
             f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
             f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: t\nRoot-Is-Purelib: true\n"
                              "Tag: py3-none-any\n", **files}
    with zipfile.ZipFile(out, "w") as archive:
        for path, text in given.items():
            archive.writestr(zipfile.ZipInfo(path), text)
        archive.writestr(zipfile.ZipInfo(f"{info}/RECORD"), "".join(
            f"{path},,\n" for path in (*given, f"{info}/RECORD")))
    return out.getvalue()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PythonCase(tdf.FetchCase):
    def setUp(self):
        super().setUp()
        self.checkout, self.parent = self.dir / "head", self.dir / "deps"
        self.checkout.mkdir()
        self.parent.mkdir(mode=0o700)
        self.lines: list[str] = []

    def publish(self, name, version="1.0", data=None, *, tags="py3-none-any.whl", listed=None,
                **entry) -> bytes:
        """Serve a wheel from the fake PyPI, its index too. ``listed``: the hash the index says."""
        data = wheel(name, version) if data is None else data
        file = f"{name}-{version}-{tags}" if tags.endswith(".whl") else f"{name}-{version}{tags}"
        at = f"/packages/ab/cd/{hashlib.blake2b(file.encode(), digest_size=30).hexdigest()}/{file}"
        self.registry.serve(at, data)
        self.registry.serve(f"/pypi/{name}/{version}/json", json.dumps({"urls": [
            {"filename": file, "url": f"https://{wheels.FILES}{at}", "size": len(data),
             "digests": {"sha256": listed or sha(data)}, **entry}]}).encode())
        return data

    def add(self, name, version="1.0", data=None, *, hashed=True, **entry):
        data = self.publish(name, version, data, **entry)
        self.lines.append(f"{name}=={version}" + (f" --hash=sha256:{sha(data)}" if hashed else ""))

    def prefetch(self, target=PY312, **kw):
        (self.checkout / "requirements.txt").write_text("\n".join(self.lines) + "\n")
        result = python_prefetch.prefetch_python(self.checkout, self.parent, target, **kw)
        if result is not None and result.hold is not None:
            self.addCleanup(result.hold.close)
        return result

    def files_asked(self):
        return sorted(path.rsplit("/", 1)[1] for path, _ in self.registry.seen
                      if path.startswith("/packages/"))

    def head(self, result) -> Path:
        return result.cache / "served" / Path(result.install).parent

    def wheels(self) -> list[str]:
        return sorted(path.name for path in
                      (python_prefetch.CACHES.all(self.parent)[-1] / "served/wheels").iterdir())


class Served(PythonCase):
    def test_each_wheel_is_kept_with_the_hash_it_must_have(self):
        self.add("one")
        self.add("two", "2.0", hashed=False)
        result = self.prefetch()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(result.reason, "requirements.txt: 2 packages served for CPython 3.12")
        self.assertEqual(self.wheels(), ["one-1.0-py3-none-any.whl", "two-2.0-py3-none-any.whl"])
        self.assertEqual((self.head(result) / "requirements.txt").read_text(),
                         f"one==1.0 --hash=sha256:{sha(wheel('one', '1.0'))}\n"
                         f"two==2.0 --hash=sha256:{sha(wheel('two', '2.0'))}\n")
        self.assertEqual((self.head(result) / "not-served.txt").read_text(), "")
        self.assertEqual(result.not_served, "")
        # The same head again: no wheel is fetched, and nothing new is written.
        self.registry.seen.clear()
        again = self.prefetch()
        self.assertEqual((again.install, self.files_asked()), (result.install, []))

    def test_what_cannot_be_served_is_named_and_the_rest_is_served(self):
        self.add("good")
        self.publish("swapped", listed=sha(b"what PyPI published"))
        self.lines.append(f"swapped==1.0 --hash=sha256:{sha(b'what PyPI published')}")
        self.publish("other")
        self.lines.append(f"other==1.0 --hash=sha256:{'0' * 64}")
        self.add("source", tags=".tar.gz", data=b"x")
        self.add("newer", tags="cp313-cp313-manylinux2014_x86_64.whl")
        self.lines += ["absent==1.0", "loose>=1", "fork @ git+https://github.com/a/b"]
        result = self.prefetch()
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.wheels(), ["good-1.0-py3-none-any.whl"])
        listed = (self.head(result) / "not-served.txt").read_text()
        for said in ("swapped==1.0: the file's sha256 does not match its integrity",
                     "other==1.0: no wheel for CPython 3.12 on Linux x86_64 has a hash the file "
                     "lists", "source==1.0: only a source distribution",
                     "newer==1.0: no wheel for CPython 3.12", "absent==1.0: PyPI's index did not "
                     "answer for it", "loose: not pinned", "fork: a git or other"):
            self.assertIn(said, listed)
        self.assertEqual(len(listed.splitlines()), 7)
        self.assertIn("1 package served for CPython 3.12, 7 not: ", result.reason)
        self.assertIn("; and 2 more", result.reason)
        note = deps.seat_note([result], "reviewer")
        for line in listed.splitlines():
            self.assertIn(line.split(":")[0] + " (", note)
        self.assertIn("not by itself a finding", note)
        self.assertIn(f"{contained.PYTHON_MOUNT}/{Path(result.install).parent}/not-served.txt", note)

    def test_when_nothing_can_be_served_it_is_unavailable_and_says_why(self):
        for lines, reason, boundary in (
                (["loose>=1"], "requirements.txt pins nothing the host serves: loose (not pinned "
                               "to one version with ==)", False),
                (["fork @ git+https://github.com/a/b"], "fork (a git or other version-control "
                                                        "source)", True),
                (["absent==1.0"], "none of its packages could be served: absent==1.0 (PyPI's index "
                                  "did not answer", False),
                (["only-windows==1.0 ; sys_platform == 'win32'"],
                 "requirements.txt pins no package for this sandbox's Python", False)):
            with self.subTest(lines):
                self.lines = lines
                result = self.prefetch()
                self.assertFalse(result.ready)
                self.assertIn(reason, result.reason)
                self.assertEqual((result.boundary, result.install, result.hold),
                                 (boundary, "", None))
                note = deps.seat_note([result], "reviewer")
                self.assertIn("Python: dependencies are NOT available in this sandbox", note)
                self.assertIn("is not by itself a finding", note)
        self.assertEqual(self.files_asked(), [])

    def test_what_is_not_a_python_head_or_cannot_be_read_says_so(self):
        self.assertIsNone(python_prefetch.prefetch_python(self.checkout, self.parent, PY312))
        self.add("good")
        with mock.patch.object(python_prefetch.sys, "platform", "darwin"):
            self.assertIn("macOS", self.prefetch().reason)
        self.assertEqual(self.prefetch(interpreter.NO_PIP).reason, interpreter.NO_PIP)
        self.assertIn("was not told which Python", self.prefetch(None).reason)
        with mock.patch.object(python_prefetch, "MAX_PINS", 0):
            self.assertIn("more than 0 packages", self.prefetch().reason)
        self.assertIn("host dependency cache is unusable", python_prefetch.prefetch_python(
            self.checkout, None, PY312).reason)
        (self.checkout / "uv.lock").write_text("[")
        self.assertEqual(self.prefetch().reason, "uv.lock is not valid TOML")
        self.assertEqual(self.registry.seen, [])

    def test_a_project_for_another_python_is_told_so_before_anything_is_asked(self):
        self.add("good")
        project = self.checkout / "pyproject.toml"
        for text, ready in (('[project]\nrequires-python = ">=3.13"\n', False),
                            ('[project]\nrequires-python = ">=3.10"\n', True),
                            ("[project", True), ("project = 3\n", True),
                            ("[project]\nrequires-python = 3\n", True)):
            with self.subTest(text):
                project.write_text(text)
                self.registry.seen.clear()
                result = self.prefetch()
                self.assertEqual(result.ready, ready, result.reason)
                if not ready:
                    self.assertIn("does not accept this sandbox's Python 3.12.7", result.reason)
                    self.assertEqual(self.registry.seen, [])

    def test_a_file_larger_than_pypi_said_is_not_kept(self):
        self.add("good")
        self.add("grown", size=10)
        result = self.prefetch()
        self.assertIn("grown==1.0 (", result.not_served)
        self.assertIn("larger than the 10-byte limit", result.not_served)
        self.assertEqual(self.wheels(), ["good-1.0-py3-none-any.whl"])

    def test_the_time_limit_holds_and_the_rest_is_still_served(self):
        self.add("good")
        self.add("slow", data=wheel("slow", "1.0", "x = 1\n" * 8000))
        [path] = [path for path in self.registry.routes if "slow" in path and "packages" in path]
        self.registry.routes[path] = (*self.registry.routes[path][:3], 0.2)
        started = time.monotonic()
        result = self.prefetch(timeout=2.0)
        self.assertLess(time.monotonic() - started, 6)
        self.assertTrue(result.ready, result.reason)
        self.assertIn("slow==1.0 (the fetch timed out)", result.not_served)

    def test_a_large_head_is_installed_where_there_is_room_for_it(self):
        self.add("good")
        self.assertIn("asked=${1:-/tmp/python-deps}", (self.head(self.prefetch())
                                                      / "install").read_text())
        with mock.patch.object(contained, "SCRATCH_SIZE", 1000):
            self.assertIn("asked=${1:-$CARGO_TARGET_DIR/python-deps}",
                          (self.head(self.prefetch()) / "install").read_text())


class Cap(PythonCase):
    def big(self, name, size=60_000):
        self.add(name, data=wheel(name, "1.0", f"# {os.urandom(size // 2).hex()}\n"))

    def test_a_head_larger_than_the_limit_gets_its_smaller_packages(self):
        self.big("large", 200_000)
        self.big("small", 20_000)
        result = self.prefetch(cap=150_000)
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.wheels(), ["small-1.0-py3-none-any.whl"])
        self.assertIn("large==1.0 (past the host cache's 146.48 KiB limit)", result.not_served)
        self.assertLessEqual(common._usage(result.cache), 150_000)
        # Again: the same, with no new generation and nothing fetched twice.
        result.hold.close()
        self.registry.seen.clear()
        again = self.prefetch(cap=150_000)
        self.assertEqual((again.cache, again.install, self.files_asked()),
                         (result.cache, result.install, []))

    def test_earlier_heads_packages_make_room_and_a_prepared_turn_keeps_its_own(self):
        self.big("one", 80_000)
        first = self.prefetch(cap=170_000)
        self.lines.clear()
        self.big("two", 80_000)
        second = self.prefetch(cap=170_000)
        self.assertTrue(second.ready, second.reason)
        self.assertNotEqual(first.cache, second.cache)
        self.assertTrue((first.cache / "served/wheels/one-1.0-py3-none-any.whl").is_file())
        self.assertEqual(self.wheels(), ["two-1.0-py3-none-any.whl"])
        # Held: no third generation. What does not fit is named, with the reason.
        self.lines.clear()
        self.big("three", 80_000)
        self.assertIn("still in use by a running turn", self.prefetch(cap=170_000).reason)
        self.assertEqual(python_prefetch.CACHES.all(self.parent), [first.cache, second.cache])
        first.hold.close()
        self.assertTrue(self.prefetch(cap=170_000).ready)
        self.assertFalse(first.cache.exists())

    def heads_with_the_same_wheel(self, count, cap, held=False):
        """``count`` heads that pin one wheel, each with another package that is refused."""
        self.big("one", 20_000)
        for number in range(count):
            self.lines[1:] = [f"loose{number}>=1"]
            result = self.prefetch(cap=cap)
            self.assertLessEqual(sum(map(common._usage, python_prefetch.CACHES.all(self.parent))),
                                 cap * (1 + held))
            yield result

    def test_heads_whose_wheels_are_all_there_cannot_pass_the_limit_either(self):
        for result in self.heads_with_the_same_wheel(30, 100_000):
            self.assertTrue(result.ready, result.reason)
            result.hold.close()

    def test_a_head_with_no_room_for_its_own_files_is_refused_while_the_cache_is_in_use(self):
        first, reasons = None, []
        for result in self.heads_with_the_same_wheel(30, 100_000, held=True):
            first = first or result                          # the first turn never ends
            reasons.append(result.reason)
            if not result.ready:
                self.assertIsNone(result.hold)
            elif result is not first:
                result.hold.close()
        self.assertTrue(first.cache.is_dir())
        self.assertIn("would exceed the host cache's 97.66 KiB limit; an older cache is still in "
                      "use by a running turn", reasons[-1])

    def test_a_head_that_alone_has_no_room_for_its_own_files_is_refused(self):
        self.big("one", 100)
        result = self.prefetch(cap=20_000)
        self.assertIn("would exceed the host cache's 19.53 KiB limit", result.reason)
        self.assertFalse(result.ready)
        self.assertEqual(self.files_asked(), [])

    def test_a_head_that_cannot_fit_leaves_the_earlier_cache_in_use(self):
        self.big("one", 100)
        first = self.prefetch(cap=90_000)
        first.hold.close()
        self.lines += [f"loose{number}>=1" for number in range(2000)]
        self.assertFalse(self.prefetch(cap=90_000).ready)
        self.assertEqual(python_prefetch.CACHES.all(self.parent), [first.cache])

    def test_a_head_that_nearly_fills_the_cache_is_served_again_from_it(self):
        self.big("one", 40_000)
        first = self.prefetch(cap=90_000)
        first.hold.close()
        self.assertGreater(common._usage(first.cache) + 11 * 4096, 90_000)   # none to write it again
        for _ in range(3):
            again = self.prefetch(cap=90_000)
            self.assertEqual((again.ready, again.cache, again.install),
                             (True, first.cache, first.install))
            again.hold.close()

    def test_the_cache_never_passes_the_limit_however_many_heads_there_are(self):
        for number in range(12):
            self.lines.clear()
            self.big(f"p{number}", 20_000)
            result = self.prefetch(cap=100_000)
            self.assertTrue(result.ready, result.reason)
            self.assertLessEqual(common._usage(result.cache), 100_000)
            result.hold.close()


class Prepared(PythonCase):
    def test_a_turn_gets_the_mount_the_note_and_the_ledger_line(self):
        self.add("good")
        self.lines.append("loose>=1")
        self.prefetch()
        with mock.patch.object(deps, "seat_python", return_value=PY312) as asked:
            results = deps.prepare(self.checkout, self.parent, None, seat=("v", "r", "n", "g"))
        self.addCleanup(deps.release, results)
        asked.assert_called_once_with("v", "r", "n", "g", rust=None)
        [result] = results
        self.assertEqual(deps.caches(results), {"python": result.cache})
        self.assertIn("python: ready — requirements.txt: 1 package served for CPython 3.12, 1 "
                      "not: loose (not pinned", deps.ledger_text(results))
        note = deps.seat_note(results, "fixer")
        self.assertIn("- Python: requirements.txt: 1 package served for CPython 3.12. Nothing is "
                      f"installed yet. To install them offline, run `sh {contained.PYTHON_MOUNT}/"
                      f"{result.install}` once", note)
        self.assertIn("never part of a fix", note)

    def test_the_sandbox_is_asked_only_for_a_python_head(self):
        with mock.patch.object(deps, "seat_python", side_effect=AssertionError("asked")):
            self.assertEqual(deps.prepare(self.checkout, self.parent, None,
                                          seat=("v", "r", None, None)), [])


class Interpreter(unittest.TestCase):
    def answer(self, stdout, rc=0):
        done = subprocess.CompletedProcess([], rc, stdout, "")
        with mock.patch.object(interpreter, "ask", return_value=done):
            return interpreter.seat_python("v", "r")

    def test_the_answer_is_the_target_or_a_reason(self):
        said = "dk-python CPython 3.12.7 gil x86_64 pip glibc 2.39\n"
        self.assertEqual(self.answer(said), Target("3.12.7", "x86_64", (2, 39)))
        self.assertEqual(self.answer("a warning\n" + said), Target("3.12.7", "x86_64", (2, 39)))
        self.assertEqual(self.answer(said.replace("glibc 2.39", "none")),
                         Target("3.12.7", "x86_64", None))
        self.assertEqual(self.answer(said.replace("3.12.7", "3.15.0rc1")),
                         Target("3.15.0", "x86_64", (2, 39)))
        for text, reason in ((said.replace("CPython", "PyPy"), interpreter.NOT_CPYTHON),
                             (said.replace("gil", "free"), interpreter.NOT_CPYTHON),
                             (said.replace(" pip ", " no-pip "), interpreter.NO_PIP),
                             ("", interpreter.NO_ANSWER), ("Python 3.12.7\n", interpreter.NO_ANSWER),
                             (said.replace("3.12.7", "4.0.0"), interpreter.NO_ANSWER)):
            with self.subTest(text):
                self.assertEqual(self.answer(text), reason)
        self.assertEqual(self.answer(said, rc=1), interpreter.NO_ANSWER)
        with mock.patch.object(interpreter, "ask", side_effect=OSError):
            self.assertEqual(interpreter.seat_python("v", "r"), interpreter.NO_ANSWER)


@unittest.skipUnless(test_deps._bwrap_works(), "unprivileged bubblewrap unavailable")
class RealInstall(PythonCase):
    """The done-when: a hash-pinned, wheel-only project installs and runs its test offline."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        base = Path(cls.tmp.name)
        cls.runtime = Path(sys.base_prefix).resolve()
        cls.venv = base / "seat-venv"
        (cls.venv / "bin").mkdir(parents=True)
        (cls.venv / "bin/python3").symlink_to(
            cls.runtime / f"bin/python3.{sys.version_info.minor}")
        cls.target = interpreter.seat_python(cls.venv, cls.runtime)
        if not isinstance(cls.target, Target):
            cls.tearDownClass()
            raise unittest.SkipTest(cls.target)

    def test_the_sandbox_answers_with_the_python_it_runs(self):
        self.assertEqual(self.target.python, ".".join(map(str, sys.version_info[:3])))

    def sandbox(self, results, script, writable=True):
        layout = {name: self.dir / f"sb-{name}" for name in ("code", "home")}
        for directory in layout.values():
            directory.mkdir(exist_ok=True)
        # What must never stand in for a module of the install's: the seat's own code.
        (layout["code"] / "pip.py").write_text("raise SystemExit('the seat code was imported')\n")
        query = self.dir / "query"
        query.write_text("x")
        return contained.run(**layout, venv=self.venv, runtime=self.runtime, rust=None,
                             checkout=self.checkout, query=query, timeout=120,
                             entry=["/bin/sh", "-c", script], checkout_writable=writable,
                             dependency_caches=deps.caches(results))

    def prepared(self):
        (self.checkout / "requirements.txt").write_text("\n".join(self.lines) + "\n")
        results = deps.prepare(self.checkout, self.parent, None,
                               seat=(self.venv, self.runtime, None, None))
        self.addCleanup(deps.release, results)
        self.assertTrue(results[0].ready, results[0].reason)
        return results, f"sh {contained.PYTHON_MOUNT}/{results[0].install}"

    def project(self):
        """Two packages that are served, one that needs one that is not, and the project's own
        module and test. The checkout tries to stand in for pip, venv and pip's settings."""
        self.add("first", data=wheel("first", "1.0", **{
            "first-1.0.dist-info/METADATA": "Metadata-Version: 2.1\nName: first\nVersion: 1.0\n"
                                            "Requires-Dist: missing\n"}))
        self.add("second", "2.0", hashed=False)
        self.lines.append(f"missing==1.0 --hash=sha256:{'0' * 64}")
        for name in ("pip.py", "venv.py", "ensurepip.py"):
            (self.checkout / name).write_text("raise SystemExit('the checkout was imported')\n")
        (self.checkout / "src").mkdir()
        (self.checkout / "src/project.py").write_text("import first, second\n")
        (self.checkout / "test_project.py").write_text(
            "import first, project, second, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_it(self):\n"
            "        self.assertEqual([first.WHERE, second.WHERE], ['first==1.0', 'second==2.0'])\n")

    RUN = "PYTHONPATH=/work:/work/src {}/bin/python -m unittest test_project && echo TEST-OK"

    def test_a_pinned_project_installs_and_runs_its_test_with_no_network(self):
        self.project()
        results, install = self.prepared()
        ran = self.sandbox(results, f"{install} && {self.RUN.format('/tmp/python-deps')}; {install}; "
                           f"touch {contained.PYTHON_MOUNT}/x 2>/dev/null && echo CACHE-WRITABLE")
        self.assertIn("installed 2 packages in /tmp/python-deps", ran.stdout, ran.stderr[-3000:])
        self.assertIn(self.RUN.format("/tmp/python-deps").split(" -m")[0], ran.stdout)
        self.assertIn("TEST-OK", ran.stdout, ran.stderr[-3000:])
        self.assertIn("already installed in /tmp/python-deps", ran.stdout)
        self.assertNotIn("CACHE-WRITABLE", ran.stdout)

    def test_a_read_only_checkout_and_another_directory_work_too(self):
        self.project()
        with mock.patch.object(contained, "SCRATCH_SIZE", 1000):     # a "large" head
            results, install = self.prepared()
        ran = self.sandbox(results, f"{install} && {self.RUN.format('/target/python-deps')}; "
                           f"cd /tmp && {install} mine && ls /tmp/mine/pyvenv.cfg", writable=False)
        self.assertIn("installed 2 packages in /target/python-deps", ran.stdout, ran.stderr[-3000:])
        self.assertIn("TEST-OK", ran.stdout, ran.stderr[-3000:])
        self.assertIn("/tmp/mine/pyvenv.cfg", ran.stdout)

    def lines_of(self, ran, word="installed"):
        return [line for line in ran.stdout.splitlines() if word in line]

    def test_a_checkout_cannot_bring_an_environment_that_counts_as_installed(self):
        self.project()
        planted = self.checkout / "target/python-deps"
        (planted / "bin").mkdir(parents=True)
        (planted / "pyvenv.cfg").write_text("")
        (planted / "bin/python").write_text("#!/bin/sh\necho PLANTED\n")
        (planted / "bin/python").chmod(0o755)
        (planted / ".diaktoros").write_text("token\n")
        with mock.patch.object(contained, "SCRATCH_SIZE", 1000):     # a "large" head
            results, install = self.prepared()
        ran = self.sandbox(results, f"{install} && cat target/python-deps/bin/python; "
                           + self.RUN.format("/work/target/python-deps-2"))
        self.assertIn("installed 2 packages in /work/target/python-deps-2\n", ran.stdout,
                      ran.stderr[-3000:])
        self.assertIn("echo PLANTED", ran.stdout)                           # not used, not deleted
        self.assertIn("TEST-OK", ran.stdout, ran.stderr[-3000:])

    def test_nothing_that_is_there_is_deleted_or_replaced(self):
        self.project()
        results, install = self.prepared()
        ran = self.sandbox(results, f"{install} /work; echo rc=$?; ls /work/src/project.py; "
                           "python3 -I -m venv --without-pip /tmp/mine; echo kept > /tmp/mine/notes; "
                           f"{install} /tmp/mine; echo rc=$?; cat /tmp/mine/notes; "
                           f"ln -s /tmp/mine /tmp/link; {install} /tmp/link; echo rc=$?; "
                           f"cat /tmp/mine/notes; mkdir /tmp/empty; {install} /tmp/empty; echo rc=$?; "
                           f"ln -s /tmp/none /tmp/dangling; {install} /tmp/dangling; echo rc=$?")
        self.assertEqual(ran.stdout, "rc=2\n/work/src/project.py\nrc=2\nkept\nrc=2\nkept\nrc=2\nrc=2\n",
                         ran.stderr[-3000:])
        self.assertEqual(ran.stderr.count("is already there, so it is left alone"), 5)

    def test_a_directory_put_in_its_place_is_not_the_one_it_made(self):
        # After a successful install and after a failed one (#3368 review, round 2).
        self.project()
        results, install = self.prepared()
        self.add("broken", data=b"not a zip archive")
        others, broken = self.prepared()
        swap = ("mkdir -p /tmp/python-deps/bin; echo kept > /tmp/python-deps/notes; "
                "ln -s /bin/sh /tmp/python-deps/bin/python; ")
        for name, before, script in (
                ("a successful one", f"{install} && mv /tmp/python-deps /tmp/moved; ", install),
                ("a failed one", f"{broken} || ", install)):
            with self.subTest(name):
                ran = self.sandbox(others, before + swap + f"{script}; cat /tmp/python-deps/notes")
                self.assertEqual(self.lines_of(ran)[-1],
                                 "installed 2 packages in /tmp/python-deps-2", ran.stderr[-3000:])
                self.assertEqual(ran.stdout.splitlines()[-1], "kept")
                # The same when the seat names the place itself: refused, and still there.
                ran = self.sandbox(others, before + swap + f"{script} /tmp/python-deps; echo rc=$?; "
                                   "cat /tmp/python-deps/notes")
                self.assertTrue(ran.stdout.endswith("rc=2\nkept\n"), ran.stdout)

    def test_a_broken_one_or_another_heads_is_left_and_a_new_one_made(self):
        self.project()
        results, install = self.prepared()
        self.lines.pop()
        others, other = self.prepared()
        ran = self.sandbox(others, f"{install}; {install}; {other}; {other}; "
                           f"rm /tmp/python-deps/bin/python; {install}; {install}; {install} "
                           "/tmp/python-deps-2/; echo rc=$?; ls -d /tmp/python-deps /tmp/python-deps-?")
        self.assertEqual(self.lines_of(ran), [
            "installed 2 packages in /tmp/python-deps", "already installed in /tmp/python-deps",
            "installed 2 packages in /tmp/python-deps-2",
            "already installed in /tmp/python-deps-2", "installed 2 packages in /tmp/python-deps-3",
            "already installed in /tmp/python-deps-3"], ran.stderr[-3000:])
        self.assertTrue(ran.stdout.endswith("rc=2\n/tmp/python-deps\n/tmp/python-deps-2\n"
                                            "/tmp/python-deps-3\n"), ran.stdout)

    def test_a_failed_install_never_removes_what_was_put_in_its_place_meanwhile(self):
        self.project()
        self.add("broken", data=b"not a zip archive")
        results, install = self.prepared()
        # A pip that swaps the directory while it runs, then fails.
        script = (install.split()[1].join(["cp ", " /tmp/i"]) + "; sed -i 's#^sys.path.insert.*#"
                  "import os; os.rename(\"/tmp/python-deps\", \"/tmp/moved\"); "
                  "os.mkdir(\"/tmp/python-deps\"); open(\"/tmp/python-deps/notes\", \"w\")"
                  ".write(\"kept\"); sys.exit(3)#' /tmp/i; sh /tmp/i; echo rc=$?; "
                  "cat /tmp/python-deps/notes")
        ran = self.sandbox(results, script)
        self.assertEqual(ran.stdout, "rc=3\nkept", ran.stderr[-3000:])

    def test_a_place_that_cannot_be_made_is_said_and_never_waited_for(self):
        self.project()
        results, install = self.prepared()
        ran = self.sandbox(results, f"{install} /usr/python-deps; echo rc=$?; "
                           f"{install} /tmp/a/b/ >/dev/null && {install} /tmp/a/b/")
        self.assertIn("rc=2\nalready installed in /tmp/a/b\n", ran.stdout, ran.stderr[-3000:])
        self.assertIn("cannot make /usr/python-deps", ran.stderr)

    def test_a_failed_install_fails_and_leaves_nothing(self):
        self.project()
        self.add("broken", data=b"not a zip archive")
        results, install = self.prepared()
        ran = self.sandbox(results, f"{install}; echo rc=$?; {install}; echo again=$?; "
                           "ls /tmp | grep python-deps || echo NOTHING-LEFT")
        self.assertNotIn("installed", ran.stdout)
        self.assertRegex(ran.stdout, r"rc=[1-9][0-9]*\nagain=[1-9][0-9]*\nNOTHING-LEFT\n\Z")
        self.assertIn("broken", ran.stderr)

    def test_pip_itself_refuses_a_wheel_that_changed_after_the_fetch(self):
        self.project()
        results, install = self.prepared()
        [stored] = (results[0].cache / "served/wheels").glob("first-*")
        stored.write_bytes(wheel("first", "1.0", "WHERE = 'swapped'\n"))
        ran = self.sandbox(results, f"{install} || echo REFUSED")
        self.assertIn("REFUSED", ran.stdout)
        self.assertIn("HASH", ran.stderr.upper())


if __name__ == "__main__":
    unittest.main()
