"""For a backup, only "not there" means missing (#3961, #3962, #3963, #3985, #3986).

Anything that is there and cannot be read stops the backup, with no new archive left and no
earlier one pruned. Each case here is one a backup once answered with an archive that held less,
said nothing, and verified.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import errno
import io
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config, doctor, routes  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.state import backup, backup_reads, backup_walk, migrate, restore_checks  # noqa: E402

EIO = OSError(errno.EIO, "Input/output error")
REAL_CRON_JOBS = cli_common._cron_jobs      # the fixture replaces it; some tests need the real one


def failing(method: str, at: Path, error: OSError = EIO):
    """``Path.<method>`` raises ``error`` for path ``at`` and is itself for every other. For
    ``stat``, only when it follows a symlink: ``lstat`` is ``stat`` asked not to."""
    real = getattr(Path, method)

    def answer(path, *args, **kwargs):
        if path == at and kwargs.get("follow_symlinks", True):
            raise error
        return real(path, *args, **kwargs)
    return mock.patch.object(Path, method, autospec=True, side_effect=answer)


class Fixture(tb.Base):
    def refused(self, saying: str, broken):
        """Two default backups, then one made while ``broken`` (a patch) is in force, which must
        fail: nothing new is left, nothing pruned."""
        kept = [backup.create(keep=0) for _ in range(2)]
        before = sorted(kept[0].parent.iterdir())
        with broken, self.assertRaises(backup.BackupError) as raised:
            backup.create(keep=1)
        self.assertIn(saying, str(raised.exception))
        self.assertEqual(sorted(kept[0].parent.iterdir()), before, "no new archive, none pruned")

    def archived(self, out: Path) -> set[str]:
        return {entry["path"] for entry in backup.read_manifest(out)["files"]}


class LinkedStateDirectory(Fixture):
    """#3961: a state directory moved to another disk and linked back."""

    def setUp(self):
        super().setUp()
        self.elsewhere = self.root / "big-disk" / "one"
        self.elsewhere.parent.mkdir()
        self.state.rename(self.elsewhere)
        self.state.symlink_to(self.elsewhere, target_is_directory=True)
        self.queue = self.state / "queue.json"
        self.out = self.root / "b.tar.gz"

    def test_what_the_link_points_to_is_backed_up_under_its_usual_path(self):
        backup.create(self.out)
        self.assertIn(str(self.queue), self.archived(self.out), "by the loop's own spelling")
        self.assertFalse([path for path in self.archived(self.out) if "big-disk" in path])
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_on_a_host_without_the_link_a_restore_makes_an_ordinary_directory(self):
        text = self.queue.read_text()
        backup.create(self.out)
        self.state.unlink()                         # a new machine: no link, no other disk
        code, out = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.state.is_dir() and not self.state.is_symlink())
        self.assertEqual(self.queue.read_text(), text)

    def test_with_the_link_still_there_a_restore_says_why_and_what_to_do(self):
        (self.elsewhere / "second.json").write_text("{}")
        backup.create(self.out)
        before = self.queue.read_text()
        self.queue.write_text('{"changed": "since"}')
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, out = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run,
                                         force=True)
                self.assertEqual(code, 2, out)
                self.assertEqual(out.count(f"{self.state} is a symlink (to {self.elsewhere})"), 1,
                                 "said once, not once for each file behind the link")
                self.assertIn("a restore never writes to a path behind a symlink", out)
                self.assertIn(f"mv {self.state} {self.state}.link", out)
                self.assertIn("restore again", out)
                self.assertEqual(self.queue.read_text(), '{"changed": "since"}', "nothing written")
        self.assertNotEqual(before, self.queue.read_text())

    def test_a_restore_offers_the_way_out_only_for_a_directory_of_this_installs(self):
        """Review of #3988, F2. The path comes from the archive, which is not trusted: the advice
        to move a link aside was printed for whichever link came first on it, a system directory
        or the Hermes home included."""
        from diaktoros.state import restore_checks
        plain = "outside this plugin's places"
        outside = self.root / "system"
        (outside / "real").mkdir(parents=True)
        (outside / "sbin").symlink_to(outside / "real", target_is_directory=True)
        said = restore_checks._misplaced(outside / "sbin" / "evil", True)[0]
        self.assertIn(plain, said)
        self.assertIn(f"({outside / 'sbin'} is a symlink)", said)
        self.assertNotIn("mv ", said)
        # A single file of the plugin's that is a link: no "ordinary directory" is promised.
        home = config.home()
        (home / "diaktoros-runtime.json").rename(self.root / "runtime.json")
        (home / "diaktoros-runtime.json").symlink_to(self.root / "runtime.json")
        said = restore_checks._misplaced(home / "diaktoros-runtime.json", True)[0]
        self.assertTrue(plain in said and "mv " not in said and "ordinary directory" not in said)
        # A link above the Hermes home (a host whose /home is one): the first link on the path
        # is not this install's to move, whatever lies below it.
        with mock.patch.object(config, "home", return_value=outside / "sbin" / "home"):
            said = restore_checks._misplaced(outside / "sbin" / "home" / "state" / "x", True)[0]
        self.assertTrue(plain in said and "mv " not in said)
        self.assertIn(f"({outside / 'sbin'} is a symlink)", said)
        # The loop's own state directory, the one case it fits.
        self.assertIn(f"mv {self.state} {self.state}.link",
                      restore_checks._misplaced(self.queue, True)[0])

    def test_a_live_loops_state_directory_outside_the_home_gets_the_way_out(self):
        """Review of #3988, round 2, F6: every link that got the advice was below the Hermes
        home, so nothing failed without the other half of the rule."""
        from diaktoros.state import restore_checks
        custom = self.root / "data" / "one"
        custom.parent.mkdir()
        (self.root / "data-disk").mkdir()
        custom.symlink_to(self.root / "data-disk", target_is_directory=True)
        self.assertNotIn(config.home(), custom.parents)
        self.assertNotIn("mv ", restore_checks._misplaced(custom / "queue.json", True)[0],
                         "no loop here uses it yet")
        loop_file = config.config_dir() / "one.json"
        loop_file.write_text(json.dumps({**json.loads(loop_file.read_text()),
                                         "state_dir": str(custom)}))
        said = restore_checks._misplaced(custom / "queue.json", True)[0]
        self.assertIn(f"{custom} is a symlink (to {self.root / 'data-disk'})", said)
        self.assertIn(f"mv {custom} {custom}.link", said)

    def test_with_the_hermes_home_a_link_a_restore_does_not_say_to_move_it(self):
        """Following that advice gave a new home without the logins and profiles, which no
        archive holds."""
        backup.create(self.out)
        home = config.home()
        home.rename(self.root / "home-real")
        home.symlink_to(self.root / "home-real", target_is_directory=True)
        code, out = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=True, force=True)
        self.assertEqual(code, 2, out)
        self.assertIn("outside this plugin's places", out)
        self.assertIn(f"({home} is a symlink)", out)
        self.assertNotIn("mv ", out)

    def test_an_archive_naming_a_path_behind_another_link_gets_no_advice(self):
        backup.create(self.out)
        outside = self.root / "system"
        (outside / "real").mkdir(parents=True)
        (outside / "sbin").symlink_to(outside / "real", target_is_directory=True)
        bad = self.root / "bad.tar.gz"

        def aim(manifest):
            manifest["files"][0]["path"] = str(outside / "sbin" / "evil")
        tb.rewrite_manifest(self.out, bad, aim)
        code, out = self.run_cmd(cli.cmd_restore, file=str(bad), dry_run=True, force=True)
        self.assertEqual(code, 2, out)
        self.assertIn(f"{outside / 'sbin' / 'evil'}: outside this plugin's places", out)
        self.assertNotIn(f"mv {outside}", out)

    def test_a_link_that_cannot_be_followed_stops_the_backup(self):
        self.refused(f"cannot read {self.state}: Input/output error", failing("stat", self.state))


