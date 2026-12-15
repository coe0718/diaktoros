"""#670: a required check on a PR that failed before any test ran is infrastructure, not the PR.

Classified by the job's steps from the jobs API, never its log: no CI-fix turn, the failed jobs
of each workflow run re-run once as a maintainer (``pr_infra_rerun``, on by default), reserved
before the POST and never posted twice, a repeat setup failure, a stalled or an uncertain re-run
held for a person, a test-step failure still the fixer's, one notice per job, and the hold's
words in the worker's held line and ``explain``.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import sys
import tempfile
import threading
import time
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


def job(steps, *, run=900, attempt=1, head=HEAD, conclusion="failure",
        runner="GitHub Actions 7"):
    return {"head_sha": head, "run_id": run, "run_attempt": attempt, "status": "completed",
            "conclusion": conclusion, "runner_name": runner,
            "steps": [{"name": n, "conclusion": c, "number": i + 1}
                      for i, (n, c) in enumerate(steps)]}


# The loop's ``ci_setup_steps``: setup steps are named, never guessed (review of #3092, F7).
NAMES = ("Install bubblewrap", "Install Playwright and headless Chromium", "Install ruff")
INSTALL = job(SETUP + [("Install bubblewrap", "failure"), ("Loop tests", "skipped"),
                       ("Post Run actions/checkout@v7", "success")])
IN_TEST = job(SETUP + [("Install bubblewrap", "success"), ("Loop tests", "failure")])


class State(FakeState):
    """The loop state the sweep is given: a strict write that can be made to fail, and the
    state lock as a real (reentrant) lock."""

    def __init__(self, path):
        super().__init__(path)
        self.fail_writes = False
        self.lock = threading.RLock()

    def kv_set_strict(self, path, data):
        if self.fail_writes:
            raise OSError("disk full")
        from diaktoros import state as state_mod
        state_mod.LoopState.kv_set_strict(self._real, path, data)

    @contextlib.contextmanager
    def locked(self):
        with self.lock:
            yield


def red(ids):
    names = list(ids)
    return ci.CIState(failed=names, ids=dict(ids),
                      urls={n: f"https://github.com/acme/widgets/actions/runs/1/job/{i}"
                            for n, i in ids.items()})


class Classify(unittest.TestCase):
    def test_a_setup_step_before_any_test_step_is_infrastructure(self):
        self.assertEqual(ci_infra.setup_failure(INSTALL, NAMES), "Install bubblewrap")
        unnamed = job([("Set up job", "success"), ("Run actions/checkout@v7", "failure")])
        self.assertEqual(ci_infra.setup_failure(unnamed), "Run actions/checkout@v7")
        timed_out = job(SETUP + [("Install Playwright and headless Chromium", "cancelled")],
                        conclusion="timed_out")
        self.assertEqual(ci_infra.setup_failure(timed_out, NAMES),
                         "Install Playwright and headless Chromium")

    def test_a_step_is_setup_by_its_exact_listed_name_never_a_guess(self):
        # #3092 review F7: a failed test step named like an install is the PR's unless the loop
        # lists that exact name; an unnamed run step that runs a setup-ish script is a test step.
        tests = job(SETUP + [("Install tests", "failure")])
        self.assertIsNone(ci_infra.setup_failure(tests, NAMES))
        self.assertIsNone(ci_infra.setup_failure(INSTALL))           # listed by no loop
        self.assertEqual(ci_infra.setup_failure(tests, ("Install tests",)), "Install tests")
        for near in ("install bubblewrap", "Install bubblewrap and more", "Install bubble",
                     "Set up bubblewrap"):
            with self.subTest(near=near):
                self.assertIsNone(ci_infra.setup_failure(job(SETUP + [(near, "failure")]), NAMES))
        for script in ("Run scripts/setup-db.sh", "Run tests/cache/warm.sh", "Run ./setup-env"):
            with self.subTest(script=script):
                self.assertIsNone(ci_infra.setup_failure(job(SETUP + [(script, "failure")]), NAMES))
        for action in ("Run actions/setup-node@v7", "Run actions/cache/restore@v5",
                       "Pre Run actions/cache@v5", "Initialize containers"):
            with self.subTest(action=action):
                self.assertEqual(ci_infra.setup_failure(job(SETUP + [(action, "failure")])), action)
        # Through the loop: classify reads ``ci_setup_steps`` from the loop.
        state = red({TESTS: 55})
        self.assertIsNone(self.classify({55: tests}, state, {}))
        self.assertIsNone(self.classify({55: INSTALL}, state, {}, loop={**LOOP, "ci_setup_steps": []}))
        self.assertTrue(self.classify({55: INSTALL}, state, {}))

    def test_a_job_that_never_got_a_runner_is_infrastructure(self):
        self.assertEqual(ci_infra.setup_failure(job([], runner="")), ci_infra.NO_RUNNER)
        self.assertEqual(ci_infra.setup_failure(job([], conclusion="startup_failure")),
                         ci_infra.NO_RUNNER)
        self.assertIsNone(ci_infra.setup_failure(job([])))     # a runner, and no steps read

    def test_a_test_step_failure_is_never_infrastructure(self):
        self.assertIsNone(ci_infra.setup_failure(IN_TEST, NAMES))
        # A setup step after a test step ran is the PR's too.
        late = job(SETUP + [("Compile every file", "success"), ("Install extras", "failure")])
        self.assertIsNone(ci_infra.setup_failure(late, NAMES + ("Install extras",)))
        # A post step that failed after the tests ran.
        post = job(SETUP + [("Loop tests", "success"), ("Post Run actions/checkout@v7", "failure")])
        self.assertIsNone(ci_infra.setup_failure(post))
        for other in ({**INSTALL, "status": "in_progress"}, {**INSTALL, "conclusion": "success"},
                      None, "x"):
            self.assertIsNone(ci_infra.setup_failure(other, NAMES))

    def classify(self, jobs, state, logs, loop=None):
        runs = {900: {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"}}}

        def api(_loop, path, **_kw):
            tail = int(path.rsplit("/", 1)[1])
            return jobs.get(tail) if "/jobs/" in path else runs.get(tail)
        read = mock.Mock(side_effect=lambda _l, path, **_kw: logs.get(int(path.split("/")[-2])))
        with mock.patch.object(gh, "api", side_effect=api), \
                mock.patch.object(gh_text, "read_text", read):
            found = ci_infra.classify(loop or LOOP, HEAD, state, list(state.failed))
        self.assertFalse(read.called)                    # the step, never the log text
        return found

    def test_classified_by_step_not_by_misleading_log_text(self):
        # The log of a test-step failure that reads like an apt outage is still the PR's,
        # and a setup failure whose log names a failing test is still infrastructure.
        self.assertIsNone(self.classify({55: IN_TEST}, red({TESTS: 55}), {55: APT_LOG}))
        found = self.classify({55: INSTALL}, red({TESTS: 55}), {55: TEST_LOG})
        self.assertEqual(found, {TESTS: {"job": 55, "run": 900, "attempt": 1,
                                         "step": "Install bubblewrap"}})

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
        "ci_setup_steps": list(NAMES),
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
        self.st = State(tmp.name)
        self.st.observations = Path(tmp.name) / "observations.json"
        self.loop = {**LOOP, "state_dir": tmp.name}
        self.jobs, self.posts, self.sent, self.queued = {}, [], [], []
        self.post = None              # what a POST does besides being counted (F1)
        self.run_attempts = {}        # a workflow run's own run_attempt, when the test sets one
        self.base = None              # the base commit a merge-only head merged (#3103)

    def sweep(self, state, refused="", pr=PR, now=None, **extra):
        runs = {run: {"head_sha": pr["head"]["sha"], "head_repository": {"full_name": "acme/widgets"},
                      **({"run_attempt": self.run_attempts[run]} if run in self.run_attempts else {})}
                for run in (900, 901)}

        def api(_loop, path, method="GET", login=None, **_kw):
            if method == "POST":
                self.posts.append((path, login))
                if self.post:
                    self.post()
                return None
            if "/attempts/" in path:          # the run attempt's jobs (``ci_infra.alone``)
                run, attempt = (int(path.split(k)[1].split("/")[0]) for k in ("/runs/", "/attempts/"))
                listed = [{**j, "id": i} for i, j in self.jobs.items()
                          if j["run_id"] == run and j.get("run_attempt", attempt) == attempt]
                return {"total_count": len(listed), "jobs": listed}
            tail = int(path.rsplit("/", 1)[1])
            found = self.jobs.get(tail) if "/jobs/" in path else runs.get(tail)
            return {**found, "head_sha": pr["head"]["sha"]} if found else None
        clock = mock.patch.object(ci_infra.time, "time", return_value=now) if now else \
            contextlib.nullcontext()
        with mock.patch.object(gh, "api", side_effect=api), clock, \
                mock.patch.object(gh, "last_error", return_value=refused), \
                mock.patch.object(ci, "read", return_value=state), \
                mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=self.base), \
                mock.patch.multiple(observer, configured=mock.Mock(return_value=""),
                                    subscribes=mock.Mock(return_value=True),
                                    verified_turn=lambda loop, st, n, h, claim: claim,
                                    _deliver=lambda *a, **kw: self.sent.append(a[3]) or True), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: self.queued.append(a) or "enqueued"):
            ci_fix.sweep({**self.loop, **extra}, self.st, [pr])

    def post_of(self, job_id):
        """A run with one infrastructure job re-runs that job alone (#3104)."""
        return (f"/repos/acme/widgets/actions/jobs/{job_id}/rerun", "boss")

    def test_infrastructure_red_is_rerun_once_per_head_with_no_ci_fix_turn(self):
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.assertEqual(self.queued, [])                         # no CI-fix turn
        self.assertEqual(self.posts, [self.post_of(55)])
        self.assertEqual(len(self.sent), 1, self.sent)
        self.assertIn("failed in setup step 'Install bubblewrap' before any test ran", self.sent[0])
        self.assertIn("re-ran the failed job(s) once as boss", self.sent[0])
        # The same failed job read again: no second re-run, and the notice is not sent again.
        self.sweep(red({TESTS: 55}))
        self.assertEqual((len(self.posts), len(self.sent), self.queued), (1, 1, []))

    def test_one_notice_per_failed_job(self):
        self.jobs = {55: INSTALL, 56: INSTALL}
        self.sweep(red({TESTS: 55, LINT: 56}))
        # One workflow run, one POST: its failed jobs, as GitHub takes no second job's re-run
        # while the first's attempt runs (#3104).
        self.assertEqual(self.posts, [("/repos/acme/widgets/actions/runs/900/rerun-failed-jobs",
                                       "boss")])
        self.assertEqual(len(self.sent), 2, self.sent)
        self.sweep(red({TESTS: 55, LINT: 56}))
        self.assertEqual(len(self.sent), 2)

    def test_an_optional_test_failure_in_the_same_run_is_not_rerun(self):
        # #3104: the required job failed in setup; an optional job of the same workflow run
        # failed in a test step. Only the infrastructure job is re-run, once.
        self.jobs = {55: INSTALL, 59: IN_TEST}
        for _ in range(2):
            self.sweep(red({TESTS: 55, "docs": 59}))
        self.assertEqual(self.posts, [self.post_of(55)])
        self.assertEqual(self.queued, [])

    def test_a_second_setup_failure_in_the_run_is_rerun_with_the_first(self):
        # Vex on #3110, F2: the sweep read only tests' job 55, but lint's job 56 in the same run
        # and attempt also failed in setup (its check read later). The run's failed jobs are
        # re-run, so lint's notice saying the host re-ran it is true, and it is posted once.
        self.jobs = {55: INSTALL, 56: job(SETUP + [("Install ruff", "failure")])}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 55, LINT: 56}))
        self.assertEqual(self.posts, [("/repos/acme/widgets/actions/runs/900/rerun-failed-jobs",
                                       "boss")])
        self.assertIn("re-ran the failed job(s) once as boss", self.sent[-1])
        self.assertIn("lint", self.sent[-1])

    def test_one_job_alone_only_when_the_rest_of_the_run_is_done_and_not_setup(self):
        # F2: a job still running, a cancelled one, a step-less one, or a job list that can't be
        # read re-runs the run's failed jobs; a passed, skipped, or test-step-failed or timed-out
        # one (#3114) leaves the job alone.
        whole = ("/repos/acme/widgets/actions/runs/900/rerun-failed-jobs", "boss")
        for other, want in (({**IN_TEST, "status": "in_progress", "conclusion": None}, whole),
                            ({**IN_TEST, "conclusion": "cancelled"}, whole),
                            ({**IN_TEST, "steps": []}, whole),
                            ({**IN_TEST, "conclusion": "timed_out"}, self.post_of(55)),
                            ({**INSTALL, "conclusion": "timed_out"}, whole),
                            ({**IN_TEST, "conclusion": "success"}, self.post_of(55)),
                            ({**IN_TEST, "conclusion": "skipped"}, self.post_of(55)),
                            (IN_TEST, self.post_of(55))):
            with self.subTest(other=other["status"], conclusion=other["conclusion"]):
                self.setUp()
                self.jobs = {55: INSTALL, 59: other}
                self.sweep(red({TESTS: 55}))
                self.assertEqual(self.posts, [want])
        for listed in (None, {"total_count": 2, "jobs": [{**INSTALL, "id": 55}]},
                       {"total_count": 1, "jobs": [{**INSTALL, "id": 54}]}):
            with self.subTest(listed=listed), mock.patch.object(gh, "api", return_value=listed):
                self.assertEqual(ci_infra.alone(self.loop, 900, 1, [55]), [])
        with mock.patch.object(gh, "api", side_effect=RuntimeError("reset")):
            self.assertEqual(ci_infra.alone(self.loop, 900, 1, [55]), [])
        self.assertEqual(ci_infra.alone(self.loop, 900, 1, [55, 56]), [])

    def test_a_base_red_on_the_same_checks_is_the_bases_not_rerun(self):
        # #3103: a merge-only head whose base is red on the same checks is the base's, as
        # launch, explain and the held line say: no infrastructure re-run, the base's notice.
        self.jobs = {55: INSTALL}
        self.base = "b" * 40
        self.sweep(red({TESTS: 55}))
        self.assertEqual((self.posts, self.queued), ([], []))
        self.assertEqual(len(self.sent), 1, self.sent)
        self.assertIn("also red on bbbbbbb", self.sent[0])
        self.assertNotIn("re-ran the failed job(s)", self.sent[0])

    def test_a_repeat_setup_failure_after_the_rerun_waits_for_a_person(self):
        # The re-run's own job: the same workflow run, its next attempt, red in setup again.
        self.jobs = {55: INSTALL, 57: {**INSTALL, "run_attempt": 2}}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 57}))
        self.assertEqual((len(self.posts), self.queued), (1, []))
        self.assertEqual(len(self.sent), 2, self.sent)
        self.assertIn("you: it failed in setup again after the host re-ran it", self.sent[1])

    def test_a_later_independent_workflow_gets_its_own_rerun(self):
        # F3: lint was still running at the first sweep; its own workflow run fails in setup
        # later. It is no repeat of the tests re-run: it is re-run once too, and nothing says
        # the host re-ran it before.
        self.jobs = {55: INSTALL, 56: job(SETUP + [("Install ruff", "failure")], run=901)}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({LINT: 56}))
        self.assertEqual(self.posts, [self.post_of(55), self.post_of(56)])
        self.assertEqual(len(self.sent), 2, self.sent)
        self.assertNotIn("failed in setup again", self.sent[1])
        self.assertIn("re-ran the failed job(s) once as boss", self.sent[1])
        # Its own repeat is still told apart: run 901's second attempt red in setup again.
        self.jobs[58] = {**self.jobs[56], "run_attempt": 2}
        self.sweep(red({LINT: 58}))
        self.assertEqual(len(self.posts), 2)
        self.assertIn("failed in setup again", self.sent[-1])

    def test_a_test_step_failure_after_the_rerun_goes_to_the_fixer(self):
        self.jobs = {55: INSTALL, 57: {**IN_TEST, "run_attempt": 2}}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 57}))
        self.assertEqual(len(self.queued), 1)
        self.assertIn("the fixer takes the failure", self.sent[-1])

    def test_a_stale_sweep_for_an_older_head_erases_no_newer_heads_reservation(self):
        # #3092 round 2, F1: head A's run 900 re-run, then head B's run 901; a sweep still
        # reading head A comes after, then B's again. Each run is posted once: A's late write
        # keeps B's reservation, and B's keeps A's.
        head_b = {**PR, "head": {"sha": "n" * 40}}
        self.jobs = {55: INSTALL, 56: job(SETUP + [("Install ruff", "failure")], run=901)}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 56}), pr=head_b)
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 56}), pr=head_b)
        self.assertEqual(self.posts, [self.post_of(55), self.post_of(56)])
        self.assertEqual(set(ci_infra.record(self.loop, 7, HEAD, self.st)["runs"]), {"900"})
        self.assertEqual(set(ci_infra.record(self.loop, 7, "n" * 40, self.st)["runs"]), {"901"})

    def hold(self, job_id):
        """``(for a person, the words' part that names why)`` of the review hold at HEAD, with
        GitHub answering from ``self.jobs`` and ``self.run_attempts``."""
        def api(_loop, path, **_kw):
            if "/jobs/" in path:
                return self.jobs[int(path.rsplit("/", 1)[1])]
            run = int(path.rsplit("/", 1)[1])
            return {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"},
                    **({"run_attempt": self.run_attempts[run]} if run in self.run_attempts else {})}
        with mock.patch.object(gh, "api", side_effect=api):
            for_person, words = ci_infra.hold(self.loop, 7, HEAD, red({TESTS: job_id}), [TESTS])
        for why in ("did not say which attempt", "failed in setup again after the host re-ran it"):
            if why in words:
                return for_person, why
        return for_person, words

    def test_a_job_whose_attempt_is_not_given_is_never_taken_for_the_first(self):
        # #3092 round 2, F8: the re-run's job comes back without run_attempt, in a run GitHub
        # says is at attempt 2. It is not read as attempt 1 (which would say the re-run is still
        # to come, and later that it stalled): it is unknown, for a person, nothing is posted,
        # and it is not kept, so the attempt GitHub gives later is read.
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.run_attempts[900] = 2
        self.jobs[57] = {k: v for k, v in INSTALL.items() if k != "run_attempt"}
        self.sweep(red({TESTS: 57}))
        self.assertEqual(self.posts, [self.post_of(55)])
        self.assertIn("GitHub did not say which attempt of the workflow run failed", self.sent[-1])
        self.assertEqual(self.hold(57), (True, "did not say which attempt"))
        self.jobs[57] = {**INSTALL, "run_attempt": 2}               # GitHub gives it now
        self.sweep(red({TESTS: 57}))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.hold(57), (True, "failed in setup again after the host re-ran it"))
        # A run never re-run (its own attempt 1) needs no field: its job is attempt 1.
        self.run_attempts[901] = 1
        self.jobs[60] = {k: v for k, v in job(SETUP + [("Install ruff", "failure")], run=901).items()
                         if k != "run_attempt"}
        self.sweep(red({LINT: 60}))
        self.assertEqual(self.posts, [self.post_of(55), self.post_of(60)])

    def test_a_first_read_with_no_attempt_in_a_rerun_run_posts_nothing(self):
        # F8: the first the host sees of run 900 is a job without run_attempt, and the run is at
        # attempt 3 (someone re-ran it on GitHub). Which attempt failed is not known, so the host
        # posts nothing and the head waits for a person; nothing is reserved for later either.
        self.run_attempts[900] = 3
        self.jobs = {55: {k: v for k, v in INSTALL.items() if k != "run_attempt"}}
        self.sweep(red({TESTS: 55}))
        self.assertEqual(self.posts, [])
        self.assertIsNone(ci_infra.record(self.loop, 7, HEAD, self.st))
        self.assertEqual(self.hold(55), (True, "did not say which attempt"))

    def test_a_new_head_is_rerun_again(self):
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 55}), pr={**PR, "head": {"sha": "n" * 40}})
        self.assertEqual(len(self.posts), 2)

    def test_off_no_token_or_refused_holds_for_a_person(self):
        for extra, refused, said in (({"pr_infra_rerun": False}, "", "pr_infra_rerun is off"),
                                     ({"triage": {"maintainers": []}}, "", "no maintainer token"),
                                     ({}, "HTTP 403", "was refused: HTTP 403")):
            with self.subTest(said=said):
                self.setUp()
                self.jobs = {55: INSTALL}
                self.sweep(red({TESTS: 55}), refused=refused, **extra)
                self.assertEqual(self.queued, [])
                self.assertEqual(len(self.sent), 1)
                self.assertIn("you: ", self.sent[0])
                self.assertIn("re-run the failed job(s) on GitHub or push", self.sent[0])
                self.assertIn(said, self.sent[0])
                self.sweep(red({TESTS: 55}), refused=refused, **extra)
                self.assertLessEqual(len(self.posts), 1)          # never tried twice

    def test_a_test_step_failure_is_still_the_fixers(self):
        self.jobs = {55: IN_TEST}
        self.sweep(red({TESTS: 55}))
        self.assertEqual((len(self.queued), self.posts), (1, []))

    def test_no_reservation_written_no_post(self):
        # F1: the reservation is a write that raises; when it fails nothing is posted, and the
        # next sweep, with the state writable again, re-runs it once.
        self.jobs = {55: INSTALL}
        self.st.fail_writes = True
        self.sweep(red({TESTS: 55}))
        self.assertEqual(self.posts, [])
        self.assertIsNone(ci_infra.record(self.loop, 7, HEAD, self.st))
        self.st.fail_writes = False
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 55}))
        self.assertEqual(self.posts, [self.post_of(55)])

    def test_a_post_with_no_recorded_outcome_is_never_posted_again(self):
        # F1: the process died, or the call raised, between the reservation and the outcome:
        # nothing is posted again. Within RESERVE_S it reads under way; past it, uncertain, for
        # a person, with one notice of its own.
        self.jobs = {55: INSTALL}
        t0 = 1_000_000.0

        def crash():
            raise RuntimeError("connection reset")
        self.post = crash
        self.sweep(red({TESTS: 55}), now=t0)
        self.post = None
        self.sweep(red({TESTS: 55}), now=t0 + 60)
        self.assertEqual(self.posts, [self.post_of(55)])
        self.assertIn("the host is re-running the failed job(s) as boss", self.sent[0])
        later = t0 + ci_infra.RESERVE_S + 1
        self.sweep(red({TESTS: 55}), now=later)
        self.sweep(red({TESTS: 55}), now=later + 60)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.sent), 2, self.sent)
        self.assertIn("re-run of workflow run 900 is uncertain", self.sent[1])
        self.assertIn("never posted twice", self.sent[1])
        with mock.patch.object(ci_infra.time, "time", return_value=later), self.api_reads():
            person, words = ci_infra.hold(self.loop, 7, HEAD, red({TESTS: 55}), [TESTS])
        self.assertTrue(person)

    def api_reads(self):
        runs = {900: {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"}}}
        return mock.patch.object(gh, "api", side_effect=lambda _l, path, **_kw: (
            (self.jobs if "/jobs/" in path else runs).get(int(path.rsplit("/", 1)[1]))))

    def test_two_sweeps_at_once_post_once(self):
        # F1: the reservation is checked and written under the state lock, so a second sweep
        # that reads the record while the first is between its read and its write waits, then
        # finds the reservation.
        self.jobs = {55: INSTALL}
        real = ci_infra.record
        first_inside = threading.Event()

        def slow(*a, **kw):
            rec = real(*a, **kw)
            if threading.current_thread() is not threading.main_thread():
                first_inside.set()
                time.sleep(0.2)
            return rec
        found = {TESTS: {"job": 55, "run": 900, "attempt": 1, "step": "Install bubblewrap"}}
        posts = []
        with mock.patch.object(ci_infra, "record", side_effect=slow), \
                mock.patch.object(ci_infra, "_post",
                                  side_effect=lambda *a, **kw: posts.append(a[4])):
            other = threading.Thread(target=ci_infra.act,
                                     args=(self.loop, self.st, 7, HEAD, found))
            other.start()
            first_inside.wait(5)
            ci_infra.act(self.loop, self.st, 7, HEAD, found)
            other.join(5)
        self.assertEqual(posts, [900])

    FOUND = {TESTS: {"job": 55, "run": 900, "attempt": 1, "step": "Install bubblewrap"}}

    def two_prs_rerun(self):
        """PR 7 and PR 8 each re-run once through the sweep; the record file is the real one."""
        self.jobs = {55: INSTALL}
        self.sweep(red({TESTS: 55}))
        self.sweep(red({TESTS: 55}), pr={**PR, "number": 8, "head": {"sha": "e" * 40}})
        self.assertEqual(len(self.posts), 2)
        return Path(self.loop["state_dir"]) / ci_infra.FILE

    def test_an_unreadable_record_posts_nothing_and_is_never_overwritten(self):
        # F9: a record that is there but unreadable, or not a record, is never read as "no
        # re-run yet": the same sweep posts nothing, writes nothing (PR 8's entry stays as it
        # was), every run is for a person, and the notice names the file to repair.
        path = self.two_prs_rerun()
        good = path.read_text()
        bad_shape = good.replace('"heads": {', '"heads": [], "was": {', 1)
        for name, broken in (("torn", good[:len(good) // 2]), ("not json", "{"),
                             ("a list", "[]"), ("wrong shape", bad_shape),
                             ("an entry with no time", '{"8": {"heads": {}}}'),
                             ("dangling link", None)):
            with self.subTest(name):
                path.unlink()
                if broken is None:
                    path.symlink_to(path.with_name("gone.json"))
                else:
                    path.write_text(broken)
                logged = []
                self.sweep(red({TESTS: 55}))
                sts = ci_infra.act(self.loop, self.st, 7, HEAD, self.FOUND, log=logged.append)
                self.assertEqual(len(self.posts), 2)                       # no further POST
                self.assertEqual(path.is_symlink(), broken is None)
                if broken is not None:
                    self.assertEqual(path.read_text(), broken)             # nothing written
                self.assertEqual([s for s, _e in sts.values()], ["unreadable"])
                self.assertTrue(ci_infra.for_person(self.loop, sts))
                self.assertTrue(any(str(path) in m and "repair or remove it" in m
                                    for m in logged), logged)
                with self.api_reads():
                    person, words = ci_infra.hold(self.loop, 7, HEAD, red({TESTS: 55}), [TESTS])
                self.assertTrue(person)
                self.assertIn("re-runs nothing for any PR", words)
                self.assertIn(str(path), words)
        self.assertIn("re-run of workflow run 900 is unreadable", self.sent[-1])
        self.assertIn(str(path), self.sent[-1])
        path.unlink()
        path.write_text(good)                         # repaired: still never posted twice
        self.sweep(red({TESTS: 55}))
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(set(ci_infra.record(self.loop, 8, "e" * 40, self.st)["runs"]), {"900"})

    def test_a_write_never_replaces_an_unreadable_record(self):
        # F9: the write reads strictly too (a file another process broke after the check).
        path = self.two_prs_rerun()
        path.write_text('{"8": []}')
        with self.assertRaises(ci_infra.Unreadable):
            ci_infra._store(self.st, 7, HEAD, 901, {"at": 1.0}, time.time())
        self.assertEqual(path.read_text(), '{"8": []}')

    def test_no_record_yet_or_another_prs_only_proceeds(self):
        # F9: a record file that is not there, or holds only other PRs, is "no re-run yet".
        path = Path(self.loop["state_dir"]) / ci_infra.FILE
        self.assertFalse(path.exists())
        self.two_prs_rerun()                                      # one POST each, both kept
        self.assertEqual(set(ci_infra.record(self.loop, 7, HEAD, self.st)["runs"]), {"900"})
        self.assertEqual(set(ci_infra.record(self.loop, 8, "e" * 40, self.st)["runs"]), {"900"})

    def test_the_review_hold_fails_closed_on_an_unreadable_record(self):
        # F9: the worker's held line reads the record too: unreadable holds, never crashes.
        path = self.two_prs_rerun()
        path.write_text("{")
        holds = turn_holds.TurnHolds.__new__(turn_holds.TurnHolds)
        holds.db = None
        row = {"pr": 7, "head": HEAD, "repo": "acme/widgets"}
        with self.api_reads(), mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=None):
            line = holds._red_why(row, self.loop, "", red({TESTS: 55}))
        self.assertIn("infrastructure, not the PR", line)
        self.assertIn("can't be read", line)

    def test_a_rerun_that_never_starts_stalls_for_a_person(self):
        # F5: the POST went through, but the run shows no new attempt: the same failed job.
        # Within STALL_S the re-run is awaited; past it, it is stalled: one notice, and explain
        # sends it to a person.
        self.jobs = {55: INSTALL}
        t0 = 1_000_000.0
        self.sweep(red({TESTS: 55}), now=t0)
        self.sweep(red({TESTS: 55}), now=t0 + ci_infra.STALL_S - 1)
        self.assertEqual(len(self.sent), 1)
        late = t0 + ci_infra.STALL_S + 1
        for at in (late, late + 99_999_999):
            self.sweep(red({TESTS: 55}), now=at)
        self.assertEqual((len(self.posts), len(self.sent)), (1, 2), self.sent)
        self.assertIn("re-run of workflow run 900 is stalled", self.sent[1])
        self.assertIn("no new attempt has started in 30 min", self.sent[1])
        with mock.patch.object(ci_infra.time, "time", return_value=late), self.api_reads():
            person, words = ci_infra.hold(self.loop, 7, HEAD, red({TESTS: 55}), [TESTS])
        self.assertTrue(person)
        self.assertIn("no new attempt has started", words)

    def outlive_another_prs_write(self, outcome):
        """PR 7's run 900 re-run at t0 (its POST ``outcome``: through, or no outcome recorded);
        a month and more later PR 8, and PR 7 itself at another head, re-run run 901, writing the
        real record file; then PR 7, still (or back) at the first head, is swept again.
        ``(PR 7's status at that head, held for a person)``."""
        self.jobs = {55: INSTALL, 56: job(SETUP + [("Install ruff", "failure")], run=901)}
        t0, month = 1_000_000.0, 31 * 86400

        def crash():
            raise RuntimeError("connection reset")
        self.post = crash if outcome == "none" else None
        self.sweep(red({TESTS: 55}), now=t0)
        self.post = None
        others = ({**PR, "number": 8, "head": {"sha": "e" * 40}}, {**PR, "head": {"sha": "n" * 40}})
        for other in others:
            self.sweep(red({TESTS: 56}), pr=other, now=t0 + month)
        for at in (t0 + month + 60, t0 + 10 * month):
            self.sweep(red({TESTS: 55}), now=at)
            for other in others:
                self.sweep(red({TESTS: 56}), pr=other, now=at)
        self.assertEqual(self.posts, [self.post_of(55)] + [self.post_of(56)] * 2)
        self.assertEqual(set(ci_infra.record(self.loop, 7, HEAD, self.st)["runs"]), {"900"})
        sts = ci_infra.statuses(ci_infra.record(self.loop, 7, HEAD, self.st),
                                {TESTS: {"job": 55, "run": 900, "attempt": 1}}, t0 + 10 * month)
        with mock.patch.object(ci_infra.time, "time", return_value=t0 + 10 * month), \
                self.api_reads():
            person, _words = ci_infra.hold(self.loop, 7, HEAD, red({TESTS: 55}), [TESTS])
        return sts[900][0], person

    def test_a_stalled_rerun_outlives_age_and_another_prs_write(self):
        # F10 (round 3): the record is never pruned by age. A month on, another PR's write
        # leaves PR 7's stalled re-run standing: never posted again, still for a person.
        self.assertEqual(self.outlive_another_prs_write("posted"), ("stalled", True))
        self.assertIn("re-run of workflow run 900 is stalled", " ".join(self.sent))

    def test_an_uncertain_rerun_outlives_age_and_another_prs_write(self):
        # F10: the same for a reservation whose POST has no recorded outcome.
        self.assertEqual(self.outlive_another_prs_write("none"), ("uncertain", True))
        self.assertIn("re-run of workflow run 900 is uncertain", " ".join(self.sent))

    def test_before_the_first_sweep_the_hold_says_who_reruns(self):
        # F5: before any sweep, the hold promises the sweep's re-run only when it can make one.
        self.jobs = {55: INSTALL}
        for extra, person, said in (
                ({}, False, "the watchdog's next sweep re-runs its failed jobs once"),
                ({"pr_infra_rerun": False}, True, "you: pr_infra_rerun is off"),
                ({"triage": {"maintainers": []}}, True,
                 "you: the loop holds no maintainer token")):
            with self.subTest(said=said), self.api_reads():
                got = ci_infra.hold({**self.loop, **extra}, 7, HEAD, red({TESTS: 55}), [TESTS])
                self.assertEqual(got[0], person)
                self.assertIn(said, got[1])
                if person:
                    self.assertNotIn("next sweep re-runs", got[1])


class BaseFirst(unittest.TestCase):
    """#3103 (Vex on #3110, F1 and F3): a head red in setup whose merged base is red on the same
    checks is the base's on every path, the sweep, the launch, ``explain`` and the held line, for
    a fixer's PR and for one whose red the fixer does not take: nothing is re-run."""
    BASE = "e" * 40

    def explain(self, loop: dict, author: str):
        c = SimpleNamespace(loop=loop, number=7, head=HEAD, short=HEAD[:7], author=author,
                            red_hold="held", red_now="red", red_failed=[TESTS],
                            facts={"ci": red({TESTS: 55})})
        with self.sweeps.api_reads(), \
                mock.patch.object(ci, "read", return_value=red({TESTS: 55})), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=self.BASE):
            return explain_red_ci.next_step(c)

    def reads(self):
        stack = contextlib.ExitStack()
        for patch in (self.sweeps.api_reads(),
                      mock.patch.object(ci, "read", return_value=red({TESTS: 55})),
                      mock.patch.object(ci_fix, "rows", return_value=[]),
                      mock.patch("diaktoros.merge_only.merged_base", return_value=self.BASE)):
            stack.enter_context(patch)
        return stack

    def held(self, loop: dict, author: str):
        """The worker's held line for the review at HEAD, and ``_red_head``'s decision."""
        holds = turn_holds.TurnHolds.__new__(turn_holds.TurnHolds)
        holds.db = None
        row = {"seat": "reviewer", "pr": 7, "head": HEAD, "repo": "acme/widgets"}
        queued = {**PR, "user": {"login": author}, "state": "open", "mergeable": True}
        review_only = author in loop["review_only"]
        with self.reads(), mock.patch("diaktoros.review_grant.review_only_at",
                                      return_value=review_only):
            return (holds._ci_hold_reason(row, loop, queued, False),
                    holds._red_head(row, loop, author, red({TESTS: 55}), False,
                                    ci_fix.fixable(loop, author) or review_only))

    def ready(self, loop: dict, author: str) -> str:
        from diaktoros import ready
        from diaktoros.run_supervisor import views
        with self.reads(), mock.patch.object(views, "red_ci_hold", return_value=True), \
                mock.patch("diaktoros.run_supervisor.production_ledger", return_value=None):
            return ready._ci_reasons(loop, None, 7, HEAD, red({TESTS: 55}), author)[0][1]

    def test_an_infrastructure_head_on_a_red_base_is_the_bases_on_every_path(self):
        for name, extra, author in (("a fixer's PR", {}, "fix-bot"),
                                    ("CI fixes off", {"fix_ci": False}, "fix-bot"),
                                    ("a review-only PR", {"review_only": ["someone"]}, "someone")):
            with self.subTest(name):
                self.sweeps = Sweep("test_one_notice_per_failed_job")
                self.sweeps.setUp()
                self.addCleanup(self.sweeps.doCleanups)
                sweeps = self.sweeps
                sweeps.jobs, sweeps.base = {55: INSTALL}, self.BASE
                sweeps.sweep(red({TESTS: 55}), pr={**PR, "user": {"login": author}}, **extra)
                self.assertEqual((sweeps.posts, sweeps.queued), ([], []))
                self.assertEqual(len(sweeps.sent), 1, sweeps.sent)
                self.assertIn("also red on eeeeeee", sweeps.sent[0])
                self.assertNotIn("re-ran", sweeps.sent[0])
                loop = {**sweeps.loop, **extra}
                kind, step = self.explain(loop, author)
                self.assertEqual(kind, "operator")
                self.assertTrue(step.startswith("the base: "), step)
                line, (base, fixing, held) = self.held(loop, author)
                # Held red where someone takes the red (the fixer's PR waits for the base's fix,
                # the review-only PR for green), and the held line names the base; with CI fixes
                # off the review runs, as for any red head there: no host re-run is coming.
                self.assertEqual((base, fixing, held), (self.BASE, False, name != "CI fixes off"))
                if held:
                    self.assertIn("also red on eeeeeee", line)
                    self.assertNotIn("no fixer takes", line)
                else:
                    self.assertIsNone(line)
                said = self.ready(loop, author)
                self.assertIn("the review is held: the base: ", said)
        import test_ci_fix                              # the launch, through the real worker
        launch = test_ci_fix.Worker("test_a_head_that_went_green_is_not_fixed")
        launch.setUp()
        self.addCleanup(launch.doCleanups)
        with mock.patch("diaktoros.merge_only.merged_base", return_value=self.BASE):
            seen, row, _ = launch.launch_at("Run actions/checkout@v7")
        self.assertEqual((seen, row[0]), ({}, "failed"))
        self.assertIn(ci_fix.BASE_ENDED, row[1])
        self.assertNotIn(ci_fix.INFRA_ENDED, row[1])


class Worker(unittest.TestCase):
    """The worker's admission (``fixer_first``), its held line, and ``explain``'s step."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.loop = {**LOOP, "state_dir": tmp.name}
        self.st = State(tmp.name)

    def api(self, jobs):
        runs = {900: {"head_sha": HEAD, "head_repository": {"full_name": "acme/widgets"}}}
        return mock.patch.object(gh, "api", side_effect=lambda _l, path, method="GET", **_kw: (
            None if method == "POST" else
            (jobs if "/jobs/" in path else runs).get(int(path.rsplit("/", 1)[1]))))

    def fixer_first(self, job_id, jobs, rows=()):
        queued = []
        with self.api(jobs), mock.patch.object(ci_fix, "rows", return_value=list(rows)), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: queued.append((a, kw)) or "enqueued"):
            took = ci_fix.fixer_first(self.loop, number=7, head=HEAD, author="fix-bot",
                                      failed=[TESTS], state=red({TESTS: job_id}))
        return took, queued

    def test_no_ci_fix_turn_is_admitted_for_infrastructure(self):
        self.assertEqual(self.fixer_first(55, {55: INSTALL}), (False, []))
        took, queued = self.fixer_first(58, {58: IN_TEST})
        self.assertTrue(took)
        self.assertEqual(len(queued), 1)

    def test_a_queued_turn_at_an_infrastructure_head_holds_no_review_for_the_fixer(self):
        # F2: a CI-fix turn queued while the head read as a test failure is no longer the
        # fixer's to wait for once the head reads as infrastructure; a live one at a test
        # failure still is.
        queued = [{"head": HEAD, "state": "pending", "error": ""}]
        self.assertEqual(self.fixer_first(55, {55: INSTALL}, queued), (False, []))
        self.assertEqual(self.fixer_first(58, {58: IN_TEST}, queued), (True, []))

    def test_a_turn_ended_as_infrastructure_spends_nothing_and_a_test_failure_is_admitted(self):
        # F2: the launch ended the queued turn as infrastructure; the head's test failure after
        # the re-run is admitted afresh, under a key of its own, and the budget is untouched.
        ended = {"head": HEAD, "state": "failed", "error": f"ValueError: {ci_fix.INFRA_ENDED}"}
        self.assertEqual(ci_fix.spent([ended]), 0)
        took, queued = self.fixer_first(58, {58: IN_TEST}, [ended])
        self.assertTrue(took)
        self.assertEqual(queued[0][1]["turn_key"], f"{ci_fix.KEY}infra-1")
        spent = {"head": HEAD, "state": "succeeded", "error": ""}
        self.assertEqual(self.fixer_first(58, {58: IN_TEST}, [ended, spent]), (False, []))

    def test_held_line_and_explain_say_infrastructure_and_who_acts(self):
        holds = turn_holds.TurnHolds.__new__(turn_holds.TurnHolds)
        holds.db = None
        row = {"pr": 7, "head": HEAD, "repo": "acme/widgets"}
        c = SimpleNamespace(loop=self.loop, number=7, head=HEAD, short=HEAD[:7], author="fix-bot",
                            red_hold="held", red_now="red", red_failed=[TESTS],
                            facts={"ci": red({TESTS: 55})})
        again = {**INSTALL, "run_attempt": 2}
        with self.api({55: INSTALL, 57: again}), \
                mock.patch.object(ci_fix, "rows", return_value=[]), \
                mock.patch("diaktoros.merge_only.merged_base", return_value=None):
            line = holds._red_why(row, self.loop, "", red({TESTS: 55}))
            self.assertIn("infrastructure, not the PR", line)
            self.assertIn("the watchdog's next sweep re-runs its failed jobs once", line)
            self.assertEqual(explain_red_ci.next_step(c)[0], "wait")
            with mock.patch.object(gh, "last_error", return_value=""):
                ci_infra.act(self.loop, self.st, 7, HEAD,
                             {TESTS: {"job": 55, "run": 900, "attempt": 1,
                                      "step": "Install bubblewrap"}})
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

    def test_the_review_waits_for_the_rerun_with_ci_fixes_off(self):
        # F4: on a fixer's PR with fix_ci off, a test failure lets the review run (it is how the
        # fixer hears of it), but infrastructure holds it for the re-run, past the CI wait too.
        loop = {**self.loop, "fix_ci": False}
        queued = {**PR, "state": "open", "mergeable": True}
        row = {"seat": "reviewer", "repo": "acme/widgets", "pr": 7, "head": HEAD}

        def held(job_id, jobs, expired):
            with self.api(jobs), mock.patch.object(ci, "read", return_value=red({TESTS: job_id})), \
                    mock.patch.object(ci_fix, "rows", return_value=[]), \
                    mock.patch("diaktoros.merge_only.merged_base", return_value=None), \
                    mock.patch("diaktoros.review_grant.review_only_at", return_value=False):
                holds = turn_holds.TurnHolds()
                holds.db = None
                return holds._ci_hold_reason(row, loop, queued, expired)
        for expired in (False, True):
            with self.subTest(expired=expired):
                self.assertIsNone(held(58, {58: IN_TEST}, expired))
                line = held(55, {55: INSTALL}, expired)
                self.assertIsNotNone(line)
                self.assertIn("infrastructure, not the PR", line)
                self.assertIn("the watchdog's next sweep re-runs", line)


if __name__ == "__main__":
    unittest.main()
