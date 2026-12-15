"""On a sweep loop a fix turn that ran out of steps gets its one retry through the fixer's gate
(#3101).

The sweep queues no fix turn of its own there (#2966), and the gate's own turn key only answers
"duplicate failed" for a turn that ran. So the sweep hands the change request to the gate once
more, and the gate, after every decision it makes for a first delivery, asks the ledger whether
the turn at this head ran out of steps and queues under the retry's key.

On ``test_sweep_fixer_gate``'s fixture: the real sweep, the real ``gate_fixer.main``, the real
ledger read (``fix_retry.owed``). Only the enqueue is recorded.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import pathlib
import sqlite3
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_sweep_fixer_gate as gated  # noqa: E402
from diaktoros import app_ingress, escalate_pending, fix_retry, verdict_delivery  # noqa: E402

verdict = gated.verdict
RETRY = "nudged:5"


class Retry(gated.TheGateDecides):
    def setUp(self):
        super().setUp()
        self.enqueue.side_effect = self.enqueued

    def enqueued(self, loop, seat, number, head, *, turn_key="", **_):
        """The ledger's own answer: a row under that key at that head, once."""
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            there = con.execute("SELECT state FROM runs WHERE pr=? AND head=? AND seat=? AND "
                                "COALESCE(turn_key, '')=?", (number, head, seat, turn_key)).fetchone()
        if there:
            return f"duplicate {there[0]}"
        self.turn("pending", head=head, seat=seat, key=turn_key)
        return "enqueued"

    def keys(self) -> list:
        return [call.kwargs.get("turn_key", "") for call in self.enqueue.call_args_list]

    def ran_out(self, rid: int = 5):
        """The gate's turn for the verdict ran, was nudged at the step cap, and ended having
        written nothing."""
        self.decided(verdict(rid=rid))
        self.assertEqual(self.keys(), [""])
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='failed', error='exit 1', nudged=1, verdict_id=? "
                        "WHERE head=? AND COALESCE(turn_key, '')=''", (rid, fg.HEAD))

    def sweeps(self, count: int = 4):
        for _ in range(count):                      # TEST mode: no wait on anything
            self.swept(self.reviews)

    def test_it_is_queued_once_by_the_gate_under_the_retrys_key(self):
        self.ran_out()
        self.sweeps()
        self.assertEqual(self.keys(), ["", RETRY])
        self.assertEqual((len(self.sent), self.queued), (2, []))       # handed back once
        self.assertEqual(self.enqueue.call_args.args[1:4], ("fixer", 7, fg.HEAD))
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))
        self.breach.assert_not_called()

    def test_a_first_delivery_and_a_turn_that_did_not_run_out_get_the_gates_own_key(self):
        self.decided(verdict())
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), ([""], 1))
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:   # failed, never nudged
            con.execute("UPDATE runs SET state='failed', error='exit 1', verdict_id=5")
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), ([""], 1))

    def test_an_escalation_asked_for_after_it_ran_out_is_taken_and_no_retry_is_queued(self):
        self.ran_out()
        escalate_pending.record(self.st, 7, reason="stuck on scope", head=fg.HEAD)
        self.sweeps()
        self.assertEqual(self.keys(), [""])
        self.assertEqual(self.breach.call_args.args[5], "escalated: stuck on scope")
        self.assertEqual(len(self.sent), 2)         # and the gate is not asked again and again

    def test_a_finding_that_names_the_pull_requests_own_work_is_ruled_on_not_retried(self):
        self.decided(verdict("F1: needs a PR first: #7 must land before this can\n"))
        self.breach.reset_mock()                    # the first delivery's own ruling
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, attempts, "
                        "error, created, updated, turn_key, push_admitted, retries, nudged, "
                        "verdict_id) VALUES ('rx', 'dx', ?, 7, ?, 'fixer', 'failed', 0, 'exit 1', "
                        "1, 1, '', 1, 0, 1, 5)", (fg.REPO, fg.HEAD))
        self.sweeps()
        self.assertEqual(self.keys(), [])
        self.assertIn("a blocking finding names #7", self.breach.call_args.args[5])

    def test_no_room_under_the_fixers_daily_cap_and_nothing_is_handed_back_or_queued(self):
        self.ran_out()
        with mock.patch.object(fix_retry, "cap_room", return_value=False):
            self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), ([""], 1))
        self.sweeps()                               # tomorrow: room again
        self.assertEqual((self.keys(), len(self.sent)), (["", RETRY], 2))

    def test_room_at_the_sweep_and_none_left_at_the_gate_queues_nothing_and_is_decided(self):
        self.ran_out()
        with mock.patch.object(fix_retry, "cap_room", side_effect=[True, False]):
            self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), ([""], 2))
        self.assertIn("is not retried — the fixer's daily turn cap is reached", self.said)
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_paused_loop_gets_none_until_it_is_armed_again(self):
        self.ran_out()
        self.swept(self.reviews)                    # handed back; the delivery is the next sweep's
        app_ingress.set_paused(self.st, True)
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), ([""], 1))
        app_ingress.set_paused(self.st, False)
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), (["", RETRY], 2))

    def test_a_delivery_the_gateway_loses_is_made_again_until_the_gate_has_decided(self):
        self.ran_out()
        self.swept(self.reviews)
        fire = self.fire
        self.fire = lambda *a, **k: self.sent.append(a) or True       # taken; no gate runs
        self.sweeps(2)
        self.fire = fire
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), (["", RETRY], 4))

    def test_on_a_webhook_loop_the_gate_keeps_its_own_key_and_the_sweep_its_retry(self):
        """There the sweep queues the retry itself (#2789), a backstop behind GitHub's event.
        A webhook GitHub delivers twice must not become a second way to it."""
        with mock.patch.object(fix_retry, "owed", return_value="run-1") as owed:
            self.assertEqual(gated.gate_fixer._retry_key(self.loop, 7, fg.HEAD, verdict()), RETRY)
            self.ingress("repo-hooks")
            self.assertEqual(gated.gate_fixer._retry_key(self.loop, 7, fg.HEAD, verdict()), "")
        self.assertEqual(owed.call_count, 1)        # not even asked there

    def test_a_ledger_the_gate_cannot_read_leaves_the_retry_owed_until_it_can(self):
        """Review of #3130, F1. Unreadable is not "no retry owed": deciding so spent the one
        hand-back, and the retry was lost for good once the ledger read again."""
        self.ran_out()
        self.swept(self.reviews)                    # handed back
        fire, real = self.fire, fix_retry.owed

        def unread(*args, **kwargs):                # the ledger fails under the gate only
            with mock.patch.object(fix_retry, "owed", return_value=None):
                return fire(*args, **kwargs)
        self.fire = unread
        self.sweeps(2)
        self.assertEqual((self.keys(), len(self.sent)), ([""], 3))     # asked each sweep
        self.assertTrue(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))
        self.assertIn("the run ledger could not be read", self.said)
        self.fire = fire
        self.assertIs(fix_retry.owed, real)
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), (["", RETRY], 4))
        self.assertFalse(verdict_delivery.owed(self.loop, 7, 5, fg.HEAD))

    def test_a_retry_that_ran_out_too_is_not_retried(self):
        self.ran_out()
        self.sweeps()
        with contextlib.closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='failed', error='exit 1', nudged=1 "
                        "WHERE turn_key=?", (RETRY,))
        self.sweeps()
        self.assertEqual((self.keys(), len(self.sent)), (["", RETRY], 2))


