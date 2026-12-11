"""A loop with no fixer seat, in the config (#2965, slice 1).

It only reviews: no ``fixers``, no ``seats.fixer``, and the pull requests it serves are its
``review_only`` authors'. The loop file is staged behind ``loop_checks.ONE_SEAT`` until the
operator's commands are taught such a loop: off, no loop file may be one, exactly as before.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from diaktoros import config  # noqa: E402
from diaktoros.config import credentials, ingress, loop_checks  # noqa: E402


def raw(**extra) -> dict:
    """A loop file with no fixer: a reader, a reviewer seat, and whose pull requests it reviews."""
    return {"id": "widgets", "repo": "acme/widgets", "reviewers": ["reviewer"],
            "read_token": "reader", "review_only": ["Maintainer"],
            "seats": {"reviewer": {"profile": "rev", "route": "widgets-review"}}, **extra}


def with_fixer(**extra) -> dict:
    return {**raw(), "fixers": ["fixer"], "review_only": [],
            "seats": {"reviewer": {"profile": "rev", "route": "widgets-review"},
                      "fixer": {"profile": "fix", "route": "widgets-fix"}}, **extra}


class Staged(unittest.TestCase):
    def test_until_it_is_switched_on_no_loop_file_may_have_no_fixer(self):
        self.assertIs(loop_checks.ONE_SEAT, False)
        with self.assertRaisesRegex(config.ConfigError,
                                    "'fixers' must list at least one GitHub login"):
            config.normalize(raw())
        config.normalize(with_fixer())


class OneSeat(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(loop_checks, "ONE_SEAT", True)
        patch.start()
        self.addCleanup(patch.stop)

    def refused(self, loop: dict) -> str:
        with self.assertRaises(config.ConfigError) as caught:
            config.normalize(loop)
        return str(caught.exception)

    def test_it_loads_with_the_reviewer_seat_alone(self):
        loop = config.normalize(raw())
        self.assertEqual(loop["fixers"], [])
        self.assertEqual(list(loop["seats"]), ["reviewer"])
        self.assertEqual(loop["seats"]["reviewer"]["login"], "reviewer")
        self.assertEqual(loop["reviewer_seat"], "reviewer")
        self.assertIs(config.has_fixer(loop), False)
        self.assertEqual(config.loop_seats(loop), ("reviewer",))
        self.assertEqual(config.reviewed_authors(loop), {"maintainer"})
        self.assertEqual(config.seat_login(loop, "fixer"), "")
        self.assertEqual(config.seat_profile(loop, "fixer"), "")
        self.assertIs(config.unattended_fixer_push_enabled(loop), False)

    def test_its_hooks_and_deliveries_are_the_reviewers(self):
        loop = config.normalize(raw())
        self.assertEqual(config.hook_roles(loop), ("reviewer",))
        self.assertEqual(ingress.delivery_roles(loop), ("reviewer",))
        swept = config.normalize(raw(ingress="sweep"))
        self.assertEqual(config.hook_roles(swept), ())
        self.assertEqual(ingress.delivery_roles(swept), ("reviewer",))
        both = config.normalize(with_fixer())
        self.assertEqual(config.hook_roles(both), ("reviewer", "fixer"))
        self.assertEqual(config.loop_seats(both), config.SEAT_KEYS)

    def test_the_reviewers_own_limits_are_still_read_and_checked(self):
        seat = {"profile": "rev", "route": "widgets-review", "concurrency": "1",
                "turn_budget_s": 600, "daily_turns": 5}
        loop = config.normalize(raw(seats={"reviewer": seat}))
        self.assertEqual(loop["seats"]["reviewer"]["concurrency"], 1)
        self.assertEqual(loop["seats"]["reviewer"]["turn_budget_s"], 600)
        self.assertIn("seats.reviewer.concurrency must be >= 1", self.refused(
            raw(seats={"reviewer": {**seat, "concurrency": 0}})))

    def test_its_reviewer_and_its_reader_may_be_github_apps(self):
        bot, reader = "acme-reviewer[bot]", "acme-reader[bot]"
        apps = {bot: {"app_id": 7, "key_file": "/keys/reviewer.pem"}}
        loop = config.normalize(raw(reviewers=[bot], apps=apps, tokens={"reader": "/keys/r.pat"}))
        self.assertEqual((loop["reviewer_seat"], config.reviewer_is_app(loop)), (bot, True))
        self.assertEqual(config.loop_seats(loop), ("reviewer",))
        both = config.normalize(raw(reviewers=[bot], read_token=reader, apps={
            **apps, reader: {"app_id": 8, "key_file": "/keys/reader.pem"}}))
        self.assertEqual(sorted(config.credentials_map(both)), [reader, bot])
        self.assertIn("is also the reviewer seat", credentials.reader_problem(
            config.normalize(raw(reviewers=[bot], read_token=bot, apps=apps))))

    def test_it_must_have_somebodys_pull_requests_to_review(self):
        self.assertIn("a loop with no fixer seat reviews its 'review_only' authors' pull "
                      "requests; list at least one", self.refused(raw(review_only=[])))

    def test_what_only_a_fixer_could_do_is_refused_by_name(self):
        for setting, value in (("unattended_fixer_push", True), ("fix_ci", True),
                               ("update_behind", True), ("review_only_update", True),
                               ("adjudicator", {"route": "widgets-breach"})):
            with self.subTest(setting=setting):
                self.assertIn(f"{setting} needs a fixer seat, and this loop has none",
                              self.refused(raw(**{setting: value})))
        self.assertIn("unattended_fixer_push, fix_ci need a fixer seat",
                      self.refused(raw(unattended_fixer_push=True, fix_ci=True)))
        config.normalize(raw(adjudicator={"profile": "default"}))     # route-less: nothing set

    def test_half_a_fixer_is_still_refused_as_before(self):
        seats = with_fixer()["seats"]
        self.assertIn("'fixers' must list at least one GitHub login", self.refused(
            raw(seats=seats)))                                   # a fixer seat and no fixers
        self.assertIn("seats.fixer.route is required", self.refused(
            raw(fixers=["fixer"], review_only=[])))              # fixers and no fixer seat
        self.assertIn("'fixers' must list at least one", self.refused({**raw(), "seats": None}))

    def test_a_loop_that_lists_fixers_has_a_fixer_whatever_its_seats_say(self):
        """The boundary reads raw loops too: one that lists fixers and has lost its fixer seat
        is a broken loop with a fixer, never a loop that only reviews."""
        for loop, has in (({"seats": {"reviewer": {}}}, False), ({}, False), ({"seats": None}, False),
                          ({"seats": {"reviewer": {}}, "fixers": []}, False),
                          ({"seats": {"reviewer": {}}, "fixers": ["fixer"]}, True),
                          ({"seats": {"fixer": {"login": "fixer"}}}, True),
                          ({"seats": {"fixer": {}}, "fixers": []}, False)):
            self.assertIs(config.has_fixer(loop), has, loop)
            self.assertEqual(config.loop_seats(loop),
                             ("reviewer", "fixer") if has else ("reviewer",))

    def test_seat_verification_asks_nothing_of_a_fixer_it_does_not_have(self):
        loop = config.normalize(raw(tokens={"reader": "/keys/reader.pat",
                                            "reviewer": "/keys/reviewer.pat"}))
        with mock.patch.object(config, "profile_exists", return_value=True), \
                mock.patch.object(credentials, "verify_credentials") as creds:
            credentials.verify_seats(loop, {"reviewer", "fixer"})
            creds.assert_called()
            with self.assertRaisesRegex(config.ConfigError, "seats.fixer.profile is required"):
                credentials.verify_seats({**config.normalize(with_fixer()),
                                          "seats": {"reviewer": loop["seats"]["reviewer"],
                                                    "fixer": {"route": "widgets-fix"}}},
                                         {"fixer"})


if __name__ == "__main__":
    unittest.main()
