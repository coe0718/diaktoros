"""No tracked file deletes recursively from a path written out from the root (#3374).

The rule is tools/root_delete.py. Every tracked file that is text is held to it, this one and
the rule's own included: the example commands below are written with ``@`` for the command's
name and put together when run, so neither file is itself a blocked line to this check or to
Hermes's scan, which reads tests too.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from root_delete import found, scan, tracked  # noqa: E402

ME = Path(__file__).resolve().relative_to(ROOT).as_posix()


def sh(text):
    """An example with the command's name put in."""
    return text.replace("@", "rm")


class NoRootDelete(unittest.TestCase):
    def test_the_rule_reads_the_forms_a_shell_takes(self):
        for line in ("@ -rf /target/npm-work", "x; @ -fr -- /srv/copy", "@ -R one /opt/two",
                     "if [ -e /a ]; then chmod -R u+w /a; @ -rf /a; fi",
                     "@ -f -r /target/npm-work", '@ -rf "/target/npm-work"', "@ -rf '/srv/x'",
                     "@ --recursive /target/npm-work", "@ --force --recursive -- /opt/x",
                     "@ -r -f -- \"/a b\"", "@ -rf /", "@ -rf /tmp/scratch", "@ /srv/x -rf",
                     '@ "-rf" /target/npm-work', "@ '-r' '-f' /srv/x", '@ -r"f" /srv/x',
                     '@ "--recursive" "/srv/x"', '"@" -rf /srv/x', "\\@ -rf /srv/x",
                     "@ -rf \\/srv/x", "'@' '-rf' '/'",
                     '"@ -rf " + "/target"',         # two strings that make the line are the line
                     "@ -rf 2>/dev/null /target/npm-work", "@ -rf </dev/null /target/npm-work",
                     "@ -rf 2> /dev/null /srv/x", "@ >/dev/null 2>&1 -rf /srv/x", "@ -rf &>/dev/null /srv/x",
                     "@ -rf >>log /srv/x; ls", "@ -rf /srv/x&", "@ -rf /srv/x|cat", "@ 2>&1 -r /srv/x && ls",
                     "@ -rf >| out /srv/x", "@ -r <<<x /srv/x",
                     # Review of #3376, F6: a redirection written against a word, with no space.
                     "@ -rf>/dev/null /target/npm-work", "@ -rf>/dev/null</dev/null /srv/x",
                     "@ -r>/dev/null -f /srv/x", "@ -rf /srv/x>/dev/null", "@ -rf 2>/dev/null>/dev/null /srv/x",
                     "@ -rf>>log /srv/x", "@ -rf 2>&1 /srv/x", "@ -rf&>/dev/null /srv/x", "@ -rf /srv/x2>&1",
                     # Stricter than a shell: a rooted file that is only redirected to counts.
                     "@ -rf dist >/srv/log", "@ -rf a>/srv/log", "@ -rf dist 2>> /var/log/x"):
            self.assertEqual(found(sh(line)), [sh(line)], line)
        self.assertEqual(found(sh("@ -rf \\\n  /target/npm-work")), [sh("@ -rf    /target/npm-work")])

    def test_what_is_not_one_is_left_alone(self):
        for line in ('@ -rf "$copy"', "@ -rf node_modules", "@ -f /target/npm-installed",
                     "chmod -R u+w /target/npm-work", "platform -r /etc", '@ -rf "$a" # /etc',
                     "@ -rf dist; ls /etc", "@ -rf dist && cat /etc/hosts", "@ -rf dist > /dev/null",
                     "@ -rf -- {shlex.quote(str(raw))}", "@ -rf a/b", "confirm -r /x", "@ -rf dist //",
                     '@ "-f" /srv/x', '["@", "-rf", "/srv/x"]', '"-rf " + "/target"',
                     "@ -rf dist 2>/dev/null", "@ -rf dist 2> /dev/null", "@ -rf dist>/dev/null",
                     "@ -rf dist>/dev/null 2>&1", "@ -rf dist &>/dev/null", "@ -rf dist </dev/null >/dev/stderr",
                     "@ -rf dist>/dev/null; ls /etc", "@ -rf dist 2>/dev/null|tee /srv/x",
                     "@ -rf dist 2>/dev/null; ls /etc", "@ -rf dist | tee /srv/x", "@ -rf dist & ls /srv",
                     "@ -rf dist >/dev/null; cat /etc/hosts", "@ -rf dist 2>&1 | grep /x",
                     "@ -f 2>/dev/null /srv/x", "@ -f>/dev/null /srv/x"):
            self.assertEqual(found(sh(line)), [], line)

    def test_every_text_file_is_read_whatever_its_name_this_one_and_the_rules_own_too(self):
        bad = sh("@ -rf /target/npm-work\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"sample.html": bad, "Makefile": bad, "notes.rst": "x\n" + bad, "a/b.unknown": bad,
                     "nested/test_no_root_delete.py": bad, ME: "ok\n" + bad, "tools/root_delete.py": bad,
                     "fine.sh": sh('@ -rf "$copy"\n')}
            for name, text in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(text)
            (root / "image.bin").write_bytes(b"\0" + bad.encode())
            (root / "folder").mkdir()
            got = scan(root, [*files, "image.bin", "folder", "gone.txt"])
        self.assertEqual(sorted(got), sorted(set(files) - {"fine.sh"}))
        self.assertEqual((got["notes.rst"], got[ME]), ([bad.strip()], [bad.strip()]))

    def test_no_tracked_file_has_one(self):
        names = tracked(ROOT)
        for mine in (ME, "tools/root_delete.py"):
            self.assertIn(mine, names)
        self.assertEqual(scan(ROOT, names), {})

    def test_a_tree_with_no_repository_is_read_file_by_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("a.txt", "sub/b.sh", ".git/config", "sub/__pycache__/c.pyc"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(sh("@ -rf /srv/x\n"))
            self.assertEqual(tracked(root), ["a.txt", "sub/b.sh"])
            self.assertEqual(sorted(scan(root, tracked(root))), ["a.txt", "sub/b.sh"])

    def test_the_rule_before_this_review_missed_what_it_now_reads(self):
        # The first rule, kept as it was written, so each fix has a case that rule let through.
        import re
        first = re.compile(r"(?<![A-Za-z0-9_.-])rm\s+-[A-Za-z]*[rR][A-Za-z]*\s+(?:[^\s;&|<>#]+\s+)*?/[A-Za-z0-9_.]")
        for line in ("@ -f -r /target/npm-work", '@ -rf "/target/npm-work"', "@ --recursive /target/npm-work",
                     '@ "-rf" /target/npm-work'):
            self.assertIsNone(first.search(sh(line)), line)
            self.assertEqual(found(sh(line)), [sh(line)], line)
        self.assertIsNotNone(first.search(sh("@ -rf /target/npm-work")))


if __name__ == "__main__":
    unittest.main()
