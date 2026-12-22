"""Required npm packages are fetched before any optional one (#3362).

Downloads ran in lockfile order, so an optional package listed first could fill the host cache
before a required one, and the whole install was refused although the required package fit by
itself. Required packages now all come first; an optional one that no longer fits is only left
unserved. A fake registry, two 60,000-byte packages and a 120,000-byte cap.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_deps_npm_prefetch as tnp  # noqa: E402

from diaktoros.deps import common, npm_prefetch  # noqa: E402


class OptionalLast(tnp.NpmCase):
    def packages(self, optional_first):
        optional = ("extra", {"kind": "optionalDependencies", "optional": True})
        required = ("needed", {})
        for name, kind in ((optional, required) if optional_first else (required, optional)):
            self.lock(name, data=self.publish(name, body=os.urandom(60_000)), **kind)

    def test_an_optional_package_never_crowds_out_a_required_one(self):
        for workers in (1, npm_prefetch.WORKERS):
            for optional_first in (True, False):
                with self.subTest(workers=workers, optional_first=optional_first):
                    self.setUp()
                    self.packages(optional_first)
                    with mock.patch.object(npm_prefetch, "WORKERS", workers):
                        result = self.prefetch(cap=120_000)
                    self.assertTrue(result.ready, result.reason)
                    self.assertIn("1 optional ones not served (extra@1.0.0)", result.reason)
                    self.assertLessEqual(common._usage(self.cache()), 120_000)

    def test_required_packages_are_asked_for_before_any_optional_one(self):
        self.packages(optional_first=True)
        with mock.patch.object(npm_prefetch, "WORKERS", 1):
            self.prefetch(cap=10_000_000)
        asked = [path for path, _ in self.registry.seen if path.endswith(".tgz")]
        self.assertEqual([Path(path).name for path in asked], ["needed-1.0.0.tgz", "extra-1.0.0.tgz"])


def load_tests(loader, tests, pattern):
    """Only this module's own tests."""
    return unittest.TestSuite(OptionalLast(name) for name in sorted(vars(OptionalLast))
                              if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
