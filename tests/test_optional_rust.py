"""The runtime file's ``rust`` is optional on Linux: a host with no Rust toolchain still runs turns.

None recorded (absent or ``""``) mounts nothing at ``/opt/rust`` and leaves it off a seat's PATH;
a Rust head is then reviewed by reading, and the seat is told why. A recorded path that does not
hold ``bin/cargo`` still fails everywhere, so a typo is never a silent "no Rust". The native macOS
backend still mounts a toolchain on every turn, so it keeps the requirement.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import contained, deps, doctor, onboarding, runtime_detect, selftest  # noqa: E402


class Layout(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        source = self.root / "hermes-agent"
        (source / ".git").mkdir(parents=True)
        (source / "run_agent.py").write_text("")
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        for name in ("python", "hermes"):
            (venv / "bin" / name).write_text("")
        self.rust = self.root / "toolchain"
        (self.rust / "bin").mkdir(parents=True)
        (self.rust / "bin" / "cargo").write_text("")
        self.required = {"source": str(source), "venv": str(venv), "runtime": "/usr"}

    def runtime_file(self, **extra) -> Path:
        path = self.root / "runtime.json"
        path.write_text(json.dumps({**self.required, **extra}))
        path.chmod(0o600)
        return path


class Sandbox(Layout):
    def command(self, rust):
        dirs = {}
        for name in ("code", "home", "checkout"):
            (self.root / name).mkdir(exist_ok=True)
            dirs[name] = self.root / name
        query = self.root / "query"
        query.write_text("q\n")
        return contained.command(**dirs, venv=Path(self.required["venv"]), runtime=Path("/usr"),
                                 rust=rust, query=query, entry=["/bin/true"],
                                 checkout_writable=False)

    def path_of(self, argv) -> str:
        return next(v for f, k, v in zip(argv, argv[1:], argv[2:], strict=False)
                    if (f, k) == ("--setenv", "PATH"))

    def test_no_toolchain_mounts_nothing_and_stays_off_path(self):
        argv = self.command(None)
        self.assertNotIn(contained.RUST_MOUNT, argv)
        self.assertEqual(self.path_of(argv), "/opt/venv/bin:/usr/bin:/bin")

    def test_a_recorded_toolchain_is_mounted_read_only_and_on_path(self):
        argv = self.command(self.rust)
        binds = list(zip(argv, argv[1:], argv[2:], strict=False))
        self.assertIn(("--ro-bind", str(self.rust), contained.RUST_MOUNT), binds)
        self.assertEqual(self.path_of(argv), "/opt/venv/bin:/opt/rust/bin:/usr/bin:/bin")

    def test_a_recorded_toolchain_that_is_gone_still_refuses_to_start(self):
        with self.assertRaises(FileNotFoundError):
            self.command(self.root / "moved")


class Paths(Layout):
    def test_turn_paths_carry_none_for_absent_or_empty(self):
        for extra in ({}, {"rust": ""}):
            with self.subTest(extra=extra):
                self.assertIsNone(runtime_detect.turn_paths({**self.required, **extra})["rust"])
        paths = runtime_detect.turn_paths({**self.required, "rust": str(self.rust)})
        self.assertEqual(paths["rust"], self.rust)

    def test_problems_names_a_broken_toolchain_but_not_a_missing_one(self):
        with mock.patch("sys.platform", "linux"):
            self.assertEqual(runtime_detect.problems(dict(self.required)), {})
            self.assertEqual(runtime_detect.problems({**self.required, "rust": ""}), {})
            broken = runtime_detect.problems({**self.required, "rust": str(self.root / "moved")})
        self.assertIn("bin/cargo does not exist", broken["rust"])

    def test_the_native_backend_still_requires_one(self):
        with mock.patch.object(runtime_detect, "rust_required", return_value=True), \
                mock.patch.object(runtime_detect, "native_problems", return_value={}):
            self.assertEqual(runtime_detect.problems(dict(self.required)).get("rust"), "not set")


class NativeRuntimeFile(Layout):
    """#2845: on macOS the native backend mounts a toolchain on every turn. A runtime file
    without one parsed anyway (only setup, doctor and selftest checked), so the turn was counted
    against the daily cap and then died on ``Path(None)``. It is refused where the file is
    read, which every path goes through, the worker's included."""

    def test_a_file_without_rust_is_refused_at_load_on_macos(self):
        from diaktoros import seat_model
        with mock.patch("sys.platform", "darwin"):
            self.assertTrue(seat_model.rust_required() and runtime_detect.rust_required())
            for extra in ({}, {"rust": ""}):
                with self.subTest(extra=extra):
                    with self.assertRaises(ValueError) as refused:
                        seat_model.parse_runtime({**self.required, **extra})
                    self.assertIn("missing rust", str(refused.exception))
                    self.assertIn("hermes dk setup --rust PATH", str(refused.exception))
                    with self.assertRaises(ValueError):
                        seat_model.load_runtime(self.runtime_file(**extra))
            seat_model.parse_runtime({**self.required, "rust": str(self.rust)})

    def test_the_same_file_still_loads_on_linux(self):
        from diaktoros import seat_model
        with mock.patch("sys.platform", "linux"):
            self.assertFalse(seat_model.rust_required())
            for extra in ({}, {"rust": ""}):
                seat_model.parse_runtime({**self.required, **extra})
                seat_model.load_runtime(self.runtime_file(**extra))


