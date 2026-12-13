"""A loop held under an id, and `arm --held-as`, which starts that install and no other
(#3024 review round 2: F1, F3).

`setup --new` says the loop was this run's when `setup` returned. The wizard arms it a moment
later, by loop id, and an id is not an install: uninstalled and installed again in between, the
loop under that id is somebody else's. So the install's pause carries an id of the wizard's
run, and `arm --held-as` checks it and clears the pause in one step under the state lock.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_init_held as held  # noqa: E402
import test_start_review_setup as wizard  # noqa: E402
from diaktoros import app_ingress, config, watch_sweep_ingress  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402
from diaktoros.cli import setup_command, start_loop, start_review  # noqa: E402
from diaktoros.config import install_marker  # noqa: E402


class HeldAs(held.PartOfTheInstall):
    def flag(self) -> dict:
        return json.loads((self.state().dir / app_ingress.FILE).read_text())

    def arm(self, *extra) -> tuple[int, str]:
        return self.run_cli(["arm", "--loop", "widgets", *extra])

    def test_the_pause_carries_the_id_and_arming_by_it_starts_the_loop_and_forgets_it(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.assertEqual(self.flag(), {"paused": True, "held_as": "run-1", "sweep_armed_at": None})
        rc, out = self.arm("--held-as", "run-1")
        self.assertEqual(rc, 0, out)
        flag = self.flag()
        self.assertEqual((flag["paused"], flag["held_as"]), (False, None))
        self.assertIsInstance(flag[watch_sweep_ingress.KEY], float)

    def test_another_id_none_or_a_loop_already_started_is_refused_with_nothing_changed(self):
        for how in (["--held-as", "theirs"], ["--held"]):       # somebody else's install
            self.install("--ingress", "sweep", *how)
            before = self.flag()
            rc, out = self.arm("--held-as", "run-1")
            self.assertEqual(rc, 1, out)
            self.assertIn("[widgets] not started: it is not paused under the id it was installed "
                          "with: it was started, or installed again, by someone else since. "
                          "Nothing changed", out)
            self.assertEqual(self.flag(), before)
            self.run_cli(["uninstall", "--loop", "widgets"])
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.assertEqual(self.arm()[0], 0)                       # started by its operator:
        before = self.flag()
        self.assertEqual(self.arm("--held-as", "run-1")[0], 1)   # no longer the wizard's to start
        self.assertEqual(self.arm("--pause")[0], 0)              # and not after a pause either
        self.assertEqual(self.arm("--held-as", "run-1")[0], 1)
        self.assertEqual({**self.flag(), "paused": False}, before)

    def test_an_operators_pause_or_a_plain_install_ends_the_id(self):
        """The id says "paused by its install, untouched since". A pause is a touch."""
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.assertEqual(self.arm("--pause")[0], 0)              # held already; theirs now
        self.assertEqual(self.flag()["held_as"], None)
        rc, out = self.arm("--held-as", "run-1")
        self.assertEqual((rc, self.flag()["paused"]), (1, True), out)
        self.run_cli(["uninstall", "--loop", "widgets"])
        self.install("--ingress", "sweep", "--held-as", "run-2")
        self.run_cli(["uninstall", "--loop", "widgets"])         # never started: the id is left
        self.assertEqual(self.flag()["held_as"], "run-2")
        rc, out = self.run_cli(self.argv("--ingress", "sweep"))  # the id goes; the old pause
        self.assertEqual((rc, self.flag()["paused"], self.flag()["held_as"]), (0, True, None))
        self.assertIn("  ⚠️ paused: its state directory still holds a pause from an earlier "
                      "install of 'widgets'", out)               # stays, as before, and is said
        live = {"paused": False, "held_as": "run-1"}             # an id is not enough: a
        (self.state().dir / app_ingress.FILE).write_text(json.dumps(live))   # live loop is not
        self.assertEqual((self.arm("--held-as", "run-1")[0], self.flag()), (1, live))  # "started"

    def test_a_later_install_never_inherits_an_id(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.run_cli(["uninstall", "--loop", "widgets"])         # the state directory stays
        self.install("--ingress", "sweep", "--held")
        self.assertEqual(self.flag(), {"paused": True, "held_as": None, "sweep_armed_at": None})

    def test_a_held_install_never_inherits_an_arming_time(self):
        """Round 3, F7: the state directory outlives `uninstall`, and the flag's file with it."""
        self.install("--ingress", "sweep")                       # armed at birth
        st = self.state()
        self.assertIsInstance(watch_sweep_ingress.snapshot(st)[1], float)
        self.run_cli(["uninstall", "--loop", "widgets"])
        self.assertIsInstance(watch_sweep_ingress.snapshot(st)[1], float)   # still there
        self.install("--ingress", "sweep", "--held")
        self.assertEqual(watch_sweep_ingress.snapshot(st), (True, None))
        self.assertEqual(self.arm()[0], 0)                       # and `arm` sets a new one
        self.assertIsInstance(watch_sweep_ingress.snapshot(st)[1], float)

    def test_an_arming_time_that_does_not_clear_takes_the_install_back(self):
        with mock.patch.object(watch_sweep_ingress, "snapshot", return_value=(True, 5.0)):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held"))
        self.assertEqual(rc, 2, out)
        self.assertIn("does not read back as set", out)
        self.assertFalse(self.loop_file().exists())

    def test_it_does_not_go_with_pause_hooks_or_arm_at_birth(self):
        self.install("--ingress", "sweep", "--held-as", "run-1")
        rc, out = self.arm("--pause", "--held-as", "run-1")
        self.assertEqual(rc, 1, out)
        self.assertIn("--held-as starts a loop on the sweep", out)
        self.assertEqual(self.flag(), {"paused": True, "held_as": "run-1", "sweep_armed_at": None})
        self.run_cli(["uninstall", "--loop", "widgets"])
        self.install()                                           # on repo hooks
        rc, out = self.arm("--held-as", "run-1")
        self.assertEqual(rc, 1, out)
        self.assertIn("--held-as starts a loop on the sweep", out)

        def error(_parser, message):
            raise ValueError(message)
        with mock.patch("argparse.ArgumentParser.error", error), \
                self.assertRaisesRegex(ValueError, "--held-as: not allowed with argument --arm"):
            self.run_cli(self.argv("--hooks", "--arm", "--held-as", "x"))

    def test_an_id_that_does_not_read_back_takes_the_install_back(self):
        with mock.patch.object(watch_sweep_ingress, "held_as", return_value=""):
            rc, out = self.run_cli(self.argv("--ingress", "sweep", "--held-as", "run-1"))
        self.assertEqual(rc, 2, out)
        self.assertIn("does not read back as set", out)
        self.assertFalse(self.loop_file().exists())

    def test_what_is_said_of_a_loop_that_was_not_started_is_what_reads_now(self):
        said = lambda under="run-1": start_loop.unstarted("acme/widgets", under)  # noqa: E731
        self.install("--ingress", "sweep", "--held-as", "run-1")
        self.assertTrue(said().startswith("The loop is installed and held: it could not be "
                                          "started, so nothing is delivered yet."), said())
        self.assertIn("someone else since. This step did not start it. It is paused now, so "
                      "nothing is delivered for it. See `hermes dk status --loop widgets`",
                      said("another"))
        (self.state().dir / app_ingress.FILE).write_text('{"paused": false, "held_as": "run-1"}')
        self.assertIn("It is LIVE now: the watchdog delivers its pull requests.", said())
        (self.state().dir / app_ingress.FILE).write_text("{not json")
        self.assertIn("It is in a state that cannot be read now, so it may be live.", said())
        self.assertNotIn("nothing is delivered", said())
        self.run_cli(["uninstall", "--loop", "widgets"])
        self.assertIn("it cannot be read now (", said())
        self.assertIn("whether anything is delivered for it is not known", said())

    def test_ctrl_c_once_the_install_has_finished_leaves_the_loop_held(self):
        """Round 2, F1: the marker is gone, so the loop stays, and so does its pause."""
        remove = install_marker._remove

        def removed_then_interrupted(marker):
            remove(marker)
            raise KeyboardInterrupt
        with mock.patch.object(install_marker, "_remove", removed_then_interrupted), \
                self.assertRaises(KeyboardInterrupt):
            self.run_cli(self.argv("--ingress", "sweep", "--held-as", "run-1"))
        self.assertEqual(config.load_id("widgets")["id"], "widgets")     # installed, and runs
        self.assertEqual(install_marker.state("widgets"), "")
        self.assertEqual(self.flag(), {"paused": True, "held_as": "run-1", "sweep_armed_at": None})


