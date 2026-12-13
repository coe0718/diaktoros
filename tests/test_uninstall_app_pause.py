"""`uninstall` removes the pause of a loop on an App's webhook as well (#3063, #3070 review F1).

The flag file that holds a sweep loop's pause is the same one that pauses delivery to a loop
whose ingress is an App's webhook. Left behind, it would pause the next install of that id.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_app_deliveries as deliveries  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402


class AppWebhookLoop(deliveries.TraceRun):
    def test_its_pause_goes_with_the_install_and_its_record_stays(self):
        loop = config.load_id("widgets")
        self.assertEqual(loop["ingress"], "app-webhook")
        st = state_mod.state_for(loop)
        rc, out = self.run_cli(["arm", "--loop", "widgets", "--pause"])
        self.assertEqual(rc, 0, out)
        flag, record = st.dir / app_ingress.FILE, st.dir / "findings.json"
        self.assertIs(app_ingress.pause_flag(st), True)
        record.write_text("{}")
        rc, out = self.run_cli(["uninstall", "--loop", "widgets"])
        self.assertEqual(rc, 0, out)
        self.assertIn(f"pause flag removed: {flag}", out)
        self.assertFalse(flag.exists())
        self.assertTrue(record.exists())
        self.assertIn(f"state kept: {st.dir}", out)
        self.assertIs(app_ingress.pause_flag(st), False)     # so the next install is not paused


for _name in dir(deliveries.TraceRun):                         # the fixture's own tests are not ours
    if _name.startswith("test_") and _name not in vars(AppWebhookLoop):
        setattr(AppWebhookLoop, _name, None)

if __name__ == "__main__":
    unittest.main()
