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
import unittest.mock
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


class Answer:
    """A fake response: what ``assert_webp_answer`` reads of Playwright's."""

    def __init__(self, status=200, ctype="image/webp", kind="image"):
        self.status, self.headers = status, {"content-type": ctype}
        self.request = type("Request", (), {"resource_type": kind})()


class PosterDefect(unittest.TestCase):
    """#3067 F4 (round 2): only #3044's own failure, the data-GIF placeholder, passes as the known
    defect. A poster that 404s, comes back as another type or doesn't decode is a new failure,
    and fails the known-defect test even while #3044 is open."""

    PLACEHOLDER = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"
    WEBP = "http://127.0.0.1:1/docs/assets/diaktoros-poster.webp"

    # #3044's own entries, kept here after #3051 fixed it and the suite dropped them, so the
    # gate still proves a known defect passes only on its own marker.
    KNOWN = {
        "test_the_poster_keeps_its_space_with_javascript_off":
            ("#3044 (fixed by #3051)",
             "the poster is drawn square, not in its 2:1 space (src data:image/gif"),
        "test_the_poster_is_a_plain_webp_the_page_requests_directly":
            ("#3044 (fixed by #3051)",
             "the poster's src is a data-GIF placeholder, not a WebP the page requests"),
    }

    def known(self, name):
        return self.KNOWN[name]

    def run_webp(self, src, answer, width=1206):
        case = browser_site.SiteCase()
        case.at_each_viewport(lambda viewport: case.assert_webp_answer(src, answer, lambda: width),
                              self.known("test_the_poster_is_a_plain_webp_the_page_requests_directly"))

    def test_the_placeholder_passes_as_the_known_defect(self):
        self.run_webp(self.PLACEHOLDER, None)

    def test_a_new_poster_failure_is_not_the_known_defect(self):
        for name, src, answer, width in (
                ("404", self.WEBP, Answer(status=404, ctype="text/html"), 0),
                ("wrong type", self.WEBP, Answer(ctype="text/html"), 1206),
                ("no request", self.WEBP, None, 0),
                ("no decode", self.WEBP, Answer(), 0),
                ("another data URL", "data:image/webp;base64,AAAA", None, 1)):
            with self.subTest(name), self.assertRaises(AssertionError) as failed:
                self.run_webp(src, answer, width)
            with self.subTest(name):
                self.assertNotIn("#3044 (fixed by #3051) is gone", str(failed.exception))

    def test_a_plain_webp_fails_the_known_defect_until_its_entry_goes(self):
        with self.assertRaisesRegex(AssertionError, "is gone at desktop: delete its"):
            self.run_webp(self.WEBP, Answer())

    def test_only_a_square_placeholder_passes_as_the_lost_poster_space(self):
        case = browser_site.SiteCase()
        known = self.known("test_the_poster_keeps_its_space_with_javascript_off")

        def drawn(width, height, src):
            box = {"width": width, "height": height}
            page = type("Page", (), {"locator": lambda _self, _sel: type(
                "Img", (), {"evaluate": lambda _self, _js: src})()})()
            with unittest.mock.patch.object(case, "box", return_value=box):
                case.at_each_viewport(lambda viewport: case.assert_poster_space(page), known)
        drawn(800, 800, self.PLACEHOLDER)
        for name, width, height, src in (("square, not the placeholder", 800, 800, self.WEBP),
                                         ("squashed", 800, 300, self.PLACEHOLDER),
                                         ("collapsed", 800, 0, self.WEBP)):
            with self.subTest(name), self.assertRaises(AssertionError) as failed:
                drawn(width, height, src)
            with self.subTest(name):
                self.assertNotIn("is gone", str(failed.exception))


if __name__ == "__main__":
    unittest.main()
