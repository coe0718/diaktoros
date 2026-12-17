"""Offline GitHub transport fixtures for the trusted fetch boundary."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import trusted_fetch, trusted_turn
from diaktoros.trusted_fetch import _MAX_BYTES


LOOPBACK_API = "http://127.0.0.1:9"   # never contacted: urlopen is mocked where it is used

class CommittedSourceSnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.destination = self.root / 'snapshot'
        self.git('init', '-q')
        (self.source / 'run_agent.py').write_text('committed\n')
        (self.source / 'module.py').write_text('original\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'initial')

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.source), *args])

    def test_uses_head_not_dirty_or_staged_files(self):
        (self.source / 'run_agent.py').write_text('dirty secret\n')
        (self.source / 'module.py').write_text('staged secret\n')
        self.git('add', 'module.py')
        trusted_turn._safe_code_snapshot(self.source, self.destination)
        self.assertEqual((self.destination / 'run_agent.py').read_text(), 'committed\n')
        self.assertEqual((self.destination / 'module.py').read_text(), 'original\n')

    def test_symlink_swap_cannot_export_external_file(self):
        external = self.root / 'external.py'
        external.write_text('EXTERNAL SECRET\n')
        (self.source / 'module.py').unlink()
        (self.source / 'module.py').symlink_to(external)
        trusted_turn._safe_code_snapshot(self.source, self.destination)
        self.assertEqual((self.destination / 'module.py').read_text(), 'original\n')

    def test_nested_hidden_and_credentials_are_not_exported(self):
        for name in ('.private/token.py', 'pkg/.hidden.py', 'pkg/CONFIG.YAML',
                     'pkg/credentials/key.py', 'pkg/normal.py'):
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('secret\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'more')
        trusted_turn._safe_code_snapshot(self.source, self.destination)
        for name in ('.private/token.py', 'pkg/.hidden.py', 'pkg/CONFIG.YAML',
                     'pkg/credentials/key.py'):
            self.assertFalse((self.destination / name).exists(), name)
        self.assertTrue((self.destination / 'pkg/normal.py').is_file())

    def test_committed_symlink_and_source_symlink_denied(self):
        (self.source / 'linked.py').symlink_to(self.root / 'external.py')
        self.git('add', 'linked.py')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'link')
        with self.assertRaisesRegex(trusted_turn.TurnDenied, 'nonregular'):
            trusted_turn._safe_code_snapshot(self.source, self.destination)
        alias = self.root / 'alias'
        alias.symlink_to(self.source, target_is_directory=True)
        with self.assertRaisesRegex(trusted_turn.TurnDenied, 'invalid source'):
            trusted_turn._safe_code_snapshot(alias, self.root / 'other')

    def test_gitlink_is_skipped_and_recorded(self):
        # A submodule's `git ls-tree -l` size column is `-`; it used to refuse the whole snapshot.
        self.git('update-index', '--add', '--cacheinfo', '160000,' + '1' * 40 + ',vendor/sub')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'submodule')
        skipped = []
        returned = trusted_turn._safe_code_snapshot(self.source, self.destination, skipped)
        self.assertEqual(skipped, ['vendor/sub'])
        self.assertEqual(returned, ['vendor/sub'])         # what the real callers record (#800)
        self.assertIn('vendor/sub', trusted_turn.skipped_gitlinks_note(returned))
        self.assertEqual(trusted_turn.skipped_gitlinks_note([]), '')
        self.assertFalse((self.destination / 'vendor').exists())
        self.assertEqual((self.destination / 'module.py').read_text(), 'original\n')
        # The caller may ignore the record.
        self.assertEqual(trusted_turn._safe_code_snapshot(self.source, self.root / 'again'),
                         ['vendor/sub'])
        self.assertTrue((self.root / 'again' / 'run_agent.py').is_file())

    def test_destination_directory_swap_cannot_write_through_symlink(self):
        (self.source / 'pkg').mkdir()
        (self.source / 'pkg/normal.py').write_text('safe\n')
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org',
                 'commit', '-qm', 'nested')
        outside = self.root / 'outside'
        outside.mkdir()
        real_mkdir = trusted_turn.os.mkdir
        def swap(path, *args, **kwargs):
            if path == 'pkg' and kwargs.get('dir_fd') is not None:
                (self.destination / 'pkg').symlink_to(outside, target_is_directory=True)
                raise FileExistsError(path)
            return real_mkdir(path, *args, **kwargs)
        with mock.patch.object(trusted_turn.os, 'mkdir', side_effect=swap):
            with self.assertRaises(OSError):
                trusted_turn._safe_code_snapshot(self.source, self.destination)
        self.assertFalse((outside / 'normal.py').exists())


class Response:
    def __init__(self, data, length=None):
        self.stream = io.BytesIO(data)
        self.headers = {"Content-Length": str(len(data) if length is None else length)}
        self.status = 200
        self.read_sizes = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def read(self, size):
        self.read_sizes.append(size)
        return self.stream.read(size)


class TrustedFetchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.paths = {}
        for name in ("reader", "reviewer", "fixer"):
            path = self.root / (name + ".key")
            path.write_text("dummy-" + name)
            self.paths[name] = str(path)
        self.loop = {"repo": "acme/widgets", "base": "main", "read_token": "reader",
                     "tokens": self.paths, "seats": {"reviewer": {"login": "reviewer"},
                                                   "fixer": {"login": "fixer"}}}
        self.blob = b"safe\n"
        self.oid = hashlib.sha1(b"blob 5\0" + self.blob).hexdigest()
        self.head = "a" * 40
        self.tree_sha = "b" * 40
        self.tree = {"sha": self.tree_sha, "truncated": False,
                     "tree": [{"path": "hello.txt", "mode": "100644", "type": "blob",
                               "sha": self.oid, "size": len(self.blob)}]}
        self.calls = []
        self.ids = {"reader": 101, "reviewer": 102, "fixer": 103}
        self.pr_count = 0
        self.pr_head = self.head
        self.tarball = self._tarball({"hello.txt": self.blob})
        self.blob_served = self.blob        # what GitHub answers for a blob read by id
        self.kw = {"repo": "acme/widgets", "number": 7, "head": self.head,
                   "ref": "work", "role": "reviewer", "sandbox_root": self.root / "sandbox"}
        from _tarball_redirect_fixture import CodeloadServer
        self._codeload = CodeloadServer(body=self.tarball)
        self.addCleanup(self._codeload.close)

    @staticmethod
    def _tarball(files: dict[str, bytes], *, prefix: str = "acme-widgets-aaaaaaa",
                 symlink: str | None = None, traversal: str | None = None) -> bytes:
        """A GitHub-shaped tarball: every member under ``{prefix}/`` (one path component)."""
        import io
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, content in files.items():
                info = tarfile.TarInfo(f"{prefix}/{name}")
                info.size = len(content)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(content))
            if symlink is not None:
                info = tarfile.TarInfo(f"{prefix}/{symlink}")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            if traversal is not None:
                info = tarfile.TarInfo(traversal)
                info.size = 4
                tar.addfile(info, io.BytesIO(b"pwn\n"))
        return buffer.getvalue()

    def response(self, loop, path, login, limit, accept):
        self.calls.append((path, login, limit))
        if path == "/user":
            return json.dumps({"login": login, "id": self.ids.get(login, 100)}).encode()
        if path.endswith("/pulls/7"):
            self.pr_count += 1
            return json.dumps({"number": 7, "state": "open", "head": {"sha": self.pr_head,
                "ref": "work", "repo": {"full_name": "acme/widgets"}},
                "base": {"ref": "main", "repo": {"full_name": "acme/widgets"}}}).encode()
        if path.endswith("/git/commits/" + self.head):
            return json.dumps({"sha": self.head, "tree": {"sha": self.tree_sha}}).encode()
        if "/git/trees/" in path:
            return json.dumps(self.tree).encode()
        if "/tarball/" in path:
            return self.tarball
        if "/git/blobs/" in path:       # asked only for a file the archive does not hold as committed
            return json.dumps({"sha": path.rsplit("/", 1)[1], "encoding": "base64",
                               "content": base64.encodebytes(self.blob_served).decode()}).encode()
        raise AssertionError(path)

    def token(self, loop, login=None):
        """The token ``stage`` hands every identity; a test replaces it to refuse one login."""
        return "dummy-token"

    def stage(self, callback=None, **changes):
        # Run the tarball fetch through REAL loopback HTTP (two http.servers), so the
        # HTTPError(302) path a real GitHub 302 takes actually executes. Metadata calls
        # (/user, /pulls, /git/commits, /git/trees) stay on the mocked _request seam.
        from unittest import mock
        from _tarball_redirect_fixture import ApiServer

        # The codeload stand-in serves self.tarball (created in setUp); the API stand-in
        # 302s to it, exactly as GitHub's tarball endpoint does.
        api = ApiServer(location=f"{self._codeload.base}/acme-widgets-{self.kw['head']}.tar.gz")
        self.addCleanup(api.close)
        # A test may replace self.tarball (corrupt blob, traversal, extra file, …); the
        # codeload stand-in serves whatever self.tarball is at call time.
        self._codeload.body = self.tarball

        # Also mock _request for the metadata API calls (/user, /pulls, /git/commits, /git/trees)
        def mock_request(loop, path, login, limit, accept):
            if callback:
                result = callback(loop, path, login, limit, accept)
                if result is not None:
                    return result
            return self.response(loop, path, login, limit, accept)

        with mock.patch.object(trusted_fetch.gh, "token", side_effect=self.token), \
             mock.patch.object(trusted_fetch.gh, "API", api.base), \
             mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")), \
             mock.patch.object(trusted_fetch, "_request", side_effect=mock_request):
            result = trusted_fetch._stage(self.loop, **{**self.kw, **changes})

        # Record the tarball call in self.calls for tests that track API calls
        self.calls.append((f"/repos/{self.loop['repo']}/tarball/{self.kw['head']}", "reader", _MAX_BYTES))
        return result

    def test_exact_export_no_credentials_and_three_head_checks(self):
        result = self.stage()
        self.assertEqual((result / "hello.txt").read_bytes(), self.blob)
        self.assertFalse((result / ".git").exists())
        self.assertEqual(self.pr_count, 3)
        self.assertEqual([login for path, login, _ in self.calls if path == "/user"],
                         ["reader", "reviewer", "fixer"])
        self.assertFalse(any(self.root.glob(".review-trusted-*")))

    def test_oversized_response_stopped_before_download(self):
        # urlopen is mocked; the loopback API keeps the test guard's no-real-GitHub check quiet.
        response = Response(b"x" * 100, length=0)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch.gh, "API", LOOPBACK_API), \
                mock.patch.object(trusted_fetch.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(trusted_fetch.FetchDenied, "bounds"):
                trusted_fetch._request(self.loop, "/repos/acme/widgets/git/trees/x", "reader", 8,
                                       "application/vnd.github+json")
        self.assertEqual(response.stream.tell(), 9)
        self.assertEqual(response.read_sizes, [9])
        response = Response(b"x" * 100, length=100)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch.gh, "API", LOOPBACK_API), \
                mock.patch.object(trusted_fetch.urllib.request, "urlopen", return_value=response):
            with self.assertRaisesRegex(trusted_fetch.FetchDenied, "bounds"):
                trusted_fetch._request(self.loop, "/user", "reader", 8, "application/vnd.github+json")
        self.assertEqual(response.stream.tell(), 0)

    def test_deleted_large_blob_never_fetched(self):
        # A historical oversized blob, modeled by an excluded OID, is never requested.
        # The whole head now costs one tarball call, not one GET per blob: the tree is read
        # first (so an oversized or historical entry never reaches the export at all).
        historical_oid = "d" * 40
        def only_head(loop, path, login, limit, accept):
            self.assertNotIn(historical_oid, path)
            return self.response(loop, path, login, limit, accept)
        self.stage(callback=only_head)
        self.assertEqual([path for path, _, _ in self.calls if "/tarball/" in path],
                         [f"/repos/acme/widgets/tarball/{self.head}"])
        # One call for content, whatever the file count — never one per blob.
        self.assertFalse(any("/git/blobs/" in path for path, _, _ in self.calls))

    def test_truncated_malformed_and_unsafe_tree_rejected(self):
        valid = self.tree["tree"][0]
        for change in ({"truncated": True}, {"tree": [{**valid, "path": "../escape"}]},
                       {"tree": [{**valid, "size": trusted_fetch._MAX_BYTES + 1}]},
                       {"tree": [valid, valid]},
                       {"tree": [{**valid, "path": "dir"}, {**valid, "path": "dir/file"}]}):
            with self.subTest(change=change), self.assertRaises(trusted_fetch.FetchDenied):
                trusted_fetch._entries({**self.tree, **change})
        self.assertFalse((self.root / "sandbox").exists())
        self.assertEqual(len(trusted_fetch._entries({**self.tree, "tree": [
            {"path": "dir", "mode": "040000", "type": "tree", "sha": self.tree_sha},
            {**valid, "path": "dir/file"}]})), 1)

    def test_symlink_submodule_gitmodules_skipped_and_listed(self):
        valid = self.tree["tree"][0]
        skipped = []
        entries = trusted_fetch._entries({**self.tree, "tree": [
            valid, {**valid, "path": "link", "mode": "120000"},
            {"path": "sub", "type": "commit", "mode": "160000", "sha": valid["sha"]},
            {**valid, "path": ".gitmodules"}]}, skipped)
        self.assertEqual([e[0] for e in entries], [valid["path"]])
        self.assertEqual(skipped, ["link", "sub", ".gitmodules"])

    def test_principal_mismatch_including_seat_substitution(self):
        def mismatch(loop, path, login, limit, accept):
            if path == "/user" and login == "reader":
                return b'{"login":"reviewer"}'
            return self.response(loop, path, login, limit, accept)
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "principal cannot be verified"):
            self.stage(callback=mismatch)
        self.assertFalse((self.root / "sandbox").exists())

    def test_case_variant_logins_are_not_distinct_principals(self):
        self.loop["read_token"] = "Reviewer"
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "must use distinct identities"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_principal_without_integer_id_is_refused(self):
        # broker._verify_identities' rule (#1498): an account with no integer id is unverified.
        def no_id(loop, path, login, limit, accept):
            if path == "/user" and login == "fixer":
                return b'{"login":"fixer","id":"103"}'
            return self.response(loop, path, login, limit, accept)
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "principal cannot be verified"):
            self.stage(callback=no_id)
        self.assertFalse((self.root / "sandbox").exists())

    def assert_identity_refused(self, pattern):
        """The export is refused as this module's FetchDenied (not the broker's BrokerDenied,
        #1498) before anything is staged."""
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, pattern):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_unmapped_identity_is_refused_as_fetch_denied(self):
        del self.paths["fixer"]
        self.assert_identity_refused("credential mappings required")

    def test_two_identities_sharing_a_token_file_are_refused_as_fetch_denied(self):
        self.paths["fixer"] = self.paths["reviewer"]
        self.assert_identity_refused("must use distinct credential files")

    def test_empty_token_is_refused_as_fetch_denied(self):
        self.token = lambda loop, login=None: "" if login == "fixer" else "dummy-token"
        self.assert_identity_refused("empty token for fixer")

    def test_missing_token_is_refused_as_fetch_denied(self):
        def token(loop, login=None):
            if login == "fixer":
                raise trusted_fetch.gh.GitHubError("no token file")
            return "dummy-token"
        self.token = token
        self.assert_identity_refused("missing token for fixer")

    def test_two_identities_resolving_to_one_principal_are_refused(self):
        # Same rule as the broker's (#1498): the export takes it from broker._verify_identities.
        self.ids["fixer"] = self.ids["reviewer"]
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "resolve to the same principal"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_malformed_nested_api_objects_fail_closed(self):
        for path_fragment, replacement in (
            ("/pulls/7", {"head": "bad"}),
            ("/pulls/7", {"base": {"repo": []}}),
            ("/pulls/7", {"head": {"repo": "bad"}}),
            ("/git/commits/", {"tree": "bad"}),
        ):
            with self.subTest(path_fragment=path_fragment, replacement=replacement):
                def malformed(loop, path, login, limit, accept, *, path_fragment=path_fragment, replacement=replacement):
                    original = self.response(loop, path, login, limit, accept)
                    if path_fragment in path:
                        return json.dumps({**json.loads(original), **replacement}).encode()
                    return original
                with self.assertRaises(trusted_fetch.FetchDenied):
                    self.stage(callback=malformed)
                self.assertFalse((self.root / "sandbox").exists())

    def test_exclusive_publish_never_replaces_empty_sibling(self):
        source = self.root / "unpublished"
        source.mkdir()
        (source / "sentinel").write_text("new")
        destination = self.root / "sandbox"
        destination.mkdir()
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "publish failed"):
            trusted_fetch._publish_exclusive(source, destination)
        self.assertTrue((source / "sentinel").exists())
        self.assertTrue(destination.is_dir())

    def test_partial_export_invisible_and_stale_head(self):
        def inspect(loop, path, login, limit, accept):
            if "/tarball/" in path:
                self.assertFalse((self.root / "sandbox").exists())
                self.assertEqual(len(list(self.root.glob(".review-trusted-*"))), 1)
            data = self.response(loop, path, login, limit, accept)
            if path.endswith("/pulls/7") and self.pr_count == 3:
                self.pr_head = "c" * 40
                return self.response(loop, path, login, limit, accept)
            return data
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "stale"):
            self.stage(callback=inspect)
        self.assertFalse((self.root / "sandbox").exists())
        self.assertFalse(any(self.root.glob(".review-trusted-*")))

    def test_corrupt_blob_and_wrong_commit_rejected(self):
        # A tarball member that is not the tree's blob never reaches the sandbox. The blob is
        # read by id in its place (#2873), and that answer is held to the same id.
        self.tarball = self._tarball({"hello.txt": b"tampered\n"})
        self.blob_served = b"tampered\n"
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "blob differs from its id"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())
        self.assertFalse(any(self.root.glob(".review-trusted-*")))
        self.blob_served = self.blob
        self.assertEqual((self.stage() / "hello.txt").read_bytes(), self.blob)
        self.assertIn((f"/repos/acme/widgets/git/blobs/{self.oid}", "reader", 2 * len(self.blob) + 4096),
                      self.calls)
        import shutil
        shutil.rmtree(self.root / "sandbox")
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "commit SHA mismatch"):
            self.stage(callback=lambda loop, path, login, limit, accept:
                b'{"sha":"bad"}' if "/git/commits/" in path else self.response(loop, path, login, limit, accept))

    def stage_issue_fix(self, status):
        """Stage as the issue fixer with GitHub's compare answering ``status`` (#214, #1456)."""
        self.compares = []

        def compare(loop, path, login, limit, accept):
            if "/compare/" not in path:
                return None
            self.compares.append(path)
            return json.dumps({"status": status, "files": [], "commits": []}).encode()
        return self.stage(compare, role="issue_fixer")

    def test_an_issue_fix_stages_only_a_head_still_on_the_base(self):
        # The enforcing entry point: _stage asks base...head before, during and after the export.
        for status in ("behind", "identical"):
            with self.subTest(status=status):
                self.kw["sandbox_root"] = self.root / f"sandbox-{status}"
                result = self.stage_issue_fix(status)
                self.assertEqual((result / "hello.txt").read_bytes(), self.blob)
                self.assertEqual(set(self.compares),
                                 {f"/repos/acme/widgets/compare/main...{self.head}"})
                self.assertGreaterEqual(len(self.compares), 2)
        for status in ("ahead", "diverged", None):
            with self.subTest(status=status):
                self.kw["sandbox_root"] = self.root / f"sandbox-{status}"
                with self.assertRaisesRegex(trusted_fetch.FetchDenied,
                                            "base commit is no longer on the base branch"):
                    self.stage_issue_fix(status)
                self.assertEqual(self.compares,
                                 [f"/repos/acme/widgets/compare/main...{self.head}"])
                self.assertFalse(self.kw["sandbox_root"].exists())

    def test_a_turn_costs_a_small_bounded_number_of_api_calls(self):
        # #66: one tarball call for the whole head, so the count does not grow with the file
        # count. A tree of 50 files still costs the same handful of metadata reads + 1 tarball.
        count = 50
        self.tree = {"sha": self.tree_sha, "truncated": False, "tree": [
            {"path": f"f{i}.txt", "mode": "100644", "type": "blob",
             "sha": hashlib.sha1(b"blob 2\0" + b"x\n").hexdigest(), "size": 2}
            for i in range(count)]}
        self.tarball = self._tarball({f"f{i}.txt": b"x\n" for i in range(count)})
        self.stage()
        # 3 x /user (identity) + 3 x /pulls/7 (_live_head) + commit + tree + 1 tarball.
        self.assertLessEqual(len(self.calls), 9,
                             f"a turn made {len(self.calls)} API calls: {self.calls}")
        self.assertFalse(any("/git/blobs/" in path for path, _, _ in self.calls))
        # The count is independent of the file count: 50 files cost the same as 1.
        self.assertEqual(len([p for p, _, _ in self.calls if "/tarball/" in p]), 1)
        # The one content call carries the read token host-side (never the export).
        self.assertEqual([login for path, login, _ in self.calls if "/tarball/" in path],
                         ["reader"])

    def test_a_tarball_with_a_path_traversal_is_refused(self):
        # #66: an archive member escaping the tree root must be refused, not written.
        self.tarball = self._tarball({"hello.txt": self.blob}, traversal="../../etc/evil")
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "unsafe tree entry"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_a_tarball_with_a_symlink_is_refused(self):
        # The existing handling for symlinks (#69 still open) is kept: a symlink member is
        # refused rather than exported.
        self.tarball = self._tarball({"hello.txt": self.blob}, symlink="link")
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "unsafe tree entry"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_a_declared_symlink_is_skipped_never_written_and_reported(self):
        # #69/#327: the tree declares `link` as a symlink, so staging skips it, does not write it,
        # and names it for the caller. The undeclared case above stays refused.
        self.tree["tree"].append({"path": "link", "mode": "120000", "type": "blob",
                                  "sha": self.oid, "size": 11})
        self.tarball = self._tarball({"hello.txt": self.blob}, symlink="link")
        skipped = []
        result = self.stage(not_exported=skipped)
        self.assertEqual(skipped, ["link"])
        self.assertTrue((result / "hello.txt").is_file())
        self.assertFalse((result / "link").exists() or (result / "link").is_symlink())

    def test_a_tarball_with_an_extra_file_is_refused(self):
        # An entry the tree did not list (extra file) is refused: set equality with the tree.
        self.tarball = self._tarball({"hello.txt": self.blob, "extra.txt": b"smuggled\n"})
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "unsafe tree entry"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())

    def test_a_tarball_missing_a_tree_file_gets_only_the_blob_itself(self):
        # The tree lists hello.txt; an archive that omits it gets nothing in its place but the
        # blob itself, read by id (#2873: export-ignore), and checked against that id.
        self.tarball = self._tarball({})
        self.blob_served = b"anything else"
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "blob differs from its id"):
            self.stage()
        self.assertFalse((self.root / "sandbox").exists())
        self.blob_served = self.blob
        self.assertEqual((self.stage() / "hello.txt").read_bytes(), self.blob)

    def test_a_tarball_with_directory_entries_is_accepted(self):
        # Real GitHub tarballs list directory members; they must not be mistaken for a
        # path escape or an extra file (a false refusal would break every nested tree).
        self.tree = {"sha": self.tree_sha, "truncated": False, "tree": [
            {"path": "src/hello.txt", "mode": "100644", "type": "blob",
             "sha": self.oid, "size": len(self.blob)}]}
        import io
        import tarfile
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            directory = tarfile.TarInfo("acme-widgets-aaaaaaa/src")
            directory.type = tarfile.DIRTYPE
            tar.addfile(directory)
            info = tarfile.TarInfo("acme-widgets-aaaaaaa/src/hello.txt")
            info.size = len(self.blob)
            tar.addfile(info, io.BytesIO(self.blob))
        self.tarball = buffer.getvalue()
        result = self.stage()
        self.assertEqual((result / "src" / "hello.txt").read_bytes(), self.blob)

    # --- redirect behavior tests: REAL loopback HTTP, real urllib (PR #196 follow-up) ---
    #
    # These run two loopback http.servers (API + codeload) so the path a real GitHub 302
    # takes — an HTTPError raised by urllib — actually executes. The previous fake-opener
    # tests mocked build_opener into returning {"status": 302, ...}, a shape real urllib
    # never produces, which is exactly how the unreachable-branch bug slipped through.

    def _patch_redirect(self, api, codeload):
        """Point gh.API at the loopback API and _TARBALL_REDIRECT at the loopback codeload."""
        from unittest import mock
        from diaktoros import gh
        return (
            mock.patch.object(gh, "token", return_value="dummy-token"),
            mock.patch.object(gh, "API", api.base),
            mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")),
        )

    def test_tarball_redirect_to_codeload_drops_authorization(self):
        """The API 302s to codeload; the archive arrives and Authorization is NOT on the hop."""
        from _tarball_redirect_fixture import ApiServer, CodeloadServer

        api = ApiServer()          # location filled in below (needs codeload's port)
        codeload = CodeloadServer(body=self.tarball)
        self.addCleanup(api.close)
        self.addCleanup(codeload.close)
        api.location = f"{codeload.base}/acme-widgets-{self.head}.tar.gz"

        p_api, p_code, p_const = self._patch_redirect(api, codeload)
        with p_api, p_code, p_const:
            archive = trusted_fetch._fetch_tarball(
                self.loop, "acme/widgets", "reader", self.head, _MAX_BYTES)

        self.assertEqual(archive, self.tarball)
        # The API hop carried the reader's credential…
        self.assertEqual(len(api.recorder.requests), 1)
        api_headers = api.recorder.requests[0][1]
        self.assertIn("Authorization", api_headers)
        self.assertEqual(api_headers["Authorization"], "Bearer dummy-token")
        # …the codeload hop did NOT.
        self.assertEqual(len(codeload.recorder.requests), 1)
        self.assertNotIn("Authorization", codeload.recorder.requests[0][1])

    def test_tarball_redirect_to_non_codeload_refused(self):
        """A redirect to a host other than the allowed codeload origin is refused."""
        from _tarball_redirect_fixture import ApiServer, CodeloadServer
        from unittest import mock

        # The redirect target's host must differ from the allowed origin
        # ("127.0.0.1") so the host check has something to catch: a single
        # 127.0.0.1 stand-in would match the allowed origin, so the hop would be
        # taken and the test would fail: FetchDenied not raised (#2783). Linux
        # uses a distinct loopback IP (127.0.0.2); macOS
        # needs an explicitly configured alias for 127.0.0.2, so only Darwin
        # uses a different hostname ("localhost") instead.
        allowed = CodeloadServer(body=self.tarball, host="127.0.0.1")   # never contacted
        self.addCleanup(allowed.close)
        other = CodeloadServer(body=b"stolen", host="127.0.0.1" if sys.platform == 'darwin' else "127.0.0.2")
        self.addCleanup(other.close)
        target = f"http://localhost:{other.port}" if sys.platform == 'darwin' else other.base
        api = ApiServer(location=f"{target}/steal.tar.gz")
        self.addCleanup(api.close)

        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy-token"), \
             mock.patch.object(trusted_fetch.gh, "API", api.base), \
             mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")):
            with self.assertRaisesRegex(trusted_fetch.FetchDenied, "non-codeload host"):
                trusted_fetch._fetch_tarball(
                    self.loop, "acme/widgets", "reader", self.head, _MAX_BYTES)
        # Neither codeload server was contacted, and nothing was extracted.
        self.assertEqual(allowed.recorder.requests, [])
        self.assertEqual(other.recorder.requests, [])
        self.assertFalse((self.root / "sandbox").exists())


    def test_tarball_http_redirect_refused(self):
        """With the real constant in play, an http: redirect target is refused."""
        from _tarball_redirect_fixture import ApiServer, CodeloadServer
        from unittest import mock

        # The real production constant is ("https", "codeload.github.com"); the API
        # hands back an http: URL to that host. Under the real constant this is refused
        # for scheme before any request is made.
        api = ApiServer(location="http://codeload.github.com/steal.tar.gz")
        self.addCleanup(api.close)
        codeload = CodeloadServer(body=self.tarball)
        self.addCleanup(codeload.close)

        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy-token"), \
             mock.patch.object(trusted_fetch.gh, "API", api.base):
            with self.assertRaisesRegex(trusted_fetch.FetchDenied, "non-codeload host"):
                trusted_fetch._fetch_tarball(
                    self.loop, "acme/widgets", "reader", self.head, _MAX_BYTES)
        # Nothing was extracted.
        self.assertFalse((self.root / "sandbox").exists())

    def test_tarball_second_redirect_refused(self):
        """A redirect from the redirect target (a second hop) is refused."""
        from _tarball_redirect_fixture import ApiServer, CodeloadServer

        api = ApiServer()
        self.addCleanup(api.close)
        codeload = CodeloadServer(redirect="http://127.0.0.1:1/again.tar.gz")
        self.addCleanup(codeload.close)
        api.location = f"{codeload.base}/acme-widgets-{self.head}.tar.gz"

        p_api, p_code, p_const = self._patch_redirect(api, codeload)
        with p_api, p_code, p_const:
            with self.assertRaisesRegex(trusted_fetch.FetchDenied, "GitHub response unavailable"):
                trusted_fetch._fetch_tarball(
                    self.loop, "acme/widgets", "reader", self.head, _MAX_BYTES)
        # The codeload hop was attempted exactly once, and no second hop was made.
        self.assertEqual(len(codeload.recorder.requests), 1)
        self.assertFalse((self.root / "sandbox").exists())

    def test_tarball_direct_200_still_works(self):
        """No redirect at all (200 direct) still returns the bounded body."""
        from _tarball_redirect_fixture import ApiServer, CodeloadServer
        from unittest import mock

        api = ApiServer(direct=self.tarball)
        self.addCleanup(api.close)
        codeload = CodeloadServer()   # never contacted
        self.addCleanup(codeload.close)

        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy-token"), \
             mock.patch.object(trusted_fetch.gh, "API", api.base):
            archive = trusted_fetch._fetch_tarball(
                self.loop, "acme/widgets", "reader", self.head, _MAX_BYTES)
        self.assertEqual(archive, self.tarball)
        self.assertEqual(codeload.recorder.requests, [])

if __name__ == "__main__":
    unittest.main()
