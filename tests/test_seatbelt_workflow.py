"""The macOS boundary workflow installs Homebrew's Bash on Apple Silicon only.

Homebrew has no Bash bottle for the Intel runner, so installing it there compiled one from source
for about ten minutes, and `boundary` was cancelled at its limit in every run, for a shell
`native_shell.source` never picks on Intel. The workflow's own install lines run here, with
`uname` and `brew` faked. Read as text: the tests are stdlib-only, so no YAML parser.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "seatbelt.yml"
sys.path.insert(0, str(ROOT / "tools"))
import workflow_jobs  # noqa: E402


class BashInstall(unittest.TestCase):
    def installs(self, line: str, machine: str, present: bool) -> bool:
        """Whether ``line``, run as the runner runs it (``bash -e``) on ``machine``, installs."""
        with tempfile.TemporaryDirectory() as directory:
            tools = pathlib.Path(directory)
            log = tools / "log"
            for name, body in (("uname", f"echo {machine}"),
                               ("brew", f'echo "$1" >> "{log}"\n'
                                        f'[ "$1" != list ] || exit {0 if present else 1}')):
                (tools / name).write_text(f"#!/bin/sh\n{body}\n")
                (tools / name).chmod(0o755)
            # --norc and no stdin: with a socket for stdin, bash takes itself for a remote login
            # and reads ~/.bashrc, whose PATH can put the real uname first.
            subprocess.run([shutil.which("bash"), "--norc", "-e", "-c", line], check=True,
                           stdin=subprocess.DEVNULL, timeout=30,
                           env={"PATH": f"{tools}{os.pathsep}/usr/bin{os.pathsep}/bin"})
            return log.exists() and "install" in log.read_text().split()

    def test_every_install_line_builds_nothing_on_intel(self):
        lines = [line.strip() for line in WORKFLOW.read_text().splitlines()
                 if "brew install" in line]
        self.assertEqual(len(lines), 3, "one a job")
        for line in lines:
            with self.subTest(line=line):
                self.assertFalse(self.installs(line, "x86_64", present=False))
                self.assertTrue(self.installs(line, "arm64", present=False))
                self.assertFalse(self.installs(line, "arm64", present=True))

    def test_boundary_has_time_to_finish_on_a_slow_intel_runner(self):
        # #3339: at 10 minutes its Intel run was cancelled every time. The real one took 4 once it
        # compiled no Bash; 20 leaves room for a slow runner.
        lines = workflow_jobs.jobs(WORKFLOW.read_text())["boundary"]
        limits = [int(m.group(1)) for m in
                  (re.match(r"    timeout-minutes: (\d+)$", line) for line in lines) if m]
        self.assertEqual(limits, [20])


if __name__ == "__main__":
    unittest.main()
