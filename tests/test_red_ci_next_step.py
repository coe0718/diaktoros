"""#1123: ``explain`` and ``ready`` show the red-CI review hold (#1110) and its next step.

A reviewer turn held for failed required checks (a review-only PR, or a fixer's whose CI fixes are
done) waits for a re-run that passes or a new head. ``status`` showed the hold and the
``ci_failed`` notice its next step, but ``explain`` called the reviewer's verdict "already marked
in flight" for a review the hold will never start, and ``ready`` said only "required checks not
green — failed: X". Both now read the held row from the ledger (``views.red_ci_hold``) and give
the notice's step: re-run the checks or push.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ready as tr  # noqa: E402
from diaktoros import ci, config, explain  # noqa: E402
from diaktoros.run_supervisor import Supervisor, production_ledger, turns as sup_turns  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

OWNER = "owner-human"
RED = ci.CIState(failed=["verticals"], passed=["lint"])
STEP = "re-run the failed check(s) or push — the review waits for green"


def hold_reviewer(db: Path, repo: str, number: int, head: str, red: bool = True) -> str:
    """A reviewer row at ``head`` as the worker's red-CI hold leaves it: waiting, with the
    host's own held line (``_ci_hold_text``, the writer the worker uses). ``red`` False: a
    pending-checks hold instead, which is no red hold."""
    checks = RED if red else ci.CIState(pending=["verticals"])
    line = sup_turns._ci_hold_text(head, checks, fixing=False, red=red, review_only=True)
    sup = Supervisor(db)
    with mock.patch.object(sup, "_spawn"):
        sup.enqueue("d-review", repo, number, head, "reviewer")
    with ledger.connect(db) as con:
        con.execute("UPDATE runs SET state='waiting', retry_at=?, error=? WHERE delivery=?",
                    (time.time() + 90, line, "d-review"))
    return line


class Explain(fg.Base):
    """The real ``explain`` over the real loop state and ledger; GitHub's facts are given."""

    def setUp(self):
        super().setUp()
        path = config.config_dir() / "one.json"
        data = json.loads(path.read_text())
        path.write_text(json.dumps({**data, "review_only": [OWNER], "required_checks": ["verticals"]}))
        self.loop = config.load_id("one")
        self.live = {**fg.LIVE, "user": {"login": OWNER},
                     "requested_reviewers": [{"login": "reviewer"}]}
        # The gate armed the review mark when it queued the turn: what "already marked in
        # flight" read.
        self.st.inflight(f"review:7:{fg.HEAD}", record=True)

    def explain(self) -> dict:
        facts = {"pr": self.live, "reviews": [], "armed": True, "read_at": time.time()}
        return explain.explain(self.loop, self.st, 7, facts)

    def test_explain_names_the_failed_checks_and_the_step(self):
        line = hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD)
        report = self.explain()
        nxt = report["next"]
        self.assertIn(nxt["kind"], explain.EXPLAIN_KINDS)
        self.assertEqual(nxt["kind"], "operator", nxt)
        self.assertIn(STEP, nxt["action"])
        self.assertIn('"verticals"', nxt["action"])
        self.assertNotIn("already marked in flight", nxt["action"])
        self.assertIn(f"red CI holds the review at head {fg.HEAD[:7]} — {line}", report["blockers"])

    def test_without_a_red_hold_the_verdict_is_still_next(self):
        # A pending-checks hold, or no row at all, is not the red hold: nothing changes.
        for red in (None, False):
            with self.subTest(red=red):
                if red is not None:
                    hold_reviewer(config.host_path("ledger"), fg.REPO, 7, fg.HEAD, red=False)
                report = self.explain()
                self.assertIn("already marked in flight", report["next"]["action"])
                self.assertFalse(any("red CI holds" in b for b in report["blockers"]))


class Ready(unittest.TestCase):
    """``hermes dk ready`` (``cmd_ready``) for a PR whose review the failed checks hold."""
    add, run_ready = tr.Ready.add, tr.Ready.run_ready       # test_ready's harness, its tests not

    def setUp(self):
        tr.Ready.setUp(self)
        env = mock.patch.dict(os.environ, {"HERMES_HOME": str(Path(self.tmp.name) / "home")})
        env.start()
        self.addCleanup(env.stop)
        (Path(self.tmp.name) / "home").mkdir()

    def test_ready_gives_the_same_next_step(self):
        self.add(1, approved=False, ci_state=ci.CIState(failed=["tests"]))
        hold_reviewer(production_ledger(), self.loop["repo"], 1, tr.HEAD[1])
        text = self.run_ready()
        self.assertIn("required checks not green — failed: \"tests\" — the review is held: "
                      + STEP, text)

    def test_ready_without_a_held_review_adds_no_step(self):
        self.add(1, approved=False, ci_state=ci.CIState(failed=["tests"]))
        text = self.run_ready()
        self.assertIn("required checks not green — failed: \"tests\"", text)
        self.assertNotIn("the review is held", text)


if __name__ == "__main__":
    unittest.main()
