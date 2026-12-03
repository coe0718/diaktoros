"""#538: an `Interactions:` line on every review of a PR that touches the broker, gate or check
paths, decided by the host from the PR's file list and enforced by the live ``RunBroker``."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import broker, gh, prompts  # noqa: E402
from diaktoros.broker import ipc as broker_ipc  # noqa: E402
from test_reviewer_verdict_only import VerdictOnlyBrokerTests as Base, HEAD, REPO  # noqa: E402

BODY = "looks fine\nNot verified: nothing"
WITH = "looks fine\nInteractions: runs after ci.approval_refusal; neither refuses the other\n" \
       "Not verified: nothing"
# The heading form the prompt asks for: the label alone, the list on the lines below (vex F1).
HEADED = "looks fine\nInteractions:\n- CI runs first; no conflict\nNot verified: nothing"
# Lines that open another section, so a bare `Interactions:` label right above them is empty
# (vex F3): the Requirements heading in its plain, bold and `#` forms, other review sections,
# a verdict word and a finding line.
CI_SECTIONS = ("CI at this head", "What the CI checks at this head cover", "Per-test results")
EMPTY_BELOW = ("Requirements", "**Requirements**", "Requirements:", "## Requirements",
               "Requirements (all met)", "Issues filed", "**Verification**", "Verification:",
               "REQUEST_CHANGES", "F3 [correctness]: x.py:1: wrong", "F2: fixed",
               # #2772: the CI sections the review prompt names, in their plain form too.
               *CI_SECTIONS, "CI at this head:", "**CI at this head**")


def flat(text: str) -> str:
    return " ".join(text.split())


class Rule(unittest.TestCase):
    def test_line_detection(self):
        for body in (WITH, "**Interactions:** none, docs only", "- Interactions: x"):
            with self.subTest(body=body):
                self.assertTrue(broker.has_interactions(body))
        for body in (HEADED, "## Interactions:\n\n1. gate runs first", "**Interactions:**\n- x"):
            with self.subTest(body=body):
                self.assertTrue(broker.has_interactions(body))
        for body in ("", "Interactions:", "Interactions:\n", "no Interactions: here",
                     "Interactions:\nNot verified: nothing", "Interactions:\n\n## Verdict\nok"):
            with self.subTest(body=body):
                self.assertFalse(broker.has_interactions(body))
        # vex F3: an empty label followed by another section's heading, in the plain or bold
        # form the prompts use, is still empty.
        for below in EMPTY_BELOW:
            with self.subTest(below=below):
                self.assertFalse(broker.has_interactions(f"ok\nInteractions:\n{below}\n- met"))
        # A list of checks below the label still counts (F1 stays fixed).
        for below in ("- requirements check runs after; no conflict",
                      "Requirements checks run after this one; no conflict",
                      "**ci.approval_refusal** runs first; no conflict"):
            with self.subTest(below=below):
                self.assertTrue(broker.has_interactions(f"ok\nInteractions:\n{below}"))

    def test_the_ci_sections_are_the_prompts(self):
        # #2772: the labels the broker ends an empty section on are the ones the prompt names,
        # so a renamed section in the prompt fails here rather than turning a label into content.
        for name in CI_SECTIONS:
            with self.subTest(name=name):
                self.assertIn(f"**{name}**", prompts.ISOLATED_REVIEWER)

    def test_prompt_names_every_path_the_broker_checks(self):
        # One rule, stated once in code and once to the seat: they must name the same paths.
        text = flat(prompts.ISOLATED_REVIEWER)
        for path in broker.INTERACTION_PATHS:
            with self.subTest(path=path):
                self.assertIn(f"`{path}`", text)
        self.assertIn("`Interactions:` heading", text)
        self.assertIn("deadlock", text)


class Entry(Base):
    """Drives the RunBroker `review` operation, the enforcing entry point."""

    def review(self, files, verdict, body):
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        with mock.patch.object(gh, "pr_files_read", return_value=(files, "")):
            return server, self.send(server, verdict, body=body)

    def test_broker_path_review_without_interactions_is_refused(self):
        for path in ("diaktoros/broker/ipc.py", "diaktoros/gate/decisions.py",
                     "diaktoros/findings.py", "scripts/gate_reviewer.py", "scripts/watchdog.py"):
            with self.subTest(path=path):
                self.posts.clear()
                server, got = self.review([{"filename": "src/lib.rs"}, {"filename": path}],
                                          "APPROVE", BODY)
                self.assertFalse(got["ok"], got)
                self.assertIn("Interactions:", got["error"])
                self.assertIn(path, got["error"])
                self.assertEqual(self.posts, [])
                self.assertFalse(server.completed)

    def test_the_refusal_says_the_paths_match_in_any_repository(self):
        # #2765: the list is this plugin's layout, but it is matched by path alone, so a loop
        # over another repository is refused for a file there too. The refusal, and the prompt
        # that states the rule to the seat, say so, and that `Interactions: none` answers it.
        _, got = self.review([{"filename": "src/ci.py"}, {"filename": "diaktoros/ci.py"}],
                             "APPROVE", BODY)
        error = flat(got["error"])
        self.assertIn("diaktoros/ci.py", error)
        self.assertNotIn("src/ci.py", error)
        for text in (error, flat(prompts.ISOLATED_REVIEWER)):
            with self.subTest(text=text[:40]):
                self.assertIn("any repository", text)
                self.assertIn("unrelated", text)
                self.assertIn("`Interactions: none`", text)

    def test_request_changes_needs_it_too(self):
        _, got = self.review([{"filename": "diaktoros/ci.py"}], "REQUEST_CHANGES",
                             "F1 [correctness]: diaktoros/ci.py:1: wrong\n" + BODY)
        self.assertFalse(got["ok"], got)
        self.assertIn("Interactions:", got["error"])

    def test_a_renamed_away_broker_path_counts(self):
        _, got = self.review([{"filename": "diaktoros/x.py",
                               "previous_filename": "diaktoros/safe_push.py"}], "APPROVE", BODY)
        self.assertIn("Interactions:", got.get("error", ""))

    def resubmit(self, files, first, second):
        """Send ``first`` then ``second`` to one broker for a PR listing ``files``: a refused
        review leaves the capability unspent, so the seat may resubmit in the same turn."""
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        with mock.patch.object(gh, "pr_files_read", return_value=(files, "")):
            first_got = self.send(server, "APPROVE", body=first)
            return first_got, self.send(server, "APPROVE", body=second)

    def test_broker_path_review_with_interactions_goes_through(self):
        # Same broker, same PR: refused without the line (so the check is live), then the same
        # review with it goes through. Without the check the first send posts, and this is red.
        for body in (WITH, HEADED):
            with self.subTest(body=body):
                self.posts.clear()
                refused, got = self.resubmit([{"filename": "diaktoros/broker/__init__.py"}],
                                             BODY, body)
                self.assertFalse(refused["ok"], refused)
                self.assertIn("Interactions:", refused["error"])
                self.assertTrue(got["ok"], got)
                self.assertEqual([p["event"] for p in self.posts], ["APPROVE"])

    def test_heading_with_the_list_below_goes_through(self):
        # vex F1: the prompt's heading-and-list form, through the broker, on a broker-path PR.
        _, got = self.review([{"filename": "diaktoros/ci.py"}], "APPROVE", HEADED)
        self.assertTrue(got["ok"], got)
        self.assertEqual([p["event"] for p in self.posts], ["APPROVE"])

    def test_empty_heading_before_requirements_is_refused(self):
        # vex F3: `Interactions:` with a plain or bold `Requirements` heading right below it is
        # an empty section; the live broker refuses it and posts nothing.
        for below in ("Requirements", "**Requirements**", "CI at this head"):    # #2772
            with self.subTest(below=below):
                self.posts.clear()
                server, got = self.review([{"filename": "diaktoros/ci.py"}], "APPROVE",
                                          f"ok\nInteractions:\n{below}\n- met\n"
                                          "Not verified: nothing")
                self.assertFalse(got["ok"], got)
                self.assertIn("Interactions:", got["error"])
                self.assertEqual(self.posts, [])
                self.assertFalse(server.completed)

    def test_other_paths_need_no_line(self):
        # The same body is refused once a listed path joins the diff (the check is live: this
        # goes red without it); on the other paths alone it goes through.
        _, control = self.review([{"filename": "diaktoros/prompts.py"},
                                  {"filename": "diaktoros/merge_check.py"}], "APPROVE", BODY)
        self.assertFalse(control["ok"], control)
        self.assertIn("diaktoros/merge_check.py", control["error"])
        self.assertEqual(self.posts, [])
        _, got = self.review([{"filename": "diaktoros/prompts.py"},
                              {"filename": "scripts/observe.py"}], "APPROVE", BODY)
        self.assertTrue(got["ok"], got)
        self.assertEqual(len(self.posts), 1)

    def test_unreadable_file_list_refuses_without_the_line(self):
        server = self.start(broker_ipc.RunScope(REPO, 7, HEAD, "reviewer", "fix-7"))
        with mock.patch.object(gh, "pr_files_read", return_value=(None, "HTTP 500")):
            got = self.send(server, "APPROVE", body=BODY)
        self.assertFalse(got["ok"], got)
        self.assertIn("could not be read", got["error"])
        self.assertEqual(self.posts, [])


# Don't re-run the inherited tests under this class.
for _name in [n for n in dir(Base) if n.startswith("test_")]:
    setattr(Entry, _name, None)

if __name__ == "__main__":
    unittest.main()
