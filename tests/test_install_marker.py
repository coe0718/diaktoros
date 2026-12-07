"""``config.install_marker`` (#2923): a loop whose install has not finished is refused by the
loader, whether its installer is still running or died without running a single handler.

The installer here is a real second process, so "died" is a SIGKILL and "running" is a lock the
kernel holds for it. The config is a file the loader would otherwise accept.

Two things are tested apart, as the module keeps them: the marker (anything at its path marks
the loop; it is never opened) and the host's one install lock (never deleted; one install or
removal at a time).
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
import unittest
import unittest.mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import run_tests as t  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros.config import install_marker, marked_loops  # noqa: E402

LOOP_ID = "markedwidgets"
INSTALLER = """
import pathlib, sys, time
sys.path.insert(0, {root!r})
from diaktoros import config
from diaktoros.config import install_marker
with install_marker.install({loop!r}) as finished:
    pathlib.Path({config!r}).write_text({body!r})
    assert config.load_id({loop!r})["id"] == {loop!r}      # the installer itself may load it
    print("installing", flush=True)
    {then}
"""


class Marker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        t.HOST = t.start_sink()
        t.DATA["host"] = t.HOST
        cls._env = dict(os.environ)
        os.environ.update(t.env())          # the harness's config directory, for the child too

    @classmethod
    def tearDownClass(cls):
        os.environ.clear()
        os.environ.update(cls._env)

    def setUp(self):
        t.reset(prs={})
        self.config = t.LOOPS_DIR / f"{LOOP_ID}.json"
        self.marker = install_marker.path(LOOP_ID)
        self.body = json.dumps({**json.loads((t.LOOPS_DIR / "widgets.json").read_text()),
                                "id": LOOP_ID, "repo": "acme/marked"})
        self.lock = t.LOOPS_DIR / install_marker.LOCK
        for path in (self.config, self.marker, self.lock):
            self.clear(path)
            self.addCleanup(self.clear, path)

    @staticmethod
    def clear(path) -> None:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif os.path.lexists(path):
            path.unlink()

    def installer(self, then: str) -> subprocess.Popen:
        """A second process that marks the loop, writes its config, says so, then does ``then``."""
        code = INSTALLER.format(root=str(ROOT), loop=LOOP_ID, config=str(self.config),
                                body=self.body, then=then)
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, env=dict(os.environ))
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        said = process.stdout.readline()
        self.assertEqual(said, "installing\n", process.stderr.read() if not said else "")
        return process

    def refused(self, why: str) -> None:
        with self.assertRaisesRegex(config.ConfigError, why):
            config.load_id(LOOP_ID)

    def test_a_loop_with_no_marker_loads_as_it_always_did(self):
        self.config.write_text(self.body)
        self.assertEqual((install_marker.state(LOOP_ID), install_marker.refusal(LOOP_ID)), ("", ""))
        self.assertEqual(config.load_id(LOOP_ID)["repo"], "acme/marked")
        self.assertFalse(install_marker.busy())

    def test_while_another_process_installs_it_nobody_else_may_load_install_or_remove_it(self):
        process = self.installer("time.sleep(600)")
        self.assertEqual((install_marker.state(LOOP_ID), install_marker.busy()),
                         ("unfinished", True))
        self.refused("its install did not finish, so it is not run")
        for other in (install_marker.install, install_marker.removing):
            with self.assertRaises(install_marker.Busy):
                with other(LOOP_ID):
                    self.fail("two at once")
        with self.assertRaises(install_marker.Busy):       # one at a time, whichever loop
            with install_marker.install("another"):
                self.fail("two installs at once")
        self.assertFalse(install_marker.path("another").exists(), "refused before any write")
        self.assertTrue(self.marker.exists())
        self.assertIsNone(process.poll(), "and the installer was left alone")

    def test_an_installer_that_is_killed_leaves_a_loop_nobody_loads(self):
        # No handler runs for SIGKILL: what is left is the marker, and a lock nobody holds.
        process = self.installer("time.sleep(600)")
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)
        self.assertEqual((install_marker.state(LOOP_ID), install_marker.busy()),
                         ("unfinished", False))
        self.refused(f"loop '{LOOP_ID}': its install did not finish, so it is not run. Take it "
                     f"back with `hermes dk uninstall --loop {LOOP_ID}`")
        self.assertIn(LOOP_ID, [name for name, _why in config.readable_loops()[1]])
        with self.assertRaisesRegex(config.ConfigError, "its install did not finish"):
            config.loop_for_repo("acme/marked")
        self.assertEqual(config.loop_for_repo(t.REPO)["id"], "widgets", "other loops still run")

    def test_an_installer_that_finishes_leaves_no_marker(self):
        process = self.installer("assert finished() == ''")
        self.assertEqual(process.wait(timeout=30), 0, process.stderr.read())
        self.assertEqual((self.marker.exists(), config.load_id(LOOP_ID)["id"]), (False, LOOP_ID))
        self.assertTrue(self.lock.is_file(), "the lock stays: it is never deleted")

    def test_leaving_without_finishing_keeps_the_marker_only_while_the_config_is_there(self):
        with self.assertRaises(KeyboardInterrupt):
            with install_marker.install(LOOP_ID):
                self.config.write_text(self.body)
                self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
                raise KeyboardInterrupt
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused("did not finish")
        self.config.unlink()
        with install_marker.install(LOOP_ID):       # a step failed and init took its config back
            pass
        self.assertFalse(self.marker.exists())

    def test_uninstall_may_load_an_unfinished_loop_and_the_marker_goes_with_the_config(self):
        self.config.write_text(self.body)
        self.marker.touch()
        with install_marker.removing(LOOP_ID) as left:
            self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
        self.assertEqual((install_marker.state(LOOP_ID), left), ("unfinished", []),
                         "config kept: still marked")
        self.refused("did not finish")
        with install_marker.removing(LOOP_ID) as left:
            self.config.unlink()
        self.assertEqual((self.marker.exists(), left), (False, []))
        for name in ("", "..", "a/b"):                         # not a loop's name: nothing touched
            with install_marker.removing(name):
                pass

    def test_a_take_back_and_an_install_never_overlap_whoever_comes_first(self):
        # Reviews F1 and F7 on #2938. A take-back that did not hold a lock (first for a plain
        # marker, then for one that could not be locked) let an install begin before it had
        # ended, and then removed that install's marker. Now both hold the host's one lock.
        self.config.write_text(self.body)
        for kind in ("file", "link"):
            with self.subTest(marker=kind):
                self.clear(self.marker)
                self.marker.touch() if kind == "file" else self.marker.symlink_to(self.config)
                self.config.write_text(self.body)
                script = INSTALLER.format(root=str(ROOT), loop=LOOP_ID, config=str(self.config),
                                          body=self.body, then="time.sleep(600)")
                with install_marker.removing(LOOP_ID):
                    self.config.unlink()                      # the take-back's last step
                    for attempt in ("an install", "a second take-back"):
                        code = script if attempt == "an install" else (
                            f"import sys\nsys.path.insert(0, {str(ROOT)!r})\n"
                            "from diaktoros.config import install_marker\n"
                            f"with install_marker.removing({LOOP_ID!r}):\n    print('in')\n")
                        early = subprocess.run([sys.executable, "-c", code], capture_output=True,
                                               text=True, env=dict(os.environ), timeout=120)
                        self.assertIn("Busy", early.stderr, attempt)
                        self.assertEqual(early.stdout, "", f"{attempt} did nothing")
                    self.assertFalse(self.config.exists())
                self.assertFalse(os.path.lexists(self.marker))
                process = self.installer("time.sleep(600)")    # after it: its own marker
                self.refused("did not finish")
                with self.assertRaises(install_marker.Busy):    # and nobody removes that one
                    with install_marker.removing(LOOP_ID):
                        self.fail("removed under a running install")
                self.assertTrue(self.marker.exists())
                process.kill()
                process.wait(timeout=30)

    def test_the_lock_is_on_the_file_the_path_names(self):
        # The lock file is never deleted by this code. If it is replaced all the same between
        # being opened and being locked, a lock on the old file would exclude nobody.
        real, calls = install_marker.fcntl.flock, []

        def swapped(fd, how):
            real(fd, how)
            calls.append(fd)
            if len(calls) == 1:
                self.lock.unlink()
                self.lock.touch()
        with unittest.mock.patch.object(install_marker.fcntl, "flock", side_effect=swapped):
            fd = install_marker._lock()
        self.addCleanup(os.close, fd)
        self.assertEqual(len(calls), 2, "the first lock was on a file no longer at the path")
        self.assertEqual(os.fstat(fd).st_ino, self.lock.stat().st_ino)
        self.assertTrue(install_marker.busy())

    def test_a_lock_path_that_is_not_a_plain_file_is_refused_at_once_and_touches_nothing(self):
        elsewhere = self.config.with_name("elsewhere.txt")
        elsewhere.write_text("not ours")
        self.addCleanup(elsewhere.unlink, missing_ok=True)
        kinds = {"a link": lambda: self.lock.symlink_to(elsewhere),
                 "a pipe": lambda: os.mkfifo(self.lock), "a directory": self.lock.mkdir}
        for kind, make in kinds.items():
            with self.subTest(kind):
                self.clear(self.lock)
                make()
                began = time.monotonic()
                for use in (install_marker.install, install_marker.removing):
                    with self.assertRaisesRegex(install_marker.Unusable, install_marker.LOCK):
                        with use(LOOP_ID):
                            self.fail("went on without a lock")
                self.assertLess(time.monotonic() - began, 5, "a pipe is not waited on")
                self.assertFalse(os.path.lexists(self.marker), "nothing was marked")
                self.assertEqual(elsewhere.read_text(), "not ours")

    def test_anything_at_the_markers_path_marks_the_loop_and_is_never_opened_or_followed(self):
        # Review F8: a marker that is a link, a pipe or a directory was called unfinished but
        # could not be recovered from (and opening a pipe hung). The marker is no longer opened.
        elsewhere = self.config.with_name("elsewhere.txt")
        elsewhere.write_text("not ours")
        self.addCleanup(elsewhere.unlink, missing_ok=True)
        kinds = {"a link": lambda: self.marker.symlink_to(elsewhere),
                 "a link to nothing": lambda: self.marker.symlink_to("/nonexistent/x"),
                 "a pipe": lambda: os.mkfifo(self.marker), "a directory": self.marker.mkdir}
        for kind, make in kinds.items():
            with self.subTest(kind):
                self.clear(self.marker)
                self.config.write_text(self.body)
                make()
                began = time.monotonic()
                self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
                self.refused("did not finish")
                with install_marker.removing(LOOP_ID) as left:     # the take-back
                    self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
                    self.config.unlink()
                self.assertEqual((os.path.lexists(self.marker), left), (False, []))
                make()                                  # left over with no config: marks nothing
                with install_marker.install(LOOP_ID) as finished:  # and the next install uses it
                    self.config.write_text(self.body)
                    self.assertEqual(finished(), "")
                self.assertFalse(os.path.lexists(self.marker))
                self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
                self.assertLess(time.monotonic() - began, 10)
                self.assertEqual(elsewhere.read_text(), "not ours")

    def test_a_marker_that_cannot_be_removed_is_said_and_the_loop_stays_refused(self):
        self.config.write_text(self.body)
        self.marker.mkdir()
        (self.marker / "something").write_text("x")           # not empty: rmdir will not take it
        with install_marker.removing(LOOP_ID) as left:
            self.config.unlink()
        self.assertEqual(len(left), 1)
        self.assertIn(str(self.marker), left[0])
        with install_marker.install(LOOP_ID) as finished:
            self.config.write_text(self.body)
            self.assertIn(str(self.marker), finished())
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused("did not finish")

    def test_removing_where_there_is_no_directory_of_loops_makes_none(self):
        with unittest.mock.patch.dict(os.environ, {
                "DIAKTOROS_CONFIG_DIR": str(t.LOOPS_DIR / "not-there")}):
            self.assertFalse(config.config_dir().exists())
            with install_marker.removing(LOOP_ID) as left:
                pass
            self.assertEqual((left, config.config_dir().exists()), ([], False))

    def test_the_marker_is_on_disk_before_the_install_writes_anything(self):
        # Review F14 on #2938: the marker was created but its directory was not synced before
        # the config was written, so a power cut could keep the config and lose the marker.
        events, real_fsync, real_open = [], os.fsync, os.open

        def fsync(fd):
            events.append(("fsync", os.path.realpath(f"/proc/self/fd/{fd}")
                           if os.path.exists("/proc/self/fd") else str(fd)))
            return real_fsync(fd)

        def opened(path, flags, *rest, **kw):
            fd = real_open(path, flags, *rest, **kw)
            events.append(("open", str(path)))
            return fd
        with unittest.mock.patch.object(install_marker.os, "fsync", side_effect=fsync), \
                unittest.mock.patch.object(install_marker.os, "open", side_effect=opened):
            with install_marker.install(LOOP_ID) as finished:
                events.append(("write", str(self.config)))
                self.config.write_text(self.body)
                self.assertEqual(finished(), "")
        order = [event[0] for event in events]
        made = events.index(("open", str(self.marker)))
        synced = order.index("fsync")
        self.assertLess(made, synced, events)
        self.assertLess(synced, order.index("write"), "synced before the install's first write")
        self.assertEqual(events[synced - 1], ("open", str(self.marker.parent)),
                         "and what is synced is the marker's directory")

    def test_a_marker_that_cannot_be_made_to_last_stops_the_install_before_it_writes(self):
        with unittest.mock.patch.object(install_marker.os, "fsync",
                                        side_effect=OSError(5, "Input/output error")):
            with self.assertRaisesRegex(install_marker.Unusable, "cannot be made to last"):
                with install_marker.install(LOOP_ID):
                    self.fail("went on with a marker that may not survive")
        self.assertFalse(os.path.lexists(self.marker), "the marker it made is taken away again")
        self.assertFalse(self.config.exists())
        self.assertFalse(install_marker.busy(), "and the lock is let go")
        self.marker.symlink_to(self.config)                   # one that was there is left there
        with unittest.mock.patch.object(install_marker.os, "fsync",
                                        side_effect=OSError(5, "Input/output error")):
            with self.assertRaises(install_marker.Unusable):
                with install_marker.install(LOOP_ID):
                    self.fail("went on")
        self.assertTrue(os.path.lexists(self.marker))

    def test_readers_never_take_the_lock(self):
        self.config.write_text(self.body)
        self.marker.touch()
        fd = install_marker._lock()
        self.addCleanup(os.close, fd)
        began = time.monotonic()
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused("did not finish")
        self.assertIn(LOOP_ID, [loop["id"] for loop in config.all_loops()])
        self.assertLess(time.monotonic() - began, 1)

    def test_one_loops_unfinished_install_does_not_stop_the_others(self):
        # Review F3, and wider: everything running (the broker, the supervisor) finds its loop
        # with by_repo, which reads every loop. A marked loop must not make that raise.
        process = self.installer("time.sleep(600)")
        for running in (True, False):
            self.assertEqual(install_marker.busy(), running)
            self.assertIn(LOOP_ID, [loop["id"] for loop in config.all_loops()], "it is listed")
            self.assertEqual(config.by_repo(t.REPO)["id"], "widgets")
            self.assertEqual(config.loop_for_repo(t.REPO)["id"], "widgets")
            self.assertEqual(marked_loops.loops_to_run("widgets")[0]["id"], "widgets")
            for refused in (lambda: config.by_repo("acme/marked"),
                            lambda: marked_loops.loops_to_run(),
                            lambda: marked_loops.loops_to_run(LOOP_ID),
                            lambda: config.load_id(LOOP_ID)):
                with self.assertRaisesRegex(config.ConfigError, LOOP_ID):
                    refused()
            process.kill()
            process.wait(timeout=30)

    def test_a_marker_with_no_config_marks_nothing_and_the_next_install_uses_it(self):
        self.marker.touch()
        self.refused("no loop config named")
        with install_marker.install(LOOP_ID) as finished:
            self.config.write_text(self.body)
            self.assertEqual(finished(), "")
        self.assertFalse(self.marker.exists())

    def test_the_reader_repair_path_refuses_it_too(self):
        raw = {**json.loads(self.body), "read_token": ""}
        self.config.write_text(json.dumps(raw))
        self.marker.touch()
        with self.assertRaisesRegex(config.ConfigError, "did not finish"):
            config.load_id_for_reader_repair(LOOP_ID, "reader")


if __name__ == "__main__":
    unittest.main()
