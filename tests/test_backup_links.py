"""Links and the backup, and what a restore says when it must refuse.

A backup names every symlink it passes below a directory it archives (#4015), prunes the loops'
caches in the host's directories too (#4029), fails when a walked root goes away under it
(#4014), and says of a dead link at the home's ``state/`` what it says of any other (#4016).
A restore gives a way out when a link's target is gone (#4009), says what stays behind a link
it asks to be moved (#4010), and says what to do about a live registry or job store it cannot
read (#3994). Each piece of advice is followed here, to show that it works.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config, routes  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.cli import lifecycle  # noqa: E402
from diaktoros.state import backup, backup_walk  # noqa: E402

GONE = "which is not there (is its disk mounted?)"


class Strict(io.TextIOWrapper):
    """A stdout that refuses what it cannot encode, as Python's is under ``en_US.UTF-8``. The
    ``StringIO`` the fixture prints into accepts anything."""

    def __init__(self, how: str = "strict"):
        super().__init__(io.BytesIO(), encoding="utf-8", errors=how, write_through=True)

    def getvalue(self) -> str:
        return self.buffer.getvalue().decode("utf-8", "surrogateescape")    # the bytes, as a str


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.disk = self.root / "disk"
        self.disk.mkdir()
        self.out = self.root / "b.tar.gz"

    def put(self, files: dict):
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def add_loop(self, name: str, state: Path):
        one = json.loads((config.config_dir() / "one.json").read_text())
        (config.config_dir() / f"{name}.json").write_text(json.dumps(
            {**one, "id": name, "repo": f"owner/{name}", "state_dir": str(state)}))

    def moved(self, where: Path) -> Path:
        """Move directory ``where`` to the other disk and link it back; where it went."""
        where.mkdir(parents=True, exist_ok=True)
        target = self.disk / where.name
        shutil.move(str(where), str(target))
        where.symlink_to(target, target_is_directory=True)
        return target

    def archived(self, out: Path) -> set[str]:
        return {entry["path"] for entry in backup.read_manifest(out)["files"]}

    def restore(self, archive: Path, dry_run: bool = False):
        return self.run_cmd(cli.cmd_restore, file=str(archive), dry_run=dry_run, force=True)

    def defaults(self) -> list[Path]:
        return sorted(backup.default_out().parent.glob("diaktoros-*.tar.gz"))


class LinksBelow(Fixture):
    """#4015: a symlink below a directory the backup archives is named, and never followed."""

    def test_each_kind_of_link_is_named_with_where_it_points_and_nothing_behind_it_is_taken(self):
        self.put({self.disk / "d" / "r.json": "{}", self.disk / "f.json": "{}"})
        links = {self.state / "artifacts": self.disk / "d",            # to a directory
                 self.state / "one.json": self.disk / "f.json",        # to a file
                 self.state / "logs": self.disk / "nowhere",           # to nothing
                 config.host_path("gate_failures") / "old": self.disk / "d"}   # in a host directory
        for link, target in links.items():
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target)
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        self.assertEqual(sorted(backup.read_manifest(self.out)["skipped"]),
                         sorted([str(link), str(target)] for link, target in links.items()))
        named = sorted(f"{link} -> {target}" for link, target in links.items())
        said = [line for line in text.splitlines() if line.startswith("left out (")]
        self.assertEqual(len(said), 1, text)
        self.assertTrue(said[0].startswith(
            "left out (4 symlink(s): a backup does not follow one below a directory it archives, so "
            "back up what each points to yourself, unless that is in the archive already): "), said)
        for name in named:
            self.assertIn(name, said[0])
        held = self.archived(self.out)
        self.assertFalse([path for path in held if str(self.disk) in path or "artifacts" in path])
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_a_link_to_another_loops_state_directory_is_not_called_left_out(self):
        """That loop's own walk archives it, however the loop file spells the directory."""
        self.put({self.disk / "two" / "queue.json": "{}", self.disk / "three" / "queue.json": "{}"})
        (self.state / "two").symlink_to(self.disk / "two")
        (self.state / "three").symlink_to(self.disk / "three")
        self.add_loop("two", self.state / "two")            # named through the link
        self.add_loop("three", self.disk / "three")         # named directly
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        self.assertEqual(backup.read_manifest(self.out)["skipped"], [])
        self.assertNotIn("left out", text)
        self.assertLessEqual({str(self.state / "two" / "queue.json"),
                              str(self.disk / "three" / "queue.json")}, self.archived(self.out))

    def test_a_linked_cache_directory_is_named_once_as_a_cache(self):
        self.put({self.disk / "deps" / "c": "cache"})
        (self.state / "deps").symlink_to(self.disk / "deps")
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(backup.read_manifest(self.out)["skipped"], [f"{self.state / 'deps'}/"])
        self.assertIn("left out (1 cache directory", text)
        self.assertNotIn("symlink(s)", text)

    def test_a_path_that_reads_like_a_link_is_not_taken_for_one(self):
        """#4034: a link is a pair in the manifest, so no name is guessed at."""
        odd = self.root / "a -> b" / "two"
        self.add_loop("two", odd)
        self.put({odd / "deps" / "c": "cache", odd / "queue.json": "{}", odd / "x -> y.json": "{}"})
        (odd / "logs").symlink_to(self.disk)
        self.live_temp(odd / ".queue.json.abcd1234.dktmp")
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        self.assertIn(f"left out (1 cache directory the host builds again): {odd / 'deps'}/\n", text)
        self.assertIn(f"left out (1 file(s): a writer's in-progress temp files, token and key files, or files removed "
                      f"while the backup ran): {odd / '.queue.json.abcd1234.dktmp'}\n", text)
        self.assertIn(f"already): {odd / 'logs'} -> {self.disk}\n", text)
        self.assertIn(str(odd / "x -> y.json"), self.archived(self.out))

    def test_the_links_already_named_are_not_searched_for_one_by_one(self):
        """#4050: each link was looked up in the list of those named, which is quadratic."""
        class Counting(list):
            searches = 0

            def __contains__(self, item):
                type(self).searches += 1
                return super().__contains__(item)
        for number in range(50):
            (self.state / f"link{number}").symlink_to(self.disk)
        named = Counting()
        for _ in range(2):                  # a second walk of the same directory adds nothing
            backup_walk.entries(self.state, backup.BackupError, (), named)
        self.assertEqual((len(named), Counting.searches), (50, 0))

    def test_two_loops_with_one_state_directory_name_a_link_once(self):
        (self.state / "logs").symlink_to(self.disk)
        self.add_loop("two", self.state)
        backup.create(self.out)
        self.assertEqual(backup.read_manifest(self.out)["skipped"],
                         [[str(self.state / "logs"), str(self.disk)]])

    def test_each_kind_of_thing_left_out_has_a_line_of_its_own_after_the_callers_prefix(self):
        self.put({self.state / "deps" / "c": "cache"})
        (self.state / "logs").symlink_to(self.disk)
        self.live_temp(self.state / ".queue.json.abcd1234.dktmp")
        backup.create(self.out)
        said = lifecycle._left_out(self.out, "backup: ").split("\nbackup: ")
        self.assertEqual([line.split(":")[0].split(" ", 3)[3] for line in said],
                         ["file(s)", "cache directory the host builds again)", "symlink(s)"])

    def test_the_undo_backup_of_a_restore_names_the_link_and_the_restore_says_nothing_new(self):
        """A restore never writes behind a link, so its undo backup loses nothing there."""
        backup.create(self.out)
        (self.state / "logs").symlink_to(self.disk)
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 0, text)
            self.assertNotIn("left out", text)
        undo = max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)
        self.assertEqual(backup.read_manifest(undo)["skipped"], [[str(self.state / "logs"), str(self.disk)]])


