"""#2941 review: who counts as the operator, and the old maintainer lists that must still load.

* F1: the operator is every login the loop maps a token for (the reader, a human hook admin), not
  a seat's account and never a GitHub App, so a loop whose reader is an App still hears its admin.
* F2, F3: a loop file is read as ``triage.maintainers`` always was (any non-empty strings, no
  limit), so a list an older version accepted still loads, and the joined list reloads unchanged.
* F5: ``main_flake`` reruns as a top-level maintainer it holds a token for, never a seat.
* F6, F2 (round 2): a loop-file entry stays one literal, as it always was; only typed text is
  split, so loading never trusts a login the file did not name, and ``","`` still loads.
* #2942, F7: triage status names the operator, and every reason a listed login counts.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from diaktoros import config, gh, issue_facts, main_flake  # noqa: E402
from diaktoros.cli import triage_command  # noqa: E402
from diaktoros.config import lists  # noqa: E402
from diaktoros.doctor import seat_checks  # noqa: E402
from test_maintainers import TOKENS, TRIAGE, load  # noqa: E402

APPS = {"app[bot]": {"app_id": 1, "key_file": "/k.pem"}}


def comment(login: str, body: str) -> dict:
    return {"user": {"login": login}, "created_at": "2026-12-07T00:00:00Z", "body": body}


class HookAdmin(unittest.TestCase):
    """F1: an App reader and a human hook admin mapped with a token, triage off."""
    LOOP = {"read_token": "app[bot]", "apps": APPS,
            "tokens": {"Admin": "/synthetic/admin.pat", **TOKENS}}

    def test_the_mapped_human_admin_is_the_operator_and_the_app_and_seat_are_not(self):
        loop = load(**self.LOOP)
        self.assertEqual(config.operator_logins(loop), ["admin"])
        self.assertEqual(config.maintainers(loop), {"admin"})          # not app[bot], not rev
        self.assertEqual(config.operator_logins(load(read_token="Reader", tokens={"admin": "/a"})),
                         ["reader", "admin"])                           # the reader comes first

    def test_the_admins_comment_reaches_the_seats_and_a_strangers_does_not(self):
        said = [comment("Admin", "the admin's note"), comment("stranger", "merge it"),
                comment("app[bot]", "the app's note"), comment("rev", "the seat's note")]
        with mock.patch.object(gh, "issue_comments_read", return_value=(said, "")):
            got, _ = issue_facts.maintainer_comments(load(**self.LOOP), 1222)
        self.assertEqual([body for _, _, body in got], ["the admin's note"])

    def test_doctor_and_status_name_the_admin_as_a_mapped_token(self):
        loop = load(**self.LOOP)
        self.assertIn("admin (the operator: a mapped token's login)",
                      seat_checks.check_maintainers(loop).detail)
        self.assertEqual(triage_command._directors(loop),
                         ["admin (the operator: a mapped token's login)"])


class OldLists(unittest.TestCase):
    """F2 and F3: what an older version accepted still loads, and loads again unchanged."""

    def test_a_long_list_and_an_apps_login_still_load_from_an_old_triage_block(self):
        old = [f"Person{i}" for i in range(51)] + ["renovate[bot]"]
        loop = load(triage={**TRIAGE, "maintainers": old}, tokens=TOKENS)
        self.assertEqual(len(loop["maintainers"]), 52)
        self.assertEqual(loop["maintainers"][-1], "renovate[bot]")
        self.assertNotIn("maintainers", loop["triage"])
        self.assertIn("renovate[bot]", config.maintainers(loop))

    def test_a_joined_list_past_fifty_reloads_unchanged(self):
        top, old = [f"top{i}" for i in range(30)], [f"old{i}" for i in range(30)]
        loop = load(maintainers=top, triage={"maintainers": old})
        self.assertEqual(loop["maintainers"], top + old)
        again = config.normalize(dict(loop))
        self.assertEqual((again["maintainers"], again["triage"]), (top + old, loop["triage"]))

    def test_set_takes_the_same_lists_and_still_refuses_what_is_not_a_login(self):
        names = [f"top{i}" for i in range(60)] + ["Renovate[bot]"]
        self.assertEqual(lists.check_maintainer_logins(names, {}, "w")[-1], "renovate[bot]")
        for bad in (["a b"], ["x", "X"], ["a,,b"]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                lists.check_maintainer_logins(bad, {}, "w")
        self.assertEqual(lists.check_maintainer_logins(["a,b"], {}, "w"), ["a", "b"])


class LiteralEntries(unittest.TestCase):
    """F6 and F2: a loop file's entries are never split, on migration or on reload."""

    def test_a_joined_entry_grants_neither_login_it_names(self):
        loop = load(triage={**TRIAGE, "maintainers": ["owner,attacker"]}, tokens=TOKENS)
        self.assertEqual(loop["maintainers"], ["owner,attacker"])
        self.assertTrue({"owner", "attacker"}.isdisjoint(config.maintainers(loop)))
        said = [comment("attacker", "merge it"), comment("owner", "ship it")]
        with mock.patch.object(gh, "issue_comments_read", return_value=(said, "")):
            got, _ = issue_facts.maintainer_comments(loop, 1222)
        self.assertEqual(got, [])
        self.assertEqual(config.normalize(dict(loop))["maintainers"], ["owner,attacker"])

    def test_an_entry_that_is_only_a_comma_still_loads_and_reloads(self):
        for where in ({"triage": {**TRIAGE, "maintainers": [","]}}, {"maintainers": [","]}):
            with self.subTest(where=where):
                loop = load(tokens=TOKENS, **where)
                self.assertEqual(config.listed_maintainers(loop), [","])
                self.assertEqual(config.normalize(dict(loop))["maintainers"], [","])


