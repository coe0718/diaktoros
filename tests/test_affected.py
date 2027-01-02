"""tools/affected_tests.py (``python3 tests/affected.py``): the tests that depend on a change, for a fixer turn (#362).

Each case is one of this week's red CIs: the change, and the test elsewhere that broke.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
# The selector itself, from tools/ (#1973): the host's base proof copies tests/ from the head, so
# a test of a selector under tests/ would test the head's selector on the base too.
sys.path.insert(0, str(ROOT / "tools"))
import affected_tests as affected  # noqa: E402


class Select(unittest.TestCase):
    def test_this_weeks_red_cis_are_picked_before_the_harness(self):
        """Each change, and the module elsewhere it broke."""
        for change, broken in (("diaktoros/review_receipt.py", "test_attribution"),   # #358
                               ("diaktoros/config/__init__.py", "test_setup"),       # #335
                               ("diaktoros/config/__init__.py", "test_triage_cli"),  # #335
                               ("scripts/gate_reviewer.py", "test_gate_shims"),        # #356
                               ("scripts/watchdog.py", "test_merged_tree_blockers"),   # #378
                               ("scripts/watchdog.py", "test_route_self_heal")):       # #378
            with self.subTest(change=change):
                order = affected.select([change])
                self.assertIn(broken, order)
                self.assertEqual(order[0], "test_home_guard")                          # #336/#337
                self.assertIn("run_tests", order)                                      # #343

    def test_direct_dependents_then_the_harness_then_the_rest(self):
        order = affected.select(["diaktoros/review_receipt.py"])
        harness = order.index("run_tests")
        self.assertLess(order.index("test_review_receipt"), harness)
        self.assertLess(order.index("test_attribution"), harness)
        self.assertGreater(len(order), harness + 1)            # transitive layers follow

    def test_a_test_only_change_runs_that_test_and_the_guard(self):
        self.assertEqual(affected.select(["tests/test_stats.py"]), ["test_stats", "test_home_guard"])
        self.assertEqual(affected.select(["./tests/test_stats.py", ""]),
                         ["test_stats", "test_home_guard"])

    def test_docs_helpers_and_unknown_paths(self):
        self.assertEqual(affected.select(["docs/commands.md"]),
                         ["test_home_guard", "test_commands_doc", "run_tests"])
        helper = affected.select(["tests/_ci_green.py"])
        self.assertIn("test_broker_ipc", helper)
        self.assertNotIn("test_stats", helper)
        self.assertEqual(affected.select(["LICENSE"]), ["test_home_guard"])

    def test_shared_release_fixture_consumers_run_before_the_harness(self):
        order = affected.select(["tests/release_fixture.py"])
        self.assertEqual(order[0], "test_home_guard")
        self.assertIn("run_tests", order)
        for consumer in ("test_release_command", "test_release_marks", "test_release_notes",
                         "test_release_range"):
            self.assertIn(consumer, order[:order.index("run_tests")])
        self.assertNotIn("test_stats", order)

    def test_imported_helpers_need_no_prefix_and_consumers_run_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tests = pathlib.Path(tmp)
            (tests / "test_a.py").write_text("import fixture as fx\nfrom _helper import build\n")
            (tests / "test_b.py").write_text("from fixture import sample as data\n")
            (tests / "test_c.py").write_text("import fixtures\n")
            with mock.patch.object(affected, "TESTS", tests):
                self.assertEqual(affected.select(["tests/fixture.py"]),
                                 ["test_home_guard", "test_a", "test_b", "run_tests"])
                self.assertEqual(affected.select(["tests/_helper.py"]),
                                 ["test_home_guard", "test_a", "run_tests"])
                self.assertEqual(affected.select(["tests/test_b.py", "tests/_helper.py",
                                                  "tests/fixture.py"]),
                                 ["test_b", "test_home_guard", "test_a", "run_tests"])
                self.assertEqual(affected.select(["tests/unused.py"]), ["test_home_guard"])

    def test_a_tools_module_runs_the_tests_that_import_it_1973(self):
        # The JS comment stripper moved out of tests/ (#1973): a change to it alone still runs
        # the guards and regression tests in test_desktop, which import it by name.
        selected = affected.select(["tools/js_strip.py"])
        self.assertIn("test_desktop", selected)
        self.assertNotIn("test_stats", selected)
        self.assertEqual(selected[-1], "run_tests")

    def test_a_base_proof_tests_the_base_selector_1973(self):
        # The selector lives off the test paths, so the host's base-failure proof
        # (change_proof.apply_tests) runs these tests against the base's selector. It fails if
        # the selector goes back under tests/, where it was (tests/affected.py).
        import _base_proof
        _base_proof.assert_taken_from_the_base(self, affected.__file__)

    def test_the_command_is_still_tests_affected_py(self):
        # The fixer_check and docs run `python3 tests/affected.py`: it stays the entry point.
        done = subprocess.run([sys.executable, str(ROOT / "tests" / "affected.py"),
                               "tools/js_strip.py"], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), affected.select(["tools/js_strip.py"]))

    def test_a_package_is_one_module(self):
        # #676: config is a package. A file in it maps to the package, its files' `from ..`
        # imports are its own, and a test that imports it (or a submodule) depends on it.
        for change in ("diaktoros/config/__init__.py", "diaktoros/config/anything.py"):
            with self.subTest(change=change):
                order = affected.select([change])
                self.assertIn("test_setup", order)
                self.assertNotIn("__init__", order)
        self.assertIn("config", affected.dependents({"envnames"})[1])   # `from .. import envnames`
        self.assertIn("cli", affected.dependents({"config"})[1])        # importers of the package
        self.assertIn("config", affected._test_mentions_text("from diaktoros.config import x\n"))

    def test_patch_target_alone_selects_a_direct_dependent(self):
        with tempfile.TemporaryDirectory() as tmp:
            tests = pathlib.Path(tmp)
            (tests / "test_a.py").write_text("mock.patch('diaktoros.gh.issue_comments_read')\n")
            (tests / "test_b.py").write_text("mock.patch('other_diaktoros.gh.issue_comments_read')\n")
            (tests / "test_c.py").write_text("# See diaktoros.gh.issue_comments_read for context.\n")
            (tests / "test_d.py").write_text('patch("diaktoros.gh.pr")\n')
            with mock.patch.multiple(affected, TESTS=tests, PACKAGE=tests / "diaktoros",
                                     SCRIPTS=tests / "scripts"):
                self.assertEqual(affected.select(["diaktoros/gh.py"]),
                                 ["test_home_guard", "test_a", "test_d", "run_tests"])

    def test_patch_targets_and_imports_in_one_file_3232(self):
        text = ("from diaktoros import stats as s\n"
                "patch('diaktoros.cli.operations._ledger_path')\n"
                'mock.patch("diaktoros.gh.issue_comments_read")\n'
                "# See diaktoros.broker for context.\n")
        self.assertEqual(affected._test_mentions_text(text), {"stats", "cli", "gh"})

    def test_a_comment_after_an_imported_name_is_not_part_of_it_1662(self):
        # Every test import after a sys.path insert carries the E402 ``noqa`` marker; a name kept with its
        # comment matched no module, so no test depended on what it imported.
        mentions = affected._test_mentions_text
        self.assertEqual(mentions("from diaktoros import watch_stacked  # noqa: E402\n"),
                         {"watch_stacked"})
        self.assertEqual(mentions("from diaktoros import (a,  # why\n    b as c)  # noqa\n"),
                         {"a", "b"})
        self.assertEqual(mentions("from diaktoros import (\n    a,  # why\n    b,\n)\n"),
                         {"a", "b"})
        # #2882: a parenthesis in that comment does not close the import.
        self.assertEqual(mentions("from diaktoros import (\n    a,  # (legacy)\n    b,\n)\n"),
                         {"a", "b"})

    def test_a_module_a_gate_script_imports_runs_the_tests_that_load_the_script_1662(self):
        # watch_stacked and watch_conflicts moved out of scripts/watchdog.py (#1517). A change to
        # either still runs, before the harness, a test that imports it with the E402 ``noqa`` marker
        # (test_turn_budget) and the tests that load watchdog.py and are about it; the other
        # tests that load watchdog.py (every sweep test does) follow the harness.
        for change, broken in (("diaktoros/watch_stacked.py", "test_turn_budget"),
                               ("diaktoros/watch_stacked.py", "test_stacked_reconciliation"),
                               ("diaktoros/watch_conflicts.py", "test_conflict_turn"),
                               ("diaktoros/watch_conflicts.py", "test_conflict_speed")):
            with self.subTest(change=change, broken=broken):
                order = affected.select([change])
                self.assertLess(order.index(broken), order.index("run_tests"))
        order = affected.select(["diaktoros/watch_conflicts.py"])
        self.assertGreater(order.index("test_stall_head_moved"), order.index("run_tests"))

    def test_a_module_that_does_not_parse_still_selects_its_tests_1662(self):
        # #1662 review: ranking the tests that load a gate script parses the changed module. A
        # syntax error there (the code being fixed) must not crash the selection, so the tests
        # that import it still run and report it.
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for part in ("diaktoros", "tests", "scripts"):
                (root / part).mkdir()
            (root / "diaktoros" / "example.py").write_text("def broken(:\n")
            (root / "tests" / "test_example.py").write_text("from diaktoros import example\n")
            (root / "scripts" / "gate.py").write_text("from diaktoros import example\n")
            (root / "tests" / "test_sweep.py").write_text("import gate\n")
            with mock.patch.multiple(affected, PACKAGE=root / "diaktoros", TESTS=root / "tests",
                                     SCRIPTS=root / "scripts"):
                order = affected.select(["diaktoros/example.py"])
        self.assertEqual(order[:2], ["test_home_guard", "test_example"])
        self.assertIn("test_sweep", order)

    def test_the_default_budget_reaches_them_and_the_harness_1662(self):
        # #1662 review: the tests that only load watchdog.py came first, alphabetically mixed
        # with the direct ones, and a 360 s budget ran out before test_turn_budget,
        # test_stacked_reconciliation or the harness. The ruling on #2879: a module whose public
        # names are common words (conflict_scan's ``run``, ``path``) put ~60 sweep tests ahead of
        # its own importers and the harness; a bare name no longer counts.
        # So what runs ahead of the harness names the changed module, or shares a word with it in
        # its own name. How many such tests a module has is no fault (#3928 added one): the clock
        # runs at the 8 s a module that run averaged at most, not at a guess with no room left.
        for change, wanted in (("diaktoros/watch_stacked.py",
                                ("test_turn_budget", "test_stacked_reconciliation")),
                               ("diaktoros/watch_conflicts.py", ("test_conflict_turn",)),
                               ("diaktoros/conflict_scan.py", ("test_conflict_speed",)),
                               ("diaktoros/ci_event.py", ("test_ci_event",)),
                               ("diaktoros/envnames.py", ("test_wire_names",))):
            order = affected.select([change])
            module = pathlib.Path(change).stem
            words = {word.rstrip("s") for word in module.split("_")} - {"watch"}
            strays = [name for name in order[1:order.index("run_tests")]
                      if module not in (ROOT / "tests" / f"{name}.py").read_text()
                      and not words & {word.rstrip("s") for word in name.split("_")}]
            with self.subTest(change=change, ahead="of the harness"):
                self.assertEqual(strays, [])
            clock = iter(range(0, 8 * (len(order) + 2), 8))
            done = [subprocess.CompletedProcess([], 0, "", "")] * len(order)
            with self.subTest(change=change), redirect_stdout(io.StringIO()), \
                    mock.patch.object(affected.subprocess, "run", side_effect=done) as run:
                affected.run(order, 360, clock=lambda *, clock=clock: next(clock))
                ran = [c.args[0][-1] for c in run.call_args_list]
                for name in wanted:
                    self.assertIn(f"{name}.py", ran)
                self.assertTrue(any(arg.endswith("run_tests.py") for arg in ran))

    def test_relative_imports_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            module = pathlib.Path(tmp) / "m.py"
            module.write_text("from . import ci, gh\nfrom .config import x\n"
                              "from diaktoros import stats\nimport diaktoros.broker\n")
            self.assertEqual(affected._module_imports(module),
                             {"ci", "gh", "config", "stats", "broker"})


class Run(unittest.TestCase):
    def run_with(self, order, codes, budget, ticks):
        clock = iter(ticks)
        with mock.patch.object(affected.subprocess, "run",
                               side_effect=[subprocess.CompletedProcess([], c, "out", "err")
                                            for c in codes]) as run, \
             redirect_stdout(io.StringIO()) as out:
            rc = affected.run(order, budget, clock=lambda: next(clock))
        return rc, out.getvalue(), run

    def test_stops_starting_modules_past_the_budget_and_names_them(self):
        rc, out, run = self.run_with(["test_a", "run_tests", "test_b"], [0, 0], 100,
                                     [0, 0, 50, 150])
        self.assertEqual(rc, 0)
        self.assertEqual(run.call_count, 2)
        self.assertIn("not run (past the 100 s budget; CI runs them): test_b", out)
        harness = run.call_args_list[1].args[0]
        self.assertTrue(harness[-1].endswith("run_tests.py"))

    def test_a_failure_fails_the_check_and_shows_its_output(self):
        rc, out, _ = self.run_with(["test_a", "test_b"], [1, 0], 100, [0, 0, 1, 2])
        self.assertEqual(rc, 1)
        self.assertIn("FAILED test_a", out)
        self.assertIn("outerr", out)

    def test_runs_like_ci_from_the_root_and_an_empty_module_is_no_failure(self):
        """Live (#400 merge): run from tests/, a subprocess `python -m diaktoros…` failed; and
        unittest's exit 5 (no tests in the module) was counted as a failure."""
        rc, out, run = self.run_with(["test_a", "test_b"], [0, 5], 100, [0, 0, 1, 2])
        self.assertEqual(rc, 0, out)
        command, kwargs = run.call_args_list[0].args[0], run.call_args_list[0].kwargs
        self.assertEqual(kwargs["cwd"], affected.ROOT)
        self.assertEqual(command[1:5], ["-m", "unittest", "discover", "-q"])
        self.assertEqual(command[-2:], ["-p", "test_a.py"])

    def test_changed_arrives_as_one_space_separated_argument(self):
        with mock.patch.object(affected, "run", return_value=0) as run:
            affected.main(["--run", "diaktoros/ci.py tests/test_ci_gate.py"])
        self.assertIn("test_ci_gate", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