class Prefetch(Layout):
    def test_a_rust_head_with_no_toolchain_is_unavailable_and_the_seat_is_told(self):
        checkout = self.root / "head"
        checkout.mkdir()
        (checkout / "Cargo.toml").write_text('[package]\nname = "x"\nversion = "0.1.0"\n')
        (checkout / "Cargo.lock").write_text("version = 3\n")
        results = deps.prepare(checkout, self.root / "cache", None)
        self.assertEqual([(r.ecosystem, r.status, r.reason) for r in results],
                         [("rust", deps.common.UNAVAILABLE, deps.rust.NO_TOOLCHAIN)])
        note = deps.seat_note(results, "reviewer")
        self.assertIn("records no Rust toolchain", note)
        self.assertIn("run `cargo --version`", note)
        self.assertIn("not by itself a reason to request changes", note)

    def test_a_head_that_is_not_rust_needs_no_toolchain(self):
        checkout = self.root / "head"
        checkout.mkdir()
        (checkout / "pyproject.toml").write_text("")
        self.assertEqual(deps.prepare(checkout, self.root / "cache", None), [])


class Checks(Layout):
    def selftest_rust(self, **extra):
        report = selftest.Report(out=io.StringIO())
        with mock.patch("sys.platform", "linux"), \
                mock.patch.object(selftest, "_check_node_runtime"):
            settings = selftest.check_runtime(report, self.runtime_file(**extra))
        rows = [r for r in report.results if r[1] == "runtime:rust"]
        self.assertEqual(len(rows), 1, report.results)
        return settings, rows[0][2], rows[0][3]

    def test_selftest_warns_and_stays_usable_with_none(self):
        for extra in ({}, {"rust": ""}):
            with self.subTest(extra=extra):
                settings, state, detail = self.selftest_rust(**extra)
                self.assertIsNotNone(settings, "a turn can start without a toolchain")
                self.assertEqual(state, selftest.WARN)
                self.assertIn("optional", detail)

    def test_selftest_passes_a_real_one_and_fails_a_broken_one(self):
        settings, state, _ = self.selftest_rust(rust=str(self.rust))
        self.assertEqual((settings is not None, state), (True, selftest.PASS))
        settings, state, detail = self.selftest_rust(rust=str(self.root / "moved"))
        self.assertEqual((settings, state), (None, selftest.FAIL))
        self.assertIn("bin/cargo does not exist", detail)

    def test_doctor_skips_none_and_still_fails_a_broken_one(self):
        def rust_check(**extra):
            runtime = self.runtime_file(**extra)
            with mock.patch("sys.platform", "linux"), \
                    mock.patch.object(doctor.config, "host_path", return_value=runtime), \
                    mock.patch.object(doctor, "check_node",
                                      return_value=doctor.Check("runtime:node", doctor.SKIPPED, "", "")), \
                    mock.patch.object(runtime_detect, "source_head_problem", return_value=""):
                return {c.name: c for c in doctor.check_runtime_paths({})}["runtime:rust"]
        for extra in ({}, {"rust": ""}):
            with self.subTest(extra=extra):
                self.assertEqual(rust_check(**extra).status, doctor.SKIPPED)
        self.assertEqual(rust_check(rust=str(self.rust)).status, doctor.VERIFIED)
        self.assertEqual(rust_check(rust=str(self.root / "moved")).status, doctor.ABSENT)

    def test_onboarding_passes_the_loop_stage_without_it_and_fails_a_broken_one(self):
        required = {name: "pass" for name in onboarding.REQUIRED_CHECKS["loop"]}
        self.assertNotIn("runtime:rust", required)
        for outcome, expected in (("warn", onboarding.PASSED), ("fail", onboarding.FAILED)):
            with self.subTest(outcome=outcome):
                self.assertEqual(onboarding.stage_status(
                    "loop", onboarding.PASSED, {**required, "runtime:rust": outcome}), expected)


