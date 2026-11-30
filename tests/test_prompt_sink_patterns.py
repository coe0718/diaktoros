"""#2806: a name a match pattern binds is a binding the prompt scan (tools/prompt_scan.py, with
tools/prompt_bindings.py) records as unknown, so a helper that rebinds a builder's prompt through
a capture and returns it is no helper. The scan is imported when a test runs, so a tree without
it fails each test rather than the whole module."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import ast
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

BUILDERS = {"isolated_prompt", "conflict_prompt", "ci_fix_prompt", "issue_fix_prompt",
            "triage_prompt"}


def _sinks(trees: dict) -> dict:
    import prompt_scan
    return prompt_scan.launch_sinks(trees, BUILDERS)


class MatchCaptures(unittest.TestCase):
    BUILD = "ci_fix_prompt(loop, row, None, [])"

    def source(self, body: str) -> str:
        return (f"def new_prompt(loop, row):\n    p = {self.BUILD}\n{body}    return p\n"
                "def launch(self, row):\n    return _Launch(new_prompt(self.loop, row))\n")

    def test_a_prompt_rebound_by_a_match_capture_fails_the_scan(self):
        cases = {"    match row:\n        case {'body': p}:\n            pass\n": False,
                 "    match row['body']:\n        case p:\n            pass\n": False,
                 "    match row['lines']:\n        case [*p]:\n            pass\n": False,
                 "    match row:\n        case {'a': 1, **p}:\n            pass\n": False,
                 "    match row:\n        case Point(x=p):\n            pass\n": False,
                 "    match row:\n        case {'body': q}:\n            pass\n": True,
                 "    match row:\n        case [*_]:\n            pass\n": True}
        for body, ok in cases.items():
            src = self.source(body)
            with self.subTest(body=body):
                self.assertEqual(list(_sinks({"diaktoros/new.py": ast.parse(src)}).values()),
                                 [ok], src)

    def test_the_reported_case_fails_with_the_whole_package(self):
        import prompt_scan
        src = self.source("    match row:\n        case {'body': p}:\n            pass\n")
        trees = {**prompt_scan.package_trees(), "diaktoros/new.py": ast.parse(src)}
        self.assertIs(_sinks(trees)["diaktoros/new.py::launch::8"], False)


if __name__ == "__main__":
    unittest.main()
