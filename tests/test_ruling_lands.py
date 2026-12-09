"""#2951: the host acts on a ruling as it lands, not at the next watchdog sweep.

``ruling_lands.act`` runs right after the broker records a ruling: it files that ruling's
follow-ups and acts on an ACCEPT (the approval, and the dismissal of the change request it
overruled) for that one PR. The sweep stays the backstop, and each write is claimed before it is
sent, so a step done here is never done again there, and one that failed or waited here the sweep
does exactly once. The broker's wiring is driven through a real ``RunBroker``; the approval and
the filing through the real ledger, with GitHub mocked, as their own sweep tests do.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_adjudicator_isolated as tai  # noqa: E402
import test_ruled_approval_sweep as trs  # noqa: E402
import test_ruling_issues as tri  # noqa: E402
from diaktoros import broker, ci, config, gh, ruled_approval, ruling_issues, ruling_lands  # noqa: E402
from diaktoros import util  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402


class Broker(tai.Ruling):
    """The broker runs both steps once the ruling is recorded, for that PR only. On the broker
    ruling tests' fixture; their own tests run in their module, not again here."""

    def land(self, request, approves=True, **patches):
        self.loop = {**self.loop, "adjudicator_approves": approves,
                     "seats": {**self.loop["seats"], "adjudicator": {"login": "adj"}}}
        filed = mock.Mock(return_value=[301], **patches.get("filed", {}))
        approved = mock.Mock(return_value=[], **patches.get("approved", {}))
        with mock.patch.object(ruling_issues, "file_pending", filed), \
                mock.patch.object(ruled_approval, "sweep", approved), \
                mock.patch.object(util, "log"):
            answer = self.send(self.start(), request)
        self.assertEqual(answer, {"ok": True, "result": {"accepted": True}})
        return filed, approved

    def test_an_accept_files_its_follow_ups_and_is_acted_on_at_once(self):
        filed, approved = self.land(self.ruling())
        self.assertEqual(filed.call_args.kwargs["number"], 7)
        self.assertEqual(str(filed.call_args.kwargs["db"]), str(self.db))
        [(loop, _st, prs, _log)] = [c.args for c in approved.call_args_list]
        self.assertEqual([p["number"] for p in prs], [7])          # the live PR, only this one
        self.assertEqual(loop["id"], "widgets")

    def test_a_reject_files_its_follow_ups_and_approves_nothing(self):
        filed, approved = self.land(self.ruling("REJECT"))
        filed.assert_called_once()
        approved.assert_not_called()

    def test_with_approvals_off_an_accept_reads_nothing_to_approve(self):
        _filed, approved = self.land(self.ruling(), approves=False)
        approved.assert_not_called()

    def test_a_failed_step_is_left_to_the_sweep_and_the_next_still_runs(self):
        filed, approved = self.land(self.ruling(), filed={"side_effect": OSError("disk")})
        filed.assert_called_once()
        approved.assert_called_once()

    def changed(self, **change):
        with mock.patch.object(config, "by_repo", return_value={**self.loop, **change}):
            filed, approved = self.land(self.ruling())       # one ruling per run: one per test
        filed.assert_not_called()
        approved.assert_not_called()

    def test_a_loop_renamed_since_the_launch_leaves_both_to_the_sweep(self):
        self.changed(id="moved")

    def test_a_loop_re_pointed_since_the_launch_leaves_both_to_the_sweep(self):
        self.changed(state_dir="/elsewhere")


for _name in [n for n in vars(tai.Ruling) if n.startswith("test")]:
    setattr(Broker, _name, None)


