"""An issue that closes while its issue-fix turn runs stops that turn (#2248).

The triage gate's ``closed`` delivery and the watchdog's ``fix_hold.sweep`` read the live issue
and, once it reads closed, set ``cancel_requested`` (with ``ISSUE_CLOSED``) on that issue's
launching or running issue-fix rows. The worker stops the turn, and the run ends ``cancelled``
with that cause: logged, never noticed. A turn whose write was denied for the close wrote
nothing and ends the same way; one that may have written is quarantined, named for the close.
A PR's review or fix turn, an open issue's turn and another issue's turn are left alone.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_cancel as cancel_base  # noqa: E402
import test_issue_fix as base  # noqa: E402

from diaktoros import fix_hold, fix_settle, gh, observer, run_supervisor  # noqa: E402
from diaktoros.run_supervisor import OPERATOR_STOPPED, Supervisor, issue_inputs  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

CLOSED = issue_inputs.ISSUE_CLOSED
REPO, BASE = base.REPO, base.BASE


def rows(db) -> dict[tuple[int, str], dict]:
    with ledger.connect(db) as con:
        con.row_factory = sqlite3.Row
        return {(r["pr"], r["seat"]): dict(r) for r in con.execute("SELECT * FROM runs")}


class Requests(base.Gate):
    """Which rows a close asks to stop, through the gate and the sweep, on a real ledger."""

    def setUp(self):
        super().setUp()
        self.sup = Supervisor(self.db)
        for number, seat, key in ((12, "issue_fixer", "issue-fix"), (13, "issue_fixer", "issue-fix"),
                                  (12, "fixer", ""), (12, "reviewer", "")):
            self.sup.submit(f"{REPO}:{number}:{BASE}:{seat}", REPO, number, BASE, seat,
                            turn_key=key)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running', owner='w'")
        patch = mock.patch.object(run_supervisor, "production_ledger", lambda: self.db)
        patch.start()
        self.addCleanup(patch.stop)

    def asked(self) -> dict:
        return {key: (row["cancel_requested"] is not None, row["error"])
                for key, row in rows(self.db).items() if row["cancel_requested"] is not None}

    def closed(self, number=12):
        return {"action": "closed", "issue": base.issue(number=number, state="closed"),
                "sender": {"login": "jeremy"}, "repository": {"full_name": REPO}}

    def test_the_gates_closed_delivery_stops_that_issues_running_fix_turn_only(self):
        self.live = base.issue(state="closed")
        logged = self.run_gate(self.closed())
        self.assertEqual(self.asked(), {(12, "issue_fixer"): (True, CLOSED)})
        self.assertIn("issue #12: fix turn asked to stop, the issue was closed", logged)
        self.assertNotIn("no notice", logged)        # #2989: an uncertain ending has one

    def test_only_an_issue_that_reads_closed_live_is_stopped(self):
        """Review F2: a closed delivery whose issue reads open live (#12) stops nothing, and the
        sweep that finds #13 closed beside #12 still open stops #13's turn alone."""
        self.run_gate(self.closed())                  # the payload says closed; GitHub says open
        self.assertEqual(self.asked(), {})
        with mock.patch.object(fix_hold, "issue_closed", lambda loop, n: n == 13):
            self.assertEqual(fix_settle.stop_closed(self.loop), [13])
        self.assertEqual(self.asked(), {(13, "issue_fixer"): (True, CLOSED)})

    def test_the_watchdog_sweep_stops_every_running_fix_turn_whose_issue_reads_closed(self):
        with contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(fix_hold, "issue_closed", lambda loop, n: True):
            fix_hold.sweep(self.loop, state_mod.state_for(self.loop))
        self.assertEqual(self.asked(), {(12, "issue_fixer"): (True, CLOSED),
                                        (13, "issue_fixer"): (True, CLOSED)})

    def test_an_unreadable_issue_and_an_operators_earlier_stop_are_left_as_they_are(self):
        self.sup.cancel(rows(self.db)[(13, "issue_fixer")]["id"])
        self.live = None                              # unreadable: the next sweep tries again
        self.assertEqual(fix_settle.stop_closed(self.loop), [])
        self.live = base.issue(state="closed")
        self.assertEqual(fix_settle.stop_closed(self.loop), [12])
        self.assertEqual(self.asked()[(13, "issue_fixer")], (True, None))   # the operator's

    def test_only_running_rows_are_read(self):
        reads = []
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded' WHERE pr=13")
        with mock.patch.object(fix_hold, "issue_closed",
                               lambda loop, n: reads.append(n) or True):
            fix_settle.stop_closed(self.loop)
        self.assertEqual(reads, [12])


class Ending(unittest.TestCase):
    """How a turn asked to stop for its issue's close ends (``complete_uncertain``)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.sup.submit("d", REPO, 12, BASE, "issue_fixer", turn_key="issue-fix")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running', owner='w', lease=?", (time.time() + 60,))
        self.run_id = self.sup.get("d")["id"]
        self.assertEqual(run_supervisor.issue_stop.request(self.sup, REPO, 12), 1)

    def record(self, state):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,error,"
                        "created,updated) VALUES(?,?,?,?,?,?,?,?,0,0)",
                        (self.run_id, REPO, 12, BASE, "comment", "b", state, CLOSED))

    def end(self, rc=None, error=OPERATOR_STOPPED) -> dict:
        notices = []
        with mock.patch.object(observer, "notify", lambda *a, **k: notices.append(a)):
            state = self.sup.complete_uncertain(self.run_id, "w", rc, error)
            self.sup.failure_notice(self.run_id, state)      # as the production turn does
        row = self.sup.get("d")
        return {"state": row["state"], "error": row["error"], "notices": notices}

    def test_a_stopped_turn_ends_cancelled_for_the_close_with_no_notice(self):
        self.assertEqual(self.end(), {"state": "cancelled", "error": CLOSED, "notices": []})

    def test_a_turn_whose_write_was_denied_for_the_close_ends_the_same_way(self):
        self.record("denied")
        self.assertEqual(self.end(), {"state": "cancelled", "error": CLOSED, "notices": []})

    def test_a_turn_whose_write_was_denied_for_the_close_is_rearmed_by_a_later_event(self):
        """Review F1: the denial wrote nothing, so once the issue reopens an event re-arms the same
        run (not a duplicate), dropping the denial so its next attempt records its own write.
        A record that may have written still blocks it."""
        self.sup.production_config = Path(self.tmp.name)      # re-arming is a production rule
        self.record("denied")
        self.end()
        self.assertEqual(self.sup.submit("d2", REPO, 12, BASE, "issue_fixer",
                                         turn_key="issue-fix"), "rearmed")
        with ledger.connect(self.db) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM issue_fixes WHERE run_id=?",
                                          (self.run_id,)).fetchone())
        self.assertEqual(self.sup.get("d")["state"], "pending")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='cancelled', error=? WHERE id=?",
                        (CLOSED, self.run_id))
        self.record("uncertain")
        self.assertTrue(self.sup.submit("d3", REPO, 12, BASE, "issue_fixer", turn_key="issue-fix")
                        .startswith("duplicate cancelled: issue fix recorded"))

    def test_a_clean_exit_after_the_close_denied_its_write_ends_cancelled_not_succeeded(self):
        """Review F3: the agent exits 0 once the broker denied its write for the close, before
        the heartbeat stops it or before any stop was asked (the denial won the race): nothing
        was written, so the run ends cancelled for the close, and a later event re-arms it. A
        clean exit with a record that may have written still succeeds, as before."""
        self.sup.production_config = Path(self.tmp.name)      # re-arming is a production rule
        self.record("denied")
        for asked in (True, False):
            with self.subTest(asked=asked), ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state='running', owner='w', cancel_requested=? "
                            "WHERE id=?", (time.time() if asked else None, self.run_id))
            with self.subTest(asked=asked):
                self.assertEqual(self.end(rc=0, error=None),
                                 {"state": "cancelled", "error": CLOSED, "notices": []})
        self.assertEqual(self.sup.submit("d2", REPO, 12, BASE, "issue_fixer",
                                         turn_key="issue-fix"), "rearmed")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='running', owner='w' WHERE id=?", (self.run_id,))
        self.record("requested")
        self.assertEqual(self.end(rc=0, error=None)["state"], "succeeded")

    def test_an_operators_stop_outlives_the_close_denial_and_a_later_event(self):
        """Review F4: an operator stops the turn (before or after the close asked it to), the
        broker denies its write for the close, and the agent exits 0: it ends as the operator's
        stop, and a later event does not re-arm it."""
        self.sup.production_config = Path(self.tmp.name)      # re-arming is a production rule
        self.record("denied")
        for close_first in (False, True):
            with self.subTest(close_first=close_first):
                with ledger.connect(self.db) as con:
                    con.execute("UPDATE runs SET state='running', owner='w', cancel_requested=?, "
                                "error=? WHERE id=?", (time.time(), CLOSED, self.run_id)
                                if close_first else (None, None, self.run_id))
                self.assertEqual(self.sup.cancel(self.run_id)["state"], "stopping")
                self.assertEqual(self.end(rc=0, error=None)["error"], OPERATOR_STOPPED)
                self.assertEqual(self.sup.get("d")["state"], "cancelled")
                self.assertNotEqual(self.sup.submit("d2", REPO, 12, BASE, "issue_fixer",
                                                    turn_key="issue-fix"), "rearmed")

    def test_a_turn_that_may_have_written_is_quarantined_named_for_the_close(self):
        self.record("requested")
        with mock.patch("diaktoros.config.by_repo", return_value=None):
            ended = self.end()
        self.assertEqual(ended["state"], "uncertain")
        self.assertTrue(ended["error"].startswith(f"{CLOSED}: the turn was stopped after it may "
                                                  "have written (issue fix recorded)"),
                        ended["error"])


class RunningTurn(cancel_base.Base):
    """End to end on a real fixture worker: the close stops the running turn's process."""

    def test_closing_the_issue_stops_its_running_turn_and_ends_it_quietly(self):
        sup = self.sup()
        worker = self.running(sup, seat="issue_fixer")
        [pid] = self.launched()
        loop = {"id": "loop", "repo": cancel_base.REPO, "read_token": "read"}
        with mock.patch.object(run_supervisor, "production_ledger", lambda: self.db), \
                mock.patch.object(gh, "api", lambda *a, **k: {"number": 1, "state": "closed"}), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(fix_settle.stop_closed(loop), [1])
        self.assertIsNotNone(sup.get("d")["cancel_requested"])
        row = self.wait_for(sup, "d", ("cancelled", "uncertain", "failed", "waiting", "succeeded"))
        worker.join(10)
        self.assertEqual((row["state"], row["error"]), ("cancelled", CLOSED))
        self.assertFalse(cancel_base.alive(pid), "the turn's process was stopped at the close")

    def test_a_lost_workers_turn_stopped_for_the_close_keeps_the_cause(self):
        sup = self.sup()
        sup.submit("d", cancel_base.REPO, 1, cancel_base.HEAD, "issue_fixer")
        child = cancel_base.subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()
        self.set_state("d", "running", owner="gone", pid=child.pid, lease=time.time() - 60,
                       launch_intent=time.time() - 120)
        run_supervisor.issue_stop.request(sup, cancel_base.REPO, 1)
        sup.recover()
        row = sup.get("d")
        self.assertEqual((row["state"], row["error"]), ("cancelled", CLOSED))


if __name__ == "__main__":
    unittest.main()
