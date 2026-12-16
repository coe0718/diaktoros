"""docs/site/render-stats.py writes the deploy's snapshot into the launch page's HTML (#3040).

Vex, PR #3119 r1 F1: the figures a visitor sees before the page's script answers, or without
JavaScript, were the checked-in values under a note that called them the last deployment's
snapshot. The deploy now renders its snapshot into the HTML, dated, and the checked-in page says
its figures are the checked-in ones. These tests render fixed snapshots into the real page and
read the result as HTML.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from test_site_refresh import (NODE, SHOWN, SITE, SNAPSHOT, SOME_MISSING,
                               extract_refresh_script, hardcoded_fallbacks)

_spec = importlib.util.spec_from_file_location("site_render_stats", SITE / "render-stats.py")
render_stats = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render_stats)

PAGE = (SITE / "index.html").read_text()
CHECKED_IN_NOTE = "Figures checked in with this page"
NOTE = re.compile(r'<span class="stats-freshness-text">([^<]*)</span>')


def notes(html):
    return NOTE.findall(html)


def skeleton(html):
    """The page with every figure's and note's text emptied: what rendering must not change."""
    html = re.sub(r'(data-site="\w+"[^>]*>)[^<]*', r"\1", html)
    return NOTE.sub('<span class="stats-freshness-text"></span>', html)


class RenderStats(unittest.TestCase):
    def render(self, data):
        return render_stats.render(PAGE, data)

    def assertShows(self, html, want, checked_in=()):
        """Every data-site element shows ``want[key]``, or its checked-in text for ``checked_in``."""
        before = hardcoded_fallbacks(PAGE)
        after = hardcoded_fallbacks(html)
        self.assertEqual([k for k, _ in after], [k for k, _ in before])
        for (key, text), (_, original) in zip(after, before, strict=False):
            self.assertEqual(text, original if key in checked_in else want[key], key)
        self.assertEqual(skeleton(html), skeleton(PAGE), "rendering changed more than the figures")

    def test_the_checked_in_page_does_not_claim_a_deploy_snapshot(self):
        # Its figures are the checked-in data.json's (test_site_refresh holds them equal), so
        # with JavaScript off, or before data.json answers, the note must say exactly that.
        self.assertEqual(notes(PAGE), [CHECKED_IN_NOTE] * 2)
        for text in notes(PAGE) + re.findall(r'<p class="(?:section-intro|strip-note)">(.*?)</p>', PAGE):
            self.assertNotRegex(text.lower(), r"last deploy|deployment|taken at|snapshot from|snapshot of \d")

    def test_a_full_snapshot_fills_every_figure_its_date_and_both_notes(self):
        html = self.render(SNAPSHOT)
        self.assertShows(html, SHOWN)
        self.assertEqual(notes(html), ["Snapshot of 2026-01-02"] * 2)
        self.assertIn(extract_refresh_script(), html)   # the page's script is left as it is

    def test_the_shipped_snapshot_renders_the_checked_in_figures_dated(self):
        data = json.loads((SITE / "data.json").read_text())
        html = self.render(data)
        self.assertEqual(hardcoded_fallbacks(html), hardcoded_fallbacks(PAGE))
        self.assertEqual(notes(html), ["Snapshot of " + data["generated"]] * 2)

    def test_figures_the_snapshot_cannot_supply_keep_their_checked_in_text(self):
        snap = {k: v for k, v in SNAPSHOT.items() if k not in ("commits_year", "stars")}
        snap.update(last_activity="just now", forks=True, version="", prs_open=float("inf"))
        html = self.render(snap)
        gone = ("commits_year", "stars", "last_activity", "forks", "version", "prs_open")
        self.assertShows(html, SHOWN, checked_in=gone)
        self.assertEqual(notes(html), ["Snapshot of 2026-01-02" + SOME_MISSING] * 2)

    def test_an_undated_snapshot_says_its_date_is_unknown(self):
        for generated in (None, "yesterday", "", 20260102, "2026-01-02\n"):
            snap = {k: v for k, v in SNAPSHOT.items() if k not in ("generated", "refreshed_at")}
            if generated is not None:
                snap["generated"] = generated
            with self.subTest(generated=generated):
                html = self.render(snap)
                self.assertShows(html, dict(SHOWN, generated="unknown"))
                self.assertEqual(notes(html), ["Snapshot date unknown"] * 2)

    def test_a_kept_commit_count_says_its_own_date(self):
        # Vex, PR #3119 r2 F4: the rest read on 2026-12-01, the count kept from 2020-01-01.
        snap = dict(SNAPSHOT, generated="2020-01-01", refreshed_at="2026-12-01T00:00:00Z")
        html = self.render(snap)
        self.assertShows(html, dict(SHOWN, generated="2026-12-01"))
        self.assertEqual(notes(html), ["Snapshot of 2026-12-01 · commit count as of 2020-01-01"] * 2)
        undated = {k: v for k, v in snap.items() if k != "generated"}
        self.assertEqual(notes(self.render(undated)),
                         ["Snapshot of 2026-12-01 · commit count undated"] * 2)

    def test_counts_are_formatted_as_the_page_script_formats_them(self):
        values = [0, 7, 1234, 1234567, 12.0, 1234.5, 0.12345, 2.0005, -3]
        want = [render_stats.shown("stars", v) for v in values]
        self.assertEqual(want[:6], ["0", "7", "1,234", "1,234,567", "12", "1,234.5"])
        if not NODE:
            self.skipTest("node unavailable")
        js = "console.log(JSON.stringify(%s.map(v => v.toLocaleString('en-US'))))" % json.dumps(values)
        got = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(json.loads(got.stdout), want)

    def test_the_lists_are_the_page_scripts(self):
        script = extract_refresh_script()
        for name in ("DISPLAY_KEYS", "COUNT_KEYS"):
            listed = re.search(r"var %s = \[([^\]]*)\]" % name, script)[1]
            self.assertEqual(re.findall(r"'(\w+)'", listed), getattr(render_stats, name), name)
        self.assertIn("'%s'" % SOME_MISSING, script)

    def test_text_is_escaped_and_scripts_are_never_touched(self):
        page = ('<script>var a = \'<span class="stats-freshness-text">keep</span>\';'
                ' var b = \'<b data-site="version">keep</b>\';</script><!-- <i data-site="stars">'
                'keep</i> --><span class="stats-freshness-text">old</span>'
                '<b data-site="version">old</b><i data-site="stars">old</i>'
                '<span class="x stats-freshness-text y">old</span><i x-data-site="stars">keep</i>')
        html = render_stats.render(page, dict(SNAPSHOT, version="<v&1>"))
        self.assertEqual(html.count("keep"), 4)
        self.assertIn('<b data-site="version">&lt;v&amp;1&gt;</b>', html)
        self.assertIn('<i data-site="stars">5</i>', html)
        self.assertIn('<span class="stats-freshness-text">Snapshot of 2026-01-02</span>', html)
        self.assertIn('<span class="x stats-freshness-text y">Snapshot of 2026-01-02</span>', html)

    def test_rendering_is_idempotent(self):
        for snap in (SNAPSHOT, {"stars": 9}, json.loads((SITE / "data.json").read_text())):
            with self.subTest(snapshot=snap):
                once = self.render(snap)
                self.assertEqual(render_stats.render(once, snap), once)


class RenderStatsMain(unittest.TestCase):
    """The deploy step: whatever data.json holds, the page is either rendered whole or left as
    checked in, and the step exits 0."""

    def files(self, data):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        page = root / "index.html"
        page.write_text(PAGE)
        data_path = root / "data.json"
        if data is not None:
            data_path.write_text(data if isinstance(data, str) else json.dumps(data))
        return str(data_path), page

    def main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = render_stats.main(list(args))
        return code, out.getvalue()

    def test_a_snapshot_is_rendered_into_the_page(self):
        data, page = self.files(SNAPSHOT)
        self.assertEqual(self.main(data, str(page))[0], 0)
        self.assertEqual(page.read_text(), render_stats.render(PAGE, SNAPSHOT))
        self.assertEqual(notes(page.read_text()), ["Snapshot of 2026-01-02"] * 2)
        self.assertEqual(self.main(data, str(page))[0], 0)          # a second run changes nothing
        self.assertEqual(page.read_text(), render_stats.render(PAGE, SNAPSHOT))
        self.assertEqual(sorted(os.listdir(page.parent)), ["data.json", "index.html"])

    def test_an_unreadable_or_empty_snapshot_leaves_the_page_as_checked_in(self):
        for data in (None, "", "{", "[1, 2]", '"data"', "{}", '{"stars": NaN}',
                     {"generated": "2026-01-02", "error": "x"}, {"stars": "11", "version": ""}):
            with self.subTest(data=data):
                path, page = self.files(data)
                code, said = self.main(path, str(page))
                self.assertEqual(code, 0)
                self.assertEqual(page.read_text(), PAGE)
                self.assertIn("::warning::render-stats", said)
                self.assertIn("keeps its checked-in figures", said)

    def test_a_failed_write_leaves_the_page_whole(self):
        data, page = self.files(SNAPSHOT)
        with unittest.mock.patch.object(render_stats.os, "replace", side_effect=OSError("disk")):
            code, said = self.main(data, str(page))
        self.assertEqual((code, page.read_text()), (0, PAGE))
        self.assertIn("OSError: disk", said)
        self.assertEqual(sorted(os.listdir(page.parent)), ["data.json", "index.html"])

    def test_a_usage_error_is_refused(self):
        self.assertEqual(self.main("only-one")[0], 2)


if __name__ == "__main__":
    unittest.main()
