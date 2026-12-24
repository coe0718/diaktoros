"""No shipped file deletes recursively from a path written out from the root.

Hermes's install scan calls ``rm -rf /anything`` outside a few temporary folders critical, and a
critical finding blocks ``hermes plugins install`` with no way past it, ``--force`` included
(#3351's ``rm -rf /target/npm-work`` did it: the path was the sandbox's own mount, and the scan
reads text, not mounts). The scan with Hermes main runs weekly, so this reads every tracked
text file on each change. A script names such a path once, in a variable, and deletes that.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# ``rm`` with a recursive flag, any further flags or operands, then an operand starting at the root.
DELETE = re.compile(r"(?<![A-Za-z0-9_.-])rm\s+-[A-Za-z]*[rR][A-Za-z]*\s+(?:[^\s;&|<>#]+\s+)*?/[A-Za-z0-9_.]")
TEXT = {".py", ".sh", ".md", ".yaml", ".yml", ".toml", ".json", ".js", ".mjs", ".txt", ""}


def found(text):
    return [line.strip() for line in text.splitlines() if DELETE.search(line)]


class NoRootDelete(unittest.TestCase):
    def test_the_rule_reads_the_forms_a_shell_takes(self):
        for line in ("rm -rf /target/npm-work", "x; rm -fr -- /srv/copy", "rm -R one /opt/two",
                     "if [ -e /a ]; then chmod -R u+w /a; rm -rf /a; fi"):
            self.assertEqual(found(line), [line], line)
        for line in ('rm -rf "$copy"', "rm -rf node_modules", "rm -f /target/npm-installed",
                     "chmod -R u+w /target/npm-work", "platform -r /etc", 'rm -rf "$a" # /etc'):
            self.assertEqual(found(line), [], line)

    def test_no_tracked_file_has_one(self):
        names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                               capture_output=True, text=True).stdout.split("\0")
        mine = Path(__file__).name
        hits = {}
        for name in filter(None, names):
            path = ROOT / name
            if path.suffix in TEXT and path.name != mine and path.is_file():
                lines = found(path.read_text(encoding="utf-8", errors="replace"))
                if lines:
                    hits[name] = lines
        self.assertEqual(hits, {})


if __name__ == "__main__":
    unittest.main()
