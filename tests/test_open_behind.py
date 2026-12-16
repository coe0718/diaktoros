"""#3015: a loop PR that opens behind its base is brought up to date before its review starts.

The reviewer gate hands such a PR to ``open_behind``'s detached step and queues no review on the
stale head; the step merges the base in (the sweep's own merge, mocked here: ``base_merge`` and
``watch_conflicts`` have their own tests) and then asks for the review at the PR's head as it
now is. GitHub is mocked; nothing real is touched.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import base_merge, open_behind, review_kick, state as state_mod  # noqa: E402
from diaktoros import watch_conflicts  # noqa: E402
from scripts import gate_reviewer  # noqa: E402

OLD, NEW = "a" * 40, "b" * 40


def pr(head=OLD, state="behind", author="fixer", **changes):
    return {"number": 7, "state": "open", "head": {"sha": head, "ref": "fix-7"},
            "base": {"ref": "main"}, "user": {"login": author}, "draft": False,
            "mergeable_state": state, "title": "T", "html_url": "u"} | changes


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.loop = {"id": "w", "repo": "acme/widgets", "base": "main", "fixers": ["fixer"],
                     "reviewers": ["reviewer"], "reviewer_seat": "reviewer",
                     "review_only": ["owner"], "update_behind": True,
                     "review_only_update": True, "state_dir": temp.name,
                     "seats": {"reviewer": {"login": "reviewer", "route": "r"}}, "cap": 3}
        self.st = state_mod.LoopState(self.loop)
        self.spawned = []
        for name in ("WAIT_S", "OWE_RETRY_S"):
            patch = mock.patch.object(open_behind, name, 0 if name == "WAIT_S" else (0, 0, 0))
            patch.start()
            self.addCleanup(patch.stop)
        for target, name, kw in (
                (open_behind, "_spawn", {"side_effect": lambda loop, n, h: self.spawned.append((n, h)) or True}),
                (review_kick, "owe", {"return_value": "tok"}),
                (review_kick, "concluded", {})):
            patch = mock.patch.object(target, name, **kw)
            setattr(self, name.strip("_"), patch.start())
            self.addCleanup(patch.stop)


class Gate(Base):
    def run_gate(self, action, *reads, sender="fixer", extra=None):
        payload = {"action": action, "number": 7,
                   "pull_request": pr(author=reads[0]["user"]["login"]),
                   "sender": {"login": sender}, "requested_reviewer": {"login": "reviewer"},
                   **(extra or {})}
        output = io.StringIO()
        with (mock.patch.object(gate_reviewer.sys, "stdin", io.StringIO(json.dumps(payload))),
              contextlib.redirect_stdout(output),
              mock.patch.object(gate_reviewer.gate, "context", return_value=(self.loop, self.st)),
              mock.patch.object(gate_reviewer.gh, "pr", side_effect=list(reads)) as live,
              mock.patch.object(gate_reviewer.gate, "fetch_reviews", return_value=[]),
              mock.patch.object(gate_reviewer.gate, "drain_seat"),
              mock.patch.object(gate_reviewer.gate, "block_pr_agent",
                                side_effect=lambda *a, **kw: gate_reviewer.silence()) as block,
              mock.patch.object(gate_reviewer.observer, "notify")):
            try:
                gate_reviewer.main()
            except SystemExit as exc:
                self.assertEqual(exc.code, 0)
        return block, live

    def test_a_pr_that_opens_behind_queues_no_review_and_is_handed_over(self):
        for action in sorted(open_behind.ACTIONS):
            with self.subTest(action=action):
                self.spawned.clear()
                open_behind._mark(self.st, 7, None)
                block, _ = self.run_gate(action, pr())
                block.assert_not_called()
                self.assertEqual(self.spawned, [(7, OLD)])
                self.owe.assert_called_with(self.loop, 7, OLD)
                self.assertTrue(open_behind.pending(self.st, 7, OLD))

    def test_mergeability_not_computed_is_read_once_more(self):
        block, live = self.run_gate("opened", pr(state=None), pr(state="clean"))
        block.assert_called_once()                   # up to date after all: reviewed now
        self.assertEqual(live.call_count, 2)
        self.assertEqual(self.spawned, [])
        block, _ = self.run_gate("opened", pr(state="unknown"), pr(state="unknown"))
        block.assert_not_called()                    # still unknown: the step waits for it
        self.assertEqual(self.spawned, [(7, OLD)])

    def test_an_up_to_date_or_conflicting_pr_is_reviewed_as_before(self):
        for state in ("clean", "blocked", "dirty", "unstable"):
            with self.subTest(state=state):
                block, _ = self.run_gate("opened", pr(state=state))
                block.assert_called_once()
        self.assertEqual(self.spawned, [])
        self.owe.assert_not_called()

    def test_with_the_setting_off_the_review_starts_on_the_stale_head(self):
        self.loop["update_behind"] = False
        block, _ = self.run_gate("opened", pr())
        block.assert_called_once()
        self.assertEqual(self.spawned, [])

    def test_a_review_only_pr_follows_review_only_update(self):
        block, _ = self.run_gate("opened", pr(author="owner"), sender="owner")
        block.assert_not_called()
        self.loop["review_only_update"] = False
        open_behind._mark(self.st, 7, None)
        block, _ = self.run_gate("opened", pr(author="owner"), sender="owner")
        block.assert_called_once()

    def test_a_request_while_the_step_runs_waits_for_it(self):
        open_behind._mark(self.st, 7, OLD)
        block, _ = self.run_gate("review_requested", pr(), sender="fixer")
        block.assert_not_called()
        self.assertEqual(self.spawned, [])            # nothing started twice
        open_behind._mark(self.st, 7, None)
        block, _ = self.run_gate("review_requested", pr(), sender="fixer")
        block.assert_called_once()

    def test_the_steps_own_request_is_reviewed(self):
        open_behind._mark(self.st, 7, OLD, settled=True)
        block, _ = self.run_gate("review_requested", pr(), extra={review_kick.RECOVERED: True})
        block.assert_called_once()

    def test_a_recovered_delivery_while_the_step_runs_stays_owed(self):
        # Review on #3068 (F1): the sweep's delivery of the review the gate just recorded as owed
        # queued the old head before the step's merge; it now waits, and stays owed.
        open_behind._mark(self.st, 7, OLD)
        for action, extra in (("review_requested", {review_kick.RECOVERED: True,
                                                    review_kick.DELIVERY: "d1"}),
                              ("opened", {})):
            with self.subTest(action=action):
                block, _ = self.run_gate(action, pr(), extra=extra)
                block.assert_not_called()
                self.concluded.assert_not_called()
        self.assertEqual(self.spawned, [])

    def test_a_sweep_racing_a_live_step_is_reviewed_once_on_the_settled_head(self):
        # Review on #3068 (F1): handed over, the sweep's delivery waits; the step merges, settles
        # the merged head and asks; that request is reviewed.
        block, _ = self.run_gate("opened", pr())
        block.assert_not_called()
        recovered = {review_kick.RECOVERED: True, review_kick.DELIVERY: "d1"}
        block, _ = self.run_gate("review_requested", pr(), extra=recovered)
        block.assert_not_called()
        self.concluded.assert_not_called()
        with mock.patch.object(review_kick, "kick", return_value=True) as kick, \
                mock.patch.object(base_merge, "update", return_value=NEW), \
                mock.patch.object(open_behind.gh, "pr", side_effect=[pr(), pr(NEW, state="clean")]):
            self.assertEqual(open_behind.run(self.loop, self.st, 7, OLD), NEW)
        self.assertEqual(kick.call_args.args[2], NEW)
        self.assertFalse(open_behind.pending(self.st, 7, NEW))
        payload = {**recovered, "pull_request": pr(NEW, state="clean")}
        block, _ = self.run_gate("review_requested", pr(NEW, state="clean"),
                                 extra={**payload, review_kick.DELIVERY: "d2"})
        block.assert_called_once()
        self.assertEqual(self.spawned, [(7, OLD)])     # one step, never a second

    def test_a_sweep_only_loop_hands_over_its_recovered_opening(self):
        # Review on #3068 (F1): with ``ingress: sweep`` the opening reaches the gate as the
        # sweep's recovered request; on a hooked loop that delivery is reviewed as before.
        recovered = {review_kick.RECOVERED: True}
        block, _ = self.run_gate("review_requested", pr(), extra=recovered)
        block.assert_called_once()
        self.assertEqual(self.spawned, [])
        self.loop["ingress"] = "sweep"
        block, _ = self.run_gate("review_requested", pr(), extra=recovered)
        block.assert_not_called()
        self.assertEqual(self.spawned, [(7, OLD)])
        self.assertTrue(open_behind.pending(self.st, 7, OLD))
        # The merge is not made (a conflict): the step's request at the head, still behind, is
        # reviewed as it is, never handed over again.
        with mock.patch.object(review_kick, "kick", return_value=True), \
                mock.patch.object(base_merge, "update", return_value=""), \
                mock.patch.object(open_behind.gh, "pr", side_effect=[pr(), pr()]):
            self.assertEqual(open_behind.run(self.loop, self.st, 7, OLD), OLD)
        block, _ = self.run_gate("review_requested", pr(), extra=recovered)
        block.assert_called_once()
        self.assertEqual(self.spawned, [(7, OLD)])

    def test_a_head_whose_step_died_is_reviewed_and_never_handed_over_again(self):
        # Review on #3068 (F6): on a sweep-only loop each delivery after a dead step's mark
        # lapsed was taken for a new opening and started another step, so the review never came.
        self.loop["ingress"] = "sweep"
        recovered = {review_kick.RECOVERED: True}
        block, _ = self.run_gate("review_requested", pr(), extra=recovered)
        block.assert_not_called()
        self.assertEqual(self.spawned, [(7, OLD)])     # the step dies: it never settles
        later = time.time() + open_behind.MARK_S + 1
        for sweep in range(3):
            with self.subTest(sweep=sweep), \
                    mock.patch.object(open_behind.time, "time", return_value=later + sweep):
                block, _ = self.run_gate("review_requested", pr(), extra=recovered)
                block.assert_called_once()             # reviewed as it is
        self.assertEqual(self.spawned, [(7, OLD)])     # one step, never a second
        self.assertEqual(self.owe.call_count, 1)

    def test_a_head_whose_step_could_not_start_is_never_handed_over_again(self):
        self.loop["ingress"] = "sweep"
        recovered = {review_kick.RECOVERED: True}
        with mock.patch.object(open_behind, "_spawn", return_value=False) as spawn:
            for _ in range(2):
                block, _ = self.run_gate("review_requested", pr(), extra=recovered)
                block.assert_called_once()
        spawn.assert_called_once()

    def test_a_maintainers_request_is_never_held(self):
        # Review on #3068 (F2): an ordinary maintainer request, not only a reconsider or dispute.
        self.loop["maintainers"] = ["boss"]
        open_behind._mark(self.st, 7, OLD)
        block, _ = self.run_gate("review_requested", pr(), sender="boss")
        block.assert_called_once()
        block, _ = self.run_gate("review_requested", pr(), sender="boss",
                                 extra={review_kick.RECOVERED: True})
        block.assert_not_called()                     # a recovered sender is a stand-in

    def test_a_mark_that_cannot_be_written_hands_nothing_over(self):
        # Review on #3068 (F4): the best-effort write left the gate silent with no mark behind it.
        with mock.patch.object(self.st, "kv_set_strict", side_effect=OSError("disk")):
            block, _ = self.run_gate("opened", pr())
        block.assert_called_once()
        self.assertEqual(self.spawned, [])
        self.concluded.assert_called_once_with(self.loop, 7, OLD, "tok")
        self.assertFalse(open_behind.pending(self.st, 7, OLD))

    def test_a_step_that_cannot_start_leaves_the_review_to_go_ahead(self):
        self._spawn = mock.patch.object(open_behind, "_spawn", return_value=False)
        with self._spawn:
            block, _ = self.run_gate("opened", pr())
        block.assert_called_once()
        self.concluded.assert_called_once_with(self.loop, 7, OLD, "tok")
        self.assertFalse(open_behind.pending(self.st, 7, OLD))

    def test_an_unrecordable_owed_review_is_not_handed_over(self):
        self.owe.side_effect = OSError("disk")
        block, _ = self.run_gate("opened", pr())
        block.assert_called_once()
        self.assertEqual(self.spawned, [])


class HandOff(Base):
    def hand_off(self, action="opened", live=None, decided=False, author="fixer"):
        return open_behind.hand_off(self.loop, self.st, {"action": action}, 7, OLD, author,
                                    live or pr(), decided)

    def test_a_handoff_or_an_explicit_request_is_never_held(self):
        open_behind._mark(self.st, 7, OLD)
        self.assertEqual(self.hand_off("review_requested", decided=True), "")
        self.assertEqual(self.hand_off("opened", decided=True), "")
        self.assertIn("is being brought up to date", self.hand_off("review_requested"))

    def test_a_granted_pr_is_never_handed_over(self):
        with mock.patch.object(open_behind.review_grant, "granted_only", return_value=True):
            self.assertEqual(self.hand_off(author="outsider"), "")
        self.assertEqual(self.spawned, [])

    def test_a_mark_lapses(self):
        open_behind._mark(self.st, 7, OLD)
        self.assertTrue(open_behind.pending(self.st, 7, OLD))
        self.assertFalse(open_behind.pending(self.st, 7, NEW))
        with mock.patch.object(open_behind.time, "time", return_value=time.time() + open_behind.MARK_S + 1):
            self.assertFalse(open_behind.pending(self.st, 7, OLD))


class Step(Base):
    real_owe = staticmethod(review_kick.owe)

    def captured_log(self):
        return contextlib.redirect_stderr(io.StringIO())

    def setUp(self):
        super().setUp()
        self.kick = mock.patch.object(review_kick, "kick", return_value=True).start()
        self.addCleanup(mock.patch.stopall)
        open_behind._mark(self.st, 7, OLD)

    def step(self, *reads):
        with mock.patch.object(open_behind.gh, "pr", side_effect=list(reads)):
            return open_behind.run(self.loop, self.st, 7, OLD)

    def test_a_behind_pr_is_merged_then_reviewed_on_the_merged_head(self):
        with mock.patch.object(base_merge, "update", return_value=NEW) as update:
            got = self.step(pr(), pr(NEW, state="clean"))
        update.assert_called_once()
        self.assertEqual(update.call_args.args[2:4], (7, OLD))
        self.assertEqual(got, NEW)
        self.kick.assert_called_once()
        self.assertEqual(self.kick.call_args.args[2:4], (NEW, "fixer"))
        self.assertIs(self.kick.call_args.kwargs["recovered"], True)
        self.assertFalse(open_behind.pending(self.st, 7, OLD))

    def test_a_review_only_pr_gets_the_review_only_merge(self):
        with mock.patch.object(watch_conflicts, "_review_only_next") as merge, \
                mock.patch.object(base_merge, "update") as update:
            got = self.step(pr(author="owner"), pr(NEW, author="owner", state="clean"))
        merge.assert_called_once()
        update.assert_not_called()
        self.assertEqual(got, NEW)

    def test_mergeability_is_waited_for_once(self):
        with mock.patch.object(base_merge, "update", return_value=NEW) as update:
            got = self.step(pr(state="unknown"), pr(), pr(NEW, state="clean"))
        update.assert_called_once()
        self.assertEqual(got, NEW)

    def test_a_pr_not_behind_is_reviewed_as_it_is(self):
        for state in ("clean", "dirty", "unknown"):
            with self.subTest(state=state), mock.patch.object(base_merge, "update") as update:
                self.kick.reset_mock()
                got = self.step(pr(state=state), pr(state=state))
                update.assert_not_called()
                self.assertEqual(got, OLD)
                self.assertEqual(self.kick.call_args.args[2], OLD)

    def test_a_merge_that_is_not_made_still_asks_for_the_review(self):
        with mock.patch.object(base_merge, "update", side_effect=RuntimeError("boom")):
            got = self.step(pr(), pr())
        self.assertEqual(got, OLD)
        self.assertEqual(self.kick.call_args.args[2], OLD)
        with mock.patch.object(base_merge, "update", return_value=""):    # declined: not clean
            self.assertEqual(self.step(pr(), pr()), OLD)

    def test_after_the_merge_the_review_is_asked_at_the_merged_head_however_it_reads(self):
        # Review on #3068 (F7): a read that failed after the merge sent the request to the head
        # the merge replaced, which the gate refuses as stale. A read still showing that head
        # is GitHub lagging the push; a head past the merged one is the PR's head now.
        third = "c" * 40
        for after, want in ((None, NEW), (pr(), NEW), (pr(third, state="clean"), third)):
            with self.subTest(after=after), \
                    mock.patch.object(base_merge, "update", return_value=NEW):
                self.kick.reset_mock()
                self.owe.reset_mock()
                open_behind._mark(self.st, 7, OLD)
                self.assertEqual(self.step(pr(), after), want)
                self.assertEqual(self.kick.call_args.args[2], want)
                self.assertEqual(self.kick.call_args.args[1]["number"], 7)
                self.owe.assert_called_once_with(self.loop, 7, want)
                self.assertFalse(open_behind.pending(self.st, 7, OLD))
                self.assertIsNotNone(open_behind._entry(self.st, 7, want))

    def test_a_review_only_merge_names_its_head_too(self):
        def merged(*args, merged=None, **kw):
            merged.append(NEW)
        with mock.patch.object(watch_conflicts, "_review_only_next", side_effect=merged):
            got = self.step(pr(author="owner"), None)
        self.assertEqual(got, NEW)
        self.assertEqual(self.kick.call_args.args[2], NEW)

    def test_a_request_not_delivered_stays_owed_at_the_merged_head(self):
        # Review on #3068 (F7): the debt moves to the merged head before the request is made, so
        # a request that is not delivered (no route, a gateway down) is the sweep's at that head.
        with mock.patch.object(review_kick, "owe", wraps=self.real_owe), \
                mock.patch.object(base_merge, "update", return_value=NEW):
            self.real_owe(self.loop, 7, OLD)                     # the gate's, at hand-off
            self.kick.return_value = False
            with self.captured_log() as logged:
                self.assertEqual(self.step(pr(), None), NEW)
        self.assertTrue(review_kick.owed(self.loop, 7, NEW))
        self.assertFalse(review_kick.owed(self.loop, 7, OLD))
        self.assertIn("stays owed", logged.getvalue())

    def test_a_review_that_cannot_be_recorded_owed_is_not_asked_for(self):
        self.owe.side_effect = OSError("disk")
        with mock.patch.object(base_merge, "update", return_value=NEW), \
                self.captured_log() as logged:
            self.assertEqual(self.step(pr(), pr(NEW, state="clean")), NEW)
        self.kick.assert_not_called()
        self.assertEqual(self.owe.call_count, 4)                # once, then after each wait
        self.assertIn("after 4 tries", logged.getvalue())
        self.assertIn("hermes dk review", logged.getvalue())
        # Review on #3068 (round 4, F7): the settled mark keeps the head handed over, which is
        # how the sweep carries that head's debt to the merged one, and the step's stderr being
        # discarded, the operator reads the line in the loop's watchdog.log.
        mark = self.st.kv_get(self.st.dir / open_behind.MARKS, {})["7"]
        self.assertEqual((mark["head"], mark.get("from"), mark["settled"]), (NEW, OLD, True))
        self.assertIn("open-behind: #7 @ bbbbbbb: review not asked for", self.st.log.read_text())
        self.assertIn("the watchdog's sweep asks for it", self.st.log.read_text())

    def test_a_passing_failure_to_record_the_debt_still_gets_the_merged_head_reviewed(self):
        # Review on #3068 (round 3, F7): one failed write of the merged head's debt left only the
        # old head's, which the sweep never delivers, so the review was lost. The write is tried
        # again; once it lands the request is made, and one not delivered stays the sweep's.
        for sent in (True, False):
            with self.subTest(sent=sent):
                tries = []

                def flaky(loop, number, head, *, tries=tries):
                    tries.append(head)
                    if len(tries) == 1:
                        raise OSError("disk busy")
                    return self.real_owe(loop, number, head)

                self.owe.side_effect = flaky
                self.real_owe(self.loop, 7, OLD)                 # the gate's, at hand-off
                open_behind._mark(self.st, 7, OLD)
                self.kick.reset_mock()
                self.kick.return_value = sent
                with mock.patch.object(base_merge, "update", return_value=NEW), \
                        self.captured_log():
                    self.assertEqual(self.step(pr(), None), NEW)
                self.assertEqual(tries, [NEW, NEW])
                self.assertEqual(self.kick.call_args.args[2], NEW)
                self.assertTrue(review_kick.owed(self.loop, 7, NEW))
                self.assertFalse(review_kick.owed(self.loop, 7, OLD))

    def test_the_debt_at_a_head_handed_over_is_carried_to_the_merge_made_on_it(self):
        # Review on #3068 (round 4, F7): ``carried`` is the sweep's way to the merged head when
        # the step could not record the review owed there.
        merge = {"sha": NEW, "parents": [{"sha": OLD}, {"sha": "c" * 40}]}
        self.real_owe(self.loop, 7, OLD)
        with mock.patch.object(open_behind.gh, "api", return_value=merge) as api:
            for mark in ({"head": OLD}, {"head": NEW, "from": OLD}):      # step died / settled
                with self.subTest(mark=mark):
                    self.st.kv_set(self.st.dir / open_behind.MARKS, {"7": {**mark, "at": time.time()}})
                    self.assertTrue(open_behind.carried(self.loop, self.st, 7, NEW))
                    self.assertFalse(open_behind.carried(self.loop, self.st, 7, OLD))  # owed there
            # #3078: a mark a day old or more still carries the debt until the gate decides it.
            self.st.kv_set(self.st.dir / open_behind.MARKS,
                           {"7": {"head": OLD, "at": time.time() - 86400 * 3}})
            self.assertTrue(open_behind.carried(self.loop, self.st, 7, NEW), "an aged mark")
            self.st.kv_set(self.st.dir / open_behind.MARKS, {"8": {"head": OLD, "at": time.time()}})
            self.assertFalse(open_behind.carried(self.loop, self.st, 7, NEW), "another PR's mark")
            self.st.kv_set(self.st.dir / open_behind.MARKS,
                           {"7": {"head": NEW, "from": "e" * 40, "at": time.time()}})
            self.assertFalse(open_behind.carried(self.loop, self.st, 7, NEW), "another head's mark")
            calls = api.call_count
        self.st.kv_set(self.st.dir / open_behind.MARKS, {"7": {"head": OLD, "at": time.time()}})
        for commit in (None, {"parents": [{"sha": OLD}]}, {"parents": [{"sha": NEW}, {"sha": OLD}]}):
            with self.subTest(commit=commit), \
                    mock.patch.object(open_behind.gh, "api", return_value=commit):
                self.assertFalse(open_behind.carried(self.loop, self.st, 7, NEW))
        self.assertEqual(calls, 3, "no commit read without a mark naming the debt's head")

    def test_each_heads_merge_answer_is_read_once_per_mark(self):
        # #3078: with no age limit, the first-parent answer is kept on the mark, so a sweep
        # carrying an old debt reads a head's commit once; a new hand-over reads again.
        merge = {"sha": NEW, "parents": [{"sha": OLD}, {"sha": "c" * 40}]}
        self.real_owe(self.loop, 7, OLD)
        self.st.kv_set(self.st.dir / open_behind.MARKS, {"7": {"head": OLD, "at": time.time()}})
        with mock.patch.object(open_behind.gh, "api", return_value=merge) as api:
            for _ in range(3):
                self.assertTrue(open_behind.carried(self.loop, self.st, 7, NEW))
            self.assertEqual(api.call_count, 1)
        with mock.patch.object(open_behind.gh, "api", return_value={"parents": [{"sha": OLD}]}) as api:
            for _ in range(2):
                self.assertFalse(open_behind.carried(self.loop, self.st, 7, "d" * 40))
            self.assertEqual(api.call_count, 1, "a head that is no merge is kept too")
        with mock.patch.object(open_behind.gh, "api", return_value=None) as api:
            for _ in range(2):
                self.assertFalse(open_behind.carried(self.loop, self.st, 7, "e" * 40))
            self.assertEqual(api.call_count, 2, "an unread commit is asked again")
        open_behind._mark(self.st, 7, OLD)               # a new hand-over: its own answers
        with mock.patch.object(open_behind.gh, "api", return_value=merge) as api:
            self.assertTrue(open_behind.carried(self.loop, self.st, 7, NEW))
            self.assertEqual(api.call_count, 1)

    def test_a_late_answer_never_lands_on_a_new_hand_over(self):
        # Review on #3118 (F1): a hand-over that replaces the mark while the commit is being read
        # keeps its own (empty) answers; the late one is dropped.
        self.real_owe(self.loop, 7, OLD)
        self.st.kv_set(self.st.dir / open_behind.MARKS,
                       {"7": {"head": OLD, "at": time.time() - 60}})

        def read(loop, head):
            open_behind._mark(self.st, 7, OLD)          # the step hands the head over again
            return OLD
        with mock.patch.object(open_behind, "_first_parent", side_effect=read):
            self.assertTrue(open_behind.carried(self.loop, self.st, 7, NEW))
        mark = self.st.kv_get(self.st.dir / open_behind.MARKS, {})["7"]
        self.assertNotIn("merges", mark)

    def test_the_kept_answers_are_the_newest_heads(self):
        # Review on #3118 (F1): at most MERGES_KEPT heads, the oldest dropped first.
        self.real_owe(self.loop, 7, OLD)
        self.st.kv_set(self.st.dir / open_behind.MARKS, {"7": {"head": OLD, "at": time.time()}})
        heads = ["%040x" % i for i in range(1, open_behind.MERGES_KEPT + 3)]
        with mock.patch.object(open_behind, "_first_parent", return_value=""):
            for head in heads:
                self.assertFalse(open_behind.carried(self.loop, self.st, 7, head))
        kept = self.st.kv_get(self.st.dir / open_behind.MARKS, {})["7"]["merges"]
        self.assertEqual(list(kept), heads[-open_behind.MERGES_KEPT:])

    def test_a_moved_or_unreadable_pr_is_left_to_the_sweep(self):
        for live in (None, pr(NEW)):
            with self.subTest(live=live):
                self.kick.reset_mock()
                self.assertEqual(self.step(live), "")
                self.kick.assert_not_called()
                self.assertFalse(open_behind.pending(self.st, 7, OLD))

    def test_the_watchdog_runs_the_step(self):
        with mock.patch.object(open_behind, "run") as step:
            open_behind.from_watchdog([self.loop], f"7:{OLD}")
        step.assert_called_once()
        self.assertEqual(step.call_args.args[2:], (7, OLD))


if __name__ == "__main__":
    unittest.main()
