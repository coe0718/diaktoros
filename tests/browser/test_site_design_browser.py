"""The launch page's layout and its controls in a real browser: whole rows at every width, the two
compasses, the seat tabs, the theme button, and a page that keeps working with none of them.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser_site as harness  # noqa: E402

# Phone, small tablet, a laptop's half window (where the seats once left two empty cells), wide.
WIDTHS = (320, 390, 700, 768, 899, 960, 1119, 1280, 1440, 1920)
GRIDS = (".principles", ".seats", ".flow-chain", ".rules", ".stats", ".proof-points", ".release-points", ".docs-map nav")
CONTROLS = ("#theme-toggle", "#dial-bar", "#seat-tabs", "[data-copy=command-install]", "#share-bar")


class Design(harness.SiteCase):
    def open(self, viewport=harness.DESKTOP, javascript=True, **context):
        """A loaded page; ``context`` (``color_scheme``, ``reduced_motion``) is emulated on it."""
        page = self.page(viewport, javascript)
        if context:
            page.emulate_media(**context)
        page.goto(self.base, wait_until="load")
        return page

    def seat(self, page, dial):
        return page.locator(dial).get_attribute("data-seat")

    def wait_seat(self, page, dial, seat):
        page.locator(f"{dial}[data-seat={seat}]").wait_for(state="attached", timeout=5_000)

    def test_every_grid_fills_its_rows_at_every_width(self):
        page = self.open()
        for width in WIDTHS:
            page.set_viewport_size({"width": width, "height": 900})
            self.assert_no_sideways_scroll(page)
            for grid in GRIDS:
                with self.subTest(width=width, grid=grid):
                    rows = page.locator(grid).evaluate("""g => {
                        const rows = {};
                        for (const c of g.children) {
                            const box = c.getBoundingClientRect();
                            if (box.width) rows[Math.round(box.top)] = (rows[Math.round(box.top)] || 0) + 1;
                        }
                        return Object.values(rows); }""")
                    self.assertTrue(rows)
                    self.assertEqual(len(set(rows)), 1, f"rows of {rows}: the last one is not full")

    def test_the_page_asks_only_its_own_server(self):
        page = self.page()
        asked = []
        page.on("request", lambda request: asked.append(request.url))
        page.goto(self.base, wait_until="networkidle")
        self.assertEqual([url for url in asked if not url.startswith(self.base)], [])
        self.assertEqual(sum(url.endswith(".woff2") for url in asked), 3)

    def test_the_hero_compass_turns_to_the_picked_step_and_stops(self):
        page = self.open()
        self.assertEqual(self.seat(page, "#hero-dial"), "reviewer")
        page.locator("#dial-ticks button").nth(5).click()
        self.assertEqual(self.seat(page, "#hero-dial"), "adjudicator")
        self.assertEqual(page.locator("#dial-play").inner_text(), "Play")
        self.assertEqual(page.locator("#dial-steps > li:visible").count(), 1)
        self.assertIn("ACCEPT", page.locator("#dial-steps").inner_text())
        page.wait_for_timeout(4_600)                        # past one step of the clock
        self.assertEqual(self.seat(page, "#hero-dial"), "adjudicator")

    def test_the_hero_compass_waits_for_a_press_under_reduced_motion(self):
        page = self.open(reduced_motion="reduce")
        self.assertEqual(page.locator("#dial-play").inner_text(), "Play")
        page.wait_for_timeout(4_600)
        self.assertEqual(self.seat(page, "#hero-dial"), "reviewer")

    def test_the_case_compass_follows_the_timeline(self):
        page = self.open()
        for step, seat in ((1, "fixer"), (4, "reviewer"), (5, "adjudicator"), (6, "human")):
            page.locator("#case-steps > li").nth(step).evaluate(
                "li => scrollTo({top: li.getBoundingClientRect().top + scrollY - innerHeight * .37,"
                " behavior: 'instant'})")
            self.wait_seat(page, "#case-dial", seat)

    def test_seat_tabs_show_one_seat_on_a_small_screen_and_all_on_a_wide_one(self):
        page = self.open(harness.MOBILE)
        self.assertEqual(page.locator(".seat:visible").count(), 1)
        page.locator("#seat-tabs button", has_text="Adjudicator").click()
        self.assertEqual(page.locator(".seat:visible").get_attribute("data-seat"), "adjudicator")
        page.set_viewport_size(harness.DESKTOP)
        self.assertEqual(page.locator(".seat:visible").count(), 4)
        self.assertFalse(page.locator("#seat-tabs").is_visible())

    def test_the_theme_button_switches_colours_and_logo_and_is_remembered(self):
        for system, other in (("dark", "light"), ("light", "dark")):
            with self.subTest(system=system):
                page = self.open(color_scheme=system)
                ground = "getComputedStyle(document.body).backgroundColor"
                logo = "document.querySelector('.mast-logo').currentSrc"
                before = page.evaluate(ground)
                self.assertIn(f"wordmark-{system}", page.evaluate(logo))
                page.locator("#theme-toggle").click()
                page.wait_for_function(f"{logo}.includes('wordmark-{other}')")
                self.assertNotEqual(page.evaluate(ground), before)
                page.reload(wait_until="load")
                self.assertIn(f"wordmark-{other}", page.evaluate(logo))
                page.locator("#theme-toggle").click()
                self.assertEqual(page.evaluate(ground), before)

    def test_without_javascript_every_seat_shows_and_no_dead_control_does(self):
        page = self.open(harness.MOBILE, javascript=False)
        self.assertEqual(page.locator(".seat:visible").count(), 4)
        self.assertTrue(page.locator("#dial-steps > li").first.is_visible())
        for control in CONTROLS:
            self.assertFalse(page.locator(control).is_visible(), control)

    def test_the_try_section_and_the_link_to_it_are_shown_or_hidden_together(self):
        page = self.open()
        self.assertEqual(page.locator("#try").is_visible(), page.locator("#try-link").is_visible())
        page.evaluate("['try', 'try-link'].forEach(id => { document.getElementById(id).hidden = false; })")
        self.assertTrue(page.locator("#try").is_visible())
        for width in WIDTHS:                                # it fits the day it is switched on
            page.set_viewport_size({"width": width, "height": 900})
            self.assert_no_sideways_scroll(page)


if __name__ == "__main__":
    unittest.main()
