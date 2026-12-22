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

    def test_the_weights_split_the_measured_costs_evenly(self):
        # What each module of 2 s or more took on CI's runners (the mean of the 12 unit jobs of two
        # runs on #3357), measured apart from the weights. With weights that no longer say what
        # modules cost, the longest shard ran into its job's time limit (#3248). After refreshing
        # the weights, refresh this file from a run that used them.
        loads = self.measured()
        self.assertLess(max(loads), 1.1 * sum(loads) / len(loads), loads)

    @staticmethod
    def measured() -> list[float]:
        """Each shard's measured seconds."""
        costs = json.loads((shard.TESTS / "fixtures" / "shard_costs.json").read_text())
        return [sum(costs.get(name, 0) for name in part) for part in shard.shards(3)]

    def test_the_unit_jobs_limits_have_room_for_every_pass(self):
        # The weekly run does each shard twice in one job. Under a 20-minute job limit, five of
        # its six jobs were cancelled on 12-21 and all six on 12-15 (#3357 review). Half as much
        # again as the mean is what a slow runner has taken.
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        job = text.split("\n  unit:\n", 1)[1].split("\n  plugin-guard:\n", 1)[0]
        whole = int(re.search(r"\n    timeout-minutes: (\d+)\n", job)[1])
        passes = [re.search(r"\n        timeout-minutes: (\d+)\n", step)
                  for step in job.split("\n      - ") if "run: python tests/shard.py" in step]
        self.assertEqual(len(passes), 2)
        self.assertTrue(all(passes), "a pass with no limit of its own")
        for limit in passes:
            self.assertGreater(int(limit[1]) * 60, 1.5 * max(self.measured()))
        self.assertGreater(whole, sum(int(limit[1]) for limit in passes))     # and the setup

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
        """The ``run:`` of every unit-job step named "Boundary tests…", in whatever form it has:
        the execution test below must see the old command as well as the new one."""
        lines = (ROOT / ".github" / "workflows" / "ci.yml").read_text().split("\n")
        found = []
        for i, line in enumerate(lines):
            if not re.match(r" +- name: Boundary tests", line):
                continue
            for after in lines[i + 1:]:
                if re.match(r" +- ", after):
                    break
                if one := re.match(r" +run: (\S.*)$", after):
                    found.append(one.group(1).strip())
        return found

    def test_both_workflow_steps_run_the_checked_selection(self):
        self.assertEqual(self.workflow_commands(), [
            "python tests/shard.py 3 ${{ matrix.shard }} --run -v",
            "python tests/shard.py 3 ${{ matrix.shard }} --run"])
        self.assertNotIn("shard.py 3 ${{ matrix.shard }})",
                         (ROOT / ".github" / "workflows" / "ci.yml").read_text())

    # Appended to the copied shard.py: the selector writes the shard's first module, then fails.
    PARTIAL = (
        "_real_shards = shards\n"
        "def shards(count):\n"
        "    print(_real_shards(count)[0][0], flush=True)\n"
        "    raise RuntimeError('selector failed after partial output')\n\n")

    def execute(self, command: str, tree: Path, *, partial: bool = False):
        import subprocess
        import sys
        tests = tree / "tests"
        tests.mkdir(exist_ok=True)
        source = (ROOT / "tests" / "shard.py").read_text()
        if partial:
            marker = 'if __name__ == "__main__":'
            self.assertIn(marker, source)
            source = source.replace(marker, self.PARTIAL + marker, 1)
        (tests / "shard.py").write_text(source)
        (tests / "leakguard.py").write_text(
            "import sys, pathlib\n"
            "pathlib.Path(__file__).with_name('ran').write_text(' '.join(sys.argv[1:]))\n")
        (tests / "ran").unlink(missing_ok=True)
        line = command.replace("${{ matrix.shard }}", "1").replace("python ", f"{sys.executable} ")
        done = subprocess.run(["bash", "-e", "-c", line], cwd=tree, capture_output=True,
                              text=True, timeout=60)
        ran = (tests / "ran").read_text().split() if (tests / "ran").exists() else None
        return done, ran

    def test_the_workflow_commands_executed_fail_on_a_bad_selection_and_run_a_full_one(self):
        # Both steps' own commands, run by bash -e as the runner does, beside a stub leakguard
        # that records what it was asked to run. The old `leakguard $(shard.py …)` form fails
        # here: bash ignores the selector's status and the stub runs.
        commands = self.workflow_commands()
        self.assertEqual(len(commands), 2, commands)
        for command in commands:
            with self.subTest(command=command), tempfile.TemporaryDirectory() as tmp:
                tree = Path(tmp)
                done, ran = self.execute(command, tree)
                self.assertNotEqual(done.returncode, 0, "an empty shard passed")
                self.assertIsNone(ran, "an empty shard ran leakguard")
                for name in ("test_a", "test_b", "test_c", "test_d"):
                    (tree / "tests" / f"{name}.py").write_text("")
                done, ran = self.execute(command, tree, partial=True)
                self.assertIn("test_", done.stdout + done.stderr)   # it did write part of a shard
                self.assertNotEqual(done.returncode, 0, "a failed selection passed")
                self.assertIsNone(ran, f"a failed selection ran leakguard with {ran}")
                done, ran = self.execute(command, tree)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(ran and all(n.startswith("test_") or n == "-v" for n in ran), ran)


if __name__ == "__main__":
    unittest.main()
