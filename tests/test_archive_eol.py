"""An archive that differs from its tree only by line endings is exported as committed (#2873).

GitHub's tarball is a ``git archive``, and ``git archive`` applies ``.gitattributes``: under
``eol=crlf`` a file committed with LF comes out with CRLF. The export used to refuse the whole
repository for it. So the archives here are made by real ``git archive``, not by hand: what is
tested is what git does, and each case is checked against ``git cat-file`` of the same commit.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_trusted_fetch  # noqa: E402  its fixture: a GitHub-shaped transport on loopback
from diaktoros import trusted_fetch  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

DIFFERS = "archive differs from the tree"
ATTRIBUTES = (b"*.ps1 text eol=crlf\n*.auto text=auto eol=crlf\n*.id ident\n"
              b"*.sub export-subst\nleft-out.txt export-ignore\n"
              b"*.u16 text working-tree-encoding=UTF-16LE\n")
# Blobs exactly as committed. The first group comes out of the archive changed and must be
# exported as it is here; the second comes out unchanged.
CONVERTED = {"lf.ps1": b"a\nb\n", "only-newlines.ps1": b"\n\n\n", "lone-cr.ps1": b"a\rb\n",
             "sub/deep.ps1": b"x\n", "t.auto": b"a\nb\n"}
UNCHANGED = {"plain.txt": b"a\nb\n", "crlf-committed.ps1": b"a\r\nb\r\n", "empty.ps1": b"",
             "no-newline.ps1": b"no newline", "binary.bin": b"\x00\r\n\x00\n",
             ".gitattributes": ATTRIBUTES}
# Blobs whose archive member cannot be turned back into them, and why. Read by id when the
# export has GitHub to ask, refused when it has not.
REFUSED = {"mixed.ps1": b"a\r\nb\nc\r\n",        # CRLF and LF both: which CRs were added?
           "keyword.id": b"x\n$Id$\n",           # ident expands $Id$
           "stamp.sub": b"$Format:%H$\n",        # export-subst writes the commit id
           "left-out.txt": b"gone\n",            # export-ignore: not in the archive at all
           "wide.u16": b"hi\n"}                  # re-encoded to UTF-16


class Repo:
    """A real repository whose blobs are stored exactly as given, whatever the attributes."""

    def __init__(self, case: unittest.TestCase, files: dict[str, bytes]):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.git("init", "-q", ".")
        for name, content in files.items():
            oid = self.git("hash-object", "-w", "--stdin", "--no-filters", stdin=content)
            self.git("update-index", "--add", "--cacheinfo", f"100644,{oid.decode().strip()},{name}")
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid",
                 "commit", "-q", "-m", "one")

    def git(self, *args: str, stdin: bytes = b"") -> bytes:
        return subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=self.root,
                              input=stdin, check=True, capture_output=True).stdout

    def archive(self) -> bytes:
        return self.git("archive", "--format=tar", "--prefix=acme-widgets-aaaaaaa/", "HEAD")

    def entries(self) -> list[tuple[str, str, int, bool]]:
        found = []
        for line in self.git("ls-tree", "-r", "-l", "-z", "HEAD").split(b"\0")[:-1]:
            meta, name = line.split(b"\t", 1)
            mode, _kind, oid, size = meta.split()
            found.append((name.decode(), oid.decode(), int(size), mode == b"100755"))
        return found


def members(archive: bytes) -> dict[str, bytes]:
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        return {m.name.split("/", 1)[1]: tar.extractfile(m).read() for m in tar if m.isfile()}


class WhatGitArchiveDoes(unittest.TestCase):
    """The premise, pinned: if git stops converting these, the tests below prove nothing."""

    def test_each_case_leaves_the_archive_as_this_file_says_it_does(self):
        files = {**CONVERTED, **UNCHANGED, **REFUSED}
        got = members(Repo(self, files).archive())
        for name in CONVERTED:
            self.assertNotEqual(got[name], files[name], name)
        for name in UNCHANGED:
            self.assertEqual(got[name], files[name], name)
        self.assertNotIn("left-out.txt", got)
        for name in set(REFUSED) - {"left-out.txt"}:
            self.assertNotEqual(got[name], files[name], name)
        self.assertEqual(got["lf.ps1"], b"a\r\nb\r\n")
        self.assertEqual(got["mixed.ps1"], b"a\r\nb\r\nc\r\n")


class Export(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = pathlib.Path(temp.name) / "repo"
        self.out.mkdir()

    def extract(self, files: dict[str, bytes]) -> Repo:
        repo = Repo(self, files)
        trusted_fetch._extract(repo.archive(), self.out, repo.entries())
        return repo

    def test_an_archive_differing_only_by_line_endings_is_exported_as_committed(self):
        files = {**CONVERTED, **UNCHANGED}
        repo = self.extract(files)
        exported = {p.relative_to(self.out).as_posix(): p.read_bytes()
                    for p in self.out.rglob("*") if p.is_file()}
        self.assertEqual(exported, files)
        for name in files:                      # and against git itself, not this file's table
            self.assertEqual(exported[name], repo.git("cat-file", "blob", f"HEAD:{name}"), name)

    def test_with_nobody_to_ask_each_such_difference_is_refused_naming_what_can_cause_it(self):
        # No reader: the merged-tree export's backstop (trusted_turn, generated), should its
        # archive ever differ despite plain_archive. A changed member and a missing one get the
        # same refusal, and it names every attribute tested here.
        self.assertEqual(trusted_fetch._DIFFERS, "archive differs from the tree "
                         "(.gitattributes can cause it: export-subst, ident, export-ignore, "
                         "working-tree-encoding, or eol=crlf on a file that holds both line endings)")
        for name, content in REFUSED.items():
            with self.subTest(name), self.assertRaises(FetchDenied) as caught:
                self.setUp()
                self.extract({".gitattributes": ATTRIBUTES, "plain.txt": b"ok\n", name: content})
            self.assertEqual(str(caught.exception), trusted_fetch._DIFFERS, name)

    def test_what_cannot_be_undone_is_read_by_id_and_only_that(self):
        files = {**CONVERTED, **UNCHANGED, **REFUSED, "docs/a/left.md": b"deep\n"}
        files[".gitattributes"] = ATTRIBUTES + b"docs export-ignore\n"
        repo = Repo(self, files)
        asked = []

        def blob(oid, length):
            asked.append((oid, length))
            return repo.git("cat-file", "blob", oid)
        entries = [(name, oid, size, name in ("left-out.txt", "stamp.sub"))
                   for name, oid, size, _ in repo.entries()]
        trusted_fetch._extract(repo.archive(), self.out, entries, blob=blob)
        exported = {p.relative_to(self.out).as_posix(): p.read_bytes()
                    for p in self.out.rglob("*") if p.is_file()}
        self.assertEqual(exported, files)
        want = {name: (oid, size) for name, oid, size, _ in entries}
        self.assertEqual(sorted(asked), sorted(want[n] for n in [*REFUSED, "docs/a/left.md"]))
        modes = {n: (self.out / n).stat().st_mode & 0o777 for n in files}
        self.assertEqual({n for n, m in modes.items() if m == 0o755}, {"left-out.txt", "stamp.sub"})
        self.assertEqual(set(modes.values()), {0o644, 0o755})

    def test_an_answer_that_is_not_the_blob_is_refused_for_a_changed_file_and_a_missing_one(self):
        for name in ("stamp.sub", "left-out.txt"):
            for answer in (b"other\n", REFUSED[name] + b"x", b"", None, REFUSED[name].decode()):
                with self.subTest(name=name, answer=answer), \
                        self.assertRaisesRegex(FetchDenied, "blob differs from its id"):
                    self.setUp()
                    repo = Repo(self, {".gitattributes": ATTRIBUTES, name: REFUSED[name]})
                    trusted_fetch._extract(repo.archive(), self.out, repo.entries(),
                                           blob=lambda _oid, _length, *, answer=answer: answer)

    def test_a_file_the_archive_leaves_out_counts_against_the_byte_bound(self):
        repo = Repo(self, {".gitattributes": ATTRIBUTES, "left-out.txt": b"gone\n"})
        blob = lambda oid, _length: repo.git("cat-file", "blob", oid)   # noqa: E731
        size = sum(length for _, _, length, _ in repo.entries())
        with mock.patch.object(trusted_fetch, "_MAX_BYTES", size):
            trusted_fetch._extract(repo.archive(), self.out, repo.entries(), blob=blob)
        self.setUp()
        with mock.patch.object(trusted_fetch, "_MAX_BYTES", size - 1), \
                self.assertRaisesRegex(FetchDenied, "tree exceeds export bounds"):
            trusted_fetch._extract(repo.archive(), self.out, repo.entries(), blob=blob)

    def test_the_executable_bit_and_private_mode_survive_the_rewrite(self):
        repo = Repo(self, {".gitattributes": ATTRIBUTES, "run.ps1": b"a\n", "data.ps1": b"b\n"})
        entries = [(name, oid, size, name == "run.ps1") for name, oid, size, _ in repo.entries()]
        trusted_fetch._extract(repo.archive(), self.out, entries)
        self.assertEqual((self.out / "run.ps1").read_bytes(), b"a\n")
        self.assertEqual((self.out / "run.ps1").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.out / "data.ps1").stat().st_mode & 0o777, 0o644)


class WriteBlob(unittest.TestCase):
    """The rule itself, on members no honest archive would hold."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.target = pathlib.Path(temp.name) / "f"

    def write(self, member: bytes, blob: bytes, room: int = 1 << 20) -> int:
        oid = hashlib.sha1(b"blob %d\0" % len(blob) + blob).hexdigest()
        return trusted_fetch._write_blob(io.BytesIO(member), self.target, oid, len(blob), room)

    def refused(self, member: bytes, blob: bytes, why: str = DIFFERS, **kw) -> None:
        self.target.unlink(missing_ok=True)
        with self.assertRaisesRegex(FetchDenied, why):
            self.write(member, blob, **kw)

    def test_only_the_committed_bytes_are_ever_accepted(self):
        blob = b"one\ntwo\n"
        self.assertEqual(self.write(blob, blob), len(blob))
        self.assertEqual(self.target.read_bytes(), blob)
        self.target.unlink()
        self.assertEqual(self.write(b"one\r\ntwo\r\n", blob), len(blob) + 2)   # counted as read
        self.assertEqual(self.target.read_bytes(), blob)
        self.refused(b"one\r\nTWO\r\n", blob)        # right length once converted, wrong bytes
        self.refused(b"one\ntwo\r\n", b"one\r\ntwo\n")  # CRLF moved: converts to something else
        self.refused(b"one\ntwo", blob)              # shorter than the blob
        self.refused(b"ONE\ntwo\n", blob)            # same length, tampered
        self.refused(blob + b"\r\n", blob)           # a line added
        self.refused(blob.replace(b"\n", b"\r\r\n"), blob)   # not what eol=crlf writes
        self.refused(b"\r\n", b"")                   # an empty blob has no line to convert
        self.refused(b"x" * 17, blob)                # more than twice the blob: not read back

    def test_a_member_too_long_to_be_a_conversion_is_refused_without_being_read_back(self):
        # The hash decides what is accepted; this only keeps a huge wrong member out of memory.
        with mock.patch.object(pathlib.Path, "read_bytes") as read_back:
            self.refused(b"x" * 17, b"one\ntwo\n")
            self.refused(b"one\ntwo", b"one\ntwo\n")
        read_back.assert_not_called()

    def test_the_length_is_checked_apart_from_the_hash(self):
        # A hash that agreed with anything would still not let a member of another length in.
        class Agrees:
            def __init__(self, oid): self.oid = oid
            def update(self, _data): pass
            def hexdigest(self): return self.oid
        blob = b"one\ntwo\n"
        oid = hashlib.sha1(b"blob %d\0" % len(blob) + blob).hexdigest()
        with mock.patch.object(trusted_fetch.hashlib, "sha1", lambda _header: Agrees(oid)):
            self.assertEqual(self.write(blob, blob), len(blob))
            for member in (blob + b"X", blob[:-1], b"one\r\ntwo\r\nX", b"one\r\ntwo\r\n\n"):
                self.refused(member, blob)

    def test_a_member_is_counted_against_the_bound_at_its_size_in_the_archive(self):
        blob, member = b"\n" * 100, b"\r\n" * 100
        self.assertEqual(self.write(member, blob, room=200), 200)
        self.refused(member, blob, "tree exceeds export bounds", room=199)
        self.refused(blob, blob, "tree exceeds export bounds", room=99)


