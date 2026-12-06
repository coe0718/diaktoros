"""The ``diaktoros/review`` merge check's state (#1163 M2b-1).

``ready.assess_kinds`` gives every reason ``ready`` excludes a head for a kind (pending, failure,
GitHub's own merge verdict, or not a loop PR); ``merge_check.decide`` turns them into one state.
GitHub's ``blocked`` never counts (it would make the required check wait on itself), and the
loop's CI reader skips the check so it is never one of the head's own checks.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from contextlib import closing
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import ci, explain, gate, gh, merge_check, protection, ready, state as state_mod  # noqa: E402
from diaktoros.run_supervisor import Supervisor, views  # noqa: E402

HEAD = "a" * 40
CLEAN = {"mergeable": True, "mergeable_state": "clean", "number": 7, "state": "open",
         "draft": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}


def review(state):
    return {"id": 1, "state": state, "commit_id": HEAD, "submitted_at": "2026-01-01T00:00:00Z",
            "user": {"login": "rev", "id": 7}}


def spent_cap(n=3):
    """``n`` of the reviewer's change requests at the head, older than ``review``'s approval: a
    parked cap marker holds only while these reach the cap (#1468)."""
    return [{**review("CHANGES_REQUESTED"), "id": i + 2,
             "submitted_at": f"2025-12-0{i + 1}T00:00:00Z"} for i in range(n)]


class KindsBase(unittest.TestCase):
    """The fixture only (no tests), shared by Kinds and Stacked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.loop = {"id": "w", "repo": "acme/widgets", "base": "main", "cap": 3,
                     "read_token": "rev", "reviewers": ["rev"], "reviewer_seat": "rev",
                     "fixers": ["fix"], "review_only": [], "required_checks": ["tests"],
                     "state_dir": str(pathlib.Path(tmp.name) / "state"), "cooldown_h": 6,
                     "seats": {"reviewer": {"route": "w-review"}, "fixer": {"route": "w-fix"}}}
        self.st = state_mod.state_for(self.loop)
        self.pr = {"number": 7, "draft": False, "user": {"login": "fix"},
                   "base": {"ref": "main"}, "head": {"sha": HEAD, "ref": "b7"}}
        for patch in (mock.patch.object(ready.gate_failures, "open_for", return_value=[]),
                      mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", ""))):
            patch.start()
            self.addCleanup(patch.stop)

    def kinds(self, reviews=None, ci_state=None, detail=None, **pr):
        return ready.assess_kinds(self.loop, self.st, {**self.pr, **pr},
                                  [review("APPROVED")] if reviews is None else reviews,
                                  ci_state or ci.CIState(passed=["tests"]),
                                  CLEAN if detail is None else detail)

    def kind_of(self, needle, **kw):
        found = [kind for kind, text in self.kinds(**kw) if needle in text]
        self.assertEqual(len(found), 1, self.kinds(**kw))
        return found[0]


class Kinds(KindsBase):
    def test_a_clean_approved_head_has_no_reasons_and_assess_matches(self):
        self.assertEqual(self.kinds(), [])
        self.assertEqual(ready.assess(self.loop, self.st, self.pr, [review("APPROVED")],
                                      ci.CIState(passed=["tests"]), CLEAN), [])

    def test_no_verdict_yet_is_pending_and_changes_requested_is_a_failure(self):
        self.assertEqual(self.kind_of("not approved", reviews=[]), ready.PENDING)
        self.assertEqual(self.kind_of("changes requested at head aaaaaaa (1 of 3 verdicts)",
                                      reviews=[review("CHANGES_REQUESTED")]), ready.FAILURE)
        # #1245: the waiting text and the verdict text differ, so a red check says why.
        self.assertFalse(any("not approved" in text
                             for _, text in self.kinds(reviews=[review("CHANGES_REQUESTED")])))

    def test_red_ci_is_a_failure_and_running_ci_is_pending(self):
        self.assertEqual(self.kind_of("required checks", ci_state=ci.CIState(failed=["tests"])),
                         ready.FAILURE)
        self.assertEqual(self.kind_of("required checks", ci_state=ci.CIState(cancelled=["tests"])),
                         ready.FAILURE)
        self.assertEqual(self.kind_of("required checks", ci_state=ci.CIState(pending=["tests"])),
                         ready.PENDING)
        # A required check that never reported is for the operator, not a wait that ends — once
        # the head has been seen long enough for its workflow to have started (shadow, #1225).
        self.assertEqual(self.kind_of("never reported", ci_state=ci.CIState(passed=["lint"])),
                         ready.PENDING)                         # head not seen yet: starting
        import time
        self.st.watch_save({"heads": {"7": {"sha": HEAD, "observed_at": time.time() - 60}}})
        self.assertEqual(self.kind_of("never reported", ci_state=ci.CIState(passed=["lint"])),
                         ready.PENDING)                         # a minute in: still starting
        self.st.watch_save({"heads": {"7": {"sha": HEAD,
                                            "observed_at": time.time() - ready.MISSING_GRACE_S - 1}}})
        self.assertEqual(self.kind_of("never reported", ci_state=ci.CIState(passed=["lint"])),
                         ready.FAILURE)
        self.st.watch_save({"heads": {"7": {"sha": "b" * 40, "observed_at": 1.0}}})
        self.assertEqual(self.kind_of("never reported", ci_state=ci.CIState(passed=["lint"])),
                         ready.PENDING)                         # an older head's record: not this one

    def test_a_head_open_at_arming_ages_its_grace_from_armed_since(self):
        # #1232: the watchdog records no observed_at for a head it found at arming.
        import time
        for armed, kind in ((time.time() - ready.MISSING_GRACE_S - 1, ready.FAILURE),
                            (time.time() - 60, ready.PENDING), (None, ready.PENDING),
                            (True, ready.PENDING)):
            with self.subTest(armed=armed):
                self.st.watch_save({"armed_since": armed,
                                    "heads": {"7": {"sha": HEAD, "observed_at": None}}})
                self.assertEqual(self.kind_of("never reported",
                                              ci_state=ci.CIState(passed=["lint"])), kind)

    def test_the_grace_runs_from_the_first_sighting_and_ignores_bad_clocks(self):
        # #1236: a draft opened before arming and marked ready later is new to the loop then;
        # #1235: a corrupt or future clock never ends the grace early.
        import time
        now, old = time.time(), time.time() - ready.MISSING_GRACE_S - 1
        for entry, armed, kind in (
                ({"first_seen_at": now - 60}, old, ready.PENDING),         # just seen: starting
                ({"first_seen_at": old}, now - 60, ready.FAILURE),
                ({"first_seen_at": now + 3600}, old, ready.FAILURE),       # bad: falls back
                ({"observed_at": float("inf"), "first_seen_at": now - 60}, old, ready.PENDING),
                ({}, now + 3600, ready.PENDING), ({}, float("nan"), ready.PENDING),
                ({}, -5, ready.PENDING)):
            with self.subTest(entry=entry, armed=armed):
                self.st.watch_save({"armed_since": armed, "heads": {"7": {
                    "sha": HEAD, "observed_at": None, **entry}}})
                self.assertEqual(self.kind_of("never reported",
                                              ci_state=ci.CIState(passed=["lint"])), kind)

    def test_the_grace_reads_the_watch_record_once(self):
        # #1231
        with mock.patch.object(self.st, "watch", wraps=self.st.watch) as watch:
            ready._past_start_grace(self.st, 7, HEAD)
        self.assertEqual(watch.call_count, 1)

    def test_a_conflict_fails_and_githubs_other_verdicts_are_set_apart(self):
        self.assertEqual(self.kind_of("conflicts", detail={**CLEAN, "mergeable": False,
                                                           "mergeable_state": "dirty"}),
                         ready.FAILURE)
        self.assertEqual(self.kind_of("GitHub reports blocked",
                                      detail={**CLEAN, "mergeable_state": "blocked"}), ready.GITHUB)
        # Shadow review of #1225: only blocked is GitHub reflecting the check back.
        self.assertEqual(self.kind_of("GitHub reports behind",
                                      detail={**CLEAN, "mergeable_state": "behind"}), ready.FAILURE)
        for mstate in ("unknown", None):
            with self.subTest(mstate=mstate):
                self.assertEqual(self.kind_of("GitHub reports", detail={**CLEAN,
                                                                        "mergeable_state": mstate}),
                                 ready.PENDING)

    def test_holds_and_failures_need_a_person(self):
        self.st.human_hold_set(7, HEAD, "touches human_paths")
        self.assertEqual(self.kind_of("waiting for a person"), ready.FAILURE)

    def test_a_stale_approval_is_a_failure(self):
        self.st.watch_save({"stale_approvals": {"7": {"head": HEAD, "why": "tests is red"}}})
        self.assertEqual(self.kind_of("stale"), ready.FAILURE)

    def test_an_escalation_waits_for_its_ruling_then_the_operator_decides(self):
        self.st.breach.parent.mkdir(parents=True, exist_ok=True)
        state_mod._atomic_write(self.st.breach, {"acme/widgets#7": {
            "pr": 7, "head": HEAD, "rounds": 3, "cap": 3, "reason": "r", "at": "now",
            "status": "awaiting-adjudication"}})
        at_cap = spent_cap() + [review("APPROVED")]        # the cap is still spent (#1468)
        with mock.patch.object(explain, "_ruled", return_value=None):
            # No adjudicator route: no ruling ever comes, so a person decides (shadow, #1225).
            self.assertEqual(self.kind_of("no adjudicator route: a person decides",
                                          reviews=at_cap), ready.FAILURE)
            self.loop["adjudicator"] = {"route": "w-breach"}
            self.assertEqual(self.kind_of("escalated: parked awaiting adjudication",
                                          reviews=at_cap), ready.PENDING)
        with mock.patch.object(explain, "_ruled", return_value="REJECT"):
            # #1245: once ruled, the reason names the ruling, never "awaiting" (live trial #18).
            self.assertEqual(self.kind_of("the adjudicator ruled REJECT at head aaaaaaa",
                                          reviews=at_cap), ready.FAILURE)
            self.assertFalse(any("awaiting" in text for _, text in self.kinds(reviews=at_cap)))

    def test_a_cap_marker_the_live_count_no_longer_reaches_does_not_hold(self):
        # #1468: a dismissed verdict or a raised cap ends a parked cap marker (gate.breach_holds),
        # as in the watchdog and explain. A cap still spent, unreadable reviews and an operator's
        # escalation keep holding.
        self.st.breach.parent.mkdir(parents=True, exist_ok=True)
        marker = {"pr": 7, "head": HEAD, "rounds": 3, "cap": 3, "reason": "r", "at": "now"}
        spent = spent_cap()
        for status in ("awaiting-adjudication", "adjudicating"):
            with self.subTest(status=status), \
                    mock.patch.object(explain, "_ruled", return_value=None):
                state_mod._atomic_write(self.st.breach, {"acme/widgets#7": {**marker,
                                                                            "status": status}})
                self.assertEqual(self.kinds(), [])          # approved at 0 of 3: expired
                self.loop["cap"] = 4                         # a raised cap ends it too
                self.assertEqual(self.kinds(reviews=spent + [review("APPROVED")]), [])
                self.loop["cap"] = 3
                self.assertEqual(self.kind_of("no adjudicator route",
                                              reviews=spent + [review("APPROVED")]), ready.FAILURE)
                unread = ready.assess_kinds(self.loop, self.st, self.pr, None,
                                            ci.CIState(passed=["tests"]), CLEAN)
                self.assertIn((ready.FAILURE, "escalated, and this loop has no adjudicator "
                                              "route: a person decides"), unread)
                state_mod._atomic_write(self.st.breach, {"acme/widgets#7": {
                    **marker, "status": status, "escalated": {"by": "op"}}})
                self.assertEqual(self.kind_of("no adjudicator route"), ready.FAILURE)

    def test_the_shadow_states_kind_is_carried(self):
        for kind in (ready.PENDING, ready.FAILURE):
            with self.subTest(kind=kind), \
                    mock.patch.object(gate.shadows, "shadow_state",
                                      return_value=(kind, "held", "")):
                self.assertEqual(self.kind_of("shadow review: held"), kind)

    def test_a_draft_is_pending_and_a_stranger_is_outside(self):
        self.assertEqual(self.kind_of("draft PR", draft=True,
                                      detail={**CLEAN, "draft": True}), ready.PENDING)
        self.assertEqual(self.kind_of("not one of this loop", user={"login": "stranger"}),
                         ready.OUTSIDE)


class Stacked(KindsBase):
    """Shadow review of #1225: build's own reasons reach the check (``build_kinds``)."""

    def test_a_stacked_pr_on_a_parent_that_is_not_ready_is_pending(self):
        parent = {**self.pr, "number": 1, "head": {"sha": "b" * 40, "ref": "b1"}}
        child = {**self.pr, "number": 2, "base": {"ref": "b1"}, "head": {"sha": HEAD, "ref": "b2"}}
        reads = {1: {"reviews": [], "ci": ci.CIState(passed=["tests"]),
                     "detail": {**CLEAN, "number": 1, "head": {"sha": "b" * 40}}, "files": ["a"]},
                 2: {"reviews": [{**review("APPROVED")}], "ci": ci.CIState(passed=["tests"]),
                     "detail": {**CLEAN, "number": 2, "base": {"ref": "b1"}}, "files": ["b"]}}
        out, kinds = ready.build_kinds(self.loop, self.st, [parent, child], reads)
        self.assertEqual(out, [])
        self.assertIn((ready.PENDING, "stacked on #1, which is not ready"), kinds[2])
        self.assertEqual(merge_check.decide(kinds[2])[0], merge_check.PENDING)
        _ready, excluded = ready.build(self.loop, self.st, [parent, child], reads)
        self.assertEqual({e["number"]: e["why"] for e in excluded}[2],
                         ["stacked on #1, which is not ready"])

    def test_a_stacked_pr_on_a_gone_base_needs_a_person(self):
        """#1228: a base that is no open PR's branch (its parent merged or closed) never clears
        on its own, so the merge check fails instead of waiting."""
        child = {**self.pr, "number": 2, "base": {"ref": "gone"}, "head": {"sha": HEAD, "ref": "b2"}}
        reads = {2: {"reviews": [review("APPROVED")], "ci": ci.CIState(passed=["tests"]),
                     "detail": {**CLEAN, "number": 2, "base": {"ref": "gone"}}, "files": ["b"]}}
        out, kinds = ready.build_kinds(self.loop, self.st, [child], reads)
        self.assertEqual(out, [])
        self.assertEqual(kinds[2], [(ready.FAILURE, "stacked on gone, which is not an open PR "
                                                    "branch: base unverified")])
        self.assertEqual(merge_check.decide(kinds[2])[0], merge_check.FAILURE)


class OnePR(KindsBase):
    """#1645: a refresh for one PR reads that PR (and any PR it is stacked on), not every open one."""

    def collect(self, prs, only):
        read = []
        def reads(_loop, listed):
            read.extend(p["number"] for p in listed)
            return {p["number"]: {"reviews": [review("APPROVED")],
                                  "ci": ci.CIState(passed=["tests"]),
                                  "detail": {**CLEAN, "number": p["number"]}, "files": ["a"]}
                    for p in listed}
        with mock.patch.object(ready.gh, "open_prs_read", return_value=(prs, "")), \
                mock.patch.object(ready, "_reads", side_effect=reads):
            listed, kinds, error = ready.collect_kinds(self.loop, self.st, only)
        return listed, kinds, error, read

    def open_pr(self, number, base="main"):
        return {**self.pr, "number": number, "base": {"ref": base},
                "head": {"sha": f"{number}" * 40, "ref": f"b{number}"}}

    def test_only_reads_that_pr_and_still_lists_them_all(self):
        prs = [self.open_pr(5), self.open_pr(6), self.open_pr(7)]
        listed, kinds, error, read = self.collect(prs, {7})
        self.assertEqual((read, list(kinds), error), ([7], [7], ""))
        self.assertEqual([p["number"] for p in listed], [5, 6, 7])   # the prune needs them all

    def test_a_stacked_pr_reads_its_parents_too(self):
        prs = [self.open_pr(5), self.open_pr(1), self.open_pr(2, base="b1"), self.open_pr(3, base="b2")]
        _listed, kinds, _error, read = self.collect(prs, {3})
        self.assertEqual(sorted(read), [1, 2, 3])
        self.assertEqual(merge_check.decide(kinds[3])[0], merge_check.decide(kinds[1])[0])

    def test_a_refresh_for_one_pr_reads_only_that_pr_from_github(self):
        # #1652 review, F1: through refresh itself, down to the four GitHub/CI readers.
        prs = [self.open_pr(5), self.open_pr(6), self.open_pr(7)]
        calls = []
        def number_of(path):
            return int(path.rstrip("/").split("/pulls/")[1].split("/")[0].split("?")[0])
        def reviews(_loop, number, *_a, **_k):
            calls.append(("reviews", number))
            return [review("APPROVED")], ""
        def fetch(_loop, path, *_a, **_k):
            calls.append(("pr", number_of(path)))
            return {**CLEAN, "number": number_of(path)}, ""
        def files(_loop, number, *_a, **_k):
            calls.append(("files", number))
            return [{"filename": "a"}], ""
        def ci_read(_loop, head, *_a, **_k):
            calls.append(("ci", head))
            return ci.CIState(passed=["tests"])
        self.loop = {**self.loop, "merge_check": "on"}
        with mock.patch.object(ready.gh, "open_prs_read", return_value=(prs, "")), \
                mock.patch.object(ready.gh, "reviews_read", side_effect=reviews), \
                mock.patch.object(ready.gh, "fetch", side_effect=fetch), \
                mock.patch.object(ready.gh, "pr_files_read", side_effect=files), \
                mock.patch.object(ready.ci, "read", side_effect=ci_read), \
                mock.patch.object(merge_check, "post", return_value=(None, "")):
            merge_check.refresh(self.loop, self.st, only={7})
        self.assertEqual(sorted(calls, key=str), sorted(
            [("reviews", 7), ("pr", 7), ("files", 7), ("ci", "7" * 40)], key=str))

    def test_without_only_every_open_pr_is_read(self):
        prs = [self.open_pr(5), self.open_pr(6), self.open_pr(7)]
        self.assertEqual(sorted(self.collect(prs, None)[3]), [5, 6, 7])


class ShadowKinds(__import__("test_shadow_escalate_ruling").Base):
    """Shadow review of #1225 (F1): ``gate.shadows.shadow_state``'s kinds on a real run ledger."""

    def state(self):
        import test_fixer_gating as fg
        return gate.shadows.shadow_state(self.loop, 7, fg.HEAD, db=self.db,
                                         marker=self.st.breach_get(7))

    def test_a_shadow_hold_not_escalated_is_a_failure(self):
        self.shadow("REQUEST_CHANGES")
        self.assertEqual(self.state()[0], "failure")

    def test_escalated_and_waiting_is_pending_and_a_ruling_against_it_is_a_failure(self):
        self.shadow("REQUEST_CHANGES")
        self.mark_escalated()
        self.assertEqual(self.state()[0], "pending")
        self.ruled("REJECT")
        self.assertEqual(self.state()[0], "failure")

    def test_an_accept_or_an_approving_shadow_holds_nothing(self):
        self.shadow("REQUEST_CHANGES")
        self.mark_escalated()
        self.ruled("ACCEPT")
        self.assertEqual(self.state()[:2], ("", ""))

    def test_a_shadow_still_running_is_pending(self):
        import sqlite3
        import time
        from contextlib import closing
        import test_fixer_gating as fg
        self.shadow("APPROVE")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('later','dl',?,7,?,'shadow','running',0,'tl',?,?)",
                        (fg.REPO, fg.HEAD, time.time() + 100, time.time() + 100))
        self.assertEqual(self.state()[0], "pending")


