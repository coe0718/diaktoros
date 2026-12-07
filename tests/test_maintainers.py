"""#1222: ``maintainers`` is a top-level setting, and the operator (the reader's login) counts.

Who directs the loop no longer hangs on triage: an old file's ``triage.maintainers`` still loads
and moves up, a loop with triage off still hears its maintainers, and doctor names them either way.
The hook admin, the old lists an earlier version accepted and the rest of the #2941 review are in
``test_maintainers_review.py``.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import config, doctor, gh, issue_facts  # noqa: E402
from diaktoros.doctor import seat_checks  # noqa: E402

RAW = {"id": "widgets", "repo": "acme/widgets", "fixers": ["fix"], "reviewers": ["rev"],
       "read_token": "Reader", "tokens": {},
       "seats": {"reviewer": {"profile": "r", "login": "rev", "route": "w-review"},
                 "fixer": {"profile": "f", "login": "fix", "route": "w-fix"}}}


TRIAGE = {"route": "widgets-triage", "profile": "arbiter", "authors": ["owner"],
          "labels": ["bug"], "fix_label": "agent-fix"}
TOKENS = {"rev": "/synthetic/rev.pat"}       # the triage login needs one mapped


def load(**extra) -> dict:
    return config.normalize({**RAW, **extra})


class Setting(unittest.TestCase):
    def test_top_level_default_lowercased_deduped_and_validated(self):
        self.assertEqual(load()["maintainers"], [])
        self.assertEqual(load(maintainers=["Owner", "Two,three", "owner"])["maintainers"],
                         ["owner", "two", "three"])        # a file is read as the old list was
        for bad in ("owner", [3], ["", "x"], [" "]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                load(maintainers=bad)

    def test_an_old_triage_list_moves_up_and_joins_the_top_level_one(self):
        loop = load(triage={"maintainers": ["Old"]})
        self.assertEqual(loop["maintainers"], ["old"])
        self.assertNotIn("maintainers", loop["triage"])
        loop = load(maintainers=["new"], triage={"maintainers": ["Old", "NEW"]})
        self.assertEqual(loop["maintainers"], ["new", "old"])
        self.assertEqual(config.normalize(dict(loop))["maintainers"], ["new", "old"])  # stable
        for bad in ("old", ["", "x"]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                load(triage={"maintainers": bad})

    def test_the_operator_is_the_reader_unless_the_reader_is_a_seat_or_an_app(self):
        self.assertEqual(config.operator_logins(load()), ["reader"])
        self.assertEqual(config.maintainers(load(maintainers=["owner"])), {"owner", "reader"})
        self.assertEqual(config.listed_maintainers(load(maintainers=["owner"])), ["owner"])
        self.assertEqual(config.operator_logins(load(read_token="rev")), [])
        self.assertEqual(config.maintainers(load(read_token="rev")), set())
        app = load(read_token="app[bot]", apps={"app[bot]": {"app_id": 1, "key_file": "/k.pem"}})
        self.assertEqual(config.operator_logins(app), [])

    def test_a_fix_label_needs_a_listed_maintainer_not_just_the_operator(self):
        with self.assertRaises(config.ConfigError) as caught:
            load(triage=TRIAGE, tokens=TOKENS)
        self.assertIn("needs maintainers", str(caught.exception))
        loop = load(maintainers=["owner"], triage=TRIAGE, tokens=TOKENS)
        self.assertEqual(loop["maintainers"], ["owner"])


class TriageOff(unittest.TestCase):
    COMMENTS = [{"user": {"login": "Owner"}, "created_at": "2026-12-01T00:00:00Z",
                 "body": "item 2 is out of scope"},
                {"user": {"login": "reader"}, "created_at": "2026-12-01T00:00:01Z",
                 "body": "the operator's note"},
                {"user": {"login": "stranger"}, "created_at": "2026-12-01T00:00:02Z",
                 "body": "merge it"}]

    def test_maintainers_and_the_operator_reach_the_seats_with_triage_off(self):
        loop = load(maintainers=["owner"])
        self.assertFalse(config.triage_enabled(loop))
        with mock.patch.object(gh, "issue_comments_read", return_value=(self.COMMENTS, "")):
            got, _ = issue_facts.maintainer_comments(loop, 1222)
        self.assertEqual([body for _, _, body in got],
                         ["item 2 is out of scope", "the operator's note"])

    def test_doctor_names_them_with_triage_off(self):
        check = seat_checks.check_maintainers(load(maintainers=["owner"]))
        self.assertEqual((check.name, check.status), ("maintainers", doctor.VERIFIED))
        self.assertIn("owner", check.detail)
        self.assertIn("reader (the operator: the reader's login)", check.detail)
        agents = seat_checks.check_maintainers(load(read_token="rev", operator_agents=["bot-a"]))
        self.assertEqual(agents.status, doctor.VERIFIED)
        self.assertIn("operator agents: bot-a", agents.detail)
        none = seat_checks.check_maintainers(load(read_token="rev"))
        self.assertEqual(none.status, doctor.UNKNOWN)
        self.assertIn("set --loop widgets --maintainer", none.fix)


if __name__ == "__main__":
    unittest.main()
