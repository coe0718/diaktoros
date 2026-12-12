"""Where the wizard saves a typed token, and what it refuses to save into (#2965, #3016 F1).

The place is checked as well as the file: a directory or a file that someone else could have
written is refused, before the person is asked to say yes, and nothing there is corrected or
written over. The unit tests are on ``start_keys`` itself; the others drive the wizard.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_review as review  # noqa: E402
from diaktoros.cli import start_keys  # noqa: E402

TOKEN, REV, TO_TRY, INSTALL = review.TOKEN, review.REV, review.TO_TRY, review.INSTALL
NOTHING = "Nothing is installed and no token was saved."


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


class Keys(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.keys = pathlib.Path(temp.name).resolve() / "keys"
        self.to = self.keys / "mona-pat"

    def made(self, how: int = 0o700) -> pathlib.Path:
        self.keys.mkdir()
        self.keys.chmod(how)
        return self.keys

    def file(self, value: str = TOKEN, how: int = 0o600) -> pathlib.Path:
        self.to.write_text(value)
        self.to.chmod(how)
        return self.to

    def refused(self, why: str, before: dict | None = None):
        """Both the look before the question and the save refuse, and neither changes a thing."""
        before = before or {p: (mode(p), p.is_symlink() or p.is_dir() or p.read_text())
                            for p in (self.keys, self.to) if os.path.lexists(p)}
        for act in (start_keys.check, start_keys.save):
            self.assertIn(why, act(TOKEN, self.to), act.__name__)
            self.assertEqual({p: (mode(p), p.is_symlink() or p.is_dir() or p.read_text())
                              for p in before}, before, act.__name__)

    def test_a_new_directory_and_file_are_private_and_hold_the_token(self):
        self.assertEqual(start_keys.check(TOKEN, self.to), "")
        self.assertFalse(self.keys.exists(), "the look before the question made something")
        self.assertEqual(start_keys.save(TOKEN, self.to), "")
        self.assertEqual((mode(self.keys), mode(self.to), self.to.read_text()),
                         (0o700, 0o600, TOKEN + "\n"))

    def test_a_directory_others_can_get_into_is_refused_and_left_as_it_is(self):
        for how in (0o777, 0o770, 0o750, 0o701):
            with self.subTest(mode=oct(how)):
                self.made(how)
                self.refused(f"{self.keys} is mode {how:03o}: group or other can get into it "
                             f"(chmod 700 {self.keys})")
                self.assertFalse(self.to.exists())
                self.keys.rmdir()

    def test_a_link_or_a_file_where_the_directory_goes_is_refused(self):
        real = self.keys.parent / "real"
        real.mkdir(mode=0o700)
        self.keys.symlink_to(real)                       # a private directory, through a link
        self.refused("is not a directory this can use")
        self.assertEqual(list(real.iterdir()), [])
        self.keys.unlink()
        self.keys.write_text("")
        self.refused("is not a directory this can use")

    def test_a_directory_that_is_someone_elses_is_refused(self):
        self.made()
        mine = os.getuid()
        with mock.patch.object(start_keys.os, "getuid", return_value=mine + 1):
            self.refused(f"{self.keys} is owned by uid {mine}, not you")
        self.assertFalse(self.to.exists())

    def test_the_same_token_already_there_and_private_is_the_file(self):
        self.made()
        self.file(TOKEN + "\n")
        before = self.to.stat().st_mtime_ns
        self.assertEqual((start_keys.check(TOKEN, self.to), start_keys.save(TOKEN, self.to)),
                         ("", ""))
        self.assertEqual(self.to.stat().st_mtime_ns, before)       # not rewritten

    def test_the_same_token_in_a_file_others_can_read_is_refused_not_reused_or_fixed(self):
        self.made()
        for how in (0o644, 0o640, 0o604):
            self.file(TOKEN, how)
            self.refused(f"{self.to} is already there with mode {how:03o}: group or other can "
                         "read it")
            self.assertEqual(mode(self.to), how)

    def test_another_token_a_link_or_someone_elses_file_is_refused(self):
        self.made()
        self.file("someone elses\n")
        self.refused("is already there and holds something else. Nothing was written over it")
        self.file(TOKEN + "x")                           # a longer one that starts the same
        self.refused("holds something else")
        # #3016 review F3: the whole file is the credential the loop would read, so one that
        # only starts with this token, however much whitespace comes between, is another.
        for more in ("\n BAD", "\n\nBAD\n", " " * 16 + "BAD", " " * 17 + "BAD",
                     "\n" * 40 + "BAD", "\n" * 5000, "\tx"):
            with self.subTest(more=more[:8], size=len(more)):
                self.file(TOKEN + more)
                self.refused("holds something else")
        for more in ("", "\n", "\r\n", " \n"):          # the same token, as files hold one
            self.file(TOKEN + more)
            self.assertEqual((start_keys.check(TOKEN, self.to), start_keys.save(TOKEN, self.to)),
                             ("", ""), repr(more))
            self.assertEqual(self.to.read_bytes(), (TOKEN + more).encode())
        self.file(TOKEN)
        real = os.fstat

        def theirs(fd):                                  # the file's owner alone is another
            info = real(fd)
            if not stat.S_ISREG(info.st_mode):
                return info
            return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
        with mock.patch.object(start_keys.os, "fstat", side_effect=theirs):
            self.refused(f"{self.to} is already there, owned by uid {os.getuid() + 1}, not you")
        self.to.unlink()
        elsewhere = self.keys.parent / "elsewhere"
        elsewhere.write_text(TOKEN)
        elsewhere.chmod(0o600)
        self.to.symlink_to(elsewhere)                    # even to the very same token
        self.refused("is already there and is not a file this can use")
        self.assertEqual(elsewhere.read_text(), TOKEN)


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
