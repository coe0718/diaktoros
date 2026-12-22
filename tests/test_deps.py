"""Issue #51: host-side dependency prefetch, read-only offline cache, and what the seat is told."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import fcntl
import json
import os
from pathlib import Path
import pwd
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import contained, deps, seat_rust  # noqa: E402
from diaktoros.state import ledger  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402

CRATES = "registry+https://github.com/rust-lang/crates.io-index"
LOCK = f'''version = 4

[[package]]
name = "itoa"
version = "1.0.18"
source = "{CRATES}"
checksum = "8f42a60cbdf9a97f5d2305f08a87dc4e09308d1276d28c869c684d7777685682"

[[package]]
name = "tiny"
version = "0.1.0"
dependencies = ["itoa"]
'''
MANIFEST = '[package]\nname = "tiny"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\nitoa = "1"\n'


def _package(name, version, source):
    return f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = "{source}"\n'


def _toolchain() -> Path:
    if os.environ.get("DIAKTOROS_TEST_RUST"):
        return Path(os.environ["DIAKTOROS_TEST_RUST"])
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".rustup/toolchains/stable-x86_64-unknown-linux-gnu"


def _crates_io_reachable() -> bool:
    try:
        socket.create_connection(("index.crates.io", 443), timeout=3).close()
        return True
    except OSError:
        return False


def _bwrap_works() -> bool:
    if not shutil.which("bwrap"):
        return False
    try:
        return subprocess.run(["bwrap", "--unshare-all", "--ro-bind", "/usr", "/usr", "--ro-bind",
                               "/bin", "/bin", "--ro-bind", "/lib", "/lib", "--ro-bind-try",
                               "/lib64", "/lib64", "--", "/usr/bin/true"],
                              capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _tool(path: Path, status: int = 0) -> Path:
    """An executable that answers anything, ``--version`` included, with ``status``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexit {status}\n")
    path.chmod(0o755)
    return path


def _both(directory: Path, status: int = 0) -> None:
    for name in ("cargo", "rustc"):
        _tool(directory / name, status)


def _links(venv: Path, target) -> None:
    """``venv/bin/cargo`` and ``rustc`` as links to ``target(name)`` (the text of the link);
    the real files are in ``venv/libexec``."""
    _both(venv / "libexec")
    (venv / "bin").mkdir()
    for name in ("cargo", "rustc"):
        (venv / "bin" / name).symlink_to(target(name))


def _elsewhere(venv: Path) -> Path:
    """A tree beside the venv that no sandbox mounts, holding a working cargo and rustc."""
    other = venv.parent / "host-only"
    _both(other / "bin")
    return other


def _shape_plain(venv, node):
    _both(venv / "bin")


def _shape_relative(venv, node):
    _links(venv, lambda name: f"../libexec/{name}")


def _shape_absolute_own_root(venv, node):          # F4
    _links(venv, lambda name: str(venv / "libexec" / name))


def _shape_absolute_usr(venv, node):
    _links(venv, lambda name: "/usr/bin/true")


def _shape_other_tree(venv, node):
    other = _elsewhere(venv)
    _links(venv, lambda name: str(other / "bin" / name))


def _shape_relative_out(venv, node):
    _elsewhere(venv)
    _links(venv, lambda name: f"../../host-only/bin/{name}")


def _shape_dangling(venv, node):
    _links(venv, lambda name: f"../libexec/no-{name}")


def _shape_bin_is_a_link(venv, node):               # F5: the link is a parent directory
    (venv / "bin").symlink_to(_elsewhere(venv) / "bin")


def _shape_shadowed_by_a_broken_cargo(venv, node):  # F6: an earlier cargo alone shadows
    _tool(venv / "bin" / "cargo", status=42)
    _both(node / "bin")


def _shape_split_across_roots(venv, node):          # F6: each tool resolves on its own
    _tool(venv / "bin" / "cargo")
    _both(node / "bin")


def _shape_only_cargo(venv, node):
    _tool(venv / "bin" / "cargo")


def _shape_sandbox_names(venv, node):
    """Links written in the sandbox's own names: they run in the seat and dangle on the host
    (or, worse, name some other file there), so the host must not claim them."""
    _links(venv, lambda name: f"/opt/venv/libexec/{name}")


# shape -> (builder(venv, node), the (cargo, rustc) a seat runs as paths under the case's root,
# or None when it has no pair that runs). One table for every way the host's own reading of the
# filesystem has differed from the mount namespace's (#2836 review: F2, F4, F5, F6).
# ``RealSandboxTools`` runs it in a real namespace; nothing here is judged on the host.
SEAT_SHAPES = {
    "plain files in the venv": (_shape_plain, ("venv/bin/cargo", "venv/bin/rustc")),
    "relative links inside the venv": (_shape_relative, ("venv/bin/cargo", "venv/bin/rustc")),
    "absolute links into the venv's host path": (_shape_absolute_own_root, None),
    "absolute links into usr": (_shape_absolute_usr, ("venv/bin/cargo", "venv/bin/rustc")),
    "absolute links to another tree": (_shape_other_tree, None),
    "relative links out of the venv": (_shape_relative_out, None),
    "dangling links": (_shape_dangling, None),
    "bin is a link to a host-only directory": (_shape_bin_is_a_link, None),
    "a broken cargo ahead of a whole toolchain": (_shape_shadowed_by_a_broken_cargo, None),
    "cargo in the venv, rustc in node": (_shape_split_across_roots,
                                         ("venv/bin/cargo", "node/bin/rustc")),
    "cargo with no rustc anywhere": (_shape_only_cargo, None),
    "links in the sandbox's own names": (_shape_sandbox_names, None),
}
# Shapes a seat does run, although the host must answer "none": it cannot show its own copy to
# be the same file. The seat is then told to confirm, and finds its cargo.
RUNS_BUT_UNNAMED = {"links in the sandbox's own names"}


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.checkout = self.root / "export"
        (self.checkout / "src").mkdir(parents=True)
        (self.checkout / "src/lib.rs").write_text("")
        self.cache_parent = self.root / "deps"
        self.cache_parent.mkdir(mode=0o700)

    def write(self, lock=LOCK, manifest=MANIFEST):
        if manifest is not None:
            (self.checkout / "Cargo.toml").write_text(manifest)
        if lock is not None:
            (self.checkout / "Cargo.lock").write_text(lock)


class LockfileTests(Base):
    def test_only_crates_io_pairs_are_taken_and_path_packages_skipped(self):
        self.write(LOCK + _package("ryu", "1.0.0-rc.1+b", "sparse+https://index.crates.io/"))
        self.assertEqual(deps.rust.locked_crates(self.checkout / "Cargo.lock"),
                         [("itoa", "1.0.18"), ("ryu", "1.0.0-rc.1+b")])

    def test_git_and_other_registries_are_refused(self):
        for source in ("git+https://evil.example/x.git#abc", "git+ssh://git@host/x#abc",
                       "registry+https://evil.example/index", "sparse+https://evil.example/"):
            with self.subTest(source=source):
                self.write(LOCK + _package("x", "1.0.0", source))
                with self.assertRaisesRegex(ValueError, "non-crates.io"):
                    deps.rust.locked_crates(self.checkout / "Cargo.lock")

    def test_names_and_versions_cannot_inject_into_the_synthetic_manifest(self):
        for name, version in (('a"b', "1.0.0"), ("a", '1.0.0", path = "/etc'), ("a b", "1.0.0"),
                              ("a", "1.0"), ("a", "^1.0.0"), ("-a", "1.0.0")):
            with self.subTest(name=name, version=version):
                (self.checkout / "Cargo.lock").write_text(
                    "[[package]]\nname = " + json.dumps(name) + "\nversion = " + json.dumps(version)
                    + f'\nsource = "{CRATES}"\n')
                with self.assertRaises(ValueError):
                    deps.rust.locked_crates(self.checkout / "Cargo.lock")

    def test_bounds_and_malformed(self):
        (self.checkout / "Cargo.lock").write_text("not = [toml")
        with self.assertRaises(ValueError):
            deps.rust.locked_crates(self.checkout / "Cargo.lock")
        many = "".join(_package(f"c{i}", "1.0.0", CRATES) for i in range(deps.rust.MAX_PACKAGES + 1))
        (self.checkout / "Cargo.lock").write_text(many)
        with self.assertRaisesRegex(ValueError, "more than"):
            deps.rust.locked_crates(self.checkout / "Cargo.lock")
        (self.checkout / "Cargo.lock").unlink()
        (self.checkout / "Cargo.lock").symlink_to("/etc/hostname")
        with self.assertRaises(ValueError):
            deps.rust.locked_crates(self.checkout / "Cargo.lock")

    def test_synthetic_manifest_pins_exact_versions(self):
        text = deps.rust.synthetic_manifest([("itoa", "1.0.18"), ("ryu", "1.0.0")])
        self.assertIn('d0 = { package = "itoa", version = "=1.0.18", default-features = false }', text)
        self.assertIn('d1 = { package = "ryu", version = "=1.0.0"', text)
        self.assertNotIn("path", text)
        self.assertNotIn("git", text)


