"""A loop with no fixer seat at run time (#2965): the sweep, the gates and the queue drain.

It reviews its ``review_only`` authors' pull requests and that is all. A changes-requested
verdict goes back to the author: no fixer turn is queued, held or offered, and nothing that
walks the loop's seats reaches for a fixer.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_ingress_sweep as tis  # noqa: E402
import test_ingress_sweep_gate as at_gate  # noqa: E402
from diaktoros import config, gate, gh  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.doctor import hook_checks  # noqa: E402
from scripts import gate_fixer, watchdog  # noqa: E402

AUTHOR = fg.LIVE["user"]["login"]
CHANGES = fg.verdict(5) | {"state": "CHANGES_REQUESTED"}


class OneSeat(at_gate.AtTheGate):
    def setUp(self):
        super().setUp()
        self.only_reviews()

    def only_reviews(self, review_only=(AUTHOR,), ingress="sweep"):
        """The fixture's loop with its fixer taken out: the loop file `init --no-fixer` writes."""
        path = config.config_dir() / "one.json"
        raw = json.loads(path.read_text())
        raw["seats"].pop("fixer", None)
        raw.update(fixers=[], review_only=list(review_only), ingress=ingress,
                   unattended_fixer_push=False)
        path.write_text(json.dumps(raw))
        self.loop = config.load_id("one")
        self.st = state_mod.state_for(self.loop)
        self.assertEqual(config.loop_seats(self.loop), ("reviewer",))

    def fixer_gate(self, pr=fg.LIVE):
        """A changes-requested verdict handed to ``gate_fixer.main``, GitHub mocked."""
        event = {"action": "submitted", "repository": {"full_name": fg.REPO},
                 "pull_request": pr, "review": fg.verdict(5) | {"state": "changes_requested"}}
        out = io.StringIO()
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(event))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(gate_fixer.gh, "pr", return_value=pr), \
                mock.patch.object(gate_fixer.gate, "fetch_reviews", return_value=[fg.verdict(5)]), \
                mock.patch.object(gate_fixer.gate, "drain_seat"), \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue, \
                mock.patch.object(gate_fixer.observer, "notify") as notify:
            with self.assertRaises(SystemExit):
                gate_fixer.main()
        self.assertEqual(out.getvalue().strip(), "[SILENT]")
        return enqueue, notify


class Reviews(OneSeat):
    def test_the_sweep_delivers_the_authors_pull_request_to_the_reviewer_alone(self):
        posted = self.swept([tis.pr(7, requested=True)])      # asserts no other route was posted to
        self.assertEqual([(event["number"], event["requested_reviewer"]["login"])
                          for event in posted], [(7, "reviewer")])

    def test_the_reviewers_gate_starts_the_review(self):
        self.gate(at_gate.github_says("review_requested", sender=AUTHOR))
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertIn("reviewer turn enqueued", self.said())

    def test_a_sweep_over_a_changes_requested_verdict_starts_and_holds_nothing_for_a_fixer(self):
        asked = [tis.pr(7, requested=True)]
        self.swept(asked)
        posted: list[str] = []
        self.sweep(asked, reviews=[CHANGES], armed=None,
                   fire=lambda route, *_a, **_kw: posted.append(route) or True)
        self.assertEqual(set(posted) - {"one-review"}, set())
        self.assertEqual(self.st.queue_items("fixer"), {})
        self.assertEqual([row for row in self.reviews() if row[2] != "reviewer"], [])


class NoFixerTurn(OneSeat):
    def test_a_changes_requested_verdict_goes_back_to_the_author(self):
        enqueue, _notify = self.fixer_gate()
        enqueue.assert_not_called()
        self.assertEqual(self.st.queue_items("fixer"), {})     # no hold, so no opt-in offered
        self.assertEqual(self.reviews(), [])
        self.assertIn("changes requested on a review-only author's PR", self.said())
        self.assertNotIn("fixer-push", self.said())

    def test_nothing_is_queued_for_an_author_the_loop_does_not_review_either(self):
        stranger = {**fg.LIVE, "user": {"login": "somebody-else"}}
        enqueue, _notify = self.fixer_gate(stranger)
        enqueue.assert_not_called()
        self.assertEqual(self.st.queue_items("fixer"), {})
        self.assertIn("somebody-else is not an authorized fixer or review-only author",
                      self.said())

    def test_the_drain_asks_only_the_reviewers_queue(self):
        with mock.patch.object(watchdog, "drain", return_value=True) as drain, \
                mock.patch("diaktoros.drain_redrive.retry") as retry:
            lines: list[str] = []
            watchdog.drain_queued(self.loop, self.st, lines)
        self.assertEqual([call.args[2] for call in drain.call_args_list], ["reviewer"])
        self.assertEqual([call.args[1] for call in retry.call_args_list], ["reviewer"])
        self.assertEqual(lines, ["started the queued reviewer run whose wait was over"])


class Armed(OneSeat):
    def test_on_repo_hooks_the_reviewers_hook_alone_arms_it(self):
        self.only_reviews(ingress="repo-hooks")
        url = "https://gateway.example/webhooks/one-review"
        hook = {"active": True, "config": {"url": url}}
        with mock.patch.object(hook_checks, "seat_hook_url", return_value=url) as asked, \
                mock.patch.object(gh, "hooks_read", return_value=([hook], "")):
            self.assertEqual(gate.hooks_read(self.loop), (True, ""))
        self.assertEqual([call.args[1] for call in asked.call_args_list], ["one-review"])
        with mock.patch.object(hook_checks, "seat_hook_url", return_value=url), \
                mock.patch.object(gh, "hooks_read", return_value=([], "")):
            self.assertEqual(gate.hooks_read(self.loop), (False, "reviewer"))


for _name in dir(at_gate.AtTheGate):                      # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(OneSeat, _name, None)

if __name__ == "__main__":
    unittest.main()
