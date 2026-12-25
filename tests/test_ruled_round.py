"""#2793: a ruled round. An unfinished-work REJECT grants one more round on its own, once per PR.

When the cap is spent and the adjudicator rules REJECT with ``kind`` ``unfinished``, the host
queues a fixer turn at the ruled head (``ruled:<ruling run id>``) whose prompt is the ruling's
must-do list, from the ruling's own delivery and, as a backstop, from the watchdog sweep. Only on
a fixer's PR with unattended pushes on, with ``adjudicator_ruled_round`` on (the default), and once
per PR. Once granted, the PR's cap is one higher at every head after the ruled one, at every place
the cap is decided, so the head the round pushes is reviewed rather than handed straight back.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_shadow_escalate_ruling as ruling  # noqa: E402
from diaktoros import config, gate, gh, ruled_round, run_supervisor  # noqa: E402
from diaktoros.config import flags, settings_form  # noqa: E402

NEXT = "c" * 40                         # the head the ruled round pushes
MUST = ["add the regression test for the empty list", "answer F2 in the answers comment"]


def changes(n: int, head: str = fg.HEAD) -> list:
    """``n`` change requests, the newest at ``head``."""
    return [{**fg.verdict(i), "commit_id": head if i == n else f"{i:x}" * 40,
             "submitted_at": f"2026-01-01T00:0{i}:00Z"} for i in range(1, n + 1)]


def unreadable():
    """``ruled_round``'s ledger reads fail, as under a transient lock (#2954 review F2)."""
    return mock.patch.object(ruled_round, "_connect",
                             side_effect=sqlite3.OperationalError("temporary lock"))


class Base(ruling.Base):
    def setUp(self):
        super().setUp()
        self.loop = {**self.loop, "unattended_fixer_push": True}

    def rejected(self, kind="unfinished", must=MUST, head=fg.HEAD, verdict="REJECT",
                 shadow_run="", rounds=3, at=None):
        """A ruling row with its #2793 terms; its time."""
        self.n += 1
        at = time.time() + self.n if at is None else at
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,shadow_run,kind,must) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"r{self.n}", fg.REPO, 7, head, f"breach:{rounds}", verdict, "unfinished work",
                         at, at, shadow_run, kind if verdict == "REJECT" else None,
                         json.dumps(must) if kind == "unfinished" else None))
        return at

    def key(self, at: float) -> str:
        """The ruled turn's key for the ruling recorded at ``at``: its run."""
        with closing(sqlite3.connect(self.db)) as con:
            return "ruled:" + con.execute("SELECT run_id FROM rulings WHERE created=?",
                                          (at,)).fetchone()[0]

    def grant(self, head=fg.HEAD, key="ruled:r0"):
        """The PR's ruled round, as its fixer row."""
        self.n += 1
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("INSERT INTO runs(id,delivery,repo,pr,head,seat,state,attempts,turn_key,"
                        "created,updated) VALUES(?,?,?,?,?,'fixer','succeeded',0,?,?,?)",
                        (f"g{self.n}", f"dg{self.n}", fg.REPO, 7, head, key, time.time(),
                         time.time()))


class Setting(unittest.TestCase):
    def test_on_by_default_and_a_strict_boolean(self):
        self.assertIs(config.DEFAULTS["adjudicator_ruled_round"], True)
        self.assertTrue(ruled_round.enabled({}))
        self.assertTrue(ruled_round.enabled({"adjudicator_ruled_round": True}))
        self.assertFalse(ruled_round.enabled({"adjudicator_ruled_round": False}))
        self.assertIn("adjudicator_ruled_round", flags.SWITCHES)
        with self.assertRaisesRegex(config.ConfigError, "adjudicator_ruled_round"):
            flags.check({**config.DEFAULTS, "adjudicator_ruled_round": "no"}, "loop")
        out = settings_form.apply_settings({}, {"adjudicator_ruled_round": False})
        self.assertIs(out["adjudicator_ruled_round"], False)


