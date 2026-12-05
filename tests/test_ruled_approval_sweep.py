"""#905: the watchdog sweep acts on an ACCEPT ruling (``ruled_approval.sweep``).

With ``adjudicator_approves`` on and the adjudicator's login set, an ACCEPT at a PR's current head
over the reviewer's change request is acted on once the required checks are green, no
``human_paths`` file is touched and no maintainer holds the PR: the adjudicator approves the head,
then dismisses the change request at it. Each write is recorded before it is sent and never
replayed; a wait is checked again next sweep; a change request at another head is left to a
person. GitHub, the CI read and the broker's writes are mocked; the ledger is real. A posted
approval reads back only after its sweep here (GitHub's read lag), so the dismissal it allows waits
for the next one, as it did before #2619; test_ruled_dismiss_same_sweep reads it back at once.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_ruled_approval as tra  # noqa: E402
from diaktoros import broker, ci, config, gate, merge_check, pr_hold, ruled_approval  # noqa: E402
from diaktoros import ready, run_supervisor  # noqa: E402

PR = {**fg.LIVE, "user": {"login": "fixer"}}
CHANGES, DISMISSED, TUCK = tra.CHANGES, tra.DISMISSED, tra.TUCK
AUTHORIZE = broker.authorize_adjudicator   # the real check, before Base mocks it
LIVE = {**PR, "head": {**PR["head"], "repo": {"full_name": fg.REPO}},   # as the broker reads it
        "base": {**PR["base"], "repo": {"full_name": fg.REPO}}}


class Base(tra.Base):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "adjudicator_approves": True}
        self.reviews = [CHANGES]
        self.ci = ci.CIState(passed=["tests"])
        self.paths = ("", "")
        self.hold = (None, "")
        self.approve = mock.Mock(side_effect=self._approved)
        self.dismiss = mock.Mock(side_effect=self._dismissed)
        self.logged, self.lagged = [], []
        for target, name, kw in (
                (ruled_approval.gh, "reviews", {"side_effect": lambda *_a, **_k: list(self.reviews)}),
                (ruled_approval.ci, "read", {"side_effect": lambda *_a: self.ci}),
                (broker, "human_paths_check", {"side_effect": lambda *_a: self.paths}),
                (pr_hold, "read", {"side_effect": lambda *_a: self.hold}),
                (broker, "authorize_adjudicator", {"return_value": "adj"}),
                (broker, "approve_on_ruling", {"new": self.approve}),
                (broker, "dismiss_on_ruling", {"new": self.dismiss}),
                (merge_check, "refresh_quietly", {})):
            patch = mock.patch.object(target, name, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def _approved(self, *_a, **kw):     # read back once the sweep that posted it is over
        self.lagged.append({**TUCK, "body": kw.get("text", "")})
        return TUCK["id"]

    def _dismissed(self, *_a, review_id, **_kw):
        self.reviews = [DISMISSED if r["id"] == review_id else r for r in self.reviews]

    def sweep(self):
        moved = ruled_approval.sweep(self.loop, self.st, [PR], self.logged.append)
        self.reviews, self.lagged = [*self.reviews, *self.lagged], []
        return moved

    def row(self):
        """The newest ruling's record at the head: the one acted on last."""
        rows = run_supervisor.Supervisor(self.db).ruled_approvals(fg.REPO, 7, fg.HEAD)
        return rows[-1] if rows else None


class Acts(Base):
    def test_an_accept_with_green_checks_approves_then_dismisses_the_overruled_review(self):
        self.ruled("ACCEPT")
        self.assertEqual(self.sweep(), [7])                # this sweep approves...
        self.approve.assert_called_once()
        self.assertEqual(self.approve.call_args.kwargs["head"], fg.HEAD)
        self.assertIn("did not re-review", self.approve.call_args.kwargs["text"])
        self.dismiss.assert_not_called()
        self.assertEqual(self.sweep(), [7])                # ...the next, all rechecked, dismisses
        self.dismiss.assert_called_once()
        self.assertEqual(self.dismiss.call_args.kwargs["review_id"], CHANGES["id"])
        row = self.row()
        self.assertEqual((row["overruled"], row["approve"], row["review_id"], row["dismiss"]),
                         (CHANGES["id"], "posted", TUCK["id"], "posted"))
        self.assertEqual(merge_check.refresh_quietly.call_count, 2)
        self.assertEqual(self.sweep(), [])                 # done: nothing is written again
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()

    def test_an_approval_already_counted_is_only_dismissed_for(self):
        self.ruled("ACCEPT")
        self.reviews = [CHANGES, TUCK]                     # approved by hand
        self.sweep()
        self.assertEqual((self.row()["approve"], self.row()["overruled"]), ("none", 5))
        self.sweep()
        self.approve.assert_not_called()
        self.dismiss.assert_called_once()
        self.assertEqual(self.row()["dismiss"], "posted")

    def test_nothing_to_overrule_writes_nothing(self):
        self.ruled("ACCEPT")
        self.reviews = [DISMISSED, TUCK]
        self.sweep()
        self.dismiss.assert_not_called()
        self.assertIsNone(self.row())

    def test_both_messages_link_the_ruling_or_say_where_it_is(self):
        # Review of #1605, F4.
        self.ruled("ACCEPT")
        self.sweep()
        self.sweep()
        cited = self.n
        command = f"python -m diaktoros.run_supervisor rulings {self.db} r{cited}"
        for text in (self.approve.call_args.kwargs["text"],
                     self.dismiss.call_args.kwargs["message"]):
            self.assertIn("not posted as a comment (comment pending)", text)
            self.assertIn(f"`{command}` on the host", text)
        # Review of #1605, rounds 2 and 3, F4: the cited command prints that ruling's text, even
        # after more than the 50 a plain listing shows have been made since.
        import contextlib
        import io
        import json
        for _ in range(55):
            self.ruled("REJECT", head="c" * 40)
        out = io.StringIO()
        with mock.patch.object(sys, "argv", command.split()[2:]), contextlib.redirect_stdout(out):
            run_supervisor.main()
        (printed,) = json.loads(out.getvalue())
        self.assertEqual((printed["run_id"], printed["body"]), (f"r{cited}", "because"))
        ruling = {"comment": "posted", "comment_id": 6563270384}
        self.assertEqual(ruled_approval.cite(self.loop, 7, ruling),
                         f"https://github.com/{fg.REPO}/pull/7#issuecomment-6563270384")


