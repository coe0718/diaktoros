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
    def test_a_line_with_the_name_a_recursive_flag_and_a_rooted_path_is_a_hit_however_joined(self):
        for line in ("@ -rf /target/npm-work", "x; @ -fr -- /srv/copy", "@ -R one /opt/two",
                     "if [ -e /a ]; then chmod -R u+w /a; @ -rf /a; fi",
                     "@ -f -r /target/npm-work", '@ -rf "/target/npm-work"', "@ -rf '/srv/x'",
                     "@ --recursive /target/npm-work", "@ --force --recursive -- /opt/x",
                     "@ -r -f -- \"/a b\"", "@ -rf /", "@ -rf /tmp/scratch", "@ /srv/x -rf",
                     '@ "-rf" /target/npm-work', "@ '-r' '-f' /srv/x", '@ -r"f" /srv/x',
                     '@ "--recursive" "/srv/x"', '"@" -rf /srv/x', "\\@ -rf /srv/x",
                     "@ -rf \\/srv/x", "'@' '-rf' '/'", '"@ -rf " + "/target"', '["@", "-rf", "/srv/x"]',
                     # Redirections, wherever they are written (review F5, F6, F8).
                     "@ -rf 2>/dev/null /target/npm-work", "@ -rf </dev/null /target/npm-work",
                     "@ -rf 2> /dev/null /srv/x", "@ >/dev/null 2>&1 -rf /srv/x", "@ -rf &>/dev/null /srv/x",
                     "@ -rf>/dev/null /target/npm-work", "@ -r>/dev/null -f /srv/x", "@ -rf /srv/x>/dev/null",
                     "@>/dev/null -rf /target/npm-work", "@</dev/null -rf /srv/x", "@&>/dev/null -rf /srv/x",
                     "@ 2>/dev/null -rf /srv/x", "@\t-rf\t/srv/x",
                     # The long flag cut short, as the command takes it; the command by its path.
                     "@ --recurs /srv/x", "@ --r --force /srv/x", "/bin/@ -rf /srv/x", "command @ -fR /srv/x",
                     # One slash or several (review F9).
                     "@ -rf //target/npm-work", "@ -rf ///srv/x", '@ -rf "//srv/x"', "@ -rf //", "@ -rf dist //",
                     "@ -rf --target=//srv/x", "@ -rf -/srv/x", "@ -rf dist # https://example.com/x",
                     # The streams are paths from the root like any other (review F7).
                     "@ -rf /dev/null", "@ -rf /dev/tty", "@ -rf -- /dev/stderr",
                     # A rooted path inside something else on the line.
                     "@ -rf --target=/srv/x", "@ -rf ${X:-/srv/x}", "@ -rf {/srv/x,/opt/y}", "@ -rf $(echo /srv/x)",
                     "(@ -rf /srv/x)", "exec @ -rf /srv/x", "then @ -rf /srv/x; fi", "@ -rf /srv/x&", "@ -rf /srv/x|cat",
                     # Stricter than a shell, on purpose: nothing after the name is parsed.
                     "@ -rf dist 2>/dev/null", "@ -rf dist >/srv/log", '@ -rf "$a" # /etc',
                     "@ -rf dist; ls /etc", "@ -rf dist && cat /etc/hosts", "@ -rf dist | tee /srv/x"):
            self.assertEqual(found(sh(line)), [sh(line)], line)
        self.assertEqual(found(sh("@ -rf \\\n  /target/npm-work")), [sh("@ -rf    /target/npm-work")])
        self.assertEqual(found(sh("@ -rf \\\r\n  /srv/x\r\n")), [sh("@ -rf    /srv/x")])

    def test_a_line_missing_one_of_the_three_is_left_alone(self):
        for line in ('@ -rf "$copy"', "@ -rf node_modules", "@ -rf dist build", "@ -rf -- {shlex.quote(str(raw))}",
                     "@ -rf a/b", "@ -rf ./a/b", "@ -rf ../a", "@ -rf ~/a", "@ -rf $dir/a", "@ -rf ${dir}/a",
                     '@ -rf "$(pwd)"/a', "@ -rf dist/", "@ -rf */cache", "@ -rf dist 2>&1", "@ -rf a//b",
                     "@ -rf dist/ build//", "@ -rf ./a//b/", "@ -rf $dir//a",
                     # No recursive flag.
                     "@ -f /target/npm-installed", '@ "-f" /srv/x', "@ /srv/x", "@ -f>/dev/null /srv/x",
                     "@ -f /srv/x-r", "@ /srv/a-rf/b", "@ --force --verbose /srv/x", "@ --no-preserve-root /srv/x",
                     # Not the command: another word, or the flag and path come before it.
                     "chmod -R u+w /target/npm-work", "platform -r /etc", "confirm -r /x", "perfo@ -rf /x",
                     "@s -rf /x", "x.@ -rf /x", "ls -R /etc; @ dist", '"-rf " + "/target"'):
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

    def test_the_rules_before_this_one_each_missed_a_form_it_reads(self):
        # The first rule, kept as it was written, and the forms each later round found.
        import re
        first = re.compile(r"(?<![A-Za-z0-9_.-])rm\s+-[A-Za-z]*[rR][A-Za-z]*\s+(?:[^\s;&|<>#]+\s+)*?/[A-Za-z0-9_.]")
        for line in ("@ -f -r /target/npm-work", '@ -rf "/target/npm-work"', "@ --recursive /target/npm-work",
                     '@ "-rf" /target/npm-work', "@ -rf 2>/dev/null /target/npm-work",
                     "@ -rf>/dev/null /target/npm-work", "@>/dev/null -rf /target/npm-work"):
            self.assertIsNone(first.search(sh(line)), line)
            self.assertEqual(found(sh(line)), [sh(line)], line)
        self.assertIsNotNone(first.search(sh("@ -rf /target/npm-work")))

if __name__ == "__main__":
    unittest.main()
