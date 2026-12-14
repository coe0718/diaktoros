"""#2607 part 2: every other site serves a granted PR as a review-only one, and never pushes.

Part 1 (``test_review_grant``) covers the grant and the gates. Here, the watchdog sweep (its
stalls, its conflict and behind notices), the CI notice, ``ready``, ``unstick``, a same-head
retarget's fresh review, ``escalate`` and the authors a ruling may concern, the reviewer's
prompt and turn pool, the merge-check refresh, ``explain`` and the approval sweeps treat a
granted PR as they treat a review-only author's. The host never pushes to one: a behind or
conflicting granted PR gets its author's notice, and no base merge or review-only update runs,
whatever ``update_behind`` and ``review_only_update`` say (Jeremy, 2026-12-11).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_review_grant as trg  # noqa: E402
import test_overrides as tov  # noqa: E402
from diaktoros import (base_merge, broker, ci, ci_fix, config, gate, gh, observer,  # noqa: E402
                       pacing, ready, review_grant, review_only_conflict,
                       ruled_approval, safe_push, stale_approval, transition, unstick,
                       watch_conflicts, watch_mode)
from diaktoros import escalate_action, explain  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turn_holds, turn_prompts  # noqa: E402
from scripts import gate_reviewer, watchdog  # noqa: E402

OUTSIDER, MAINT = trg.OUTSIDER, trg.MAINT


class Sites(trg.Grants):
    """An outsider's same-repo PR #7, granted or not; ``MAINT`` is a maintainer."""
    for _name in [n for n in dir(trg.Grants) if n.startswith("test")]:
        locals()[_name] = None

    def grant(self):
        self.assertTrue(review_grant.grant(self.loop, self.st, self.live, MAINT))

    def settings(self, **changes):
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))
        self.loop = config.load_id("one")

    def test_a_configured_authors_pr_is_settled_with_no_state_at_all(self):
        """``review_only_at`` opens the loop's state only for an author the config doesn't
        serve: a loop with no state directory still answers for a fixer and a review-only one."""
        stateless = {k: v for k, v in {**self.loop, "review_only": [OUTSIDER]}.items()
                     if k != "state_dir"}
        self.assertTrue(review_grant.review_only_at(stateless, 7, OUTSIDER))
        self.assertFalse(review_grant.review_only_at(stateless, 7, "fixer"))
        self.assertFalse(review_grant.review_only_at(stateless, 7, "someone-else"))   # no state
        self.assertFalse(review_grant.review_only_at(self.loop, 7, OUTSIDER))
        self.grant()
        self.assertTrue(review_grant.review_only_at(self.loop, 7, OUTSIDER))

    # -- the watchdog sweep

    def test_the_sweep_judges_a_granted_pr(self):
        self.sweep([])
        self.assertNotIn("7", self.st.watch().get("heads", {}))            # not the loop's
        self.grant()
        text, _ = self.aged_sweep([])
        self.assertIn("reviewer never posted a verdict", text)

    def test_at_the_cap_a_granted_pr_is_the_authors_move_not_a_fixer_stall(self):
        self.grant()
        text, fire = self.aged_sweep(self.verdicts(self.loop["cap"] + 1))
        self.assertNotIn("fixer never pushed", text)
        self.assertNotIn("cap may not have fired", text)
        fire.assert_not_called()

    def swept(self, **live):
        """Two sweeps (the first arms), the PR read as ``live``; the notices, the conflict
        turns queued, and the host's two pushes (each mocked)."""
        self.live = {**self.live, **live}
        with mock.patch.object(gate, "enqueue_isolated") as enqueue, \
             mock.patch.object(watchdog.observer, "notify") as notify, \
             mock.patch.object(base_merge, "update") as merged, \
             mock.patch.object(review_only_conflict, "update") as updated, \
             mock.patch.object(safe_push, "update_branch") as pushed, \
             mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(gate, "hooks_armed", return_value=True), \
             mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(gh, "open_prs", return_value=[self.live]), \
             mock.patch.object(gh, "pr", return_value=self.live), \
             mock.patch.object(gh, "reviews", return_value=[]), \
             mock.patch.object(watchdog, "retry_pending_breaches"), \
             mock.patch.object(watchdog.routes, "fire"), \
             mock.patch.object(watchdog.observer, "retry", return_value=0), \
             mock.patch.object(watchdog.observer, "flush"):
            watchdog.sweep_loop(self.loop, self.st)
            watchdog.sweep_loop(self.loop, self.st)
        conflict = [c.kwargs["next_turn"] for c in notify.call_args_list if c.args[2] == "conflict"]
        return conflict, enqueue, (merged, updated, pushed)

    def test_a_conflicting_granted_pr_gets_its_authors_notice_and_no_push(self):
        self.settings(review_only_update=True, update_behind=True)
        self.grant()
        facts = {"fork": False, "clean": True, "conflicted": ["a.py"], "workflows": [],
                 "error": "", "merged": [], "tip": "c" * 40}
        with mock.patch.object(review_only_conflict, "assess", return_value=facts):
            conflict, enqueue, pushes = self.swept(mergeable_state="dirty")
        self.assertEqual(len(conflict), 1)
        self.assertIn(f"{OUTSIDER}: merge main", conflict[0])
        self.assertIn(review_grant.NO_PUSH, conflict[0])
        enqueue.assert_not_called()
        for push in pushes:
            push.assert_not_called()

    def test_a_granted_prs_dry_merge_is_kept_per_head_and_base_tip(self):
        """#3021: a sweep that sees the same conflicted (head, base tip) again reads the kept
        dry merge, as a review-only PR's (#504); a new tip or head assesses again."""
        self.grant()
        head = self.live["head"]["sha"]
        live = {**self.live, "mergeable_state": "dirty"}
        facts = {"fork": False, "clean": False, "conflicted": ["a.py"], "workflows": [],
                 "error": "", "merged": []}
        tips = iter(["c" * 40, "c" * 40, "d" * 40, "d" * 40])
        with mock.patch.object(review_only_conflict, "assess",
                               return_value=facts) as assess, \
                mock.patch.object(watch_conflicts, "base_tip", side_effect=lambda loop: next(tips)), \
                mock.patch.object(watch_conflicts.observer, "notify") as notify:
            for _ in range(2):
                watch_conflicts.act_on_conflicts(self.loop, self.st, [(7, head, "", OUTSIDER)],
                                                 {7: live})
            self.assertEqual(assess.call_count, 1)
            self.assertIn(review_grant.NO_PUSH, notify.call_args.kwargs["next_turn"])
            for _ in range(2):                                   # the base moved
                watch_conflicts.act_on_conflicts(self.loop, self.st, [(7, head, "", OUTSIDER)],
                                                 {7: live})
            self.assertEqual(assess.call_count, 2)
        self.assertIsNone(self.st.review_only_conflict(7, head, "d" * 40, True))  # never "update"

    def test_a_behind_granted_pr_gets_a_notice_and_no_base_merge(self):
        for update_behind in (False, True):
            with self.subTest(update_behind=update_behind):
                self.settings(update_behind=update_behind, review_only_update=update_behind)
                self.st.kv_set_strict(self.st.dir / review_grant.FILE, {})
                self.grant()
                conflict, enqueue, pushes = self.swept(mergeable_state="behind", mergeable=True)
                self.assertTrue(conflict)
                for text in conflict:
                    self.assertIn("merge main into the branch, or update it on GitHub", text)
                    self.assertIn(review_grant.NO_PUSH, text)
                enqueue.assert_not_called()
                for push in pushes:
                    push.assert_not_called()

    def test_the_merge_triggered_conflict_scan_serves_a_granted_pr_without_pushing(self):
        self.settings(update_behind=False, review_only_update=False)
        behind = {**self.live, "mergeable_state": "behind", "mergeable": True}   # computed now
        with mock.patch.object(watch_mode, "TEST", True), \
                mock.patch.object(gh, "open_prs", return_value=[behind]), \
                mock.patch.object(gh, "pr", return_value=behind), \
                mock.patch("diaktoros.pr_hold.read", return_value=(None, "")), \
                mock.patch.object(base_merge, "update") as merged, \
                mock.patch.object(observer, "notify") as notify, \
                mock.patch.object(observer, "flush"):
            self.assertEqual(watch_conflicts.scan_conflicts(self.loop, self.st), 0)
            self.grant()
            self.assertEqual(watch_conflicts.scan_conflicts(self.loop, self.st), 1)
        merged.assert_not_called()
        self.assertIn(review_grant.NO_PUSH, notify.call_args.kwargs["next_turn"])

    def test_a_granted_pr_whose_mergeability_comes_late_is_still_said_behind(self):
        self.settings(update_behind=False, review_only_update=False)
        behind = {**self.live, "mergeable_state": "behind"}
        with mock.patch.object(watch_mode, "TEST", True), \
                mock.patch.object(gh, "pr", return_value=behind):
            unknown = [(7, fg.HEAD, OUTSIDER)]
            self.assertEqual(watch_conflicts.recheck_unknown(self.loop, unknown, {}, self.st), [])
            self.grant()
            self.assertEqual(len(watch_conflicts.recheck_unknown(self.loop, unknown, {}, self.st)),
                             1)

    def test_the_base_merge_step_leaves_a_granted_pr_alone(self):
        self.settings(update_behind=True)
        self.grant()
        item = (7, fg.HEAD, "b" * 40, OUTSIDER)
        with mock.patch.object(base_merge, "update") as merged:
            rest = base_merge.act(self.loop, self.st, [item],
                                  {7: {**self.live, "mergeable_state": "behind"}})
        self.assertEqual(rest, [item])
        merged.assert_not_called()

    # -- CI, ready, unstick, a fresh review

    def test_red_ci_on_a_granted_pr_is_its_authors(self):
        red = SimpleNamespace(urls={}, ids={})       # a CIState with no Actions job ids (#670)
        with mock.patch.object(ci, "read", return_value=red), \
                mock.patch.object(ci_fix, "failing", return_value=["tests"]), \
                mock.patch.object(ci_fix, "base_red", return_value=""), \
                mock.patch.object(observer, "notify") as notify, \
                mock.patch.object(gate, "enqueue_isolated") as enqueue:
            ci_fix.sweep(self.loop, self.st, [self.live])
            notify.assert_not_called()                                  # not the loop's
            self.grant()
            ci_fix.sweep(self.loop, self.st, [self.live])
        self.assertIn("since no fixer takes a review-only PR", notify.call_args.kwargs["next_turn"])
        enqueue.assert_not_called()

    def test_ready_does_not_call_a_granted_pr_outside_the_loop(self):
        def outside():
            return [text for kind, text in ready.assess_kinds(self.loop, self.st, self.live, [],
                                                              None, None) if kind == ready.OUTSIDE]
        self.assertTrue(outside())
        self.grant()
        self.assertEqual(outside(), [])

    def test_the_desktop_pr_view_names_the_grant_and_its_grantor(self):
        """#3058 review F4: Desktop's ``/pr`` carries the recorded grant (who granted it, whose PR,
        the head, when), ledger or no ledger; an ungranted PR has none, a state dir that can't be
        read has none, and a recorded name of another shape is withheld."""
        from diaktoros import desktop_api, run_supervisor, state as state_mod
        missing = self.st.dir / "no-ledger.db"

        def view():
            with mock.patch.object(run_supervisor, "production_ledger", return_value=missing):
                return desktop_api.pr_view("one", 7)

        self.assertIsNone(view()["grant"])                            # ungranted
        self.grant()
        got = view()
        self.assertFalse(got["ledger_available"])
        self.assertEqual({k: v for k, v in got["grant"].items() if k != "at"},
                         {"by": MAINT, "author": OUTSIDER, "head": fg.HEAD[:7]})
        self.assertRegex(got["grant"]["at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertIsNone(desktop_api.pr_view("one", 8)["grant"])    # another PR
        data = self.st.kv_get(self.st.dir / review_grant.FILE, {})
        data["7"].update(by="ghp_x /home", head="not-a-sha", at="yesterday")
        self.st.kv_set(self.st.dir / review_grant.FILE, data)
        self.assertEqual(view()["grant"], {"by": "", "author": OUTSIDER, "head": "", "at": ""})
        with mock.patch.object(state_mod, "state_for", side_effect=OSError("unreadable")):
            self.assertIsNone(view()["grant"])

    def test_the_desktop_pr_view_shows_no_grant_once_its_author_is_configured(self):
        """#3058 review F5: a grant recorded before its author became a fixer or a review-only
        author no longer serves the PR, so Desktop shows none: the drawer's "the host never
        pushes" would be untrue once the PR is the configured author's."""
        from diaktoros import desktop_api
        self.grant()
        self.assertEqual(desktop_api.pr_view("one", 7)["grant"]["author"], OUTSIDER)
        for key in ("fixers", "review_only"):
            with self.subTest(key):
                before = list(self.loop.get(key) or [])
                self.settings(**{key: [*before, OUTSIDER]})
                self.assertIsNone(desktop_api.pr_view("one", 7)["grant"])
                self.assertEqual(review_grant.entry(self.st, 7)["author"], OUTSIDER)  # kept
                self.settings(**{key: before})
        self.assertEqual(desktop_api.pr_view("one", 7)["grant"]["by"], MAINT)

    def test_ready_and_the_ready_set_notice_name_the_grant_and_its_grantor(self):
        """#3058 review F3: ``ready`` (ready or not) and the ``ready_set`` notice say a PR is under
        a maintainer's grant, and whose; any other PR's entries say nothing of it."""
        import contextlib
        import io
        from types import SimpleNamespace as Args
        from diaktoros.cli import operations
        said = f"under a review grant from {MAINT} (#2607)"
        approved = [fg.verdict(5) | {"commit_id": fg.HEAD, "state": "APPROVED"}]
        detail = {**self.live, "mergeable": True, "mergeable_state": "clean"}
        reads = {7: {"reviews": approved, "ci": ci.CIState(passed=["unit"]), "detail": detail,
                     "files": ["diaktoros/x.py"]}}

        def build():
            with mock.patch.object(ready.gate_failures, "open_for", return_value=[]), \
                    mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", "")):
                return ready.build(self.loop, self.st, [self.live], reads)

        out, excluded = build()                                       # ungranted: outside
        self.assertEqual((out, [e["grant"] for e in excluded]), ([], [""]))
        self.grant()
        out, excluded = build()
        self.assertEqual(([e["number"] for e in out], out[0]["grant"], excluded), ([7], said, []))
        reads[7]["ci"] = ci.CIState(failed=["unit"])
        _, excluded = build()
        self.assertEqual(excluded[0]["grant"], said)                  # not ready: still named

        printed = io.StringIO()
        with mock.patch.object(ready, "collect", return_value=(
                [{"number": 7, "title": "T", "after": [], "note": "", "grant": said}],
                [{"number": 8, "title": "U", "why": ["CI failed"], "grant": said}], "")), \
                contextlib.redirect_stdout(printed):
            operations.cmd_ready(Args(loop="one"))
        self.assertEqual(printed.getvalue().count(f"       {said}"), 2)

        self.st.kv_set(self.st.dir / ready.FILE, {"ready": []})
        with mock.patch.object(ready, "collect", return_value=(
                [{"number": 7, "grant": said}, {"number": 9, "grant": ""}], [], "")), \
                mock.patch.object(observer, "configured", return_value=""), \
                mock.patch.object(observer, "subscribes", return_value=True), \
                mock.patch.object(observer, "notify") as notify:
            self.assertTrue(ready.sweep(self.loop, self.st))
        self.assertEqual(notify.call_args.kwargs["outcome"],
                         f"ready to merge, in order: #7 ({said}), #9")

    def test_a_granted_pr_gets_the_required_check(self):
        """#3019 review F1: the check a branch may require (``diaktoros/review``) is posted for a
        granted PR, not left unposted as "not a loop PR": pending until it is approved at its
        head, and success once it is approved there with green CI. Ungranted, nothing is posted."""
        from diaktoros import merge_check, protection
        green = ci.CIState(passed=["unit"])
        approved = [fg.verdict(5) | {"commit_id": fg.HEAD, "state": "APPROVED"}]
        detail = {**self.live, "mergeable": True, "mergeable_state": "clean"}
        reviews, posted = [], []

        def api(loop, path, method="GET", body=None, login=None):
            posted.append((path, method, body))
            return {"id": 55} if "/check-runs" in path else {"context": body["context"]}

        def refresh():
            posted.clear()
            reads = {7: {"reviews": list(reviews), "ci": green, "detail": detail,
                         "files": ["diaktoros/x.py"]}}
            with mock.patch.object(gh, "open_prs_read", return_value=([self.live], "")), \
                    mock.patch.object(ready, "_reads", return_value=reads), \
                    mock.patch.object(gh, "api", side_effect=api), \
                    mock.patch.object(protection, "read",
                                      return_value=protection.Protection(sources=[1])), \
                    mock.patch.object(ready.gate_failures, "open_for", return_value=[]), \
                    mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", "")):
                merge_check.refresh({**self.loop, "merge_check": "on"}, self.st)
            return [(body.get("state") or body.get("conclusion") or body.get("status"))
                    for path, method, body in posted if body]

        reviews[:] = approved
        self.assertEqual(refresh(), [])                               # ungranted: no check
        self.grant()
        reviews[:] = []
        self.assertEqual(refresh(), ["pending"])                      # no verdict yet
        reviews[:] = approved
        self.assertEqual(refresh(), ["success"])                      # approved and green
        self.assertEqual(merge_check.posted_state(self.st, 7, fg.HEAD), merge_check.SUCCESS)

    def test_unstick_owes_a_granted_pr_its_turn_and_never_a_ruling_at_the_cap(self):
        with mock.patch("diaktoros.pr_hold.read", return_value=(None, "")):
            self.assertIn("the loop owes it no turn",
                          unstick.decide(self.loop, 7, self.live)["lines"][0])
            self.grant()
            with mock.patch.object(gh, "reviews",
                                   return_value=self.verdicts(self.loop["cap"])):
                found = unstick.decide(self.loop, 7, self.live)
        text = " ".join(found.get("lines") or [str(found)])
        self.assertNotIn("the loop owes it no turn", text)
        self.assertNotIn("sends it for a ruling", text)

    def test_a_granted_prs_retarget_hold_gets_its_fresh_review(self):
        entry = {"fresh_review": None}
        with mock.patch.object(transition, "hold", return_value=entry), \
                mock.patch.object(transition, "baseline_missing", return_value=False), \
                mock.patch.object(transition, "turn_key", return_value="fresh:1"), \
                mock.patch.object(self.st, "transition_update"), \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as queued:
            status, _ = transition.start_fresh_review(self.loop, self.st, 7, live=self.live)
            self.assertEqual(status, "skip")
            self.grant()
            self.assertEqual(transition.start_fresh_review(self.loop, self.st, 7, live=self.live),
                             ("enqueued", "fresh:1"))
        queued.assert_called_once()

    # -- escalation and rulings

    def test_a_granted_pr_may_be_escalated_by_the_operator(self):
        self.settings(adjudicator={"route": "one-adjudicate", "profile": "arbiter"})
        refused = "only an open, ready PR by a fixer or review-only author"
        with mock.patch.object(gh, "reviews", return_value=None):
            reason = escalate_action._escalation_decision(self.loop, 7, live=self.live)["reason"]
            self.assertIn(refused, reason)
            self.grant()
            reason = escalate_action._escalation_decision(self.loop, 7, live=self.live)["reason"]
        self.assertNotIn(refused, reason)

    def test_a_ruling_may_concern_a_granted_pr_only_when_asked_for(self):
        operator = {"by": gate.OPERATOR_ESCALATION}
        self.assertNotIn(OUTSIDER, gate.breach_authors(self.loop, operator, self.st, 7))
        self.grant()
        self.assertIn(OUTSIDER, gate.breach_authors(self.loop, operator, self.st, 7))
        self.assertIn(OUTSIDER, gate.breach_authors(
            self.loop, {"by": gate.SHADOW_ESCALATION}, self.st, 7))
        self.assertNotIn(OUTSIDER, gate.breach_authors(self.loop, None, self.st, 7))
        self.assertNotIn(OUTSIDER, gate.breach_authors(self.loop, operator, self.st, 8))
        self.assertNotIn(OUTSIDER, gate.breach_authors(self.loop, operator))

    def test_the_operators_escalation_parks_a_granted_pr(self):
        asked = {"by": gate.OPERATOR_ESCALATION, "reason": "asked"}
        with mock.patch.object(gh, "pr", return_value=self.live), \
                mock.patch.object(observer, "notify"):
            self.assertEqual(gate.breach(self.loop, self.st, 7, fg.HEAD, 1, "asked",
                                         escalated=asked), "stale")
            self.grant()
            self.assertEqual(gate.breach(self.loop, self.st, 7, fg.HEAD, 1, "asked",
                                         escalated=asked), "new")

    def test_the_shadows_dissent_on_a_granted_pr_reaches_the_adjudicator(self):
        """#3019 review F3: the shadow's escalation of a live granted PR writes its marker
        (not "no longer current"), and the adjudicator turn's facts take the PR; ungranted,
        the same dissent is stale and leaves no marker."""
        dissent = {"by": gate.SHADOW_ESCALATION, "reason": "shadow dissent"}
        with mock.patch.object(gh, "pr", return_value=self.live), \
                mock.patch.object(observer, "notify"):
            self.assertEqual(gate.breach(self.loop, self.st, 7, fg.HEAD, 1, "dissent",
                                         escalated=dissent), "stale")
            self.assertFalse(self.st.breach_get(7))
            self.grant()
            self.assertEqual(gate.breach(self.loop, self.st, 7, fg.HEAD, 1, "dissent",
                                         escalated=dissent), "new")
        marker = self.st.breach_get(7)
        self.assertEqual((marker["head"], marker["escalated"]["by"]),
                         (fg.HEAD, gate.SHADOW_ESCALATION))
        self.assertIn(OUTSIDER, gate.breach_authors(self.loop, marker["escalated"], self.st, 7))

    def test_the_shadows_dissent_on_a_granted_pr_is_ruled_on_and_its_ruling_may_land(self):
        """#3019 review F3, end to end: the shadow's marker on an approved granted head passes
        the adjudicator turn's live eligibility (``adjudication_state``, its approval and marker
        checks included) and the ruling comment's authorization on that approved head. With the
        grant gone, the same marker is superseded and the comment refused."""
        from diaktoros.broker import ruling_comment
        dissent = {"by": gate.SHADOW_ESCALATION, "reason": "shadow dissent"}
        approved = [fg.verdict(5) | {"commit_id": fg.HEAD, "state": "APPROVED"}]
        self.grant()
        with mock.patch.object(gh, "pr", return_value=self.live), \
                mock.patch.object(observer, "notify"):
            self.assertEqual(gate.breach(self.loop, self.st, 7, fg.HEAD, 1, "dissent",
                                         escalated=dissent), "new")
        marker = self.st.breach_get(7)
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "turn_key": f"breach:{marker['rounds']}"}

        def eligible():
            with mock.patch.object(gh, "api", return_value=self.live), \
                    mock.patch.object(gh, "reviews", return_value=approved):
                return pr_facts.adjudication_state(self.loop, row)

        def comment():
            return ruling_comment.authorize_ruling_comment(
                self.loop, repo=fg.REPO, number=7, head=fg.HEAD, branch="fix-7", shadow=True)

        with mock.patch.object(config, "adjudicator_login", return_value="arbiter"), \
                mock.patch.object(broker, "_verify_identities"), \
                mock.patch.object(broker, "loop_identities", return_value=()), \
                mock.patch.object(broker, "_live_pr", return_value=self.live):
            state, facts = eligible()
            self.assertEqual(state, "ok", facts)
            self.assertEqual(facts["marker"]["escalated"]["by"], gate.SHADOW_ESCALATION)
            self.assertEqual(comment(), "arbiter")
            self.st.kv_set_strict(self.st.dir / review_grant.FILE, {})          # ungranted
            self.assertEqual(eligible()[0], "superseded")
            with self.assertRaisesRegex(broker.BrokerDenied, "not an authorized fixer"):
                comment()

    def test_the_sweep_retries_a_granted_prs_pending_ruling(self):
        marker = {"pr": 7, "head": fg.HEAD, "rounds": 1, "reason": "asked",
                  "escalated": {"by": gate.OPERATOR_ESCALATION}}
        with mock.patch.object(self.st, "breach_all",
                               return_value={f"{fg.REPO}#7": marker}), \
                mock.patch.object(gate, "breach_delivery_status", return_value="delivery-pending"), \
                mock.patch.object(watchdog.shadow_retired, "reconcile",
                                  side_effect=lambda loop, st, n, h, m: m), \
                mock.patch.object(gate, "breach_holds", return_value=True), \
                mock.patch.object(gh, "reviews", return_value=[]), \
                mock.patch.object(gate, "breach") as breach:
            watchdog.retry_pending_breaches(self.loop, self.st, [self.live])
            breach.assert_not_called()
            self.grant()
            watchdog.retry_pending_breaches(self.loop, self.st, [self.live])
        breach.assert_called_once()

    def test_the_adjudicator_turn_runs_on_a_granted_prs_operator_escalation(self):
        self.grant()
        self.st.breach_set(7, {"pr": 7, "head": fg.HEAD, "rounds": 1,
                               "escalated": {"by": gate.OPERATOR_ESCALATION}})
        row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "turn_key": "breach:1"}
        with mock.patch.object(gh, "api", return_value=self.live), \
                mock.patch.object(pr_facts, "effective_reviews", return_value=None):
            self.assertEqual(pr_facts.adjudication_state(self.loop, row)[0], "retry")
            self.st.kv_set_strict(self.st.dir / review_grant.FILE, {})
            self.assertEqual(pr_facts.adjudication_state(self.loop, row)[0], "superseded")

    def test_the_adjudicators_ruling_comment_may_land_on_a_granted_pr(self):
        def cleared():
            return broker.authorize_adjudicator(self.loop, repo=fg.REPO, number=7, head=fg.HEAD,
                                                branch="fix-7", review_only=True)
        with mock.patch.object(config, "adjudicator_login", return_value="arbiter"), \
                mock.patch.object(broker, "_verify_identities"), \
                mock.patch.object(broker, "loop_identities", return_value=()), \
                mock.patch.object(broker, "_live_pr", return_value=self.live):
            with self.assertRaisesRegex(broker.BrokerDenied, "not an authorized fixer"):
                cleared()
            self.grant()
            self.assertEqual(cleared(), "arbiter")

    # -- the reviewer's prompt and pool, the merge check, explain, approval sweeps

    def test_the_reviewer_is_told_a_granted_prs_author_answers(self):
        row = {"seat": "reviewer", "repo": fg.REPO, "pr": 7, "head": fg.HEAD}
        change = pr_facts.PRChange("RECORD", "", author=OUTSIDER)
        with mock.patch.object(gh, "issue_comments_read", return_value=([], "")):
            before = turn_prompts.isolated_prompt(self.loop, row, [], change=change)
            self.grant()
            after = turn_prompts.isolated_prompt(self.loop, row, [], change=change)
        self.assertNotIn("the PR's author", before)
        self.assertIn(f"you review, the PR's author ({OUTSIDER}) fixes", after)

    def test_the_review_only_pool_shows_once_a_granted_pr_spent_from_it(self):
        self.assertNotIn(pacing.REVIEW_ONLY_SEAT, pacing.seats(self.loop)["seats"])
        pacing.count_turn(self.loop["id"], pacing.REVIEW_ONLY_SEAT)
        self.assertIn(pacing.REVIEW_ONLY_SEAT, pacing.seats(self.loop)["seats"])

    def test_a_granted_prs_review_counts_against_the_review_only_pool(self):
        self.settings(review_only_daily=1)
        pacing.count_turn(self.loop["id"], pacing.REVIEW_ONLY_SEAT)        # the pool is spent
        row = {"seat": "reviewer", "repo": fg.REPO, "pr": 7, "head": fg.HEAD}

        def held():
            turn = SimpleNamespace(row=row, loop=self.loop, paced_until=None, error=None)
            with mock.patch.object(gh, "api", return_value=self.live):
                return turn_holds.TurnHolds()._pacing_hold(turn, "p", "nobody"), turn.error
        self.assertEqual(held(), (False, None))            # not a review-only turn: not held
        self.grant()
        ro_turn, error = held()
        self.assertTrue(ro_turn)
        self.assertTrue(error)                              # held on the review-only pool

    def test_a_granted_prs_red_ci_holds_its_review_as_a_review_only_ones(self):
        """#3019 review F2: a failed required check holds a granted PR's review (no fixer
        repairs it, and a verdict would spend its cap) until a green rerun; a PR nobody
        granted is not held that way."""
        row = {"seat": "reviewer", "repo": fg.REPO, "pr": 7, "head": fg.HEAD}

        def held(state):
            with mock.patch.object(ci, "read", return_value=state):
                return turn_holds.TurnHolds()._ci_hold_reason(row, self.loop, self.live,
                                                              expired=True)
        red, green = ci.CIState(failed=["unit"]), ci.CIState(passed=["unit"])
        self.assertIsNone(held(red))                        # ungranted: not holdable
        self.grant()
        reason = held(red)
        self.assertIn("waiting for CI", reason or "")
        self.assertIn("no fixer takes a review-only PR", reason)
        self.assertIsNone(held(green))                      # the rerun passed: it starts

    def test_a_granted_prs_events_are_the_loops(self):
        payload = {"action": "synchronize", "repository": {"full_name": fg.REPO},
                   "pull_request": self.live}
        with mock.patch.object(gate_reviewer.merge_check, "refresh_new_head") as refresh:
            gate_reviewer.refresh_declined(payload)
            refresh.assert_not_called()
            self.assertFalse(gate_reviewer.loop_worked_on(self.loop, self.st, 7, self.live))
            self.grant()
            gate_reviewer.refresh_declined(payload)
        refresh.assert_called_once()
        self.assertTrue(gate_reviewer.loop_worked_on(self.loop, self.st, 7, self.live))

    def test_explain_says_the_host_never_pushes_to_a_granted_pr(self):
        self.grant()
        self.assertIn(review_grant.NO_PUSH, self.explain(0)["grant"])

    def test_explain_gives_a_conflicting_granted_pr_the_review_only_conflict_facts(self):
        self.live = {**self.live, "mergeable_state": "dirty"}
        facts = {"fork": False, "clean": False, "conflicted": ["a.py"], "workflows": [],
                 "error": "", "merged": [], "tip": "c" * 40}

        def read():
            def fetch(loop, path, **kw):
                return (self.live, "") if path.endswith("/pulls/7") else (None, "HTTP 500")
            with mock.patch.object(gh, "fetch", side_effect=fetch), \
                    mock.patch.object(gh, "api", return_value=None), \
                    mock.patch.object(gh, "reviews_read", return_value=(None, "HTTP 500")), \
                    mock.patch.object(gate, "hooks_read", return_value=(True, "")), \
                    mock.patch.object(review_only_conflict, "assess",
                                      return_value=facts) as assessed:
                found = explain.explain_facts(self.loop, 7)
            return assessed.called, found.get("review_only_conflict")
        self.assertEqual(read(), (False, None))
        self.grant()
        self.assertEqual(read(), (True, facts))
        state_line = self.explain_with(0, review_only_conflict=facts)["state_line"]
        self.assertIn("the conflict is in one file: a.py", state_line)

    def explain_with(self, verdicts, **facts):
        local = {"held": {}, "queued_seat": "", "queued_reason": "", "inflight_review": False,
                 "inflight_fix": False, "marker": {}, "parked": False, "delivery_status": "",
                 "capacity": {"reviewer": (0, 1), "fixer": (0, 1)}, "stale_queues": [],
                 "seat": "", "queue": "", "inflight": "", "escalation": "", "sweep": ""}
        with mock.patch.object(explain, "_explain_state", return_value=local):
            return explain.explain(self.loop, self.st, 7,
                                   {"pr": self.live, "reviews": self.verdicts(verdicts),
                                    "armed": True, "read_at": time.time(), **facts})

    def test_the_approval_sweeps_read_a_granted_pr(self):
        numbers = []
        with mock.patch.object(gh, "reviews", side_effect=lambda loop, number, errors=None:
                               numbers.append(number)):
            stale_approval.sweep(self.loop, self.st, [self.live], {})
            self.grant()
            stale_approval.sweep(self.loop, self.st, [self.live], {})
        self.assertEqual(numbers, [7])
        ruled = []
        with mock.patch.object(config, "adjudicator_approves", return_value=True), \
                mock.patch.object(ruled_approval.views, "ruling_row",
                                  side_effect=lambda db, repo, number: ruled.append(number)):
            ruled_approval.sweep(self.loop, self.st, [self.live])
        self.assertEqual(ruled, [7])


class Overrides(tov.Override):
    """A granted PR merged over a change request is counted, as any reviewed PR is."""

    def test_a_granted_pr_merged_over_changes_requested_is_recorded(self):
        self.closed = [self.merged_pr(author=OUTSIDER)]
        self.assertEqual(self.scan(), [])
        self.st.kv_set_strict(self.st.dir / review_grant.FILE,
                              {"7": {"author": OUTSIDER, "by": MAINT, "head": fg.HEAD,
                                     "at": time.strftime("%Y-%m-%dT%H:%M:%SZ")}})
        self.assertEqual(self.scan(), [7])


if __name__ == "__main__":
    unittest.main()
