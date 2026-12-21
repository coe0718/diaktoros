"""#2565: fix several related issues in one issue-fix turn and one PR.

``hermes dk fix --issue A --with B [--with C]`` checks every issue as a single fix is checked, plus
that none is already in an unfinished fix run or fixed by an open PR, then queues one turn for A
with turn key ``batch:B,C``. The launch and the publication check the members again; the prompt
shows them; the PR has a ``Fixes`` line for each and their labels; the ledger counts the PR for
every member; and a member's own hand-off waits while the batch's run is unfinished.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import os
import re
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_issue_fix as tif  # noqa: E402
from diaktoros import broker, continue_run, fix_batch, fix_hold, fix_reply_state, gate, gh  # noqa: E402
from diaktoros.broker import issue_prs  # noqa: E402
from diaktoros import fix_declined, fix_reply, fix_restart, fix_settle  # noqa: E402
from diaktoros import issue_facts, run_supervisor, safe_push, state as state_mod  # noqa: E402
from diaktoros import cli, config, desktop_api, issue_deps  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.cli import fix_command  # noqa: E402
from diaktoros.run_supervisor import issue_inputs, ledger_schema, turn_prompts  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

A, B, C = 12, 13, 14


def batch_issue(number, **changes):
    found = tif.issue(number=number, **changes)
    found["title"] = f"Issue {number}"
    found["body"] = changes.get("body", f"Body of {number}.")
    return found


class Ledger(tif.Base):
    """The run ledger ``self.db`` is the production one; GitHub answers each issue by number."""

    def setUp(self):
        super().setUp()
        run_supervisor.Supervisor(self.db)
        patch = mock.patch.object(run_supervisor, "production_ledger", return_value=self.db)
        patch.start()
        self.addCleanup(patch.stop)
        self.issues = {n: batch_issue(n) for n in (A, B, C, 15)}
        self.open_prs = []

    def api(self, loop, path, method="GET", body=None, login=None):
        if path == f"/repos/{tif.REPO}/git/ref/heads/main":
            return {"ref": "refs/heads/main", "object": {"sha": tif.BASE}}
        if path.startswith(f"/repos/{tif.REPO}/issues/") and path.count("/") == 5:
            return self.issues.get(int(path.rsplit("/", 1)[1]))
        return None

    def github(self):
        """GitHub as ``api`` and the open PR listing ``self.open_prs``, for the test's body."""
        stack = mock.patch.multiple(gh, api=mock.Mock(side_effect=self.api),
                                    open_prs_read=mock.Mock(side_effect=lambda loop:
                                                            (self.open_prs, "")))
        return stack

    def fix_run(self, number, state="running", key="issue-fix"):
        """An issue-fix run of ``number`` in ``state``, turn key ``key``."""
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{tif.REPO}:{number}:{tif.BASE}:issue_fixer:{key}", tif.REPO, number,
                    tif.BASE, "issue_fixer", turn_key=key)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=? WHERE pr=? AND turn_key=?", (state, number, key))
            return con.execute("SELECT id FROM runs WHERE pr=? AND turn_key=?",
                               (number, key)).fetchone()[0]

    def runs(self):
        with ledger.connect(self.db) as con:
            return [tuple(r) for r in con.execute("SELECT pr, head, turn_key FROM runs WHERE "
                                                  "seat='issue_fixer' ORDER BY rowid")]


class Keys(unittest.TestCase):
    def test_the_turn_key_carries_the_members_and_only_a_batch_has_them(self):
        self.assertEqual(fix_batch.turn_key([B, C]), "batch:13,14")
        for key, found in (("batch:13,14", (B, C)), ("batch:13", (B,)),
                           ("batch:13,14:ask2", (B, C)), ("batch:13:reply99", (B,)),
                           ("batch:13,13", ()), ("batch:13,14,15", ()), ("batch:", ()),
                           ("batch:013", ()), ("batch:13:other1", ()), ("from-pr:9", ()),
                           ("issue-fix", ()), (None, ())):
            with self.subTest(key):
                self.assertEqual(fix_batch.members(key), found)
        self.assertEqual(fix_batch.resumed_key((B, C), "issue-fix:ask3"), "batch:13,14:ask3")
        self.assertEqual(fix_batch.MAX_MEMBERS + 1, issue_facts.MAX_ISSUES)

    def test_the_prs_labels_are_the_union_with_only_the_most_urgent_priority(self):
        self.assertEqual(fix_batch.pr_labels([["bug", "P2", "webhooks"], ["Bug", "P1", "docs"],
                                              ["P3"]]),
                         ["bug", "webhooks", "P1", "docs"])
        self.assertEqual(fix_batch.pr_labels([["bug"], ["docs"]]), ["bug", "docs"])


