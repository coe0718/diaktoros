"""#2607 part 3: a maintainer's grant reaches a fork's PR too, and nothing pushes to it.

A granted fork PR is staged by its exact head SHA through the loop's own repository
(``trusted_fetch._live_head``), its review goes through the broker (``broker._live_pr``) and the
review receipt (``review_receipt.generation_for``), and an adjudicator's ruling comment may land
on it. Each of those takes a head in another repository only for a granted PR, still pinned to
the PR's number, base, branch and SHA. An ungranted fork stays refused everywhere, and no push
reaches a fork's head, granted or not: the fixer's push and ``update_branch`` refuse it.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_review_grant as trg  # noqa: E402
from diaktoros import (broker, config, gh, review_grant, review_receipt, safe_push,  # noqa: E402
                       trusted_fetch)
from diaktoros.broker import ruling_comment  # noqa: E402

OUTSIDER, MAINT = trg.OUTSIDER, trg.MAINT
FORK = "someone/one"


class Forks(trg.Grants):
    """An outsider's PR #7 from the fork ``FORK``, granted or not."""
    for _name in [n for n in dir(trg.Grants) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.live = {**self.live, "head": {**self.live["head"], "repo": {"full_name": FORK}},
                     "base": {**self.live["base"], "repo": {"full_name": fg.REPO}}}

    def grant(self):
        self.assertTrue(review_grant.grant(self.loop, self.st, self.live, MAINT))

    def at(self, **changes):
        """The live PR with ``changes`` to its fields, ``head`` and ``base`` merged."""
        found = dict(self.live)
        for key, value in changes.items():
            found[key] = {**found[key], **value} if key in ("head", "base") else value
        return found

    # -- the grant

    def test_a_maintainers_request_grants_a_fork_pr(self):
        self.ask(MAINT).assert_called_once()
        found = review_grant.entry(self.st, 7)
        self.assertEqual((found["author"], found["by"], found["head"]), (OUTSIDER, MAINT, fg.HEAD))
        self.assertTrue(review_grant.fork_granted(self.loop, self.live))

    def test_a_fork_whose_repository_is_gone_is_not_granted(self):
        self.live = self.at(head={"repo": None})
        self.ask(MAINT).assert_not_called()
        self.assertEqual(review_grant.entry(self.st, 7), {})

    def test_only_a_granted_fork_is_fork_granted(self):
        self.assertFalse(review_grant.fork_granted(self.loop, self.live))       # not granted
        self.grant()
        self.assertTrue(review_grant.fork_granted(self.loop, self.live))
        same = self.at(head={"repo": {"full_name": fg.REPO}})
        self.assertFalse(review_grant.fork_granted(self.loop, same))            # not a fork
        other = self.at(user={"login": "someone-else"})
        self.assertFalse(review_grant.fork_granted(self.loop, other))           # not its author
        self.assertFalse(review_grant.fork_granted(self.loop, self.at(number=8)))
        for gone in (None, {}, {"full_name": None}, {"full_name": " "}):       # deleted after it
            with self.subTest(repo=gone):
                self.assertFalse(review_grant.fork_granted(self.loop, self.at(head={"repo": gone})))

    # -- staging

    def test_a_granted_fork_is_staged_at_its_pinned_head_only(self):
        def live_head(pr, number=7, head=fg.HEAD, ref="fix-7"):
            with mock.patch.object(trusted_fetch, "_json", return_value=pr):
                trusted_fetch._live_head(self.loop, fg.REPO, number, head, ref, "reviewer")

        with self.assertRaisesRegex(trusted_fetch.FetchDenied, "repository, base or ref"):
            live_head(self.live)                                                 # ungranted
        self.grant()
        live_head(self.live)
        for pr, why in ((self.at(head={"sha": "c" * 40}), "stale PR head"),
                        (self.at(base={"ref": "release"}), "repository, base or ref"),
                        (self.at(base={"repo": {"full_name": FORK}}), "repository, base or ref"),
                        (self.at(head={"ref": "other"}), "repository, base or ref"),
                        (self.at(user={"login": "someone-else"}), "repository, base or ref"),
                        (self.at(state="closed"), "unavailable or closed"),
                        (self.at(head={"repo": None}), "invalid PR repository")):
            with self.subTest(why=why, pr=pr), self.assertRaisesRegex(trusted_fetch.FetchDenied, why):
                live_head(pr)

    # -- the review, the receipt and a ruling

    def identities(self):
        return (mock.patch.object(broker, "_verify_identities"),
                mock.patch.object(gh, "credential_path", return_value=pathlib.Path("/k")),
                mock.patch.object(gh, "api", return_value=self.live))

    def authorize(self, role, operation):
        return broker.authorize(self.loop, repo=fg.REPO, number=7, head=fg.HEAD, role=role,
                                branch="fix-7", operation=operation, require_verdict=False)

    def test_the_reviewers_review_may_land_on_a_granted_fork_and_no_push_may(self):
        a, b, c = self.identities()
        with a, b, c:
            with self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                self.authorize("reviewer", "review")                            # ungranted
            self.grant()
            self.assertEqual(self.authorize("reviewer", "review"), "reviewer")
            self.assertEqual(self.authorize("reviewer", "file_issue"), "reviewer")
            for operation in ("push", "request_review", "answers"):
                with self.subTest(operation=operation), \
                        self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                    self.authorize("fixer", operation)
            with self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                broker._live_pr(self.loop, fg.REPO, 7, fg.HEAD, "fix-7")      # no fork_ok

    def test_a_fork_deleted_after_its_grant_gets_no_review_receipt_or_ruling(self):
        self.grant()
        self.live = self.at(head={"repo": None})                # GitHub's view of a deleted fork
        a, b, c = self.identities()
        with a, b, c, self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
            self.authorize("reviewer", "review")
        with self.assertRaisesRegex(review_receipt.ReceiptDenied, "stale or unresolvable"):
            review_receipt.generation_for(self.live, self.loop, 7, fg.HEAD)
        with mock.patch.object(config, "adjudicator_login", return_value="arbiter"), \
                mock.patch.object(broker, "_verify_identities"), \
                mock.patch.object(broker, "loop_identities", return_value=()), \
                mock.patch.object(gh, "api", return_value=self.live), \
                self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
            ruling_comment.authorize_ruling_comment(self.loop, repo=fg.REPO, number=7,
                                                    head=fg.HEAD, branch="fix-7", shadow=True)

    def test_update_branch_never_pushes_to_a_granted_fork(self):
        self.grant()
        with mock.patch.object(gh, "api", return_value=self.live):
            for behind in (True, False):
                with self.subTest(behind=behind), \
                        self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                    safe_push._authorize_update(self.loop, fg.REPO, 7, fg.HEAD, "fix-7",
                                                "reviewer", behind)

    def test_the_review_receipt_takes_a_granted_forks_generation(self):
        with self.assertRaisesRegex(review_receipt.ReceiptDenied, "stale or unresolvable"):
            review_receipt.generation_for(self.live, self.loop, 7, fg.HEAD)
        self.grant()
        found = json.loads(review_receipt.generation_for(self.live, self.loop, 7, fg.HEAD))
        self.assertEqual((found["head"], found["base_ref"]), (fg.HEAD, "main"))
        with self.assertRaisesRegex(review_receipt.ReceiptDenied, "stale or unresolvable"):
            review_receipt.generation_for(self.at(head={"sha": "c" * 40}), self.loop, 7, fg.HEAD)

    def test_the_adjudicators_ruling_comment_may_land_on_a_granted_fork(self):
        def cleared(review_only=True):
            return broker.authorize_adjudicator(self.loop, repo=fg.REPO, number=7, head=fg.HEAD,
                                                branch="fix-7", review_only=review_only)
        with mock.patch.object(config, "adjudicator_login", return_value="arbiter"), \
                mock.patch.object(broker, "_verify_identities"), \
                mock.patch.object(broker, "loop_identities", return_value=()), \
                mock.patch.object(gh, "api", return_value=self.live):
            with self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                cleared()
            self.grant()
            self.assertEqual(cleared(), "arbiter")
            self.assertEqual(ruling_comment.authorize_ruling_comment(                # its comment
                self.loop, repo=fg.REPO, number=7, head=fg.HEAD, branch="fix-7", shadow=True),
                "arbiter")
            with self.assertRaisesRegex(broker.BrokerDenied, "fork head not permitted"):
                cleared(review_only=False)


if __name__ == "__main__":
    unittest.main()
