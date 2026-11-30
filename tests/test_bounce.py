"""#2795: a fixer head that is not ready goes back to the fixer before its review.

The rule (``bounce``: no test changed in the PR, or a finding the fixer's answers mark not fixed;
at most two per verdict), the reviewer gate's step (``gate_reviewer.bounced``, through the real
``main``), the bounce turn (its role, prompt, launch and push scope), and its end without a push,
which hands the head back to the reviewer gate.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import bounce, config, gate, gh, prompts, review_kick, safe_push  # noqa: E402
from diaktoros import explain_next  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.run_supervisor import Supervisor, claims, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from scripts import gate_reviewer  # noqa: E402

REPO = "acme/widgets"
HEAD, NEXT = "a" * 40, "b" * 40
CODE = [{"filename": "diaktoros/x.py"}, {"filename": "docs/x.md"}]
TESTED = CODE + [{"filename": "tests/test_x.py"}]
OPEN = {"F1": {"state": "open", "head": HEAD, "text": "x.py:1: off by one",
               "last_text": "x.py:1: off by one"},
        "F2": {"state": "open", "head": HEAD, "text": "no test", "last_text": "no test"}}


class Home(unittest.TestCase):
    """A loop with fixer pushes on, its state, and a host ledger of its own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.loop = config.normalize({
            "id": "widgets", "repo": REPO, "base": "main", "cap": 3, "fixers": ["fixer"],
            "reviewers": ["reviewer"], "read_token": "reader", "clone": str(self.root),
            "state_dir": str(self.root / "state"), "unattended_fixer_push": True,
            "seats": {"reviewer": {"profile": "rev", "route": "r", "login": "reviewer"},
                      "fixer": {"profile": "fix", "route": "f", "login": "fixer"}}})
        self.st = state_mod.state_for(self.loop)
        self.db = self.root / "runs.sqlite"
        self.sup = Supervisor(self.db)

    def add(self, head, key, state="pending", pushed=False):
        """A fixer row ``key`` at ``head``, in ``state``."""
        delivery = f"d-{head[:4]}-{key}"
        self.sup.enqueue(delivery, REPO, 8, head, "fixer", turn_key=key)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, push_confirmed=? WHERE delivery=?",
                        (state, 1.0 if pushed else None, delivery))
        return self.sup.get(delivery)

    def answered(self, statuses):
        """The fixer's posted answers at ``HEAD``, stating ``statuses`` (``finding_status``)."""
        row = self.add(HEAD, "t-answers", "succeeded", pushed=True)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO fixer_answers(run_id,repo,pr,base,head,body,state,created,"
                        "updated,statuses) VALUES(?,?,8,?,?,'a','posted',0,0,?)",
                        (row["id"], REPO, HEAD, HEAD, json.dumps(statuses)))

    def files(self, files):
        return mock.patch.object(gh, "pr_files_read", return_value=(files, ""))


class Rule(Home):
    def test_code_with_no_test_is_untested_and_docs_or_tests_alone_are_not(self):
        self.assertEqual(bounce.untested(CODE), ["diaktoros/x.py"])
        for files in (TESTED, [{"filename": "docs/x.md"}, {"filename": "README.md"}],
                      [{"filename": "tests/test_x.py"}], []):
            with self.subTest(files=files):
                self.assertEqual(bounce.untested(files), [])

    def test_the_reason_names_what_is_unfinished(self):
        with self.files(CODE + [{"filename": "diaktoros/y.py"}]):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db),
                             "the PR changes code (`diaktoros/x.py` and 1 more) but no test file")
        self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        with self.files(TESTED):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db),
                             "the fixer's answers mark F2 not fixed")

    def test_a_not_fixed_status_counts_only_while_its_finding_is_open(self):
        # A newer review closed F2 after the answers that marked it: nothing is sent back.
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        self.st.findings_put(8, {"findings": {**OPEN, "F2": {**OPEN["F2"], "state": "fixed"}},
                                 "last_head": HEAD})
        with self.files(TESTED):
            self.assertEqual(bounce.reason(self.loop, 8, db=self.db), "")

    def test_a_tested_pr_or_an_unreadable_file_list_is_not_sent_back(self):
        for read in ((TESTED, ""), (None, "HTTP 502")):
            with self.subTest(read=read), \
                    mock.patch.object(gh, "pr_files_read", return_value=read):
                self.assertEqual(bounce.reason(self.loop, 8, db=self.db), "")

    def test_the_setting_is_on_by_default_and_needs_fixer_pushes(self):
        self.assertTrue(config.bounce_before_review(self.loop))
        self.assertFalse(config.bounce_before_review({**self.loop, "bounce_before_review": False}))
        self.assertFalse(config.bounce_before_review({**self.loop,
                                                      "unattended_fixer_push": False}))
        self.assertTrue(bounce.bounces(self.loop, "Fixer"))
        self.assertFalse(bounce.bounces(self.loop, "someone"))
        self.assertFalse(bounce.bounces({**self.loop, "review_only": ["fixer"]}, "fixer"))


