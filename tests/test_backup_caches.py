"""A backup leaves out the caches the host builds again (#3612). A restore writes what its archive
holds, caches included, as before, and the backup it takes first holds what it overwrites.

``deps/``, ``isolated-runs/`` and ``ci-cache/`` directly in a loop's state directory: large, and
nothing reads them back. By place, not by name alone: the same name anywhere else is state.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import shutil
import stat
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import ci_cache, cli, config, desktop_events, gate, hostdirs, trace  # noqa: E402
from diaktoros.state import backup, backup_walk, restore_checks  # noqa: E402

CACHED = ("deps/registry/a.crate", "deps/b.lock", "isolated-runs/41/work/main.rs", "ci-cache/3f9a")


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.caches = [self.state / name for name in CACHED]
        self.put({path: f"cache {path.name}" for path in self.caches})
        # State that is not a cache: beside them, the same names deeper, and the same names in
        # another of the plugin's directories.
        self.deeper = self.state / "artifacts" / "7" / "deps" / "kept.txt"
        self.elsewhere = config.host_path("gate_failures") / "ci-cache" / "kept.json"
        self.log = self.state / "artifacts" / "7" / "turn.log"
        self.put({self.deeper: "deeper", self.elsewhere: "{}", self.log: "a log"})
        self.out = self.root / "b.tar.gz"

    def put(self, files: dict):
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def archived(self, out: Path) -> set[str]:
        return {entry["path"] for entry in backup.read_manifest(out)["files"]}

    def old_archive(self) -> Path:
        """An archive as one made before this change: the caches are in it."""
        out = self.root / "old.tar.gz"
        self.as_before(out)
        self.assertLessEqual({str(path) for path in self.caches}, self.archived(out))
        return out

    def as_before(self, out: Path):
        """Back up as a version before #3612 did: the caches taken, and no word about them."""
        with mock.patch.object(hostdirs, "CACHE_DIRS", frozenset()):
            backup.create(out)

    def restore(self, archive: Path, dry_run: bool = False):
        return self.run_cmd(cli.cmd_restore, file=str(archive), dry_run=dry_run, force=True)


class Backup(Fixture):
    def test_the_caches_are_left_out_and_everything_else_is_there(self):
        backup.create(self.out)
        archived = self.archived(self.out)
        for path in self.caches:
            self.assertNotIn(str(path), archived)
        for path in (self.state / "queue.json", self.log, self.deeper, self.elsewhere, self.db):
            self.assertIn(str(path), archived)
        self.assertEqual(backup.read_manifest(self.out)["skipped"],
                         [f"{self.state / name}/" for name in sorted(hostdirs.CACHE_DIRS)],
                         "each cache directory left out is named in the manifest")
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_the_backup_says_which_caches_it_left_out(self):
        """Nothing goes missing without a word: the command names them, on a line of their own."""
        (self.state / ".queue.json.abcd1234.dktmp").write_text("half")
        self.live_temp(self.state / ".queue.json.abcd1234.dktmp")
        code, out = self.run_cmd(cli.cmd_backup, out=str(self.out), keep=None, verify=None)
        self.assertEqual(code, 0, out)
        names = ", ".join(f"{self.state / name}/" for name in sorted(hostdirs.CACHE_DIRS))
        self.assertIn(f"\nleft out (3 cache directories the host builds again): {names}\n", out)
        self.assertIn("\nleft out (1 file(s): a writer's in-progress temp files, token and key files, or files "
                      "removed while the backup ran): ", out)
        shutil.rmtree(self.state / "deps")
        shutil.rmtree(self.state / "ci-cache")
        code, out = self.run_cmd(cli.cmd_backup, out=str(self.root / "one.tar.gz"), keep=None,
                                 verify=None)
        self.assertIn("\nleft out (1 cache directory the host builds again): "
                      f"{self.state / 'isolated-runs'}/\n", out)

    def test_migrates_own_backup_says_it_too_each_line_after_its_prefix(self):
        from diaktoros.cli import lifecycle
        self.live_temp(self.state / ".queue.json.abcd1234.dktmp")
        backup.create(self.out)
        said = lifecycle._left_out(self.out, "backup: ")
        self.assertEqual(said.count("\nbackup: left out (3 cache directories"), 1)
        self.assertTrue(said.startswith("left out (1 file(s)"))
        self.assertEqual(len(lifecycle._left_out(self.out).splitlines()), 2)

    def test_a_host_with_no_caches_gets_no_such_line(self):
        for name in hostdirs.CACHE_DIRS:
            shutil.rmtree(self.state / name)
        code, out = self.run_cmd(cli.cmd_backup, out=str(self.out), keep=None, verify=None)
        self.assertEqual(code, 0, out)
        self.assertNotIn("left out", out)