class CachesInAHostDirectory(Fixture):
    def test_a_loops_caches_inside_the_gate_failure_ledger_are_left_out_of_that_walk_too(self):
        """#4029: the output said they were left out while the host's walk archived them."""
        ledger = config.host_path("gate_failures")
        inner = ledger / "x"
        self.put({inner / "deps" / "c": "cache", inner / "queue.json": "{}",
                  ledger / "ci-cache" / "kept.json": "{}"})
        self.add_loop("two", inner)
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        held = self.archived(self.out)
        self.assertNotIn(str(inner / "deps" / "c"), held)
        self.assertIn(f"left out (1 cache directory the host builds again): {inner / 'deps'}/", text)
        self.assertLessEqual({str(inner / "queue.json"), str(ledger / "ci-cache" / "kept.json")},
                             held, "a ci-cache/ that is no loop's is state")


class RootGoesAway(Fixture):
    """#4014: a walked root that is gone by the walk, or by the read, fails the backup."""

    def setUp(self):
        super().setUp()
        self.target = self.moved(self.state)
        for _ in range(2):
            self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, keep=5)[0], 0)
        self.before = self.defaults()
        self.assertEqual(len(self.before), 2)

    def refused(self, saying: str):
        code, text = self.run_cmd(cli.cmd_backup, out=None, keep=1)
        self.assertEqual(code, 2, text)
        self.assertIn(saying, text)
        self.assertEqual(self.defaults(), self.before, "the older archives are kept")

    def at(self, function: str, then):
        real = getattr(backup_walk, function)

        def first(*args, **kwargs):
            then(args)
            return real(*args, **kwargs)
        return mock.patch.object(backup_walk, function, first)

    def test_the_disk_goes_before_the_walk_opens_the_root(self):
        def unmount(args):
            if args[0] == self.state and self.target.exists():
                self.target.rename(self.disk / "unmounted")
        with self.at("entries", unmount):
            self.refused(f"cannot read {self.state}: it is a symlink to {self.target}, {GONE}")

    def test_an_ordinary_root_removed_before_the_walk_opens_it(self):
        self.state.unlink()
        shutil.move(str(self.target), str(self.state))

        def remove(args):
            if args[0] == self.state and self.state.exists():
                self.state.rename(self.disk / "removed")
        with self.at("entries", remove):
            self.refused(f"cannot read {self.state}: it was there a moment ago and is gone")

    def test_the_disk_goes_before_the_files_are_read(self):
        def unmount(args):
            if self.state in Path(args[1]).parents and self.target.exists():
                self.target.rename(self.disk / "unmounted")
        with self.at("add", unmount):
            self.refused(f"cannot read {self.state / 'queue.json'}: ")

    def test_a_subdirectory_cleaned_up_before_its_files_are_read_is_still_passed_over(self):
        self.put({self.target / "artifacts" / "7" / "turn.log": "a log"})

        def clean(args):
            shutil.rmtree(self.target / "artifacts", ignore_errors=True)
        with self.at("add", clean):
            code, text = self.run_cmd(cli.cmd_backup, out=None, keep=5)
        self.assertEqual(code, 0, text)
        self.assertIn(str(self.state / "artifacts" / "7" / "turn.log"), text)
        self.assertEqual(len(self.defaults()), 3)


