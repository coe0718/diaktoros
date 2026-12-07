"""#2941 review, round 3 (F8): typed maintainers are split on commas and checked.

A loop file's entries load as literals (F6, F2), but text typed into ``init``, ``setup``,
``triage --maintainer`` or ``apply``'s settings form is what ``set --maintainer`` takes:
comma-separated logins, checked (round 4: ``setup`` hands ``init`` the text as typed, and
``apply`` checks it too, F8 and F9). ``--maintainer alice,bob`` lists alice and bob, so both reach the seats and a stranger
does not; a value that is not logins is refused and writes nothing.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_human_paths as thp  # noqa: E402
import test_setup as ts  # noqa: E402
import test_triage_cli as ttc  # noqa: E402
from diaktoros import config, gh, issue_facts, runtime_detect  # noqa: E402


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
                rc, out = self.init(settings={"maintainers": bad})      # the form's text too
                self.assertEqual(rc, 2, out)
                self.assertFalse(thp.LOOP_FILE.exists())

    def test_apply_checks_typed_text_and_a_refusal_leaves_the_file_unchanged(self):
        self.assertEqual(self.init("--maintainer", "owner")[0], 0)
        for bad in ("a,,b", "a b", "x,X", ","):
            with self.subTest(bad=bad):
                rc, out = self.cli("apply", "--loop", thp.LOOP_ID, settings={"maintainers": bad})
                self.assertEqual(rc, 2, out)
                self.assertEqual(self.written(), ["owner"])
        rc, out = self.cli("apply", "--loop", thp.LOOP_ID, settings={"maintainers": "Alice, Bob"})
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["alice", "bob"])
        self.assertEqual(heard(config.load_id(thp.LOOP_ID)), ["Alice", "bob"])


class Setup(unittest.TestCase):
    """``setup`` hands ``init`` what was typed, so ``init`` splits and checks it."""
    setUpClass = classmethod(ts.Setup.setUpClass.__func__)
    tearDownClass = classmethod(ts.Setup.tearDownClass.__func__)
    setUp = ts.Setup.setUp
    recorder = ts.Setup.recorder
    setup_cli = ts.Setup.setup_cli
    flags = ts.Setup.flags

    def written(self) -> list:
        return json.loads(ts.LOOP_FILE.read_text()).get("maintainers", [])

    def test_a_typed_list_is_split_and_both_logins_reach_the_seats(self):
        rc, out = self.setup_cli(*self.flags("--maintainer", "Alice,Bob"))
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["alice", "bob"])
        self.assertEqual(heard(config.load_id(ts.LOOP_ID)), ["Alice", "bob"])

    def test_a_bad_typed_value_is_refused_and_never_falls_back_to_the_form(self):
        runtime = runtime_detect.path()
        for bad in ("a,,b", ",", "a b"):
            with self.subTest(bad=bad):
                runtime.unlink(missing_ok=True)
                rc, out = self.setup_cli(*self.flags("--maintainer", bad),
                                         settings={"maintainers": "default-owner"})
                self.assertEqual(rc, 2, out)
                self.assertFalse(ts.LOOP_FILE.exists(), "a refusal installs nothing")
                self.assertFalse(runtime.exists(), "nor writes the shared runtime file")

    def test_a_refusal_leaves_an_existing_runtime_file_as_it_was(self):
        runtime = runtime_detect.path()
        runtime.parent.mkdir(parents=True, exist_ok=True)
        runtime.write_bytes(b'{"kept": "another loop\'s paths"}\n')
        for flags, settings in ((("--maintainer", "a,,b"), {}),
                                ((), {"maintainers": "x, X"})):
            with self.subTest(flags=flags, settings=settings):
                rc, out = self.setup_cli(*self.flags(*flags), settings=settings)
                self.assertEqual(rc, 2, out)
                self.assertEqual(runtime.read_bytes(), b'{"kept": "another loop\'s paths"}\n')
                self.assertFalse(ts.LOOP_FILE.exists())

    def test_the_forms_list_is_split_when_nothing_is_typed(self):
        rc, out = self.setup_cli(*self.flags(), settings={"maintainers": "Alice, Bob"})
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.written(), ["alice", "bob"])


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
