"""The site in a real browser (#3064): layout at desktop and mobile widths, the page with
JavaScript off and on a slow connection, and the run viewer driven from the keyboard.

These are the checks a reviewer's sandbox can't make (it has no browser driver). CI's
``browser`` job runs them, and the reviewer cites that job.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_site as harness  # noqa: E402

POSTER_ALT = "Diaktoros poster"

# Pre-existing site defects this suite finds before their fix lands: test name -> (the issue, text
# the failing assertion must carry). Such a test passes only while it fails for that reason at
# both widths; any other error fails it, and once the fix lands it fails until its entry goes.
# Never use unittest.expectedFailure here: it passes any error, and the gate refuses it.
KNOWN_DEFECTS = {
    # #3044: without script the poster is poster.js's 1x1 placeholder GIF, drawn as a square as
    # wide as the column rather than in the poster's 2:1 space. #3051 makes it a plain WebP.
    # Each marker is that placeholder's own failure: a poster that 404s, comes back as another
    # type or doesn't decode fails with a different message and is not this defect (#3067 F4).
    "test_the_poster_keeps_its_space_with_javascript_off":
        ("#3044 (fixed by #3051)",
         "the poster is drawn square, not in its 2:1 space (src data:image/gif"),
    "test_the_poster_is_a_plain_webp_the_page_requests_directly":
        ("#3044 (fixed by #3051)",
         "the poster's src is a data-GIF placeholder, not a WebP the page requests"),
}
CYCLE = json.loads((harness.SITE / "history" / "1955.json").read_text())


def cycle(pr):
    return {**CYCLE, "pr": pr}


INDEX = {"schema": 1, "cycles": [
    {"pr": 1955, "repo": CYCLE["repo"], "state": "merged", "rounds": 3, "findings": 1, "rulings": 0},
    {"pr": 2000, "repo": CYCLE["repo"], "state": "merged", "rounds": 3, "findings": 1, "rulings": 0},
    {"pr": 2001, "repo": CYCLE["repo"], "state": "open", "rounds": 1, "findings": 0, "rulings": 0}]}


class Layout(harness.SiteCase):
    def test_desktop_and_mobile_layouts_show_the_poster_caption_and_alt_text(self):
        for name, viewport in (("desktop", harness.DESKTOP), ("mobile", harness.MOBILE)):
            with self.subTest(name):
                page = self.page(viewport)
                page.goto(self.base, wait_until="load")
                self.assertTrue(page.locator("#hero-title").is_visible())
                self.assertTrue(page.locator(".poster-caption").is_visible())
                self.assertIn(POSTER_ALT, page.locator(".poster-wrap img").get_attribute("alt"))
                self.assert_poster_space(page)
                self.assert_no_sideways_scroll(page)

    def test_the_page_reads_with_javascript_off(self):
        for name, viewport in (("desktop", harness.DESKTOP), ("mobile", harness.MOBILE)):
            with self.subTest(name):
                page = self.page(viewport, javascript=False)
                page.goto(self.base, wait_until="load")
                for heading in ("#hero-title", "#handoff-title", "#trust-title", "#case-title"):
                    self.assertTrue(page.locator(heading).is_visible(), heading)
                self.assertTrue(page.locator(".poster-caption").is_visible())
                self.assertFalse(page.locator("#history-viewer").is_visible())  # needs script
                self.assert_no_sideways_scroll(page)

    def known(self):
        return KNOWN_DEFECTS.get(self._testMethodName)

    def test_the_poster_keeps_its_space_with_javascript_off(self):
        def check(viewport):
            page = self.page(viewport, javascript=False)
            page.goto(self.base, wait_until="load")
            self.assert_poster_space(page)
        self.at_each_viewport(check, self.known())

    def test_the_poster_is_a_plain_webp_the_page_requests_directly(self):
        self.at_each_viewport(self.assert_direct_webp, self.known())

    def test_a_slow_connection_keeps_the_posters_space_before_anything_loads(self):
        page = self.page(harness.MOBILE)
        cdp = page.context.new_cdp_session(page)
        cdp.send("Network.enable")
        cdp.send("Network.emulateNetworkConditions", {   # a slow 3G link
            "offline": False, "latency": 400, "downloadThroughput": 50_000,
            "uploadThroughput": 50_000})
        page.goto(self.base, wait_until="domcontentloaded")
        self.assert_poster_space(page)
        self.assertTrue(page.locator(".poster-caption").is_visible())


class DirectWebp(harness.SiteCase):
    """The direct-WebP check itself, on fixture pages: it passes a poster the page requests as a
    WebP, and refuses #3044's form (a data GIF that a script swaps for the WebP) and a PNG."""

    root = harness.FIXTURES

    def test_a_poster_the_page_requests_as_a_webp_passes(self):
        self.at_each_viewport(lambda viewport: self.assert_direct_webp(viewport, "direct.html"))

    def test_a_placeholder_a_script_swaps_for_the_webp_is_refused(self):
        for _, viewport in harness.VIEWPORTS:
            with self.assertRaisesRegex(AssertionError, "data-GIF placeholder"):
                self.assert_direct_webp(viewport, "indirect.html")

    def test_a_poster_requested_directly_but_not_as_a_webp_is_refused(self):
        with self.assertRaisesRegex(AssertionError, "image/png"):
            self.assert_direct_webp(harness.DESKTOP, "png.html")


