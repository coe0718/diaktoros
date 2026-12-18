"""The CI shards (#850) run every test module exactly once: none dropped, none run twice."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import shard


class Shards(unittest.TestCase):
    def test_every_module_is_in_exactly_one_shard(self):
        discovered = set(shard.modules())
        self.assertIn("test_shard", discovered)
        for count in (1, 2, 3, 4):
            with self.subTest(count=count):
                split = shard.shards(count)
                flat = [name for part in split for name in part]
                self.assertEqual(len(flat), len(set(flat)), "a module is in two shards")
                self.assertEqual(set(flat), discovered, "a module is in no shard")

    def test_a_new_file_without_a_weight_still_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            weights = Path(tmp) / "shard_weights.json"
            weights.write_text(json.dumps({"test_a": 9, "test_b": 1}))
            with mock.patch.object(shard, "modules",
                                   return_value=["test_a", "test_b", "test_new"]), \
                 mock.patch.object(shard, "WEIGHTS", weights):
                split = shard.shards(2)
        self.assertEqual(sorted(n for part in split for n in part), ["test_a", "test_b", "test_new"])

    def test_the_split_is_balanced_and_stable(self):
        with mock.patch.object(shard, "weights",
                               return_value={"test_a": 8, "test_b": 5, "test_c": 4, "test_d": 3}):
            self.assertEqual(shard.shards(2), [["test_a", "test_d"], ["test_b", "test_c"]])

    def test_the_cli_refuses_a_shard_out_of_range(self):
        self.assertEqual(shard.main(["3", "4"]), 2)
        self.assertEqual(shard.main(["3", "0"]), 2)


class Verticals(unittest.TestCase):
    """The verticals job runs in parts (#850): each vertical module is in exactly one part."""

    def parts(self):
        text = (shard.TESTS.parent / ".github" / "workflows" / "ci.yml").read_text()
        job = text.split("\n  verticals:\n", 1)[1].split("\n  # ", 1)[0]
        return [block.split() for block in re.findall(r"modules: >-\n((?:\s{14}\S+\n)+)", job)]

    def test_every_vertical_module_runs_in_exactly_one_part(self):
        parts = self.parts()
        self.assertGreaterEqual(len(parts), 2)
        listed = [name for part in parts for name in part]
        self.assertEqual(len(listed), len(set(listed)), "a module is in two parts")
        files = {f"tests.{p.stem}" for p in shard.TESTS.glob("test_*_vertical.py")}
        self.assertTrue(files)
        self.assertLessEqual(files, set(listed), "a *_vertical module is in no part")


ROOT = Path(__file__).resolve().parents[1]


class Run(unittest.TestCase):
    """#2690 review: the CI step runs a shard through ``shard.py --run``, which checks the
    selection itself; a shell pipeline lost the selector's exit status and let a blank line pass."""
    def run_shard(self, selected):
        with mock.patch.object(shard, "shards", **selected), \
                mock.patch.object(shard.subprocess, "call", return_value=7) as call:
            code = shard.main(["3", "2", "--run", "-v"])
        return code, call

    def test_a_shard_is_run_through_leakguard_and_its_status_is_the_steps(self):
        code, call = self.run_shard({"return_value": [["test_a"], ["test_b", "test_c"], []]})
        self.assertEqual(code, 7)
        (args,), _ = call.call_args
        self.assertEqual(args[1:], [str(shard.TESTS / "leakguard.py"), "-v", "test_b", "test_c"])

    def test_a_selection_that_fails_runs_nothing_and_fails(self):
        code, call = self.run_shard({"side_effect": OSError("weights unreadable")})
        self.assertEqual(code, 2)
        call.assert_not_called()

    def test_an_empty_shard_or_a_blank_name_runs_nothing_and_fails(self):
        for chosen in ([], [""], ["test_a", " "], ["test_a\nrm"]):
            with self.subTest(chosen=chosen):
                code, call = self.run_shard({"return_value": [["test_x"], chosen, ["test_y"]]})
                self.assertEqual(code, 1)
                call.assert_not_called()

    def workflow_commands(self) -> list[str]:
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        return re.findall(r"^ +run: (python tests/shard\.py .*)$", text, re.M)

    def test_both_workflow_steps_run_the_checked_selection(self):
        self.assertEqual(self.workflow_commands(), [
            "python tests/shard.py 3 ${{ matrix.shard }} --run -v",
            "python tests/shard.py 3 ${{ matrix.shard }} --run"])
        self.assertNotIn("shard.py 3 ${{ matrix.shard }})",
                         (ROOT / ".github" / "workflows" / "ci.yml").read_text())

    def test_the_workflow_commands_executed_fail_on_an_empty_shard_and_run_a_full_one(self):
        # The steps' own commands, run by bash as the runner does, against a copy of shard.py
        # beside a stub leakguard that records what it was asked to run.
        import shutil
        import subprocess
        import sys
        for command in self.workflow_commands():
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                tests = Path(tmp) / "tests"
                tests.mkdir()
                shutil.copy(ROOT / "tests" / "shard.py", tests / "shard.py")
                (tests / "leakguard.py").write_text(
                    "import sys, pathlib\n"
                    "pathlib.Path(__file__).with_name('ran').write_text(' '.join(sys.argv[1:]))\n")
                line = command.replace("${{ matrix.shard }}", "1").replace("python ", f"{sys.executable} ", 1)
                done = subprocess.run(["bash", "-e", "-c", line], cwd=tmp, capture_output=True,
                                      text=True, timeout=60)
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("has no modules", done.stderr)
                self.assertFalse((tests / "ran").exists())
                for name in ("test_a", "test_b", "test_c"):
                    (tests / f"{name}.py").write_text("")
                done = subprocess.run(["bash", "-e", "-c", line], cwd=tmp, capture_output=True,
                                      text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                ran = (tests / "ran").read_text().split()
                self.assertTrue(ran and all(n.startswith("test_") or n == "-v" for n in ran), ran)


if __name__ == "__main__":
    unittest.main()
