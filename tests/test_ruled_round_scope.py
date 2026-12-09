"""#2793 part 2: what a ruled round tells the seats and the operator.

The review of the head a ruled round pushed, and the adjudicator's ruling on a change request
there, are scoped to the ruling's must-do list and the round's own changes; anything else is a
follow-up. ``explain``, ``ready`` and the ruling notice name the round and its items while it is
the fixer's, and say a REJECT is a person's once the PR's round is spent.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_round as rr  # noqa: E402
from diaktoros import config, gate, gh, ruled_round, ruled_scope, run_supervisor  # noqa: E402
from diaktoros.run_supervisor import notices, turn_prompts  # noqa: E402

NEXT, MUST = rr.NEXT, rr.MUST
FIXER_PR = {**fg.LIVE, "user": {"login": "fixer"}}


PATCH = "@@ -10,2 +10,3 @@\n context\n+added_by_the_round()\n"
ROUND = [{"filename": "src/round.py", "status": "modified", "patch": PATCH},
         {"filename": "assets/logo.png", "status": "modified"}]           # binary: no patch


def fixer_pr():
    return mock.patch.object(gh, "pr", return_value=FIXER_PR)


def compared(status="ahead", files=ROUND, answer=200):
    """GitHub's compare from the ruled head to this one (``ruled_scope.scope``); ``answer`` an
    HTTP status other than 200 is a failed read."""
    data = {"status": status, "files": files} if answer == 200 else None
    return mock.patch.multiple(gh, api=mock.Mock(return_value=data),
                               last_status=mock.Mock(return_value=answer))


class Standing(rr.Base):
    def standing(self, loop=None):
        with fixer_pr():
            return ruled_round.standing(loop or self.loop, 7, fg.HEAD, db=self.db)

    def test_the_round_is_the_fixers_until_spent_on_another_ruling(self):
        self.assertIsNone(self.standing())                           # no ruling
        at = self.rejected()
        self.assertEqual(self.standing()[0], "fixer")                # owed, not yet queued
        self.grant(key=self.key(at))
        self.assertEqual(self.standing()[0], "fixer")                # granted on this ruling
        self.rejected()                                              # a second unfinished REJECT
        how, found = self.standing()
        self.assertEqual((how, found["must"]), ("spent", MUST))

    def test_a_disagreement_after_the_round_finds_it_spent(self):
        # #2959 review F6: every REJECT after the round is a person's, and says so.
        self.grant(key=self.key(self.rejected()))
        self.rejected(kind="disagreement")
        how, found = self.standing()
        self.assertEqual((how, found["must"], found["run"]), ("spent", [], f"r{self.n}"))
        self.rejected(verdict="ACCEPT")
        self.assertIsNone(self.standing())                           # not a REJECT

    def test_nothing_where_no_round_is_the_hosts_to_grant(self):
        self.rejected(kind="disagreement")
        self.assertIsNone(self.standing())
        self.rejected()
        for loop in ({**self.loop, "adjudicator_ruled_round": False},
                     {**self.loop, "unattended_fixer_push": False}):
            with self.subTest(loop=loop):
                self.assertIsNone(self.standing(loop))
        with rr.unreadable():
            self.assertIsNone(self.standing())                       # a person decides


class After(rr.Base):
    def after(self, head=NEXT):
        return ruled_round.after(self.loop, 7, head, db=self.db)

    def test_a_head_after_the_ruled_one_is_scoped_until_someone_rules_again(self):
        at = self.rejected()
        self.assertIsNone(self.after())                              # not granted yet
        self.grant(key=self.key(at))
        self.assertIsNone(self.after(fg.HEAD))                       # the ruled head itself
        self.assertEqual(self.after(), {"head": fg.HEAD, "must": MUST})
        self.rejected(head=NEXT)                                     # the adjudicator ruled again
        self.assertIsNone(self.after())

    def test_no_ledger_file_is_no_round(self):
        import os
        os.unlink(self.db)
        self.assertIsNone(self.after())

    def test_an_unreadable_ledger_raises_for_a_retry(self):
        self.grant(key=self.key(self.rejected()))
        with rr.unreadable(), self.assertRaises(run_supervisor.RetryableError):
            self.after()
        real, calls = ruled_round._connect, []

        def second_fails(db=None):           # the grant is read, then the ledger cannot be opened
            calls.append(db)
            return real(db) if len(calls) == 1 else None
        with mock.patch.object(ruled_round, "_connect", side_effect=second_fails), \
                self.assertRaises(run_supervisor.RetryableError):
            self.after()


class Prompts(rr.Base):
    """The reviewer's and the adjudicator's prompts at the round's head, built by the real
    ``isolated_prompt``."""

    def prompt(self, seat, reviews=None):
        from diaktoros import filing_match, issue_facts
        from diaktoros.run_supervisor import pr_facts
        row = {"id": "x", "repo": fg.REPO, "pr": 7, "head": NEXT, "seat": seat, "turn_key": ""}
        change = mock.Mock(partial="", record="RECORD", diff="", author="fixer", description="")
        with mock.patch.object(turn_prompts, "_reviewer_facts",
                                  side_effect=lambda *a: a[-1].update(round=4) or (None, "")), \
                mock.patch.object(turn_prompts, "_adjudicator_facts", return_value=None), \
                mock.patch.object(turn_prompts, "ci_sections", return_value=""), \
                mock.patch.object(turn_prompts, "reviewer_sections", return_value=""), \
                mock.patch.object(turn_prompts, "ruling_issues_section", return_value=""), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(filing_match, "already_filed_section", return_value=""), \
                mock.patch.object(pr_facts, "pr_record", return_value="RECORD"), \
                mock.patch.object(gate, "verdicts", return_value=[]), \
                mock.patch.object(ruled_round, "cap", return_value=4), \
                mock.patch.object(turn_prompts.prompts, "render_isolated",
                                  return_value="TEMPLATE"), compared():
            return str(turn_prompts.isolated_prompt(
                self.loop, row, rr.changes(3) if reviews is None else reviews, change=change))

    def test_the_review_of_the_rounds_head_blocks_only_on_the_list_and_its_changes(self):
        self.assertNotIn("ruled round", self.prompt("reviewer"))     # no round: no scope
        self.grant(key=self.key(self.rejected()))
        text = self.prompt("reviewer")
        self.assertIn("## A ruled round's review (#2793)", text)
        self.assertIn(f"the commits after head {fg.HEAD}", text)
        self.assertIn("Block only on an item of this list", text)
        self.assertIn("file it as a follow-up issue", text)
        self.assertIn("`Fn: deferred #N`", text)
        self.assertIn("One issue may carry several such findings", text)       # round 2 F1
        self.assertIn("write `Fn: deferred` with no number", text)
        self.assertIn('write `Fn: deferred "<the title it gave>"`', text)              # F9
        self.assertIn("the finding was already filed with its number not known", text)
        self.assertIn("`not met`, and a failing required check, still block", text)
        for n, item in enumerate(MUST, 1):
            self.assertIn(f"{n}. {item}", text)
        self.assertIn("+added_by_the_round()", text)                 # F2: the round's own diff
        self.assertIn("so every line counts as changed in the round: `assets/logo.png`", text)
        self.assertNotIn("ruled round", self.prompt("reviewer", reviews=[]))   # a first look

    def test_the_ruling_after_the_round_says_outside_findings_do_not_block(self):
        self.grant(key=self.key(self.rejected()))
        text = self.prompt("adjudicator")
        self.assertIn("## After the ruled round (#2793)", text)
        self.assertIn("do not block", text)
        self.assertIn("a REJECT now goes to a person", text)
        self.assertIn(f"1. {MUST[0]}", text)
        self.assertIn("+added_by_the_round()", text)                 # F2: the adjudicator too
        self.assertNotIn("After the ruled round", self.prompt("fixer"))

    def test_an_unreadable_ledger_waits_rather_than_run_unscoped(self):
        self.grant(key=self.key(self.rejected()))
        with rr.unreadable(), self.assertRaises(run_supervisor.RetryableError):
            self.prompt("reviewer")


class Scope(rr.Base):
    """#2959 review F2, F3: the round is read from GitHub's compare, for a descendant only."""

    def scope(self, **kw):
        with compared(**kw):
            return ruled_scope.scope(self.loop, 7, NEXT, db=self.db)

    def setUp(self):
        super().setUp()
        self.grant(key=self.key(self.rejected()))

    def test_only_a_descendant_of_the_ruled_head_is_scoped(self):
        found = self.scope()
        self.assertEqual((found["head"], found["must"], found["files"], found["cut"]),
                         (fg.HEAD, MUST, ROUND, False))
        for status in ("behind", "diverged", "identical"):           # a force-push elsewhere
            with self.subTest(status=status):
                self.assertIsNone(self.scope(status=status))
        many = [{"filename": f"f{i}.py", "patch": "+z"} for i in range(300)]
        self.assertTrue(self.scope(files=many)["cut"])               # GitHub's cap: maybe cut
        self.assertFalse(self.scope(files=many[:299])["cut"])
        self.assertIsNone(self.scope(answer=404))                    # no shared history
        self.assertIsNone(self.scope(answer=422))

    def test_a_compare_that_cannot_be_read_waits(self):
        for answer in (500, None):
            with self.subTest(answer=answer), self.assertRaises(run_supervisor.RetryableError):
                self.scope(answer=answer)

    def test_the_diff_counts_more_as_changed_never_less(self):
        def diff(files):
            return ruled_scope.round_diff({"head": fg.HEAD, "files": files,
                                           "cut": len(files) >= 300})
        text = diff(ROUND)
        self.assertIn("```diff\n" + PATCH.rstrip("\n") + "\n```", text)
        self.assertNotIn("`src/round.py`, ", text.split("no patch shown")[1])
        big = [{"filename": "a.py", "patch": "+x" * (ruled_scope.PATCH_MAX // 2 + 1)},
               {"filename": "b.py", "patch": "+y\n"}]
        text = diff(big)
        self.assertIn("every line counts as changed in the round: `a.py`", text)   # past budget
        self.assertIn("+y", text)
        self.assertIn("any file of the PR counts as changed",
                      diff([{"filename": f"f{i}.py", "patch": "+z"} for i in range(300)]))
        self.assertNotIn("any file of the PR", text)


class Deferred(rr.Base):
    """#2959 review F1: a finding outside the round's scope closes as ``deferred #N``, an issue
    filed from this PR, through the real broker's findings check."""

    def setUp(self):
        super().setUp()
        from diaktoros import state as state_mod
        self.state = state_mod.state_for(self.loop)
        self.state.findings_put(7, {"last_head": fg.HEAD, "findings": {
            "F1": {"state": "open", "text": "x", "head": fg.HEAD},
            "F2": {"state": "open", "text": "y", "head": fg.HEAD}}})

    def filed(self, number=41):
        self.n += 1
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO filed_issues(run_id,seq,repo,pr,head,title,title_key,depth,"
                        "state,created,updated,issue_number) VALUES(?,1,?,7,?,?,?,1,'posted',0,0,?)",
                        (f"f{self.n}", fg.REPO, NEXT, f"t{self.n}", f"t{self.n}", number))

    def check(self, body, verdict="APPROVE", requirements="", **kw):
        from diaktoros import issue_facts
        from diaktoros.broker import ipc as broker_ipc
        scope = broker_ipc.RunScope(fg.REPO, 7, NEXT, "reviewer", "fix-7", ledger_db=self.db)
        server = broker_ipc.RunBroker(self.loop, scope, self.st.dir)
        with compared(**kw), mock.patch.object(issue_facts, "check", return_value=requirements):
            try:
                server._check_findings(verdict, body)
            except broker_ipc.ProtocolError as exc:
                return str(exc)
        return ""

    def test_an_approve_with_a_deferred_finding_in_a_ruled_round(self):
        self.grant(key=self.key(self.rejected()))
        self.filed(41)
        self.assertEqual(self.check("F1: fixed\nF2: deferred #41"), "")
        self.assertIn("cannot APPROVE with open finding(s) F2", self.check("F1: fixed\nF2: open"))
        # An unmet requirement of the closing issue still refuses the APPROVE in a ruled round.
        self.assertEqual(self.check("F1: fixed\nF2: deferred #41", requirements="not met"),
                         "not met")

    def test_deferred_only_in_a_ruled_round_and_only_to_an_issue_filed_here(self):
        self.filed(41)
        self.assertIn("only for the review of a ruled round's head",
                      self.check("F1: fixed\nF2: deferred #41"))            # no round
        self.grant(key=self.key(self.rejected()))
        self.assertIn("only for the review of a ruled round's head",
                      self.check("F1: fixed\nF2: deferred #41", status="diverged"))
        for body in ("F1: fixed\nF2: deferred #99", "F1: fixed\nF2: deferred"):
            with self.subTest(body=body):
                self.assertIn("F2: deferred needs the number of an issue filed from this PR",
                              self.check(body))
        self.assertIn("retry shortly", self.check("F1: fixed\nF2: deferred #41", answer=500))

    def test_no_number_only_when_filing_can_give_none(self):
        # #2959 review round 2, F1: a review at its filing limit, or a filing whose outcome is
        # unknown, still has a truthful APPROVE; any other `deferred` names an issue filed here.
        self.grant(key=self.key(self.rejected()))
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{fg.REPO}:7:{NEXT}:reviewer", fg.REPO, 7, NEXT, "reviewer")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running', launch_intent=1 WHERE seat='reviewer'")
            [run] = con.execute("SELECT id FROM runs WHERE seat='reviewer'").fetchone()
        bare = "F1: fixed\nF2: deferred (this review reached its issue limit)"
        for n in (1, 2, 3):
            self.assertIn("needs the number of an issue filed from this PR", self.check(bare))
            seq = sup.record_filed_issue(run, fg.REPO, 7, NEXT, f"t{n}", 1, 3, body="b")
            sup.filed_issue_status(run, seq, "posted", issue_number=300 + n)
        with self.assertRaisesRegex(ValueError, "at most 3 issues per review"):
            sup.record_filed_issue(run, fg.REPO, 7, NEXT, "t4", 1, 3, body="b")
        self.assertEqual(self.check(bare), "")
        self.assertEqual(self.check("F1: deferred #301\nF2: deferred #301"), "")  # one issue, two
        self.assertIn("needs the number", self.check("F1: fixed\nF2: deferred #99"))
        with closing(sqlite3.connect(self.db)) as con, con:      # the limit at another head
            con.execute("UPDATE filed_issues SET head=?", (fg.HEAD,))
        self.assertIn("needs the number", self.check(bare))
        with closing(sqlite3.connect(self.db)) as con, con:      # its POST still under way
            con.execute("UPDATE filed_issues SET head=?, issue_number=NULL, state='recorded' "
                        "WHERE seq=1", (NEXT,))
        self.assertIn("needs the number", self.check(bare))
        with closing(sqlite3.connect(self.db)) as con, con:      # an unknown outcome
            con.execute("UPDATE filed_issues SET state='uncertain' WHERE seq=1")
        self.assertEqual(self.check(bare), "")

    def test_only_the_live_reviews_settled_filings_count(self):
        # #2959 review round 4, F8: a POST under way proves no limit, and an earlier review's
        # limit or unknown outcome is not this review's.
        self.grant(key=self.key(self.rejected()))
        sup = run_supervisor.Supervisor(self.db)
        bare = "F1: fixed\nF2: deferred"

        def review(n):                                # the earlier one ends; this one runs
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE runs SET state='succeeded' WHERE seat='reviewer'")
                con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,"
                            "turn_key,created,updated,launch_intent) VALUES(?,?,?,7,?,'reviewer',"
                            "'running',0,?,0,0,1)", (f"v{n}", f"dv{n}", fg.REPO, NEXT, f"round:{n}"))
            return f"v{n}"

        first = review(1)
        for n in (1, 2, 3):
            seq = sup.record_filed_issue(first, fg.REPO, 7, NEXT, f"t{n}", 1, 3, body="b")
            if n < 3:
                sup.filed_issue_status(first, seq, "posted", issue_number=300 + n)
        self.assertIn("needs the number", self.check(bare))       # 2 posted + 1 recorded
        sup.filed_issue_status(first, seq, "posted", issue_number=303)
        self.assertEqual(self.check(bare), "")                    # 3 settled: its limit
        review(2)                                                 # a later review at this head
        self.assertIn("needs the number", self.check(bare))
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE filed_issues SET state='uncertain', issue_number=NULL WHERE seq=1")
        self.assertIn("needs the number", self.check(bare))       # the earlier one's unknown

    def test_an_earlier_reviews_unknown_filing_is_named_by_title(self):
        # #2959 review F9: an earlier review's filing whose outcome is unknown holds the finding
        # (no refiling, no number); the review names it by the title the broker gives.
        self.grant(key=self.key(self.rejected()))
        sup = run_supervisor.Supervisor(self.db)

        def review(n, seat="reviewer"):
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE runs SET state='succeeded' WHERE seat IN ('reviewer','shadow')")
                con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,"
                            "turn_key,created,updated,launch_intent) VALUES(?,?,?,7,?,?,"
                            "'running',0,?,0,0,1)", (f"v{n}", f"dv{n}", fg.REPO, NEXT, seat,
                                                     f"round:{n}"))
            return f"v{n}"

        title = "Retry loop never backs off"
        seq = sup.record_filed_issue(review(1), fg.REPO, 7, NEXT, title, 1, 3, body="b")
        sup.filed_issue_status("v1", seq, "uncertain", error="POST outcome unknown: 502")
        live = review(2)
        with self.assertRaisesRegex(ValueError, f'already filed from this PR as "{title}", its '
                                                 "number not known: name it instead"):
            sup.record_filed_issue(live, fg.REPO, 7, NEXT, title, 1, 3, body="b")
        self.assertIn("needs the number", self.check("F1: fixed\nF2: deferred"))
        self.assertEqual(self.check(f'F1: fixed\nF2: deferred "{title.upper()}"'), "")
        self.assertIn("needs the number", self.check('F1: fixed\nF2: deferred "something else"'))
        with closing(sqlite3.connect(self.db)) as con, con:      # its POST still under way
            con.execute("UPDATE filed_issues SET state='recorded'")
        self.assertIn("needs the number", self.check(f'F1: fixed\nF2: deferred "{title}"'))
        with closing(sqlite3.connect(self.db)) as con, con:      # a shadow's never holds it
            con.execute("UPDATE filed_issues SET state='uncertain'")
            con.execute("UPDATE runs SET seat='shadow' WHERE id='v1'")
        self.assertIn("needs the number", self.check(f'F1: fixed\nF2: deferred "{title}"'))

    def test_another_seats_filing_gives_no_leave(self):
        # #2959 review F8: a shadow's filing in flight, or left uncertain, is not this review's.
        self.grant(key=self.key(self.rejected()))
        sup = run_supervisor.Supervisor(self.db)
        bare = "F1: fixed\nF2: deferred"
        sup.enqueue(f"{fg.REPO}:7:{NEXT}:shadow", fg.REPO, 7, NEXT, "shadow")
        with closing(sqlite3.connect(self.db)) as con, con:      # live, as a review would be
            con.execute("UPDATE runs SET state='running', launch_intent=1 WHERE seat='shadow'")
            [run] = con.execute("SELECT id FROM runs WHERE seat='shadow'").fetchone()
        seq = sup.record_shadow_filing(run, fg.REPO, 7, NEXT, "shadow's finding", 1)
        self.assertIn("needs the number", self.check(bare))       # its POST under way
        sup.filed_issue_status(run, seq, "uncertain", error="POST outcome unknown: 502")
        self.assertIn("needs the number", self.check(bare))
        for n in (2, 3, 4):                                       # a shadow at three filings
            sup.record_shadow_filing(run, fg.REPO, 7, NEXT, f"shadow's {n}", 1)
        self.assertIn("needs the number", self.check(bare))

    def test_it_is_closed_in_the_record_and_the_reports(self):
        from diaktoros import findings, history_render, stats
        entry = findings.apply(self.state.findings_get(7), NEXT, "F1: fixed\nF2: deferred #41")
        self.assertEqual(findings.open_ids(entry), [])
        self.assertEqual(entry["findings"]["F2"]["state"], "deferred")
        item = {**entry["findings"]["F2"], "at": 1.0}
        self.assertEqual(stats.finding_outcome(item, 7, [{"pr": 7, "created": 2.0,
                                                          "verdict": "REJECT"}], []), "deferred")
        self.assertIn("deferred", stats.FINDING_OUTCOMES)
        self.assertIn("deferred to a follow-up issue", history_render._end(
            {"outcome": "deferred", "ruling": "", "id": "F2", "settled": 4}))