class StateOfTheHome(Fixture):
    def test_a_dead_link_at_the_homes_state_directory_reads_like_any_other_dead_link(self):
        """#4016: it was a bare "[Errno 17] File exists". Mounting the disk is the way out."""
        state = config.home() / "state"
        target = self.moved(state)
        for _ in range(2):
            self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, keep=5)[0], 0)
        before = sorted(target.glob("**/diaktoros-2*.tar.gz")) or self.defaults()
        target.rename(self.disk / "unmounted")
        code, text = self.run_cmd(cli.cmd_backup, out=None, keep=1)
        self.assertEqual((code, text.strip()), (2, f"cannot back up: cannot read {state}: it is a "
                                                   f"symlink to {target}, {GONE}"))
        (self.disk / "unmounted").rename(target)            # the disk is mounted again
        self.assertEqual(before, sorted(target.glob("**/diaktoros-2*.tar.gz")) or self.defaults())
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)


    def test_the_folder_of_the_copy_locks_is_examined_the_same_way(self):
        """The other ``mkdir`` a backup makes before it looks at anything (#4016)."""
        from diaktoros.state import backup_pause, migrate
        folder = migrate.copy_locks()
        shutil.rmtree(folder, ignore_errors=True)
        folder.parent.mkdir(parents=True, exist_ok=True)
        folder.symlink_to(self.disk / "nowhere")
        with self.assertRaises(backup.BackupError) as raised, backup_pause.copying():
            pass
        self.assertEqual(str(raised.exception), f"cannot read {folder}: it is a symlink to "
                                                f"{self.disk / 'nowhere'}, {GONE}")