class RulingLinked(__import__("test_shadow_escalate_ruling").Base):
    """#2889 on a real run ledger: ``ready``'s reason for a ruled escalation, as ``refresh`` posts
    it in a check run and in a commit status, links the ruling's PR comment only when it was
    posted; on a shadow escalation, only that of the ruling answering the newest shadow review."""

    def setUp(self):
        super().setUp()
        for patch in (mock.patch.object(ready.gate_failures, "open_for", return_value=[]),
                      mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", ""))):
            patch.start()
            self.addCleanup(patch.stop)

    def ruling(self, comment, cid=None, shadow_run=None):
        """A REJECT ruling at the head, newer than every row before it."""
        import time
        self.n += 1
        now = time.time() + self.n
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,shadow_run,comment,comment_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"r{self.n}", "owner/one", 7, HEAD, "breach:1", "REJECT", "because", now,
                         now, shadow_run, comment, cid))

    def posted(self):
        """``(check run summary, commit status body)`` that ``refresh`` writes for PR 7."""
        import test_fixer_gating as fg
        import test_shadow_escalate_ruling as ser
        pr = {**fg.LIVE, "mergeable": True, "mergeable_state": "clean"}
        kinds = ready.assess_kinds(self.loop, self.st, pr, ser.APPROVED,
                                   ci.CIState(passed=["tests"]), pr)
        app = {"reviewer_seat": "r[bot]", "apps": {"r[bot]": {"app_id": 1, "key_file": "/k"}},
               "seats": {"reviewer": {"login": "r[bot]"}}}
        pat = {"reviewer_seat": "rev", "apps": {}, "tokens": {"rev": "/t"}, "merge_check": "on",
               "seats": {"reviewer": {"login": "rev"}}}
        bodies = []
        for mode in (app, pat):
            self.st.kv_set(self.st.dir / merge_check.FILE, {})
            with mock.patch.object(gh, "api", side_effect=lambda *a, body=None, **k: bodies.append(
                    body) or {"id": 55, "context": "diaktoros/review"}), \
                    mock.patch.object(protection, "read",
                                      return_value=protection.Protection(sources=[1])), \
                    mock.patch.object(ready, "collect_kinds", return_value=([pr], {7: kinds}, "")):
                self.assertEqual(merge_check.refresh({**self.loop, **mode}, self.st), 1)
        [run, status] = bodies
        self.assertEqual(status["description"], "Not mergeable: escalated: the adjudicator ruled "
                         "REJECT at head aaaaaaa; a person decides (merge, close, or push a new "
                         "head)")       # the words, not cut for the link
        return run["output"]["summary"], status

    def test_a_ruled_head_links_the_rulings_comment_only_when_it_was_posted(self):
        self.mark_escalated(by="operator")
        self.ruling("posted", 991)
        summary, status = self.posted()
        link = "https://github.com/owner/one/pull/7#issuecomment-991"
        self.assertIn(f"a person decides (merge, close, or push a new head); the ruling: {link}",
                      summary)
        self.assertEqual(status.get("target_url"), link)
        for comment, cid in (("denied", None), ("uncertain", 994), ("none", None)):
            with self.subTest(comment):
                self.ruling(comment, cid)                       # the newest ruling: not posted
                summary, status = self.posted()
                self.assertNotIn("issuecomment", summary)
                self.assertNotIn("target_url", status)

    def test_a_shadow_escalation_links_the_ruling_that_answers_its_newest_review(self):
        # The newest ruling at the head answers an earlier shadow review; ``ready`` names the one
        # answering the newest (#1144), so the link must be that ruling's comment too.
        self.mark_escalated()
        self.shadow("REQUEST_CHANGES")
        self.ruling("posted", 991, shadow_run=f"s{self.n}")
        self.ruling("posted", 992, shadow_run="s-earlier")
        summary, status = self.posted()
        link = "https://github.com/owner/one/pull/7#issuecomment-991"
        self.assertIn(f"; the ruling: {link}", summary)
        self.assertEqual(status.get("target_url"), link)


