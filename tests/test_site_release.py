"""docs/site/render-release.py renders docs/site/release.json into the launch page (#3438)."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import importlib.util
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SITE = Path(__file__).resolve().parents[1] / "docs" / "site"
_spec = importlib.util.spec_from_file_location("site_render_release", SITE / "render-release.py")
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)
PAGE = (SITE / "index.html").read_text()


def row(n, note=None, **more):
    return {"number": n, "url": f"{rr.REPO_URL}/pull/{n}", "title": f"change {n}", "note": note, **more}


def release(rows=(), **more):
    return {"version": "v0.8.0", "headline": "Try before you wire.", "highlights": list(rows),
            "counts": {"feature": 31, "fix": 1420, "docs": 1}, **more}


class Section(unittest.TestCase):
    def cards(self, html):
        return re.findall(r"<h3>(.*?)</h3>", html)

    def also(self, html):
        return re.findall(r">([^<]+)</a>", html.partition("Also: ")[2])

    def test_250_pull_requests_and_12_highlights_are_four_cards_a_line_and_a_sentence(self):
        html = rr.section(release([row(n, "why") for n in range(12, 0, -1)], counts={"fix": 250}))
        self.assertEqual(self.cards(html), ["change 12", "change 11", "change 10", "change 9"])
        self.assertEqual(self.also(html), [f"change {n}" for n in range(8, 2, -1)] + ["and 2 more"])
        self.assertIn('<p class="section-intro">250 fixes. <a href="' + rr.REPO_URL
                      + '/releases/tag/v0.8.0"', html)

    def test_only_a_highlight_with_a_note_gets_a_card_and_the_file_can_say_how_many(self):
        rows = [row(1), row(2, "two"), row(3, "three"), row(4, "")]
        html = rr.section(release(rows))
        self.assertEqual((self.cards(html), self.also(html)),
                         (["change 2", "change 3"], ["change 1", "change 4"]))
        self.assertIn('data-count="2"', html)
        html = rr.section(release(rows, cards=1))
        self.assertEqual((self.cards(html), self.also(html)),
                         (["change 2"], ["change 1", "change 3", "change 4"]))
        bare = rr.section(release(counts={}, headline=""))
        self.assertEqual((self.cards(bare), "Also" in bare, "What&rsquo;s new." in bare), ([], False, True))

    def test_the_file_cannot_ask_for_more_than_four_cards(self):
        rows = [row(n, "why") for n in range(1, 10)]
        for cards in (4, 5, 9):
            html = rr.section(release(rows, cards=cards))
            self.assertEqual((len(self.cards(html)), len(self.also(html))), (4, 5), cards)

    def test_a_card_can_link_a_guide_beside_its_pull_request(self):
        guide = {"text": "Read <the> guide", "url": rr.REPO_URL + "/blob/main/docs/native-macos.md"}
        html = rr.section(release([row(1, "why", more=guide)]))
        self.assertRegex(html, r'>See #1</a> &middot; <a href="[^"]+/docs/native-macos\.md"[^>]*>'
                               r"Read &lt;the&gt; guide</a>")
        for bad in ("x", {"text": "x"}, {"url": guide["url"]}, {**guide, "url": "https://x.test/"}):
            with self.subTest(bad=bad), self.assertRaises(rr.Unusable):
                rr.section(release([row(1, "why", more=bad)]))

    def test_v0_7_0s_mac_card_still_links_the_guide(self):
        self.assertIn(">Read the macOS guide</a>", rr.section(json.loads(
            (SITE / "release.json").read_text())))

    def test_the_counts_are_one_sentence(self):
        self.assertEqual(rr.counted({"docs": 1, "fix": 1420, "feature": 31}),
                         "31 features, 1,420 fixes and 1 docs change. ")
        self.assertEqual((rr.counted({"fix": 1}), rr.counted({"fix": 0})), ("1 fix. ", ""))

    def test_every_string_is_text_and_never_markup(self):
        bad = '<img src=x onerror=y> **b** "q"'
        html = rr.section(release([row(1, bad, title=bad), row(2, title=bad)], headline=bad))
        self.assertEqual(html.count("&lt;img src=x onerror=y&gt; **b** &quot;q&quot;"), 4)
        self.assertNotIn("<img", html)

    def test_a_file_the_page_cannot_use_is_refused(self):
        for bad in ([], release(version="0.8.0"), release(version=None), release(highlights={}),
                    release(highlights=["x"]), release(counts=[]), release(counts={"fix": "many"}),
                    release(cards=True), release([row(1, 7)]), release([row(1, "n", title="")]),
                    release([row("1", "n")]), release([row(1, "n", url="https://github.com/x/y/pull/1")]),
                    release([row(1, "n", url="javascript:alert(1)")])):
            with self.subTest(bad=bad), self.assertRaises(rr.Unusable):
                rr.section(bad)


class Main(unittest.TestCase):
    def render(self, text, latest="v0.8.0", argv=(), page=PAGE):
        """The page after a run with ``text`` as release.json (None: no file), the exit code, and
        what was said."""
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copy(SITE / "render-stats.py", root)
        (root / "index.html").write_text(page)
        (root / "data.json").write_text(json.dumps({"version": latest}))
        if text is not None:
            (root / "release.json").write_text(text)
        said = io.StringIO()
        with mock.patch.object(rr, "HERE", str(root)), contextlib.redirect_stdout(said), \
                contextlib.redirect_stderr(said):
            code = rr.main(list(argv))
        return (root / "index.html").read_text(), code, said.getvalue()

    def hidden(self, page):
        return [" hidden" in tag for tag in re.findall(r"<[^>]*\sdata-release\b[^>]*>", page)]

    def test_the_checked_in_page_is_the_checked_in_file(self):
        text = (SITE / "release.json").read_text()
        page, code, _ = self.render(text, argv=["--check-in"])
        self.assertEqual((page == PAGE, code), (True, 0), "run docs/site/render-release.py --check-in")
        self.assertEqual(self.hidden(PAGE), [False, False])

    def test_only_the_section_between_the_comments_changes(self):
        page, code, _ = self.render(json.dumps(release([row(1, "why")])))
        self.assertEqual((code, self.hidden(page)), (0, [False, False]))
        self.assertIn("New in v0.8.0", page)
        self.assertEqual(rr.BLOCK.sub("", page), rr.BLOCK.sub("", PAGE))

    def test_no_file_a_broken_one_or_another_versions_hides_the_section_and_its_link(self):
        for text, latest in ((None, "v0.8.0"), ("{", "v0.8.0"), ("[]", "v0.8.0"),
                             (json.dumps(release()), "v0.9.0"), (json.dumps(release()), None)):
            with self.subTest(text=text, latest=latest):
                page, code, said = self.render(text, latest)
                self.assertEqual((code, self.hidden(page)), (0, [True, True]))
                self.assertNotIn("release-title\">", page)
                self.assertIn("::warning::render-release: hidden", said)
                shown, _, _ = self.render(json.dumps(release()), page=page)      # and back again
                self.assertEqual(self.hidden(shown), [False, False])

    def test_the_page_from_before_the_redesign_is_left_alone(self):
        self.assertEqual(self.render(json.dumps(release()), page="<p>old</p>")[0], "<p>old</p>")

    def test_checking_in_a_broken_file_fails_and_writes_nothing(self):
        page, code, said = self.render('{"version": null}', argv=["--check-in"])
        self.assertEqual((page, code), (PAGE, 1))
        self.assertIn("version is not a release's", said)


if __name__ == "__main__":
    unittest.main()
