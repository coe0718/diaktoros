"""docs/site/render-release.py writes the latest release's notes into the launch page."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SITE = Path(__file__).resolve().parents[1] / "docs" / "site"
_spec = importlib.util.spec_from_file_location("site_render_release", SITE / "render-release.py")
rr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rr)
PAGE = (SITE / "index.html").read_text()
PR = rr.REPO_URL + "/pull/"


def release(body, name="v0.8.0: try before you wire", tag="v0.8.0"):
    return {"tag_name": tag, "name": name, "body": body, "html_url": rr.REPO_URL + "/releases/tag/" + tag}


def drafted(count):
    """Notes as ``hermes dk release --format release`` writes them, for ``count`` highlights."""
    from diaktoros.release_notes_text import _line
    rows = [_line({"title": f"try: change {n} <b>", "number": n, "url": PR + str(n), "author": "drey-coe1",
                   "turns": {}, "backport": False, "backport_of": "", "reverts_ref": "", "restored": [],
                   "kind_by_title": False}) for n in range(1, count + 1)]
    return "\n".join(["# Draft: coe0718/diaktoros, what changed since v0.7.0", "",
                      "410 pull requests · 2,000 loop turns", "", "From v0.7.0 to main.", "",
                      "## Highlights", "", *rows, "", "<details><summary>Features (9)</summary>", "",
                      "- hidden ([#99](x))", "", "</details>"])


class Section(unittest.TestCase):
    def heads(self, html):
        return re.findall(r"<h3>(.*?)</h3>", html)

    def test_drafted_highlights_become_cards_that_link_their_pull_requests(self):
        for count, shown in ((1, 1), (3, 3), (6, 4)):
            html = rr.section(release(drafted(count)))
            self.assertEqual(self.heads(html), [f"try: change {n} &lt;b&gt;" for n in range(1, shown + 1)])
            self.assertIn(f'data-count="{shown}"', html)
            self.assertIn(f'<a href="{PR}1" target="_blank" rel="noopener noreferrer">See #1</a>', html)
        self.assertIn("05 / New in v0.8.0", html)
        self.assertIn('id="release-title">Try before you wire.</h2>', html)
        self.assertIn("410 pull requests · 2,000 loop turns <a", html)
        self.assertNotIn("#99", html)

    def test_highlights_a_person_wrote(self):
        html = rr.section(release("Hi. More.\n\n## Highlights\n- **Try it first.** One `hermes dk try`,\n"
                                  "  no loop (#7).\n- Plain words\n"))
        self.assertEqual(self.heads(html), ["Try it first.", "Plain words"])
        self.assertIn(f'<p>One <code>hermes dk try</code>, no loop (<a href="{rr.REPO_URL}/issues/7"', html)
        self.assertIn('<p class="section-intro">Hi. <a', html)

    def test_notes_without_highlights_give_their_first_two_sections(self):
        body = ("## Diaktoros 0.7.0\n\n154 pull requests. Below.\n\n### Mac\nA backend.\n- off\n\n"
                "### Only a list\n- x\n\n### Secrets\nThey stay.\n\n### Fixes\nMany.\n")
        html = rr.section(release(body, tag="v0.7.0", name="v0.7.0: first light on Mac"))
        self.assertEqual(self.heads(html), ["Mac", "Secrets"])
        self.assertIn("First light on Mac.", html)

    def test_the_notes_are_never_html(self):
        html = rr.section(release("## Highlights\n- **<script>x</script>** <img src=x onerror=y> "
                                  "[a](javascript:alert) [b](https://ok.test/\"><i>) `<u>`\n",
                                  name='v0.8.0: <svg onload="x">'))
        self.assertEqual(set(re.findall(r"<([a-z0-9]+)", html)) - {
            "div", "h2", "h3", "p", "a", "article", "code"}, set())
        self.assertNotIn('href="javascript', html)

    def test_another_repositorys_release_is_refused(self):
        with self.assertRaises(ValueError):
            rr.section({**release(drafted(1)), "html_url": "https://github.com/x/y/releases/tag/v0.8.0"})


class Main(unittest.TestCase):
    def run_main(self, data):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        page = root / "index.html"
        page.write_text(PAGE)
        (root / "r.json").write_text(data)
        with mock.patch.object(rr, "PAGE", str(page)), contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(rr.main([str(root / "r.json")]), 0)
        return page.read_text(), said.getvalue()

    def test_only_the_section_between_the_comments_changes(self):
        html, _ = self.run_main(json.dumps(release(drafted(2))))
        self.assertNotEqual(html, PAGE)
        self.assertEqual(rr.BLOCK.sub("", html), rr.BLOCK.sub("", PAGE))
        self.assertEqual(html.count('id="release-title"'), 1)
        self.assertEqual(self.run_main(json.dumps(release(drafted(2))))[0], html)

    def test_notes_it_cannot_use_leave_the_page_as_checked_in(self):
        for data in ("{", "{}", "[]", json.dumps(release("")), json.dumps(release(None))):
            html, said = self.run_main(data)
            self.assertEqual(html, PAGE)
            self.assertIn("::warning::render-release", said)


if __name__ == "__main__":
    unittest.main()
