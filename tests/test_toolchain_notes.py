"""``toolchain_notes``: what the host tells a seat about the Go and Node its checkout uses
(#2837 review, F3 and F4).

* F3: a waiver made ``doctor`` green and told the seat nothing. A waived runtime is now said in
  the seat's query, with the command that confirms it.
* F4: every unvendored ``go.mod`` was told "builds will fail" and "you cannot build or test",
  a standard-library-only module included. Nothing here says a build will fail: the seat is
  told what the host did and to run what runs.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from diaktoros import toolchain_notes as notes, trusted_turn  # noqa: E402

GO = Path("/host/go")
NEVER = ("will fail", "cannot build or test your fix here: check", "Judge by reading")


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.head = self.root / "head"
        self.head.mkdir()

    def write(self, name: str, text: str = "") -> None:
        path = self.head / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def note(self, role="fixer", waived=(), **mounted) -> str:
        return notes.seat_note({"toolchains_waived": list(waived)}, self.head,
                               {"rust": None, "node": None, "go": None, **mounted}, role)


class Reading(Base):
    def test_used_reads_regular_root_markers_and_never_a_link(self):
        self.assertEqual(notes.used(self.head), [])
        self.write("go.mod", "module x\n")
        self.write("package.json", "{}")
        self.write("sub/Cargo.toml")
        self.assertEqual(notes.used(self.head), ["node", "go"])
        (self.head / "Cargo.toml").symlink_to(self.head / "go.mod")
        self.assertEqual(notes.used(self.head), ["node", "go"], "a link is not the manifest")
        (self.head / "Cargo.toml").unlink()
        (self.head / "Cargo.toml").mkdir()
        self.assertEqual(notes.used(self.head), ["node", "go"])

    def test_go_modules_tells_none_from_vendored_from_unvendored(self):
        for text, state in (("module x\n\ngo 1.22\n", "none"),
                            ("module x\ngo 1.22\n// require nothing\n", "none"),
                            ("module x\nrequire example.com/y v1.2.3\n", "unvendored"),
                            ("module x\n\nrequire (\n\texample.com/y v1.2.3\n)\n", "unvendored"),
                            ("module x\n\trequire example.com/y v1.2.3\n", "unvendored")):
            with self.subTest(text=text):
                self.write("go.mod", text)
                self.assertEqual(notes.go_modules(self.head), state)
        self.write("vendor/modules.txt", "# example.com/y v1.2.3\n")
        self.assertEqual(notes.go_modules(self.head), "vendored")
        (self.head / "vendor" / "modules.txt").unlink()
        (self.head / "go.mod").unlink()
        self.assertEqual(notes.go_modules(self.head), "unvendored", "unreadable is the cautious reading")


class MountedGo(Base):
    def test_a_standard_library_only_module_is_told_it_builds(self):
        """F4's probe: a go.mod with no requirements and a main.go importing only fmt."""
        self.write("go.mod", "module example.com/tiny\n\ngo 1.22\n")
        self.write("main.go", 'package main\nimport "fmt"\nfunc main() { fmt.Println("hi") }\n')
        for role in ("fixer", "reviewer", "adjudicator"):
            with self.subTest(role=role):
                note = self.note(role, go=GO)
                self.assertIn("requires no modules", note)
                self.assertIn("its builds run offline", note)
                self.assertIn("report what actually happened", note)
                for never in NEVER:
                    self.assertNotIn(never, note)

    def test_an_unvendored_dependency_is_named_as_the_sandbox_and_the_rest_still_runs(self):
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        note = self.note(go=GO)
        self.assertIn("requires modules that are not vendored", note)
        self.assertIn("missing-module error, which is the sandbox, not the PR", note)
        self.assertIn("only the standard library still build and test", note)
        self.assertIn("say plainly which ones could not run", note)
        for never in NEVER:
            self.assertNotIn(never, note)

    def test_a_vendored_tree_is_told_it_builds(self):
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        self.write("vendor/modules.txt", "# example.com/y v1.2.3\n")
        self.assertIn("vendors its modules", self.note(go=GO))


