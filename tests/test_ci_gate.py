"""A reviewer cannot approve a head whose CI failed, and is told the CI state.

A reviewer approved a head whose tests had already failed (34 seconds before): it was never
shown CI, and nothing stopped the approval. ``ci.read`` reads the head's check runs and commit
statuses; the reviewer and fixer prompts carry them as host facts, and the broker refuses an
APPROVE while a check has failed or CI cannot be read — before the one write is spent, so the
seat's REQUEST_CHANGES in the same turn goes through. Offline: GitHub REST is mocked.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import ci, ci_tests, gh, gh_text  # noqa: E402
import _ci_green  # noqa: E402
import test_partial_view_no_approve as pv  # noqa: E402

HEAD = pv.HEAD
LOOP = {"repo": pv.REPO, "read_token": "read"}


def run(name, status="completed", conclusion="success", id=1):
    return {"id": id, "name": name, "status": status, "conclusion": conclusion}


class Fake:
    """Check runs and statuses for HEAD; ``None`` makes that read fail."""

    def __init__(self, runs=(), statuses=(), total=None, notes=None, status_pages=None):
        self.runs, self.statuses, self.total = runs, statuses, total
        self.status_pages = status_pages
        self.notes = notes or {}   # annotations by run id; a missing id is unreadable
        self.paths = []

    def __call__(self, loop, path, method="GET", body=None, login=None):
        self.paths.append((path, login))
        if "/annotations" in path:
            rid = int(path.split("/check-runs/")[1].split("/")[0])
            page = int(path.split("&page=")[1]) if "&page=" in path else 1
            if (rid, page) in self.notes:   # per-page annotations
                return self.notes[(rid, page)]
            return self.notes.get(rid) if page == 1 else None
        if "/check-runs" in path:
            if self.runs is None:
                return None
            return {"total_count": len(self.runs) if self.total is None else self.total,
                    "check_runs": list(self.runs)}
        if path.split("?")[0].endswith("/status"):
            if self.status_pages is not None:   # per-page replies; a missing page is unreadable
                return self.status_pages.get(int(path.split("&page=")[1]))
            return None if self.statuses is None else {"state": "x", "statuses": list(self.statuses)}
        raise AssertionError(path)


def read(**kwargs):
    fake = Fake(**kwargs)
    with mock.patch.object(gh, "api", side_effect=fake):
        return ci.read(LOOP, HEAD), fake


class Read(unittest.TestCase):
    def test_sorts_runs_and_statuses_and_reads_as_the_reader(self):
        state, fake = read(runs=[run("lint"), run("tests", conclusion="failure"),
                                 run("build", status="in_progress", conclusion=None),
                                 run("docs", conclusion="skipped")],
                           statuses=[{"context": "ci/legacy", "state": "error"},
                                     {"context": "deploy", "state": "pending"}])
        self.assertEqual(state.failed, ["tests", "ci/legacy"])
        self.assertEqual(state.pending, ["build", "deploy"])
        self.assertEqual(state.passed, ["docs", "lint"])
        self.assertFalse(state.green)
        self.assertTrue(all(login == "read" for _, login in fake.paths))
        self.assertIn(f"/repos/{pv.REPO}/commits/{HEAD}/check-runs?per_page=100&page=1",
                      [p for p, _ in fake.paths])

    def test_status_pages_are_all_read_and_a_failure_beyond_page_one_counts(self):
        ok = lambda n, k: [{"context": f"c{i}", "state": "success"} for i in range(n, n + k)]  # noqa: E731
        pages = {1: {"state": "failure", "total_count": 101, "statuses": ok(0, 100)},
                 2: {"state": "failure", "total_count": 101,
                     "statuses": [{"context": "late", "state": "failure"}]}}
        state, fake = read(status_pages=pages)
        self.assertEqual(state.failed, ["late"])
        self.assertFalse(state.green)
        self.assertTrue(any("/status?per_page=100&page=2" in p for p, _ in fake.paths))

    def test_a_partial_status_view_is_unreadable_not_green(self):
        ok = [{"context": f"c{i}", "state": "success"} for i in range(30)]
        # total_count says 31, only 30 in hand
        state, _ = read(status_pages={1: {"state": "failure", "total_count": 31, "statuses": ok}})
        self.assertIsNone(state)
        # an unreadable subsequent page
        full = [{"context": f"c{i}", "state": "success"} for i in range(100)]
        state, _ = read(status_pages={1: {"state": "success", "total_count": 101,
                                          "statuses": full}})
        self.assertIsNone(state)
        # combined failure with no failing context in hand
        state, _ = read(status_pages={1: {"state": "error", "total_count": 30, "statuses": ok}})
        self.assertIsNone(state)
        self.assertIn("could not read CI", ci.approval_refusal(state))

    def test_a_rerun_replaces_the_failure_it_reran(self):
        state, _ = read(runs=[run("tests", conclusion="failure", id=1), run("tests", id=2)])
        self.assertEqual((state.failed, state.passed), ([], ["tests"]))
        state, _ = read(runs=[run("tests", id=1), run("tests", conclusion="cancelled", id=2)])
        self.assertEqual((state.failed, state.cancelled), ([], ["tests"]))

    def test_cancelled_and_stale_are_their_own_state(self):
        """#363: GitHub cancelled them (no runner acquired); a re-run, not a fix."""
        state, _ = read(runs=[run("a", conclusion="cancelled"), run("b", conclusion="stale"),
                              run("c", conclusion="timed_out"), run("d")])
        self.assertEqual((state.cancelled, state.failed, state.passed), (["a", "b"], ["c"], ["d"]))
        self.assertFalse(state.green)
        self.assertFalse(ci.CIState(cancelled=["a"]).green)

    def test_a_runner_shutdown_failure_is_cancelled(self):
        """#399: GitHub reports a runner shutdown as `failure`; the annotations tell."""
        shut = [{"message": "The operation was canceled."},
                {"message": "Process completed with exit code 143."}]
        state, fake = read(runs=[run("a", conclusion="failure", id=1),
                                 run("b", conclusion="failure", id=2),
                                 run("c", conclusion="failure", id=3), run("d")],
                           notes={1: shut, 2: [{"message": "AssertionError: 1 != 2"}]})
        self.assertEqual((state.cancelled, state.failed, state.passed),
                         (["a"], ["b", "c"], ["d"]))   # real failure and unreadable stay failed
        self.assertTrue(any("/check-runs/1/annotations" in p for p, _ in fake.paths))
        self.assertFalse(state.green)
        state, _ = read(runs=[run("a", conclusion="failure", id=1)],
                        notes={1: [{"message": "The runner has received a shutdown signal"}]})
        self.assertEqual((state.cancelled, state.failed), (["a"], []))

    def test_a_shutdown_marker_on_a_later_annotation_page_is_found(self):
        full = [{"message": "lint warning"}] * 100
        state, fake = read(runs=[run("a", conclusion="failure", id=1)],
                           notes={(1, 1): full, (1, 2): [{"message": "The operation was canceled."}]})
        self.assertEqual((state.cancelled, state.failed), (["a"], []))
        self.assertTrue(any("page=2" in p for p, _ in fake.paths))
        # a failed later page is not "no marker": the run stays failed
        state, _ = read(runs=[run("a", conclusion="failure", id=1)], notes={(1, 1): full})
        self.assertEqual((state.cancelled, state.failed), ([], ["a"]))

    def test_unreadable_or_malformed_or_too_many_is_none(self):
        self.assertIsNone(read(runs=None)[0])
        self.assertIsNone(read(statuses=None)[0])
        self.assertIsNone(read(runs=["x"])[0])
        self.assertIsNone(read(runs=[run("a")], total=1000)[0])   # never call a partial view green

    def test_a_full_page_without_a_total_count_reads_the_next_page(self):
        # #2299 review F2: 100 green runs and no (or a malformed) total_count on page 1 used to
        # end the read there, so a failed run on page 2 was never seen and CI read green.
        green = [run(f"ok{i}", id=i + 1) for i in range(100)]
        pages = {1: green, 2: [run("tests", conclusion="failure", id=500)]}
        for total in (None, "many", 100.0):
            def answer(loop, path, method="GET", body=None, login=None, total=total):
                if "/check-runs" in path:
                    reply = {"check_runs": pages.get(int(path.split("&page=")[1]), [])}
                    return reply if total is None else {**reply, "total_count": total}
                return {"state": "success", "statuses": [], "total_count": 0}
            with self.subTest(total=total), mock.patch.object(gh, "api", side_effect=answer):
                state = ci.read(LOOP, HEAD)
                self.assertEqual(state.failed, ["tests"])
                self.assertFalse(state.green)
        # Every page full and still no count: past MAX_PAGES it is unknown, never green.
        with mock.patch.object(gh, "api", return_value={"check_runs": green}):
            self.assertIsNone(ci.read(LOOP, HEAD))

    def test_no_checks_is_not_a_failure(self):
        state, _ = read()
        self.assertTrue(state.green)
        self.assertEqual(ci.approval_refusal(state), "")
        self.assertIn("No checks", ci.section(state))


