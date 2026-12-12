"""#2607 part 1: a maintainer grants a review of one outside contributor's PR.

A maintainer's request for the reviewer seat on GitHub, or the operator's ``hermes dk review
--pr N``, records a grant for that PR alone (``review_grant``). The granted PR is then served
like a review-only author's: reviewed, a changes-requested verdict returned to its author and
never to the fixer, under ``review_only_cap``; the author may re-request after a push. Nobody
else grants: not a stranger, not the PR's own author, not for a fork (part 3). The author is
never added to ``review_only``. ``explain`` names the grant. The gates run end to end, as in
``test_review_only.Gates``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_review_only as tro  # noqa: E402
from diaktoros import cli, config, drain, gate, gh, review_grant  # noqa: E402
from diaktoros.cli import operations as cli_operations  # noqa: E402
from scripts import gate_reviewer  # noqa: E402

OUTSIDER = "outside-dev"
MAINT = "maint-human"


class Grants(tro.Gates):
    """An outsider's same-repo PR; ``MAINT`` is a maintainer (an operator agent, #757)."""
    for _name in [n for n in dir(tro.Gates) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        path = config.config_dir() / "one.json"
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "review_only": [], "operator_agents": [MAINT]}))
        self.loop = config.load_id("one")
        self.live = {**fg.LIVE, "user": {"login": OUTSIDER},
                     "head": {**fg.LIVE["head"], "repo": {"full_name": fg.REPO}}}

    def ask(self, sender, rounds=0):
        block, self.breach = self.reviewer_gate(sender, rounds=rounds, author=OUTSIDER)
        return block

    def test_a_configured_authors_pr_is_settled_without_the_grants(self):
        """A fixer's PR stays the fixer's, a grant on record or not, and neither a fixer's nor
        a review-only author's PR reads the grants: the config answers first."""
        fixer = self.loop["fixers"][0].lower()
        self.st.kv_set_strict(self.st.dir / review_grant.FILE, {"7": {"author": fixer}})
        self.assertFalse(review_grant.review_only(self.loop, self.st, 7, fixer))
        self.assertFalse(review_grant.review_only(self.loop, None, 7, fixer))
        loop = {**self.loop, "review_only": [OUTSIDER]}
        self.assertTrue(review_grant.review_only(loop, None, 7, OUTSIDER))
        self.assertFalse(review_grant.review_only(self.loop, self.st, 7, OUTSIDER))

    def test_a_maintainers_request_grants_the_review_and_queues_it(self):
        block = self.ask(MAINT)
        block.assert_called_once()
        self.assertEqual(block.call_args.args[2:5], ("reviewer", 7, gate_reviewer.gate.head_of(
            self.live)))
        found = review_grant.entry(self.st, 7)
        self.assertEqual((found["author"], found["by"], found["head"]), (OUTSIDER, MAINT, fg.HEAD))
        self.assertNotIn(OUTSIDER, config.review_only(self.loop))       # this PR only
        self.assertTrue(review_grant.granted(self.st, 7, OUTSIDER))
        self.assertFalse(review_grant.granted(self.st, 7, "someone-else"))  # its author only
        self.assertFalse(review_grant.granted(self.st, 8, OUTSIDER))

    def test_nobody_else_grants(self):
        for sender in ("stranger", OUTSIDER, "fixer"):
            with self.subTest(sender):
                self.ask(sender).assert_not_called()
                self.assertEqual(review_grant.entry(self.st, 7), {})

    def test_the_prs_own_author_grants_nothing_even_as_a_maintainer(self):
        path = config.config_dir() / "one.json"
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "operator_agents": [MAINT, OUTSIDER]}))
        self.loop = config.load_id("one")
        self.ask(OUTSIDER).assert_not_called()
        self.assertEqual(review_grant.entry(self.st, 7), {})

    def test_a_fork_pr_is_not_granted_yet(self):
        self.live["head"] = {**self.live["head"], "repo": {"full_name": "someone/one"}}
        self.ask(MAINT).assert_not_called()
        self.assertEqual(review_grant.entry(self.st, 7), {})

    def test_a_granted_author_may_re_request_after_a_push_up_to_the_cap(self):
        self.ask(MAINT)
        self.ask(OUTSIDER, rounds=1).assert_called_once()
        self.ask(OUTSIDER, rounds=self.loop["cap"]).assert_not_called()   # review_only_cap
        self.breach.assert_not_called()               # declined at its cap, never adjudicated
        self.assertTrue(gate.review_cap_hit(self.loop, self.st, 7, fg.HEAD, self.loop["cap"],
                                            OUTSIDER))

    def test_a_changes_requested_verdict_goes_back_to_the_author(self):
        enqueue, breach, notify = self.fixer_gate()
        notify.assert_not_called()                                 # ungranted: not the loop's
        review_grant.grant(self.loop, self.st, self.live, MAINT)
        enqueue, breach, notify = self.fixer_gate()
        enqueue.assert_not_called()
        breach.assert_not_called()
        self.assertIn(f"{OUTSIDER}: returned to the author", notify.call_args.kwargs["next_turn"])

    def test_explain_names_the_grant_and_serves_it_as_review_only(self):
        self.assertTrue(any("is not one of" in b for b in self.explain(0)["blockers"]))
        review_grant.grant(self.loop, self.st, self.live, MAINT)
        report = self.explain(0)
        self.assertFalse(any("is not one of" in b for b in report["blockers"]))
        self.assertIn(f"{MAINT} granted a review of {OUTSIDER}'s PR at {fg.HEAD[:7]}",
                      report["grant"])
        self.assertIn("review cap reached", self.explain(self.loop["cap"])["next"]["action"])

    def drained(self):
        """The reviewer queue's drain check of a review queued for this PR."""
        key = gate.seat_key(self.loop, 7)
        self.st.queue_add("reviewer", key, fg.HEAD, self.live["html_url"], "seat busy")
        entry = self.st.queue_items("reviewer")[key]
        with mock.patch.object(gh, "reviews", return_value=None):
            return drain._pr_check(self.loop, self.st, "reviewer", key, entry, 7,
                                   {**self.live, "base": {"ref": "main"}}, fg.HEAD)[:2]

    def test_the_drain_keeps_a_granted_prs_queued_review(self):
        self.assertEqual(self.drained()[0], "dropped")
        review_grant.grant(self.loop, self.st, self.live, MAINT)
        self.assertEqual(self.drained(), ("left", "the reviews could not be read"))

    def review_cmd(self):
        args = mock.Mock(loop="one", pr=7, another_round=False, reconsider=None,
                         expected_head=None)
        with mock.patch.object(gh, "pr", return_value=self.live), \
             mock.patch.object(gh, "reviews", return_value=[]), \
             mock.patch.object(cli_operations, "_reviewer_runs", return_value=0), \
             mock.patch.object(subprocess, "run"), \
             mock.patch("diaktoros.one_shot_action._ask_gate", return_value=0) as gate_call, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.cmd_review(args)
        return code, out.getvalue(), gate_call

    def test_the_operators_review_command_grants_it(self):
        code, out, gate_call = self.review_cmd()
        self.assertEqual(code, 0, out)
        self.assertIn(f"a review of {OUTSIDER}'s PR granted", out)
        gate_call.assert_called_once()
        self.assertEqual(review_grant.entry(self.st, 7)["author"], OUTSIDER)

    def test_the_operators_own_pr_is_not_granted_by_the_command(self):
        self.live["user"] = {"login": "reviewer"}          # the reader: an operator login
        with mock.patch.object(config, "operator_logins", return_value=["reviewer"]), \
                mock.patch.object(config, "reviewed_authors", return_value={"fixer"}):
            code, out, gate_call = self.review_cmd()
        self.assertEqual(code, 1)
        self.assertIn("the operator's own PR", out)
        gate_call.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class GrantedCap(Grants):
    """A granted PR at ``review_only_cap``: the three cap paths of ``review_asks`` (#3020 review
    F1) take the grant as a review-only author's, and nothing else: an ungranted outsider's PR,
    or one whose grant names another author, gets none of them."""
    for _name in [n for n in dir(Grants) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.cap = config.review_only_cap(self.loop)

    def granted(self, author=OUTSIDER):
        self.st.kv_set_strict(self.st.dir / review_grant.FILE,
                              {"7": {"author": author, "by": MAINT, "head": fg.HEAD}})

    def another_round(self, reviews):
        args = mock.Mock(loop="one", pr=7, another_round=True)
        with mock.patch.object(gh, "pr", return_value=self.live), \
             mock.patch.object(gh, "reviews", return_value=reviews), \
             mock.patch.object(cli_operations, "_reviewer_runs", return_value=0), \
             mock.patch.object(subprocess, "run"), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = cli.cmd_review(args)
        return code, out.getvalue()

    def test_another_round_lifts_a_granted_prs_cap_by_exactly_one_verdict(self):
        self.granted()
        code, out = self.another_round(self.verdicts(self.cap, "c" * 40))   # a new head
        self.assertIn("another round granted", out)
        self.assertTrue(self.st.review_cap_granted(7, fg.HEAD, self.cap))
        self.ask(OUTSIDER, rounds=self.cap).assert_called_once()    # the author's re-request
        self.ask(OUTSIDER, rounds=self.cap + 1).assert_not_called()  # that verdict spent it

    def test_another_round_is_refused_at_a_head_that_already_has_a_verdict(self):
        self.granted()
        code, out = self.another_round(self.verdicts(self.cap, fg.HEAD))
        self.assertEqual(code, 1, out)
        self.assertIn("already has a verdict", out)
        self.assertFalse(self.st.review_cap_granted(7, fg.HEAD, self.cap))

    def test_no_another_round_without_the_grant_or_for_another_author(self):
        for grant in (None, "someone-else"):
            with self.subTest(grant=grant):
                if grant:
                    self.granted(grant)
                code, out = self.another_round(self.verdicts(self.cap, "c" * 40))
                self.assertEqual(code, 1, out)
                self.assertIn("is not review-only", out)
                self.assertFalse(self.st.review_cap_granted(7, fg.HEAD, self.cap))

    def clear(self, live):
        """``clear_pending_request`` at the cap, the reviewer pending, the re-request able to
        grant; whether GitHub's removal was asked for."""
        from diaktoros import review_asks
        pending = {**live, "requested_reviewers": [{"login": "reviewer"}]}
        with mock.patch.object(review_asks, "rerequest_can_grant", return_value=True), \
                mock.patch.object(review_asks, "reviewer_pending", return_value=True), \
                mock.patch.object(gh, "pr", return_value=pending), \
                mock.patch.object(review_asks, "_remove_request",
                                  return_value=True) as removed:
            review_asks.clear_pending_request(self.loop, self.st, 7, fg.HEAD, self.cap, pending)
        return removed.called

    def test_a_granted_prs_pending_request_is_removed_at_the_cap_only_when_safe(self):
        self.granted()
        self.assertTrue(self.clear(self.live))
        moved = {**self.live, "head": {**self.live["head"], "sha": "e" * 40}}
        for case, live in (("a new head", moved), ("a draft", {**self.live, "draft": True}),
                           ("closed", {**self.live, "state": "closed"})):
            with self.subTest(case):
                self.assertFalse(self.clear(live))
        self.st.review_cap_grant(7, fg.HEAD, self.cap)           # a round granted meanwhile
        self.assertFalse(self.clear(self.live))

    def test_an_ungranted_prs_pending_request_is_never_removed(self):
        self.assertFalse(self.clear(self.live))
        self.granted("someone-else")
        self.assertFalse(self.clear(self.live))

    def test_a_reconsider_at_a_granted_prs_cap_is_refused_as_a_review_only_one(self):
        from diaktoros import review_asks
        refusal = review_asks.reconsider_cap_refusal
        reviews = self.verdicts(self.cap, "c" * 40)
        self.granted()
        self.assertIn("the review cap is reached",
                      refusal(self.loop, self.st, 7, self.live, fg.HEAD, reviews))
        self.st.review_cap_grant(7, fg.HEAD, self.cap)               # --another-round lifts it
        self.assertEqual(refusal(self.loop, self.st, 7, self.live, fg.HEAD, reviews), "")
        self.granted("someone-else")                                # not this author's grant
        self.assertNotIn("the review cap is reached",
                         refusal(self.loop, self.st, 7, self.live, fg.HEAD, reviews))
