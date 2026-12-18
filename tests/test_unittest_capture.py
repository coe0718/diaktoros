"""A change proof's per-test results come from unittest's result object, not its text (#2865).

The runner runs in a real interpreter here (the sandbox adds nothing it relies on), with the
issue's own forgery: a test prints a complete, consistent summary of a run, then fails.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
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
from diaktoros import main_check, main_flake, observer
import test_repro_proof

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


OLD_CODE = "def value():\n    return 1\n"
NEW_CODE = "def value():\n    return 2\n"
WIDGET_TEST = ("import unittest\nimport widget\n\n\nclass Case(unittest.TestCase):\n"
               "    def test_value(self):\n        self.assertEqual(widget.value(), 2)\n")
ALL_PASS = ("test_value (tests.test_it.Case.test_value) ... ok\n\n" + "-" * 70
            + "\nRan 1 test in 0s\n\nOK\n")


def signed_run(tree, ids, pythonpath="."):
    """The sandbox runner's protocol, run locally: the key on stdin, the record read back."""
    key = capture.key()
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    done = subprocess.run([sys.executable, "-c", capture.RUNNER, "-v", *ids], cwd=tree,
                          input=key + b"\n", capture_output=True, timeout=60, check=False,
                          env={**env, "PYTHONPATH": pythonpath})
    return capture.read(done.stdout.decode() + done.stderr.decode(), key)


def forged_text(tree, ids, pythonpath="."):
    """A real signed run whose text a test overwrote with an all-pass transcript."""
    out = signed_run(tree, ids, pythonpath)
    fake = capture.Output(ALL_PASS)
    fake.results = out.results
    return fake


def text_run(tree, ids, pythonpath="."):
    """The macOS backend's kind of run: plain text, no record."""
    return str(signed_run(tree, ids, pythonpath))


class Hunks(unittest.TestCase):
    """#2865 review, F2 and F4: the hunk check, named or not, judges by the signed record."""
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="capture-hunks-"))
        self.addCleanup(shutil.rmtree, self.base)
        (self.base / "tests").mkdir()
        (self.base / "tests" / "__init__.py").write_text("")
        (self.base / "widget.py").write_text(OLD_CODE)

    def fix(self):
        return test_repro_proof.manifest({"widget.py": NEW_CODE, "tests/test_it.py": WIDGET_TEST})

    def test_hunk_guard_counts_a_revert_the_record_fails_though_the_text_passes(self):
        new = Path(tempfile.mkdtemp(prefix="capture-new-"))
        self.addCleanup(shutil.rmtree, new)
        shutil.copytree(self.base, new, dirs_exist_ok=True)
        repro_proof.apply_manifest(new, self.fix(), only_tests=False)
        ids = ["tests.test_it"]
        rows = repro_proof.hunk_guard(self.base, new, ids, ".", forged_text(new, ids), forged_text)
        self.assertEqual([(r["path"], r["status"]) for r in rows],
                         [("widget.py", repro_proof.GUARDED)])

    def test_the_unnamed_hunk_check_reads_the_record_and_says_nothing_of_text(self):
        proof = repro_proof.prove(self.base, self.fix(), [], forged_text)
        self.assertEqual(proof["hunk_tests"], ["tests.test_it"])
        self.assertEqual([r["status"] for r in proof["hunks"]], [repro_proof.GUARDED])
        self.assertNotIn("from_text", proof)

    def test_an_unnamed_hunk_check_read_from_text_says_so(self):
        proof = repro_proof.prove(self.base, self.fix(), [], text_run)
        self.assertEqual([r["status"] for r in proof["hunks"]], [repro_proof.GUARDED])
        self.assertTrue(proof["from_text"])
        self.assertIn("read from the tests' printed output", repro_proof.section(proof))


    def test_the_first_pass_check_reads_the_record_not_a_forged_all_pass(self):
        # Round 2: the fix's own run gates the hunk check. Its record says FAIL; its text, a
        # forged all-pass. Read from the text the hunk would be "guarded" by a failing test.
        new = Path(tempfile.mkdtemp(prefix="capture-new-"))
        self.addCleanup(shutil.rmtree, new)
        shutil.copytree(self.base, new, dirs_exist_ok=True)
        repro_proof.apply_manifest(new, self.fix(), only_tests=False)
        first = capture.Output(ALL_PASS)
        first.results = {"tests.test_it.Case.test_value": "FAIL"}
        rows = repro_proof.hunk_guard(self.base, new, ["tests.test_it"], ".", first, forged_text)
        self.assertEqual(rows, [])

    def assert_unread(self, proof):
        self.assertTrue(proof["hunk_unread"])
        self.assertEqual((proof["hunks"], proof["hunk_tests"]), ([], ["tests.test_it"]))
        self.assertNotIn("hunk_no_tests", proof)
        said = repro_proof.section(proof)
        self.assertIn("no results could be read", said)
        for wrong in ("hold no unittest test", "guarded", "nothing ran against the original head "
                      "or against the fix"):
            self.assertNotIn(wrong, said)

    def test_an_unnamed_run_that_leaves_no_record_is_unknown_not_testless(self):
        # Round 2, F2: a run with no verified record (it ended early) said the changed module
        # held no test and listed every hunk unguarded.
        def no_record(tree, ids, pythonpath="."):
            out = capture.Output(ALL_PASS)
            out.results = {}
            return out
        proof = repro_proof.prove(self.base, self.fix(), [], no_record)
        self.assert_unread(proof)
        self.assertNotIn("from_text", proof)

    def test_an_unnamed_text_run_with_nothing_readable_is_unknown_and_marked(self):
        proof = repro_proof.prove(self.base, self.fix(), [], lambda *a, **k: "Killed\n")
        self.assert_unread(proof)
        self.assertTrue(proof["from_text"])
        self.assertIn("read from the tests' printed output", repro_proof.section(proof))