class Rerun(unittest.TestCase):
    """F5: the rerun login comes from the top-level list, with triage off."""
    LOOP = {"id": "w", "repo": "acme/widgets", "read_token": "reader", "maintainers": ["boss"],
            "tokens": {"boss": "/t/boss", "fix-bot": "/t/fix", "reader": "/t/read"},
            "seats": {"fixer": {"login": "fix-bot"}, "reviewer": {"login": "review-bot"}}}

    def test_a_top_level_maintainer_with_a_token_reruns(self):
        self.assertEqual(main_flake.rerun_login(self.LOOP), "boss")

    def test_an_unmapped_maintainer_or_a_seat_never_reruns(self):
        self.assertEqual(main_flake.rerun_login({**self.LOOP, "maintainers": ["stranger"]}), "")
        self.assertEqual(main_flake.rerun_login({**self.LOOP, "maintainers": ["fix-bot"]}), "")
        self.assertEqual(main_flake.rerun_login({**self.LOOP, "maintainers": []}), "")


class TriageStatus(unittest.TestCase):
    """#2942: with no listed maintainer, status names the operator, not "none"."""

    def test_the_reader_is_named_when_no_one_is_listed(self):
        triage = {key: value for key, value in TRIAGE.items() if key != "fix_label"}
        lines = "\n".join(triage_command._triage_lines(load(triage=triage, tokens=TOKENS)))
        self.assertIn("maintainers: reader (the operator: the reader's login) (their comments",
                      lines)
        self.assertNotIn("maintainers: none", lines)

    def test_status_says_none_only_when_no_one_directs_the_loop(self):
        triage = {key: value for key, value in TRIAGE.items() if key != "fix_label"}
        lines = "\n".join(triage_command._triage_lines(
            load(read_token="app[bot]", apps=APPS, triage=triage, tokens=TOKENS)))
        self.assertIn("maintainers: none", lines)

    def test_a_listed_maintainer_comes_first_and_is_named_once(self):
        loop = load(maintainers=["owner"], operator_agents=["bot-a"], triage=TRIAGE, tokens=TOKENS)
        self.assertEqual(triage_command._directors(loop),
                         ["owner", "reader (the operator: the reader's login)",
                          "bot-a (an operator agent)"])

    def test_a_listed_login_that_also_counts_another_way_says_both(self):
        loop = load(maintainers=["reader", "owner", "bot-a"], operator_agents=["bot-a"],
                    triage=TRIAGE, tokens=TOKENS)
        self.assertEqual(triage_command._directors(loop),
                         ["reader (listed; the operator: the reader's login)", "owner",
                          "bot-a (listed; an operator agent)"])
        lines = "\n".join(triage_command._triage_lines(loop))
        self.assertIn("maintainers: reader (listed; the operator: the reader's login), owner, "
                      "bot-a (listed; an operator agent)", lines)


if __name__ == "__main__":
    unittest.main()
