"""The test guard gives every test process one umask (#3026, #3029 review F3).

A credential's path must not be writable by group or other. Under a shell umask of 002 every
directory a fixture makes is, so the suite would fail on a developer's machine for a reason
that has nothing to do with the code. The guard pins 022 on its first import. Checked in a
fresh process started under 002, since this process is already past the guard.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

from diaktoros.config import host_guards

TESTS = pathlib.Path(__file__).resolve().parent
PROBE = """
import os, pathlib, stat, sys
before = os.umask(0); os.umask(before)
if "guard" in sys.argv:
    import _home_guard
after = os.umask(0); os.umask(after)
made = pathlib.Path(os.environ["HOME"]) / "made-under-the-guard"
made.mkdir()
print(oct(before), oct(after), oct(stat.S_IMODE(made.stat().st_mode)))
"""


class OneUmask(unittest.TestCase):
    def fresh(self, *argv: str) -> list[str]:
        """What ``PROBE`` prints in a new, unguarded process whose shell umask is 002."""
        with tempfile.TemporaryDirectory() as home:
            env = {k: v for k, v in os.environ.items()
                   if k not in ("HERMES_HOME", host_guards.TEST_HOME_GUARD_ENV,
                                "DIAKTOROS_TEST_USER_HOME", "DIAKTOROS_TEST_GUARD_SENTINEL")}
            env.update(HOME=home, DIAKTOROS_TEST_REAL_HOME=home)
            ran = subprocess.run([sys.executable, "-c", PROBE, *argv], cwd=TESTS, env=env,
                                 text=True, capture_output=True, timeout=120,
                                 preexec_fn=lambda: os.umask(0o002))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return ran.stdout.split()

    def test_without_the_guard_a_shells_002_makes_group_writable_directories(self):
        """The control: this is what the pin is for."""
        self.assertEqual(self.fresh(), ["0o2", "0o2", "0o775"])

    def test_the_guard_pins_022_whatever_the_shell_had(self):
        self.assertEqual(self.fresh("guard"), ["0o2", "0o22", "0o755"])


if __name__ == "__main__":
    unittest.main()
