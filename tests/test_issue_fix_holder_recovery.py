"""#2742 review F1, F2: a superseding holder's recovery advice does what it says.

When an issue fix's run finds another run of the issue at the base's tip and the redelivery rule
will not re-arm that holder, the cancelled run's error names the operator's step
(``holder_recovery.step``). Each test here takes the step out of the real error, parses it with
the real CLI parser, and drives what it names against the same ledger:

- nothing written: ``retry ... --run <holder>`` plans the holder, even with a newer failed run of
  the issue at another head, which ``retry`` without ``--run`` would pick instead (F2); a
  cancellation ``retry`` does not offer is promised no command (round 2's F3);
- a branch and PR fix recorded pushed: ``continue --dry-run`` finds the missing PR stage (F1);
- other write evidence (a fixer push with no fix record, a comment fix): the error says nothing
  re-arms it, and ``continue_run.inspect`` agrees there is nothing to finish (F1).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import re
import shlex
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_issue_fix_base_refresh as refresh  # noqa: E402
from diaktoros import continue_run, gh, retry_action, run_supervisor  # noqa: E402
from diaktoros.cli import operations  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

base = refresh.base
OTHER = "e" * 40
NEW = "f" * 40
BRANCH = "diaktoros/fix-12"


def command(error: str) -> list[str]:
    """The step's ``hermes dk`` command (the error's last one: the refusal may quote another), as
    argv after ``hermes dk``."""
    return shlex.split(re.findall(r"`hermes dk ([^`]+)`", error)[-1])


def parse(argv: list[str]):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers()
    operations.add_retry(sub)
    operations.add_continue(sub)
    return parser.parse_args(argv)


def fix_record(kind, state):
    """``then`` for ``holder_ended``: the holder's issue_fixes row."""
    def add(_sup, holder_id):
        now = time.time()
        with ledger.connect(_sup.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,new_head,"
                        "created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (holder_id, base.REPO, 12, refresh.TIP, kind, BRANCH, state, NEW, now, now))
    return add


def github(_loop, path, *a, **kw):
    """GitHub for ``inspect``: the issue open, the fix branch at the recorded head, no PR yet."""
    if "/git/ref/heads/" in path:
        return {"object": {"sha": NEW}}, ""
    if "/pulls?" in path:
        return [], ""
    return {"number": 12, "state": "open"}, ""


class HolderRecovery(refresh.StagesAtCurrentBase):
    def inspect(self, run_id):
        sup = run_supervisor.Supervisor(self.db)
        with mock.patch.object(gh, "fetch", side_effect=github), \
                mock.patch.object(continue_run, "_plan_needed", return_value=False), \
                mock.patch.object(continue_run, "_authorize"):
            return continue_run.inspect(self.loop, sup, run_id)

    def test_the_retry_named_re_arms_the_holder_not_a_newer_run_of_the_issue(self):
        def newer_failed_run(sup, _holder):
            sup.enqueue(f"{base.REPO}:12:{OTHER}:issue_fixer:issue-fix", base.REPO, 12, OTHER,
                        "issue_fixer", turn_key="issue-fix")
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state='failed', error='x', updated=? WHERE head=?",
                            (time.time() + 60, OTHER))
        _launched, row, holder, _spawned = self.holder_ended(
            "cancelled", f"{run_supervisor.OPERATOR_CANCEL} by jeremy", then=newer_failed_run)
        args = parse(command(row["error"]))
        self.assertEqual((args.func, args.loop, args.pr, args.seat, args.run),
                         (operations.cmd_retry, "widgets", 12, "issue_fixer", holder["id"]))
        sup = run_supervisor.Supervisor(self.db)
        with sup._connect() as con:
            unpinned = retry_action.plan(con, base.REPO, 12, "issue_fixer")
            pinned = retry_action.plan(con, base.REPO, 12, args.seat, run_id=args.run)
        self.assertEqual(unpinned["head"], OTHER)              # the selection F2 found
        self.assertEqual((pinned["head"], [r["id"] for r in pinned["rearmable"]]),
                         (refresh.TIP, [holder["id"]]))
        with mock.patch.object(operations.config, "load_id", return_value=self.loop), \
                mock.patch.object(retry_action, "perform", return_value={
                    "released": None, "message": "x", "rearmed": [], "refused": []}) as perform:
            operations.cmd_retry(args)
        self.assertEqual(perform.call_args.kwargs["run_id"], holder["id"])

    def test_a_cancellation_retry_does_not_offer_is_never_promised_a_retry(self):
        # #2770 review F3: out of re-arms, then cancelled as ineligible: nothing written, yet
        # neither redelivery nor ``retry`` takes it, so no command is promised.
        def out_of_rearms(_sup, holder_id):
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET retries=? WHERE id=?", (run_supervisor.MAX_REARMS, holder_id))
        _launched, row, holder, spawned = self.holder_ended(
            "cancelled", "issue #12 is closed: no turn launched", then=out_of_rearms)
        self.assertEqual(spawned, [])
        self.assertIn(f"{run_supervisor.MAX_REARMS} failed attempts", row["error"])
        self.assertIn("nothing re-arms it", row["error"])
        self.assertIn(f"moves past {refresh.TIP[:7]}", row["error"])
        self.assertNotIn("--run", row["error"])
        # round 3's F3: the whole error, the redelivery rule's reason included, promises no retry
        self.assertNotIn("only `hermes dk retry` re-arms it", row["error"])
        error = row["error"]
        self.assertEqual(error.count("re-arms it"), error.count("nothing re-arms it"), error)
        self.assertEqual(error.count("hermes dk retry"), error.count("`hermes dk retry` does not offer"), error)
        with run_supervisor.Supervisor(self.db)._connect() as con:
            pinned = retry_action.plan(con, base.REPO, 12, "issue_fixer", run_id=holder["id"])
        self.assertEqual(pinned["offered"], [])           # what the error says, retry agrees

    def test_a_pushed_fix_is_sent_to_a_dry_run_that_finds_its_missing_stage(self):
        _launched, row, holder, _spawned = self.holder_ended(
            "failed", "isolated turn failed: x", then=fix_record("pr", "pushed"))
        self.assertIn("its fix is recorded pushed", row["error"])
        self.assertNotIn("dk retry", row["error"])
        args = parse(command(row["error"]))
        self.assertEqual((args.func, args.run, args.dry_run),
                         (operations.cmd_continue, holder["id"], True))
        found = self.inspect(args.run)
        self.assertEqual((found["conflicts"], found["stages"][0]), ([], "open_pr"))

    def test_other_write_evidence_is_a_reconcile_and_continue_finds_nothing(self):
        for name, wrote, then, fact in (
                ("push, no fix record", True, None, "no issue-fix write is on record"),
                ("comment fix", False, fix_record("comment", "posted"), "not a branch and PR")):
            with self.subTest(name):
                self.setUp()
                _launched, row, holder, _spawned = self.holder_ended(
                    "failed", "isolated turn failed: x", wrote=wrote, then=then)
                self.assertIn("nothing re-arms it", row["error"])
                self.assertNotIn("dk retry", row["error"])
                found = self.inspect(parse(command(row["error"])).run)
                self.assertEqual(found["stages"], [])
                self.assertTrue(any(fact in f for f in found["facts"]), found["facts"])


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the borrowed class runs in its own module."""
    suite = unittest.TestSuite()
    for name in sorted(vars(HolderRecovery)):
        if name.startswith("test_"):
            suite.addTest(HolderRecovery(name))
    return suite


if __name__ == "__main__":
    unittest.main()
