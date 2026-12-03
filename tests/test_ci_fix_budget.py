"""#539: failed CI gets its own budget — the fixer takes a red head first, up to ``ci_fix_cap``
CI-fix turns per PR, spending no review verdict; then the review waits for green or a new head.

The first review after CI-fix commits is shown them, so it checks none weakened a test.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402
import test_fixer_gating as fg  # noqa: E402
import test_review_after_ci as rac  # noqa: E402
import test_seat_models as sm  # noqa: E402
from diaktoros import ci, ci_fix, config, gate, gh, observer  # noqa: E402
from diaktoros import watch_mode  # noqa: E402
from diaktoros.cli import setup_command as cli_setup  # noqa: E402
from diaktoros.run_supervisor import CI_HOLD  # noqa: E402
from scripts import watchdog  # noqa: E402

RED = ci.CIState(failed=["tests (3.11)"], passed=["lint"])
LOOP = {"repo": "acme/widgets", "cap": 3, "read_token": "reader", "base": "main",
        "fixers": ["fix"], "required_checks": [], "fix_ci": True,
        "unattended_fixer_push": True, "review_only": []}


class FixerFirst(unittest.TestCase):
    def first(self, rows=(), loop=None, author="fix", failed=("tests",)):
        queued = []
        with mock.patch.object(ci_fix, "rows", return_value=list(rows)), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: queued.append(kw) or "enqueued"):
            got = ci_fix.fixer_first(loop or LOOP, number=7, head="h", author=author,
                                     failed=list(failed))
        return got, queued

    def test_a_first_red_head_is_queued_for_the_fixer_now(self):
        got, queued = self.first()
        self.assertTrue(got)
        self.assertEqual(queued, [{"turn_key": ci_fix.KEY}])

    def test_a_live_turn_at_the_head_keeps_it_with_the_fixer(self):
        got, queued = self.first(rows=[{"head": "h", "state": "running"}])
        self.assertEqual((got, queued), (True, []))

    def test_a_finished_turn_at_the_head_lets_the_reviewer_review(self):
        # The fixer found nothing to push: the red head must not wait forever.
        got, queued = self.first(rows=[{"head": "h", "state": "succeeded"}])
        self.assertEqual((got, queued), (False, []))

    def test_a_spent_budget_lets_the_reviewer_review(self):
        got, queued = self.first(rows=[{"head": f"o{i}", "state": "succeeded"} for i in range(3)])
        self.assertEqual((got, queued), (False, []))

    def test_not_the_fixers_or_ci_fixes_off_never_hold_a_review(self):
        self.assertEqual(self.first(author="someone")[0], False)
        self.assertEqual(self.first(loop={**LOOP, "fix_ci": False})[0], False)
        self.assertEqual(self.first(failed=())[0], False)


class ReviewerHold(sm.Worker):
    """The production worker: a reviewer turn on a red fixer's head is held, not launched."""

    def review_turn(self, rows=(), after_ci=True, read=lambda loop, sha: RED):
        loop = {**self.loop, "review_after_ci": after_ci, "fix_ci": True,
                "unattended_fixer_push": True, "fixers": ["fix"]}
        pr = {"number": 7, "head": {"sha": sm.HEAD, "ref": "fix-7"}, "user": {"login": "fix"},
              "state": "open", "draft": False}
        queued = []
        with mock.patch.object(ci, "read", side_effect=read), \
                mock.patch.object(ci_fix, "rows", return_value=list(rows)), \
                mock.patch("diaktoros.gate.enqueue_isolated",
                           side_effect=lambda *a, **kw: queued.append(kw) or "enqueued"), \
                mock.patch.object(observer, "notify"):
            seen, row, _ = self.run_seat("reviewer", loop=loop, pr=pr)
        return seen, row, queued

    def test_red_ci_goes_to_the_fixer_and_no_review_is_spent(self):
        seen, row, queued = self.review_turn()
        self.assertEqual(seen, {}, "no review turn launched")
        self.assertEqual(row[0], "waiting")
        self.assertIn("the fixer is taking them first", row[1])
        self.assertTrue(row[1].startswith(CI_HOLD))
        self.assertEqual(queued, [{"turn_key": ci_fix.KEY}])

    def test_red_ci_goes_to_the_fixer_without_review_after_ci_too(self):
        # #579: review_after_ci is off by default; the fixer-first order must not need it.
        seen, row, queued = self.review_turn(after_ci=False)
        self.assertEqual(seen, {}, "no review turn launched")
        self.assertIn("the fixer is taking them first", row[1])
        self.assertEqual(queued, [{"turn_key": ci_fix.KEY}])

    def test_once_the_budget_is_spent_the_red_head_waits_for_green(self):
        # #1110: a verdict that only says "CI failed" would spend a round; the review waits for
        # a re-run that passes or a new head, with review_after_ci on or off.
        for after_ci in (True, False):
            with self.subTest(after_ci=after_ci):
                seen, row, queued = self.review_turn(
                    rows=[{"head": f"o{i}", "state": "succeeded"} for i in range(3)],
                    after_ci=after_ci)
                self.assertEqual((seen, row[0], queued), ({}, "waiting", []))
                self.assertIn("the fixer's CI fixes are done", row[1])


