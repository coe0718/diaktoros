"""#2794: restart an issue's fix from a closed PR whose ruled round failed.

``hermes dk fix --issue N --from-pr M`` checks M (closed, unmerged, the issue's own fix by the
fixer, the ledger's, its ruled round failed) and that ``diaktoros/issue-N`` is gone, then
queues an issue-fix turn at M's head with turn key ``from-pr:M``. That turn stays at M's head, its
prompt carries M's REJECT rulings, it is staged only while M is still closed there, its push
builds on ``refs/pull/M/head``, and its PR says it restarts M.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import sys
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_continue_run as tcr  # noqa: E402
import test_fix_asks as asks  # noqa: E402
import test_fix_reply as replies  # noqa: E402
import test_issue_fix as tif  # noqa: E402
import test_issue_fix_base_refresh as refresh  # noqa: E402
import test_issue_fix_catch_up as catch_up  # noqa: E402
from diaktoros import broker, continue_run, fix_hold, fix_restart, gate, gh  # noqa: E402
from diaktoros.broker import issue_prs  # noqa: E402
from diaktoros import run_supervisor, safe_push  # noqa: E402
from diaktoros import trusted_fetch, trusted_turn  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.cli import fix_command, operations  # noqa: E402
from diaktoros.run_supervisor import issue_inputs  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

OLD = "e" * 40                    # PR 9's last head, on no branch of the base
PR, ISSUE = 9, 12
BRANCH = f"diaktoros/issue-{ISSUE}"


def closed_pr(**changes) -> dict:
    pr = {"number": PR, "state": "closed", "merged": False, "merged_at": None,
          "user": {"login": "fix"}, "base": {"ref": "main"},
          "head": {"sha": OLD, "ref": BRANCH, "repo": {"full_name": tif.REPO}}}
    for key, value in changes.items():
        pr[key] = {**pr[key], **value} if isinstance(value, dict) and key in pr else value
    return pr


class Facts:
    """PR 9's facts in the run ledger ``self.db``, which is the production one: its fix, its
    rulings, its ruled round."""

    def ledger_is_production(self):
        self.loop = {**self.loop, "base": "main"}
        run_supervisor.Supervisor(self.db)
        patch = mock.patch.object(run_supervisor, "production_ledger", return_value=self.db)
        patch.start()
        self.addCleanup(patch.stop)
        self.n = 0

    def fixed(self, pr=PR, issue=ISSUE):
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "pr_number,created,updated) VALUES('f',?,?,?,'pr',?,'requested',?,1,1)",
                        (tif.REPO, issue, tif.BASE, BRANCH, pr))

    def ruled(self, verdict, body="The work is unfinished.", pr=PR, must=None, head=OLD,
              kind="unfinished", shadow=None):
        """One ruling on ``pr``, newer than the last; ``must`` its stored must-do list."""
        self.n += 1
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,created,"
                        "updated,kind,must,shadow_run) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f"a{self.n}", tif.REPO, pr, head, "breach:3", verdict, body,
                         time.time() + self.n, time.time() + self.n, kind,
                         None if must is None else json.dumps(must), shadow))
        return f"a{self.n}"

    def granted(self, ruling, pr=PR):
        """The PR's ruled round, granted on ``ruling``: its fixer turn (#2793)."""
        run_supervisor.Supervisor(self.db).enqueue(
            f"{tif.REPO}:{pr}:{OLD}:fixer:ruled:{ruling}", tif.REPO, pr, OLD, "fixer",
            turn_key=f"ruled:{ruling}")

    def failed_round(self, first_must=("F1: repair the parser",),
                     second_must=("F2: add the missing test",)):
        """A ruled round that failed: an unfinished REJECT granted it, a second REJECT followed."""
        self.granted(self.ruled("REJECT", must=list(first_must)))
        self.ruled("REJECT", must=list(second_must))

    def pr_reads(self):
        """GitHub as the restart's checks read it: PR 9 closed at its head, its branch gone.
        Every other read is the fixture's own."""
        api, fetch = gh.api, gh.fetch
        for name, answer in (
                ("api", lambda loop, path, *a, **k: closed_pr() if path.endswith(f"/pulls/{PR}")
                 else api(loop, path, *a, **k)),
                ("fetch", lambda loop, path, *a, **k: (None, "HTTP 404")
                 if path.endswith(f"/git/ref/heads/{BRANCH}") else fetch(loop, path, *a, **k))):
            patch = mock.patch.object(gh, name, answer)
            patch.start()
            self.addCleanup(patch.stop)


