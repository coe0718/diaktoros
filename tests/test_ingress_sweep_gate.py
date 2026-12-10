"""A sweep loop's deliveries at the real reviewer gate (#2991, review of #2992).

Paused means nothing wakes a seat: the sweep's own delivery taken just before the pause, a
repo hook the loop still has from before it moved onto the sweep, and a watchdog re-drive are
all dropped by the gate, and the operator's own ``hermes dk review`` still acts. And a head
that GitHub's hook and the sweep both deliver, on a loop moved between the two modes, is one
review in the run ledger.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_fixer_gating as fg  # noqa: E402
import test_ingress_sweep as tis  # noqa: E402
import test_review_follows_head as base  # noqa: E402
from diaktoros import app_ingress, bounce, gate, review_kick, run_supervisor, util  # noqa: E402
from diaktoros.gate import failures as gate_failures  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from scripts import gate_reviewer  # noqa: E402

ROUTE = types.ModuleType("__main__")      # the gateway ran the gate's script from a route
ROUTE.__file__ = str(Path(gate_reviewer.__file__))
LIVE = {**fg.LIVE, "head": {**fg.LIVE["head"], "repo": {"full_name": fg.REPO}}}


def github_says(action: str, sender: str = "fixer") -> dict:
    """GitHub's own ``pull_request`` event for the pull request, as a repo hook posts it."""
    return {"action": action, "number": 7, "sender": {"login": sender},
            "repository": {"full_name": fg.REPO}, "pull_request": LIVE,
            **({"requested_reviewer": {"login": "reviewer"}} if action == "review_requested"
               else {})}


