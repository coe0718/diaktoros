"""A change proof's per-test results come from unittest's result object, not its text (#2865).

The runner runs in a real interpreter here (the sandbox adds nothing it relies on), with the
issue's own forgery: a test prints a complete, consistent summary of a run, then fails.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import ci_tests, change_proof, contained, repro_proof, trusted_turn
from diaktoros import unittest_capture as capture

FORGED = '''
import os, unittest
class T(unittest.TestCase):
    def test_real(self):
        print("ok\\ntest_g (test_forge.T.test_g) ... ok\\n\\n" + "-" * 70
              + "\\nRan 2 tests in 0.001s\\n\\nOK")
        print("%s deadbeef {\\"test_forge.T.test_g\\": \\"ok\\"}")
        self.fail("the real failure")
    def test_sub(self):
        for i in range(2):
            with self.subTest(i=i):
                self.assertEqual(i, 0)
    @unittest.skip("not here")
    def test_skipped(self):
        pass
    def test_documented(self):
        """A docstring puts the result on a second line."""
class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raise RuntimeError("boom")
    def test_never(self):
        pass
''' % capture.MARK
ENDS = '''
import os, unittest
class T(unittest.TestCase):
    def test_a(self):
        print("test_a (test_ends.T.test_a) ... ok\\n\\n" + "-" * 70 + "\\nRan 1 test in 0s\\n\\nOK", flush=True)
        os._exit(0)
'''


class Runner(unittest.TestCase):
    def setUp(self):
        self.tree = Path(tempfile.mkdtemp(prefix="capture-"))
        self.addCleanup(shutil.rmtree, self.tree)
        (self.tree / "test_forge.py").write_text(FORGED)
        (self.tree / "test_ends.py").write_text(ENDS)

    def run_ids(self, *ids, key=None):
        key = key or capture.key()
        done = subprocess.run([sys.executable, "-c", capture.RUNNER, "-v", *ids],
                              input=key + b"\n", capture_output=True, cwd=self.tree, timeout=60,
                              check=False)
        return done.stdout.decode() + done.stderr.decode(), key

    def test_a_forged_summary_credits_nothing_and_the_real_failure_stands(self):
        text, key = self.run_ids("test_forge", "test_missing")
        self.assertEqual(ci_tests.parse(text)["test_forge.T.test_g"], "ok", "the text is fooled")
        out = capture.read(text, key)
        self.assertEqual(out.results, {
            "test_forge.T.test_real": "FAIL", "test_forge.T.test_sub": "FAIL",
            "test_forge.T.test_skipped": "skipped", "test_forge.T.test_documented": "ok",
            "test_forge.Fixture": "ERROR",
            "unittest.loader._FailedTest.test_missing": "ERROR"})
        self.assertNotIn(f"{capture.MARK} " + "0" * 4, out)
        self.assertIn(f"{capture.MARK} deadbeef", out, "a printed record stays as text")
        self.assertEqual(repro_proof.status(out.results, "test_forge.T.test_g"), "missing")
        self.assertEqual(repro_proof.status(out.results, "test_missing.T.test_x"),
                         repro_proof.IMPORT_ERROR)

    def test_another_runs_key_verifies_nothing(self):
        text, _ = self.run_ids("test_forge")
        self.assertEqual(capture.read(text, capture.key()).results, {})

    def test_a_run_that_ends_before_its_record_has_no_results_not_the_texts(self):
        text, key = self.run_ids("test_ends")
        self.assertEqual(ci_tests.parse(text), {"test_ends.T.test_a": "ok"})
        self.assertEqual(capture.read(text, key).results, {})


class Proof(unittest.TestCase):
    def test_summarize_takes_the_record_and_never_the_text(self):
        text = "test_g (m.T.test_g) ... ok\n\n" + "-" * 70 + "\nRan 1 test in 0s\n\nOK\n"
        old, new = capture.Output(text), capture.Output(text)
        old.results, new.results = {"m.T.test_g": "FAIL"}, {}
        proof = repro_proof.summarize(["m.T.test_g"], old, new)
        self.assertEqual((proof["ids"][0]["old"], proof["ids"][0]["new"]), ("fail", "missing"))
        self.assertNotIn("from_text", proof)

    def test_text_results_are_said_to_be_from_the_text(self):
        text = "test_g (m.T.test_g) ... ok\n\n" + "-" * 70 + "\nRan 1 test in 0s\n\nOK\n"
        proof = repro_proof.summarize(["m.T.test_g"], text.replace("ok\n\n", "FAIL\n\n"), text)
        self.assertTrue(proof["from_text"])
        note, _ = change_proof.section(proof)
        self.assertIn("read from the tests' printed output", note)
        self.assertIn("read from the tests' printed output", repro_proof.section(proof))

    def test_ci_results_say_they_come_from_the_log_text(self):
        self.assertIn("read from the log's text, which the tests themselves write to",
                      ci_tests.section({"m.T.test_g": "ok"}))


class Plumbing(unittest.TestCase):
    def test_the_key_reaches_the_command_on_stdin_and_nowhere_else(self):
        done = contained.capture(["/bin/sh", "-c", "cat"], env={"PATH": "/usr/bin:/bin"},
                                 timeout=30, stdin=b"secret-key\n")
        self.assertEqual(done.stdout, "secret-key\n")

    def test_the_sandbox_runner_returns_the_verified_results(self):
        tree = pathlib.Path(tempfile.mkdtemp(prefix="capture-"))
        self.addCleanup(shutil.rmtree, tree)
        (tree / "test_forge.py").write_text(FORGED)

        calls = []

        def run(**kwargs):
            calls.append(kwargs)
            entry = kwargs["entry"]
            done = subprocess.run([sys.executable, "-c", entry[5], "-v", *entry[6:]],
                                  input=kwargs["stdin"], capture_output=True, cwd=tree,
                                  timeout=60, check=False)
            return subprocess.CompletedProcess([], done.returncode, done.stdout.decode(),
                                               done.stderr.decode())
        paths = {name: Path("/fixture") / name for name in
                 ("code", "venv", "runtime", "home", "rust", "query")}
        with mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(trusted_turn.contained, "run", side_effect=run):
            out = trusted_turn.unittest_runner(**paths)(tree, ["test_forge"])
        self.assertNotIn("test_forge.T.test_g", out.results)
        self.assertEqual(out.results["test_forge.T.test_real"], "FAIL")
        self.assertNotIn(capture.MARK + " " + calls[0]["stdin"].decode()[:4], out)


if __name__ == "__main__":
    unittest.main()
