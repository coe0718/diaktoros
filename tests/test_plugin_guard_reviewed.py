"""The reviewed list of high scan findings (catalog/scan-reviewed.json) and the check that holds
the Hermes main scan to it (.github/scripts/plugin_guard.py --reviewed), with a stand-in scanner."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD = ROOT / ".github" / "scripts" / "plugin_guard.py"
SCANNER = '''import json
PLUGIN_SCANNER_VERSION = "fixture"
class Finding:
    def __init__(self, pattern_id, file, line, severity="high"):
        self.pattern_id, self.file, self.line, self.severity = pattern_id, file, line, severity
class Result:
    def __init__(self, findings):
        self.findings = findings
        self.verdict = "caution" if any(f.severity == "high" for f in findings) else "safe"
def scan_plugin(path, source=None, reviewed=()):          # a reviewed finding leaves the verdict
    taken = {(r["pattern_id"], r["file"], line) for r in reviewed for line in r["lines"]}
    rows = [Finding(*row) for row in json.loads((path / "found.json").read_text())]
    return Result([f for f in rows if (f.pattern_id, f.file, f.line) not in taken or STRICT])
def format_scan_report(result):
    return "fixture report"
def should_allow_plugin_install(result, force=False):
    return (force or result.verdict == "safe"), "fixture"
STRICT = False
'''
# Hermes's catalog loader, stood in for: it keeps the items it takes; DROPS is how many it will not.
LOADER = '''DROPS = 0
def _reviewed_scan_findings(raw, label):
    return tuple(raw[DROPS:])
'''


A_PY = """import os


def probe(fd):
    if os.environ.get("CHECK"):
        return open('/proc/self/fd/3')
    return None


def other():
    return 1
