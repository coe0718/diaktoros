"""The read-only staging path of ``hermes dk try`` (#2857): one token, no loop, nothing written.

It is ``trusted_fetch``'s export with two of the loop's requirements taken off. So each test here
is one of: a requirement it drops (and that the loop's own path still enforces), a protection it
keeps, or something it must not leak. The transport is ``test_trusted_fetch``'s: metadata calls on
a mocked ``_request``, the tarball over real loopback HTTP.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_trusted_fetch  # noqa: E402  its fixture: a GitHub-shaped transport on loopback
from _tarball_redirect_fixture import ApiServer  # noqa: E402
from diaktoros import trusted_fetch, try_stage  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

REPO, NUMBER = "acme/widgets", 7


class TryStage(unittest.TestCase):
    def setUp(self):
        # The fetch boundary's own fixture, held rather than inherited, so its tests are not
        # run a second time from here.
        self.fx = test_trusted_fetch.TrustedFetchTests(
            "test_exact_export_no_credentials_and_three_head_checks")
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.root = self.fx.root
        self.token_file = self.root / "try.token"
        self.token_file.write_text("SECRET-TOKEN-VALUE")
        self.sandbox = self.root / "try-sandbox"
        self.pr = {"number": NUMBER, "state": "open", "draft": False, "user": {"login": "mona"},
                   "head": {"sha": self.fx.head, "ref": "work", "repo": {"full_name": REPO}},
                   "base": {"ref": "main", "repo": {"full_name": REPO}}}
        self.calls = []
        self.tokens_read = []

    def answer(self, loop, path, login, limit, accept):
        self.calls.append((path, login))
        if path.endswith(f"/pulls/{NUMBER}"):
            return json.dumps(self.pr).encode()
        return self.fx.response(loop, path, login, limit, accept)

    def stage(self, answer=None, **changes):
        api = ApiServer(location=f"{self.fx._codeload.base}/acme-widgets-{self.fx.head}.tar.gz")
        self.addCleanup(api.close)
        self.fx._codeload.body = self.fx.tarball

        def token(loop, login=None):
            self.tokens_read.append(login)
            return pathlib.Path(loop["tokens"][login]).read_text()
        kw = {"repo": REPO, "number": NUMBER, "sandbox_root": self.sandbox, **changes}
        with mock.patch.object(trusted_fetch.gh, "token", side_effect=token), \
                mock.patch.object(trusted_fetch.gh, "API", api.base), \
                mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")), \
                mock.patch.object(trusted_fetch, "_request", side_effect=answer or self.answer):
            return try_stage.stage(kw.pop("token_file", self.token_file), **kw)

    def refused(self, why, **kw):
        with self.assertRaisesRegex(FetchDenied, why) as caught:
            self.stage(**kw)
        self.assertNotIn("SECRET-TOKEN-VALUE", str(caught.exception))
        self.assertFalse(self.sandbox.exists(), "nothing is left where the export would go")
        self.assertFalse(any(self.root.glob(".review-trusted-*")), "and no partial export")
        return caught.exception

    # -- what it does ------------------------------------------------------------------------

    def test_one_token_stages_the_head_and_asks_who_nobody_is(self):
        staged = self.stage()
        self.assertEqual((staged.checkout / "hello.txt").read_bytes(), self.fx.blob)
        self.assertEqual(staged.checkout, self.sandbox / "repo")
        self.assertFalse((staged.checkout / ".git").exists())
        self.assertEqual((staged.head, staged.ref, staged.base, staged.author),
                         (self.fx.head, "work", "main", "mona"))
        self.assertEqual((staged.fork, staged.draft, staged.not_exported), (False, False, []))
        self.assertEqual({login for _, login in self.calls}, {try_stage.READER},
                         "every read is the one token's")
        self.assertNotIn("/user", [path for path, _ in self.calls],
                         "no identity is looked up: there is none to tell apart")
        pulls = [path for path, _ in self.calls if path.endswith(f"/pulls/{NUMBER}")]
        self.assertEqual(len(pulls), 4, "read once to learn the head, then before, during, after")
        self.assertFalse(any(self.root.glob(".review-trusted-*")))

    # -- what it drops, and that only it drops it ---------------------------------------------

    def test_a_fork_a_draft_and_another_base_are_a_tree_to_read_here_and_refused_by_the_loop(self):
        shapes = {
            "a fork": {"head": {**self.pr["head"], "repo": {"full_name": "someone/widgets"}}},
            "a deleted fork": {"head": {**self.pr["head"], "repo": None}},
            "a draft": {"draft": True},
            "another base branch": {"base": {**self.pr["base"], "ref": "release/2.x"}},
        }
        for shape, change in shapes.items():
            with self.subTest(shape=shape):
                self.pr = {**self.pr, **change}
                self.sandbox = self.root / f"sandbox-{len(self.calls)}"
                staged = self.stage()
                self.assertEqual((staged.checkout / "hello.txt").read_bytes(), self.fx.blob)
                self.assertEqual(staged.fork, "fork" in shape)
                self.assertEqual(staged.draft, shape == "a draft")
                self.assertEqual(staged.base, self.pr["base"]["ref"])
                if shape != "a draft":      # the loop holds drafts in the supervisor, not here
                    with self.assertRaisesRegex(FetchDenied, "repository, base or ref|invalid PR"):
                        self.loop_stage()
                self.pr = {**self.pr, "draft": False, "head": {**self.pr["head"],
                           "repo": {"full_name": REPO}}, "base": {"ref": "main",
                                                                    "repo": {"full_name": REPO}}}

    def loop_stage(self):
        """The same pull request through the loop's own path, with its three identities."""
        def answer(loop, path, login, limit, accept):
            if path.endswith(f"/pulls/{NUMBER}"):
                return json.dumps(self.pr).encode()
            return self.fx.response(loop, path, login, limit, accept)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch, "_request", side_effect=answer):
            return trusted_fetch.stage(self.fx.loop, repo=REPO, number=NUMBER, head=self.fx.head,
                                       ref="work", role="reviewer",
                                       sandbox_root=self.root / "loop-sandbox")

    def test_the_loops_own_path_still_requires_its_three_identities(self):
        # The parameters this module passes are not a way round the loop's rule: without them
        # the loop's path asks GitHub who each of its three identities is, as before.
        seen = []

        def answer(loop, path, login, limit, accept):
            seen.append((path, login))
            return self.answer(loop, path, login, limit, accept)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch.gh, "API", "http://127.0.0.1:9"), \
                mock.patch.object(trusted_fetch, "_request", side_effect=answer), \
                mock.patch.object(trusted_fetch, "_fetch_tarball", return_value=self.fx.tarball):
            trusted_fetch.stage(self.fx.loop, repo=REPO, number=NUMBER, head=self.fx.head,
                                ref="work", role="reviewer", sandbox_root=self.root / "loop")
        self.assertEqual([login for path, login in seen if path == "/user"],
                         ["reader", "reviewer", "fixer"])
        one = {**self.fx.loop, "seats": {"reviewer": {"login": "reader"},
                                         "fixer": {"login": "fixer"}}}
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch, "_request", side_effect=answer), \
                self.assertRaises(FetchDenied):
            trusted_fetch.stage(one, repo=REPO, number=NUMBER, head=self.fx.head, ref="work",
                                role="reviewer", sandbox_root=self.root / "loop2")

    # -- what it keeps ------------------------------------------------------------------------

    def test_a_pull_request_it_cannot_name_is_refused_before_anything_is_fetched(self):
        cases = {
            "closed": ({"state": "closed"}, "unavailable or closed"),
            "merged": ({"state": "merged"}, "unavailable or closed"),
            "another number": ({"number": 8}, "unavailable or closed"),
            "another repository's": ({"base": {"ref": "main", "repo": {"full_name": "acme/other"}}},
                                     "not in this repository"),
            "no base repository": ({"base": {"ref": "main", "repo": None}}, "not in this repo"),
            "a short head": ({"head": {**self.pr["head"], "sha": "abc123"}}, "invalid PR head"),
            "an upper-case head": ({"head": {**self.pr["head"], "sha": "A" * 40}}, "invalid PR head"),
            "a head that is not text": ({"head": {**self.pr["head"], "sha": 7}}, "invalid PR head"),
            "a ref with a newline": ({"head": {**self.pr["head"], "ref": "work\nx"}}, "invalid PR"),
            "an empty base ref": ({"base": {"ref": "", "repo": {"full_name": REPO}}}, "invalid PR"),
            "head not an object": ({"head": "work"}, "invalid PR repository or ref"),
            "base not an object": ({"base": []}, "invalid PR repository or ref"),
        }
        original = self.pr
        for what, (change, why) in cases.items():
            with self.subTest(what=what):
                self.pr, self.calls = {**original, **change}, []
                self.refused(why)
                self.assertEqual([path for path, _ in self.calls], [f"/repos/{REPO}/pulls/{NUMBER}"],
                                 "one read of the pull request, and nothing after it")
        self.pr = "not an object"
        self.refused("unavailable or closed")

    def test_the_request_itself_is_checked_before_github_is_asked(self):
        for kw in ({"repo": "acme"}, {"repo": "acme/widgets/extra"}, {"repo": "../etc/passwd"},
                   {"repo": "acme/wid gets"}, {"repo": None}, {"number": 0}, {"number": -7},
                   {"number": "7"}, {"number": True}, {"number": 7.0}):
            with self.subTest(kw=kw):
                self.calls = []
                self.refused("invalid PR identity", **kw)
                self.assertEqual(self.calls, [])

    def test_the_repository_name_is_matched_without_regard_to_case(self):
        self.pr = {**self.pr, "base": {"ref": "main", "repo": {"full_name": "Acme/Widgets"}},
                   "head": {**self.pr["head"], "repo": {"full_name": "ACME/widgets"}}}
        self.assertFalse(self.stage().fork)

    def test_a_head_that_moves_during_the_export_refuses_and_leaves_nothing(self):
        for moves_on_read in (2, 3, 4):     # before the tree, before the tarball, before publish
            with self.subTest(read=moves_on_read):
                reads = []
                self.pr = {**self.pr, "head": {**self.pr["head"], "sha": self.fx.head}}

                def answer(loop, path, login, limit, accept, *, reads=reads, moves_on_read=moves_on_read):
                    if path.endswith(f"/pulls/{NUMBER}"):
                        reads.append(path)
                        if len(reads) == moves_on_read:
                            self.pr = {**self.pr, "head": {**self.pr["head"], "sha": "c" * 40}}
                    return self.answer(loop, path, login, limit, accept)
                self.refused("stale PR head", answer=answer)
                self.assertEqual(len(reads), moves_on_read)

    def test_the_fetch_boundarys_limits_and_filters_still_apply(self):
        valid = self.fx.tree["tree"][0]
        self.fx.tree = {**self.fx.tree, "tree": [
            valid, {**valid, "path": "link", "mode": "120000"},
            {"path": "sub", "type": "commit", "mode": "160000", "sha": valid["sha"]},
            {**valid, "path": ".gitmodules"}]}
        self.assertEqual(self.stage().not_exported, ["link", "sub", ".gitmodules"])
        self.assertEqual(sorted(p.name for p in (self.sandbox / "repo").iterdir()), ["hello.txt"])
        self.sandbox = self.root / "second"
        self.fx.tree = {**self.fx.tree, "tree": [valid], "truncated": True}
        self.refused("truncated or invalid tree")
        self.fx.tree = {**self.fx.tree, "truncated": False,
                        "tree": [{**valid, "size": trusted_fetch._MAX_BYTES + 1}]}
        self.refused("tree exceeds export bounds")
        self.fx.tree = {**self.fx.tree, "tree": [valid]}
        self.fx.tarball = self.fx._tarball({"hello.txt": self.fx.blob}, traversal="../../etc/evil")
        self.refused("unsafe tree entry")                   # an archive member leaving the root
        self.fx.tarball = self.fx._tarball({"hello.txt": self.fx.blob}, symlink="evil")
        self.refused("unsafe tree entry")                   # a symlink the tree did not declare
        self.fx.tarball = self.fx._tarball({"hello.txt": b"other"})
        self.fx.blob_served = b"other"
        self.refused("blob differs from its id")            # a blob that is not the tree's

    def test_a_credential_shaped_file_the_pull_request_commits_is_exported_as_the_loop_does(self):
        # #2871 review, F1. This module's docstring said credential-shaped paths were left out.
        # They are not, here or in the loop's export, and the claim is withdrawn rather than
        # built: a reviewer that is not shown a committed `.env` cannot say it should not be
        # there. What is pinned is that the two exports agree file for file, and that
        # ``not_exported`` names exactly what was left out and nothing that was not.
        import hashlib
        files = {"hello.txt": self.fx.blob, ".env": b"API_KEY=committed\n",
                 "config/id_rsa": b"-----BEGIN OPENSSH PRIVATE KEY-----\n",
                 "deploy/secrets.pem": b"pem\n", "src/app.py": b"print('ok')\n"}
        self.fx.tree = {**self.fx.tree, "tree": [
            {"path": name, "mode": "100644", "type": "blob", "size": len(data),
             "sha": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()}
            for name, data in files.items()]
            + [{"path": "link", "mode": "120000", "type": "blob", "size": 4,
                "sha": hashlib.sha1(b"blob 4\0x.py\n").hexdigest()}]}
        self.fx.tarball = self.fx._tarball(files)
        staged = self.stage()

        def exported(root):
            return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}
        self.assertEqual(exported(staged.checkout), files, "every committed file, credential-shaped or not")
        self.assertEqual(staged.not_exported, ["link"], "and the report names only what was left out")
        self.pr = {**self.pr}
        api = ApiServer(location=f"{self.fx._codeload.base}/acme-widgets-{self.fx.head}.tar.gz")
        self.addCleanup(api.close)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy"), \
                mock.patch.object(trusted_fetch.gh, "API", api.base), \
                mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")), \
                mock.patch.object(trusted_fetch, "_request", side_effect=self.answer):
            loops = trusted_fetch.stage(self.fx.loop, repo=REPO, number=NUMBER, head=self.fx.head,
                                        ref="work", role="reviewer",
                                        sandbox_root=self.root / "loop-export")
        self.assertEqual(exported(loops), exported(staged.checkout),
                         "the loop's reviewer and this one are shown the same tree")

    def test_the_export_never_lands_on_an_existing_path_or_on_the_token(self):
        self.sandbox.mkdir()
        with self.assertRaisesRegex(FetchDenied, "exists, follows a symlink or overlaps"):
            self.stage()
        self.assertEqual(list(self.sandbox.iterdir()), [], "and the directory is left as it was")
        self.sandbox.rmdir()
        target = self.root / "elsewhere"
        target.mkdir()
        self.sandbox.symlink_to(target)
        with self.assertRaisesRegex(FetchDenied, "exists, follows a symlink or overlaps"):
            self.stage()
        self.assertEqual(list(target.iterdir()), [])
        self.sandbox.unlink()
        keys = self.root / "keys"
        keys.mkdir()
        token = keys / "try.token"
        token.write_text("SECRET-TOKEN-VALUE")
        for root in (token, keys):          # the token's own file, and a directory holding it
            with self.subTest(root=root.name), \
                    self.assertRaisesRegex(FetchDenied, "exists, follows a symlink or overlaps"):
                self.stage(token_file=token, sandbox_root=root)
        self.assertEqual(token.read_text(), "SECRET-TOKEN-VALUE")

    # -- what it must not leak ----------------------------------------------------------------

    def test_the_token_reaches_github_and_nothing_else(self):
        staged = self.stage()
        self.assertEqual(set(self.tokens_read), {try_stage.READER})
        for path in staged.checkout.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"SECRET-TOKEN-VALUE", path.read_bytes())
        self.assertNotIn("SECRET-TOKEN-VALUE", repr(staged))
        missing = self.root / "no-such.token"
        with mock.patch.object(trusted_fetch.gh, "API", "http://127.0.0.1:9"):
            with self.assertRaises(FetchDenied) as caught:
                try_stage.stage(missing, repo=REPO, number=NUMBER,
                                sandbox_root=self.root / "never")
        self.assertNotIn("SECRET", str(caught.exception))
        self.assertFalse((self.root / "never").exists())

    def test_text_github_returns_about_the_author_is_a_login_or_nothing(self):
        for login, want in (("mona", "mona"), ("dependabot[bot]", "dependabot[bot]"),
                            ("a" * 39, "a" * 39), ("a" * 40, ""), ("mona\nlisa", ""),
                            ("-mona", ""), ("mona lisa", ""), ("$(id)", ""), (7, ""), (None, "")):
            with self.subTest(login=login):
                self.pr = {**self.pr, "user": {"login": login}}
                self.sandbox = self.root / f"author-{len(self.calls)}"
                self.assertEqual(self.stage().author, want)
        self.pr = {**self.pr, "user": "mona"}
        self.sandbox = self.root / "author-last"
        self.assertEqual(self.stage().author, "")


if __name__ == "__main__":
    unittest.main()