class Approval(trs.Base):
    """The real ACCEPT path for one PR, as the sweep's own tests drive it."""

    def setUp(self):
        super().setUp()
        self.approve.side_effect = self._read_back_at_once
        for target, name, kw in ((gh, "pr", {"side_effect": lambda *_a: dict(trs.PR)}),
                                 (config, "by_repo", {"side_effect": lambda _repo: self.loop})):
            patch = mock.patch.object(target, name, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def _read_back_at_once(self, *_a, **kw):
        self.reviews.append({**trs.TUCK, "body": kw.get("text", "")})
        return trs.TUCK["id"]

    def land(self):
        with mock.patch.object(util, "log"):
            ruling_lands.act(self.loop, 7, trs.fg.HEAD, "ACCEPT", None, db=self.db)

    def test_green_checks_approve_and_dismiss_without_a_sweep_and_never_again(self):
        self.ruled("ACCEPT")
        self.land()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()
        self.assertEqual(self.dismiss.call_args.kwargs["review_id"], trs.CHANGES["id"])
        self.assertEqual(self.sweep(), [])                       # the sweep finds it done
        self.land()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()

    def test_checks_not_green_yet_are_the_sweeps_and_it_approves_once(self):
        self.ruled("ACCEPT")
        self.ci = ci.CIState(pending=["tests"])
        self.land()
        self.approve.assert_not_called()
        self.ci = ci.CIState(passed=["tests"])
        self.sweep()
        self.sweep()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()

    def test_a_failed_read_is_the_sweeps_and_it_approves_once(self):
        self.ruled("ACCEPT")
        with mock.patch.object(gh, "pr", side_effect=OSError("GitHub down")):
            self.land()
        self.approve.assert_not_called()
        self.sweep()
        self.sweep()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()

    def test_a_pr_closed_since_is_not_approved(self):
        self.ruled("ACCEPT")
        with mock.patch.object(gh, "pr", return_value={**trs.PR, "state": "closed"}):
            self.land()
        self.approve.assert_not_called()

    def test_a_reject_approves_nothing(self):
        self.ruled("REJECT")
        with mock.patch.object(util, "log"):
            ruling_lands.act(self.loop, 7, trs.fg.HEAD, "REJECT", "disagreement", db=self.db)
        self.approve.assert_not_called()


class FollowUps(unittest.TestCase):
    """The real filing, for the ruled PR's follow-ups only."""
    setUp, recorded, file = tri.FilePending.setUp, tri.FilePending.recorded, tri.FilePending.file

    def land(self, number=7, pr_read=None, **by_repo):
        posts = []

        def write(loop, path, method, body, login):
            posts.append(body["title"])
            return {"number": 200 + len(posts), "labels": [{"name": x} for x in body["labels"]]}, ""
        pr = {"number": 7, "head": {"sha": tri.HEAD, "ref": "fix-7"}}
        with mock.patch.object(gh, "pr", return_value=pr, side_effect=pr_read), \
                mock.patch.object(broker, "_write", side_effect=write), \
                mock.patch.object(broker, "_audit"), mock.patch.object(util, "log"), \
                mock.patch.object(config, "by_repo", **(by_repo or {"return_value": self.loop})):
            ruling_lands.act(self.loop, number, tri.HEAD, "ACCEPT", None, db=self.db)
        return posts

    def other_pr(self, title):
        from diaktoros.state import ledger
        run = self.recorded(title)
        with ledger.connect(self.db) as con:
            for table in ("runs", "rulings", "shadow_issues"):
                con.execute(f"UPDATE {table} SET pr=8 WHERE {'id' if table == 'runs' else 'run_id'}=?",
                            (run,))

    def test_its_follow_ups_are_filed_as_it_lands_and_never_again(self):
        self.recorded("Retry never ends")
        self.other_pr("Another PR's follow-up")
        self.assertEqual(self.land(), ["Retry never ends"])      # this PR's only
        filed, posts = self.file()                               # the sweep: the other PR's
        self.assertEqual([p[1]["title"] for p in posts], ["Another PR's follow-up"])
        self.assertEqual(self.land(), [])

    def test_a_filing_that_fails_here_is_the_sweeps_and_it_files_once(self):
        # Review of #2951, F2: the filing step itself fails (the PR read for its lineage), before
        # any claim or POST; the sweep then files it, once.
        self.recorded("Retry never ends")
        self.assertEqual(self.land(pr_read=OSError("GitHub unreachable")), [])
        filed, posts = self.file()
        self.assertEqual(([p[1]["title"] for p in posts], len(filed)), (["Retry never ends"], 1))
        self.assertEqual(self.file(), ([], []))
        self.assertEqual(self.land(), [])

    def test_the_daily_cap_holds_when_a_landing_overlaps_the_sweep_or_another_landing(self):
        # Review of #2951, F1: both read the day's count before either claims, so only the
        # claim's own count keeps the cap. One slot: one filed; two: both.
        for second, limit in (("sweep", 1), ("landing", 1), ("landing", 2)):
            with self.subTest(second=second, limit=limit):
                self.setUp()
                self.recorded("Retry never ends")
                self.other_pr("Another PR's follow-up")
                with mock.patch.object(config, "ADJUDICATOR_ISSUES_DAILY", limit), \
                        mock.patch.object(Supervisor, "shadow_issues_posted_since",
                                          return_value=0):
                    first = self.land()
                    then = ([p[1]["title"] for p in self.file()[1]] if second == "sweep"
                            else self.land(number=8))
                self.assertEqual(first, ["Retry never ends"])
                self.assertEqual(then, [] if limit == 1 else ["Another PR's follow-up"])

    def test_a_failure_here_is_the_sweeps_and_it_files_once(self):
        self.recorded("Retry never ends")
        self.assertEqual(self.land(side_effect=OSError("config unreadable")), [])
        filed, posts = self.file()
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.file(), ([], []))


if __name__ == "__main__":
    unittest.main()