class BlobReader(unittest.TestCase):
    """``_blob_reader``: one bounded, authenticated read per blob, and what it will not accept."""

    BLOB = b"$Format:%H$\n"
    OID, SIZE = hashlib.sha1(b"blob %d\0" % len(BLOB) + BLOB).hexdigest(), len(BLOB)

    def read(self, answer, oid=OID, length=SIZE, reader=None):
        self.calls = []

        def request(loop, path, login, limit, accept):
            self.calls.append((loop, path, login, limit, accept))
            return answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        with mock.patch.object(trusted_fetch, "_request", side_effect=request):
            return (reader or trusted_fetch._blob_reader("LOOP", "acme/widgets", "reader"))(oid, length)

    def github(self, **changes):
        encoded = base64.encodebytes(self.BLOB).decode()            # newlines in it, as GitHub's
        return {"sha": self.OID, "size": len(self.BLOB), "encoding": "base64",
                "content": encoded, **changes}

    def test_it_asks_github_for_that_blob_as_the_reader_within_a_bound_on_the_answer(self):
        self.assertEqual(self.read(self.github()), self.BLOB)
        self.assertEqual(self.calls, [("LOOP", f"/repos/acme/widgets/git/blobs/{self.OID}", "reader",
                                       2 * len(self.BLOB) + 4096, "application/vnd.github+json")])

    def test_an_answer_that_is_not_that_blob_in_base64_is_refused(self):
        for answer in (self.github(sha="0" * 40), self.github(encoding="utf-8"),
                       self.github(content=None), self.github(content="a"), [self.github()],
                       b"not json"):
            with self.subTest(answer=answer), \
                    self.assertRaisesRegex(FetchDenied, "invalid (blob|GitHub) response"):
                self.read(answer)

    def test_past_either_bound_it_refuses_naming_the_attributes_and_asks_nothing(self):
        reader = trusted_fetch._blob_reader("LOOP", "acme/widgets", "reader")
        for _ in range(trusted_fetch._MAX_BLOB_READS):
            self.assertEqual(self.read(self.github(), reader=reader), self.BLOB)
        with self.assertRaises(FetchDenied) as caught:
            self.read(self.github(), reader=reader)
        self.assertEqual(self.calls, [])
        self.assertEqual(str(caught.exception), "archive differs from the tree in more files, or "
                         "larger ones, than are read one by one (.gitattributes can cause it: "
                         "export-subst, ident, export-ignore, working-tree-encoding, or eol=crlf "
                         "on a file that holds both line endings)")
        self.assertEqual(self.read(self.github(), length=len(self.BLOB)), self.BLOB)   # a new one
        for length, allowed in ((trusted_fetch._MAX_BLOB_READ, True),
                                (trusted_fetch._MAX_BLOB_READ + 1, False)):
            reader = trusted_fetch._blob_reader("LOOP", "acme/widgets", "reader")
            if allowed:
                self.read(self.github(), length=length, reader=reader)
                self.assertEqual(self.calls[0][3], 2 * length + 4096)
            else:
                with self.assertRaisesRegex(FetchDenied, "one by one"):
                    self.read(self.github(), length=length, reader=reader)
                self.assertEqual(self.calls, [])


