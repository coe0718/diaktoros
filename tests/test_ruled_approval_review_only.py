"""#2952: an adjudicator's ACCEPT approves a review-only author's PR too.

With ``adjudicator_approves`` on, the ruled approval and the dismissal after it ask the broker's
``authorize_adjudicator`` with ``review_only=True``, as the ruling comment does (#2755): a
review-only author's PR is approved and its overruled change request dismissed, as a fixer's is.
An author who is neither is still refused. The real broker check runs here, over a mocked GitHub.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_approval_sweep as trs  # noqa: E402
from diaktoros import broker, ruled_approval, ruled_unchecked  # noqa: E402


class ReviewOnly(trs.Base):
    def setUp(self):
        super().setUp()
        self.author = "outsider"
        self.loop = {**self.loop, "review_only": ["Outsider"], "read_token": "reader", "seats": {
            **self.loop["seats"], "reviewer": {**self.loop["seats"]["reviewer"], "login": "reviewer"},
            "fixer": {**self.loop["seats"]["fixer"], "login": "fixer"}}}
        for target, name, kw in (
                (broker, "authorize_adjudicator", {"new": trs.AUTHORIZE}),
                (broker.gh, "credential_path",
                 {"side_effect": lambda _loop, login=None: Path(f"/creds/{login}")}),
                (broker.gh, "token", {"return_value": "t"}),
                (broker.gh, "principal",
                 {"side_effect": lambda _l, login, *_a: {"id": hash(login), "login": login}}),
                (broker.gh, "api", {"side_effect": lambda *_a, **_k: {
                    **trs.LIVE, "user": {"login": self.author}}})):
            patch = mock.patch.object(target, name, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def sweep(self):
        pr = {**trs.PR, "user": {"login": self.author}}
        moved = ruled_approval.sweep(self.loop, self.st, [pr], self.logged.append)
        self.reviews, self.lagged = [*self.reviews, *self.lagged], []
        return moved

    def authorize(self):
        return ruled_unchecked.adjudicator_or_wait(self.loop, number=7, head=fg.HEAD,
                                                   branch="fix-7", run="r1", step="approve",
                                                   log=self.logged.append)

    def test_an_accept_on_a_review_only_authors_pr_approves_and_dismisses(self):
        self.ruled("ACCEPT")
        self.assertEqual(self.sweep(), [7])                # approved...
        self.approve.assert_called_once()
        self.sweep()                                       # ...then the overruled one dismissed
        self.dismiss.assert_called_once()
        self.assertEqual(self.dismiss.call_args.kwargs["review_id"], trs.CHANGES["id"])
        self.assertEqual((self.row()["approve"], self.row()["dismiss"]), ("posted", "posted"))

    def test_the_broker_clears_a_review_only_author_and_still_refuses_anyone_else(self):
        self.assertEqual(self.authorize(), "adj")
        self.author = "stranger"                           # neither a fixer nor review-only
        with self.assertRaisesRegex(broker.BrokerDenied,
                                    "not an authorized fixer or a review-only author"):
            self.authorize()

    def test_a_pr_whose_live_author_is_neither_is_denied_not_approved(self):
        self.ruled("ACCEPT")
        listed = self.author
        self.author = "stranger"                           # the live PR, as the broker reads it
        moved = ruled_approval.sweep(self.loop, self.st, [{**trs.PR, "user": {"login": listed}}],
                                     self.logged.append)
        self.assertEqual(moved, [7])
        self.approve.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")
        self.assertIn("not an authorized fixer or a review-only author", self.row()["error"])


if __name__ == "__main__":
    unittest.main()