class NamesThatAreNotText(Fixture):
    """A file name need not be text, and a strict stdout refuses what it cannot encode (review of
    #4031, F2, F6 and F8; #4056). ``backup``, ``migrate`` and ``restore`` make their stdout
    unable to fail, once, so every message that carries a path can be printed: each ends with
    its own exit code, in words, and no pause is left held. Such a byte is shown as Python
    holds it, ``\\udce9`` for ``0xe9``."""

    def strict(self, command, **args):
        from diaktoros.state import migrate
        with mock.patch.object(tb.io, "StringIO", Strict):
            code, text = self.run_cmd(command, **args)
        self.assertIsNone(migrate.migrating(), "no pause is left held")
        return code, text

    def odd(self, make) -> bool:
        """Make something whose name is not text; macOS refuses, and that part is passed by."""
        try:
            make()
        except OSError:
            return False
        return True

    def test_backup_and_migrate_print_a_link_a_cache_directory_and_a_file_of_such_a_name(self):
        from diaktoros.state import migrate
        os.symlink(b"/mnt/caf\xe9", os.fsencode(self.state / "logs"))
        named = self.odd(lambda: os.symlink(b"/mnt/x", os.fsencode(self.state) + b"/na\xefve"))
        loop = Path(os.fsdecode(os.fsencode(self.root) + b"/x\xe9"))
        cache = self.odd(lambda: os.makedirs(os.fsencode(loop) + b"/deps"))
        if cache:
            self.add_loop("two", loop)
            self.live_temp(loop / ".queue.json.abcd1234.dktmp")
        steps = [mock.patch.object(migrate, name, return_value=[])
                 for name in ("settings_step", "shim_step", "files_step", "repo_step")]
        steps.append(mock.patch.object(lifecycle, "_move_watchdog_job", return_value=[]))
        for step in steps:
            step.start()
            self.addCleanup(step.stop)
        for command, args, before in ((cli.cmd_backup, {"out": str(self.out)}, ""),
                                      (cli.cmd_migrate, {"dry_run": False}, "backup: ")):
            with self.subTest(command=command.__name__):
                code, text = self.strict(command, **args)
                self.assertEqual(code, 0, text)
                self.assertIn(f"{self.state / 'logs'} -> /mnt/caf\\udce9", text)
                self.assertIn(f"{before}left out ({1 + named} symlink(s)", text)
                if named:
                    self.assertIn(f"{self.state}/na\\udcefve -> /mnt/x", text)
                if cache:
                    self.assertIn(f"{before}left out (1 cache directory the host builds again): "
                                  f"{self.root}/x\\udce9/deps/\n", text)
                    self.assertIn(f"{self.root}/x\\udce9/.queue.json.abcd1234.dktmp", text)
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_a_dead_link_to_such_a_name_is_refused_in_words_by_backup_and_restore(self):
        """F6: ``state/`` of the home linked to a missing ``caf\\udce9``."""
        backup.create(self.out)
        state = config.home() / "state"
        shutil.move(str(state), str(self.disk / "aside"))
        os.symlink(os.fsencode(self.disk) + b"/caf\xe9", os.fsencode(state))
        code, text = self.strict(cli.cmd_backup, out=str(self.root / "c.tar.gz"))
        self.assertEqual((code, text.strip()), (2, f"cannot back up: cannot read {state}: it is a "
                                                   f"symlink to {self.disk}/caf\\udce9, {GONE}"))
        for dry_run in (True, False):
            code, text = self.strict(cli.cmd_restore, file=str(self.out), dry_run=dry_run, force=True)
            self.assertEqual(code, 2, text)
            self.assertIn(f"restore: REFUSED — {state} is a symlink (to {self.disk}/caf\\udce9, {GONE})",
                          text)

    def test_a_live_link_to_such_a_name_is_refused_in_words_by_restore(self):
        """#4056: the real restore printed it inside its pause, and the error left that held."""
        backup.create(self.out)
        state = config.home() / "state"
        target = os.fsencode(self.disk) + b"/caf\xe9"
        if not self.odd(lambda: os.rename(os.fsencode(state), target)):
            self.skipTest("this filesystem makes no name that is not text")
        os.symlink(target, os.fsencode(state))
        for dry_run in (True, False):
            code, text = self.strict(cli.cmd_restore, file=str(self.out), dry_run=dry_run, force=True)
            self.assertEqual(code, 2, text)
            self.assertIn(f"restore: REFUSED — {state} is a symlink (to {self.disk}/caf\\udce9): "
                          "a restore never writes", text)

    def test_a_stdout_that_writes_the_real_bytes_is_left_alone_and_its_commands_work(self):
        """Review of #4031, F9: under ``C.UTF-8`` and ``POSIX`` stdout is ``surrogateescape``
        and prints any path exactly. Changed to escape, the ``mv`` and ``--allow-state-dir``
        that a restore prints named a path that is not there."""
        outside = os.fsencode(self.root) + b"/ext\xe9"
        if not self.odd(lambda: os.mkdir(outside)):
            self.skipTest("this filesystem makes no name that is not text")
        loop = Path(os.fsdecode(outside))
        (loop / "queue.json").write_text("{}")
        self.add_loop("two", loop)
        backup.create(self.out)

        def printed(**args) -> bytes:
            with mock.patch.object(tb.io, "StringIO", lambda: Strict("surrogateescape")):
                code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), force=True, **args)
            self.assertEqual(code, 2, text)
            said = text.encode("utf-8", "surrogateescape")      # what was printed, byte for byte
            self.assertNotIn(b"\\udc", said)
            return said
        for dry_run in (True, False):
            self.assertIn(b"--allow-state-dir '" + outside + b"' to write it",
                          printed(dry_run=dry_run))
        os.rename(outside, os.fsencode(self.disk) + b"/two")
        os.symlink(os.fsencode(self.disk) + b"/two", outside)
        for dry_run in (True, False):
            said = printed(dry_run=dry_run, allow_state_dir=[str(loop)])
            self.assertIn(b"`mv '" + outside + b"' '" + outside + b".link'`", said)
        subprocess.run([b"sh", b"-c", re.search(rb"`(mv [^`]+)`", said).group(1)], check=True)
        self.assertTrue(os.path.islink(outside + b".link") and not os.path.lexists(outside))
        code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), force=True,
                                  dry_run=False, allow_state_dir=[str(loop)])
        self.assertEqual(code, 0, text)
        self.assertTrue(os.path.isfile(outside + b"/queue.json"))

    def test_a_stdout_that_cannot_be_changed_is_left_alone(self):
        lifecycle._printable()              # whatever stdout the test runner has
        with mock.patch.object(sys, "stdout", io.StringIO()):
            lifecycle._printable()
        closed = Strict()
        closed.close()
        with mock.patch.object(sys, "stdout", closed):
            lifecycle._printable()