class Links(Fixture):
    """A symlink in or at a cache directory leads nowhere: not on backup, not on restore."""

    def setUp(self):
        super().setUp()
        self.secret = self.root / "outside" / "secret.txt"
        self.put({self.secret: "SECRET"})

    def members(self, out: Path) -> bytes:
        with tarfile.open(out, "r:gz") as tar:
            return b"".join(tar.extractfile(member).read() for member in tar.getmembers()
                            if member.isreg())

    def test_a_link_inside_a_cache_directory_is_never_reached(self):
        (self.state / "deps" / "to-a-file").symlink_to(self.secret)
        (self.state / "isolated-runs" / "to-a-directory").symlink_to(self.secret.parent,
                                                                    target_is_directory=True)
        (self.state / "ci-cache" / "to-the-state").symlink_to(self.state, target_is_directory=True)
        backup.create(self.out)
        self.assertNotIn(b"SECRET", self.members(self.out))
        self.assertFalse([path for path in self.archived(self.out) if "outside" in path])
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_a_cache_directory_that_is_a_link_is_not_followed_and_is_named(self):
        shutil.rmtree(self.state / "deps")
        (self.state / "deps").symlink_to(self.secret.parent, target_is_directory=True)
        backup.create(self.out)
        self.assertNotIn(b"SECRET", self.members(self.out))
        self.assertIn(f"{self.state / 'deps'}/", backup.read_manifest(self.out)["skipped"])

    def test_a_restore_does_not_write_through_a_cache_directory_that_is_a_link_now(self):
        """An older archive holds ``deps/...``; on this host ``deps`` has since become a link."""
        old = self.old_archive()
        shutil.rmtree(self.state / "deps")
        (self.state / "deps").symlink_to(self.secret.parent, target_is_directory=True)
        for dry_run in (True, False):
            code, out = self.restore(old, dry_run)
            self.assertEqual(code, 2, out)          # refused, as on main: a link on the way
            self.assertIn(f"{self.state / 'deps'} is a symlink", out)
        self.assertEqual(sorted(path.name for path in self.secret.parent.iterdir()), ["secret.txt"])
        self.assertTrue((self.state / "deps").is_symlink())

    def test_a_cache_path_cannot_be_spelled_into_a_write(self):
        """A path through a cache directory (``deps/../queue.json``) is refused with the
        manifest, as any ``..`` is."""
        old = self.old_archive()
        dressed = self.root / "dressed.tar.gz"

        def aim(manifest):
            manifest["files"][0]["path"] = str(self.state / "deps" / ".." / "queue.json")
        tb.rewrite_manifest(old, dressed, aim)
        with self.assertRaisesRegex(backup.BackupError, "manifest names an unsafe path"):
            backup.read_manifest(dressed)           # ``..`` never gets as far as the question
        code, out = self.restore(dressed, dry_run=True)
        self.assertEqual(code, 2, out)

    def test_the_archive_does_not_grow_with_the_caches(self):
        backup.create(self.out)
        small = self.out.stat().st_size
        self.put({self.state / "deps" / f"blob{n}": os.urandom(4096).hex() * 64 for n in range(8)})
        big = self.root / "big.tar.gz"
        backup.create(big)
        self.assertLess(abs(big.stat().st_size - small), 2048, "4 MiB of cache added nothing")

    def test_a_file_of_such_a_name_is_state(self):
        shutil.rmtree(self.state / "ci-cache")
        (self.state / "ci-cache").write_text("a file, not the cache directory")
        backup.create(self.out)
        self.assertIn(str(self.state / "ci-cache"), self.archived(self.out))

    def test_one_list_serves_the_watcher_and_trace_too(self):
        self.assertEqual(hostdirs.CACHE_DIRS, {"deps", "isolated-runs", "ci-cache"})
        self.assertIs(desktop_events.PRUNED_DIRS, hostdirs.CACHE_DIRS)
        names = ["deps", "isolated-runs", "ci-cache", "queue.json", "runs.sqlite"]
        places = trace._loop_dirs()
        self.assertEqual(trace._skip(str(self.state), names, places),
                         {"deps", "isolated-runs", "ci-cache", "runs.sqlite"})
        self.assertEqual(trace._skip(str(self.deeper.parent.parent), ["deps", "turn.log"], places),
                         set(), "the same name deeper is copied")


