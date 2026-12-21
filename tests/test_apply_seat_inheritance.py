"""``apply``: a seat value the form leaves the same leaves the seat's inheritance the same.

Whether a seat runs at its own concurrency or follows the loop default decides what a later
default does. The form's overlay, the change list that decides the write and the loop that is
written must agree on it: a seat named at the value it already runs at stays as it is, whether
or not another setting moves in the same push.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import apply_command  # noqa: E402
from diaktoros.config import settings_form  # noqa: E402
from test_apply_empty_settings import _loop  # noqa: E402


def _apply(loop: dict, settings: dict) -> tuple[list, dict]:
    """The change list and the loop ``apply`` leaves: the overlay when something moves, else
    the loop as it was (the write is skipped)."""
    before = config.normalize(loop)
    after = config.normalize(settings_form.apply_settings(loop, settings))
    changes = apply_command._form_changes(before, after)
    return changes, (after if changes else before)


def _later(loop: dict, default: int) -> tuple[int, int]:
    """Each working seat's capacity once the loop default moves to ``default``."""
    moved = config.normalize({**loop, "concurrency": default})
    return config.seat_concurrency(moved, "reviewer"), config.seat_concurrency(moved, "fixer")


class SeatInheritance(unittest.TestCase):
    def test_a_seat_at_the_default_alone_and_beside_a_cap_change_agree(self):
        for seat in ("reviewer", "fixer"):
            with self.subTest(seat=seat):
                alone_changes, alone = _apply(_loop(cap=3, concurrency=1),
                                              {f"{seat}_concurrency": 1})
                with_cap_changes, with_cap = _apply(_loop(cap=3, concurrency=1),
                                                    {f"{seat}_concurrency": 1, "cap": 5})
                self.assertEqual(alone_changes, [])
                self.assertEqual(with_cap_changes, [("cap", 3, 5)])
                self.assertEqual(_later(alone, 2), _later(with_cap, 2))
                self.assertEqual(_later(with_cap, 2), (2, 2))

    def test_two_named_seats_at_their_values_move_nothing(self):
        loop = _loop(cap=3, concurrency=2)
        loop["seats"]["reviewer"]["concurrency"] = 1
        changes, kept = _apply(loop, {"reviewer_concurrency": 1, "fixer_concurrency": 2,
                                      "cap": 4})
        self.assertEqual(changes, [("cap", 3, 4)])
        self.assertEqual((kept["concurrency"], kept["seats"]["reviewer"]["concurrency"]), (2, 1))
        self.assertEqual(_later(kept, 3), (1, 3))

    def test_one_seat_moves_and_the_other_named_seat_keeps_following_the_default(self):
        changes, kept = _apply(_loop(cap=3, concurrency=2),
                               {"reviewer_concurrency": 2, "fixer_concurrency": 3})
        self.assertEqual(changes, [("fixer concurrency", 2, 3)])
        self.assertEqual(_later(kept, 4), (4, 3))

    def test_an_existing_pin_and_a_blank_field_are_kept(self):
        loop = _loop(cap=3, concurrency=1)
        loop["seats"]["reviewer"]["concurrency"] = 1
        changes, kept = _apply(loop, {"reviewer_concurrency": 1, "fixer_concurrency": "",
                                      "cap": 5})
        self.assertEqual(changes, [("cap", 3, 5)])
        self.assertEqual(_later(kept, 2), (1, 2))

    def test_a_new_value_is_pinned_and_applying_twice_changes_nothing_more(self):
        changes, once = _apply(_loop(cap=3, concurrency=1), {"reviewer_concurrency": 2})
        self.assertEqual(changes, [("reviewer concurrency", 1, 2)])
        changes, twice = _apply(once, {"reviewer_concurrency": 2, "cap": 3})
        self.assertEqual(changes, [])
        self.assertEqual(_later(twice, 3), (2, 3))

    def test_a_value_that_is_no_whole_number_is_refused_whatever_the_other_seat_says(self):
        for bad in ("one", "1.5", True):
            for other in (None, 1, 2):
                settings = {"reviewer_concurrency": bad}
                if other is not None:
                    settings["fixer_concurrency"] = other
                with self.subTest(bad=bad, other=other), self.assertRaisesRegex(
                        config.ConfigError, "reviewer"):
                    config.normalize(settings_form.apply_settings(_loop(cap=3, concurrency=1),
                                                                  settings))

    def test_a_whole_number_float_counts_as_that_number(self):
        # Both named, one at the value it runs: only the other moves, and the first keeps
        # following the loop default.
        changes, kept = _apply(_loop(cap=3, concurrency=2),
                               {"reviewer_concurrency": 2.0, "fixer_concurrency": 3})
        self.assertEqual(changes, [("fixer concurrency", 2, 3)])
        self.assertEqual(_later(kept, 4), (4, 3))
        changes, kept = _apply(_loop(cap=3, concurrency=1),
                               {"reviewer_concurrency": 1.0, "fixer_concurrency": 2})
        self.assertEqual(changes, [("fixer concurrency", 1, 2)])
        self.assertNotIn("concurrency", kept["seats"]["reviewer"])
        self.assertEqual(_later(kept, 3), (3, 2))
        changes, kept = _apply(_loop(cap=3, concurrency=1),
                               {"reviewer_concurrency": 2.0, "fixer_concurrency": 2})
        self.assertEqual(kept["concurrency"], 2)
        self.assertEqual(_later(kept, 3), (3, 3))

    def test_a_review_only_loop(self):
        loop = {**_loop(cap=3, concurrency=1), "fixers": [], "review_only": ["someone"]}
        loop["seats"] = {"reviewer": dict(loop["seats"]["reviewer"])}
        changes, kept = _apply(loop, {"reviewer_concurrency": 1, "cap": 5})
        self.assertEqual(changes, [("cap", 3, 5)])
        self.assertNotIn("concurrency", kept["seats"]["reviewer"])

    def test_a_move_between_own_value_and_default_alone_is_planned_and_written(self):
        loop = config.normalize(_loop(cap=3, concurrency=1))
        pinned = config.normalize({**loop, "seats": {**loop["seats"], "reviewer": {
            **loop["seats"]["reviewer"], "concurrency": 1}}})
        self.assertEqual(apply_command._form_changes(loop, pinned),
                         [("reviewer concurrency", "1 (loop default)", "1 (its own)")])
        self.assertEqual(apply_command._form_changes(pinned, loop),
                         [("reviewer concurrency", "1 (its own)", "1 (loop default)")])


if __name__ == "__main__":
    unittest.main()