class RestoreSaysWhatToDo(Fixture):
    def setUp(self):
        super().setUp()
        self.put({self.state / "artifacts" / "r.json": "{}",
                  config.host_path("gate_failures") / "g.json": "{}"})
        backup.create(self.out)

    def follow(self, text: str):
        """Run the ``mv`` a refusal gives, as printed."""
        command = re.search(r"`(mv [^`]+)`", text).group(1)
        subprocess.run(shlex.split(command), check=True)

    def test_a_link_whose_target_is_gone_is_said_once_with_the_way_out(self):
        """#4009: the disk failed and the archive is what is left."""
        cases = {"a loop's state directory": self.state,
                 "a directory below it": self.state / "artifacts",
                 "the state root": config.host_path("state_root"),
                 "the gate-failure ledger": config.host_path("gate_failures")}
        for what, link in cases.items():
            with self.subTest(what=what):
                target = self.moved(link)
                target.rename(self.disk / f"{link.name}.unmounted")
                for dry_run in (True, False):
                    code, text = self.restore(self.out, dry_run)
                    self.assertEqual(code, 2, text)
                    self.assertEqual(text.count("REFUSED"), 1, text)
                    self.assertIn(f"restore: REFUSED — {link} is a symlink (to {target}, {GONE})", text)
                    self.assertTrue(text.rstrip().endswith("nothing was written"), text)
                self.follow(text)
                self.assertTrue(Path(f"{link}.link").is_symlink())
                code, text = self.restore(self.out)
                self.assertEqual(code, 0, text)
                self.assertFalse(link.is_symlink())
                self.assertEqual((self.state / "artifacts" / "r.json").read_text(), "{}")

    def test_a_target_that_is_there_and_cannot_be_reached_is_not_called_gone(self):
        """Review of #4031, F1. ``os.path.exists`` says no for any error. Here the link leads
        into a loop of links: the restore says so, as on main, and gives no ``mv``, which would
        leave the newer state behind the link."""
        shutil.rmtree(self.state)
        self.state.symlink_to(self.disk / "round")
        (self.disk / "round").symlink_to(self.disk / "round")
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn("Too many levels of symbolic links", text)
            self.assertNotIn("which is not there", text)
            self.assertNotIn("mv ", text)
            # #4051: the real restore says that nothing was written, with or without a job.
            self.assertEqual(text.rstrip().endswith("; nothing was written"), not dry_run, text)
        self.jobs.clear()
        (self.disk / "round").unlink()
        self.state.unlink()
        self.put({self.state / "queue.json": "{}"})
        plain = self.root / "no-job.tar.gz"
        backup.create(plain)
        shutil.rmtree(self.state)
        self.state.symlink_to(self.disk / "round")
        (self.disk / "round").symlink_to(self.disk / "round")
        code, text = self.restore(plain)
        self.assertEqual(code, 2, text)
        self.assertIn("Too many levels of symbolic links", text)
        self.assertTrue(text.rstrip().endswith("; nothing was written"), text)

    @unittest.skipIf(os.geteuid() == 0, "root reads through any permission")
    def test_a_target_behind_a_directory_without_permission_is_refused_for_that(self):
        target = self.moved(self.state)
        (target / "queue.json").write_text('{"newer": 1}')
        self.disk.chmod(0)
        self.addCleanup(self.disk.chmod, 0o700)
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn("Permission denied", text)
            self.assertNotIn("which is not there", text)
            self.assertNotIn("mv ", text)
        self.disk.chmod(0o700)
        self.assertEqual((target / "queue.json").read_text(), '{"newer": 1}')

    def test_a_dead_link_with_no_archived_file_below_it_gets_the_way_out_too(self):
        """#4033, 1 and 3: the archive names the state directory and holds no file in it; and
        the home's ``state/`` with nothing archived below it, where the real restore used to
        stop at making that folder."""
        bare = self.root / "bare.tar.gz"
        state = config.home() / "state"

        def no_state(manifest):
            manifest["files"] = [entry for entry in manifest["files"]
                                 if state not in Path(entry["path"]).parents]
            # One file beside the state directory, none in it: the directory is asked about
            # for itself, not answered from its neighbour.
            manifest["files"][0]["path"] = str(self.state.parent / "beside.json")
        tb.rewrite_manifest(self.out, bare, no_state)
        for link in (self.state, state):
            with self.subTest(link=link):
                target = self.moved(link)
                target.rename(self.disk / f"{link.name}.unmounted")
                for dry_run in (True, False):
                    code, text = self.restore(bare, dry_run)
                    self.assertEqual(code, 2, text)
                    self.assertEqual(text.count("REFUSED"), 1, text)
                    self.assertIn(f"restore: REFUSED — {link} is a symlink (to {target}, {GONE})", text)
                self.follow(text)
                code, text = self.restore(bare)
                self.assertEqual(code, 0, text)
                self.assertTrue(self.state.is_dir() and not link.is_symlink())

    def test_the_homes_state_directory_dead_with_nothing_of_the_archive_below_it(self):
        """Review of #4031, F4 (#4033's third case as it really is): the archive names nothing
        below ``state/``, and the restore itself makes a folder there first."""
        elsewhere = self.root / "elsewhere.tar.gz"
        state = config.home() / "state"

        def away(manifest):
            manifest["files"] = [entry for entry in manifest["files"]
                                 if state not in Path(entry["path"]).parents]
            manifest["state_dirs"] = []
        tb.rewrite_manifest(self.out, elsewhere, away)
        target = self.moved(state)
        target.rename(self.disk / "unmounted")
        for dry_run in (True, False):
            code, text = self.restore(elsewhere, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn(f"restore: REFUSED — {state} is a symlink (to {target}, {GONE})", text)
        self.follow(text)
        code, text = self.restore(elsewhere)
        self.assertEqual(code, 0, text)

    def test_a_path_that_reads_like_the_refusal_is_not_taken_for_a_dead_link(self):
        """Review of #4031, F5: the finished message was searched for "which is not there", and
        the path is part of the message."""
        self.put({self.state / "which is not there" / "a.json": "{}"})
        named = self.root / "named.tar.gz"
        backup.create(named)
        for dry_run in (True, False):
            code, text = self.restore(named, dry_run)
            self.assertEqual(code, 0, text)
        # And with a link on the way that is there: refused for the link, by the later check.
        self.moved(self.state)
        code, text = self.restore(named, dry_run=True)
        self.assertEqual(code, 2, text)
        self.assertIn("restore: will overwrite ", text)

    def test_a_dead_link_is_answered_before_the_live_files_are_read(self):
        """With no watchdog job in the archive the job-store check looks at the files first,
        and would stop on the link with no way out."""
        self.jobs.clear()
        plain = self.root / "no-job.tar.gz"
        backup.create(plain)
        target = self.moved(self.state)
        target.rename(self.disk / "unmounted")
        for dry_run in (True, False):
            code, text = self.restore(plain, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn(f"restore: REFUSED — {self.state} is a symlink (to {target}, {GONE})", text)

    def test_a_manifest_that_is_not_what_it_should_be_is_refused_in_words(self):
        """Review of #4031, F3: these reads ran outside the guard that puts an error in words."""
        self.jobs.clear()
        plain = self.root / "no-job.tar.gz"
        backup.create(plain)
        for change in ({"routes": 7},):
            with self.subTest(change=change):
                damaged = self.root / "damaged.tar.gz"
                tb.rewrite_manifest(plain, damaged, lambda m, change=change: m.update(change))
                for dry_run in (True, False):
                    code, text = self.restore(damaged, dry_run)
                    self.assertEqual(code, 2, text)
                    self.assertTrue(text.startswith("cannot restore: "), text)
                    self.assertIn("'int' object is not iterable", text)
                    self.assertEqual(text.rstrip().endswith("; nothing was written"), not dry_run)
                damaged.unlink()

    def test_a_dead_link_behind_a_live_one_is_named_and_one_move_clears_both(self):
        """#4033, 2: only the outermost link was looked at."""
        state = config.home() / "state"
        behind = self.moved(state)
        inner = behind / "diaktoros" / "one"
        shutil.move(str(inner), str(self.disk / "one"))
        inner.symlink_to(self.disk / "nowhere")
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertEqual(text.count("REFUSED"), 1, text)
            self.assertIn(f"restore: REFUSED — {state} is a symlink (to {behind}; below it "
                          f"{self.state} is a symlink to {self.disk / 'nowhere'}, {GONE})", text)
        self.follow(text)
        code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)
        self.assertEqual((self.state / "queue.json").read_text(), '{"owner/one#7": {"head": "abc"}}')

    def test_a_link_to_a_single_file_is_not_promised_an_ordinary_directory(self):
        self.moved(self.state).rename(self.disk / "aside")
        (self.disk / self.state.name).write_text("a file")
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertNotIn("ordinary directory", text)
            self.assertNotIn("mv ", text)

    def test_a_dead_link_where_a_file_goes_is_not_taken_for_a_moved_directory(self):
        (self.state / "queue.json").unlink()
        (self.state / "queue.json").symlink_to(self.disk / "nowhere")
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn(f"({self.state / 'queue.json'} is a symlink)", text)
            self.assertNotIn("mv ", text)

    def test_a_dead_link_that_is_not_this_installs_gets_no_command(self):
        """The archive is not trusted: a path it names outside the plugin's places is refused
        as before, without a ``mv`` for somebody else's link."""
        elsewhere = self.root / "elsewhere"
        elsewhere.symlink_to(self.root / "nowhere")
        aimed = self.root / "aimed.tar.gz"

        def aim(manifest):
            manifest["files"][0]["path"] = str(elsewhere / "x.json")
        tb.rewrite_manifest(self.out, aimed, aim)
        for dry_run in (True, False):
            code, text = self.restore(aimed, dry_run)
            self.assertEqual(code, 2, text)
            self.assertNotIn("mv ", text)
            self.assertIn(f"cannot read {elsewhere / 'x.json'}: {elsewhere} is a symlink to", text)

    def test_the_advice_says_what_stays_behind_the_link_and_following_it_leaves_that_there(self):
        """#4010: ``state/`` of the home holds more than the plugin's files."""
        state = config.home() / "state"
        target = self.moved(state)
        (target / "other-tool.json").write_text("not the plugin's")
        code, text = self.restore(self.out, dry_run=True)
        self.assertEqual(code, 2, text)
        self.assertIn("anything else in the directory stays where the link pointed", text)
        self.assertIn("restore: will overwrite ", text)     # a live link: refused where it was
        self.follow(text)
        code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)
        self.assertFalse((state / "other-tool.json").exists())
        self.assertEqual((target / "other-tool.json").read_text(), "not the plugin's")
        self.assertEqual((self.state / "queue.json").read_text(), '{"owner/one#7": {"head": "abc"}}')

    def test_a_damaged_route_registry_is_refused_with_what_to_do_and_doing_it_works(self):
        """#3994: a damaged registry is a reason to restore."""
        registry = routes.subs_path()
        registry.write_text(registry.read_text()[:40])
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 2, text)
            self.assertIn(f"cannot restore: cannot read the route registry {registry}: it is not JSON",
                          text)
            self.assertIn(". Repair that file, or move it aside and restore again; moving the "
                          "registry takes every route that is not this plugin's with it (the "
                          "archive does not hold those), so put them back afterwards", text)
            self.assertEqual(text.rstrip().endswith("; nothing was written"), not dry_run, text)
            self.assertNotIn("job", text)
        registry.rename(registry.with_name("subs.json.damaged"))
        code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)
        self.assertEqual(sorted(json.loads(registry.read_text())), ["one-fix", "one-review"],
                         "the cost the message names: the route that was somebody else's is gone")

    def test_an_archive_without_a_watchdog_job_meets_a_damaged_job_store_the_same_both_times(self):
        """#4032: the undo backup reads the job store whenever the restore overwrites anything,
        so the dry run passed what the restore refused."""
        self.jobs.clear()
        plain = self.root / "no-job.tar.gz"
        backup.create(plain)
        self.assertIsNone(backup.read_manifest(plain)["cron"])
        with mock.patch.object(cli_common, "_cron_jobs", lambda loop: (None, "jobs.json is not JSON")):
            for dry_run in (True, False):
                code, text = self.restore(plain, dry_run)
                self.assertEqual(code, 2, text)
                self.assertIn("cannot restore: cannot read the scheduler's job store: jobs.json is "
                              "not JSON. Repair that file, or move it aside", text)
            # A restore that overwrites nothing takes no undo backup, and does not read it.
            from diaktoros.state import restore_checks
            with mock.patch.object(backup, "existing", return_value=[]):
                restore_checks.live_readable(backup.read_manifest(plain))

    def test_a_job_store_that_cannot_be_read_is_refused_with_what_moving_it_costs(self):
        readable = []

        def jobs(loop):
            return (self.jobs, "") if readable else (None, "jobs.json is not JSON")
        with mock.patch.object(cli_common, "_cron_jobs", jobs):
            for dry_run in (True, False):
                code, text = self.restore(self.out, dry_run)
                self.assertEqual(code, 2, text)
                self.assertIn("cannot restore: cannot read the scheduler's job store: jobs.json is "
                              "not JSON. Repair that file, or move it aside and restore again; moving "
                              "the job store takes every other scheduled job with it (the archive "
                              "does not hold those), so put them back afterwards", text)
            readable.append(True)                           # repaired, or moved aside
            code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)


if __name__ == "__main__":
    unittest.main()