class Ready(rr.Base):
    def escalation(self):
        from diaktoros import explain, ready
        marker = rr.Delivery.mark_escalated(self)
        with fixer_pr(), mock.patch.object(explain, "_ruled", return_value="REJECT"), \
                mock.patch.object(explain, "ruling_link", return_value=""), \
                mock.patch.object(ready, "_with_turn", side_effect=lambda *a: a[-1]):
            return ready._escalation(self.loop, 7, fg.HEAD, marker, 3)

    def test_the_round_is_the_fixers_with_its_items_then_a_persons(self):
        from diaktoros import ready
        at = self.rejected()
        [(status, said)] = self.escalation()
        self.assertEqual(status, ready.PENDING)
        self.assertIn("ruled round: the adjudicator ruled the work unfinished", said)
        self.assertIn(f"1) {MUST[0]}; 2) {MUST[1]}", said)
        self.grant(key=self.key(at))
        self.rejected()                                              # after the round
        [(status, said)] = self.escalation()
        self.assertEqual(status, ready.FAILURE)
        self.assertIn("this PR's ruled round is spent, so a person decides", said)

    def test_a_disagreement_after_the_round_says_it_is_spent(self):
        from diaktoros import ready
        self.grant(key=self.key(self.rejected()))
        self.rejected(kind="disagreement")
        [(status, said)] = self.escalation()
        self.assertEqual(status, ready.FAILURE)
        self.assertIn("this PR's ruled round is spent, so a person decides", said)

    def test_a_disagreement_is_a_persons_as_before(self):
        from diaktoros import ready
        self.rejected(kind="disagreement")
        [(status, said)] = self.escalation()
        self.assertEqual(status, ready.FAILURE)
        self.assertNotIn("ruled round", said)

    def test_a_turn_that_ended_for_good_is_a_persons(self):
        # #2959 review F7: ready read the round as the fixer's after its turn ended unanswered.
        from diaktoros import ready
        from diaktoros.run_supervisor import intake
        self.grant(key=self.key(self.rejected()))
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='failed' WHERE seat='fixer'")
        for refusal, status in (("held", ready.FAILURE), (None, ready.PENDING)):
            with self.subTest(refusal=refusal), \
                    mock.patch.object(intake, "redelivery_refusal", return_value=refusal):
                [(got, said)] = self.escalation()       # ended, or re-armed
                self.assertEqual(got, status)
                self.assertIn("no watchdog sweep re-arms it: a person decides"
                              if refusal else "the fixer does its 2 must-do items", said)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running' WHERE seat='fixer'")
        self.assertEqual(self.escalation()[0][0], ready.PENDING)