class Command(Ledger):
    def cli(self, *batch, from_pr=None):
        out = io.StringIO()
        args = SimpleNamespace(loop=None, issue=A, with_=list(batch), from_pr=from_pr)

        def enqueue(loop, seat, number, head, turn_key=""):   # the ledger's own dedup
            return run_supervisor.Supervisor(self.db).submit(
                f"{loop['repo']}:{number}:{head}:{seat}:{turn_key}", loop["repo"], number, head,
                seat, turn_key=turn_key)
        with mock.patch("diaktoros.cli.operations._one_loop", return_value=self.loop), \
                self.github(), mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue), \
                redirect_stdout(out):
            return fix_command.cmd_fix(args), out.getvalue()

    def test_it_queues_one_turn_for_the_primary_with_the_members_and_only_once(self):
        code, said = self.cli(B, C)
        self.assertEqual(code, 0, said)
        self.assertIn("#12 with #13, #14: one fix queued from main at ccccccc", said)
        again, said_again = self.cli(B, C)
        self.assertEqual(again, 1)                 # its own unfinished run holds them now
        self.assertIn("#12 is already in an unfinished fix run (the batch fix of #12)", said_again)
        self.assertEqual(self.runs(), [(A, tif.BASE, "batch:13,14")])

    def test_its_follow_line_names_status_not_explain_with_the_issue(self):
        """#3006: ``explain --pr`` takes a pull request; the batch's run is the issue's, which
        ``status`` lists."""
        code, said = self.cli(B, C)
        self.assertEqual(code, 0, said)
        self.assertIn(f"`hermes dk status --loop {self.loop['id']}` lists it while it is queued, "
                      "and if it stalls or fails, while it is among the ten newest runs needing "
                      "attention (the `… more` line under them names a longer listing)", said)
        self.assertNotIn("--pr", said)

    def refused(self, *batch, why, **kw):
        before = self.runs()
        code, said = self.cli(*batch, **kw)
        self.assertEqual(code, 1, said)
        self.assertIn(why, said)
        self.assertEqual(self.runs(), before)

    def test_each_refusal_names_the_issue_and_the_check_that_failed(self):
        cases = {
            "closed": (lambda: self.issues[B].update(state="closed"),
                       "#13 can't be fixed now: no longer eligible: the issue is no longer open"),
            "no fix label": (lambda: self.issues[C].update(labels=[{"name": "bug"}]),
                             "#14 can't be fixed now: no longer eligible"),
            "plan-first": (lambda: self.issues[C].update(labels=[{"name": tif.LABEL},
                                                                  {"name": "plan-first"}]),
                           "#14 is plan-first and has no approved plan: fix it on its own"),
            "open ask": (lambda: state_mod.state_for(self.loop).fix_ask_set(B, "question", 5,
                                                                             "Which file?"),
                         "#13 has an open question or plan from the fixer: answer it first"),
            "open PR": (lambda: self.open_prs.append({"number": 40, "body": "Fixes #14"}),
                        "#14 is already fixed by open PR #40"),
            "own run": (lambda: self.fix_run(C, "pending"),
                        "#14 is already in an unfinished fix run (the fix of #14)"),
            "blocked run": (lambda: self.fix_run(C, "blocked"),
                            "#14 is already in an unfinished fix run (the fix of #14)"),
            "uncertain run": (lambda: self.fix_run(B, "uncertain", "batch:14"),
                              "#13 is already in an unfinished fix run (the batch fix of #13)"),
            "another batch": (lambda: self.fix_run(15, "running", "batch:13"),
                              "#13 is already in an unfinished fix run (the batch fix of #15)"),
        }
        for name, (arrange, why) in cases.items():
            with self.subTest(name):
                self.issues = {n: batch_issue(n) for n in (A, B, C, 15)}
                self.open_prs = []
                state_mod.state_for(self.loop).fix_ask_drop(B)
                with ledger.connect(self.db) as con:
                    con.execute("DELETE FROM runs")
                arrange()
                self.refused(B, C, why=why)

    def test_two_batches_sharing_a_member_never_both_pass_the_check(self):
        """#3012 review F2: the overlap check and the enqueue are one step. Each batch waits in
        its check for the other to get there too; under the host lock the other never does."""
        arrived, results = threading.Semaphore(0), []
        real_tip = fix_hold._base_tip

        def tip(loop):
            arrived.release()
            arrived.acquire(timeout=0.5)       # without the lock, both get here before either queues
            arrived.release()
            return real_tip(loop)

        def enqueue(loop, seat, number, head, turn_key=""):
            return run_supervisor.Supervisor(self.db).submit(
                f"{loop['repo']}:{number}:{head}:{seat}:{turn_key}", loop["repo"], number, head,
                seat, turn_key=turn_key)

        def one(primary):
            try:
                results.append(fix_batch.enqueue(self.loop, primary, (B,))[1])
            except fix_batch.Refused as exc:
                results.append(str(exc))
        with self.github(), mock.patch.object(fix_hold, "_base_tip", side_effect=tip), \
                mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            threads = [threading.Thread(target=one, args=(n,)) for n in (A, 15)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(10)
        self.assertEqual(len([r for r in self.runs() if r[2] == "batch:13"]), 1, results)
        self.assertEqual(len([r for r in results if "#13 is already in an unfinished fix run" in r]),
                         1, results)

    def test_an_unmet_dependency_of_a_member_refuses_it(self):
        def deps(loop, number):
            if number == C:
                raise run_supervisor.RetryableError("issue #14 waiting for #3 (still open)")
        with mock.patch.object(issue_inputs, "issue_fix_dependencies", side_effect=deps):
            self.refused(B, C, why="#14 waits on its dependencies: issue #14 waiting for #3")

    def test_an_ended_run_of_an_issue_does_not_hold_it(self):
        self.fix_run(B, "succeeded")
        self.assertEqual(self.cli(B)[0], 0)

    def test_the_shape_is_checked_first(self):
        for batch, why in (((B, B), "an issue is named twice"), ((A,), "an issue is named twice"),
                           ((B, C, 15), "a batch is 2 to 3 issues"),
                           ((-1,), "positive numbers")):
            with self.subTest(batch):
                self.refused(*batch, why=why)
        self.refused(B, from_pr=9, why="give exactly one of --from-pr and --with")


class Launch(Ledger):
    def row(self):
        return {"repo": tif.REPO, "pr": A, "head": tif.BASE, "turn_key": "batch:13,14"}

    def test_a_closed_member_ends_the_turn_before_it_launches_naming_it(self):
        self.issues[C]["state"] = "closed"
        with self.github(), self.assertRaisesRegex(run_supervisor.IssueIneligible,
                                                   "batch member #14: no longer eligible"):
            turn_prompts.issue_fix_ready(self.loop, self.row())

    def test_an_unmet_member_dependency_holds_it_as_retryable(self):
        def deps(loop, number):
            if number == B:
                raise run_supervisor.RetryableError("issue #13 waiting for #3")
        with self.github(), mock.patch.object(issue_inputs, "issue_fix_dependencies",
                                              side_effect=deps), \
                self.assertRaisesRegex(run_supervisor.RetryableError, "batch member #13"):
            turn_prompts.issue_fix_ready(self.loop, self.row())

    def test_a_plan_first_member_ends_the_turn_before_it_launches(self):
        """#3012 review F5: the plan-first rule is checked at launch, as at the command."""
        self.issues[B]["labels"].append({"name": "plan-first"})
        with self.github(), self.assertRaisesRegex(run_supervisor.IssueIneligible,
                                                   "batch member #13 is plan-first"):
            turn_prompts.issue_fix_ready(self.loop, self.row())

    def test_a_plan_first_primary_ends_a_batch_turn_before_it_launches(self):
        """#3012 review round 2, F7: a batch never fixes a plan-first issue, its primary
        included; a single plan-first issue still launches, to post its plan."""
        self.issues[A]["labels"].append({"name": "plan-first"})
        with self.github(), self.assertRaisesRegex(run_supervisor.IssueIneligible,
                                                   "batch primary #12 is plan-first"):
            turn_prompts.issue_fix_ready(self.loop, self.row())
        with self.github():
            turn_prompts.issue_fix_ready(self.loop, {**self.row(), "turn_key": "issue-fix"})

    def test_the_prompt_shows_every_member_and_what_to_do_with_one_it_cant_fix(self):
        with self.github(), mock.patch.object(issue_facts, "maintainer_comments",
                                              return_value=([], "")):
            text = turn_prompts.issue_fix_prompt(self.loop, self.row())
        self.assertIn("## A batch: one fix for 3 issues", text)
        for number in (B, C):
            self.assertIn(f"## Issue #{number} (read by the host", text)
            self.assertIn(f"Body of {number}.", text)
            self.assertIn(f"Maintainers' comments on issue #{number}", text)
        # #3012 review F1: all or nothing; one it can't fix means no PR, and a question instead.
        self.assertIn("Open the PR only when the change fixes all of them", text)
        self.assertIn("open no PR: ask instead (`issue_comment --ask question`)", text)
        self.assertIn("Never write a closing keyword", text)
        single = turn_prompts.issue_fix_prompt
        with self.github(), mock.patch.object(issue_facts, "maintainer_comments",
                                              return_value=([], "")):
            alone = single(self.loop, {**self.row(), "turn_key": "issue-fix"})
        self.assertNotIn("A batch", alone)


class Publish(tif.BrokerWrite):
    """The broker's write for a batch run: the members' checks, the PR's lines and labels."""
    for _name in [n for n in dir(tif.BrokerWrite) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.issues = {n: batch_issue(n, labels=(tif.LABEL, "bug", f"P{n - 10}"))
                       for n in (A, B, C)}
        real = gh.api.side_effect

        def api(loop, path, method="GET", body=None, login=None):
            tail = path.rsplit("/", 1)[1]
            if method == "GET" and "/issues/" in path and tail.isdigit():
                self.calls.append((path, method, body, login))
                return self.issues[int(tail)]
            if path == f"/repos/{tif.REPO}/issues/40/labels" and method == "POST":
                self.calls.append((path, method, body, login))
                return [{"name": name} for name in body["labels"]]
            return real(loop, path, method, body, login)
        gh.api.side_effect = api
        scope = broker_ipc.RunScope(tif.REPO, A, tif.BASE, "issue_fixer", "diaktoros/issue-12",
                                    self.run_id, str(self.db), turn_key="batch:13,14")
        self.server = broker_ipc.RunBroker(self.loop, scope, self.root)

    def test_one_pr_with_a_fixes_line_for_each_issue_and_their_labels(self):
        self.issues[B]["labels"] = [{"name": n} for n in (tif.LABEL, "docs", "P1")]
        self.server._dispatch(self.open_pr())
        self.assertEqual(self.pushed[0]["batch"], (B, C))
        pr, labels, _request = self.posts()
        self.assertTrue(pr[1]["body"].rstrip().split("\n\n")[-2].endswith(
            "Fixes #12\nFixes #13\nFixes #14"), pr[1]["body"])
        self.assertEqual(issue_facts.closing_references(tif.REPO, pr[1]["body"]), [A, B, C])
        self.assertEqual(labels[1], {"labels": ["bug", "docs", "P1"]})   # P2, P1, P4: P1 wins

    def test_a_single_issues_pr_keeps_its_labels_as_they_are(self):
        self.issues[A]["labels"] = [{"name": n} for n in (tif.LABEL, "bug", "P1", "P2")]
        scope = broker_ipc.RunScope(tif.REPO, A, tif.BASE, "issue_fixer", "diaktoros/issue-12",
                                    self.run_id, str(self.db), turn_key="issue-fix")
        broker_ipc.RunBroker(self.loop, scope, self.root)._dispatch(self.open_pr())
        pr, labels, _request = self.posts()
        self.assertEqual(labels[1], {"labels": ["bug", "P1", "P2"]})
        self.assertTrue(pr[1]["body"].rstrip().split("\n\n")[-2].endswith("Fixes #12"))
        self.assertNotIn("Fixes #13", pr[1]["body"])

    def test_a_plan_first_member_refuses_the_pr_with_nothing_written(self):
        self.issues[C]["labels"].append({"name": "plan-first"})
        with self.assertRaisesRegex(broker_ipc.ProtocolError,
                                    "batch member #14 needs a plan first"):
            self.server._dispatch(self.open_pr())
        self.assertEqual((self.pushed, self.posts()), ([], []))
        self.assertIsNone(self.sup.issue_fix_result(self.run_id))

    def test_the_push_authorizes_each_member_and_names_the_one_refused(self):
        def authorize(loop, *, repo, number, plan_first=False):
            if number == C:
                raise broker.BrokerDenied("no longer eligible: the issue is no longer open")
            return "fix"
        with mock.patch.object(issue_prs, "authorize_issue_fix", side_effect=authorize), \
                self.assertRaisesRegex(safe_push.PreWrite, "batch member #14: no longer"):
            safe_push._issue_fix_reads(self.loop, tif.REPO, A, "/ref", "diaktoros/issue-12",
                                       (B, C))
        with mock.patch.object(issue_prs, "authorize_issue_fix", side_effect=authorize), \
                mock.patch.object(safe_push, "_fixer_identity", return_value={}), \
                mock.patch.object(safe_push, "_absent_branch"):
            self.assertEqual(safe_push._issue_fix_reads(self.loop, tif.REPO, A, "/ref",
                                                        "diaktoros/issue-12", (B,))[0], "fix")

    def test_the_push_reads_each_members_plan_first_rule_again(self):
        """#3012 review F5: a member that became plan-first after the record is refused at the
        push, in the same read as its eligibility."""
        asked = []

        def authorize(loop, *, repo, number, plan_first=False):
            asked.append((number, plan_first))
            if number == C and plan_first:
                raise broker.PlanRequired("issue #14 needs a plan first")
            return "fix"
        with mock.patch.object(issue_prs, "authorize_issue_fix", side_effect=authorize), \
                self.assertRaisesRegex(safe_push.PreWrite, "batch member #14: issue #14 needs"):
            safe_push._issue_fix_reads(self.loop, tif.REPO, A, "/ref", "diaktoros/issue-12",
                                       (B, C))
        self.assertEqual(asked, [(A, True), (B, True), (C, True)])   # round 2 F7: the primary too

    def test_a_description_that_closes_another_issue_is_refused_with_nothing_written(self):
        """#3012 review F6: the reviewer reads at most three closing issues, so the host's
        lines are the only ones; a member named again is no extra issue."""
        for scope_key, body in (("batch:13,14", "Fixes #1\nFixes #2\nFixes #3"),
                                ("issue-fix", "Also closes #13.")):
            with self.subTest(scope_key):
                scope = broker_ipc.RunScope(tif.REPO, A, tif.BASE, "issue_fixer",
                                            "diaktoros/issue-12", self.run_id, str(self.db),
                                            turn_key=scope_key)
                server = broker_ipc.RunBroker(self.loop, scope, self.root)
                with self.assertRaisesRegex(broker_ipc.ProtocolError,
                                            "the description closes #"):
                    server._dispatch(self.open_pr(body=body))
                self.assertEqual((self.pushed, self.posts()), ([], []))
        self.server._dispatch(self.open_pr(body="Fixes #13 and the rest."))
        self.assertEqual(len(self.pushed), 1)

    def test_a_members_plan_first_refusal_is_not_a_plan_to_post(self):
        def authorize(loop, *, repo, number, plan_first=False):
            raise broker.PlanRequired(f"issue #{number} needs a plan first")
        with mock.patch.object(issue_prs, "authorize_issue_fix", side_effect=authorize), \
                self.assertRaises(broker.BrokerDenied) as caught:
            fix_batch.authorize_members(self.loop, tif.REPO, (B,), plan_first=True)
        self.assertNotIsInstance(caught.exception, broker.PlanRequired)
        self.assertIn("batch member #13", str(caught.exception))

    def test_continue_re_authorizes_the_members_too(self):
        plan = {"stages": ["open_pr"], "conflicts": [], "fix": {"repo": tif.REPO, "number": A},
                "run": {"id": self.run_id, "turn_key": "batch:13,14"}}

        def authorize(loop, *, repo, number, plan_first=False):
            if number == B:
                raise broker.BrokerDenied("not eligible")
            return "fix"
        with mock.patch.object(issue_prs, "authorize_issue_fix", side_effect=authorize):
            continue_run._authorize(self.loop, plan)
        self.assertEqual(plan["conflicts"],
                         ["the issue fix is not authorized now: batch member #13: not eligible"])
        self.assertEqual(plan["stages"], [])


class PushBoundary(tif.ConfirmAfterPush):
    """The last check before a batch's push: ``open_branch``'s ``before_push`` reads every
    issue's policy again, after construction (#3012 review round 2, F5, F7)."""
    for _name in [n for n in dir(tif.ConfirmAfterPush) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.visible_after = 0
        self.attempts, self.asked, self.late = [], [], None
        cas = safe_push._git_cas.side_effect

        def push(*args, before_push, **kw):
            def attempt(created):
                before_push(created)
                self.attempts.append(created)       # reached only past the last check
            return cas(*args, before_push=attempt, **kw)
        safe_push._git_cas.side_effect = push

        def authorize(loop, *, repo, number, plan_first=False):
            self.asked.append((number, plan_first))
            if number == self.late and plan_first and safe_push._git_cas.called:
                raise broker.PlanRequired(f"issue #{number} needs a plan first")
            return "fix"
        issue_prs.authorize_issue_fix.side_effect = authorize

    def open_batch(self, batch=(B, C)):
        return safe_push.open_branch(self.loop, repo=tif.REPO, number=A, base=tif.BASE,
                                     branch="diaktoros/issue-12", manifest=self.manifest,
                                     batch=batch)

    def test_an_issue_that_became_plan_first_during_construction_is_never_pushed(self):
        for late, named in ((C, "batch member #14"), (A, "batch primary #12")):
            with self.subTest(late=late):
                self.late, self.attempts, self.asked = late, [], []
                safe_push._git_cas.reset_mock()
                safe_push._audit.reset_mock()
                with self.assertRaises(Exception) as refused:
                    self.open_batch()
                self.assertIn(named, str(refused.exception))
                self.assertEqual(self.attempts, [])
                self.assertEqual([c for c in safe_push._audit.call_args_list
                                  if c.args[1].get("phase") == "attempt"], [])
                self.assertEqual(self.asked[3:4], [(A, True)])   # the push's own read
        self.late, self.attempts = None, []
        self.assertEqual(self.open_batch()["outcome"], "published")
        self.assertEqual(len(self.attempts), 1)

    def test_a_single_issue_is_not_held_to_plan_first_at_the_push(self):
        self.late = A
        self.assertEqual(self.open_batch(batch=())["outcome"], "published")
        self.assertEqual(self.asked, [(A, False), (A, False)])


class After(Ledger):
    """Once the batch's PR is open, and while its run is unfinished."""

    def opened(self, pr=40, key="batch:13,14"):
        run_id = self.fix_run(A, "succeeded", key)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "pr_number,created,updated) VALUES(?,?,?,?,'pr',?,'requested',?,?,?)",
                        (run_id, tif.REPO, A, tif.BASE, "diaktoros/issue-12", pr, time.time(),
                         time.time()))

    def test_the_ledger_counts_the_batch_pr_for_every_member(self):
        self.opened()
        self.opened(41, "issue-fix")
        sup = run_supervisor.Supervisor(self.db)
        self.assertEqual(sup.issue_fix_prs(tif.REPO, A), [41, 40])
        self.assertEqual(sup.issue_fix_prs(tif.REPO, B), [40])
        self.assertEqual(sup.issue_fix_prs(tif.REPO, C), [40])
        self.assertEqual(sup.issue_fix_prs(tif.REPO, 15), [])

    def hand_off(self, number):
        with self.github(), mock.patch.object(fix_hold, "origin_pr", return_value=None), \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as queued:
            kind, text, _base, _outcome = fix_hold.hand_off(self.loop, number,
                                                            self.issues[number], auto=False)
        return kind, text, queued.call_count

    def test_a_members_hand_off_waits_while_its_batch_runs(self):
        """#3012 review F4: kept, so the sweep releases it once the batch ends."""
        self.fix_run(A, "running", "batch:13,14")
        self.assertEqual(self.hand_off(C), ("held", "waits for the batch fix of #12 to end", 0))
        self.assertEqual(fix_batch.waits(state_mod.state_for(self.loop)), {"14": A})
        self.assertEqual(self.hand_off(15)[0], "queued")

    def test_a_batch_waiting_on_an_answer_still_covers_its_members(self):
        """#3012 review F3: the answer resumes the same batch, so its members stay covered."""
        st = state_mod.state_for(self.loop)
        self.fix_run(A, "succeeded", "batch:13,14")
        st.fix_ask_set(A, "question", 5, "Which file?")
        self.assertEqual(self.hand_off(B)[0], "held")
        st.fix_ask_drop(A)
        st.kv_set_strict(st.dir / fix_reply_state.WAITING, {str(A): 77})
        self.assertEqual(fix_batch.covering(self.loop, C), A)
        st.kv_set_strict(st.dir / fix_reply_state.WAITING, {})
        self.assertIsNone(fix_batch.covering(self.loop, C))
        self.fix_run(A, "succeeded", "issue-fix:ask1")      # a newer run that is no batch
        st.fix_ask_set(A, "question", 5, "Which file?")
        self.assertIsNone(fix_batch.covering(self.loop, C))

    def wrote(self, run_id, kind, state="posted", age=0.0):
        """The batch run's one write on the primary, as the broker records it, ``age`` s ago."""
        at = time.time() - age
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "comment_id,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (run_id, tif.REPO, A, tif.BASE, kind, "diaktoros/issue-12", state,
                         77 if kind == "comment" else None, at, at))

    def test_a_batch_that_ended_in_a_comment_covers_its_members_before_any_sweep(self):
        """#3012 review round 2, F3: the ledger's comment record is the wait, the one the reply
        sweep reads; no sweep has to note it first."""
        st = state_mod.state_for(self.loop)
        run_id = self.fix_run(A, "succeeded", "batch:13,14")
        self.wrote(run_id, "comment")
        self.assertEqual(fix_reply_state.waiting(st), {})                   # no sweep yet
        listed = run_supervisor.Supervisor(self.db).issue_fix_comment_waits(tif.REPO, 0)
        self.assertEqual([(r["number"], r["active"]) for r in listed], [(A, False)])
        self.assertEqual(self.hand_off(B), ("held", "waits for the batch fix of #12 to end", 0))
        self.assertEqual(fix_batch.covering(self.loop, C), A)
        with ledger.connect(self.db) as con:           # past the reply window: no wait
            con.execute("UPDATE issue_fixes SET created=?",
                        (time.time() - fix_reply.WAIT_DAYS * 86400 - 60,))
        self.assertIsNone(fix_batch.covering(self.loop, C))

    def test_a_guarded_reply_keeps_the_batch_covered_past_its_comments_window(self):
        """#3012 review round 4, F3: a reply seen while the open PR listing was unreadable is
        retried by the reply sweep for up to WAIT_DAYS past its comment's window, and resumes
        the batch: its members stay covered until that guard ends, then the kept hand-off goes
        on through the sweep."""
        st = state_mod.state_for(self.loop)
        run_id = self.fix_run(A, "succeeded", "batch:13,14")
        self.wrote(run_id, "comment", age=fix_reply.WAIT_DAYS * 86400 + 60)   # aged out
        self.assertIsNone(fix_batch.covering(self.loop, C))
        self.assertTrue(fix_reply_state.commit(st, str(A), fix_reply_state.stamp(),
                                               seen={"at": time.time()}))
        self.assertEqual((fix_reply_state.waiting(st), list(fix_reply_state.guard(st))),
                         ({}, [str(A)]))
        self.assertEqual(self.hand_off(C), ("held", "waits for the batch fix of #12 to end", 0))
        self.assertEqual(self.sweep_waits()[0].call_count, 0)          # still covered
        self.assertTrue(fix_reply_state.commit(st, str(A), fix_reply_state.stamp(), seen=None))
        queued, lines = self.sweep_waits()                             # the guard ended
        self.assertEqual((queued.call_args.args[2], lines), (C, []))
        self.assertEqual(fix_batch.waits(st), {})

    def test_a_comment_covers_only_while_it_is_the_primarys_latest_write(self):
        run_id = self.fix_run(A, "succeeded", "batch:13,14")
        self.wrote(run_id, "comment", age=60)
        for kind, state, covered in (("comment", "failed", None), ("pr", "requested", None),
                                     ("comment", "denied", A)):
            with self.subTest(kind=kind, state=state):
                later = self.fix_run(A, "succeeded", f"batch:13,14:reply{len(state)}")
                self.wrote(later, kind, state)
                self.assertEqual(fix_batch.covering(self.loop, C), covered)
                with ledger.connect(self.db) as con:
                    con.execute("DELETE FROM issue_fixes WHERE run_id=?", (later,))
                    con.execute("DELETE FROM runs WHERE id=?", (later,))

    def test_the_primarys_own_hand_off_waits_while_its_batch_runs(self):
        """#3012 review round 2, F2: an ordinary turn for the primary would be a second run of
        the batch's fix; a restart of it is refused the same way. The batch's resume isn't."""
        self.fix_run(A, "running", "batch:13,14")
        self.assertEqual(self.hand_off(A), ("held", "waits for the batch fix of #12 to end", 0))
        self.assertEqual(fix_batch.waits(state_mod.state_for(self.loop)), {"12": A})
        with self.github(), mock.patch.object(fix_restart, "check", return_value=tif.BASE), \
                mock.patch.object(gate, "enqueue_isolated") as queued, \
                self.assertRaisesRegex(fix_restart.Refused, "the batch fix of #12 covers it"):
            fix_restart.enqueue(self.loop, A, 9)
        self.assertEqual(queued.call_count, 0)
        self.fix_run(A, "running", "issue-fix")        # a single fix of #12 covers nothing
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='failed' WHERE turn_key='batch:13,14'")
        self.assertIsNone(fix_batch.covering(self.loop, A))

    def sweep_waits(self):
        """The watchdog's issue sweep (``fix_hold.sweep``), its other steps idle."""
        with self.github(), mock.patch.object(gate, "enqueue_isolated",
                                              return_value="enqueued") as queued, \
                mock.patch.object(fix_hold, "_notice"), \
                mock.patch.object(fix_declined, "reconcile"), \
                mock.patch.object(fix_settle, "stop_closed"), \
                mock.patch.object(fix_hold, "sweep_asks"), mock.patch.object(fix_reply, "sweep"):
            lines = fix_hold.sweep(self.loop, state_mod.state_for(self.loop))
        return queued, lines

    def test_a_kept_hand_off_gets_its_own_fix_when_the_batch_ends_without_a_pr(self):
        self.fix_run(A, "running", "batch:13,14")
        self.hand_off(C)
        self.assertEqual(self.sweep_waits()[0].call_count, 0)          # still running
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='failed'")
        queued, lines = self.sweep_waits()
        self.assertEqual((queued.call_args.args[2], lines), (C, []))
        self.assertEqual(fix_batch.waits(state_mod.state_for(self.loop)), {})

    def test_a_kept_hand_off_is_dropped_when_the_batchs_pr_fixes_it(self):
        self.fix_run(A, "running", "batch:13,14")
        self.hand_off(C)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded'")
        self.open_prs = [{"number": 40, "body": "Fixes #12\nFixes #13\nFixes #14"}]
        with mock.patch.object(fix_hold, "_skip_comment"):
            queued, _lines = self.sweep_waits()
        self.assertEqual(queued.call_count, 0)
        self.assertEqual(fix_batch.waits(state_mod.state_for(self.loop)), {})

    def test_explain_names_a_kept_hand_off(self):
        self.fix_run(A, "running", "batch:13,14")
        self.hand_off(C)
        rows = fix_hold.explain_rows(self.loop, state_mod.state_for(self.loop), C)
        self.assertIn(("batch:", "a hand-off of #14 waits for the batch fix of #12 to end; then "
                                 "the sweep queues its own fix, unless that batch's PR fixes it"),
                      rows)

    def test_a_members_hand_off_goes_on_once_the_batch_run_ended(self):
        self.fix_run(A, "failed", "batch:13,14")
        self.assertEqual(self.hand_off(C)[0], "queued")

    def test_a_held_members_release_waits_while_its_batch_runs(self):
        self.fix_run(A, "running", "batch:13,14")
        dropped, lines = [], []
        with self.github(), mock.patch.object(gate, "enqueue_isolated") as queued:
            fix_hold._release(self.loop, state_mod.state_for(self.loop), B, lines, dropped.append,
                              7, "PR #7 merged")
        self.assertEqual((queued.call_count, dropped, lines), (0, [], []))

    def test_a_restart_of_a_member_is_refused_while_its_batch_runs(self):
        """#3012 review F2: the operator's restart checks the overlap under the same lock."""
        self.fix_run(A, "running", "batch:13,14")
        with self.github(), mock.patch.object(fix_restart, "check", return_value=tif.BASE), \
                mock.patch.object(gate, "enqueue_isolated") as queued, \
                self.assertRaisesRegex(fix_restart.Refused, "the batch fix of #12 covers it"):
            fix_restart.enqueue(self.loop, C, 9)
        self.assertEqual(queued.call_count, 0)

    def test_explain_names_the_batch_for_the_primary_and_each_member(self):
        run_id = self.fix_run(A, "running", "batch:13,14")
        rows = {n: fix_hold.explain_rows(self.loop, state_mod.state_for(self.loop), n)
                for n in (A, B, 15)}
        self.assertIn(("batch:", f"#12's fix is a batch with #13, #14: one turn and one PR "
                                 f"(run {run_id[:8]}, running)"), rows[A])
        self.assertIn(("batch:", f"#13 is fixed in #12's batch with #14: one turn and one PR "
                                 f"(run {run_id[:8]}, running)"), rows[B])
        self.assertFalse([r for r in rows[15] if r[0] == "batch:"])


