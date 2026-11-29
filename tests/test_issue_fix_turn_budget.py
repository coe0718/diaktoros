"""#2754: an issue fix runs on the fixer seat's turn budget, not only the loop-wide one.

``set --fixer-turn-budget`` writes ``seats.fixer.turn_budget_s``. An issue fix runs on the fixer's
profile, so its turn budget falls back through that seat: ``seats.issue_fixer`` (if a loop ever has
one), then ``seats.fixer``, then the loop's ``turn_budget_s``, then the default. A ``retry`` of a
budget-killed issue fix re-arms on it, and the budget-kill advice names the flag that reaches it.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import copy
import io
import os
import pathlib
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

from diaktoros import config, retry_action, show
from diaktoros.cli import set_command
from diaktoros.run_supervisor import Supervisor, views

REPO = "acme/widgets"
KILLED = ("isolated turn failed: TimeoutExpired — killed at the 1800s turn budget "
          "(sandbox stopped 30s past it)")


def loop(fixer=None, loop_wide=1800, **seats):
    if fixer is not None:
        seats["fixer"] = {"turn_budget_s": fixer}
    return {"id": "widgets", "repo": REPO, "turn_budget_s": loop_wide, "seats": seats}


class IssueFixBudget(unittest.TestCase):
    def test_the_fixer_seats_budget_reaches_an_issue_fix(self):
        self.assertEqual(config.turn_budget(loop(fixer=2700), "issue_fixer"), 2700)

    def test_the_loop_wide_budget_applies_when_the_fixer_seat_has_none(self):
        self.assertEqual(config.turn_budget(loop(), "issue_fixer"), 1800)
        self.assertEqual(config.turn_budget(loop(fixer=""), "issue_fixer"), 1800)
        self.assertEqual(config.turn_budget(loop(loop_wide=None), "issue_fixer"),
                         config.DEFAULT_TURN_BUDGET_S)

    def test_an_issue_fixers_own_value_still_wins_and_no_other_seat_moves(self):
        both = loop(fixer=2700, issue_fixer={"turn_budget_s": 3600})
        self.assertEqual(config.turn_budget(both, "issue_fixer"), 3600)
        self.assertEqual(config.turn_budget(both, "fixer"), 2700)
        for seat in ("reviewer", "triage", "adjudicator", "shadow"):
            self.assertEqual(config.turn_budget(both, seat), 1800, seat)

    def test_a_retry_of_a_budget_killed_issue_fix_re_arms_on_the_fixers_budget(self):
        # The budget the re-arm takes is `config.turn_budget(loop, row seat)` (#49): an issue
        # fix's row must get the fixer's raised value, not the loop's 1800 s it was killed at.
        rows = [{"id": "run-1", "seat": "issue_fixer", "head": config.TRIAGE_HEAD, "turn_key": "",
                 "state": "failed", "error": KILLED, "updated": 1.0}]
        found = {"head": config.TRIAGE_HEAD, "head7": config.TRIAGE_HEAD, "rows": rows,
                 "offered": rows, "rearmable": rows, "blocked": {}, "disputed": False,
                 "message": ""}
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            ledger_path = pathlib.Path(temp) / "runs.sqlite"
            ledger_path.write_text("")
            with mock.patch.object(retry_action, "plan", return_value=found), \
                 mock.patch.object(views, "open_listing", return_value=None), \
                 mock.patch.object(retry_action.scope_lock, "release", return_value=None), \
                 mock.patch.object(Supervisor, "retry", return_value="pending") as retried, \
                 mock.patch.object(Supervisor, "record_operator_action"), \
                 mock.patch.object(retry_action.gate, "resume_isolated", return_value=False):
                retry_action.perform(loop(fixer=2700), 12, "issue_fixer", ledger=ledger_path)
        retried.assert_called_once_with("run-1", budget=2700)


class BudgetKillAdvice(unittest.TestCase):
    """A budget-killed issue fix's advice names the flag that now reaches its budget."""

    def test_the_next_step_names_the_fixer_flag(self):
        row = {"id": "run-1", "seat": "issue_fixer", "pr": 12, "head": config.TRIAGE_HEAD,
               "state": "failed", "error": KILLED, "write": None, "budget": 1800, "retries": 0}
        step = views.next_step(row, "widgets")
        self.assertIn("hermes dk set --loop widgets --fixer-turn-budget N, then re-arm: "
                      "hermes dk retry --loop widgets --pr 12 --seat issue_fixer", step)

    def test_the_kill_error_names_the_fixer_flag(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            sup = Supervisor(pathlib.Path(temp) / "runs.sqlite")
            with mock.patch.object(sup, "_spawn"):
                sup.enqueue("d1", REPO, 12, config.TRIAGE_HEAD, "issue_fixer")
            with sup._connect() as con:
                [run_id] = [row[0] for row in con.execute("SELECT id FROM runs")]
            turn = types.SimpleNamespace(run_id=run_id, row={"seat": "issue_fixer"},
                                         loop={"id": "widgets"})
            error = sup._budget_kill_error(turn, types.SimpleNamespace(budget=1800, grace=30))
        self.assertIn("(hermes dk set --loop widgets --fixer-turn-budget N), then `retry`", error)



class SaysSo(unittest.TestCase):
    """``set`` and ``show`` say that the fixer's turn budget covers issue fixes."""

    RAW = {"id": "widgets", "repo": REPO, "fixers": ["fixer"], "reviewers": ["reviewer"],
           "read_token": "reader", "seats": {"reviewer": {"profile": "rev", "route": "r"},
                                             "fixer": {"profile": "fix", "route": "f"}}}

    def test_set_says_an_issue_fix_takes_the_fixers_turn_budget(self):
        before = config.normalize(copy.deepcopy(self.RAW))
        after = copy.deepcopy(before)
        after["seats"]["fixer"]["turn_budget_s"] = 2700
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(set_command.merge_check_off, "note"):
            set_command._print_summary(before, after, "widgets.json", {}, {},
                                       {"fixer": (1800, 2700), "reviewer": (900, 1200)},
                                       "reader", "reader", "", "", "", [])
        self.assertIn("fixer turn budget: 1800s → 2700s  (this seat only; an issue fix takes "
                      "the fixer's)", out.getvalue())
        self.assertIn("reviewer turn budget: 900s → 1200s  (this seat only)\n", out.getvalue())

    def test_show_says_the_fixers_turn_budget_reaches_issue_fixes(self):
        rows = {row.name: row for row in show._rows(config.normalize(copy.deepcopy(self.RAW)))}
        self.assertIn("an issue fix's too", rows["seats.fixer.turn_budget_s"].meaning)
        self.assertNotIn("issue fix", rows["seats.reviewer.turn_budget_s"].meaning)


if __name__ == "__main__":
    unittest.main()