class RulingComment(unittest.TestCase):
    """``views.ruling_comment_id`` on a real run ledger (#2889)."""

    def test_only_a_posted_comment_of_that_ruling_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(pathlib.Path(tmp) / "runs.sqlite")
            self.assertIsNone(views.ruling_comment_id(db, "acme/widgets", 7, HEAD))   # no ledger
            Supervisor(db)
            with closing(sqlite3.connect(db)) as con, con:
                for run, created, comment, cid in (("r1", 10.0, "posted", 991),
                                                   ("r2", 20.0, "denied", None),
                                                   ("r3", 5.0, "posted", 993),
                                                   ("r4", 30.0, "uncertain", 994)):
                    con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,"
                                "created,updated,comment,comment_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                (run, "acme/widgets", 7, HEAD, "breach:3", "REJECT", "b", created,
                                 created, comment, cid))
            read = views.ruling_comment_id
            self.assertIsNone(read(db, "acme/widgets", 7, HEAD))        # the newest: not posted
            self.assertIsNone(read(db, "acme/widgets", 7, HEAD, 20.0))  # refused
            self.assertEqual(read(db, "acme/widgets", 7, HEAD, 10.0), 991)
            self.assertIsNone(read(db, "acme/widgets", 8, HEAD, 10.0))
            self.assertIsNone(read(db, "acme/widgets", 7, "b" * 40, 10.0))