class Explain(rr.Base):
    def report(self):
        from diaktoros import explain
        rr.Delivery.mark_escalated(self)
        with fixer_pr():
            return json.dumps(explain.explain(self.loop, self.st, 7, {
                "pr": FIXER_PR, "reviews": rr.changes(3), "armed": True, "read_at": 0}))

    def test_the_blocker_and_next_step_name_the_round_then_a_spent_one(self):
        at = self.rejected()
        text = self.report()
        self.assertIn("ruled round: the adjudicator ruled the work unfinished", text)
        self.assertIn(f"1) {MUST[0]}", text)
        self.assertIn("ruled-round turn at head", text)
        self.assertNotIn("the decision is yours", text)
        self.grant(key=self.key(at))
        self.rejected()
        text = self.report()
        self.assertIn("this PR's ruled round is spent, so the decision is yours", text)
        self.assertIn("ruled round is spent, so merge, close", text)

    def test_a_disagreement_after_the_round_says_it_is_spent(self):
        self.grant(key=self.key(self.rejected()))
        self.rejected(kind="disagreement")
        text = self.report()
        self.assertIn("this PR's ruled round is spent, so the decision is yours", text)
        self.assertIn("ruled round is spent, so merge, close", text)

    def test_a_round_turn_that_ended_with_no_push_is_retry_or_yours(self):
        self.grant(key=self.key(self.rejected()))
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='failed' WHERE seat='fixer'")
        text = self.report()
        self.assertIn("ruled round: the adjudicator ruled the work unfinished", text)
        self.assertIn("the ruled-round fixer turn at head aaaaaaa is failed with no fix pushed", text)
        self.assertIn("--seat fixer` re-arms it", text)