class EveryPath(unittest.TestCase):
    """init (form and flag), set, show and setup (#323), with test_shadow.Cli's harness."""
    import test_shadow as _shadow
    setUpClass = classmethod(_shadow.Cli.setUpClass.__func__)
    tearDownClass = classmethod(_shadow.Cli.tearDownClass.__func__)
    setUp, cli, init = _shadow.Cli.setUp, _shadow.Cli.cli, _shadow.Cli.init

    def value(self):
        return json.loads(self.file.read_text()).get("adjudicator_ruled_round")

    def test_the_switch_on_every_path(self):
        for extra, settings, want in (((), None, True),
                                      ((), {"adjudicator_ruled_round": False}, False),
                                      (("--adjudicator-ruled-round", "on"),
                                       {"adjudicator_ruled_round": False}, True)):
            with self.subTest(extra=extra, settings=settings):
                self.file.unlink(missing_ok=True)
                rc, out = self.init(*extra, settings=settings)
                self.assertEqual((rc, self.value()), (0, want), out)
        loop_id = self.file.stem
        rc, out = self.cli("set", "--loop", loop_id, "--adjudicator-ruled-round", "off")
        self.assertEqual((rc, self.value()), (0, False), out)
        rc, out = self.cli("show", "--loop", loop_id)
        self.assertIn(" false ", next(line for line in out.splitlines()
                                    if line.strip().startswith("adjudicator_ruled_round")))
        from diaktoros.cli import setup_command as cli_setup
        t = self.t
        args = t.parser_for({}).parse_args(["setup", "--repo", t.REPO,
                                            "--adjudicator-ruled-round", "off"])
        argv, _ = cli_setup._setup_init_argv(args, t.REPO, loop_id, interactive=False)
        self.assertIn("--adjudicator-ruled-round=off", argv)


class Ruling(Base):
    def found(self, head=fg.HEAD):
        return ruled_round.ruling(self.loop, 7, head, db=self.db)

    def test_only_the_prs_newest_unfinished_reject_at_the_head_owes_a_round(self):
        self.assertIsNone(self.found())                              # no ruling
        at = self.rejected()
        self.assertEqual(self.found(), {"run": f"r{self.n}", "created": at, "must": MUST,
                                        "body": "unfinished work", "early": False})
        self.assertIsNone(self.found(NEXT))                          # made at another head
        self.rejected(kind="disagreement")
        self.assertIsNone(self.found())                              # the newest is not unfinished
        self.rejected(verdict="ACCEPT")
        self.assertIsNone(self.found())
        self.rejected()
        self.assertIsNotNone(self.found())
        self.rejected(shadow_run="s1")                               # an upheld shadow review's
        self.assertIsNone(self.found())
        self.rejected(head=NEXT)                                     # a newer ruling elsewhere
        self.assertIsNone(self.found())

    def test_only_on_a_spent_cap_not_an_operators_early_escalation(self):
        # #2954 review F1: an operator may escalate below the cap; its unfinished REJECT is theirs.
        self.rejected(rounds=2)
        self.assertIsNone(self.found())
        self.rejected(rounds=3)
        self.assertIsNotNone(self.found())

    def test_an_unreadable_ledger_raises_for_a_retry_not_none(self):
        self.rejected()
        with unreadable(), self.assertRaises(run_supervisor.RetryableError):
            self.found()
        with mock.patch.object(ruled_round, "_connect", return_value=None), \
                self.assertRaises(run_supervisor.RetryableError):
            self.found()                                             # no ledger to open


