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

    def test_code_wins_a_line_it_shares_with_a_docstring(self):
        # Review F2: adding a docstring to a line of code must not read as code removed.
        bare, documented = "def f(): return 1\n", 'def f(): """doc"""; return 1\n'
        for source in (bare, documented, 'class C: "doc"; x = 1\n'):
            self.assertEqual((size_report.measure(source)["code"],
                              size_report.measure(source)["docstring"]), (1, 0), source)
        self.assertEqual(size_report.measure('def f():\n    """doc"""  # why\n    return 1\n')
                         ["docstring"], 1, "a comment after a docstring leaves it one")

    def test_a_docstring_of_several_strings_keeps_the_lines_between_them(self):
        # Review F5: in brackets, the comment and blank lines between a docstring's strings
        # are in its expression's span and are not docstring.
        source = 'def f():\n    (\n        """doc"""\n        # review F2\n\n        "more"\n    )\n'
        self.assertEqual(size_report.measure(source), {"code": 3, "docstring": 2, "comment": 1,
                                                       "blank": 1, "history": 1, "unparsed": 0})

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
                    "docs/data.tsv": "a\tb\nc\td\n", "scripts/run.sh": "echo not in a part\n",
                    "LICENSE": "nor is a file at the top that is not Markdown\n",
                    "diaktoros/native.c": "int main(void) {\n  return 0;\n}\n",
                    "tools/run.sh": "#!/bin/sh\necho hi\n", "tests/data/a.json": "{}\n"})
        (self.root / "docs" / "banner.jpg").write_bytes(b"\xff\xd8\x00\x10JFIF\x00")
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
        zero = dict.fromkeys(size_report.FIGURES, 0)
        # Every tracked file of a part is a file and its lines are lines; the split by kind is
        # Python's, and the rest of the text is "other" (review F3).
        self.assertEqual(at_tag["production"], zero | {
            "files": 2, "lines": 23, "code": 8, "docstring": 4, "comment": 3, "blank": 5,
            "other": 3, "history": 3})
        self.assertEqual(at_tag["tests"], zero | {"files": 2, "lines": 2, "code": 1, "other": 1})
        self.assertEqual(at_tag["tools"], zero | {"files": 2, "lines": 3, "comment": 1, "other": 2})
        self.assertEqual(at_tag["docs"], zero | {"files": 4, "lines": 4, "other": 4, "words": 5,
                                                 "binary": 1})
        for figures in at_tag.values():
            self.assertEqual(figures["lines"], sum(figures[k] for k in (*size_report.KINDS, "other")))
        now = size_report.report(None, self.root)
        self.assertEqual((now["ref"], now["parts"]["production"]["files"],
                          now["parts"]["production"]["code"]), ("working tree", 2, 2),
                         "the edit on disk is read, a file git does not track is not")

    def test_a_ref_and_the_same_tree_on_disk_measure_the_same_whatever_git_exports(self):
        # Review F1: `git archive` leaves out export-ignore files and rewrites export-subst
        # ones, so unchanged content measured smaller at a ref than on disk.
        self.write({".gitattributes": "diaktoros/a.py export-ignore\ntools/t.py export-subst\n",
                    "tools/t.py": "# $Format:%H$\nx = 1\n"})
        (self.root / "diaktoros" / "link.py").symlink_to("a.py")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "attributes")
        at_head, on_disk = (size_report.report(ref, self.root)["parts"] for ref in ("HEAD", None))
        self.assertEqual(at_head, on_disk)
        self.assertEqual((at_head["production"]["code"], at_head["production"]["files"]), (8, 2),
                         "the export-ignored file is counted, the symbolic link is not")
        self.assertIn("Production code: 8 -> 8 (+0): did not go down.",
                      self.run_main("--compare", "HEAD")[1])

    def test_compare_says_whether_production_code_went_down(self):
        self.write({"diaktoros/a.py": "x = 1\n", "docs/guide.md": "four five six seven\n"})
        git(self.root, "commit", "-qam", "second")
        code, out, _err = self.run_main("--compare", "v1", "HEAD")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[:2], ["Size: v1 -> HEAD",
                                                "Production code: 8 -> 1 (-7): went down."])
        self.assertIn("production  files +0  lines -19  code -7  docstring -4  comment -3  "
                      "blank -5  not Python +0  citing history -3  words +0  binary files +0  "
                      "unparsed files +0\n", out)
        self.assertIn("docs        files +0  lines +0  code +0  docstring +0  comment +0  "
                      "blank +0  not Python +0  citing history +0  words +2  binary files +0  "
                      "unparsed files +0\n", out)
        code, out, _err = self.run_main("--compare", "HEAD", "v1", "--json")
        result = json.loads(out)
        self.assertEqual((code, result["production_code_down"],
                          result["delta"]["production"]["code"]), (0, False, 7))
        self.assertIn("did not go down.", self.run_main("--compare", "HEAD")[1],
                      "with no NEW, the working tree; the same size is not down")

    def test_the_text_shows_every_figure_the_json_has(self):
        # Review F4: a Python file under docs/ has code, Markdown under the package has words.
        self.write({"docs/example.py": "# see #1234\nx = 1\ny = 2\nz = 3\n",
                    "diaktoros/NOTES.md": "four words in here\n", "diaktoros/bad.py": "def (:\n"})
        git(self.root, "add", "-A")
        code, out, _err = self.run_main("--compare", "v1", "--json")
        delta = json.loads(out)["delta"]
        text = self.run_main("--compare", "v1")[1]
        self.assertEqual((delta["docs"]["code"], delta["docs"]["history"],
                          delta["production"]["words"], delta["production"]["unparsed"]),
                         (3, 1, 4, 1))
        labels = {"other": "not Python", "history": "citing history", "binary": "binary files",
                  "unparsed": "unparsed files"}
        for part, figures in delta.items():
            row = next(line for line in text.splitlines() if line.startswith(part))
            self.assertEqual(row.split(None, 1)[1], "  ".join(
                f"{labels.get(key, key)} {figures[key]:+,}" for key in size_report.FIGURES))

    def test_fewer_lines_with_more_code_is_not_down(self):
        self.write({"diaktoros/a.py": "x = 1\n" * 9})          # 20 lines to 9, code 8 to 9
        code, out, _err = self.run_main("--compare", "v1")
        self.assertEqual((code, out.splitlines()[1]),
                         (0, "Production code: 8 -> 9 (+1): did not go down."))

    def test_one_tree_as_text_and_a_ref_git_does_not_know(self):
        code, out, _err = self.run_main("--at", "v1")
        self.assertEqual((code, out.splitlines()[0]), (0, "Size of v1"))
        self.assertIn("production  files 2  lines 23  code 8  docstring 4  comment 3  blank 5  "
                      "not Python 3  citing history 3  words 0  binary files 0  "
                      "unparsed files 0\n", out)
        self.assertIn("docs        files 4  lines 4  code 0  docstring 0  comment 0  blank 0  "
                      "not Python 4  citing history 0  words 5  binary files 1  "
                      "unparsed files 0\n", out)
        code, out, err = self.run_main("--at", "no-such-ref")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("git could not read that", err)


if __name__ == "__main__":
    unittest.main()