class Ledger(Facts, tif.Base):
    """A loop with issue fixes on, and a run ledger holding PR 9's fix and its rulings."""

    def setUp(self):
        super().setUp()
        self.ledger_is_production()


class Check(Ledger):
    def check(self, pr=None, branch=(None, "HTTP 404"), issue_error=None):
        with mock.patch.object(gh, "api", return_value=closed_pr() if pr is None else pr), \
                mock.patch.object(gh, "fetch", return_value=branch), \
                mock.patch.object(issue_inputs, "issue_fix_issue",
                                  side_effect=issue_error, return_value=tif.issue()):
            return fix_restart.check(self.loop, ISSUE, PR)

    def refused(self, **kw):
        with self.assertRaises(fix_restart.Refused) as caught:
            self.check(**kw)
        return str(caught.exception)

    def test_a_closed_fix_whose_ruled_round_failed_restarts_from_its_head(self):
        self.fixed()
        self.failed_round()
        self.assertEqual(self.check(), OLD)

    def test_each_check_refuses_with_its_reason(self):
        self.fixed()
        self.failed_round()
        for case, kw, says in (
                ("open", {"pr": closed_pr(state="open")}, "is open: close it first"),
                ("merged", {"pr": closed_pr(merged=True)}, "is merged"),
                ("another branch", {"pr": closed_pr(head={"ref": "feature"})}, "is not issue #12's fix"),
                ("a fork", {"pr": closed_pr(head={"repo": {"full_name": "eve/widgets"}})},
                 "is not issue #12's fix"),
                ("another base", {"pr": closed_pr(base={"ref": "dev"})}, "is not issue #12's fix"),
                ("not the fixer's", {"pr": closed_pr(user={"login": "eve"})}, "not opened by the fixer"),
                ("unreadable PR", {"pr": None}, None),
                ("branch still there", {"branch": ({"ref": BRANCH}, "")},
                 f"gh api -X DELETE repos/{tif.REPO}/git/refs/heads/{BRANCH}"),
                ("branch unreadable", {"branch": (None, "HTTP 502")}, "could not be read"),
                ("issue not fixable", {"issue_error": run_supervisor.IssueIneligible("closed")},
                 "issue #12 can't be fixed now")):
            with self.subTest(case=case):
                if kw.get("pr", "") is None:
                    with mock.patch.object(gh, "api", return_value=None), \
                            mock.patch.object(issue_inputs, "issue_fix_issue"):
                        with self.assertRaisesRegex(fix_restart.Refused, "could not be read"):
                            fix_restart.check(self.loop, ISSUE, PR)
                    continue
                self.assertIn(says, self.refused(**kw))

    def test_only_the_ledgers_own_fix(self):
        self.failed_round()
        self.assertIn("no issue fix of #12 that opened PR #9", self.refused())

    def test_only_after_its_ruled_round_failed(self):
        # Review of #3002, F3: the ruled round's own reads, not "the newest ruling is a REJECT".
        self.fixed()
        self.assertIn("newest ruling is not a REJECT at its last head", self.refused())
        first = self.ruled("REJECT", must=["F1"])
        self.assertIn("never had one granted", self.refused())     # an early escalation's
        self.granted(first)
        self.assertIn("granted the round, which is the fixer's", self.refused())
        for case, kw in (("an ACCEPT", {"verdict": "ACCEPT"}),
                         ("a REJECT at another head", {"verdict": "REJECT", "head": "f" * 40}),
                         ("a shadow escalation's", {"verdict": "REJECT", "shadow": "s1"})):
            with self.subTest(newest=case):
                self.ruled(**kw)
                self.assertIn("not a REJECT at its last head", self.refused())
        self.ruled("REJECT", kind="disagreement")      # a second REJECT, of any kind: failed
        self.assertEqual(self.check(), OLD)