class Queue(Base):
    def queue(self, author="fixer"):
        live = {**fg.LIVE, "user": {"login": author}}
        with mock.patch.object(gh, "pr", return_value=live), \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue:
            outcome = ruled_round.queue(self.loop, 7, fg.HEAD, db=self.db)
        return outcome, enqueue

    def test_an_unfinished_reject_queues_one_fixer_turn_keyed_by_the_ruling(self):
        at = self.rejected()
        outcome, enqueue = self.queue()
        self.assertEqual(outcome, "enqueued")
        enqueue.assert_called_once_with(self.loop, "fixer", 7, fg.HEAD,
                                        turn_key=self.key(at))

    def test_nothing_is_queued_where_the_round_is_not_the_hosts_to_grant(self):
        self.assertEqual(self.queue()[0], "")                        # no ruling
        self.rejected(kind="disagreement")
        self.assertEqual(self.queue()[0], "")
        self.rejected()
        for name, loop, author, want in (
                ("switched off", {**self.loop, "adjudicator_ruled_round": False}, "fixer", "off"),
                ("pushes off", {**self.loop, "unattended_fixer_push": False}, "fixer",
                 "push off"),
                ("review-only author", self.loop, "someone", "not a fixer PR")):
            with self.subTest(name):
                self.loop, saved = loop, self.loop
                outcome, enqueue = self.queue(author)
                self.loop = saved
                self.assertEqual(outcome, want)
                enqueue.assert_not_called()

    def test_two_rulings_in_one_second_are_two_rulings(self):
        # #2954 review round 3: the key is the ruling's run, not its time in whole seconds.
        second = float(int(time.time())) + 0.25
        first = self.rejected(at=second)
        self.grant(key=self.key(first))
        self.rejected(at=second + 0.5)
        outcome, enqueue = self.queue()
        self.assertEqual(outcome, "spent")
        enqueue.assert_not_called()

    def test_once_per_pr_a_second_unfinished_reject_is_the_operators(self):
        at = self.rejected()
        self.grant(key=self.key(at))
        outcome, enqueue = self.queue()                              # a redelivery: same key
        self.assertEqual(outcome, "enqueued")
        enqueue.assert_called_once()
        self.rejected()                                              # after the round, again
        outcome, enqueue = self.queue()
        self.assertEqual(outcome, "spent")
        enqueue.assert_not_called()

    def test_an_unreadable_ledger_grants_nothing(self):
        self.rejected()
        with mock.patch.object(ruled_round, "granted", side_effect=sqlite3.OperationalError("x")):
            outcome, enqueue = self.queue()
        self.assertEqual(outcome, "unreadable")
        enqueue.assert_not_called()
        with unreadable():                                           # the ruling itself
            outcome, enqueue = self.queue()
        self.assertEqual(outcome, "unreadable")
        enqueue.assert_not_called()

    def test_a_grant_lookup_that_cannot_open_the_ledger_is_unreadable_not_unspent(self):
        # #2954 review F3: the ruling reads, then the grant lookup finds no ledger to open. That
        # is not "no round yet": a second unfinished REJECT must not get a second round.
        first = self.rejected()
        self.grant(key=self.key(first))
        self.rejected()
        real, opened = ruled_round._connect, []

        def second_fails(db=None):
            opened.append(db)
            return real(db) if len(opened) == 1 else None
        with mock.patch.object(ruled_round, "_connect", side_effect=second_fails):
            outcome, enqueue = self.queue()
        self.assertEqual((outcome, len(opened)), ("unreadable", 2))
        enqueue.assert_not_called()
        self.assertEqual(self.queue()[0], "spent")                  # the ledger back
        with mock.patch.object(ruled_round, "_connect", return_value=None):
            self.assertEqual(ruled_round.cap(self.loop, 7, NEXT, db=self.db), 3)

    def test_an_early_escalation_grants_nothing_and_leaves_the_round_unspent(self):
        self.rejected(rounds=1)
        outcome, enqueue = self.queue()
        self.assertEqual(outcome, "")
        enqueue.assert_not_called()
        self.assertIsNone(ruled_round.granted(self.loop, 7, db=self.db))


