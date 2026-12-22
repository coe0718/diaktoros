"""A dependency cache's generations (#3358): which is in use, and which may be deleted."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from diaktoros.deps import common, generations, npm_prefetch, rust


class Order(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)

    def made(self, *names):
        for name in names:
            (self.parent / name).mkdir()
        return [self.parent / name for name in names]

    def test_numbers_are_compared_as_numbers_and_the_highest_is_in_use(self):
        old, new = self.made("npm-9", "npm-10")
        self.assertEqual(npm_prefetch.CACHES.all(self.parent), [old, new])
        self.assertEqual(npm_prefetch.CACHES.newest(self.parent), new)

    def test_the_names_before_3358_are_older_and_the_retired_ones_oldest(self):
        cargo, retired, numbered = self.made("cargo", "cargo.retired-99", "cargo-1")
        self.assertEqual(rust.CACHES.all(self.parent), [retired, cargo, numbered])
        numbered.rmdir()
        self.assertEqual(rust.CACHES.newest(self.parent), cargo)

    def test_a_retired_one_is_never_used_again_even_alone(self):
        # The process ended after renaming ``cargo`` and before making the new one (#3367 review).
        [retired] = self.made("cargo.retired-123")
        hold = common._Hold(common.hold(retired))
        self.addCleanup(hold.close)
        self.assertTrue(rust.CACHES.drop_older(self.parent))
        self.assertEqual(rust.CACHES.all(self.parent), [retired])       # held: kept, not used
        newest = rust.CACHES.newest(self.parent)
        self.assertNotEqual(newest, retired)
        self.assertEqual(rust.CACHES.all(self.parent), [retired, newest])
        hold.close()
        self.assertFalse(rust.CACHES.drop_older(self.parent))
        self.assertEqual(rust.CACHES.all(self.parent), [newest])

    def test_a_retired_one_alone_and_not_held_is_deleted(self):
        self.made("cargo.retired-123")
        self.assertFalse(rust.CACHES.drop_older(self.parent))
        self.assertEqual(rust.CACHES.all(self.parent), [])

    def test_nothing_else_is_a_generation(self):
        self.made("cargo-notes", "cargo-", "cargo-1x", "cargo.retired-", "cargo2", "npm-1", "real",
                  "cargo-" + "9" * 200)
        (self.parent / "cargo-2").write_text("a file")
        (self.parent / "cargo-3").symlink_to(self.parent / "real")
        self.assertEqual(rust.CACHES.all(self.parent), [])

    def test_a_new_one_is_the_newest_even_if_the_clock_went_back(self):
        first = rust.CACHES.new(self.parent)
        with mock.patch.object(generations.time, "time_ns", return_value=9):
            second = rust.CACHES.new(self.parent)
        self.assertEqual(rust.CACHES.all(self.parent), [first, second])

    def test_one_is_made_only_when_there_is_none(self):
        made = rust.CACHES.newest(self.parent)
        self.assertEqual(made.stat().st_mode & 0o777, 0o700)
        self.assertEqual(rust.CACHES.newest(self.parent), made)

    def test_older_ones_go_once_no_turn_holds_them(self):
        retired, cargo, newest = self.made("cargo.retired-5", "cargo", "cargo-7")
        [npm] = self.made("npm-1")
        hold = common._Hold(common.hold(cargo))
        self.addCleanup(hold.close)
        self.assertTrue(rust.CACHES.drop_older(self.parent))
        self.assertEqual(rust.CACHES.all(self.parent), [cargo, newest])
        hold.close()
        self.assertFalse(rust.CACHES.drop_older(self.parent))
        self.assertEqual(rust.CACHES.all(self.parent), [newest])
        self.assertTrue(npm.is_dir())


if __name__ == "__main__":
    unittest.main()
