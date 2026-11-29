"""#1424: the observer's ``shadow`` notice, through the real shadow finish (``ProductionTurn``)
and the watchdog sweep's ``_approved`` step, with only the POST stubbed."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_shadow as ts  # noqa: E402
from diaktoros import config, gh, observer, shadow_notice, state as state_mod  # noqa: E402

APPROVAL = {"id": 1, "state": "APPROVED", "commit_id": ts.HEAD,
            "submitted_at": "2099-01-01T00:00:00Z", "user": {"login": "reviewer"}}
CHANGES = {**APPROVAL, "state": "CHANGES_REQUESTED"}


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

    def use(self, escalate, digest=0, state="state"):
        obs = {"route": "feed", "profile": "p"}
        if digest:
            obs["digest_min"] = digest
        self.loop = config.normalize({**ts.RAW, "state_dir": str(self.home / state),
                                      "shadow": {"profile": "grok", "every": 1,
                                                 "escalate": escalate},
                                      "observer": obs})

    def notices(self):
        st = state_mod.state_for(self.loop)
        return [e for e in observer._read(st.observations)["entries"].values()
                if e.get("event") == "shadow"]

    def test_approve_on_an_approved_head_is_one_routine_notice_with_the_check(self):
        self.run_shadow([{"verdict": "APPROVE", "body": "ok", "authorized": True}],
                        reviews=[APPROVAL])
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("approved", False))
        self.assertIn("merge check:", n["outcome"])

    def test_dissent_is_urgent_and_names_the_ruling(self):
        self.use(escalate=True)
        with mock.patch("diaktoros.gate.breach", return_value="new"):
            self.run_shadow([{"verdict": "REQUEST_CHANGES", "body": "F1: a.py:1: x",
                              "authorized": True}], reviews=[APPROVAL])
        [n] = self.notices()
        self.assertEqual((n["outcome_kind"], n["urgent"]), ("disagrees", True))
        self.assertIn("ruling", n["outcome"])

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

    def test_no_verdict_with_escalate_off_sends_nothing(self):
        self.run_shadow([], rc=1, reviews=[APPROVAL])
        self.assertEqual(self.notices(), [])

    def test_a_failed_github_read_at_finish_is_sent_once_by_the_sweep(self):
        # Review F4: the finish's read fails; the sweep's _approved sends it, and only once.
        from scripts import watchdog
        with mock.patch.object(shadow_notice, "read_reviews", side_effect=OSError("outage")):
            sup, row = self.run_shadow([{"verdict": "APPROVE", "body": "ok", "authorized": True}],
                                       reviews=[APPROVAL])
        self.assertEqual(self.notices(), [])
        st = state_mod.state_for(self.loop)
        c = mock.Mock(loop=self.loop, st=st)
        with mock.patch.object(gh, "reviews", return_value=[APPROVAL]), \
                mock.patch.object(watchdog.gate.shadows, "shadow_escalation", return_value="off"), \
                mock.patch.object(watchdog.gate.shadows, "queue_shadow_fix", return_value=""), \
                mock.patch("diaktoros.run_supervisor.production_ledger", return_value=sup.db):
            for _ in range(2):
                watchdog._approved(c, {}, 8, ts.HEAD, [APPROVAL])
        [n] = self.notices()
        self.assertEqual(n["outcome_kind"], "approved")
        self.assertEqual(n["identity"], row["id"])

    def test_digest_keeps_what_the_shadow_decided_and_the_check(self):
        # Review F3.
        entry = {"event": "shadow", "outcome_kind": "approved", "number": 7,
                 "outcome": "shadow approved @aaaaaaa · merge check: success", "url": "u"}
        text = observer.render_digest(self.loop, [entry])
        self.assertIn("shadow approved (merge check: success)", text)


if __name__ == "__main__":
    unittest.main()
