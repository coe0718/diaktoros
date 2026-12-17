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

from diaktoros import (contained, go_root, go_runtime, native_backend,  # noqa: E402
                       runtime_detect)

REPO = Path(__file__).resolve().parents[1]

VERSION = "go version go1.23.4 linux/amd64"


# A stand-in ``go``: it answers ``go version`` and "builds" silently, as the real one does.
GO = f"#!/bin/sh\ncase \"$1\" in version) echo '{VERSION}';; esac\n"
BUILT = f"/opt/go/bin/go\n{VERSION}\n{go_runtime.BUILT}\n"


def install(root: Path, script: str = GO) -> Path:
    """A Go root: a real ``bin`` holding a real, executable ``go``, and a ``VERSION`` file."""
    (root / "bin").mkdir(parents=True)
    (root / "VERSION").write_text("go1.23.4\ntime 2024-12-01T00:00:00Z\n")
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
        self.hermes = self.home / ".hermes"
        for patch in (mock.patch.object(runtime_detect, "_homes", return_value={self.home}),
                      mock.patch.dict(os.environ, {"HERMES_HOME": str(self.hermes)})):
            patch.start()
            self.addCleanup(patch.stop)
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
        self.assertIn("is the filesystem root", go_root.unsafe(Path("/")))
        self.assertIn("is the filesystem root", go_runtime.problem("/"))
        # The original failure, wherever the tests run: a host whose ``/`` passes every other
        # test (a real /bin holding a real go, even a VERSION file). Only ``unsafe`` stands
        # between that and the whole host at /opt/go, so it alone must refuse.
        with mock.patch.object(go_root, "not_a_distribution", return_value=""), \
                mock.patch.object(go_root, "binary_problem", return_value=""), \
                mock.patch.object(go_runtime, "_resolved", return_value=Path("/bin/go")), \
                mock.patch.object(go_runtime.shutil, "which", return_value="/bin/go"):
            self.assertIn("is the filesystem root", go_runtime.problem("/"))
            self.assertIsNone(go_runtime.detect(), "never auto-detected")
            self.assertIsNone(go_runtime.recorded({"go": "/"}), "never mounted")
        base = {"source": "/s", "venv": "/v", "runtime": "/r"}
        self.assertIsNone(go_runtime.recorded({"go": "/"}))
        self.assertIsNone(runtime_detect.turn_paths({**base, "go": "/"})["go"],
                          "so nothing is bound at /opt/go")
        with mock.patch("sys.platform", "linux"):
            self.assertIn("filesystem root", runtime_detect.problems({**base, "go": "/"})["go"])
        for held in ("/home", "/root", "/etc", "/var", "/Users"):
            with self.subTest(held=held):
                self.assertIn("must never be handed", go_root.unsafe(Path(held)))
        for someone in ("/home/another", "/Users/another"):
            self.assertIn("is a home directory", go_root.unsafe(Path(someone)))
        self.assertEqual(go_root.unsafe(Path("/home/another/sdk/go")), "",
                         "an install inside a home is that install, not the home")
        store = self.root / "srv" / "hermes"
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(store)}):
            self.assertIn("which holds credentials", go_root.unsafe(store))
            self.assertIn("must never be handed", go_root.unsafe(store.parent))
            self.assertEqual(go_root.unsafe(store.parent / "go"), "")
        # Node's helper really does exempt these two: the rule Go must not inherit.
        self.assertFalse(runtime_detect._node_root_is_unsafe(Path("/")))
        self.assertEqual(go_root.unsafe(Path("/usr")), "",
                         "/usr holds no home and a seat already sees it: not this rule's concern")
        self.assertEqual(go_root.unsafe(self.good), "")
        for store in (".ssh", ".config", ".gnupg", ".aws", ".hermes"):
            self.assertIn("which holds credentials", go_root.unsafe(self.home / store))
        for container in (".local", ".cache", ".local/share"):
            self.assertIn("credential or state store", go_root.unsafe(self.home / container))

    def test_nothing_inside_a_credential_store_is_a_go_root(self):
        """F10: the rule refused a root equal to or containing the Hermes home and accepted one
        *inside* it. ``~/.hermes/profiles/default`` with a real ``bin/go`` was detected,
        recorded and bound whole, profile credentials included."""
        profile = install(self.hermes / "profiles" / "default")
        (profile / "auth.json").write_text("fixture secret\n")
        deep = install(self.home / ".config" / "tool" / "go")
        for root in (profile, self.hermes / "profiles", deep, self.home / ".ssh" / "x"):
            with self.subTest(root=str(root.relative_to(self.home))):
                self.assertIn("which holds credentials", go_root.unsafe(root))
        for root in (profile, deep):
            self.assertIn("never inside a credential store", go_runtime.problem(str(root)))
            self.assertIsNone(go_runtime.recorded({"go": str(root)}))
            with mock.patch.object(go_runtime, "SYSTEM_GO", self.root / "no" / "go"), \
                    mock.patch.object(go_runtime.shutil, "which",
                                      return_value=str(root / "bin" / "go")):
                self.assertIsNone(go_runtime.detect(), "never auto-detected")
        elsewhere = self.root / "srv" / "hermes-home"
        inside = install(elsewhere / "toolchains" / "go")
        with mock.patch.dict(os.environ, {"HERMES_HOME": str(elsewhere)}):
            self.assertIn("which holds credentials", go_root.unsafe(inside),
                          "wherever HERMES_HOME points")
        self.assertEqual(go_root.unsafe(inside), "", "and only while it is the Hermes home")
        for legitimate in (self.home / "sdk" / "go1.23.4", self.home / "go",
                           self.home / ".local" / "share" / "mise" / "installs" / "go" / "1.23.4",
                           self.home / ".asdf" / "installs" / "golang" / "1.23.4" / "go",
                           Path("/usr/local/go"), Path("/usr/lib/go-1.22"), Path("/opt/go")):
            with self.subTest(legitimate=str(legitimate)):
                self.assertEqual(go_root.unsafe(legitimate), "",
                                 "a real install's own directory is not refused")

    def test_a_directory_with_a_bin_go_is_not_thereby_a_go_distribution(self):
        """The test that does not depend on naming every place a secret can live: a Go root has
        a top-level VERSION file naming a go release. A home or a profile directory does not."""
        self.assertEqual(go_root.not_a_distribution(self.good), "")
        for name, make in (("no VERSION", lambda r: (r / "VERSION").unlink()),
                           ("not a release", lambda r: (r / "VERSION").write_text("1.0\n")),
                           ("empty", lambda r: (r / "VERSION").write_text("")),
                           ("a directory", lambda r: ((r / "VERSION").unlink(),
                                                      (r / "VERSION").mkdir())),
                           ("a link", lambda r: ((r / "VERSION").unlink(), (r / "VERSION")
                                                 .symlink_to(self.good / "VERSION")))):
            with self.subTest(name=name):
                root = install(self.root / f"plain-{name.replace(' ', '-')}")
                make(root)
                self.assertIn("not a Go distribution", go_runtime.problem(str(root)))
                self.assertIsNone(go_runtime.recorded({"go": str(root)}))
        for release in ("go1.23.4", "go1.24rc1", "go1.22.0 linux/amd64"[:8], "go1.25-devel_abc123"):
            (self.good / "VERSION").write_text(release + "\n")
            self.assertEqual(go_root.not_a_distribution(self.good), "", release)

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
        profile = install(self.hermes / "profiles" / "default")
        for recorded in ("/", str(self.home), str(alias), str(self.home.parent), str(profile)):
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
        self.assertIn(("--ro-bind", str(self.good), "/opt/go"), list(zip(argv, argv[1:], argv[2:], strict=False)))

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
                (root / "VERSION").write_text("go1.23.4\n")
                (root / "bin").mkdir()
                (root / "libexec").mkdir()
                shutil.copy(self.good / "bin" / "go", root / "libexec" / "go")
                (root / "bin" / "go").symlink_to(target(root))
            return make
        for name, make in (
                ("an absolute link out of the root", linked_binary(lambda r: outside / "bin" / "go")),
                ("an absolute link back into the root", linked_binary(lambda r: r / "libexec" / "go")),
                ("a relative link", linked_binary(lambda r: "../libexec/go")),
                ("bin itself is a link", lambda r: ((r / "VERSION").write_text("go1.23.4\n"),
                                                    (r / "bin").symlink_to(outside / "bin")))):
            with self.subTest(name=name):
                self.assertIn("reached through a link", root_with(make))

        def not_executable(root):
            root.rmdir()
            install(root)
            (root / "bin" / "go").chmod(0o644)
        self.assertIn("is not executable", root_with(not_executable))
        def bare(make):
            def built(root):
                (root / "VERSION").write_text("go1.23.4\n")
                make(root)
            return built
        self.assertIn("does not exist", root_with(bare(lambda r: (r / "bin").mkdir())))
        self.assertIn("does not exist",
                      root_with(bare(lambda r: (r / "bin" / "go").mkdir(parents=True))))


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
        no_version = install(self.root / "tools")
        (no_version / "VERSION").unlink()
        self.assertIsNone(self.detect(nothing, no_version / "bin" / "go"),
                          "a bin/go in a directory that is not a Go distribution")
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

    def test_it_builds_in_a_sandbox_mounted_as_a_turns_is(self):
        (version, why), seen = self.ask(BUILT)
        self.assertEqual((version, why), ("go1.23.4", ""))
        self.assertEqual((seen["go"], seen["venv"], seen["runtime"], seen["rust"], seen["node"]),
                         (self.good, self.root / "venv", self.root / "rt", None, None))
        self.assertEqual(seen["entry"], ["/bin/sh", "-c", go_runtime.PROBE])
        self.assertEqual(seen["timeout"], go_runtime.PROBE_TIMEOUT)
        self.assertGreaterEqual(go_runtime.PROBE_TIMEOUT, 60, "a cold build, not a version print")
        (version, why), _ = self.ask(BUILT.replace(go_runtime.BUILT, "go: a warning\n" + go_runtime.BUILT))
        self.assertEqual((version, why), ("go1.23.4", ""), "a warning does not unbuild it")

    def test_the_native_backend_expects_the_roots_own_path(self):
        (version, _), _ = self.ask(f"{self.good}/bin/go\n{VERSION}\n{go_runtime.BUILT}\n",
                                   platform="darwin")
        self.assertEqual(version, "go1.23.4")

    def test_anything_but_this_roots_go_answering_is_a_reason_not_a_version(self):
        for kw, said in (({"stdout": BUILT.replace("/opt/go/", "/opt/venv/")},
                          "finds /opt/venv/bin/go first"),
                         ({"stdout": "", "returncode": 127}, "did not run in a seat's sandbox (rc 127"),
                         ({"stdout": "/opt/go/bin/go\nhello\n"}, "did not run"),
                         ({"stdout": f"/opt/go/bin/go\nhello\n{go_runtime.BUILT}\n"}, "did not run"),
                         ({"raises": contained.ContainmentUnavailable("no bwrap")},
                          "could not be started"),
                         ({"raises": OSError()}, "could not be started")):
            with self.subTest(said=said):
                (version, why), _ = self.ask(**kw)
                self.assertEqual(version, "")
                self.assertIn(said, why)

    def test_a_go_that_runs_but_does_not_build_is_a_reason_not_a_version(self):
        """#2851: ``go version`` needs the binary alone. Verified means a build ran: anything
        short of the build's own marker, alone and with a zero exit, is not a version."""
        std = "main.go:3:8: package fmt is not in std (/opt/go/src/fmt)"
        head = f"/opt/go/bin/go\n{VERSION}\n"
        for kw, said in (({"stdout": head + std + "\npackage x: cannot find package\n",
                           "returncode": 1}, f"(rc 1: {std})"),
                         ({"stdout": head, "returncode": 96}, "(rc 96)"),
                         ({"stdout": head}, "(rc 0)"),
                         ({"stdout": head + go_runtime.BUILT + "\n", "returncode": 1}, "(rc 1)"),
                         ({"stdout": head + go_runtime.BUILT + "\ntrailing\n"},
                          "(rc 0)"),
                         ({"stdout": head + "\x1b[31m" + "x" * 400 + "\n", "returncode": 1},
                          "(rc 1: [31m" + "x" * 156 + ")")):
            with self.subTest(said=said):
                (version, why), _ = self.ask(**kw)
                self.assertEqual(version, "")
                self.assertIn("go1.23.4 runs in a seat's sandbox, but a program importing only "
                              "the standard library did not build there", why)
                self.assertTrue(why.endswith(said), why)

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
        broken = install(self.root / "sdk2" / "go", GO.replace("/bin/sh", str(tool)))
        self.assertEqual(go_runtime.problem(str(broken)), "", "the host sees nothing wrong")
        version, why = self.version(broken)
        self.assertEqual(version, "")
        self.assertIn("did not run in a seat's sandbox", why)