BASE = "e" * 40


class BaseRed(sm.Worker):
    """#2743 part 2: red at a merge-only head on the same checks as the base commit it merged is
    the base's failure: no CI-fix turn is spent on it, and the review waits for green."""

    red_review_turn = ReviewerHold.review_turn

    def review_turn(self, base_state=RED, merged=BASE, rows=(), expired=False):
        states = {BASE: base_state}
        with mock.patch("diaktoros.merge_only.merged_base",
                        side_effect=lambda loop, head: merged if head == sm.HEAD else None), \
                mock.patch("diaktoros.run_supervisor.turns.ci_wait_expired",
                           return_value=expired):
            return self.red_review_turn(rows=rows, read=lambda loop, sha: states.get(sha, RED))

    def test_red_on_the_base_it_merged_spends_no_ci_fix_and_holds_the_review(self):
        seen, row, queued = self.review_turn()
        self.assertEqual((seen, row[0], queued), ({}, "waiting", []))
        self.assertTrue(row[1].startswith(CI_HOLD))
        self.assertIn("also red on eeeeeee, the base commit this head only merged", row[1])

    def test_past_the_ci_wait_the_held_line_still_names_the_red_base(self):
        # #2791: past CI_WAIT_MAX_S the base is still read, so no spent budget is blamed.
        seen, row, queued = self.review_turn(expired=True)
        self.assertEqual((seen, row[0], queued), ({}, "waiting", []))
        self.assertIn("also red on eeeeeee, the base commit this head only merged", row[1])
        self.assertNotIn("CI fixes are done", row[1])

    def test_no_ci_fix_spent_at_the_head_is_never_a_spent_budget(self):
        # #2791: a turn ended on the base's red, whose base no longer reads red (unreadable or
        # green); past the CI wait, a CI fix still to run, or none at the head yet.
        ended = {"head": sm.HEAD, "state": "failed", "error": ci_fix.BASE_ENDED}
        for rows, expired, base, said in (
                ([ended], False, None, "no CI fix was spent at this head: its turn ended on"),
                ([ended], True, ci.CIState(passed=["tests (3.11)"]), "no longer reads red"),
                ([{"head": sm.HEAD, "state": "pending"}], True, None, "CI fix is still to run"),
                ([], True, None, "no CI fix was spent at this head yet")):
            with self.subTest(said=said):
                seen, row, queued = self.review_turn(base_state=base, rows=rows, expired=expired)
                self.assertEqual((seen, row[0], queued), ({}, "waiting", []))
                self.assertIn(said, row[1])
                self.assertNotIn("CI fixes are done", row[1])

    def test_a_base_green_or_red_on_other_checks_leaves_it_the_fixers(self):
        for base in (ci.CIState(passed=["tests (3.11)", "lint"]),
                     ci.CIState(failed=["lint"], passed=["tests (3.11)"]), None):
            with self.subTest(base=base):
                seen, row, queued = self.review_turn(base_state=base)
                self.assertIn("the fixer is taking them first", row[1])
                self.assertEqual(queued, [{"turn_key": ci_fix.KEY}])

    def test_a_head_that_is_not_merge_only_is_the_fixers(self):
        seen, row, queued = self.review_turn(merged=None)
        self.assertEqual(queued, [{"turn_key": ci_fix.KEY}])


