"""A read-only checkout's failed npm install is never reported as installed (#3351).

The install script copies a read-only checkout to ``/target/npm-work`` and installs there. It
took that directory's existence as proof that ``npm ci`` had succeeded, so after a failed copy
or install a second run printed "already installed" and exited 0 with no dependencies. Only a
mark written once ``npm ci`` succeeded says so now, and a copy a failed attempt left is made
again. The script runs here with a stand-in ``npm`` and ``/target`` in a temporary directory;
``RealInstall`` runs it in the real sandbox where Node and bubblewrap are available.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deps_npm_prefetch as tnp  # noqa: E402

from diaktoros.deps import npm_prefetch  # noqa: E402

# A stand-in npm: it fails while $NPM_FAILS exists, early, as real npm does on a package the
# cache lacks, leaving node_modules as it was; else, like ``npm ci``, it empties node_modules
# and installs it where it runs.
FAKE_NPM = """#!/bin/sh
[ ! -e "$NPM_FAILS" ] || { echo "npm ERR! ENOTCACHED" >&2; exit 1; }
rm -rf node_modules
mkdir -p node_modules && touch node_modules/.ok
"""


@unittest.skipIf(os.geteuid() == 0, "root writes to a read-only checkout, so it is never copied")
class Retry(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.target, self.fails = root / "target", root / "npm-fails"
        self.target.mkdir()
        bin_dir, made, self.work = root / "bin", root / "made", root / "work"
        for directory in (bin_dir, made, self.work):
            directory.mkdir()
        (bin_dir / "npm").write_text(FAKE_NPM)
        (bin_dir / "npm").chmod(0o755)
        lock = json.dumps({"lockfileVersion": 3, "packages": {}})
        (made / "package-lock.json").write_text(lock)
        (self.work / "package-lock.json").write_text(lock)
        (self.work / "package.json").write_text("{}")
        self.script = made / "install"
        self.script.write_text(npm_prefetch.INSTALL.replace("/target/", f"{self.target}/"))
        self.work.chmod(0o555)                          # the adjudicator's read-only checkout
        self.addCleanup(self.work.chmod, 0o755)
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "NPM_FAILS": str(self.fails)}

    def install(self):
        return subprocess.run(["/bin/sh", str(self.script), str(self.work)], env=self.env,
                              capture_output=True, text=True, timeout=60)

    def test_a_failed_install_is_tried_again_not_called_installed(self):
        self.fails.touch()
        first = self.install()
        self.assertNotEqual(first.returncode, 0)
        self.assertIn("ENOTCACHED", first.stderr)
        self.fails.unlink()
        second = self.install()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn("already installed", second.stdout)
        self.assertIn(f"installed in {self.target}/npm-work", second.stdout)
        self.assertTrue((self.target / "npm-work" / "node_modules" / ".ok").exists())
        third = self.install()
        self.assertEqual((third.returncode, third.stdout.strip()),
                         (0, f"already installed in {self.target}/npm-work"))

    def test_a_read_only_directory_in_the_checkout_does_not_stop_a_retry(self):
        # #3366: ``cp -R`` keeps a directory's mode, so the copy of a 0555 directory with a file
        # in it could not be removed for the retry, and the install could never run again.
        self.work.chmod(0o755)
        (self.work / "readonly").mkdir()
        (self.work / "readonly" / "file").write_text("x")
        (self.work / "readonly").chmod(0o555)
        self.addCleanup((self.work / "readonly").chmod, 0o755)
        self.work.chmod(0o555)
        self.test_a_failed_install_is_tried_again_not_called_installed()

    def test_a_removed_copy_or_node_modules_is_installed_again(self):
        # Review of #3364: the mark goes with what it vouches for, never outliving the copy.
        import shutil
        self.assertEqual(self.install().returncode, 0)
        for gone in (self.target / "npm-work" / "node_modules", self.target / "npm-work"):
            with self.subTest(removed=gone.name):
                shutil.rmtree(gone)
                again = self.install()
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertNotIn("already installed", again.stdout)
                self.assertTrue((self.target / "npm-work" / "node_modules" / ".ok").exists())
                self.assertIn("already installed", self.install().stdout)

    def test_a_mark_the_checkout_holds_is_not_trusted(self):
        # Review of #3364, round 3: a checkout that holds the mark (its own node_modules came
        # along in the copy) is not installed until npm ci succeeds in the copy.
        self.work.chmod(0o755)
        (self.work / "node_modules").mkdir()
        (self.work / "node_modules" / ".diaktoros-installed").touch()
        self.work.chmod(0o555)
        self.test_a_failure_every_time_is_never_called_installed()

    def test_a_copy_that_failed_part_way_is_never_called_installed(self):
        # Review of #3364, round 4: ``cp`` stops on an unreadable file, after copying a
        # node_modules that holds a mark of its own; the copy is not installed, then or later.
        self.work.chmod(0o755)
        (self.work / "node_modules").mkdir()
        (self.work / "node_modules" / ".diaktoros-installed").touch()
        unreadable = self.work / "unreadable"
        unreadable.write_text("x")
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o644)
        self.work.chmod(0o555)
        for _ in range(2):
            ran = self.install()
            self.assertNotEqual(ran.returncode, 0)
            self.assertIn("Permission denied", ran.stderr)
            self.assertNotIn("installed in", ran.stdout)
        unreadable.chmod(0o644)
        self.assertIn(f"installed in {self.target}/npm-work", self.install().stdout)

    def test_a_failure_every_time_is_never_called_installed(self):
        self.fails.touch()
        for _ in range(2):
            ran = self.install()
            self.assertNotEqual(ran.returncode, 0)
            self.assertNotIn("installed in", ran.stdout)


class RealRetry(tnp.RealInstall):
    """The reviewer's case in the real sandbox: an out-of-step package.json, read-only, twice."""

    def test_a_failed_read_only_install_fails_again(self):
        self.project()
        self.root["dependencies"]["never-locked"] = "1.0.0"
        (self.checkout / "package.json").write_text(json.dumps(self.root))      # out of step
        results, install = self.prepared()
        ran = self.sandbox(results, f"{install}; echo FIRST=$?; {install}; echo SECOND=$?; "
                           "[ -d /target/npm-work/node_modules ] || echo NO-MODULES",
                           writable=False)
        self.assertIn("FIRST=1", ran.stdout, ran.stderr[-3000:])
        self.assertNotIn("SECOND=0", ran.stdout)
        self.assertNotIn("already installed", ran.stdout)


def load_tests(loader, tests, pattern):
    """Only this module's own tests, not the borrowed ``RealInstall`` ones."""
    suite = unittest.TestSuite()
    for case in (Retry, RealRetry):
        for name in sorted(vars(case)):
            if name.startswith("test_"):
                suite.addTest(case(name))
    return suite


if __name__ == "__main__":
    unittest.main()
