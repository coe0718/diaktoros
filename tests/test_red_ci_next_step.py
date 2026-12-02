"""#1123: ``explain`` and ``ready`` show the red-CI review hold (#1110) and its next step.

A reviewer turn held for failed required checks (a review-only PR, or a fixer's whose CI fixes are
done) waits for a re-run that passes or a new head. ``status`` showed the hold and the
``ci_failed`` notice its next step, but ``explain`` called the reviewer's verdict "already marked
in flight" for a review the hold will never start, and ``ready`` said only "required checks not
green — failed: X". Both now read the held row from the ledger (``views.red_ci_hold``) and give
the notice's step: re-run the checks or push.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ready as tr  # noqa: E402
from diaktoros import ci, config, explain  # noqa: E402
from diaktoros.run_supervisor import Supervisor, production_ledger, turns as sup_turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

OWNER = "owner-human"
RED = ci.CIState(failed=["verticals"], passed=["lint"])
STEP = "re-run the failed check(s) or push — the review waits for green"


def hold_reviewer(db: Path, repo: str, number: int, head: str, red: bool = True) -> str:
    """A reviewer row at ``head`` as the worker's red-CI hold leaves it: waiting, with the
    host's own held line (``_ci_hold_text``, the writer the worker uses). ``red`` False: a
    pending-checks hold instead, which is no red hold."""
    checks = RED if red else ci.CIState(pending=["verticals"])
    line = sup_turns._ci_hold_text(head, checks, fixing=False, red=red, review_only=True)
    sup = Supervisor(db)
    with mock.patch.object(sup, "_spawn"):
        sup.enqueue("d-review", repo, number, head, "reviewer")
    with ledger.connect(db) as con:
        con.execute("UPDATE runs SET state='waiting', retry_at=?, error=? WHERE delivery=?",
                    (time.time() + 90, line, "d-review"))
    return line


class Explain(fg.Base):
    """The real ``explain`` over the real loop state and ledger; GitHub's facts are given."""

    def setUp(self):
        super().setUp()
        path = config.config_dir() / "one.json"
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "review_only": [OWNER], "required_checks": ["verticals"]}))
        self.loop = config.load_id("one")
        self.live = {**fg.LIVE, "user": {"login": OWNER},
                     "requested_reviewers": [{"login": "reviewer"}]}
        # The gate armed the review mark when it queued the turn: what "already marked in
        # flight" read.
        self.st.inflight(f"review:7:{fg.HEAD}", record=True)

    def explain(self) -> dict:
        facts = {"pr": self.live, "reviews": [], "armed": True, "read_at": time.time()}
        return explain.explain(self.loop, self.st, 7, facts)

    def test_explain_names_the_failed_checks_and_the_step(self):
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, _ = self.explain_live(RED)
        nxt = report["next"]
        self.assertIn(nxt["kind"], explain.EXPLAIN_KINDS)
        self.assertEqual(nxt["kind"], "operator", nxt)
        self.assertIn('re-run the failed check(s) ("verticals") or push — the review waits for '
                      'green', nxt["action"])
        self.assertNotIn("already marked in flight", nxt["action"])
        self.assertIn(f'red CI holds the review at head {fg.HEAD[:7]} — 1 required check(s) '
                      f'failed ("verticals")', report["blockers"])

    def explain_live(self, now):
        """``explain_facts`` then ``explain``, the command's own path: GitHub's PR, reviews and
        hooks are given, and ``ci.read`` returns ``now`` (the head's CI as GitHub has it now)."""
        from diaktoros import gate
        with mock.patch.object(gate.gh, "fetch", side_effect=[(self.live, ""), ([], "")]), \
                mock.patch.object(gate, "hooks_read", return_value=(True, "")), \
                mock.patch.object(ci, "read", return_value=now) as read:
            facts = explain.explain_facts(self.loop, 7)
        return explain.explain(self.loop, self.st, 7, facts), read

    def test_a_passing_rerun_is_a_wait_not_an_operator_step(self):
        # Review F1: the held row is the last poll's; CI passed since. Nobody need act.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, read = self.explain_live(ci.CIState(passed=["verticals", "lint"]))
        read.assert_called_once_with(self.loop, fg.HEAD)
        nxt = report["next"]
        self.assertEqual(nxt["kind"], "wait", nxt)
        self.assertNotIn("re-run the failed", nxt["action"])
        self.assertIn("next poll", nxt["action"])
        self.assertFalse(any("red CI holds" in b for b in report["blockers"]), report["blockers"])

    def test_a_changed_failure_names_the_checks_failing_now(self):
        # Review F1: the failing set changed since the hold was recorded.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        self.loop = {**self.loop, "required_checks": ["verticals", "unit"]}
        report, _ = self.explain_live(ci.CIState(failed=["unit"], passed=["verticals"]))
        nxt = report["next"]
        self.assertEqual(nxt["kind"], "operator", nxt)
        self.assertIn('"unit"', nxt["action"])
        self.assertNotIn('"verticals"', nxt["action"])
        self.assertIn(f'red CI holds the review at head {fg.HEAD[:7]} — 1 required check(s) '
                      f'failed ("unit")', report["blockers"])

    def test_more_than_five_failed_checks_are_all_named(self):
        # Review F2: the held line lists five; explain names every check failing now.
        names = [f"check{i}" for i in range(1, 7)]
        self.loop = {**self.loop, "required_checks": names}
        db = config.host_path("ledger")
        line = hold_reviewer(db, fg.REPO, 7, fg.HEAD)
        six = ci.CIState(failed=names)
        long_line = sup_turns._ci_hold_text(fg.HEAD, six, fixing=False, red=True, review_only=True)
        self.assertNotIn('"check6"', long_line)           # the bound the finding names
        with ledger.connect(db) as con:
            con.execute("UPDATE runs SET error=? WHERE error=?", (long_line, line))
        report, _ = self.explain_live(six)
        for name in names:
            self.assertIn(f'"{name}"', report["next"]["action"])
        self.assertIn("6 required check(s) failed", " ".join(report["blockers"]))

    def assert_still_held(self, report, kind: str, says: str):
        nxt = report["next"]
        self.assertEqual(nxt["kind"], kind, nxt)
        self.assertIn(says, nxt["action"])
        self.assertNotIn("nothing is yours to do", nxt["action"])
        self.assertNotIn("starts the review:", nxt["action"])
        self.assertFalse(any("lifts it" in b for b in report["blockers"]), report["blockers"])

    def test_a_cancelled_rerun_still_holds_and_is_the_operators(self):
        # Review F3: the old red row, CI now cancelled: the worker holds it, nobody lifts it.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, _ = self.explain_live(ci.CIState(cancelled=["verticals"]))
        self.assert_still_held(report, "operator",
                               're-run the cancelled required check(s) ("verticals")')
        self.assertIn(f'the review at head {fg.HEAD[:7]}, held for red CI, is now held for 1 '
                      f'required check(s) cancelled ("verticals")', report["blockers"])

    def test_a_missing_required_check_still_holds_and_is_the_operators(self):
        # Review F3: nothing reported for the required check: check its name.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, _ = self.explain_live(ci.CIState())
        self.assert_still_held(report, "operator",
                               'check the required check name(s) ("verticals")')

    def test_a_pending_rerun_under_review_after_ci_is_a_wait_for_it(self):
        # Review F3: with review_after_ci on, a running re-run holds the review; the next poll
        # may find it still pending, so no promise that it starts the review.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        self.loop = {**self.loop, "review_after_ci": True}
        report, _ = self.explain_live(ci.CIState(pending=["verticals"]))
        self.assert_still_held(report, "wait", 'required check(s) ("verticals") still running')

    def test_a_pending_rerun_without_review_after_ci_is_settled(self):
        # The worker reviews over a running check when review_after_ci is off: settled.
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, _ = self.explain_live(ci.CIState(pending=["verticals"]))
        self.assertEqual(report["next"]["kind"], "wait")
        self.assertIn("nothing is yours to do", report["next"]["action"])

    def test_past_the_ci_wait_a_cancelled_check_no_longer_holds(self):
        # turns.ci_wait_expired: past CI_WAIT_MAX_S only red holds, so explain agrees.
        db = config.host_path("ledger")
        hold_reviewer(db, fg.REPO, 7, fg.HEAD)
        self.age_past_the_ci_wait(db)
        for now in (ci.CIState(cancelled=["verticals"]), ci.CIState()):     # cancelled, missing
            with self.subTest(now=now):
                report, _ = self.explain_live(now)
                action = report["next"]["action"]
                self.assertIn("nothing is yours to do", action)
                # #2776: not "none is cancelled or missing": the wait ran out, the check is named.
                self.assertNotIn("is cancelled or is missing now", action)
                self.assertIn('the CI wait (60 min from when the turn was queued) has run out, so '
                              'the required check(s) cancelled or never reported ("verticals") no '
                              'longer hold it', action)
                self.assertIn("`hermes dk ready` still reports them", action)

    def test_a_passing_rerun_on_a_conflicting_pr_is_held_for_the_conflict(self):
        # #2775: red, then green but now dirty: the worker holds the turn for the conflict
        # (turn_holds._ci_hold_reason), so explain gives the merge step, not "settled".
        db = config.host_path("ledger")
        hold_reviewer(db, fg.REPO, 7, fg.HEAD)
        self.live = {**self.live, "mergeable_state": "dirty"}
        report, _ = self.explain_live(ci.CIState(passed=["verticals"]))
        self.assert_still_held(report, "operator", "merge main into the branch")
        # #2831: the step says the hold ends at the merge push or the CI wait, whichever first.
        self.assertIn(f"supersedes head {fg.HEAD[:7]} or the CI wait (60 min from when the turn "
                      "was queued) runs out, whichever comes first", report["next"]["action"])
        self.assertIn(f"the review at head {fg.HEAD[:7]}, held for red CI, is now held because "
                      "the PR conflicts with main — GitHub runs no CI on it", report["blockers"])
        # Past the CI wait the worker no longer holds a conflict, and neither does explain.
        self.age_past_the_ci_wait(db)
        report, _ = self.explain_live(ci.CIState(passed=["verticals"]))
        self.assertIn("nothing is yours to do", report["next"]["action"])

    def age_past_the_ci_wait(self, db):
        from diaktoros import run_supervisor
        with ledger.connect(db) as con:
            con.execute("UPDATE runs SET created=? WHERE delivery=?",
                        (time.time() - run_supervisor.CI_WAIT_MAX_S - 60, "d-review"))

    def test_unreadable_ci_falls_back_to_the_recorded_hold_and_says_so(self):
        line = hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, _ = self.explain_live(None)
        nxt = report["next"]
        self.assertEqual(nxt["kind"], "operator", nxt)
        self.assertIn(f"CI unreadable now; the hold as last recorded: {line}", nxt["action"])

    def test_red_on_the_base_a_merge_only_head_merged_is_the_bases_step(self):
        # #2743: a fixer's merge-only head red on the same checks as the base it merged: a
        # re-run or a push of the PR does not help, so the step names the base, as the hold does.
        self.loop = {**self.loop, "review_only": [], "fixers": [OWNER], "fix_ci": True,
                     "unattended_fixer_push": True}
        base = "b" * 40
        hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report, reads = self.explain_live_base(base, RED)
        self.assertIn(base, reads)
        nxt = report["next"]
        self.assertEqual(nxt["kind"], "operator", nxt)
        self.assertIn(f'the base: "verticals" also red on {base[:7]}, the base commit this head '
                      "only merged", nxt["action"])
        self.assertNotIn("re-run the failed", nxt["action"])
        # #2796: the base's fix reaches this head only merged in; a green base alone does not.
        self.assertIn("merge it into the PR", nxt["action"])
        self.assertNotIn("green once the base", nxt["action"])
        # The base green, or no merge-only head: the PR's own step, as before.
        for merged, base_ci in ((base, ci.CIState(passed=["verticals"])), (None, RED)):
            with self.subTest(merged=merged):
                report, _ = self.explain_live_base(merged, base_ci)
                self.assertIn("re-run the failed", report["next"]["action"])

    def explain_live_base(self, merged, base_ci):
        """``explain_live`` at a head red as ``RED`` that merged the base commit ``merged`` (None:
        not merge-only), whose CI is ``base_ci``; every CI read, ``explain``'s too, is given.
        Returns the report and the commits whose CI was read."""
        from diaktoros import gate, merge_only
        reads = []

        def read(_loop, sha):
            reads.append(sha)
            return RED if sha == fg.HEAD else base_ci
        with mock.patch.object(gate.gh, "fetch", side_effect=[(self.live, ""), ([], "")]), \
                mock.patch.object(gate, "hooks_read", return_value=(True, "")), \
                mock.patch.object(merge_only, "merged_base", return_value=merged), \
                mock.patch.object(ci, "read", side_effect=read):
            facts = explain.explain_facts(self.loop, 7)
            return explain.explain(self.loop, self.st, 7, facts), reads

    def test_no_hold_reads_no_ci(self):
        _, read = self.explain_live(RED)
        read.assert_not_called()

    def test_without_a_red_hold_the_verdict_is_still_next(self):
        # A pending-checks hold, or no row at all, is not the red hold: nothing changes.
        for red in (None, False):
            with self.subTest(red=red):
                if red is not None:
                    hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD, red=False)
                report = self.explain()
                self.assertIn("already marked in flight", report["next"]["action"])
                self.assertFalse(any("red CI holds" in b for b in report["blockers"]))