class History(unittest.TestCase):
    def setUp(self):
        ci_fix._TESTS_SEEN.clear()         # the per-commit cache is process-wide (#1075)
        self.addCleanup(ci_fix._TESTS_SEEN.clear)

    def test_the_review_after_ci_fixes_is_shown_their_test_changes(self):
        rows = [{"head": "a" * 40, "state": "succeeded", "push_confirmed": 1.0},
                {"head": "b" * 40, "state": "failed", "push_confirmed": None}]
        commits = [{"sha": "c" * 40, "parents": [{"sha": "a" * 40}]}]
        detail = {"files": [{"filename": "tests/test_x.py", "status": "modified",
                             "additions": 1, "deletions": 9},
                            {"filename": "diaktoros/x.py", "status": "modified"}]}
        with mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(gh, "fetch", return_value=(commits, "")), \
                mock.patch.object(gh, "api", return_value=detail):
            text = ci_fix.fix_history(LOOP, 7)
        self.assertIn("weakened, skipped or removed a test", text)
        self.assertIn("`ccccccc` (CI fix of `aaaaaaa`): tests changed: tests/test_x.py "
                      "(modified, +1 -9)", text)
        self.assertNotIn("diaktoros/x.py", text)

    def test_a_commit_already_read_is_not_fetched_again(self):
        # #1075: the commits list is read each turn (it can change); a commit's files never do.
        rows = [{"head": "a" * 40, "state": "succeeded", "push_confirmed": 1.0}]
        commits = [{"sha": "c" * 40, "parents": [{"sha": "a" * 40}]}]
        detail = {"files": [{"filename": "tests/test_x.py", "status": "modified",
                             "additions": 1, "deletions": 9}]}
        with mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(gh, "fetch", return_value=(commits, "")), \
                mock.patch.object(gh, "api", return_value=detail) as api:
            first = ci_fix.fix_history(LOOP, 7)
            second = ci_fix.fix_history(LOOP, 7)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(first, second)
        self.assertIn("tests/test_x.py (modified, +1 -9)", second)

    def test_the_commit_cache_is_bounded_and_drops_the_oldest_first(self):
        detail = {"files": [{"filename": "tests/test_x.py", "status": "modified",
                             "additions": 1, "deletions": 1}]}
        rows = [{"head": "a" * 40, "state": "succeeded", "push_confirmed": 1.0}]

        def read(n):                       # fix_history for the CI-fix commit "<n>" * 40
            commits = [{"sha": str(n) * 40, "parents": [{"sha": "a" * 40}]}]
            with mock.patch.object(ci_fix, "rows", return_value=rows), \
                    mock.patch.object(gh, "fetch", return_value=(commits, "")):
                return ci_fix.fix_history(LOOP, 7)

        with mock.patch.object(ci_fix, "TESTS_SEEN_MAX", 3), \
                mock.patch.object(gh, "api", return_value=detail) as api:
            for n in (1, 2, 3, 4):         # the fourth pushes commit 1 out
                read(n)
            self.assertEqual(api.call_count, 4)
            self.assertEqual(len(ci_fix._TESTS_SEEN), 3)
            for n in (2, 3, 4):            # still cached: no new call
                read(n)
            self.assertEqual(api.call_count, 4)
            read(1)                        # the evicted one is fetched again ...
            self.assertEqual(api.call_count, 5)
            self.assertEqual(len(ci_fix._TESTS_SEEN), 3)
            read(3)                        # ... and it pushed out 2 (the oldest), not 3
            self.assertEqual(api.call_count, 5)
            read(2)
            self.assertEqual(api.call_count, 6)

    def test_an_unreadable_commit_is_asked_again(self):
        rows = [{"head": "a" * 40, "state": "succeeded", "push_confirmed": 1.0}]
        commits = [{"sha": "c" * 40, "parents": [{"sha": "a" * 40}]}]
        with mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(gh, "fetch", return_value=(commits, "")), \
                mock.patch.object(gh, "api", side_effect=[None, {"files": []}]) as api:
            self.assertIn("files could not be read", ci_fix.fix_history(LOOP, 7))
            self.assertIn("no test files changed", ci_fix.fix_history(LOOP, 7))
        self.assertEqual(api.call_count, 2)

    def test_no_ci_fix_push_no_section(self):
        with mock.patch.object(ci_fix, "rows", return_value=[{"head": "a", "state": "failed",
                                                             "push_confirmed": None}]):
            self.assertEqual(ci_fix.fix_history(LOOP, 7), "")

    def test_unreadable_commits_say_so(self):
        rows = [{"head": "a" * 40, "state": "succeeded", "push_confirmed": 1.0}]
        with mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(gh, "fetch", return_value=(None, "HTTP 500")):
            self.assertIn("could not be read", ci_fix.fix_history(LOOP, 7))