class Shared(Fixture):
    """#4019: a cache is told by what it is (device and inode), so two loops that share a state
    directory, or one loop's inside another's, each name it once and no walk takes it."""

    def add_loop(self, name: str, state: Path):
        one = json.loads((config.config_dir() / "one.json").read_text())
        state.mkdir(parents=True, exist_ok=True)
        (config.config_dir() / f"{name}.json").write_text(json.dumps(
            {**one, "id": name, "repo": f"owner/{name}", "state_dir": str(state)}))

    def test_two_loops_with_one_state_directory_name_each_cache_once(self):
        old = self.old_archive()
        self.add_loop("two", self.state)
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        wanted = [f"{self.state / name}/" for name in sorted(hostdirs.CACHE_DIRS)]
        self.assertEqual(backup.read_manifest(self.out)["skipped"], wanted)
        self.assertIn("left out (3 cache directories", text)
        twice = self.root / "twice.tar.gz"
        self.as_before(twice)
        for archive in (old, twice):
            for dry_run in (True, False):
                code, text = self.restore(archive, dry_run)
                self.assertEqual(code, 0, text)
                self.assertNotIn("cache file(s)", text)

    def test_a_state_directory_inside_anothers_keeps_its_caches_out_of_both_walks(self):
        inner = self.state / "nested"
        self.add_loop("two", inner)
        self.put({inner / "deps" / "c.crate": "cache", inner / "queue.json": "{}",
                  inner / "artifacts" / "deps" / "kept": "state"})
        backup.create(self.out)
        archived = self.archived(self.out)
        self.assertNotIn(str(inner / "deps" / "c.crate"), archived)
        self.assertLessEqual({str(inner / "queue.json"), str(inner / "artifacts" / "deps" / "kept")},
                             archived)
        skipped = backup.read_manifest(self.out)["skipped"]
        self.assertEqual(skipped.count(f"{inner / 'deps'}/"), 1, skipped)
        self.assertEqual(len(skipped), len(set(skipped)))

    def undo(self) -> Path:
        return max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)

    def written_whole(self, archive: Path):
        for dry_run in (True, False):
            code, text = self.restore(archive, dry_run)
            self.assertEqual(code, 0, text)
            self.assertNotIn("cache file(s)", text)

    def test_the_undo_archive_of_a_nested_loop_that_was_removed_restores(self):
        """Review of #4017, round 2, F2, first row. The undo archive holds ``nested/deps`` as
        loop one's state; by the time it is restored, loop two is back and that is its cache.
        A restore writes all its archive holds, and the undo backup of that restore takes
        what is there, in a cache directory or not."""
        inner = self.state / "nested"
        self.add_loop("two", inner)
        cached = inner / "deps" / "a.crate"
        self.put({cached: "as it was", inner / "queue.json": "{}"})
        backup.create(self.out)
        (config.config_dir() / "two.json").unlink()            # what ``uninstall`` does
        code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)
        undo = self.undo()
        self.assertIn(str(cached), self.archived(undo), "state of loop one's, then")
        cached.write_text("built since")
        self.written_whole(undo)                                # two is back by now
        self.assertEqual(cached.read_text(), "as it was")
        self.assertIn(str(cached), self.archived(self.undo()), "and that restore can be undone")

    def test_a_loop_set_up_since_the_backup(self):
        """F2, third row: what was state when archived is in a cache of a loop that is here now.
        It is written, from this version's archive and from an older one, and the undo backup
        holds what was there."""
        inner = self.state / "nested"
        self.put({inner / "deps" / "a.crate": "state then", inner / "queue.json": "{}"})
        backup.create(self.out)
        old = self.old_archive()
        self.assertIn(str(inner / "deps" / "a.crate"), self.archived(self.out))
        self.add_loop("two", inner)
        (inner / "deps" / "a.crate").write_text("cache now")
        self.written_whole(old)
        self.assertEqual((inner / "deps" / "a.crate").read_text(), "state then")
        (inner / "deps" / "a.crate").write_text("cache now")
        self.written_whole(self.out)
        self.assertEqual((inner / "deps" / "a.crate").read_text(), "state then")
        with tarfile.open(self.undo()) as tar:
            manifest = backup.read_manifest(self.undo())
            index = [e["path"] for e in manifest["files"]].index(str(inner / "deps" / "a.crate"))
            self.assertEqual(tar.extractfile(f"files/{index}").read(), b"cache now")

    def test_a_loop_whose_state_directory_is_a_link_to_inside_anothers(self):
        """Round 3, F6, both rows: the loop names its state directory through a link."""
        sub = self.state / "sub"
        self.put({sub / "deps" / "a": "state then", sub / "queue.json": "{}"})
        backup.create(self.out)
        old = self.old_archive()
        (self.root / "two-link").symlink_to(sub, target_is_directory=True)
        self.add_loop("two", self.root / "adir")
        path = config.config_dir() / "two.json"
        path.write_text(json.dumps({**json.loads(path.read_text()),
                                    "state_dir": str(self.root / "two-link")}))
        (sub / "deps" / "a").write_text("cache now")
        self.written_whole(old)
        self.assertEqual((sub / "deps" / "a").read_text(), "state then")
        (sub / "deps" / "a").write_text("cache now")
        self.written_whole(self.out)
        self.assertEqual((sub / "deps" / "a").read_text(), "state then")

    def test_the_undo_archive_with_kept_state_in_a_cache_directory_brings_it_back(self):
        """Round 3, F5. The undo archive holds loop two's kept state at ``one/deps/two`` and
        names only loop one. It is state, not a cache the host builds again: restoring the undo
        archive brings it back, with the loop file gone again and onto a host without it."""
        inner = self.state / "deps" / "two"
        self.add_loop("two", inner)
        self.put({inner / "queue.json": '{"two": 1}'})
        backup.create(self.out)
        (config.config_dir() / "two.json").unlink()
        (inner / "queue.json").write_text('{"two": 2}')
        code, text = self.restore(self.out)
        self.assertEqual(code, 0, text)
        undo = self.undo()
        self.assertEqual(backup.read_manifest(undo)["state_dirs"], [str(self.state)])
        (config.config_dir() / "two.json").unlink()
        self.written_whole(undo)
        self.assertEqual((inner / "queue.json").read_text(), '{"two": 2}')
        (config.config_dir() / "two.json").unlink(missing_ok=True)
        shutil.rmtree(self.state)
        self.written_whole(undo)
        self.assertEqual((inner / "queue.json").read_text(), '{"two": 2}')

    def test_a_manifest_whose_state_directories_are_not_paths_is_refused_in_words(self):
        """#4026 came with code that is gone: a damaged list is refused in words, as on main."""
        old = self.old_archive()
        backup.create(self.out)
        (self.state / "queue.json").write_text('{"since": 1}')
        before = (self.state / "queue.json").read_text()
        for bad in ([5], [None], [["x"]]):
            with self.subTest(bad=bad):
                damaged = self.root / "damaged.tar.gz"
                for source in (old, self.out):                  # an older archive, and this one's
                    tb.rewrite_manifest(source, damaged, lambda m, bad=bad: m.update(state_dirs=bad))
                    for dry_run in (True, False):
                        code, text = self.restore(damaged, dry_run)
                        self.assertEqual(code, 2, text)
                        self.assertIn("cannot restore", text)
                    damaged.unlink()
                self.assertEqual((self.state / "queue.json").read_text(), before)

    def test_a_loop_deeper_in_the_state_root(self):
        """F2, second row: an undo archive as 0.8 made it, a live loop at <state root>/team/two."""
        deep = config.host_path("state_root") / "team" / "two"
        self.add_loop("two", deep)
        self.put({deep / "ci-cache" / "k": "cache", deep / "queue.json": "{}"})
        old = self.old_archive()
        old_manifest = backup.read_manifest(old)
        undo = self.root / "undo.tar.gz"
        tb.rewrite_manifest(old, undo, lambda m: m.update(state_dirs=[]))
        self.assertEqual(len(old_manifest["files"]), len(backup.read_manifest(undo)["files"]))
        (deep / "ci-cache" / "k").write_text("built since")
        self.written_whole(undo)
        self.assertEqual((deep / "ci-cache" / "k").read_text(), "cache")
        self.assertIn(str(deep / "ci-cache" / "k"), self.archived(self.undo()))

    def test_kept_state_inside_a_cache_directory_is_found_for_the_undo_backup(self):
        """Round 2, F3. Another loop's state directory inside a cache directory is state and is
        written, so the undo backup has to find it there once that loop has no loop file."""
        inner = self.state / "deps" / "two"
        self.add_loop("two", inner)
        self.put({inner / "queue.json": '{"two": 1}'})
        backup.create(self.out)
        self.assertIn(str(inner / "queue.json"), self.archived(self.out))
        (config.config_dir() / "two.json").unlink()
        (inner / "queue.json").write_text('{"two": 2}')
        for dry_run in (True, False):
            code, text = self.restore(self.out, dry_run)
            self.assertEqual(code, 0, text)
        self.assertEqual((inner / "queue.json").read_text(), '{"two": 1}')
        self.assertIn(str(inner / "queue.json"), self.archived(self.undo()))
        self.assertNotIn(str(self.caches[0]), self.archived(self.undo()))

    def test_a_file_where_a_state_directory_should_be_does_not_stop_the_backup(self):
        """#4023: one loop whose ``state_dir`` is a regular file is archived as that file."""
        afile = self.root / "afile"
        self.add_loop("two", self.root / "adir")
        (self.root / "adir").rmdir()
        afile.write_text("not a directory")
        path = config.config_dir() / "two.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "state_dir": str(afile)}))
        code, text = self.run_cmd(cli.cmd_backup, out=str(self.out))
        self.assertEqual(code, 0, text)
        archived = self.archived(self.out)
        self.assertLessEqual({str(afile), str(self.state / "queue.json")}, archived)

    def test_a_cache_with_state_below_it_is_entered_by_whichever_name_reaches_it(self):
        alias = self.root / "alias"
        alias.symlink_to(self.state, target_is_directory=True)
        wanted = [alias / "deps" / "two" / "queue.json"]
        left = backup_walk.caches([self.state, alias], backup.BackupError, wanted)
        deps = os.lstat(self.state / "deps")
        self.assertNotIn((deps.st_dev, deps.st_ino), left)
        self.assertEqual(len(left), 2)

    def test_a_cache_name_inside_a_cache_is_not_looked_for(self):
        """Only the three directories themselves: nothing below one is asked about."""
        self.assertEqual(len(backup_walk.caches([self.state], backup.BackupError)), 3)
        self.assertEqual(backup_walk.caches([self.state / "artifacts" / "7"], backup.BackupError),
                         {(os.lstat(self.deeper.parent).st_dev, os.lstat(self.deeper.parent).st_ino)},
                         "what is asked about decides: a loop's state directory, nothing else")

    def test_a_cache_that_cannot_be_examined_stops_the_backup(self):
        real = os.lstat

        def denied(path, *args, **kwargs):
            if Path(path) == self.state / "deps" and not kwargs:
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)
        with mock.patch.object(os, "lstat", denied), self.assertRaises(backup.BackupError) as raised:
            backup.create(self.out)
        self.assertIn(f"cannot read {self.state / 'deps'}: Permission denied", str(raised.exception))
        self.assertFalse(self.out.exists())


