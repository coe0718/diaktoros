"""#3062: `setup`'s arm step for a loop on the sweep reports an unreadable or malformed pause
flag as unknown, with the repair, and does not end as done.

``app_ingress.paused`` is true for a pause and for a flag it cannot read (fail closed), so the
step used to say "held: paused, so nothing is delivered" over a damaged flag and return 0.
Nothing was delivered either way; what was wrong was what the operator was told.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_setup as base  # noqa: E402
import test_setup_no_fixer as no_fixer  # noqa: E402
from diaktoros import app_ingress, config  # noqa: E402
from diaktoros import state as state_mod  # noqa: E402

UNKNOWN = "   ⚠️ the pause flag (app-ingress.json) cannot be read or is malformed"


class UnknownPauseFlag(no_fixer.NoFixer):
    def damage(self, text: str) -> None:
        """Install the loop held (once), then leave its pause flag unreadable as ``text``."""
        if not base.LOOP_FILE.exists():
            rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
            self.assertEqual(rc, 0, out)
        st = state_mod.state_for(config.load_id(base.LOOP_ID))
        (st.dir / app_ingress.FILE).write_text(text)
        self.assertIsNone(app_ingress.pause_flag(st))

    def test_an_unknown_flag_is_reported_with_its_repair_and_setup_fails(self):
        for text in ("{not json", '{"paused": "yes"}'):
            with self.subTest(text=text):
                self.damage(text)
                rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
                self.assertEqual(rc, 1, out)
                self.assertIn(UNKNOWN, out)
                self.assertIn(f"   not started. `hermes dk arm --loop {base.LOOP_ID}` rewrites "
                              "the flag and starts the loop", out)
                self.assertNotIn("held: paused", out)
                self.assertNotIn("live already", out)
                self.assertNotIn("setup complete", out)
                self.assertNotIn("arm", self.ran)

    def test_asked_to_start_it_arms_the_loop_which_rewrites_the_flag(self):
        self.damage("{not json")
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep", "--arm"))
        self.assertEqual((rc, self.ran[-1]), (0, "arm"), out)
        self.assertIn(UNKNOWN, out)
        self.assertIn("setup complete: the loop is live", out)

    def test_a_readable_pause_is_still_called_held(self):
        rc, out = self.setup_cli(*self.flags("--ingress", "sweep"))
        self.assertEqual(rc, 0, out)
        self.assertIn("   held: paused, so nothing is delivered.", out)
        self.assertNotIn(UNKNOWN, out)


if __name__ == "__main__":
    unittest.main()
