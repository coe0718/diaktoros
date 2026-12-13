"""The browser suite's harness (#3064): ``docs/site`` served on localhost, and a headless
Chromium that may reach nothing else.

The suite needs Playwright for Python and its Chromium (``tests/browser/requirements.txt``;
``python -m playwright install chromium-headless-shell``). CI's ``browser`` job installs both
and runs the suite through ``tools/browser_gate.py``. Without Playwright every test here is
skipped with that reason, and the gate refuses any skip, so CI never reads a skip as a pass.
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

DOCS = Path(__file__).resolve().parents[2] / "docs"
SITE = DOCS / "site"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
DESKTOP = {"width": 1280, "height": 900}
MOBILE = {"width": 390, "height": 844}
VIEWPORTS = (("desktop", DESKTOP), ("mobile", MOBILE))


class _Quiet(http.server.SimpleHTTPRequestHandler):
    """The class's ``root`` with the repository's ``docs/`` at ``/docs/``, as in the deployed
    artifact, where the site lies over the rendered repository (deploy-site.yml) and the page
    can reach ``docs/assets`` (#3051 serves the poster from there)."""

    def translate_path(self, path):
        if not path.startswith("/docs/"):
            return super().translate_path(path)
        root, self.directory = self.directory, str(DOCS)
        try:
            return super().translate_path(path[len("/docs"):])
        finally:
            self.directory = root

    def log_message(self, *args):
        pass


class SiteCase(unittest.TestCase):
    """One local server for ``docs/site`` and one browser per class; a new context per test, in
    which every request off the local server is aborted, so a test never reaches the network."""

    root = SITE

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise unittest.SkipTest("Playwright is not installed (tests/browser/requirements.txt)")
        handler = functools.partial(_Quiet, directory=str(cls.root))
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
        src = page.locator(".poster-wrap img").evaluate("i => i.currentSrc || i.src")
        self.assertGreater(abs(box["height"] - box["width"]), 2,
                           f"the poster is drawn square, not in its 2:1 space (src {src[:24]})")
        self.assertAlmostEqual(box["height"], box["width"] * 603 / 1206, delta=2,
                               msg="the poster's 2:1 space is not kept")

    def assert_direct_webp(self, viewport, path=""):
        """The poster is a plain WebP the page itself requests: with JavaScript off (so no script
        can swap it in) its ``src`` is not a data URL, and the page's own request for that URL
        was answered ``200`` with ``image/webp`` and decoded."""
        page = self.page(viewport, javascript=False)
        answers = {}
        page.on("response", lambda r: answers.setdefault(r.url, r))
        page.goto(self.base + path, wait_until="load")
        img = page.locator(".poster-wrap img")
        src = img.evaluate("i => i.currentSrc || i.src")
        self.assert_webp_answer(src, answers.get(src), lambda: img.evaluate("i => i.naturalWidth"))

    def assert_webp_answer(self, src, answer, decoded_width):
        """Each way a poster can fail to be a plain WebP has its own message, so a known defect
        (``KNOWN_DEFECTS``) names exactly one of them: #3044's is the data-GIF placeholder."""
        self.assertFalse(src.startswith("data:image/gif"),
                         "the poster's src is a data-GIF placeholder, not a WebP the page requests")
        self.assertFalse(src.startswith("data:"), f"the poster's src is a data URL: {src[:40]}")
        self.assertIsNotNone(answer, f"the page made no request for its poster {src}")
        got = (answer.request.resource_type, answer.status, answer.headers.get("content-type"))
        self.assertEqual(got, ("image", 200, "image/webp"), f"the poster's answer was {got}")
        self.assertGreater(decoded_width(), 1, "the poster did not decode")

    def at_each_viewport(self, check, known=None):
        """``check(viewport)`` at desktop and at mobile, each its own subtest, so a failure at
        one still runs the other. ``known`` is ``(issue, marker)`` for a pre-existing defect the
        fix hasn't landed for (``KNOWN_DEFECTS``): then each viewport must fail with an
        ``AssertionError`` naming ``marker``. Any other error still fails, and so does a pass,
        which means the fix landed and the entry goes."""
        for name, viewport in VIEWPORTS:
            with self.subTest(name):
                if known is None:
                    check(viewport)
                    continue
                try:
                    check(viewport)
                except AssertionError as failed:
                    if known[1] in str(failed):
                        continue
                    raise
                self.fail(f"the known defect {known[0]} is gone at {name}: "
                          "delete its KNOWN_DEFECTS entry")

    def assert_no_sideways_scroll(self, page):
        wide, view = page.evaluate("[document.documentElement.scrollWidth, window.innerWidth]")
        self.assertLessEqual(wide, view, "the page scrolls sideways")