@contextlib.contextmanager
def unmounted(disk: Path):
    """``disk`` is not there for the block: what a link into it looks like with it unmounted."""
    away = disk.with_name(disk.name + ".unmounted")
    disk.rename(away)
    try:
        yield
    finally:
        away.rename(disk)


class LinkToNothing(Fixture):
    """Review of #3988, F1: a symlink whose target is not there is not "not there". The link is,
    and what it stands for cannot be read: a disk that is not mounted emptied the archive, and a
    default backup pruned the good ones."""

    def moved(self, item: Path) -> Path:
        """``item`` moved to another disk and linked back; the disk."""
        disk = self.root / "disk"
        disk.mkdir(exist_ok=True)
        item.rename(disk / item.name)
        item.symlink_to(disk / item.name)
        return disk

    def test_each_thing_a_backup_must_hold_stops_it_when_its_disk_is_gone(self):
        store = doctor.cron_store()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"jobs": self.jobs}))
        things = {"a loop's state directory": self.state,
                  "the loop files' directory": config.config_dir(),
                  "the route registry": routes.subs_path(),
                  "the scheduler's job store": store,
                  "the ledger": config.host_path("ledger")}
        for name, item in things.items():
            with self.subTest(moved=name), \
                 mock.patch.object(cli_common, "_cron_jobs", REAL_CRON_JOBS):
                disk = self.moved(item)
                self.refused(f"cannot read {item}: it is a symlink to {disk / item.name}, which "
                             "is not there (is its disk mounted?)", unmounted(disk))
                item.unlink()                       # put it back for the next one
                (disk / item.name).rename(item)

    def test_a_dead_link_above_the_item_stops_the_backup_too(self):
        """Review of #3988, round 2, F1: only the last name of the path was looked at. With the
        whole state root, a custom state directory's parent, or ``cron/`` moved and linked back,
        the item under it was still "not there" while the disk was gone."""
        store = doctor.cron_store()
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text(json.dumps({"jobs": self.jobs}))
        data = self.root / "data"                   # a custom state_dir, outside the Hermes home
        shutil.copytree(self.state, data / "one")
        layouts = {"the state root of every loop": (self.state.parent, self.state, None),
                   "the parent of a custom state directory": (data, data / "one", data / "one"),
                   "the scheduler's directory": (store.parent, store, None)}
        loop_file = config.config_dir() / "one.json"
        usual = loop_file.read_text()
        for name, (linked, item, state_dir) in layouts.items():
            with self.subTest(moved=name), \
                 mock.patch.object(cli_common, "_cron_jobs", REAL_CRON_JOBS):
                if state_dir:
                    loop_file.write_text(json.dumps({**json.loads(usual), "state_dir": str(state_dir)}))
                disk = self.moved(linked)
                out = self.root / f"{linked.name}.tar.gz"
                backup.create(out)                  # with the disk there, backed up in full
                if item != store:
                    self.assertIn(str(item / "queue.json"), self.archived(out))
                self.refused(f"cannot read {item}: {linked} is a symlink to {disk / linked.name}, "
                             "which is not there (is its disk mounted?)", unmounted(disk))
                linked.unlink()
                (disk / linked.name).rename(linked)
                loop_file.write_text(usual)

    def test_each_symlinked_host_file_stops_the_backup(self):
        """#3993: a symlinked host file stops the backup, names the link, and keeps old archives."""
        @contextlib.contextmanager
        def linked(item: Path):
            disk = self.moved(item)
            try:
                yield
            finally:
                item.unlink()
                (disk / item.name).rename(item)

        for key in backup_walk.HOST_FILES:
            with self.subTest(host_file=key):
                item = config.host_path(key)
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_text("{}")
                with linked(item):                   # where it points, and what to do (#4055)
                    target = os.readlink(item)
                self.refused(f"cannot back up symlinked host file {item} (-> {target}); put the "
                             "file itself there and back up again", linked(item))

    def test_each_dry_run_tries_what_its_backup_would_read_and_write(self):
        """#4132: what is listed was examined and not opened, so a dry run went ahead where the
        backup would stop on a file it may not read."""
        good = self.root / "good.tar.gz"
        backup.create(good)
        queue, ledger = self.state / "queue.json", config.host_path("ledger")
        reading, access, held = backup_walk._open, os.access, ledger.read_bytes()

        def unreadable(source):
            if Path(source) == queue:
                raise PermissionError(errno.EACCES, "Permission denied", str(source))
            return reading(source)
        for name, patch, why in (
                ("a state file", mock.patch.object(backup_walk, "_open", unreadable), f"cannot read {queue}"),
                ("the ledger", contextlib.nullcontext(), f"cannot read the run ledger {ledger}: it is not SQLite"),
                ("the place", mock.patch.object(os, "access", lambda path, mode, **kw: (
                    False if Path(path) == config.home() else access(path, mode, **kw))),
                 f"cannot write in {config.home()}")):
            if name == "the ledger":
                ledger.write_bytes(b"not a database at all")
            before = sorted(self.root.rglob("*"))
            for command, kw in ((cli.cmd_migrate, {}),
                                (cli.cmd_restore, {"file": str(good), "force": True})):
                with self.subTest(name, command=command.__name__), patch:
                    code, text = self.run_cmd(command, dry_run=True, **kw)
                    self.assertEqual(code, 2, text)
                    self.assertIn(why, text)
            self.assertEqual(sorted(self.root.rglob("*")), before, "a dry run makes no file")
            ledger.write_bytes(held)

    def test_a_dry_run_goes_ahead_where_its_backup_does(self):
        """Of what the dry run tries (#4132), a listed file cleaned up since is left out, an empty
        ledger is a ledger, and one that is no regular file is not read: opening a FIFO waits."""
        queue, ledger = self.state / "queue.json", config.host_path("ledger")
        reading, good = backup_walk._open, self.root / "good.tar.gz"
        backup.create(good)

        def gone(source):
            if Path(source) == queue:
                raise FileNotFoundError(errno.ENOENT, "No such file or directory", str(source))
            return reading(source)

        def put(make):
            ledger.rmdir() if ledger.is_dir() else ledger.unlink(missing_ok=True)
            make()
        for name, make in (("a file gone", lambda: None), ("an empty ledger", lambda: put(ledger.touch)),
                           ("no ledger", lambda: put(lambda: None)),
                           ("a FIFO", lambda: put(lambda: os.mkfifo(ledger))),
                           ("a directory", lambda: put(ledger.mkdir))):
            make()
            with self.subTest(name), mock.patch.object(
                    backup_walk, "_open", gone if name == "a file gone" else reading), \
                    mock.patch.object(restore_checks, "open", self.no_fifo, create=True):
                restore_checks.preview_backup()
                out = self.root / f"{name}.tar.gz"
                backup.create(out)
                self.assertEqual(str(queue) in self.archived(out), name != "a file gone")

    @staticmethod
    def no_fifo(path, *args, **kw):
        assert Path(path).is_file(), f"opened {path}, which is no regular file"
        return open(path, *args, **kw)

    def test_a_dry_run_is_refused_where_the_archive_cannot_be_put(self):
        """#4152: a link to nothing was passed over, and the home above it can be written."""
        good, place = self.root / "good.tar.gz", backup.backups_dir()
        backup.create(good)
        for name, make, why in (
                ("a link to nothing", lambda: place.symlink_to(self.root / "no-disk"), "is its disk mounted?"),
                ("a file", lambda: (place.unlink(), place.write_text("x")), f"cannot write in {place}"),
                ("not to be written", lambda: (place.unlink(), place.mkdir(0o500)), f"cannot write in {place}")):
            if name == "not to be written" and os.geteuid() == 0:
                continue                                 # root may write anywhere
            make()
            for command, kw in ((cli.cmd_migrate, {}),
                                (cli.cmd_restore, {"file": str(good), "force": True})):
                for dry_run in (True, False):
                    with self.subTest(name, command=command.__name__, dry_run=dry_run):
                        code, text = self.run_cmd(command, dry_run=dry_run, **kw)
                        self.assertEqual(code, 2, text)
                        if dry_run:
                            self.assertIn(why, text)

    def test_a_dry_run_tries_the_files_only_the_undo_backup_takes(self):
        """#4152: the kept state of a loop that no config names any more."""
        good, queue = self.root / "good.tar.gz", self.state / "queue.json"
        backup.create(good)
        (config.config_dir() / "one.json").unlink()
        reading = backup_walk._open

        def unreadable(source):
            if Path(source) == queue:
                raise PermissionError(errno.EACCES, "Permission denied", str(source))
            return reading(source)
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run), mock.patch.object(backup_walk, "_open", unreadable):
                code, text = self.run_cmd(cli.cmd_restore, file=str(good), dry_run=dry_run, force=True)
                self.assertEqual(code, 2, text)
                self.assertIn(f"cannot read {queue}", text)

    def with_tokens(self, **tokens):
        loop_file = config.config_dir() / "one.json"
        loop_file.write_text(json.dumps({**json.loads(loop_file.read_text()), "tokens": tokens}))

    def test_a_token_path_under_the_users_home_and_one_that_is_not_there(self):
        """#4136: ``~/`` is how the config's own example spells one; a missing one stops nothing."""
        pat = self.state / "reviewer.pat"
        pat.write_text("FAKE-SECRET")
        pat.chmod(0o600)
        with mock.patch.dict(os.environ, {"HOME": str(self.root)}):
            self.with_tokens(reviewer=f"~/{pat.relative_to(self.root)}", fixer=str(self.state / "gone.pat"))
            backup.create(self.root / "b.tar.gz")
        self.assertNotIn(str(pat), self.archived(self.root / "b.tar.gz"))
        self.assertIn(str(self.state / "queue.json"), self.archived(self.root / "b.tar.gz"))

    def test_a_token_hermes_keeps_is_not_taken_for_a_file_of_that_name(self):
        (self.state / "hermes").write_text("{}")
        self.with_tokens(reviewer="hermes")
        with contextlib.chdir(self.state):
            backup.create(self.root / "b.tar.gz")
        self.assertIn(str(self.state / "hermes"), self.archived(self.root / "b.tar.gz"))

    def test_a_token_file_two_walks_meet_is_named_once(self):
        loop_file, pat = config.config_dir() / "one.json", self.state / "in" / "reviewer.pat"
        pat.parent.mkdir()
        pat.write_text("FAKE-SECRET")
        self.with_tokens(reviewer=str(pat))
        (loop_file.parent / "two.json").write_text(json.dumps({
            **json.loads(loop_file.read_text()), "id": "two", "repo": "owner/two",
            "state_dir": str(pat.parent)}))
        backup.create(self.root / "b.tar.gz")
        self.assertEqual(backup.read_manifest(self.root / "b.tar.gz")["skipped"], [str(pat)])

    def test_a_token_path_no_file_can_have_is_refused_in_words(self):
        """An archive that lists one is refused by every restore (#4133), so none is written, and a
        migrate that would take one first pauses nothing."""
        for path in ("/a\0b", "/a\ud800b"):
            self.with_tokens(reviewer=path)
            for command, kw in ((cli.cmd_backup, {"out": None, "keep": None, "verify": None}),
                                (cli.cmd_migrate, {"dry_run": True}), (cli.cmd_migrate, {"dry_run": False})):
                with self.subTest(path=ascii(path), command=command.__name__, **kw):
                    code, text = self.run_cmd(command, **kw)
                    self.assertEqual((code, migrate.paused()), (2, None), text)
                    self.assertIn("loop one: no file can have the token path it gives rev", text)
                    self.assertIn(ascii(path), text)
        self.assertEqual(list(backup.backups_dir().glob("*.tar.gz")), [])

    def test_a_loops_token_and_key_files_are_left_out_wherever_they_are(self):
        """#4136: the docs say no archive holds them, and one kept in a state directory was."""
        loop_file = config.config_dir() / "one.json"
        pat, key = self.state / "reviewer.pat", self.state / "deep" / "app.pem"
        key.parent.mkdir()
        for path in (pat, key):
            path.write_text("FAKE-SECRET")
            path.chmod(0o600)
        os.link(pat, self.state / "copy-of-it")            # another name of the same file
        old = self.root / "old.tar.gz"
        backup.create(old)                                 # no loop names them yet: as before
        loop_file.write_text(json.dumps({**json.loads(loop_file.read_text()),
                                         "tokens": {"reviewer": str(pat), "fixer": "hermes"},
                                         "apps": {"an-app[bot]": {"app_id": 1, "key_file": str(key)}}}))
        out = self.root / "b.tar.gz"
        code, text = self.run_cmd(cli.cmd_backup, out=str(out), keep=None, verify=None)
        self.assertEqual(code, 0, text)
        names = [str(pat), str(key), str(self.state / "copy-of-it")]
        self.assertEqual(self.archived(out) & set(names), set())
        self.assertIn(str(self.state / "queue.json"), self.archived(out))
        line = next(line for line in text.splitlines() if "token and key files" in line)
        for name in names:
            self.assertIn(name, line)
        # An archive that holds one is restored as it is, and its undo holds what it replaced.
        pat.write_text("NEWER-SECRET")
        code, text = self.run_cmd(cli.cmd_restore, file=str(old), dry_run=False, force=True)
        self.assertEqual((code, pat.read_text()), (0, "FAKE-SECRET"), text)
        [undo] = backup.backups_dir().glob("diaktoros-pre-restore-*")
        self.assertIn(str(pat), self.archived(undo))

    def test_each_dry_run_answers_as_the_real_run_when_the_backup_would_be_refused(self):
        """#4054: ``migrate``'s said it would go ahead, and ``restore``'s refused for a backup the
        restore does not take, with nothing of the archive's on the host yet."""
        good, one = self.root / "good.tar.gz", self.root / "one.tar.gz"
        queue = self.state / "queue.json"
        backup.create(good)
        tb.rewrite_manifest(good, one, lambda manifest: manifest.update(
            files=[entry for entry in manifest["files"] if entry["path"] == str(queue)],
            routes={}, cron=None))
        saved = queue.read_text()
        runtime = config.host_path("runtime")
        self.moved(runtime)
        why = f"cannot back up symlinked host file {runtime}"
        for dry_run, said in ((True, "would fail"), (False, "failed")):
            with self.subTest("migrate", dry_run=dry_run):
                code, text = self.run_cmd(cli.cmd_migrate, dry_run=dry_run)
                self.assertEqual(code, 2, text)
                self.assertIn(f"cannot migrate: the backup before it {said} ({why}", text)
                self.assertNotIn("would write", text)
            with self.subTest("restore over a file", dry_run=dry_run):
                code, text = self.run_cmd(cli.cmd_restore, file=str(one), dry_run=dry_run, force=True)
                self.assertEqual(code, 2, text)
                self.assertIn(why, text)
        queue.unlink()
        for dry_run in (True, False):
            with self.subTest("restore of what is not there", dry_run=dry_run):
                code, text = self.run_cmd(cli.cmd_restore, file=str(one), dry_run=dry_run, force=True)
                self.assertEqual(code, 0, text)
        self.assertEqual(queue.read_text(), saved)

    def test_migrates_dry_run_reads_what_its_backup_would(self):
        """#4054: the route registry, the job store and the ledger go into the archive too. A sound
        install is previewed as before, with nothing written."""
        registry = routes.subs_path()
        usual = registry.read_text()
        registry.write_text("not JSON")
        code, text = self.run_cmd(cli.cmd_migrate, dry_run=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"the backup before it would fail (cannot read the route registry {registry}", text)
        registry.write_text(usual)
        ledger = config.host_path("ledger")
        disk = self.moved(ledger)
        with unmounted(disk):
            code, text = self.run_cmd(cli.cmd_migrate, dry_run=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"the backup before it would fail (cannot read {ledger}", text)
        code, text = self.run_cmd(cli.cmd_migrate, dry_run=True)
        self.assertEqual(code, 0, text)
        self.assertIn("backup: would write ", text)
        self.assertFalse(backup.backups_dir().exists())

    def test_a_path_that_is_really_not_there_is_still_absent(self):
        """Nothing on the way is a dead link: a missing directory, and one below a live link."""
        missing = self.root / "no" / "such" / "place"
        self.assertIsNone(backup_walk.kind(missing, backup.BackupError, follow=True))
        self.assertIsNone(backup_walk.kind(missing, backup.BackupError))
        self.moved(self.state)
        self.assertIsNone(backup_walk.kind(self.state / "absent.json", backup.BackupError))
        self.assertEqual(backup_walk.named(missing, ".json", backup.BackupError), [])

    def test_with_the_disk_there_each_is_backed_up_through_its_link(self):
        for item in (self.state, config.config_dir(), routes.subs_path(), config.host_path("ledger")):
            self.moved(item)
        out = self.root / "b.tar.gz"
        backup.create(out)
        manifest = backup.read_manifest(out)
        self.assertEqual(manifest["loops"], ["one"])
        self.assertIn("one-review", manifest["routes"])
        self.assertLessEqual({str(self.state / "queue.json"), str(config.host_path("ledger"))},
                             self.archived(out))

    def test_a_loop_file_directory_that_is_no_directory_stops_the_backup(self):
        cfg = config.config_dir()
        shutil.rmtree(cfg)
        cfg.write_text("not a directory")
        with self.assertRaises(backup.BackupError) as raised:
            backup.create(self.root / "b.tar.gz")
        self.assertIn(f"cannot read {cfg}: Not a directory", str(raised.exception))


