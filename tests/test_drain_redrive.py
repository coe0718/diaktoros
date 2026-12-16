"""#2948-#2950: the mark a confirmed drain leaves after an unsettled answer is always settled.

The drain marks a claim whose gate answered without completing its delivery an unverified POST
and registers what the watchdog's re-drive needs (``drain_redrive.await_redrive``). These cases
are the orders and failures that used to leave the mark held for good: a re-drive that settles
on either side of the registration, or inside the answer's own write (#2948); a queue write that
fails while the mark is settled (#2949); and many newer answers trimming the file (#2950).
The POSTs run the real webhook wrapper and reviewer gate (``test_drain_ack_late_read``); the
sweep is the watchdog's own ``drain_queued``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_drain_ack_late_read import LateReadFixture  # noqa: E402

from diaktoros import drain, drain_ack, drain_redrive, routes  # noqa: E402
from diaktoros import one_shot_action as actions  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from scripts import watchdog  # noqa: E402

QUEUE_DOWN = OSError("simulated queue write failure")
READ_TEXT = pathlib.Path.read_text


def unreadable(name: str):
    """Every read of the state file ``name`` fails while this holds (a transient read error)."""
    def read_text(path, *args, **kwargs):
        if path.name == name:
            raise OSError(f"simulated read failure: {name}")
        return READ_TEXT(path, *args, **kwargs)
    return mock.patch.object(pathlib.Path, "read_text", read_text)


class Redrive(LateReadFixture):
    def setUp(self):
        super().setUp()
        self.before = self.st.queue_items("reviewer")[self.key]

    def marked(self):
        return self.st.queue_items("reviewer").get(self.key, {}).get("reason") == drain.ROUTE_UNCERTAIN

    def settled_back(self):
        self.assertEqual(self.st.queue_items("reviewer")[self.key], self.before)
        self.assertEqual((self.failures(), self.acks()), ([], {}))

    def sweep(self):
        with mock.patch.object(watchdog, "drain", return_value=0):   # the queue's own drain aside
            watchdog.drain_queued(self.loop, self.st, [])

    def test_a_re_drive_that_settles_before_the_drain_registers_still_clears_the_mark(self):
        real = drain_redrive.await_redrive

        def watchdog_first(st, claim, **waiting):
            self.webhook(self.sent[0], fail_after_silence=False)
            real(st, claim, **waiting)
        with mock.patch.object(drain_redrive, "await_redrive", watchdog_first):
            self.drain(fail_after_silence=True)
        self.settled_back()

    def test_a_registration_racing_the_answers_own_write_is_seen(self):
        _, [payload] = self.drain(fail_after_silence=True)
        [(claim, waiting)] = self.acks().items()
        drain_ack.take(self.st, claim)                       # as if the drain had not registered
        real_records, raced = drain_ack._records, []

        def records(st):          # the drain registers while the re-drive's answer is being written
            if not raced:
                raced.append(threading.Thread(target=drain_redrive.await_redrive, args=(st, claim),
                                              kwargs=waiting["redrive"]))
                raced[0].start()
                time.sleep(0.3)   # it waits on the state lock this write holds
            return real_records(st)
        with mock.patch.object(drain_ack, "_records", records):
            self.webhook(payload, fail_after_silence=False)
            raced[0].join(10)
        self.assertFalse(self.marked(), "the second of the two saw the first")
        self.settled_back()

    def test_a_failed_queue_write_is_settled_by_the_sweep(self):
        _, [payload] = self.drain(fail_after_silence=True)
        with mock.patch.object(state_mod.LoopState, "queue_swap_if", side_effect=QUEUE_DOWN):
            self.webhook(payload, fail_after_silence=False)
            self.sweep()                                     # still down: nothing lost
        self.assertTrue(self.marked())
        [record] = self.acks().values()
        self.assertEqual(record["settled"], "declined")
        self.sweep()
        self.settled_back()

    def test_a_failed_queue_write_in_the_drains_own_settlement_is_settled_by_the_sweep(self):
        real = drain_redrive.await_redrive

        def watchdog_first(st, claim, **waiting):
            self.webhook(self.sent[0], fail_after_silence=False)
            with mock.patch.object(state_mod.LoopState, "queue_swap_if", side_effect=QUEUE_DOWN):
                real(st, claim, **waiting)
        with mock.patch.object(drain_redrive, "await_redrive", watchdog_first):
            self.drain(fail_after_silence=True)
        self.assertTrue(self.marked())
        self.assertEqual([r.get("settled") for r in self.acks().values()], ["declined"])
        self.sweep()
        self.settled_back()

    def test_a_waiting_record_outlives_any_number_of_newer_answers(self):
        _, [payload] = self.drain(fail_after_silence=True)
        for n in range(drain_ack.KEEP + 5):
            drain_ack.publish(self.st, f"{n:032x}", {"started": False, "at": time.time()},
                              replace=False)
        self.assertEqual(len(self.acks()), drain_ack.KEEP + 1)
        self.webhook(payload, fail_after_silence=False)
        self.assertEqual(self.st.queue_items("reviewer")[self.key], self.before)
        self.assertEqual(len(self.acks()), drain_ack.KEEP)

    def test_a_waiting_record_whose_mark_left_the_queue_is_dropped_by_the_sweep(self):
        self.drain(fail_after_silence=True)
        self.st.queue_pop("reviewer", self.key)              # reconciled by hand
        self.sweep()
        self.assertEqual(self.acks(), {})


    def test_an_unreadable_queue_drops_no_waiting_record(self):          # #2953 review, F1
        _, [payload] = self.drain(fail_after_silence=True)
        with unreadable("pending.json"):
            self.sweep()
        self.assertEqual(len(self.acks()), 1, "not taken for a mark that has gone")
        self.webhook(payload, fail_after_silence=False)
        self.settled_back()

    def test_an_unreadable_queue_drops_no_settled_record(self):
        _, [payload] = self.drain(fail_after_silence=True)
        with mock.patch.object(state_mod.LoopState, "queue_swap_if", side_effect=QUEUE_DOWN):
            self.webhook(payload, fail_after_silence=False)
        with unreadable("pending.json"):
            self.sweep()
        self.assertEqual([r.get("settled") for r in self.acks().values()], ["declined"])
        self.sweep()
        self.settled_back()

    def test_an_unreadable_record_file_is_never_rewritten_from_nothing(self):
        _, [payload] = self.drain(fail_after_silence=True)
        with unreadable(drain_ack.FILE):
            self.webhook(payload, fail_after_silence=False)
        self.assertTrue(self.marked())
        self.assertEqual((self.failures(), len(self.acks())), (["incomplete"], 1), "still owed")
        self.webhook(payload, fail_after_silence=False)
        self.settled_back()

    def test_an_answer_file_holding_no_json_object_reads_as_no_answer(self):  # review, F2
        for junk in ([1], "broken", 42, True):
            with self.subTest(junk=junk):
                def fire(route, event, payload, tag, host, on_attempt=None, on_unsent=None, *, junk=junk):
                    on_attempt and on_attempt()
                    (self.st.dir / drain_ack.FILE).write_text(json.dumps(junk))
                    return True
                shown = actions.drain_snapshot(self.loop, "reviewer")
                with mock.patch.object(routes, "fire", side_effect=fire):
                    result = actions.drain_confirmed(self.loop, "reviewer", shown)
                answered = result["outcomes"][0]
                self.assertEqual(answered["outcome"], "not started")
                self.assertIn("did not acknowledge this claim", answered["why"])
                self.assertTrue(self.marked(), "reported and marked as an unverified POST")
                self.st.queue_swap_if("reviewer", self.key,
                                      self.st.queue_items("reviewer")[self.key], self.before)


if __name__ == "__main__":
    import unittest
    unittest.main()