class Delivery(Base):
    claim = ruling.Between.claim

    def mark_escalated(self, by="operator", status="adjudicating"):
        return ruling.Base.mark_escalated(self, by=by, status=status)   # a cap ruling, not a shadow's

    def rule(self, scope, verdict, kind=None, must=None):
        from diaktoros import observer
        from diaktoros.broker import ipc as broker_ipc
        request = {"operation": "ruling", "verdict": verdict, "body": "unfinished work",
                   **({"kind": kind} if kind else {}), **({"must": must} if must else {})}
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(observer, "notify", return_value=True):
            server = broker_ipc.RunBroker(self.loop, scope, self.st.dir)
            return server._ruling(b'{"operation":"ruling"}', request)

    def test_the_rulings_own_delivery_grants_it_only_for_unfinished_work(self):
        for verdict, kind, must, calls in (("ACCEPT", None, None, 0),
                                           ("REJECT", "disagreement", None, 0),
                                           ("REJECT", "unfinished", MUST, 1)):
            with self.subTest(verdict=verdict, kind=kind):
                launch, _row = self.claim()
                with mock.patch.object(ruled_round, "queue", return_value="enqueued") as q, \
                        mock.patch.object(gate.shadows, "queue_shadow_fix") as shadow_fix:
                    self.rule(launch.scope, verdict, kind, must)
                self.assertEqual(q.call_count, calls)
                shadow_fix.assert_not_called()
                if calls:
                    self.assertEqual(q.call_args.args[1:], (7, fg.HEAD))
                    self.assertEqual(q.call_args.kwargs["db"], launch.scope.ledger_db)
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs WHERE seat='adjudicator'")
                    con.execute("DELETE FROM rulings")

    def test_the_rulings_own_delivery_grants_it_only_on_a_spent_cap(self):
        # #2954 review F1, through the real broker and the real queue: the borrowed claim is an
        # operator's escalation at one verdict; the same ruling on a spent cap grants the round.
        for rounds, calls in ((1, 0), (3, 1)):
            with self.subTest(rounds=rounds):
                launch, row = self.claim()
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("UPDATE runs SET turn_key=? WHERE id=?", (f"breach:{rounds}", row["id"]))
                live = {**fg.LIVE, "user": {"login": "fixer"}}
                with mock.patch.object(gh, "pr", return_value=live), \
                        mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue:
                    self.rule(launch.scope, "REJECT", "unfinished", MUST)
                self.assertEqual(enqueue.call_count, calls)
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs WHERE seat='adjudicator'")
                    con.execute("DELETE FROM rulings")

    def sweep(self, reviews):
        from diaktoros import pr_hold, watch_mode
        from scripts import watchdog
        with mock.patch.object(watch_mode, "TEST", True), \
             mock.patch.object(gate, "hooks_armed", return_value=True), \
             mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
             mock.patch.object(gh, "open_prs", return_value=[fg.LIVE]), \
             mock.patch.object(gh, "pr", return_value=fg.LIVE), \
             mock.patch.object(gh, "reviews", return_value=reviews), \
             mock.patch.object(pr_hold, "read", return_value=(None, "")), \
             mock.patch.object(watchdog, "retry_pending_breaches"), \
             mock.patch.object(watchdog.routes, "fire"), \
             mock.patch.object(watchdog.observer, "notify"), \
             mock.patch.object(watchdog.observer, "retry", return_value=0), \
             mock.patch.object(watchdog.observer, "flush"):
            watchdog.sweep_loop(self.loop, self.st)

    def test_the_watchdog_sweep_grants_it_as_a_backstop_at_a_change_request(self):
        calls = []
        with mock.patch.object(ruled_round, "queue",
                               side_effect=lambda *a, **k: calls.append(a[1:3]) or ""):
            self.sweep(changes(3))                                   # first sweep: snapshot only
            self.sweep(changes(3))
        self.assertIn((7, fg.HEAD), calls)


class Cap(Base):
    def cap(self, head):
        return ruled_round.cap(self.loop, 7, head, db=self.db)

    def test_one_more_verdict_after_the_ruled_head_only(self):
        self.assertEqual((self.cap(fg.HEAD), self.cap(NEXT)), (3, 3))
        self.grant(head=fg.HEAD)
        self.assertEqual((self.cap(fg.HEAD), self.cap(NEXT)), (3, 4))
        with mock.patch.object(ruled_round, "_connect",
                               side_effect=sqlite3.OperationalError("locked")):
            self.assertEqual(self.cap(NEXT), 3)                      # unreadable: the loop's


class Claim(Base):
    def fixer_row(self, key):
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{fg.REPO}:7:{fg.HEAD}:fixer:{key}", fg.REPO, 7, fg.HEAD, "fixer",
                    turn_key=key)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET push_admitted=1 WHERE seat='fixer'")
        return sup, sup.get(f"{fg.REPO}:7:{fg.HEAD}:fixer:{key}")

    def read(self, sup, row, live=True):
        from diaktoros import pr_hold
        from diaktoros.run_supervisor import turns
        read = turns._ClaimRead()
        with mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(gh, "api", return_value=dict(fg.LIVE)), \
                mock.patch.object(gh, "reviews", return_value=changes(3)), \
                mock.patch.object(pr_hold, "read", return_value=(None, "")):
            if live:
                sup._claim_read_live(row, read)
            sup._claim_read_fixer(row, read)
        return read

    def test_the_round_is_claimed_past_an_escalation_while_its_ruling_stands(self):
        self.mark_escalated(by="operator")              # escalated, then ruled at this head
        at = self.rejected()
        sup, row = self.fixer_row(self.key(at))
        read = self.read(sup, row)
        self.assertFalse(read.superseded or read.read_error or read.refused, vars(read))
        plain = self.read(sup, {**dict(row), "turn_key": ""})
        self.assertEqual(plain.superseded, "escalated to adjudication at this head")
        self.rejected(verdict="ACCEPT")                 # overruled before the claim
        self.assertEqual(self.read(sup, row).superseded, "ruled round no longer current")

    def test_an_unreadable_ledger_is_a_read_to_retry_not_an_overruled_ruling(self):
        # #2954 review F2: at both checks (past the escalation, and the ruling still standing).
        self.mark_escalated(by="operator")
        at = self.rejected()
        sup, row = self.fixer_row(self.key(at))
        for live in (True, False):
            with self.subTest(live=live):
                with unreadable():
                    read = self.read(sup, row, live=live)
                self.assertFalse(read.superseded, vars(read))
                self.assertIn("unreadable", read.read_error)
        read = self.read(sup, row)                      # the ledger back: claimed
        self.assertFalse(read.superseded or read.read_error or read.refused, vars(read))


