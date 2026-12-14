"""On a loop the sweep is the only ears of, the sweep hands the fixer's gate the change request
GitHub's webhook would have (#2966, slice 1).

The gate decides, as it does for a webhook: a fix turn, or a ruling in its place. The gateway
taking the event is not the gate deciding it, so the delivery stays owed until the gate says
it decided (``verdict_delivery``), and is made again until then. The sweep's own enqueues of a
fix turn (the owed turn, #2759, and the retry of one that ran out of steps) stay a backstop
behind the gate: neither runs for a verdict the gate has not decided, nor on a paused loop.
The real gate is run from the delivery in tests/test_sweep_fixer_gate.py.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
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
from diaktoros import state, util, verdict_delivery, watch_sweep_ingress  # noqa: E402


def verdict(body: str = "F1: src/a.py:3: off by one\n", rid: int = 5) -> dict:
    """A change request at the head, a minute old: a webhook loop's sweep leaves it alone."""
    return {**fg.verdict(rid), "body": body, "submitted_at": util.iso_at(time.time() - 60)}


class Base(rescue.SweepQueuesIt):
    def setUp(self):
        super().setUp()
        self.ingress("sweep")
        self.sent, self.gateway, self.gate_runs = [], True, False

    def ingress(self, how: str):
        """As configured on disk too: the gate the sweep wakes loads the loop itself."""
        path = config.config_dir() / "one.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "ingress": how}))
        self.loop = config.load_id("one")

    def fire(self, route, event, payload, tag, host=None, **_):
        """The gateway: it takes the event (or not). Whether the gate has run is another
        matter, ``gate_runs``; by default it has not yet."""
        self.sent.append((route, event, payload["review"]["id"], payload["pull_request"]["number"]))
        self.token = payload[verdict_delivery.FIELD]
        if self.gateway and self.gate_runs:
            self.decide()
        return self.gateway

    def decide(self):
        """The gate ran and decided the last delivery (its real run: the other test file)."""
        verdict_delivery.concluded(self.loop, 7, self.token)

    def swept(self, reviews=None, **how):
        with mock.patch.object(fix_rescue, "queue", side_effect=lambda *a: self.queued.append(a)):
            return self.sweep(reviews or [verdict()], fire=self.fire, **how)


