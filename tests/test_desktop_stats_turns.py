"""Desktop's Seat turns read (#3035): ``/stats?view=turns`` against the full report, per window.

A fixed clock and a real ledger hold turns in every state, with retries, varied run and wait
times, a turn exactly on each window's start and one just before it. For every window Desktop
offers, the turns view's ``turns`` must be the full report's, and both payloads are pinned in
``tests/fixtures/desktop_stats_turns_parity.json``: ``desktop_behavior.mjs`` renders the Seat
turns section from each (cards, seat rows, totals, duration summaries, retry counts) and checks
the two read the same. Regenerate the fixture with ``DIAKTOROS_REGEN_FIXTURES=1``."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from diaktoros import config, desktop_api, findings, run_supervisor, stats
from diaktoros.run_supervisor import Supervisor
from diaktoros.state import ledger

ROOT = pathlib.Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/desktop_stats_turns_parity.json"
REPO = "acme/widgets"
LOOP = {"id": "widgets", "repo": REPO}
NOW = 1_800_000_000.0
H, D = 3600.0, 86400.0

# (seat, state, created seconds ago, waited, ran, retries, error)
TURNS = (
    ("reviewer", "succeeded", 1 * H, 10, 190, 0, None),
    ("reviewer", "succeeded", 5 * H, 40, 610, 1, None),
    ("reviewer", "failed", 2 * H, 5, None, 2, "turn exited with status 1"),
    ("reviewer", "cancelled", 3 * D, 20, None, 0, None),
    ("fixer", "succeeded", 2 * D, 120, 1500, 0, None),
    ("fixer", "waiting", 30 * 60, None, None, 1, "held: waiting for CI"),
    ("fixer", "failed", 10 * D, 60, None, 3, "turn exited with status 1"),
    ("issue_fixer", "succeeded", 20 * D, 300, 2400, 0, None),
    ("issue_fixer", "succeeded", 6 * H, 30, 900, 2, None),
)


def build(db: pathlib.Path) -> None:
    """The ledger: ``TURNS``, plus for each window a reviewer turn exactly on its start (counted)
    and a fixer turn one second before it (left out)."""
    rows = list(TURNS)
    for since in desktop_api.SINCE_CHOICES:
        edge = NOW - stats.parse_since(since, NOW)
        rows.append(("reviewer", "succeeded", edge, 15, 300, 0, None))
        rows.append(("fixer", "succeeded", edge + 1, 15, 300, 1, None))
    sup = Supervisor(db)
    for n, (seat, *_rest) in enumerate(rows, start=1):
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue(f"d{n}", REPO, n, f"{n:040x}", seat)
    with ledger.connect(db) as con:
        for n, (_seat, state, ago, waited, ran, retries, error) in enumerate(rows, start=1):
            created = NOW - ago
            start = None if waited is None else created + waited
            end = None if ran is None else start + ran
            con.execute("UPDATE runs SET state=?, created=?, launch_intent=?, finished=?, "
                        "updated=?, retries=?, error=? WHERE delivery=?",
                        (state, created, start, end, end or created, retries, error, f"d{n}"))


class TurnsParity(unittest.TestCase):
    def views(self, db: pathlib.Path) -> tuple[dict, list]:
        """Each window's full and turns payloads (as JSON carries them), and the findings calls."""
        out = {}
        with mock.patch.object(config, "readable_loops", return_value=([LOOP], [])), \
             mock.patch.object(run_supervisor, "production_ledger", return_value=db), \
             mock.patch.object(stats.time, "time", return_value=NOW), \
             mock.patch.object(findings, "missed_count", return_value=0) as missed:
            for since in desktop_api.SINCE_CHOICES:
                full = desktop_api.stats_view("widgets", since)
                calls = missed.call_count
                turns = desktop_api.stats_view("widgets", since, "turns")
                self.assertEqual(missed.call_count, calls, f"{since}: turns read findings")
                out[since] = json.loads(json.dumps({"full": full, "turns": turns}))
        return out, missed.call_args_list

    def test_every_window_gives_the_full_reports_seat_turns(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            db = pathlib.Path(temp) / "runs.sqlite"
            build(db)
            got, missed = self.views(db)
        self.assertEqual(len(missed), len(desktop_api.SINCE_CHOICES))   # the spy is live: full
        for since, pair in got.items():
            with self.subTest(since=since):
                full, turns = pair["full"], pair["turns"]
                self.assertEqual(set(turns), {"repo", "loop", "since", "until", "turns"})
                self.assertEqual(turns, {key: full[key] for key in turns})
                self.assertIn("findings_missed", full)
                self.assertNotIn("findings_missed", turns)
        # The windows differ, so the parity is not one window's answer three times.
        totals = {since: sum(seat["turns"] for seat in pair["turns"]["turns"].values())
                  for since, pair in got.items()}
        self.assertEqual(totals, {"24h": 6, "7d": 10, "30d": 14})
        week = got["7d"]["turns"]["turns"]
        self.assertEqual(week["reviewer"]["states"], {"succeeded": 4, "failed": 1, "cancelled": 1})
        self.assertEqual(week["reviewer"]["retried"], 2)
        self.assertEqual(week["fixer"]["held"], 1)
        self.assertEqual(week["fixer"]["ran"]["median"], 900)       # 300 (24h edge) and 1500
        if os.environ.get("DIAKTOROS_REGEN_FIXTURES"):
            FIXTURE.write_text(json.dumps(got, indent=1, sort_keys=True) + "\n")
        self.assertEqual(json.loads(FIXTURE.read_text()), got,
                         "the pinned parity fixture is stale; DIAKTOROS_REGEN_FIXTURES=1 rewrites it")


if __name__ == "__main__":
    unittest.main()