class Rulings(Base):
    """Review of #1605, round 2: which ruling, and which review, the sweep acts on."""

    def rule(self, verdict, created, head=fg.HEAD):
        from contextlib import closing
        self.n += 1
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated) VALUES(?,?,?,?,?,?,?,?,?)",
                        (f"q{self.n}", fg.REPO, 7, head, "breach:1", verdict, "because", created,
                         created))

    def test_a_change_request_in_the_rulings_own_second_was_not_overruled(self):
        # F2: GitHub's second-precision stamp could be up to a second after the ruling.
        from datetime import datetime, timezone
        second = datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
        self.rule("ACCEPT", second + 0.1)
        self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()
        self.assertIsNone(ruled_approval.overruled([CHANGES], self.loop, fg.HEAD, second + 0.1))
        self.assertIs(ruled_approval.overruled([CHANGES], self.loop, fg.HEAD, second + 1), CHANGES)

    def test_a_later_ruling_on_another_head_voids_this_heads_accept(self):
        # F5: the branch returns to an old head after a REJECT on a newer one.
        import time
        self.rule("ACCEPT", time.time())
        self.rule("REJECT", time.time() + 5, head="b" * 40)
        self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()
        self.assertEqual(gate.ruled_approvals([CHANGES, TUCK], self.loop, fg.HEAD), [])
        self.rule("ACCEPT", time.time() + 10)            # ruled again at the returned head
        self.assertEqual(gate.ruled_approvals([CHANGES, TUCK], self.loop, fg.HEAD), [TUCK])

    def test_an_accept_at_an_old_head_is_never_acted_on_at_the_current_one(self):
        # The PR moved on after an ACCEPT at "b"*40, whose change request is still listed.
        import time
        old = "b" * 40
        self.rule("ACCEPT", time.time())
        self.reviews = [tra.review(4, "CHANGES_REQUESTED", head=old), CHANGES]
        with mock.patch.object(ruled_approval.views, "ruling_row",
                               return_value={"verdict": "ACCEPT", "head": old, "created": 4e9,
                                             "comment": "none", "comment_id": None,
                                             "run_id": "q1"}):
            self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()


class Superseded(Base):
    """Review of #1605, round 4, F7: a ruling that lands while the sweep reads GitHub."""

    def reject_during_hold_read(self):
        def read(*_a):
            self.ruled("REJECT")              # a newer adjudication lands mid-sweep
            return (None, "")
        return mock.patch.object(pr_hold, "read", side_effect=read)

    def test_no_approval_on_an_accept_superseded_mid_sweep(self):
        self.ruled("ACCEPT")
        with self.reject_during_hold_read():
            self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()
        self.assertIsNone(self.row())

    def test_no_dismissal_on_an_accept_superseded_mid_sweep(self):
        self.ruled("ACCEPT")
        self.sweep()                          # approved
        with self.reject_during_hold_read():
            self.sweep()
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["dismiss"], "pending")


class SupersededAtTheClaim(Base):
    """Review of #1605, round 7, F11: a REJECT that lands during the final review read, the last
    read before the write: the ruling is checked in the transaction that claims the write."""

    def reject_on_read(self, n):
        calls = []
        def read(*_a, **_k):
            calls.append(1)
            if len(calls) == n:
                self.ruled("REJECT")
            return list(self.reviews)
        return mock.patch.object(ruled_approval.gh, "reviews", side_effect=read)

    def test_no_approval_when_a_reject_lands_during_the_last_read(self):
        self.ruled("ACCEPT")
        with self.reject_on_read(2):          # the sweep's own read, then the one before the write
            self.sweep()
        self.approve.assert_not_called()
        self.assertIsNone(self.row())

    def test_no_dismissal_when_a_reject_lands_during_the_last_read(self):
        self.ruled("ACCEPT")
        self.sweep()
        with self.reject_on_read(2):
            self.sweep()
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["dismiss"], "pending")


class NewVerdict(Base):
    """Review of #1605, round 6, F10: a reviewer verdict that lands while the sweep reads."""

    def verdict_during_hold_read(self):
        def read(*_a):
            self.reviews = [*self.reviews, tra.review(29, "CHANGES_REQUESTED",
                                                      at="2026-01-04T00:00:00Z")]
            return (None, "")
        return mock.patch.object(pr_hold, "read", side_effect=read)

    def test_no_approval_after_a_verdict_that_lands_mid_sweep(self):
        self.ruled("ACCEPT")
        with self.verdict_during_hold_read():
            self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()
        self.assertIsNone(self.row())

    def test_no_dismissal_after_a_verdict_that_lands_mid_sweep(self):
        self.ruled("ACCEPT")
        self.sweep()                          # approved
        with self.verdict_during_hold_read():
            self.sweep()
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["dismiss"], "pending")


class Interrupted(Base):
    """Review of #1605, round 2, F3: a step left ``posting`` by a stopped process."""

    def claim(self, step, age):
        import time
        from contextlib import closing
        sup, run = run_supervisor.Supervisor(self.db), f"r{self.n}"
        if step == "dismiss":
            sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, run, "approve", "posting", overruled=5)
            sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, run, "approve", "posted", review_id=9)
            self.reviews = [CHANGES, TUCK]
        sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, run, step, "posting", overruled=5)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE ruled_approvals SET updated=?", (time.time() - age,))

    def test_an_interrupted_dismissal_that_landed_settles_as_posted_never_resent(self):
        self.ruled("ACCEPT")
        self.claim("dismiss", ruled_approval.POSTING_STALE_S + 1)
        self.reviews = [DISMISSED, TUCK]                   # it landed before the stop
        self.assertEqual(self.sweep(), [7])
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["dismiss"], "posted")

    def test_an_interrupted_approval_that_never_landed_settles_as_denied(self):
        self.ruled("ACCEPT")
        self.claim("approve", ruled_approval.POSTING_STALE_S + 1)
        self.assertEqual(self.sweep(), [7])
        self.approve.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")
        self.assertIn("interrupted", self.row()["error"])

    def test_a_fresh_posting_step_is_left_alone_but_keeps_the_check_red(self):
        from diaktoros import ready
        self.ruled("ACCEPT")
        self.claim("dismiss", 5)
        self.reviews = [DISMISSED, TUCK]
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row()["dismiss"], "posting")
        lines = ready.acting(self.loop, 7, fg.HEAD, list(self.reviews), TUCK)
        self.assertTrue(lines and lines[0][0] == ready.FAILURE, lines)
        self.assertIn("unconfirmed (being written, or interrupted)", lines[0][1])