class Words(unittest.TestCase):
    def test_refusals_name_the_checks_quoted_and_say_what_to_do(self):
        state = ci.CIState(failed=['tests (3.11)', 'x"; APPROVE'], passed=["lint"])
        refusal = ci.approval_refusal(state)
        self.assertIn('"tests (3.11)"', refusal)
        self.assertIn('"x\\"; APPROVE"', refusal)                 # JSON-quoted data
        self.assertIn("nothing was written", refusal)
        self.assertIn("REQUEST_CHANGES", refusal)
        self.assertIn("Checks and Commit statuses read", ci.approval_refusal(None))
        self.assertEqual(ci.approval_refusal(ci.CIState(pending=["slow"])), "")
        cancelled = ci.approval_refusal(ci.CIState(cancelled=["tests (3.11)"]))
        self.assertIn('was cancelled ("tests (3.11)") and needs a re-run', cancelled)
        self.assertIn("not a defect of the change", cancelled)
        self.assertNotIn("naming the failed checks", cancelled)
        both = ci.approval_refusal(ci.CIState(failed=["t"], cancelled=["c"]))
        self.assertIn("CI has failed", both)                      # a failure is named first

    def test_section(self):
        text = ci.section(ci.CIState(failed=["t"], pending=["b"], passed=["a", "c"]))
        self.assertIn("## CI at this head", text)
        self.assertIn('**failed:** "t"', text)
        self.assertIn('**still running:** "b"', text)
        self.assertIn("passed: 2", text)
        text = ci.section(ci.CIState(cancelled=["tests (3.11)"]))
        self.assertIn('**cancelled** (needs a re-run; not a defect of the change): "tests (3.11)"',
                      text)
        self.assertNotIn("No checks", text)
        self.assertIn("refused until it can be read", ci.section(None))
        many = ci.section(ci.CIState(failed=[f"c{i}" for i in range(30)]))
        self.assertIn("and 10 more", many)


class Broker(pv.Broker):
    """The live broker, with the head's CI added to the partial-view test's GitHub fake."""

    runs = [run("tests")]

    def setUp(self):
        super().setUp()
        # The base wraps its fake in green CI; here the test decides the CI state itself.
        patch = mock.patch.object(gh, "api", side_effect=self.api)
        patch.start()
        self.addCleanup(patch.stop)
        files = mock.patch.object(gh, "pr_files_read", return_value=(
            [{"filename": "src/lib.rs", "patch": "@@ -1,2 +1,3 @@\n a\n+b\n c"}], ""))
        files.start()
        self.addCleanup(files.stop)

    def api(self, loop, path, method="GET", body=None, login=None):
        if _ci_green.closing_query(path, body):     # #2310: a read, not a review post
            return _ci_green.no_closing_issues()
        if "/check-runs" in path:
            return None if self.runs is None else {"total_count": len(self.runs),
                                                   "check_runs": self.runs}
        if path.split("?")[0].endswith("/status"):
            return {"state": "success", "statuses": []}
        return super().api(loop, path, method, body, login)

    def test_a_failed_check_refuses_approve_then_request_changes_goes_through(self):
        self.runs = [run("tests (3.11)", conclusion="failure"), run("lint")]
        sup, scope = self.ledgered("")
        server = self.start(scope, require_receipt=True)
        refused = self.send(server, "APPROVE")
        self.assertFalse(refused["ok"])
        self.assertIn('CI has failed at this head ("tests (3.11)")', refused["error"])
        self.assertEqual(self.posts, [])
        self.assertEqual(self.receipts(sup), [])
        self.assertFalse(server.completed)
        self.assertTrue(self.send(server, "REQUEST_CHANGES", "F1: src/lib.rs:1: tests (3.11) fails\nNot verified: nothing")["ok"])
        self.assertEqual([p["event"] for p in self.posts], ["REQUEST_CHANGES"])
        self.assertTrue(server.completed)

    def test_a_cancelled_check_refuses_approve_as_a_re_run(self):
        self.runs = [run("tests (3.11)", conclusion="cancelled"), run("lint")]
        sup, scope = self.ledgered("")
        server = self.start(scope, require_receipt=True)
        refused = self.send(server, "APPROVE")
        self.assertIn("needs a re-run", refused["error"])
        self.assertEqual(self.posts, [])
        self.assertFalse(server.completed)

    def test_unreadable_ci_refuses_approve(self):
        self.runs = None
        sup, scope = self.ledgered("")
        server = self.start(scope, require_receipt=True)
        refused = self.send(server, "APPROVE")
        self.assertIn("could not read CI", refused["error"])
        self.assertEqual(self.posts, [])

    def test_green_or_running_checks_approve(self):
        for runs in ([run("tests")], [run("tests", status="queued", conclusion=None)]):
            with self.subTest(runs=runs):
                self.runs, self.posts = runs, []
                sup, scope = self.ledgered("")
                server = self.start(scope, require_receipt=True)
                self.assertTrue(self.send(server, "APPROVE")["ok"])
                self.assertEqual([p["event"] for p in self.posts], ["APPROVE"])
                (self.root / "runs.sqlite").unlink()


class LongNamesTest(unittest.TestCase):
    """#565: names sharing their first 100 characters stay distinct keys."""

    def read(self, runs):
        with mock.patch.object(gh, "api", Fake(runs=runs)):
            return ci.read(LOOP, HEAD)

    def test_prefix_collision_keeps_both_runs(self):
        a, b = "x" * 100 + "-a", "x" * 100 + "-b"
        state = self.read([run(a, id=1), run(b, conclusion="failure", id=2)])
        self.assertEqual(state.passed, [a])
        self.assertEqual(state.failed, [b])
        view = ci.gating(state, [b])
        self.assertEqual(view.failed, [b])
        self.assertIn("APPROVE refused", ci.approval_refusal(view))

    def test_long_name_is_shortened_only_for_display(self):
        a = "y" * 150
        state = self.read([run(a, conclusion="failure")])
        self.assertEqual(state.failed, [a])
        self.assertNotIn(a, ci.approval_refusal(state))
        self.assertIn("y" * 100 + "...", ci.approval_refusal(state))




