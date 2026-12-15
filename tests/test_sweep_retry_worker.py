"""The retry the fixer's gate queues on a sweep loop, from the gate's real enqueue to the
worker's claim and launch (#3101; review of #3130, F2).

tests/test_sweep_retry_gate.py records the enqueue. Here nothing between the gate and the
worker is stood in for: ``gate_fixer._queue_fixer`` asks the real ledger whether the turn is
owed its retry, ``gate.block_pr_agent`` and ``gate.enqueue_isolated`` submit to a real
``Supervisor``, and the row that submit wrote is the one the production worker then claims and
launches (``test_fix_retry.Worker``'s turn: only the sandboxed turn itself is faked).
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import gate_fixer  # noqa: E402
import test_fix_retry as retried  # noqa: E402
from diaktoros import config, fix_retry, gate, gh, observer, run_supervisor  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.run_supervisor import pr_facts, turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

tsm = retried.tsm
RETRY, COLUMNS = retried.RETRY, "id, turn_key, state, push_admitted, verdict_id, repo, pr, head"


class GateToWorker(retried.Worker):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "ingress": "sweep"}
        self.db = self.root / "ledger.sqlite"
        self.runtime = self.root / "runtime.json"
        self.runtime.write_text(retried.json.dumps(self.settings))
        self.runtime.chmod(0o600)
        self.assertTrue(config.sweep_ingress(self.loop))

    def gate(self) -> str:
        """The gate's last step for the verdict ``LATEST``, for real: what it logged."""
        sup = run_supervisor.Supervisor(self.db, production_config=self.runtime,
                                        hermes_home=self.home)
        paths = {"ledger": self.db, "runtime": self.runtime}
        host_path, err = config.host_path, io.StringIO()
        with mock.patch.object(sup, "_spawn"), \
                mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(gate, "isolated_supervisor", return_value=sup), \
                mock.patch.object(config, "host_path",
                                  side_effect=lambda name: paths.get(name) or host_path(name)), \
                mock.patch.object(observer, "notify"), \
                contextlib.redirect_stderr(err):
            try:
                gate_fixer._queue_fixer(self.loop, state_mod.state_for(self.loop), 7, tsm.HEAD,
                                        0, self.LATEST)
            except SystemExit:
                pass
        return err.getvalue()

    def rows(self) -> list:
        with ledger.connect(self.db) as con:
            con.row_factory = retried.sqlite3.Row
            return [dict(row) for row in con.execute(
                f"SELECT {COLUMNS} FROM runs WHERE seat='fixer' ORDER BY created, rowid")]

    def ran_out(self) -> dict:
        """The gate queued the fix turn; it ran to the step cap and wrote nothing."""
        self.gate()
        (first,) = self.rows()
        self.assertEqual((first["turn_key"] or "", first["state"]), ("", "pending"))
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='failed', error=?, nudged=3, verdict_id=5 "
                        "WHERE id=?", (retried.WRITELESS, first["id"]))
        self.assertEqual(fix_retry.owed(self.loop, self.db, 7, tsm.HEAD, self.LATEST), first["id"])
        return first

    def queued_retry(self) -> dict:
        self.ran_out()
        said = self.gate()
        self.assertIn("its one retry", said)
        _first, retry = self.rows()
        self.assertEqual((retry["turn_key"], retry["state"], retry["push_admitted"]),
                         (RETRY, "pending", 1))
        return retry

    def test_the_gates_row_is_one_the_worker_launches_for_the_change_request_it_is_pinned_to(self):
        retry = self.queued_retry()
        row, run_id = self.run_fix(lambda: 0, again=retry["id"])
        self.assertEqual((run_id, row[0], row[3], self.launched), (retry["id"], "succeeded", 5, True))
        self.assertIn("ran out of steps", str(self.prompt))        # shown that it is the retry

    def test_the_gates_row_does_not_launch_once_another_change_request_is_latest(self):
        retry = self.queued_retry()
        row, _ = self.run_fix(lambda: 0, again=retry["id"], latest={**self.LATEST, "id": 6})
        self.assertEqual(row[:2], ("failed", "isolated turn failed: ValueError: fixer verdict "
                                             "no longer current"))
        self.assertFalse(self.launched)

    def test_the_claim_supersedes_the_gates_row_when_its_change_request_is_not_current(self):
        retry = self.queued_retry()
        for review, state, superseded in (
                (5, "CHANGES_REQUESTED", None),
                (6, "CHANGES_REQUESTED", run_supervisor.FIX_VERDICT_SUPERSEDED),
                (5, "APPROVED", run_supervisor.FIX_VERDICT_SUPERSEDED)):
            read = turns._ClaimRead()
            with mock.patch.object(config, "by_repo", return_value=self.loop), \
                    mock.patch.object(gh, "api", return_value={
                        "state": "open", "draft": False, "head": {"sha": tsm.HEAD}}), \
                    mock.patch.object(gh, "reviews", return_value=[]), \
                    mock.patch.object(pr_facts, "effective_reviews", return_value=[]), \
                    mock.patch("diaktoros.gate.latest_effective_review_at_head",
                               return_value={**self.LATEST, "id": review, "state": state}):
                run_supervisor.Supervisor(self.db)._claim_read_fixer(retry, read)
            self.assertEqual((read.superseded, read.read_error), (superseded, ""), (review, state))

    def test_the_ledger_admits_that_second_turn_at_the_head_and_no_third(self):
        retry = self.queued_retry()
        self.gate()                                 # the verdict delivered once more
        self.assertEqual([row["turn_key"] or "" for row in self.rows()], ["", RETRY])
        with ledger.connect(self.db) as con:        # the retry ran out too
            con.execute("UPDATE runs SET state='failed', error=?, nudged=3 WHERE id=?",
                        (retried.WRITELESS, retry["id"]))
        self.assertEqual(fix_retry.owed(self.loop, self.db, 7, tsm.HEAD, self.LATEST), "")
        self.gate()
        self.assertEqual([row["turn_key"] or "" for row in self.rows()], ["", RETRY])

    def test_on_a_webhook_loop_the_gate_adds_no_row_for_a_turn_that_ran_out(self):
        self.ran_out()
        self.loop = {**self.loop, "ingress": "repo-hooks"}
        self.gate()
        self.assertEqual([row["turn_key"] or "" for row in self.rows()], [""])


for _name in dir(retried.Worker):                          # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(GateToWorker):
        setattr(GateToWorker, _name, None)

if __name__ == "__main__":
    unittest.main()
