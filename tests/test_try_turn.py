"""``try_turn``: one reviewer turn on one pull request with one read token, writing nothing.

Two halves. ``Broker`` talks to ``TryBroker`` over its real socket, the way the sandbox does.
``Turn`` runs the real ``trusted_turn.run_turn`` through ``try_turn.review``, with the real
``try_stage`` behind the fetch boundary's fixture; only the sandbox process, the model proxy and
GitHub are stand-ins, and the stand-in agent submits its review over the broker's socket.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_try_stage  # noqa: E402  its fixture: a pull request behind the fetch boundary
from _tarball_redirect_fixture import ApiServer  # noqa: E402
from diaktoros import ci, contained, gh, trusted_fetch, trusted_turn, try_stage, try_turn  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from diaktoros.trusted_fetch import FetchDenied  # noqa: E402

REPO, NUMBER, HEAD = "acme/widgets", 7, "a" * 40
BODY = "F1: P1 the parser drops the last line\n\nNot verified: the Windows path."
FINE = "Looks right.\n\nNot verified: nothing"
# Every operation the loop's broker knows, and some it does not.
OTHER = ("push", "request_review", "ruling", "triage", "open_pr", "issue_comment", "note",
         "merge", "", None, 7)


def send(path, payload) -> dict:
    """One request line to the broker socket, as raw as the sandbox could make it."""
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5)
        conn.connect(str(path))
        conn.sendall(raw + b"\n")
        return json.loads(conn.makefile("rb").readline())


def review(verdict="REQUEST_CHANGES", body=BODY, **extra) -> dict:
    return {"operation": "review", "verdict": verdict, "body": body, **extra}


class Broker(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir="/tmp")       # AF_UNIX paths are short
        self.addCleanup(temp.cleanup)
        scope = broker_ipc.RunScope(REPO, NUMBER, HEAD, "reviewer", "work")
        self.broker = try_turn.TryBroker(scope, temp.name)
        self.broker.__enter__()
        self.addCleanup(self.broker.close)
        thread = broker_ipc.serve_in_thread(self.broker)
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.broker.close)
        # Anything that would reach GitHub, or a credential, fails the test that caused it.
        for target, name in ((gh, "api"), (gh, "fetch"), (gh, "token"), (gh, "principal"),
                             (broker_ipc.broker, "authorize"), (subprocess, "run")):
            patch = mock.patch.object(target, name, side_effect=AssertionError(name))
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, payload) -> dict:
        return send(self.broker.socket_path, payload)

    def test_it_holds_no_loop_and_no_credential(self):
        self.assertEqual(self.broker._loop, {})
        self.assertIs(self.broker.no_write, True)

    def test_one_review_is_recorded_and_answered_as_a_real_one_is(self):
        self.assertEqual(self.ask(review()), {"ok": True, "result": {"accepted": True}})
        self.assertEqual(self.broker.recorded, [{"verdict": "REQUEST_CHANGES", "body": BODY}])
        self.assertIs(self.broker.completed, True)
        self.assertEqual(self.ask(review("APPROVE")),
                         {"ok": False, "error": "run capability already used"})
        self.assertEqual(len(self.broker.recorded), 1)

    def test_a_review_that_is_not_one_is_refused_and_leaves_the_one_review_unspent(self):
        denied = {"ok": False, "error": "write denied: invalid review verdict or empty body"}
        for bad in (review("COMMENT"), review(""), review("approve"), review(body=""),
                    review(body=" \n")):
            self.assertEqual(self.ask(bad), denied, bad)
        for bad, why in ((review(verdict=7), "invalid review fields"),
                         (review(body=["x"]), "invalid review fields"),
                         (review(body="x" * (broker_ipc.MAX_BODY + 1)), "invalid review fields"),
                         (review(findings={}), "unsupported request fields"),
                         (review(repo="other/repo"), "unsupported request fields"),
                         ({"operation": "review"}, "unsupported request fields")):
            self.assertEqual(self.ask(bad), {"ok": False, "error": why}, bad)
        self.assertEqual(self.broker.recorded, [])
        self.assertIs(self.broker.completed, False)
        self.assertEqual(self.ask(review("APPROVE", FINE)),
                         {"ok": True, "result": {"accepted": True}})

    def test_a_review_with_no_not_verified_line_is_refused_as_the_loop_refuses_it(self):
        from diaktoros import broker
        for verdict in try_turn.VERDICTS:
            self.assertEqual(self.ask(review(verdict, "F1: P1 a defect, checked by reading")),
                             {"ok": False, "error": broker.NOT_VERIFIED_REFUSAL})
        self.assertEqual(self.broker.recorded, [])
        self.assertEqual(self.ask(review()), {"ok": True, "result": {"accepted": True}})

    def test_every_other_operation_is_refused_before_it_is_looked_at(self):
        for operation in OTHER:
            for shape in ({"operation": operation, "verdict": "APPROVE", "body": BODY},
                          {"operation": operation, "manifest": {"files": []}},
                          {"operation": operation, "labels": ["bug"], "body": BODY}):
                self.assertEqual(self.ask(shape),
                                 {"ok": False, "error": "operation out of scope"}, shape)
        for raw in (b"[]", b'"review"', b"7", b"null"):
            self.assertEqual(self.ask(raw), {"ok": False, "error": "operation out of scope"}, raw)
        self.assertEqual(self.ask(b"{not json"), {"ok": False, "error": "write denied"})
        self.assertEqual(self.broker.recorded, [])
        self.assertIs(self.broker.completed, False)
        self.assertEqual(self.broker.requests, 3 * len(OTHER) + 5)     # refused ones count too

    def test_an_issue_is_not_filed_and_the_reviewer_is_told_where_the_finding_goes(self):
        answer = self.ask({"operation": "file_issue", "title": "t", "body": "b", "labels": []})
        self.assertEqual(answer, {"ok": False, "error": try_turn.NOT_FILED})
        self.assertIn("put the finding in your review body", answer["error"])
        self.assertEqual(self.broker.recorded, [])
        self.assertEqual(self.ask(review()), {"ok": True, "result": {"accepted": True}})


class PartialView(unittest.TestCase):
    """A reviewer that was not shown the whole change cannot approve it (#93, #110), here too."""

    def broker(self, partial: str):
        temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temp.cleanup)
        scope = broker_ipc.RunScope(REPO, NUMBER, HEAD, "reviewer", "work", partial_view=partial)
        made = try_turn.TryBroker(scope, temp.name)
        made.__enter__()
        self.addCleanup(made.close)
        thread = broker_ipc.serve_in_thread(made)
        self.addCleanup(thread.join, 5)
        self.addCleanup(made.close)
        return made

    def test_its_approval_is_refused_with_the_reason_and_its_block_goes_through(self):
        why = "the PR's file list could not be read (404 not found)"
        made = self.broker(why)
        answer = send(made.socket_path, review("APPROVE", FINE))
        self.assertEqual(answer, {"ok": False, "error":
                                  broker_ipc.PARTIAL_VIEW_REFUSAL.format(reason=why)})
        self.assertIn("an approval is refused", answer["error"])
        self.assertEqual(made.recorded, [])
        self.assertIs(made.completed, False)
        self.assertEqual(send(made.socket_path, review()),
                         {"ok": True, "result": {"accepted": True}})
        self.assertEqual(made.recorded[0]["verdict"], "REQUEST_CHANGES")

    def test_a_long_reason_is_cut_as_the_loops_broker_cuts_it(self):
        made = self.broker("x" * 1000)
        error = send(made.socket_path, review("APPROVE", FINE))["error"]
        self.assertEqual(error, broker_ipc.PARTIAL_VIEW_REFUSAL.format(reason="x" * 300))

    def test_a_reviewer_shown_the_whole_change_may_approve(self):
        made = self.broker("")
        self.assertEqual(send(made.socket_path, review("APPROVE", FINE)),
                         {"ok": True, "result": {"accepted": True}})
        self.assertEqual(made.recorded, [{"verdict": "APPROVE", "body": FINE}])


