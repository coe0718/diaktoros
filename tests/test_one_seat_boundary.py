"""A loop with no fixer seat at the write and fetch boundary (#2965, slice 1).

The identity rule is unchanged in kind: every identity the loop has, all distinct, each with
its own credential file and principal. A loop that only reviews has two (the reader and the
reviewer), and nothing a fixer would write or fetch is authorized on it at all. A loop that
lists fixers and has no fixer seat is not such a loop: its fixer is still verified, and fails.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import broker, config, gh, trusted_fetch  # noqa: E402
from diaktoros.broker import issue_prs  # noqa: E402
from diaktoros.broker import ruling_comment  # noqa: E402

REPO, HEAD = "acme/widgets", "a" * 40
_REAL_ENABLED = config.issue_fixes_enabled
IDS = {"read": 1, "review": 2, "fix": 3, "adj": 4}


class Boundary(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = pathlib.Path(temp.name)
        self.loop = {"id": "w", "repo": REPO, "base": "main", "cap": 3, "fixers": [],
                     "reviewers": ["review"], "read_token": "read", "reviewer_seat": "review",
                     "review_only": ["maintainer"],
                     "tokens": {name: str(root / f"{name}.pat") for name in IDS},
                     "seats": {"reviewer": {"login": "review"}}}
        self.tokens = {name: f"DUMMY_{name}" for name in IDS}
        self.principals = {name: {"login": name, "id": number} for name, number in IDS.items()}
        self.asked = []
        self.pr = {"number": 7, "state": "open", "draft": False, "user": {"login": "maintainer"},
                   "base": {"ref": "main", "repo": {"full_name": REPO}},
                   "head": {"sha": HEAD, "ref": "work", "repo": {"full_name": REPO}}}

        def principal(loop, login, fetch=None):
            self.asked.append(login)
            return self.principals.get(login)
        for target, name, kwargs in (
                (gh, "token", {"side_effect": lambda loop, login=None: self.tokens[login]}),
                (gh, "principal", {"side_effect": principal}),
                (gh, "api", {"side_effect": lambda loop, path, login=None: self.pr}),
                (gh, "reviews", {"return_value": []}),
                (config, "issue_fixes_enabled", {"return_value": True})):
            patch = mock.patch.object(target, name, **kwargs)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, role="reviewer", operation="review", loop=None):
        return broker.authorize(loop or self.loop, repo=REPO, number=7, head=HEAD, role=role,
                                branch="work", operation=operation)

    def denied(self, call, kind=broker.BrokerDenied) -> str:
        with self.assertRaises(kind) as caught:
            call()
        return str(caught.exception)

    # -- the reviewer's write ------------------------------------------------------------------

    def test_the_reviewer_writes_with_the_reader_and_itself_verified(self):
        self.assertEqual(self.write(), "review")
        self.assertEqual(self.asked, ["read", "review"], "the two identities it has, no third")
        self.assertEqual(self.write(operation="file_issue"), "review")

    def test_the_two_must_still_be_distinct_in_every_way(self):
        def same_login():
            self.loop["read_token"] = "REVIEW"
            self.loop["tokens"]["REVIEW"] = self.loop["tokens"]["read"]
            self.tokens["REVIEW"] = "DUMMY_upper"
        cases = {
            "one login in two cases": (same_login, "read and reviewer must use distinct identities"),
            "one credential file": (lambda: self.loop["tokens"].update(
                review=self.loop["tokens"]["read"]),
                "read and reviewer must use distinct credential files"),
            "no mapping": (lambda: self.loop["tokens"].pop("read"),
                           "explicit seat and read credential mappings required"),
            "one principal": (lambda: self.principals.update(review={"login": "review", "id": 1}),
                              "read and reviewer tokens resolve to the same principal"),
            "another account": (lambda: self.principals.update(read={"login": "other", "id": 9}),
                                "token principal cannot be verified"),
            "an empty token": (lambda: self.tokens.update(read=""), "empty token for read"),
        }
        for name, (change, said) in cases.items():
            with self.subTest(case=name):
                self.setUp()
                change()
                self.assertEqual(self.denied(self.write), said)

    def test_a_github_app_can_be_the_reviewer(self):
        """The reader's token and one App: no second user account. The App's key file is its
        credential for the rule, and its installation token is what is verified."""
        bot = "acme-reviewer[bot]"
        key = str(pathlib.Path(self.loop["tokens"]["read"]).with_name("reviewer.pem"))
        self.loop.update(reviewers=[bot], reviewer_seat=bot, seats={"reviewer": {"login": bot}},
                         apps={bot: {"app_id": 7, "key_file": key}},
                         tokens={"read": self.loop["tokens"]["read"]})
        self.tokens[bot] = "DUMMY_installation_token"
        self.principals[bot] = {"login": bot, "id": 77}
        self.assertEqual(self.write(), bot)
        self.assertEqual(self.asked, ["read", bot])
        self.assertEqual(self.denied(lambda: self.write("fixer", "push")),
                         "this loop has no fixer seat")
        self.principals[bot] = {"login": bot, "id": 1}
        self.assertEqual(self.denied(self.write),
                         "read and reviewer tokens resolve to the same principal")
        self.principals[bot] = {"login": bot, "id": 77}
        self.loop["apps"][bot]["key_file"] = self.loop["tokens"]["read"]
        self.assertEqual(self.denied(self.write),
                         "read and reviewer must use distinct credential files")
        del self.loop["apps"][bot]
        self.assertEqual(self.denied(self.write),
                         "explicit seat and read credential mappings required")

    # -- nothing a fixer does ------------------------------------------------------------------

    def test_no_fixer_operation_is_authorized_and_nothing_is_read_to_say_so(self):
        for operation in ("push", "request_review", "answers"):
            with self.subTest(operation=operation):
                self.assertEqual(self.denied(lambda *, operation=operation: self.write("fixer", operation)),
                                 "this loop has no fixer seat")
        self.assertEqual(self.denied(lambda: issue_prs.authorize_issue_fix(
            self.loop, repo=REPO, number=7)), broker.NO_FIXER)
        # #3008: with the real policy predicate, which is off for every such loop (it needs
        # fixer pushes), the denial is still the missing seat and not "not enabled".
        with mock.patch.object(config, "issue_fixes_enabled", wraps=_REAL_ENABLED) as asked:
            self.assertIs(_REAL_ENABLED(self.loop), False)
            self.assertEqual(self.denied(lambda: issue_prs.authorize_issue_fix(
                self.loop, repo=REPO, number=7)), "this loop has no fixer seat")
            asked.assert_not_called()
            full = {**self.loop, "fixers": ["fix"],
                    "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}
            self.assertEqual(self.denied(lambda: issue_prs.authorize_issue_fix(
                full, repo=REPO, number=7)), "issue fixes are not enabled by the host operator")
        self.assertEqual(broker.NO_FIXER, "this loop has no fixer seat")
        self.assertEqual(self.asked, [])
        gh.token.assert_not_called()
        gh.api.assert_not_called()

    def test_a_fixer_login_alone_does_not_make_a_fixer_seat_of_a_stranger(self):
        """Even with a credential mapped for it: the loop has no fixer, so none may write."""
        self.loop["tokens"]["fix"] = self.loop["tokens"]["adj"]
        self.assertEqual(self.denied(lambda: self.write("fixer", "push")),
                         "this loop has no fixer seat")

    def test_a_loop_that_lists_fixers_and_has_no_fixer_seat_is_still_checked_for_one(self):
        broken = {**self.loop, "fixers": ["fix"]}
        self.assertIs(config.has_fixer(broken), True)
        self.assertEqual(self.denied(lambda: self.write(loop=broken)),
                         "read, reviewer and fixer must use distinct identities")
        self.assertEqual(self.denied(lambda: self.write("fixer", "push", broken)),
                         "explicit seat and read credential mappings required")

    def test_with_a_fixer_seat_all_three_are_verified_as_before(self):
        full = {**self.loop, "fixers": ["fix"],
                "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}
        self.assertEqual(self.write(loop=full), "review")
        self.assertEqual(self.asked, ["read", "review", "fix"])
        self.principals["fix"] = {"login": "fix", "id": 2}
        self.assertEqual(self.denied(lambda: self.write(loop=full)),
                         "read, reviewer and fixer tokens resolve to the same principal")

    # -- the identities, named -----------------------------------------------------------------

    def test_the_identities_and_their_names(self):
        full = {**self.loop, "fixers": ["fix"],
                "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}
        for loop, more, the, want in (
                (self.loop, (), "", (("read", "review"), "read and reviewer")),
                (full, (), "", (("read", "review", "fix"), "read, reviewer and fixer")),
                (full, ("adj",), "", (("read", "review", "fix", "adj"),
                                      "read, reviewer, fixer and adjudicator")),
                (self.loop, ("adj",), "", (("read", "review", "adj"),
                                           "read, reviewer and adjudicator")),
                (self.loop, (), "the ", (("read", "review"), "the reader and reviewer")),
                (full, (), "the ", (("read", "review", "fix"), "the reader, reviewer and fixer")),
                ({**self.loop, "fixers": ["fix"]}, (), "",
                 (("read", "review", None), "read, reviewer and fixer"))):
            self.assertEqual(broker.loop_identities(loop, *more, the=the), want)

    def test_a_ruling_comment_verifies_the_identities_the_loop_has(self):
        """No loop file may set an adjudicator without a fixer seat; the boundary's rule is
        still the loop's identities, whatever reached it."""
        loop = {**self.loop, "adjudicator": {"route": "w-breach"},
                "seats": {**self.loop["seats"], "adjudicator": {"login": "adj"}}}
        self.assertEqual(ruling_comment.authorize_ruling_comment(
            loop, repo=REPO, number=7, head=HEAD, branch="work"), "adj")
        self.assertEqual(self.asked, ["read", "review", "adj"])
        self.principals["adj"] = {"login": "adj", "id": 2}
        self.assertEqual(self.denied(lambda: ruling_comment.authorize_ruling_comment(
            loop, repo=REPO, number=7, head=HEAD, branch="work")),
            "read, reviewer and adjudicator tokens resolve to the same principal")

    # -- the code fetch ------------------------------------------------------------------------

    def fetch_identity(self, role, loop=None):
        calls = []

        def request(loop, path, login, limit, accept):
            calls.append((path, login))
            return json.dumps(self.principals[login]).encode()
        with mock.patch.object(trusted_fetch, "_request", side_effect=request), \
                mock.patch.object(gh, "principal",
                                  side_effect=lambda loop, login, fetch=None: fetch("/user")):
            reader = trusted_fetch._identity(loop or self.loop, REPO, 7, HEAD, "work", role)
        return reader, calls

    def test_the_fetch_verifies_the_same_two_and_stages_nothing_for_a_fixer(self):
        for role in ("reviewer", "adjudicator"):
            with self.subTest(role=role):
                self.assertEqual(self.fetch_identity(role),
                                 ("read", [("/user", "read"), ("/user", "review")]))
        for role in ("fixer", "issue_fixer"):
            with self.subTest(role=role):
                said = self.denied(lambda role=role: self.fetch_identity(role),
                                   trusted_fetch.FetchDenied)
                self.assertEqual(said, broker.NO_FIXER)
        self.principals["review"] = {"login": "review", "id": 1}
        self.assertEqual(self.denied(lambda: self.fetch_identity("reviewer"),
                                     trusted_fetch.FetchDenied),
                         "the reader and reviewer tokens resolve to the same principal")

    def test_the_fetch_for_a_loop_with_a_fixer_is_unchanged(self):
        full = {**self.loop, "fixers": ["fix"],
                "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}
        reader, calls = self.fetch_identity("fixer", full)
        self.assertEqual((reader, [login for _path, login in calls]),
                         ("read", ["read", "review", "fix"]))
        said = self.denied(lambda: self.fetch_identity("reviewer", {**self.loop, "fixers": ["fix"]}),
                           trusted_fetch.FetchDenied)
        self.assertEqual(said, "the reader, reviewer and fixer must use distinct identities")


if __name__ == "__main__":
    unittest.main()
