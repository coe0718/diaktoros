"""On a loop the sweep is the only ears of, the sweep hands the fixer's gate the change request
GitHub's webhook would have (#2966, slice 1).

The gate decides, as it does for a webhook: a fix turn, or a ruling in its place. The sweep's
own enqueue of an owed fix turn (#2759) stays what it is on any loop, a backstop behind the
gate: it never runs for a verdict the gate has not had, and neither it nor the retry of a turn
that ran out of steps queues anything on a paused loop.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import json
import pathlib
import sys
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fix_rescue as rescue  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
from diaktoros import app_ingress, config, escalate_pending, fix_rescue, fix_retry  # noqa: E402
from diaktoros import gate, util, watch_sweep_ingress  # noqa: E402

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import gate_fixer  # noqa: E402


def verdict(body: str = "F1: src/a.py:3: off by one\n", rid: int = 5) -> dict:
    """A change request at the head, a minute old: a webhook loop's sweep leaves it alone."""
    return {**fg.verdict(rid), "body": body, "submitted_at": util.iso_at(time.time() - 60)}


class Base(rescue.SweepQueuesIt):
    def setUp(self):
        super().setUp()
        self.ingress("sweep")
        self.sent, self.gateway = [], True

    def ingress(self, how: str):
        """As configured on disk too: the gate the sweep wakes loads the loop itself."""
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "ingress": how}))
        self.loop = config.load_id("one")

    def fire(self, route, event, payload, tag, host=None, **_):
        self.sent.append((route, event, payload["review"]["id"], payload["pull_request"]["number"]))
        return self.gateway

    def swept(self, reviews, **how):
        with mock.patch.object(fix_rescue, "queue", side_effect=lambda *a: self.queued.append(a)):
            return self.sweep(reviews, fire=self.fire, **how)


class Delivered(Base):
    def test_the_gate_gets_the_verdict_at_the_first_sweep_and_once(self):
        self.swept([verdict()], grace_s=36000)
        self.assertEqual(self.sent, [("one-fix", "pull_request_review", 5, 7)])
        self.swept([verdict()], grace_s=36000)
        self.assertEqual((len(self.sent), self.queued), (1, []))
        self.swept([verdict(rid=6)], grace_s=36000)                 # a new verdict: its own
        self.assertEqual(self.sent[-1], ("one-fix", "pull_request_review", 6, 7))

    def test_a_webhook_loop_is_sent_nothing_by_the_sweep(self):
        self.ingress("repo-hooks")
        self.arm(grace_s=36000)
        self.swept([verdict()], grace_s=36000)
        self.assertEqual((self.sent, self.queued), ([], []))

    def test_an_approval_or_a_loop_with_no_fixer_is_sent_nothing(self):
        self.swept([{**verdict(), "state": "APPROVED"}])
        later = {**verdict(rid=6), "state": "DISMISSED"}             # the latest word is not
        sweep = types.SimpleNamespace(loop=self.loop, st=self.st, watch={}, current_heads={})
        with mock.patch.object(watch_sweep_ingress.routes, "fire", self.fire):
            self.assertFalse(watch_sweep_ingress.deliver_verdict(    # a change request
                sweep, fg.LIVE, 7, fg.HEAD, [verdict(), later], later))
        self.loop["seats"].pop("fixer")
        self.swept([verdict()])
        self.assertEqual(self.sent, [])

    def test_a_gateway_that_did_not_take_it_is_asked_again_and_never_queued_around(self):
        """Review of #3084, F1: the sweep's own enqueue skips the gate's decisions, so on a
        sweep loop it waits for the gate to have had the verdict (TEST mode: no other wait)."""
        self.gateway = False
        self.swept([verdict()])
        self.swept([verdict()])
        self.assertEqual((len(self.sent), self.queued), (2, []))
        self.gateway = True
        self.swept([verdict()])                                     # taken: recorded
        self.swept([verdict()])                                     # and now the backstop
        self.assertEqual((len(self.sent), len(self.queued)), (3, 1))

    def test_a_delivery_from_before_the_last_arm_is_owed_again(self):
        """The gate drops what reaches it while the loop is paused; it decided nothing."""
        self.swept([verdict()])
        watch = self.st.watch()
        watch[watch_sweep_ingress.VERDICTS]["7"][2] -= 100          # delivered a while ago,
        self.st.watch_save(watch)
        watch_sweep_ingress.pause(self.st)                          # then paused and armed
        watch_sweep_ingress.arm(self.st)
        self.swept([verdict()])
        self.assertEqual(len(self.sent), 2)
        self.swept([verdict()])
        self.assertEqual(len(self.sent), 2, "once per arming")

    def test_a_pause_that_lands_during_the_sweep_sends_nothing(self):
        app_ingress.set_paused(self.st, True)       # TEST mode reads every loop as armed at start
        self.swept([verdict()])
        self.assertEqual((self.sent, self.queued), ([], []))