FAKE_CARGO = r'''#!/usr/bin/env python3
import json, os, sys, pathlib
home = pathlib.Path(os.environ["CARGO_HOME"])
record = {"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ),
          "manifest": pathlib.Path("Cargo.toml").read_text(),
          "config_in_ancestry": [str(p) for p in pathlib.Path.cwd().parents
                                 if (p / ".cargo").exists()]}
(home / "record.json").write_text(json.dumps(record))
mode = os.environ.get("FAKE_MODE") or pathlib.Path(__file__).with_name("mode").read_text()
if mode == "ok":
    d = home / "registry/cache/index.crates.io-1949cf8c6b5b557f"
    d.mkdir(parents=True, exist_ok=True)
    (d / "itoa-1.0.18.crate").write_bytes(b"x")
elif mode == "fail":
    print("error: failed to download from index.crates.io")
    sys.exit(101)
elif mode == "sleep":
    import time; time.sleep(30)
elif mode in ("flood", "some"):
    # A lockfile whose crates are large: 1 MiB unpacked per step, as cargo would land them.
    import time
    d = home / "registry/cache/index.crates.io-1949cf8c6b5b557f"
    d.mkdir(parents=True, exist_ok=True)
    (d / "itoa-1.0.18.crate").write_bytes(b"x")
    src = home / "registry/src/index.crates.io-1949cf8c6b5b557f"
    for step in range(64 if mode == "flood" else 2):
        crate = src / f"big-{step}"
        crate.mkdir(parents=True, exist_ok=True)
        (crate / "lib.rs").write_bytes(b"y" * (1024 * 1024))
        time.sleep(0.05)
    (home / "finished").write_text("the fetch ran to completion")
'''


class FakeCargo(Base):
    def setUp(self):
        super().setUp()
        self.rust = self.root / "rust"
        (self.rust / "bin").mkdir(parents=True)
        cargo = self.rust / "bin/cargo"
        cargo.write_text(FAKE_CARGO)
        cargo.chmod(0o755)
        (self.rust / "bin/rustc").write_text("")
        self.mode("ok")

    def mode(self, value):
        (self.rust / "bin/mode").write_text(value)

    def record(self):
        return json.loads((deps.rust.CACHES.newest(self.cache_parent) / "record.json").read_text())


