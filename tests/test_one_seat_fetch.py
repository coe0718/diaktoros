"""Staging code for a reviewer turn on a loop with no fixer seat (#2965, Tuck's ruling on #3007).

``trusted_fetch._identity`` admitted such a loop and ``_stage`` then built the sandbox's
credential-overlap guard from ``loop["seats"]["fixer"]``: the first reviewer turn would have
ended in a ``KeyError``, not a staged checkout and not a denial. The guard is built from the
identities the loop has. With a fixer seat it is the same three logins in the same order.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_trusted_fetch as tf  # noqa: E402
from diaktoros import broker, trusted_fetch  # noqa: E402

BASE = "c" * 40


class OneSeatFetch(tf.TrustedFetchTests):
    def setUp(self):
        super().setUp()
        self.with_fixer = {**self.loop, "tokens": dict(self.paths)}
        del self.paths["fixer"]
        self.loop = {**self.loop, "fixers": [], "review_only": ["maintainer"],
                     "seats": {"reviewer": {"login": "reviewer"}}}

    def users_asked(self) -> list:
        return [login for path, login, _limit in self.calls if path == "/user"]

    def merge_base(self):
        """``stage_merge_base`` with GitHub answering, as ``test_change_proof`` drives it."""
        from _tarball_redirect_fixture import ApiServer
        api = ApiServer(location=f"{self._codeload.base}/acme-widgets-{BASE}.tar.gz")
        self.addCleanup(api.close)
        self._codeload.body = self.tarball

        def request(loop, path, login, limit, accept):
            if "/compare/" in path:
                return json.dumps({"merge_base_commit": {"sha": BASE}}).encode()
            if path.endswith("/git/commits/" + BASE):
                return json.dumps({"sha": BASE, "tree": {"sha": self.tree_sha}}).encode()
            return self.response(loop, path, login, limit, accept)
        with mock.patch.object(trusted_fetch.gh, "token", return_value="dummy-token"), \
                mock.patch.object(trusted_fetch.gh, "API", api.base), \
                mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")), \
                mock.patch.object(trusted_fetch, "_request", side_effect=request):
            return trusted_fetch.stage_merge_base(self.loop, **self.kw)

    def test_a_reviewer_turns_code_is_staged_with_the_two_identities_verified(self):
        checkout = self.stage()
        self.assertEqual((checkout / "hello.txt").read_bytes(), self.blob)
        self.assertEqual(self.users_asked(), ["reader", "reviewer"])
        self.assertFalse(any(self.root.glob(".review-trusted-*")))

    def test_the_merge_base_is_staged_too(self):
        checkout, sha = self.merge_base()
        self.assertEqual(sha, BASE)
        self.assertEqual((checkout / "hello.txt").read_bytes(), self.blob)
        self.assertEqual(self.users_asked(), ["reader", "reviewer"])

    def test_a_sandbox_root_over_either_identitys_credential_is_still_refused(self):
        """The guard's own job on this loop: the reader's file and the reviewer's, each."""
        for login in ("reader", "reviewer"):
            with self.subTest(credential=login):
                kept = self.paths[login]
                self.paths[login] = str(self.root / "sandbox" / "keys" / f"{login}.key")
                with self.assertRaisesRegex(trusted_fetch.FetchDenied,
                                            "sandbox root exists, follows a symlink or overlaps"):
                    self.stage()
                self.paths[login] = kept
                self.assertFalse((self.root / "sandbox").exists())
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "overlaps credential"):
            self.merge_base_over("reviewer")

    def merge_base_over(self, login):
        self.paths[login] = str(self.root / "sandbox" / "keys" / f"{login}.key")
        return self.merge_base()

    def test_nothing_is_staged_for_a_fixer_it_does_not_have(self):
        for role in ("fixer", "issue_fixer"):
            with self.subTest(role=role), self.assertRaises(trusted_fetch.FetchDenied) as caught:
                self.stage(role=role)
            self.assertEqual(str(caught.exception), broker.NO_FIXER)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.root / "sandbox").exists())

    def test_with_a_fixer_seat_the_guard_is_the_same_three_in_the_same_order(self):
        self.loop = self.with_fixer
        seen = []
        real = trusted_fetch.gh.credential_path
        with mock.patch.object(trusted_fetch.gh, "credential_path",
                               side_effect=lambda loop, login=None: seen.append(login) or real(loop, login)):
            self.stage()
        self.assertEqual(seen[-3:], ["reader", "reviewer", "fixer"])
        self.assertEqual(self.users_asked(), ["reader", "reviewer", "fixer"])
        self.paths = self.loop["tokens"]
        self.paths["fixer"] = str(self.root / "sandbox2" / "fixer.key")
        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "overlaps credential"):
            self.stage(sandbox_root=self.root / "sandbox2")


for _name in dir(tf.TrustedFetchTests):   # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(OneSeatFetch):
        setattr(OneSeatFetch, _name, None)

if __name__ == "__main__":
    unittest.main()
