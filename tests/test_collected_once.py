"""A test file that borrows fixture classes runs each of its tests once (#3070 review F2).

Several files subclass another file's test class and blank the inherited tests in a loop over
``(class, base)`` pairs. A loop variable left bound at module level is a second name for a test
class, and the loader collects every class a module names: the file's own class twice, and the
base (with all of its tests) as well. Nothing fails; the tests just run again. Those files end
the loop with a ``del``; this is what notices one that does not.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import collections
import importlib
import pathlib
import re
import sys
import unittest

TESTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
PAIRS = re.compile(r"^for _class\b", re.M)       # the loop over (class, base) pairs


def collected(module) -> list:
    found, todo = [], [unittest.defaultTestLoader.loadTestsFromModule(module)]
    while todo:
        for item in todo.pop():
            (todo if isinstance(item, unittest.TestSuite) else found).append(item)
    return found


class CollectedOnce(unittest.TestCase):
    def files(self) -> list[str]:
        return sorted(path.stem for path in TESTS.glob("test_*.py")
                      if PAIRS.search(path.read_text()))

    def test_the_files_this_is_about_are_found(self):
        self.assertLessEqual({"test_held_as", "test_setup_new", "test_init_clears_pause"},
                             set(self.files()))

    def test_each_runs_its_own_tests_once_and_nobody_elses(self):
        for name in self.files():
            with self.subTest(file=name):
                module = importlib.import_module(name)
                tests = collected(module)
                twice = [test for test, count in
                         collections.Counter(item.id() for item in tests).items() if count > 1]
                self.assertEqual(twice, [], "a test class is bound to two module-level names")
                borrowed = sorted({type(item).__qualname__ for item in tests
                                   if type(item).__module__ != module.__name__})
                self.assertEqual(borrowed, [], "another file's test class is collected here")
                self.assertTrue(tests)


if __name__ == "__main__":
    unittest.main()
