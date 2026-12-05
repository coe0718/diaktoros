"""Prompt rules from post-merge reviews (#512) and the broker's `Not verified:` check."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import broker, prompts  # noqa: E402
from test_reviewer_verdict_only import VerdictOnlyBrokerTests as Base, HEAD  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402


def flat(text: str) -> str:
    return " ".join(text.split())


class FixerRules(unittest.TestCase):
    def test_issue_fix_and_fix_round_carry_rules_1_to_4(self):
        for name in ("ISOLATED_ISSUE_FIX", "ISOLATED_FIXER"):
            text = flat(getattr(prompts, name))
            with self.subTest(prompt=name):
                self.assertIn("**Reuse before writing.**", text)
                self.assertIn("call it or extend it instead of copying it", text)
                self.assertIn("**Test the enforcing entry point.**", text)
                self.assertIn("Removing the call at the entry point must turn a test red", text)
                self.assertIn("**Say what can't fire.**", text)
                self.assertIn("Don't ship it as if it works everywhere", text)
                # Rule 4, from #574: a hold that released a head in two cases explained only one.
                self.assertIn("**Make every path agree.**", text)
                self.assertIn("One rule stated two ways is a bug", text)

    def test_every_fixer_prompt_says_how_to_prove_a_test_fails_without_git(self):
        # #542: the fixer tried `git stash` in /work (no git), could not prove its test, and lost
        # the turn. One text, in the fix-round, issue-fix and CI-fix prompts.
        proof = flat(prompts.no_git_proof(""))
        self.assertIn("copy it aside", proof)
        for name in ("ISOLATED_FIXER", "ISOLATED_ISSUE_FIX", "ISOLATED_CI_FIX"):
            with self.subTest(prompt=name):
                self.assertIn(proof, flat(getattr(prompts, name)))
        source = (Path(prompts.__file__)).read_text()
        self.assertEqual(source.count("has no git (no `stash`"), 1)

    def test_every_fixer_prompt_says_not_to_squeeze_code_under_a_size_limit(self):
        # #1349: a repository's size ratchet asks for a split; a fixer that compresses code to fit
        # hides that. One text, in all three fixer prompts. A function over its limit the fixer
        # splits into a helper, a file is a maintainer's call: the fix round and issue fix publish
        # and say so, a CI fix with nothing else red doesn't push. Before that a function's
        # growth stopped the CI fix too, and the PR sat red for a maintainer (#1707, #1717).
        rule = "**Don't squeeze code under a size limit.**"
        for name in ("ISOLATED_FIXER", "ISOLATED_ISSUE_FIX", "ISOLATED_CI_FIX",
                     "ISOLATED_CONFLICT"):      # the merge turn writes code too (#1448)
            with self.subTest(prompt=name):
                text = flat(getattr(prompts, name))
                self.assertIn(rule, text)
                self.assertIn("never raise or add a baseline to get under a limit", text)
                # #1737: a rename or move makes a function new under its new name, and the size
                # check asks for its entry to move; the rule says that edit is the one allowed.
                self.assertIn("when you rename or move a baselined function, move its entry to "
                              "the new name, at the same value", text)
                # #1737: a function that cannot be split keeping its behaviour has a way out.
                self.assertIn("A function you can't split without changing what it does is "
                              "handled as a file is, naming the function.", text)
                self.assertIn("Split a **function** that is over its limit: move one cohesive part "
                              "of it", text)
                self.assertIn("keep the behaviour and output exactly the same", text)
                self.assertIn("A **file** over its limit is different: splitting it moves code "
                              "between modules, which is a maintainer's call.", text)
                self.assertIn("which file is over which limit", text)
                self.assertNotIn("file or function is over which limit", text)
        self.assertIn("When a file is over its limit, write the change as you otherwise would, "
                      "publish it, and say in your answers", flat(prompts.ISOLATED_FIXER))
        self.assertIn("publish it, and say in the PR description", flat(prompts.ISOLATED_ISSUE_FIX))
        self.assertIn("When a file over its limit is the only failure, do not push",
                      flat(prompts.ISOLATED_CI_FIX))
        source = (Path(prompts.__file__)).read_text()
        self.assertEqual(source.count("Don't squeeze code under a size limit"), 1)

    def test_the_rules_are_written_once(self):
        # Rule 1 applied to the rules themselves: one text both prompts are built from, so the
        # issue-fix and fix-round copies cannot drift apart.
        source = (Path(prompts.__file__)).read_text()
        self.assertEqual(source.count("Six rules for the code you write"), 1)
        self.assertIn(prompts.code_rules("fix", "your answers"), prompts.ISOLATED_FIXER)
        self.assertIn(prompts.code_rules("issue", "the PR description"), prompts.ISOLATED_ISSUE_FIX)

    def test_the_decline_help_names_a_function_that_cannot_be_split_2883(self):
        # #2883: a CI fix declines `size-limit` for a function it can't split keeping what it
        # does (#1737), as for a file; the client's --help said a file only.
        from diaktoros import broker_client
        text = flat(broker_client._parser().format_help())
        self.assertIn("size-limit: only a file over its size limit, or a function over one you "
                      "cannot split without changing what it does, fails", text)


class ReviewerRule(unittest.TestCase):
    def test_reviewer_makes_the_three_checks_tests_rarely_make(self):
        # From #574: two paths that disagreed, a wait on a sweep that might not run, and a commit
        # filter that took in commits it should have left out. None was caught by its own tests.
        text = flat(prompts.ISOLATED_REVIEWER)
        self.assertIn("**Every path agrees.**", text)
        self.assertIn("**A wait has an end.**", text)
        self.assertIn("say what happens if it is late or never runs", text)
        self.assertIn("**A filter leaves out what it should.**", text)
        self.assertIn("name one thing it must leave out and check that it does", text)

    def test_reviewer_prompt_states_the_compare_cap(self):
        # #936: findings.changed_files takes the whole PR as changed once a compare lists 300
        # files; the prompt must not tell the reviewer to label those findings `missed earlier`.
        from diaktoros import findings
        text = flat(prompts.ISOLATED_REVIEWER)
        self.assertIn(f"cuts a compare's file list at {findings.COMPARE_FILES_CAP} files", text)
        self.assertIn("any file in the whole PR counts as changed that round", text)

    def test_reviewer_prompt_states_the_listing_limit_exception(self):
        # #1555: past gh.PR_FILES_LISTING_LIMIT files the fallback lists only a prefix, so the
        # prompt must let the reviewer mark a finding beyond it `missed earlier`.
        from diaktoros import gh
        text = flat(prompts.ISOLATED_REVIEWER)
        self.assertEqual(gh.PR_FILES_LISTING_LIMIT, 3000)
        self.assertIn("a PR past GitHub's 3,000-file listing limit", text)
        self.assertIn("a new finding on a file beyond them is refused unless it says `missed earlier`", text)

    def test_listing_limit_exception_only_where_the_compare_reaches_the_cap(self):
        # #1697: findings.changed_files uses the capped PR listing only when the round's compare
        # reaches COMPARE_FILES_CAP; under it the compare's own list counts, past 3,000 or not.
        # The prompt and docs/concepts.md must not ask for `missed earlier` in that case.
        from pathlib import Path
        from unittest import mock
        from diaktoros import findings, gh
        text = flat(prompts.ISOLATED_REVIEWER)
        self.assertIn("The one exception is a round whose list reaches 300 in a PR past GitHub's "
                      "3,000-file listing limit", text)
        self.assertIn("A round whose list stays under 300 counts its own files, past 3,000 or not, "
                      "so a finding on one of them needs no marker", text)
        concepts = flat((Path(__file__).resolve().parents[1] / "docs" / "concepts.md").read_text())
        self.assertIn("needs `missed earlier` only when that round's compare reached 300 files", concepts)
        self.assertNotIn("still needs `missed earlier` (the host cannot tell", concepts)
        # The behaviour the texts describe: a short compare is used as is, the listing unread.
        loop = {"repo": "o/r"}
        with mock.patch.object(gh, "api", return_value={"files": [{"filename": "far.py"}]}), \
                mock.patch.object(gh, "pr_files_read", side_effect=AssertionError("read")):
            self.assertEqual(findings.changed_files(loop, 1, "a" * 40, "b" * 40), {"far.py"})

    def test_reviewer_prompt_demands_the_line(self):
        text = flat(prompts.ISOLATED_REVIEWER)
        self.assertIn("`Not verified:` line", text)
        self.assertIn("Not verified: nothing", text)
        self.assertIn("The broker refuses a review without the line", text)

    def test_line_detection(self):
        ok = ("Not verified: nothing", "x\nNot verified: didn't run the sweep\n",
              "**Not verified:** the broker path", "- Not verified: x")
        for body in ok:
            with self.subTest(body=body):
                self.assertTrue(broker.has_not_verified(body))
        for body in ("", "reviewed", "Not verified:", "Not verified:\n", "I Not verified: x"):
            with self.subTest(body=body):
                self.assertFalse(broker.has_not_verified(body))


class BrokerEntryPoint(Base):
    """Drives the RunBroker `review` operation, the enforcing entry point."""

    def test_review_without_line_refused_then_resubmitted_with_it(self):
        server = self.start(broker_ipc.RunScope(broker_ipc.__dict__.get("REPO", "acme/widgets"),
                                                7, HEAD, "reviewer", "fix-7"))
        refused = self.send(server, "APPROVE", body="looks fine")
        self.assertFalse(refused["ok"])
        self.assertIn("Not verified:", refused["error"])
        self.assertEqual(self.posts, [])
        self.assertFalse(server.completed)
        ok = self.send(server, "APPROVE", body="looks fine\nNot verified: nothing")
        self.assertTrue(ok["ok"])
        self.assertEqual(len(self.posts), 1)


# Don't re-run the inherited tests under this class.
for _name in [n for n in dir(Base) if n.startswith("test_")]:
    setattr(BrokerEntryPoint, _name, None)

if __name__ == "__main__":
    unittest.main()
