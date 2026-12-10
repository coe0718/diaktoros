"""``--ingress sweep`` through the real ``init`` and ``set`` (#2991).

``test_app_ingress``'s fixture: the real commands, a stub GitHub, a temp HOME. A loop that hears
from the sweep is installed with no repo hooks, says what delivers for it, and can be switched
to and from the other modes.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_app_cli as app_cli  # noqa: E402
import test_app_ingress as tai  # noqa: E402
from diaktoros import config, gate, state as state_mod, watch_sweep_ingress  # noqa: E402

NO_HOOKS = "  (no repo hooks: the watchdog's sweep delivers this loop's pull requests)\n"


class Cli(app_cli.Base):
    def install(self, *flags):
        return self.run_cli(self.app_argv(
            *flags, reader=tai.READ_APP, tokens=[(tai.tfs.FIX, self.pats["fix"])],
            apps=[(app_cli.BOT_REV, 5416187, self.key("rev")),
                  (tai.READ_APP, 5416115, self.key("read"))]))

    def test_init_installs_no_hooks_and_says_the_sweep_is_the_loops_ears(self):
        rc, out = self.install("--ingress", "sweep", "--hooks")
        self.assertEqual(rc, 0, out)
        loop = config.load_id("widgets")
        self.assertTrue(config.sweep_ingress(loop))
        self.assertEqual(config.hook_roles(loop), ())
        self.assertIn(NO_HOOKS, out)
        self.assertIn("⚠️ no --schedule was given: this loop hears nothing until a watchdog job "
                      "runs", out)
        for absent in ("created paused", "the hooks are ARMED", "app-webhook --loop",
                       "repo hooks not created"):
            self.assertNotIn(absent, out)
        self.assertEqual(gate.hooks_read(loop), (True, ""), "armed by its own flag, with no hook")
        flag, at = watch_sweep_ingress.snapshot(state_mod.state_for(loop))
        self.assertIs(flag, False)
        self.assertLessEqual(abs(time.time() - at), 120, "armed at birth, on record")

    def test_set_switches_a_loop_to_the_sweep_and_back(self):
        rc, out = self.install()
        self.assertEqual(rc, 0, out)
        self.assertEqual(config.load_id("widgets").get("ingress"), "repo-hooks")
        self.assertEqual(watch_sweep_ingress.snapshot(state_mod.state_for(
            config.load_id("widgets"))), (False, None), "a webhook loop keeps none")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress", "sweep"])
        self.assertEqual(rc, 0, out)
        self.assertIn("  note: [widgets] now hears from the watchdog's sweep. Repo hooks it had "
                      "stay until you delete them", out)
        self.assertIn("  next: it hears nothing without the watchdog job", out)
        loop = config.load_id("widgets")
        self.assertTrue(config.sweep_ingress(loop))
        flag, at = watch_sweep_ingress.snapshot(state_mod.state_for(loop))
        self.assertIs(flag, False)
        self.assertLessEqual(abs(time.time() - at), 120)
        self.assertNotIn("could not be recorded", out)
        raw = json.loads((config.config_dir() / "widgets.json").read_text())
        self.assertEqual(raw["ingress"], "sweep")
        rc, out = self.run_cli(["set", "--loop", "widgets", "--ingress", "repo-hooks"])
        self.assertEqual(rc, 0, out)
        self.assertNotIn("hears from the watchdog's sweep", out)
        self.assertFalse(config.hookless(config.load_id("widgets")))

    def test_any_other_value_is_refused_by_the_config_itself(self):
        rc, out = self.install()
        self.assertEqual(rc, 0, out)
        path = config.config_dir() / "widgets.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "ingress": "polling"}))
        with self.assertRaisesRegex(config.ConfigError,
                                    "'ingress' must be one of repo-hooks, app-webhook, sweep"):
            config.load_id("widgets")


if __name__ == "__main__":
    unittest.main()