class Decide(unittest.TestCase):
    def test_nothing_against_the_head_is_success(self):
        self.assertEqual(merge_check.decide([])[0], merge_check.SUCCESS)

    def test_githubs_blocked_alone_never_holds_the_check(self):
        # With the check required, GitHub says blocked *because* the check is not green yet.
        state, _ = merge_check.decide([(ready.GITHUB, "not mergeable: GitHub reports blocked")])
        self.assertEqual(state, merge_check.SUCCESS)

    def test_githubs_blocked_waits_when_the_check_is_not_required(self):
        # #1227: then blocked is another rule (required reviews, another check), as ready says.
        state, summary = merge_check.decide(
            [(ready.GITHUB, "not mergeable: GitHub reports blocked")], required=False)
        self.assertEqual(state, merge_check.PENDING)
        self.assertIn("GitHub reports blocked", summary)
        state, _ = merge_check.decide([(ready.GITHUB, "blocked"), (ready.FAILURE, "red CI")],
                                      required=False)
        self.assertEqual(state, merge_check.FAILURE)

    def test_any_failure_fails_and_lists_the_rest_as_waiting(self):
        state, summary = merge_check.decide([(ready.PENDING, "CI unreadable"),
                                             (ready.FAILURE, "not approved at head aaaaaaa")])
        self.assertEqual(state, merge_check.FAILURE)
        self.assertLess(summary.index("not approved"), summary.index("(waiting) CI unreadable"))

    def test_only_pending_reasons_are_pending(self):
        state, summary = merge_check.decide([(ready.PENDING, "draft PR"),
                                             (ready.GITHUB, "GitHub reports unknown")])
        self.assertEqual(state, merge_check.PENDING)
        self.assertIn("draft PR", summary)
        self.assertNotIn("GitHub reports", summary)

    def test_a_stranger_gets_no_check(self):
        self.assertIsNone(merge_check.decide([(ready.OUTSIDE, "author x is not one")])[0])

    def test_titles(self):
        self.assertEqual(merge_check.title(merge_check.FAILURE), "Not mergeable")