class DoesNothing(Base):
    def assert_untouched(self):
        self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()
        self.dismiss.assert_not_called()
        self.assertIsNone(self.row())

    def test_with_the_setting_off(self):
        self.ruled("ACCEPT")
        self.loop = {**self.loop, "adjudicator_approves": False}
        self.assert_untouched()

    def test_without_the_adjudicator_login(self):
        self.ruled("ACCEPT")
        self.loop = {**self.loop, "seats": {k: v for k, v in self.loop["seats"].items()
                                            if k != "adjudicator"}}
        self.assertFalse(config.adjudicator_approves(self.loop))
        self.assert_untouched()

    def test_without_an_accept_at_the_current_head(self):
        self.assert_untouched()
        self.ruled("ACCEPT", head="b" * 40)
        self.assert_untouched()
        self.ruled("ACCEPT")
        self.ruled("REJECT")
        self.assert_untouched()

    def test_when_the_reviewer_approved(self):
        # A shadow escalation's ACCEPT: the reviewer's approval stands, nothing to overrule.
        self.ruled("ACCEPT")
        self.reviews = [tra.review(5, "APPROVED")]
        self.assert_untouched()

    def test_for_a_draft_or_a_strangers_pr(self):
        self.ruled("ACCEPT")
        for pr in ({**PR, "draft": True}, {**PR, "user": {"login": "stranger"}}):
            with self.subTest(pr=pr):
                self.assertEqual(ruled_approval.sweep(self.loop, self.st, [pr]), [])
        self.approve.assert_not_called()


class Waits(Base):
    def test_red_running_or_unread_checks_wait_then_it_acts(self):
        self.ruled("ACCEPT")
        for state in (ci.CIState(failed=["tests"]), ci.CIState(pending=["tests"]), None):
            with self.subTest(state=state):
                self.ci = state
                self.assertEqual(self.sweep(), [])
                self.assertIsNone(self.row())
        self.approve.assert_not_called()
        self.ci = ci.CIState(passed=["tests"])
        self.assertEqual(self.sweep(), [7])
        self.approve.assert_called_once()

    def test_a_maintainer_hold_or_an_unreadable_one_waits(self):
        self.ruled("ACCEPT")
        for hold in (({"by": "coe0718"}, ""), (None, "HTTP 502")):
            with self.subTest(hold=hold):
                self.hold = hold
                self.assertEqual(self.sweep(), [])
        self.assertIsNone(self.row())
        self.approve.assert_not_called()

    def test_an_unreadable_file_list_waits(self):
        self.ruled("ACCEPT")
        self.paths = ("the PR's file list could not be read", "")
        self.assertEqual(self.sweep(), [])
        self.assertIsNone(self.row())


class ReadFailureWaits(Base):
    """#1704: a GitHub read the broker's adjudicator check could not make (a token's principal,
    the live PR) is a wait, not a refusal: nothing is recorded, and the next sweep, with GitHub
    readable again, approves. The real ``broker.authorize_adjudicator`` runs here."""

    def setUp(self):
        super().setUp()
        self.failing = 1
        self.loop = {**self.loop, "read_token": "reader", "seats": {
            **self.loop["seats"], "reviewer": {**self.loop["seats"]["reviewer"], "login": "reviewer"},
            "fixer": {**self.loop["seats"]["fixer"], "login": "fixer"}}}
        for target, name, kw in (
                (broker, "authorize_adjudicator", {"new": AUTHORIZE}),
                (broker.gh, "credential_path",
                 {"side_effect": lambda _loop, login=None: Path(f"/creds/{login}")}),
                (broker.gh, "token", {"return_value": "t"})):
            patch = mock.patch.object(target, name, **kw)
            patch.start()
            self.addCleanup(patch.stop)

    def fail_once(self, value):
        """``value`` once GitHub reads again; ``None`` (a failed read) for the first call."""
        if self.failing:
            self.failing -= 1
            return None
        return value

    def check(self, principal, pr):
        self.ruled("ACCEPT")
        with mock.patch.object(broker.gh, "principal", side_effect=principal), \
                mock.patch.object(broker.gh, "api", side_effect=pr):
            self.assertEqual(self.sweep(), [])
            self.assertIsNone(self.row())                  # no terminal "denied" written
            self.approve.assert_not_called()
            self.assertEqual(self.sweep(), [7])            # healthy again: approved
        self.approve.assert_called_once()
        self.assertEqual(self.row()["approve"], "posted")

    def test_an_unreadable_principal_waits_then_approves(self):
        self.check(lambda _loop, login, *_a: self.fail_once({"id": hash(login), "login": login}),
                   lambda *_a, **_k: dict(LIVE))

    def test_an_unreadable_live_pr_waits_then_approves(self):
        self.check(lambda _loop, login, *_a: {"id": hash(login), "login": login},
                   lambda *_a, **_k: self.fail_once(dict(LIVE)))

    def test_an_unreadable_live_pr_before_the_dismissal_waits_too(self):
        self.ruled("ACCEPT")
        with mock.patch.object(broker.gh, "principal",
                               side_effect=lambda _l, login, *_a: {"id": hash(login), "login": login}), \
                mock.patch.object(broker.gh, "api", side_effect=lambda *_a, **_k: dict(LIVE)):
            self.sweep()                                   # approved
            self.failing = 1
            with mock.patch.object(broker.gh, "api",
                                   side_effect=lambda *_a, **_k: self.fail_once(dict(LIVE))):
                self.sweep()
            self.assertEqual(self.row()["dismiss"], "pending")
            self.dismiss.assert_not_called()
            self.sweep()
        self.dismiss.assert_called_once()
        self.assertEqual(self.row()["dismiss"], "posted")

    def test_a_refusal_is_still_denied(self):
        self.ruled("ACCEPT")
        with mock.patch.object(broker.gh, "principal",
                               side_effect=lambda _l, login, *_a: {"id": hash(login), "login": login}), \
                mock.patch.object(broker.gh, "api",
                                  side_effect=lambda *_a, **_k: {**LIVE, "draft": True}):
            self.sweep()
        self.approve.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")


class HoldDocs(unittest.TestCase):
    """#1704: the docs say what the sweep does with each hold: a human hold is a refusal recorded
    ``denied`` (``_wait_or_deny``), left for a person; a maintainer hold waits."""

    def text(self, body):
        return " ".join(body.split())

    def test_configuration_names_the_human_hold_a_refusal_and_the_maintainer_hold_a_wait(self):
        table = (Path(__file__).resolve().parents[1] / "docs" / "configuration.md").read_text()
        row = self.text(next(line for line in table.splitlines()
                             if line.startswith("| `adjudicator_approves`")))
        for text in (row, self.text(ruled_approval.__doc__)):
            with self.subTest(text=text[:40]):
                self.assertNotIn("a hold or an unreadable read wait", text)
                self.assertRegex(text, r"refusal \([^)]*a human hold")
                self.assertIn("a maintainer hold", text)
                self.assertRegex(text, r"once a human hold is cleared,? a person \(or a new")


