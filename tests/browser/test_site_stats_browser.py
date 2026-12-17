"""The launch page's statistics in a real browser (#3040; Vex, PR #3119 r1 F1, F3).

The whole page, not its statistics script alone: history.js and stats.js read local JSON too, and
none of the page's requests may reach GitHub, at either width. The figures are on screen, with
text, before data.json answers; answering it moves none of them; a data.json that never answers
leaves them in place and says so after the page's deadline; and with JavaScript off the HTML's own
figures and note show.

``Statistics`` serves the source tree, whose HTML holds the checked-in figures and says so.
``RenderedStatistics`` serves a copy rendered as the deploy renders it (docs/site/render-stats.py)
from a snapshot that differs from the checked-in one, so the HTML itself shows that snapshot, dated.
"""
from __future__ import annotations

import importlib.util
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_site as harness  # noqa: E402

FIGURES = ('[data-site="prs_merged"]', '[data-site="version"]', '[data-site="generated"]',
           ".stats-freshness-text")
NOTES = "Array.from(document.querySelectorAll('.stats-freshness-text'))"
GITHUB = ("github.com", "api.github.com")
UNAVAILABLE = "Statistics unavailable — showing the figures this page was built with"


def notes_start(prefix):
    """A page expression: every freshness note starts with ``prefix``."""
    return NOTES + ".every(function (e) { return e.textContent.indexOf(%s) === 0; })" % json.dumps(prefix)


