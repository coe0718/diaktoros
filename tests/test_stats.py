"""``stats``: seat turns from the run ledger and, with --github, PRs and reviews.

Real SQLite ledgers (the Supervisor's own schema, and a legacy one without ``finished``); GitHub
is a fake ``gh.api``. The outputs are checked for what they must never carry: a run's error text.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_seat_models as sm  # noqa: E402
from diaktoros import gh, run_supervisor, stats, stats_shadow  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

REPO = "acme/widgets"
NOW = 1_800_000_000.0
DAY = 86400.0
SECRET = "/home/someone/.hermes/tokens/rev.pat exploded"


def iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Window(unittest.TestCase):
    def test_since(self):
        self.assertEqual(stats.parse_since("7d", NOW), NOW - 7 * DAY)
        self.assertEqual(stats.parse_since("24h", NOW), NOW - DAY)
        self.assertEqual(stats.parse_since("2026-09-28", NOW),
                         datetime(2026, 9, 28, tzinfo=timezone.utc).timestamp())
        for bad in ("", "7w", "yesterday", "-1d", "2026-13-01"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                stats.parse_since(bad, NOW)

    def test_live_states_are_run_supervisors_not_ended_plus_uncertain(self):
        # #2073: the report's live set is derived, not a hand-kept copy that can drift.
        from diaktoros import explain
        self.assertEqual(set(stats.LIVE_STATES), {*run_supervisor.NOT_ENDED, "uncertain"})
        self.assertEqual(set(stats.LIVE_STATES), set(explain.LIVE_TURN))

    def test_a_new_supervisor_state_reaches_the_live_set(self):
        # #2073 (review on #2574): a state added to NOT_ENDED is live in the report too.
        import importlib
        self.addCleanup(importlib.reload, stats)           # after the patch below is undone
        with mock.patch.object(run_supervisor, "NOT_ENDED",
                               (*run_supervisor.NOT_ENDED, "future_state")):
            self.assertIn("future_state", importlib.reload(stats).LIVE_STATES)

    def test_summary(self):
        self.assertIsNone(stats.summary([]))
        got = stats.summary([10, 20, 30, 40, 1000])
        self.assertEqual((got["n"], got["median"], got["max"], got["p90"]), (5, 30, 1000, 1000))
        self.assertEqual(got["mean"], 220)


class Ledger(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.db = pathlib.Path(temp.name) / "runs.sqlite"
        self.sup = Supervisor(self.db)
        self.n = 0

    def row(self, seat, state, created, start=None, finished=None, updated=None, retries=0,
            error=None, repo=REPO):
        self.n += 1
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.enqueue(f"d{self.n}", repo, self.n, "a" * 40, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, created=?, launch_intent=?, finished=?, "
                        "updated=?, retries=?, error=? WHERE delivery=?",
                        (state, created, start, finished, updated or created, retries, error,
                         f"d{self.n}"))

    def test_turns_by_seat_state_time_and_wait(self):
        since = NOW - 7 * DAY
        self.row("reviewer", "succeeded", NOW - 100, NOW - 90, NOW - 30)        # ran 60 s, waited 10
        self.row("reviewer", "succeeded", NOW - 500, NOW - 400, NOW - 220, retries=1)  # ran 180
        self.row("reviewer", "succeeded", NOW - 900, NOW - 880, None, updated=NOW - 760)  # legacy
        self.row("reviewer", "failed", NOW - 50, NOW - 40, NOW - 20, error=SECRET)
        self.row("reviewer", "waiting", NOW - 10, error="held: waiting for CI on aaaaaaa")
        self.row("issue_fixer", "succeeded", NOW - 300, NOW - 300, NOW - 200)
        self.row("reviewer", "succeeded", since - 1, since, since + 60)          # before the window
        self.row("reviewer", "succeeded", NOW - 100, NOW - 90, NOW - 30, repo="other/repo")
        turns = stats.ledger(self.db, REPO, since)
        reviewer = turns["reviewer"]
        self.assertEqual(reviewer["turns"], 5)
        self.assertEqual(reviewer["states"], {"succeeded": 3, "failed": 1, "waiting": 1})
        self.assertEqual((reviewer["retried"], reviewer["held"]), (1, 1))
        self.assertEqual(reviewer["ran"]["n"], 3)
        self.assertEqual((reviewer["ran"]["median"], reviewer["ran"]["max"]), (120, 180))
        self.assertEqual(reviewer["waited"]["median"], 15)              # 10, 100, 20, 10 s
        self.assertEqual(turns["issue_fixer"]["ran"]["mean"], 100)
        report = {"repo": REPO, "loop": "w", "since": since, "until": NOW, "turns": turns}
        for out in (stats.text(report), stats.as_json(report), stats.as_html(report)):
            self.assertNotIn("exploded", out)                       # never a run's error text
            self.assertNotIn(".hermes", out)
        self.assertIn("2.0 min", stats.text(report))

    def receipt(self, delivery, verdict, at):
        with ledger.connect(self.db) as con:
            run_id = con.execute("SELECT id FROM runs WHERE delivery=?", (delivery,)).fetchone()[0]
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,verdict,"
                        "created,confirmed) VALUES(?,?,?,?,?,?,?)",
                        (run_id, "confirmed", "{}", 1, verdict, at, at))

    def test_report_window_trends_models_and_stuck(self):
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        self.row("reviewer", "succeeded", NOW - 1000, NOW - 990, NOW - 900, error=SECRET)  # d1
        self.receipt("d1", "REQUEST_CHANGES", NOW - 700)
        self.row("reviewer", "succeeded", NOW - 500, NOW - 490, NOW - 400)                 # d2
        self.receipt("d2", "APPROVE", NOW - 440)
        self.row("reviewer", "failed", NOW - 300, NOW - 290, NOW - 280)
        self.row("reviewer", "succeeded", since - DAY, since - DAY, since - DAY + 9)       # d4
        self.receipt("d4", "APPROVE", since - DAY + 10)
        self.row("fixer", "waiting", NOW - 200, error="held: waiting for CI on aaaaaaa")   # d5
        data = stats.report(loop, self.db, since, NOW)
        reviews = data["reviews"]
        self.assertEqual(reviews["prs_reviewed"], 2)
        self.assertEqual(reviews["verdicts"], {"changes": 1, "approved": 1})
        self.assertEqual(reviews["to_verdict"]["median"], 180)               # 300 and 60 s
        self.assertEqual(data["reviews_before"]["verdicts"], {"approved": 1})
        self.assertEqual(reviews["models"]["unknown"]["failed"], 1)
        self.assertEqual(data["stuck"]["why"], "held: waiting for CI on aaaaaaa")
        out = stats.report_text(data)
        self.assertIn("PRs reviewed: 2 (+1 vs previous)", out)
        self.assertIn("most stuck: PR #5", out)
        self.assertNotIn("exploded", out)

    def escalate(self, pr, head, rounds, created, repo=REPO):
        """One adjudicator turn as ``gate.wake_adjudicator`` commits it; its run id."""
        delivery = f"{repo}:{pr}:{head}:adjudicator:breach:{rounds}"
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.submit(delivery, repo, pr, head, "adjudicator", turn_key=f"breach:{rounds}")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET created=? WHERE delivery=?", (created, delivery))
            return con.execute("SELECT id FROM runs WHERE delivery=?", (delivery,)).fetchone()[0]

    def rule(self, run_id, pr, head, at):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated) VALUES(?,?,?,?,?,?,?,?,?)",
                        (run_id, REPO, pr, head, "breach:3", "fixer-wins", "", at, at))

    def test_escalations_counted_apart_from_rulings(self):
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        a, b, c, d = "a" * 40, "b" * 40, "c" * 40, "d" * 40
        ruled = self.escalate(7, a, 3, NOW - 900)                 # the cap, ruled a day later
        self.rule(ruled, 7, a, NOW - 100)
        self.escalate(8, b, 1, NOW - 800)                         # the operator, no ruling yet
        self.escalate(8, b, 1, NOW - 800)                         # redelivered: the same turn
        self.escalate(9, c, 3, NOW - 700)                         # an older head of PR 9
        self.escalate(9, d, 3, NOW - 600)                         # re-breach at a new head
        self.escalate(10, a, 3, NOW - 500, repo="other/repo")     # another loop's repository
        self.escalate(11, a, 3, since - DAY)                      # the window before
        self.escalate(14, a, 3, since)                            # [since: in
        self.escalate(15, a, 3, NOW)                              # until): out, and not before
        breaches = {f"{REPO}#7": {"head": a, "rounds": 3},
                    f"{REPO}#8": {"head": b, "rounds": 1, "escalated": {"by": "op", "why": "x"}},
                    f"{REPO}#9": {"head": d, "rounds": 3},
                    f"{REPO}#12": {"head": a, "rounds": 3, "at": iso(NOW - 50)},   # no turn
                    f"{REPO}#13": {"head": a, "rounds": 3, "at": iso(since - 50)},
                    f"{REPO}#16": {"head": a, "rounds": 3, "at": iso(since)},      # [since: in
                    f"{REPO}#17": {"head": a, "rounds": 3, "at": iso(NOW)},        # until): out
                    "other/repo#10": {"head": a, "rounds": 3, "escalated": {"by": "op"}}}
        data = stats.report(loop, self.db, since, NOW, breaches=breaches)
        self.assertEqual(data["escalations"], {"total": 7, "ruled": 1, "awaiting": 6,
                                               "by": {"cap": 4, "dispute": 0, "shadow": 0,
                                                      "cycle": 0, "operator": 1,
                                                      "unknown": 2}})
        self.assertEqual(data["escalations_before"]["total"], 2)    # PR 11's turn, PR 13's marker
        later = stats.escalations(self.db, REPO, NOW, NOW + DAY, breaches)
        self.assertEqual(later["total"], 2)                         # PR 15's turn, PR 17's marker
        self.assertEqual(data["reviews"]["rulings"], {"fixer-wins": 1})
        out = stats.report_text(data)
        self.assertIn("escalations: 7 (+5 vs previous) · ruled 1, awaiting 6 · by cap 4, "
                      "by dispute 0, by shadow 0, by cycle 0, by operator 1, unknown 2", out)
        self.assertEqual(json.loads(json.dumps(data))["escalations"]["total"], 7)

    def test_escalations_name_who_asked(self):
        """#1116: a shadow or dispute marker is its own bucket, not the operator's."""
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        heads = {pr: f"{pr:040x}" for pr in (21, 22, 23, 24, 25)}
        for pr in (21, 22, 23, 24):
            self.escalate(pr, heads[pr], 1, NOW - 100 * pr)       # each has an adjudicator turn
        breaches = {
            f"{REPO}#21": {"head": heads[21], "rounds": 1,
                           "escalated": {"by": "shadow", "reason": "x"}},
            f"{REPO}#22": {"head": heads[22], "rounds": 1,
                           "escalated": {"by": "dispute", "reason": "x"}},
            f"{REPO}#23": {"head": heads[23], "rounds": 1,
                           "escalated": {"by": "operator", "reason": "x"}},
            f"{REPO}#24": {"head": heads[24], "rounds": 1, "escalated": {"reason": "no by"}},
            # a shadow escalation with no adjudicator turn counts from its marker, as itself
            f"{REPO}#25": {"head": heads[25], "rounds": 1, "at": iso(NOW - 50),
                           "escalated": {"by": "shadow", "reason": "x"}}}
        data = stats.report(loop, self.db, since, NOW, breaches=breaches)
        self.assertEqual(data["escalations"]["by"], {"cap": 0, "dispute": 1, "shadow": 2,
                                                     "cycle": 0, "operator": 2, "unknown": 0})
        self.assertEqual(data["escalations"]["total"], 5)
        self.assertIn("by cap 0, by dispute 1, by shadow 2, by cycle 0, by operator 2, unknown 0",
                      stats.report_text(data))

    def test_cycle_escalation_is_its_own_kind(self):
        """#2546, #2547: the gate's #754 ``cycle`` marker is counted as the cycle's, not the
        operator's: nobody asked for that ruling."""
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        head = "e" * 40
        self.escalate(31, head, 2, NOW - 100)
        breaches = {f"{REPO}#31": {"head": head, "rounds": 2,
                                   "escalated": {"by": "cycle", "reason": "x"}}}
        data = stats.report(loop, self.db, since, NOW, breaches=breaches)
        self.assertEqual(data["escalations"]["by"], {"cap": 0, "dispute": 0, "shadow": 0,
                                                     "cycle": 1, "operator": 0, "unknown": 0})
        self.assertIn("by cap 0, by dispute 0, by shadow 0, by cycle 1, by operator 0, unknown 0",
                      stats.report_text(data))

    def turn(self, pr, seat, created, launched=True, repo=REPO):
        """One run on ``pr``; its run id."""
        self.n += 1
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.enqueue(f"t{self.n}", repo, pr, f"{self.n:040x}", seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded', created=?, launch_intent=? "
                        "WHERE delivery=?", (created, created if launched else None, f"t{self.n}"))
            return con.execute("SELECT id FROM runs WHERE delivery=?", (f"t{self.n}",)).fetchone()[0]

    def proposal(self, issue, kind, pr, created, repo=REPO):
        run_id = self.turn(issue, "issue_fixer", created, repo=repo)
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "pr_number,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (run_id, repo, issue, "e" * 40, kind, f"diaktoros/issue-{issue}",
                         "requested" if pr else "uncertain", pr, created, created))
        return run_id

    def action(self, pr, action, created):
        self.sup.record_operator_action(REPO, pr, action)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE operator_actions SET created=? WHERE id=(SELECT MAX(id) FROM "
                        "operator_actions)", (created,))

    def test_issue_fix_outcomes_conversion_turns_and_operator_steps(self):
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        self.turn(120, "reviewer", NOW - 5000)                    # before the proposal: not its
        self.action(120, "review", NOW - 4900)                    # likewise
        self.proposal(20, "pr", 120, NOW - 4000)                  # merged
        self.turn(120, "reviewer", NOW - 3900)
        self.turn(120, "fixer", NOW - 3800)
        self.turn(120, "reviewer", NOW - 3700)
        self.turn(120, "reviewer", NOW - 3600, launched=False)    # queued, never ran
        self.action(120, "retry", NOW - 3500)
        self.action(120, "hold", NOW - 3400)
        self.proposal(21, "pr", 121, NOW - 3000)                  # closed unmerged
        self.proposal(22, "pr", 122, NOW - 2000)                  # still open
        self.proposal(23, "pr", 123, NOW - 1500)                  # unreadable
        self.proposal(24, "pr", None, NOW - 1000)                 # outcome of the write unknown
        self.proposal(25, "comment", None, NOW - 900)             # explained, no PR
        self.proposal(26, "pr", 126, since - DAY)                 # last week's cohort
        self.turn(126, "reviewer", NOW - 800)                     # merged this week
        self.proposal(27, "pr", 127, NOW - 700, repo="other/repo")
        states = {120: "merged", 121: "closed", 122: "open", 123: None, 126: "merged"}
        read = []

        def pr_state(number):
            read.append(number)
            return states[number]
        data = stats.report(loop, self.db, since, NOW, breaches={}, pr_state=pr_state)
        fixes = data["fixes"]
        self.assertEqual((fixes["proposed"], fixes["explained"]), (5, 1))
        self.assertEqual(fixes["outcomes"], {"merged": 1, "closed": 1, "open": 1, "unknown": 2})
        self.assertEqual(fixes["conversion"], {"merged": 1, "decided": 2})
        self.assertEqual(fixes["turns_per_merged"]["median"], 4)    # issue fix + 3 launched
        self.assertEqual(fixes["steps"], {"hold": 1, "retry": 1})
        self.assertEqual(fixes["steps_from"], NOW - 4900)
        self.assertEqual(sorted(read), [120, 121, 122, 123])        # one read each, this repo
        out = stats.report_text(data)
        self.assertIn("issue fixes: 5 PRs proposed (1 explained without a PR) · merged 1, "
                      "closed 1, open 1, unknown 2", out)
        self.assertIn("merge conversion: 1/2 decided · turns per merged fix: median 4, max 4 · "
                      "operator steps: 2 (hold 1, retry 1)", out)
        before = stats.fix_outcomes(self.db, REPO, since - 7 * DAY, since, pr_state)
        self.assertEqual((before["proposed"], before["outcomes"]["merged"]), (1, 1))
        self.assertEqual(before["turns_per_merged"]["median"], 2)   # its later review counts

    def test_the_report_counts_the_hunk_check_of_the_windows_fixes(self):
        # #1043: each fix's stored proof carries its per-hunk check; the report totals it.
        import json as json_
        def hunks(*states):
            return json_.dumps({"overall": "proven", "ids": [],
                                "hunks": [{"status": s} for s in states]})
        a = self.proposal(20, "pr", 120, NOW - 4000)
        b = self.proposal(21, "pr", 121, NOW - 3000)
        old = self.proposal(22, "pr", 122, NOW - 30 * DAY)               # outside the window
        for run_id, proof in ((a, hunks("guarded", "unguarded", "unguarded")),
                              (b, hunks("guarded", "not checked")),
                              (old, hunks("unguarded"))):
            self.sup.record_repro_proof(run_id, REPO, 1, "e" * 40, proof)
        data = stats.fix_outcomes(self.db, REPO, NOW - 7 * DAY, NOW, lambda number: "open")
        self.assertEqual(data["hunks"], {"guarded": 2, "unguarded": 2, "not checked": 1,
                                         "fixes_unguarded": 1})
        out = stats.report_text(stats.report({"repo": REPO, "id": "w"}, self.db, NOW - 7 * DAY,
                                             NOW, breaches={}, pr_state=lambda n: "open"))
        self.assertIn("hunk check: 2 unguarded hunk(s) in 1 fix(es) · guarded 2 · not checked 1",
                      out)

    def test_an_agent_hold_counts_only_on_an_issue_fix_pr_of_the_window(self):
        # #1587: the docs say so; a hold on an ordinary PR is recorded, never in the report.
        self.proposal(20, "pr", 120, NOW - 4000)
        self.action(120, "agent hold", NOW - 3500)
        self.action(7, "agent hold", NOW - 3400)                  # an ordinary PR
        data = stats.fix_outcomes(self.db, REPO, NOW - 7 * DAY, NOW, lambda number: "open")
        self.assertEqual(data["steps"], {"agent hold": 1})
        self.assertEqual(stats.fix_outcomes(self.db, REPO, NOW - 14 * DAY, NOW - 7 * DAY,
                                            lambda number: "open")["steps"], {})
        loop = {"repo": REPO, "id": "w", "operator_agents": ["quill-bot"]}
        out = stats.report_text(stats.report(loop, self.db, NOW - 7 * DAY, NOW, breaches={},
                                             pr_state=lambda n: "open"))
        self.assertIn('issue-fix steps counted apart as "agent hold"', out)

    def test_fix_history_reads_only_the_windows_fixes_and_groups_by_pr(self):
        # #3041: the launched issue-fix runs read are the window's fixes' own, not the repo's
        # whole history; turns and steps still count each fix's later activity on its PR.
        since = NOW - 7 * DAY
        old = [self.proposal(100 + i, "pr", 300 + i, since - (i + 2) * DAY)
               for i in range(30)]                                # older history, not read
        self.action(130, "hold", since - 60)                      # before both fixes: not theirs
        a = self.proposal(30, "pr", 130, since)                   # at the window's edge: in
        self.turn(130, "reviewer", since + 100)
        self.action(130, "retry", since + 200)
        b = self.proposal(31, "pr", 130, NOW - 3000)              # a repeated fix on one PR
        self.turn(130, "fixer", NOW - 2000)
        self.action(130, "review", NOW - 1000)
        self.turn(130, "reviewer", NOW + DAY)                     # after the window: counted
        self.proposal(32, "pr", None, NOW - 900)                  # no PR
        self.proposal(33, "pr", 133, NOW, repo=REPO)              # at the window's end: out
        self.proposal(34, "pr", 130, NOW - 800, repo="other/repo")
        self.turn(130, "reviewer", NOW - 700, repo="other/repo")  # another repo's #130
        statements = []
        real_open = stats.read_only

        def traced(*args, **kwargs):
            con = real_open(*args, **kwargs)
            con.set_trace_callback(statements.append)
            return con
        with mock.patch.object(stats, "read_only", traced):
            data = stats.fix_outcomes(self.db, REPO, since, NOW, lambda n: "merged")
        launched = [s for s in statements if "issue_fixer" in s and "seat NOT IN" not in s]
        self.assertEqual(len(launched), 1, statements)
        self.assertIn(f"'{a}'", launched[0])
        self.assertIn(f"'{b}'", launched[0])
        self.assertEqual([run for run in old if run in launched[0]], [])
        self.assertEqual((data["proposed"], data["outcomes"]["merged"], data["outcomes"]["unknown"]),
                         (3, 2, 1))
        self.assertEqual(sorted(stats.summary([4, 3]).items()),
                         sorted(data["turns_per_merged"].items()))   # a: 1+3, b: 1+2
        self.assertEqual(data["steps"], {"retry": 1, "review": 2})

    def test_steps_from_is_this_repos_first_operator_action(self):
        self.proposal(20, "pr", 120, NOW - 4000)
        self.action(120, "retry", NOW - 3500)
        self.sup.record_operator_action("other/repo", 5, "hold")
        with ledger.connect(self.db) as con:
            con.execute("UPDATE operator_actions SET created=? WHERE repo='other/repo'",
                        (NOW - 6000,))
        data = stats.fix_outcomes(self.db, REPO, NOW - 7 * DAY, NOW, lambda number: "open")
        self.assertEqual(data["steps_from"], NOW - 3500)

    def shadow_issue(self, pr, model, issue, state, created, seat="shadow", repo=REPO):
        """One issue a ``seat`` run on ``pr`` asked for (#914), in ``state``, filed as ``issue``;
        a shadow run's review records ``model``."""
        run_id = self.turn(pr, seat, created, repo=repo)
        with ledger.connect(self.db) as con:
            if seat == "shadow":
                con.execute("INSERT INTO shadow_reviews(run_id,repo,pr,head,model,verdict,body,"
                            "authorized,created) VALUES(?,?,?,?,?,?,?,?,?)",
                            (run_id, repo, pr, "a" * 40, model, "REQUEST_CHANGES", "", 0, created))
            con.execute("INSERT INTO shadow_issues(run_id,seq,repo,pr,head,title,title_key,body,"
                        "labels,state,issue_number,created,updated) "
                        "VALUES(?,1,?,?,?,?,?,?,?,?,?,?,?)",
                        (run_id, repo, pr, "a" * 40, f"t{issue}", f"t{issue}", "b", "[]", state,
                         issue, created, created))

    def test_the_weekly_report_counts_shadow_found_issues_per_model_and_later_fixed(self):
        # #1358 (#914's "Visible"): filed shadow issues per model, and how many a merged
        # issue-fix PR later fixed, read through the weekly report's own entry point.
        self.shadow_issue(10, "m-a", 501, "posted", NOW - 5000)       # fixed: its PR merged
        self.shadow_issue(11, "m-a", 502, "unlabelled", NOW - 4000)   # filed; its fix is open
        self.shadow_issue(12, "m-b", 503, "posted", NOW - 3000)       # filed, no fix yet
        self.shadow_issue(13, "m-b", None, "duplicate", NOW - 2500)   # never filed
        self.shadow_issue(14, "m-b", 504, "posted", NOW - 30 * DAY)   # outside the window
        self.shadow_issue(15, "", 505, "posted", NOW - 2000, seat="adjudicator")  # not a shadow
        self.shadow_issue(16, "m-a", 506, "posted", NOW - 1900, repo="other/repo")
        self.proposal(501, "pr", 601, NOW - 1000)
        self.proposal(502, "pr", 602, NOW - 900)
        self.proposal(503, "comment", None, NOW - 800)               # explained, no PR
        states = {601: "merged", 602: "open"}
        data = stats.report({"repo": REPO, "id": "w"}, self.db, NOW - 7 * DAY, NOW, breaches={},
                            pr_state=lambda n: states.get(n))
        self.assertEqual(data["shadow_found"], {
            "filed": 3, "fixed": 1, "partial": False,
            "models": {"m-a": {"filed": 2, "fixed": 1}, "m-b": {"filed": 1, "fixed": 0}}})
        self.assertIn("shadow-found issues: 3 filed, 1 later fixed · m-a 2 filed, 1 fixed, "
                      "m-b 1 filed, 0 fixed", stats.report_text(data))
        none = stats.report({"repo": REPO, "id": "w"}, self.db, NOW - 60 * DAY, NOW - 40 * DAY,
                            breaches={}, pr_state=lambda n: None)
        self.assertEqual(none["shadow_found"], {})
        self.assertNotIn("shadow-found issues", stats.report_text(none))

    def test_shadow_found_pr_reads_are_bounded_and_marked_partial(self):
        # The shadow-found count reads its fix PRs under the same FIX_READS_MAX cap as the
        # issue fixes: past it a PR is left unread, the count says partial, and the text says so.
        for n in range(3):
            self.shadow_issue(20 + n, "m-a", 520 + n, "posted", NOW - 5000 + n)
            self.proposal(520 + n, "pr", 620 + n, NOW - 1000 + n)
        read = []

        def pr_state(number):
            read.append(number)
            return "merged"
        with mock.patch.object(stats, "FIX_READS_MAX", 2):
            found = stats_shadow.shadow_found(self.db, REPO, NOW - 7 * DAY, NOW, pr_state)
            self.assertEqual(sorted(read), [620, 621])
            self.assertEqual((found["filed"], found["fixed"], found["partial"]), (3, 2, True))
            data = stats.report({"repo": REPO, "id": "w"}, self.db, NOW - 7 * DAY, NOW,
                                breaches={}, pr_state=pr_state)
        self.assertEqual(data["shadow_found"], found)
        self.assertIn("shadow-found issues: 3 filed, 2 later fixed · m-a 3 filed, 2 fixed "
                      "(some PRs not read)", stats.report_text(data))

    def test_shadow_found_an_unreadable_fix_pr_is_partial_not_unfixed(self):
        # #1981: a fix PR GitHub could not read (None, or the read raising) is not "not fixed":
        # the count says partial. An issue another of whose PRs merged is fixed, not partial.
        self.shadow_issue(30, "m-a", 530, "posted", NOW - 5000)
        self.proposal(530, "pr", 630, NOW - 1000)
        for states in ({630: None}, {}):
            def pr_state(number, states=states):
                if number not in states:
                    raise OSError("GitHub down")
                return states[number]
            found = stats_shadow.shadow_found(self.db, REPO, NOW - 7 * DAY, NOW, pr_state)
            self.assertEqual((found["fixed"], found["partial"]), (0, True))
        self.proposal(530, "pr", 631, NOW - 900)
        found = stats_shadow.shadow_found(self.db, REPO, NOW - 7 * DAY, NOW,
                                   lambda n: {631: "merged"}.get(n))
        self.assertEqual((found["fixed"], found["partial"]), (1, False))
        found = stats_shadow.shadow_found(self.db, REPO, NOW - 7 * DAY, NOW, lambda n: "open")
        self.assertEqual((found["fixed"], found["partial"]), (0, False))

    def shared_fixes(self):
        """#3157: shadow-filed issues 540 and 541 both fixed by PR 640; issue 900 (not a
        shadow's) by PR 641, proposed first."""
        self.shadow_issue(40, "m-a", 540, "posted", NOW - 5000)
        self.shadow_issue(41, "m-a", 541, "posted", NOW - 4900)
        self.proposal(900, "pr", 641, NOW - 1100)
        self.proposal(540, "pr", 640, NOW - 1000)
        self.proposal(541, "pr", 640, NOW - 900)

    def report(self, states, reads):
        def pr_state(number):
            reads.append(number)
            if number not in states:
                raise OSError("GitHub down")
            return states[number]
        return stats.report({"repo": REPO, "id": "w"}, self.db, NOW - 7 * DAY, NOW,
                            breaches={}, pr_state=pr_state)

    def test_a_pr_both_sections_name_is_read_once_per_report(self):
        # #3157: the fix outcomes and the shadow-found count share one lookup per PR, for
        # overlapping and disjoint PRs and a PR fixing two issues; each section's answer stands.
        self.shared_fixes()
        reads = []
        data = self.report({640: "merged", 641: "open"}, reads)
        self.assertEqual(sorted(reads), [640, 641])
        self.assertEqual(data["fixes"]["outcomes"],
                         {"merged": 2, "closed": 0, "open": 1, "unknown": 0})
        self.assertEqual((data["shadow_found"]["fixed"], data["shadow_found"]["partial"]),
                         (2, False))
        later = []                                # a new report reads again: no cache outlives it
        data = self.report({640: "closed", 641: "merged"}, later)
        self.assertEqual(sorted(later), [640, 641])
        self.assertEqual(data["fixes"]["outcomes"]["closed"], 2)
        self.assertEqual(data["shadow_found"]["fixed"], 0)

    def test_a_failed_shared_read_is_unknown_in_both_sections_and_made_once(self):
        self.shared_fixes()
        reads = []
        data = self.report({641: "open"}, reads)  # 640's read raises
        self.assertEqual(sorted(reads), [640, 641])
        self.assertEqual(data["fixes"]["outcomes"]["unknown"], 2)
        self.assertEqual((data["shadow_found"]["fixed"], data["shadow_found"]["partial"]),
                         (0, True))

    def test_a_pr_one_section_skipped_at_its_cap_is_still_read_by_the_other(self):
        # A section's cap skips a PR without reading it; the skip is not shared, so the other
        # section, under its own cap, makes the real read.
        self.shared_fixes()
        reads = []
        with mock.patch.object(stats, "FIX_READS_MAX", 1):
            data = self.report({640: "merged", 641: "open"}, reads)
        self.assertEqual(reads, [641, 640])
        self.assertTrue(data["fixes"]["partial"])
        self.assertEqual(data["fixes"]["outcomes"]["unknown"], 2)
        self.assertEqual((data["shadow_found"]["fixed"], data["shadow_found"]["partial"]),
                         (2, False))

    def reviewed(self, pr, head, model):
        run_id = self.turn(pr, "reviewer", NOW - 5000)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET head=?, model=? WHERE id=?", (head, model, run_id))

    def ruled(self, pr, verdict, at, repo=REPO, head="f" * 40):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated) VALUES(?,?,?,?,?,?,?,?,?)",
                        (f"rule-{repo}-{pr}-{at}", repo, pr, head, "breach:3", verdict, "",
                         at, at))

    def disputed(self, pr, at):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO disputes(run_id,repo,pr,head,body,created) "
                        "VALUES(?,?,?,?,?,?)", (f"dispute-{pr}-{at}", REPO, pr, "f" * 40, "", at))

    def test_finding_outcomes_and_the_adjudicated_false_positive_rate(self):
        since, loop = NOW - 7 * DAY, {"repo": REPO, "id": "w"}
        h1, h2, h3 = "1" * 40, "2" * 40, "3" * 40
        self.reviewed(40, h1, "model-a")
        self.reviewed(41, h2, "model-b")

        def f(state, at, head=h1, missed=False):
            return {"state": state, "text": "x", "head": head, "missed": missed, "at": at}
        tracked = {
            "40": {"findings": {"F1": f("fixed", NOW - 900), "F2": f("withdrawn", NOW - 900),
                                "F3": f("open", NOW - 900), "F4": f("fixed", NOW - 900)}},
            "41": {"findings": {"F1": f("open", NOW - 900, h2), "F2": f("fixed", NOW - 900, h2)}},
            "46": {"findings": {"F1": f("open", NOW - 900, h1), "F2": f("fixed", NOW - 900, h1)}},
            "42": {"findings": {"F1": f("open", NOW - 900, h3), "F2": f("open", NOW - 900, h3)}},
            "43": {"findings": {"F1": f("open", NOW - 900, h3)}},
            "44": {"findings": {"F1": f("open", since - 10, h3), "F2": f("open", NOW, h3),
                                "F3": {"state": "open", "text": "legacy", "head": h3}}},
            "45": {"findings": {"F1": f("open", NOW - 400, h3)}},
            "junk": {"findings": {"F1": f("open", NOW - 900)}},
        }
        tracked["42"]["findings"]["F2"]["at"] = NOW - 300      # raised after the dispute
        self.ruled(40, "ACCEPT", NOW - 100)        # F3 overruled; F4 was fixed anyway
        self.ruled(41, "REJECT", NOW - 100)        # F1 upheld; F2 was fixed: not the ruling's
        self.ruled(46, "ACCEPT", NOW - 100, head="9" * 40)   # judged a later head: F1, still
        #                                            open since h1, is overruled; F2 stays fixed
        self.disputed(42, NOW - 500)               # F1 disputed; F2 came later: open
        self.ruled(42, "ACCEPT", NOW - 100, repo="other/repo")   # another repository's ruling
        self.ruled(43, "RESPEC", NOW - 100)
        self.ruled(45, "ACCEPT", NOW - 500)        # before F1 was raised: not about it
        data = stats.report(loop, self.db, since, NOW, breaches={}, pr_state=lambda n: None,
                            tracked=tracked)
        found = data["findings"]
        self.assertEqual({k: found[k] for k in stats.FINDING_OUTCOMES},
                         {"fixed": 4, "withdrawn": 1, "deferred": 0, "overruled": 2, "upheld": 1,
                          "respecified": 1, "disputed": 1, "open": 2})
        self.assertEqual((found["raised"], found["undated"]), (12, 1))
        self.assertEqual(found["false_positives"], {"overruled": 2, "ruled": 3})
        self.assertEqual(found["models"]["model-a"]["false_positives"], {"overruled": 1, "ruled": 1})
        self.assertEqual((found["models"]["model-b"]["upheld"],
                          found["models"]["model-b"]["fixed"]), (1, 1))
        self.assertEqual(found["models"]["unknown"]["raised"], 6)    # no reviewer run on 42-46
        out = stats.report_text(data)
        self.assertIn("findings: 12 raised · fixed 4, withdrawn 1, deferred 0, overruled 2, upheld 1, "
                      "respecified 1, disputed 1, open 2 · adjudicated false positives: 2 of 3 "
                      "ruled · 1 undated, in no window", out)
        self.assertIn("Findings by model", out)
        self.assertEqual(json.loads(json.dumps(data))["findings"]["raised"], 12)

    def test_issue_fix_reads_are_bounded(self):
        for n in range(3):
            self.proposal(30 + n, "pr", 130 + n, NOW - 100 + n)
        with mock.patch.object(stats, "FIX_READS_MAX", 2):
            fixes = stats.fix_outcomes(self.db, REPO, 0, NOW, lambda n: "open")
        self.assertEqual((fixes["outcomes"]["open"], fixes["outcomes"]["unknown"]), (2, 1))
        self.assertTrue(fixes["partial"])

    def test_operator_actions_are_named(self):
        with self.assertRaises(ValueError):
            self.sup.record_operator_action(REPO, 1, "merge")

    def test_report_without_a_ledger(self):
        data = stats.report({"repo": REPO, "id": "w"}, self.db.with_name("none.sqlite"), 0, NOW)
        self.assertIn("no run ledger yet", stats.report_text(data))

    def test_no_ledger_and_a_legacy_one(self):
        self.assertIsNone(stats.ledger(self.db.with_name("missing.sqlite"), REPO, 0))
        legacy = self.db.with_name("legacy.sqlite")
        con = sqlite3.connect(legacy)
        con.execute("CREATE TABLE runs (seat TEXT, state TEXT, repo TEXT, created REAL, "
                    "launch_intent REAL, updated REAL, error TEXT)")
        con.execute("INSERT INTO runs VALUES ('reviewer','succeeded',?,?,?,?,NULL)",
                    (REPO, NOW - 100, NOW - 90, NOW - 30))
        con.commit()
        con.close()
        self.assertEqual(stats.ledger(legacy, REPO, 0)["reviewer"]["ran"]["mean"], 60)

    def test_prompt_revision_changes_with_the_template(self):
        from diaktoros import prompts
        before = prompts.revision("reviewer")
        with mock.patch.dict(prompts.ISOLATED, {"reviewer": prompts.ISOLATED["reviewer"] + "x"}):
            self.assertNotEqual(prompts.revision("reviewer"), before)
        self.assertNotEqual(prompts.revision("fixer"), before)

    def test_stats_group_by_prompt_revision_and_model(self):
        since = NOW - 7 * DAY
        self.row("reviewer", "succeeded", NOW - 100, NOW - 90, NOW - 30)       # old row: unknown
        self.row("reviewer", "succeeded", NOW - 200, NOW - 190, NOW - 130)
        self.row("reviewer", "succeeded", NOW - 300, NOW - 290, NOW - 230)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET prompt_rev='aaa', model='m1' WHERE delivery IN ('d2','d3')")
            con.execute("UPDATE runs SET pr=5, head=delivery WHERE delivery IN ('d2','d3')")
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,verdict,"
                        "created) SELECT id,'posted','g',1,'APPROVE',created FROM runs "
                        "WHERE delivery='d2'")
        got = stats.revisions(self.db, REPO, since)
        self.assertEqual(set(got["prompt_rev"]), {"aaa", "unknown"})
        self.assertEqual(got["prompt_rev"]["aaa"]["turns"], 2)
        self.assertEqual(got["prompt_rev"]["aaa"]["verdicts"], {"APPROVE": 1})
        self.assertEqual(got["prompt_rev"]["aaa"]["rounds"]["max"], 2)
        self.assertEqual(got["model"]["unknown"]["turns"], 1)
        report = {"repo": REPO, "loop": "w", "since": since, "until": NOW,
                  "turns": stats.ledger(self.db, REPO, since), "revisions": got}
        self.assertIn("By prompt revision", stats.text(report))
        self.assertIn("m1", stats.text(report))

    def test_stats_group_by_thinking_and_unknown_is_not_off(self):
        since = NOW - 7 * DAY
        for i in range(4):
            self.row("reviewer", "succeeded", NOW - 100 - i, NOW - 90 - i, NOW - 30 - i)
        with ledger.connect(self.db) as con:
            for delivery, level in (("d1", "budget:8000"), ("d2", "off")):
                con.execute("UPDATE runs SET thinking=? WHERE delivery=?", (level, delivery))
        got = stats.revisions(self.db, REPO, since)
        self.assertEqual({k: g["turns"] for k, g in got["thinking"].items()},
                         {"budget:8000": 1, "off": 1, "unknown": 2})
        report = {"repo": REPO, "loop": "w", "since": since, "until": NOW,
                  "turns": stats.ledger(self.db, REPO, since), "revisions": got}
        self.assertIn("By thinking", stats.text(report))
        self.assertIn("budget:8000", stats.text(report))
        legacy = self.db.with_name("legacy3.sqlite")
        con = sqlite3.connect(legacy)
        con.execute("CREATE TABLE runs (seat TEXT, state TEXT, repo TEXT, created REAL, pr INTEGER)")
        con.execute("INSERT INTO runs VALUES ('reviewer','succeeded',?,?,1)", (REPO, NOW - 100))
        con.commit()
        con.close()
        self.assertEqual(stats.revisions(legacy, REPO, 0)["thinking"]["unknown"]["turns"], 1)

    def test_old_ledger_gains_the_thinking_column(self):
        old = self.db.with_name("old2.sqlite")
        Supervisor(old)
        with ledger.connect(old) as con:
            con.execute("ALTER TABLE runs DROP COLUMN thinking")
        Supervisor(old)
        with ledger.connect(old) as con:
            self.assertIn("thinking", {r[1] for r in con.execute("PRAGMA table_info(runs)")})

    def test_an_old_ledger_without_the_columns_reads_as_unknown(self):
        legacy = self.db.with_name("legacy2.sqlite")
        con = sqlite3.connect(legacy)
        con.execute("CREATE TABLE runs (seat TEXT, state TEXT, repo TEXT, created REAL, pr INTEGER)")
        con.execute("INSERT INTO runs VALUES ('reviewer','succeeded',?,?,1)", (REPO, NOW - 100))
        con.commit()
        con.close()
        got = stats.revisions(legacy, REPO, 0)
        self.assertEqual(got["prompt_rev"]["unknown"]["turns"], 1)
        self.assertEqual(got["model"]["unknown"]["turns"], 1)

    def test_old_ledger_is_migrated_additively(self):
        old = self.db.with_name("old.sqlite")
        Supervisor(old)    # current schema
        with ledger.connect(old) as con:
            con.execute("ALTER TABLE runs DROP COLUMN prompt_rev")
            con.execute("ALTER TABLE runs DROP COLUMN model")
        Supervisor(old)
        with ledger.connect(old) as con:
            cols = {r[1] for r in con.execute("PRAGMA table_info(runs)")}
        self.assertTrue({"prompt_rev", "model", "seat"} <= cols)

    def test_the_ledger_is_opened_read_only(self):
        with mock.patch.object(stats.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            stats.ledger(self.db, REPO, 0)
        self.assertIn("mode=ro", connect.call_args.args[0])


class Finished(sm.Worker):
    def test_a_completed_turn_records_when_it_ended(self):
        before = time.time()
        _, row, _ = self.run_seat("reviewer")
        self.assertEqual(row[0], "succeeded")
        with ledger.connect(self.root / "ledger.sqlite") as con:
            end = con.execute("SELECT finished FROM runs").fetchone()[0]
        self.assertGreaterEqual(end, before)

    def test_a_launched_turn_records_prompt_revision_and_resolved_model(self):
        from diaktoros import prompts
        _, row, _ = self.run_seat("reviewer")
        self.assertEqual(row[0], "succeeded")
        with ledger.connect(self.root / "ledger.sqlite") as con:
            rev, model, seat = con.execute("SELECT prompt_rev, model, seat FROM runs").fetchone()
        self.assertEqual(rev, prompts.revision("reviewer"))
        self.assertRegex(rev, r"^[0-9a-f]{12}$")
        self.assertTrue(model)
        self.assertEqual(seat, "reviewer")

    def test_a_turn_records_the_thinking_level_the_proxy_saw(self):
        def seen(level):
            def turn(kw):
                kw["observed"]["thinking"] = level
                return 0
            return turn
        for level in ("budget:8000", "effort:high", "off", None):
            with self.subTest(level=level):
                self.run_seat("reviewer", turn=seen(level))
                with ledger.connect(self.root / "ledger.sqlite") as con:
                    got = con.execute("SELECT thinking FROM runs ORDER BY rowid DESC").fetchone()[0]
                self.assertEqual(got, level)

    def test_an_adaptive_request_through_the_proxy_reaches_the_ledger(self):
        """#1929 (review of #2456, F2): a Claude adaptive-thinking request goes through a real
        proxy (``InferenceCapability``, ``anthropic_messages``, a stub upstream); the turn's
        own exit step (``trusted_turn._observe_exit``) copies what the proxy saw into
        ``observed``, and the supervisor writes it to the run's ledger row."""
        import types
        import test_oauth_seats as oauth
        from diaktoros import trusted_turn
        from diaktoros.inference_proxy import InferenceCapability

        def through_proxy(request):
            def turn(kw):
                with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as sockets, \
                        oauth.Upstream(lambda h, r: oauth.send_json(h)) as up, \
                        InferenceCapability(pathlib.Path(sockets) / "cap",
                                            up.url("/v1/messages"), "KEY",
                                            model="m", quota=3,
                                            api_mode="anthropic_messages") as cap:
                    self.assertEqual(oauth.post(cap, request)[0], 200)
                    trusted_turn._observe_exit(
                        kw["observed"], cap,
                        types.SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
                        types.SimpleNamespace(recorded=[]))
                return 0
            return turn
        for request, want in (({"max_tokens": 8000, "thinking": {"type": "adaptive"},
                                "output_config": {"effort": "low"}}, "effort:low"),
                              ({"max_tokens": 8000, "thinking": {"type": "adaptive"}}, "adaptive")):
            with self.subTest(want=want):
                self.run_seat("reviewer", turn=through_proxy(request))
                with ledger.connect(self.root / "ledger.sqlite") as con:
                    got = con.execute("SELECT thinking FROM runs ORDER BY rowid DESC").fetchone()[0]
                self.assertEqual(got, want)


for _name in [n for n in dir(sm.Worker) if n.startswith("test_")]:
    setattr(Finished, _name, None)   # its own tests run in test_seat_models


class GitHub(unittest.TestCase):
    LOOP = {"repo": REPO, "read_token": "reader", "reviewers": ["critic"]}

    def fake(self, prs, reviews, fail=()):
        def api(loop, path, method="GET", body=None, login=None):
            self.assertEqual((method, login), ("GET", "reader"))
            if path in fail:
                return None
            if "/pulls?state=all" in path:
                page = int(path.rsplit("page=", 1)[1])
                return prs[(page - 1) * 100:page * 100]
            return reviews.get(int(path.split("/pulls/")[1].split("/")[0]), [])
        return api

    def patched(self, api):
        """Route both the PR listing (gh.api) and the paged review read (gh.fetch) to ``api``."""
        def fetch(loop, path, method="GET", body=None, login=None):
            data = api(loop, path, method, body, login)
            return data, ("" if data is not None else "failed")
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(gh, "api", side_effect=api))
        stack.enter_context(mock.patch.object(gh, "fetch", side_effect=fetch))
        return stack

    def pr(self, number, author, created, merged=None, state="closed"):
        return {"number": number, "user": {"login": author}, "created_at": iso(created),
                "merged_at": iso(merged) if merged else None, "state": state}

    def review(self, login, state, at):
        return {"user": {"login": login}, "state": state, "submitted_at": iso(at)}

    def test_prs_merges_reviews_and_rounds(self):
        since = NOW - 7 * DAY
        prs = [self.pr(3, "coder", NOW - 1000, None, "open"),
               self.pr(2, "coder", NOW - 5000, NOW - 1400),
               self.pr(1, "human", NOW - 9000, NOW - 8400),
               self.pr(0, "coder", since - 10, since + 10)]           # opened before the window
        reviews = {2: [self.review("critic", "CHANGES_REQUESTED", NOW - 4880),
                       self.review("critic", "APPROVED", NOW - 2000),
                       self.review("arbiter", "APPROVED", NOW - 1500)],
                   # Another reviewer's change request is not a round of the loop's reviewer.
                   1: [self.review("critic", "APPROVED", NOW - 8940),
                       self.review("arbiter", "CHANGES_REQUESTED", NOW - 8900)],
                   3: []}
        with self.patched(self.fake(prs, reviews)):
            got = stats.github(self.LOOP, since)
        self.assertEqual((got["opened"], got["merged"], got["open"], got["partial"]),
                         (3, 2, 1, False))
        self.assertEqual(got["authors"], {"coder": 2, "human": 1})
        self.assertEqual(got["reviewers"]["arbiter"]["states"],
                         {"CHANGES_REQUESTED": 1, "APPROVED": 1})
        self.assertEqual(got["open_to_merge"]["all"]["median"], 2100)   # 3600 s and 600 s
        self.assertEqual(got["open_to_merge"]["coder"]["max"], 3600)
        critic = got["reviewers"]["critic"]
        self.assertEqual((critic["reviews"], critic["states"]),
                         (3, {"CHANGES_REQUESTED": 1, "APPROVED": 2}))
        self.assertEqual(critic["first_review"]["median"], 90)       # 120 s and 60 s
        self.assertEqual(got["changes_requested_rounds"], {"0": 1, "1": 1})
        text = stats.text({"repo": REPO, "loop": "w", "since": since, "until": NOW,
                           "turns": {}, "github": got})
        self.assertIn("PRs opened 3 · merged 2 · open 1", text)
        self.assertIn("change-request rounds per reviewed PR: 0: 1, 1: 1", text)

    def paged_reviews(self, many, fail_page=None):
        prs = [self.pr(1, "coder", NOW - 5000)]
        base = self.fake(prs, {})

        def api(loop, path, method="GET", body=None, login=None):
            if "/reviews" in path:
                self.assertEqual(login, "reader")
                page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
                return None if page == fail_page else many[(page - 1) * 100:page * 100]
            return base(loop, path, method, body, login)
        with self.patched(api):
            return stats.github(self.LOOP, NOW - DAY)

    def test_reviews_beyond_the_first_page_are_counted(self):
        many = [self.review("arbiter", "COMMENTED", NOW - 4000 + n) for n in range(100)]
        many += [self.review("critic", "APPROVED", NOW - 100)]
        got = self.paged_reviews(many)
        self.assertFalse(got["partial"])
        self.assertEqual(got["reviewers"]["arbiter"]["reviews"], 100)
        self.assertEqual(got["reviewers"]["critic"]["reviews"], 1)

    def test_a_failed_second_review_page_is_partial_not_truncated(self):
        many = [self.review("arbiter", "COMMENTED", NOW - 4000 + n) for n in range(100)]
        got = self.paged_reviews(many, fail_page=2)
        self.assertTrue(got["partial"])
        self.assertNotIn("arbiter", got["reviewers"])

    def test_a_failed_read_is_a_lower_bound(self):
        prs = [self.pr(1, "coder", NOW - 100)]
        failing = {f"/repos/{REPO}/pulls/1/reviews?per_page=100"}
        with self.patched(self.fake(prs, {}, failing)):
            got = stats.github(self.LOOP, NOW - DAY)
        self.assertTrue(got["partial"])
        self.assertIn("lower bounds", "\n".join(stats._github_parts(got)[0]))
        with self.patched(lambda *a, **k: None):
            self.assertTrue(stats.github(self.LOOP, NOW - DAY)["partial"])

    def test_the_page_cap_is_a_lower_bound_but_not_a_failed_read(self):
        total = stats.GITHUB_PAGES_MAX * 100
        prs = [self.pr(n, "coder", NOW - n) for n in range(1, total + 1)]   # all in the window
        with self.patched(self.fake(prs, {})):
            got = stats.github(self.LOOP, NOW - DAY)
        self.assertEqual(got["opened"], total)
        self.assertTrue(got["capped"])
        self.assertFalse(got["partial"])
        note = "\n".join(stats._github_parts(got)[0])
        self.assertIn("lower bounds", note)
        self.assertNotIn("read failed", note)
        report = {"repo": REPO, "loop": "w", "since": NOW - DAY, "until": NOW,
                  "turns": {}, "github": got}
        self.assertNotIn("read failed", stats.text(report))
        # A failed read keeps its own note, and a window inside the cap is neither.
        failing = {f"/repos/{REPO}/pulls/1/reviews?per_page=100"}
        with self.patched(self.fake(prs, {}, failing)):
            both = stats.github(self.LOOP, NOW - DAY)
        self.assertTrue(both["partial"] and both["capped"])
        self.assertIn("a GitHub read failed", "\n".join(stats._github_parts(both)[0]))
        with self.patched(self.fake(prs[:150], {})):
            small = stats.github(self.LOOP, NOW - DAY)
        self.assertEqual((small["capped"], small["partial"]), (False, False))

    def test_a_page_that_crosses_the_window_start_is_the_last_one_read(self):
        prs = [self.pr(n, "coder", NOW - n * 60) for n in range(100)]     # newest first
        since = NOW - 49.5 * 60                                           # 50 inside the window
        fake = self.fake(prs, {})

        def api(loop, path, *args, **kwargs):
            self.assertNotIn("page=2", path)
            return fake(loop, path, *args, **kwargs)
        with self.patched(api):
            self.assertEqual(stats.github(self.LOOP, since)["opened"], 50)

    def test_html_escapes_what_github_says(self):
        prs = [self.pr(1, "<script>x</script>", NOW - 100)]
        reviews = {1: [self.review("<script>y</script>", "APPROVED", NOW - 50)]}
        with self.patched(self.fake(prs, reviews)):
            got = stats.github(self.LOOP, NOW - DAY)
        page = stats.as_html({"repo": REPO, "loop": "w", "since": NOW - DAY, "until": NOW,
                              "turns": {}, "github": got})
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;script&gt;", page)