class Prompt(Ledger):
    def test_the_ruled_rounds_two_rulings_whatever_came_between(self):
        # Review of #3002, round 2, F1: shadow escalations' REJECTs between the granting ruling
        # and the last must never push the granting one's list out of the prompt.
        self.fixed()
        self.granted(self.ruled("REJECT", must=["F1: repair the parser"]))
        for n in range(3):
            self.ruled("REJECT", must=[f"S{n}: a shadow's finding"], shadow=f"s{n}")
        self.ruled("REJECT", must=["F2: add the missing test"], kind="disagreement")
        self.assertEqual(self.check(), OLD)                     # the round failed: it restarts
        text = fix_restart.rulings_section(self.loop, ISSUE, PR, OLD)
        self.assertIn("REJECT that granted the ruled round, at `eeeeeee`", text)
        self.assertIn("REJECT that ended it, at `eeeeeee`", text)
        self.assertIn("1. F1: repair the parser", text)
        self.assertIn("1. F2: add the missing test", text)
        self.assertLess(text.index("F1: repair"), text.index("F2: add"))
        self.assertNotIn("a shadow's finding", text)

    def test_a_ruling_that_cant_be_found_says_so(self):
        self.fixed()
        self.ruled("REJECT", must=["F2"])                       # no round was granted
        text = fix_restart.rulings_section(self.loop, ISSUE, PR, OLD)
        self.assertIn("could not be read (the REJECT that granted the ruled round is not in it)",
                      text)
        self.assertNotIn("### The adjudicator's", text)

    check = Check.check


class Command(Ledger):
    def run_cli(self):
        out = io.StringIO()
        args = SimpleNamespace(loop=None, issue=ISSUE, from_pr=PR)
        with mock.patch("diaktoros.cli.operations._one_loop", return_value=self.loop), \
                mock.patch.object(gh, "api", return_value=closed_pr()), \
                mock.patch.object(gh, "fetch", return_value=(None, "HTTP 404")), \
                mock.patch.object(issue_inputs, "issue_fix_issue", return_value=tif.issue()), \
                redirect_stdout(out):
            return fix_command.cmd_fix(args), out.getvalue()

    def test_it_queues_one_issue_fix_at_the_closed_prs_head_and_only_once(self):
        self.fixed()
        self.failed_round()
        def enqueue(loop, seat, number, head, turn_key=""):   # the ledger's own dedup
            return run_supervisor.Supervisor(self.db).submit(
                f"{loop['repo']}:{number}:{head}:{seat}:{turn_key}", loop["repo"], number, head,
                seat, turn_key=turn_key)
        with mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            code, said = self.run_cli()
            self.assertEqual(code, 0, said)
            again, said_again = self.run_cli()
        with ledger.connect(self.db) as con:
            rows = con.execute("SELECT pr, head, seat, turn_key FROM runs "
                               "WHERE seat='issue_fixer'").fetchall()
        self.assertEqual([tuple(r) for r in rows], [(ISSUE, OLD, "issue_fixer", "from-pr:9")])
        self.assertIn("fix queued from #9's head eeeeeee", said)
        self.assertEqual(again, 0)
        self.assertIn("already queued", said_again)

    def test_its_follow_line_names_status_which_lists_the_queued_fix(self):
        """#3006: the line pointed at ``explain --pr`` with the issue's number; ``status`` is
        what lists the queued issue-fix run."""
        self.fixed()
        self.failed_round()
        def enqueue(loop, seat, number, head, turn_key=""):   # pending, as the host's launcher writes it
            return run_supervisor.Supervisor(self.db, fixture_mode=True).submit(
                f"{loop['repo']}:{number}:{head}:{seat}:{turn_key}", loop["repo"], number, head,
                seat, turn_key=turn_key)
        with mock.patch.object(gate, "enqueue_isolated", side_effect=enqueue):
            code, said = self.run_cli()
        self.assertEqual(code, 0, said)
        self.assertIn(f"`hermes dk status --loop {self.loop['id']}` lists it while it is queued, "
                      "and if it stalls or fails, while it is among the ten newest runs needing "
                      "attention (the `… more` line under them names a longer listing)", said)
        self.assertNotIn("--pr", said)
        listed = io.StringIO()
        with mock.patch.object(operations, "_ledger_path", return_value=Path(self.db)), \
                redirect_stdout(listed):
            operations._print_ledger_runs(self.loop, None, "  runs:       ", limit=10)
        self.assertIn(f"issue_fixer #{ISSUE} @ eeeeeee", listed.getvalue())

    def past_ten_newer_failures(self, state):
        """Status's run list with this fix in ``state`` and ten newer failed fixes on other issues."""
        sup = run_supervisor.Supervisor(self.db, fixture_mode=True)
        issues = [ISSUE + n for n in range(11)]          # this fix first, then ten newer failures
        for issue in issues:
            delivery = f"{self.loop['repo']}:{issue}:{OLD}:issue_fixer:"
            sup.submit(delivery, self.loop["repo"], issue, OLD, "issue_fixer")
            with ledger.connect(self.db) as con:
                con.execute("UPDATE runs SET state=?, error='x' WHERE delivery=?",
                            (state if issue == ISSUE else "failed", delivery))
        listed = io.StringIO()
        with mock.patch.object(operations, "_ledger_path", return_value=Path(self.db)), \
                redirect_stdout(listed):
            operations._print_ledger_runs(self.loop, None, "  runs:       ", limit=10)
        said = listed.getvalue()
        self.assertIn(f"issue_fixer #{issues[-1]} @", said)
        self.assertIn("… 1 more: python -m diaktoros.run_supervisor status", said)
        return said

    def test_a_failed_fix_past_the_ten_newest_is_named_by_the_more_line_not_listed(self):
        """#3048: ``status`` shows the ten newest runs needing attention; an older failed fix is
        not among them, which the follow line says, and the ``… more`` line names the rest."""
        self.assertNotIn(f"issue_fixer #{ISSUE} @", self.past_ten_newer_failures("failed"))
        hint = fix_command._follow(self.loop)
        self.assertIn("if it stalls or fails, while it is among the ten newest runs needing "
                      "attention", hint)
        self.assertIn("`… more` line", hint)

    def test_a_stalled_fix_past_the_ten_newest_is_not_listed_and_the_line_says_queued(self):
        """#3071: a waiting run is an attention row, capped like a failed one; only a pending run
        is listed uncapped, so the line promises a listing while it is queued, not while it waits."""
        self.assertNotIn(f"issue_fixer #{ISSUE} @", self.past_ten_newer_failures("waiting"))
        hint = fix_command._follow(self.loop)
        self.assertIn("lists it while it is queued, and if it stalls or fails", hint)
        self.assertNotIn("while it waits", hint)

    def test_a_refusal_queues_nothing_and_exits_1(self):
        code, said = self.run_cli()
        self.assertEqual(code, 1)
        self.assertIn("not restarted from #9", said)
        with ledger.connect(self.db) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)


