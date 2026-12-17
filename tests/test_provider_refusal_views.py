"""A refused turn's waiting and failed states, as the merge check, ``ready``, ``status`` and
``stats`` show them (#3094, #3095).

#3091 named a provider's refusal in the run's ``error`` and gave it ``1 + RETRIES`` attempts,
and its first-failure notice said so. The turn's check note (``views.turn_note``, read by the
merge check and ``ready``) and ``status``'s next step (``views.next_step``) still counted
``MAX_RETRIES``, and ``stats`` said only "waiting to retry" or "failed: see explain" and counted
no refusals. Here a real ledger holds the refused turn.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros import provider_refusal, stats  # noqa: E402
from diaktoros.run_supervisor import MAX_RETRIES, Supervisor, views  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

REPO = "acme/widgets"
HEAD = "a" * 40
REFUSED = provider_refusal.error("safety filter: flagged for possible cybersecurity risk")
FINAL = provider_refusal.final("safety filter: flagged", "widgets", "reviewer", 8)
CRASH = "turn exited with status 1"


class Ledger(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = pathlib.Path(tmp.name) / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.n = 0

    def run_row(self, state, error, retries=1, seat="reviewer", head=HEAD):
        self.n += 1
        delivery = f"d-{self.n}"
        self.sup.enqueue(delivery, REPO, 8, head, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, error=?, retries=?, retry_at=? WHERE delivery=?",
                        (state, error, retries, time.time() + 60, delivery))
        return dict(self.sup.get(delivery))


class Attempts(Ledger):
    def test_the_check_note_counts_a_refused_turns_own_attempts(self):
        self.run_row("waiting", REFUSED)
        note = views.turn_note(self.db, REPO, 8, HEAD, "reviewer")
        self.assertIn(f"attempt 2 of {1 + provider_refusal.RETRIES}", note)
        self.assertNotIn(f"of {MAX_RETRIES}", note)
        self.assertIn("the model provider refused the turn", note)

    def test_any_other_wait_keeps_the_supervisors_limit(self):
        self.run_row("waiting", CRASH)
        self.assertIn(f"attempt 2 of {MAX_RETRIES}",
                      views.turn_note(self.db, REPO, 8, HEAD, "reviewer"))

    def test_statuss_next_step_counts_them_the_same_way(self):
        refused = self.run_row("waiting", REFUSED)
        crash = self.run_row("waiting", CRASH, head="b" * 40)
        self.assertTrue(views.next_step(refused, "widgets").startswith(
            f"attempt 2 of {1 + provider_refusal.RETRIES} due in"))
        self.assertTrue(views.next_step(crash, "widgets").startswith(
            f"attempt 2 of {MAX_RETRIES} due in"))


class Stats(Ledger):
    def test_a_refusal_is_named_in_the_why_without_the_providers_words(self):
        self.assertEqual(stats._why("waiting", REFUSED),
                         "waiting to retry: the model provider refused the turn")
        failed = stats._why("failed", FINAL)
        self.assertEqual(failed, "failed: the model provider refused the turn — see explain")
        self.assertNotIn("cybersecurity", stats._why("waiting", REFUSED))
        self.assertEqual(stats._why("waiting", CRASH), "waiting to retry")
        self.assertEqual(stats._why("failed", CRASH), "failed: see explain")

    def test_now_shows_the_refusal_on_its_row(self):
        self.run_row("waiting", REFUSED)
        rows = stats.now(self.db, REPO)["runs"]
        self.assertEqual([r["why"] for r in rows],
                         ["waiting to retry: the model provider refused the turn"])

    def test_the_ledger_counts_refused_turns_per_seat(self):
        self.run_row("waiting", REFUSED)
        self.run_row("failed", FINAL, head="b" * 40)
        self.run_row("failed", CRASH, head="c" * 40)
        self.run_row("waiting", CRASH, seat="fixer")
        seats = stats.ledger(self.db, REPO, 0)
        self.assertEqual(seats["reviewer"]["refused"], 2)
        self.assertEqual(seats["fixer"]["refused"], 0)

    def test_the_report_says_how_many_turns_were_refused(self):
        self.run_row("failed", FINAL)
        data = stats.report({"repo": REPO, "id": "widgets"}, self.db, time.time() - 86400,
                            time.time() + 60)
        lines = stats.report_text(data).splitlines()
        self.assertTrue(any(line.startswith("turns: ") and "refused 1" in line for line in lines),
                        lines)
        head, row = next((lines[i], lines[i + 1]) for i, line in enumerate(lines)
                         if line.startswith("seat") and "refused" in line)
        self.assertEqual(row.split()[-1], "1", (head, row))

    def test_dk_stats_text_and_html_show_the_refused_column(self):
        # Vex on #3108, F1: ``dk stats`` prints ``stats.text`` and writes ``stats.as_html``.
        self.run_row("failed", FINAL)
        self.run_row("failed", CRASH, head="b" * 40)
        report = stats.collect({"repo": REPO, "id": "widgets"}, self.db, time.time() - 86400,
                               False)
        lines = stats.text(report).splitlines()
        head = next(i for i, line in enumerate(lines) if line.startswith("seat") and "retried" in line)
        cells = dict(zip(lines[head].split(), lines[head + 1].split(), strict=False))
        self.assertEqual((cells["refused"], cells["failed"]), ("1", "2"), lines[head:head + 2])
        html = stats.as_html(report)
        self.assertIn("<th>refused</th>", html)


if __name__ == "__main__":
    unittest.main()