class LeftToAPerson(Base):
    def test_a_human_paths_diff_is_denied(self):
        self.ruled("ACCEPT")
        self.paths = ("", "it touches .github/workflows/ci.yml")
        self.assertEqual(self.sweep(), [7])
        self.approve.assert_not_called()
        row = self.row()
        self.assertEqual(row["approve"], "denied")
        self.assertIn("human_paths", row["error"])
        self.sweep()
        self.approve.assert_not_called()

    def test_a_human_hold_is_denied(self):
        self.ruled("ACCEPT")
        self.st.human_hold_set(7, fg.HEAD, "touches human_paths")
        self.sweep()
        self.approve.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")

    def test_a_refused_identity_is_denied(self):
        self.ruled("ACCEPT")
        with mock.patch.object(broker, "authorize_adjudicator",
                               side_effect=broker.BrokerDenied("stale PR head")):
            self.sweep()
        self.approve.assert_not_called()
        self.assertEqual((self.row()["approve"], self.row()["error"]), ("denied", "stale PR head"))

    def test_a_lost_approval_is_never_replayed(self):
        self.ruled("ACCEPT")
        self.approve.side_effect = TimeoutError("read timed out")
        self.sweep()
        self.assertEqual(self.row()["approve"], "uncertain")
        self.sweep()                                       # GitHub: no approval landed
        self.sweep()
        self.approve.assert_called_once()
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["approve"], "denied")

    def test_a_lost_dismissal_is_never_replayed_and_settles_from_github(self):
        self.ruled("ACCEPT")
        self.dismiss.side_effect = TimeoutError("read timed out")
        self.sweep()
        self.sweep()
        self.assertEqual((self.row()["approve"], self.row()["dismiss"]), ("posted", "uncertain"))
        self.sweep()                                       # GitHub: not dismissed after all
        self.dismiss.assert_called_once()
        self.assertEqual(self.row()["dismiss"], "denied")

    def test_a_lost_dismissal_that_landed_settles_as_posted(self):
        self.ruled("ACCEPT")
        def landed(*_a, review_id, **_kw):
            self._dismissed(review_id=review_id)
            raise TimeoutError("read timed out")
        self.dismiss.side_effect = landed
        self.sweep()
        self.sweep()
        self.assertEqual(self.row()["dismiss"], "uncertain")
        self.sweep()
        self.dismiss.assert_called_once()
        self.assertEqual(self.row()["dismiss"], "posted")

    def test_a_lost_approval_that_landed_settles_as_posted(self):
        self.ruled("ACCEPT")
        def landed(*a, **kw):
            self._approved(**kw)
            raise TimeoutError("read timed out")
        self.approve.side_effect = landed
        self.sweep()
        self.assertEqual(self.row()["approve"], "uncertain")
        self.sweep()
        self.assertEqual((self.row()["approve"], self.row()["review_id"]), ("posted", TUCK["id"]))
        self.approve.assert_called_once()

    def test_a_change_request_at_another_head_is_never_dismissed(self):
        self.ruled("ACCEPT")
        older = tra.review(3, "CHANGES_REQUESTED", login="critic", head="e" * 40)
        self.loop = {**self.loop, "reviewers": ["reviewer", "critic"]}
        self.reviews = [older, CHANGES]
        self.sweep()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [5])
        self.assertIn("critic's changes_requested 3 at eeeeeee still blocks", self.logged[-1])

    def test_a_maintainers_change_request_is_never_dismissed(self):
        # Review of #1591, F4: a person's request at the same head is theirs to lift.
        self.ruled("ACCEPT")
        human = tra.review(12, "CHANGES_REQUESTED", login="coe0718", at="2026-01-03T00:00:00Z")
        self.reviews = [CHANGES, human]
        self.sweep()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [5])
        self.assertIn("coe0718's changes_requested 12", self.logged[-1])

    def test_only_the_review_the_ruling_overruled_is_dismissed(self):
        # Review of #1605, F2: two reviewer accounts' requests at the head; the ruling overruled
        # the latest effective verdict only, so only that one is dismissed.
        self.ruled("ACCEPT")
        self.loop = {**self.loop, "reviewers": ["reviewer", "critic"]}
        other = tra.review(15, "CHANGES_REQUESTED", login="critic", at="2026-01-01T06:00:00Z")
        self.reviews = [CHANGES, other]
        self.sweep()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [15])
        self.assertEqual(self.row()["overruled"], 15)

    def test_a_newer_verdict_after_the_approval_is_never_dismissed(self):
        # Review of #1605, F2: the reviewer asks again after the approval; it wins, and stays.
        self.ruled("ACCEPT")
        self.sweep()
        newer = tra.review(17, "CHANGES_REQUESTED", at="2026-01-03T00:00:00Z")
        self.reviews = [*self.reviews, newer]
        self.sweep()
        self.dismiss.assert_not_called()
        self.assertEqual(self.row()["dismiss"], "denied")
        self.assertIn("changes_requested 17", self.row()["error"])

    def test_the_reviewers_own_later_approval_leaves_nothing_to_dismiss(self):
        self.ruled("ACCEPT")
        self.sweep()
        self.reviews = [*self.reviews, tra.review(18, "APPROVED", at="2026-01-03T00:00:00Z")]
        self.sweep()
        self.dismiss.assert_not_called()
        self.assertEqual((self.row()["dismiss"], self.row()["error"]), ("none", None))

    def test_a_change_request_from_after_the_ruling_was_not_overruled(self):
        self.ruled("ACCEPT")
        self.reviews = [tra.review(5, "CHANGES_REQUESTED", at="2099-01-01T00:00:00Z")]
        self.assertEqual(self.sweep(), [])
        self.approve.assert_not_called()

    def test_the_dismissal_rechecks_every_condition_but_ci(self):
        # Review of #1605, F1: an approval posted on an earlier sweep never dismisses past a hold
        # or a reserved path. CI is no longer one of them (#2402: the next test).
        for name, setup, state in (
                ("hold", lambda: setattr(self, "hold", ({"by": "coe0718"}, "")), "pending"),
                ("paths", lambda: setattr(self, "paths", ("", "it touches .github/x")), "denied"),
                ("human", lambda: self.st.human_hold_set(7, fg.HEAD, "touches"), "denied")):
            with self.subTest(name):
                self.setUp()
                self.ruled("ACCEPT")
                self.sweep()
                self.assertEqual(self.row()["approve"], "posted")
                setup()
                self.sweep()
                self.dismiss.assert_not_called()
                self.assertEqual(self.row()["dismiss"], state)


    def test_the_dismissal_does_not_wait_for_ci_once_the_approval_is_posted(self):
        # #2402: the approval waited for green; a red (or unreadable) head after it no longer
        # holds the dismissal. The required checks still block the merge, and a dismissal still
        # pending would hold the base merge (#2375) that may be what turns the head green.
        for name, red in (("red", ci.CIState(failed=["tests"])), ("unread", None)):
            with self.subTest(name):
                self.setUp()
                self.ruled("ACCEPT")
                self.ci = red
                self.sweep()
                self.approve.assert_not_called()           # the approval still waits for green
                self.ci = ci.CIState(passed=["tests"])
                self.sweep()
                self.assertEqual(self.row()["approve"], "posted")
                self.ci = red
                self.sweep()
                self.dismiss.assert_called_once()
                self.assertEqual(self.dismiss.call_args.kwargs["review_id"], CHANGES["id"])
                self.assertEqual(self.row()["dismiss"], "posted")