class Launch(refresh.StagesAtCurrentBase):
    """The real ``_run_production`` for a restarted fix's row."""
    for _name in [n for n in vars(refresh.StagesAtCurrentBase) if n.startswith("test")]:
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(run_supervisor, "production_ledger", return_value=self.db)
        patch.start()
        self.addCleanup(patch.stop)

    KEY = f"from-pr:{PR}"

    def fix_row(self, state="running", number=ISSUE):
        sup = run_supervisor.Supervisor(self.db)
        sup.enqueue(f"{tif.REPO}:{number}:{OLD}:issue_fixer:{self.KEY}", tif.REPO, number, OLD,
                    "issue_fixer", turn_key=self.KEY)
        sup.enqueue(f"{tif.REPO}:{PR}:{OLD}:fixer:ruled:a1", tif.REPO, PR, OLD, "fixer",
                    turn_key="ruled:a1")                 # a1 granted the ruled round
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state=?, launch_intent=? WHERE seat='issue_fixer'",
                        (state, time.time()))
            # Two REJECTs whose bodies don't repeat their stored must-do lists (#3002 review F1).
            for run, at, must in (("a1", 1, ["F1: repair the parser"]),
                                  ("a2", 2, ["F2: add the missing test"])):
                con.execute("INSERT INTO rulings(run_id,repo,pr,head,turn_key,verdict,body,"
                            "created,updated,kind,must) VALUES(?,?,?,?,'breach:3','REJECT',"
                            "'The work is unfinished.',?,?,'unfinished',?)",
                            (run, tif.REPO, PR, OLD, at, at, json.dumps(must)))
            return sup, con.execute("SELECT id FROM runs WHERE seat='issue_fixer'").fetchone()[0]

    def test_it_stays_at_the_closed_prs_head_with_its_rulings_and_turn_key(self):
        _sup, launched, row = self.launch(refresh.TIP)
        self.assertEqual(len(launched), 1)
        head, prompt = launched[0]
        self.assertEqual((head, row["head"]), (OLD, OLD))       # not moved to the base's tip
        self.assertIn("## Restarted from PR #9", prompt)
        # Both rulings' stored must-do lists, numbered as the ruled round shows them (F1).
        self.assertIn("Must do (the ruling's list):\n1. F1: repair the parser", prompt)
        self.assertIn("Must do (the ruling's list):\n1. F2: add the missing test", prompt)
        self.assertLess(prompt.index("F1: repair"), prompt.index("F2: add"))   # oldest first
        self.assertIn("> The work is unfinished.", prompt)

    def test_an_ordinary_fix_still_moves_to_the_tip(self):
        # The same launch for an ``issue-fix`` row (the borrowed fixture's): unchanged.
        self.fix_row = lambda state="running", number=ISSUE: tif.Base.fix_row(self, state, number)
        _sup, launched, row = self.launch(refresh.TIP)
        self.assertEqual((launched[0][0], row["head"]), (refresh.TIP, refresh.TIP))
        self.assertNotIn("Restarted from PR", launched[0][1])


