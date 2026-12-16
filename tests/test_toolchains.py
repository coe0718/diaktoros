"""The toolchain registry (``diaktoros/toolchains.py``): a runtime is a table entry, the runtime
file says what the host has, and a loop needs what its repository's root names.

A runtime the repository needs and the host does not record fails that loop's ``doctor``, unless
the loop waives it. ``go`` is the first runtime added through the table: optional in the runtime
file, mounted read-only at ``/opt/go`` with an offline environment, and never mounted when none
is recorded.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import (config, contained, deps, doctor, runtime_detect,  # noqa: E402
                       seat_model, toolchains)
from diaktoros.doctor import toolchain_checks  # noqa: E402

LOOP = {"id": "widgets", "repo": "acme/widgets", "base": "main"}


def listing(*names, dirs=()):
    return ([{"name": name, "type": "file"} for name in names]
            + [{"name": name, "type": "dir"} for name in dirs])


class Registry(unittest.TestCase):
    def test_every_entry_names_its_key_a_marker_and_a_binary(self):
        for key, entry in toolchains.REGISTRY.items():
            with self.subTest(key=key):
                self.assertEqual(entry.key, key)
                self.assertTrue(entry.markers and entry.binary and entry.label)
        self.assertEqual(list(toolchains.REGISTRY), ["rust", "node", "go"])

    @mock.patch("diaktoros.seat_model.rust_required", new=lambda: False)   # Linux's rule
    def test_the_runtime_file_accepts_every_registry_key_as_optional(self):
        base = {key: "/x" for key in seat_model.HOST_KEYS}
        for key in toolchains.REGISTRY:
            with self.subTest(key=key):
                seat_model.parse_runtime({**base, key: ""})
                seat_model.parse_runtime({**base, key: "/opt/toolchain"})
                with self.assertRaises(ValueError):
                    seat_model.parse_runtime({**base, key: 1})

    def test_needed_reads_root_markers_only(self):
        self.assertEqual(toolchains.needed(["README.md", "pyproject.toml"]), [])
        self.assertEqual(toolchains.needed(["go.mod", "Cargo.toml", "package.json"]),
                         ["rust", "node", "go"])
        self.assertEqual(toolchains.needed(["Cargo.lock", "go.sum"]), [],
                         "a lockfile alone is not the manifest")

    def test_missing_is_needed_minus_recorded_minus_waived(self):
        needs = ["rust", "node", "go"]
        self.assertEqual(toolchains.missing(needs, {}, {}), needs)
        self.assertEqual(toolchains.missing(needs, {"rust": "/r", "go": ""}, {}), ["node", "go"])
        self.assertEqual(toolchains.missing(needs, {"rust": "/r"},
                                            {"toolchains_waived": ["go", "node"]}), [])


class RepoNeeds(unittest.TestCase):
    def needs(self, payload, error=""):
        with mock.patch("diaktoros.gh.fetch", return_value=(payload, error)) as fetch:
            result = toolchains.repo_needs({**LOOP, "base": "release/1.x"})
        return result, fetch.call_args.args[1]

    def test_the_base_branchs_root_is_read_with_the_ref_quoted(self):
        (needs, error), path = self.needs(listing("go.mod", "main.go", dirs=("Cargo.toml",)))
        self.assertEqual((needs, error), (["go"], ""), "a directory named like a marker is not one")
        self.assertEqual(path, "/repos/acme/widgets/contents/?ref=release%2F1.x")

    def test_a_symlinked_root_manifest_still_means_the_repository_uses_the_runtime(self):
        """#2850: GitHub reports a root ``go.mod`` that is a link as ``"type": "symlink"``. It
        was filtered out with directories, so the repository "needed nothing" and the check
        went green. A directory or a submodule of that name is still not a manifest."""
        def needs(*entries):
            payload = [{"name": name, "type": kind} for name, kind in entries]
            with mock.patch("diaktoros.gh.fetch", return_value=(payload, "")):
                return toolchains.repo_needs(dict(LOOP))
        self.assertEqual(needs(("go.mod", "symlink")), (["go"], ""))
        self.assertEqual(needs(("Cargo.toml", "symlink"), ("README.md", "file"),
                               ("package.json", "file")), (["rust", "node"], ""))
        for kind in ("dir", "submodule"):
            self.assertEqual(needs(("go.mod", kind), ("Cargo.toml", kind)), ([], ""), kind)
        with mock.patch("diaktoros.gh.fetch",
                        return_value=([{"name": "go.mod", "type": "symlink"}], "")):
            found = toolchain_checks.check_needs(dict(LOOP), {})
        self.assertEqual(found.status, doctor.MISMATCH, "no longer a false green")
        self.assertIn("needs Go", found.detail)

    def test_a_failed_or_odd_read_is_unknown_never_a_guess(self):
        """#2837 review, F6: a list with a malformed entry was read as an empty root, and
        ``doctor`` then verified "needs nothing". Every entry must be a named, typed item."""
        good = {"name": "go.mod", "type": "file"}
        for payload, error in ((None, "HTTP 404"), ({"name": "go.mod"}, ""),
                               ([None, {"unexpected": 1}], ""), ([good, None], ""),
                               ([good, {"name": "x"}], ""), ([good, {"type": "file"}], ""),
                               ([good, {"name": 7, "type": "file"}], ""),
                               ([good, {"name": "", "type": "file"}], ""),
                               ([good, {"name": "x", "type": None}], ""), ([[good]], "")):
            with self.subTest(payload=payload):
                (needs, why), _ = self.needs(payload, error)
                self.assertIsNone(needs)
                self.assertTrue(why)


class Waiver(unittest.TestCase):
    def test_check_waived_normalizes_and_refuses_unknown_names(self):
        self.assertEqual(toolchains.check_waived(None, "x"), [])
        self.assertEqual(toolchains.check_waived([" Go ", "rust", "go"], "x"), ["rust", "go"])
        for bad in ("go", [1], ["python"]):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                toolchains.check_waived(bad, "x")

    def test_set_waived_changes_only_what_differs_and_refuses_loudly(self):
        class Refused(Exception):
            pass

        def run(loop, **flags):
            args = SimpleNamespace(**{"waive_toolchain": None, "no_waived_toolchains": False,
                                      **flags})
            changes, out = {}, io.StringIO()
            with redirect_stdout(out):
                toolchains.set_waived(args, loop, changes, Refused)
            return changes
        self.assertEqual(run({}), {})
        self.assertEqual(run({}, waive_toolchain=["go"]), {"toolchains_waived": ["go"]})
        self.assertEqual(run({"toolchains_waived": ["go"]}, waive_toolchain=["go"]), {})
        self.assertEqual(run({"toolchains_waived": ["go"]}, no_waived_toolchains=True),
                         {"toolchains_waived": []})
        with self.assertRaises(Refused):
            run({}, waive_toolchain=["cobol"])


class Doctor(unittest.TestCase):
    def check(self, names, settings=None, loop=None, error="", offline=False):
        payload = None if names is None else listing(*names)
        with mock.patch("diaktoros.gh.fetch", return_value=(payload, error)):
            return toolchain_checks.check_needs({**LOOP, **(loop or {})}, settings or {}, offline)

    def test_a_needed_runtime_the_host_lacks_is_a_mismatch_naming_both_fixes(self):
        found = self.check(["go.mod", "Cargo.toml"], {"rust": "/r"})
        self.assertEqual(found.status, doctor.MISMATCH)
        self.assertIn("needs Go (go.mod", found.detail)
        self.assertNotIn("Rust", found.detail)
        self.assertIn("hermes dk setup --go PATH", found.fix)
        self.assertIn("`hermes dk set --loop widgets --waive-toolchain go`", found.fix)

    def test_the_suggested_waiver_keeps_existing_waivers_and_covers_every_missing_runtime(self):
        """#2847: ``--waive-toolchain`` replaces the list. A command naming only the newly
        missing runtime dropped the others, and one command per runtime undid each other.
        Applying the one suggested command must leave nothing missing."""
        from types import SimpleNamespace
        loop = {**LOOP, "toolchains_waived": ["rust"]}
        with mock.patch("diaktoros.gh.fetch",
                        return_value=(listing("Cargo.toml", "go.mod", "package.json"), "")):
            found = toolchain_checks.check_needs(loop, {})
        self.assertEqual(found.status, doctor.MISMATCH)
        self.assertIn("needs Node, Go", found.detail)
        command = ("hermes dk set --loop widgets --waive-toolchain rust "
                   "--waive-toolchain node --waive-toolchain go")
        self.assertIn(f"`{command}`", found.fix)
        self.assertEqual(found.fix.count("hermes dk set "), 1, "one command, not one per runtime")
        flags = command.split()[5:]
        changes = {}
        toolchains.set_waived(SimpleNamespace(waive_toolchain=flags[1::2],
                                              no_waived_toolchains=False), loop, changes, Exception)
        after = {**loop, **changes}
        self.assertEqual(after["toolchains_waived"], ["rust", "node", "go"])
        self.assertEqual(toolchains.missing(["rust", "node", "go"], {}, after), [])

    def test_recorded_or_waived_or_not_needed_is_verified(self):
        self.assertEqual(self.check(["go.mod"], {"go": "/g"}).status, doctor.VERIFIED)
        waived = self.check(["go.mod"], loop={"toolchains_waived": ["go", "node"]})
        self.assertEqual(waived.status, doctor.VERIFIED)
        self.assertIn("go (waived: reviewed by reading)", waived.detail)
        self.assertIn("waived but not needed: node", waived.detail)
        self.assertEqual(self.check(["setup.py"]).status, doctor.VERIFIED)

    def test_an_unread_root_or_offline_is_unknown(self):
        self.assertEqual(self.check(None, error="HTTP 403").status, doctor.UNKNOWN)
        with mock.patch("diaktoros.gh.fetch", return_value=([None, {"unexpected": 1}], "")):
            malformed = toolchain_checks.check_needs(dict(LOOP), {})
        self.assertEqual(malformed.status, doctor.UNKNOWN, "a malformed root is never verified")
        self.assertEqual(self.check(["go.mod"], offline=True).status, doctor.UNKNOWN)

    def test_doctor_says_when_a_recorded_rust_is_not_the_one_a_seat_runs(self):
        # #2841: ``runtime:rust:seat`` asks a seat's sandbox which cargo and rustc it runs.
        # The recorded pair is verified; another pair is a warning naming it; one the host
        # cannot identify, and no answer at all, are warnings that nothing is fetched; a
        # recorded toolchain that does not run in a seat is a mismatch. Never a pass or a skip
        # on an unanswered question (#2855 review, F1).
        from diaktoros import seat_rust
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            rust = Path(tmp).resolve() / "toolchain"
            (rust / "bin").mkdir(parents=True)
            for name in ("cargo", "rustc"):
                (rust / "bin" / name).write_text("#!/bin/sh\n")
            base = {key: "/x" for key in seat_model.HOST_KEYS}
            settings = {**base, "rust": str(rust), "node": ""}
            mine = seat_rust.Tools(rust / "bin" / "cargo", rust / "bin" / "rustc")
            venv = seat_rust.Tools(Path("/x/bin/cargo"), mine.rustc)
            with mock.patch.object(seat_rust, "seat_tools") as asked:
                for missing in (base, {**base, "rust": ""}, {**base, "rust": tmp}):
                    self.assertIsNone(toolchain_checks.check_rust_seat(missing),
                                      "nothing usable recorded: runtime:rust has that line")
                asked.assert_not_called()
                for answer, status, said in (
                        (mine, doctor.VERIFIED, "finds the recorded toolchain's cargo and rustc"),
                        (venv, doctor.UNKNOWN, "is shadowed: a seat runs cargo = /x/bin/cargo"),
                        (seat_rust.UNCONFIRMED, doctor.UNKNOWN, "the host fetches no crates"),
                        (seat_rust.NO_ANSWER, doctor.UNKNOWN, "did not answer"),
                        (None, doctor.MISMATCH, "does not run in a seat's sandbox")):
                    with self.subTest(status=status, said=said):
                        asked.return_value = answer
                        found = toolchain_checks.check_rust_seat(settings)
                        self.assertEqual((found.name, found.status),
                                         ("runtime:rust:seat", status))
                        self.assertIn(said, found.detail)
                        self.assertEqual(bool(found.fix), status != doctor.VERIFIED)
                        if answer in (seat_rust.NO_ANSWER, None):
                            self.assertIn("fetches no crates", found.detail)
                asked.assert_called_with(Path("/x"), Path("/x"), None, None, rust=rust)

    def test_runtime_go_is_verified_only_by_running_it_in_a_seats_sandbox(self):
        """#2837 review, F2: ``runtime:go`` verified a root from the host's reading of it. It is
        verified now only when ``go version`` ran in a sandbox (``go_runtime.seat_version``)."""
        from diaktoros import go_runtime
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            good = Path(tmp).resolve() / "go"
            (good / "bin").mkdir(parents=True)
            (good / "bin" / "go").write_text("#!/bin/sh\n")
            (good / "bin" / "go").chmod(0o755)
            (good / "VERSION").write_text("go1.23.4\n")
            base = {key: "/x" for key in seat_model.HOST_KEYS}
            self.assertEqual(toolchain_checks.check_go(base).status, doctor.SKIPPED)
            self.assertEqual(toolchain_checks.check_go({**base, "go": ""}).status, doctor.SKIPPED)
            with mock.patch.object(go_runtime, "seat_version", return_value=("go1.23.4", "")) as ran:
                found = toolchain_checks.check_go({**base, "go": str(good)})
                self.assertEqual(found.status, doctor.VERIFIED)
                self.assertIn("go1.23.4, built a standard-library program in a seat's sandbox",
                              found.detail)
                ran.assert_called_once()
                broken = toolchain_checks.check_go({**base, "go": tmp})
                self.assertEqual(broken.status, doctor.MISMATCH, "no bin/go: never probed")
                ran.assert_called_once()
            with mock.patch.object(go_runtime, "seat_version",
                                   return_value=("", "`go version` did not run")):
                found = toolchain_checks.check_go({**base, "go": str(good)})
            self.assertEqual((found.status, found.detail),
                             (doctor.MISMATCH, "`go version` did not run"),
                             "a root the host likes and the seat cannot run is not verified")
            with mock.patch.object(go_runtime, "seat_version", return_value=(
                    "", go_runtime.NOT_STARTED + " (ContainmentUnavailable)")):
                found = toolchain_checks.check_go({**base, "go": str(good)})
            self.assertEqual(found.status, doctor.UNKNOWN,
                             "no sandbox to ask: undecided, never verified on the host's word")


class GoInTheSandbox(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dirs = {}
        for name in ("code", "venv", "runtime", "home", "checkout", "go"):
            (self.root / name).mkdir()
            self.dirs[name] = self.root / name
        (self.dirs["go"] / "bin").mkdir()
        (self.dirs["go"] / "bin" / "go").write_text("")
        (self.dirs["go"] / "VERSION").write_text("go1.23.4\n")
        self.dirs["query"] = self.root / "query"
        self.dirs["query"].write_text("q\n")

    def argv(self, **extra):
        dirs = {k: v for k, v in self.dirs.items() if k != "go"}
        return contained.command(**dirs, rust=None, entry=["/bin/true"],
                                 checkout_writable=False, **extra)

    def env(self, argv):
        return {k: v for f, k, v in zip(argv, argv[1:], argv[2:], strict=False) if f == "--setenv"}

    def test_none_recorded_mounts_nothing_and_sets_no_go_environment(self):
        argv = self.argv()
        self.assertNotIn(contained.GO_MOUNT, argv)
        self.assertFalse([k for k in self.env(argv) if k.startswith("GO")])

    def test_a_recorded_go_is_read_only_on_path_and_offline(self):
        argv = self.argv(go=self.dirs["go"])
        self.assertIn(("--ro-bind", str(self.dirs["go"]), "/opt/go"),
                      list(zip(argv, argv[1:], argv[2:], strict=False)))
        env = self.env(argv)
        self.assertEqual(env["PATH"], "/opt/venv/bin:/opt/go/bin:/usr/bin:/bin")
        self.assertEqual((env["GOPROXY"], env["GOTOOLCHAIN"]), ("off", "local"))
        self.assertTrue(env["GOPATH"].startswith("/tmp/") and env["GOCACHE"].startswith("/tmp/"),
                        "its caches live in the sized scratch, never the checkout")
        self.assertNotIn("GOFLAGS", env, "a vendored tree must keep working")

    def test_a_recorded_go_that_is_gone_refuses_to_start(self):
        with self.assertRaises(FileNotFoundError):
            self.argv(go=self.root / "moved")

    def test_turn_paths_and_problems_treat_go_as_optional(self):
        base = {"source": "/s", "venv": "/v", "runtime": "/r"}
        (self.dirs["go"] / "bin" / "go").chmod(0o755)
        real = self.dirs["go"].resolve()
        self.assertIsNone(runtime_detect.turn_paths(base)["go"])
        self.assertEqual(runtime_detect.turn_paths({**base, "go": str(self.dirs["go"])})["go"], real)
        with mock.patch("sys.platform", "linux"):
            self.assertNotIn("go", runtime_detect.problems({**base, "go": ""}))
            self.assertIn("does not exist",
                          runtime_detect.problems({**base, "go": str(self.root / "moved")})["go"])
            self.assertNotIn("go", runtime_detect.problems({**base, "go": str(self.dirs["go"])}))

    def test_go_is_not_a_dependency_prefetch(self):
        """Go has no host prefetch, so it is not a ``deps`` ecosystem: what a seat is told about
        it is ``toolchain_notes``' (#2837 review, F4)."""
        head = self.dirs["checkout"]
        (head / "go.mod").write_text("module example.com/x\n")
        self.assertEqual(deps.prepare(head, None, None), [])
        self.assertEqual(list(deps.ECOSYSTEMS), ["rust"])


if __name__ == "__main__":
    unittest.main()
