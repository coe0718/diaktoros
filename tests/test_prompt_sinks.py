"""#515: every seat prompt builder that carries PR or issue text calls the shared maintainer
reader (``issue_facts.section``), and every prompt a seat is launched with comes from a listed
builder. The scans are tests/_prompt_scan.py."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
import inspect
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from _prompt_scan import builders, launch_sinks, package_trees, scan  # noqa: E402


class EveryBuilderCallsTheReader(unittest.TestCase):
    # Every seat prompt builder that carries PR or issue text: every function in the package
    # that renders an isolated seat prompt (``prompts.render_isolated``, the one renderer every
    # seat turn's prompt goes through). A new one is found by the scan and fails until it is
    # listed here, and it must call the shared reader.
    BUILDERS = {"diaktoros/run_supervisor/turn_prompts.py::isolated_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::conflict_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::ci_fix_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::issue_fix_prompt",
                "diaktoros/run_supervisor/turn_prompts.py::triage_prompt"}

    def test_every_builder_in_the_package_is_listed_and_calls_the_shared_reader(self):
        found = scan()
        self.assertEqual(set(found), self.BUILDERS)
        self.assertEqual([name for name, ok in found.items() if not ok], [])

    def test_a_builder_that_skips_the_reader_fails_the_scan(self):
        # The negative case: a builder anywhere, with or without the reader.
        skips = ("from .. import prompts\n"
                 "def new_prompt(loop, row):\n"
                 "    return prompts.render_isolated('x', pr=row['pr'])\n")
        self.assertEqual(builders(skips, "diaktoros/other.py"),
                         {"diaktoros/other.py::new_prompt": False})
        calls = skips.replace("row['pr'])", "row['pr']) + issue_facts.section(loop, 1)")
        self.assertEqual(builders(calls, "diaktoros/other.py"),
                         {"diaktoros/other.py::new_prompt": True})
        # The triage builder as it stood before #515 review F2 fails it.
        src = inspect.getsource(turn_prompts.triage_prompt).replace(
            "issue_facts.comments_section", "len")
        self.assertFalse(builders(src, "t")["t::triage_prompt"])

    def builder_names(self) -> set:
        return {name.rsplit("::", 1)[1] for name in self.BUILDERS}

    def test_every_prompt_a_seat_is_launched_with_comes_from_a_listed_builder(self):
        # #515 review F2, round 2: a builder that never calls ``render_isolated`` is still found,
        # where its prompt is handed to a seat (a worker ``_Launch`` or ``run_turn``).
        sinks = launch_sinks(package_trees(), self.builder_names())
        self.assertGreaterEqual(len(sinks), 9, sinks)
        self.assertEqual([where for where, ok in sinks.items() if not ok], [])

    def test_a_launch_of_a_hand_built_prompt_fails_the_scan(self):
        # The reviewer's probe: a new builder returning issue text with no reader and no
        # ``render_isolated``, launched by the worker or handed to ``run_turn``.
        src = ("def new_prompt(loop, row):\n"
               "    return 'Issue text: ' + row['issue_body']\n"
               "def _prepare_new_launch(self, turn):\n"
               "    prompt = new_prompt(turn.loop, turn.row)\n"
               "    return _Launch(prompt, None)\n"
               "def selfcheck(loop, row):\n"
               "    trusted_turn.run_turn(loop, None, prompt=new_prompt(loop, row))\n")
        trees = {**package_trees(), "diaktoros/other.py": ast.parse(src)}
        bad = [where for where, ok in launch_sinks(trees, self.builder_names()).items() if not ok]
        self.assertEqual(sorted(bad), ["diaktoros/other.py::_prepare_new_launch::5",
                                       "diaktoros/other.py::selfcheck::7"])
        # Once listed, its launches pass here, and the listed-builder test holds it to the reader.
        listed = launch_sinks({"diaktoros/other.py": ast.parse(src)},
                              self.builder_names() | {"new_prompt"})
        self.assertTrue(all(listed.values()))


if __name__ == "__main__":
    unittest.main()
