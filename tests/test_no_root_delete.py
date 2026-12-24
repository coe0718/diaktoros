"""No tracked file deletes recursively from a path written out from the root.

Hermes's install scan calls a recursive delete of such a path critical, outside a few temporary
folders, and a critical finding blocks ``hermes plugins install`` with no way past it,
``--force`` included (#3374: the npm install script deleted its working copy by its full path
under ``/target``; that is the sandbox's own mount, and the scan reads text, not mounts).
This reads every tracked file that is text, whatever its name, on each
change. It is stricter than Hermes's rule on purpose: any spelling a shell takes, and no folder
excused. A script names such a path once, in a variable, and deletes that.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ME = Path(__file__).resolve().relative_to(ROOT).as_posix()
# One ``rm`` and its words, to the end of the command: a separator, a redirect or a comment.
COMMAND = re.compile(r"(?<![A-Za-z0-9_.-])rm((?:[ \t]+[^\s;&|<>#]+)+)")
RECURSIVE = re.compile(r"-[A-Za-z]*[rR][A-Za-z]*|--recursive")
ROOTED = re.compile(r"""["']?/(?!/["']?$)""")     # from the root, quoted or not; a bare // is not


def found(text):
    """The lines holding an ``rm`` with a recursive flag and an operand written from the root."""
    hits = []
    for line in text.replace("\\\n", " ").splitlines():
        for command in COMMAND.finditer(line):
            words = command.group(1).split()
            if any(RECURSIVE.fullmatch(w) for w in words) and any(ROOTED.match(w) for w in words):
                hits.append(line.strip())
                break
    return hits


def scan(root, names, skip=ME):
    """{name: lines} for each named file under ``root`` that is text; only ``skip`` is left out."""
    hits = {}
    for name in names:
        path = root / name
        if name == skip or not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data:
            continue
        lines = found(data.decode("utf-8", errors="replace"))
        if lines:
            hits[name] = lines
    return hits


def sh(text):
    """An example with the command's name put in. The examples are written with ``@`` for it, so
    this file is not itself a string of blocked lines to Hermes's scan, which reads tests too."""
    return text.replace("@", "rm")


class NoRootDelete(unittest.TestCase):
    def test_the_rule_reads_the_forms_a_shell_takes(self):
        for line in ("@ -rf /target/npm-work", "x; @ -fr -- /srv/copy", "@ -R one /opt/two",
                     "if [ -e /a ]; then chmod -R u+w /a; @ -rf /a; fi",
                     "@ -f -r /target/npm-work", '@ -rf "/target/npm-work"', "@ -rf '/srv/x'",
                     "@ --recursive /target/npm-work", "@ --force --recursive -- /opt/x",
                     "@ -r -f -- \"/a b\"", "@ -rf /", "@ -rf /tmp/scratch", "@ /srv/x -rf"):
            self.assertEqual(found(sh(line)), [sh(line)], line)
        self.assertEqual(found(sh("@ -rf \\\n  /target/npm-work")), [sh("@ -rf    /target/npm-work")])

    def test_what_is_not_one_is_left_alone(self):
        for line in ('@ -rf "$copy"', "@ -rf node_modules", "@ -f /target/npm-installed",
                     "chmod -R u+w /target/npm-work", "platform -r /etc", '@ -rf "$a" # /etc',
                     "@ -rf dist; ls /etc", "@ -rf dist && cat /etc/hosts", "@ -rf dist > /dev/null",
                     "@ -rf -- {shlex.quote(str(raw))}", "@ -rf a/b", "confirm -r /x", "@ -rf dist //"):
            self.assertEqual(found(sh(line)), [], line)

    def test_every_text_file_is_read_whatever_its_name_and_only_this_file_is_left_out(self):
        bad = sh("@ -rf /target/npm-work\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"sample.html": bad, "Makefile": bad, "notes.rst": "x\n" + bad, "a/b.unknown": bad,
                     "nested/test_no_root_delete.py": bad, ME: bad, "fine.sh": sh('@ -rf "$copy"\n')}
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            (root / "image.bin").write_bytes(b"\0" + bad.encode())
            (root / "folder").mkdir()
            got = scan(root, [*files, "image.bin", "folder", "gone.txt"])
        self.assertEqual(sorted(got), ["Makefile", "a/b.unknown", "nested/test_no_root_delete.py",
                                       "notes.rst", "sample.html"])
        self.assertEqual(got["notes.rst"], [bad.strip()])

    def test_no_tracked_file_has_one(self):
        names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True,
                               capture_output=True, text=True).stdout.split("\0")
        self.assertIn(ME, names)
        self.assertEqual(scan(ROOT, [name for name in names if name]), {})


if __name__ == "__main__":
    unittest.main()