class Trace(Fixture):
    """#4020: ``trace`` leaves the caches out of its copy by place too."""

    def test_a_loop_file_with_a_nul_in_its_state_directory_does_not_stop_the_copy(self):
        """#4027: on Python 3.11 ``realpath`` raises for it; one bad file is passed over."""
        (config.config_dir() / "bad.json").write_text(json.dumps({"id": "bad", "state_dir": "/x\0y"}))
        real = os.path.realpath

        def as_on_311(path, **how):
            if "\0" in str(path):
                raise ValueError("embedded null byte")
            return real(path, **how)
        with mock.patch.object(os.path, "realpath", as_on_311):
            root, named = trace._loop_dirs()
            self.assertEqual(named, {real(self.state)})
            trace._copy_home(config.load_id("one"), self.root / "copy")
        self.assertTrue((self.root / "copy" / self.state.relative_to(config.home()) / "queue.json").is_file())

    def test_the_copy_leaves_out_the_caches_and_keeps_the_same_names_elsewhere(self):
        outside = self.root / "data" / "two"
        Shared.add_loop(self, "two", outside)
        beside = config.home() / "state" / "deps" / "not-a-loops.txt"
        self.put({outside / "ci-cache" / "k": "cache", outside / "runs" / "ci-cache" / "kept": "state",
                  outside / "queue.json": "{}", beside: "state"})
        kept = config.host_path("state_root") / "kept"      # state ``uninstall`` kept: no loop file
        self.put({kept / "deps" / "c": "cache", kept / "queue.json": "{}"})
        dst = self.root / "copy"
        trace._copy_home(config.all_loops()[0], dst)
        home = config.home()
        self.assertFalse((dst / kept.relative_to(home) / "deps").exists())
        self.assertTrue((dst / kept.relative_to(home) / "queue.json").is_file())
        for path in self.caches:
            self.assertFalse((dst / path.relative_to(home)).exists(), path)
        for path in (self.deeper, self.elsewhere, self.log, beside, self.state / "queue.json"):
            self.assertTrue((dst / path.relative_to(home)).is_file(), path)
        self.assertFalse((dst / "external" / "two" / "ci-cache").exists())
        self.assertTrue((dst / "external" / "two" / "runs" / "ci-cache" / "kept").is_file())
        self.assertTrue((dst / "external" / "two" / "queue.json").is_file())