def real_go() -> Path | None:
    """A real Go distribution on this machine (CI's runner has one), or ``None``."""
    found = shutil.which("go")
    for binary in (*([Path(found)] if found else []), *sorted(Path("/usr/local").glob("go*/bin/go"))):
        root = binary.resolve().parent.parent
        if (root / "src" / "fmt").is_dir() and (root / "pkg" / "tool").is_dir():
            return root
    return None


def link_tree(src: Path, dst: Path) -> None:
    """Copy a tree as hard links where the filesystem allows, as files where it does not."""
    def link(a, b):
        try:
            os.link(a, b)
        except OSError:
            shutil.copy2(a, b)
    shutil.copytree(src, dst, copy_function=link, symlinks=True)


@unittest.skipUnless(real_go(), "needs a real Go distribution")
class RealGo(Base):
    """#2851, with a real Go: ``go version`` is not a build. ``split`` is a real distribution
    whose ``src`` is a link that leads nowhere, the shape a root has at ``/opt/go`` when its
    tree is split across the host and linked together: its binary runs, ``problem`` sees nothing
    wrong, and it cannot compile ``fmt``."""

    def setUp(self):
        super().setUp()
        self.real = real_go()
        self.split = self.root / "split" / "go"
        self.split.mkdir(parents=True)
        for name in ("bin", "pkg"):
            link_tree(self.real / name, self.split / name)
        for name in ("VERSION", "go.env"):
            shutil.copy2(self.real / name, self.split / name)
        (self.split / "src").symlink_to("../moved/src")
        for name in ("venv", "rt"):
            (self.root / name).mkdir()

    def settings(self, root: Path) -> dict:
        return {"venv": str(self.root / "venv"), "runtime": str(self.root / "rt"), "go": str(root)}

    def on_the_host(self, root: Path):
        """``seat_version`` with the probe run by /bin/sh here, the root at its own path: the
        probe and the reading of its answer, with no sandbox needed."""
        scratch = Path(tempfile.mkdtemp(dir=self.root))
        env = {"PATH": f"{root}/bin:/usr/bin:/bin", "HOME": str(scratch), "TMPDIR": str(scratch),
               "GOPATH": str(scratch / "go"), "GOCACHE": str(scratch / "go-build"),
               "GOPROXY": "off", "GOTOOLCHAIN": "local", "GOTELEMETRY": "off"}

        def run(**kw):
            return subprocess.run(kw["entry"], env=env, capture_output=True, timeout=kw["timeout"])
        with mock.patch.object(contained, "run", side_effect=run), \
                mock.patch.object(contained, "GO_MOUNT", str(root)), \
                mock.patch.object(runtime_detect, "recorded_node", return_value=None):
            return go_runtime.seat_version(self.settings(root))

    def in_bubblewrap(self, root: Path):
        if not shutil.which("bwrap"):
            self.skipTest("needs bubblewrap")
        with mock.patch.object(runtime_detect, "recorded_node", return_value=None):
            version, why = go_runtime.seat_version(self.settings(root))
        if why.startswith(go_runtime.NOT_STARTED):
            self.skipTest(f"bubblewrap could not start here: {why}")
        return version, why

    def check(self, ask):
        version, why = ask(self.real)
        self.assertEqual(why, "")
        self.assertEqual(version, (self.real / "VERSION").read_text().split()[0])
        self.assertEqual(go_runtime.problem(str(self.split)), "", "the host sees nothing wrong")
        self.assertEqual(subprocess.run([self.split / "bin" / "go", "version"],
                                        capture_output=True).returncode, 0, "and its go runs")
        version, why = ask(self.split)
        self.assertEqual(version, "")
        self.assertIn("did not build there", why)
        self.assertIn("package fmt is not in std", why)

    def test_the_probe_builds_with_a_real_root_and_not_with_one_that_has_no_source(self):
        self.check(self.on_the_host)

    def test_in_a_real_sandbox_a_root_with_no_source_at_opt_go_is_not_verified(self):
        self.check(self.in_bubblewrap)


@unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
class RealBind(Base):
    """F10, at the real bind: a profile directory inside the Hermes home, holding a real
    ``bin/go`` and a credential. A real bubblewrap turn-shaped sandbox, mounted with what the
    runtime file's ``go`` resolves to, must not be able to read that credential at /opt/go."""

    def test_a_profile_recorded_as_the_go_root_is_not_readable_in_the_sandbox(self):
        profile = install(self.hermes / "profiles" / "default")
        (profile / "auth.json").write_text("fixture secret\n")
        go = runtime_detect.turn_paths({"source": "/s", "venv": "/v", "runtime": "/r",
                                        "go": str(profile)})["go"]
        dirs = {}
        for name in ("code", "venv", "runtime", "home", "work"):
            dirs[name] = self.root / f"real-{name}"
            dirs[name].mkdir()
        query = self.root / "real-query"
        query.write_text("q\n")
        try:
            done = contained.run(code=dirs["code"], venv=dirs["venv"], runtime=dirs["runtime"],
                                 home=dirs["home"], checkout=dirs["work"], rust=None, go=go,
                                 query=query, checkout_writable=False, timeout=60,
                                 entry=["/bin/sh", "-c", "cat /opt/go/auth.json; ls /opt/go"])
        except (OSError, subprocess.SubprocessError) as exc:
            self.skipTest(f"bubblewrap could not start here: {exc}")
        out = done.stdout.decode(errors="replace") if isinstance(done.stdout, bytes) else done.stdout
        self.assertNotIn("fixture secret", out or "")
        self.assertNotEqual(done.returncode, 0, "there is no /opt/go to read")