OLD = "e" * 40                                            # the head the ruling's PR moved from


class HeadMoved(Base):
    """#2402: a ruled head moved (a fixer push, a base merge), the reviewer did not review the new
    head, and a later ACCEPT there must also clear the reviewer's change request still standing at
    the old head, which GitHub keeps counting. Only one its ruling's prompt showed."""

    def setUp(self):
        super().setUp()
        self.standing = tra.review(5, "CHANGES_REQUESTED", head=OLD)
        self.reviews = [self.standing]

    def saw(self, *ids, run=None):
        """The ruling's launch record: the reviewer reviews its prompt showed."""
        import json
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as con, con:
            run = run or f"r{self.n}"
            con.execute("INSERT INTO runs (id, delivery, repo, pr, head, seat, state, created, "
                        "updated, turn_key, saw_reviews) VALUES (?, ?, ?, 7, ?, 'adjudicator', "
                        "'succeeded', 0, 0, ?, ?)",
                        (run, f"d-{run}", fg.REPO, fg.HEAD, run, json.dumps(list(ids))))

    def _dismissed(self, *_a, review_id, **_kw):
        self.reviews = [{**r, "state": "DISMISSED"} if r["id"] == review_id else r
                        for r in self.reviews]

    def test_a_later_accept_dismisses_the_standing_request_its_ruling_saw(self):
        self.ruled("ACCEPT")
        self.saw(5)
        self.sweep()
        self.approve.assert_called_once()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [5])
        self.assertEqual((self.row()["overruled"], self.row()["dismiss"]), (5, "posted"))
        self.assertEqual(gate.blocking_reviews(self.reviews), [])   # nothing left for GitHub
        self.assertIn("nothing else blocks the merge", self.logged[-1])

    def test_a_request_the_ruling_never_saw_is_never_dismissed(self):
        # Posted while its turn ran, or cut from its prompt's record: not in what it saw.
        for seen in ((), (99,)):
            with self.subTest(saw=seen):
                self.ruled("ACCEPT")
                self.saw(*seen)
                self.sweep()
                self.sweep()
                self.approve.assert_not_called()
                self.dismiss.assert_not_called()

    def test_a_ruling_with_no_launch_record_dismisses_nothing_from_an_earlier_head(self):
        self.ruled("ACCEPT")                                # no runs row: launched before #2402
        self.sweep()
        self.sweep()
        self.approve.assert_not_called()
        self.dismiss.assert_not_called()
        # Review of #2544, F3: the same ruling with its launch record dismisses the same request.
        self.saw(5)
        self.sweep()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [5])

    def test_an_unreadable_verdict_at_the_ruled_head_is_not_taken_for_none(self):
        # Review of #2544, F1: an undatable reviewer approval at the ruled head reads as no
        # effective verdict, but it is an unknown one: the earlier head's request is not
        # overruled over it, and nothing is approved that could not then be dismissed.
        undatable = {**tra.review(6, "APPROVED"), "submitted_at": None}
        self.assertIsNone(gate.latest_effective_review_at_head([undatable], self.loop, fg.HEAD))
        self.reviews = [self.standing, undatable]
        self.ruled("ACCEPT")
        self.saw(5)
        self.sweep()
        self.sweep()
        self.approve.assert_not_called()
        self.dismiss.assert_not_called()

    def test_a_non_verdict_at_the_ruled_head_is_no_verdict(self):
        # Review of #2544, round 5, F7, and round 6, F8: a dismissal, a comment or a pending
        # review at the head is no verdict, as the gate reads them (gate.NOT_VERDICTS; unlike an
        # undatable verdict, above), so the seen old-head request is overruled.
        for state, at in (("DISMISSED", "2025-12-31T00:00:00Z"),
                          ("COMMENTED", "2025-12-31T00:00:00Z"), ("PENDING", None)):
            with self.subTest(state=state):
                self.approve.reset_mock()
                self.dismiss.reset_mock()
                self.reviews = [self.standing, {**tra.review(6, state), "submitted_at": at}]
                self.ruled("ACCEPT")
                self.saw(5)
                self.sweep()
                self.sweep()
                self.approve.assert_called_once()
                self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [5])
        self.assertEqual(ruled_approval.gate.NOT_VERDICTS, {"DISMISSED", "COMMENTED", "PENDING"})

    def kinds(self):
        """The merge check's real inputs for the PR as the reviews now stand."""
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(gate.shadows, "shadow_state", return_value=("", "", "")), \
                mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            return ready.assess_kinds({**self.loop, "required_checks": []}, self.st, pr,
                                      list(self.reviews), tra.GREEN, tra.CLEAN)

    def test_the_merge_check_goes_green_with_no_person_but_not_over_another_login(self):
        # Review of #2544, F5: the real merge-check decision before and after the sweep acts.
        self.mark_escalated(by="dispute")
        self.ruled("ACCEPT")
        self.saw(5)
        self.assertNotEqual(merge_check.decide(self.kinds())[0], merge_check.SUCCESS)
        self.sweep()
        self.sweep()
        self.assertEqual(self.kinds(), [])
        self.assertEqual(merge_check.decide(self.kinds())[0], merge_check.SUCCESS)
        # Another login's request still standing at the old head keeps it red, and is named.
        self.reviews = [*self.reviews, tra.review(12, "CHANGES_REQUESTED", login="coe0718",
                                                  head=OLD)]
        state, why = merge_check.decide(self.kinds())[:2]
        self.assertNotEqual(state, merge_check.SUCCESS)
        self.assertIn("coe0718", str(self.kinds()))

    def test_a_verdict_at_the_ruled_head_still_decides(self):
        # The reviewer did review the new head: that request is the one overruled, as before
        # (#905), never the old head's, even though the ruling saw both.
        at_head = tra.review(6, "CHANGES_REQUESTED", at="2026-01-01T06:00:00Z")
        self.reviews = [self.standing, at_head]
        self.ruled("ACCEPT")
        self.saw(5, 6)
        self.sweep()
        self.sweep()
        self.assertEqual([c.kwargs["review_id"] for c in self.dismiss.call_args_list], [6])

    def test_another_logins_standing_request_is_never_dismissed(self):
        human = tra.review(12, "CHANGES_REQUESTED", login="coe0718", head=OLD)
        self.reviews = [human]
        self.ruled("ACCEPT")
        self.saw(12)
        self.sweep()
        self.sweep()
        self.dismiss.assert_not_called()

    def test_a_request_from_after_the_ruling_is_not_overruled_even_if_listed(self):
        self.reviews = [tra.review(5, "CHANGES_REQUESTED", head=OLD, at="2099-01-01T00:00:00Z")]
        self.ruled("ACCEPT")
        self.saw(5)
        self.sweep()
        self.sweep()
        self.dismiss.assert_not_called()