class Staging(Ledger):
    def scope(self, turn_key):
        return broker_ipc.RunScope(tif.REPO, ISSUE, OLD, "issue_fixer", BRANCH, "r", str(self.db),
                                   turn_key=turn_key)

    def staged_live(self, turn_key):
        with mock.patch.object(trusted_fetch, "stage") as stage:
            trusted_turn._stage_pr(self.loop, self.scope(turn_key), Path("/x"), [])
        return stage.call_args.kwargs["live"]

    def test_a_restart_is_staged_only_while_the_pr_is_closed_at_that_head(self):
        live = self.staged_live(f"from-pr:{PR}")
        for case, pr, ok in (("closed at the head", closed_pr(), True),
                             ("reopened", closed_pr(state="open"), False),
                             ("head moved", closed_pr(head={"sha": "f" * 40}), False),
                             ("merged", closed_pr(merged=True), False),
                             ("unreadable", None, False)):
            with self.subTest(case=case), mock.patch.object(gh, "api", return_value=pr):
                if ok:
                    live(self.loop, tif.REPO, ISSUE, OLD, BRANCH, "read")
                else:
                    with self.assertRaises(trusted_fetch.FetchDenied):
                        live(self.loop, tif.REPO, ISSUE, OLD, BRANCH, "read")

    def test_an_ordinary_fix_keeps_the_base_branch_check(self):
        self.assertIsNone(self.staged_live("issue-fix"))


class Push(catch_up.Fixture):
    """The push builds on the closed PR's head, which only ``refs/pull/M/head`` holds."""

    def setUp(self):
        super().setUp()
        self.old = self.commit({"a.txt": "half fixed\n", "b.txt": "b\n",
                                ".github/workflows/ci.yml": "on: push\n"}, self.base)
        self.git("--git-dir", self.local, "push", self.remote, f"{self.old}:refs/pull/{PR}/head")

    def push(self, head, source):
        return safe_push._git_cas(self.loop, catch_up.REPO, catch_up.BRANCH, head,
                                  [("a.txt", b"fixed\n")], "Finish the fix", "fix",
                                  {"name": "fix", "email": "fix@example.org"},
                                  remote=self.remote, from_branch=source)

    def test_the_fix_is_built_on_the_closed_prs_head(self):
        self.move_main({"b.txt": "b moved\n"})        # the base moved: no catch-up from it here
        head = self.push(self.old, f"refs/pull/{PR}/head")
        self.assertEqual(self.parents(head), [self.old])
        self.assertEqual(self.git("--git-dir", self.remote, "rev-parse",
                                  f"refs/heads/{catch_up.BRANCH}"), head)

    def test_a_head_the_pr_ref_does_not_hold_is_refused(self):
        stray = self.commit({"a.txt": "other\n"}, self.base)
        self.git("--git-dir", self.local, "push", self.remote, f"{stray}:refs/heads/stray")
        with self.assertRaisesRegex(broker.BrokerDenied, "not on the base branch"):
            self.push(stray, f"refs/pull/{PR}/head")

    def test_open_branch_names_the_pr_ref_only_for_a_restart(self):
        for restart, source in ((PR, f"refs/pull/{PR}/head"), (None, "main")):
            with self.subTest(restart=restart), \
                    mock.patch.object(safe_push, "_manifest", return_value=(OLD, [], None)), \
                    mock.patch.object(safe_push.config, "issue_fixes_enabled", return_value=True), \
                    mock.patch.object(safe_push, "_issue_fix_reads",
                                      return_value=("fix", {"name": "f", "email": "e"})), \
                    mock.patch.object(safe_push, "_audit"), \
                    mock.patch.object(issue_prs, "authorize_issue_fix", return_value="fix"), \
                    mock.patch.object(safe_push, "_git_cas", side_effect=lambda *_a, **kw: (
                        kw["before_push"]("1" * 40), "1" * 40)[1]) as cas, \
                    mock.patch.object(safe_push, "_confirm_ref", return_value="1" * 40):
                pushed = safe_push.open_branch({**self.loop, "repo": catch_up.REPO},
                                               repo=catch_up.REPO, number=ISSUE, base=OLD,
                                               branch=BRANCH, manifest={"message": "m"},
                                               restart_from=restart)
                self.assertEqual((pushed["outcome"], cas.call_args.kwargs["from_branch"]),
                                 ("published", source))