class TheWizard(wizard.Step):
    def paused(self) -> bool:
        return app_ingress.paused(state_mod.state_for(config.load_id("widgets")))

    def replaced(self, before: str, live: bool) -> tuple[int, str]:
        """The step, with its loop uninstalled and the same one installed by someone else just
        before the wizard's ``before`` (its ``arm``, or its read-back): held, or ``live``."""
        real, read, mine, done = setup_command._verb, start_review.start_loop.not_as_asked, [], []

        def other():
            if done:
                return
            done.append(1)
            with mock.patch.object(setup_command, "_verb", real):
                theirs = [part for part in mine[0] if part != "--new"
                          and not part.startswith("--held-as")] + ["--arm"] * live
                self.assertEqual((real("uninstall", "--loop=widgets"), real(*theirs)), (0, 0))
            self.assertIs(self.paused(), not live)
            self.ran.clear()

        def verb(*argv):
            if argv[0] == "setup":
                mine.append(argv)
            elif argv[0] == before:
                other()
            return real(*argv)

        def read_back(*args):
            if before == "read-back":
                other()
            return read(*args)
        with mock.patch.object(setup_command, "_verb", verb), \
                mock.patch.object(start_review.start_loop, "not_as_asked", read_back):
            code, out = self.step(["y", self.reviewer, "", "y"])
        self.assertEqual((done, code), ([1], 1), out)
        self.assertIs(self.paused(), not live, "the wizard changed a loop it did not install")
        self.assertIn("[widgets] not started: it is not paused under the id it was installed "
                      "with", out)
        self.assertIn("The loop under 'widgets' is not the install this step made and left held: "
                      "it was started, or installed again, by someone else since. This step did "
                      "not start it. It is " + (
                          "LIVE now: the watchdog delivers its pull requests." if live else
                          "paused now, so nothing is delivered for it."), out)
        self.assertNotIn("The loop is installed", out)       # neither "and held" nor as a success
        self.assertNotIn("Open a pull request as", out)
        return code, out

    def test_replaced_by_an_identical_held_loop_before_the_read_back(self):
        self.replaced("read-back", live=False)

    def test_replaced_by_an_identical_held_loop_before_the_arm(self):
        self.replaced("arm", live=False)

    def test_replaced_by_an_identical_live_loop_before_the_read_back(self):
        """Round 3, F3: it reads as started. It is not this step's, and is not called so."""
        self.replaced("read-back", live=True)

    def test_replaced_by_an_identical_live_loop_before_the_arm(self):
        """Round 3, F6: `arm` refuses, and what is said is that the loop is live."""
        _code, out = self.replaced("arm", live=True)
        self.assertNotIn("nothing is delivered", out.split("not started:")[1])

    def test_its_own_loop_is_started_and_each_run_has_its_own_id(self):
        seen, real = [], setup_command._verb

        def verb(*argv):
            if argv[0] in ("setup", "arm"):
                seen.append([part for part in argv if part.startswith("--held-as=")])
            return real(*argv)
        with mock.patch.object(setup_command, "_verb", verb):
            code, out = self.step(["y", self.reviewer, "", "y"])
            self.assertEqual((code, self.paused()), (0, False), out)
            real("uninstall", "--loop=widgets")
            self.step(["y", self.reviewer, "", "y"])
        first, second = seen[0][0], seen[-1][0]          # a run's `setup`, and its `arm`
        self.assertRegex(first, r"^--held-as=[0-9a-f]{16}$")
        self.assertEqual(list(dict.fromkeys(one[0] for one in seen if one)), [first, second])
        self.assertNotEqual(first, second)
        self.assertNotIn(first.split("=")[1], out)       # and not in the command it shows


for _class, _base in ((HeldAs, held.PartOfTheInstall), (TheWizard, wizard.Step)):
    for _name in dir(_base):                               # the fixtures' own tests are not ours
        if _name.startswith("test_") and _name not in vars(_class):
            setattr(_class, _name, None)

if __name__ == "__main__":
    unittest.main()