class RunViewer(harness.SiteCase):
    """The run viewer (#1749, #3045) with the published index swapped for three cycles; each
    cycle's response is held until the test releases it, so loading states can be seen."""

    def viewer(self, fail=()):
        page = self.page()
        self.held, self.fail, self.open = {}, set(fail), {1955}

        def answer(route):
            name = route.request.url.rsplit("/", 1)[-1]
            if name == "index.json":
                return route.fulfill(json=INDEX)
            pr = int(name.split(".")[0])
            if pr in self.open:
                return self.fulfill(route, pr)
            self.held[pr] = route                       # answered when the test releases it

        page.route("**/history/*.json", answer)
        page.goto(self.base, wait_until="load")
        page.locator("#history-viewer").wait_for(state="visible")
        page.locator("#history-meta a").wait_for()
        return page

    def fulfill(self, route, pr):
        if pr in self.fail:
            return route.fulfill(status=500, body="no")
        return route.fulfill(json=cycle(pr))

    def meta(self, page):
        return page.locator("#history-meta").inner_text()

    def release(self, page, pr):
        """Answer ``pr``'s request, waiting for the page to have made it."""
        for _ in range(100):
            if pr in self.held:
                break
            page.wait_for_timeout(50)
        self.open.add(pr)
        self.fulfill(self.held.pop(pr), pr)

    def test_the_keyboard_picks_a_cycle_shows_loading_then_the_cycle(self):
        page = self.viewer()
        self.assertIn("PR #1955", self.meta(page))
        self.assertTrue(page.locator("#history-md").is_visible())
        page.locator("#history-pick").focus()
        page.keyboard.press("ArrowDown")                     # the native select, by keyboard
        page.wait_for_function("document.getElementById('history-meta').textContent"
                               ".indexOf('Loading PR #2000') === 0")
        self.assertFalse(page.locator("#history-md").is_visible())   # no stale download
        self.assertFalse(page.locator("#history-findings").is_visible())
        self.release(page, 2000)
        page.wait_for_function("document.querySelector('#history-meta a') && "
                               "document.querySelector('#history-meta a').textContent === 'PR #2000'")
        self.assertTrue(page.locator("#history-md").is_visible())
        self.assertEqual(page.evaluate("document.activeElement.id"), "history-pick")

    def test_the_download_is_reached_and_pressed_from_the_keyboard(self):
        page = self.viewer()
        page.locator("#history-pick").focus()
        page.keyboard.press("Tab")
        self.assertEqual(page.evaluate("document.activeElement.id"), "history-md")
        with page.expect_download() as got:
            page.keyboard.press("Enter")
        self.assertEqual(got.value.suggested_filename, "diaktoros-pr-1955-history.md")

    def test_a_failed_load_shows_its_failure_and_offers_no_download(self):
        page = self.viewer(fail={2000})
        page.locator("#history-pick").focus()
        page.keyboard.press("ArrowDown")
        self.release(page, 2000)
        page.wait_for_function("document.getElementById('history-meta').textContent === "
                               "'PR #2000 could not be loaded.'")
        self.assertFalse(page.locator("#history-md").is_visible())
        self.assertFalse(page.locator("#history-findings").is_visible())

    def test_rapid_picks_end_on_the_last_one(self):
        page = self.viewer()
        page.locator("#history-pick").focus()
        page.keyboard.press("ArrowDown")                     # 2000, held
        page.keyboard.press("ArrowDown")                     # 2001, held
        self.release(page, 2001)
        page.wait_for_function("document.querySelector('#history-meta a') && "
                               "document.querySelector('#history-meta a').textContent === 'PR #2001'")
        self.release(page, 2000)                             # the earlier answer lands late
        page.wait_for_timeout(300)
        self.assertIn("PR #2001", self.meta(page))

    def test_a_late_failure_does_not_replace_the_later_cycle(self):
        page = self.viewer(fail={2000})
        page.locator("#history-pick").focus()
        page.keyboard.press("ArrowDown")                     # 2000, held, will fail
        page.keyboard.press("ArrowDown")                     # 2001, held
        self.release(page, 2001)
        page.wait_for_function("document.querySelector('#history-meta a') && "
                               "document.querySelector('#history-meta a').textContent === 'PR #2001'")
        self.release(page, 2000)                             # its failure lands late
        page.wait_for_timeout(300)
        self.assertIn("PR #2001", self.meta(page))
        self.assertTrue(page.locator("#history-md").is_visible())


if __name__ == "__main__":
    unittest.main()
