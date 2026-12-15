"""On a loop the sweep is the only ears of, the sweep hands the fixer's gate the change request
GitHub's webhook would have (#2966, slice 1).

The gate decides, as it does for a webhook: a fix turn, or a ruling in its place. The gateway
taking the event is not the gate deciding it, so the delivery stays owed until the gate says
it decided (``verdict_delivery``), and is made again until then.

On such a loop the sweep never queues a fix turn itself. Its two own enqueues (the owed turn,
#2759, and the retry of one that ran out of steps) skip the gate's decisions, which is what
six findings on #3084 came down to. A verdict the gate decided that nothing came of goes back
to the gate. The real gate is run from the delivery in tests/test_sweep_fixer_gate.py.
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
from diaktoros import util, verdict_delivery, watch_sweep_ingress  # noqa: E402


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
        """Accepted, the gate delayed or lost: delivered again at every sweep, and nothing is
        queued around it (TEST mode: no other wait), so an operator's pending escalation is
        still there for the gate when it runs."""
        escalate_pending.record(self.st, 7, reason="stuck", head=fg.HEAD)
        for sweeps in (1, 2, 3):
            self.swept()
            self.assertEqual((len(self.sent), self.queued), (sweeps, []))
        self.assertIsNotNone(escalate_pending.get(self.st, 7))

    def test_a_gate_that_decides_at_once_is_delivered_once(self):
        self.gate_runs = True
        self.swept(grace_s=36000)
        self.swept(grace_s=36000)
        self.assertEqual((len(self.sent), self.queued), (1, []))
        self.swept([verdict(rid=6)], grace_s=36000)                 # a new verdict: its own
        self.assertEqual(self.sent[-1], ("one-fix", "pull_request_review", 6, 7))

    def test_decided_with_nothing_come_of_it_goes_back_to_the_gate_and_is_never_queued(self):
        """The gate decided to fix and its enqueue failed, say. On a webhook loop the sweep
        queues that turn itself. Here it forgets the delivery, and the gate gets the verdict
        again: every decision the gate makes is made again too (TEST mode: no wait)."""
        self.gate_runs = True
        self.swept()                                # delivered and decided; no turn exists
        self.swept()                                # the sweep finds it owed a turn
        self.assertEqual((len(self.sent), self.queued), (1, []))
        self.swept()                                # and the gate has it again
        self.assertEqual((len(self.sent), self.queued), (2, []))

    def test_decided_with_a_fix_turn_at_the_head_is_left_alone(self):
        self.gate_runs = True
        self.swept()
        self.turn("pending", head=fg.HEAD)          # the gate's own enqueue
        self.swept()
        self.swept()
        self.assertEqual((len(self.sent), self.queued), (1, []))

    def test_a_webhook_loop_is_sent_nothing_and_keeps_its_own_enqueue(self):
        self.ingress("repo-hooks")
        self.arm(grace_s=36000)
        self.swept(grace_s=36000)
        self.assertEqual((self.sent, self.queued), ([], []))
        self.swept()                                # its backstop, behind GitHub's event
        self.assertEqual((self.sent, len(self.queued)), ([], 1))

    def test_an_approval_or_a_loop_with_no_fixer_is_sent_nothing(self):
        self.swept([{**verdict(), "state": "APPROVED"}])
        later = {**verdict(rid=6), "state": "DISMISSED"}             # the latest word is not
        sweep = types.SimpleNamespace(loop=self.loop, st=self.st, watch={}, current_heads={})
        with mock.patch.object(watch_sweep_ingress.routes, "fire", self.fire):
            self.assertIsNone(watch_sweep_ingress.deliver_verdict(   # a change request
                sweep, fg.LIVE, 7, fg.HEAD, [verdict(), later], later))
        self.loop["seats"].pop("fixer")
        self.swept()
        self.assertEqual(self.sent, [])

    def test_no_turn_that_ran_out_of_steps_is_retried_by_the_sweep_there(self):
        """Refusing, undecided or decided: the retry skips the gate, so it is not made."""
        self.gateway = False
        with mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue", return_value="enqueued") as retry:
            self.swept()
            self.swept()
            self.gateway = self.gate_runs = True
            self.swept()                            # taken and decided
            self.swept()
            self.assertEqual((self.queued, retry.call_count), ([], 0))
            self.ingress("repo-hooks")              # where it is a backstop, it still is
            self.swept()
            self.assertEqual(retry.call_count, 1)

    def test_neither_enqueue_acts_on_a_sweep_loop_however_it_is_reached(self):
        c = types.SimpleNamespace(loop=self.loop, st=self.st, watch={}, now=time.time(),
                                  current_heads={"7": {"first_seen_at": 0.0}})
        with mock.patch.object(rescue.rfh.watchdog.watch_mode, "TEST", True), \
                mock.patch.object(fix_rescue, "owed", return_value=True), \
                mock.patch.object(fix_rescue, "queue") as owed_turn, \
                mock.patch.object(fix_retry, "owed", return_value="run-1"), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch.object(fix_retry, "queue") as retry:
            self.assertFalse(rescue.rfh.watchdog._rescued_fix(c, 7, fg.HEAD, 99, verdict()))
            self.assertTrue(rescue.rfh.watchdog._retried_fix(c, 7, fg.HEAD, verdict()))  # to the
        self.assertEqual((owed_turn.call_count, retry.call_count), (0, 0))  # gate, #3101: queued by neither

    def test_dropped_by_a_gate_paused_and_armed_again_before_the_gateway_answers(self):
        """No timestamp can order that. The gate did not decide, so it is owed."""
        def gateway(*args, **kwargs):
            watch_sweep_ingress.pause(self.st)      # the gate runs now, finds the loop paused
            watch_sweep_ingress.arm(self.st)        # and drops the event; then the operator arms
            return Base.fire(self, *args, **kwargs)
        self.fire = gateway
        self.swept()
        del self.fire
        self.swept()
        self.assertEqual((len(self.sent), self.queued), (2, []))

    def test_a_pause_that_lands_during_the_sweep_sends_and_queues_nothing(self):
        app_ingress.set_paused(self.st, True)       # TEST mode reads every loop as armed at start
        self.swept()
        self.assertEqual((self.sent, self.queued), ([], []))

    def test_a_delivery_that_cannot_be_recorded_as_owed_is_not_made(self):
        with mock.patch.object(verdict_delivery, "owe", side_effect=OSError("disk full")):
            self.swept()
        self.assertEqual((self.sent, self.queued), ([], []))


class TheRecord(Base):
    def test_a_gate_one_sweep_behind_still_clears_the_verdict(self):
        """A verdict delivered again keeps its token, so the gate that decides the earlier
        delivery after the next one went out has decided it."""
        first = (self.swept(), self.token)[1]
        self.swept()                                # again, before the first gate finished
        self.assertEqual(self.token, first)
        verdict_delivery.concluded(self.loop, 7, first)
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_an_old_verdicts_late_decision_does_not_clear_a_newer_one(self):
        self.swept()
        old, _ = self.token, self.swept([verdict(rid=6)])
        self.assertNotEqual(self.token, old)
        verdict_delivery.concluded(self.loop, 7, old)
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 6, fg.HEAD))
        self.assertNotEqual(verdict_delivery.owe(self.loop, 7, 6, "b" * 40), self.token)  # a head

    def test_a_record_nobody_can_read_is_owed(self):
        self.gate_runs = True
        self.swept()
        path = verdict_delivery._path(self.loop, 7)
        path.parent.mkdir(parents=True, exist_ok=True)
        for junk in ("{not json", "[5]", f'[5, "{fg.HEAD}", 9, 1.0, false]',
                     f'[5, "{fg.HEAD}", "t", 1.0]', f'[5, "{fg.HEAD}", "t", 1.0, 0]'):
            path.write_text(junk)
            self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD), junk)
            self.assertFalse(verdict_delivery.waiting(self.loop, 7, 5, fg.HEAD), junk)
        self.assertIsInstance(verdict_delivery.owe(self.loop, 7, 5, fg.HEAD), str)  # not its 9
        path.write_text(json.dumps([4, fg.HEAD, "t", 1.0, False]))  # another verdict's
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))
        verdict_delivery.concluded(self.loop, 7, "not-its-token")   # only its own delivery's
        self.assertTrue(path.exists())

    def test_waiting_on_a_fix_is_owed_and_says_so_until_the_gate_answers_otherwise(self):
        token = verdict_delivery.owe(self.loop, 7, 5, fg.HEAD)
        said = lambda: (verdict_delivery.owed(self.loop, 7, 5, fg.HEAD),  # noqa: E731
                        verdict_delivery.waiting(self.loop, 7, 5, fg.HEAD))
        self.assertEqual(said(), (True, False))
        verdict_delivery.concluded(self.loop, 7, token, decided=False, now_waiting=True)
        self.assertEqual(said(), (True, True))
        self.assertFalse(verdict_delivery.waiting(self.loop, 7, 6, fg.HEAD))      # its own only
        self.assertFalse(verdict_delivery.waiting(self.loop, 7, 5, "b" * 40))
        self.assertEqual(verdict_delivery.owe(self.loop, 7, 5, fg.HEAD), token)   # kept by a
        self.assertEqual(said(), (True, True))                                    # redelivery
        verdict_delivery.concluded(self.loop, 7, token, decided=False, now_waiting=False)
        self.assertEqual(said(), (True, False))
        verdict_delivery.wait()                     # one gate run waited
        verdict_delivery.begin()                    # the next, in the same process, has not
        verdict_delivery.answered(self.loop, 7, token)
        self.assertEqual(said(), (True, False))
        verdict_delivery.concluded(self.loop, 7, token)
        self.assertEqual(said(), (False, False))


for _class in (Base, Delivered, TheRecord):
    for _name in dir(rescue.SweepQueuesIt):                # the fixture's own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)
del _class                                                 # not collected a second time

if __name__ == "__main__":
    unittest.main()