class RulingRecordsWhatItSaw(tra.Base):
    """#2402: the adjudicator's real launch (``_prepare_launch``, with the real ``pr_record``)
    records the reviewer reviews its prompt showed, before the seat starts."""

    def launch(self, reviews, turn_key="breach:1"):
        import time
        from contextlib import closing
        from diaktoros import gh, issue_facts
        from diaktoros.run_supervisor import pr_facts
        marker = self.mark_escalated(by="reviewer", status="awaiting-adjudication")
        sup = run_supervisor.Supervisor(self.db)
        key = f"{fg.REPO}:7:{fg.HEAD}:adjudicator:{turn_key}"
        sup.enqueue(key, fg.REPO, 7, fg.HEAD, "adjudicator", turn_key=turn_key)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=? "
                        "WHERE seat='adjudicator' AND turn_key=?", (time.time(), turn_key))
        row = sup.get(key)
        turn = run_supervisor._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        pr = {**fg.LIVE, "head": {"sha": fg.HEAD, "ref": "fix-7"}}
        with mock.patch.object(gh, "api", return_value=pr), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(ci, "read", return_value=None), \
                mock.patch.object(ci, "section", return_value=""), \
                mock.patch.object(pr_facts, "adjudication_state",
                                  return_value=("ok", {"reviews": reviews, "marker": marker})):
            launch = sup._prepare_launch(turn)
        from diaktoros.run_supervisor import views
        return launch, views.ruling_saw(self.db, row["id"])

    def test_the_launch_records_the_reviewer_reviews_its_prompt_showed(self):
        human = tra.review(12, "CHANGES_REQUESTED", login="coe0718")
        reviews = [tra.review(5, "CHANGES_REQUESTED", head=OLD),
                   tra.review(6, "CHANGES_REQUESTED", at="2026-01-01T06:00:00Z"), human]
        launch, saw = self.launch(reviews)
        self.assertIsNotNone(launch)
        self.assertEqual(saw, frozenset({5, 6}))          # the reviewer's; never another login's
        self.assertIn("CHANGES_REQUESTED at eeeeeeeeeeee", launch.prompt)

    def test_a_ruling_whose_view_cannot_be_recorded_never_starts(self):
        # Review of #2544, F4. Control: a launch records what its prompt showed and goes ahead.
        from contextlib import closing
        from diaktoros import state as state_mod
        reviews = [tra.review(5, "CHANGES_REQUESTED", head=OLD)]
        launch, saw = self.launch(reviews)
        self.assertIsNotNone(launch)
        self.assertEqual(saw, frozenset({5}))
        # A second ruling turn loses its run between the view's record and the ruling's: the
        # write lands nowhere, so the launch stops there, and the breach is never marked as
        # being ruled on (the seat's last step before it starts).
        real = run_supervisor.Supervisor.record_view

        def view_then_lose_the_run(sup, run_id, owner, partial):
            real(sup, run_id, owner, partial)
            with closing(sqlite3.connect(self.db)) as con, con:
                con.execute("UPDATE runs SET owner='another-worker' WHERE id=?", (run_id,))
        with mock.patch.object(run_supervisor.Supervisor, "record_view", autospec=True,
                               side_effect=view_then_lose_the_run), \
                mock.patch.object(state_mod.LoopState, "breach_start") as start:
            with self.assertRaisesRegex(ValueError, "ruling's view was recorded"):
                self.launch(reviews, turn_key="breach:2")
        start.assert_not_called()

    def test_the_record_lists_only_what_survives_its_caps(self):
        from diaktoros.run_supervisor import pr_facts
        many = [tra.review(100 + i, "CHANGES_REQUESTED", at=f"2026-01-01T00:{i:02d}:00Z")
                for i in range(pr_facts.RECORD_ITEMS + 5)]
        seen: list = []
        pr_facts.pr_record(self.loop, None, many, [], seen=seen)
        self.assertEqual(sorted(seen), [r["id"] for r in many[-pr_facts.RECORD_ITEMS:]])
        # An oversized newest item is clipped to leave older ones room under RECORD_BYTES, so
        # they stay in the record and are seen (review on #2890, F4).
        bodied = [{**r, "body": "y" * 400} for r in many]
        big = {**many[-1], "body": "x" * pr_facts.RECORD_ITEM_BYTES}
        seen = []
        with mock.patch.object(pr_facts, "RECORD_BYTES", pr_facts.RECORD_ITEM_BYTES + 300):
            record = pr_facts.pr_record(self.loop, None, [*bodied[:-1], big], [], seen=seen)
        self.assertEqual(sorted(seen), [r["id"] for r in many[-pr_facts.RECORD_ITEMS:]])
        self.assertIn("x […truncated]", record)
        # What RECORD_BYTES still cannot hold is left out, oldest first: unseen, and said so.
        seen = []
        with mock.patch.object(pr_facts, "RECORD_BYTES", 1500):
            record = pr_facts.pr_record(self.loop, None, bodied, [], seen=seen)
        self.assertTrue(0 < len(seen) < pr_facts.RECORD_ITEMS)
        self.assertEqual(seen, [r["id"] for r in reversed(many)][:len(seen)])
        self.assertIn(f"{len(many) - len(seen)} earlier verdict(s) or answer(s) are left out",
                      record)