class Launch(Base):
    def launch(self, key):
        from diaktoros import ci, issue_facts
        from diaktoros.run_supervisor import pr_facts
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{fg.REPO}:7:{fg.HEAD}:fixer:{key}", fg.REPO, 7, fg.HEAD, "fixer",
                    turn_key=key)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE runs SET state='running', owner='w', launch_intent=? "
                        "WHERE seat='fixer'", (time.time(),))
        row = sup.get(f"{fg.REPO}:7:{fg.HEAD}:fixer:{key}")
        turn = run_supervisor._Turn(row["id"], "w", 60, row=row, loop=self.loop)
        change = mock.Mock(partial="", record="RECORD", diff="", author="fixer", description="")
        with mock.patch.object(gh, "reviews", return_value=changes(3)), \
                mock.patch.object(pr_facts, "effective_reviews",
                                  side_effect=lambda loop, r, rv, d: rv), \
                mock.patch.object(pr_facts, "pr_change", return_value=change), \
                mock.patch.object(pr_facts, "pr_record", return_value="RECORD"), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(ci, "read", return_value=None), \
                mock.patch.object(ci, "section", return_value=""), \
                mock.patch.object(run_supervisor, "production_ledger", return_value=self.db), \
                mock.patch.object(sup, "_policy_hold", return_value=False):
            return sup._prepare_verdict_launch(turn, {"ref": "fix-7", "sha": fg.HEAD})

    def test_the_work_order_is_the_rulings_list(self):
        at = self.rejected()
        prompt = str(self.launch(self.key(at)).prompt)
        self.assertIn("Your work order: a ruled round", prompt)
        self.assertIn("Work from this list alone", prompt)
        # #2956, then #2793 part 2: it promises the reviewer scope the review is given.
        self.assertIn("reviewed against this list and the lines you change", prompt)
        for n, item in enumerate(MUST, 1):
            self.assertIn(f"{n}. {item}", prompt)

    def test_a_plain_fix_turn_has_no_work_order(self):
        self.rejected()
        self.assertNotIn("a ruled round", str(self.launch("").prompt))

    def test_an_unreadable_ledger_waits_then_launches(self):
        # #2954 review F2: a retry, not the end of the turn; the next attempt has its list.
        at = self.rejected()
        with unreadable(), self.assertRaises(run_supervisor.RetryableError):
            self.launch(self.key(at))
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM runs WHERE seat='fixer'")
        self.assertIn("1. " + MUST[0], str(self.launch(self.key(at)).prompt))

    def test_a_ruling_that_changes_between_the_check_and_the_work_order_ends_the_run(self):
        # #2954 review F5: the launch's check passes, then a newer ruling lands before the prompt
        # reads its list. An ACCEPT leaves no list; a newer unfinished REJECT has another
        # turn's. Either way the turn ends; it never runs as a plain fix or on the wrong list.
        # #2954 review round 3: and a newer REJECT within the same second as the first.
        same_second = float(int(time.time())) + 0.25
        for name, first, newer in (("an ACCEPT", {}, {"verdict": "ACCEPT"}),
                                   ("a newer REJECT", {}, {}),
                                   ("a newer REJECT in the same second",
                                    {"at": same_second}, {"at": same_second + 0.5})):
            with self.subTest(name):
                at = self.rejected(**first)
                real, calls = ruled_round.ruling, []

                def lands_between(*args, calls=calls, newer=newer, real=real, **kwargs):
                    calls.append(1)
                    if len(calls) == 2:                 # the work order's read
                        self.rejected(**newer)
                    return real(*args, **kwargs)
                with mock.patch.object(ruled_round, "ruling", side_effect=lands_between), \
                        self.assertRaisesRegex(ValueError, "ruled round no longer current"):
                    self.launch(self.key(at))
                self.assertGreaterEqual(len(calls), 2)
                with closing(sqlite3.connect(self.db)) as con, con:
                    con.execute("DELETE FROM runs WHERE seat='fixer'")
                    con.execute("DELETE FROM rulings")

    def test_a_ruling_no_longer_current_ends_the_run(self):
        at = self.rejected()
        self.rejected(verdict="ACCEPT")
        with self.assertRaisesRegex(ValueError, "ruled round no longer current"):
            self.launch(self.key(at))


