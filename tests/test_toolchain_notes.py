"""``toolchain_notes``: what the host tells a seat about the Go and Node its checkout uses
(#2837 review, F3 and F4).

* F3: a waiver made ``doctor`` green and told the seat nothing. A waived runtime is now said in
  the seat's query, with the command that confirms it.
* F4: every unvendored ``go.mod`` was told "builds will fail" and "you cannot build or test",
  a standard-library-only module included. Nothing here says a build will fail: the seat is
  told what the host did and to run what runs.
* F8: the replacement decided things too. It called any missing-module error "the sandbox, not
  the PR", said any ``vendor/modules.txt`` means builds run offline, and told a fixer with no
  Node that it could not build its fix at all, Go included. The note now says what the host
  read and what it did not check, decides no cause, and scopes each runtime to itself.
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
# Verdicts the host has no standing to give (F4, F8): that a build fails or succeeds, whose
# fault a failure is, and anything about the whole fix when only one runtime is absent.
NEVER = ("will fail", "builds run offline", "the sandbox, not the PR", "not the PR",
         "cannot build or test your fix here", "Judge by reading", "still build and test")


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

    def test_go_modules_reports_what_was_read_as_one_of_four_facts(self):
        for text, state in (("module x\n\ngo 1.22\n", "no-require"),
                            ("module x\ngo 1.22\n// require nothing\n", "no-require"),
                            ("module x\nrequire example.com/y v1.2.3\n", "require"),
                            ("module x\n\nrequire (\n\texample.com/y v1.2.3\n)\n", "require"),
                            ("module x\n\trequire example.com/y v1.2.3\n", "require")):
            with self.subTest(text=text):
                self.write("go.mod", text)
                self.assertEqual(notes.go_modules(self.head), state)
        self.write("vendor/modules.txt", "")
        self.assertEqual(notes.go_modules(self.head), "vendor-file")
        (self.head / "vendor" / "modules.txt").unlink()
        (self.head / "go.mod").unlink()
        self.assertEqual(notes.go_modules(self.head), "unreadable")
        (self.head / "go.mod").symlink_to(self.head / "vendor")
        self.assertEqual(notes.go_modules(self.head), "unreadable", "a link is not read")


class LongManifest(Base):
    """#2848: the host reads the first 256 KiB of go.mod. A ``require`` after that made it say
    "go.mod has no `require` directive" of a file it had not finished."""

    def manifest(self, tail: str, padding: int) -> None:
        self.write("go.mod", "module x\n\ngo 1.22\n" + "// filler\n" * (padding // 10) + tail)

    def test_no_require_is_never_said_of_a_file_the_host_did_not_read_to_the_end(self):
        self.manifest("require example.com/y v1.2.3\n", notes._MAX_MANIFEST + 4096)
        self.assertGreater((self.head / "go.mod").stat().st_size, notes._MAX_MANIFEST)
        self.assertEqual(notes.go_modules(self.head), "too-large")
        note = notes.seat_note({}, self.head, {"go": GO}, "reviewer")
        self.assertIn("go.mod is longer than the 256 KiB the host reads", note)
        self.assertIn("the rest was not read", note)
        self.assertNotIn("go.mod has no `require` directive", note)

    def test_a_require_inside_what_was_read_is_true_however_long_the_file_is(self):
        self.write("go.mod", "module x\nrequire example.com/y v1.2.3\n"
                             + "// filler\n" * (notes._MAX_MANIFEST // 10 + 500))
        self.assertEqual(notes.go_modules(self.head), "require")

    def test_a_file_of_exactly_the_limit_was_read_whole(self):
        text = "module x\n"
        self.write("go.mod", text + "#" * (notes._MAX_MANIFEST - len(text)))
        self.assertEqual((self.head / "go.mod").stat().st_size, notes._MAX_MANIFEST)
        self.assertEqual(notes.go_modules(self.head), "no-require")


class MountedGo(Base):
    def assert_facts_only(self, note: str, fact: str) -> None:
        self.assertIn(f"checked no further: {fact}.", note)
        self.assertIn("report what actually happened", note)
        self.assertIn("the host has not decided whether a failure is this sandbox's missing "
                      "network or the change itself", note)
        for never in NEVER:
            self.assertNotIn(never, note)

    def test_a_standard_library_only_module_is_told_to_build_never_that_it_cannot(self):
        """F4's probe: a go.mod with no requirements and a main.go importing only fmt."""
        self.write("go.mod", "module example.com/tiny\n\ngo 1.22\n")
        self.write("main.go", 'package main\nimport "fmt"\nfunc main() { fmt.Println("hi") }\n')
        for role in ("fixer", "reviewer", "adjudicator"):
            with self.subTest(role=role):
                self.assert_facts_only(self.note(role, go=GO), "go.mod has no `require` directive")

    def test_unvendored_requirements_are_a_fact_and_the_cause_of_a_failure_is_not_decided(self):
        """F8: this head may be one whose PR removed the vendor tree or broke go.mod. The host
        cannot tell, so it must not call a missing-module error the sandbox's."""
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        note = self.note("reviewer", go=GO)
        self.assert_facts_only(note, "go.mod has `require` directives and there is no "
                                     "vendor/modules.txt")
        self.assertIn("a change can also remove a vendor tree or break go.mod", note)

    def test_a_vendor_file_is_said_to_exist_never_to_prove_the_build_runs(self):
        """F8: an empty or stale vendor/modules.txt proves nothing about the build."""
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        for contents in ("", "# example.com/other v9.9.9\n", "# example.com/y v1.2.3\n"):
            with self.subTest(contents=contents):
                self.write("vendor/modules.txt", contents)
                self.assert_facts_only(
                    self.note(go=GO), "a vendor/modules.txt exists (its contents, and whether it "
                                      "agrees with go.mod, were not checked)")

    def test_an_unreadable_manifest_is_said_as_that(self):
        self.write("go.mod", "module x\n")
        (self.head / "go.mod").unlink()
        (self.head / "go.mod").mkdir()
        self.write("go.mod/keep")
        self.assertEqual(notes.used(self.head), [], "a directory is not the manifest: no note")
        self.assertEqual(notes._GO_READ[notes.go_modules(self.head)],
                         "go.mod could not be read as a regular file")