LOG_OK = ("test_components_with_sdk_query_fixtures (test_desktop.Surface) ... ok\n"
          "test_it_parses_as_an_es_module (test_desktop.Surface) ... ok\n"
          "test_needs_gpu (test_desktop.Surface) ... skipped 'no gpu'\n")
UNRUN = ("F1: src/lib.rs:1: {} has not been executed in this sandbox (Node is not installed)\n"
         "Not verified: nothing")


class CITestsBroker(pv.Broker):
    """#687: CI ran a test the reviewer's sandbox could not; the host-read lines count."""

    job_head = HEAD
    run_repo = pv.REPO
    job_status = "completed"
    job_run_id = 5

    def setUp(self):
        super().setUp()
        self.runs = [run("tests (3.14)", id=11)]
        self.loop["required_checks"] = ["tests (3.14)"]
        patch = mock.patch.object(gh, "api", side_effect=self.api)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(gh_text, "read_text", side_effect=lambda *a, **k: LOG_OK)
        patch.start()
        self.addCleanup(patch.stop)
        files = mock.patch.object(gh, "pr_files_read", return_value=(
            [{"filename": "src/lib.rs", "patch": "@@ -1,2 +1,3 @@\n a\n+b\n c"}], ""))
        files.start()
        self.addCleanup(files.stop)

    def api(self, loop, path, method="GET", body=None, login=None):
        if _ci_green.closing_query(path, body):     # #2310: a read, not a review post
            return _ci_green.no_closing_issues()
        if "/check-runs" in path:
            return {"total_count": len(self.runs), "check_runs": self.runs}
        if path.split("?")[0].endswith("/status"):
            return {"state": "success", "statuses": []}
        if path.endswith(("/actions/jobs/11", "/actions/jobs/12")):
            return {"head_sha": self.job_head, "run_id": self.job_run_id, "status": self.job_status}
        if path.endswith("/actions/runs/5"):
            return {"head_sha": self.job_head, "head_repository": {"full_name": self.run_repo}}
        return super().api(loop, path, method, body, login)

    def block(self, test):
        sup, scope = self.ledgered("")
        server = self.start(scope, require_receipt=True)
        return self.send(server, "REQUEST_CHANGES", UNRUN.format(test)), server

    def test_a_block_on_a_test_ci_ran_ok_at_the_head_is_refused(self):
        reply, server = self.block("test_it_parses_as_an_es_module")
        self.assertFalse(reply["ok"])
        self.assertIn("counts as executed", reply["error"])
        # #2865 review round 4: the pass it cites was read from log text, and it says so.
        self.assertIn("its job's log text says it passed", reply["error"])
        self.assertEqual(self.posts, [])
        self.assertFalse(server.completed)

    def test_a_test_ci_skipped_too_is_not_a_block_by_itself(self):
        reply, _ = self.block("test_needs_gpu")
        self.assertFalse(reply["ok"])
        self.assertIn("Not verified", reply["error"])

    def test_a_concrete_defect_mentioning_an_unavailable_resource_is_written(self):
        sup, scope = self.ledgered("")
        server = self.start(scope, require_receipt=True)
        body = ("F1: src/lib.rs:1: test_it_parses_as_an_es_module passes, but authorize returns "
                "True when the token is unavailable; an unauthenticated caller can publish.\n"
                "Not verified: nothing")
        reply = self.send(server, "REQUEST_CHANGES", body)
        self.assertTrue(reply["ok"], reply)
        self.assertEqual([p["event"] for p in self.posts], ["REQUEST_CHANGES"])

    def test_a_test_ci_did_not_list_still_blocks(self):
        reply, _ = self.block("test_unlisted")
        self.assertTrue(reply["ok"])
        self.assertEqual([p["event"] for p in self.posts], ["REQUEST_CHANGES"])

    def test_an_excerpt_from_a_different_head_is_ignored(self):
        self.job_head = "b" * 40
        reply, _ = self.block("test_it_parses_as_an_es_module")
        self.assertTrue(reply["ok"])

    def test_an_excerpt_from_a_fork_is_ignored(self):
        self.run_repo = "evil/widgets"
        reply, _ = self.block("test_it_parses_as_an_es_module")
        self.assertTrue(reply["ok"])

    def test_no_required_checks_reads_nothing(self):
        self.loop["required_checks"] = []
        reply, _ = self.block("test_it_parses_as_an_es_module")
        self.assertTrue(reply["ok"])

    def test_a_block_on_a_test_one_required_job_failed_is_written(self):
        # #1064: one passed required job's log shows the test failing (a retry-until-green step),
        # another shows it ok; the worst result stands, so the broker does not refuse the block.
        self.runs = [run("tests (3.11)", id=11), run("tests (3.14)", id=12)]
        self.loop["required_checks"] = ["tests (3.11)", "tests (3.14)"]
        failed = LOG_OK.replace("test_it_parses_as_an_es_module (test_desktop.Surface) ... ok",
                                "test_it_parses_as_an_es_module (test_desktop.Surface) ... FAIL")
        logs = {"/actions/jobs/11/logs": failed, "/actions/jobs/12/logs": LOG_OK}
        with mock.patch.object(gh_text, "read_text", side_effect=lambda loop, path, **k: next(
                text for end, text in logs.items() if path.endswith(end))):
            reply, _ = self.block("test_it_parses_as_an_es_module")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual([p["event"] for p in self.posts], ["REQUEST_CHANGES"])

    def log_reads(self):
        """Count the job-log reads of the prompt's read, then the broker's refusal check (#1805)."""
        with mock.patch.object(gh_text, "read_text", side_effect=lambda *a, **k: LOG_OK) as reads:
            required = ["tests (3.14)"]
            got = ci_tests.read(self.loop, ci.read(self.loop, HEAD), required, HEAD)
            reply, _ = self.block("test_it_parses_as_an_es_module")
        return got, reply, reads.call_count

    def test_a_completed_jobs_log_is_read_once_for_the_prompt_and_the_refusal(self):
        got, reply, reads = self.log_reads()
        self.assertEqual(got["test_desktop.Surface.test_it_parses_as_an_es_module"], "ok")
        self.assertFalse(reply["ok"])                 # the refusal still fires from the cache
        self.assertIn("counts as executed", reply["error"])
        self.assertEqual(reads, 1)

    def test_a_job_still_running_is_read_every_time(self):
        self.job_status = "in_progress"
        _, _, reads = self.log_reads()
        self.assertEqual(reads, 2)

    # What each parser that has shipped kept for one job's log, under the key it used. The log
    # is the #2866 case: test_b printed `skipped 'r'` and a rule, then failed, and test_p's
    # message holds banner text, so there are three banners where unittest counted two.
    HIDDEN_SKIP_LOG = (
        "test_b (m.C.test_b) ... skipped 'r'\n" + "=" * 70 + "\nFAIL\n"
        "test_d (m.C.test_d) ... ok\ntest_p (m.C.test_p) ... FAIL\n\n"
        + ("=" * 70 + "\nFAIL: test_b (m.C.test_b)\n" + "-" * 70 + "\nAssertionError: y\n\n")
        + ("=" * 70 + "\nFAIL: test_p (m.C.test_p)\n" + "-" * 70 + "\nAssertionError: held:\n\n")
        + ("=" * 70 + "\nFAIL: test_d (m.C.test_d)\n" + "-" * 70 + "\n\n")
        + "-" * 70 + "\nRan 3 tests in 0.001s\n\nFAILED (failures=2)\n")
    SHIPPED = {     # cache key suffix -> what that parser returned for HIDDEN_SKIP_LOG
        (): {"m.C.test_b": "skipped", "m.C.test_d": "ok", "m.C.test_p": "FAIL"},   # before #2863
        (2,): {"m.C.test_b": "skipped", "m.C.test_p": "FAIL"},              # #2863
    }

    def test_results_parsed_by_an_older_parser_are_not_reused(self):
        # A completed job's parsed results are kept for good (#1805), so every change to what
        # the parser returns needs a new key, or the old answer stands for that job for ever.
        # Each shipped parser's entry for this job is seeded with what it really returned; the
        # read must ignore them all, read the log once, and keep the corrected result. Put
        # PARSER back to any shipped value and this fails on that parser's false result
        # (#2869 review: with the bump to 3 left out, test_b came back skipped).
        from diaktoros import ci_cache
        state = ci.CIState(passed=["tests (3.14)"], ids={"tests (3.14)": 11})
        base = ("test-results", HEAD, 11, ci_tests.LOG_LIMIT)
        for suffix, kept in self.SHIPPED.items():
            ci_cache.save(self.loop, *base, *suffix, value={"tests": kept})
            self.assertEqual(ci_cache.load(self.loop, *base, *suffix), {"tests": kept},
                             "the old entry is there to be found")
        self.assertNotIn((ci_tests.PARSER,), self.SHIPPED,
                         "a parser that returns something new has a version no parser shipped with")
        reads = []
        with mock.patch.object(gh_text, "read_text",
                               side_effect=lambda *a, **k: reads.append(1) or self.HIDDEN_SKIP_LOG):
            first = ci_tests.read(self.loop, state, ["tests (3.14)"], HEAD)
            second = ci_tests.read(self.loop, state, ["tests (3.14)"], HEAD)
        self.assertEqual(first, {"m.C.test_p": "FAIL"}, "test_b is neither skipped nor ok")
        self.assertEqual((second, len(reads)), (first, 1), "read once, then kept under the new key")
        self.assertEqual(ci_cache.load(self.loop, *base, ci_tests.PARSER), {"tests": first})

    def test_an_empty_log_is_not_kept_for_the_next_read(self):
        logs = iter(["", LOG_OK])           # GitHub can publish a completed job's log late
        state = ci.CIState(passed=["tests (3.14)"], ids={"tests (3.14)": 11})
        with mock.patch.object(gh_text, "read_text", side_effect=lambda *a, **k: next(logs)):
            first = ci_tests.read(self.loop, state, ["tests (3.14)"], HEAD)
            second = ci_tests.read(self.loop, state, ["tests (3.14)"], HEAD)
        self.assertEqual(first, {})
        self.assertEqual(second["test_desktop.Surface.test_it_parses_as_an_es_module"], "ok")

    def test_a_job_with_no_valid_run_id_is_not_read(self):
        state = ci.CIState(passed=["tests (3.14)"], ids={"tests (3.14)": 11})
        for bad in (None, "5", True):
            self.job_run_id = bad
            with mock.patch.object(gh_text, "read_text", side_effect=lambda *a, **k: LOG_OK) as reads:
                got = ci_tests.read(self.loop, state, ["tests (3.14)"], HEAD)
            self.assertEqual(got, {}, bad)
            self.assertEqual(reads.call_count, 0, bad)

    def test_the_cache_does_not_carry_a_job_to_another_head(self):
        self.log_reads()                    # job 11 is cached for HEAD
        other = "b" * 40                    # the same job id, asked about a head it did not run at
        state = ci.CIState(passed=["tests (3.14)"], ids={"tests (3.14)": 11})
        self.assertEqual(ci_tests.read(self.loop, state, ["tests (3.14)"], other), {})