class CapSites(Base):
    """Every place the cap is decided reads the PR's (``ruled_round.cap``): with the round granted,
    the head it pushed, at the loop's cap of verdicts, is not spent."""

    mark_escalated = Delivery.mark_escalated

    def capped(self, at: int):
        return mock.patch.object(ruled_round, "cap", return_value=at)

    def test_the_reviewer_gate_reviews_the_rounds_head(self):
        from scripts import gate_reviewer
        st = SimpleNamespace(breach_get=lambda n: {})
        for cap, breached in ((3, True), (4, False)):
            with self.subTest(cap=cap), self.capped(cap), \
                    mock.patch.object(gate_reviewer, "breach_at_cap") as breach:
                gate_reviewer.check_caps(self.loop, st, 7, NEXT, changes(3, NEXT), "synchronize",
                                         "fixer", "fixer", {}, "")
            self.assertEqual(breach.called, breached)

    def test_the_fixer_gate_queues_the_fix_below_the_raised_cap(self):
        # #2954 review F4, through the real fixer gate: after the round, an earlier change request
        # was dismissed, so the next one is the third that stands: below the raised cap of 4, a
        # fix is owed, not a breach.
        import contextlib
        import io
        from scripts import gate_fixer
        self.set_push(True)
        self.grant()                                    # the round, at the ruled head
        reviews = changes(4, NEXT)
        reviews[0] = {**reviews[0], "state": "DISMISSED"}
        live = {**fg.LIVE, "head": {"sha": NEXT, "ref": "fix-7"}}
        payload = {"action": "submitted", "repository": {"full_name": fg.REPO},
                   "pull_request": live, "review": {**reviews[-1], "state": "changes_requested"}}
        self.assertEqual(len(gate.verdicts(reviews, self.loop)), 3)
        with mock.patch.object(gate_fixer.sys, "stdin", io.StringIO(json.dumps(payload))), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(gate_fixer.gh, "pr", return_value=live), \
                mock.patch.object(gate_fixer.gate, "fetch_reviews", return_value=reviews), \
                mock.patch.object(gate_fixer.gate, "drain_seat"), \
                mock.patch.object(gate, "breach", return_value="new") as breach, \
                mock.patch.object(gate, "enqueue_isolated", return_value="enqueued") as enqueue, \
                mock.patch.object(gate_fixer.observer, "notify"), \
                self.assertRaises(SystemExit):
            gate_fixer.main()
        breach.assert_not_called()
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.args[1:4], ("fixer", 7, NEXT))

    def test_a_breach_after_the_round_names_the_verdicts_spent(self):
        from scripts import gate_reviewer
        with mock.patch.object(gate, "breach", return_value="stale") as breach, \
                self.assertRaises(SystemExit):
            gate_reviewer.breach_at_cap(self.loop, None, 7, NEXT, 4)
        self.assertIn("review cap reached — 4 verdicts", breach.call_args.args[5])
        with self.capped(4), mock.patch.object(gate, "breach", return_value="new") as breach:
            Delivery.sweep(self, changes(4, "d" * 40))
            Delivery.sweep(self, changes(4, "d" * 40))
        self.assertIn("review cap reached — 4 verdicts", breach.call_args.args[5])

    def test_unstick_owes_the_review_not_a_ruling(self):
        from diaktoros import unstick
        st = self.st
        pr = {**fg.LIVE, "head": {"sha": NEXT}}
        reviews = changes(3)                                        # none at NEXT: unreviewed
        with self.capped(3):
            code, line = unstick._owed(self.loop, st, 7, NEXT, pr, reviews, None)
        self.assertIn("3/3 verdicts spent", line)
        with self.capped(4):
            owed = unstick._owed(self.loop, st, 7, NEXT, pr, reviews, None)
        self.assertNotIn("verdicts spent", str(owed))

    def test_a_reconsider_is_not_refused_at_the_raised_cap(self):
        from diaktoros import review_asks
        with self.capped(3):
            self.assertIn("3 of 3", review_asks.reconsider_cap_refusal(
                self.loop, None, 7, fg.LIVE, NEXT, changes(3, NEXT)))
        with self.capped(4):
            self.assertEqual(review_asks.reconsider_cap_refusal(
                self.loop, None, 7, fg.LIVE, NEXT, changes(3, NEXT)), "")

    def test_a_conflict_turn_waits_for_the_fix_below_the_raised_cap(self):
        from diaktoros import merge_only, transition, watch_conflicts
        st = SimpleNamespace(breach_get=lambda n: {"pr": 7, "head": NEXT, "rounds": 3,
                                                   "status": "awaiting-adjudication"},
                             findings_get=lambda n: {})
        for cap, want in ((3, ""), (4, "its changes-requested verdict is not answered yet")):
            with self.subTest(cap=cap), self.capped(cap), \
                    mock.patch.object(gh, "reviews", return_value=changes(3, NEXT)), \
                    mock.patch.object(transition, "effective_reviews",
                                      side_effect=lambda loop, st, n, h, r: r), \
                    mock.patch.object(merge_only, "undecided", return_value=False):
                self.assertEqual(watch_conflicts.fix_owed(self.loop, st, 7, NEXT), want)

    def test_a_conflict_turn_does_not_wait_on_a_finding_a_ruling_answers(self):
        """A finding open fix after fix is a ruling's to answer, with no marker at the head too;
        after one that calls the work unfinished the fix is owed again (#3399)."""
        from diaktoros import findings, merge_only, ruling_rescue, transition, watch_conflicts
        waits = "its changes-requested verdict is not answered yet"
        entry = findings.apply(findings.apply({}, "1" * 40, "F1: src/a.py:3: dup\n"), "2" * 40, "F1: open\n")
        reviews = [{**r, "body": "F1: open\n"} for r in changes(3, NEXT)]
        row = {"verdict": "REJECT", "head": NEXT}
        for known, ruled, settled, want in ((entry, None, None, ""), (entry, row, row, ""),
                                            (entry, row, None, waits), ({}, None, None, waits)):
            st = SimpleNamespace(breach_get=lambda n: {}, findings_get=lambda n, known=known: known)
            with self.subTest(known=bool(known), ruled=bool(ruled), settled=bool(settled)), self.capped(4), \
                    mock.patch.object(ruling_rescue, "ruled", return_value=ruled), \
                    mock.patch.object(ruling_rescue, "settled", return_value=settled), \
                    mock.patch.object(gh, "reviews", return_value=reviews), \
                    mock.patch.object(transition, "effective_reviews",
                                      side_effect=lambda loop, st, n, h, r: r), \
                    mock.patch.object(merge_only, "undecided", return_value=False):
                self.assertEqual(watch_conflicts.fix_owed(self.loop, st, 7, NEXT), want)
    def test_a_conflict_turn_does_not_wait_for_a_fix_nobody_owes(self):
        """A verdict that leaves open only what could not be checked is a ruling's to answer, with
        no marker at the head too, below the cap and at it (#3398)."""
        from diaktoros import merge_only, transition, watch_conflicts
        st = SimpleNamespace(breach_get=lambda n: {}, findings_get=lambda n: {})
        claim = "F1 [unchecked]: src/a.py:3: x. Missing: y. Looked: z\n"
        for body, want in ((claim, ""), (claim + "F2: src/a.py:9: leak\n",
                                         "its changes-requested verdict is not answered yet")):
            for cap in (3, 4):
                reviews = [{**r, "body": body} for r in changes(3, NEXT)]
                with self.subTest(body=body, cap=cap), self.capped(cap), \
                        mock.patch.object(gh, "reviews", return_value=reviews), \
                        mock.patch.object(transition, "effective_reviews",
                                          side_effect=lambda loop, st, n, h, r: r), \
                        mock.patch.object(merge_only, "undecided", return_value=False):
                    self.assertEqual(watch_conflicts.fix_owed(self.loop, st, 7, NEXT),
                                     want if cap == 4 else "")

    def test_ready_counts_against_the_raised_cap(self):
        from diaktoros import ready
        pr = {**fg.LIVE, "head": {"sha": NEXT}}
        st = SimpleNamespace(findings_get=lambda n: {})
        with self.capped(4), mock.patch.object(ready, "_cap_reached", return_value=""), \
                mock.patch.object(ready, "_with_turn", side_effect=lambda *a: a[-1]):
            said = ready._changes_requested(self.loop, st, pr, NEXT, changes(3, NEXT))
        self.assertIn("(3 of 4 verdicts)", said)

    def park(self, status="awaiting-adjudication"):
        """The cap breach parked at NEXT, as ``gate.breach`` leaves it."""
        marker = {"pr": 7, "head": NEXT, "rounds": 3, "cap": 3, "reason": "r", "at": "now",
                  "status": status}
        self.st.breach.parent.mkdir(parents=True, exist_ok=True)
        ruling.state_mod._atomic_write(self.st.breach, {f"{fg.REPO}#7": marker})
        return marker

    def test_the_adjudication_is_eligible_only_at_the_raised_cap(self):
        from diaktoros.run_supervisor import pr_facts
        self.park()
        row = {"repo": fg.REPO, "pr": 7, "head": NEXT, "turn_key": "breach:3"}
        for cap, want in ((3, "ok"), (4, "superseded")):
            with self.subTest(cap=cap), self.capped(cap), \
                    mock.patch.object(gh, "api", return_value={**fg.LIVE, "head": {"sha": NEXT}}), \
                    mock.patch.object(gh, "reviews", return_value=changes(3, NEXT)), \
                    mock.patch.object(pr_facts, "effective_reviews",
                                      side_effect=lambda loop, r, rv, d: rv):
                self.assertEqual(pr_facts.adjudication_state(self.loop, row, self.db)[0], want)

    def test_a_pending_breach_below_the_raised_cap_is_cleared_not_delivered(self):
        from diaktoros import transition
        from scripts import watchdog
        pr = {**fg.LIVE, "head": {"sha": NEXT}}
        for cap, delivered in ((3, True), (4, False)):
            with self.subTest(cap=cap):
                self.park(status="delivery-pending")
                with self.capped(cap), mock.patch.object(gate, "breach") as breach, \
                        mock.patch.object(gh, "reviews", return_value=changes(3, NEXT)), \
                        mock.patch.object(transition, "effective_reviews",
                                          side_effect=lambda loop, st, n, h, r: r):
                    watchdog.retry_pending_breaches(self.loop, self.st, [pr])
                self.assertEqual(breach.called, delivered)
                self.assertEqual(bool(self.st.breach_get(7)), delivered)

    def test_explain_counts_against_the_raised_cap(self):
        from diaktoros import explain
        pr = {**fg.LIVE, "head": {"sha": NEXT}}
        with self.capped(4), mock.patch.object(gh, "pr", return_value=pr):
            report = explain.explain(self.loop, self.st, 7, {"pr": pr, "reviews": changes(3),
                                                            "armed": True, "read_at": 0})
        self.assertIn("3/4 verdicts spent", json.dumps(report))

    def test_the_prompt_and_the_ruling_notice_count_against_the_raised_cap(self):
        with self.capped(4):
            prompt = str(Launch.launch(self, ""))
        self.assertIn("of 4**", prompt)
        launch, _row = Delivery.claim(self)
        from diaktoros import observer
        with self.capped(4), mock.patch.object(ruled_round, "queue"), \
                mock.patch.object(config, "by_repo", return_value=self.loop), \
                mock.patch.object(observer, "notify", return_value=True) as notify:
            from diaktoros.broker import ipc as broker_ipc
            broker_ipc.RunBroker(self.loop, launch.scope, self.st.dir)._ruling(
                b'{"operation":"ruling"}', {"operation": "ruling", "verdict": "ACCEPT",
                                            "body": "done"})
        outcomes = [c.kwargs.get("outcome") for c in notify.call_args_list
                    if c.args[2:3] == ("ruling",)]
        self.assertTrue(any("1/4 verdicts" in str(o) for o in outcomes), outcomes)

    def test_ready_holds_a_parked_head_only_at_the_raised_cap(self):
        from diaktoros import ready
        marker = self.park()
        for cap, held in ((3, True), (4, False)):
            with self.subTest(cap=cap), self.capped(cap):
                self.assertEqual(bool(ready._escalation(self.loop, 7, NEXT, marker, 3)), held)

    def test_the_watchdog_does_not_hand_the_rounds_head_to_adjudication(self):
        sweep = Delivery.sweep
        for cap, handed in ((3, True), (4, False)):
            with self.subTest(cap=cap), self.capped(cap), \
                    mock.patch.object(gate, "breach", return_value="new") as breach:
                sweep(self, changes(3, "d" * 40))       # the newest verdict is not at the head
                sweep(self, changes(3, "d" * 40))
            self.assertEqual(breach.called, handed)
            self.st.breach.unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
