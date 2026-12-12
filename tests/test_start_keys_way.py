"""The way to the keys directory must be the person's own too (#2965, #3016 review F5).

The loop reads a saved token by its path, later, not through the handle it was written by. So
nothing on that path may be replaceable by anyone but this user or root: not a directory
others can write, not a link someone else owns. On ``test_start_keys``'s fixture (real
directories under a temp root, the umask pinned, every group shared unless a test says not).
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
