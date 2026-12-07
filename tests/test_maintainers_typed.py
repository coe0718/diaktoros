"""#2941 review, round 3 (F8): typed maintainers are split on commas and checked.

A loop file's entries load as literals (F6, F2), but text typed into ``init``, ``setup`` or
``triage --maintainer`` is what ``set --maintainer`` and the settings form take: comma-separated
logins. ``--maintainer alice,bob`` lists alice and bob, so both reach the seats and a stranger
does not; a value that is not logins is refused and writes nothing.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_tests as t  # noqa: E402
import test_human_paths as thp  # noqa: E402
import test_triage_cli as ttc  # noqa: E402
from diaktoros import config, gh, issue_facts  # noqa: E402
from diaktoros.cli import setup_command as cli_setup  # noqa: E402


def heard(loop: dict) -> list[str]:
    """Whose comments on an issue reach the seats: alice's, bob's and a stranger's posted."""
    said = [{"user": {"login": login}, "created_at": f"2026-12-07T00:00:0{i}Z", "body": login}
            for i, login in enumerate(("Alice", "bob", "stranger"))]
    with mock.patch.object(gh, "issue_comments_read", return_value=(said, "")):
        got, _ = issue_facts.maintainer_comments(loop, 1222)
    return [body for _, _, body in got]


class InitAndSetup(unittest.TestCase):
    setUpClass = classmethod(thp.Cli.setUpClass.__func__)
    tearDownClass = classmethod(thp.Cli.tearDownClass.__func__)
    setUp = thp.Cli.setUp
    cli = thp.Cli.cli
    init = thp.Cli.init

    def written(self) -> list:
        return json.loads(thp.LOOP_FILE.read_text()).get("maintainers", [])

    def test_init_splits_a_typed_list_and_both_logins_reach_the_seats(self):
        rc, out = self.init("--maintainer", "Alice,Bob", "--maintainer", " carol ")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["alice", "bob", "carol"])
        self.assertEqual(heard(config.load_id(thp.LOOP_ID)), ["Alice", "bob"])

    def test_init_refuses_a_typed_value_that_is_not_logins(self):
        for bad in ("a,,b", "a b", "x,X"):
            with self.subTest(bad=bad):
                thp.LOOP_FILE.unlink(missing_ok=True)
                rc, out = self.init("--maintainer", bad)
                self.assertEqual(rc, 2, out)
                self.assertFalse(thp.LOOP_FILE.exists(), "a refusal writes no loop file")

    def test_setup_hands_init_each_typed_login(self):
        args = t.parser_for().parse_args(["setup", "--repo", t.REPO, "--maintainer", "Alice,Bob"])
        argv, _ = cli_setup._setup_init_argv(args, t.REPO, thp.LOOP_ID, interactive=False)
        self.assertEqual([a for a in argv if a.startswith("--maintainer")],
                         ["--maintainer=Alice", "--maintainer=Bob"])


class Triage(unittest.TestCase):
    setUpClass = classmethod(ttc.TriageVerb.setUpClass.__func__)
    tearDownClass = classmethod(ttc.TriageVerb.tearDownClass.__func__)
    setUp = ttc.TriageVerb.setUp
    cli = ttc.TriageVerb.cli
    enable = ttc.TriageVerb.enable

    def test_triage_splits_a_typed_list_with_a_fix_label(self):
        rc, out = self.enable("--fix-label", "agent-fix", "--maintainer", "Alice,Bob")
        self.assertEqual(rc, 0, out)
        loop = config.load_id(ttc.LOOP_ID)
        self.assertEqual(config.listed_maintainers(loop), ["alice", "bob"])
        self.assertEqual(heard(loop), ["Alice", "bob"])

    def test_triage_refuses_a_typed_value_that_is_not_logins(self):
        self.assertEqual(self.enable("--maintainer", "owner")[0], 0)
        rc, out = self.enable("--fix-label", "agent-fix", "--maintainer", "a,,b")
        self.assertEqual(rc, 2, out)
        self.assertIn("nothing changed", out)
        self.assertEqual(config.listed_maintainers(config.load_id(ttc.LOOP_ID)), ["owner"])


if __name__ == "__main__":
    unittest.main()
