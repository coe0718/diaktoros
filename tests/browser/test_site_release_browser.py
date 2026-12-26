"""The launch page's "New in" section as a release fills it (#3438), in a real browser: it keeps its
size whatever the release holds, shows its text as text, and is gone when there is nothing for it.
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_site as harness  # noqa: E402

SITE = Path(__file__).resolve().parents[2] / "docs" / "site"
_spec = importlib.util.spec_from_file_location("site_render_release_b", SITE / "render-release.py")
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)
MARKUP = "<img src=x onerror=\"document.title='run'\"> <b>bold</b>"


def release(highlights, note="A sentence of what changed for the person who runs it."):
    return {"version": "v0.8.0", "headline": "A headline.", "counts": {"feature": 31, "fix": 142},
            "highlights": [{"number": n, "url": f"{rr.REPO_URL}/pull/{n}", "title": f"wizard: change {n}",
                            "note": note} for n in range(101, 101 + highlights)]}


class Release(harness.SiteCase):
    def open(self, made, viewport=harness.DESKTOP):
        page = self.page(viewport)
        html = rr.show((SITE / "index.html").read_text(encoding="utf-8"), made)
        page.route(self.base, lambda route: route.fulfill(body=html, content_type="text/html"))
        page.goto(self.base, wait_until="load")
        return page

    def test_the_section_is_the_same_size_for_12_highlights_and_for_90(self):
        for viewport in (harness.DESKTOP, harness.MOBILE):
            sizes = []
            for count in (12, 90):
                page = self.open(rr.section(release(count)), viewport)
                self.assertEqual(page.locator("#release article").count(), 4)
                self.assertEqual(page.locator(".release-also a").count(), 7)
                self.assert_no_sideways_scroll(page)
                sizes.append(page.locator("#release").bounding_box()["height"])
            with self.subTest(viewport=viewport):
                self.assertAlmostEqual(sizes[0], sizes[1], delta=1)

    def test_markup_in_a_note_is_shown_as_typed(self):
        page = self.open(rr.section(release(1, MARKUP)))
        self.assertIn(MARKUP, page.locator("#release article").inner_text())
        self.assertEqual(page.locator("#release img, #release b").count(), 0)
        self.assertNotEqual(page.title(), "run")

    def test_with_nothing_to_show_the_section_and_its_link_are_gone(self):
        page = self.open(None)
        self.assertFalse(page.locator("#release").is_visible())
        self.assertEqual(page.locator("a[href='#release']:visible").count(), 0)
        self.assertTrue(self.open(rr.section(release(2))).locator("#release").is_visible())


if __name__ == "__main__":
    unittest.main()
