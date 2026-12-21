"""The macOS boundary workflow installs Homebrew's Bash on Apple Silicon only.

Homebrew has no Bash bottle for the Intel runner, so installing it there compiled one from source
for about ten minutes, and `boundary` was cancelled at its limit in every run, for a shell
`native_shell.source` never picks on Intel. The workflow's own install lines run here, with
`uname` and `brew` faked. Read as text: the tests are stdlib-only, so no YAML parser.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "seatbelt.yml"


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
            subprocess.run([shutil.which("bash"), "-e", "-c", line], check=True, timeout=30,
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


if __name__ == "__main__":
    unittest.main()
