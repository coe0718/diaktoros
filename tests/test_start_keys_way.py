"""The way to the keys directory must be the person's own too (#2965, #3016 review F5).

The loop reads a saved token by its path, later, not through the handle it was written by. So
nothing on that path may be replaceable by anyone but this user or root: not a directory
others can write, not a link someone else owns. On ``test_start_keys``'s fixture (real
directories under a temp root, the umask pinned).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import grp
import os
import pathlib
import pwd
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_keys as keys  # noqa: E402
from diaktoros.cli import start_keys  # noqa: E402

TOKEN = keys.TOKEN


class Way(keys.Keys):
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
        (root / "open").chmod(0o755)                     # theirs to read, not to change: fine
        self.assertEqual(start_keys.save(TOKEN, self.to), "")

    def test_a_directory_missing_on_the_way_is_refused_not_made(self):
        """#3016 review, round 6: one made here would be as the umask leaves it (775 under
        002) and on the way unchecked. Nothing above the keys directory is ever made."""
        os.umask(0o002)                                  # the fixture restores its own
        (self.root / "there").mkdir(mode=0o755)
        (self.root / "there").chmod(0o755)
        for names in (("there", "home"), ("there", "a", "b"), ("nowhere", "home")):
            with self.subTest(names=names):
                self.under(*names)
                missing = self.root.joinpath(*names[:2] if names[0] == "there" else names[:1])
                for act in (start_keys.check, start_keys.save):
                    self.assertIn(f"{missing} is not there, and this makes no directory but "
                                  "the last", act(TOKEN, self.to))
                self.assertFalse(missing.exists(), "a directory on the way was made")
        self.under("there")                              # all of the way is there: keys is made
        self.assertEqual(start_keys.save(TOKEN, self.to), "")
        self.assertEqual(keys.mode(self.keys), 0o700)    # whatever the umask

    def test_dot_dot_after_a_link_goes_where_the_kernel_goes_not_where_the_spelling_does(self):
        """``link/../home``: by spelling the directory beside the link; to the kernel, the one
        beside what the link points at. Both exist here; only the first is safe."""
        root = self.root
        for made, how in (("home", 0o755), ("open", 0o777), ("open/sub", 0o755),
                          ("open/home", 0o755)):
            (root / made).mkdir()
            (root / made).chmod(how)
        (root / "link").symlink_to(root / "open" / "sub")
        self.under("link", "..", "home")
        self.assertEqual(os.path.realpath(self.keys.parent), str(root / "open" / "home"))
        self.refused(f"{root / 'open'} is mode 777: group or other can write it")
        self.assertEqual([list((root / name).iterdir()) for name in ("home", "open/home")],
                         [[], []])
        self.under("home", "..", "home")                 # no link: its parent is its parent
        self.assertEqual(start_keys.save(TOKEN, self.to), "")
        self.assertTrue((root / "home" / "keys" / "mona-pat").exists())

    def test_where_a_token_is_saved_is_an_absolute_path(self):
        """The loop reads it from wherever it runs, not from where the wizard was started."""
        with mock.patch.object(start_keys.config, "home", return_value=pathlib.Path("rel/home")):
            to = start_keys.destination("mona")
        self.assertEqual(to, pathlib.Path(os.getcwd(), "rel/home/keys/mona-pat"))
        self.assertTrue(to.is_absolute())

    def test_group_write_is_refused_without_asking_who_is_in_the_group(self):
        """#3016 review, round 5: an account from a directory service can have this group as
        its primary one and be in no list. So no list is read: group write is refused."""
        (self.root / "mine").mkdir()
        (self.root / "mine").chmod(0o775)
        self.under("mine")
        asked = AssertionError("the account database was asked who is in the group")
        with mock.patch.object(pwd, "getpwall", side_effect=asked), \
                mock.patch.object(pwd, "getpwuid", side_effect=asked), \
                mock.patch.object(grp, "getgrgid", side_effect=asked):
            self.refused(f"{self.root / 'mine'} is mode 775: group or other can write it, so "
                         f"they can replace what is in it. If it is yours alone: chmod go-w "
                         f"{self.root / 'mine'}")
        self.assertFalse(self.keys.exists())
        (self.root / "mine").chmod(0o755)                # the one command it named
        self.assertEqual(start_keys.save(TOKEN, self.to), "")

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

    def test_a_strangers_link_on_the_way_is_refused_however_safe_where_it_leads(self):
        """#3016 review, round 4: in a sticky directory a link's owner can still repoint it."""
        (self.root / "tmp").mkdir()
        (self.root / "tmp").chmod(0o1777)
        (self.root / "safe").mkdir(mode=0o700)
        link = self.root / "tmp" / "home"
        link.symlink_to(self.root / "safe")
        self.under("tmp", "home")
        self.assertEqual(start_keys.check(TOKEN, self.to), "")       # this user's own link: fine
        real, mine = os.lstat, os.getuid()

        def strangers(path, *args, **kwargs):                        # the link alone is another's
            info = real(path, *args, **kwargs)
            theirs = os.stat_result((*info[:4], mine + 7, *info[5:]))
            return theirs if pathlib.Path(path) == link else info
        with mock.patch.object(start_keys.os, "lstat", side_effect=strangers):
            self.refused(f"{link} is a link owned by uid {mine + 7}, not by you ({mine}) or root")
        self.assertEqual(list((self.root / "safe").iterdir()), [])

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


for _name in dir(keys.Keys):                               # the fixture's own tests are not ours
    if _name.startswith("test_"):
        setattr(Way, _name, None) if _name not in vars(Way) else None

if __name__ == "__main__":
    unittest.main()