class PrefetchTests(FakeCargo):
    def test_not_a_rust_head(self):
        self.assertIsNone(deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust))
        self.assertEqual(deps.prepare(self.checkout, self.cache_parent, self.rust), [])

    def seat(self, tools):
        """``deps.seat_tools`` answering ``tools``; the mock records how it was asked."""
        return mock.patch.object(deps, "seat_tools", return_value=tools)

    def fake_tools(self, name: str) -> "deps.rust.Tools":
        """A second working fake cargo and rustc, as a seat's answer."""
        root = self.root / name
        (root / "bin").mkdir(parents=True)
        for binary in ("cargo", "mode"):
            (root / "bin" / binary).write_bytes((self.rust / "bin" / binary).read_bytes())
        (root / "bin" / "cargo").chmod(0o755)
        (root / "bin" / "rustc").write_text("")
        return deps.rust.Tools(root / "bin" / "cargo", root / "bin" / "rustc")

    def test_no_recorded_toolchain_fetches_with_exactly_what_the_seat_runs(self):
        """#2836 review, F2 and F6: none recorded is not "no cargo", and the cargo that counts is
        the one the seat's own sandbox names. The host fetches with those two files, wherever
        each came from."""
        self.write()
        tools = self.fake_tools("venv")
        split = deps.rust.Tools(tools.cargo, self.root / "node" / "bin" / "rustc")
        split.rustc.parent.mkdir(parents=True)
        split.rustc.write_text("")
        with self.seat(split) as asked:
            (result,) = deps.prepare(self.checkout, self.cache_parent, None,
                                     seat=("/venv", "/runtime", "/node"))
        asked.assert_called_once_with("/venv", "/runtime", "/node", rust=None)
        self.assertTrue(result.ready, result.reason)
        env = self.record()["env"]
        self.assertEqual((env["CARGO"], env["RUSTC"]), (str(split.cargo), str(split.rustc)))
        deps.release([result])

    def test_the_seat_is_asked_only_for_a_rust_head(self):
        with self.seat(None) as asked:
            for rust in (None, self.rust):
                self.assertEqual(deps.prepare(self.checkout, self.cache_parent, rust,
                                              seat=("v", "r", None)), [])
            asked.assert_not_called()       # not a Rust head: no sandbox is started for it
            self.write()
            (result,) = deps.prepare(self.checkout, self.cache_parent, None)
            asked.assert_not_called()       # no seat to ask
            self.assertEqual(result.reason, deps.rust.NO_TOOLCHAIN)
            (result,) = deps.prepare(self.checkout, self.cache_parent, None, seat=("v", "r", None))
            asked.assert_called_once_with("v", "r", None, rust=None)
        self.assertEqual((result.status, result.reason), (deps.common.UNAVAILABLE, deps.rust.NO_TOOLCHAIN))

    def test_a_recorded_toolchain_is_asked_about_and_the_host_fetches_with_what_the_seat_runs(self):
        # #2841: /opt/venv/bin is ahead of /opt/rust/bin on a seat's PATH. With a cargo in the
        # venv the host fetched with the recorded toolchain and the seat built with the venv's.
        # The seat is asked now, recorded or not, and the fetch uses its answer.
        # (A comment, not a docstring, so a host whose proof parser predates #2862 sees it run.)
        self.write()
        shadow = self.fake_tools("venv")
        with self.seat(shadow) as asked:
            (result,) = deps.prepare(self.checkout, self.cache_parent, self.rust,
                                     seat=("/venv", "/runtime", "/node"))
        asked.assert_called_once_with("/venv", "/runtime", "/node", rust=self.rust)
        self.assertTrue(result.ready, result.reason)
        env = self.record()["env"]
        self.assertEqual((env["CARGO"], env["RUSTC"]), (str(shadow.cargo), str(shadow.rustc)),
                         "fetched with the venv's pair, which is what the seat runs")
        with self.seat(shadow) as asked:        # Go is on a turn's PATH too (review F4)
            deps.release(deps.prepare(self.checkout, self.cache_parent, self.rust,
                                      seat=("/venv", "/runtime", "/node", "/go")))
        asked.assert_called_once_with("/venv", "/runtime", "/node", "/go", rust=self.rust)
        self.assertNotEqual(env["CARGO"], str(self.rust / "bin" / "cargo"))
        deps.release([result])

    def test_a_recorded_toolchain_the_seat_does_run_is_the_one_fetched_with(self):
        self.write()
        mine = deps.rust.Tools(self.rust / "bin" / "cargo", self.rust / "bin" / "rustc")
        with self.seat(mine):
            (result,) = deps.prepare(self.checkout, self.cache_parent, self.rust,
                                     seat=("v", "r", None))
        self.assertTrue(result.ready, result.reason)
        self.assertEqual(self.record()["env"]["CARGO"], str(mine.cargo))
        deps.release([result])

    def test_a_shadow_the_host_cannot_identify_fetches_nothing_and_says_what_the_host_did(self):
        # A cache the recorded cargo wrote is never offered to a seat that may run another.
        # With a toolchain recorded, only a confirmed pair fetches. A pair the host cannot
        # identify, none that runs, and no answer at all (#2855 review, F1: a probe that timed
        # out, followed by a turn that starts and finds the venv's cargo) each fetch nothing
        # and say which, as what the host did.
        self.write()
        for answer, reason, said in (
                (deps.rust.UNCONFIRMED, deps.rust.SHADOWED, "could not identify"),
                (deps.rust.NO_ANSWER, deps.rust.UNASKED, "got no answer"),
                (None, deps.rust.NOT_RUNNING, "found no cargo and rustc that both run")):
            with self.subTest(answer=answer), self.seat(answer), \
                    mock.patch.object(deps.rust, "_fetch") as fetch:
                (result,) = deps.prepare(self.checkout, self.cache_parent, self.rust,
                                         seat=("v", "r", None))
                fetch.assert_not_called()
                self.assertEqual((result.status, result.reason), (deps.common.UNAVAILABLE, reason))
                self.assertFalse(result.ready)
                for role in ("reviewer", "fixer", "adjudicator"):
                    note = deps.seat_note([result], role)
                    self.assertIn("fetched no crates", note)
                    self.assertIn(said, note)
                    self.assertIn("run `cargo --version`", note, "the seat is inside: it checks")
                    self.assertNotIn("records no Rust toolchain", note)
                    self.assertNotIn("dependencies are available offline", note)

    def test_with_nothing_recorded_no_answer_never_says_a_toolchain_is_recorded(self):
        # #2855 review, F6: with no toolchain recorded, a probe that timed out or named a pair
        # the host could not identify told the seat "this host records a Rust toolchain". The
        # reasons for a recorded toolchain are for a recorded toolchain only.
        self.write()
        for answer in (deps.rust.NO_ANSWER, deps.rust.UNCONFIRMED, None):
            with self.subTest(answer=answer), self.seat(answer), \
                    mock.patch.object(deps.rust, "_fetch") as fetch:
                (result,) = deps.prepare(self.checkout, self.cache_parent, None,
                                         seat=("v", "r", None))
                fetch.assert_not_called()
                self.assertEqual((result.status, result.reason),
                                 (deps.common.UNAVAILABLE, deps.rust.NO_TOOLCHAIN))
                note = deps.seat_note([result], "fixer")
                self.assertIn("records no Rust toolchain", note)
                self.assertNotIn("records a Rust toolchain", note)
                self.assertIn("run `cargo --version`", note)
        with mock.patch.object(contained, "run",
                               side_effect=subprocess.TimeoutExpired("bwrap", 30)):
            (result,) = deps.prepare(self.checkout, self.cache_parent, None,
                                     seat=(self.root / "venv", self.root / "rt", None))
        self.assertEqual(result.reason, deps.rust.NO_TOOLCHAIN, "through the real probe, timed out")

    def test_a_late_probe_never_yields_ready_for_a_cargo_the_turn_does_not_run(self):
        # Review F1, end to end through the real probe: the sandbox times out for the question,
        # then would start normally for the turn, where the venv's cargo is first on PATH.
        self.write()
        shadow = self.fake_tools("venv")
        with mock.patch.object(contained, "run",
                               side_effect=subprocess.TimeoutExpired("bwrap", 30)), \
                mock.patch.object(deps.rust, "_fetch") as fetch:
            (result,) = deps.prepare(self.checkout, self.cache_parent, self.rust,
                                     seat=(shadow.cargo.parent.parent, self.root / "rt", None))
        fetch.assert_not_called()
        self.assertEqual((result.status, result.reason), (deps.common.UNAVAILABLE, deps.rust.UNASKED))

    def test_a_venv_only_toolchain_builds_a_dependency_free_project(self):
        """#2836 review, round 2: no recorded Rust, cargo and rustc only in the Hermes venv, a
        lockfile that pins no crates. The seat can build, so it is told it can: never "you
        cannot build or test your fix here", never "judge by reading"."""
        self.write('version = 4\n[[package]]\nname = "tiny"\nversion = "0.1.0"\n')
        with self.seat(self.fake_tools("venv")):
            (result,) = deps.prepare(self.checkout, self.cache_parent, None, seat=("v", "r", None))
        self.assertTrue(result.ready, result.reason)
        for role in ("fixer", "reviewer", "adjudicator"):
            with self.subTest(role=role):
                note = deps.seat_note([result], role)
                self.assertIn("dependencies are available offline", note)
                self.assertNotIn("cannot build", note)
                self.assertNotIn("Judge by reading", note)
        deps.release([result])

    def test_the_no_toolchain_reason_says_unconfirmed_not_absent(self):
        """#2844: ``seat_tools`` is None in three cases: the sandbox has no pair that runs, it
        has one the host cannot show to be the same files, or the probe's sandbox never started.
        One sentence covers all three, so it may only say what is true of all three."""
        self.assertIn("could not confirm", deps.rust.NO_TOOLCHAIN)
        for untrue_of_some in ("found no cargo", "has no cargo", "there is no cargo"):
            self.assertNotIn(untrue_of_some, deps.rust.NO_TOOLCHAIN)
        self.write()
        for answer in (None,):
            with self.seat(answer):
                (result,) = deps.prepare(self.checkout, self.cache_parent, None,
                                         seat=("v", "r", None))
            note = deps.seat_note([result], "reviewer")
            self.assertIn("could not confirm from outside this sandbox", note)
            self.assertIn("run `cargo --version`", note, "the seat is still told to check")

    def test_a_seat_with_no_pair_that_runs_never_reports_ready(self):
        """F4, F5 and F6's shared symptom: a dependency-free lockfile was READY and the seat was
        told cargo works when its sandbox could not run cargo. Whatever the host's filesystem
        looks like, a sandbox that answers "none" is NO_TOOLCHAIN."""
        self.write('version = 4\n[[package]]\nname = "tiny"\nversion = "0.1.0"\n')
        with self.seat(None):
            (result,) = deps.prepare(self.checkout, self.cache_parent, None, seat=("v", "r", None))
        self.assertEqual((result.status, result.reason), (deps.common.UNAVAILABLE, deps.rust.NO_TOOLCHAIN))
        self.assertNotIn("dependencies are available offline", deps.seat_note([result], "fixer"))

    def test_the_no_toolchain_note_has_the_seat_confirm_it_before_relying_on_it(self):
        """The host looks at the sandbox's PATH from outside it. So "no toolchain" is told as
        what the host found, with the check that settles it, and the "you cannot build" guidance
        applies only if that check fails."""
        self.write()
        (result,) = deps.prepare(self.checkout, self.cache_parent, None)
        for role in ("fixer", "reviewer", "adjudicator"):
            with self.subTest(role=role):
                note = deps.seat_note([result], role)
                self.assertIn("run `cargo --version`", note)
                self.assertIn("go by what that shows, not by this note", note)
                self.assertIn("Only if it does not answer does the rest of this note apply", note)
                self.assertNotIn("will fail on missing", note)
        self.assertLess(deps.seat_note([result], "fixer").index("Only if it does not answer"),
                        deps.seat_note([result], "fixer").index("You cannot build"))

    def test_manifest_without_lockfile_is_unavailable(self):
        self.write(lock=None)
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertEqual((result.status, result.cache), (deps.common.UNAVAILABLE, None))
        self.assertIn("no Cargo.lock", result.reason)

    def test_git_source_never_runs_cargo(self):
        self.write(LOCK + _package("x", "1.0.0", "git+https://evil.example/x#a"))
        with mock.patch.object(deps.common, "bounded_run", side_effect=AssertionError("ran cargo")):
            result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("non-crates.io", result.reason)

    def test_no_registry_crates_is_ready_without_cargo(self):
        self.write('version = 4\n[[package]]\nname = "tiny"\nversion = "0.1.0"\n')
        with mock.patch.object(deps.common, "bounded_run", side_effect=AssertionError("ran cargo")):
            result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertTrue(result.ready)
        self.assertTrue((result.cache / "registry").is_dir())

    def test_fetch_runs_on_a_synthetic_manifest_with_a_scratch_environment(self):
        self.write()
        # Everything the PR controls that cargo would otherwise honour.
        (self.checkout / ".cargo").mkdir()
        (self.checkout / ".cargo/config.toml").write_text('[build]\nrustc-wrapper = "/bin/false"\n')
        (self.checkout / "build.rs").write_text("fn main() {}")
        (self.checkout / "rust-toolchain.toml").write_text('[toolchain]\nchannel = "nightly"\n')
        parent_env = {"GH_TOKEN": "ghp_dummyparenttoken000000000", "GITHUB_TOKEN": "x",
                      "CARGO_REGISTRY_TOKEN": "x", "SSH_AUTH_SOCK": "/tmp/agent",
                      "HTTPS_PROXY": "http://proxy.example", "RUSTC_WRAPPER": "/bin/false",
                      "CARGO_HOME": "/somewhere/else", "RUSTUP_TOOLCHAIN": "nightly"}
        with mock.patch.dict(os.environ, parent_env):
            result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertTrue(result.ready, result)
        self.assertEqual([result.cache], deps.rust.CACHES.all(self.cache_parent))
        record = self.record()
        self.assertEqual(record["argv"], ["fetch"])
        self.assertEqual(record["manifest"], deps.rust.synthetic_manifest([("itoa", "1.0.18")]))
        cwd = Path(record["cwd"])
        self.assertNotEqual(cwd, self.checkout)
        self.assertNotIn(self.checkout, cwd.parents)
        self.assertEqual(record["config_in_ancestry"], [])
        env = record["env"]
        for name in parent_env:
            if name != "CARGO_HOME":
                self.assertNotIn(name, env)
        self.assertEqual(env["CARGO_HOME"], str(result.cache))
        self.assertEqual(env["RUSTC"], str(self.rust / "bin/rustc"))
        self.assertNotEqual(env["HOME"], os.environ.get("HOME"))
        self.assertFalse(Path(env["HOME"]).exists())       # a throwaway, removed afterwards
        self.assertFalse(cwd.exists())

    def test_failed_or_incomplete_fetch_is_unavailable_with_detail(self):
        self.write()
        self.mode("fail")
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("failed", result.reason)
        self.assertIn("failed to download", result.detail)
        self.mode("noop")                               # rc 0 but nothing downloaded
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("1 of 1 crates missing", result.reason)

    def test_timeout_kills_the_fetch(self):
        self.write()
        self.mode("sleep")
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, timeout=1)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("timed out", result.reason)

    def test_output_is_bounded(self):
        rc, tail = deps.common.bounded_run([sys.executable, "-c", "print('x' * 1000000)"],
                                    env={"PATH": "/usr/bin:/bin"}, cwd=self.root, timeout=20,
                                    limit=1000)
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(tail), 1000)

    def test_a_crashing_prefetcher_is_unavailable_not_raised(self):
        self.write()
        with mock.patch.dict(deps.ECOSYSTEMS, {"rust": mock.Mock(side_effect=RuntimeError("x"))}):
            [result] = deps.prepare(self.checkout, self.cache_parent, self.rust)
        self.assertEqual((result.ecosystem, result.status), ("rust", deps.common.UNAVAILABLE))

    def test_unusable_cache_is_unavailable_without_cargo(self):
        self.write()
        with mock.patch.object(deps.common, "bounded_run", side_effect=AssertionError("ran cargo")):
            [result] = deps.prepare(self.checkout, None, self.rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("cache is unusable", result.reason)

    def test_cache_root_is_private(self):
        loop = {"state_dir": str(self.root / "state")}
        self.assertEqual(deps.common.cache_root(loop), self.root / "state/deps")
        self.assertEqual((self.root / "state/deps").stat().st_mode & 0o777, 0o700)
        (self.root / "state/deps").chmod(0o755)
        with self.assertRaises(PermissionError):
            deps.common.cache_root(loop)


MiB = 1024 * 1024


def _inventory(root: Path) -> set[str]:
    return {str(path.relative_to(root)) for path in root.rglob("*")} if root.exists() else set()


class ByteCapTests(FakeCargo):
    """The lockfile is PR-controlled: bounded by package count *and* by bytes, during the fetch."""

    def seed(self, megabytes: int, cache: Path | None = None) -> set[str]:
        """An existing cache from earlier PRs: crates this lockfile does not pin. By default it
        has the one name every cache had before #3358."""
        cache = cache or self.cache_parent / "cargo"
        old = cache / "registry/src/index.crates.io-1949cf8c6b5b557f/old-1.0.0"
        old.mkdir(parents=True, exist_ok=True)
        for index in range(megabytes):
            (old / f"f{index}").write_bytes(b"o" * MiB)
        return _inventory(cache)

    def test_a_fetch_past_the_cap_is_stopped_and_leaves_no_partial_cache(self):
        self.write()
        self.mode("flood")                              # would land 64 MiB
        before = self.seed(1)
        started = time.monotonic()
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=4 * MiB)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(result.status, deps.common.UNAVAILABLE, result)
        self.assertIn("would exceed 4 MiB", result.reason)
        self.assertIsNone(result.cache)
        cache = self.cache_parent / "cargo"
        self.assertFalse((cache / "finished").exists())            # stopped, not checked after
        self.assertEqual(_inventory(cache), before)                # nothing this fetch landed
        self.assertEqual(deps.rust.CACHES.all(self.cache_parent), [cache])   # and it stays in use
        note = deps.seat_note([result], "reviewer")
        self.assertIn("would exceed 4 MiB", note)
        self.assertIn("not the PR", note)

    def test_a_first_fetch_past_the_cap_leaves_no_cache_at_all(self):
        self.write()
        self.mode("flood")
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=3 * MiB)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        [cache] = deps.rust.CACHES.all(self.cache_parent)
        self.assertEqual([p for p in cache.rglob("*")
                          if p.is_file() and p.stat().st_size], [])

    def test_within_the_cap_is_ready(self):
        self.write()
        self.mode("some")                               # 2 MiB
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=8 * MiB)
        self.assertTrue(result.ready, result)
        self.assertTrue((result.cache / "finished").exists())
        deps.release([result])

    def test_an_accumulated_cache_is_retired_and_refetched_not_blamed_on_the_pr(self):
        self.write()
        self.mode("some")                               # 2 MiB of its own
        self.seed(3)                                    # 3 MiB other PRs left behind
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=4 * MiB)
        self.assertTrue(result.ready, result)
        self.assertFalse(any("old-1.0.0" in p for p in _inventory(result.cache)))
        self.assertEqual(deps.rust.CACHES.all(self.cache_parent), [result.cache])  # not held: gone
        deps.release([result])

    def test_an_older_cache_a_running_turn_holds_is_kept_until_released(self):
        self.write()
        self.mode("some")
        self.seed(3)
        running = deps.common.hold(self.cache_parent / "cargo")    # a turn is building from it
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=4 * MiB)
        self.assertTrue(result.ready, result)
        older = self.cache_parent / "cargo"
        self.assertEqual(deps.rust.CACHES.all(self.cache_parent), [older, result.cache])
        self.assertTrue((older / "registry/src/index.crates.io-1949cf8c6b5b557f/old-1.0.0/f0")
                        .exists())                          # still readable by that turn
        deps.release([result])
        # Full again while the older one is still held: refused, never a third copy.
        self.seed(3, result.cache)
        blocked = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=4 * MiB)
        self.assertEqual(blocked.status, deps.common.UNAVAILABLE)
        self.assertIn("would exceed 4 MiB", blocked.reason)
        self.assertIn("still in use", blocked.reason)
        os.close(running)
        swept = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust, cap=4 * MiB)
        self.assertTrue(swept.ready, swept)
        self.assertFalse(older.exists())
        deps.release([swept])

    def test_a_new_generation_before_the_mount_leaves_a_prepared_turn_its_own(self):
        # A turn mounts its cache some time after its prefetch; another turn's prefetch may
        # start a new generation in between (#3358).
        self.write()
        for start in ("numbered", "named as before #3358"):
            with self.subTest(start):
                shutil.rmtree(self.cache_parent)
                self.cache_parent.mkdir(mode=0o700)
                if start != "numbered":
                    self.seed(0)
                self.mode("ok")
                [first] = deps.prepare(self.checkout, self.cache_parent, self.rust)
                self.seed(3, first.cache)                         # its head's own crates
                self.mode("some")
                second = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust,
                                                 cap=4 * MiB)
                self.assertTrue(second.ready, second)
                self.assertNotEqual(first.cache, second.cache)
                mounted = deps.caches([first])["rust"] / "registry"
                self.assertTrue(any("old-1.0.0/f0" in p for p in _inventory(mounted)))
                self.assertFalse(any("big-" in p for p in _inventory(mounted)))
                deps.release([first, second])

    def test_a_retired_cache_left_alone_is_not_fetched_into(self):
        self.write()
        self.mode("ok")
        retired = self.cache_parent / "cargo.retired-123"
        self.seed(1, retired)
        running = deps.common.hold(retired)
        first = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertTrue(first.ready, first)
        self.assertNotEqual(first.cache, retired)
        self.assertTrue(retired.is_dir())                  # a turn still reads it
        os.close(running)
        second = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust)
        self.assertEqual((second.cache, retired.exists()), (first.cache, False))
        deps.release([first, second])

    def test_a_retry_that_fails_keeps_the_earlier_cache_in_use(self):
        self.write()
        self.mode("flood")
        before = self.seed(3)
        held = deps.common.hold(self.cache_parent / "cargo")
        self.addCleanup(os.close, held)
        self.assertFalse(deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.rust,
                                                 cap=4 * MiB).ready)
        self.assertEqual(deps.rust.CACHES.newest(self.cache_parent), self.cache_parent / "cargo")
        self.assertEqual(_inventory(self.cache_parent / "cargo"), before | {deps.common.IN_USE})

    def test_a_ready_cache_is_held_for_the_turn(self):
        self.write()
        [result] = deps.prepare(self.checkout, self.cache_parent, self.rust)
        self.assertTrue(result.ready)
        probe = os.open(result.cache / deps.common.IN_USE, os.O_RDONLY)
        try:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            deps.release([result])
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe)

    def test_cap_default_and_override(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(deps.common.CAP_ENV, None)
            self.assertEqual(deps.common.cache_cap(), 2 * 1024 * MiB)
            self.assertEqual(deps.common.refused_cap_override(), None)
            os.environ[deps.common.CAP_ENV] = "5"
            self.assertEqual(deps.common.cache_cap(), 5 * 1024 * MiB)
            for bad in ("abc", "0", "2000", "1.5"):
                os.environ[deps.common.CAP_ENV] = bad
                self.assertEqual(deps.common.cache_cap(), 2 * 1024 * MiB)
                self.assertIn(bad, deps.common.refused_cap_override())
        self.assertEqual(deps.common.human_bytes(2 * 1024 * MiB), "2 GiB")
        self.assertEqual(deps.common.human_bytes(4 * MiB), "4 MiB")

    def test_cap_reads_old_review_loop_spelling(self):
        old = "REVIEW_LOOP_CRATE_CACHE_GIB"
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(deps.common.CAP_ENV, None)
            os.environ[old] = "8"
            self.assertEqual(deps.common.cache_cap(), 8 * 1024 * MiB)
            os.environ[deps.common.CAP_ENV] = "3"  # the new spelling wins
            self.assertEqual(deps.common.cache_cap(), 3 * 1024 * MiB)
            os.environ.pop(deps.common.CAP_ENV)
            os.environ[old] = "abc"
            self.assertEqual(deps.common.cache_cap(), 2 * 1024 * MiB)
            self.assertIn("abc", deps.common.refused_cap_override())

    def test_human_bytes_reads_right_at_every_size(self):
        for value, text in ((0, "0 bytes"), (1, "1 byte"), (512, "512 bytes"),
                            (16 * 1024, "16 KiB"), (1536, "1.5 KiB"), (1023 * 1024, "1023 KiB"),
                            (MiB, "1 MiB"), (int(1.25 * MiB), "1.25 MiB"),
                            (276 * 1000 ** 2, "263.21 MiB"), (1024 * MiB, "1 GiB"),
                            (int(2.5 * 1024 * MiB), "2.5 GiB"), (3 * 1024 ** 4, "3072 GiB")):
            with self.subTest(value):
                self.assertEqual(deps.common.human_bytes(value), text)

    def test_prepare_applies_the_configured_cap(self):
        self.write()
        self.mode("flood")
        with mock.patch.dict(os.environ, {deps.common.CAP_ENV: "1"}), \
             mock.patch.object(deps.common, "GIB", MiB):          # 1 "GiB" = 1 MiB for the test
            [result] = deps.prepare(self.checkout, self.cache_parent, self.rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("would exceed", result.reason)


class GitBoundaryTests(Base):
    def test_git_dependency_note_names_the_boundary_and_its_reason(self):
        self.write(LOCK + _package("x", "1.0.0", "git+https://github.com/o/x#a"))
        rust = self.root / "rust"
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, rust)
        self.assertEqual(result.status, deps.common.UNAVAILABLE)
        self.assertIn("git", result.reason)
        self.assertTrue(result.boundary)
        for role in ("reviewer", "fixer", "adjudicator"):
            note = deps.seat_note([result], role)
            self.assertIn("deliberate", note)
            self.assertIn("the host fetches nothing it cannot name", note)
            self.assertIn("URL the PR chose", note)
            self.assertIn("not a defect of the PR", note)
        # A crate name is PR-controlled: it never reaches the seat's host note.
        self.assertNotIn('"x"', deps.seat_note([result], "reviewer"))

    def test_other_registry_is_the_same_boundary(self):
        self.write(LOCK + _package("x", "1.0.0", "registry+https://evil.example/index"))
        result = deps.rust.prefetch_rust(self.checkout, self.cache_parent, self.root / "rust")
        self.assertTrue(result.boundary)
        self.assertIn("registry other than crates.io", result.reason)


class LedgerTextTests(unittest.TestCase):
    def test_outcomes_are_one_bounded_line(self):
        ready = deps.common.Prefetch("rust", deps.common.READY, "224 crates.io crates from Cargo.lock",
                              Path("/c"), seconds=2.44)
        self.assertEqual(deps.ledger_text([ready]),
                         "rust: ready — 224 crates.io crates from Cargo.lock (2.4s)")
        gone = deps.common.Prefetch("rust", deps.common.UNAVAILABLE, "x" * 5000, detail="SECRET tool output")
        text = deps.ledger_text([gone])
        self.assertTrue(text.startswith("rust: unavailable — "))
        self.assertLessEqual(len(text), deps.LEDGER_MAX)
        self.assertNotIn("SECRET", text)                  # tool output never reaches the ledger
        self.assertEqual(deps.ledger_text([]), "none — no dependency lockfile at the head's root")
        self.assertNotIn("\n", deps.ledger_text([deps.common.Prefetch("rust", deps.common.UNAVAILABLE, "a\nb")]))


class SeatNoteTests(unittest.TestCase):
    def test_unavailable_tells_the_reviewer_to_judge_by_reading(self):
        note = deps.seat_note([deps.common.Prefetch("rust", deps.common.UNAVAILABLE, "no network")], "reviewer")
        self.assertIn("NOT available", note)
        self.assertIn("no network", note)
        self.assertIn("Judge by reading", note)
        self.assertIn("not by itself a reason to request changes", note)
        fixer = deps.seat_note([deps.common.Prefetch("rust", deps.common.UNAVAILABLE, "x")], "fixer")
        self.assertIn("unbuilt", fixer)
        self.assertIn("answers", fixer)  # the summary is not published; the answers are (#52)
        adjudicator = deps.seat_note([deps.common.Prefetch("rust", deps.common.UNAVAILABLE, "x")], "adjudicator")
        self.assertIn("not evidence either way", adjudicator)

    def test_ready_and_absent(self):
        note = deps.seat_note([deps.common.Prefetch("rust", deps.common.READY, "3 crates", Path("/c"))], "reviewer")
        self.assertIn("available offline", note)
        self.assertNotIn("NOT", note)
        self.assertEqual(deps.seat_note([], "reviewer"), "")


class ContainedMountTests(Base):
    def layout(self):
        base = Path(tempfile.mkdtemp(dir=self.root))
        paths = {name: base / name for name in
                 ("code", "venv", "runtime", "home", "checkout", "rust", "query")}
        for directory in paths.values():
            directory.mkdir()
        return paths

    def test_cache_is_mounted_read_only_inside_the_tmpfs_and_offline_is_always_set(self):
        cache = self.cache_parent / "cargo"
        (cache / "registry").mkdir(parents=True)
        argv = contained.command(**self.layout(), entry=["true"],
                                 dependency_caches={"rust": cache})
        bind = argv.index(str(cache / "registry"))
        self.assertEqual(argv[bind - 1:bind + 2],
                         ["--ro-bind", str(cache / "registry"), "/tmp/cargo/registry"])
        self.assertLess(argv.index("/tmp"), bind)          # after --tmpfs /tmp, not shadowed by it
        self.assertEqual(argv[argv.index("CARGO_HOME") + 1], "/tmp/cargo")
        self.assertEqual(argv[argv.index("CARGO_NET_OFFLINE") + 1], "true")
        bare = contained.command(**self.layout(), entry=["true"])
        self.assertEqual(bare[bare.index("CARGO_NET_OFFLINE") + 1], "true")
        self.assertNotIn("/tmp/cargo/registry", bare)      # no cache, no mount

    def test_cache_and_review_diff_mount_together(self):
        # #50 and #51 in one turn: the reviewer's diff and the crate cache are both read-only.
        cache = self.cache_parent / "cargo"
        (cache / "registry").mkdir(parents=True)
        review = Path(tempfile.mkdtemp(dir=self.root))
        (review / "pr.diff").write_text("diff --git a/x b/x\n")
        argv = contained.command(**self.layout(), entry=["true"],
                                 dependency_caches={"rust": cache}, review_dir=review)
        bind = argv.index(str(cache / "registry"))
        self.assertEqual(argv[bind - 1:bind + 2],
                         ["--ro-bind", str(cache / "registry"), "/tmp/cargo/registry"])
        diff = argv.index(str(review))
        self.assertEqual(argv[diff - 1:diff + 2], ["--ro-bind", str(review), "/opt/review"])

    def test_unknown_ecosystem_or_missing_cache_is_refused(self):
        with self.assertRaises(ValueError):
            contained.command(**self.layout(), entry=["true"],
                              dependency_caches={"pip": self.cache_parent})
        with self.assertRaises(FileNotFoundError):
            contained.command(**self.layout(), entry=["true"],
                              dependency_caches={"rust": self.cache_parent / "absent"})


REPO, HEAD = "acme/widgets", "a" * 40


class TurnPrefetchTests(unittest.TestCase):
    """#51 with #49: a slow prefetch is visible, and the sandbox's clock starts after it."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.root.chmod(0o700)
        tokens = {}
        for login in ("read", "review", "fix", "adj"):
            path = self.root / f"{login}.pat"
            path.write_text("DUMMY_" + login)
            path.chmod(0o600)
            tokens[login] = str(path)
        self.loop = {"id": "widgets", "repo": REPO, "base": "main", "cap": 3,
                     "state_dir": str(self.root / "state"), "fixers": ["fix"],
                     "reviewers": ["review"], "tokens": tokens, "read_token": "read",
                     "reviewer_seat": "review", "adjudicator": {"route": "widgets-breach"},
                     "seats": {"reviewer": {"login": "review"}, "fixer": {"login": "fix"}}}

    def test_prefetch_is_recorded_before_and_after_and_the_sandbox_gets_its_whole_budget(self):
        from diaktoros import trusted_turn
        from diaktoros.broker import ipc as broker_ipc
        events = []

        def stage(_loop, **kw):
            kw["sandbox_root"].mkdir()
            return kw["sandbox_root"]

        def prepare(checkout, cache, rust, timeout, seat=None):
            events.append(("prepare", time.monotonic()))
            time.sleep(0.4)                     # a slow fetch, before any sandbox exists
            return [deps.common.Prefetch("rust", deps.common.READY, "1 crates.io crates from Cargo.lock",
                                  cache / "cargo", seconds=0.4)]

        def run(**kw):
            events.append(("sandbox", time.monotonic(), kw["timeout"]))
            entry = kw["entry"]
            events.append(("run-budget", entry[entry.index("--run-budget") + 1]))
            return subprocess.CompletedProcess([], 0, "", "")

        class Inference:
            def __init__(self, directory, *a, **k):
                self.directory = directory

            def __enter__(self):
                self.directory.mkdir()
                return self

            def __exit__(self, *a):
                return False
        for name in ("venv", "runtime", "rust"):
            (self.root / name).mkdir()
        progress = []
        scope = broker_ipc.RunScope(REPO, 7, HEAD, "adjudicator", "fix-7", "rid",
                                    str(self.root / "runs.sqlite"))
        with mock.patch.object(trusted_turn, "_safe_code_snapshot",
                               side_effect=lambda src, dst: dst.mkdir()), \
             mock.patch.object(trusted_turn.trusted_fetch, "stage", side_effect=stage), \
             mock.patch.object(trusted_turn.inference_proxy, "InferenceCapability", Inference), \
             mock.patch.object(deps, "prepare", side_effect=prepare), \
             mock.patch.object(contained, "run", side_effect=run), \
             self.assertRaises(trusted_turn.TurnDenied):
            trusted_turn.run_turn(self.loop, scope, source=self.root, venv=self.root / "venv",
                                  runtime=self.root / "runtime", rust=self.root / "rust",
                                  upstream="https://model.invalid", key="k", model="m",
                                  prompt="RULE", timeout=5, work_root=self.root / "work",
                                  progress=progress.append)
        [(_, fetched_at), (_, sandbox_at, kill_at), (_, run_budget)] = events
        # The prefetch took none of the turn's budget (#49): Hermes gets all of it, and the
        # sandbox is killed only at the budget plus its grace, both counted from launch.
        self.assertEqual(run_budget, "5")
        self.assertEqual(kill_at, 5 + trusted_turn.KILL_GRACE_S)
        self.assertGreaterEqual(sandbox_at - fetched_at, 0.4)
        self.assertEqual(len(progress), 2, progress)
        self.assertTrue(progress[0].startswith("fetching"), progress)
        self.assertIn(f"bounded at {deps.common.FETCH_TIMEOUT}s", progress[0])
        self.assertEqual(progress[1], "rust: ready — 1 crates.io crates from Cargo.lock (0.4s)")

    def test_a_repo_with_nothing_to_prefetch_records_that_not_fetching_forever(self):
        """#361: with no manifest, the ledger kept "fetching — started …" after the turn ended."""
        from diaktoros import trusted_turn
        from diaktoros.broker import ipc as broker_ipc

        def stage(_loop, **kw):
            kw["sandbox_root"].mkdir()
            return kw["sandbox_root"]

        class Inference:
            def __init__(self, directory, *a, **k):
                self.directory = directory

            def __enter__(self):
                self.directory.mkdir()
                return self

            def __exit__(self, *a):
                return False
        for name in ("venv", "runtime", "rust"):
            (self.root / name).mkdir(exist_ok=True)
        progress = []
        scope = broker_ipc.RunScope(REPO, 7, HEAD, "adjudicator", "fix-7", "rid",
                                    str(self.root / "runs.sqlite"))
        with mock.patch.object(trusted_turn, "_safe_code_snapshot",
                               side_effect=lambda src, dst: dst.mkdir()), \
             mock.patch.object(trusted_turn.trusted_fetch, "stage", side_effect=stage), \
             mock.patch.object(trusted_turn.inference_proxy, "InferenceCapability", Inference), \
             mock.patch.object(deps, "prepare", return_value=[]), \
             mock.patch.object(contained, "run",
                               return_value=subprocess.CompletedProcess([], 0, "", "")), \
             self.assertRaises(trusted_turn.TurnDenied):
            trusted_turn.run_turn(self.loop, scope, source=self.root, venv=self.root / "venv",
                                  runtime=self.root / "runtime", rust=self.root / "rust",
                                  upstream="https://model.invalid", key="k", model="m",
                                  prompt="RULE", timeout=5, work_root=self.root / "work",
                                  progress=progress.append)
        self.assertEqual(len(progress), 2, progress)
        self.assertTrue(progress[0].startswith("fetching"))
        self.assertTrue(progress[1].startswith("nothing to prefetch"))

    def test_a_finished_run_is_never_shown_as_still_fetching(self):
        from diaktoros.run_supervisor import views
        row = {"seat": "reviewer", "pr": 351, "head": "b" * 40, "state": "succeeded",
               "deps": "fetching — started 16:09:23Z, bounded at 300s, before the turn budget starts"}
        self.assertEqual(views.describe_dependencies(row),
                         "reviewer #351 @ bbbbbbb succeeded — prefetch outcome not recorded "
                         "(fetching — started 16:09:23Z)")
        self.assertIn("— fetching — started", views.describe_dependencies({**row, "state": "running"}))

    def test_a_failing_progress_sink_never_fails_the_turn(self):
        from diaktoros import trusted_turn
        calls = []

        def sink(text):
            calls.append(text)
            raise OSError("ledger busy")
        trusted_turn._report(sink, "x")
        trusted_turn._report(None, "x")
        self.assertEqual(calls, ["x"])


class LedgerTests(unittest.TestCase):
    """Prefetch outcomes live in the run ledger, so status/explain show them after the fact."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.root.chmod(0o700)
        self.runtime = self.root / "runtime.json"
        self.runtime.write_text("{}")
        self.runtime.chmod(0o600)

    def row(self, sup, state="running", owner="w"):
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue(f"d{time.monotonic_ns()}", REPO, 7, HEAD, "reviewer")
        with ledger.connect(sup.db) as con:
            run_id = con.execute("SELECT id FROM runs ORDER BY created DESC").fetchone()[0]
            con.execute("UPDATE runs SET state=?, owner=?, generation='g', lease=? WHERE id=?",
                        (state, owner, time.time() + 60, run_id))
        return run_id

    def test_recorded_runs_reads_only_allowlisted_columns(self):
        """#2044: the column (and its condition) interpolated into the query come only from
        ``views.RECORDED_COLUMNS``; any other name is refused before the ledger is read."""
        from diaktoros.run_supervisor import Supervisor, views
        sup = Supervisor(self.root / "ledger.sqlite", production_config=self.runtime,
                         hermes_home=self.root)
        run_id = self.row(sup)
        sup.record_dependencies(run_id, "w", "rust: ready")
        self.assertEqual(set(views.RECORDED_COLUMNS), {"deps", "partial_view"})
        self.assertEqual(views._recorded_runs(sup.db, REPO, 7, 5, "deps")[0]["deps"],
                         "rust: ready")
        for column in ("repo", "deps FROM runs --", "id,owner", "owner"):
            with self.subTest(column=column), self.assertRaises(ValueError):
                views._recorded_runs(sup.db, REPO, 7, 5, column)

    def test_only_the_owner_of_a_live_run_records_and_it_is_bounded(self):
        from diaktoros.run_supervisor import Supervisor, views
        sup = Supervisor(self.root / "ledger.sqlite", production_config=self.runtime,
                         hermes_home=self.root)
        run_id = self.row(sup)
        sup.record_dependencies(run_id, "w", "rust: unavailable — " + "z" * 5000 + "\x1b[31m")
        sup.record_dependencies(run_id, "intruder", "rust: ready — forged")
        [view] = views.dependency_view(sup.db, REPO, 7)
        self.assertTrue(view["deps"].startswith("rust: unavailable — zzz"))
        self.assertLessEqual(len(view["deps"]), deps.LEDGER_MAX)
        self.assertNotIn("\x1b", view["deps"])
        self.assertEqual((view["seat"], view["pr"], view["state"]), ("reviewer", 7, "running"))
        self.assertEqual(views.dependency_view(sup.db, REPO, 8), [])
        self.assertIsNone(views.dependency_view(self.root / "absent.sqlite", REPO))
        # status JSON (python -m diaktoros.run_supervisor status) carries it for failed runs.
        with ledger.connect(sup.db) as con:
            con.execute("UPDATE runs SET state='failed' WHERE id=?", (run_id,))
        [failed] = sup.status()
        self.assertTrue(failed["deps"].startswith("rust: unavailable"))

    def test_the_worker_records_every_phase_the_turn_reports(self):
        from types import SimpleNamespace
        from diaktoros import config, gh, seat_model, trusted_turn
        from diaktoros.run_supervisor import Supervisor, views
        sup = Supervisor(self.root / "ledger.sqlite", production_config=self.runtime,
                         hermes_home=self.root)
        run_id = self.row(sup, state="launching")
        seen = []

        def run_turn(_loop, _scope, **kw):
            kw["progress"]("fetching — started 12:00:00Z, bounded at 300s")
            seen.append(views.dependency_view(sup.db, REPO, 7)[0]["deps"])
            kw["progress"]("rust: unavailable — Cargo.lock pins a git dependency")
            return 0
        loop = {"id": "widgets", "repo": REPO, "read_token": "read",
                "state_dir": str(self.root / "state")}
        settings = {k: str(self.root) for k in ("source", "venv", "runtime", "rust")}
        with mock.patch.object(seat_model, "load_runtime", return_value=settings), \
             mock.patch.object(seat_model, "resolve_seat"), \
             mock.patch.object(config, "by_repo", return_value=loop), \
             mock.patch.object(gh, "api", return_value={"head": {"sha": HEAD, "ref": "b"}}), \
             mock.patch.object(gh, "reviews", return_value=[]), \
             mock.patch.object(pr_facts, "effective_reviews", return_value=[]), \
             mock.patch.object(pr_facts, "pr_change",
                               return_value=SimpleNamespace(diff="d", record="r", partial="")), \
             mock.patch.object(turn_prompts, "isolated_prompt", return_value="P"), \
             mock.patch.object(trusted_turn, "run_turn", side_effect=run_turn), \
             mock.patch.object(sup, "recover"):
            sup._run_production(run_id, "w")
        self.assertEqual(seen, ["fetching — started 12:00:00Z, bounded at 300s"])
        [row] = views.dependency_view(sup.db, REPO, 7)
        self.assertEqual(row["deps"], "rust: unavailable — Cargo.lock pins a git dependency")
        self.assertEqual(row["state"], "succeeded")
        self.assertEqual(views.describe_dependencies(row),
                         "reviewer #7 @ aaaaaaa succeeded — rust: unavailable — Cargo.lock pins "
                         "a git dependency")

    def test_a_slow_prefetch_keeps_its_lease_and_is_never_taken_for_a_lost_worker(self):
        from diaktoros.run_supervisor import Supervisor
        # The lease (5 s) is five sweep periods and three heartbeat periods (5/3 s), so a live
        # heartbeat has ~3.3 s of scheduling slack: what varies is whether it runs at all, never
        # how promptly. What makes the lease expirable is slow_turn's own UPDATE below (the one
        # _run_production makes: running, on a one-lease lease); _run_one's longer launching
        # lease is overwritten before any sweep sees it. The pre-sandbox phase lasts over two
        # lease lengths (11 s), so a run nobody renews is reclaimed by the sweeps in it.
        sup = Supervisor(self.root / "ledger.sqlite", production_config=self.runtime,
                         hermes_home=self.root, lease_seconds=5.0)
        run_id = self.row(sup, state="claimed")
        seen = []

        def lease(rid):
            with ledger.connect(sup.db) as con:
                return con.execute("SELECT state, lease FROM runs WHERE id=?", (rid,)).fetchone()

        def slow_turn(rid, owner):
            # What _run_production does before any GitHub read: running, on a one-lease lease.
            with ledger.connect(sup.db) as con:
                con.execute("UPDATE runs SET state='running', lease=? WHERE id=?",
                            (time.time() + sup.lease_seconds, rid))
            started = lease(rid)[1]
            for _ in range(11):                 # 11 s of prefetch: over two lease lengths
                time.sleep(1.0)
                Supervisor(sup.db).recover()    # a concurrent sweep, as the watchdog runs one
                state, until = lease(rid)
                seen.append((state, until, time.time()))
            seen.insert(0, ("start", started, None))
        with mock.patch.object(sup, "_claim", return_value=(run_id, "w")), \
             mock.patch.object(sup, "_run_production", side_effect=slow_turn):
            sup._run_one()
        start, *sweeps = seen
        self.assertEqual({state for state, _, _ in sweeps}, {"running"}, seen)
        # The lease was renewed during the pre-sandbox phase: it never went backwards, it was
        # always in the future when a sweep looked, and by the end it had moved past the
        # start's lease by more than a lease length (the start's own lease had expired).
        leases = [start[1]] + [until for _, until, _ in sweeps]
        self.assertEqual(leases, sorted(leases), seen)
        self.assertTrue(all(until > now for _, until, now in sweeps), seen)
        self.assertGreater(leases[-1], start[1] + sup.lease_seconds, seen)

    def test_status_and_explain_lines_come_from_the_ledger(self):
        from diaktoros import config
        from diaktoros.cli import operations as cli_operations
        from diaktoros.run_supervisor import Supervisor
        (self.root / "state").mkdir()
        sup = Supervisor(self.root / "state/diaktoros-runs.sqlite",
                         production_config=self.runtime, hermes_home=self.root)
        run_id = self.row(sup)
        loop = {"repo": REPO}
        with mock.patch.object(config, "home", return_value=self.root):
            self.assertEqual(cli_operations._dependency_lines(loop), [])
            sup.record_dependencies(run_id, "w", "rust: ready — 224 crates.io crates (2.4s)")
            self.assertEqual(cli_operations._dependency_lines(loop, 7),
                             ["reviewer #7 @ aaaaaaa running — rust: ready — 224 crates.io "
                              "crates (2.4s)"])
            self.assertEqual(cli_operations._dependency_lines({"repo": "other/repo"}), [])
        with mock.patch.object(config, "home", return_value=self.root / "absent"):
            self.assertEqual(cli_operations._dependency_lines(loop), [])

    def test_the_cap_override_reaches_the_worker(self):
        from diaktoros import run_supervisor
        from diaktoros.run_supervisor import Supervisor
        sup = Supervisor(self.root / "ledger.sqlite", production_config=self.runtime,
                         hermes_home=self.root)
        with mock.patch.dict(os.environ, {deps.common.CAP_ENV: "6", "GH_TOKEN": "ghp_x"}), \
             mock.patch.object(run_supervisor.subprocess, "Popen") as popen:
            sup._spawn()
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env[deps.common.CAP_ENV], "6")
        self.assertNotIn("GH_TOKEN", env)


@unittest.skipUnless((_toolchain() / "bin/cargo").exists(), "stable Rust toolchain unavailable")
@unittest.skipUnless(_bwrap_works(), "unprivileged bubblewrap unavailable")
@unittest.skipUnless(_crates_io_reachable(), "crates.io unreachable (no network)")
class RealPrefetchAndOfflineBuild(Base):
    """The whole point: real cargo fetch on the host, real offline build in the real sandbox."""

    def test_seat_builds_offline_with_the_cache_and_cannot_without_it(self):
        self.write()
        rust = _toolchain()
        [result] = deps.prepare(self.checkout, self.cache_parent, rust, timeout=240)
        self.assertTrue(result.ready, (result.reason, result.detail))
        layout = {name: self.root / name for name in ("code", "venv", "runtime", "home")}
        for directory in layout.values():
            directory.mkdir()
        query = self.root / "query"
        query.write_text("x")
        script = ("touch /tmp/cargo/registry/poison 2>/dev/null && echo CACHE-WRITABLE; "
                  "cargo metadata --format-version 1 --locked >/dev/null && echo METADATA-OK; "
                  "cargo build --offline --locked -j 2 && echo BUILD-OK")

        def build(caches):
            shutil.rmtree(self.checkout / "target", ignore_errors=True)
            return contained.run(**layout, checkout=self.checkout, rust=rust, query=query,
                                 entry=["/bin/sh", "-c", script], timeout=240,
                                 dependency_caches=caches)

        good = build({"rust": result.cache})
        self.assertEqual(good.returncode, 0, good.stderr[-2000:])
        self.assertIn("METADATA-OK", good.stdout)
        self.assertIn("BUILD-OK", good.stdout)
        self.assertNotIn("CACHE-WRITABLE", good.stdout)
        self.assertIn("Compiling itoa", good.stderr)
        bare = build({})
        self.assertNotEqual(bare.returncode, 0)
        self.assertNotIn("BUILD-OK", bare.stdout)
        self.assertIn("itoa", bare.stderr)


class SeatProbe(Base):
    """``deps.seat_tools`` around a faked sandbox: what it asks for, and how it reads the answer.
    What a real mount namespace answers is ``RealSandboxTools``'."""

    def setUp(self):
        super().setUp()
        self.venv, self.node = self.root / "venv", self.root / "node"
        self.cargo = _tool(self.venv / "bin" / "cargo")
        self.rustc = _tool(self.node / "bin" / "rustc", status=1)   # other bytes: another digest

    def digest(self, path: Path) -> str:
        import hashlib
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def answer(self, *pairs) -> str:
        return "".join(f"{digest}  {inside}\n" for digest, inside in pairs)

    def ask(self, stdout="", returncode=0, node="node", raises=None, rust=None, go=None):
        seen = {}

        def run(**kw):
            seen.update(kw)
            if raises:
                raise raises
            return subprocess.CompletedProcess([], returncode, stdout, "")
        with mock.patch.object(contained, "run", side_effect=run):
            return deps.seat_tools(self.venv, self.root / "runtime",
                                   self.node if node else None, go, rust=rust), seen

    def good(self) -> str:
        return self.answer((self.digest(self.cargo), "/opt/venv/bin/cargo"),
                           (self.digest(self.rustc), "/opt/node/bin/rustc"))

    def test_it_asks_in_a_sandbox_mounted_as_the_turns_is_with_nothing_at_opt_rust(self):
        tools, seen = self.ask(self.good())
        self.assertEqual(tools, deps.rust.Tools(self.cargo, self.rustc),
                         "each tool from where the seat's PATH found it (F6)")
        self.assertEqual((seen["venv"], seen["runtime"], seen["node"], seen["go"], seen["rust"]),
                         (self.venv, self.root / "runtime", self.node, None, None))
        self.assertEqual(seen["entry"][:2], ["/bin/sh", "-c"])
        for needed in ("command -v cargo", "command -v rustc", '"$c" --version',
                       '"$r" --version', 'sha256sum "$c" "$r"', "|| echo " + seat_rust.NO_PAIR):
            self.assertIn(needed, seen["entry"][2])

    def test_a_go_root_is_mounted_for_the_question_because_it_is_on_a_turns_path(self):
        # #2855 review, F4: /opt/go/bin is on a seat's PATH, and a Go root can hold a cargo.
        go = self.root / "go"
        cargo, rustc = _tool(go / "bin" / "cargo", status=4), _tool(go / "bin" / "rustc", 5)
        answer = self.answer((self.digest(cargo), "/opt/go/bin/cargo"),
                             (self.digest(rustc), "/opt/go/bin/rustc"))
        tools, seen = self.ask(answer, go=go)
        self.assertEqual((tools, seen["go"]), (deps.rust.Tools(cargo, rustc), go))
        self.assertIs(self.ask(answer)[0], deps.rust.UNCONFIRMED, "/opt/go names nothing unmounted")

    def test_a_recorded_toolchain_is_mounted_for_the_question_and_named_in_the_answer(self):
        # #2841: asked with the recorded toolchain at /opt/rust, as the turn mounts it. Its
        # own pair is named when the seat finds it; the venv's when that is ahead; and a pair
        # that runs but cannot be named is UNCONFIRMED, never the recorded one by default.
        rust = self.root / "toolchain"
        cargo, rustc = _tool(rust / "bin" / "cargo", status=2), _tool(rust / "bin" / "rustc", 3)
        own = self.answer((self.digest(cargo), "/opt/rust/bin/cargo"),
                          (self.digest(rustc), "/opt/rust/bin/rustc"))
        tools, seen = self.ask(own, rust=rust)
        self.assertEqual(tools, deps.rust.Tools(cargo, rustc))
        self.assertEqual(seen["rust"], rust)
        shadowed = self.answer((self.digest(self.cargo), "/opt/venv/bin/cargo"),
                               (self.digest(rustc), "/opt/rust/bin/rustc"))
        self.assertEqual(self.ask(shadowed, rust=rust)[0], deps.rust.Tools(self.cargo, rustc))
        unnamed = self.answer((self.digest(cargo), "/work/cargo"),
                              (self.digest(rustc), "/opt/rust/bin/rustc"))
        self.assertIs(self.ask(unnamed, rust=rust)[0], deps.rust.UNCONFIRMED)
        self.assertIs(self.ask(own)[0], deps.rust.UNCONFIRMED, "/opt/rust names nothing unmounted")
        for kw in ({"stdout": own, "returncode": 1}, {"stdout": ""}, {"raises": OSError()},
                   {"raises": subprocess.TimeoutExpired("bwrap", 30)}):
            with self.subTest(kw=str(kw)[:40]):
                self.assertIs(self.ask(**kw, rust=rust)[0], deps.rust.NO_ANSWER,
                              "no answer is neither a shadow nor the recorded pair")
        self.assertIsNone(self.ask(seat_rust.NO_PAIR + "\n", rust=rust)[0],
                          "the sandbox's own word for no pair that runs")

    def test_the_native_backend_is_asked_in_its_own_paths(self):
        # #2855 review, F2: macOS was not asked, so a venv cargo still shadowed the recorded
        # one there. The native backend has no mount namespace: a seat's paths are the host's,
        # so the answer is two paths, taken when each is a file under a root the turn reads.
        rust = self.root / "toolchain"
        cargo, rustc = _tool(rust / "bin" / "cargo"), _tool(rust / "bin" / "rustc")
        stray = _tool(self.root / "elsewhere" / "cargo")
        with mock.patch("sys.platform", "darwin"):
            tools, seen = self.ask(f"{self.cargo}\n{rustc}\n", rust=rust)
            self.assertEqual(tools, deps.rust.Tools(self.cargo, rustc), "the venv's cargo shadows")
            self.assertEqual(seen["rust"], rust)
            self.assertIn('printf "%s\\n" "$c" "$r"', seen["entry"][2])
            self.assertNotIn("sha256sum", seen["entry"][2], "macOS has no sha256sum")
            self.assertEqual(self.ask(f"{cargo}\n{rustc}\n", rust=rust)[0],
                             deps.rust.Tools(cargo, rustc))
            for answer in (f"{stray}\n{rustc}\n", f"{rust}/bin/gone\n{rustc}\n",
                           f"{rust}/bin/../bin/cargo\n{rustc}\n", f"cargo\n{rustc}\n"):
                with self.subTest(answer=answer[-40:]):
                    self.assertIs(self.ask(answer, rust=rust)[0], deps.rust.UNCONFIRMED)
            self.assertIsNone(self.ask(seat_rust.NO_PAIR + "\n", rust=rust)[0])
            self.assertIs(self.ask("", returncode=1, rust=rust)[0], deps.rust.NO_ANSWER)

    def test_sandbox_paths_are_named_on_the_host_only_where_the_host_can_name_them(self):
        mounts = {"/opt/venv": Path("/h/venv"), "/opt/node": Path("/h/node")}
        for inside, host in (("/opt/venv/bin/cargo", Path("/h/venv/bin/cargo")),
                             ("/opt/node/bin/rustc", Path("/h/node/bin/rustc")),
                             ("/usr/bin/cargo", Path("/usr/bin/cargo")),
                             ("/bin/cargo", Path("/bin/cargo")),
                             ("/opt/rust/bin/cargo", None), ("/work/cargo", None),
                             ("/tmp/cargo", None), ("cargo", None), ("", None),
                             ("/opt/venv/../../etc/cargo", None), ("/opt/venvx/bin/cargo", None),
                             ("/usr/bin/car\tgo", None)):
            with self.subTest(inside=inside):
                self.assertEqual(seat_rust._host_path(inside, mounts), host)

    def test_a_path_the_host_names_is_taken_only_when_it_is_the_same_file(self):
        """A path can mean one file in the sandbox and another on the host. The digest the
        sandbox printed decides: the host's file must have it."""
        other = self.digest(self.rustc)
        tools, _ = self.ask(self.answer((other, "/opt/venv/bin/cargo"),
                                        (other, "/opt/node/bin/rustc")))
        self.assertIs(tools, deps.rust.UNCONFIRMED,
                      "the host's venv/bin/cargo is not what the sandbox ran")
        good = self.good()
        self.assertIsInstance(self.ask(good)[0], deps.rust.Tools)
        self.cargo.unlink()
        self.assertIs(self.ask(good)[0], deps.rust.UNCONFIRMED, "nothing at the host's name for it")

    def test_anything_but_two_confirmed_files_and_a_clean_exit_is_not_a_pair(self):
        cargo, rustc = self.digest(self.cargo), self.digest(self.rustc)
        no_answer, unconfirmed = deps.rust.NO_ANSWER, deps.rust.UNCONFIRMED
        for kw, want in (
                ({"stdout": self.good(), "returncode": 1}, no_answer),
                ({"stdout": self.answer((cargo, "/opt/venv/bin/cargo"))}, no_answer),
                ({"stdout": ""}, no_answer),
                ({"stdout": self.good() + self.good()}, no_answer),
                ({"stdout": seat_rust.NO_PAIR + "\n", "returncode": 1}, no_answer),
                ({"raises": contained.ContainmentUnavailable("no bwrap")}, no_answer),
                ({"raises": subprocess.TimeoutExpired("bwrap", 30)}, no_answer),
                ({"raises": OSError()}, no_answer),
                ({"stdout": self.answer((cargo, "/opt/venv/bin/cargo"), (rustc, "/work/rustc"))},
                 unconfirmed),
                ({"stdout": "/opt/venv/bin/cargo\n/opt/node/bin/rustc\n"}, unconfirmed),
                ({"stdout": self.good(), "node": None}, unconfirmed),
                ({"stdout": seat_rust.NO_PAIR + "\n"}, None),
                ({"stdout": self.answer((cargo, "/opt/venv/bin/cargo")) + seat_rust.NO_PAIR + "\n"},
                 None)):
            with self.subTest(kw=str(kw)[:70]):
                tools = self.ask(**kw)[0]
                self.assertIs(tools, want)
                self.assertFalse(tools, "and none of them reads as a pair")


@unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
@unittest.skipIf(any(Path(d, tool).exists() for d in ("/usr/bin", "/bin")
                     for tool in ("cargo", "rustc")),
                 "a system cargo or rustc would answer for every shape")
class RealSandboxTools(Base):
    """#2836 review, F2/F4/F5/F6, in the mount namespace itself. For every shape in
    ``SEAT_SHAPES``, ``deps.seat_tools`` runs its real probe in real bubblewrap and must name
    exactly the cargo and rustc the table says a seat runs, or none. A second, independent run
    then executes ``cargo`` and ``rustc`` by name in the same mounts: it succeeds exactly when
    ``seat_tools`` named a pair."""

    def case(self, shape: str):
        root = self.root / "".join(ch if ch.isalnum() else "-" for ch in shape)
        venv, node, runtime = root / "venv", root / "node", root / "runtime"
        for directory in (venv, node, runtime):
            directory.mkdir(parents=True)
        SEAT_SHAPES[shape][0](venv, node)
        return root, venv, node, runtime

    def runs_by_name(self, root: Path, venv: Path, node: Path, runtime: Path) -> bool:
        for name in ("code", "home", "work"):
            (root / name).mkdir()
        (root / "query").write_text("q\n")
        try:
            result = contained.run(code=root / "code", venv=venv, runtime=runtime,
                                   home=root / "home", checkout=root / "work", rust=None,
                                   node=node, query=root / "query", checkout_writable=False,
                                   entry=["/bin/sh", "-c", "cargo --version && rustc --version"],
                                   timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:   # a host that cannot start bwrap
            self.skipTest(f"bubblewrap could not start here: {exc}")
        if result.returncode != 0 and "namespace" in result.stderr.lower():
            self.skipTest(f"no unprivileged namespaces here: {result.stderr.strip()[:200]}")
        return result.returncode == 0

    def test_the_probe_names_exactly_what_the_mount_namespace_runs(self):
        for shape, (_, expected) in SEAT_SHAPES.items():
            with self.subTest(shape=shape):
                root, venv, node, runtime = self.case(shape)
                by_name = self.runs_by_name(root, venv, node, runtime)
                self.assertEqual(by_name, expected is not None or shape in RUNS_BUT_UNNAMED,
                                 "the table and the sandbox disagree")
                tools = deps.seat_tools(venv, runtime, node)
                want = (deps.rust.Tools(*(root / part for part in expected)) if expected
                        else deps.rust.UNCONFIRMED if shape in RUNS_BUT_UNNAMED else None)
                self.assertEqual(tools, want, "a pair, one it cannot name, or none that runs")

    def test_a_pair_inside_a_recorded_go_root_is_the_one_a_seat_runs(self):
        # #2855 review, F4, in the mount namespace: cargo and rustc only in the Go root.
        root = self.root / "go-pair"
        venv, runtime, go = (root / n for n in ("venv", "runtime", "go"))
        for directory in (venv, runtime):
            directory.mkdir(parents=True)
        _both(go / "bin")
        tools = deps.seat_tools(venv, runtime, None, go)
        if tools is deps.rust.NO_ANSWER:
            self.skipTest("bubblewrap could not start here")
        self.assertEqual(tools, deps.rust.Tools(go / "bin" / "cargo", go / "bin" / "rustc"))
        self.assertIsNone(deps.seat_tools(venv, runtime, None), "and without it there is none")

    def test_a_recorded_toolchain_behind_a_venv_cargo_is_named_as_the_seat_runs_it(self):
        # #2841 in the mount namespace: a whole toolchain at /opt/rust, and for each shape of
        # the venv, the pair a seat's PATH really finds.
        for shape, want in (("cargo with no rustc anywhere", ("venv/bin/cargo", "rust/bin/rustc")),
                            ("plain files in the venv", ("venv/bin/cargo", "venv/bin/rustc")),
                            ("dangling links", ("rust/bin/cargo", "rust/bin/rustc")),
                            ("nothing in the venv", ("rust/bin/cargo", "rust/bin/rustc"))):
            with self.subTest(shape=shape):
                root = self.root / ("rec-" + "".join(ch if ch.isalnum() else "-" for ch in shape))
                venv, node, runtime, rust = (root / n for n in ("venv", "node", "runtime", "rust"))
                for directory in (venv, node, runtime):
                    directory.mkdir(parents=True)
                if shape in SEAT_SHAPES:
                    SEAT_SHAPES[shape][0](venv, node)
                for name, text in (("cargo", "recorded cargo"), ("rustc", "recorded rustc")):
                    _tool(rust / "bin" / name).write_text(f"#!/bin/sh\n# {text}\nexit 0\n")
                tools = deps.seat_tools(venv, runtime, node, rust=rust)
                if tools is deps.rust.NO_ANSWER:
                    self.skipTest("bubblewrap could not start here")
                self.assertEqual(tools, deps.rust.Tools(*(root / part for part in want)))


if __name__ == "__main__":
    unittest.main()