class Hold(Home):
    def hold(self, head=HEAD, rounds=0, files=CODE):
        queued = []

        def enqueue(loop, seat, number, head, *, turn_key=""):
            queued.append((seat, number, head, turn_key))
            self.add(head, turn_key)
            return "enqueued"
        with self.files(files), mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            why = bounce.hold(self.loop, 8, head, "fixer", rounds, db=self.db)
        return why, queued

    def test_an_untested_head_is_queued_as_a_bounce_turn_instead_of_its_review(self):
        why, queued = self.hold()
        self.assertEqual(queued, [("fixer", 8, HEAD, "bounce:0:1")])
        self.assertEqual(why, f"head {HEAD[:7]} goes back to the fixer before its review: the PR "
                              "changes code (`diaktoros/x.py`) but no test file (bounce 1 of 2 "
                              "this round; no verdict spent)")

    def test_while_its_bounce_is_open_the_head_is_not_reviewed_and_once_ended_it_is(self):
        self.hold()
        why, queued = self.hold()
        self.assertEqual(queued, [])
        self.assertIn("is back with the fixer before its review", why)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded'")
        self.assertEqual(self.hold(), ("", []))

    def test_two_bounces_per_verdict_then_the_review_runs(self):
        self.add("c" * 40, "bounce:0:1", "succeeded", pushed=True)
        self.add("d" * 40, "bounce:0:2", "succeeded", pushed=True)
        self.assertEqual(self.hold(), ("", []))
        # An earlier round's bounces do not count against this one.
        why, queued = self.hold(rounds=1)
        self.assertEqual(queued, [("fixer", 8, HEAD, "bounce:1:1")])
        self.assertIn("(bounce 1 of 2 this round", why)

    def test_nothing_unfinished_or_the_setting_off_queues_nothing(self):
        self.assertEqual(self.hold(files=TESTED), ("", []))
        self.loop["bounce_before_review"] = False
        self.assertEqual(self.hold(), ("", []))


def payload(action, sender):
    return {"action": action, "number": 8, "sender": {"login": sender},
            "requested_reviewer": {"login": "reviewer"},
            "pull_request": {"number": 8, "state": "open", "draft": False,
                             "head": {"sha": HEAD}, "base": {"ref": "main"},
                             "user": {"login": "fixer"}}}


class Gate(Home):
    """The real ``gate_reviewer.main``, GitHub and the seat calls stubbed."""

    def run_gate(self, action, sender, why="the PR changes code but no test file", **extra):
        st = mock.Mock(wraps=self.st)
        st.inflight.return_value = False
        st.human_hold.return_value = None
        st.release_if.return_value = True
        out = io.StringIO()
        with mock.patch.object(gate_reviewer.sys, "stdin",
                               io.StringIO(json.dumps(payload(action, sender)))), \
                contextlib.redirect_stdout(out), \
                mock.patch.object(gate_reviewer.gate, "context", return_value=(self.loop, st)), \
                mock.patch.object(gate_reviewer.gh, "pr",
                                  return_value=payload(action, sender)["pull_request"]), \
                mock.patch.object(gate_reviewer.gate, "fetch_reviews", return_value=[]), \
                mock.patch.object(gate_reviewer.gate, "drain_seat"), \
                mock.patch.object(gate_reviewer, "check_requester"), \
                mock.patch.object(gate_reviewer, "check_caps", return_value=extra.get("rounds", 0)), \
                mock.patch.object(gate_reviewer.gate, "block_pr_agent") as review, \
                mock.patch.object(gate_reviewer.observer, "notify"), \
                mock.patch.object(bounce, "reason", return_value=why), \
                mock.patch.object(bounce, "rows", return_value=[]), \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as queued:
            try:
                gate_reviewer.main()
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        self.release = st.release_if
        return out.getvalue(), review, queued

    def test_the_fixers_handoff_of_an_unfinished_head_queues_the_fixer_not_the_review(self):
        out, review, queued = self.run_gate("review_requested", "fixer")
        review.assert_not_called()
        queued.assert_called_once_with(self.loop, "fixer", 8, HEAD, turn_key="bounce:0:1")
        self.release.assert_called_with("fixer", gate.seat_key(self.loop, 8))
        self.assertIn("[SILENT]", out)

    def test_a_ready_head_is_reviewed_as_before(self):
        _out, review, queued = self.run_gate("review_requested", "fixer", why="")
        review.assert_called_once()
        queued.assert_not_called()

    def test_a_maintainers_request_is_reviewed_whatever_the_head(self):
        self.loop["triage"] = {"maintainers": ["coe"]}
        _out, review, queued = self.run_gate("review_requested", "coe")
        review.assert_called_once()
        queued.assert_not_called()