class SelfExclusion(unittest.TestCase):
    """The loop's CI reader never counts its own check (it would gate on itself)."""

    def test_the_merge_check_is_skipped_as_a_check_run_and_as_a_status(self):
        def api(loop, path, login=None, **kw):
            if "/check-runs" in path:
                return {"total_count": 2, "check_runs": [
                    {"id": 1, "name": "tests", "status": "completed", "conclusion": "success"},
                    {"id": 2, "name": ci.MERGE_CHECK, "status": "completed",
                     "conclusion": "failure"}]}
            if path.split("?")[0].endswith("/status"):
                return {"state": "failure", "total_count": 1, "statuses": [
                    {"context": ci.MERGE_CHECK, "state": "failure"}]}
            raise AssertionError(path)
        loop = {"repo": "acme/widgets", "read_token": "rev"}
        with mock.patch.object(gh, "api", side_effect=api):
            state = ci.read(loop, HEAD)
        self.assertEqual((state.passed, state.failed, state.pending), (["tests"], [], []))
        self.assertTrue(ci.gating(state, ["tests"]).green)


class Accessor(unittest.TestCase):
    def test_auto_follows_the_reviewer_identity_and_on_off_override_it(self):
        from diaktoros import config
        pat = {"reviewer_seat": "rev", "tokens": {"rev": "/t"}}
        app = {"reviewer_seat": "r[bot]", "apps": {"r[bot]": {"app_id": 1, "key_file": "/k"}}}
        for loop, mode, on in ((pat, None, False), (pat, "auto", False), (pat, "on", True),
                               (app, None, True), (app, "auto", True), (app, "off", False),
                               (pat, "off", False)):
            with self.subTest(loop=loop["reviewer_seat"], mode=mode):
                self.assertIs(config.merge_check_on({**loop, "merge_check": mode}), on)