class PromptHook(unittest.TestCase):
    def prompt(self, seat):
        from diaktoros import issue_facts
        row = {"seat": seat, "repo": "acme/w", "pr": 7, "head": "a" * 40}
        loop = {**LOOP, "repo": "acme/w", "id": "w", "seats": {}, "reviewers": ["rev"],
                "reviewer_seat": "rev"}
        with mock.patch.object(ci, "read", return_value=ci.CIState(passed=["t"])), \
                mock.patch.object(ci_fix, "fix_history", return_value="\n\nHISTORY-SECTION"), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(gh, "issue_comments_read", return_value=([], "")), \
                mock.patch.object(gh, "pr_url", return_value="https://github.com/acme/w/pull/7"), \
                mock.patch("diaktoros.gate.verdicts", return_value=[{}]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value=None):
            return turn_prompts.isolated_prompt(loop, row, [],
                                                  change=pr_facts.PRChange("R", "D"))

    def test_the_reviewer_is_shown_the_ci_fix_history_and_the_fixer_is_not(self):
        self.assertIn("HISTORY-SECTION", self.prompt("reviewer"))
        self.assertNotIn("HISTORY-SECTION", self.prompt("fixer"))


class CIFixPrompt(unittest.TestCase):
    def test_the_ci_fix_turn_is_told_the_budget_not_the_old_hold(self):
        # #539 replaced "the same job failing again calls a person" with the budget; the prompt
        # must not promise the old behavior.
        from diaktoros import prompts
        text = " ".join(prompts.ISOLATED_CI_FIX.split())
        self.assertNotIn("a person is called", text)
        self.assertIn("a budget of CI-fix turns for the whole PR", text)
        self.assertIn("the review waits for green", text)
        self.assertNotIn("the reviewer reviews the head", text)


class StillRed(unittest.TestCase):
    """The reviewer of a head still red after CI-fix turns is told why it is reviewing it, with
    the failing jobs' logs (#539; the idea came from the fixer's own #574)."""

    def note(self, state, rows):
        loop = {**LOOP, "fix_ci": True}
        with mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(ci_fix, "section", return_value="\n\nLOGS-SECTION"):
            return ci_fix.still_red(loop, state, 7)

    def test_red_after_fixes_says_why_and_carries_the_logs(self):
        text = self.note(RED, [{"head": f"o{i}", "state": "succeeded"} for i in range(3)])
        self.assertIn("CI is still red after 3 CI-fix turn(s)", text)
        self.assertIn("This review counts as a verdict", text)
        self.assertIn("LOGS-SECTION", text)

    def test_green_or_no_fix_turns_says_nothing(self):
        self.assertEqual(self.note(ci.CIState(passed=["t"]), [{"head": "o", "state": "x"}]), "")
        self.assertEqual(self.note(RED, []), "")
        self.assertEqual(self.note(None, [{"head": "o", "state": "x"}]), "")

    def test_the_reviewer_prompt_carries_it(self):
        from diaktoros import issue_facts
        row = {"seat": "reviewer", "repo": "acme/w", "pr": 7, "head": "a" * 40}
        loop = {**LOOP, "repo": "acme/w", "id": "w", "seats": {}, "reviewers": ["rev"],
                "reviewer_seat": "rev"}
        with mock.patch.object(ci, "read", return_value=RED), \
                mock.patch.object(ci_fix, "fix_history", return_value=""), \
                mock.patch.object(ci_fix, "still_red", return_value="\n\nSTILL-RED"), \
                mock.patch.object(issue_facts, "section", return_value=""), \
                mock.patch.object(gh, "pr_url", return_value="https://github.com/acme/w/pull/7"), \
                mock.patch("diaktoros.gate.verdicts", return_value=[{}]), \
                mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value=None):
            text = turn_prompts.isolated_prompt(loop, row, [],
                                                  change=pr_facts.PRChange("R", "D"))
        self.assertIn("STILL-RED", text)


class Stall(fg.Base):
    """While the fixer takes a red head first, the reviewer's silence there is not a stall
    (#539). Adapted from the fixer's #574."""

    def setUp(self):
        super().setUp()
        self.set_push(True)
        self.loop = {**self.loop, "fix_ci": True}

    def sweep(self, rows):
        with mock.patch.object(watch_mode, "TEST", True), \
                mock.patch.object(gate, "hooks_armed", return_value=True), \
                mock.patch.object(watchdog.route_intent, "heal", return_value=[]), \
                mock.patch.object(gh, "open_prs", return_value=[fg.LIVE]), \
                mock.patch.object(gh, "reviews", return_value=[]), \
                mock.patch.object(ci_fix, "rows", return_value=rows), \
                mock.patch.object(watchdog, "retry_pending_breaches"), \
                mock.patch.object(watchdog.routes, "fire"), \
                mock.patch.object(watchdog.observer, "notify"), \
                mock.patch.object(watchdog.observer, "retry", return_value=0), \
                mock.patch.object(watchdog.observer, "flush"):
            return "\n".join(watchdog.sweep_loop(self.loop, self.st))

    def test_a_live_ci_fix_at_the_head_is_not_a_reviewer_stall(self):
        self.sweep([])                                    # arms and observes the head
        watch = self.st.watch()
        watch["heads"]["7"]["observed_at"] = time.time() - 36000
        self.st.watch_save(watch)
        self.assertIn("reviewer never posted a verdict", self.sweep([]))
        for live in ("pending", "running"):
            self.assertNotIn("reviewer never posted a verdict",
                             self.sweep([{"head": fg.HEAD, "state": live}]), live)
        # A CI-fix turn that ended does not excuse the silence, nor does one at another head.
        self.assertIn("reviewer never posted a verdict",
                      self.sweep([{"head": fg.HEAD, "state": "failed"}]))
        self.assertIn("reviewer never posted a verdict",
                      self.sweep([{"head": "b" * 40, "state": "running"}]))


