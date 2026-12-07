"""``config.install_marker`` (#2923): a loop whose install has not finished is refused by the
loader, whether its installer is still running or died without running a single handler.

The installer here is a real second process, so "died" is a SIGKILL and "running" is a lock the
kernel holds for it. The config is a file the loader would otherwise accept.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
import pathlib
import signal
import subprocess
import sys
import unittest
import unittest.mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import run_tests as t  # noqa: E402
from diaktoros import config  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402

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
        for path in (self.config, self.marker):
            path.unlink(missing_ok=True)
            self.addCleanup(path.unlink, missing_ok=True)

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

    def test_while_another_process_installs_it_nobody_else_may_load_it(self):
        process = self.installer("time.sleep(600)")
        self.assertEqual(install_marker.state(LOOP_ID), "installing")
        self.refused("is being installed or taken back by another process right now")
        with self.assertRaises(install_marker.Busy):
            with install_marker.install(LOOP_ID):
                self.fail("two installers at once")
        with install_marker.removing(LOOP_ID):                 # uninstall does not barge in
            self.refused("right now")
        self.assertTrue(self.marker.exists())
        self.assertIsNone(process.poll(), "and the installer was left alone")

    def test_an_installer_that_is_killed_leaves_a_loop_nobody_loads(self):
        # No handler runs for SIGKILL: what is left is the file, and a lock nobody holds.
        process = self.installer("time.sleep(600)")
        process.send_signal(signal.SIGKILL)
        process.wait(timeout=30)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused(f"loop '{LOOP_ID}': its install did not finish, so it is not run. Take it "
                     f"back with `hermes dk uninstall --loop {LOOP_ID}`")
        self.assertIn(LOOP_ID, [name for name, _why in config.readable_loops()[1]])
        with self.assertRaisesRegex(config.ConfigError, "unattended writes denied"):
            config.loop_for_repo("acme/marked")
        self.assertEqual(config.loop_for_repo(t.REPO)["id"], "widgets", "other loops still run")

    def test_an_installer_that_finishes_leaves_no_marker(self):
        process = self.installer("finished()")
        self.assertEqual(process.wait(timeout=30), 0, process.stderr.read())
        self.assertEqual((self.marker.exists(), config.load_id(LOOP_ID)["id"]), (False, LOOP_ID))

    def test_leaving_without_finishing_keeps_the_marker_only_while_the_config_is_there(self):
        with self.assertRaises(KeyboardInterrupt):
            with install_marker.install(LOOP_ID):
                self.config.write_text(self.body)
                self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
                raise KeyboardInterrupt
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused("did not finish")
        with install_marker.install(LOOP_ID):       # a step failed and init took its config back
            self.config.unlink()
        self.assertFalse(self.marker.exists())

    def test_uninstall_may_load_an_unfinished_loop_and_the_marker_goes_with_the_config(self):
        self.config.write_text(self.body)
        self.marker.touch()
        with install_marker.removing(LOOP_ID):
            self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished", "config kept: still marked")
        self.refused("did not finish")
        with install_marker.removing(LOOP_ID):
            self.config.unlink()
        self.assertFalse(self.marker.exists())
        for name in ("", "..", "a/b"):                         # not a loop's name: nothing touched
            with install_marker.removing(name):
                pass

    def test_no_install_can_begin_while_the_loop_is_being_taken_back(self):
        # Review F1 on #2938: uninstall used to check the marker without locking it. An init
        # starting after the config was deleted took the marker, and the uninstall then removed
        # it from under that installer, whose half-made loop was loadable.
        self.config.write_text(self.body)
        self.marker.touch()
        script = INSTALLER.format(root=str(ROOT), loop=LOOP_ID, config=str(self.config),
                                  body=self.body, then="time.sleep(600)")
        with install_marker.removing(LOOP_ID):
            self.config.unlink()                                  # the take-back's last step
            early = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                                   env=dict(os.environ), timeout=120)
            self.assertIn("Busy", early.stderr)
            self.assertEqual(early.stdout, "", "it wrote nothing")
            self.assertFalse(self.config.exists())
        self.assertFalse(self.marker.exists())
        self.installer("time.sleep(600)")                        # after it: its own marker
        self.assertEqual(install_marker.state(LOOP_ID), "installing")
        self.refused("right now")
        with install_marker.removing(LOOP_ID):                    # and nobody removes that one
            pass
        self.assertEqual(install_marker.state(LOOP_ID), "installing")

    def test_a_lock_counts_only_on_the_file_the_path_names(self):
        # The other half of F1: between opening the marker and locking it, its holder may have
        # removed it. A lock on that unlinked file excludes nobody.
        real, calls = install_marker._locked, []

        def swapped(marker, create):
            fd = real(marker, create)
            calls.append(fd)
            if len(calls) == 1:            # removed and made anew by someone else, just now
                marker.unlink()
                marker.touch()
            return fd
        with unittest.mock.patch.object(install_marker, "_locked", side_effect=swapped):
            fd = install_marker._hold(LOOP_ID, create=True)
        self.addCleanup(os.close, fd)
        self.assertEqual(len(calls), 2, "the first lock was on a file no longer at the path")
        self.assertEqual(os.fstat(fd).st_ino, self.marker.stat().st_ino)
        self.assertEqual(install_marker.state(LOOP_ID), "installing")

    def test_a_readers_look_does_not_refuse_an_installer(self):
        # state() takes the lock for a moment to see whether anyone holds it; an installer that
        # arrives in that moment waits it out and is not told the loop is busy.
        import fcntl
        self.marker.touch()
        reader = os.open(self.marker, os.O_RDONLY)
        fcntl.flock(reader, fcntl.LOCK_SH)
        timer = __import__("threading").Timer(0.3, os.close, [reader])
        timer.start()
        self.addCleanup(timer.join)
        with install_marker.install(LOOP_ID) as finished:
            finished()

    def test_one_loops_unfinished_install_does_not_stop_the_others(self):
        # Review F3, and wider: everything running (the broker, the supervisor) finds its loop
        # with by_repo, which reads every loop. A marked loop must not make that raise.
        process = self.installer("time.sleep(600)")
        for state in ("installing", "unfinished"):
            self.assertEqual(install_marker.state(LOOP_ID), state)
            self.assertIn(LOOP_ID, [loop["id"] for loop in config.all_loops()], "it is listed")
            self.assertEqual(config.by_repo(t.REPO)["id"], "widgets")
            self.assertEqual(config.loop_for_repo(t.REPO)["id"], "widgets")
            self.assertEqual(config.loops_to_run("widgets")[0]["id"], "widgets")
            for refused in (lambda: config.by_repo("acme/marked"),
                            lambda: config.loops_to_run(), lambda: config.loops_to_run(LOOP_ID),
                            lambda: config.load_id(LOOP_ID)):
                with self.assertRaisesRegex(config.ConfigError, LOOP_ID):
                    refused()
            process.kill()
            process.wait(timeout=30)

    def test_a_marker_with_no_config_marks_nothing_and_the_next_install_reuses_it(self):
        self.marker.touch()
        self.refused("no loop config named")
        with install_marker.install(LOOP_ID) as finished:
            self.config.write_text(self.body)
            finished()
        self.assertFalse(self.marker.exists())

    def test_a_marker_that_cannot_be_read_as_a_file_still_refuses(self):
        self.config.write_text(self.body)
        self.marker.symlink_to(self.config)
        self.assertEqual(install_marker.state(LOOP_ID), "unfinished")
        self.refused("did not finish")
        with self.assertRaisesRegex(install_marker.Unusable, "markedwidgets.installing"):
            with install_marker.install(LOOP_ID):
                self.fail("a symlink is not followed to be locked")
        self.assertEqual(self.config.read_text(), self.body)
        with install_marker.removing(LOOP_ID):        # but the loop can still be taken back
            self.assertEqual(config.load_id(LOOP_ID)["id"], LOOP_ID)
            self.config.unlink()
        self.assertFalse(os.path.lexists(self.marker), "the link itself is removed")

    def test_the_reader_repair_path_refuses_it_too(self):
        raw = {**json.loads(self.body), "read_token": ""}
        self.config.write_text(json.dumps(raw))
        self.marker.touch()
        with self.assertRaisesRegex(config.ConfigError, "did not finish"):
            config.load_id_for_reader_repair(LOOP_ID, "reader")


if __name__ == "__main__":
    unittest.main()