class HtmlMissingLedger(unittest.TestCase):
    def page(self, turns):
        return stats.as_html({"repo": REPO, "loop": "w", "since": NOW - DAY, "until": NOW,
                              "turns": turns})

    def test_missing_ledger_is_unavailable_not_empty(self):
        missing, empty = self.page(None), self.page({})
        self.assertIn("no run ledger yet", missing)
        self.assertNotIn("No turns in this window", missing)
        self.assertIn("No turns in this window", empty)
        self.assertNotIn("no run ledger yet", empty)


class Cli(unittest.TestCase):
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
        t.reset(prs={})

    def cli(self, *argv):
        return t.run_cli(t.parser_for({}).parse_args(list(argv)))

    def test_report_command_across_loops(self):
        db = run_supervisor.production_ledger()
        sup = Supervisor(db)
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("rep-1", t.REPO, 41, "a" * 40, "reviewer")
        rc, out = self.cli("report")
        self.assertEqual(rc, 0, out)
        self.assertIn("PRs reviewed", out)
        self.assertIn("most stuck", out)
        self.assertIn("escalations: 0 (+0 vs previous)", out)       # the loop's own markers
        self.assertIn("findings: 0 raised", out)                    # and its finding record
        rc, out = self.cli("report", "--json")
        self.assertEqual(rc, 0, out)
        self.assertIn("reviews_before", json.loads(out)[0])
        self.assertEqual(json.loads(out)[0]["escalations"]["total"], 0)
        rc, out = self.cli("report", "--since", "soon")
        self.assertEqual(rc, 2)

    def test_text_json_and_html(self):
        loop_id = json.loads((t.LOOPS_DIR / "widgets.json").read_text())["id"]
        db = run_supervisor.production_ledger()
        sup = Supervisor(db)
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue("stats-1", t.REPO, 41, "a" * 40, "reviewer")
        with ledger.connect(db) as con:
            con.execute("UPDATE runs SET state='succeeded', launch_intent=created+5, "
                        "finished=created+65, error=? WHERE delivery='stats-1'", (SECRET,))
        rc, out = self.cli("stats", "--loop", loop_id)
        self.assertEqual(rc, 0, out)
        self.assertIn("reviewer", out)
        self.assertIn("60 s", out)
        rc, out = self.cli("stats", "--loop", loop_id, "--json")
        self.assertEqual(json.loads(out)["turns"]["reviewer"]["states"]["succeeded"] >= 1, True)
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            page = pathlib.Path(tmp) / "index.html"
            rc, out = self.cli("stats", "--loop", loop_id, "--html", str(page))
            self.assertEqual(rc, 0, out)
            self.assertTrue(page.read_text().startswith("<!doctype html>"))
            self.assertNotIn("exploded", page.read_text())
        rc, out = self.cli("stats", "--loop", loop_id, "--since", "soon")
        self.assertEqual(rc, 2)
        self.assertIn("--since", out)
        rc, out = self.cli("stats", "--loop", "nope")
        self.assertEqual(rc, 2)


class Docs(unittest.TestCase):
    def test_report_docs_name_every_escalation_kind(self):
        """#2547: ``docs/commands.md`` lists every bucket the report's escalations line prints,
        and says what each ``escalated.by`` means."""
        doc = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "commands.md").read_text()
        text = " ".join(doc.split())
        for kind in ("cap", *stats.ESCALATION_KINDS):
            self.assertTrue(f"`by {kind}`" in text, f"docs/commands.md never lists `by {kind}`")
        for kind in stats.ESCALATION_KINDS:
            self.assertTrue(f"(`{kind}`" in text, f"docs/commands.md never says what {kind} is")


if __name__ == "__main__":
    unittest.main()