_ISOLATED = r"""
import json, os, sys, tempfile
sys.path.insert(0, "/work")
from pathlib import Path
from diaktoros import contained, go_root, go_runtime, runtime_detect
go_runtime.SYSTEM_GO = Path("/nonexistent/go/bin/go")
if os.environ.get("DK_MUTATE") == "node-helper":      # the rule F9 replaced, put back
    go_root.unsafe = lambda root: ("unsafe" if runtime_detect._node_root_is_unsafe(root) else "")
    go_root.not_a_distribution = lambda root: ""       # as it was: no identity test either
base = Path(tempfile.mkdtemp())
dirs = {}
for name in ("code", "venv", "runtime", "home", "checkout"):
    dirs[name] = base / name
    dirs[name].mkdir()
(base / "query").write_text("q\n")
settings = {"source": "/s", "venv": "/v", "runtime": "/r", "go": "/"}
go = runtime_detect.turn_paths(settings)["go"]
argv = contained.command(**dirs, rust=None, query=base / "query", entry=["/bin/true"],
                         checkout_writable=False, go=go)
binds = [argv[i:i + 3] for i, a in enumerate(argv) if a == "--ro-bind" and argv[i + 2] == "/opt/go"]
print(json.dumps({"real_bin": not Path("/bin").is_symlink() and Path("/bin/go").is_file(),
                  "secret": Path("/home/agent/secret").read_text(),
                  "problem": go_runtime.problem("/"),
                  "detected": str(go_runtime.detect()), "recorded": str(go), "binds": binds}))
"""


