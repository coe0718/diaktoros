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
LISTED = json.loads((ROOT / "catalog" / "scan-reviewed.json").read_text())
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


def run(found: list, listed: list | None) -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        hermes, plugin = Path(tmp) / "hermes", Path(tmp) / "plugin"
        (hermes / "tools").mkdir(parents=True)
        plugin.mkdir()
        (hermes / "tools" / "__init__.py").write_text("")
        (hermes / "tools" / "plugin_guard.py").write_text(SCANNER)
        (plugin / "found.json").write_text(json.dumps(found))
        argv = [sys.executable, str(GUARD), str(hermes), str(plugin)]
        if listed is not None:
            (plugin / "reviewed.json").write_text(json.dumps(listed))
            argv += ["--reviewed", str(plugin / "reviewed.json")]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


A = {"pattern_id": "proc_access", "file": "pkg/a.py", "reason": 'reads "its own" fd'}
B = {"pattern_id": "sudo_usage", "file": "pkg/b.py", "reason": "advice"}


class Reviewed(unittest.TestCase):
    def test_a_scan_that_finds_exactly_the_list_passes_and_prints_the_catalog_block(self):
        found = [["sudo_usage", "pkg/b.py", 9], ["proc_access", "pkg/a.py", 4], ["sudo_usage", "pkg/b.py", 7],
                 ["sudo_usage", "pkg/b.py", 7], ["other", "pkg/c.py", 1, "medium"], ["x", "pkg/d.py", 2, "low"]]
        code, output = run(found, [A, B])
        self.assertEqual(code, 0, output)
        self.assertIn("Every high finding is on the reviewed list.", output)
        self.assertIn('reviewed_scan_findings:\n'
                      '  - pattern_id: proc_access\n    file: pkg/a.py\n    lines: [4]\n'
                      '    reason: "reads \\"its own\\" fd"\n'
                      '  - pattern_id: sudo_usage\n    file: pkg/b.py\n    lines: [7, 9]\n'
                      '    reason: "advice"\n```', output)

    def test_a_high_finding_not_on_the_list_fails_naming_it(self):
        for name, extra in (("a new file", ["proc_access", "pkg/new.py", 3]),
                            ("a new rule in a listed file", ["ssh_backdoor", "pkg/a.py", 8])):
            with self.subTest(name):
                code, output = run([["proc_access", "pkg/a.py", 4], ["sudo_usage", "pkg/b.py", 7], extra], [A, B])
                self.assertEqual(code, 1, output)
                self.assertIn(f"- not reviewed: {extra[0]} in {extra[1]} (line {extra[2]})", output)
                self.assertNotIn("reviewed_scan_findings:", output)

    def test_a_listed_finding_the_scan_no_longer_makes_fails_naming_it(self):
        code, output = run([["proc_access", "pkg/a.py", 4], ["sudo_usage", "pkg/b.py", 7, "medium"]], [A, B])
        self.assertEqual(code, 1, output)
        self.assertIn("- reviewed but no longer found: sudo_usage in pkg/b.py", output)

    def test_without_the_list_high_findings_pass_as_before(self):
        code, output = run([["proc_access", "pkg/new.py", 3]], None)
        self.assertEqual(code, 0, output)
        self.assertNotIn("reviewed", output)


class TheList(unittest.TestCase):
    def test_each_item_is_a_rule_a_tracked_file_and_a_reason_once(self):
        tracked = set(subprocess.run(["git", "ls-files"], cwd=ROOT, check=True, capture_output=True,
                                     text=True).stdout.splitlines())
        seen = set()
        for item in LISTED:
            self.assertEqual(set(item), {"pattern_id", "file", "reason"}, item)
            self.assertRegex(item["pattern_id"], r"\A[a-z0-9_]{1,64}\Z")       # Hermes's own shapes
            self.assertRegex(item["file"], r"\A[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*\Z")
            self.assertIn(item["file"], tracked)
            self.assertGreater(len(item["reason"].split()), 5, item)
            self.assertNotIn((item["pattern_id"], item["file"]), seen)
            seen.add((item["pattern_id"], item["file"]))

    def test_ci_holds_the_hermes_main_scan_to_it(self):
        job = (ROOT / ".github/workflows/ci.yml").read_text().split("\n  plugin-guard:\n", 1)[1]
        runs = re.findall(r"^        if: matrix\.hermes == '(\w+)'\n        run: (.*plugin_guard\.py.*)$", job, re.M)
        self.assertEqual(runs, [
            ("pinned", "python plugin/.github/scripts/plugin_guard.py hermes plugin"),
            ("main", "hermes/.venv/bin/python plugin/.github/scripts/plugin_guard.py hermes plugin "
                     "--reviewed plugin/catalog/scan-reviewed.json")])


if __name__ == "__main__":
    unittest.main()