class LaterRuling(Base):
    """Review of #1605, round 8, F12: the record is a ruling's, not a head's. A later ACCEPT at the
    same head is acted on afresh; an earlier ruling's write there is settled first, never sent
    again, and only that write's own review settles it."""

    def test_a_later_accept_acts_after_an_earlier_one_was_denied(self):
        self.ruled("ACCEPT")
        self.paths = ("", "docs/reserved.md")
        self.sweep()
        self.assertEqual(self.row()["approve"], "denied")
        self.paths = ("", "")                              # the restriction is cleared...
        self.ruled("ACCEPT")                               # ...and a new ACCEPT at the head
        self.sweep()
        self.sweep()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()
        self.assertEqual((self.row()["ruling"], self.row()["approve"], self.row()["dismiss"]),
                         (f"r{self.n}", "posted", "posted"))
        lines = ready_mod().acting(self.loop, 7, fg.HEAD, list(self.reviews), self.reviews[-1])
        self.assertEqual(lines, [])                        # the earlier denial no longer stands

    def test_an_earlier_uncertain_approval_that_landed_is_not_sent_again(self):
        self.ruled("ACCEPT")
        def landed(*a, **kw):
            self._approved(**kw)
            raise TimeoutError("read timed out")
        self.approve.side_effect = landed
        self.sweep()
        self.ruled("ACCEPT")
        self.assertEqual(self.sweep(), [7])                # settles the earlier write only
        self.approve.assert_called_once()
        rows = run_supervisor.Supervisor(self.db).ruled_approvals(fg.REPO, 7, fg.HEAD)
        self.assertEqual([(r["ruling"], r["approve"]) for r in rows], [("r1", "posted")])
        self.sweep()                                       # the approval stands: only dismissed
        self.sweep()
        self.approve.assert_called_once()
        self.dismiss.assert_called_once()
        self.assertEqual((self.row()["approve"], self.row()["dismiss"]), ("none", "posted"))

    def test_an_earlier_rulings_approval_never_settles_a_later_uncertain_one(self):
        self.ruled("ACCEPT")
        self.sweep()                                       # approved on the first ruling
        newer = tra.review(29, "CHANGES_REQUESTED", at="2026-01-04T00:00:00Z")
        self.reviews = [*self.reviews, newer]
        self.sweep()                                       # its dismissal: superseded
        self.assertEqual(self.row()["dismiss"], "denied")
        self.ruled("ACCEPT")                               # a new ACCEPT overrules the newer one
        self.approve.side_effect = TimeoutError("read timed out")   # and its approval is lost
        self.sweep()
        self.assertEqual((self.row()["ruling"], self.row()["approve"]), (f"r{self.n}", "uncertain"))
        self.sweep()                                       # only the first ruling's approval there
        self.assertEqual(self.row()["approve"], "denied")
        self.assertEqual(self.approve.call_count, 2)

    def test_a_later_rulings_claim_waits_for_an_earlier_write_in_flight(self):
        sup = run_supervisor.Supervisor(self.db)
        self.ruled("ACCEPT")
        sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, "r1", "approve", "posting", overruled=5)
        self.ruled("ACCEPT")
        claim = lambda: sup.ruled_approval_step(  # noqa: E731
            fg.REPO, 7, fg.HEAD, "r2", "approve", "posting", overruled=5, claim=True)
        self.assertFalse(claim())
        sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, "r1", "approve", "posted", review_id=9)
        self.assertTrue(claim())


class Overlap(Base):
    def test_a_fresh_approval_still_being_written_makes_the_sweep_wait(self):
        # Review of #1605, round 3, F6: never take the dismissal step past a posting approval.
        self.ruled("ACCEPT")
        sup, run = run_supervisor.Supervisor(self.db), f"r{self.n}"
        sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, run, "approve", "posting", overruled=5)
        self.assertEqual(self.sweep(), [])
        self.dismiss.assert_not_called()
        self.assertEqual((self.row()["approve"], self.row()["dismiss"]), ("posting", "pending"))
        sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, run, "approve", "posted", review_id=9)
        self.reviews = [CHANGES, TUCK]                     # the approval landed
        self.sweep()
        self.dismiss.assert_called_once()


def ready_mod():
    from diaktoros import ready
    return ready


class CheckShowsIt(Base):
    """Review of #1605, F3: ready and the merge check never go green past an unconfirmed or
    refused step, and say why."""

    def kinds(self):
        from diaktoros import ready
        pr = {**fg.LIVE, "user": {"login": "fixer"}}
        with mock.patch.object(ready.gate.shadows, "shadow_state", return_value=("", "", "")), \
                mock.patch.object(ready.gate_failures, "open_for", return_value=[]):
            return ready.assess_kinds({**self.loop, "required_checks": []}, self.st, pr,
                                      list(self.reviews), ci.CIState(passed=[]), tra.CLEAN)

    def test_a_landed_but_unconfirmed_dismissal_keeps_the_check_red(self):
        self.mark_escalated(by="dispute")
        self.ruled("ACCEPT")
        def landed(*_a, review_id, **_kw):
            self._dismissed(review_id=review_id)
            raise TimeoutError("read timed out")
        self.dismiss.side_effect = landed
        self.sweep()
        self.sweep()
        kinds = self.kinds()                     # GitHub shows it dismissed; the ledger can't say
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.FAILURE)
        self.assertIn("unconfirmed", kinds[-1][1])
        self.assertIn("read timed out", kinds[-1][1])
        self.sweep()                             # read back: posted, and now green
        self.assertEqual(merge_check.decide(self.kinds())[0], merge_check.SUCCESS)

    def test_a_refused_dismissal_names_its_reason(self):
        self.mark_escalated(by="dispute")
        self.ruled("ACCEPT")
        self.sweep()
        with mock.patch.object(broker, "authorize_adjudicator",
                               side_effect=broker.BrokerDenied("HTTP 403 forbidden")):
            self.sweep()
        kinds = self.kinds()
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.FAILURE)
        self.assertTrue(any("was not made: HTTP 403 forbidden" in text for _, text in kinds), kinds)

    def test_the_reviewers_own_approval_clears_a_denied_dismissal(self):
        # Review of #1605, round 4, F8: once the reviewer approves, its request is lifted by
        # its own approval, and the denied dismissal no longer holds the head.
        self.ruled("ACCEPT")
        self.sweep()
        with mock.patch.object(broker, "authorize_adjudicator",
                               side_effect=broker.BrokerDenied("HTTP 403 forbidden")):
            self.sweep()
        self.assertEqual(self.row()["dismiss"], "denied")
        self.reviews = [*self.reviews, tra.review(19, "APPROVED", at="2026-01-03T00:00:00Z")]
        kinds = self.kinds()
        self.assertFalse(any("was not made" in text for _, text in kinds), kinds)
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.SUCCESS)

    def test_after_the_reviewers_approval_another_accounts_request_still_blocks(self):
        # Review of #1605, round 5, F9: the reviewer's approval lifts only its own request; a
        # maintainer's, which GitHub still counts, keeps the check red, and explain says so too.
        from diaktoros import explain
        self.ruled("ACCEPT")
        self.sweep()
        with mock.patch.object(broker, "authorize_adjudicator",
                               side_effect=broker.BrokerDenied("HTTP 403 forbidden")):
            self.sweep()
        human = tra.review(12, "CHANGES_REQUESTED", login="coe0718", at="2026-01-02T12:00:00Z")
        mine = tra.review(19, "APPROVED", at="2026-01-03T00:00:00Z")
        self.reviews = [*self.reviews, human, mine]
        kinds = self.kinds()
        line = "coe0718's changes-requested review 12 still blocks GitHub's merge until it is dismissed"
        self.assertEqual(kinds, [(ready_mod().FAILURE, line)])
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.FAILURE)
        facts = {"pr": fg.LIVE, "reviews": list(self.reviews), "armed": True, "read_at": 0,
                 "shadow_hold": ("", "")}
        report = explain.explain(self.loop, self.st, 7, facts)
        self.assertIn(line, report["blockers"])
        self.assertNotIn("nothing —", report["next"]["action"])

    def test_a_plain_approval_with_no_acting_on_record_is_unchanged(self):
        # Where the sweep never acted, the merge check reads the head as it always has.
        human = tra.review(12, "CHANGES_REQUESTED", login="coe0718", at="2026-01-02T12:00:00Z")
        self.reviews = [CHANGES, human, tra.review(19, "APPROVED", at="2026-01-03T00:00:00Z")]
        self.assertEqual(self.kinds(), [])

    def test_an_unreadable_record_is_never_green(self):
        self.mark_escalated(by="dispute")
        self.ruled("ACCEPT")
        self.reviews = [DISMISSED, TUCK]
        with mock.patch.object(run_supervisor.views, "ruled_approvals",
                               return_value=([], "OperationalError: disk I/O error")):
            kinds = self.kinds()
        self.assertEqual(merge_check.decide(kinds)[0], merge_check.FAILURE)
        self.assertIn("can't be read", kinds[-1][1])