class AtTheGate(tis.Sweep):
    def setUp(self):
        super().setUp()
        self.db = base.new_ledger(self)

    def gate(self, event, how="route"):
        """``event`` through ``gate_reviewer.main`` with the real ``gate.context`` and the real
        run ledger. ``how`` the gate was started: ``route`` (its script is ``__main__``),
        ``redrive`` (the watchdog's mark) or ``operator`` (an in-process gate call)."""
        def enqueue(loop, seat, number, head, *, turn_key="", settle=0.0):
            delivery = f"{loop['repo']}:{number}:{head}:{seat}" + (f":{turn_key}" if turn_key else "")
            return run_supervisor.Supervisor(self.db).submit(
                delivery, loop["repo"], number, head, seat, turn_key=turn_key)
        env = {k: v for k, v in os.environ.items() if k != gate_failures.REDRIVE_ENV}
        if how == "redrive":
            env[gate_failures.REDRIVE_ENV] = "k"
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in (
                    mock.patch.dict(os.environ, env, clear=True),
                    mock.patch.dict(sys.modules, {"__main__": ROUTE}),
                    mock.patch.object(gate_reviewer.sys, "stdin", io.StringIO(json.dumps(event))),
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()),
                    mock.patch.object(gate_reviewer.gh, "pr", return_value=LIVE),
                    mock.patch.object(gate_reviewer.gate, "fetch_reviews", return_value=[]),
                    mock.patch.object(gate_reviewer.gate, "drain_seat"),
                    mock.patch.object(gate_reviewer, "check_requester"),
                    mock.patch.object(gate_reviewer, "check_caps", return_value=0),
                    mock.patch.object(gate_reviewer.merge_check, "mark_pending"),
                    mock.patch.object(gate_reviewer.merge_check, "refresh_new_head"),
                    mock.patch.object(gate_reviewer.observer, "notify"),
                    mock.patch.object(bounce, "reason", return_value=""),
                    mock.patch.object(bounce, "rows", return_value=[]),
                    mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue)):
                stack.enter_context(patch)
            if how == "operator":
                stack.enter_context(util.gate_call())
            with self.assertRaises(SystemExit) as stop:
                gate_reviewer.main()
        self.assertIn(stop.exception.code, (None, 0))
        if how != "operator":             # an in-process call prints nothing: it returns
            self.assertIn("[SILENT]", out.getvalue())

    def reviews(self) -> list:
        with ledger.connect(self.db) as con:
            return con.execute("SELECT pr, head, seat FROM runs").fetchall()

    def said(self) -> str:
        path = self.st.dir / "gate-decisions.jsonl"
        return path.read_text() if path.exists() else ""

    def swept(self, prs) -> list:
        """One sweep with the real delivery; the events it posted to the reviewer's route."""
        posted = []

        def fire(route, event, body, tag, host=None, **kw):
            posted.append((route, body))
            return True
        self.sweep(prs, armed=None, fire=fire)
        self.assertEqual({route for route, _ in posted} - {"one-review"}, set())
        return [body for _, body in posted if body.get("action") == "review_requested"]

    # -- paused ---------------------------------------------------------------------------------

    def test_paused_a_route_wake_and_a_redrive_are_dropped_and_the_operators_review_acts(self):
        mine = review_kick.review_requested(self.loop, LIVE, fg.HEAD, "fixer", recovered=True)
        app_ingress.set_paused(self.st, True)
        for event, how in ((github_says("opened"), "route"),            # a hook left behind
                           (github_says("review_requested"), "route"),
                           (mine, "route"),                              # the sweep's own
                           (github_says("review_requested"), "redrive")):
            with self.subTest(action=event["action"], how=how):
                self.gate(event, how)
                self.assertEqual(self.reviews(), [])
        self.assertIn("one is paused: the delivery is dropped (`hermes dk arm` resumes)",
                      self.said())
        self.assertNotIn("the App's", self.said())
        self.gate(github_says("review_requested"), "operator")
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")], "`hermes dk review` acts")

    def test_armed_each_of_them_acts(self):
        for how in ("route", "redrive", "operator"):
            self.gate(github_says("review_requested"), how)
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertNotIn("is dropped", self.said())

    def test_a_flag_that_cannot_be_read_drops_the_wake_and_says_unknown(self):
        (self.st.dir / app_ingress.FILE).parent.mkdir(parents=True, exist_ok=True)
        (self.st.dir / app_ingress.FILE).write_text("{not json")
        self.gate(github_says("opened"))
        self.assertEqual(self.reviews(), [])
        self.assertIn("cannot be read or is malformed: the delivery is dropped, not guessed armed",
                      self.said())

    def test_a_webhook_loops_route_wake_is_not_read_against_the_flag(self):
        """Its pause is its hooks being inactive: GitHub sends nothing. The flag is not its."""
        self.ingress("repo-hooks")
        app_ingress.set_paused(self.st, True)
        self.gate(github_says("review_requested"), "redrive")
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.gate(github_says("review_requested"))
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertNotIn("is dropped", self.said())

    def test_a_delivery_that_raced_a_pause_is_dropped_and_delivered_again_once_armed(self):
        """The sweep read the loop armed and posted the review; ``arm --pause`` landed before
        the gate ran. Nothing starts while it is paused, and nothing is lost: once armed, the
        next sweep delivers the same head again and the gate queues its one review."""
        asked = [tis.pr(7, requested=True)]
        event, = self.swept(asked)
        app_ingress.set_paused(self.st, True)
        self.gate(event)
        self.assertEqual(self.reviews(), [])
        self.assertEqual(self.swept(asked), [], "paused: the sweep delivers nothing")
        app_ingress.set_paused(self.st, False)
        again, = self.swept(asked)
        self.gate(again)
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertEqual(self.swept(asked), [], "decided: owed no longer")

    def test_one_opened_since_arming_that_raced_a_pause_is_delivered_again_too(self):
        self.sweep([])
        opened = [tis.pr(7, opened=tis.LATER)]            # nobody requested: its author cannot
        event, = self.swept(opened)
        app_ingress.set_paused(self.st, True)
        self.gate(event)
        app_ingress.set_paused(self.st, False)
        again, = self.swept(opened)
        self.gate(again)
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertEqual(self.swept(opened), [])

    # -- one review, whoever delivers -------------------------------------------------------------

    def test_a_head_the_hook_and_the_sweep_both_deliver_is_one_review(self):
        """Vex's F5, with the real delivery and the real ledger. On repo hooks GitHub announces
        the request; the loop is then moved onto the sweep with its hook left in place. The
        sweep delivers the same head, the hook delivers it again, and the ledger holds one."""
        asked = [tis.pr(7, requested=True)]
        self.ingress("repo-hooks")
        self.gate(github_says("opened"))
        self.gate(github_says("review_requested"))
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.ingress("sweep")
        mine, = self.swept(asked)
        self.assertTrue(mine[review_kick.RECOVERED] and mine[review_kick.DELIVERY])
        self.gate(mine)
        self.gate(github_says("review_requested"))        # the hook it still has
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])
        self.assertEqual(self.swept(asked), [], "and the sweep does not deliver it twice")
        self.ingress("repo-hooks")                        # and back
        self.gate(github_says("review_requested"))
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])

    def test_the_sweep_first_then_the_hook_is_one_review_too(self):
        self.sweep([])
        mine, = self.swept([tis.pr(7, opened=tis.LATER)])
        self.gate(mine)
        self.gate(github_says("opened"))
        self.gate(github_says("review_requested"))
        self.assertEqual(self.reviews(), [(7, fg.HEAD, "reviewer")])


for _name in dir(tis.Sweep):              # that module runs its own tests
    if _name.startswith("test_") and _name not in vars(AtTheGate):
        setattr(AtTheGate, _name, None)

if __name__ == "__main__":
    unittest.main()
