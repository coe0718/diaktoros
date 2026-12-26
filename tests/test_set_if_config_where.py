"""``set --host/--ingress --if-config SHA256`` (#3378): where a loop's events arrive is moved
only on the loop that was shown. The wizard's webhooks part shows a loop, waits for a yes, and
moves it off the sweep onto repo hooks, and back again if GitHub's ping does not arrive. Each
move is one bound ``set``. Turning adjudication on is tests/test_set_if_config.py."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import pathlib
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from diaktoros import config  # noqa: E402
from diaktoros.cli import as_seen, set_command  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
import test_gate_shims as tgs  # noqa: E402

SET = ("set", "--loop", "widgets")
CHANGED = "the loop is not as it was when this change was confirmed"
THERE = "https://hooks.example.test"


class Fixture(tgs.Base):
    def setUp(self):
        super().setUp()
        self.install("acme/widgets")
        self.file = config.config_dir() / "widgets.json"
        self.shown = self.file.read_bytes()

    def bound(self, *flags, seen=None, digest=None):
        seen = self.file.read_bytes() if seen is None else seen
        return self.run_cli([*SET, *flags, "--if-config", as_seen.digest(seen) if digest is None else digest])

    def where(self) -> tuple:
        loop = json.loads(self.file.read_bytes())
        return loop.get("ingress") or "repo-hooks", loop["host"]


class Where(Fixture):
    def test_the_loop_that_was_shown_is_moved_and_back_again(self):
        before, here = json.loads(self.shown), self.where()[1]
        rc, out = self.bound("--ingress", "sweep")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.where(), ("sweep", here))
        on_sweep = self.file.read_bytes()
        rc, out = self.bound("--host", THERE, "--ingress", "repo-hooks")    # as the wizard moves it
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.where(), ("repo-hooks", THERE))
        after = json.loads(self.file.read_bytes())
        self.assertEqual({**after, "host": None, "ingress": None}, {**before, "host": None, "ingress": None})
        rc, out = self.bound("--host", here, "--ingress", "sweep", seen=on_sweep)   # a stale digest
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: {CHANGED}", out)
        self.assertEqual(self.where(), ("repo-hooks", THERE))
        rc, out = self.bound("--host", here, "--ingress", "sweep")      # the undo, on what is there
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.where(), ("sweep", here))
        rc, out = self.bound("--host", THERE)                           # one of the two alone
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.where(), ("sweep", THERE))

    def test_a_loop_changed_since_it_was_shown_is_refused_and_left(self):
        rc, out = self.run_cli([*SET, "--cap", "7"])
        self.assertEqual(rc, 0, out)
        changed = self.file.read_bytes()
        rc, out = self.bound("--ingress", "sweep", seen=self.shown)
        self.assertEqual(rc, 2, out)
        self.assertIn(f"refused: {CHANGED}", out)
        self.assertIn("nothing written", out)
        self.assertEqual(self.file.read_bytes(), changed)
        self.assertEqual(self.run_cli([*SET, "--ingress", "sweep"])[0], 0)     # the flag is what binds it

    def test_the_change_is_built_from_the_file_that_was_shown(self):
        other = json.loads(self.shown)
        other["cap"] = other["cap"] + 4
        another, real = json.dumps(other).encode(), config.load_id

        def sees_another(*args, **kwargs):
            self.file.write_bytes(another)              # there for this read only
            try:
                return real(*args, **kwargs)
            finally:
                self.file.write_bytes(self.shown)
        with patch.object(config, "load_id", side_effect=sees_another):
            rc, out = self.bound("--ingress", "sweep", seen=self.shown)
        self.assertEqual(rc, 0, out)
        after = json.loads(self.file.read_bytes())
        self.assertEqual((after["cap"], after["ingress"]), (json.loads(self.shown)["cap"], "sweep"),
                         "another file's setting was written over the shown one")

    def test_nothing_else_writes_the_loop_between_the_comparison_and_the_write(self):
        theirs = {**config.load_id("widgets"), "cap": json.loads(self.shown)["cap"] + 4}
        writer = threading.Thread(target=lambda: cli_common._write_config(theirs))
        real, landed_during = set_command._flag_changes, []

        def then_another_writer_tries(*args, **kwargs):
            writer.start()                  # a second `hermes dk` process, as far as the lock goes
            writer.join(1.0)
            landed_during.append(not writer.is_alive())
            return real(*args, **kwargs)
        with patch.object(set_command, "_flag_changes", side_effect=then_another_writer_tries):
            rc, out = self.bound("--ingress", "sweep")
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertEqual(rc, 0, out)
        self.assertEqual(landed_during, [False], "another write landed between the check and the write")

    def test_without_the_flag_set_moves_it_as_it_did(self):
        rc, out = self.run_cli([*SET, "--ingress", "sweep"])
        self.assertEqual(rc, 0, out)
        rc, out = self.run_cli([*SET, "--host", THERE, "--ingress", "repo-hooks", "--cap", "7"])
        self.assertEqual(rc, 0, out)
        self.assertEqual((*self.where(), json.loads(self.file.read_bytes())["cap"]), ("repo-hooks", THERE, 7))


class Refused(Fixture):
    def test_it_binds_this_move_and_nothing_beside_it(self):
        for flags, said in (
                (("--ingress", "sweep", "--cap", "7"), "--cap was given beside it"),
                (("--host", THERE, "--clone", "/tmp/x"), "--clone was given beside it"),
                (("--ingress", "sweep", "--host-notice-off"), "--host-notice-off was given beside it"),
                (("--ingress", "sweep", "--adjudicator", "off"), "--adjudicator was given beside it"),
                (("--ingress", "sweep", "--ingress-app", "bot[bot]"), "--ingress-app was given beside it")):
            with self.subTest(flags=flags):
                rc, out = self.bound(*flags)
                self.assertEqual(rc, 2, out)
                self.assertIn(said, out)
                self.assertIn("binds moving where the loop's events arrive (--host, --ingress), alone", out)
                self.assertEqual(self.file.read_bytes(), self.shown)
        rc, out = self.bound()
        self.assertEqual(rc, 2, out)
        self.assertIn("--if-config goes with --adjudicator-profile, or with --host and --ingress", out)
        rc, out = self.bound("--cap", "7")
        self.assertEqual(rc, 2, out)
        self.assertIn("or with --host and --ingress", out)
        self.assertEqual(self.file.read_bytes(), self.shown)

    def test_a_move_onto_an_apps_webhook_is_not_a_bound_one(self):
        # Review F1: that move installs the App's route with a write of its own, which took the
        # config lock the bound run already held and waited for itself for ever, holding the
        # install and rebind locks. It is refused before any lock is taken. Run in a thread
        # with a bound on the wait, so a hang is a failure and not a stuck suite.
        for flags in (("--ingress", "app-webhook"), ("--host", THERE, "--ingress", "app-webhook")):
            with self.subTest(flags=flags):
                got = []
                run = threading.Thread(target=lambda got=got, flags=flags: got.append(self.bound(*flags)),
                                       daemon=True)
                run.start()
                run.join(20)
                self.assertFalse(run.is_alive(), "the bound move hung")
                rc, out = got[0]
                self.assertEqual(rc, 2, out)
                self.assertIn("--if-config binds a move between the sweep and repo hooks. Moving onto "
                              "a GitHub App's webhook installs the App's route as well", out)
                self.assertIn("nothing written", out)
                self.assertEqual(self.file.read_bytes(), self.shown)
        with config.push_policy_lock():         # and no lock was left held behind the refusal
            pass

    def test_the_config_lock_taken_twice_by_one_command_is_an_error_at_once_not_a_wait(self):
        # The defect under F1, whatever reaches it next: a second take by the holder is refused
        # as the bug it is. Another thread, like another process, still waits its turn.
        took = []

        def waits_its_turn():
            with config.push_policy_lock():
                took.append("other")
        said = []

        def holds_and_takes_again():            # in a thread, so a wait is a failure in 10s
            with config.push_policy_lock():
                for again in (config.push_policy_lock().__enter__,
                              lambda: cli_common._write_config(config.load_id("widgets"))):
                    try:
                        again()
                        said.append("took it twice")
                    except config.ConfigError as exc:
                        said.append(str(exc))
                other = threading.Thread(target=waits_its_turn, daemon=True)
                other.start()
                other.join(0.5)
                said.append(list(took))         # another thread: still waiting, as a process would
                held.append(other)
        held = []
        holder = threading.Thread(target=holds_and_takes_again, daemon=True)
        holder.start()
        holder.join(10)
        self.assertFalse(holder.is_alive(), "a second take of the config lock waited for itself")
        self.assertEqual(len(said), 3, said)
        for refusal in said[:2]:                # the lock itself, then the unlocked writer under it
            self.assertIn("already held by this command", refusal)
        self.assertEqual(said[2], [], "another thread took the lock while it was held")
        held[0].join(10)
        self.assertEqual(took, ["other"])
        self.assertEqual(self.file.read_bytes(), self.shown)

    def test_an_empty_or_malformed_digest_is_not_the_flag_left_out(self):
        for digest in ("", " ", "abc", "g" * 64, as_seen.digest(self.shown)[:-1]):
            with self.subTest(digest=digest):
                rc, out = self.bound("--ingress", "sweep", digest=digest)
                self.assertEqual(rc, 2, out)
                self.assertIn("--if-config takes the SHA-256 of the loop's config file", out)
                self.assertEqual(self.file.read_bytes(), self.shown)

    def test_a_host_that_is_no_address_is_refused_with_nothing_written(self):
        for host in ("not a url", "ftp://x.test", ""):
            with self.subTest(host=host):
                rc, out = self.bound("--host", host, "--ingress", "repo-hooks")
                self.assertEqual(rc, 2, out)
                self.assertEqual(self.file.read_bytes(), self.shown)


if __name__ == "__main__":
    unittest.main()