class PullRequest(unittest.TestCase):
    def opened(self, restarts):
        bodies = []

        def write(loop, path, method, body, login):
            bodies.append(body["body"])
            return {"number": 30, "head": {"ref": BRANCH}}, ""
        loop = {"repo": tif.REPO, "base": "main"}
        with mock.patch.object(broker, "_write", side_effect=write), \
                mock.patch.object(broker, "_audit"), mock.patch.object(issue_prs, "label_issue_pr"), \
                mock.patch.object(broker, "_signed", side_effect=lambda _l, text, *_a: text):
            issue_prs.open_issue_pr(loop, repo=tif.REPO, number=ISSUE, branch=BRANCH, title="t",
                                 body="What changed.", login="fix", restarts=restarts)
        return bodies[0]

    def test_the_new_pr_names_the_one_it_restarts(self):
        self.assertEqual(self.opened(PR), "What changed.\n\nRestarts #9, closed after its ruled "
                                          "round: this fix starts from its last head.\n\nFixes #12")
        self.assertEqual(self.opened(None), "What changed.\n\nFixes #12")


class BrokerOpensIt(tif.BrokerWrite):
    """The broker's real ``open_pr`` for a restarted fix's scope: the push builds on the closed
    PR, and the PR says which one it restarts."""
    for _name in [n for n in vars(tif.BrokerWrite) if n.startswith("test")]:
        locals()[_name] = None

    def opened(self, turn_key):
        # The fixture's run row is at BASE: the ledger's identity check reads the scope's head.
        scope = broker_ipc.RunScope(tif.REPO, ISSUE, tif.BASE, "issue_fixer", BRANCH, self.run_id,
                                    str(self.db), turn_key=turn_key)
        broker_ipc.RunBroker(self.loop, scope, self.root)._dispatch(self.open_pr())
        [(_path, pr)] = [post for post in self.posts() if post[0].endswith("/pulls")]
        return self.pushed[-1]["restart_from"], pr["body"]

    def test_a_restart_pushes_on_the_closed_pr_and_names_it(self):
        restart, body = self.opened(f"from-pr:{PR}")
        self.assertEqual(restart, PR)
        self.assertIn("Restarts #9, closed after its ruled round", body)

    def test_an_ordinary_fix_does_neither(self):
        restart, body = self.opened("issue-fix")
        self.assertIsNone(restart)
        self.assertNotIn("Restarts #", body)


class StagePassesTheCheck(unittest.TestCase):
    def test_stage_hands_its_live_check_to_the_staging(self):
        check = object()
        with mock.patch.object(trusted_fetch, "_stage") as stage:
            trusted_fetch.stage({}, repo=tif.REPO, number=ISSUE, head=OLD, ref=BRANCH,
                                role="issue_fixer", sandbox_root=Path("/x"), live=check)
        self.assertIs(stage.call_args.kwargs["live"], check)


class BrokerScope(unittest.TestCase):
    def test_the_broker_reads_the_restart_from_the_host_set_turn_key(self):
        from diaktoros.broker import issues
        for key, expected in ((f"from-pr:{PR}", PR), ("issue-fix", None), ("", None),
                              ("from-pr:0", None), ("from-pr:9x", None)):
            with self.subTest(key=key):
                fake = SimpleNamespace(scope=SimpleNamespace(turn_key=key))
                self.assertEqual(issues.IssueWrites._restart_from(fake), expected)


if __name__ == "__main__":
    unittest.main()


