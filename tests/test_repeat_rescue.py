"""#3399: a verdict owed a ruling gets one when GitHub never delivered it, and its brief has the
rounds before the broker has recorded the last one (#3402 review F2). The real sweep, ``unstick``
and prompt builder run; GitHub is mocked, state and the run ledger are real."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import sqlite3
import time
from unittest import mock

import test_fix_rescue as tfr
import test_fixer_gating as fg  # noqa: E402
from test_fixer_gating import gate_fixer  # noqa: E402
from diaktoros import config, escalate_pending, findings, gate, gh, unstick, util  # noqa: E402
from diaktoros import explain, ready, watch_sweep_ingress  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402

RAISED = "F1 [correctness]: src/a.py:3: two lines alike in one function\n"
STILL = "F1: open — two classes alike\n"
EACH = [("fixer", 3), ("Opus", 3), ("fixer", 2), ("Opus", 2)]     # below the verdict cap, and at it


def asked(body=STILL, minutes=60):
    return {**fg.verdict(), "body": body, "submitted_at": util.iso_at(time.time() - 60 * minutes)}


class Rescue(tfr.SweepQueuesIt):
    unstick = tfr.Unstick.unstick

    def setUp(self):
        super().setUp()
        self.live = fg.LIVE
        live = mock.patch.object(gh, "pr", side_effect=lambda *a, **k: self.live)
        wake = mock.patch.object(gate, "wake_adjudicator", return_value=True)
        self.wake = wake.start()
        live.start()
        self.addCleanup(mock.patch.stopall)

    def rounds(self, n=2):
        """The record after ``n`` verdicts that kept F1 open, each at its own head."""
        entry = findings.apply({}, "1" * 40, RAISED, review=1)
        for k in range(2, n + 1):
            entry = findings.apply(entry, str(k) * 40, "F1: open — two branches alike\n", review=k)
        return entry

    def configure(self, author="fixer", **more):
        """``cap=2``: at the verdict cap, with an earlier verdict at another head before it."""
        self.before = [{**asked(minutes=120), "id": 4, "commit_id": "b" * 40}] * (more.get("cap") == 2)
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "adjudicator":
                                    {"route": "one-breach"}, "review_only": ["opus"], **more}))
        self.loop = config.load_id("one")
        self.live = {**fg.LIVE, "user": {"login": author}}
        self.st.findings_put(7, self.rounds())              # this verdict is not recorded yet

    def swept(self, review, grace_s=None):
        with mock.patch.dict(fg.LIVE, self.live):
            return self.sweep_fix([*self.before, review], grace_s=grace_s)

    def assert_parked(self):
        marker = self.st.breach_get(7)
        self.assertEqual((marker.get("head"), (marker.get("escalated") or {}).get("by")),
                         (fg.HEAD, "repeat"))
        self.assertIn("F1 is still open after 2 fixes", marker["reason"])
        self.wake.assert_called_once()
        self.assertEqual(self.queued, [])

    def test_a_lost_webhook_goes_to_a_ruling_for_either_kind_of_author(self):
        for author, cap in EACH:
            with self.subTest(author=author, cap=cap):
                self.st.breach.unlink(missing_ok=True)
                self.wake.reset_mock()
                self.configure(author, cap=cap)
                self.arm()
                self.swept(asked())
                self.assert_parked()
                self.swept(asked())                         # parked: once per head
                self.assert_parked()

    def test_with_fixer_pushes_off_too(self):
        self.set_push(False)
        self.configure()
        self.arm()
        self.swept(asked())
        self.assert_parked()

    def test_after_one_fix_it_is_the_fixers_or_the_authors_as_before(self):
        for author, queued in (("fixer", [(7, fg.HEAD)]), ("Opus", [])):
            with self.subTest(author=author):
                self.queued = []
                self.configure(author)
                self.st.findings_put(7, self.rounds(1))
                self.arm()
                self.swept(asked())
                self.assertEqual((self.st.breach_get(7), self.queued), ({}, queued))

    def test_githubs_own_event_has_its_time_first(self):
        self.configure()
        self.arm(grace_s=36000)
        self.swept(asked(), grace_s=36000)                  # the head was just seen
        self.observed_long_ago()
        self.swept(asked(minutes=1), grace_s=36000)
        self.assertEqual((self.st.breach_get(7), self.queued), ({}, []))
        self.swept(asked(), grace_s=36000)
        self.assert_parked()

    def ruling(self, verdict="ACCEPT", kind=None):
        """A ruling 30 minutes ago at the head before the merge, on this verdict."""
        self.st.breach_set(7, {"pr": 7, "head": tfr.OLD, "rounds": 3, "status": "adjudicating",
                               "escalated": {"by": "repeat"}})
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM rulings")
            con.execute("INSERT INTO rulings (run_id, repo, pr, head, turn_key, verdict, body, "
                        "created, updated, kind, must) VALUES ('a', ?, 7, ?, 'breach:3', ?, '', ?, "
                        "0, ?, ?)", (fg.REPO, tfr.OLD, verdict, time.time() - 1800, kind,
                                     '["merge them"]' if kind == "unfinished" else None))

    def explained(self):
        return explain.explain(self.loop, self.st, 7, {
            "pr": self.live, "reviews": [*self.before, asked()], "armed": True, "read_at": time.time()})

    def test_a_verdict_already_ruled_on_is_not_sent_again_after_a_base_merge(self):
        """Unfinished work is the fixer's to do, or the author's. Any other ruling, one that lets
        the case through included, leaves the decision to a person: no fix is queued for it."""
        for author in ("fixer", "Opus"):
            for verdict, kind in (("ACCEPT", None), ("REJECT", "disagreement"),
                                  ("REJECT", "unfinished")):
                with self.subTest(author=author, verdict=verdict, kind=kind):
                    self.configure(author, cap=6)
                    self.ruling(verdict, kind)
                    fixes = [(7, fg.HEAD)] if (author, kind) == ("fixer", "unfinished") else []
                    out = self.unstick([asked()], pr=self.live, dry_run=True)["lines"][0]
                    self.assertEqual(f"would {unstick.FIX}" in out, bool(fixes))
                    self.assertEqual("the decision is a person's" in out, kind != "unfinished")
                    self.queued = []
                    self.arm()
                    self.swept(asked())
                    self.assertEqual(self.queued, fixes)
                    report = self.explained()
                    self.assertNotIn("a ruling is owed", " ".join(report["blockers"]))
                    self.assertEqual("your decision: the adjudicator ruled" in
                                     report["next"]["action"], kind != "unfinished")
                    self.assertEqual(self.st.breach_get(7)["head"], tfr.OLD)     # not asked again
                    with contextlib.closing(sqlite3.connect(self.db)) as con, con:
                        con.execute("DELETE FROM runs")

    def delivered(self, review):
        """``review``'s event through the real fixer gate; what it said."""
        payload = {"action": "submitted", "repository": {"full_name": fg.REPO},
                   "pull_request": self.live, "review": review}
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(gate, "fetch_reviews", return_value=[*self.before, review]), \
                mock.patch.object(gate, "drain_seat"), \
                mock.patch.object(gate, "enqueue_isolated") as enqueue, \
                self.assertRaises(SystemExit):
            gate_fixer.main()
        enqueue.assert_not_called()
        return err.getvalue()

    def test_a_ruling_left_to_a_person_stands_at_the_verdict_cap_too(self):
        """The cap asks for no second ruling on the same verdict: not the sweep, not ``unstick``,
        not the gate, and ``explain`` says whose move it is (as #3401 F4 found there)."""
        for author in ("fixer", "Opus"):
            with self.subTest(author=author):
                self.configure(author, cap=2)
                self.ruling("ACCEPT")
                self.arm()
                self.swept(asked())
                out = self.unstick([*self.before, asked()], pr=self.live)["lines"][0]
                self.assertIn("the decision is a person's", out)
                self.assertIn("the decision is a person's", self.delivered(asked()))
                self.assertIn("your decision: the adjudicator ruled ACCEPT",
                              self.explained()["next"]["action"])
                self.assertEqual((self.st.breach_get(7)["head"], self.queued), (tfr.OLD, []))
                self.wake.assert_not_called()

    def test_a_person_is_told_what_stays_open_at_the_cap_too(self):
        """With no adjudicator, whoever sees the verdict first: the marker and ``explain`` give the
        ruling's own reason, not the spent cap's (as #3401 F5 found there)."""
        def gate_sees():
            self.assertIn("handed to adjudication instead of a fix", self.delivered(asked()))

        def sweep_sees():
            self.arm()
            self.swept(asked())

        def unstick_sees():
            self.assertEqual(self.unstick([*self.before, asked()], pr=self.live)["code"], 0)
        for sees in (gate_sees, sweep_sees, unstick_sees):
            for author, cap in EACH:
                with self.subTest(sees.__name__, author=author, cap=cap):
                    self.st.breach.unlink(missing_ok=True)
                    self.configure(author, cap=cap, adjudicator=None)
                    self.assertIn("unstick", self.explained()["next"]["action"])
                    sees()
                    marker, report = self.st.breach_get(7), self.explained()
                    self.assertIn("F1 is still open after 2 fixes", marker["reason"])
                    self.assertIn("F1 is still open after 2 fixes", report["escalation"])
                    self.assertIn("this loop has no adjudicator route", report["next"]["action"])
        self.wake.assert_not_called()

    def test_a_base_merge_is_no_fix(self):
        """The verdict carried to the merged head counts at its own."""
        self.configure()
        self.st.findings_put(7, self.rounds(1))
        self.arm()
        self.swept({**asked(), "commit_id": tfr.OLD})       # the second verdict: one fix
        self.assertEqual((self.st.breach_get(7), self.queued), ({}, [(7, fg.HEAD)]))

    def test_a_live_fixer_turn_ends_first_and_unstick_and_explain_say_so(self):
        for author, cap in EACH[::2]:
            with self.subTest(cap=cap):
                self.configure(author, cap=cap)
                with mock.patch.object(unstick, "_live_at", return_value="running"):
                    out = self.unstick([*self.before, asked()], pr=self.live)
                self.assertIn("a fixer turn is already running here — the ruling is asked for once "
                              "it ends", out["lines"][0])
                self.assertEqual((out["code"], self.st.breach_get(7)), (1, {}))
                self.st.inflight(f"fix:7:{fg.HEAD}", record=True)
                action = self.explained()["next"]["action"]
                self.assertIn("once the fixer turn at this head ends, the next armed watchdog sweep", action)
                self.assertTrue(action.endswith("--pr 7` does"), action)        # not "now" (#3412)
                self.st.inflight_clear(f"fix:7:{fg.HEAD}")

    def test_an_operators_pending_ask_hides_no_reason_at_the_cap(self):
        """The sweep, ``unstick`` and the gate take it as this ruling (the cap's would say only
        that the verdicts are spent)."""
        self.configure(cap=2)
        escalate_pending.record(self.st, 7, reason="stuck", head=fg.HEAD)
        self.assertIn("F1 is still open after 2 fixes", self.delivered(asked()))
        self.assertEqual(self.st.breach_get(7)["escalated"]["by"], "repeat")
        self.assertIsNone(escalate_pending.get(self.st, 7))

    def test_ready_asks_the_author_for_no_push(self):
        """A review-only PR at its cap: its verdict waits for a ruling, not for a new head."""
        self.configure("Opus", cap=2)
        said = ready._changes_requested(self.loop, self.st, self.live, fg.HEAD, [*self.before, asked()])
        self.assertIn("(2 of 2 verdicts)", said)
        self.assertNotIn("pushes a new head", said)
        fix = [*self.before, asked("F1: open — x\nF2 [test]: src/a.py:1: none\n")]
        self.st.findings_put(7, {})
        self.assertIn("the author pushes a new head first",
                      ready._changes_requested(self.loop, self.st, self.live, fg.HEAD, fix))

    def test_an_operators_pending_request_is_this_ruling(self):
        self.configure("Opus")
        self.arm()
        escalate_pending.record(self.st, 7, reason="stuck", head=fg.HEAD)
        self.swept(asked())
        self.assert_parked()
        self.assertIsNone(escalate_pending.get(self.st, 7))

    def test_a_ruling_that_cannot_be_asked_for_is_said_and_no_fix_is_queued(self):
        self.configure()
        self.arm()
        with mock.patch.object(gate, "breach", side_effect=OSError("disk full")):
            out = self.swept(asked())
        self.assertIn("waits for a ruling the sweep could not ask for", out)
        self.assertEqual(self.queued, [])

    def test_on_a_sweep_loop_the_gate_asks_for_it_never_the_sweep(self):
        self.configure(ingress="sweep")
        with mock.patch.object(watch_sweep_ingress, "deliver_verdict", return_value=None):
            self.swept(asked())                             # decided, and nothing came of it
        self.assertEqual((self.st.breach_get(7), self.queued), ({}, []))

    def test_unstick_sends_it_too(self):
        for author, cap in EACH:
            with self.subTest(author=author, cap=cap):
                self.st.breach.unlink(missing_ok=True)
                self.wake.reset_mock()
                self.configure(author, cap=cap)
                report = self.explained()
                self.assertEqual(report["next"]["kind"], "adjudication")
                self.assertIn("a ruling is owed", " ".join(report["blockers"]))
                reviews = [*self.before, asked()]
                dry = self.unstick(reviews, pr=self.live, dry_run=True)
                self.assertIn(f"would {unstick.RULING}", dry["lines"][0])
                self.assertEqual(self.st.breach_get(7), {})
                out = self.unstick(reviews, pr=self.live)
                self.assertEqual(out["code"], 0, out)
                self.assertIn("parked for a ruling", out["lines"][0])
                self.assert_parked()

    def test_the_brief_has_the_last_round_whether_or_not_it_is_recorded_yet(self):
        self.configure()
        marker = {"rounds": 3, "reason": "x", "escalated": {"by": "repeat", "reason": "x"}}
        late, texts, review = self.rounds(), [], asked()        # one review: its time is in both
        for entry in (late, findings.apply(late, fg.HEAD, STILL, review=5)):
            self.st.findings_put(7, entry)
            row = {"repo": fg.REPO, "pr": 7, "head": fg.HEAD, "seat": "adjudicator"}
            with mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                    mock.patch.object(gh, "api", return_value=None):
                texts.append(turn_prompts.isolated_prompt(self.loop, row, [review], marker))
            self.assertIn("> F1 [correctness], still open after 2 fixes:", texts[-1])
            self.assertIn("> - at `aaaaaaa`: two classes alike", texts[-1])
            self.assertEqual(self.st.findings_get(7), entry)     # read, never written
        self.assertEqual(*texts)


for _name in [n for n in dir(tfr.SweepQueuesIt) if n.startswith("test_")]:
    setattr(Rescue, _name, None)                 # the fixture's own tests are not ours

if __name__ == "__main__":
    import unittest
    unittest.main()