class CITestsUnit(unittest.TestCase):
    def test_a_result_after_the_tests_own_output_is_its_result(self):
        log = ("test_loud (m.C.test_loud) ... [diaktoros] queued\n"
               "more output\n"
               "ok\n"
               "test_quiet (m.C.test_quiet) ... FAIL\n"
               + "-" * 70 + "\n"
               "ok\n")                                    # after the summary: no test waiting
        self.assertEqual(ci_tests.parse(log), {"m.C.test_loud": "ok", "m.C.test_quiet": "FAIL"})

    def test_the_last_bare_result_before_the_next_test_is_unittests(self):
        log = ("test_fake_ok (m.C.test_fake_ok) ... \n"
               "ok\n"                                    # printed by the test
               "FAIL\n"                                  # unittest's
               "test_fake_fail (m.C.test_fake_fail) ... \n"
               "FAIL\n"                                  # printed by the test
               "ok\n"                                    # unittest's
               "test_inline (m.C.test_inline) ... FAIL\n" # printed inline by the test ...
               "ok\n"                                    # ... unittest's, last: it stands
               "\n" + "=" * 70 + "\n"
               "FAIL: test_fake_ok (m.C.test_fake_ok)\n"
               "ok\n")                                   # traceback text: not a result
        self.assertEqual(ci_tests.parse(log), {"m.C.test_fake_ok": "FAIL",
                                               "m.C.test_fake_fail": "ok",
                                               "m.C.test_inline": "ok"})

    def test_a_subtest_failure_counts_for_its_test_and_the_worst_result_wins(self):
        log = ("test_sub (m.C.test_sub) ... \n"
               "  test_sub (m.C.test_sub) (v=1) ... FAIL\n"
               "  test_sub (m.C.test_sub) (v=2) ... ERROR\n"
               "test_mixed (m.C.test_mixed) ... \n"
               "  test_mixed (m.C.test_mixed) (v=1) ... skipped 'x'\n"
               "test_mixed (m.C.test_mixed) ... ok\n"
               "test_one_line (m.C.test_one_line) (v=1) ... FAIL\n"
               "test_one_line (m.C.test_one_line) ... ok\n")
        self.assertEqual(ci_tests.parse(log), {"m.C.test_sub": "ERROR", "m.C.test_mixed": "ok",
                                               "m.C.test_one_line": "FAIL"})

    def test_a_test_with_a_docstring_is_read_from_the_two_lines_unittest_prints_for_it(self):
        # unittest -v prints a documented test's id on one line and "<docstring> ... <result>"
        # on the next. Neither line matched, so every documented test read as missing and a
        # change proof reported it missing on the head that added it (#2855 review, F5).
        # (No docstring here on purpose: an old parser must be able to see this test fail.)
        log = ("test_ok (m.C.test_ok)\n"
               "It works. ... ok\n"
               "2026-01-01T00:00:00Z test_stamped (m.C.test_stamped)\n"
               "2026-01-01T00:00:00Z #2841: with a `cargo` ahead ... FAIL\n"
               "test_skip (m.C.test_skip)\n"
               "Skips. ... skipped 'no bwrap'\n"
               "test_logs (m.C.test_logs)\n"
               "Prints first. ... noise ... ok\n"
               "FAIL\n"
               "test_says_ok_then_errors (m.C.test_says_ok_then_errors)\n"
               "Lies. ... ok\n"
               "ERROR\n"
               "test_sub (m.C.test_sub)\n"
               "Has subtests. ... \n"
               "  test_sub (m.C.test_sub) (i=2)\n"
               "Has subtests. ... FAIL\n"
               "test_plain (m.C.test_plain) ... ok\n")
        self.assertEqual(ci_tests.parse(log), {
            "m.C.test_ok": "ok", "m.C.test_stamped": "FAIL", "m.C.test_skip": "skipped",
            "m.C.test_logs": "FAIL", "m.C.test_says_ok_then_errors": "ERROR",
            "m.C.test_sub": "FAIL", "m.C.test_plain": "ok"})

    def test_an_id_alone_starts_a_test_only_where_unittest_could_have_written_it(self):
        # #2863 review, F2 (twice) and F4. A running test can print an id-like line, and a
        # ` ... ` line after it. While a test is waiting for its result those are its output:
        # the real test keeps its result and no other test appears. Once it has its result,
        # the next id alone is a documented test, as it must be for those to be read at all.
        log = ("test_real (m.C.test_real) ... \n"
               "test_other (m.C.test_other)\n"
               "progress ... ok\n"
               "FAIL\n"
               "test_documented (m.C.test_documented)\n"
               "Reads after a settled test. ... ok\n"
               "test_doc_prints (m.C.test_doc_prints)\n"
               "Documented, then prints an id. ... test_ghost (m.C.test_ghost)\n"
               "test_ghost2 (m.C.test_ghost2)\n"
               "more ... ok\n"
               "ERROR\n"
               "test_plain (m.C.test_plain) ... ok\n")
        self.assertEqual(ci_tests.parse(log), {
            "m.C.test_real": "FAIL", "m.C.test_documented": "ok",
            "m.C.test_doc_prints": "ERROR", "m.C.test_plain": "ok"})

    RULE, DASH = "=" * 70 + "\n", "-" * 70 + "\n"

    def test_unittests_summary_decides_what_the_lines_cannot(self):
        # #2863 review, rounds 2 and 3. The lines above the summary can be printed by a test.
        # Two things cannot: how many tests unittest says it ran, and its failure banners (the
        # last failures+errors of them before "Ran N", each after a rule). A run whose lines
        # start more tests than ran is not read line by line at all.
        banners = (self.RULE + "FAIL: test_a (m.C.test_a)\n" + self.DASH + "AssertionError: x\n\n"
                   + self.RULE + "ERROR: test_c (m.C.test_c) (i=2)\nDocumented.\n" + self.DASH
                   + "RuntimeError\n\n" + self.RULE + "ERROR: setUpClass (m.D)\n" + self.DASH)
        lines = ("test_a (m.C.test_a) ... ok\n"          # printed "ok", then failed
                 "test_b (m.C.test_b)\n"                 # printed by test_a: no such test
                 "progress ... ok\n"
                 "FAIL\n"
                 "test_c (m.C.test_c) ... ok\n\n")
        told = "Ran 2 tests in 0.001s\n\nFAILED (failures=1, errors=2)\n"
        self.assertEqual(ci_tests.parse(lines + banners + self.DASH + told),
                         {"m.C.test_a": "FAIL", "m.C.test_c": "ERROR"},
                         "three starts, two ran: only what unittest says failed is reported")
        message = ("test_p (m.C.test_p) ... FAIL\ntest_q (m.C.test_q) ... ok\n\n"
                   + self.RULE + "FAIL: test_p (m.C.test_p)\n" + self.DASH
                   + "AssertionError: the log held\n\n" + self.RULE + "FAIL: test_q (m.C.test_q)\n"
                   + self.DASH + "\n" + self.DASH + "Ran 2 tests in 0.1s\n\nFAILED (failures=1)\n")
        self.assertEqual(ci_tests.parse(message), {"m.C.test_p": "FAIL"},
                         "banner text inside a failing test's own message does not fail the "
                         "test it names; with two banners for one failure no pass is credited")
        self.assertEqual(ci_tests.parse(lines + banners),
                         {"m.C.test_a": "ok", "m.C.test_b": "FAIL", "m.C.test_c": "ok"},
                         "a log cut before its summary is read line by line, as it always was")
        ok_run = ("test_a (m.C.test_a) ... ok\n"
                  "test_b (m.C.test_b) ... " + self.RULE.strip() + "\n"
                  "FAIL: test_a (m.C.test_a)\n" + self.DASH + "ok\n\n" + self.DASH
                  + "Ran 2 tests in 0.001s\n\nOK\n")
        self.assertEqual(ci_tests.parse(ok_run), {"m.C.test_a": "ok", "m.C.test_b": "ok"},
                         "a banner a passing test printed is its output: unittest said OK")
        two = ("test_a (m.C.test_a) ... ok\n\n" + self.DASH + "Ran 1 test in 0.1s\n\nOK\n"
               "test_a (m.C.test_a) ... ok\ntest_z (m.C.test_z) ... ok\n\n" + self.DASH
               + "Ran 1 test in 0.1s\n\nOK (skipped=1)\n"
               "test_y (m.C.test_y) ... skipped 'x'\n")
        self.assertEqual(ci_tests.parse(two), {"m.C.test_a": "ok", "m.C.test_y": "skipped"},
                         "each run is checked on its own; one that does not add up taints no other")

    STAMP = "2026-01-01T00:00:00.1234567Z "

    def real_run(self, body: str) -> str:
        # What this interpreter's ``unittest -v`` prints for a generated module.
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_sample.py").write_text("import sys, unittest\n"
                                                   "class C(unittest.TestCase):\n" + body)
            ran = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-v", "-s",
                                  tmp, "-p", "test_sample.py"],
                                 capture_output=True, text=True, timeout=120)
        return ran.stdout + ran.stderr

    def test_a_stamped_log_reads_as_the_bare_one_with_output_and_subtests_together(self):
        # #2863 review, F1: the shapes were each tested alone. With a CI timestamp on every
        # line, a test that printed "ok" and then failed, and a failing subtest (documented or
        # not), read as ok: the stamp sits before a subtest line's indentation, and a bare
        # result word after printed output had no stamp handling.
        log = self.real_run(
            "    def test_print(self):\n"
            "        sys.stderr.write('ok\\n'); sys.stderr.flush(); self.fail('x')\n"
            "    def test_sub(self):\n"
            "        for i in (1, 2):\n            with self.subTest(i=i):\n"
            "                self.assertEqual(i, 1)\n"
            "    def test_doc_print(self):\n        \"\"\"Documented.\"\"\"\n"
            "        sys.stderr.write('ok\\n'); sys.stderr.flush(); self.fail('x')\n"
            "    def test_doc_sub(self):\n        \"\"\"Documented.\"\"\"\n"
            "        for i in (1, 2):\n            with self.subTest(i=i):\n"
            "                self.assertEqual(i, 1)\n"
            "    def test_fine(self):\n        \"\"\"Documented.\"\"\"\n")
        want = {"test_sample.C.test_print": "FAIL", "test_sample.C.test_sub": "FAIL",
                "test_sample.C.test_doc_print": "FAIL", "test_sample.C.test_doc_sub": "FAIL",
                "test_sample.C.test_fine": "ok"}
        self.assertEqual(ci_tests.parse(log), want)
        self.assertEqual(ci_tests.parse(self.stamped(log)), want,
                         "and the same with every line stamped")
        self.assertEqual(ci_tests.parse("FIZZ ok\ntest_a (m.C.test_a) ... \nBUZZ FAIL\n"), {},
                         "only a timestamp is taken off a line, not any word ending in Z")

    def stamped(self, log: str) -> str:
        return "".join(self.STAMP + line + "\n" for line in log.splitlines())

    def test_a_real_test_that_prints_an_id_like_line_keeps_its_own_result(self):
        # Round 1's report, and round 2's variant with a ` ... ` progress line right after it.
        for printed in ("\\ntest_other (m.C.test_other)\\n",
                        "\\ntest_other (m.C.test_other)\\nprogress ... ok\\n"):
            log = self.real_run(
                "    def test_real(self):\n"
                f"        sys.stderr.write('{printed}'); sys.stderr.flush()\n"
                "        self.fail('x')\n")
            for text in (log, self.stamped(log)):
                with self.subTest(printed=printed, stamped=text is not log):
                    self.assertEqual(ci_tests.parse(text), {"test_sample.C.test_real": "FAIL"})

    def test_a_docstring_that_looks_like_a_result_line_is_still_the_docstring(self):
        # #2863 review, F5: the line after a documented test's id is its docstring whatever it
        # looks like. Read as another test's result, the documented failure was lost.
        log = self.real_run(
            "    def test_doc(self):\n        \"\"\"test_other (m.C.test_other)\"\"\"\n"
            "        self.fail('x')\n"
            "    def test_doc_ok(self):\n        \"\"\"test_more (m.C.test_more) ... FAIL\"\"\"\n")
        for text in (log, self.stamped(log)):
            self.assertEqual(ci_tests.parse(text), {"test_sample.C.test_doc": "FAIL",
                                                    "test_sample.C.test_doc_ok": "ok"})

    def test_two_runs_that_print_the_same_bytes_are_told_apart_by_the_banners(self):
        # What cannot be decided from the lines above the summary, shown rather than claimed.
        # ``honest``: test_a passes; a documented test_b prints "ok" and fails. ``mimic``: a
        # lone test_a prints exactly what unittest printed for that, and fails. The two streams
        # are identical up to the summary, so no reading of those lines can be right for both.
        honest = self.real_run(
            "    def test_a(self):\n        pass\n"
            "    def test_b(self):\n        \"\"\"progress\"\"\"\n"
            "        sys.stderr.write('ok\\n'); sys.stderr.flush(); self.fail('x')\n")
        mimic = self.real_run(
            "    def test_a(self):\n"
            "        sys.stderr.write('ok\\ntest_b (test_sample.C.test_b)\\nprogress ... ok\\n')\n"
            "        sys.stderr.flush(); self.fail('x')\n")
        rule = "=" * 70
        self.assertEqual(honest.split(rule)[0], mimic.split(rule)[0], "the same bytes")
        self.assertEqual(ci_tests.parse(honest), {"test_sample.C.test_a": "ok",
                                                  "test_sample.C.test_b": "FAIL"})
        self.assertEqual(ci_tests.parse(mimic), {"test_sample.C.test_a": "FAIL"},
                         "one test ran and two were started: only unittest's banner is believed")
        self.assertEqual(ci_tests.parse(self.stamped(mimic)), {"test_sample.C.test_a": "FAIL"})

    def test_a_test_cannot_credit_an_invented_test_as_passing(self):
        # #2863 review, round 3, F2: a lone test printed "ok", a made-up documented test ending
        # "Doc ... ok", and the start of a third, then failed. The made-up test read as ok.
        log = self.real_run(
            "    def test_a(self):\n"
            "        sys.stderr.write('ok\\ntest_b (test_sample.C.test_b)\\nDoc ... ok\\n'\n"
            "                         'test_c (test_sample.C.test_c) ... ')\n"
            "        sys.stderr.flush(); self.fail('x')\n")
        for text in (log, self.stamped(log)):
            self.assertEqual(ci_tests.parse(text), {"test_sample.C.test_a": "FAIL"})

    def test_a_ran_line_with_no_status_after_it_is_a_tests_output(self):
        # #2863 review, round 4: a test printed "ok", a made-up documented test, "Ran 1 test in
        # 0.001s" and an ordinary line, then failed. The made-up run was closed on the word of
        # that line alone and its invented test kept as ok. unittest follows "Ran N" with its
        # status; a "Ran N" that is not followed by one closes nothing.
        log = self.real_run(
            "    def test_real(self):\n"
            "        sys.stderr.write('ok\\ntest_ghost (test_sample.C.test_ghost)\\nDoc ... ok\\n'\n"
            "                         'Ran 1 test in 0.001s\\nprogress\\n')\n"
            "        sys.stderr.flush(); self.fail('x')\n")
        for text in (log, self.stamped(log)):
            self.assertEqual(ci_tests.parse(text), {"test_sample.C.test_real": "FAIL"})
        fixed = ("test_a (m.C.test_a) ... \nRan 9 tests in 0.1s\n\nstill running\nok\n"
                 "test_b (m.C.test_b) ... ok\n\n" + self.DASH + "Ran 2 tests in 0.1s\n\nOK\n")
        self.assertEqual(ci_tests.parse(fixed), {"m.C.test_a": "ok", "m.C.test_b": "ok"},
                         "and the test that printed it keeps its own result")

    def test_more_ways_a_test_can_print_unittests_lines_real_runs(self):
        # Each is a real run. ``W`` writes to the stream unittest writes to.
        w = "        sys.stderr.write({!r}); sys.stderr.flush()\n".format
        mine, rule, dash = "test_sample.C.", "=" * 70, "-" * 70
        cases = {
            "a one-line made-up test, and the real one passes: nothing is credited":
                ("    def test_real(self):\n" + w(f"ok\ntest_g ({mine}test_g) ... ok\n"), {}),
            "a made-up summary whose count does not match what was started":
                ("    def test_first(self):\n        pass\n    def test_real(self):\n"
                 + w(f"ok\ntest_g ({mine}test_g) ... ok\n\nRan 1 test in 0.001s\n\nOK\n")
                 + "        self.fail('x')\n", {mine + "test_real": "FAIL"}),
            "a status line with no Ran before it":
                ("    def test_real(self):\n" + w("ok\n\nOK\n") + "        self.fail('x')\n",
                 {mine + "test_real": "FAIL"}),
            "a passing test prints a banner while another test really fails":
                ("    def test_a(self):\n        self.fail('x')\n    def test_b(self):\n"
                 + w(f"\n{rule}\nFAIL: test_c ({mine}test_c)\n")
                 + "    def test_c(self):\n        pass\n",
                 {mine + "test_a": "FAIL"}),      # test_c is not failed; no pass is credited
            "a failing test's own message holds a banner for a test that passed":
                ("    def test_p(self):\n"
                 f"        self.fail('held:\\n\\n{rule}\\nFAIL: test_q ({mine}test_q)\\n{dash}\\n')\n"
                 "    def test_q(self):\n        pass\n",
                 {mine + "test_p": "FAIL"}),      # test_q is not failed; no pass is credited
        }
        for what, (body, want) in cases.items():
            log = self.real_run(body)
            for text in (log, self.stamped(log)):
                with self.subTest(what=what, stamped=text is not log):
                    self.assertEqual(ci_tests.parse(text), want)

    def test_a_failure_hidden_behind_a_printed_result_and_rule_is_still_a_failure(self):
        # #2863 review, round 5, F7: test_a fails; a documented test_b prints "ok" and a rule of
        # "=", then fails. The rule ended test_b on its printed "ok", and because one failure
        # was already shown the banners were not consulted. unittest wrote two banners and
        # counted two failures, so both are its own, and a test named in one failed.
        rule = "=" * 70
        log = self.real_run(
            "    def test_a(self):\n        self.fail('x')\n"
            "    def test_b(self):\n        \"\"\"Documented.\"\"\"\n"
            f"        sys.stderr.write('ok\\n{rule}\\n'); sys.stderr.flush(); self.fail('y')\n"
            "    def test_c(self):\n"
            f"        sys.stderr.write('ok\\n{rule}\\n'); sys.stderr.flush()\n"
            "        raise RuntimeError('z')\n"
            "    def test_d(self):\n        pass\n")
        want = {"test_sample.C.test_a": "FAIL", "test_sample.C.test_b": "FAIL",
                "test_sample.C.test_c": "ERROR", "test_sample.C.test_d": "ok"}
        for text in (log, self.stamped(log)):
            self.assertEqual(ci_tests.parse(text), want)
        # And not by believing banner text: the same hidden failure beside a failing test whose
        # message holds a banner for test_d. Four banners where unittest counted three, so none
        # is believed, and test_d, which passed, is not failed by it.
        dash = "-" * 70
        mixed = self.real_run(
            "    def test_b(self):\n        \"\"\"Documented.\"\"\"\n"
            f"        sys.stderr.write('ok\\n{rule}\\n'); sys.stderr.flush(); self.fail('y')\n"
            "    def test_d(self):\n        pass\n"
            "    def test_p(self):\n"
            f"        self.fail('held:\\n\\n{rule}\\nFAIL: test_d (test_sample.C.test_d)\\n{dash}\\n')\n")
        # Round 6: I had left the hidden test_b unasserted here, and it read ok. unittest
        # counted two failures and the lines show one, so some test that reads ok failed. Which
        # one cannot be told, so no test in the run is credited as ok: test_b is never ok, and
        # test_d, which did pass, is not reported at all rather than reported on a guess.
        for text in (mixed, self.stamped(mixed)):
            got = ci_tests.parse(text)
            self.assertEqual(got, {"test_sample.C.test_p": "FAIL"})
            self.assertNotEqual(got.get("test_sample.C.test_b"), "ok")
        fixed = ("test_s (m.C.test_s) ... skipped 'x'\ntest_b (m.C.test_b) ... ok\n"
                 "test_p (m.C.test_p) ... FAIL\n  test_u (m.C.test_u) (i=1) ... FAIL\n"
                 "  test_u (m.C.test_u) (i=2) ... FAIL\n\n"
                 + (self.RULE + "FAIL: x\n" + self.DASH) * 5 + self.DASH
                 + "Ran 4 tests in 0.1s\n\nFAILED (failures=%d, skipped=1)\n")
        for counted in (3, 4):
            self.assertEqual(ci_tests.parse(fixed % counted),
                             {"m.C.test_p": "FAIL", "m.C.test_u": "FAIL"},
                             "five banners where unittest counted fewer: no ok and no skip is "
                             "kept, however many failures the lines themselves show")
        self.assertEqual(ci_tests.parse(fixed % 5)["m.C.test_b"], "ok",
                         "five banners and five counted: they are unittest's, and none names it")

    def test_a_failure_hidden_behind_a_printed_skip_is_not_reported_as_a_skip(self):
        # #2866: the no-passes branch kept skips. A test that prints `skipped 'reason'` and a
        # rule, then fails, read as skipped when another test's message made the banners
        # unusable. A skip is "did not fail" to a change proof and to flake detection.
        rule, dash, mine = "=" * 70, "-" * 70, "test_sample.C."
        for doc in ("", "        \"\"\"Documented.\"\"\"\n"):
            log = self.real_run(
                "    def test_b(self):\n" + doc +
                f"        sys.stderr.write(\"skipped 'reason'\\n{rule}\\n\"); sys.stderr.flush()\n"
                "        self.fail('y')\n"
                "    def test_d(self):\n        pass\n"
                "    def test_p(self):\n"
                f"        self.fail('held:\\n\\n{rule}\\nFAIL: test_d ({mine}test_d)\\n{dash}\\n')\n"
                "    def test_s(self):\n        self.skipTest('really skipped')\n")
            for text in (log, self.stamped(log)):
                with self.subTest(documented=bool(doc), stamped=text is not log):
                    got = ci_tests.parse(text)
                    self.assertEqual(got, {mine + "test_p": "FAIL"})
                    self.assertNotIn(got.get(mine + "test_b"), ("ok", "skipped"))
        honest = self.real_run(
            "    def test_a(self):\n        self.fail('x')\n"
            "    def test_s(self):\n        self.skipTest('really skipped')\n")
        self.assertEqual(ci_tests.parse(honest), {mine + "test_a": "FAIL", mine + "test_s": "skipped"},
                         "a run whose banners are unittest's own keeps its skips")

    def test_lines_a_test_prints_cannot_account_for_a_hidden_failure(self):
        # #2863 review, round 7. The round-6 rule compared unittest's failure count with the
        # failures the lines show, and a test printed subtest-shaped FAIL lines to be counted.
        # Nothing a test can print decides it now: with banners that cannot be trusted and a
        # status that says something failed, no test is credited as ok.
        rule, dash, mine = "=" * 70, "-" * 70, "test_sample.C."
        log = self.real_run(
            "    def test_b(self):\n        \"\"\"Documented.\"\"\"\n"
            f"        sys.stderr.write('ok\\n{rule}\\n'); sys.stderr.flush(); self.fail('y')\n"
            "    def test_d(self):\n        pass\n"
            "    def test_p(self):\n"
            f"        sys.stderr.write('\\n  test_p ({mine}test_p) (i=1) ... FAIL\\n'\n"
            f"                         '  test_p ({mine}test_p) (i=2) ... FAIL\\n')\n"
            "        sys.stderr.flush()\n"
            f"        self.fail('held:\\n\\n{rule}\\nFAIL: test_d ({mine}test_d)\\n{dash}\\n')\n")
        for text in (log, self.stamped(log)):
            got = ci_tests.parse(text)
            self.assertEqual(got, {mine + "test_p": "FAIL"})
            self.assertNotEqual(got.get(mine + "test_b"), "ok")

    def test_a_banner_a_passing_test_prints_is_not_unittests(self):
        # #2863 review, round 3, F6: test_a passes; test_b passes and writes a failure banner
        # for test_a, with and without the rule above it. unittest says OK, so nothing failed.
        for rule in ("", "=" * 70 + "\\n"):
            log = self.real_run(
                "    def test_a(self):\n        pass\n"
                "    def test_b(self):\n"
                f"        sys.stderr.write('\\n{rule}FAIL: test_a (test_sample.C.test_a)\\n')\n"
                "        sys.stderr.flush()\n")
            for text in (log, self.stamped(log)):
                with self.subTest(rule=bool(rule), stamped=text is not log):
                    self.assertEqual(ci_tests.parse(text), {"test_sample.C.test_a": "ok",
                                                            "test_sample.C.test_b": "ok"})

    def test_what_this_pythons_unittest_prints_for_documented_tests_is_read(self):
        # The same, from a real run: the format is unittest's, so ask unittest.
        import subprocess
        import tempfile
        source = ("import unittest\n"
                  "class C(unittest.TestCase):\n"
                  "    def test_ok(self):\n        \"\"\"Documented.\n\n        More.\"\"\"\n"
                  "    def test_fail(self):\n        \"\"\"Documented.\"\"\"\n        self.fail('x')\n"
                  "    def test_skip(self):\n        \"\"\"Documented.\"\"\"\n        self.skipTest('y')\n"
                  "    def test_sub(self):\n        \"\"\"Documented.\"\"\"\n"
                  "        for i in (1, 2):\n            with self.subTest(i=i):\n"
                  "                self.assertEqual(i, 1)\n"
                  "    def test_plain(self):\n        pass\n")
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "test_documented.py").write_text(source)
            ran = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-v", "-s",
                                  tmp, "-p", "test_documented.py"],
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(ci_tests.parse(ran.stdout + ran.stderr), {
            "test_documented.C.test_ok": "ok", "test_documented.C.test_fail": "FAIL",
            "test_documented.C.test_skip": "skipped", "test_documented.C.test_sub": "FAIL",
            "test_documented.C.test_plain": "ok"})

    def test_parse_and_section(self):
        got = ci_tests.parse("\x1b[0m2026-01-01T00:00:00Z " + LOG_OK)
        self.assertEqual(got["test_desktop.Surface.test_it_parses_as_an_es_module"], "ok")
        self.assertEqual(got["test_desktop.Surface.test_needs_gpu"], "skipped")
        text = ci_tests.section(got)
        self.assertIn("test_it_parses_as_an_es_module", text)
        self.assertIn("skipped in CI (1): test_desktop.Surface.test_needs_gpu", text)
        self.assertEqual(ci_tests.section({}), "")

    def test_refusal_needs_a_verification_only_claim(self):
        r = {"test_x": "ok"}
        for text in ("test_x could not run it here", "test_x was not run in this sandbox",
                     "test_x has not been executed locally (Node is not installed)"):
            self.assertTrue(ci_tests.refusal(r, "REQUEST_CHANGES", "F1: a.py:1: " + text), text)
        for text in ("test_x passes but the token is unavailable",
                     "test_x ok; lib is not installed by setup",
                     "test_x passes, yet authorize cannot run without a token",
                     "test_x passes, but authorize cannot run without a token here",
                     "test_x ok; publish cannot run when the cache is down here"):
            self.assertEqual(ci_tests.refusal(r, "REQUEST_CHANGES", "F1: a.py:1: " + text), "", text)
        shown = "F1: a.py:1: leak\n```\nF2: test_x could not run it here\n```\n"    # output (#3402 F5)
        self.assertEqual(ci_tests.refusal(r, "REQUEST_CHANGES", shown), "")

    DUP = ("test_auth (a.Security.test_auth) ... skipped no token\n"
           "test_auth (b.UI.test_auth) ... ok\n")

    def test_same_method_name_in_two_classes_stays_distinct_in_either_order(self):
        want = {"a.Security.test_auth": "skipped", "b.UI.test_auth": "ok"}
        self.assertEqual(ci_tests.parse(self.DUP), want)
        self.assertEqual(ci_tests.parse("".join(reversed(self.DUP.splitlines(True)))), want)

    def test_every_sharded_required_job_is_read_and_their_run_once(self):
        # #850: the unit suite runs as 3 shards per Python, so the loop requires 12 checks; a test
        # that ran only in the last shard must still count, and the shared run is read once.
        names = [f"unit (3.{v}, {s}/3)" for v in (11, 14) for s in (1, 2, 3)]
        names += ["tests (3.11)", "tests (3.14)", "installed-mode", "verticals",
                  "plugin-guard (pinned)", "plugin-validate"]
        ids = {name: 100 + i for i, name in enumerate(names)}
        calls = []

        def api(loop, path, method="GET", body=None, login=None):
            calls.append(path)
            if "/actions/jobs/" in path:
                return {"head_sha": HEAD, "run_id": 7}
            if path.endswith("/actions/runs/7"):
                return {"head_sha": HEAD, "head_repository": {"full_name": pv.REPO}}
            raise AssertionError(path)

        def log(loop, path, login=None, limit=None):
            job = int(path.split("/actions/jobs/")[1].split("/")[0])
            return f"test_j{job} (test_m.C.test_j{job}) ... ok\n"

        state = ci.CIState(passed=list(names), ids=ids)
        with mock.patch.object(gh, "api", side_effect=api), \
             mock.patch.object(gh_text, "read_text", side_effect=log):
            got = ci_tests.read(LOOP, state, names, HEAD)
        self.assertEqual(set(got), {f"test_m.C.test_j{i}" for i in ids.values()})
        self.assertEqual(sum(p.endswith("/actions/runs/7") for p in calls), 1)

    def read_jobs(self, logs):
        """``ci_tests.read`` over passed required jobs 100, 101, ... whose logs are ``logs``."""
        names = [f"unit ({i})" for i in range(len(logs))]
        ids = {name: 100 + i for i, name in enumerate(names)}

        def api(loop, path, method="GET", body=None, login=None):
            if "/actions/jobs/" in path:
                return {"head_sha": HEAD, "run_id": 7}
            if path.endswith("/actions/runs/7"):
                return {"head_sha": HEAD, "head_repository": {"full_name": pv.REPO}}
            raise AssertionError(path)

        def log(loop, path, login=None, limit=None):
            return logs[int(path.split("/actions/jobs/")[1].split("/")[0]) - 100]

        state = ci.CIState(passed=list(names), ids=ids)
        with mock.patch.object(gh, "api", side_effect=api), \
             mock.patch.object(gh_text, "read_text", side_effect=log):
            return ci_tests.read(LOOP, state, names, HEAD)

    def test_a_failure_in_one_required_job_is_not_erased_by_anothers_ok(self):
        # #1064: across jobs the worst result stands, as within one log, in either order; an
        # ok still beats a skip, and the refusal no longer fires for the failed test.
        fail = "test_x (m.C.test_x) ... FAIL\ntest_s (m.C.test_s) ... skipped 'x'\n"
        ok = "test_x (m.C.test_x) ... ok\ntest_s (m.C.test_s) ... ok\n"
        for logs in ([fail, ok], [ok, fail]):
            got = self.read_jobs(logs)
            self.assertEqual(got, {"m.C.test_x": "FAIL", "m.C.test_s": "ok"}, logs)
            self.assertEqual(ci_tests.refusal(
                got, "REQUEST_CHANGES", "F1: x.py:1: m.C.test_x was not run in this sandbox"), "")

    def test_refusal_ignores_an_ambiguous_short_name(self):
        res = ci_tests.parse(self.DUP)
        self.assertEqual(ci_tests.refusal(
            res, "REQUEST_CHANGES", "F1: x.py:1: test_auth was not run in this sandbox"), "")
        self.assertIn("b.UI.test_auth", ci_tests.refusal(
            res, "REQUEST_CHANGES", "F1: x.py:1: b.UI.test_auth was not run in this sandbox"))
        self.assertIn("skipped too", ci_tests.refusal(
            res, "REQUEST_CHANGES", "F1: x.py:1: a.Security.test_auth was not run here"))


if __name__ == "__main__":
    unittest.main()