class Inference:
    """The model proxy's place in the turn: a directory for its socket, and its counters."""
    tokens_in, tokens_out = 1200, 340

    def __init__(self, directory, *args, **kwargs):
        self.directory = directory

    def __enter__(self):
        self.directory.mkdir()
        return self

    def __exit__(self, *exc):
        return False


class Turn(unittest.TestCase):
    def setUp(self):
        self.s = test_try_stage.TryStage("test_one_token_stages_the_head_and_asks_who_nobody_is")
        self.s.setUp()
        self.addCleanup(self.s.doCleanups)
        self.fx, self.root = self.s.fx, self.s.root
        for name in ("source", "venv", "runtime"):
            (self.root / name).mkdir()
        self.settings = {name: str(self.root / name) for name in ("source", "venv", "runtime")}
        self.reviewer = mock.Mock(upstream="https://model.invalid", key="MODEL-KEY", model="m",
                                  api_mode="chat_completions", proxy_model="", client_identity="",
                                  reasoning_effort="")
        self.reviewer.credential_provider.return_value = None
        self.github, self.seen, self.scratch = [], {}, []
        self.last_words = "last words"               # the end of what the sandbox prints
        self.ci_state = ci.CIState(passed=["unit"])  # what GitHub says of the head's checks
        self.ci_states, self.ci_reads = [], 0
        self.files = ([], "")                        # what GitHub answers for the PR's file list
        self.agent = lambda sock: broker_ipc.request("review", verdict="REQUEST_CHANGES",
                                                     body=BODY, socket_path=sock)

    def ci_read(self, loop, head):
        """GitHub's answer for the head's checks; ``ci_states``, when set, is one per read."""
        self.ci_reads += 1
        return self.ci_states.pop(0) if self.ci_states else self.ci_state

    def gh_read(self, name):
        def read(loop, path="", method="GET", body=None, login=None, **kw):
            self.github.append((name, path, method, login))
            pr = {**self.s.pr, "title": "Fix the parser", "body": "It dropped a line.",
                  "changed_files": 0, "base": {**self.s.pr["base"], "sha": "b" * 40}}
            return (pr, None) if name == "fetch" else pr
        return read

    def run_sandbox(self, **kw):
        checkout = pathlib.Path(kw["checkout"])
        self.seen.update(
            files={p.relative_to(checkout).as_posix(): p.read_bytes()
                   for p in checkout.rglob("*") if p.is_file()},
            query=pathlib.Path(kw["query"]).read_text(),
            diff=(pathlib.Path(kw["review_dir"]) / "pr.diff").exists(),
            answer=self.agent(str(pathlib.Path(kw["broker_socket_dir"]) / "broker.sock")))
        self.scratch.append(checkout)
        return subprocess.CompletedProcess([], self.seen.get("exit", 0), "out", self.last_words)

    def review(self, call=None, **changes):
        """``try_turn.review`` behind the stand-ins; or ``call()``, for a caller of it (the command)."""
        api = ApiServer(location=f"{self.fx._codeload.base}/acme-widgets-{self.fx.head}.tar.gz")
        self.addCleanup(api.close)
        self.fx._codeload.body = self.fx.tarball
        real_temp = tempfile.TemporaryDirectory

        def temp(*args, **kw):
            made = real_temp(*args, **kw)
            self.scratch.append(pathlib.Path(made.name))
            return made
        kw = {"repo": REPO, "number": NUMBER, "settings": self.settings,
              "reviewer": self.reviewer, "timeout": 30, **changes}
        token = lambda loop, login=None: pathlib.Path(loop["tokens"][login]).read_text()  # noqa: E731
        with mock.patch.object(trusted_fetch.gh, "token", side_effect=token), \
                mock.patch.object(trusted_fetch.gh, "API", api.base), \
                mock.patch.object(trusted_fetch, "_TARBALL_REDIRECT", ("http", "127.0.0.1")), \
                mock.patch.object(trusted_fetch, "_request", side_effect=self.s.answer), \
                mock.patch.object(gh, "api", side_effect=self.gh_read("api")), \
                mock.patch.object(gh, "fetch", side_effect=self.gh_read("fetch")), \
                mock.patch.object(gh, "pr_files_read", side_effect=lambda *a, **k: self.files), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(ci, "read", side_effect=self.ci_read), \
                mock.patch.object(broker_ipc.broker, "authorize",
                                  side_effect=AssertionError("try never authorizes a write")), \
                mock.patch.object(broker_ipc, "RunBroker", wraps=broker_ipc.RunBroker) as loop_broker, \
                mock.patch.object(trusted_turn, "_safe_code_snapshot",
                                  side_effect=lambda src, dst: dst.mkdir()), \
                mock.patch.object(trusted_turn.deps, "prepare", return_value=[]), \
                mock.patch.object(trusted_turn.inference_proxy, "InferenceCapability", Inference), \
                mock.patch.object(try_turn.tempfile, "TemporaryDirectory", side_effect=temp), \
                mock.patch.object(contained, "run", side_effect=self.run_sandbox):
            try:
                if call is not None:
                    return call()
                return try_turn.review(kw.pop("token_file", self.s.token_file), **kw)
            finally:
                self.loop_brokers = loop_broker.call_count

    def test_it_returns_the_review_the_agent_submitted_for_the_staged_head(self):
        got = self.review()
        self.assertEqual((got.verdict, got.body), ("REQUEST_CHANGES", BODY))
        self.assertEqual((got.head, got.ref, got.base, got.author, got.fork, got.draft),
                         (self.fx.head, "work", "main", "mona", False, False))
        self.assertEqual((got.tokens_in, got.tokens_out), (1200, 340))
        self.assertEqual(self.seen["answer"], {"ok": True, "result": {"accepted": True}})
        self.assertEqual(self.seen["files"], {"hello.txt": self.fx.blob})
        self.assertTrue(self.seen["diff"])
        self.assertIn(self.fx.head, self.seen["query"])
        self.assertIn("Fix the parser", self.seen["query"])

    def test_the_loops_broker_is_never_built_and_github_is_only_read_with_the_one_token(self):
        self.review()
        self.assertEqual(self.loop_brokers, 0)
        self.assertTrue(self.github)
        for name, path, method, login in self.github:
            self.assertIn(login, (try_stage.READER, None), (name, path))
            self.assertTrue(method == "GET" or path == "/graphql", (name, path, method))
        self.assertEqual({login for _path, login in self.s.calls}, {try_stage.READER})

    def test_while_the_turn_runs_this_process_cannot_write_to_github_by_any_path(self):
        from diaktoros import selftest
        blocked = []

        def agent(sock):
            for method, body in (("POST", {"body": "x"}), ("PUT", None), ("DELETE", None),
                                 ("GET", {"body": "x"})):
                try:
                    gh.fetch({}, f"/repos/{REPO}/issues/{NUMBER}/comments", method, body, "x")
                except selftest.WriteBlocked:
                    blocked.append(method)
            return broker_ipc.request("review", verdict="APPROVE", body=FINE, socket_path=sock)
        self.agent = agent
        self.assertEqual(self.review().verdict, "APPROVE")
        self.assertEqual(blocked, ["POST", "PUT", "DELETE", "GET"])
        self.assertFalse([call for call in self.github if "/comments" in call[1]
                          and call[2] != "GET"])
        self.assertNotIn("guarded", getattr(gh.fetch, "__name__", ""), "and the guard is gone")

    def test_its_sockets_get_the_short_temp_directory_whatever_the_shell_has_set(self):
        deep = self.root / ("d" * 60)
        deep.mkdir()
        where = []
        self.agent = lambda sock: (where.append(tempfile.gettempdir()), broker_ipc.request(
            "review", verdict="APPROVE", body=FINE, socket_path=sock))[1]
        with mock.patch.object(tempfile, "tempdir", str(deep)):
            self.assertEqual(self.review().verdict, "APPROVE")
            self.assertEqual(tempfile.gettempdir(), str(deep), "put back afterwards")
        self.assertIn(where[0], ("/tmp", "/var/tmp", "/usr/tmp"))

    def test_a_change_the_host_could_not_show_whole_cannot_be_approved_through_the_turn(self):
        # The real pr_change decides it is partial, the real prompt says so, and the approval the
        # agent then tries is refused; its block is what comes back, with the reason.
        self.files = (None, "HTTP 404: Not Found")       # an answer, not an outage
        answers = []

        def agent(sock):
            answers.append(broker_ipc.request("review", verdict="APPROVE", body=FINE,
                                              socket_path=sock))
            return broker_ipc.request("review", verdict="REQUEST_CHANGES", body=BODY,
                                      socket_path=sock)
        self.agent = agent
        got = self.review()
        self.assertEqual(got.partial, "the PR's file list could not be read (HTTP 404: Not Found)")
        self.assertEqual(answers, [{"ok": False, "error":
                                    broker_ipc.PARTIAL_VIEW_REFUSAL.format(reason=got.partial)}])
        self.assertEqual((got.verdict, got.body), ("REQUEST_CHANGES", BODY))
        self.assertIn("could not read the PR's file list", self.seen["query"])

    def test_a_pull_request_that_cannot_be_read_just_now_fails_before_any_turn(self):
        self.files = (None, "HTTP 502: Bad Gateway")     # an outage: no partial view is invented
        with self.assertRaisesRegex(try_turn.TryFailed,
                                    "could not read the pull request: PR files unreadable"):
            self.review()
        self.assertNotIn("answer", self.seen)
        self.assertFalse([p for p in self.scratch if p.exists()])

    def test_a_change_shown_whole_can_be_approved_through_the_turn(self):
        self.agent = lambda sock: broker_ipc.request("review", verdict="APPROVE", body=FINE,
                                                     socket_path=sock)
        got = self.review()
        self.assertEqual((got.verdict, got.partial), ("APPROVE", ""))

    def test_the_heads_ci_is_said_once_after_the_read_and_before_anything_is_spent(self):
        self.ci_state = ci.CIState(passed=["unit"], failed=["Timeline protection"])
        said = []

        def before_turn(state):
            said.append((state, "answer" in self.seen, [p for p in self.scratch if p.exists()] != []))
        self.review(before_turn=before_turn)
        self.assertEqual(said, [(self.ci_state, False, True)])
        self.assertIn("answer", self.seen, "and the turn then ran")

    def test_what_is_said_is_the_state_the_prompt_was_written_from_whatever_ci_does_next(self):
        # #2906: a check finishing between two reads told the person "1 passed" while the
        # reviewer's prompt said "failed". There is one read now, and both come from it.
        failed, passed = ci.CIState(failed=["build"]), ci.CIState(passed=["build"])
        self.ci_states = [failed, passed, passed]
        said = []
        self.review(before_turn=said.append)
        self.assertEqual(said, [failed])
        self.assertIn('- **failed:** "build"', self.seen["query"])
        self.assertEqual(self.ci_reads, 1, "the head's CI is read once for the whole turn")
        self.assertEqual(self.ci_states, [passed, passed])

    def test_nothing_is_said_about_ci_for_a_pull_request_that_cannot_be_read(self):
        said = []
        self.files = (None, "HTTP 502: Bad Gateway")
        with self.assertRaises(try_turn.TryFailed):
            self.review(before_turn=said.append)
        self.s.pr["state"] = "closed"
        with self.assertRaises(FetchDenied):
            self.review(before_turn=said.append)
        self.assertEqual(said, [])

    def test_a_fork_draft_pull_request_on_another_base_is_reviewed_all_the_same(self):
        self.s.pr["head"]["repo"] = {"full_name": "mallory/widgets"}
        self.s.pr["draft"] = True
        self.s.pr["base"]["ref"] = "stable"
        got = self.review()
        self.assertEqual((got.verdict, got.fork, got.draft, got.base),
                         ("REQUEST_CHANGES", True, True, "stable"))

    def test_nothing_is_left_on_the_host_whether_it_works_or_not(self):
        self.review()
        self.assertTrue(self.scratch)
        self.assertFalse([p for p in self.scratch if p.exists()])
        self.scratch.clear()
        self.agent = lambda sock: None                       # the agent says nothing
        with self.assertRaises(try_turn.TryFailed):
            self.review()
        self.assertTrue(self.scratch)
        self.assertFalse([p for p in self.scratch if p.exists()])

    def test_the_token_reaches_neither_the_sandbox_nor_the_result(self):
        got = self.review()
        secret = self.s.token_file.read_text()
        self.assertNotIn(secret, self.seen["query"])
        self.assertNotIn(secret.encode(), b"".join(self.seen["files"].values()))
        self.assertNotIn(secret, repr(got))

    def test_a_turn_that_ends_without_a_review_fails_and_says_what_it_printed(self):
        for agent, exit_code, why in (
                (lambda sock: None, 0, "never called the broker"),
                (lambda sock: broker_ipc.request("review", verdict="COMMENT", body="x",
                                                 socket_path=sock), 0, "without a confirmed"),
                (lambda sock: None, 3, "exit status 3")):
            self.agent, self.seen = agent, {"exit": exit_code}
            with self.subTest(why), self.assertRaisesRegex(try_turn.TryFailed, why) as caught:
                self.review()
            self.assertEqual(caught.exception.output, "last words")

    def test_a_review_from_an_agent_that_then_crashed_is_not_passed_off_as_a_finished_turn(self):
        self.seen = {"exit": 3}                     # it submitted (the default agent), then died
        with self.assertRaisesRegex(try_turn.TryFailed, "exit status 3"):
            self.review()
        self.assertEqual(self.seen["answer"], {"ok": True, "result": {"accepted": True}})

    def test_a_clean_exit_with_nothing_recorded_is_a_failure_whatever_the_runner_says(self):
        # run_turn refuses that itself today; review() does not lean on it.
        with mock.patch.object(trusted_turn, "run_turn", return_value=0), \
                self.assertRaisesRegex(try_turn.TryFailed, "ended without a review"):
            self.review()

    def test_a_head_that_moves_between_the_prompt_and_the_checkout_is_refused(self):
        calls = []

        def stage(token_file, **kw):
            calls.append(kw)
            checkout = pathlib.Path(kw["sandbox_root"]) / "repo"
            checkout.mkdir(parents=True)
            return try_stage.Staged(checkout, "c" * 40, "work", "main", "mona", False, False, [])
        with mock.patch.object(try_stage, "stage", side_effect=stage), \
                self.assertRaisesRegex(FetchDenied, "stale PR head"):
            self.review()
        self.assertEqual(len(calls), 1)
        self.assertNotIn("answer", self.seen, "the sandbox never started")

    def test_a_pull_request_that_cannot_be_staged_is_refused_before_any_turn(self):
        self.s.pr["state"] = "closed"
        with self.assertRaisesRegex(FetchDenied, "PR unavailable or closed"):
            self.review()
        self.assertNotIn("answer", self.seen)

    def test_what_the_export_left_out_is_reported_and_told_to_the_reviewer(self):
        self.fx.tree = {**self.fx.tree, "tree": [
            *self.fx.tree["tree"],
            {"path": "link", "mode": "120000", "type": "blob", "sha": "d" * 40, "size": 3}]}
        got = self.review()
        self.assertEqual(got.not_exported, ["link"])
        self.assertIn('"link"', self.seen["query"])


