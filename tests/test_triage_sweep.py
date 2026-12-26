"""#849: a webhook burst over the gateway's rate_limit drops triage deliveries (HTTP 429, no
redelivery). The watchdog sweep queues the triage of an issue the gate would have queued, and
doctor warns on a low rate_limit (tests in test_rate_limit_doctor.py). Driven through
``watchdog.sweep_loop`` (the enforcing entry point) and ``hermes dk status``."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
from diaktoros import config, gate, gh, run_supervisor  # noqa: E402
from diaktoros import watch_mode  # noqa: E402
from diaktoros import triage_sweep  # noqa: E402
from diaktoros.cli import operations  # noqa: E402
from scripts import watchdog  # noqa: E402

LABELS = ["bug", "feature", "P1"]


def iso(age_s: float) -> str:
    # Age is relative to the moment the issue is built, not module import: the sweep reads the
    # clock when it runs, and in a long suite run import time can be minutes (> GRACE_S) earlier.
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - age_s))


def issue(number, author="owner", age=3600.0, labels=(), pr=False):
    out = {"number": number, "state": "open", "user": {"login": author}, "created_at": iso(age),
           "labels": [{"name": name} for name in labels]}
    if pr:
        out["pull_request"] = {"url": "x"}
    return out


class SweepBase(fg.Base):
    def setUp(self):
        super().setUp()
        self.loop = {**config.load_id("one"),
                     "triage": {"route": "one-triage", "profile": "arbiter",
                                "authors": ["owner"], "labels": list(LABELS),
                                "max_labels": 3, "comment": False}}
        self.db = config.host_path("ledger")
        self.sup = run_supervisor.Supervisor(self.db)
        self.enqueued = []

    def fake_enqueue(self, loop, seat, number, head, *, turn_key=""):
        self.enqueued.append((seat, number, head, turn_key))
        with mock.patch.object(self.sup, "_spawn"):
            return self.sup.submit(f"{loop['repo']}:{number}:{head}:{seat}:{turn_key}",
                                   loop["repo"], number, head, seat, turn_key=turn_key)

    def sweep(self, issues, read=None, ledger_error=None):
        # ``read`` replaces the listing stub: pass ``gh.open_issues_read`` to run the real one.
        # ``ledger_error``: an exception ``gate.isolated_supervisor`` raises (no private runtime).
        with mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(gate, "hooks_armed", return_value=True), \
             mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(gh, "open_prs", return_value=[]), \
             mock.patch.object(gh, "open_issues_read",
                               read or mock.Mock(return_value=(issues, ""))), \
             mock.patch.object(gate, "isolated_supervisor",
                               **({"side_effect": ledger_error} if ledger_error
                                  else {"return_value": self.sup})), \
             mock.patch.object(gate, "enqueue_isolated", side_effect=self.fake_enqueue), \
             mock.patch.object(watchdog, "retry_pending_breaches"), \
             mock.patch.object(watchdog, "record_overrides"), \
             mock.patch.object(watchdog.routes, "fire"), \
             mock.patch.object(watchdog.observer, "notify"), \
             mock.patch.object(watchdog.observer, "retry", return_value=0), \
             mock.patch.object(watchdog.observer, "flush"):
            return watchdog.sweep_loop(self.loop, self.st)


class Sweep(SweepBase):
    def test_untriaged_issue_without_a_ledger_row_is_queued_by_the_sweep(self):
        lines = self.sweep([issue(7)])
        self.assertEqual(self.enqueued, [("triage", 7, config.TRIAGE_HEAD, "triage")])
        self.assertTrue(any("#7 triage queued late" in line and "webhook delivery was missed" in line
                            for line in lines), lines)
        self.assertEqual(list(self.st.late_triage()), [7])

    def test_issues_that_are_not_triages_to_queue_are_left_alone(self):
        self.fake_enqueue(self.loop, "triage", 6, config.TRIAGE_HEAD, turn_key="triage")
        self.enqueued.clear()
        lines = self.sweep([
            issue(1, labels=["bug"]),             # a person labelled it
            issue(2, author="stranger"),          # not in triage.authors
            issue(3, pr=True),                    # a pull request
            issue(4, age=30.0),                   # too new: the gate's delivery may still come
            issue(5, age=30 * 86400.0),           # a backlog from before the loop
            issue(6),                             # already has a triage row in the ledger
        ])
        self.assertEqual(self.enqueued, [])
        self.assertEqual([line for line in lines if "queued late" in line], [])
        self.assertEqual(self.st.late_triage(), {})

    def test_an_issue_a_maintainer_sent_to_the_fixer_is_left_alone(self):
        # Shadow review of #1005 (F2): the fix label is not a triage label, so triage_blocker
        # lets it through; only the sweep's own fix_label check keeps it out. Disabling that
        # check left every test green.
        self.loop = {**self.loop, "triage": {**self.loop["triage"], "fix_label": "agent-fix"}}
        self.sweep([issue(1, labels=["Agent-Fix"]),     # handed to the fixer (case-insensitive)
                    issue(2, labels=["unrelated"])])    # a label that is neither: still triaged
        self.assertEqual([e[1] for e in self.enqueued], [2])
        self.enqueued.clear()
        self.loop = {**self.loop, "triage": {k: v for k, v in self.loop["triage"].items()
                                             if k != "fix_label"}}
        self.sweep([issue(3, labels=["agent-fix"])])    # no fix label configured: triaged
        self.assertEqual([e[1] for e in self.enqueued], [3])

    def test_a_second_sweep_does_not_queue_it_again_and_the_sweep_is_bounded(self):
        many = [issue(n, age=7200.0 + n) for n in range(100, 100 + triage_sweep.PER_SWEEP + 4)]
        self.sweep(many)
        self.assertEqual(len(self.enqueued), triage_sweep.PER_SWEEP)
        self.assertEqual([e[1] for e in self.enqueued], sorted(e[1] for e in self.enqueued))
        self.enqueued.clear()
        self.sweep(many)                          # the rest, not the ones already queued
        self.assertEqual(len(self.enqueued), 4)
        self.enqueued.clear()
        self.sweep(many)
        self.assertEqual(self.enqueued, [])

    def test_an_issue_a_sweep_left_is_not_promised_to_a_later_one(self):
        # Vex, PR #3448 r1 F1: the operator was told that the rest wait for the next sweep.
        full = [issue(n, age=7200.0) for n in range(1, triage_sweep.PER_SWEEP + 1)]
        left = [issue(n, age=3600.0) for n in range(50, 53)]
        self.sweep(full + left)
        self.assertFalse({50, 51, 52} & {e[1] for e in self.enqueued})
        self.enqueued.clear()
        self.sweep([issue(50, age=triage_sweep.HORIZON_S + 60), {**left[1], "state": "closed"},
                    issue(52, labels=["bug"])])       # the next sweep comes too late for each
        self.assertEqual(self.enqueued, [])
        guide = (pathlib.Path(__file__).resolve().parents[1] / "docs" / "commands.md").read_text()
        for said in (triage_sweep.rule(), " ".join(guide.split())):
            self.assertRegex(said, r"queued by a later sweep only if one runs while [^.]* still "
                                   r"[^.]*, and otherwise never")

    def saturated_sweep(self, exactly=False, probe=None, **kwargs):
        """The real ``gh.open_issues_read`` over five full stubbed pages; returns (lines, paths).

        With ``exactly`` the listing ends there: the page past the bound is empty. ``probe`` is
        a ``(items, error)`` reply for that page instead (an unreadable probe)."""
        seen = []

        def fetch(loop, path, *args, **kw):
            seen.append(path)
            if path.endswith(f"&page={gh.MAX_ISSUE_PAGES + 1}"):
                if probe is not None:
                    return probe
                if exactly:
                    return [], None
            if "&page=" not in path:          # newest page: 99 PRs and the one missed issue
                return [issue(900 + n, pr=True) for n in range(99)] + [issue(7)], None
            return [issue(5000 + n, pr=True) for n in range(gh.REVIEW_PAGE_SIZE)], None

        with mock.patch.object(gh, "fetch", side_effect=fetch):
            return self.sweep(None, read=gh.open_issues_read, **kwargs), seen

    def deep_sweep(self, recent_pages):
        """The real ``gh.open_issues_read`` over ``recent_pages`` full pages of recent PRs, then a
        full page whose first item is an eligible issue 2 days old (#8) and whose last is past the
        horizon; a page after that fails the test. Returns (lines, paths)."""
        seen = []

        def fetch(loop, path, *args, **kw):
            seen.append(path)
            page = int(path.rsplit("&page=", 1)[1]) if "&page=" in path else 1
            if page <= recent_pages:
                return [issue(5000 + n, pr=True) for n in range(gh.REVIEW_PAGE_SIZE)], None
            if page == recent_pages + 1:
                return ([issue(8, age=2 * 86400.0)]
                        + [issue(6000 + n, pr=True, age=2 * 86400.0)
                           for n in range(gh.REVIEW_PAGE_SIZE - 2)]
                        + [issue(9, age=triage_sweep.HORIZON_S + 3600.0)]), None
            return [], None

        with mock.patch.object(gh, "fetch", side_effect=fetch):
            return self.sweep(None, read=gh.open_issues_read), seen

    def test_an_eligible_issue_older_than_the_newest_500_is_read_and_queued(self):
        # #1147: five full pages of recent items used to hide #8 (and alert on every sweep). The
        # listing now goes on until a page reaches issues past the horizon. Driven through
        # watchdog.sweep_loop with the real gh.open_issues_read.
        lines, seen = self.deep_sweep(gh.MAX_ISSUE_PAGES - 20)
        self.assertGreater(len(seen), 5)
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES - 19)      # stopped at the horizon page
        self.assertEqual([e[1] for e in self.enqueued], [8])      # #9 is past the horizon
        self.assertEqual([line for line in lines if "not checked" in line], [])

    def test_a_window_past_the_page_bound_still_alerts(self):
        # The page bound still holds: a window longer than MAX_ISSUE_PAGES pages is incomplete.
        lines, seen = self.saturated_sweep()
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES + 1)
        self.assertTrue(any("not checked" in line for line in lines), lines)

    def test_an_exact_five_page_listing_with_nothing_older_raises_no_alert(self):
        # #1146: a full fifth page does not prove a sixth exists; the sweep probes it.
        lines, seen = self.saturated_sweep(exactly=True)
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES + 1)
        self.assertEqual([e[1] for e in self.enqueued], [7])
        self.assertEqual([line for line in lines if "not checked" in line], [])

    def test_an_unreadable_probe_still_alerts_and_queues_the_newest(self):
        # The page past the bound fails: not proven whole, so the sweep keeps the pages it read.
        lines, seen = self.saturated_sweep(probe=(None, "HTTP 500"))
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES + 1)
        self.assertEqual([e[1] for e in self.enqueued], [7])
        self.assertTrue(any("older issues" in line and "not checked" in line
                            for line in lines), lines)

    def test_an_unreadable_probe_alert_does_not_claim_the_listing_exceeds_the_bound(self):
        # #1727: exactly five full pages and a failed sixth: the alert names the unread page and
        # its error, not "exceeds 5 full pages" (which is not known).
        lines, _ = self.saturated_sweep(probe=(None, "HTTP 500"))
        alert = [line for line in lines if "not checked" in line]
        self.assertEqual(len(alert), 1, lines)
        self.assertNotIn("exceeds", alert[0])
        self.assertIn(f"page {gh.MAX_ISSUE_PAGES + 1}, past the {gh.MAX_ISSUE_PAGES}-page bound, "
                      "could not be read: HTTP 500", alert[0])

    def test_a_saturated_listing_alerts_even_when_the_run_ledger_is_unavailable(self):
        # The ledger-unavailable branch returns the incomplete-listing alert (not []).
        lines, seen = self.saturated_sweep(ledger_error=RuntimeError("no private runtime"))
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES + 1)     # the bound and one probe
        self.assertEqual(self.enqueued, [])
        self.assertTrue(any("older issues" in line and "not checked" in line
                            for line in lines), lines)

    def test_a_saturated_listing_still_queues_the_newest_and_alerts(self):
        # #1037: past gh.MAX_ISSUE_PAGES the sweep queued nothing and said nothing. Driven
        # through watchdog.sweep_loop with the real gh.open_issues_read over stubbed pages.
        lines, seen = self.saturated_sweep()
        self.assertIn("direction=desc", seen[0])
        self.assertEqual(len(seen), gh.MAX_ISSUE_PAGES + 1)     # the bound and one probe
        self.assertEqual([e[1] for e in self.enqueued], [7])
        self.assertTrue(any("older issues" in line and "not checked" in line
                            for line in lines), lines)
        self.assertTrue(any(f"exceeds {gh.MAX_ISSUE_PAGES} full pages" in line
                            for line in lines), lines)

    def test_a_whole_listing_raises_no_incomplete_alert(self):
        lines = self.sweep([issue(7)])
        self.assertEqual([line for line in lines if "not checked" in line], [])

    def test_a_loop_without_triage_reads_no_issues(self):
        self.loop = config.load_id("one")
        with mock.patch.object(gh, "open_issues_read") as read:
            self.sweep([issue(7)])
        read.assert_not_called()
        self.assertEqual(self.enqueued, [])

    def set_run_state(self, number, state):
        with self.sup._connect() as con:
            con.execute("UPDATE runs SET state=? WHERE seat='triage' AND pr=?", (state, number))

    def status_out(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
             mock.patch.object(operations, "_pinned_seat_notes", return_value=[]):
            self.assertEqual(operations.cmd_status(mock.Mock(loop="one")), 0, out.getvalue())
        return out.getvalue()

    def test_a_late_triage_entry_is_dropped_once_its_triage_succeeded(self):
        # #1038: the entry (and `status`'s "webhook delivery was missed") outlived the triage.
        issues = [issue(7), issue(8), issue(9)]
        self.sweep(issues)
        self.assertEqual(sorted(self.st.late_triage()), [7, 8, 9])
        self.set_run_state(7, "succeeded")
        self.set_run_state(8, "failed")               # not resolved: stays noted
        self.sweep(issues)                            # the watchdog sweep settles the entries
        self.assertEqual(sorted(self.st.late_triage()), [8, 9])
        text = self.status_out()
        self.assertNotIn("issue #7 triage queued late", text)
        self.assertIn("issue #8 triage queued late", text)
        self.assertIn("issue #9 triage queued late", text)
        self.set_run_state(8, "succeeded")
        self.set_run_state(9, "succeeded")
        self.sweep([])                                # even once the issue left the open list
        self.assertEqual(self.st.late_triage(), {})
        self.assertNotIn("triage queued late", self.status_out())

    def test_a_late_triage_entry_is_dropped_when_triage_is_off_or_the_read_fails(self):
        # #1136: the cleanup sat behind the triage-enabled check and the open-issues read.
        self.sweep([issue(7), issue(8)])
        self.assertEqual(sorted(self.st.late_triage()), [7, 8])
        self.set_run_state(7, "succeeded")
        self.set_run_state(8, "succeeded")
        failing = mock.Mock(return_value=(None, "HTTP 502"))
        with mock.patch.object(triage_sweep, "log"):
            self.sweep(None, read=failing)            # the issue read fails
        failing.assert_called_once()
        self.assertEqual(self.st.late_triage(), {})
        self.sweep([issue(9)])                        # note one more, then turn triage off
        self.set_run_state(9, "succeeded")
        self.loop = config.load_id("one")
        with mock.patch.object(gh, "open_issues_read") as read:
            self.sweep([])
        read.assert_not_called()
        self.assertEqual(self.st.late_triage(), {})

    def test_an_unavailable_ledger_is_logged_once_per_sweep_with_late_entries(self):
        # #1316: the cleanup and the queued fetch both logged the one ledger failure.
        self.sweep([issue(7)])
        self.assertEqual(sorted(self.st.late_triage()), [7])
        with mock.patch.object(triage_sweep, "log") as log:
            lines = self.sweep([issue(8)], ledger_error=RuntimeError("no private runtime"))
        messages = [call.args[0] for call in log.call_args_list]
        self.assertEqual(len([m for m in messages if "run ledger unavailable" in m]), 1, messages)
        self.assertEqual([m for m in messages if "cleanup failed" in m], [])
        self.assertEqual(self.enqueued, [("triage", 7, config.TRIAGE_HEAD, "triage")])
        self.assertEqual(sorted(self.st.late_triage()), [7])     # the line stays
        self.assertEqual([line for line in lines if "queued late" in line], [])

    def test_with_no_late_entries_the_sweep_reads_the_ledger_once(self):
        # #1731: with nothing noted, resolve_late makes no ledger call; only the sweep's own
        # fetch of the queued triage seats reads it.
        self.assertEqual(self.st.late_triage(), {})
        with mock.patch.object(self.sup, "seat_numbers", wraps=self.sup.seat_numbers) as seats:
            self.sweep([])
        self.assertEqual([call.args for call in seats.call_args_list],
                         [(self.loop["repo"], "triage")])

    def test_status_names_an_issue_the_sweep_queued_late(self):
        self.sweep([issue(7)])
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
             mock.patch.object(operations, "_pinned_seat_notes", return_value=[]):
            rc = operations.cmd_status(mock.Mock(loop="one"))
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("issue #7 triage queued late", out.getvalue())
        self.assertIn("the webhook delivery was missed", out.getvalue())


class Wrap(unittest.TestCase):
    """#1137: the module docstring and the docs section on this sweep keep the 100-column wrap
    the text around them uses, and no docstring line breaks after a lone "A"."""

    WIDTH = 100
    ROOT = pathlib.Path(__file__).resolve().parents[1]

    def burst_section(self):
        text = (self.ROOT / "docs" / "issues.md").read_text()
        head = "## A burst of issues over the gateway's rate limit"
        return text.split(head, 1)[1].split("\n## ", 1)[0].splitlines()

    def test_the_docstring_is_wrapped_to_the_width_without_a_dangling_article(self):
        lines = triage_sweep.__doc__.splitlines()
        self.assertEqual([line for line in lines if len(line) > self.WIDTH], [])
        self.assertEqual([line for line in lines if line.endswith(" A")], [])

    def test_the_docs_section_is_wrapped_to_the_width(self):
        lines = self.burst_section()
        self.assertIn("**Recovery sweep.**", "\n".join(lines))
        self.assertEqual([line for line in lines if len(line) > self.WIDTH], [])


if __name__ == "__main__":
    unittest.main()
