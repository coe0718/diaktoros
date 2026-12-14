"""#670: a required check on a PR that failed before any test ran is infrastructure, not the PR.

Classified by the job's steps from the jobs API, never its log: no CI-fix turn, the failed jobs
re-run once per head as a maintainer (``pr_infra_rerun``, on by default), a repeat setup failure
held for a person, a test-step failure still the fixer's, one notice per (head, job), and the
hold's words in the worker's held line and ``explain``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_main_check import FakeState  # noqa: E402
from diaktoros import ci, ci_fix, ci_infra, explain_red_ci, gh, gh_text, observer  # noqa: E402
from diaktoros.run_supervisor import turn_holds  # noqa: E402

HEAD = "h" * 40
TESTS, LINT = "tests", "lint"
SETUP = [("Set up job", "success"), ("Run actions/checkout@v7", "success"),
         ("Run actions/setup-python@v7", "success")]
APT_LOG = "E: Failed to fetch http://azure.archive.ubuntu.com/ubuntu/pool/main/b/bubblewrap\n"
TEST_LOG = "FAIL: test_probe (tests.test_probe.Probe)\nAssertionError: no\n"


def job(steps, *, run=900, head=HEAD, conclusion="failure", runner="GitHub Actions 7"):
    return {"head_sha": head, "run_id": run, "status": "completed", "conclusion": conclusion,
            "runner_name": runner,
            "steps": [{"name": n, "conclusion": c, "number": i + 1}
                      for i, (n, c) in enumerate(steps)]}


INSTALL = job(SETUP + [("Install bubblewrap", "failure"), ("Loop tests", "skipped"),
                       ("Post Run actions/checkout@v7", "success")])
IN_TEST = job(SETUP + [("Install bubblewrap", "success"), ("Loop tests", "failure")])


def red(ids):
    names = list(ids)
    return ci.CIState(failed=names, ids=dict(ids),
                      urls={n: f"https://github.com/acme/widgets/actions/runs/1/job/{i}"
                            for n, i in ids.items()})


class Classify(unittest.TestCase):
    def test_a_setup_step_before_any_test_step_is_infrastructure(self):
        self.assertEqual(ci_infra.setup_failure(INSTALL), "Install bubblewrap")
        unnamed = job([("Set up job", "success"), ("Run actions/checkout@v7", "failure")])
        self.assertEqual(ci_infra.setup_failure(unnamed), "Run actions/checkout@v7")
        timed_out = job(SETUP + [("Install Playwright and headless Chromium", "cancelled")],
                        conclusion="timed_out")
        self.assertEqual(ci_infra.setup_failure(timed_out),
                         "Install Playwright and headless Chromium")

    def test_a_job_that_never_got_a_runner_is_infrastructure(self):
        self.assertEqual(ci_infra.setup_failure(job([], runner="")), ci_infra.NO_RUNNER)
        self.assertEqual(ci_infra.setup_failure(job([], conclusion="startup_failure")),
                         ci_infra.NO_RUNNER)
        self.assertIsNone(ci_infra.setup_failure(job([])))     # a runner, and no steps read

    def test_a_test_step_failure_is_never_infrastructure(self):
        self.assertIsNone(ci_infra.setup_failure(IN_TEST))
        # A setup step after a test step ran is the PR's too.
        late = job(SETUP + [("Compile every file", "success"), ("Install extras", "failure")])
        self.assertIsNone(ci_infra.setup_failure(late))
        # A post step that failed after the tests ran.
        post = job(SETUP + [("Loop tests", "success"), ("Post Run actions/checkout@v7", "failure")])
        self.assertIsNone(ci_infra.setup_failure(post))
        for other in ({**INSTALL, "status": "in_progress"}, {**INSTALL, "conclusion": "success"},
                      None, "x"):
            self.assertIsNone(ci_infra.setup_failure(other))

    def classify(self, jobs, state, logs):
        runs = {900: {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"}}}

        def api(_loop, path, **_kw):
            tail = int(path.rsplit("/", 1)[1])
            return jobs.get(tail) if "/jobs/" in path else runs.get(tail)
        read = mock.Mock(side_effect=lambda _l, path, **_kw: logs.get(int(path.split("/")[-2])))
        with mock.patch.object(gh, "api", side_effect=api), \
                mock.patch.object(gh_text, "read_text", read):
            found = ci_infra.classify(LOOP, HEAD, state, list(state.failed))
        self.assertFalse(read.called)                    # the step, never the log text
        return found

    def test_classified_by_step_not_by_misleading_log_text(self):
        # The log of a test-step failure that reads like an apt outage is still the PR's,
        # and a setup failure whose log names a failing test is still infrastructure.
        self.assertIsNone(self.classify({55: IN_TEST}, red({TESTS: 55}), {55: APT_LOG}))
        found = self.classify({55: INSTALL}, red({TESTS: 55}), {55: TEST_LOG})
        self.assertEqual(found, {TESTS: {"job": 55, "run": 900, "step": "Install bubblewrap"}})

    def test_every_failed_check_must_be_infrastructure(self):
        state = red({TESTS: 55, LINT: 56})
        self.assertIsNone(self.classify({55: INSTALL, 56: IN_TEST}, state, {}))
        self.assertEqual(set(self.classify({55: INSTALL, 56: INSTALL}, state, {})), {TESTS, LINT})
        # Not an Actions job, a job at another head, or one unreadable: not infrastructure.
        self.assertIsNone(self.classify({}, ci.CIState(failed=[TESTS], ids={}), {}))
        self.assertIsNone(self.classify({55: {**INSTALL, "head_sha": "o" * 40}}, red({TESTS: 55}),
                                        {}))
        self.assertIsNone(self.classify({}, red({TESTS: 55}), {}))


LOOP = {"id": "w", "repo": "acme/widgets", "base": "main", "cap": 3, "read_token": "reader",
        "fixers": ["fix-bot"], "reviewers": ["review-bot"], "review_only": [],
        "fix_ci": True, "unattended_fixer_push": True, "required_checks": [TESTS, LINT],
        "triage": {"maintainers": ["Boss"]},
        "tokens": {"fix-bot": "/t/fix", "boss": "/t/boss", "reader": "/t/read"},
        "seats": {"fixer": {"login": "fix-bot"}, "reviewer": {"login": "review-bot"}}}
PR = {"number": 7, "user": {"login": "fix-bot"}, "base": {"ref": "main"},
      "head": {"sha": HEAD}, "draft": False}


class Sweep(unittest.TestCase):
    """``ci_fix.sweep`` with GitHub mocked, through the real observer ledger."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.st = FakeState(tmp.name)
        self.st.observations = Path(tmp.name) / "observations.json"
        self.loop = {**LOOP, "state_dir": tmp.name}
        self.jobs, self.posts, self.sent, self.queued = {}, [], [], []

    def sweep(self, state, refused="", pr=PR, **extra):
        runs = {900: {"head_sha": pr["head"]["sha"],
                      "head_repository": {"full_name": "acme/widgets"}}}

        def api(_loop, path, method="GET", login=None, **_kw):
            if method == "POST":
                self.posts.append((path, login))
                return None
            tail = int(path.rsplit("/", 1)[1])
            found = self.jobs.get(tail) if "/jobs/" in path else runs.get(tail)
            return {**found, "head_sha": pr["head"]["sha"]} if found else None
        with mock.patch.object(gh, "api", side_effect=api), \
                mock.patch.object(gh, "last_error", return_value=refused), \
                mock.patch.object(ci, "read", return_value=state), \
                mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=None), \
                mock.patch.multiple(observer, configured=mock.Mock(return_value=""),
                                    subscribes=mock.Mock(return_value=True),
                                    verified_turn=lambda loop, st, n, h, claim: claim,
                                    _deliver=lambda *a, **kw: self.sent.append(a[3]) or True), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: self.queued.append(a) or "enqueued"):
            ci_fix.sweep({**self.loop, **extra}, self.st, [pr])

    def test_infrastructure_red_is_rerun_once_per_head_with_no_ci_fix_turn(self):
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.assertEqual(self.queued, [])                         # no CI-fix turn
        self.assertEqual(self.posts, [("/repos/acme/widgets/actions/runs/900/rerun-failed-jobs",
                                       "boss")])
        self.assertEqual(len(self.sent), 1, self.sent)
        self.assertIn("failed in setup step 'Install bubblewrap' before any test ran", self.sent[0])
        self.assertIn("re-ran the failed job(s) once as boss", self.sent[0])
        # The same failed job read again: no second re-run, and the notice is not sent again.
        self.sweep(red({TESTS: 55}))
        self.assertEqual((len(self.posts), len(self.sent), self.queued), (1, 1, []))

    def test_one_notice_per_failed_job(self):
        self.jobs = {55: INSTALL, 56: INSTALL}
        self.sweep(red({TESTS: 55, LINT: 56}))
        self.assertEqual(len(self.posts), 1)                      # one workflow run, one POST
        self.assertEqual(len(self.sent), 2, self.sent)
        self.sweep(red({TESTS: 55, LINT: 56}))
        self.assertEqual(len(self.sent), 2)

    def test_a_repeat_setup_failure_after_the_rerun_waits_for_a_person(self):
        self.jobs = {55: INSTALL, 57: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 57}))                              # the re-run's own job
        self.assertEqual((len(self.posts), self.queued), (1, []))
        self.assertEqual(len(self.sent), 2, self.sent)
        self.assertIn("you: it failed in setup again after the host re-ran it", self.sent[1])

    def test_a_test_step_failure_after_the_rerun_goes_to_the_fixer(self):
        self.jobs = {55: INSTALL, 57: IN_TEST}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 57}))
        self.assertEqual(len(self.queued), 1)
        self.assertIn("the fixer takes the failure", self.sent[-1])

    def test_a_new_head_is_rerun_again(self):
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 55}), pr={**PR, "head": {"sha": "n" * 40}})
        self.assertEqual(len(self.posts), 2)

    def test_off_no_token_or_refused_holds_for_a_person(self):
        self.jobs = {55: INSTALL}
        for extra, refused, said in (({"pr_infra_rerun": False}, "", "pr_infra_rerun is off"),
                                     ({"triage": {"maintainers": []}}, "", "no maintainer token"),
                                     ({}, "HTTP 403", "was refused: HTTP 403")):
            with self.subTest(said=said):
                self.setUp()
                self.jobs = {55: INSTALL}
                self.sweep(red({TESTS: 55}), refused=refused, **extra)
                self.assertEqual(self.queued, [])
                self.assertEqual(len(self.sent), 1)
                self.assertIn("you: re-run the failed job(s) on GitHub or push", self.sent[0])
                self.assertIn(said, self.sent[0])
                self.sweep(red({TESTS: 55}), refused=refused, **extra)
                self.assertLessEqual(len(self.posts), 1)          # never tried twice

    def test_a_test_step_failure_is_still_the_fixers(self):
        self.jobs = {55: IN_TEST}
        self.sweep(red({TESTS: 55}))
        self.assertEqual((len(self.queued), self.posts), (1, []))


