"""What ``try`` and the wizard say about language runtimes (#2964).

Step 0 lists what this host gives a reviewer, as information. After the pull request is staged
and before the sandbox starts, the repository's own runtimes are compared with that. The turn
is ``test_try_turn``'s real one behind its stand-ins, driven through the real parser.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import hashlib
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import test_start_command  # noqa: E402
import test_try_command  # noqa: E402
from diaktoros import toolchains  # noqa: E402
from diaktoros.cli import setup_command, try_runtimes  # noqa: E402
from diaktoros.cli.try_output import redactor  # noqa: E402

TOKEN = test_try_command.TOKEN
TARGET = ("--repo", "acme/widgets", "--pr", "7", "--reviewer-profile", "vex")
NO_GO = ("  ! this repository uses Go (go.mod) and none was found for the reviewer: nothing is "
         "mounted at /opt/go; seats run only a go already on their PATH (the venv, a recorded "
         "Node or /usr); no `go` was found on a seat's PATH either. The review still runs. The "
         "reviewer checks for itself (`go version`); if that does not answer, the Go part is "
         "judged by reading, not by building or testing it. `hermes dk setup --go PATH` records "
         "one.\n")


def seat_path(case, commands=()) -> pathlib.Path:
    """Stand in for the system part of a seat's PATH: a directory holding only ``commands``.
    Without it a test would report whatever the machine it runs on has in /usr/bin."""
    temp = tempfile.TemporaryDirectory()
    case.addCleanup(temp.cleanup)
    system = pathlib.Path(temp.name)
    for name in commands:
        (system / name).write_text("#!/bin/sh\n")
        (system / name).chmod(0o755)
    patcher = mock.patch.object(try_runtimes, "SYSTEM", (str(system),))
    patcher.start()
    case.addCleanup(patcher.stop)
    return system


def with_files(turn, files: dict) -> None:
    """Add ``files`` to the root of the tree the fixture's GitHub serves for the head."""
    fx = turn.fx
    for name, body in files.items():
        fx.tree["tree"].append({
            "path": name, "mode": "100644", "type": "blob", "size": len(body),
            "sha": hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()})
    fx.tarball = fx._tarball({"hello.txt": fx.blob, **files})