class SelftestBuild(Layout):
    """#2836 review, F3: ``selftest.check_build`` itself, on a staged Rust head, with no recorded
    toolchain: by its own entry point, not through its helpers."""

    def build(self, tools):
        """``check_build`` on a staged Rust head with nothing recorded. ``deps.seat_tools`` (the
        probe in the seat's sandbox, tested in ``test_deps``) answers ``tools``; the build that
        follows is a faked sandbox run that succeeds. Returns the report's rows, how the probe
        was asked, and the build launches."""
        loop = {"id": "w", "repo": "acme/w", "state_dir": str(self.root / "state")}
        pr = {"number": 7, "head": {"sha": "a" * 40, "ref": "topic"}}

        def stage(_loop, **kw):
            head = kw["sandbox_root"]
            head.mkdir(parents=True)
            (head / "Cargo.toml").write_text('[package]\nname = "x"\nversion = "0.1.0"\n')
            (head / "Cargo.lock").write_text('version = 4\n[[package]]\nname = "x"\nversion = "0.1.0"\n')
            return head
        builds = []

        def run(**kw):
            self.assertIn("cargo metadata", kw["entry"][-1])
            builds.append(kw)
            return mock.Mock(returncode=0, stderr="", stdout="")
        report = selftest.Report(out=io.StringIO())
        with mock.patch.object(selftest.config, "state_dir", return_value=self.root / "state"), \
                mock.patch("diaktoros.trusted_fetch.stage", side_effect=stage), \
                mock.patch.object(deps, "seat_tools", return_value=tools) as asked, \
                mock.patch.object(contained, "run", side_effect=run):
            selftest.check_build(report, loop, dict(self.required), pr)
        return {r[1]: (r[2], r[3]) for r in report.results}, asked, builds

    def pair(self, root: Path) -> "deps.rust.Tools":
        return deps.rust.Tools(root / "bin" / "cargo", root / "bin" / "rustc")

    def test_the_sandbox_is_asked_with_the_mounts_the_build_will_have(self):
        _, asked, _ = self.build(None)
        asked.assert_called_once_with(Path(self.required["venv"]),
                                      Path(self.required["runtime"]), None, None, rust=None)

    def test_a_sandbox_with_no_cargo_that_runs_warns_and_tries_no_build(self):
        # None: no pair runs. And, with nothing recorded, the same for a question that got no
        # answer or named a pair the host could not identify (#2855 review, F6): the selftest
        # says no toolchain is recorded, never that one is, and starts no build.
        for answer in (None, deps.rust.NO_ANSWER, deps.rust.UNCONFIRMED):
            with self.subTest(answer=answer):
                rows, _, builds = self.build(answer)
                self.assertEqual(rows["build:rust:fetch"][0], selftest.WARN)
                self.assertIn("records no Rust toolchain", rows["build:rust:fetch"][1])
                self.assertNotIn("records a Rust toolchain", rows["build:rust:fetch"][1])
                self.assertNotIn("build:rust", rows)
                self.assertEqual(builds, [], "no build is started that cannot run")

    def test_the_question_and_the_build_have_every_runtime_a_turn_mounts(self):
        # #2855 review, F3: a turn's PATH has the recorded Node and Go on it, and either can
        # hold the cargo a seat runs. The selftest asked and built with neither, so it could
        # warn of no cargo, or pass with the system's, while a turn ran Node's.
        from diaktoros import runtime_detect
        node, go = self.root / "node", self.root / "go"
        with mock.patch.object(runtime_detect, "recorded_node", return_value=node), \
                mock.patch.object(runtime_detect, "recorded_go", return_value=go):
            rows, asked, (launch,) = self.build(self.pair(node))
        asked.assert_called_once_with(Path(self.required["venv"]),
                                      Path(self.required["runtime"]), node, go, rust=None)
        self.assertEqual((launch["node"], launch["go"], launch["rust"]), (node, go, None),
                         "the build runs in the mounts the question was asked in")
        self.assertEqual(rows["build:rust"][0], selftest.PASS, rows)

    def test_a_toolchain_the_seat_already_runs_is_built_with_nothing_mounted(self):
        """#2836 review, round 2: cargo and rustc the sandbox finds on its own (the Hermes venv,
        /usr). The build is tried, not skipped, and nothing is mounted at /opt/rust for it."""
        rows, _, (launch,) = self.build(self.pair(Path(self.required["venv"])))
        self.assertEqual(rows["build:rust:fetch"][0], selftest.PASS, rows)
        self.assertEqual(rows["build:rust"][0], selftest.PASS, rows)
        self.assertIsNone(launch["rust"])
        self.assertEqual(launch["venv"], Path(self.required["venv"]))


if __name__ == "__main__":
    unittest.main()