class Delivered(Base):
    def test_the_gate_gets_the_verdict_at_the_first_sweep(self):
        self.swept(grace_s=36000)
        self.assertEqual(self.sent, [("one-fix", "pull_request_review", 5, 7)])
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_taken_by_the_gateway_is_not_decided_by_the_gate(self):
        """Review of #3084, round 2 F1: accepted, the gate delayed or lost. An operator's
        pending escalation must still be there for the gate, so the sweep queues nothing
        around it (TEST mode: no other wait) and delivers again."""
        escalate_pending.record(self.st, 7, reason="stuck", head=fg.HEAD)
        for sweeps in (1, 2, 3):
            self.swept()
            self.assertEqual((len(self.sent), self.queued), (sweeps, []))
        self.assertIsNotNone(escalate_pending.get(self.st, 7))
        escalate_pending.take(self.st, 7)           # the gate runs at last, and takes it
        self.decide()
        self.swept()                                # decided: not delivered again, and from
        self.assertEqual((len(self.sent), len(self.queued)), (3, 1))   # here the sweep's own

    def test_a_gate_one_sweep_behind_still_clears_the_verdict(self):
        """Round 3 F5: a verdict delivered again keeps its token, so the gate that decides the
        earlier delivery after the next one went out has decided it. Its fix turn was not
        queued (say the enqueue failed): the backstop is the sweep's again, as promised."""
        first = (self.swept(), self.token)[1]
        self.swept()                                # again, before the first gate finished
        self.assertEqual(self.token, first)
        verdict_delivery.concluded(self.loop, 7, first)
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))
        self.swept()
        self.assertEqual((len(self.sent), len(self.queued)), (2, 1))

    def test_an_old_verdicts_late_decision_does_not_clear_a_newer_one(self):
        self.swept()
        old, _ = self.token, self.swept([verdict(rid=6)])
        self.assertNotEqual(self.token, old)
        verdict_delivery.concluded(self.loop, 7, old)
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 6, fg.HEAD))
        self.assertNotEqual(verdict_delivery.owe(self.loop, 7, 6, "b" * 40), self.token)  # a head

    def test_a_gate_that_decides_at_once_is_delivered_once(self):
        self.gate_runs = True
        self.swept(grace_s=36000)
        self.swept(grace_s=36000)
        self.assertEqual((len(self.sent), self.queued), (1, []))
        self.swept([verdict(rid=6)], grace_s=36000)                 # a new verdict: its own
        self.assertEqual(self.sent[-1], ("one-fix", "pull_request_review", 6, 7))

    def test_a_webhook_loop_is_sent_nothing_by_the_sweep(self):
        self.ingress("repo-hooks")
        self.arm(grace_s=36000)
        self.swept(grace_s=36000)
        self.assertEqual((self.sent, self.queued), ([], []))
        self.swept()                                # and its backstop needs no delivery
        self.assertEqual((self.sent, len(self.queued)), ([], 1))

    def test_an_approval_or_a_loop_with_no_fixer_is_sent_nothing(self):
        self.swept([{**verdict(), "state": "APPROVED"}])
        later = {**verdict(rid=6), "state": "DISMISSED"}             # the latest word is not
        sweep = types.SimpleNamespace(loop=self.loop, st=self.st, watch={}, current_heads={})
        with mock.patch.object(watch_sweep_ingress.routes, "fire", self.fire):
            self.assertFalse(watch_sweep_ingress.deliver_verdict(    # a change request
                sweep, fg.LIVE, 7, fg.HEAD, [verdict(), later], later))
        self.loop["seats"].pop("fixer")
        self.swept()
        self.assertEqual(self.sent, [])

    def test_a_gateway_that_refuses_is_asked_again_and_nothing_is_queued_or_retried(self):
        """Round 2 F3: the retry of a turn that ran out of steps waits for the gate too."""
        self.gateway = False
        with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue", return_value="enqueued") as retry:
            self.swept()
            self.swept()
            self.assertEqual((len(self.sent), self.queued, retry.call_count), (2, [], 0))
            self.gateway = self.gate_runs = True
            self.swept()                            # taken and decided
            self.assertEqual(retry.call_count, 0)
            self.swept()
            self.assertEqual((len(self.sent), retry.call_count), (3, 1))

    def test_dropped_by_a_gate_paused_and_armed_again_before_the_gateway_answers(self):
        """Round 2 F4: no timestamp can order that. The gate did not decide, so it is owed."""
        def gateway(*args, **kwargs):
            watch_sweep_ingress.pause(self.st)      # the gate runs now, finds the loop paused
            watch_sweep_ingress.arm(self.st)        # and drops the event; then the operator arms
            return Base.fire(self, *args, **kwargs)
        self.fire = gateway
        self.swept()
        del self.fire
        self.swept()
        self.assertEqual((len(self.sent), self.queued), (2, []))

    def test_neither_backstop_acts_on_an_undecided_verdict_if_it_is_ever_reached(self):
        """The sweep does not get that far (above). Each refuses on its own as well."""
        c = types.SimpleNamespace(loop=self.loop, st=self.st, watch={}, now=time.time(),
                                  current_heads={"7": {"first_seen_at": 0.0}})
        with mock.patch.object(rescue.rfh.watchdog.watch_mode, "TEST", True), \
                mock.patch.object(fix_rescue, "owed", return_value=True), \
                mock.patch.object(fix_rescue, "queue") as owed_turn, \
                mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue") as retry:
            self.assertFalse(rescue.rfh.watchdog._rescued_fix(c, 7, fg.HEAD, 99, verdict()))
            self.assertFalse(rescue.rfh.watchdog._retried_fix(c, 7, fg.HEAD, verdict()))
        self.assertEqual((owed_turn.call_count, retry.call_count), (0, 0))

    def test_a_pause_that_lands_during_the_sweep_sends_and_queues_nothing(self):
        app_ingress.set_paused(self.st, True)       # TEST mode reads every loop as armed at start
        self.swept()
        self.assertEqual((self.sent, self.queued), ([], []))

    def test_a_delivery_that_cannot_be_recorded_as_owed_is_not_made(self):
        with mock.patch.object(verdict_delivery, "owe", side_effect=OSError("disk full")):
            self.swept()
        self.assertEqual((self.sent, self.queued), ([], []))

    def test_a_record_nobody_can_read_is_owed(self):
        self.gate_runs = True
        self.swept()
        path = verdict_delivery._path(self.loop, 7)
        path.parent.mkdir(parents=True, exist_ok=True)
        for junk in ("{not json", "[5]", f'[5, "{fg.HEAD}", 9, 1.0]', f'[5, "{fg.HEAD}", "t"]'):
            path.write_text(junk)
            self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD), junk)
        self.assertIsInstance(verdict_delivery.owe(self.loop, 7, 5, fg.HEAD), str)  # not its 9
        path.write_text(json.dumps([4, fg.HEAD, "t", 1.0]))         # another verdict's
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))
        verdict_delivery.concluded(self.loop, 7, "not-its-token")   # only its own delivery's
        self.assertTrue(path.exists())


class OnlyWhileArmed(Base):
    """Round 1 F2: the sweep's own two enqueues, and a pause that lands after its checks."""

    def setUp(self):
        super().setUp()
        self.gate_runs = True
        self.swept()                                # the gate has decided; TEST mode: no wait

    def test_a_pause_inside_the_owed_check_queues_no_rescue(self):
        real = fix_rescue.owed

        def owed(*args):
            app_ingress.set_paused(self.st, True)
            return real(*args)
        with mock.patch.object(fix_rescue, "owed", side_effect=owed):
            self.swept()
        self.assertEqual(self.queued, [])
        app_ingress.set_paused(self.st, False)
        self.swept()
        self.assertEqual(len(self.queued), 1)

    def test_a_paused_loop_gets_no_retry_of_a_turn_that_ran_out_of_steps(self):
        for paused, calls in ((True, 0), (False, 1)):
            app_ingress.set_paused(self.st, paused)
            with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                    mock.patch.object(fix_retry, "cap_room", return_value=True), \
                    mock.patch.object(fix_rescue, "owed", return_value=False), \
                    mock.patch.object(fix_retry, "queue", return_value="enqueued") as queue:
                self.swept()
            self.assertEqual(queue.call_count, calls, f"paused={paused}")

    def test_the_read_and_the_enqueue_are_one_step_under_the_state_lock(self):
        sweep, seen = types.SimpleNamespace(loop=self.loop, st=self.st), []

        def queue():
            seen.append(bool(state._HELD.paths.get(str(self.st.dir / state.STATE_LOCK))))
            return "enqueued"
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        app_ingress.set_paused(self.st, True)
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue),
                         "not queued: the loop is paused")
        sweep.loop = {**self.loop, "ingress": "repo-hooks"}  # no flag on repo hooks: always
        self.assertEqual(watch_sweep_ingress.while_armed(sweep, queue), "enqueued")
        self.assertEqual(seen, [True, False])


for _class in (Base, Delivered, OnlyWhileArmed):
    for _name in dir(rescue.SweepQueuesIt):                # the fixture's own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