class NestedRoots(unittest.TestCase):
    """#3962: one walked directory inside another."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.outer = self.root / "state"
        self.inner = self.outer / "b" / "c"
        self.inner.mkdir(parents=True)
        (self.inner / "f").write_text("mine")
        self.outside = self.root / "outside"
        (self.outside / "c").mkdir(parents=True)
        (self.outside / "c" / "f").write_text("SECRET")
        self.tar = tarfile.open(fileobj=io.BytesIO(), mode="w")
        self.addCleanup(self.tar.close)

    def walk(self, *roots):
        for root in roots:
            backup_walk.entries(root, backup.BackupError)

    def test_a_symlink_put_between_two_walked_roots_is_not_followed(self):
        for walked in ((self.outer,), (self.outer, self.inner)):
            with self.subTest(inner_root_walked=len(walked) == 2):
                self.walk(*walked)
                (self.outer / "b").rename(self.root / "moved")
                (self.outer / "b").symlink_to(self.outside, target_is_directory=True)
                with self.assertRaises(OSError):
                    backup_walk.add(self.tar, self.inner / "f", "files/0")
                self.assertEqual(self.tar.getnames(), [])
                (self.outer / "b").unlink()
                (self.root / "moved").rename(self.outer / "b")

    def test_a_walked_root_replaced_by_another_directory_is_not_read(self):
        self.walk(self.inner)
        self.inner.rename(self.root / "moved")
        (self.outside / "c").rename(self.inner)
        with self.assertRaises(OSError) as raised:
            backup_walk.add(self.tar, self.inner / "f", "files/0")
        self.assertEqual(raised.exception.errno, errno.ESTALE)

    def test_a_symlink_that_was_there_when_the_roots_were_walked_still_works(self):
        """A state directory reached through a link inside another one: backed up today."""
        (self.outer / "link").symlink_to(self.outside, target_is_directory=True)
        through = self.outer / "link" / "c"
        self.walk(self.outer, through)
        backup_walk.add(self.tar, through / "f", "files/0")
        backup_walk.add(self.tar, self.inner / "f", "files/1")
        self.assertEqual(self.tar.getnames(), ["files/0", "files/1"])


class LockFile(Fixture):
    """#3963: a lock-named file directly in a state directory."""

    def test_one_that_cannot_be_examined_stops_the_backup(self):
        lock = self.state / "state.lock"
        lock.write_text("data")
        self.refused(f"cannot read {lock}: Input/output error", failing("stat", lock))

    def test_an_empty_one_is_left_out_and_one_with_data_is_kept(self):
        empty, full = self.state / "state.lock", self.state / "sweep.lock"
        empty.touch()
        full.write_text("data")
        self.assertIn(full.name, backup._load_writers())
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertIn(str(full), self.archived(out))
        self.assertNotIn(str(empty), self.archived(out))

    def test_one_gone_since_the_listing_is_nothing_to_archive(self):
        lock = self.state / "state.lock"
        self.assertTrue(backup._transient(lock, self.state))