class Notice(rr.Base):
    def said(self, run=None):
        run = run or f"r{self.n}"
        sup = run_supervisor.Supervisor(self.db)
        [row] = sup.rulings(run_id=run)
        with fixer_pr(), mock.patch.object(config, "by_repo", return_value=self.loop):
            return sup._ruling_message(row), sup.ruling_next_turn(run)

    def test_the_notice_hands_the_round_to_the_fixer_then_says_it_is_spent(self):
        at = self.rejected()
        message, feed = self.said()
        self.assertIn("so the fixer does the list below in one extra round", message)
        self.assertEqual(feed, notices.FEED_RULED)
        self.grant(key=self.key(at))
        self.rejected()
        message, feed = self.said()
        self.assertIn("this PR's ruled round is spent, so the decision is yours", message)
        self.assertEqual(feed, notices.FEED_SPENT)

    def test_an_older_ruling_or_a_disagreement_is_yours_as_before(self):
        self.rejected()
        older = self.n
        self.rejected()                                              # a newer one owes the round
        sup = run_supervisor.Supervisor(self.db)
        with fixer_pr(), mock.patch.object(config, "by_repo", return_value=self.loop):
            self.assertEqual(sup.ruling_next_turn(f"r{older}"), notices.FEED_YOU)
            self.assertEqual(sup.ruling_next_turn(f"r{self.n}"), notices.FEED_RULED)
        self.rejected(kind="disagreement")
        message, feed = self.said()
        self.assertIn("the decision is yours", message)
        self.assertNotIn("ruled round", message)
        self.assertEqual(feed, notices.FEED_YOU)

    def test_a_disagreement_after_the_round_says_it_is_spent(self):
        self.grant(key=self.key(self.rejected()))
        self.rejected(kind="disagreement")
        message, feed = self.said()
        self.assertIn("this PR's ruled round is spent, so the decision is yours", message)
        self.assertEqual(feed, notices.FEED_SPENT)

    def test_a_late_notice_hands_nothing_to_a_fixer_that_will_not_run(self):
        # #2959 review F4: the outbox may send after the PR closed or moved, or the turn ended.
        from diaktoros.run_supervisor import intake
        at = self.rejected()
        run = f"r{self.n}"
        sup = run_supervisor.Supervisor(self.db)
        [row] = sup.rulings(run_id=run)
        for name, live in (("closed", {**FIXER_PR, "state": "closed"}),
                           ("moved", {**FIXER_PR, "head": {"sha": NEXT}}), ("unread", None)):
            with self.subTest(name), mock.patch.object(gh, "pr", return_value=live), \
                    mock.patch.object(config, "by_repo", return_value=self.loop):
                self.assertIn("the decision is yours", sup._ruling_message(row))
                self.assertEqual(sup.ruling_next_turn(run), notices.FEED_YOU)
        self.grant(key=self.key(at))
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='failed' WHERE seat='fixer'")
        for refusal, feed in (("held", notices.FEED_YOU), (None, notices.FEED_RULED)):
            with self.subTest(refusal=refusal), \
                    mock.patch.object(intake, "redelivery_refusal", return_value=refusal):
                self.assertEqual(self.said(run)[1], feed)            # ended, or re-armed
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running' WHERE seat='fixer'")
        self.assertEqual(self.said(run)[1], notices.FEED_RULED)


if __name__ == "__main__":
    unittest.main()
