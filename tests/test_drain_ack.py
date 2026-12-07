"""#1417: a confirmed drain reports ``started`` only with the gate's acknowledgement of its claim.

The real watchdog drain runs against the harness's fake GitHub, and its route POST runs the real
reviewer gate in process (``one_shot_action._run_reviewer``). The gate's isolated enqueue writes
the real run ledger with no worker; it is the one stand-in, so a test can make the gate decline
or hold. The interleavings are the #1407 review's rounds 4 to 6.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import sys
import unittest
import uuid
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402

from diaktoros import config, drain_ack, gate, observer, routes, run_supervisor  # noqa: E402
from diaktoros import one_shot_action as actions  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402


def submit(loop, seat, number, head, *, turn_key="", settle=0.0):
    """``gate.enqueue_isolated`` on the real run ledger, with no worker to spawn."""
    delivery = f"{loop['repo']}:{number}:{head}:{seat}" + (f":{turn_key}" if turn_key else "")
    return run_supervisor.Supervisor(run_supervisor.production_ledger()).submit(
        delivery, loop["repo"], number, head, seat, turn_key=turn_key)


class Fixture(unittest.TestCase):
    """A queued reviewer request for PR 7, and a confirmed drain whose POST runs the real gate."""

    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        self.fired = []
        for patch in (mock.patch("diaktoros.gate.hooks_read", return_value=(True, "")),
                      mock.patch.object(gate, "drain_seat"),
                      mock.patch.object(observer, "notify")):
            patch.start()
            self.addCleanup(patch.stop)
        t.reset(prs={"7": t.pr(7)})
        self.loop = config.load_id("widgets")
        self.st = state_mod.state_for(self.loop)
        self.key = f"{t.REPO}#7"
        self.st.queue_add("reviewer", self.key, t.HEAD_A, f"https://github.com/{t.REPO}/pull/7",
                          "seat busy")

    def through_gate(self, enqueue=submit, before=None, claim=None):
        """The route POST runs the real reviewer gate. ``before`` runs first (another path's
        interleaving); ``claim``, when given, replaces the payload's claim field."""
        def fire(route, event, payload, tag, host, on_attempt=None, on_unsent=None):
            self.fired.append(tag)
            on_attempt and on_attempt()
            if before:
                before()
            if claim is not None:
                payload = drain_ack.with_claim(payload, claim)
            with mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
                actions._run_reviewer(payload)
            return True
        return mock.patch.object(routes, "fire", side_effect=fire)

    def drain(self, **gate_kwargs):
        shown = actions.drain_snapshot(self.loop, "reviewer")
        with self.through_gate(**gate_kwargs):
            return actions.drain_confirmed(self.loop, "reviewer", shown)

    def run_id(self):
        from diaktoros.state import ledger
        # ledger.connect closes its connection (sqlite3's own ``with`` only commits).
        with ledger.connect(run_supervisor.production_ledger()) as con:
            return con.execute("SELECT id FROM runs WHERE repo=? AND pr=7 AND seat='reviewer'",
                               (t.REPO,)).fetchone()[0]

    def acks(self):
        path = self.st.dir / drain_ack.FILE
        return json.loads(path.read_text()) if path.exists() else {}


