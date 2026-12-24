"""The reviewed list of high scan findings (catalog/scan-reviewed.json) and the check that holds
the Hermes main scan to it (.github/scripts/plugin_guard.py --reviewed), with a stand-in scanner."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import hashlib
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
    verdict = "caution"
def scan_plugin(path, source=None):
    Result.findings = [Finding(*row) for row in json.loads((path / "found.json").read_text())]
    return Result()
def format_scan_report(result):
    return "fixture report"
def should_allow_plugin_install(result, force=False):
    return True, "fixture"
'''


FILES = {"pkg/a.py": "import os\n\n\n    open('/proc/self/fd/3')\nx = 1\n",
         "pkg/b.py": "\n".join(["#"] * 6 + ["say('sudo one')", "#", "say('sudo two')", "say('sudo one')"]) + "\n"}


def sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:16]


def item(pattern_id: str, file: str, line: int, reason: str, files: dict = FILES) -> dict:
    """A reviewed item for the line that is at ``line`` of ``file`` in ``files``."""
    return {"pattern_id": pattern_id, "file": file, "reason": reason,
            "line_sha256": sha(files[file].splitlines()[line - 1])}


def run(found: list, listed: list | None, files: dict = FILES) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        hermes, plugin = Path(tmp) / "hermes", Path(tmp) / "plugin"
        (hermes / "tools").mkdir(parents=True)
        (hermes / "tools" / "__init__.py").write_text("")
        (hermes / "tools" / "plugin_guard.py").write_text(SCANNER)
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


A = item("proc_access", "pkg/a.py", 4, 'reads "its own" fd')
B7, B9 = item("sudo_usage", "pkg/b.py", 7, "advice"), item("sudo_usage", "pkg/b.py", 9, "advice")
FOUND = [["sudo_usage", "pkg/b.py", 9], ["proc_access", "pkg/a.py", 4], ["sudo_usage", "pkg/b.py", 7]]


class Reviewed(unittest.TestCase):
    def test_a_scan_that_finds_exactly_the_list_passes_and_prints_the_catalog_block(self):
        code, output = run(FOUND + [["other", "pkg/a.py", 1, "medium"], ["x", "pkg/b.py", 2, "low"]], [A, B7, B9])
        self.assertEqual(code, 0, output)
        self.assertIn("Every high finding is on the reviewed list.", output)
        self.assertIn('reviewed_scan_findings:\n'
                      '  - pattern_id: proc_access\n    file: pkg/a.py\n    lines: [4]\n'
                      '    reason: "reads \\"its own\\" fd"\n'
                      '  - pattern_id: sudo_usage\n    file: pkg/b.py\n    lines: [7, 9]\n'
                      '    reason: "advice"\n```', output)

    def test_a_high_finding_not_on_the_list_fails_naming_it(self):
        for name, extra in (("a new file", ["proc_access", "pkg/new.py", 3]),
                            ("a new rule in a listed file", ["ssh_backdoor", "pkg/a.py", 4]),
                            # Review of #3379, F1: one reviewed line let every later one in its file through.
                            ("the same rule again in a listed file", ["proc_access", "pkg/a.py", 5]),
                            ("a listed line, found a second time elsewhere", ["sudo_usage", "pkg/b.py", 10])):
            with self.subTest(name):
                code, output = run([*FOUND, extra], [A, B7, B9], {**FILES, "pkg/new.py": "a\nb\nc\n"})
                self.assertEqual(code, 1, output)
                self.assertIn(f"- not reviewed: {extra[0]} in {extra[1]}, line {extra[2]} (line_sha256 ", output)
                self.assertNotIn("no longer found", output)
                self.assertNotIn("reviewed_scan_findings:", output)

    def test_a_listed_line_that_was_edited_has_to_be_read_again(self):
        edited = {**FILES, "pkg/a.py": FILES["pkg/a.py"].replace("fd/3", "fd/4")}
        code, output = run(FOUND, [A, B7, B9], edited)
        self.assertEqual(code, 1, output)
        self.assertIn("- not reviewed: proc_access in pkg/a.py, line 4 (line_sha256 "
                      + sha("open('/proc/self/fd/4')") + "): open('/proc/self/fd/4')", output)
        self.assertIn(f"- reviewed but no longer found: proc_access in pkg/a.py (line_sha256 {A['line_sha256']})", output)
        # The same line moved down the file is the same finding: only its number changes.
        moved = {**FILES, "pkg/a.py": "# new\n# lines\n" + FILES["pkg/a.py"]}
        code, output = run([["proc_access", "pkg/a.py", 6], *FOUND[::2]], [A, B7, B9], moved)
        self.assertEqual(code, 0, output)
        self.assertIn("file: pkg/a.py\n    lines: [6]\n", output)

    def test_a_listed_finding_the_scan_no_longer_makes_fails_naming_it(self):
        for name, found in (("no longer high", [FOUND[1], FOUND[2], ["sudo_usage", "pkg/b.py", 9, "medium"]]),
                            ("one of two in a file gone", FOUND[1:]), ("the only one in a file gone", FOUND[::2])):
            with self.subTest(name):
                code, output = run(found, [A, B7, B9])
                self.assertEqual(code, 1, output)
                self.assertIn("- reviewed but no longer found: ", output)
                self.assertNotIn("- not reviewed", output)
        code, output = run(FOUND, [A, B7, B9, B9])          # listed twice, found once
        self.assertEqual(code, 1, output)
        self.assertIn(f"no longer found: sudo_usage in pkg/b.py (line_sha256 {B9['line_sha256']})", output)

    def test_without_the_list_high_findings_pass_as_before(self):
        code, output = run([["proc_access", "pkg/new.py", 3]], None)
        self.assertEqual(code, 0, output)
        self.assertNotIn("reviewed", output)


class TheList(unittest.TestCase):
    def test_each_item_is_a_rule_a_line_that_is_in_its_file_and_a_reason(self):
        listed = json.loads((ROOT / "catalog" / "scan-reviewed.json").read_text())
        self.assertTrue(listed)
        seen: dict = {}
        for entry in listed:
            self.assertEqual(set(entry), {"pattern_id", "file", "line_sha256", "reason"}, entry)
            self.assertRegex(entry["pattern_id"], r"\A[a-z0-9_]{1,64}\Z")       # Hermes's own shapes
            self.assertRegex(entry["file"], r"\A[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*\Z")
            self.assertRegex(entry["line_sha256"], r"\A[0-9a-f]{16}\Z")
            self.assertGreater(len(entry["reason"].split()), 5, entry)
            key = (entry["pattern_id"], entry["file"], entry["line_sha256"])
            seen[key] = seen.get(key, 0) + 1
        for (_rule, file, digest), times in seen.items():
            lines = [sha(line) for line in (ROOT / file).read_text().splitlines()]
            self.assertGreaterEqual(lines.count(digest), times, f"{file}: a reviewed line is not in it as reviewed")

    def test_ci_holds_the_hermes_main_scan_to_it(self):
        job = (ROOT / ".github/workflows/ci.yml").read_text().split("\n  plugin-guard:\n", 1)[1]
        runs = re.findall(r"^        if: matrix\.hermes == '(\w+)'\n        run: (.*plugin_guard\.py.*)$", job, re.M)
        self.assertEqual(runs, [
            ("pinned", "python plugin/.github/scripts/plugin_guard.py hermes plugin"),
            ("main", "hermes/.venv/bin/python plugin/.github/scripts/plugin_guard.py hermes plugin "
                     "--reviewed plugin/catalog/scan-reviewed.json")])


if __name__ == "__main__":
    unittest.main()
