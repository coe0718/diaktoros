"""The profile hand-off gives Hermes's commands the terminal (#2943 review F2).

``start_profile.set_up`` runs in a child interpreter whose stdin, stdout and stderr are a
pseudo-terminal; this test holds the other end. The stand-in ``hermes`` refuses to go on unless
its own three descriptors are that terminal, asks a question on it, and records what it read.
If the wizard piped, captured or closed any of them, the stand-in would not see a terminal or
would read nothing, and this fails. No Hermes and no operator profile is involved.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
HERMES = """#!{python}
import os, pathlib, sys
argv = sys.argv[1:]
rest = argv[2:] if argv[0] == "-p" else argv
record = pathlib.Path({record!r})
ttys = [os.isatty(fd) for fd in (0, 1, 2)]
same = len({{os.ttyname(fd) for fd in (0, 1, 2)}}) == 1 if all(ttys) else False
if rest[0] == "profile":
    made = pathlib.Path(os.environ["HERMES_HOME"]) / "profiles" / rest[2]
    made.mkdir(parents=True, exist_ok=True)
    (made / "config.yaml").write_text("model: {{}}\\n")
    answer = ""
else:
    sys.stdout.write("pick a model> ")
    sys.stdout.flush()
    answer = sys.stdin.readline().strip()
    sys.stderr.write("picked " + answer + "\\n")
with record.open("a") as out:
    out.write(repr((argv, ttys, same, answer)) + "\\n")
sys.exit(0 if all(ttys) and same else 7)
"""
WIZARD = """
import sys
sys.path.insert(0, {root!r})
from diaktoros.cli import start_profile
{wrap}
print("RESULT", start_profile.set_up("rev"), flush=True)
"""


class Terminal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.record = self.root / "record"
        self.hermes = self.root / "hermes"
        self.hermes.write_text(HERMES.format(python=sys.executable, record=str(self.record)))
        self.hermes.chmod(0o755)
        (self.root / "home").mkdir()

    def wizard(self, wrap: str = ""):
        """Start the hand-off on a new pseudo-terminal: ``(process, our end of it)``."""
        ours, theirs = pty.openpty()
        env = {**os.environ, "HERMES_HOME": str(self.root / "home"),
               "DIAKTOROS_HERMES": str(self.hermes)}
        process = subprocess.Popen(
            [sys.executable, "-c", WIZARD.format(root=str(ROOT), wrap=wrap)],
            stdin=theirs, stdout=theirs, stderr=theirs, env=env, start_new_session=True)
        os.close(theirs)
        self.addCleanup(os.close, ours)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process, ours

    def read_until(self, fd: int, wanted: str, seen: str = "") -> str:
        deadline = time.monotonic() + 60
        while wanted not in seen:
            if time.monotonic() > deadline or not select.select([fd], [], [], 1)[0]:
                if time.monotonic() > deadline:
                    self.fail(f"never saw {wanted!r} in:\n{seen}")
                continue
            try:
                seen += os.read(fd, 4096).decode("utf-8", "replace")
            except OSError:                       # the other end closed
                self.assertIn(wanted, seen)
        return seen

    def test_hermes_reads_and_writes_the_persons_terminal(self):
        process, ours = self.wizard()
        seen = self.read_until(ours, "Run that now? [Y/n]: ")
        os.write(ours, b"y\n")
        seen = self.read_until(ours, "pick a model> ", seen)
        self.assertIn("$ hermes -p rev model", seen, "the command is shown before it runs")
        os.write(ours, b"vendor/the-model\n")
        seen = self.read_until(ours, "RESULT True", seen)
        self.assertIn("picked vendor/the-model", seen, "its stderr is the terminal too")
        self.assertEqual(process.wait(timeout=60), 0)
        self.assertEqual([eval(line) for line in self.record.read_text().splitlines()], [
            (["-p", "default", "profile", "create", "rev"], [True, True, True], True, ""),
            (["-p", "rev", "model"], [True, True, True], True, "vendor/the-model")])

    def test_a_hand_off_that_keeps_the_terminal_from_hermes_fails_this_test(self):
        # The check on the check: with the child's stdin taken away and its output captured,
        # as a wrapper that "runs" the command without handing it over would, Hermes's stand-in
        # sees no terminal and the hand-off is reported as failed.
        wrap = """
import subprocess
real = subprocess.run
def captured(argv, **kw):
    return real(argv, stdin=subprocess.DEVNULL, capture_output=True, **kw)
start_profile.subprocess.run = captured
"""
        process, ours = self.wizard(wrap)
        seen = self.read_until(ours, "Run that now? [Y/n]: ")
        os.write(ours, b"y\n")
        seen = self.read_until(ours, "RESULT False", seen)
        self.assertIn("`hermes -p default profile create rev` exited with status 7.", seen)
        self.assertNotIn("pick a model> ", seen)


if __name__ == "__main__":
    unittest.main()