class Statistics(harness.SiteCase):
    CHECKED_IN_NOTE = "Figures checked in with this page"

    def data(self):
        return json.loads((Path(self.root) / "data.json").read_text())

    def initial_note(self):
        """The note in the served HTML itself."""
        return self.CHECKED_IN_NOTE

    def recorded(self, viewport, javascript=True, hold=False):
        """A page recording every request it makes; with ``hold``, data.json is held, unanswered,
        in ``self.held`` until the test answers it (or forever)."""
        page = self.page(viewport, javascript)
        self.requests, self.held = [], []
        page.on("request", lambda request: self.requests.append(request.url))
        if hold:
            page.route("**/data.json", lambda route: self.held.append(route))
            self.addCleanup(self.drop_held)    # runs before the context closes
        return page

    def drop_held(self):
        for route in self.held:
            try:
                route.abort()
            except Exception:  # noqa: S110
                pass                           # the page already gave up on it

    def wait_held(self, page):
        for _ in range(100):
            if self.held:
                return self.held[0]
            page.wait_for_timeout(50)
        self.fail("the page never asked for data.json")

    def assert_no_github_request(self):
        self.assertTrue(self.requests, "no request was recorded at all")
        reached = [url for url in self.requests
                   if (urlsplit(url).hostname or "") in GITHUB
                   or (urlsplit(url).hostname or "").endswith(".github.com")]
        self.assertEqual(reached, [], "the page made a request to GitHub")

    def figures(self, page):
        """``{selector: [(text, height)]}`` for each visible match; every figure has one."""
        out = {}
        for selector in FIGURES:
            found = page.locator(selector)
            shown = []
            for i in range(found.count()):
                item = found.nth(i)
                if not item.is_visible():
                    continue                   # e.g. a strip figure hidden at mobile width
                box = item.bounding_box()
                self.assertIsNotNone(box, selector)
                text = (item.text_content() or "").strip()   # not text-transformed
                self.assertTrue(text, f"{selector} is visible but empty")
                shown.append((text, box["height"]))
            self.assertTrue(shown, f"no {selector} is visible")
            out[selector] = shown
        return out

    def assert_initial(self, shown):
        """The figures the served HTML holds: its data.json's, and its own note."""
        data = self.data()
        self.assertEqual({t for t, _ in shown['[data-site="prs_merged"]']}, {f"{data['prs_merged']:,}"})
        self.assertEqual({t for t, _ in shown['[data-site="version"]']}, {data["version"]})
        self.assertEqual({t for t, _ in shown[".stats-freshness-text"]}, {self.initial_note()})

    def assert_same_heights(self, before, after):
        for selector in FIGURES:
            if selector == ".stats-freshness-text" and not self.note_holds_its_text():
                continue
            heights = [h for _, h in before[selector]], [h for _, h in after[selector]]
            self.assertEqual(len(heights[0]), len(heights[1]), selector)
            for was, now in zip(*heights, strict=False):
                self.assertAlmostEqual(was, now, delta=0.5, msg=f"{selector} changed height")

    def note_holds_its_text(self):
        """Whether answering data.json leaves the note's text as the HTML has it."""
        return False

    def test_the_figures_show_before_data_json_answers_and_do_not_move(self):
        def check(viewport):
            page = self.recorded(viewport, hold=True)
            page.goto(self.base, wait_until="domcontentloaded")
            before = self.figures(page)
            self.assert_initial(before)
            self.wait_held(page).fulfill(path=str(Path(self.root) / "data.json"))
            page.wait_for_function(notes_start("Snapshot of " + self.data()["generated"]),
                                   timeout=10_000)
            after = self.figures(page)
            for selector in FIGURES[:3]:
                self.assertEqual([t for t, _ in after[selector]], [t for t, _ in before[selector]])
            self.assert_same_heights(before, after)
            page.wait_for_load_state("load")
            self.assert_no_github_request()
        self.at_each_viewport(check)

    def test_a_data_json_that_never_answers_keeps_the_figures_and_says_so(self):
        def check(viewport):
            page = self.recorded(viewport, hold=True)
            page.goto(self.base, wait_until="domcontentloaded")
            before = self.figures(page)
            self.assert_initial(before)
            self.wait_held(page)                       # and never answered
            page.wait_for_function(notes_start("Statistics unavailable"), timeout=15_000)
            after = self.figures(page)
            for selector in FIGURES[:3]:
                self.assertEqual([t for t, _ in after[selector]], [t for t, _ in before[selector]])
            if self.initial_note().startswith("Snapshot "):   # the rendered note stays (r3 F4)
                self.assertEqual({t for t, _ in after[".stats-freshness-text"]},
                                 {UNAVAILABLE + ": " + self.initial_note()})
            self.assert_no_github_request()
        self.at_each_viewport(check)

    def test_with_javascript_off_the_htmls_own_figures_and_note_show(self):
        def check(viewport):
            page = self.recorded(viewport, javascript=False)
            page.goto(self.base, wait_until="load")
            shown = self.figures(page)
            self.assert_initial(shown)
            if self.initial_note() == self.CHECKED_IN_NOTE:
                for text, _ in shown[".stats-freshness-text"]:
                    self.assertNotIn("Snapshot of", text)
            self.assertFalse([url for url in self.requests if url.endswith("/data.json")])
            self.assert_no_github_request()
        self.at_each_viewport(check)


class RenderedStatistics(Statistics):
    """The same checks on the page as the deploy renders it: a copy of docs/site with a snapshot
    unlike the checked-in one written into its HTML."""

    @classmethod
    def setUpClass(cls):
        if harness.sync_playwright is None:
            raise unittest.SkipTest("Playwright is not installed (tests/browser/requirements.txt)")
        root = Path(tempfile.mkdtemp(prefix="diaktoros-site-"))
        cls.addClassCleanup(shutil.rmtree, root, True)
        shutil.copytree(harness.SITE, root, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        data = json.loads((root / "data.json").read_text())
        data.update(prs_merged=data["prs_merged"] + 1234, generated="2026-01-02")
        (root / "data.json").write_text(json.dumps(data))
        spec = importlib.util.spec_from_file_location("site_render_stats", root / "render-stats.py")
        render = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(render)
        if render.main([str(root / "data.json"), str(root / "index.html")]) != 0:
            raise AssertionError("render-stats.py failed")
        cls.root = root
        super().setUpClass()

    def initial_note(self):
        return "Snapshot of 2026-01-02"

    def note_holds_its_text(self):
        return True


if __name__ == "__main__":
    unittest.main()
