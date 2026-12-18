"""Workflow mistakes fail CI (#2690): the ``lint`` job runs a pinned, checksum-verified
actionlint over every workflow, with shellcheck on.

Two halves, as in ``test_lint_job``. The workflow is read as text: the job installs the pinned
release, checks its SHA-256, and runs actionlint with shellcheck required. The execution half
takes the ``actionlint`` step's own ``run:`` block and runs it on a scratch tree: a clean workflow
passes, and an undefined ``needs:`` job, a bad expression and an unquoted shell variable each fail
it, and the repository's own workflows pass it (so CI's per-test results cite the scan).
Without actionlint or shellcheck it skips, except under ``DIAKTOROS_REQUIRE_ACTIONLINT=1``
(CI's lint job), where a missing tool fails it.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import textwrap
import unittest

from test_lint_job import lint_job

INNER = "DIAKTOROS_ACTIONLINT_STEP_INNER"

REQUIRED = os.environ.get("DIAKTOROS_REQUIRE_ACTIONLINT") == "1"


def step_run(name: str) -> str:
    """The ``run:`` of the lint job's step called ``name``: its block, dedented, or its one line."""
    lines = lint_job().split("\n")
    start = next(i for i, line in enumerate(lines) if re.match(rf"\s*- name: {name}$", line))
    out, block = [], None
    for line in lines[start + 1:]:
        if re.match(r"\s*- ", line):
            break
        if block is not None:
            out.append(line)
        elif re.match(r"\s*run: \|$", line):
            block = True
        elif one := re.match(r"\s*run: (\S.*)$", line):
            return one.group(1).strip() + "\n"
    return textwrap.dedent("\n".join(out)).strip() + "\n"


class ActionlintJob(unittest.TestCase):
    def test_the_job_installs_a_pinned_release_and_checks_its_checksum(self):
        install = step_run("Install actionlint")
        lint = lint_job()
        self.assertRegex(lint, r'ACTIONLINT_VERSION:\s*"\d+\.\d+\.\d+"')
        self.assertRegex(lint, r'ACTIONLINT_SHA256:\s*"[0-9a-f]{64}"')
        self.assertIn("releases/download/v${ACTIONLINT_VERSION}/", install)
        self.assertIn('| sha256sum -c -', install)
        # The checksum is checked before the archive is opened.
        self.assertLess(install.index("sha256sum -c"), install.index("tar -xzf"))

    def test_actionlint_runs_over_every_workflow_with_shellcheck_required(self):
        run = step_run("actionlint")
        self.assertEqual(run, 'shellcheck_bin="$(command -v shellcheck)"\n'
                              'actionlint -color -shellcheck "$shellcheck_bin"\n')

    def test_ci_runs_the_execution_check_with_actionlint_required(self):
        lint = lint_job()
        self.assertRegex(lint, r'DIAKTOROS_REQUIRE_ACTIONLINT:\s*"1"')
        self.assertRegex(lint, r"python -m unittest discover -v -s tests -p test_actionlint_job\.py")

    def test_the_execution_step_command_runs_as_written(self):
        # #2690: `unittest -v discover -s …` is a usage error (exit 2), which a string match on
        # the command never noticed. Run the step's own command; inside that run this test
        # returns at once, so it does not run itself again.
        if os.environ.get(INNER):
            return
        command = step_run("actionlint rules execute as configured").strip()
        env = {k: v for k, v in os.environ.items() if k != "DIAKTOROS_REQUIRE_ACTIONLINT"}
        root = pathlib.Path(__file__).resolve().parents[1]
        done = subprocess.run(["bash", "-e", "-c", command], cwd=root, capture_output=True,
                              text=True, timeout=300, env={**env, INNER: "1"})
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        self.assertRegex(done.stderr, r"Ran [1-9]\d* tests?")


CLEAN = """\
on: push
jobs:
  a:
    runs-on: ubuntu-24.04
    steps:
      - run: echo "$GITHUB_SHA"
  b:
    needs: a
    runs-on: ubuntu-24.04
    steps:
      - run: echo finished   # not "echo done": shellcheck reads "done" as a keyword (SC1010)
"""
MISTAKES = {
    "undefined needs": CLEAN.replace("needs: a", "needs: missing"),
    "bad expression": CLEAN.replace("echo finished", "echo ${{ github.no_such_thing( }}"),
    "unquoted variable (shellcheck)": CLEAN.replace('echo "$GITHUB_SHA"', "ls $GITHUB_SHA"),
}


class ActionlintRuns(unittest.TestCase):
    """The ``actionlint`` step's command, executed: what CI enforces is what this sees."""

    def setUp(self):
        missing = [tool for tool in ("actionlint", "shellcheck", "bash") if not shutil.which(tool)]
        if missing:
            if REQUIRED:
                self.fail(f"DIAKTOROS_REQUIRE_ACTIONLINT=1 but {missing} not on PATH")
            self.skipTest(f"{missing} not installed (CI's lint job runs this with them)")
        self.tree = pathlib.Path(tempfile.mkdtemp(prefix="actionlint-"))
        self.addCleanup(shutil.rmtree, self.tree)
        (self.tree / ".github" / "workflows").mkdir(parents=True)
        (self.tree / ".git").mkdir()          # actionlint finds the project by its .git

    def check(self, workflow: str) -> subprocess.CompletedProcess:
        (self.tree / ".github" / "workflows" / "w.yml").write_text(workflow)
        return subprocess.run(["bash", "-e", "-c", step_run("actionlint")], cwd=self.tree,
                              capture_output=True, text=True, timeout=120, check=False)

    def test_a_clean_workflow_passes(self):
        done = self.check(CLEAN)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_each_known_mistake_fails_the_step(self):
        for name, workflow in MISTAKES.items():
            with self.subTest(name):
                done = self.check(workflow)
                # 1 is "findings"; 2 and 3 are a bad command line and a fatal error, which
                # would pass a mere "non-zero" without checking anything.
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_the_repository_workflows_pass_the_step(self):
        # The repository-wide scan, as a named test: CI's per-test results show it ran (with
        # shellcheck) and found nothing, which the step's exit status alone does not cite.
        root = pathlib.Path(__file__).resolve().parents[1]
        workflows = sorted((root / ".github" / "workflows").glob("*.y*ml"))
        self.assertTrue(workflows)
        for workflow in workflows:
            shutil.copy(workflow, self.tree / ".github" / "workflows" / workflow.name)
        done = subprocess.run(["bash", "-e", "-c", step_run("actionlint")], cwd=self.tree,
                              capture_output=True, text=True, timeout=300, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