class CINote(unittest.TestCase):
    """The line said before a turn is spent: the facts, and what a failed check does to the review."""

    def test_it_counts_each_kind_and_names_every_one_that_is_not_a_pass(self):
        for state, line in (
                (None, "CI at head: could not be read."),
                (ci.CIState(), "CI at head: no checks reported."),
                (ci.CIState(passed=["a", "b"]), "CI at head: 2 passed."),
                (ci.CIState(passed=["a"] * 19, failed=["Timeline protection"]),
                 "CI at head: 19 passed, 1 failed (Timeline protection). " + try_turn.FAILED_HEAD),
                (ci.CIState(failed=["a", "b", "c", "d", "e"], pending=["p"], cancelled=["x"],
                            missing=["m"]),
                 "CI at head: 5 failed (a, b, c, and 2 more), 1 cancelled (x), 1 still running (p), "
                 "1 required but not reported (m). " + try_turn.FAILED_HEAD),
                (ci.CIState(passed=["a"], pending=["n" * 200]),
                 "CI at head: 1 passed, 1 still running (" + "n" * 60 + ").")):
            self.assertEqual(try_turn.ci_note(state), line)

    def test_only_a_failed_check_is_said_to_block_the_review(self):
        # #2907: the prompt makes a failed check a blocking finding. A cancelled one is a re-run,
        # and one still running or not yet reported is only not a pass.
        for quiet in (ci.CIState(pending=["p"]), ci.CIState(cancelled=["c"]),
                      ci.CIState(missing=["m"]), ci.CIState(passed=["a"], pending=["p"],
                                                            cancelled=["c"], missing=["m"])):
            self.assertFalse(quiet.green)
            self.assertNotIn("block", try_turn.ci_note(quiet))
        self.assertTrue(try_turn.ci_note(ci.CIState(failed=["f"])).endswith(try_turn.FAILED_HEAD))
        self.assertIn("a failed check is a blocking finding", try_turn.FAILED_HEAD)

    def test_a_name_is_cleaned_whole_before_it_is_cut(self):
        secret = "k" * 61
        clean = lambda name: name.replace(secret, "[REDACTED]")      # noqa: E731
        note = try_turn.ci_note(ci.CIState(failed=[secret, "x" * 10 + secret]), clean=clean)
        self.assertIn("2 failed ([REDACTED], xxxxxxxxxx[REDACTED])", note)
        self.assertNotIn("kkkk", note)


class SampleOnlyWithoutWrites(unittest.TestCase):
    def test_run_turn_refuses_a_sample_that_is_not_no_write(self):
        sample = mock.Mock()
        with self.assertRaisesRegex(trusted_turn.TurnDenied, "a sample turn writes nothing"):
            trusted_turn._start_capabilities(
                mock.MagicMock(), {}, mock.Mock(role="reviewer"), native=False, steps=1,
                upstream="u", key="k", model="m", api_mode="chat_completions", credential=None,
                no_write=False, sandbox={}, sample=sample)
        sample.broker.assert_not_called()


if __name__ == "__main__":
    unittest.main()
