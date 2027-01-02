"""Every CI job has a time limit (2026-10-27: a hung unit shard on #1407 ran past 30 minutes,
toward GitHub's 6-hour default, because the `unit` job had none), in every workflow, not only
ci.yml (#1447). Read as text: the tests are stdlib-only, so no YAML parser; a workflow outside
the block subset the reader walks fails closed (#2752)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import pathlib
import re
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
# The guard lives in tools/workflow_jobs.py, outside tests/, so the host's base-failure proof sees
# a change to it (review of #2700, F2), as test_run_supervisor_modules does for its shadow rules.
sys.path.insert(0, str(ROOT / "tools"))
import workflow_jobs  # noqa: E402

jobs, missing = workflow_jobs.jobs, workflow_jobs.missing


def unreadable(text: str):
    """``tools/workflow_subset.py``'s check, imported when a test runs, so a tree without it
    fails the tests that need it rather than the whole module."""
    import workflow_subset
    return workflow_subset.unreadable(text)


class Timeouts(unittest.TestCase):
    def test_every_job_has_a_time_limit(self):
        text = WORKFLOW.read_text()
        self.assertGreaterEqual(len(jobs(text)), 6, sorted(jobs(text)))
        self.assertEqual(missing(text), [], "jobs without timeout-minutes")

    def test_the_unit_job_has_room_for_a_slow_runner_and_for_two_passes(self):
        # #3616: a pass takes 14 to 19 minutes, and one that had 20 was stopped on a slow runner
        # with its tests still passing. A scheduled run does both passes in the one job.
        lines = jobs(WORKFLOW.read_text())["unit"]
        (whole,) = [int(line.split(":")[1]) for line in lines if line.startswith("    timeout-minutes:")]
        steps = "\n".join(lines).split("\n      - ")[1:]
        passes = [step for step in steps if "run: python tests/shard.py" in step]
        limits = [int(line.split(":")[1]) for step in passes for line in step.splitlines()
                  if line.startswith("        timeout-minutes:")]
        self.assertEqual((len(passes), len(limits)), (2, 2))
        self.assertTrue(all(30 <= limit <= 60 for limit in limits), limits)
        self.assertGreaterEqual(whole, sum(limits) + 5)          # and the checkout and the installs

    def test_the_vertical_tests_have_room_and_start_a_compiled_hermes(self):
        # #4112: 10 to 14 minutes of a 15-minute limit, and stopped on a slow runner with its tests
        # still passing. Half of that was Hermes, compiled again at each of hundreds of starts.
        text = "\n".join(jobs(WORKFLOW.read_text())["verticals"])
        self.assertGreaterEqual(int(re.search(r"(?m)^    timeout-minutes: (\d+)$", text)[1]), 25)
        steps = text.split("\n      - ")[1:]
        (compiled,) = [n for n, step in enumerate(steps) if "-m compileall" in step]
        (ran,) = [n for n, step in enumerate(steps) if "leakguard.py -v ${{ matrix.modules }}" in step]
        self.assertLess(compiled, ran)
        self.assertIn('"$HERMES_AGENT_SOURCE/venv/bin/python"', steps[compiled], "for its version")
        self.assertNotIn("if:", steps[compiled], "both parts start Hermes")
        # #4125: compileall exits 0 for a path that is not there.
        self.assertEqual(steps[compiled].split()[-1], '"$HERMES_AGENT_SOURCE"', "all of it")

    def test_every_workflow_job_has_a_time_limit(self):
        # #1447: deploy-site.yml and prune-runs.yml had jobs with no limit, and only ci.yml was read.
        workflows = sorted(WORKFLOW.parent.glob("*.y*ml"))
        self.assertGreater(len(workflows), 1, workflows)
        self.assertEqual(workflow_jobs.problems(workflows), [])

    def test_the_guard_never_passes_a_workflow_it_cannot_read(self):
        # Reviews of #2700: a commented `jobs:` heading (F1) and an indented root mapping (F3) hid
        # an unbounded job from the guard, as would flow style or a quoted or anchored key. Each is
        # written beside copies of the real workflows and run through the guard itself.
        unbounded = {
            "commented.yml": "on: push\njobs: # every job below\n  runaway:\n    runs-on: x\n",
            "indented.yml": " on: push\n jobs:\n   runaway:\n     runs-on: x\n",
            "flow.yml": "on: push\njobs: {runaway: {runs-on: x}}\n",
            "quoted.yml": 'on: push\n"jobs":\n  runaway:\n    runs-on: x\n',
            "anchored.yml": "on: push\njobs: &all\n  runaway:\n    runs-on: x\n",
            # F4: a quoted '#' before runs-on in flow style; a first-'#' cut hid the whole job.
            "flow_hash.yml": ('on: push\njobs: {runaway: {name: "build #1", runs-on: x, '
                              'steps: [{run: echo hi}]}}\n'),
            # #2752: a parser reads "runs-on" as runs-on, and the cross-check counted only
            # the spellings it knew. The structure fails closed instead, however the key is spelled.
            "escaped.yml": ('on: push\njobs: {runaway: {"runs\\u002don": ubuntu-latest, '
                            'steps: [{run: echo hi}]}}\n'),
            "escaped_deep.yml": 'on: push\njobs:\n    runaway:\n      "runs\\u002don": x\n',
            "escaped_shallow.yml": ('on: push\njobs:\n  runaway:\n   "runs\\u002don": x\n   env:\n'
                                    '    timeout-minutes: 5\n'),   # env's, read as the job's
            # A scalar or flow mapping that runs on: its next line passes for the job's limit.
            "continued.yml": ('on: push\njobs:\n  runaway:\n    runs-on: x\n    name: "a\n'
                              '    timeout-minutes: 5\n    b"\n'),
            "flow_continued.yml": ('on: push\njobs:\n  runaway:\n    runs-on: x\n    env: {A: 1,\n'
                                   '    timeout-minutes: 5\n    }\n'),
            "twice.yml": ("on: push\njobs:\n  runaway:\n    runs-on: x\n    timeout-minutes: 5\n"
                          "    'timeout-minutes':\n"),       # a parser keeps the last, a null
        }
        bounded = "on: push\njobs: # every job below\n  fine:\n    runs-on: x\n    timeout-minutes: 5\n"
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            folder = pathlib.Path(temp)
            for path in WORKFLOW.parent.glob("*.y*ml"):
                shutil.copy(path, folder / path.name)
            (folder / "bounded.yml").write_text(bounded)
            self.assertEqual(workflow_jobs.problems(folder.glob("*.yml")), [], "the control passes")
            for name, text in unbounded.items():
                with self.subTest(workflow=name):
                    (folder / name).write_text(text)
                    found = workflow_jobs.problems(folder.glob("*.yml"))
                    (folder / name).unlink()
                    self.assertTrue(any(line.startswith(f"{name}:") for line in found), found)

    def test_a_comment_naming_runs_on_fails_closed(self):
        # The cost of counting raw text (F4): a comment that mentions the key is an unreadable
        # workflow until reworded, a false red, never a false green.
        text = ("on: push\njobs:\n  fine:\n    runs-on: x  # runs-on: y was the old runner\n"
                "    timeout-minutes: 5\n")
        self.assertEqual(missing(text), [])
        self.assertTrue(workflow_jobs.unvouched(text))

    def test_a_job_the_check_must_not_miss(self):
        # #1415 review F1: a header with an inline comment is a job too, never part of the one
        # before it; and a step's own timeout-minutes is not the job's.
        text = ("on: push\njobs:\n  guarded:\n    runs-on: x\n    timeout-minutes: 5\n"
                "  runaway: # added later\n    runs-on: x\n"
                "  stepped:\n    runs-on: x\n    steps:\n      - run: y\n        timeout-minutes: 3\n"
                "  quoted:   \n    runs-on: x\n    timeout-minutes: 9  # generous\n")
        self.assertEqual(sorted(jobs(text)), ["guarded", "quoted", "runaway", "stepped"])
        self.assertEqual(missing(text), ["runaway", "stepped"])


class Subset(unittest.TestCase):
    # #2752: the block subset the reader walks (tools/workflow_subset.py), rule by rule. Each
    # form below is YAML a parser may read another way; each is reported, never passed.
    JOB = "on: push\njobs:\n  ok:\n    runs-on: x\n    timeout-minutes: 5\n"

    def test_every_form_outside_the_subset_is_named(self):
        JOB = self.JOB
        cases = {
            "\ufeff" + JOB: "a character", JOB.replace("5\n", "5\x85  b:\x85"): "a character",
            "---\n" + JOB: "line 1: a top-level key",
            JOB.replace("jobs:", "jobs :"): "block mapping",
            JOB + "jobs:\n  b:\n": "not unique", JOB.replace("    runs", "  \t  runs"): "a tab",
            JOB + "    steps: [a,\n      b]\n": "a flow sequence that runs on",
            JOB + "    env: {A: 1}\n": "a flow mapping", JOB + "    env: &e\n": "an anchor",
            JOB + "    !!str env: x\n": "a tag", JOB + "    env: *e\n": "an alias",
            JOB + "    ? env\n    : x\n": "a complex key", JOB + "    'env': 'a\n": "runs on",
            JOB + '    "en\\x76": x\n': "an escaped key", JOB + "    [a]: x\n": "a flow key",
            JOB + "    steps:\n      - run: |2\n          x\n": "a block scalar header",
            JOB + "    name: a: b\n": "more than one node", JOB + "  ok:\n": "job ok twice",
            JOB + "    timeout-minutes: 9\n": "timeout-minutes twice",
            JOB.replace("  ok:", " ok:"): "indented 1", JOB.replace("  ", "    "): "indented 4",
            JOB.replace("    ", "   "): "indented 3", JOB.replace("    ", "      "): "indented 6",
            "on: push\njobs:\n": "no job",
        }
        for text, reason in cases.items():
            with self.subTest(text=text):
                self.assertIn(reason, unreadable(text) or "")

    def test_the_subset_reads_what_the_real_workflows_write(self):
        # Controls: CRLF, comments, a one-line flow sequence, a quoted job id, and a block
        # scalar whose text holds what would be refused as structure.
        script = ('    steps:\n      - run: |\n          echo {a: "runs\\u002don"} &x *y\n'
                  "          [unclosed, 'quote\n        # a comment\n      - run: >-\n"
                  "          b\n")
        for text in (self.JOB, self.JOB.replace("\n", "\r\n"), self.JOB + script,
                     self.JOB.replace("ok:", '"ok":   # c') + '    needs: ["a", b]  # c\n',
                     "# c\n" + self.JOB + "# end\n"):
            with self.subTest(text=text):
                self.assertIsNone(unreadable(text))
        for path in WORKFLOW.parent.glob("*.y*ml"):
            with self.subTest(workflow=path.name):
                self.assertIsNone(unreadable(path.read_text()))


class RealWorkflow(unittest.TestCase):
    def test_a_quoted_or_unrecognised_job_is_never_missed(self):
        # #1415 review F3: a quoted job key is a job; anything else at job level fails closed.
        base = WORKFLOW.read_text().rstrip("\n")
        for added, name in (('  "runaway":\n    runs-on: x\n', "runaway"),
                            ("  'runaway': # later\n    runs-on: x\n", "runaway"),
                            ("  ? runaway\n  : runs-on: x\n", "(unrecognised: ? runaway)")):
            with self.subTest(added=added):
                self.assertIn(name, missing(base + "\n" + added))
        bounded = base + '\n  "quoted":\n    runs-on: x\n    timeout-minutes: 5\n'
        self.assertEqual(missing(bounded), [])

    def test_a_job_added_after_a_comment_is_still_checked(self):
        # #1415 review F2: an unindented comment inside ``jobs:`` is not a top-level key.
        text = WORKFLOW.read_text().rstrip("\n") + ("\n# added job below\n  runaway:\n"
                                                    "    runs-on: ubuntu-24.04\n")
        self.assertEqual(missing(text), ["runaway"])
        self.assertEqual(missing(WORKFLOW.read_text()), [])


if __name__ == "__main__":
    unittest.main()
