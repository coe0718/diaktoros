"""The browser suite's harness (#3064): ``docs/site`` served on localhost, and a headless
Chromium that may reach nothing else.

The suite needs Playwright for Python and its Chromium (``tests/browser/requirements.txt``;
``python -m playwright install chromium-headless-shell``). CI's ``browser`` job installs both
and runs ``python -m unittest discover -s tests/browser``. Without Playwright every test
here is skipped with that reason, and the job refuses any skip, so CI never reads a skip as a
pass.
"""
from __future__ import annotations

import functools
import http.server
import threading
import unittest
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:              # not installed: each test is skipped, and CI refuses a skip
    sync_playwright = None

SITE = Path(__file__).resolve().parents[2] / "docs" / "site"
DESKTOP = {"width": 1280, "height": 900}
MOBILE = {"width": 390, "height": 844}


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


class SiteCase(unittest.TestCase):
    """One local server for ``docs/site`` and one browser per class; a new context per test, in
    which every request off the local server is aborted, so a test never reaches the network."""

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise unittest.SkipTest("Playwright is not installed (tests/browser/requirements.txt)")
        handler = functools.partial(_Quiet, directory=str(SITE))
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}/"
        cls.driver = sync_playwright().start()
        cls.browser = cls.driver.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.driver.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def page(self, viewport=DESKTOP, javascript=True):
        """A fresh page at ``viewport``; only the local server answers."""
        context = self.browser.new_context(viewport=viewport, java_script_enabled=javascript)
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith(self.base) else route.abort())
        return context.new_page()

    def box(self, page, selector):
        found = page.locator(selector).bounding_box()
        self.assertIsNotNone(found, f"{selector} has no box: it is not rendered")
        return found

    def assert_poster_space(self, page):
        """The poster's box keeps the image's 1206 x 603 shape whatever has loaded: the page
        reserves it, so nothing below moves when the image arrives."""
        box = self.box(page, ".poster-wrap img")
        self.assertGreater(box["width"], 100)
        self.assertAlmostEqual(box["height"], box["width"] * 603 / 1206, delta=2)

    def assert_no_sideways_scroll(self, page):
        wide, view = page.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
        self.assertLessEqual(wide, view, "the page scrolls sideways")
