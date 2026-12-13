"""CI's browser job passes only a run that checked the site (#3064 F1), and a known site defect is
named narrowly rather than expected wholesale (F4). No browser needed: the gate runs small
throwaway suites, and the viewport runner gets fake checks."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import re
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests" / "browser"))
import browser_gate  # noqa: E402
import browser_site  # noqa: E402

SUITES = {
    "passing": "def test_it(self):\n    pass",
    "skipping": "@unittest.skip('no Playwright')\ndef test_it(self):\n    pass",
    "failing": "def test_it(self):\n    self.fail('the site is broken')",
    "expecting": "@unittest.expectedFailure\ndef test_it(self):\n    raise RuntimeError('anything')",
}


class Gate(unittest.TestCase):
    def gate(self, body=None):
        """The gate's exit code and printed output on a suite holding ``body`` (none: empty)."""
        with tempfile.TemporaryDirectory() as tmp:
            if body is not None:
                (Path(tmp) / "test_site.py").write_text(
                    "import unittest\n\n\nclass Site(unittest.TestCase):\n"
                    + textwrap.indent(body, "    ") + "\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = browser_gate.main([tmp])
        return code, out.getvalue()

    def test_a_suite_that_ran_and_passed_passes(self):
        self.assertEqual(self.gate(SUITES["passing"])[0], 0)

    def test_zero_tests_fail_the_job(self):
        code, out = self.gate()
        self.assertEqual(code, 1)
        self.assertIn("::error::the browser suite ran 0 tests", out)

    def test_a_skip_fails_the_job(self):
        code, out = self.gate(SUITES["skipping"])
        self.assertEqual(code, 1)
        self.assertIn("::error::a browser test was skipped", out)

    def test_a_failure_fails_the_job(self):
        code, out = self.gate(SUITES["failing"])
        self.assertEqual(code, 1)
        self.assertIn("::error::the browser suite failed", out)

    def test_an_expected_failure_fails_the_job(self):
        code, out = self.gate(SUITES["expecting"])
        self.assertEqual(code, 1)
        self.assertIn("::error::an expected failure", out)

    def test_a_run_cut_short_fails_the_job(self):
        self.assertIn("did not run to its end", browser_gate.refusal(0, "test_it ... ok\n"))

    def test_the_browser_job_runs_the_suite_through_the_gate(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        job = re.search(r"^  browser:\n(.*?)(?=^  \S|\Z)", ci, re.M | re.S)[1]
        runs = re.findall(r"^\s+run: (.+)$", job, re.M)
        self.assertIn("python tools/browser_gate.py tests/browser", runs)
        self.assertNotIn("unittest discover", job)       # never the bare suite, ungated


class KnownDefects(unittest.TestCase):
    """``SiteCase.at_each_viewport``: a known defect passes only by failing for its own reason."""

    KNOWN = ("#3044", "the poster's 2:1 space is not kept")

    def run_at_each(self, check, known=KNOWN):
        case = browser_site.SiteCase()
        seen = []

        def record(viewport):
            seen.append(viewport["width"])
            check(viewport)
        case.at_each_viewport(record, known)
        return seen

    def test_the_named_failure_at_both_widths_passes(self):
        def defect(viewport):
            raise AssertionError("1 != 2 within 2 delta : the poster's 2:1 space is not kept")
        self.assertEqual(self.run_at_each(defect), [1280, 390])   # mobile runs after desktop

    def test_an_unrelated_error_fails(self):
        def broken(viewport):
            raise RuntimeError("the browser did not start")
        with self.assertRaises(RuntimeError):
            self.run_at_each(broken)

    def test_an_other_assertion_fails(self):
        def other(viewport):
            raise AssertionError("the caption is hidden")
        with self.assertRaisesRegex(AssertionError, "caption"):
            self.run_at_each(other)

    def test_a_fixed_defect_fails_until_its_entry_goes(self):
        with self.assertRaisesRegex(AssertionError, "#3044 is gone at desktop: delete its"):
            self.run_at_each(lambda viewport: None)

    def test_without_a_known_defect_both_widths_are_checked(self):
        self.assertEqual(self.run_at_each(lambda viewport: None, None), [1280, 390])

    def test_the_suite_names_its_defects_and_expects_nothing_wholesale(self):
        source = (ROOT / "tests" / "browser" / "test_site_browser.py").read_text()
        self.assertNotIn("@unittest.expectedFailure", source)
        sys.path.insert(0, str(ROOT / "tests" / "browser"))
        import test_site_browser as suite
        for name, (issue, marker) in suite.KNOWN_DEFECTS.items():
            self.assertTrue(hasattr(suite.Layout, name), name)
            self.assertTrue(issue.startswith("#") and marker, name)


if __name__ == "__main__":
    unittest.main()