class ResumedAsk(Facts, asks.Resuming):
    """Review of #3002, F4: a restarted fixer's question, answered, resumes the restart. Driven
    through ``fix_hold.sweep`` as the watchdog runs it, with a real run ledger."""
    for _name in [n for n in dir(asks.Resuming) if n.startswith("test")]:   # its bases' too
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.ledger_is_production()
        self.pr_reads()
        self.fixed()
        self.failed_round()

    def last_run(self, key):
        run_supervisor.Supervisor(self.db).enqueue(
            f"{tif.REPO}:{ISSUE}:{OLD}:issue_fixer:{key}", tif.REPO, ISSUE, OLD, "issue_fixer",
            turn_key=key)

    def test_an_answered_ask_resumes_at_the_closed_prs_head(self):
        self.last_run(fix_restart.turn_key(PR))
        self.reply(103, "Jeremy", "use v2")
        fix_hold.sweep(self.loop, self.st)
        self.assertEqual(self.enqueued, [("issue_fixer", ISSUE, OLD, "from-pr:9:ask1")])
        self.assertEqual(fix_restart.from_pr("from-pr:9:ask1"), PR)
        self.assertEqual(self.st.fix_ask_open(), {})

    def test_a_restart_that_no_longer_passes_its_checks_keeps_the_ask(self):
        self.last_run(fix_restart.turn_key(PR))
        self.reply(103, "Jeremy", "use v2")
        with mock.patch.object(gh, "fetch", return_value=({"ref": BRANCH}, "")):   # it's back
            fix_hold.sweep(self.loop, self.st)
        self.assertEqual(self.enqueued, [])                    # never from the base instead
        self.assertIn(ISSUE, self.st.fix_ask_open())

    def test_an_ordinary_fixs_ask_still_resumes_from_the_base(self):
        self.last_run(fix_restart.turn_key(PR))
        self.last_run("issue-fix")                              # the newest run decides
        self.reply(103, "Jeremy", "use v2")
        with mock.patch.object(fix_hold, "_base_tip", return_value=asks.BASE):
            fix_hold.sweep(self.loop, self.st)
        self.assertEqual(self.enqueued, [("issue_fixer", ISSUE, asks.BASE, "issue-fix:ask1")])


class ResumedReply(Facts, replies.Replies):
    """Review of #3002, F4: a maintainer's reply to a restarted fixer's comment resumes the
    restart, through ``fix_hold.sweep`` and the reply wake (``fix_reply``)."""
    for _name in [n for n in dir(replies.Replies) if n.startswith("test")]:   # its bases' too
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.ledger_is_production()
        self.pr_reads()
        self.fixed()
        self.failed_round()

    KEY = fix_restart.turn_key(PR)      # worked out once, as in the signature before (#3144 F3)

    def comment_turn(self, *args, key=KEY, **kw):
        return super().comment_turn(*args, key=key, **kw)

    def test_a_reply_resumes_at_the_closed_prs_head(self):
        self.reply(201, "Jeremy")
        with mock.patch.object(gh, "open_prs_read", return_value=([], "")):
            self.sweep()
        self.assertEqual(self.enqueued, [("issue_fixer", ISSUE, OLD, "from-pr:9:reply201")])


class ResumedLaunch(Launch):
    """A resumed restart's row launches as the restart did: at the PR's head, with its rulings."""

    KEY = "from-pr:9:ask1"

    test_an_ordinary_fix_still_moves_to_the_tip = None