class Restore(Fixture):
    def test_from_an_archive_without_them_the_caches_here_are_left_as_they_are(self):
        backup.create(self.out)
        (self.state / "queue.json").write_text('{"changed": 1}')
        self.put({path: "newer cache" for path in self.caches})
        code, out = self.restore(self.out)
        self.assertEqual(code, 0, out)
        self.assertNotIn("left out", out)
        self.assertEqual({path.read_text() for path in self.caches}, {"newer cache"})
        self.assertNotEqual((self.state / "queue.json").read_text(), '{"changed": 1}')

    def test_an_older_archives_caches_are_written_and_the_undo_backup_holds_what_was_there(self):
        old = self.old_archive()
        members = backup.verify(old)
        self.assertEqual(members[1], [], "verify reads an older archive whole")
        with tarfile.open(old, "r:gz") as tar:
            self.assertEqual(members[0], len(tar.getnames()) - 1, "every member but the manifest")
        self.put({path: "the cache on this host" for path in self.caches})
        self.put({self.deeper: "changed", self.elsewhere: "changed", self.log: "changed"})
        for dry_run in (True, False):
            code, out = self.restore(old, dry_run)
            self.assertEqual(code, 0, out)
            self.assertNotIn("cache file(s)", out)
            for path in self.caches:
                self.assertIn(f"will overwrite {path}", out)
        self.assertEqual([path.read_text() for path in self.caches],
                         [f"cache {path.name}" for path in self.caches], "as the archive has them")
        self.assertEqual((self.deeper.read_text(), self.elsewhere.read_text(), self.log.read_text()),
                         ("deeper", "{}", "a log"))
        undo = max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)
        self.assertLessEqual({str(path) for path in self.caches}, self.archived(undo))
        code, out = self.restore(undo)
        self.assertEqual(code, 0, out)
        self.assertEqual({path.read_text() for path in self.caches}, {"the cache on this host"})

    def test_the_undo_backup_takes_only_the_cache_files_the_restore_overwrites(self):
        old = self.old_archive()
        extra = self.state / "deps" / "built-since.crate"
        self.put({extra: "not in the archive"})
        code, out = self.restore(old)
        self.assertEqual(code, 0, out)
        undo = max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)
        self.assertNotIn(str(extra), self.archived(undo))
        self.assertEqual(extra.read_text(), "not in the archive")

    def test_onto_a_host_with_none_of_the_directories_the_next_turn_makes_them_private(self):
        backup.create(self.out)
        shutil.rmtree(self.state)                           # a new machine
        code, out = self.restore(self.out)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.state / "queue.json").is_file())
        for name in hostdirs.CACHE_DIRS:
            self.assertFalse((self.state / name).exists(), f"{name}: not made by the restore")
        loop = config.load_id("one")
        with mock.patch("diaktoros.run_supervisor.Supervisor"):
            gate.isolated_supervisor(loop)                  # what every enqueue builds first
        ci_cache.save(loop, "check", 1, value={"state": "ok"})
        for name in hostdirs.CACHE_DIRS:
            made = (self.state / name).stat()
            self.assertTrue(stat.S_ISDIR(made.st_mode), name)
            self.assertEqual(stat.S_IMODE(made.st_mode), 0o700, name)

    def test_the_undo_backups_look_for_stray_state_does_not_walk_the_caches(self):
        """With no cache file among what the restore overwrites, none is walked."""
        from diaktoros.state import backup_walk
        stray = self.state / "state.lock"
        stray.touch()
        with mock.patch.object(backup_walk, "entries", wraps=backup_walk.entries) as walked:
            found = restore_checks.unlisted_state([str(stray), str(self.elsewhere)], [],
                                              config.all_loops())
        self.assertEqual(found, sorted([stray, self.elsewhere]),
                         "ci-cache/ in the gate-failure ledger is no loop's cache")
        asked = {Path(call.args[0]): call.args[2] for call in walked.call_args_list}
        self.assertEqual(asked[self.state], {(seen.st_dev, seen.st_ino) for seen in (
            os.lstat(self.state / name) for name in hostdirs.CACHE_DIRS)})

    def test_an_undo_archive_of_kept_state_restores(self):
        """Review of #4017, F1. ``uninstall`` keeps a loop's state, so the undo archive of a
        restore over it holds that state, caches included, with no ``state_dirs``. It restores:
        the caches are written, and the undo backup of that restore holds what they replace."""
        archive = self.old_archive()
        (config.config_dir() / "one.json").unlink()            # what ``uninstall`` does
        with mock.patch.object(hostdirs, "CACHE_DIRS", frozenset()):      # as 0.8 restores
            code, text = self.restore(archive)
        self.assertEqual(code, 0, text)
        undo = max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)
        manifest = backup.read_manifest(undo)
        self.assertEqual(manifest["state_dirs"], [])
        held = {entry["path"] for entry in manifest["files"]}
        self.assertLessEqual({str(path) for path in self.caches}, held, "the undo holds the caches")
        self.put({path: "built since" for path in self.caches})
        for dry_run in (True, False):
            code, text = self.restore(undo, dry_run)
            self.assertEqual(code, 0, text)
        for path in self.caches:
            self.assertEqual(path.read_text(), f"cache {path.name}")
        again = max(self.root.rglob("diaktoros-pre-restore-*.tar.gz"), key=lambda p: p.stat().st_mtime)
        self.assertNotEqual(again, undo)
        self.assertLessEqual({str(path) for path in self.caches}, self.archived(again))

    def test_an_undo_archive_of_kept_state_restores_when_the_home_is_reached_by_a_link(self):
        """Round 2, F4: the state root as spelled is through the link; the archive names the
        files by their real paths."""
        archive = self.old_archive()
        undo = self.root / "undo.tar.gz"
        tb.rewrite_manifest(archive, undo, lambda m: m.update(state_dirs=[]))
        (config.config_dir() / "one.json").unlink()
        link = self.root / "linked-home"
        link.symlink_to(config.home(), target_is_directory=True)
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(link)}):
            self.assertEqual(config.home(), link)
            self.put({path: "built since" for path in self.caches})
            for dry_run in (True, False):
                code, text = self.restore(undo, dry_run)
                self.assertEqual(code, 0, text)
            for path in self.caches:
                self.assertEqual(path.read_text(), f"cache {path.name}")


if __name__ == "__main__":
    unittest.main()