class Lines(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.settings = {name: str(self.root) for name in ("source", "venv", "runtime")}
        self.system = seat_path(self)

    def test_step_0_lists_every_runtime_in_the_registry_found_or_not(self):
        rust = self.root / f"toolchain-{TOKEN}"
        redact = redactor()
        redact.add(TOKEN)
        lines = try_runtimes.host({**self.settings, "rust": str(rust)}, redact)
        self.assertEqual(lines, [
            "  optional runtimes (none is needed to run a turn; each matters only for a "
            "repository that uses it):",
            f"    ✓ Rust: {self.root}/toolchain-[REDACTED]",
            "    – Node: none. no extra Node runtime; no `node` was found on a seat's PATH either",
            "    – Go: none. nothing is mounted at /opt/go; seats run only a go already on "
            "their PATH (the venv, a recorded Node or /usr); no `go` was found on a seat's PATH "
            "either"])
        self.assertEqual(len(lines) - 1, len(toolchains.REGISTRY), "a new runtime gets a line")

    def test_not_mounted_is_not_none_when_a_seats_path_already_has_it(self):
        """Review F1 on #2968: a Node under /usr is deliberately not mounted, since the
        sandbox sees it. It was reported as none, and the staged warning said the reviewer had
        none, while the reviewer's own prompt told it to run ``node --version`` and build."""
        self.system = seat_path(self, ["node"])
        (self.root / "bin").mkdir()                       # the venv's bin is on the PATH too
        (self.root / "bin" / "go").write_text("#!/bin/sh\n")
        (self.root / "bin" / "go").chmod(0o755)
        redact = redactor()
        self.assertEqual(try_runtimes.host(self.settings, redact)[1:], [
            "    – Rust: none. nothing is mounted at /opt/rust; seats run only a cargo already "
            "on their PATH (the venv, a recorded Node or /usr); no `cargo` was found on a "
            "seat's PATH either",
            f"    ✓ Node: {self.system}/node (on a seat's PATH; nothing extra is mounted)",
            f"    ✓ Go: {self.root}/bin/go (on a seat's PATH; nothing extra is mounted)"])
        for marker in ("package.json", "go.mod"):
            (self.root / marker).write_text("{}\n")
        self.assertEqual(try_runtimes.staged(self.root, self.settings, redact), [
            "  this repository uses Node (package.json): nothing extra is mounted, and the "
            f"reviewer's PATH has {self.system}/node",
            "  this repository uses Go (go.mod): nothing extra is mounted, and the reviewer's "
            f"PATH has {self.root}/bin/go"])
        (self.system / "node").chmod(0o644)               # there, and not a command
        self.assertIn("  ! this repository uses Node (package.json) and none was found",
                      try_runtimes.staged(self.root, self.settings, redact)[0])

    def test_a_runtime_every_turn_needs_here_is_not_listed_as_optional(self):
        """Review F2: on macOS Rust is needed for every turn, and a host that passed step 0
        listed it under "optional runtimes (none is needed to run a turn...)"."""
        settings = {**self.settings, "rust": "/toolchain"}
        with mock.patch.object(try_runtimes.runtime_detect, "rust_required", return_value=True):
            lines = try_runtimes.host(settings, redactor())
        self.assertEqual(lines[:2], [
            "  needed for every turn on this platform, and there: Rust at /toolchain",
            "  optional runtimes (none is needed to run a turn; each matters only for a "
            "repository that uses it):"])
        self.assertEqual([line.split(":")[0].strip("✓– ") for line in lines[2:]], ["Node", "Go"])
        with mock.patch.object(try_runtimes.runtime_detect, "rust_required", return_value=False):
            self.assertEqual(try_runtimes.host(settings, redactor())[1], "    ✓ Rust: /toolchain")

    def test_the_wording_for_none_is_the_one_setup_prints(self):
        self.assertEqual(set(toolchains.WITHOUT), set(toolchains.REGISTRY))
        for key, text in setup_command._OPTIONAL.items():
            self.assertIs(text, toolchains.WITHOUT[key])

    def test_only_a_regular_file_at_the_root_means_the_repository_uses_it(self):
        redact = redactor()
        self.assertEqual(try_runtimes.staged(self.root, self.settings, redact), [])
        (self.root / "sub").mkdir()
        (self.root / "sub" / "go.mod").write_text("module x\n")      # not the root
        (self.root / "Cargo.toml").mkdir()                             # a directory of that name
        (self.root / "package.json").symlink_to(self.root / "sub" / "go.mod")
        self.assertEqual(try_runtimes.staged(self.root, self.settings, redact), [])
        (self.root / "go.mod").write_text("module x\n")
        self.assertEqual(try_runtimes.staged(self.root, self.settings, redact), [NO_GO[:-1]])

    def test_a_runtime_the_host_has_is_said_with_where_and_no_warning(self):
        (self.root / "Cargo.toml").write_text("[package]\n")
        (self.root / "go.mod").write_text("module x\n")
        lines = try_runtimes.staged(self.root, {**self.settings, "rust": "/opt/toolchain"},
                                    redactor())
        self.assertEqual(lines, ["  this repository uses Rust (Cargo.toml): the reviewer has "
                                 "/opt/toolchain", NO_GO[:-1]])


class Try(test_try_command.Command):
    def setUp(self):
        super().setUp()
        self.system = seat_path(self)

    def test_a_runtime_on_the_seats_path_is_not_warned_about_and_the_review_runs(self):
        self.system = seat_path(self, ["node"])
        with_files(self.turn, {"package.json": b"{}\n"})
        code, out = self.dk(*TARGET)
        self.assertEqual(code, 0, out)
        self.assertIn("  this repository uses Node (package.json): nothing extra is mounted, "
                      f"and the reviewer's PATH has {self.system}/node\n", out)
        self.assertNotIn("  ! ", out)
        # What the reviewer is told for the same turn: check it, and build if it answers.
        self.assertIn("run `node --version`. If it answers, build and test",
                      self.turn.seen["query"])

    def test_a_repository_that_uses_a_runtime_this_host_lacks_is_said_before_the_sandbox(self):
        with_files(self.turn, {"go.mod": b"module example.com/x\n"})
        agent, printed = self.turn.agent, []

        def in_the_sandbox(sock):             # what had been printed when the sandbox started
            printed.append(sys.stdout.getvalue())
            return agent(sock)
        self.turn.agent = in_the_sandbox
        code, out = self.dk(*TARGET)
        self.assertEqual(code, 0, out)
        self.assertIn(NO_GO, out)
        self.assertEqual([NO_GO in text for text in printed], [True], "before, not after")
        # The reviewer was told the same, at the start of its turn.
        self.assertIn("go.mod", self.turn.seen["files"])
        self.assertIn("- Go: the host mounts no Go for this turn.", self.turn.seen["query"])
        self.assertEqual([call for call in self.turn.s.calls if "contents" in call[0]], [],
                         "read from the staged tree: no extra GitHub call")

    def test_a_repository_that_uses_none_of_them_gets_no_runtime_line(self):
        code, out = self.dk(*TARGET)
        self.assertEqual(code, 0, out)
        self.assertNotIn("this repository uses", out)
        self.assertNotIn("optional runtimes", out, "step 0's list is the wizard's, not try's")

    def test_one_the_host_has_is_named_without_a_warning(self):
        with_files(self.turn, {"Cargo.toml": b"[package]\nname = \"x\"\n"})
        self.runtime = {**self.turn.settings, "rust": str(self.turn.root / "rust")}
        code, out = self.dk(*TARGET)
        self.assertEqual(code, 0, out)
        self.assertIn(f"  this repository uses Rust (Cargo.toml): the reviewer has "
                      f"{self.turn.root}/rust\n", out)
        self.assertNotIn("  ! ", out)

    def test_a_turn_that_cannot_be_staged_says_nothing_about_runtimes(self):
        with_files(self.turn, {"go.mod": b"module example.com/x\n"})
        self.turn.s.pr["state"] = "closed"
        code, out = self.dk(*TARGET)
        self.assertEqual(code, 1, out)
        self.assertNotIn("this repository uses", out)


class Wizard(test_start_command.Start):
    def setUp(self):
        super().setUp()
        seat_path(self)

    def test_step_0_says_what_blocks_and_lists_the_rest_as_optional(self):
        with_files(self.turn, {"go.mod": b"module example.com/x\n"})
        code, out = self.start(typed=["acme/widgets", TOKEN, "7", "n"])
        self.assertEqual(code, 0, out)
        ready, optional = out.index("  this host can run a sandboxed turn\n"), out.index(
            "  optional runtimes (none is needed to run a turn; each matters only for a "
            "repository that uses it):\n    – Rust: none. ")
        self.assertLess(ready, optional)
        self.assertLess(optional, out.index("\nStep 1. "))
        self.assertIn(NO_GO, out)                         # and step 1: what this one wants
        self.assertLess(out.index("\nStep 1. "), out.index(NO_GO))

    def test_a_host_that_cannot_run_a_turn_stops_before_any_optional_line(self):
        self.c.sandbox_problem = "bubblewrap is not installed"
        code, out = self.start(typed=[])
        self.assertEqual(code, 2, out)
        self.assertIn("bubblewrap is not installed", out)
        self.assertNotIn("optional runtimes", out)
        self.assertNotIn("this host can run a sandboxed turn", out)


for _base, _mine in ((test_try_command.Command, Try), (test_start_command.Start, Wizard)):
    for _name in dir(_base):               # each module runs its own tests
        if _name.startswith("test_") and _name not in vars(_mine):
            setattr(_mine, _name, None)

if __name__ == "__main__":
    unittest.main()