class Worker(unittest.TestCase):
    """The worker's admission (``fixer_first``), its held line, and ``explain``'s step."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.loop = {**LOOP, "state_dir": tmp.name}
        self.st = FakeState(tmp.name)

    def api(self, jobs):
        runs = {900: {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"}}}
        return mock.patch.object(gh, "api", side_effect=lambda _l, path, method="GET", **_kw: (
            None if method == "POST" else
            (jobs if "/jobs/" in path else runs).get(int(path.rsplit("/", 1)[1]))))

    def fixer_first(self, job_id, jobs):
        queued = []
        with self.api(jobs), mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: queued.append(a) or "enqueued"):
            took = ci_fix.fixer_first(self.loop, number=7, head=HEAD, author="fix-bot",
                                      failed=[TESTS], state=red({TESTS: job_id}))
        return took, queued

    def test_no_ci_fix_turn_is_admitted_for_infrastructure(self):
        self.assertEqual(self.fixer_first(55, {55: INSTALL}), (False, []))
        took, queued = self.fixer_first(58, {58: IN_TEST})
        self.assertTrue(took)
        self.assertEqual(len(queued), 1)

    def test_held_line_and_explain_say_infrastructure_and_who_acts(self):
        holds = turn_holds.TurnHolds.__new__(turn_holds.TurnHolds)
        holds.db = None
        row = {"pr": 7, "head": HEAD, "repo": "acme/widgets"}
        c = SimpleNamespace(loop=self.loop, number=7, head=HEAD, short=HEAD[:7], author="fix-bot",
                            red_hold="held", red_now="red", red_failed=[TESTS],
                            facts={"ci": red({TESTS: 55})})
        with self.api({55: INSTALL, 57: INSTALL}), \
                mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=None):
            line = holds._red_why(row, self.loop, "", red({TESTS: 55}))
            self.assertIn("infrastructure, not the PR", line)
            self.assertIn("the watchdog's next sweep re-runs its failed jobs once", line)
            self.assertEqual(explain_red_ci.next_step(c)[0], "wait")
            with mock.patch.object(gh, "last_error", return_value=""):
                ci_infra.act(self.loop, self.st, 7, HEAD,
                             {TESTS: {"job": 55, "run": 900, "step": "Install bubblewrap"}})
            kind, step = explain_red_ci.next_step(c)
            self.assertEqual(kind, "wait")
            self.assertIn("re-ran the failed job(s) once as boss", step)
            c.facts = {"ci": red({TESTS: 57})}                     # the re-run failed in setup
            kind, step = explain_red_ci.next_step(c)
            self.assertEqual(kind, "operator")
            self.assertIn("you: it failed in setup again", step)
        with self.api({58: IN_TEST}), mock.patch.object(ci_fix, "rows", return_value=[]):
            self.assertNotIn("infrastructure", holds._red_why(row, self.loop, "",
                                                              red({TESTS: 58})))


if __name__ == "__main__":
    unittest.main()
