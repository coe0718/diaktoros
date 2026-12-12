"""Where the wizard saves a typed token, and what it refuses to save into (#2965, #3016 F1).

The place is checked as well as the file: one that someone else could have written is refused,
before the person is asked, and nothing there is corrected or written over.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import grp
import os
import pathlib
import pwd
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_review as review  # noqa: E402
from diaktoros.cli import start_keys  # noqa: E402

TOKEN = review.TOKEN


def mode(path: pathlib.Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


class Keys(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        # Whatever this machine's umask and groups: directories as 755, every group shared.
        self.addCleanup(os.umask, os.umask(0o022))
        self.alone = False
        shared = mock.patch.object(start_keys, "_mine_alone", side_effect=lambda _gid: self.alone)
        shared.start()
        self.addCleanup(shared.stop)
        self.keys = self.root / "keys"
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
        real = os.fstat

        def theirs(fd):          # the opened directory alone: the way to it stays this user's
            info = real(fd)
            return os.stat_result((*info[:4], info.st_uid + 1, *info[5:]))
        with mock.patch.object(start_keys.os, "fstat", side_effect=theirs):
            self.refused(f"{self.keys} is owned by uid {os.getuid() + 1}, not you")
        self.assertFalse(self.to.exists())

    def under(self, *names: str) -> pathlib.Path:
        self.keys = self.root.joinpath(*names, "keys")
        self.to = self.keys / "mona-pat"
        return self.keys.parent

    def test_a_way_there_that_someone_else_can_change_is_refused(self):
        """#3016 review F5: the loop reads the token by its path, so a private directory in a
        parent others can write is one they can rename away and replace with their own."""
        root = self.root
        (root / "open").mkdir()
        home = self.under("open", "home")
        home.mkdir()
        for how in (0o777, 0o775, 0o757):
            (root / "open").chmod(how)
            for made in (False, True):                   # before the directory is there, and after
                with self.subTest(mode=oct(how), keys=made):
                    if made:
                        self.keys.mkdir(mode=0o700, exist_ok=True)
                    self.refused(f"a token cannot be saved under {home}, where someone else "
                                 f"could swap it for theirs: {root / 'open'} is mode {how:03o}: "
                                 "group or other can write it")
                    self.assertFalse(self.to.exists())
            self.keys.rmdir()
        self.alone = True                  # a group nobody else is in: its write lets nobody in
        (root / "open").chmod(0o775)
        self.assertEqual(start_keys.check(TOKEN, self.to), "")
        (root / "open").chmod(0o777)                     # other can write: refused all the same
        self.refused(f"{root / 'open'} is mode 777")
        (root / "open").chmod(0o755)                     # theirs to read, not to change: fine
        self.assertEqual(start_keys.save(TOKEN, self.to), "")

    def test_a_group_is_this_users_alone_only_when_nobody_else_is_in_it(self):
        mock.patch.stopall()
        me = pwd.struct_passwd(("mona", "x", 1000, 1000, "", "/home/mona", "/bin/sh"))
        other = pwd.struct_passwd(("vex", "x", 1001, 1001, "", "/home/vex", "/bin/sh"))
        shares = pwd.struct_passwd(("vex", "x", 1001, 1000, "", "/home/vex", "/bin/sh"))
        for members, users, gid, alone in (
                ([], [me, other], 1000, True), (["mona"], [me], 1000, True),
                (["vex"], [me, other], 1000, False),             # someone was added to it
                ([], [me, shares], 1000, False),                 # it is another's primary group
                ([], [me, other], 1001, False), ([], [me], 50, False)):  # not this user's group
            group = grp.struct_group(("g", "x", gid, members))
            with mock.patch.object(start_keys.pwd, "getpwuid", return_value=me), \
                    mock.patch.object(start_keys.pwd, "getpwall", return_value=users), \
                    mock.patch.object(start_keys.grp, "getgrgid", return_value=group):
                self.assertIs(start_keys._mine_alone(gid), alone, (members, gid))
        with mock.patch.object(start_keys.pwd, "getpwuid", side_effect=KeyError(7)):
            self.assertIs(start_keys._mine_alone(1000), False)            # unknown is no

    def test_a_sticky_directory_on_the_way_is_fine_and_a_strangers_below_it_is_not(self):
        (self.root / "tmp").mkdir(mode=0o700)
        (self.root / "tmp").chmod(0o1777)                # as /tmp: nobody renames another's entry
        home = self.under("tmp", "home")
        home.mkdir()
        self.assertEqual((start_keys.check(TOKEN, self.to), start_keys.save(TOKEN, self.to)),
                         ("", ""))
        real, mine = os.stat, os.getuid()

        def strangers(path, *args, **kwargs):            # the directory below it is someone else's
            info = real(path, *args, **kwargs)
            if pathlib.Path(path) != home:
                return info
            return os.stat_result((*info[:4], mine + 7, *info[5:]))
        with mock.patch.object(start_keys.os, "stat", side_effect=strangers):
            self.assertIn(f"{home} is owned by uid {mine + 7}, not by you ({mine}) or root",
                          start_keys.save(TOKEN, self.to))

    def test_a_link_on_the_way_is_followed_and_where_it_leads_is_checked(self):
        root = self.root
        for name, how in (("safe", 0o755), ("open", 0o777)):
            (root / name / "home").mkdir(parents=True)
            (root / name).chmod(how)
            (root / f"to-{name}").symlink_to(root / name / "home")
        self.under("to-open")                            # a link in a safe place, to an open one
        self.refused(f"{root / 'open'} is mode 777: group or other can write it")
        self.assertEqual(list((root / "open" / "home").iterdir()), [])
        (root / "open" / "back").symlink_to("../safe/home")           # a link kept in the open place
        self.under("open", "back")
        self.refused(f"{root / 'open'} is mode 777")
        self.under("to-safe")
        self.assertEqual(start_keys.save(TOKEN, self.to), "")
        self.assertEqual((root / "safe" / "home" / "keys" / "mona-pat").read_text(), TOKEN + "\n")
        (root / "loop").symlink_to(root / "loop")
        self.under("loop")
        self.assertIn("goes through too many links", start_keys.check(TOKEN, self.to))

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


if __name__ == "__main__":
    unittest.main()