class Ready(unittest.TestCase):
    """``hermes dk ready`` (``cmd_ready``) for a PR whose review the failed checks hold."""
    add, run_ready = tr.Ready.add, tr.Ready.run_ready       # test_ready's harness, its tests not

    def setUp(self):
        tr.Ready.setUp(self)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(Path(self.tmp.name) / "home")})
        env.start()
        self.addCleanup(env.stop)
        (Path(self.tmp.name) / "home").mkdir()

    def test_ready_gives_the_same_next_step(self):
        self.add(1, approved=False, ci_state=ci.CIState(failed=["tests"]))
        hold_reviewer(production_ledger(), self.loop["repo"], 1, tr.HEAD[1])
        text = self.run_ready()
        self.assertIn("required checks not green — failed: \"tests\" — the review is held: "
                      + STEP, text)

    def test_ready_names_the_base_on_a_merge_only_head_red_on_it(self):
        # #2797: a fixer's merge-only head red on the base it merged gets explain's base step.
        from diaktoros import merge_only
        self.loop.update(fix_ci=True, unattended_fixer_push=True)
        self.add(1, approved=False, ci_state=ci.CIState(failed=["tests"]))
        self.ci[9] = ci.CIState(failed=["tests"])                   # the merged base, HEAD[9]
        hold_reviewer(production_ledger(), self.loop["repo"], 1, tr.HEAD[1])
        with mock.patch.object(merge_only, "merged_base", return_value=tr.HEAD[9]) as merged:
            text = self.run_ready()
        merged.assert_called_with(self.loop, tr.HEAD[1])
        self.assertIn(f'the review is held: the base: "tests" also red on {tr.HEAD[9][:7]}', text)
        self.assertNotIn(STEP, text)

    def test_ready_without_a_held_review_adds_no_step(self):
        self.add(1, approved=False, ci_state=ci.CIState(failed=["tests"]))
        text = self.run_ready()
        self.assertIn("required checks not green — failed: \"tests\"", text)
        self.assertNotIn("the review is held", text)


if __name__ == "__main__":
    unittest.main()
