"""``go_runtime``: which directory may be a Go root, what gets mounted, and whether a seat can
run it (#2837 review, F1, F2, F7).

* The directory is judged, not its spelling: a link to a home is that home.
* No links between the root and its binary: the root is mounted at /opt/go, under another name.
* Verified means ``go version`` ran in a seat's sandbox and the seat's PATH found this root's.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import contained, go_runtime, native_backend, runtime_detect  # noqa: E402

VERSION = "go version go1.23.4 linux/amd64"


def install(root: Path, script: str = f"#!/bin/sh\necho '{VERSION}'\n") -> Path:
    """A Go root: a real ``bin`` holding a real, executable ``go``."""
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "go").write_text(script)
    (root / "bin" / "go").chmod(0o755)
    return root


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "home" / "op"
        self.home.mkdir(parents=True)
        homes = mock.patch.object(runtime_detect, "_homes", return_value={self.home})
        homes.start()
        self.addCleanup(homes.stop)
        self.good = install(self.root / "sdk" / "go")


class Roots(Base):
    def test_a_real_root_with_a_real_executable_binary_is_fine(self):
        self.assertEqual(go_runtime.problem(str(self.good)), "")
        self.assertEqual(go_runtime.recorded({"go": str(self.good)}), self.good)
        for none in (None, ""):
            self.assertEqual(go_runtime.problem(none), "")
        self.assertIsNone(go_runtime.recorded({}))
        self.assertIn("must be a string", go_runtime.problem(7))
        self.assertIn("does not exist", go_runtime.problem(str(self.root / "nowhere")))

    def test_a_link_to_a_home_is_that_home_and_is_never_mounted(self):
        """F1: the safety check read the spelling. An alias to a home holding ``bin/go`` passed
        setup and doctor, and the whole home was bound read-only at /opt/go."""
        install(self.home)
        (self.home / ".ssh").mkdir()
        alias = self.root / "looks-like-go"
        alias.symlink_to(self.home)
        for spelled in (alias, self.home, self.root / "home"):
            with self.subTest(spelled=spelled.name):
                self.assertIn("which a seat must never be handed",
                              go_runtime.problem(str(spelled)))
                self.assertIsNone(go_runtime.recorded({"go": str(spelled)}),
                                  "what must not be mounted is not mounted")
                self.assertIsNone(runtime_detect.turn_paths(
                    {"source": "/s", "venv": "/v", "runtime": "/r", "go": str(spelled)})["go"])
        with mock.patch("sys.platform", "linux"):
            found = runtime_detect.problems(
                {"source": "/s", "venv": "/v", "runtime": "/r", "go": str(alias)})
        self.assertIn("which a seat must never be handed", found["go"])

    def test_the_filesystem_root_and_whatever_contains_a_home_are_refused_with_no_exemption(self):
        """F9: Go borrowed Node's helper, which lets ``/`` and ``/usr`` through because a seat
        already sees a system Node there. Go's root is bound whole at /opt/go, so with a real
        ``/bin/go`` the root was ``/``: accepted, auto-detected, and the entire host mounted."""
        self.assertIn("is the filesystem root", go_runtime.unsafe(Path("/")))
        self.assertIn("is the filesystem root", go_runtime.problem("/"))
        base = {"source": "/s", "venv": "/v", "runtime": "/r"}
        self.assertIsNone(go_runtime.recorded({"go": "/"}))
        self.assertIsNone(runtime_detect.turn_paths({**base, "go": "/"})["go"],
                          "so nothing is bound at /opt/go")
        with mock.patch("sys.platform", "linux"):
            self.assertIn("filesystem root", runtime_detect.problems({**base, "go": "/"})["go"])
        for held in ("/home", "/root", "/etc", "/var", "/Users"):
            with self.subTest(held=held):
                self.assertIn("must never be handed", go_runtime.unsafe(Path(held)))
        for someone in ("/home/another", "/Users/another"):
            self.assertIn("is a home directory", go_runtime.unsafe(Path(someone)))
        self.assertEqual(go_runtime.unsafe(Path("/home/another/sdk/go")), "",
                         "an install inside a home is that install, not the home")
        store = self.root / "srv" / "hermes"
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(store)}):
            for root in (store, store.parent):
                self.assertIn("must never be handed", go_runtime.unsafe(root))
            self.assertEqual(go_runtime.unsafe(store.parent / "go"), "")
        # Node's helper really does exempt these two: the rule Go must not inherit.
        self.assertFalse(runtime_detect._node_root_is_unsafe(Path("/")))
        self.assertEqual(go_runtime.unsafe(Path("/usr")), "",
                         "/usr holds no home and a seat already sees it: not this rule's concern")
        self.assertEqual(go_runtime.unsafe(self.good), "")
        for store in (".ssh", ".config", ".local"):
            if store in runtime_detect._NODE_UNSAFE_UNDER_HOME:
                self.assertIn("credential or state store", go_runtime.unsafe(self.home / store))

    def test_the_eventual_bind_never_holds_an_unsafe_root(self):
        """F9, at the bind itself: whatever the runtime file says, the argv a turn would run
        binds nothing at /opt/go for ``/``, a home, or a link to one."""
        install(self.home)
        alias = self.root / "alias"
        alias.symlink_to(self.home)
        dirs = {}
        for name in ("code", "venv", "runtime", "home", "checkout"):
            dirs[name] = self.root / f"bind-{name}"
            dirs[name].mkdir()
        query = self.root / "query"
        query.write_text("q\n")
        for recorded in ("/", str(self.home), str(alias), str(self.home.parent)):
            with self.subTest(recorded=recorded):
                go = runtime_detect.turn_paths(
                    {"source": "/s", "venv": "/v", "runtime": "/r", "go": recorded})["go"]
                argv = contained.command(**dirs, rust=None, query=query, entry=["/bin/true"],
                                         checkout_writable=False, go=go)
                self.assertNotIn(contained.GO_MOUNT, argv)
                self.assertNotIn(recorded, [argv[i + 1] for i, a in enumerate(argv[:-1])
                                            if a == "--ro-bind"])
        go = runtime_detect.turn_paths(
            {"source": "/s", "venv": "/v", "runtime": "/r", "go": str(self.good)})["go"]
        argv = contained.command(**dirs, rust=None, query=query, entry=["/bin/true"],
                                 checkout_writable=False, go=go)
        self.assertIn(("--ro-bind", str(self.good), "/opt/go"), list(zip(argv, argv[1:], argv[2:])))

    def test_a_link_to_a_good_root_mounts_the_real_directory(self):
        alias = self.root / "current"
        alias.symlink_to(self.good)
        self.assertEqual(go_runtime.problem(str(alias)), "")
        self.assertEqual(go_runtime.recorded({"go": str(alias)}), self.good,
                         "the canonical directory is what is bound, never the alias")

    def test_a_binary_the_seat_could_not_reach_at_opt_go_is_refused(self):
        """F2: ``is_file()`` followed ``bin/go`` anywhere and asked nothing about executing it.
        The seat sees only the root, at /opt/go."""
        outside = install(self.root / "elsewhere")

        def root_with(make) -> str:
            root = self.root / f"case-{len(list(self.root.iterdir()))}"
            root.mkdir()
            make(root)
            return go_runtime.problem(str(root))


        def linked_binary(target):
            def make(root):
                (root / "bin").mkdir()
                (root / "libexec").mkdir()
                shutil.copy(self.good / "bin" / "go", root / "libexec" / "go")
                (root / "bin" / "go").symlink_to(target(root))
            return make
        for name, make in (
                ("an absolute link out of the root", linked_binary(lambda r: outside / "bin" / "go")),
                ("an absolute link back into the root", linked_binary(lambda r: r / "libexec" / "go")),
                ("a relative link", linked_binary(lambda r: "../libexec/go")),
                ("bin itself is a link", lambda r: (r / "bin").symlink_to(outside / "bin"))):
            with self.subTest(name=name):
                self.assertIn("reached through a link", root_with(make))

        def not_executable(root):
            install(root)
            (root / "bin" / "go").chmod(0o644)
        self.assertIn("is not executable", root_with(not_executable))
        self.assertIn("does not exist", root_with(lambda r: (r / "bin").mkdir()))
        self.assertIn("does not exist", root_with(lambda r: (r / "bin" / "go").mkdir(parents=True)))


class Detection(Base):
    """F7: the autodetector, selection and rejection, on any platform."""

    def detect(self, system: Path, on_path: Path | None):
        with mock.patch.object(go_runtime, "SYSTEM_GO", system), \
                mock.patch.object(go_runtime.shutil, "which",
                                  return_value=str(on_path) if on_path else None):
            return go_runtime.detect()

    def test_the_upstream_home_wins_then_the_go_on_path_resolved_to_its_tree(self):
        other = install(self.root / "lib" / "go-1.22")
        shim = self.root / "usr-bin" / "go"
        shim.parent.mkdir()
        shim.symlink_to(other / "bin" / "go")       # a distribution's /usr/bin/go
        nothing = self.root / "no" / "bin" / "go"
        self.assertEqual(self.detect(self.good / "bin" / "go", shim), self.good)
        self.assertEqual(self.detect(nothing, shim), other, "the link is followed to the real tree")
        self.assertIsNone(self.detect(nothing, None))

    def test_a_go_that_would_be_refused_is_not_detected(self):
        nothing = self.root / "no" / "bin" / "go"
        in_home = install(self.home)
        self.assertIsNone(self.detect(nothing, in_home / "bin" / "go"), "a home is never a root")
        wrapper = self.root / "wrap" / "tools" / "go"
        wrapper.parent.mkdir(parents=True)
        wrapper.write_text("#!/bin/sh\n")
        wrapper.chmod(0o755)
        self.assertIsNone(self.detect(nothing, wrapper), "not <root>/bin/go")
        (self.good / "bin" / "go").chmod(0o644)
        self.assertIsNone(self.detect(self.good / "bin" / "go", None), "not executable")

    def test_a_real_bin_go_at_the_filesystem_root_is_never_detected(self):
        """F9: with a real ``/bin`` holding a real ``go``, detection returned ``/``. The binary
        resolving to ``/bin/go`` (or ``/home/x/bin/go``) must detect nothing."""
        for real in (Path("/bin/go"), self.home.parent / "bin" / "go"):
            with self.subTest(real=str(real)), \
                    mock.patch.object(go_runtime, "_resolved", return_value=real), \
                    mock.patch.object(go_runtime.shutil, "which", return_value=str(real)):
                self.assertIsNone(go_runtime.detect())
                self.assertIsNone(runtime_detect._go())
                self.assertNotIn("go", runtime_detect.detect())

    def test_runtime_detects_go_through_this_module(self):
        with mock.patch.object(go_runtime, "detect", return_value=self.good):
            self.assertEqual(runtime_detect._go(), self.good)


class SeatVersion(Base):
    def settings(self):
        return {"venv": str(self.root / "venv"), "runtime": str(self.root / "rt"),
                "go": str(self.good)}

    def ask(self, stdout="", returncode=0, raises=None, platform="linux"):
        seen = {}

        def run(**kw):
            seen.update(kw)
            if raises:
                raise raises
            return subprocess.CompletedProcess([], returncode, stdout, "sh: go: not found\n")
        with mock.patch.object(contained, "run", side_effect=run), \
                mock.patch("sys.platform", platform), \
                mock.patch.object(runtime_detect, "recorded_node", return_value=None):
            return go_runtime.seat_version(self.settings()), seen

    def test_it_runs_go_version_in_a_sandbox_mounted_as_a_turns_is(self):
        (version, why), seen = self.ask(f"/opt/go/bin/go\n{VERSION}\n")
        self.assertEqual((version, why), ("go1.23.4", ""))
        self.assertEqual((seen["go"], seen["venv"], seen["runtime"], seen["rust"], seen["node"]),
                         (self.good, self.root / "venv", self.root / "rt", None, None))
        self.assertEqual(seen["entry"], ["/bin/sh", "-c", "command -v go && exec go version"])

    def test_the_native_backend_expects_the_roots_own_path(self):
        (version, _), _ = self.ask(f"{self.good}/bin/go\n{VERSION}\n", platform="darwin")
        self.assertEqual(version, "go1.23.4")

    def test_anything_but_this_roots_go_answering_is_a_reason_not_a_version(self):
        for kw, said in (({"stdout": f"/opt/venv/bin/go\n{VERSION}\n"}, "finds /opt/venv/bin/go first"),
                         ({"stdout": "", "returncode": 127}, "did not run in a seat's sandbox (rc 127"),
                         ({"stdout": "/opt/go/bin/go\nhello\n"}, "did not run"),
                         ({"stdout": f"/opt/go/bin/go\n{VERSION}\n", "returncode": 1}, "did not run"),
                         ({"raises": contained.ContainmentUnavailable("no bwrap")},
                          "could not be started"),
                         ({"raises": OSError()}, "could not be started")):
            with self.subTest(said=said):
                (version, why), _ = self.ask(**kw)
                self.assertEqual(version, "")
                self.assertIn(said, why)

    def test_a_root_that_must_not_be_mounted_is_never_probed(self):
        install(self.home)
        with mock.patch.object(contained, "run") as run:
            version, why = go_runtime.seat_version({"go": str(self.home)})
        run.assert_not_called()
        self.assertEqual((version, why), ("", "no usable Go root is recorded"))


class NativeInputs(Base):
    """F7: the native backend's Go mount, PATH and environment, with no macOS needed."""

    def inputs(self, **kw):
        volume = SimpleNamespace(scratch=self.root / "scratch")
        volume.scratch.mkdir(exist_ok=True)
        reads, mapping, env = [], {}, {"PATH": "/usr/bin:/bin", "PYTHONPATH": ""}
        native_backend._inputs(volume, reads, mapping, env, None, None, None, None,
                               kw.get("node"), None, go=kw.get("go"))
        return volume, reads, mapping, env

    def test_no_go_adds_nothing(self):
        _, reads, mapping, env = self.inputs()
        self.assertEqual((reads, mapping, env), ([], {}, {"PATH": "/usr/bin:/bin", "PYTHONPATH": ""}))

    def test_go_is_a_read_root_on_path_with_an_offline_environment_in_the_scratch(self):
        alias = self.root / "current"
        alias.symlink_to(self.good)
        volume, reads, mapping, env = self.inputs(go=alias)
        self.assertEqual(reads, [self.good], "the resolved root is what is readable")
        self.assertEqual(mapping, {"/opt/go": self.good})
        self.assertEqual(env["PATH"], f"{self.good}/bin:/usr/bin:/bin")
        self.assertEqual((env["GOPROXY"], env["GOTOOLCHAIN"], env["GOTELEMETRY"]),
                         ("off", "local", "off"))
        for name in ("GOPATH", "GOCACHE"):
            self.assertEqual(Path(env[name]).parent, volume.scratch)
        self.assertNotIn("GOFLAGS", env, "a vendored tree must keep working")

    def test_a_go_root_that_is_gone_refuses_to_start(self):
        with self.assertRaises(FileNotFoundError):
            self.inputs(go=self.root / "moved")


@unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
class RealSandbox(Base):
    """``seat_version`` in real bubblewrap: a root whose ``go`` runs there is verified with what
    it printed, and one that only looks right from the host is not.

    A system ``go`` under /usr does not excuse this test: /opt/go/bin is ahead of /usr/bin on a
    seat's PATH, so the recorded root's binary is the one found either way. (CI's runner has
    one; an earlier skip for it meant these never ran there.)"""

    def version(self, root: Path):
        for name in ("venv", "rt"):
            (self.root / name).mkdir(exist_ok=True)
        with mock.patch.object(runtime_detect, "recorded_node", return_value=None):
            version, why = go_runtime.seat_version(
                {"venv": str(self.root / "venv"), "runtime": str(self.root / "rt"), "go": str(root)})
        if why.startswith(go_runtime.NOT_STARTED):
            self.skipTest(f"bubblewrap could not start here: {why}")
        return version, why

    def test_a_go_that_runs_at_opt_go_is_verified_with_what_it_printed(self):
        self.assertEqual(self.version(self.good), ("go1.23.4", ""))

    def test_a_go_whose_interpreter_the_sandbox_lacks_is_not_verified(self):
        tool = self.root / "host-only" / "interp"
        tool.parent.mkdir()
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        broken = install(self.root / "sdk2" / "go", f"#!{tool}\necho '{VERSION}'\n")
        self.assertEqual(go_runtime.problem(str(broken)), "", "the host sees nothing wrong")
        version, why = self.version(broken)
        self.assertEqual(version, "")
        self.assertIn("did not run in a seat's sandbox", why)


if __name__ == "__main__":
    unittest.main()