class RoutesAndJob(Fixture):
    """#3985: the route registry and the scheduler's job store."""

    def test_a_registry_that_cannot_be_read_stops_the_backup(self):
        registry = routes.subs_path()
        denied = PermissionError(errno.EACCES, "Permission denied")
        for name, broken in (("examined", failing("stat", registry)),
                             ("read", failing("read_text", registry, denied))):
            with self.subTest(cannot_be=name):
                self.refused(f"cannot read the route registry {registry}"
                             if name == "read" else f"cannot read {registry}", broken)

    def test_a_registry_that_is_not_a_table_of_routes_stops_the_backup(self):
        registry, good = routes.subs_path(), routes.subs_path().read_text()
        for text, saying in ((good[: len(good) // 2], "it is not JSON"),
                             ("[]", "it holds no table of routes"),
                             ("null", "it holds no table of routes"),   # not "no registry"
                             ("\xff\xfe".encode("latin-1"), "cannot read the route registry")):
            with self.subTest(saying=saying):
                kept = [backup.create(keep=0) for _ in range(2)]
                registry.write_bytes(text if isinstance(text, bytes) else text.encode())
                with self.assertRaises(backup.BackupError) as raised:
                    backup.create(keep=1)
                self.assertIn(saying, str(raised.exception))
                self.assertTrue(all(path.exists() for path in kept))
                registry.write_text(good)
                self.assertEqual(routes.all_routes() and "one-review" in routes.all_routes(), True)

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_a_registry_without_permission_stops_the_backup(self):
        registry = routes.subs_path()
        kept = [backup.create(keep=0) for _ in range(2)]
        registry.chmod(0)
        self.addCleanup(registry.chmod, 0o600)
        with self.assertRaises(backup.BackupError) as raised:
            backup.create(keep=1)
        self.assertIn(f"cannot read the route registry {registry}", str(raised.exception))
        self.assertTrue(all(path.exists() for path in kept))

    def test_no_registry_is_no_routes(self):
        routes.subs_path().unlink()
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertEqual(backup.read_manifest(out)["routes"], {})

    def test_the_everyday_reader_stays_best_effort(self):
        routes.subs_path().write_text("{ not json")
        self.assertEqual(routes.all_routes(), {})

    def test_a_job_store_that_cannot_be_read_stops_the_backup(self):
        store = doctor.cron_store()
        unreadable = mock.patch.object(cli_common, "_cron_jobs",
                                       return_value=(None, f"{store} is not readable JSON (x)"))
        self.refused(f"cannot read the scheduler's job store: {store} is not readable JSON",
                     unreadable)
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("{}")
        self.refused(f"cannot read {store}: Input/output error", failing("stat", store))

    def test_the_real_job_reader_looks_once_and_an_error_is_never_no_job(self):
        """Review of #3988, F4: the store was examined strictly and then asked again with
        ``exists()``, which on Python 3.14 answers "no" for an error. The fixture stands in for
        ``_cron_jobs``; here it is the real one."""
        store = doctor.cron_store()
        store.parent.mkdir(parents=True, exist_ok=True)
        good = json.dumps({"jobs": self.jobs})
        with mock.patch.object(cli_common, "_cron_jobs", REAL_CRON_JOBS):
            store.write_text(good)
            out = self.root / "with-job.tar.gz"
            backup.create(out)
            self.assertEqual(backup.read_manifest(out)["cron"]["name"], "diaktoros watchdog")
            @contextlib.contextmanager
            def cut_short():
                store.write_text(good[: len(good) // 2])
                try:
                    yield
                finally:
                    store.write_text(good)
            for name, broken in (("cut short", cut_short()),
                                 ("an error at the read", failing("read_text", store)),
                                 ("an error at any stat", failing("stat", store))):
                with self.subTest(store=name):
                    self.refused("cannot read", broken)
            store.unlink()
            out = self.root / "no-store.tar.gz"
            backup.create(out)
            self.assertIsNone(backup.read_manifest(out)["cron"])
            with mock.patch.object(Path, "exists", side_effect=AssertionError("a second look")):
                self.assertEqual(REAL_CRON_JOBS({"id": ""}), ([], ""))

    def test_no_job_is_no_job(self):
        self.jobs = []
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertIsNone(backup.read_manifest(out)["cron"])

    def test_what_a_restore_would_overwrite_is_read_the_same_way(self):
        out = self.root / "b.tar.gz"
        backup.create(out)
        manifest = backup.read_manifest(out)
        self.assertIn("route one-review", backup.existing(manifest))
        with failing("stat", routes.subs_path()), self.assertRaises(backup.BackupError):
            backup.existing(manifest)
        with failing("lstat", self.state / "queue.json"), self.assertRaises(backup.BackupError):
            backup.existing(manifest)


class OneListing(Fixture):
    """#3986: the loop files are listed once, and the loops come from that list."""

    def listings(self):
        """A patch of ``os.scandir`` that counts the listings of the loop files' directory."""
        cfg, real, seen = config.config_dir(), os.scandir, []

        def scandir(path="."):
            if not isinstance(path, int) and Path(os.fspath(path)) == cfg:
                seen.append(path)
                if self.fail_first and len(seen) == 1:
                    raise OSError(errno.EIO, "Input/output error")
            return real(path)
        return mock.patch.object(os, "scandir", side_effect=scandir), seen

    def test_a_backup_lists_the_loop_files_once(self):
        self.fail_first = False
        patch, seen = self.listings()
        out = self.root / "b.tar.gz"
        with patch, mock.patch.object(config, "all_loops", side_effect=AssertionError("a second listing")):
            backup.create(out)
        self.assertEqual(len(seen), 1)
        manifest = backup.read_manifest(out)
        self.assertEqual(manifest["loops"], ["one"])
        self.assertIn(str(self.state / "queue.json"), self.archived(out))

    def test_one_failed_listing_stops_the_backup(self):
        """On Python 3.14 the loops' own listing answered "none" while the backup's listed the
        files: an archive with the loop files and no loop's state."""
        self.fail_first = True
        patch, seen = self.listings()
        self.refused(f"cannot read {config.config_dir()}: Input/output error", patch)
        self.assertEqual(len(seen), 1, "nothing listed again after the failure")

    def test_the_loops_are_loaded_as_all_loops_loads_them(self):
        listed = backup_reads.loop_files(backup.BackupError)
        self.assertEqual([loop["id"] for loop in backup_reads.loops(listed)],
                         [loop["id"] for loop in config.all_loops()])
        (config.config_dir() / "broken.json").write_text("{ not json")
        with self.assertRaises(config.ConfigError):
            backup_reads.loops(backup_reads.loop_files(backup.BackupError))

    def test_the_dry_run_of_a_restore_lists_them_once_too(self):
        """Review of #3988, F5: nothing failed with the second listing put back."""
        from diaktoros.state import restore_checks
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.fail_first = False
        patch, seen = self.listings()
        with patch, mock.patch.object(config, "all_loops", side_effect=AssertionError("a second listing")):
            restore_checks.preview_covered(backup.read_manifest(out))
        self.assertEqual(len(seen), 1)

    def test_a_marker_that_cannot_be_examined_stops_the_backup(self):
        from diaktoros.config import install_marker
        marker = install_marker.path("one")
        self.refused(f"cannot read {marker}: Input/output error", failing("lstat", marker))


class UndoCoverage(Fixture):
    """Review of #3988, F5: what a restore's undo backup must hold. Both checks asked
    ``os.path.lexists``, which answers "not there" for a file it could not examine, and nothing
    failed with that put back."""

    def unexaminable(self, target: Path):
        """``os.lstat`` and ``os.stat`` raise for ``target``: every way of asking about it."""
        real_lstat, real_stat = os.lstat, os.stat

        def lstat(path, *args, **kwargs):
            if os.fspath(path) == str(target):
                raise OSError(errno.EIO, "Input/output error")
            return real_lstat(path, *args, **kwargs)

        def stat(path, *args, **kwargs):
            if not isinstance(path, int) and os.fspath(path) == str(target):
                raise OSError(errno.EIO, "Input/output error")
            return real_stat(path, *args, **kwargs)
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(os, "lstat", side_effect=lstat))
        stack.enter_context(mock.patch.object(os, "stat", side_effect=stat))
        return stack

    def test_a_file_a_restore_overwrites_that_cannot_be_examined_stops_the_check(self):
        from diaktoros.state import restore_checks
        stray = self.state.parent / "kept-loop" / "notes.json"     # state no loop names any more
        stray.parent.mkdir()
        stray.write_text("{}")
        self.assertEqual(restore_checks.unlisted_state([str(stray)], [], config.all_loops()), [stray])
        with self.assertRaises(backup.BackupError) as raised:
            restore_checks.require_covered([str(stray)], {"files": []})
        self.assertIn("it would not hold 1 file(s)", str(raised.exception))
        for name, check in (
                ("unlisted_state", lambda: restore_checks.unlisted_state([str(stray)], [], [])),
                ("require_covered", lambda: restore_checks.require_covered([str(stray)], {"files": []}))):
            with self.subTest(check=name), self.unexaminable(stray), \
                 self.assertRaises(backup.BackupError) as raised:
                check()
            self.assertEqual(str(raised.exception), f"cannot read {stray}: Input/output error")



class DirectoryThatCannotBeSynced(Fixture):
    """Review of #4119, F1: a directory that may be written to and not read, or whose filesystem
    syncs none. What is put there is there, and a backup or restore that works goes on working."""

    @contextlib.contextmanager
    def unsyncable(self, folder: Path, error: int):
        """Opening ``folder`` to read (``EACCES``, as with mode 0300), or syncing it, fails."""
        real_open, real_fsync, sync = os.open, os.fsync, mock.Mock()

        def opened(path, flags, *a, **kw):
            if error == errno.EACCES and flags & os.O_DIRECTORY and str(path) == str(folder):
                raise OSError(error, os.strerror(error), str(path))
            return real_open(path, flags, *a, **kw)

        def fsync(fd):
            if error != errno.EACCES and os.path.samestat(os.fstat(fd), os.stat(folder)):
                raise OSError(error, os.strerror(error))
            real_fsync(fd)
        with mock.patch.object(os, "open", opened), mock.patch.object(os, "fsync", fsync), \
                mock.patch.object(os, "sync", sync):
            yield sync

    def test_a_backup_there_is_written_and_the_whole_system_synced_for_it(self):
        drop = self.root / "drop"
        drop.mkdir()
        for error in (errno.EACCES, errno.EINVAL):
            for out in (drop / f"{error}.tar.gz", drop / f"new-{error}" / "b.tar.gz"):
                with self.subTest(errno.errorcode[error], out=out), self.unsyncable(drop, error) as sync:
                    code, text = self.run_cmd(cli.cmd_backup, out=str(out), keep=None, verify=None)
                    self.assertEqual(code, 0, text)
                    self.assertEqual(backup.verify(out)[1], [])
                    sync.assert_called_once_with()

    def test_a_restore_that_makes_a_directory_there_goes_through(self):
        out = self.root / "b.tar.gz"
        backup.create(out)
        state = config.state_dir(config.load_id("one"))
        shutil.rmtree(state)
        with self.unsyncable(state.parent, errno.EACCES) as sync:
            code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
        self.assertEqual(code, 0, text)
        self.assertTrue(state.is_dir() and sync.called)

    def test_a_restore_whose_files_go_there_stops_before_its_rows_commit(self):
        """Round 2, F3: later steps write there too, and their own sync fails: by then the rows
        were the archive's, and no command it named ended the pause."""
        from diaktoros.state import migrate
        queue = config.state_dir(config.load_id("one")) / "queue.json"
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("CREATE TABLE late (x)")
            con.execute("INSERT INTO late VALUES (1)")
            con.commit()
            out = self.root / "b.tar.gz"
            backup.create(out)
            con.execute("UPDATE late SET x = 2")
            con.commit()
            queue.write_text('{"live": 1}')
            for folder in (migrate.marker_path().parent.parent, queue.parent):
                with self.subTest(folder.name), self.unsyncable(folder, errno.EACCES):
                    code, text = self.run_cmd(cli.cmd_restore, file=str(out), dry_run=False, force=True)
                    self.assertEqual(code, 2, text)
                    self.assertEqual(con.execute("SELECT x FROM late").fetchall(), [(2,)], text)
                    self.assertEqual(queue.read_text(), '{"live": 1}')
                    with mock.patch.object(cli.lifecycle, "_migrate", return_value=0):
                        code, text = self.run_cmd(cli.cmd_migrate, dry_run=False)
                    self.assertEqual((code, migrate.paused()), (0, None), text)

    def test_a_disk_that_fails_still_fails_the_backup(self):
        drop = self.root / "drop"
        drop.mkdir()
        with self.unsyncable(drop, errno.EIO):
            code, text = self.run_cmd(cli.cmd_backup, out=str(drop / "b.tar.gz"), keep=None, verify=None)
        self.assertEqual((code, list(drop.iterdir())), (2, []), text)


if __name__ == "__main__":
    unittest.main()
