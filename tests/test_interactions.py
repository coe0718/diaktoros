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


def flat(text: str) -> str:
    return " ".join(text.split())


class Rule(unittest.TestCase):
    def test_line_detection(self):
        for body in (WITH, "**Interactions:** none, docs only", "- Interactions: x"):
            with self.subTest(body=body):
                self.assertTrue(broker.has_interactions(body))
        for body in ("", "Interactions:", "Interactions:\n", "no Interactions: here"):
            with self.subTest(body=body):
                self.assertFalse(broker.has_interactions(body))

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

    def test_request_changes_needs_it_too(self):
        _, got = self.review([{"filename": "diaktoros/ci.py"}], "REQUEST_CHANGES",
                             "F1 [correctness]: diaktoros/ci.py:1: wrong\n" + BODY)
        self.assertFalse(got["ok"], got)
        self.assertIn("Interactions:", got["error"])

    def test_a_renamed_away_broker_path_counts(self):
        _, got = self.review([{"filename": "diaktoros/x.py",
                               "previous_filename": "diaktoros/safe_push.py"}], "APPROVE", BODY)
        self.assertIn("Interactions:", got.get("error", ""))

    def test_broker_path_review_with_interactions_goes_through(self):
        _, got = self.review([{"filename": "diaktoros/broker/__init__.py"}], "APPROVE", WITH)
        self.assertTrue(got["ok"], got)
        self.assertEqual([p["event"] for p in self.posts], ["APPROVE"])

    def test_other_paths_need_no_line(self):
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