class Continue(tcr.Continue):
    """Review of #3002, F5: ``continue`` recovers a restarted fix that pushed its branch but
    stopped before its PR. GitHub lists the closed PR it restarted from for the same branch name;
    that one is never this run's, and a PR ``continue`` opens says what it restarts."""
    for _name in [n for n in dir(tcr.Continue) if n.startswith("test")]:   # its bases' too
        locals()[_name] = None

    def setUp(self):
        super().setUp()
        self.restart(fix_restart.turn_key(PR))
        self.opened = []

    def restart(self, key):
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET turn_key=?, head=? WHERE id=?", (key, OLD, self.run_id))

    def old_pr(self, **over):
        return self.pr(PR, **{"state": "closed", "head": {"sha": OLD}, **over})

    def open_pr(self, loop, **kw):
        self.opened.append(kw)
        return super().open_pr(loop, **kw)

    def request(self, loop, **kw):
        self.writes.append("request_review")
        self.prs[-1]["requested_reviewers"] = [{"login": "review"}]

    def test_a_pushed_restart_opens_its_pr_past_the_closed_one_and_names_it(self):
        self.prs = [self.old_pr()]
        ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
        self.assertTrue(ok, lines)
        self.assertEqual(self.writes, ["open_pr", "request_review"])
        self.assertEqual(self.opened[0]["restarts"], PR)
        self.assertIn("PR #9 closed: the PR this fix restarts from, not this run's", lines)
        self.assertEqual((self.fix()["state"], self.fix()["pr_number"]), ("requested", 77))

    def test_its_own_pr_is_found_past_the_closed_one(self):
        self.prs = [self.old_pr(), self.pr(5)]
        with ledger.connect(self.db) as con:
            con.execute("UPDATE issue_fixes SET state='opened', pr_number=5")
        ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
        self.assertTrue(ok, lines)
        self.assertEqual(self.writes, ["request_review"])

    def earlier_fix(self, pr):
        """An earlier issue fix of #12 that opened ``pr``, in the ledger."""
        with ledger.connect(self.db) as con:
            con.execute("INSERT INTO issue_fixes(run_id,repo,number,base,kind,branch,state,"
                        "pr_number,created,updated) VALUES(?,?,12,?,'pr',?,'requested',?,1,1)",
                        (f"f{pr}", tif.REPO, tif.BASE, BRANCH, pr))

    def test_successive_restarts_leave_every_earlier_closed_fix_pr_out(self):
        # Review of #3002, round 4, F5: #8 was the first fix, #9 restarted it, this run
        # restarts #9. GitHub lists both for the one branch name.
        self.earlier_fix(8)
        self.earlier_fix(PR)
        self.prs = [self.pr(8, state="closed", head={"sha": "8" * 40}), self.old_pr()]
        ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
        self.assertTrue(ok, lines)
        self.assertEqual(self.writes, ["open_pr", "request_review"])
        self.assertEqual(self.opened[0]["restarts"], PR)
        self.assertIn("PR #8, PR #9 closed: the PRs this fix restarts from, not this run's", lines)
        self.prs = [self.pr(8, state="closed", head={"sha": "8" * 40}), self.old_pr(), self.pr(5)]
        with ledger.connect(self.db) as con:
            con.execute("UPDATE issue_fixes SET state='opened', pr_number=5 WHERE run_id=?",
                        (self.run_id,))
        self.writes = []
        ok, lines = continue_run.run(self.loop, self.sup, self.run_id)   # its own PR is found
        self.assertTrue(ok, lines)
        self.assertEqual(self.writes, ["request_review"])

    def test_a_full_page_of_prs_is_a_conflict_even_when_all_are_left_out(self):
        # Review of #3002, round 5, F6: one page is read; when every PR on a full page is an
        # earlier closed fix, a PR on the next page would go unseen. A full page fails closed.
        paths = []
        fetch = self.fetch
        self.fetch = lambda loop, path, *a, **k: (paths.append(path), fetch(loop, path, *a, **k))[1]
        with mock.patch.object(gh, "fetch", self.fetch):
            for n in range(100, 100 + continue_run.PR_PAGE):
                self.earlier_fix(n)
            self.prs = [self.pr(n, state="closed", head={"sha": "8" * 40})
                        for n in range(100, 100 + continue_run.PR_PAGE)]
            ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
            self.assertFalse(ok)
            self.assertEqual(self.writes, [])
            self.assertIn(f"GitHub lists 100 or more PRs for {BRANCH}", "\n".join(lines))
            self.assertIn(f"per_page={continue_run.PR_PAGE}&", next(p for p in paths
                                                                   if "/pulls?" in p))
            self.prs, self.writes = self.prs[1:], []               # one short of a full page
            ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
            self.assertTrue(ok, lines)
            self.assertEqual(self.writes, ["open_pr", "request_review"])

    def test_an_earlier_pr_is_left_out_only_when_the_ledger_has_it_closed_and_unmerged(self):
        self.earlier_fix(PR)
        for case, earlier, pr in (
                ("not in the ledger", False, self.pr(8, state="closed")),
                ("reopened", True, self.pr(8, head={"sha": "8" * 40})),
                ("merged", True, self.pr(8, state="closed", merged_at="2026-12-01T00:00:00Z"))):
            with self.subTest(case=case):
                with ledger.connect(self.db) as con:
                    con.execute("DELETE FROM issue_fixes WHERE run_id='f8'")
                if earlier:
                    self.earlier_fix(8)
                self.prs, self.writes = [pr, self.old_pr()], []
                ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
                self.assertFalse(ok)
                self.assertEqual(self.writes, [])

    def test_only_the_closed_pr_at_the_runs_own_head_is_left_out(self):
        for case, pr in (("reopened", self.old_pr(state="open")),
                         ("at another head", self.old_pr(head={"sha": "f" * 40}))):
            with self.subTest(case=case):
                self.prs, self.writes = [pr], []
                ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
                self.assertFalse(ok)
                self.assertEqual(self.writes, [])

    def test_an_ordinary_fixs_closed_pr_is_still_a_conflict(self):
        self.restart("issue-fix")
        self.prs = [self.old_pr()]
        ok, lines = continue_run.run(self.loop, self.sup, self.run_id)
        self.assertFalse(ok)
        self.assertEqual(self.writes, [])
        self.assertIn("PR #9 is closed", "\n".join(lines))