class TheGateDecides(Base):
    """F1, end to end: the sweep's delivery runs the real fixer gate."""

    def fire(self, route, event, payload, tag, host=None, **_):
        super().fire(route, event, payload, tag)
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()) as err, \
                mock.patch.object(gate_fixer.gh, "pr", return_value=fg.LIVE), \
                mock.patch.object(gate_fixer.gate, "fetch_reviews", return_value=self.reviews), \
                mock.patch.object(gate_fixer.gate, "drain_seat"), \
                mock.patch.object(gate, "enqueue_isolated", self.enqueue), \
                mock.patch.object(gate, "breach", self.breach), \
                mock.patch.object(gate_fixer.observer, "notify"), \
                mock.patch.object(gate_fixer.observer, "verified_base_sha",
                                  side_effect=lambda loop, pr: (pr.get("base") or {}).get("sha")), \
                mock.patch.object(gate_fixer.observer, "base_tip", return_value=""), \
                self.assertRaises(SystemExit):
            gate_fixer.main()
        self.said = err.getvalue()
        return True

    def decided(self, review: dict, woken: bool = False, **how):
        self.reviews = [review]
        self.enqueue = mock.Mock(return_value="enqueued")
        self.breach = mock.Mock(return_value="new")
        with mock.patch.object(app_ingress, "woken_by_repo_hook", return_value=woken):
            self.swept(self.reviews, **(how or {"grace_s": 36000}))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.queued, [], "the sweep queued a turn around the gate")

    def test_an_ordinary_change_request_is_queued_for_the_fixer_by_the_gate(self):
        self.decided(verdict())
        self.enqueue.assert_called_once()
        self.assertEqual(self.enqueue.call_args.args[1:4], ("fixer", 7, fg.HEAD))
        self.breach.assert_not_called()

    def test_an_operators_pending_escalation_is_taken_and_no_fix_is_queued(self):
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.decided(verdict())
        self.enqueue.assert_not_called()
        self.assertEqual(self.breach.call_args.args[3:6], (fg.HEAD, 1, "escalated: stuck on scope"))
        self.assertIsNone(escalate_pending.get(self.st, 7))
        self.assertIn("pending escalation taken", self.said)

    def test_a_finding_that_names_the_prs_own_work_goes_for_a_ruling(self):
        self.decided(verdict("F1: needs a PR first: #7 must land before this can\n"))
        self.enqueue.assert_not_called()
        self.assertIn("a blocking finding names #7", self.breach.call_args.args[5])

    def test_a_loop_paused_by_the_time_the_gate_runs_decides_nothing(self):
        app_ingress.set_paused(self.st, True)
        with mock.patch.object(watch_sweep_ingress, "snapshot", return_value=(False, None)):
            self.decided(verdict(), woken=True, grace_s=None)   # the sweep read it before
        self.enqueue.assert_not_called()
        self.breach.assert_not_called()
        self.assertIn("is paused", self.said)


class OnlyWhileArmed(Base):
    """F2: the sweep's own two enqueues, and a pause that lands after its checks."""

    def test_a_pause_inside_the_owed_check_queues_no_rescue(self):
        self.swept([verdict()])                     # the gate has had it; TEST mode: no wait
        real = fix_rescue.owed

        def owed(*args):
            app_ingress.set_paused(self.st, True)
            return real(*args)
        with mock.patch.object(fix_rescue, "owed", side_effect=owed):
            self.swept([verdict()])
        self.assertEqual(self.queued, [])
        app_ingress.set_paused(self.st, False)
        self.swept([verdict()])
        self.assertEqual(len(self.queued), 1)

    def test_a_paused_loop_gets_no_retry_of_a_turn_that_ran_out_of_steps(self):
        for paused, calls in ((True, 0), (False, 1)):
            app_ingress.set_paused(self.st, paused)
            with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                    mock.patch.object(fix_retry, "cap_room", return_value=True), \
                    mock.patch.object(fix_rescue, "owed", return_value=False), \
                    mock.patch.object(fix_retry, "queue", return_value="enqueued") as queue:
                self.sweep([verdict()], fire=lambda *a, **k: False)
            self.assertEqual(queue.call_count, calls, f"paused={paused}")

    def test_the_read_and_the_enqueue_are_one_step_under_the_state_lock(self):
        sweep, seen = types.SimpleNamespace(loop=self.loop, st=self.st), []

        def queue():
            seen.append(bool(getattr(state_held(), "paths", {}).get(str(self.st.dir / LOCK))))
            return "enqueued"
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        app_ingress.set_paused(self.st, True)
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue),
                         "not queued: the loop is paused")
        sweep.loop = {**self.loop, "ingress": "repo-hooks"}  # no flag on repo hooks: always
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        self.assertEqual(seen, [True, False])


def state_held():
    from diaktoros import state
    return state._HELD


LOCK = __import__("diaktoros.state", fromlist=["STATE_LOCK"]).STATE_LOCK

for _class in (Delivered, TheGateDecides, OnlyWhileArmed):
    for _name in dir(rescue.SweepQueuesIt):                # the fixture's own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del Base, _class                                           # not collected a second time

if __name__ == "__main__":
    unittest.main()