class StagedThroughTheWholePath(unittest.TestCase):
    """Not only ``_extract``: the loop's ``stage`` with a real converted archive on the wire."""

    def test_a_repository_with_eol_crlf_is_staged_and_holds_the_committed_bytes(self):
        fx = test_trusted_fetch.TrustedFetchTests(
            "test_exact_export_no_credentials_and_three_head_checks")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        files = {".gitattributes": ATTRIBUTES, "install.ps1": b"Write-Host hi\nexit 0\n"}
        repo = Repo(self, files)
        fx.tree = {**fx.tree, "tree": [
            {"path": name, "mode": "100644", "type": "blob", "sha": oid, "size": size}
            for name, oid, size, _ in repo.entries()]}
        fx.tarball = repo.archive()
        self.assertEqual(members(fx.tarball)["install.ps1"], b"Write-Host hi\r\nexit 0\r\n")
        checkout = fx.stage()
        self.assertEqual((checkout / "install.ps1").read_bytes(), files["install.ps1"])
        self.assertEqual((checkout / ".gitattributes").read_bytes(), ATTRIBUTES)
        self.assertFalse([path for path, *_ in fx.calls if "/git/blobs/" in path],
                         "line endings alone cost no extra call")

    def staged(self, files, serve):
        fx = test_trusted_fetch.TrustedFetchTests(
            "test_exact_export_no_credentials_and_three_head_checks")
        fx.setUp()
        self.addCleanup(fx.doCleanups)
        repo = Repo(self, files)
        fx.tree = {**fx.tree, "tree": [
            {"path": name, "mode": "100644", "type": "blob", "sha": oid, "size": size}
            for name, oid, size, _ in repo.entries()]}
        fx.tarball = repo.archive()
        asked = []

        def blobs(loop, path, login, limit, accept):
            if "/git/blobs/" not in path:
                return None
            asked.append((path.rsplit("/", 1)[1], login))
            data = serve(repo.git("cat-file", "blob", path.rsplit("/", 1)[1]))
            return json.dumps({"sha": path.rsplit("/", 1)[1], "encoding": "base64",
                               "content": base64.encodebytes(data).decode()}).encode()
        return fx, repo, asked, blobs

    def test_keywords_ignored_files_and_mixed_endings_are_staged_by_reading_those_blobs(self):
        files = {".gitattributes": ATTRIBUTES, "install.ps1": b"a\nb\n", **REFUSED}
        fx, repo, asked, blobs = self.staged(files, lambda data: data)
        checkout = fx.stage(blobs)
        self.assertEqual({p.relative_to(checkout).as_posix(): p.read_bytes()
                          for p in checkout.rglob("*") if p.is_file()}, files)
        ids = {name: oid for name, oid, _, _ in repo.entries()}
        self.assertEqual(sorted(asked), sorted((ids[name], "reader") for name in REFUSED))

    def test_a_blob_read_that_is_not_the_blob_stages_nothing(self):
        files = {".gitattributes": ATTRIBUTES, "stamp.sub": REFUSED["stamp.sub"]}
        fx, _repo, _asked, blobs = self.staged(files, lambda data: data + b"tampered")
        with self.assertRaisesRegex(FetchDenied, "blob differs from its id"):
            fx.stage(blobs)
        self.assertFalse((fx.root / "sandbox").exists())
        self.assertFalse(any(fx.root.glob(".review-trusted-*")))


if __name__ == "__main__":
    unittest.main()