"""
B_PY = "ADVICE = ('sudo one',\n          'sudo two')\n\n\nclass Seat:\n    x = 1\n\n    def say(self):\n        return 'sudo three'\n"
FILES = {"pkg/a.py": A_PY, "pkg/b.py": B_PY, "run.sh": "#!/bin/sh\nset -e\nsudo true\n"}
sys.path.insert(0, str(GUARD.parent))


def sha(text: str, name: str, line: int) -> str:
    from plugin_guard import context
    return context(text, name, line)[0]


def offset(text: str, name: str, line: int) -> int:
    from plugin_guard import context
    return context(text, name, line)[2]


def said(files: dict, file: str, line: int, what: str) -> str:
    """How a failed run names the finding at ``line`` of ``file``."""
    return f"(context_sha256 {sha(files[file], file, line)}: {what}; offset {offset(files[file], file, line)})"


def item(pattern_id: str, file: str, line: int, reason: str, files: dict = FILES) -> dict:
    """A reviewed item for the finding at ``line`` of ``file`` as it is in ``files``."""
    return {"pattern_id": pattern_id, "file": file, "reason": reason,
            "context_sha256": sha(files[file], file, line), "offset": offset(files[file], file, line)}


def run(found: list, listed: list | None, files: dict = FILES, scanner: str = "",
        loader: str | None = "") -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        hermes, plugin = Path(tmp) / "hermes", Path(tmp) / "plugin"
        (hermes / "tools").mkdir(parents=True)
        (hermes / "tools" / "__init__.py").write_text("")
        (hermes / "tools" / "plugin_guard.py").write_text(SCANNER + scanner)
        if loader is not None:
            (hermes / "hermes_cli").mkdir()
            (hermes / "hermes_cli" / "__init__.py").write_text("")
            (hermes / "hermes_cli" / "plugin_catalog.py").write_text(LOADER + loader)
        for name, text in files.items():
            (plugin / name).parent.mkdir(parents=True, exist_ok=True)
            (plugin / name).write_text(text)
        (plugin / "found.json").write_text(json.dumps(found))
        argv = [sys.executable, str(GUARD), str(hermes), str(plugin)]
        if listed is not None:
            (plugin / "reviewed.json").write_text(json.dumps(listed))
            argv += ["--reviewed", str(plugin / "reviewed.json")]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


A = item("proc_access", "pkg/a.py", 6, 'reads "its own" fd')
B1, B2 = item("sudo_usage", "pkg/b.py", 1, "advice"), item("sudo_usage", "pkg/b.py", 2, "advice")
FOUND = [["sudo_usage", "pkg/b.py", 2], ["proc_access", "pkg/a.py", 6], ["sudo_usage", "pkg/b.py", 1]]
LISTED = [A, B1, B2]


class Context(unittest.TestCase):
    def test_what_a_finding_sits_in(self):
        from plugin_guard import context
        self.assertEqual([context(A_PY, "pkg/a.py", n)[1] for n in (4, 6, 7)], ["probe, lines 4-7"] * 3)
        self.assertEqual(context(A_PY, "pkg/a.py", 11)[1], "other, lines 10-11")
        self.assertEqual(context(B_PY, "pkg/b.py", 2)[1], "Assign, lines 1-2")
        self.assertEqual(context(B_PY, "pkg/b.py", 9)[1], "Seat, lines 5-9")         # in a class: the class entire
        self.assertEqual(context(B_PY, "pkg/b.py", 6)[1], "Seat, lines 5-9")
        self.assertEqual(context(A_PY, "pkg/a.py", 2)[1], "the whole file, lines 1-11")     # between statements
        self.assertEqual(context("sudo x\ny\n", "run.sh", 1)[1], "the whole file, lines 1-2")
        self.assertEqual(context("def (:\n", "bad.py", 1)[1], "the whole file, lines 1-1")
        decorated = "import f\n\n\n@f.g\ndef h():\n    return 1\n"
        self.assertEqual(context(decorated, "d.py", 6)[1], "h, lines 4-6")
        self.assertNotEqual(context(decorated, "d.py", 6)[0], context(decorated.replace("@f.g", "@f.k"), "d.py", 6)[0])
        self.assertEqual(B1["context_sha256"], B2["context_sha256"])
        self.assertEqual((B1["offset"], B2["offset"], A["offset"]), (0, 1, 2))
        self.assertEqual([context(A_PY, "pkg/a.py", n)[2] for n in (4, 6, 7, 10, 11)], [0, 2, 3, 0, 1])
        self.assertEqual(context("x\ny\nz\n", "run.sh", 3)[2], 2)                # whole file: from line 1
        self.assertEqual(context(decorated, "d.py", 5)[2], 1)                      # counted from the decorator
        self.assertEqual([context(B_PY, "pkg/b.py", n)[2] for n in (5, 6, 9)], [0, 1, 4])     # from the class's first line
        self.assertRegex(A["context_sha256"], r"\A[0-9a-f]{16}\Z")


class Reviewed(unittest.TestCase):
    def test_a_scan_that_finds_exactly_the_list_passes_and_prints_the_catalog_block(self):
        code, output = run(FOUND + [["other", "pkg/a.py", 1, "medium"], ["x", "pkg/b.py", 2, "low"]], LISTED)
        self.assertEqual(code, 0, output)
        self.assertIn("Every high finding is on the reviewed list.", output)
        self.assertIn('reviewed_scan_findings:\n'
                      '  - pattern_id: proc_access\n    file: pkg/a.py\n    lines: [6]\n'
                      '    reason: "reads \\"its own\\" fd"\n'
                      '  - pattern_id: sudo_usage\n    file: pkg/b.py\n    lines: [1, 2]\n'
                      '    reason: "advice"\n```', output)

    def test_the_block_is_tried_with_hermes_own_loader_and_must_scan_safe(self):
        # Review F5: that the printed block is taken by Hermes and turns the verdict was a claim
        # made once by hand. The run now does it, and fails when it does not hold.
        code, output = run(FOUND, LISTED)
        self.assertEqual(code, 0, output)
        self.assertIn("Hermes's catalog loader takes all 2 items, and with them this tree scans "
                      "**safe**: an install from the catalog at this commit is allowed with no `--force`.", output)
        for name, kwargs, said in (
                ("the loader drops an item", {"loader": "DROPS = 1\n"},
                 "Hermes's catalog loader took 1 of the 2 items"),
                ("the scanner does not let a reviewed finding leave the verdict", {"scanner": "STRICT = True\n"},
                 "with the block, the verdict is caution and an install without --force is not allowed"),
                ("this Hermes has no catalog loader", {"loader": None},
                 "this Hermes has no catalog loader to try the block with")):
            with self.subTest(name):
                code, output = run(FOUND, LISTED, **kwargs)
                self.assertEqual(code, 1, output)
                self.assertIn("The block does not do what it is for: " + said, output)
                self.assertNotIn("scans **safe**", output)
        # A medium finding beside them is not the list's business and does not stop safe.
        self.assertEqual(run(FOUND + [["other", "pkg/a.py", 1, "medium"]], LISTED)[0], 0)

    def test_a_high_finding_not_on_the_list_fails_naming_it(self):
        for name, extra, what in (
                ("a new file", ["sudo_usage", "run.sh", 3], "the whole file, lines 1-3"),
                ("a new rule in a reviewed context", ["ssh_backdoor", "pkg/a.py", 6], "probe, lines 4-7"),
                # Review of #3379, F1: one reviewed line let every later one in its file through.
                ("the same rule in another function of the file", ["proc_access", "pkg/a.py", 11], "other, lines 10-11"),
                ("the same rule again in the reviewed function", ["proc_access", "pkg/a.py", 7], "probe, lines 4-7"),
                ("the same rule in a method of the file", ["sudo_usage", "pkg/b.py", 9], "Seat, lines 5-9")):
            with self.subTest(name):
                code, output = run([*FOUND, extra], LISTED)
                self.assertEqual(code, 1, output)
                self.assertIn(f"- not reviewed: {extra[0]} in {extra[1]}, line {extra[2]} "
                              + said(FILES, extra[1], extra[2], what), output)
                self.assertNotIn("no longer found", output)
                self.assertNotIn("reviewed_scan_findings:", output)

    def test_an_edit_inside_a_reviewed_context_has_to_be_read_again(self):
        # Review of #3379, F3: the digest was of the finding's line alone, so the condition it
        # sits under could change (what made it harmless) and the old reason was printed for it.
        for name, old, new in (("the condition above the line", 'os.environ.get("CHECK")', "True"),
                               ("the line itself", "fd/3", "fd/4"),
                               ("a line after it in the function", "    return None", "    return open('/etc/x')")):
            with self.subTest(name):
                edited = {**FILES, "pkg/a.py": A_PY.replace(old, new)}
                self.assertNotEqual(edited, FILES)
                code, output = run(FOUND, LISTED, edited)
                self.assertEqual(code, 1, output)
                self.assertIn("- not reviewed: proc_access in pkg/a.py, line 6 "
                              + said(edited, "pkg/a.py", 6, "probe, lines 4-7"), output)
                self.assertIn("- reviewed but no longer found: proc_access in pkg/a.py (context_sha256 "
                              f"{A['context_sha256']}, offset 2)", output)
                self.assertNotIn("reviewed_scan_findings:", output)

    def test_another_line_of_an_unchanged_context_is_another_finding(self):
        # Review of #3379, F4: the scanner follows Hermes main, and its rules move. When it stops
        # reporting one line of a reviewed constant and reports another, the count, rule, file and
        # context are all the same, and the old reason was printed for the line nobody had read.
        only_first = [A, B1]
        self.assertEqual(run([FOUND[1], ["sudo_usage", "pkg/b.py", 1]], only_first)[0], 0)
        code, output = run([FOUND[1], ["sudo_usage", "pkg/b.py", 2]], only_first)       # the file is unchanged
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: sudo_usage in pkg/b.py, line 2 " + said(FILES, "pkg/b.py", 2, "Assign, lines 1-2"), output)
        self.assertIn(f"- reviewed but no longer found: sudo_usage in pkg/b.py (context_sha256 {B1['context_sha256']}, "
                      "offset 0)", output)
        self.assertNotIn("reviewed_scan_findings:", output)
        # In a function too: line 7 of probe in place of line 6, with nothing edited.
        code, output = run([["proc_access", "pkg/a.py", 7], *FOUND[::2]], LISTED)
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in pkg/a.py, line 7 ", output)
        # Two reviewed lines of one context found the other way round are the same two findings.
        self.assertEqual(run([FOUND[1], FOUND[2], FOUND[0]], LISTED)[0], 0)

    def test_the_same_text_on_another_line_of_an_unchanged_context_is_another_finding(self):
        # Review of #3379, F4, second round: a digest of the line cannot tell two lines with the
        # same text apart. Reviewed under `if`; the scanner then reports the one under `else`.
        twin = ("def probe(flag):\n    if flag:\n        return open('/proc/self/fd/3')\n    else:\n"
                "        return open('/proc/self/fd/3')\n")
        files = {"t.py": twin}
        first = item("proc_access", "t.py", 3, "first branch only", files)
        self.assertEqual(run([["proc_access", "t.py", 3]], [first], files)[0], 0)
        code, output = run([["proc_access", "t.py", 5]], [first], files)                # nothing edited
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in t.py, line 5 " + said(files, "t.py", 5, "probe, lines 1-5"), output)
        self.assertIn("- reviewed but no longer found: proc_access in t.py "
                      f"(context_sha256 {first['context_sha256']}, offset 2)", output)
        self.assertNotIn("first branch only", output)
        # Both reported, one reviewed: the other is named. Both reviewed: each keeps its own reason.
        code, output = run([["proc_access", "t.py", 3], ["proc_access", "t.py", 5]], [first], files)
        self.assertEqual(code, 1, output)
        self.assertIn("line 5 ", output)
        second = item("proc_access", "t.py", 5, "the else branch, read as well", files)
        code, output = run([["proc_access", "t.py", 5], ["proc_access", "t.py", 3]], [second, first], files)
        self.assertEqual(code, 0, output)
        self.assertIn('lines: [3]\n    reason: "first branch only"', output)
        self.assertIn('lines: [5]\n    reason: "the else branch, read as well"', output)
        # One reviewed line reported twice (two matches on it) is one finding more than was read.
        code, output = run([["proc_access", "t.py", 3], ["proc_access", "t.py", 3]], [first], files)
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in t.py, line 3 ", output)
        # The function moved down the file with nothing in it changed: the same findings.
        moved = {"t.py": "import os\n\n\n" + twin}
        self.assertEqual(run([["proc_access", "t.py", 6]], [first], moved)[0], 0)
        self.assertEqual(run([["proc_access", "t.py", 8]], [first], moved)[0], 1)
        # In a file that is not Python too, where the context is the file.
        sh_twin = {"run.sh": "sudo true\necho\nsudo true\n"}
        one = item("sudo_usage", "run.sh", 1, "the first call only", sh_twin)
        self.assertEqual(run([["sudo_usage", "run.sh", 1]], [one], sh_twin)[0], 0)
        self.assertEqual(run([["sudo_usage", "run.sh", 3]], [one], sh_twin)[0], 1)

    def test_the_same_code_in_another_place_of_the_file_is_another_context(self):
        # Review of #3379, F4, third round: a method with one name and one body in two classes
        # had one digest and one offset, so a finding that moved from the reviewed class to the
        # other passed, with the reason written for the first.
        method = "    def probe(self):\n        return open('/proc/self/fd/3')\n"
        files = {"t.py": "class Trusted:\n" + method + "\n\nclass Untrusted:\n" + method}
        self.assertNotEqual(sha(files["t.py"], "t.py", 3), sha(files["t.py"], "t.py", 8))
        first = item("proc_access", "t.py", 3, "trusted instance only", files)
        self.assertEqual(run([["proc_access", "t.py", 3]], [first], files)[0], 0)
        code, output = run([["proc_access", "t.py", 8]], [first], files)                # nothing edited
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in t.py, line 8 "
                      + said(files, "t.py", 8, "Untrusted, lines 6-8"), output)
        self.assertIn("- reviewed but no longer found: proc_access in t.py", output)
        self.assertNotIn("trusted instance only", output)
        # Fourth round: two classes of one name whose bodies differ elsewhere, the method the same.
        seats = {"t.py": "class Seat:\n    trusted = True\n\n" + method + "\n\nclass Seat:\n    trusted = False\n\n" + method}
        self.assertEqual(seats["t.py"].splitlines()[4], seats["t.py"].splitlines()[11])
        trusted = item("proc_access", "t.py", 5, "trusted class only", seats)
        self.assertEqual(run([["proc_access", "t.py", 5]], [trusted], seats)[0], 0)
        code, output = run([["proc_access", "t.py", 12]], [trusted], seats)
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in t.py, line 12 " + said(seats, "t.py", 12, "Seat, lines 8-12"), output)
        self.assertNotIn("trusted class only", output)
        # A reason about a method may rest on the rest of its class: an edit there is read again.
        flipped = {"t.py": seats["t.py"].replace("trusted = True", "trusted = None")}
        self.assertEqual(run([["proc_access", "t.py", 5]], [trusted], flipped)[0], 1)
        # Fifth round: the first of two identical classes is deleted. Numbering the twins gave
        # its review to the one that was left, whose surroundings are not the ones that were read.
        klass2 = "class Seat:\n" + method
        twins = {"t.py": "flag = True\n" + klass2 + "\n\nflag = False\n" + klass2}
        reviewed = item("proc_access", "t.py", 4, "trusted class only", twins)
        self.assertEqual(run([["proc_access", "t.py", 4]], [reviewed], twins)[0], 0)
        deleted = {"t.py": "flag = True\n\n\nflag = False\n" + klass2}
        self.assertEqual(deleted["t.py"].splitlines()[6], twins["t.py"].splitlines()[3])
        code, output = run([["proc_access", "t.py", 7]], [reviewed], deleted)
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in t.py, line 7 " + said(deleted, "t.py", 7, "Seat, lines 5-7"), output)
        self.assertIn("- reviewed but no longer found: proc_access in t.py", output)
        self.assertNotIn("trusted class only", output)
        # The other way round: a second copy written into a file whose one copy was reviewed.
        alone = item("proc_access", "t.py", 7, "the only one", deleted)
        self.assertEqual(run([["proc_access", "t.py", 7]], [alone], deleted)[0], 0)
        self.assertEqual(run([["proc_access", "t.py", 10]], [alone], twins)[0], 1)
        self.assertEqual(run([["proc_access", "t.py", 4]], [alone], twins)[0], 1)
        # And the second deleted, the first left: also read again, though the text is the same.
        first_left = {"t.py": "flag = True\n" + klass2 + "\n\nflag = False\n"}
        self.assertEqual(run([["proc_access", "t.py", 4]], [reviewed], first_left)[0], 1)
        # While both are there, nothing else in the file changes without a new look either.
        edited = {"t.py": twins["t.py"].replace("flag = False", "flag = None")}
        self.assertEqual(run([["proc_access", "t.py", 4]], [reviewed], edited)[0], 1)
        from plugin_guard import context
        self.assertEqual(context(twins["t.py"], "t.py", 4)[1], "the whole file (Seat is written 2 times in it), lines 1-10")
        # The same for every way one file can hold the same code twice.
        function = "def probe():\n    return open('/proc/self/fd/3')\n"
        klass = "class Seat:\n" + method
        for name, text, one, other in (
                ("a function written twice", function + "\n\n" + function, 2, 6),
                ("a class written twice", klass + "\n\n" + klass, 3, 8),
                ("a method written twice in one class", "class Seat:\n" + method + "\n" + method, 3, 6),
                ("a constant written twice", "X = open('/proc/self/fd/3')\nX = open('/proc/self/fd/3')\n", 1, 2)):
            with self.subTest(name):
                twice = {"t.py": text}
                self.assertEqual(text.splitlines()[one - 1], text.splitlines()[other - 1])
                self.assertNotEqual((sha(text, "t.py", one), offset(text, "t.py", one)),
                                    (sha(text, "t.py", other), offset(text, "t.py", other)))
                reviewed = item("proc_access", "t.py", one, "the first one only", twice)
                self.assertEqual(run([["proc_access", "t.py", one]], [reviewed], twice)[0], 0)
                self.assertEqual(run([["proc_access", "t.py", other]], [reviewed], twice)[0], 1)
        # Moved down the file with nothing in it changed, each still is what it was.
        moved = {"t.py": "import os\n\n\n" + files["t.py"]}
        self.assertEqual(sha(moved["t.py"], "t.py", 6), first["context_sha256"])
        self.assertEqual(run([["proc_access", "t.py", 6]], [first], moved)[0], 0)
        self.assertEqual(run([["proc_access", "t.py", 11]], [first], moved)[0], 1)
        # No two lines of a file share a context digest and an offset: every line is one place.
        from plugin_guard import context
        nested = "def outer():\n" + "".join("    " + row + "\n" for row in (klass + "\n" + klass).splitlines())
        for text in (files["t.py"], seats["t.py"], function + "\n\n" + function, klass + "\n\n" + klass,
                     "class Seat:\n" + method + "\n" + method, nested, "x = 1\nx = 1\n\nx = 1\n", A_PY, B_PY,
                     (ROOT / "diaktoros" / "selftest.py").read_text(), GUARD.read_text()):
            places = [context(text, "t.py", n)[::2] for n in range(1, len(text.splitlines()) + 1)]
            self.assertEqual(len(places), len(set(places)), text)

    def test_an_edit_outside_it_or_a_move_is_the_same_finding(self):
        elsewhere = {**FILES, "pkg/a.py": A_PY.replace("return 1", "return 2")}
        code, output = run(FOUND, LISTED, elsewhere)
        self.assertEqual(code, 0, output)
        moved = {**FILES, "pkg/a.py": A_PY.replace("import os\n", "import os\nimport sys\nimport re\n")}
        code, output = run([["proc_access", "pkg/a.py", 8], *FOUND[::2]], LISTED, moved)
        self.assertEqual(code, 0, output)
        self.assertIn("file: pkg/a.py\n    lines: [8]\n", output)

    def test_a_file_that_is_not_python_is_reviewed_whole(self):
        listed = [item("sudo_usage", "run.sh", 3, "ci only")]
        self.assertEqual(run([["sudo_usage", "run.sh", 3]], listed)[0], 0)
        code, output = run([["sudo_usage", "run.sh", 3]], listed, {**FILES, "run.sh": "#!/bin/sh\nsudo true\nsudo true\n"})
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: sudo_usage in run.sh, line 3", output)

    def test_a_listed_finding_the_scan_no_longer_makes_fails_naming_it(self):
        for name, found in (("no longer high", [FOUND[1], FOUND[2], ["sudo_usage", "pkg/b.py", 2, "medium"]]),
                            ("one of two in a context gone", FOUND[1:]), ("the only one in a file gone", FOUND[::2])):
            with self.subTest(name):
                code, output = run(found, LISTED)
                self.assertEqual(code, 1, output)
                self.assertIn("- reviewed but no longer found: ", output)
                self.assertNotIn("- not reviewed", output)
        code, output = run(FOUND, [*LISTED, B2])            # listed three times, found twice
        self.assertEqual(code, 1, output)
        self.assertIn(f"no longer found: sudo_usage in pkg/b.py (context_sha256 {B2['context_sha256']}, "
                      "offset 1)", output)

    def test_without_the_list_high_findings_pass_as_before(self):
        code, output = run([["proc_access", "pkg/new.py", 3]], None)
        self.assertEqual(code, 0, output)
        self.assertNotIn("reviewed", output)


class TheList(unittest.TestCase):
    def test_each_item_is_a_rule_a_context_that_is_in_its_file_and_a_reason(self):
        from plugin_guard import context
        listed = json.loads((ROOT / "catalog" / "scan-reviewed.json").read_text())
        self.assertTrue(listed)
        for entry in listed:
            self.assertEqual(set(entry), {"pattern_id", "file", "context_sha256", "offset", "reason"}, entry)
            self.assertIs(type(entry["offset"]), int)
            self.assertRegex(entry["pattern_id"], r"\A[a-z0-9_]{1,64}\Z")       # Hermes's own shapes
            self.assertRegex(entry["file"], r"\A[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*\Z")
            self.assertGreater(len(entry["reason"].split()), 5, entry)
            text = (ROOT / entry["file"]).read_text()
            there = {context(text, entry["file"], n)[::2] for n in range(1, len(text.splitlines()) + 1)}
            self.assertIn((entry["context_sha256"], entry["offset"]), there,
                          f"{entry['file']}: the code this was reviewed in has changed; read it again")

    def test_ci_holds_the_hermes_main_scan_to_it(self):
        job = (ROOT / ".github/workflows/ci.yml").read_text().split("\n  plugin-guard:\n", 1)[1]
        runs = re.findall(r"^        if: matrix\.hermes == '(\w+)'\n        run: (.*plugin_guard\.py.*)$", job, re.M)
        self.assertEqual(runs, [
            ("pinned", "python plugin/.github/scripts/plugin_guard.py hermes plugin"),
            ("main", "hermes/.venv/bin/python plugin/.github/scripts/plugin_guard.py hermes plugin "
                     "--reviewed plugin/catalog/scan-reviewed.json")])


if __name__ == "__main__":
    unittest.main()
