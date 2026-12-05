"""``plain_archive.tar``: a real ``git archive`` that holds every file as committed (#2876).

Real git throughout. The repository sets every attribute ``git archive`` honours; with the
override each member is its blob, and with any one word of the override taken out, some member
is not. So each word is shown to be needed, by git, not by this file's say-so.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import plain_archive  # noqa: E402

ATTRIBUTES = (b"*.ps1 text eol=crlf\n*.cmd eol=crlf\n*.auto text=auto eol=crlf\n*.id ident\n"
              b"*.sub export-subst\nleft.txt export-ignore\ndocs export-ignore\n"
              b"vendor/ export-ignore\n/a/b/exact.txt export-ignore\n"
              b"*.u16 text working-tree-encoding=UTF-16LE\n*.up filter=upper\n")
FILES = {".gitattributes": ATTRIBUTES, "plain.txt": b"p\n", "run.ps1": b"a\nb\n",
         "go.cmd": b"a\nb\n", "t.auto": b"a\nb\n", "mixed.ps1": b"a\r\nb\n", "k.id": b"x\n$Id$\n",
         "stamp.sub": b"$Format:%H$\n", "left.txt": b"gone\n", "docs/a/d.md": b"d\n",
         "vendor/v.c": b"v\n", "a/b/exact.txt": b"e\n", "wide.u16": b"hi\n", "shout.up": b"quiet\n",
         "sub/.gitattributes": b"*.txt text eol=crlf\ninner.md export-ignore\n",
         "sub/s.txt": b"a\nb\n", "sub/inner.md": b"i\n"}
# Which files each word of the override keeps as committed.
KEEPS = {"-text": {"run.ps1", "go.cmd", "t.auto", "mixed.ps1", "sub/s.txt"}, "-ident": {"k.id"},
         "-export-subst": {"stamp.sub"}, "-working-tree-encoding": {"wide.u16"},
         "-filter": {"shout.up"},
         "-export-ignore": {"left.txt", "docs/a/d.md", "vendor/v.c", "a/b/exact.txt",
                            "sub/inner.md"}}


class Git:
    """What ``plain_archive.tar`` needs of ``safe_push._Isolated``: a bare repository and run_rc."""

    def __init__(self, case: unittest.TestCase):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.bare = pathlib.Path(temp.name) / "objects.git"
        self.run("init", "-q", "--bare", str(self.bare))
        self.run("--git-dir", str(self.bare), "config", "filter.upper.smudge", "tr a-z A-Z")
        for name, content in FILES.items():      # blobs exactly as given, whatever the attributes
            oid = self.run("--git-dir", str(self.bare), "hash-object", "-w", "--stdin",
                           "--no-filters", stdin=content).decode().strip()
            self.run("--git-dir", str(self.bare), "update-index", "--add", "--cacheinfo",
                     f"100644,{oid},{name}")
        self.tree = self.run("--git-dir", str(self.bare), "write-tree").decode().strip()
        self.commit = self.run("--git-dir", str(self.bare), "-c", "user.name=t", "-c",
                               "user.email=t@example.invalid", "commit-tree", "-m", "one",
                               self.tree).decode().strip()

    def run(self, *args: str, stdin: bytes = b"") -> bytes:
        return subprocess.run(["git", "-c", "core.autocrlf=false", *args], input=stdin,
                              check=True, capture_output=True).stdout

    def run_rc(self, *args: str) -> tuple[int, bytes]:
        done = subprocess.run(["git", *args], capture_output=True)
        return done.returncode, done.stdout

    def differing(self, what: str) -> set[str]:
        """The tree's files that the archive of ``what`` does not hold as their blob."""
        code, archive = plain_archive.tar(self, what, "merge/")
        assert code == 0
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            got = {m.name.split("/", 1)[1]: tar.extractfile(m).read() for m in tar if m.isfile()}
        assert set(got) <= set(FILES), set(got) - set(FILES)
        return {name for name, content in FILES.items() if got.get(name) != content}


class PlainArchive(unittest.TestCase):
    def setUp(self):
        self.git = Git(self)

    def test_every_file_is_archived_as_committed_for_a_tree_and_for_a_commit(self):
        self.assertEqual(self.git.differing(self.git.tree), set())
        self.assertEqual(self.git.differing(self.git.commit), set())

    def test_each_word_of_the_override_is_what_keeps_its_files_as_committed(self):
        words = plain_archive.OVERRIDE.split()
        self.assertEqual(words[0], "*")
        self.assertEqual(set(words[1:]), set(KEEPS))
        for word, files in KEEPS.items():
            line = " ".join(w for w in words if w != word) + "\n"
            with self.subTest(word), mock.patch.object(plain_archive, "OVERRIDE", line):
                self.assertEqual(self.git.differing(self.git.commit), files)

    def test_with_no_override_git_changes_every_one_of_them(self):
        with mock.patch.object(plain_archive, "OVERRIDE", ""):
            self.assertEqual(self.git.differing(self.git.commit),
                             set().union(*KEEPS.values()))
            # a bare tree has no commit to stamp, the one thing git leaves alone here
            self.assertEqual(self.git.differing(self.git.tree),
                             set().union(*KEEPS.values()) - {"stamp.sub"})

    def test_the_override_exists_only_while_the_archive_is_made(self):
        override = self.git.bare / "info" / "attributes"
        seen = []
        real = self.git.run_rc
        self.git.run_rc = lambda *args: (seen.append(override.read_text()), real(*args))[1]
        plain_archive.tar(self.git, self.git.tree, "merge/")
        self.assertEqual(seen, [plain_archive.OVERRIDE])
        self.assertFalse(override.exists())
        self.git.run_rc = mock.Mock(side_effect=RuntimeError("git died"))
        with self.assertRaises(RuntimeError):
            plain_archive.tar(self.git, self.git.tree, "merge/")
        self.assertFalse(override.exists())

    def test_a_failed_archive_is_reported_not_raised(self):
        code, _ = plain_archive.tar(self.git, "0" * 40, "merge/")
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
