"""``wizard_steps``: the first-run wizard's steps as data (#2857).

The list is what both faces render, so what is pinned here is what a face may rely on: the order,
that every answer has a flag of its own, what counts as an answer, and that the whole list is
plain data a page can be sent.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import commands_doc  # noqa: E402
from diaktoros import wizard_steps  # noqa: E402
from diaktoros.cli import try_command  # noqa: E402


class Steps(unittest.TestCase):
    def test_the_ladder_is_the_host_check_then_one_review_then_the_loop(self):
        self.assertEqual([s.key for s in wizard_steps.STEPS],
                         ["preflight", "try", "review", "fix", "finish", "loop"])
        self.assertEqual([s.verb for s in wizard_steps.STEPS],
                         ["", "try", "setup", "setup", "set", "setup"])
        self.assertEqual((wizard_steps.after("fix").key, wizard_steps.after("finish").key),
                         ("finish", "loop"))
        self.assertEqual(wizard_steps.after("preflight").key, "try")
        self.assertEqual(wizard_steps.after("try").key, "review")
        self.assertEqual(wizard_steps.after("review").key, "fix")
        self.assertIsNone(wizard_steps.after("loop"))

    def test_the_host_check_asks_nothing_and_a_review_asks_three_things(self):
        self.assertEqual(wizard_steps.step("preflight").asks, ())
        asks = wizard_steps.step("try").asks
        # The token is asked before the number: with it a face can show what there is to pick.
        self.assertEqual([a.key for a in asks if not a.optional], ["repo", "token", "pr"])
        self.assertEqual([a.key for a in asks if a.listed], ["pr"])
        self.assertEqual([a.key for a in asks if a.optional], ["reviewer_profile"])
        self.assertEqual([a.key for a in asks if a.secret], ["token"])

    def test_every_answer_is_a_flag_of_its_own_that_the_verb_also_takes(self):
        verbs = commands_doc.verbs(commands_doc.parser())
        for found in wizard_steps.STEPS:
            flags = [ask.flag for ask in found.asks]
            self.assertEqual(len(set(flags)), len(flags))
            for ask in found.asks:
                for verb in ("start", found.verb):
                    known = {flag for action in verbs[verb]._actions
                             for flag in action.option_strings}
                    self.assertIn(ask.flag, known, (verb, ask.key))
        self.assertFalse([a.flag for a in wizard_steps.step("try").asks
                          if a.secret and "file" not in a.flag],
                         "a secret's flag names a file, never the secret")

    def test_what_counts_as_an_answer(self):
        repo, token, pull, profile = wizard_steps.step("try").asks
        for text in ("acme/widgets", "a/b", "A-1_x/_y.z", " acme/widgets "):
            self.assertEqual(wizard_steps.problem(repo, text), "", text)
        for text in ("", "acme", "acme/", "/widgets", "acme/widgets/x", "acme widgets/x",
                     "github.com/acme", "a.b/c", "-x/y", None):
            self.assertIn("owner/name", wizard_steps.problem(repo, text), text)
        for text in ("1", "123", " 7 "):
            self.assertEqual(wizard_steps.problem(pull, text), "", text)
        for text in ("", "0", "-1", "1.5", "#7", "seven", "٧", None):
            self.assertIn("its number", wizard_steps.problem(pull, text), text)
        self.assertEqual(wizard_steps.problem(token, "anything"), "")
        self.assertEqual(wizard_steps.problem(token, "  "), "nothing was given")
        self.assertEqual(wizard_steps.problem(profile, "vex"), "")
        # the wizard and the verb agree on what a repository is
        self.assertEqual(wizard_steps.REPO.pattern, try_command.REPO.pattern)

    def test_a_pull_requests_address_answers_two_questions(self):
        both = {"repo": "acme/widgets", "pr": "7"}
        for text in ("https://github.com/acme/widgets/pull/7", "github.com/acme/widgets/pull/7",
                     "http://www.GitHub.com/acme/widgets/pull/7/files#diff-1",
                     "https://github.com/acme/widgets/pull/7?w=1", " acme/widgets#7 "):
            self.assertEqual(wizard_steps.read_target(text), both, text)
        for text, found in (("acme/widgets", {"repo": "acme/widgets"}),
                            ("https://github.com/acme/widgets", {"repo": "acme/widgets"}),
                            ("https://github.com/acme/widgets.git", {"repo": "acme/widgets"}),
                            ("https://github.com/acme/widgets/issues/3", {"repo": "acme/widgets"}),
                            ("7", {"pr": "7"}), ("#7", {"pr": "7"}),
                            ("https://gitlab.com/acme/widgets/pull/7",
                             {"repo": "https://gitlab.com/acme/widgets/pull/7"}),
                            ("#seven", {"repo": "#seven"})):
            self.assertEqual(wizard_steps.read_target(text), found, text)
        repo, _token, pull = wizard_steps.step("try").asks[:3]
        self.assertIs(repo.read, wizard_steps.read_target)
        self.assertIs(pull.read, wizard_steps.read_target)
        # what an address gives is still checked: another host's is not a repository
        self.assertTrue(wizard_steps.problem(repo, "https://gitlab.com/acme/widgets/pull/7"))

    def test_what_the_loop_step_says_it_needs_names_flags_setup_really_has(self):
        loop = wizard_steps.step("loop")
        known = {flag for action in commands_doc.verbs(commands_doc.parser())["setup"]._actions
                 for flag in action.option_strings}
        self.assertTrue(loop.covers)
        self.assertEqual([flag for flag in loop.covers if flag not in known], [])
        self.assertEqual(loop.covers, tuple(f for _p, flags in wizard_steps.LOOP_NEEDS for f in flags))
        for phrase, flags in wizard_steps.LOOP_NEEDS:
            self.assertIn(phrase, loop.needs)
            self.assertTrue(flags, phrase)

    def test_what_the_fix_step_hands_setup_names_flags_setup_really_has(self):
        fix = wizard_steps.step("fix")
        known = {flag for action in commands_doc.verbs(commands_doc.parser())["setup"]._actions
                 for flag in action.option_strings}
        self.assertEqual([flag for flag in fix.covers if flag not in known], [])
        self.assertEqual(fix.covers, tuple(f for _p, flags in wizard_steps.FIX_NEEDS for f in flags))
        for flag in ("--add-fixer", "--id", "--fixer", "--fixer-token", "--fixer-profile"):
            self.assertIn(flag, fix.covers)
        for phrase, _flags in wizard_steps.FIX_NEEDS:
            self.assertIn(phrase, fix.needs)
        token, profile = fix.asks
        self.assertTrue(token.secret)             # never echoed, stored by a face, or an argument
        self.assertIn("write access", token.why)
        self.assertEqual(wizard_steps.problem(profile, "fixer-1"), "")
        for wrong in ("", "Fixer", "-p", "a b", "../x"):
            self.assertTrue(wizard_steps.problem(profile, wrong), wrong)

    def test_what_the_review_step_hands_setup_names_flags_setup_really_has(self):
        review = wizard_steps.step("review")
        known = {flag for action in commands_doc.verbs(commands_doc.parser())["setup"]._actions
                 for flag in action.option_strings}
        self.assertEqual([flag for flag in review.covers if flag not in known], [])
        self.assertEqual(review.covers,
                         tuple(f for _p, flags in wizard_steps.REVIEW_NEEDS for f in flags))
        for flag in ("--no-fixer", "--ingress", "--reviewer-token", "--read-token-file"):
            self.assertIn(flag, review.covers)
        for phrase, _flags in wizard_steps.REVIEW_NEEDS:
            self.assertIn(phrase, review.needs)
        token, author = review.asks
        self.assertEqual((token.secret, author.optional), (True, True))
        self.assertEqual(wizard_steps.problem(author, "mona-2"), "")
        for text in ("", "a b", "-x", "acme/widgets", "x" * 40):
            self.assertIn("a GitHub login is", wizard_steps.problem(author, text), text)

    def test_the_list_can_be_sent_to_a_page_as_it_is(self):
        sent = json.loads(json.dumps(wizard_steps.describe()))
        self.assertEqual([s["key"] for s in sent], [s.key for s in wizard_steps.STEPS])
        self.assertEqual(sent[1]["asks"][1], {
            "key": "token", "flag": "--token-file", "question": "GitHub token that can read it",
            "why": wizard_steps.step("try").asks[1].why, "secret": True, "optional": False,
            "listed": False})
        self.assertEqual([a["key"] for a in sent[1]["asks"] if a["listed"]], ["pr"])
        for found in sent:
            self.assertEqual(set(found), {"key", "title", "needs", "result", "verb", "asks"})
            self.assertTrue(found["title"] and found["needs"] and found["result"])


class Finish(unittest.TestCase):
    """The rung after "fix" (#3378), in ``STEPS`` now that the desktop page has it too."""

    def test_its_answers_are_flags_of_start_and_of_the_verb_that_does_it(self):
        verbs = commands_doc.verbs(commands_doc.parser())
        finish = wizard_steps.FINISH
        self.assertEqual((finish.key, finish.verb), ("finish", "set"))
        self.assertIs(wizard_steps.step("finish"), finish)
        for verb in ("start", "set"):
            known = {flag for action in verbs[verb]._actions for flag in action.option_strings}
            for ask in finish.asks:
                self.assertIn(ask.flag, known, (verb, ask.key))
        known = {flag for action in verbs["set"]._actions for flag in action.option_strings}
        self.assertTrue(finish.covers)
        self.assertEqual([flag for flag in finish.covers if flag not in known], [])
        self.assertEqual(finish.covers, tuple(f for _p, flags in wizard_steps.FINISH_NEEDS for f in flags))

    def test_no_answer_of_it_is_a_secret_and_each_may_be_declined(self):
        for ask in wizard_steps.FINISH.asks:
            self.assertFalse(ask.secret, ask.key)
            self.assertTrue(ask.optional, ask.key)
        self.assertEqual(wizard_steps.problem(wizard_steps.FINISH.asks[0], "arbiter"), "")
        self.assertTrue(wizard_steps.problem(wizard_steps.FINISH.asks[0], "Bad Name"))
        keys = [ask.key for step in wizard_steps.STEPS for ask in step.asks]
        self.assertEqual(keys.count(wizard_steps.FINISH.asks[0].key), 1)     # a flag of start once


if __name__ == "__main__":
    unittest.main()
