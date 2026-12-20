#!/usr/bin/env python3
"""tools/size_report.py counts a tree's lines by kind, the same way at any commit (#3261)."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "tools"))
import size_report  # noqa: E402

SOURCE = '''#!/usr/bin/env python3
"""The module's docstring (#1234).

Its second paragraph, after a blank line that is the docstring's."""
import os  # a comment after code is code

# a comment of its own, from review F2


def f():
    """One line."""
    text = """not a docstring:

    a blank line inside it is code"""
    return text, "#99 in a string is not history"


class C:
    # round 3 changed this
    x = 1
'''


def git(root, *args) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)


class Measure(unittest.TestCase):
    def test_each_line_is_one_kind(self):
        got = size_report.measure(SOURCE)
        self.assertEqual(got, {"code": 8, "docstring": 4, "comment": 3, "blank": 5,
                               "history": 3, "unparsed": 0})
        self.assertEqual(sum(got[k] for k in size_report.KINDS), len(SOURCE.splitlines()))

    def test_a_file_that_does_not_parse_is_code_and_is_said(self):
        self.assertEqual(size_report.measure("def (:\n# c\n\n"),
                         {"code": 3, "docstring": 0, "comment": 0, "blank": 0, "history": 0,
                          "unparsed": 1})


class Trees(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        git(self.root, "init", "-q")
        self.write({"diaktoros/a.py": SOURCE, "tests/test_a.py": "x = 1\n", "tools/t.py": "# c\n",
                    "README.md": "one two three\n", "docs/guide.md": "four five\n",
                    "docs/data.tsv": "not counted\n", "scripts/run.sh": "echo no\n"})
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "first")
        git(self.root, "tag", "v1")

    def write(self, files: dict) -> None:
        for name, text in files.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text)

    def run_main(self, *argv) -> tuple:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = size_report.main(list(argv), self.root)
        return code, out.getvalue(), err.getvalue()

    def test_a_ref_is_read_from_git_and_the_working_tree_from_disk(self):
        self.write({"diaktoros/a.py": "x = 1\ny = 2\n", "diaktoros/untracked.py": "z = 3\n"})
        at_tag = size_report.report("v1", self.root)["parts"]
        self.assertEqual(at_tag["production"], {"files": 1, "lines": 20, "code": 8, "docstring": 4,
                                                "comment": 3, "blank": 5, "history": 3,
                                                "unparsed": 0})
        self.assertEqual((at_tag["tests"]["code"], at_tag["tools"]["comment"]), (1, 1))
        self.assertEqual(at_tag["docs"], {"files": 2, "lines": 2, "words": 5})
        now = size_report.report(None, self.root)
        self.assertEqual((now["ref"], now["parts"]["production"]["files"],
                          now["parts"]["production"]["code"]), ("working tree", 1, 2),
                         "the edit on disk is read, a file git does not track is not")

    def test_compare_says_whether_production_code_went_down(self):
        self.write({"diaktoros/a.py": "x = 1\n", "docs/guide.md": "four five six seven\n"})
        git(self.root, "commit", "-qam", "second")
        code, out, _err = self.run_main("--compare", "v1", "HEAD")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[:2], ["Size: v1 -> HEAD",
                                                "Production code: 8 -> 1 (-7): went down."])
        self.assertIn("production  files +0  lines -19  code -7  docstring -4  comment -3  "
                      "blank -5  citing history -3", out)
        self.assertIn("docs        files +0  lines +0  words +2", out)
        code, out, _err = self.run_main("--compare", "HEAD", "v1", "--json")
        result = json.loads(out)
        self.assertEqual((code, result["production_code_down"],
                          result["delta"]["production"]["code"]), (0, False, 7))
        self.assertIn("did not go down.", self.run_main("--compare", "HEAD")[1],
                      "with no NEW, the working tree; the same size is not down")

    def test_fewer_lines_with_more_code_is_not_down(self):
        self.write({"diaktoros/a.py": "x = 1\n" * 9})          # 20 lines to 9, code 8 to 9
        code, out, _err = self.run_main("--compare", "v1")
        self.assertEqual((code, out.splitlines()[1]),
                         (0, "Production code: 8 -> 9 (+1): did not go down."))

    def test_one_tree_as_text_and_a_ref_git_does_not_know(self):
        code, out, _err = self.run_main("--at", "v1")
        self.assertEqual((code, out.splitlines()[0]), (0, "Size of v1"))
        self.assertIn("production  files 1  lines 20  code 8  docstring 4  comment 3  blank 5  "
                      "citing history 3", out)
        code, out, err = self.run_main("--at", "no-such-ref")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("git could not read that", err)


if __name__ == "__main__":
    unittest.main()