class Setting(rac.Cli):
    """ci_fix_cap moves from every path (#539, the every-setting rule)."""

    # rac.Cli's own tests run in their module; only its init/cli helpers are borrowed here.
    test_init_starts_from_the_form_and_the_flag_wins = None
    test_set_and_apply_move_it = None
    test_setup_hands_init_the_answer = None

    def cap_written(self):
        return json.loads(rac.LOOP_FILE.read_text()).get("ci_fix_cap")

    def test_validation_and_default(self):
        self.assertEqual(config.ci_fix_cap(config.normalize(rac.raw())), 3)
        self.assertEqual(config.ci_fix_cap(config.normalize(rac.raw(ci_fix_cap=5))), 5)
        for bad in (0, 11, "x", True, 2.5):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.normalize(rac.raw(ci_fix_cap=bad))

    def test_form_init_set_apply_and_setup(self):
        self.assertNotIn("ci_fix_cap", settings_form.apply_settings(rac.raw(), {}))
        self.assertEqual(settings_form.apply_settings(rac.raw(), {"ci_fix_cap": "4"})["ci_fix_cap"], 4)
        self.assertIn("ci_fix_cap", settings_form.SETTINGS_SCHEMA)
        rc, out = self.init("--ci-fix-cap", "2")
        self.assertEqual((rc, self.cap_written()), (0, 2), out)
        rc, out = self.cli("set", "--loop", rac.LOOP_ID, "--ci-fix-cap", "5")
        self.assertEqual((rc, self.cap_written()), (0, 5), out)
        rc, out = self.cli("set", "--loop", rac.LOOP_ID, "--ci-fix-cap", "0")
        self.assertEqual((rc, self.cap_written()), (0, None), out)
        rc, out = self.cli("apply", "--loop", rac.LOOP_ID, settings={"ci_fix_cap": "7"})
        self.assertEqual((rc, self.cap_written()), (0, 7), out)
        args = t.parser_for({}).parse_args(["setup", "--repo", t.REPO, "--ci-fix-cap", "6"])
        argv, _ = cli_setup._setup_init_argv(args, t.REPO, rac.LOOP_ID, interactive=False)
        self.assertIn("--ci-fix-cap=6", argv)

    def test_doctor_names_the_budget(self):
        from diaktoros import doctor
        on = config.normalize(rac.raw(fix_ci=True, unattended_fixer_push=True, ci_fix_cap=4))
        self.assertIn("up to 4 CI-fix turn(s) per PR", doctor.check_fix_ci(on).detail)

    def test_operator_surfaces_say_the_red_head_review_waits(self):
        # The hold (#1110): after the budget the review waits for green or a new head; the
        # settings text keeps the fix_ci-off exception (a fixer's PR is still reviewed red).
        from diaktoros import doctor
        on = config.normalize(rac.raw(fix_ci=True, unattended_fixer_push=True, ci_fix_cap=4))
        detail = doctor.check_fix_ci(on).detail
        self.assertIn("the review waits for green or a new head", detail)
        self.assertNotIn("the reviewer reviews it", detail)
        # #1847: `--fix-ci off` does not stop the wait for a review-only PR; it hands a fixer's
        # red head back to the review, as the form and plugin.yaml say.
        self.assertIn("With `--fix-ci off` a fixer's PR is still reviewed red", detail)
        self.assertNotIn("to stop", detail)
        form = settings_form.SETTINGS_SCHEMA["ci_fix_cap"]["description"]
        plugin = (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text()
        for text in (form, plugin):
            self.assertIn("review waits for green or a new head", text)
            self.assertIn("With fix_ci off a fixer's PR is still reviewed red", text)
            self.assertNotIn("before the reviewer reviews a red head", text)


if __name__ == "__main__":
    unittest.main()