class Steps(Base):
    def test_a_step_only_moves_forward(self):
        sup = run_supervisor.Supervisor(self.db)
        step = lambda *a, **kw: sup.ruled_approval_step(fg.REPO, 7, fg.HEAD, "r1", *a, **kw)  # noqa: E731
        self.assertFalse(step("approve", "posted"))           # not before posting
        self.assertTrue(step("approve", "posting"))
        self.assertFalse(step("approve", "posting"))          # a second sweep claims nothing
        self.assertTrue(step("approve", "posted", review_id=9))
        self.assertFalse(step("approve", "uncertain"))
        self.assertTrue(step("dismiss", "posting"))
        self.assertTrue(step("dismiss", "uncertain"))
        self.assertFalse(step("dismiss", "posting"))          # never sent again
        self.assertTrue(step("dismiss", "posted"))            # only once GitHub was read
        self.assertFalse(step("dismiss", "denied"))
        with self.assertRaises(ValueError):
            step("merge", "posting")
        self.assertEqual(sup.ruled_approvals(fg.REPO, 7, fg.HEAD)[0]["review_id"], 9)


class BrokerWrites(unittest.TestCase):
    LOOP = {"repo": fg.REPO, "state_dir": "/nonexistent", "attribution": False}

    def test_the_approval_is_pinned_to_the_head(self):
        reply = {"id": 9, "state": "APPROVED", "commit_id": fg.HEAD}
        with mock.patch.object(broker, "_write", return_value=(reply, "")) as write, \
                mock.patch.object(broker, "_audit") as audit:
            self.assertEqual(broker.approve_on_ruling(self.LOOP, repo=fg.REPO, number=7,
                                                      head=fg.HEAD, branch="b", login="adj",
                                                      text="t"), 9)
        self.assertEqual(write.call_args.args[1], f"/repos/{fg.REPO}/pulls/7/reviews")
        body = write.call_args.kwargs["body"]
        self.assertEqual((body["event"], body["commit_id"]), ("APPROVE", fg.HEAD))
        self.assertEqual(write.call_args.kwargs["login"], "adj")
        audit.assert_called_once()
        for bad in ({"id": 9, "state": "COMMENTED", "commit_id": fg.HEAD},
                    {"id": 9, "state": "APPROVED", "commit_id": "f" * 40}, None):
            with self.subTest(bad=bad), \
                    mock.patch.object(broker, "_write", return_value=(bad, "HTTP 422")), \
                    self.assertRaises(broker.BrokerDenied):
                broker.approve_on_ruling(self.LOOP, repo=fg.REPO, number=7, head=fg.HEAD,
                                         branch="b", login="adj", text="t")

    def test_the_dismissal_must_come_back_dismissed(self):
        with mock.patch.object(broker, "_write", return_value=({"state": "DISMISSED"}, "")) as w, \
                mock.patch.object(broker, "_audit"):
            broker.dismiss_on_ruling(self.LOOP, repo=fg.REPO, number=7, head=fg.HEAD, branch="b",
                                     login="adj", review_id=5, message="m")
        self.assertEqual(w.call_args.args[1], f"/repos/{fg.REPO}/pulls/7/reviews/5/dismissals")
        self.assertEqual((w.call_args.kwargs["method"], w.call_args.kwargs["body"]["event"]),
                         ("PUT", "DISMISS"))
        with mock.patch.object(broker, "_write", return_value=({"state": "CHANGES_REQUESTED"},
                                                               "")), \
                self.assertRaises(broker.BrokerDenied):
            broker.dismiss_on_ruling(self.LOOP, repo=fg.REPO, number=7, head=fg.HEAD, branch="b",
                                     login="adj", review_id=5, message="m")


class Wiring(unittest.TestCase):
    def test_the_watchdog_sweep_runs_it(self):
        from types import SimpleNamespace
        from scripts import watchdog
        c = SimpleNamespace(loop={"id": "x"}, st=None, prs=[PR], watch={})
        with mock.patch.object(watchdog.ruled_approval, "sweep") as sweep, \
                mock.patch.object(watchdog.ci_fix, "sweep"), \
                mock.patch.object(watchdog.stale_approval, "sweep"), \
                mock.patch.object(watchdog.main_check, "sweep"), \
                mock.patch.object(watchdog.ready, "sweep"), \
                mock.patch.object(watchdog.merge_check, "refresh"), \
                mock.patch.object(watchdog.conflict_person, "prune"), \
                mock.patch.object(watchdog.escalate_pending, "prune", return_value=[]):
            watchdog._best_effort_sweeps(c)
        sweep.assert_called_once()
        self.assertEqual(sweep.call_args.args[:3], (c.loop, c.st, c.prs))


if __name__ == "__main__":
    unittest.main()