def isolated_python(executable: str = sys.executable) -> tuple[str, list[str]]:
    """The interpreter to run inside an isolated filesystem, and the prefixes to bind for it.

    ``executable`` is often a venv's ``bin/python``, an absolute link to a runtime installed
    somewhere else entirely (#2837 review, F11: ``/opt/venv/bin/python`` linking into a Python
    under the Hermes home). Binding the venv would bind a dangling link. So the link is followed
    to the real interpreter, that file is what is run, and its own prefix is what is bound: the
    script needs the standard library only, never the venv's packages. A prefix under ``/usr``
    is already there."""
    real = Path(os.path.realpath(executable))
    prefixes = {real.parents[1], Path(os.path.realpath(sys.base_prefix))}
    binds = sorted(str(prefix) for prefix in prefixes
                   if prefix != Path("/usr") and Path("/usr") not in prefix.parents)
    return str(real), binds


class IsolatedPython(Base):
    """F11: the fixture's interpreter, on any host, for the layouts a test runner really has."""

    def test_a_venv_python_linking_into_a_runtime_elsewhere_is_followed_to_that_runtime(self):
        runtime = self.root / "runtimes" / "cpython-3.11" / "bin"
        runtime.mkdir(parents=True)
        (runtime / "python3.11").write_text("#!/bin/sh\n")
        venv = self.root / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(runtime / "python3.11")        # absolute, out of the venv
        real, binds = isolated_python(str(venv / "python"))
        self.assertEqual(real, str(runtime / "python3.11"), "the real file is what is run")
        self.assertIn(str(runtime.parent), binds, "and its own prefix is what is bound")
        self.assertNotIn(str(venv.parent), binds, "the venv is a dangling link in there")
        chained = self.root / "venv2" / "bin"
        chained.mkdir(parents=True)
        (chained / "python3").symlink_to(venv / "python")           # a link to a link
        (chained / "python").symlink_to("python3")                  # and a relative one
        self.assertEqual(isolated_python(str(chained / "python"))[0], str(runtime / "python3.11"))

    def test_a_system_interpreter_needs_no_extra_bind_for_itself(self):
        with mock.patch.object(sys, "base_prefix", "/usr"):
            real, binds = isolated_python("/usr/bin/true")
        self.assertEqual(binds, [], "/usr is already bound whole")
        self.assertTrue(real.startswith("/usr/"))

    def test_this_runners_own_interpreter_resolves_to_a_real_file_inside_a_bound_prefix(self):
        real, binds = isolated_python()
        self.assertTrue(Path(real).is_file() and not Path(real).is_symlink())
        self.assertTrue(real.startswith("/usr/") or any(real.startswith(b + "/") for b in binds))