class Legacy(unittest.TestCase):
    """Round 2, F6: reproduction proofs recorded before this change read the text, unmarked."""
    OLD = {"overall": repro_proof.PROVEN, "ids": [
        {"id": "m.T.test_g", "old": "fail", "new": "ok", "verdict": "fail_then_pass"}]}

    def test_a_proof_recorded_before_signing_says_its_results_came_from_text(self):
        self.assertTrue(repro_proof.legacy(self.OLD))
        self.assertIn("recorded before results were signed", repro_proof.section(self.OLD))
        signed = {**self.OLD, "scope": repro_proof.SCOPE}
        self.assertFalse(repro_proof.legacy(signed))
        self.assertNotIn("printed output", repro_proof.section(signed))

    def test_a_new_proof_carries_the_scope(self):
        tree = Path(tempfile.mkdtemp(prefix="capture-legacy-"))
        self.addCleanup(shutil.rmtree, tree)
        fix = test_repro_proof.manifest({"widget.py": NEW_CODE})
        for ids in ([], ["tests.test_it.Case.test_value"]):     # none named, and named
            with self.subTest(ids=ids):
                self.assertEqual(repro_proof.prove(tree, fix, ids, signed_run)["scope"],
                                 repro_proof.SCOPE)

    def test_a_legacy_named_proof_never_stands_in_for_a_change_proof(self):
        scope = mock.Mock(repo="o/r", number=7, head="h" * 40)
        for proof, covers in ((self.OLD, False), ({**self.OLD, "scope": repro_proof.SCOPE}, True)):
            sup = mock.Mock()
            sup.repro_proof_for_pr.return_value = (proof, "h" * 40)
            with self.subTest(covers=covers):
                self.assertIs(change_proof._named_repro_covers(sup, scope), covers)

    # Round 3, F6: the record main's unnamed path wrote when its text run read no result at all
    # (the run printed only "Killed"), byte for byte: every changed test file stored as holding
    # no unittest test, every source hunk unguarded, and no scope.
    UNREAD_OLD = {"overall": repro_proof.NONE_NAMED, "ids": [], "hunk_no_tests": ["test_it"],
                  "hunks": [{"path": "widget.py", "lines": "lines 2-2",
                             "status": repro_proof.UNGUARDED, "why": "no test named or changed"}],
                  "hunk_why": "the fix names no reproduction test and changes no test file with a "
                              "test in it, so nothing ran"}

    def test_a_legacy_unnamed_run_that_read_nothing_is_unknown_not_unguarded(self):
        self.assertTrue(repro_proof.legacy(self.UNREAD_OLD))
        text = repro_proof.section(self.UNREAD_OLD)
        self.assertIn("recorded before results were signed", text)
        self.assertIn("no results could be read from that run, so no hunk was checked", text)
        self.assertIn(repro_proof.LEGACY_UNREAD, text)
        self.assertNotIn("unguarded", text)
        self.assertNotIn("hold no unittest test", text)
        self.assertNotIn("so nothing ran\n", text)
        # The same shape signed is a run whose verified results named no test there: it stands.
        signed = repro_proof.section({**self.UNREAD_OLD, "scope": repro_proof.SCOPE})
        self.assertIn("hold no unittest test", signed)
        self.assertIn("0 guarded, 1 unguarded", signed)


class Records(unittest.TestCase):
    def test_a_record_whose_signature_is_not_hex_is_skipped_not_raised(self):
        # #2865 review, F5: compare_digest raises TypeError on non-ASCII text.
        key = capture.key()
        body = '{"m.T.test_g": "ok"}'
        for sign in ("é" * 64, "g" * 64, "0" * 63, "ＡＢ"):
            with self.subTest(sign=sign):
                out = capture.read(f"x\n{capture.MARK} {sign} {body}\n", key)
                self.assertEqual(out.results, {})

    def test_a_flake_notice_says_its_results_came_from_the_log_text(self):
        # #2865 review, F3.
        words = main_flake.flaked_outcome({"tests": ["m.T.test_g"], "why": "timed out"})
        self.assertIn("read from the jobs' log text, which the tests write to", words)

    def test_a_flake_notice_keeps_its_whole_caveat_inside_the_bound_it_is_sent_in(self):
        # Round 3, F7: main_check._green cuts the notice at OUTCOME_MAX, and long test names
        # pushed the caveat past it. The names give way instead.
        head = "h" * 40
        names = [f"tests.test_a_rather_long_module_{i}.SomeTestCase.test_a_long_descriptive_name"
                 for i in range(10)]
        for tests, shown in ((names, names[0]), (["x" * 900], "1 test(s)"), ([], "the failed jobs")):
            st = mock.MagicMock()
            st.kv_get.return_value = {}
            with self.subTest(count=len(tests)), mock.patch.object(observer, "notify") as notify:
                main_check._green({}, st, "p", {"rerun": {"head": head, "why": "timed out",
                                                          "tests": tests}}, head)
                sent = notify.call_args.kwargs["outcome"]
                self.assertTrue(sent.endswith(main_flake.LOG_TEXT), sent)
                self.assertLessEqual(len(sent), main_check.OUTCOME_MAX)
                self.assertIn(shown, sent)
        self.assertRegex(main_flake.flaked_outcome({"tests": names}), r" and \d+ more \(flake\)")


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