class DrainAck(Fixture):
    def test_a_scheduled_turn_acknowledges_the_claim_and_is_started_with_its_run(self):
        result = self.drain()
        self.assertEqual(self.fired, ["drain-review-7"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (True, "started", 1))
        [entry] = result["outcomes"]
        self.assertEqual(entry["outcome"], "started")
        self.assertIn(f"the gate scheduled run {self.run_id()} for head {t.HEAD_A[:7]}",
                      entry["why"])
        self.assertEqual(self.st.queue_items("reviewer"), {})
        self.assertEqual(self.acks(), {}, "the drain took its acknowledgement")

    def test_an_entry_replaced_then_removed_before_the_gate_is_not_started(self):
        # #1407 round 4: a newer request replaced the claim, another path removed it, then this
        # POST's gate ran. It schedules a turn, but not for this claim: no acknowledgement.
        def replace_then_remove():
            self.st.queue_add("reviewer", self.key, t.HEAD_A, "url", "a newer request")
            self.st.queue_pop("reviewer", self.key)
        result = self.drain(before=replace_then_remove)
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("another request replaced or removed this claim before the gate consumed it",
                      result["outcomes"][0]["why"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "partial", 0))
        self.assertEqual(self.acks(), {})

    def test_an_unrelated_same_head_run_is_not_a_start(self):
        # #1407 rounds 5 and 6: a direct event replaces the claim, queues its own same-head run
        # and removes its replacement. The ledger holds a run at this head, but it is not this
        # claim's: the drain never counts it.
        def direct_event():
            self.st.queue_add("reviewer", self.key, t.HEAD_A, "url", "a direct event")
            submit(self.loop, "reviewer", 7, t.HEAD_A)
            self.st.queue_pop("reviewer", self.key)
        result = self.drain(before=direct_event)
        self.assertTrue(self.run_id(), "an unrelated run is in the ledger at this head")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertEqual((result["ok"], result["status"], result["started"]), (False, "partial", 0))
        self.assertEqual(self.acks(), {})

    def test_a_declined_turn_writes_no_acknowledgement(self):
        result = self.drain(enqueue=lambda *a, **k: "duplicate failed")
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("the gate answered the request for head aaaaaaa: reviewer turn duplicate "
                      "failed; the queue now says: turn declined", result["outcomes"][0]["why"])
        self.assertEqual((result["status"], result["started"]), ("partial", 0))
        self.assertEqual(self.acks(), {})

    def test_a_held_turn_writes_no_acknowledgement(self):
        def no_runtime(*args, **kwargs):
            raise RuntimeError("no private runtime")
        result = self.drain(enqueue=no_runtime)
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertIn("isolated worker unavailable", result["outcomes"][0]["why"])
        self.assertEqual(self.acks(), {})

    def test_a_claim_the_queue_entry_does_not_carry_is_never_acknowledged(self):
        # Keyed by the claim: a forged or stale field matches no entry the gate observed. The
        # gate answers it with its reason, never as a start, and no drain takes that answer.
        forged = uuid.uuid4().hex
        result = self.drain(claim=forged)
        self.assertEqual([o["outcome"] for o in result["outcomes"]], ["not started"])
        self.assertEqual(list(self.acks()), [forged])
        self.assertIs(self.acks()[forged]["started"], False)
        self.assertNotIn("run", self.acks()[forged])

    def fixer_drain(self, pushes: bool):
        """A confirmed fixer drain whose POST runs the real fixer gate (``gate_fixer.main``)."""
        import contextlib
        import io
        from diaktoros import util
        t.reset(prs={"7": dict(t.pr(7), reviews=[t.review(t.REVIEWER)])})
        self.st.queue_pop("reviewer", self.key)
        self.st.queue_add("fixer", self.key, t.HEAD_A, "url", "seat busy")
        fixer = actions._script("gate_fixer")

        def fire(route, event, payload, tag, host, on_attempt=None, on_unsent=None):
            self.fired.append(tag)
            on_attempt and on_attempt()
            with mock.patch.object(fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
                    mock.patch.object(gate, "enqueue_isolated", side_effect=submit), \
                    contextlib.redirect_stdout(io.StringIO()), util.gate_call(), \
                    contextlib.suppress(SystemExit):
                fixer.main()
            return True
        shown = actions.drain_snapshot(self.loop, "fixer")
        with mock.patch.object(routes, "fire", side_effect=fire), \
                mock.patch.object(config, "unattended_fixer_push_enabled", return_value=pushes):
            return actions.drain_confirmed(self.loop, "fixer", shown)

    def test_the_fixer_gate_acknowledges_a_scheduled_turn_and_not_a_push_off_hold(self):
        held = self.fixer_drain(pushes=False)
        self.assertEqual([o["outcome"] for o in held["outcomes"]], ["not started"])
        self.assertIn("unattended fixer pushes are off", held["outcomes"][0]["why"])
        self.assertEqual(self.acks(), {})
        self.st.queue_pop("fixer", self.key)
        started = self.fixer_drain(pushes=True)
        self.assertEqual(self.fired, ["drain-fix-7", "drain-fix-7"])
        self.assertEqual([o["outcome"] for o in started["outcomes"]], ["started"])
        self.assertEqual((started["status"], started["started"]), ("started", 1))

    def test_only_a_32_character_hex_claim_is_read_from_a_payload(self):
        good = uuid.uuid4().hex
        self.assertEqual(drain_ack.claim_of(drain_ack.with_claim({"a": 1}, good)), good)
        for bad in (None, 7, "", good.upper(), good[:-1], good + "0", "g" * 32, [good]):
            with self.subTest(claim=bad):
                self.assertEqual(drain_ack.claim_of({drain_ack.FIELD: bad}), "")
        self.assertEqual(drain_ack.claim_of("not a payload"), "")

    def test_an_acknowledgement_is_taken_once_and_the_newest_are_kept(self):
        loop, st = self.loop, self.st
        claims = [uuid.uuid4().hex for _ in range(drain_ack.KEEP + 2)]
        with mock.patch.object(drain_ack, "_run_id", return_value="r1"):
            for claim in claims:
                drain_ack.acknowledge(loop, st, claim, seat="reviewer", key="k", number=7,
                                      head=t.HEAD_A, turn_key="", outcome="enqueued")
        self.assertEqual(len(json.loads((st.dir / drain_ack.FILE).read_text())), drain_ack.KEEP)
        self.assertIsNone(drain_ack.take(st, claims[0]), "the oldest was pruned")
        record = drain_ack.take(st, claims[-1])
        self.assertEqual((record["run"], record["outcome"], record["head"]), ("r1", "enqueued", t.HEAD_A))
        self.assertIsNone(drain_ack.take(st, claims[-1]), "taken once")
        self.assertIsNone(drain_ack.take(st, ""))


if __name__ == "__main__":
    unittest.main()