class Absent(Base):
    def test_a_waived_runtime_is_said_with_the_check_that_settles_it(self):
        """F3: including the probe's own case, a waived Go tree that vendors its modules, which
        got no build-environment note at all."""
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        self.write("vendor/modules.txt", "# example.com/y v1.2.3\n")
        for role, then in (("fixer", "the Go part of your fix cannot be built or tested here"),
                           ("reviewer", "judge the Go part by reading"),
                           ("adjudicator", "neither seat could build the Go part either")):
            with self.subTest(role=role):
                note = self.note(role, waived=["go"])
                self.assertIn("the operator waived Go for this loop, so the host mounts none", note)
                self.assertIn("run `go version`", note)
                self.assertIn("go by what that shows, not by this note", note)
                self.assertIn(then, note)
                self.assertLess(note.index("Only if it does not answer"), note.index(then),
                                "the unbuilt guidance is conditional on the check failing")

    def test_an_absent_runtime_says_nothing_about_another_that_is_mounted(self):
        """F8's mixed checkout: package.json and go.mod, no Node, Go mounted. The fixer was told
        "you cannot build or test your fix here" beside an instruction to run the Go builds."""
        self.write("package.json", "{}")
        self.write("go.mod", "module x\n\ngo 1.22\n")
        for role in ("fixer", "reviewer", "adjudicator"):
            with self.subTest(role=role):
                note = self.note(role, go=GO)
                self.assertNotIn("cannot build or test your fix here", note)
                self.assertNotIn("neither seat could build either", note)
                self.assertNotIn("judge by reading the code", note)
                self.assertIn("Node part", note)
                self.assertIn("This says nothing about any other runtime in this note.", note)
                self.assertIn("- Go: mounted read-only at /opt/go", note)
                self.assertIn("Run the builds and tests that apply", note)
                self.assertNotIn("Go part", note, "Go is mounted: nothing about it is unbuilt")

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
        self.assertIn("go.mod has no `require` directive", text)
        self.assertNotIn("You cannot build or test", text)
        self.assertNotIn("will fail on missing", text)

    def test_the_query_decides_no_cause_and_keeps_runtimes_apart(self):
        """F8, through the turn's own writer: a head with unvendored requirements and an absent
        Node. No verdict on a failure's cause, and Node's absence leaves Go's line alone."""
        self.write("go.mod", "module x\n\nrequire example.com/y v1.2.3\n")
        self.write("package.json", "{}")
        text = self.query("fixer", mounted=(("node", None), ("go", GO)))
        for never in NEVER:
            self.assertNotIn(never, text)
        self.assertIn("the Node part of your fix cannot be built or tested here", text)
        self.assertIn("the host has not decided whether a failure", text)

    def test_a_checkout_with_no_registry_runtime_and_a_triage_turn_get_no_runtimes_note(self):
        self.write("README.md")
        self.assertNotIn("Runtimes (host-checked", self.query())
        self.write("go.mod", "module x\n")
        self.assertNotIn("Runtimes (host-checked", self.query("triage", waived=["go"]))


if __name__ == "__main__":
    unittest.main()