class Turn(Home):
    def test_a_bounce_turn_runs_its_own_prompt(self):
        row = self.add(HEAD, "bounce:0:1")
        self.assertEqual(turns._turn_role(row), "bounce")
        self.assertTrue(prompts.revision("bounce"))
        self.assertEqual(explain_next.turn_name("bounce:0:1"),
                         "the bounce (sent back before review) fixer turn")

    def launch(self, files=CODE):
        row = self.add(HEAD, "bounce:0:1")
        turn = turns._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        sup = Supervisor(self.db)
        with self.files(files), mock.patch.object(sup, "_policy_hold", return_value=False), \
                mock.patch.object(gh, "pr_url", return_value="https://x/8"), \
                mock.patch("diaktoros.issue_facts.section", return_value=""):
            return sup._prepare_bounce_launch(turn, {"ref": "fix-8"})

    def test_its_launch_names_why_and_the_open_findings_and_needs_no_verdict(self):
        self.st.findings_put(8, {"findings": dict(OPEN), "last_head": HEAD})
        self.answered({"F1": "fixed", "F2": "not-fixed"})
        launch = self.launch(TESTED)
        self.assertTrue(launch.scope.bounce)
        self.assertFalse(launch.scope.ci_fix)
        self.assertIn("goes back to you before its review", launch.prompt)
        self.assertIn("## Why this head came back (from the host)\n\nthe fixer's answers mark F2 "
                      "not fixed", launch.prompt)
        self.assertIn('- **F1** (fixed): "x.py:1: off by one"', launch.prompt)
        self.assertIn('- **F2** (not fixed): "no test"', launch.prompt)

    def test_a_head_with_nothing_left_to_send_back_runs_nothing(self):
        with self.assertRaises(ValueError) as caught:
            self.launch(TESTED)
        self.assertEqual(str(caught.exception), bounce.NOTHING_LEFT)

    def live_pr(self, head=HEAD):
        return {"number": 8, "state": "open", "draft": False, "user": {"login": "fixer"},
                "head": {"sha": head, "ref": "fix-8"}, "base": {"ref": "main"}}

    def test_its_claim_needs_no_verdict_and_a_moved_head_supersedes_it(self):
        row = self.add(HEAD, "bounce:0:1")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET push_admitted=1 WHERE id=?", (row["id"],))
        row = self.sup.get(row["delivery"])
        for head, superseded in ((HEAD, None), (NEXT, turns.run_supervisor.FIX_VERDICT_SUPERSEDED)):
            with self.subTest(head=head[:4]), \
                    mock.patch.object(config, "by_repo", return_value=self.loop), \
                    mock.patch.object(gh, "api", return_value=self.live_pr(head)), \
                    mock.patch.object(gh, "reviews", side_effect=AssertionError("no verdict read")), \
                    mock.patch("diaktoros.merge_only.leads_to", return_value=True):
                read = turns._ClaimRead()
                self.sup._claim_read_fixer(row, read)
                self.assertEqual((read.superseded, read.read_error, read.retry_read),
                                 (superseded, "", False))

    def test_its_launch_is_the_bounce_launch(self):
        row = self.add(HEAD, "bounce:0:1")
        turn = turns._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        with mock.patch.object(gh, "api", return_value=self.live_pr()), \
                mock.patch.object(Supervisor, "_prepare_bounce_launch",
                                  return_value="bounce launch") as launch:
            self.assertEqual(self.sup._prepare_pr_launch(turn), "bounce launch")
        launch.assert_called_once_with(turn, self.live_pr()["head"])

    def test_its_push_is_handed_to_safe_push_as_one_with_no_verdict_to_answer(self):
        # safe_push's ``ci_fix`` is exactly that (it asks ``authorize`` for no verdict, #306).
        for flag, want in ((True, True), (False, False)):
            with self.subTest(bounce=flag):
                server = object.__new__(broker_ipc.RunBroker)
                server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b", "run", "db",
                                                   bounce=flag)
                sup = mock.Mock()
                with mock.patch.object(safe_push, "push", return_value={"new_head": NEXT}) as push:
                    server._push_under_intent(sup, self.loop, {"manifest": {}})
                self.assertIs(push.call_args.kwargs["ci_fix"], want)
        self.assertFalse(broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b").bounce)


class Ended(Home):
    def pr(self, head=HEAD):
        return {"number": 8, "head": {"sha": head}, "user": {"login": "fixer"}}

    def after(self, row, state="succeeded", head=HEAD):
        with mock.patch.object(gh, "api", return_value=self.pr(head)), \
                mock.patch.object(review_kick, "kick", return_value=True) as kick:
            handed = bounce.after_turn(self.loop, row, state, db=self.db)
        return handed, kick

    def test_a_bounce_that_ended_without_a_push_hands_its_head_to_the_reviewer_gate(self):
        for state in bounce.ENDED:
            with self.subTest(state=state):
                row = self.add(HEAD, f"bounce:0:{state}", state)
                handed, kick = self.after(row, state)
                self.assertTrue(handed)
                kick.assert_called_once_with(self.loop, self.pr(), HEAD, "fixer",
                                             "bounce-ended-8")

    def test_nothing_is_handed_after_a_push_a_wait_a_moved_head_or_another_turn(self):
        pushed = self.add(HEAD, "bounce:0:1", "succeeded", pushed=True)
        waiting = self.add(HEAD, "bounce:0:2", "waiting")
        plain = self.add(HEAD, "", "succeeded")
        for row, state, head in ((pushed, "succeeded", HEAD), (waiting, "waiting", HEAD),
                                 (self.add(HEAD, "bounce:0:3", "failed"), "failed", NEXT),
                                 (plain, "succeeded", HEAD)):
            with self.subTest(key=row["turn_key"], state=state, head=head[:4]):
                handed, kick = self.after(row, state, head)
                self.assertFalse(handed)
                kick.assert_not_called()

    def test_the_workers_end_of_a_bounce_turn_asks_for_it(self):
        row = self.add(HEAD, "bounce:0:1", "running")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET owner='w', launch_intent=1 WHERE id=?", (row["id"],))
        row = self.sup.get(row["delivery"])
        turn = turns._Turn(row["id"], "w", 60, rc=1, error="boom", row=row, loop=self.loop)
        with mock.patch.object(self.sup, "failure_notice"), \
                mock.patch.object(self.sup, "_refresh_check"), \
                mock.patch.object(self.sup, "recover"), \
                mock.patch.object(claims, "release_seat"), \
                mock.patch.object(bounce, "after_turn") as after:
            self.sup._production_finish(turn)
        after.assert_called_once()
        loop, got, state, db = after.call_args.args
        self.assertEqual((got["id"], state, db), (row["id"], "failed", self.sup.db))


sys.path.insert(0, str(ROOT / "tests"))
import test_fixer_answers as answers_base  # noqa: E402


class Answers(answers_base.Base):
    """The real broker on a real socket (``test_fixer_answers``' harness)."""

    def test_a_bounce_turn_with_nothing_to_change_posts_its_answers_and_is_done(self):
        import dataclasses
        self.scope = dataclasses.replace(self.scope, bounce=True)
        with ledger.connect(self.db) as con:            # the row's own key, as the gate wrote it
            con.execute("UPDATE runs SET turn_key='bounce:0:1'")
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertEqual(result, {"ok": True, "result": {"accepted": True, "answers": "posted"}})
            self.assertTrue(server.completed)
        self.assertEqual([p.rsplit("/", 1)[1] for p, _, _ in self.fake.posts()], ["comments"])

    def test_any_other_fixer_turn_must_still_push_first(self):
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertFalse(result["ok"])
            self.assertIn("confirmed push", result["error"])
        self.assertEqual(self.fake.posts(), [])

    def test_the_answers_ledger_takes_it_only_from_a_bounce_row(self):
        # The scope is host-built; the ledger checks the row's own key too, as for a dispute.
        import dataclasses
        self.scope = dataclasses.replace(self.scope, bounce=True)
        with self.serving() as server:
            result = self.send(server, {"operation": "request_review",
                                        "body": answers_base.ANSWERS})
            self.assertFalse(result["ok"])
            self.assertIn("answers comment unrecorded", result["error"])
        self.assertEqual(self.fake.posts(), [])


class Broker(unittest.TestCase):
    def test_a_bounce_turn_may_answer_with_nothing_pushed(self):
        server = object.__new__(broker_ipc.RunBroker)
        server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b", bounce=True)
        with mock.patch.object(broker_ipc.RunBroker, "_partial_view", return_value=""):
            self.assertTrue(server._may_answer_only())
            server.scope = broker_ipc.RunScope(REPO, 8, HEAD, "fixer", "b")
            self.assertFalse(server._may_answer_only())


if __name__ == "__main__":
    unittest.main()