class Posting(unittest.TestCase):
    """``post`` and ``refresh`` against a faked ``gh.api`` and ``ready.collect_kinds``."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.loop = {"id": "w", "repo": "acme/widgets", "reviewer_seat": "r[bot]",
                     "apps": {"r[bot]": {"app_id": 1, "key_file": "/k"}},
                     "seats": {"reviewer": {"login": "r[bot]"}},
                     "state_dir": str(pathlib.Path(tmp.name) / "state")}
        self.st = state_mod.state_for(self.loop)
        self.calls, self.write_fails = [], False
        self.prs = [{"number": 7, "head": {"sha": HEAD}}]
        self.kinds = {7: [(ready.PENDING, "review not yet posted")]}

        def api(loop, path, method="GET", body=None, login=None):
            self.calls.append((path, method, body, login))
            if self.write_fails:
                return None
            if "/check-runs" in path:
                return {"id": int(path.rsplit("/", 1)[1]) if method == "PATCH" else 55}
            return {"context": body["context"]}
        for patch in (mock.patch.object(gh, "api", side_effect=api),
                      mock.patch.object(gh, "last_error", return_value="HTTP 403"),
                      # #1227: the base requires the check unless a test says otherwise.
                      mock.patch.object(protection, "read",
                                        return_value=protection.Protection(sources=[1])),
                      mock.patch.object(ready, "collect_kinds",
                                        side_effect=lambda *a: (self.prs, self.kinds, ""))):
            patch.start()
            self.addCleanup(patch.stop)

    def refresh(self, **kw):
        return merge_check.refresh(self.loop, self.st, **kw)

    def memory(self):
        return self.st._load(self.st.dir / merge_check.FILE, {})

    def test_an_app_reviewer_posts_a_check_run_then_updates_it(self):
        self.assertEqual(self.refresh(), 1)
        [(path, method, body, login)] = self.calls
        self.assertEqual((path, method, login), ("/repos/acme/widgets/check-runs", "POST", "r[bot]"))
        self.assertEqual((body["name"], body["head_sha"], body["status"]),
                         ("diaktoros/review", HEAD, "in_progress"))
        self.assertNotIn("conclusion", body)
        self.assertEqual(self.memory()["7"]["run_id"], 55)
        self.kinds = {7: []}
        self.assertEqual(self.refresh(), 1)
        path, method, body, _ = self.calls[1]
        self.assertEqual((path, method), ("/repos/acme/widgets/check-runs/55", "PATCH"))
        self.assertEqual((body["status"], body["conclusion"], body["output"]["title"]),
                         ("completed", "success", "Ready to merge"))
        self.assertNotIn("head_sha", body)
        self.assertEqual(len(self.calls), 2)          # updated, not duplicated

    def test_a_new_head_gets_a_new_check_run(self):
        self.refresh()
        self.prs = [{"number": 7, "head": {"sha": "b" * 40}}]
        self.refresh()
        self.assertEqual([c[:2] for c in self.calls],
                         [("/repos/acme/widgets/check-runs", "POST")] * 2)
        self.assertEqual(self.calls[1][2]["head_sha"], "b" * 40)

    def test_a_failed_update_is_retried_and_only_a_vanished_run_is_replaced(self):
        # #1230: a PATCH that fails for any reason but 404 must not leave a second run on the head.
        self.refresh()
        self.kinds = {7: []}
        self.write_fails = True
        logged = []
        self.assertEqual(self.refresh(log=logged.append), 0)
        self.assertEqual([c[1] for c in self.calls], ["POST", "PATCH"])   # no second POST
        self.assertEqual(self.memory()["7"]["state"], "pending")         # not recorded: retried
        gh.last_error.return_value = "HTTP 404 Not Found"
        self.assertEqual(self.refresh(), 0)                             # still failing: the POST too
        self.assertEqual([c[1] for c in self.calls], ["POST", "PATCH", "PATCH", "POST"])
        self.write_fails = False
        self.calls.clear()
        with mock.patch.object(gh, "api", side_effect=lambda loop, path, method="GET", body=None,
                               login=None: self.calls.append((path, method)) or (
                                   None if method == "PATCH" else {"id": 56})):
            self.assertEqual(self.refresh(), 1)                         # the run is gone: a new one
        self.assertEqual([c[1] for c in self.calls], ["PATCH", "POST"])
        self.assertEqual(self.memory()["7"]["run_id"], 56)

    def test_an_unchanged_state_is_not_rewritten(self):
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(len(self.calls), 1)
        self.kinds = {7: [(ready.PENDING, "review not yet posted"), (ready.GITHUB, "blocked")]}
        self.assertEqual(self.refresh(), 0)           # GitHub's blocked does not count

    def base(self, sources=(), unread=()):
        found = protection.Protection(sources=list(sources), unread=list(unread))
        return mock.patch.object(protection, "read", return_value=found)

    def test_blocked_on_a_base_that_does_not_require_the_check_keeps_it_pending(self):
        # #1227: the refresh reads the base; blocked there is another rule, so no green check.
        self.loop["base"] = "main"
        self.prs = [{"number": 7, "head": {"sha": HEAD}, "base": {"ref": "main"}}]
        self.kinds = {7: [(ready.GITHUB, "not mergeable: GitHub reports blocked")]}
        with self.base() as read:
            self.assertEqual(self.refresh(), 1)
        read.assert_called_once()
        self.assertEqual(self.memory()["7"]["state"], "pending")
        self.assertIn("GitHub reports blocked", self.calls[0][2]["output"]["summary"])

    def test_blocked_on_a_base_that_requires_the_check_or_is_unread_is_left_out(self):
        self.kinds = {7: [(ready.GITHUB, "not mergeable: GitHub reports blocked")]}
        for found in ({"sources": [1]}, {"unread": ["classic branch protection (HTTP 403)"]}):
            with self.subTest(found), self.base(**found):
                self.st.kv_set(self.st.dir / merge_check.FILE, {})
                self.assertEqual(self.refresh(), 1)
                self.assertEqual(self.memory()["7"]["state"], "success")

    def test_the_base_is_not_read_when_no_pr_is_blocked(self):
        with self.base() as read:
            self.assertEqual(self.refresh(), 1)
        read.assert_not_called()

    def stacked(self, requiring: set[str]):
        """A blocked child #8 targeting ``parent`` beside #7 on ``main``; ``protection.read``
        answers per requested branch, requiring the check on the branches in ``requiring``."""
        self.loop["base"] = "main"
        self.prs = [{"number": 7, "head": {"sha": HEAD, "ref": "parent"}, "base": {"ref": "main"}},
                    {"number": 8, "head": {"sha": "c" * 40}, "base": {"ref": "parent"}}]
        self.kinds = {7: [], 8: [(ready.GITHUB, "not mergeable: GitHub reports blocked")]}
        return mock.patch.object(protection, "read", side_effect=lambda loop, login=None:
                                 protection.Protection(
                                     sources=[1] if loop["base"] in requiring else []))

    def test_a_stacked_prs_blocked_is_judged_by_its_parent_branch_that_requires_the_check(self):
        # Vex F1 on #1947: main optional, parent requires it -> counting blocked would deadlock.
        with self.stacked({"parent"}) as read:
            self.assertEqual(self.refresh(), 2)
        self.assertEqual([c.args[0]["base"] for c in read.call_args_list], ["parent"])
        self.assertEqual(self.memory()["8"]["state"], "success")

    def test_a_stacked_prs_blocked_is_judged_by_its_parent_branch_that_does_not_require_it(self):
        # Vex F1 on #1947: main requires it, parent does not -> blocked is another rule: a wait.
        with self.stacked({"main"}) as read:
            self.assertEqual(self.refresh(), 2)
        self.assertEqual([c.args[0]["base"] for c in read.call_args_list], ["parent"])
        self.assertEqual(self.memory()["8"]["state"], "pending")
        self.assertEqual(self.memory()["7"]["state"], "success")

    def test_each_blocked_base_is_read_once_and_an_unread_parent_is_taken_as_requiring(self):
        self.loop["base"] = "main"
        self.prs = [{"number": n, "head": {"sha": c * 40}, "base": {"ref": b}}
                    for n, c, b in ((7, "a", "main"), (8, "c", "parent"), (9, "d", "parent"))]
        self.kinds = {n: [(ready.GITHUB, "blocked")] for n in (7, 8, 9)}
        found = {"main": protection.Protection(),
                 "parent": protection.Protection(unread=["classic branch protection (HTTP 403)"])}
        with mock.patch.object(protection, "read",
                               side_effect=lambda loop, login=None: found[loop["base"]]) as read:
            self.assertEqual(self.refresh(), 3)
        self.assertEqual(sorted(c.args[0]["base"] for c in read.call_args_list), ["main", "parent"])
        self.assertEqual({n: self.memory()[n]["state"] for n in ("7", "8", "9")},
                         {"7": "pending", "8": "success", "9": "success"})

    def test_a_blocked_pr_with_no_readable_base_ref_is_taken_as_requiring_the_check(self):
        # Vex F1 round 2 on #1947: main is optional, but a PR whose base ref is missing or
        # malformed may target a branch that requires the check; it is never judged by main.
        self.loop["base"] = "main"
        self.kinds = {7: [(ready.GITHUB, "not mergeable: GitHub reports blocked")]}
        for base in (None, {}, {"ref": ""}, {"ref": None}, {"ref": 5}, "main"):
            with self.subTest(base=base), self.base() as read:
                self.st.kv_set(self.st.dir / merge_check.FILE, {})
                self.prs = [{**CLEAN, "head": {"sha": HEAD}, "base": base}]
                self.assertEqual(self.refresh(), 1)
                read.assert_not_called()
                self.assertEqual(self.memory()["7"]["state"], "success")

    def test_a_pat_loop_that_opted_in_posts_a_commit_status(self):
        self.loop.update(reviewer_seat="rev", apps={}, tokens={"rev": "/t"}, merge_check="on",
                         seats={"reviewer": {"login": "rev"}})
        self.kinds = {7: [(ready.FAILURE, "changes requested at this head " + "x" * 300)]}
        self.assertEqual(self.refresh(), 1)
        [(path, method, body, login)] = self.calls
        self.assertEqual((path, method, login), (f"/repos/acme/widgets/statuses/{HEAD}", "POST", "rev"))
        self.assertEqual((body["state"], body["context"]), ("failure", "diaktoros/review"))
        self.assertTrue(body["description"].startswith(
            "Not mergeable: changes requested at this head xxx"), body["description"])
        self.assertLessEqual(len(body["description"]), merge_check.STATUS_DESCRIPTION_MAX)
        self.assertNotIn("run_id", self.memory()["7"])

    def test_off_reads_and_writes_nothing(self):
        for loop in ({**self.loop, "merge_check": "off"},
                     {**self.loop, "reviewer_seat": "rev", "apps": {}, "tokens": {"rev": "/t"}}):
            with self.subTest(loop.get("merge_check")):
                self.assertEqual(merge_check.refresh(loop, self.st), 0)
        ready.collect_kinds.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_a_pr_outside_the_loop_gets_no_check(self):
        self.kinds = {7: [(ready.OUTSIDE, "not opened by the loop's fixer")]}
        self.assertEqual(self.refresh(), 0)
        self.assertEqual(self.calls, [])

    def test_an_unreadable_listing_writes_nothing(self):
        ready.collect_kinds.side_effect = lambda *a: ([], {}, "open PRs unreadable")
        logged = []
        self.assertEqual(self.refresh(log=logged.append), 0)
        self.assertEqual(self.calls, [])
        self.assertIn("open PRs unreadable", logged[0])

    def test_a_failed_write_is_not_recorded_and_is_retried(self):
        self.write_fails = True
        logged = []
        self.assertEqual(self.refresh(log=logged.append), 0)
        self.assertEqual(self.memory(), {})
        self.assertIn("HTTP 403", logged[0])
        self.write_fails = False
        self.assertEqual(self.refresh(), 1)

    def test_only_limits_the_prs_and_closed_prs_are_pruned(self):
        self.prs.append({"number": 8, "head": {"sha": "c" * 40}})
        self.kinds[8] = []
        self.assertEqual(self.refresh(only={8}), 1)
        self.assertEqual(list(self.memory()), ["8"])
        self.assertEqual(ready.collect_kinds.call_args.args[2], {8})   # #1645: read just #8
        self.prs = [{"number": 7, "head": {"sha": HEAD}}]
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(list(self.memory()), ["7"])

    def test_mark_pending_posts_once_per_head_and_refresh_updates_the_same_run(self):
        # #1242 (live trial): a new PR showed no check until the first refresh.
        self.assertTrue(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "review queued"))
        [(path, method, body, _)] = self.calls
        self.assertEqual((path, method, body["status"]), ("/repos/acme/widgets/check-runs",
                                                          "POST", "in_progress"))
        self.assertIn("review queued", body["output"]["summary"])
        self.assertNotIn("nothing needs a change", body["output"]["summary"])   # shadow, #1249
        self.assertFalse(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "again"))
        self.assertEqual(len(self.calls), 1)                          # once per head
        self.kinds = {7: []}
        self.refresh()
        self.assertEqual(self.calls[1][:2], ("/repos/acme/widgets/check-runs/55", "PATCH"))

    def test_mark_pending_is_off_with_the_check_and_records_no_failed_write(self):
        self.assertFalse(merge_check.mark_pending({**self.loop, "merge_check": "off"}, self.st,
                                                  7, HEAD, "x"))
        self.assertEqual(self.calls, [])
        self.write_fails = True
        self.assertFalse(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "x"))
        self.assertEqual(self.memory(), {})
        for error in (RuntimeError("boom"), gh.GateBudgetExceeded("budget spent")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(merge_check, "post", side_effect=error):
                self.assertFalse(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "x"))

    def test_a_spent_gate_budget_in_the_pending_mark_still_ends_the_gate_accepted(self):
        # Shadow review of #1249: GateBudgetExceeded is a BaseException, so it escaped the gate
        # after the turn was armed, as a gate failure with no recorded decision.
        from diaktoros import util
        st, recorded = mock.Mock(), []
        st.queue_items.return_value = {}
        with mock.patch.object(gate, "enqueue_isolated", return_value="enqueued"), \
                mock.patch.object(merge_check, "post",
                                  side_effect=gh.GateBudgetExceeded("budget spent")), \
                mock.patch.object(util, "_DECISION_RECORDER",
                                  lambda reason, decision: recorded.append((decision, reason))), \
                mock.patch("sys.stdout", new_callable=__import__("io").StringIO), \
                self.assertRaises(SystemExit) as caught:
            gate.block_pr_agent(self.loop, self.st, "reviewer", 7, HEAD)
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(recorded, [("accepted", "reviewer turn enqueued")])

    def test_the_gate_marks_pending_only_for_a_scheduled_review(self):
        st = mock.Mock()
        st.queue_items.return_value = {}
        for seat, outcome, called in (("reviewer", "enqueued", True),
                                      ("reviewer", "duplicate succeeded", False),
                                      ("fixer", "enqueued", False)):
            with self.subTest(seat=seat, outcome=outcome), \
                    mock.patch.object(gate, "enqueue_isolated", return_value=outcome), \
                    mock.patch.object(merge_check, "mark_pending") as mark, \
                    mock.patch("sys.stdout", new_callable=__import__("io").StringIO), \
                    self.assertRaises(SystemExit):
                loop = {**self.loop, "unattended_fixer_push": True}
                try:
                    gate.block_pr_agent(loop, st, seat, 7, HEAD)
                finally:
                    self.assertEqual(mark.called, called)

    def test_a_gate_mark_during_a_refresh_posts_nothing_and_the_refresh_wins(self):
        # #1251: both used to read "nothing posted for this head" and both POSTed a run, leaving
        # one untracked and in progress. The gate's mark now yields to a refresh in flight.
        marks = []
        real_post = merge_check.post

        def post_while_the_gate_fires(*args, **kwargs):
            marks.append(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "review queued"))
            return real_post(*args, **kwargs)
        with mock.patch.object(merge_check, "post", side_effect=post_while_the_gate_fires):
            self.assertEqual(self.refresh(), 1)
        self.assertEqual(marks, [False])
        self.assertEqual([c[1] for c in self.calls], ["POST"])          # one run, not two
        self.assertEqual(self.memory()["7"]["run_id"], 55)

    def test_a_gate_mark_for_another_pr_during_a_refresh_still_posts(self):
        # #1257: the writer lock was one per loop, so a review armed for #8 while a refresh was
        # posting #7 left #8 without its pending check until the next refresh.
        marked = []
        real_post = merge_check.post

        def post_while_the_gate_fires(loop, number, *args, **kwargs):
            if number == 7:
                with mock.patch.object(gate, "enqueue_isolated", return_value="enqueued"), \
                        mock.patch("sys.stdout", new_callable=__import__("io").StringIO), \
                        self.assertRaises(SystemExit):
                    gate.block_pr_agent(self.loop, self.st, "reviewer", 8, "c" * 40)
                marked.append(merge_check.has_head(self.st, 8, "c" * 40))
            return real_post(loop, number, *args, **kwargs)
        with mock.patch.object(merge_check, "post", side_effect=post_while_the_gate_fires):
            self.assertEqual(self.refresh(), 1)
        self.assertEqual(marked, [True])                     # #8's mark posted mid-refresh
        self.assertEqual(sorted(self.memory()), ["7", "8"])
        self.assertEqual([(c[1], (c[2] or {}).get("head_sha")) for c in self.calls],
                         [("POST", "c" * 40), ("POST", HEAD)])

    def test_the_writer_lock_is_per_pr_and_exclusive_within_one(self):
        with merge_check._writer(self.st, 7, wait=False) as mine:
            self.assertTrue(mine)
            with merge_check._writer(self.st, 7, wait=False) as again:
                self.assertFalse(again)                       # same PR: one writer
            with merge_check._writer(self.st, 8, wait=False) as other:
                self.assertTrue(other)                        # another PR: not held off
        self.assertEqual((self.st.dir / merge_check.LOCK).stat().st_size, 0)   # backup: litter

    def old_writer(self, wait=False):
        """A descriptor locked the way a writer before #1257 locks it: ``flock`` on the whole
        file, exclusive. None when that is held off."""
        import fcntl
        import os
        self.st.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.st.dir / merge_check.LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            os.close(fd)
            return None
        return fd

    def test_a_mark_yields_to_an_old_version_refresh_still_posting(self):
        # Review of #1953: during an upgrade an old refresh holds the whole-file flock while it
        # posts; a new gate's mark for that PR must not create a second run for the head.
        import os
        fd = self.old_writer()
        self.assertIsNotNone(fd)
        try:
            self.assertFalse(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "x"))
            with merge_check._writer(self.st, 8, wait=False) as mine:
                self.assertFalse(mine)                        # any PR: the old lock is per loop
        finally:
            os.close(fd)
        self.assertEqual(self.calls, [])                       # no POST beside the old one
        self.assertTrue(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "x"))

    def test_an_old_version_writer_waits_for_a_refresh_posting(self):
        import os
        held_off = []
        real_post = merge_check.post

        def post_while_an_old_writer_tries(*args, **kwargs):
            held_off.append(self.old_writer() is None)       # held off by the shared flock
            return real_post(*args, **kwargs)
        with mock.patch.object(merge_check, "post", side_effect=post_while_an_old_writer_tries):
            self.assertEqual(self.refresh(), 1)
        self.assertEqual(held_off, [True])
        fd = self.old_writer()
        self.assertIsNotNone(fd)                               # released with the descriptor
        os.close(fd)

    def assert_the_whole_file_fallback(self):
        with merge_check._writer(self.st, 7, wait=False) as mine:
            self.assertTrue(mine)
            with merge_check._writer(self.st, 7, wait=False) as again:
                self.assertFalse(again)                        # same PR: one writer
            with merge_check._writer(self.st, 8, wait=False) as other:
                self.assertFalse(other)                        # documented: any PR yields
            self.assertFalse(merge_check.mark_pending(self.loop, self.st, 8, "c" * 40, "x"))
            self.assertIsNone(self.old_writer())               # an old writer is held off too
        self.assertEqual(self.calls, [])
        with merge_check._writer(self.st, 8, wait=False) as mine:
            self.assertTrue(mine)                              # released on close
        self.assertTrue(merge_check.mark_pending(self.loop, self.st, 8, "c" * 40, "x"))
        self.assertEqual((self.st.dir / merge_check.LOCK).stat().st_size, 0)

    def test_off_linux_the_writer_lock_is_the_whole_file(self):
        with mock.patch.object(merge_check, "_OFD", False), \
                mock.patch.object(merge_check.fcntl, "fcntl",
                                  side_effect=AssertionError("no byte lock off Linux")):
            self.assert_the_whole_file_fallback()

    def test_a_filesystem_without_byte_locks_falls_back_to_the_whole_file(self):
        import errno
        for code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
            with self.subTest(errno=errno.errorcode[code]), \
                    mock.patch.object(merge_check.fcntl, "fcntl",
                                      side_effect=OSError(code, "unsupported")) as byte_lock:
                self.calls.clear()
                self.st.kv_set(self.st.dir / merge_check.FILE, {})
                self.assert_the_whole_file_fallback()
                self.assertTrue(byte_lock.called)

    def test_another_byte_lock_error_is_not_swallowed_as_a_fallback(self):
        import errno
        with mock.patch.object(merge_check.fcntl, "fcntl", side_effect=OSError(errno.EBADF, "x")), \
                self.assertRaises(OSError):
            with merge_check._writer(self.st, 7):
                pass

    def test_the_writer_lock_is_free_again_after_each_writer(self):
        self.assertEqual(self.refresh(), 1)
        self.assertTrue(merge_check.mark_pending(self.loop, self.st, 8, "b" * 40, "review queued"))
        with merge_check._writer(self.st, 9, wait=False) as mine:
            self.assertTrue(mine)
            self.assertFalse(merge_check.mark_pending(self.loop, self.st, 9, "c" * 40, "x"))

    def test_a_mark_made_mid_refresh_survives_its_prune(self):
        # #1258 (shadow review of #1256): the listing predates a PR the gate marks between two
        # PRs' writes; pruning to it dropped the mark, and the next refresh POSTed a second run.
        self.prs.append({"number": 8, "head": {"sha": "c" * 40}})
        self.kinds[8] = []
        real_decide, decided = merge_check.decide, []

        def decide(kinds, *rest):
            decided.append(kinds)
            if len(decided) == 2:         # after PR 7's record, before PR 8 takes the lock
                self.assertTrue(merge_check.mark_pending(self.loop, self.st, 9, "d" * 40, "x"))
            return real_decide(kinds, *rest)
        with mock.patch.object(merge_check, "decide", side_effect=decide):
            self.refresh()
        self.assertEqual(sorted(self.memory()), ["7", "8", "9"])
        run_9 = self.memory()["9"]["run_id"]
        # The next listing shows 9 (8 has closed): its run is updated, never a second one posted.
        self.prs = [{"number": 7, "head": {"sha": HEAD}}, {"number": 9, "head": {"sha": "d" * 40}}]
        self.kinds = {7: [], 9: []}
        self.calls.clear()
        self.refresh()
        self.assertEqual(sorted(self.memory()), ["7", "9"])
        self.assertIn((f"/repos/acme/widgets/check-runs/{run_9}", "PATCH"),
                      [c[:2] for c in self.calls])
        self.assertEqual([c for c in self.calls if c[:2] == ("/repos/acme/widgets/check-runs",
                                                             "POST")], [])

    def test_a_mark_stamped_before_the_listing_by_a_clock_step_survives_its_prune(self):
        # #1260: the clock stepped back between the listing and a mid-refresh mark, so the mark's
        # stamp reads older than the listing; it is kept all the same, and a closed PR's entry
        # that was there before the listing is still pruned.
        self.st._save(self.st.dir / merge_check.FILE, {"10": {"head": "e" * 40, "at": 1.0}})
        self.prs.append({"number": 8, "head": {"sha": "c" * 40}})
        self.kinds[8] = []
        real_decide, decided = merge_check.decide, []

        def decide(kinds, *rest):
            decided.append(kinds)
            if len(decided) == 2:         # after PR 7's record, before PR 8 takes the lock
                with mock.patch("time.time", return_value=1000.0):   # the clock stepped back
                    self.assertTrue(merge_check.mark_pending(self.loop, self.st, 9, "d" * 40, "x"))
            return real_decide(kinds, *rest)
        with mock.patch.object(merge_check, "decide", side_effect=decide):
            self.refresh()
        self.assertEqual(sorted(self.memory()), ["7", "8", "9"])

    def test_a_pat_loops_pending_status_says_waiting_once(self):
        self.loop.update(reviewer_seat="rev", apps={}, tokens={"rev": "/t"}, merge_check="on",
                         seats={"reviewer": {"login": "rev"}})
        self.assertTrue(merge_check.mark_pending(self.loop, self.st, 7, HEAD, "review queued"))
        description = self.calls[0][2]["description"]
        self.assertTrue(description.startswith("Waiting: review queued"), description)
        self.assertEqual(description.count("Waiting"), 1)

    def test_assertion_failures_in_this_class_keep_their_message(self):
        # #1258: a `fail` attribute shadowed TestCase.fail, so every failed assert raised TypeError.
        self.assertTrue(callable(self.fail))
        with self.assertRaisesRegex(AssertionError, "kept"):
            self.assertEqual(1, 2, "kept")

    def test_refresh_quietly_never_raises(self):
        from diaktoros import util
        with mock.patch.object(merge_check, "refresh", side_effect=RuntimeError("boom")), \
                mock.patch.object(util, "log") as log:
            merge_check.refresh_quietly(self.loop, 7)
        self.assertIn("boom", log.call_args.args[0])
        with mock.patch.object(merge_check, "refresh") as refresh:
            merge_check.refresh_quietly(self.loop, 7)
        self.assertEqual(refresh.call_args.kwargs["only"], {7})


if __name__ == "__main__":
    unittest.main()
