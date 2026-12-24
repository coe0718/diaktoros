"""The scan canary (.github/scripts/plugin_guard_canary.py), run against stand-in scanners.

CI's Hermes main leg runs it against the real scanner; here it is shown to pass only for a scanner
that blocks the old npm install line and lets the new one through, and the workflow is shown to
run it on that leg, on every event.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CANARY = ROOT / ".github" / "scripts" / "plugin_guard_canary.py"
# A scanner with one rule; RULE is what it calls critical in the text it reads.
SCANNER = '''from pathlib import Path
class Finding:
    def __init__(self, pattern_id, severity): self.pattern_id, self.severity = pattern_id, severity
class Result:
    def __init__(self, findings):
        self.findings = findings
        self.verdict = "dangerous" if any(f.severity == "critical" for f in findings) else "safe"
def scan_plugin(path, source=None):
    text = "".join(p.read_text() for p in Path(path).rglob("*") if p.is_file())
    return Result([Finding(*found) for found in RULE(text)])
def should_allow_plugin_install(result, force=False):
    return (result.verdict != "dangerous" or FORCE_PASSES), "fixture"
FORCE_PASSES = False
OLD = "-rf " + "/target"
'''
REAL = 'RULE = lambda text: [("destructive_root_rm", "critical")] if OLD in text else []\n'


def run(rule: str, tail: str = "") -> tuple[int, str]:
    with tempfile.TemporaryDirectory() as tmp:
        tools = Path(tmp) / "tools"
        tools.mkdir()
        (tools / "__init__.py").write_text("")
        (tools / "plugin_guard.py").write_text(SCANNER + rule + tail)
        done = subprocess.run([sys.executable, str(CANARY), tmp], capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


class Canary(unittest.TestCase):
    def test_a_scanner_that_blocks_the_old_line_and_not_the_new_passes(self):
        code, output = run(REAL)
        self.assertEqual(code, 0, output)
        self.assertIn("old line: dangerous, critical ['destructive_root_rm'], install --force BLOCKED", output)
        self.assertIn("new line: safe, critical [], install --force allowed", output)

    def test_a_scanner_that_no_longer_blocks_the_old_line_fails(self):
        for name, rule, tail in (
                ("says nothing", "RULE = lambda text: []\n", ""),
                ("only high", 'RULE = lambda text: [("destructive_root_rm", "high")]'
                              ' if OLD in text else []\n', ""),
                ("another rule", 'RULE = lambda text: [("other", "critical")] if OLD in text else []\n', ""),
                ("force gets past it", REAL, "FORCE_PASSES = True\n")):
            with self.subTest(name):
                code, output = run(rule, tail)
                self.assertEqual(code, 1, output)
                self.assertIn("CANARY FAILED: the old line is no longer blocked", output)

    def test_a_scanner_that_blocks_the_new_line_fails(self):
        code, output = run('RULE = lambda text: [("destructive_root_rm", "critical")] if "-rf" in text else []\n')
        self.assertEqual(code, 1, output)
        self.assertIn("CANARY FAILED: the line as written now is blocked", output)
        self.assertNotIn("no longer blocked", output)

    def test_the_new_line_is_the_one_the_install_script_has(self):
        sys.path.insert(0, str(CANARY.parent))
        self.addCleanup(sys.path.remove, str(CANARY.parent))
        import plugin_guard_canary
        from diaktoros.deps import npm_prefetch
        self.assertIn(plugin_guard_canary.NEW, npm_prefetch.INSTALL)
        self.assertNotIn(plugin_guard_canary.OLD, npm_prefetch.INSTALL)

    def test_ci_runs_it_on_the_hermes_main_leg_whatever_the_event(self):
        job = (ROOT / ".github/workflows/ci.yml").read_text().split("\n  plugin-guard:\n", 1)[1].split("\n  plugin-validate:\n", 1)[0]
        step = job.split("      - name: The scanner still blocks the line that blocked installs\n", 1)[1]
        self.assertEqual(step.splitlines()[:2], [
            "        if: matrix.hermes == 'main'",
            "        run: hermes/.venv/bin/python plugin/.github/scripts/plugin_guard_canary.py hermes"])


if __name__ == "__main__":
    unittest.main()