class Absent(Base):
    def test_a_waived_runtime_is_said_with_the_check_that_settles_it(self):
        """F3: including the probe's own case, a waived Go tree that vendors its modules, which
        got no build-environment note at all."""
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        self.write("vendor/modules.txt", "# example.com/y v1.2.3\n")
        for role, then in (("fixer", "say in your published answers that it is unbuilt"),
                           ("reviewer", "not by itself a reason to request changes"),
                           ("adjudicator", "is not evidence either way")):
            with self.subTest(role=role):
                note = self.note(role, waived=["go"])
                self.assertIn("the operator waived Go for this loop, so the host mounts none", note)
                self.assertIn("run `go version`", note)
                self.assertIn("go by what that shows, not by this note", note)
                self.assertIn(then, note)
                self.assertLess(note.index("Only if it does not answer"), note.index(then),
                                "the unbuilt guidance is conditional on the check failing")

    def test_a_runtime_that_is_neither_mounted_nor_waived_is_said_as_a_host_fact(self):
        self.write("package.json", "{}")
        note = self.note("reviewer")
        self.assertIn("- Node: the host mounts no Node for this turn", note)
        self.assertIn("run `node --version`", note)
        self.assertNotIn("waived", note)

    def test_a_waived_runtime_that_is_mounted_anyway_gets_the_mounted_note(self):
        self.write("go.mod", "module x\n")
        note = self.note(waived=["go"], go=GO)
        self.assertIn("mounted read-only at /opt/go", note)
        self.assertNotIn("waived", note)

    def test_rust_is_left_to_the_dependency_note_unless_it_is_waived(self):
        self.write("Cargo.toml")
        self.assertEqual(self.note(), "")
        self.assertIn("the operator waived Rust", self.note(waived=["rust"]))
        self.assertEqual(self.note(waived=["rust"], rust=Path("/host/rust")), "",
                         "mounted: deps.seat_note covers it")

    def test_a_checkout_that_uses_none_of_them_gets_no_note(self):
        self.write("pyproject.toml")
        self.assertEqual(self.note(waived=["go", "node", "rust"]), "")


class InTheQuery(Base):
    """End to end: the text the seat is actually given, through the turn's own query writer."""

    def query(self, role="reviewer", waived=(), mounted=(("node", None), ("go", None))) -> str:
        path = self.root / "query.txt"
        trusted_turn._write_query(
            path, {"id": "w", "repo": "acme/w", "toolchains_waived": list(waived)},
            SimpleNamespace(role=role), prompt="THE PR RECORD", checkout=self.head,
            root=self.root, prefetched=[], not_exported=[], layout=None, review=None,
            progress=None, observed=None, mounted=mounted, rust=None)
        return path.read_text()

    def test_a_waived_vendored_go_tree_reaches_the_seat_ahead_of_the_pr_record(self):
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        self.write("vendor/modules.txt", "# example.com/y v1.2.3\n")
        text = self.query(waived=["go"])
        self.assertIn("Runtimes (host-checked before this turn):", text)
        self.assertIn("the operator waived Go for this loop", text)
        self.assertLess(text.index("the operator waived Go"), text.index("THE PR RECORD"),
                        "the host's note goes ahead of the PR's own text")

    def test_a_mounted_standard_library_module_is_never_told_it_cannot_build(self):
        self.write("go.mod", "module x\n\ngo 1.22\n")
        text = self.query("fixer", mounted=(("node", None), ("go", GO)))
        self.assertIn("requires no modules", text)
        self.assertNotIn("You cannot build or test", text)
        self.assertNotIn("will fail on missing", text)

    def test_a_checkout_with_no_registry_runtime_and_a_triage_turn_get_no_runtimes_note(self):
        self.write("README.md")
        self.assertNotIn("Runtimes (host-checked", self.query())
        self.write("go.mod", "module x\n")
        self.assertNotIn("Runtimes (host-checked", self.query("triage", waived=["go"]))


if __name__ == "__main__":
    unittest.main()
