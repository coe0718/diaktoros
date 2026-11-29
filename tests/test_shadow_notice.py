"""#1424: the observer's ``shadow`` notice, through the real shadow finish (``ProductionTurn``)
and the watchdog sweep's ``_approved`` step, with only the POST stubbed. #2799: the tests the
issue asks for that #2773 merged without, and the retried run whose verdict notice was lost."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_shadow as ts  # noqa: E402
from diaktoros import config, gh, merge_check, observer, shadow_notice  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402

APPROVAL = {"id": 1, "state": "APPROVED", "commit_id": ts.HEAD,
            "submitted_at": "2099-01-01T00:00:00Z", "user": {"login": "reviewer"}}
CHANGES = {**APPROVAL, "state": "CHANGES_REQUESTED"}
SHORT = ts.HEAD[:7]
OK = [{"verdict": "APPROVE", "body": "ok", "authorized": True}]
DISSENT = [{"verdict": "REQUEST_CHANGES", "body": "F1: a.py:1: x", "authorized": True}]


class Notice(unittest.TestCase):
    _P = ts.ProductionTurn
    run_shadow, queue_shadow = _P.run_shadow, _P.queue_shadow
    reviewer_is, claim_shadow = _P.reviewer_is, _P.claim_shadow

    def setUp(self):
        ts.ProductionTurn.setUp(self)
        deliver = mock.patch.object(observer, "_deliver", return_value=True)
        self.deliver = deliver.start()
        self.addCleanup(deliver.stop)
        self.use(escalate=False)

    def use(self, escalate, digest=0, state="state", adjudicator=False):
        obs = {"route": "feed", "profile": "p"}
        if digest:
            obs["digest_min"] = digest
        extra = {"adjudicator": {"route": "adj", "profile": "a"}} if adjudicator else {}
        self.loop = config.normalize({**ts.RAW, "state_dir": str(self.home / state),
                                      "shadow": {"profile": "grok", "every": 1,
                                                 "escalate": escalate},
                                      "observer": obs, **extra})

    def notices(self):
        st = state_mod.state_for(self.loop)
        return [e for e in observer._read(st.observations)["entries"].values()
                if e.get("event") == "shadow"]

    def st(self):
        return state_mod.state_for(self.loop)

    def post_check(self, state):
        """``merge-check.json`` as the check's own post leaves it at the head."""
        st = self.st()
        with st.locked():
            st.kv_set(st.dir / merge_check.FILE, {"8": {"head": ts.HEAD, "state": state}})

    def test_approve_on_an_approved_head_is_one_routine_notice_with_the_check(self):
        # #2799 (F1): the merge check's posted state itself, not only that one is named.
        for posted, says in (("pending", "pending"), (None, "not posted")):
            with self.subTest(posted=posted):
                self.setUp()
                if posted:
                    self.post_check(posted)
                self.run_shadow(OK, reviews=[APPROVAL])
                [n] = self.notices()
                self.assertEqual((n["outcome_kind"], n["urgent"]), ("approved", False))
                self.assertEqual(n["outcome"], f"shadow approved @{SHORT} · merge check: {says}")

    def test_dissent_is_urgent_and_names_the_ruling(self):
        # #2799 (F1): "sent for a ruling" exactly; "not sent for a ruling (...)" is no match
        # (with no adjudicator route it was that, and the old assertIn("ruling") passed).
        self.use(escalate=True, adjudicator=True)
        self.post_check("failure")
        with mock.patch("diaktoros.gate.breach", return_value="new"):
            self.run_shadow(DISSENT, reviews=[APPROVAL])
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("disagrees", True))
        self.assertEqual(n["outcome"], f"shadow disagrees @{SHORT} · sent for a ruling · "
                                       "merge check: failure")

    def test_a_dissent_not_escalated_says_so(self):
        # #2799 (F1): with escalate off the dissent is still urgent, and says it went nowhere.
        self.run_shadow(DISSENT, reviews=[APPROVAL])
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("disagrees", True))
        self.assertEqual(n["outcome"], f"shadow disagrees @{SHORT} · not sent for a ruling (off) "
                                       "· merge check: not posted")

    def test_a_second_recording_of_the_same_run_sends_no_second_notice(self):
        # #1424's "a second recording sends nothing" (#2799, F1): the finish recorded it; the
        # same run recorded again, by the finish's rule or the sweep's, is not sent twice.
        sup, row = self.run_shadow(OK, reviews=[APPROVAL])
        sent = self.deliver.call_count
        self.assertEqual(sent, 1)
        for _ in range(2):
            self.assertFalse(shadow_notice.send(self.loop, self.st(), 8, ts.HEAD, row["id"],
                                                "succeeded", "APPROVE", None, [APPROVAL],
                                                db=sup.db))
        self.sweep(sup)
        self.assertEqual(self.deliver.call_count, sent)
        self.assertEqual(len(self.notices()), 1)

    def retried(self, submissions, verdict_kind, deferred=False):
        """#2799 (F7): a shadow that failed, its no-verdict notice sent, then retried under the
        same run id (``RunIntake.retry``) and recording a verdict: that verdict's notice too,
        each once, however many times the finish's rule and the sweep see it. ``deferred``: the
        failure's notice was not sent (the finish's GitHub read failed) when the operator
        retried, before any sweep (#2802 review F2): the sweep still sends it."""
        self.use(escalate=True)
        with mock.patch.object(shadow_notice, "read_reviews",
                               side_effect=OSError("outage") if deferred else
                               shadow_notice.read_reviews):
            sup, row = self.run_shadow([], rc=1, reviews=[APPROVAL])
        self.assertEqual(row["state"], "failed", row)
        self.assertEqual(len(self.notices()), 0 if deferred else 1)
        with mock.patch.object(config, "by_repo", return_value=self.loop):
            sup.retry(row["id"])
        with mock.patch("diaktoros.gate.breach", return_value="new"):
            sup, again = self.claim_shadow(sup, submissions, reviews=[APPROVAL])
        self.assertEqual((again["id"], again["state"]), (row["id"], "succeeded"))
        for _ in range(2):
            self.sweep(sup)
        notices = self.notices()
        self.assertEqual(sorted(n["outcome_kind"] for n in notices),
                         sorted(["no-verdict", verdict_kind]))
        self.assertEqual({n["identity"] for n in notices}, {row["id"]})
        self.assertEqual(self.deliver.call_count, 2)

    def test_a_retried_run_that_approves_sends_its_approval_too(self):
        self.retried(OK, "approved")

    def test_a_retried_run_that_dissents_sends_its_urgent_dissent_too(self):
        self.retried(DISSENT, "disagrees")

    def test_a_failure_whose_notice_was_unsent_at_the_retry_is_still_sent(self):
        for submissions, kind in ((OK, "approved"), (DISSENT, "disagrees")):
            with self.subTest(verdict=kind):
                self.setUp()
                self.retried(submissions, kind, deferred=True)

    def owed_failure(self):
        """A failed shadow whose finish could not send its notice (GitHub read failed), retried
        before any sweep: the head's entry owes that failure (#2802 review F2)."""
        self.use(escalate=True)
        with mock.patch.object(shadow_notice, "read_reviews", side_effect=OSError("outage")):
            sup, row = self.run_shadow([], rc=1, reviews=[APPROVAL])
        self.retry(sup, row["id"])
        self.assertEqual(self.owed(), [(ts.HEAD, row["id"])])
        return sup, row

    def owed(self):
        """``(head, run)`` of each end ``shadow_notice.FILE`` keeps owed for the PR."""
        entry = shadow_notice._data(self.st()).get("8", {})
        return sorted((end.get("head", entry.get("head")), end["run"])
                      for end in entry.get("owed", {}).values())

    def retry(self, sup, run_id, budget=None):
        with mock.patch.object(config, "by_repo", return_value=self.loop):
            return sup.retry(run_id, budget=budget)

    def add_runs(self, db, *rows):
        """Ledger rows ``(id, head, seat, state, turn_key, created)``."""
        with closing(sqlite3.connect(db)) as con, con:
            for run_id, head, seat, state, turn, at in rows:
                con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,"
                            "turn_key,created,updated) VALUES(?,?,?,8,?,?,?,0,?,?,?)",
                            (run_id, "d" + run_id, ts.RAW["repo"], head, seat, state, turn, at,
                             at))

    def assert_the_failure_alone_is_sent(self, sup, run_id):
        for _ in range(2):
            self.sweep(sup)
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["identity"]), ("no-verdict", run_id))
        self.assertEqual(self.deliver.call_count, 1)
        self.assertEqual(self.owed(), [])

    def test_an_older_turns_owed_failure_is_dropped_once_a_newer_turn_is_active(self):
        # #2802 review F3: what a retry kept owed is its run's turn's. A newer reviewer turn at
        # the head, whose own shadow is pending, is the one the merge check waits on: the old
        # failure, which would name that hold and a retry of the superseded run, is not sent.
        sup, _ = self.owed_failure()
        now = time.time()
        self.add_runs(sup.db, ("rev-t9", ts.HEAD, "reviewer", "succeeded", "t9", now + 10),
                      ("sh-t9", ts.HEAD, "shadow", "pending", "t9", now + 11))
        for _ in range(2):
            self.sweep(sup)
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.deliver.call_count, 0)
        self.assertEqual(self.owed(), [])                # dropped, not kept forever

    OLD = "0" * 40

    def old_head_shadow(self, sup):
        """A failed shadow at an older head, with the findings snapshot a retry needs."""
        self.add_runs(sup.db, ("sh-old", self.OLD, "shadow", "failed", "t-old", time.time()))
        self.st().shadow_findings_put(8, self.OLD, {"findings": []}, turn_key="t-old")

    def test_a_refused_retry_at_an_old_head_keeps_nothing_and_erases_nothing(self):
        # #2802 review F4: a retry wrote its run's debt before its checks, and as the old head's
        # entry, so a refused retry of an old head's shadow erased the current head's debt.
        sup, row = self.owed_failure()
        self.old_head_shadow(sup)
        with self.assertRaises(ValueError) as caught:
            self.retry(sup, "sh-old", budget=0)
        self.assertIn("positive turn budget required", str(caught.exception))
        self.assertEqual(self.owed(), [(ts.HEAD, row["id"])])
        self.assert_the_failure_alone_is_sent(sup, row["id"])

    def test_a_retry_at_an_old_head_leaves_the_current_heads_entry(self):
        # #2802 review F4: a re-armed old head's shadow keeps its own debt beside the current
        # head's, never in place of it or its settled notices; the sweep at the current head
        # drops the old head's (it can never be sent: the sweep is only at the current head).
        sup, row = self.owed_failure()
        st = self.st()
        before = shadow_notice._data(st)["8"]
        self.old_head_shadow(sup)
        self.assertEqual(self.retry(sup, "sh-old"), "pending")
        after = shadow_notice._data(st)["8"]
        self.assertEqual({k: v for k, v in after.items() if k != "owed"},
                         {k: v for k, v in before.items() if k != "owed"})
        self.assertEqual(self.owed(), sorted([(ts.HEAD, row["id"]), (self.OLD, "sh-old")]))
        self.assert_the_failure_alone_is_sent(sup, row["id"])

    def test_no_notice_on_a_head_the_reviewer_did_not_approve(self):
        self.run_shadow([{"verdict": "APPROVE", "body": "ok", "authorized": True}],
                        reviews=[CHANGES])
        self.assertEqual(self.notices(), [])

    def test_no_verdict_with_escalate_on_is_urgent_and_says_the_check_does_not_wait(self):
        # Review F2: a single reviewer turn whose shadow failed is a note, not a hold.
        self.use(escalate=True)
        self.run_shadow([], rc=1, reviews=[APPROVAL])
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("no-verdict", True))
        self.assertNotIn("stays pending", n["outcome"])
        self.assertIn("does not wait on it", n["outcome"])
        self.assertIn("--seat shadow", n["outcome"])

    def test_a_newer_turns_lost_shadow_says_the_merge_check_stays_pending(self):
        # #2799 (F2): an earlier reviewer turn's shadow approved at this head (#1683); the newer
        # turn's own shadow fails, so the head holds, and the notice says the check waits.
        self.use(escalate=True)
        sup = self.queue_shadow()
        self.reviewer_is(sup, ("confirmed", "APPROVED"), "succeeded")
        self.earlier_turn_shadow(sup.db)
        self.claim_shadow(sup, [], reviews=[APPROVAL], rc=1)
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("no-verdict", True))
        self.assertIn(f"shadow ended failed with no verdict @{SHORT} · next: hermes dk retry "
                      f"--loop {self.loop['id']} --pr 8 --seat shadow · the merge check stays "
                      "pending: ", n["outcome"])
        self.assertNotIn("does not wait on it", n["outcome"])

    def earlier_turn_shadow(self, db):
        """An older reviewer turn at the head, and its shadow's APPROVE (a same-head re-review
        followed it: the turn queued now)."""
        at = time.time() - 100
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('rev-t0','drev-t0',?,8,?,'reviewer',"
                        "'succeeded',0,'t0',?,?)", (ts.RAW["repo"], ts.HEAD, at, at))
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES('sh-t0','dsh-t0',?,8,?,'shadow','succeeded',0,"
                        "'t0',?,?)", (ts.RAW["repo"], ts.HEAD, at + 1, at + 1))
            con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                        "authorized,denial,held,created) VALUES('sh-t0',?,8,?,'m','APPROVE','ok',"
                        "1,'',0,?)", (ts.RAW["repo"], ts.HEAD, at + 1))

    def test_no_verdict_with_escalate_off_sends_nothing(self):
        self.run_shadow([], rc=1, reviews=[APPROVAL])
        self.assertEqual(self.notices(), [])

    def test_a_failed_github_read_at_finish_is_sent_once_by_the_sweep(self):
        # Review F4: the finish's read fails; the sweep's _approved sends it, and only once.
        with mock.patch.object(shadow_notice, "read_reviews", side_effect=OSError("outage")):
            sup, row = self.run_shadow([{"verdict": "APPROVE", "body": "ok", "authorized": True}],
                                       reviews=[APPROVAL])
        self.assertEqual(self.notices(), [])
        for _ in range(2):
            self.sweep(sup)
        [n] = self.notices()
        self.assertEqual(n["outcome_kind"], "approved")
        self.assertEqual(n["identity"], row["id"])

    def sweep(self, sup):
        """One watchdog ``_approved`` pass at the approved head, on the run ledger ``sup`` keeps."""
        from scripts import watchdog
        c = mock.Mock(loop=self.loop, st=self.st())
        with mock.patch.object(gh, "reviews", return_value=[APPROVAL]), \
                mock.patch.object(watchdog.gate.shadows, "shadow_escalation", return_value="off"), \
                mock.patch.object(watchdog.gate.shadows, "queue_shadow_fix", return_value=""), \
                mock.patch("diaktoros.run_supervisor.production_ledger", return_value=sup.db):
            watchdog._approved(c, {}, 8, ts.HEAD, [APPROVAL])

    def test_an_owed_notice_days_old_is_sent_once_and_never_after_the_ledger_forgets_it(self):
        # #2799 (F4): no time limit on what is owed; and once sent, the observer ledger pruning
        # the delivered entry (observer.RETENTION_S) does not make it owed again (FILE).
        with mock.patch.object(shadow_notice, "read_reviews", side_effect=OSError("outage")):
            sup, row = self.run_shadow(OK, reviews=[APPROVAL])
        old = time.time() - 3 * 86400
        with closing(sqlite3.connect(sup.db)) as con, con:
            con.execute("UPDATE runs SET created=?, updated=?, finished=? WHERE id=?",
                        (old, old, old, row["id"]))
        self.sweep(sup)
        self.assertEqual([n["outcome_kind"] for n in self.notices()], ["approved"])
        st = self.st()
        with observer._lock(st.observations):
            data = observer._read(st.observations)
            for entry in data["entries"].values():
                entry["status"] = "delivered"           # as the feed's delivery settles it
            observer._prune(data, time.time() + observer.RETENTION_S + 60)
            observer._save(st.observations, data)
        self.assertEqual(self.notices(), [])            # the observer ledger forgot it
        for _ in range(2):
            self.sweep(sup)
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.deliver.call_count, 1)

    def test_a_shadow_cancelled_before_launch_is_one_urgent_notice_from_the_sweep(self):
        # #2799 (F5): ``RunIntake.cancel`` ends a queued shadow before its finish ever runs.
        self.use(escalate=True)
        sup = self.queue_shadow()
        self.reviewer_is(sup, ("confirmed", "APPROVED"), "succeeded")
        row = sup.get(f"acme/widgets:8:{ts.HEAD}:shadow")
        self.assertEqual(sup.cancel(row["id"])["state"], "cancelled")
        self.assert_one_urgent_from_the_sweep(sup, row["id"], "cancelled")

    def test_a_lost_shadow_worker_ended_by_recover_is_one_urgent_notice_from_the_sweep(self):
        # #2799 (F5): the worker died mid-turn; ``recover`` ends the run, no finish runs.
        self.use(escalate=True)
        sup = self.queue_shadow()
        self.reviewer_is(sup, ("confirmed", "APPROVED"), "succeeded")
        row = sup.get(f"acme/widgets:8:{ts.HEAD}:shadow")
        with closing(sqlite3.connect(sup.db)) as con, con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=1, lease=? "
                        "WHERE id=?", (time.time() - 60, row["id"]))
        sup.recover()
        self.assertEqual(sup.get(f"acme/widgets:8:{ts.HEAD}:shadow")["state"], "uncertain")
        self.assert_one_urgent_from_the_sweep(sup, row["id"], "uncertain")

    def assert_one_urgent_from_the_sweep(self, sup, run_id, state):
        self.assertEqual(self.notices(), [])
        for _ in range(2):
            self.sweep(sup)
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"], n["identity"]),
                         ("no-verdict", True, run_id))
        self.assertEqual(self.deliver.call_count, 1)        # delivered once (#2802 review F1)
        self.assertIn(f"shadow ended {state} with no verdict @{SHORT}", n["outcome"])

    def test_digest_keeps_what_the_shadow_decided_and_the_check(self):
        # Review F3.
        entry = {"event": "shadow", "outcome_kind": "approved", "number": 7,
                 "outcome": "shadow approved @aaaaaaa · merge check: success", "url": "u"}
        text = observer.render_digest(self.loop, [entry])
        self.assertIn("shadow approved (merge check: success)", text)


if __name__ == "__main__":
    unittest.main()