class DependencyRead(Ledger):
    """#3324: a dependency listing reads the ledger's issue-fix PRs on one short read-only
    connection per prerequisite: no schema, no migration, no marker, no ``BEGIN IMMEDIATE``, and
    the same answers ``Supervisor.issue_fix_prs`` gives (batch members, newest first, repo)."""

    MERGED = {"merged_at": "2026-10-14T00:00:00Z", "base": {"ref": "main"}}
    opened = After.opened

    def setUp(self):
        super().setUp()
        self.pulls = {}
        self.st = state_mod.state_for(self.loop)
        load = mock.patch.object(config, "load_id", return_value=self.loop)
        load.start()
        self.addCleanup(load.stop)

    def api(self, loop, path, method="GET", body=None, login=None):
        if "/pulls/" in path:
            number = int(path.rsplit("/", 1)[1])
            return {"number": number, **self.pulls[number]} if number in self.pulls else None
        return super().api(loop, path, method, body, login)

    def other_repo_fix(self, pr=50):
        """A PR recorded for issue #15 of another repository: never this repository's."""
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "pr_number,created,updated) VALUES(?,?,?,?,'pr',?,'requested',?,?,?)",
                        ("elsewhere", "other/repo", 15, tif.BASE, "x", pr, time.time(),
                         time.time()))

    @contextlib.contextmanager
    def traced(self):
        """Every SQL statement and connection opened inside, by any path."""
        seen = SimpleNamespace(statements=[], connections=0)
        real = sqlite3.connect

        def connect(*args, **kwargs):
            con = real(*args, **kwargs)
            seen.connections += 1
            con.set_trace_callback(seen.statements.append)
            return con
        with mock.patch.object(sqlite3, "connect", connect):
            yield seen

    def assert_read_only(self, seen, prerequisites):
        writes = [s for s in seen.statements
                  if re.match(r"\s*(BEGIN|CREATE|ALTER|INSERT|UPDATE|DELETE|PRAGMA)", s, re.I)]
        self.assertEqual(writes, [])
        self.assertEqual(seen.connections, prerequisites)
        self.assertEqual(len([s for s in seen.statements if "issue_fixes" in s]), prerequisites)
        self.assertFalse(run_supervisor.ledger_marker(self.db).exists())

    def declare(self):
        for issue, on in ((20, A), (21, B), (21, C), (22, 15)):
            self.st.issue_dep_add(issue, on, {"by": "operator", "at": "x"})

    def test_the_cli_and_desktop_listings_read_without_setup(self):
        self.opened()                                      # batch:13,14 -> #40
        self.opened(41, "batch:13,14:ask1")                # the batch, resumed -> #41
        self.opened(42, "issue-fix")                       # #12 alone, newest
        self.other_repo_fix()
        run_supervisor.ledger_marker(self.db).unlink(missing_ok=True)
        sup = run_supervisor.Supervisor(self.db, existing_only=True)
        expected = {n: sup.issue_fix_prs(tif.REPO, n) for n in (A, B, C, 15)}
        self.assertEqual(expected, {A: [42, 41, 40], B: [41, 40], C: [41, 40], 15: []})
        for n in (A, B, C, 15):
            self.assertEqual(issue_deps._fix_prs(self.loop, n), expected[n])
        self.pulls = {41: self.MERGED, 42: {"merged_at": None, "base": {"ref": "main"}}}
        self.declare()
        with self.github(), self.traced() as seen:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.cmd_depends(SimpleNamespace(loop="widgets", issue=None, on=None,
                                                     waive=None))
        self.assertEqual(rc, 0)
        self.assertIn("#20 depends on #12: met — #12's fix PR #41 merged into main", out.getvalue())
        self.assertIn("#21 depends on #14: met — #14's fix PR #41 merged into main", out.getvalue())
        self.assertIn("#22 depends on #15: waiting — #15 is still open", out.getvalue())
        self.assert_read_only(seen, 4)
        with self.github(), self.traced() as seen, \
                mock.patch.object(desktop_api, "_loop", return_value=self.loop):
            view = desktop_api.deps_view("widgets")
        self.assertEqual([(r["issue"], r["on"], r["state"]) for r in view["deps"]],
                         [(20, A, "met"), (21, B, "met"), (21, C, "met"), (22, 15, "waiting")])
        self.assert_read_only(seen, 4)

    def test_a_missing_ledger_has_none_and_an_unreadable_one_never_releases(self):
        self.declare()
        self.db.unlink()
        with self.github(), self.traced() as seen:
            self.assertEqual(issue_deps._fix_prs(self.loop, A), [])
            self.assertEqual(issue_deps.row(self.loop, 22, 15, {}, guarded=True)["state"],
                             "waiting")
        self.assertEqual(seen.connections, 0)
        self.assertFalse(self.db.exists())                 # never created by a read
        for name, content in (("old", None), ("corrupt", b"not a database" * 100)):
            with self.subTest(name):
                self.db.unlink(missing_ok=True)
                if content is None:                        # a ledger before issue_fixes
                    with ledger.connect(self.db) as con:
                        con.execute("CREATE TABLE runs(id TEXT)")
                else:
                    self.db.write_bytes(content)
                with self.github():
                    self.assertEqual(issue_deps.row(self.loop, 20, A, {}, guarded=True)["state"],
                                     "unknown")
                    self.assertEqual(issue_deps.blocking(self.loop, self.st, 20)[0][0], A)
                if content is None:
                    with ledger.connect(self.db) as con:
                        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master")}
                    self.assertEqual(tables, {"runs"})     # not migrated by the read

    def close_15(self):
        """#15 closed by a commit the base contains: met by GitHub's evidence alone, so only
        the ledger's fix PRs (were they read) could matter."""
        self.issues[15] = {**self.issues[15], "state": "closed"}
        self.events = {15: [{"event": "closed", "commit_id": "d" * 40}]}

    def closed_github(self):
        """``github`` with #15's events and the compare GitHub answers for ``close_15``."""
        def fetch(loop, path, method="GET", body=None, login=None):
            if "/events" in path:
                return self.events.get(int(path.split("/issues/")[1].split("/")[0]), []), ""
            if "/compare/" in path:
                return {"status": "ahead"}, ""
            data = self.api(loop, path, method, body, login)
            return data, "" if data is not None else "unreadable"
        stack = contextlib.ExitStack()
        stack.enter_context(self.github())
        stack.enter_context(mock.patch.object(gh, "fetch", fetch))
        stack.enter_context(mock.patch.object(gh, "api", side_effect=lambda loop, path, *a, **k:
                                              fetch(loop, path, *a, **k)[0]))
        return stack

    def old_ledger(self):
        """A real ledger from before ``issue_fixes`` (#214): the current schema without that
        table, and ``runs`` without any of the columns ``migrate`` adds."""
        schema = ledger_schema.SCHEMA
        start = schema.index("CREATE TABLE IF NOT EXISTS issue_fixes")
        old = schema[:start] + schema[schema.index(");", start) + 2:]
        self.db.unlink()
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.executescript(old)
        self.assertTrue(run_supervisor.ledger_marker(self.db).exists())   # a host made it

    def tables(self):
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_a_directory_in_place_of_the_ledger_holds_and_never_releases(self):
        # #3329 review F1: a path that exists but is not a regular file is unreadable evidence,
        # not an absent ledger: #15 is met by its close commit, so reading [] would release.
        self.close_15()
        self.issues[22] = batch_issue(22)                          # a release would queue it
        self.st.issue_dep_add(22, 15, {"by": "operator", "at": "x"})
        self.st.dep_wait_set(22)
        self.db.unlink()
        self.db.mkdir()
        with self.assertRaises(OSError):
            issue_deps._fix_prs(self.loop, 15)
        with self.closed_github():
            self.assertEqual(issue_deps.row(self.loop, 22, 15, {}, guarded=True)["state"],
                             "unknown")
            self.assertEqual([a for a, _ in issue_deps.blocking(self.loop, self.st, 22)], [15])
        queued, _lines = self.sweep_waits_closed()
        self.assertEqual(queued.call_count, 0)                     # the sweep holds it
        self.assertEqual(state_mod.state_for(self.loop).dep_waits(), [22])
        self.db.rmdir()                                            # truly absent: met, released
        queued, _lines = self.sweep_waits_closed()
        self.assertEqual(queued.call_args.args[2], 22)

    @unittest.skipIf(os.geteuid() == 0, "root searches a directory whatever its mode")
    def test_a_ledger_under_an_unsearchable_parent_holds_and_never_releases(self):
        # #3329 review F6: on Python 3.14 ``Path.is_file`` and ``os.path.lexists`` answer False
        # for a ledger whose parent cannot be searched, so the strict read said "no ledger" and
        # #15's close commit alone released #22. Only "no such file" is an absent ledger.
        self.close_15()
        self.issues[22] = batch_issue(22)                          # a release would queue it
        self.st.issue_dep_add(22, 15, {"by": "operator", "at": "x"})
        self.st.dep_wait_set(22)
        parent = self.db.with_name("locked")
        parent.mkdir()
        hidden = parent / "runs.sqlite"
        run_supervisor.Supervisor(hidden)
        parent.chmod(0)
        self.addCleanup(parent.chmod, 0o700)
        with mock.patch.object(run_supervisor, "production_ledger", return_value=hidden):
            with self.assertRaises(PermissionError):
                issue_deps._fix_prs(self.loop, 15)
            with self.closed_github():
                self.assertEqual(issue_deps.row(self.loop, 22, 15, {}, guarded=True)["state"],
                                 "unknown")
                self.assertEqual([a for a, _ in issue_deps.blocking(self.loop, self.st, 22)],
                                 [15])
            queued, _lines = self.sweep_waits_closed()
            self.assertEqual(queued.call_count, 0)                 # the sweep holds it
            self.assertEqual(state_mod.state_for(self.loop).dep_waits(), [22])
            parent.chmod(0o700)                                    # readable again: met
            queued, _lines = self.sweep_waits_closed()
        self.assertEqual(queued.call_args.args[2], 22)

    def sweep_waits_closed(self):
        """The watchdog's issue sweep (``fix_hold.sweep``) with ``closed_github``."""
        with self.closed_github(), mock.patch.object(gate, "enqueue_isolated",
                                                     return_value="enqueued") as queued, \
                mock.patch.object(fix_hold, "_notice"), \
                mock.patch.object(fix_declined, "reconcile"), \
                mock.patch.object(fix_settle, "stop_closed"), \
                mock.patch.object(fix_hold, "sweep_asks"), mock.patch.object(fix_reply, "sweep"):
            lines = fix_hold.sweep(self.loop, state_mod.state_for(self.loop))
        return queued, lines

    def test_an_old_ledger_is_listed_unknown_unmigrated_until_the_host_migrates_it(self):
        # #3329 review F2/F3: a real pre-issue_fixes ledger. The CLI lists the dependency as
        # unknown (no traceback), the read migrates nothing, and the issue is held until the
        # host's own Supervisor start migrates it; then the same listing answers.
        self.close_15()
        self.st.issue_dep_add(22, 15, {"by": "operator", "at": "x"})
        self.old_ledger()
        before = self.tables()
        self.assertNotIn("issue_fixes", before)
        with self.closed_github():
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.cmd_depends(SimpleNamespace(loop="widgets", issue=None, on=None,
                                                     waive=None))
            self.assertEqual(rc, 0)
            self.assertIn("#22 depends on #15: unknown — #15 could not be read", out.getvalue())
            self.assertEqual([a for a, _ in issue_deps.blocking(self.loop, self.st, 22)], [15])
            with mock.patch.object(desktop_api, "_loop", return_value=self.loop):
                view = desktop_api.deps_view("widgets")
            self.assertEqual([r["state"] for r in view["deps"]], ["unknown"])
        self.assertEqual(self.tables(), before)                    # not migrated by any read
        run_supervisor.Supervisor(self.db)                         # the host's start migrates
        self.assertIn("issue_fixes", self.tables())
        with self.closed_github():
            out = io.StringIO()
            with redirect_stdout(out):
                cli.cmd_depends(SimpleNamespace(loop="widgets", issue=None, on=None, waive=None))
            self.assertIn("#22 depends on #15: met", out.getvalue())
            self.assertEqual(issue_deps.blocking(self.loop, self.st, 22), [])

    def test_a_busy_ledger_is_unknown_not_met(self):
        self.opened(41, "issue-fix")
        self.pulls = {41: self.MERGED}
        self.declare()
        holder = sqlite3.connect(self.db, isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with self.github(), mock.patch.object(ledger, "LOCK_WAIT_S", 0.05):
            self.assertEqual(issue_deps.row(self.loop, 20, A, {}, guarded=True)["state"],
                             "unknown")
            self.assertEqual(issue_deps.blocking(self.loop, self.st, 20)[0][0], A)
        holder.execute("COMMIT")
        holder.close()
        with self.github():
            self.assertEqual(issue_deps.row(self.loop, 20, A, {}, guarded=True)["state"], "met")


class Resume(Ledger):
    """An answered ask on a batch's primary resumes the batch."""

    def resume(self):
        with self.github(), mock.patch.object(gate, "enqueue_isolated",
                                              return_value="enqueued") as queued:
            base, _ = fix_hold.queue_fix(self.loop, A, "issue-fix:ask1", resume=True)
        return base, queued.call_args

    def test_it_is_queued_as_the_same_batch(self):
        self.fix_run(A, "succeeded", "batch:13,14")
        base, call = self.resume()
        self.assertEqual((base, call.kwargs["turn_key"]), (tif.BASE, "batch:13,14:ask1"))

    def test_the_primarys_own_ask_does_not_hold_it_but_a_closed_member_does(self):
        self.fix_run(A, "succeeded", "batch:13,14")
        state_mod.state_for(self.loop).fix_ask_set(A, "question", 5, "Which file?")
        self.assertEqual(self.resume()[1].kwargs["turn_key"], "batch:13,14:ask1")
        self.issues[C]["state"] = "closed"
        with self.assertRaisesRegex(RuntimeError, "the batch with #13, #14 can't resume: #14"):
            self.resume()

    def test_an_ordinary_fix_resumes_as_one(self):
        self.fix_run(A, "succeeded", "issue-fix")
        self.assertEqual(self.resume()[1].kwargs["turn_key"], "issue-fix:ask1")


if __name__ == "__main__":
    unittest.main()