class Handed(unittest.TestCase):
    def sweep(self, watch: dict):
        return types.SimpleNamespace(loop={"id": "one"}, watch=watch, current_heads={"7": {}})

    def handed(self, sweep, rid=5, head="a" * 40, owed="run-1"):
        with mock.patch.object(fix_retry, "owed", return_value=owed), \
                mock.patch.object(fix_retry, "cap_room", return_value=True), \
                mock.patch("diaktoros.config.host_path", return_value="/ledger"):
            return fix_retry.to_the_gate(sweep, 7, head, {"id": rid})

    def test_once_per_change_request_and_head_and_only_open_pull_requests_are_kept(self):
        sweep = self.sweep({"verdicts_delivered": {"7": [5, "a" * 40], "8": [1, "b" * 40]},
                            fix_retry.HANDED: {"9": [2, "c" * 40]}})
        self.assertTrue(self.handed(sweep))
        self.assertEqual(sweep.watch, {"verdicts_delivered": {"8": [1, "b" * 40]},
                                       fix_retry.HANDED: {"7": [5, "a" * 40]}})
        self.assertFalse(self.handed(sweep))
        self.assertTrue(self.handed(sweep, rid=6))          # another change request
        self.assertTrue(self.handed(sweep, rid=6, head="d" * 40))
        for owed in ("", None):                             # none owed, or a ledger unread
            self.assertFalse(self.handed(self.sweep({}), owed=owed))


for _name in dir(gated.TheGateDecides):                    # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(Retry):
        setattr(Retry, _name, None)

if __name__ == "__main__":
    unittest.main()