@unittest.skipUnless(shutil.which("bwrap"), "needs bubblewrap")
class IsolatedFilesystem(Base):
    """F9 as it was reproduced: a real filesystem, built by bubblewrap, whose ``/bin`` is a real
    directory holding a real, executable ``go``, with a home beside it. The plugin's own
    functions run inside it. ``/`` must be refused, not detected, and never bound; and with the
    old rule put back (``DK_MUTATE``) the same run must show the exposure, so this test is
    known to see it."""

    def run_inside(self, mutate: str = "", executable: str = sys.executable) -> dict:
        go = self.root / "fixture-go"
        go.write_text("#!/bin/sh\necho 'go version go1.23.4 linux/amd64'\n")
        go.chmod(0o755)
        secret = self.root / "fixture-secret"
        secret.write_text("fixture secret\n")
        script = self.root / "inside.py"
        script.write_text(_ISOLATED)
        argv = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr"]
        for name in ("lib", "lib64", "lib32", "sbin"):          # merged-/usr hosts link these
            host = Path("/") / name
            if host.is_symlink():
                argv += ["--symlink", os.readlink(host), str(host)]
            elif host.is_dir():
                argv += ["--ro-bind", str(host), str(host)]
        python, prefixes = isolated_python(executable)
        for prefix in prefixes:                                 # a toolcache or standalone runtime
            argv += ["--ro-bind", prefix, prefix]
        argv += ["--ro-bind", "/etc", "/etc", "--proc", "/proc", "--dev", "/dev",
                 "--tmpfs", "/tmp", "--dir", "/bin", "--ro-bind", str(go), "/bin/go",
                 "--dir", "/home/agent", "--ro-bind", str(secret), "/home/agent/secret",
                 "--ro-bind", str(REPO), "/work", "--ro-bind", str(script), "/inside.py",
                 "--setenv", "HOME", "/home/agent", "--setenv", "PATH", "/bin",
                 "--setenv", "HERMES_HOME", "/home/agent/.hermes",
                 "--setenv", "DK_MUTATE", mutate, "--chdir", "/tmp",
                 "--", python, "-I", "/inside.py"]
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        if done.returncode != 0 and not done.stdout.strip():
            if "namespace" in done.stderr.lower() or "permitted" in done.stderr.lower():
                self.skipTest(f"no unprivileged namespaces here: {done.stderr.strip()[:200]}")
            self.fail(f"the isolated filesystem did not run (rc {done.returncode}): "
                      f"{done.stderr.strip()[-600:]}")
        import json
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_a_real_bin_go_never_makes_the_filesystem_root_a_go_root(self):
        seen = self.run_inside()
        self.assertTrue(seen["real_bin"], "the fixture is a real /bin holding a real go")
        self.assertEqual(seen["secret"], "fixture secret\n", "and a home worth protecting")
        self.assertIn("is the filesystem root", seen["problem"])
        self.assertEqual((seen["detected"], seen["recorded"], seen["binds"]),
                         ("None", "None", []))

    def test_it_runs_from_a_venv_whose_python_is_an_absolute_link_to_a_runtime_elsewhere(self):
        """F11: the layout an ordinary Hermes venv has. The fixture must run, and show the same
        refusal, when the runner's interpreter is such a link."""
        venv = self.root / "venv" / "bin"
        venv.mkdir(parents=True)
        (venv / "python").symlink_to(os.path.realpath(sys.executable))
        seen = self.run_inside(executable=str(venv / "python"))
        self.assertTrue(seen["real_bin"])
        self.assertIn("is the filesystem root", seen["problem"])
        self.assertEqual((seen["detected"], seen["recorded"], seen["binds"]), ("None", "None", []))

    def test_this_filesystem_shows_the_exposure_when_the_old_rule_is_put_back(self):
        seen = self.run_inside("node-helper")
        self.assertTrue(seen["real_bin"])
        self.assertEqual((seen["problem"], seen["detected"], seen["recorded"]), ("", "/", "/"),
                         "the reproduction: with Node's exemption, / is accepted and detected")
        self.assertEqual(seen["binds"], [["--ro-bind", "/", "/opt/go"]],
                         "and the whole host would be bound")


if __name__ == "__main__":
    unittest.main()
