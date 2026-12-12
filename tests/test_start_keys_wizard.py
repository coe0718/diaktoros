"""An unsafe place for a token stops the wizard before it asks (#2965, #3016 review F1).

``test_start_keys`` proves what ``start_keys`` refuses; this, on the wizard's fixture, that a
refusal comes before the last question, with nothing installed, saved or changed.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import stat
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_review as review  # noqa: E402

TOKEN, REV, TO_TRY, INSTALL = review.TOKEN, review.REV, review.TO_TRY, review.INSTALL
NOTHING = "Nothing is installed and no token was saved."


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


class AtTheWizard(review.Review):
    def there(self, name: str, value: str, how: int = 0o600) -> pathlib.Path:
        self.keys.mkdir(mode=0o700, exist_ok=True)
        path = self.keys / name
        path.write_text(value)
        path.chmod(how)
        return path

    def stopped(self, why: str):
        """Refused before the last question: nothing asked, nothing installed, nothing saved."""
        before = sorted(self.keys.glob("*")) if self.keys.is_dir() else None
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (2, []), out)
        self.assertIn(why, out)
        self.assertIn(NOTHING, out)
        self.assertNotIn(INSTALL, self.asked())
        self.assertEqual(self.left, ["y"])
        self.assertEqual(sorted(self.keys.glob("*")) if self.keys.is_dir() else None, before)

    def test_an_open_keys_directory_stops_it_before_the_question(self):
        self.keys.mkdir()
        self.keys.chmod(0o777)
        self.stopped(f"{self.keys} is mode 777: group or other can get into it")
        self.assertEqual(mode(self.keys), 0o777)

    def test_a_home_its_group_can_write_stops_it_with_the_command_that_settles_it(self):
        """As a home made under umask 002 is. Nobody's group is taken to be theirs alone."""
        home = self.keys.parent
        was = mode(home)
        self.addCleanup(home.chmod, was)
        home.chmod(was | 0o020)
        self.stopped(f"{home} is mode {was | 0o020:03o}: group or other can write it, so they "
                     f"can replace what is in it. If it is yours alone: chmod go-w {home}")
        self.assertFalse(self.keys.exists())
        home.chmod(was)                                  # the command it named, run
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual(code, 0, out)

    def test_a_file_there_with_another_token_stops_it_and_is_left(self):
        path = self.there("vex-bot-pat", "someone elses\n")
        self.stopped(f"{path} is already there and holds something else")
        self.assertEqual(path.read_text(), "someone elses\n")

    def test_the_same_token_readable_by_others_stops_it(self):
        path = self.there("mona-pat", TOKEN, 0o644)
        self.stopped(f"{path} is already there with mode 644")
        self.assertEqual(mode(path), 0o644)

    def test_the_same_token_already_saved_privately_is_used(self):
        path = self.there("mona-pat", TOKEN)
        code, out = self.start(typed=[*TO_TRY, "y", REV, "", "y"])
        self.assertEqual((code, self.setups), (0, [self.argv()]), out)
        self.assertEqual(path.read_text(), TOKEN)


for _name in dir(review.Review):                           # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(AtTheWizard, _name, None)

if __name__ == "__main__":
    unittest.main()
