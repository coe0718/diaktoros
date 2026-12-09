"""Whether a runtime is on a seat's PATH, answered for the sandbox and not for this host (#2964).

A runtime with nothing mounted for it may still be there: in the venv's ``bin``, in the ``bin``
of another runtime that is mounted, or in the system's. ``try_runtimes.on_path`` follows the
sandbox's own PATH and mounts, and follows a link the way the sandbox would.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from test_try_runtimes import command, seat_path  # noqa: E402
from diaktoros.cli import try_runtimes  # noqa: E402
from diaktoros.cli.try_output import redactor  # noqa: E402


class SeatPath(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = pathlib.Path(temp.name).resolve()
        self.root, self.code = self.base / "venv", self.base / "code"     # the venv, the source
        self.root.mkdir()
        self.settings = {"venv": str(self.root), "source": str(self.code),
                         "runtime": str(self.base / "runtime")}
        self.system = seat_path(self)

    def test_not_mounted_is_not_none_when_a_seats_path_already_has_it(self):
        """Review F1 on #2968: a Node under /usr is deliberately not mounted, since the
        sandbox sees it. It was reported as none, and the staged warning said the reviewer had
        none, while the reviewer's own prompt told it to run ``node --version`` and build."""
        self.system = seat_path(self, ["node"])
        command(self.root / "bin" / "go")                 # the venv's bin is on the PATH too
        redact = redactor()
        self.assertEqual(try_runtimes.host(self.settings, redact)[1:], [
            "    – Rust: none. nothing is mounted at /opt/rust; seats run only a cargo already "
            "on their PATH (the venv, a recorded Node or /usr); no `cargo` was found on a "
            "seat's PATH either. For a repository that uses Rust, the reviewer checks for "
            "itself (`cargo --version`); if that does not answer, the Rust part is judged by "
            "reading, not by building or testing it.",
            f"    ✓ Node: {self.system}/usr/bin/node (on a seat's PATH; nothing extra is "
            "mounted)",
            f"    ✓ Go: {self.root}/bin/go (on a seat's PATH; nothing extra is mounted)"])
        for marker in ("package.json", "go.mod"):
            (self.root / marker).write_text("{}\n")
        self.assertEqual(try_runtimes.staged(self.root, self.settings, redact), [
            "  this repository uses Node (package.json): nothing extra is mounted, and the "
            f"reviewer's PATH has {self.system}/usr/bin/node",
            "  this repository uses Go (go.mod): nothing extra is mounted, and the reviewer's "
            f"PATH has {self.root}/bin/go"])
        (self.system / "usr" / "bin" / "node").chmod(0o644)   # there, and not a command
        self.assertIn("  ! this repository uses Node (package.json) and none was found",
                      try_runtimes.staged(self.root, self.settings, redact)[0])

    def test_a_command_in_another_mounted_runtimes_bin_is_on_the_seats_path(self):
        """Round 2, F1: the sandbox's PATH also has the ``bin`` of each runtime that is
        mounted. A ``go`` shipped inside the recorded Node was reported as not found."""
        node = self.root / "node-root"
        command(node / "bin" / "node")
        command(node / "bin" / "go")
        (self.root / "go.mod").write_text("module x\n")
        with mock.patch.object(try_runtimes.runtime_detect, "turn_paths",
                               return_value={"rust": None, "node": node, "go": None}):
            self.assertEqual(try_runtimes.staged(self.root, self.settings, redactor()), [
                "  this repository uses Go (go.mod): nothing extra is mounted, and the "
                f"reviewer's PATH has {node}/bin/go"])
            self.assertIn(f"    ✓ Go: {node}/bin/go (on a seat's PATH; nothing extra is mounted)",
                          try_runtimes.host(self.settings, redactor()))

    def test_a_link_is_followed_as_the_sandbox_follows_it_not_as_this_host_does(self):
        """Round 2, F3: ``venv/bin/go`` linking to an executable outside every mount resolves
        here and not in the sandbox, where that path does not exist. It hid the warning."""
        (self.root / "go.mod").write_text("module x\n")
        (self.root / "bin").mkdir()
        link, redact = self.root / "bin" / "go", redactor()
        outside = tempfile.TemporaryDirectory()
        self.addCleanup(outside.cleanup)
        real = command(pathlib.Path(outside.name) / "go")
        usr_go = command(self.system / "usr" / "lib" / "go" / "bin" / "go")
        (self.system / "alternatives" / "go").symlink_to("/usr/lib/go/bin/go")
        cases = (                                         # target, and whether a seat can run it
            (str(real), False),                           # an absolute path no mount holds
            ("../../" + real.name, False),                # relative, and out of the venv
            ("/usr/lib/go/bin/go", True),                 # absolute, inside the sandbox's /usr
            ("/etc/alternatives/go", True),               # a second link, through a mount
            ("../lib/go", True),                          # relative, inside the venv
            ("go", False),                                # a loop
            ("../tools/go", False),                       # through a directory that leaves
            (str(self.root / "lib" / "go"), False),       # this host's path into the venv: a
                                                          # seat has the venv at /opt/venv only
            (str(self.base / "runtime" / "go"), True),    # the runtime directory keeps its path
            ("/usr/lib/go/bin", False))                   # a directory, not a command
        command(self.root / "lib" / "go")
        command(self.base / "runtime" / "go")
        (self.root / "tools").symlink_to(outside.name)    # a directory link out of the venv
        for target, runs in cases:
            link.unlink(missing_ok=True)
            link.symlink_to(target)
            line = try_runtimes.staged(self.root, self.settings, redact)[0]
            self.assertEqual(line.startswith("  ! "), not runs, (target, line))
            self.assertEqual(f"reviewer's PATH has {link}" in line, runs, (target, line))
        self.assertTrue(usr_go.exists() and real.exists())

    def test_a_directory_on_the_way_is_followed_inside_the_sandbox_too(self):
        """Round 3, F3: only the command's own link was followed the sandbox's way. With
        ``venv/bin`` itself a link to this host's path of the source checkout, the host found
        the command there and it counted, because that file sits inside a mount's source.
        The sandbox has the source at /opt/code only, so for a seat the link leads nowhere.
        A loop in that directory raised out of the lookup."""
        (self.root / "go.mod").write_text("module x\n")
        command(self.code / "bin" / "go")
        command(self.root / "tools" / "go")
        elsewhere = self.base / "venv-real"
        cases = (                                         # what venv/bin is, and whether it runs
            (str(self.code / "bin"), False),              # this host's path of the source
            ("/opt/code/bin", True),                      # the same directory, where a seat has it
            ("tools", True),                              # relative, inside the venv
            ("../code/bin", True),                        # /opt/venv/../code/bin: siblings there too
            ("../../code/bin", False),                    # /code/bin: nothing is mounted there
            ("bin", False),                               # a loop: not found, and no exception
            ("/opt/venv/bin", False))                     # a loop through the mount
        link = self.root / "bin"
        for target, runs in cases:
            link.unlink(missing_ok=True)
            link.symlink_to(target)
            line = try_runtimes.staged(self.root, self.settings, redactor())[0]
            self.assertEqual(line.startswith("  ! "), not runs, (target, line))
            self.assertEqual("reviewer's PATH has" in line, runs, (target, line))
            self.assertEqual(try_runtimes.host(self.settings, redactor())[-1].startswith(
                "    ✓ Go: "), runs, target)
        # A tree that cannot be read is "not found": the warning, never an exception.
        with mock.patch.object(try_runtimes.os, "readlink", side_effect=PermissionError(13, "no")):
            self.assertTrue(try_runtimes.staged(self.root, self.settings, redactor())[0]
                            .startswith("  ! "))
        # A venv that is itself reached through a link: bubblewrap binds what it resolves to.
        link.unlink()
        self.root.rename(elsewhere)
        self.root.symlink_to(elsewhere)
        command(elsewhere / "bin" / "go")
        self.assertIn(f"reviewer's PATH has {elsewhere}/bin/go",
                      try_runtimes.staged(self.root, self.settings, redactor())[0])

    def test_on_macos_a_command_counts_only_if_the_seat_may_read_what_it_really_is(self):
        """Round 4, F4: a native seat runs on the host's own paths, and the lookup was the
        host's. But Seatbelt denies by default: ``venv/bin/go`` linking to an executable
        outside the roots a turn is given was reported as there, and hid the warning."""
        (self.root / "go.mod").write_text("module x\n")
        system = self.base / "system"
        node, outside = self.base / "node-root", command(self.base / "elsewhere" / "go")
        command(node / "bin" / "node")
        link = self.root / "bin" / "go"
        link.parent.mkdir()
        plain = self.root / "lib" / "notes"
        plain.parent.mkdir()
        plain.write_text("not a command\n")
        cases = (                                         # what venv/bin/go is, and whether it runs
            (str(outside), False),                        # a file outside every readable root
            (str(command(self.root / "lib" / "go")), True),          # inside the venv
            (str(command(self.code / "tools" / "go")), True),        # inside the source
            (str(command(self.base / "runtime" / "go")), True),      # inside the runtime dir
            (str(command(node / "libexec" / "go")), True),           # inside a mounted runtime
            (str(command(system / "usr" / "bin" / "go")), True),     # a system tree seats read
            (str(command(self.base / "venv-other" / "go")), False),  # a sibling named alike
            (str(plain), False),                          # readable, and not a command
            (str(self.base / "nothing"), False),          # dangling
            ("go", False))                                # a loop
        with mock.patch.object(try_runtimes.sys, "platform", "darwin"), \
                mock.patch.object(try_runtimes, "NATIVE_READS", (str(system / "usr" / "bin"),)), \
                mock.patch.object(try_runtimes, "NATIVE_PATH", (str(system / "usr" / "bin"),)), \
                mock.patch.object(try_runtimes.runtime_detect, "turn_paths",
                                  return_value={"rust": None, "node": node, "go": None}):
            for target, runs in cases:
                link.unlink(missing_ok=True)
                link.symlink_to(target)
                (system / "usr" / "bin" / "go").unlink(missing_ok=True)   # only through the link
                if target.startswith(str(system)):
                    command(pathlib.Path(target))
                line = try_runtimes.staged(self.root, self.settings, redactor())[0]
                self.assertEqual(line.startswith("  ! "), not runs, (target, line))
                self.assertEqual(f"reviewer's PATH has {link}" in line, runs, (target, line))
            link.unlink()                                 # and with no link: the system's own
            command(system / "usr" / "bin" / "go")
            self.assertIn(f"reviewer's PATH has {system}/usr/bin/go",
                          try_runtimes.staged(self.root, self.settings, redactor())[0])
            command(node / "bin" / "go")                  # a mounted runtime's bin comes first
            self.assertIn(f"    ✓ Go: {node}/bin/go (on a seat's PATH; nothing extra is mounted)",
                          try_runtimes.host(self.settings, redactor()))


if __name__ == "__main__":
    unittest.main()
