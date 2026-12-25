"""tools/site_links.py: a docs page's link to source opens on GitHub, and none leads nowhere (#3431).

The deploy and CI's site-artifact job run it on the real Jekyll build; these cases run it on
pages laid out by hand, with the link forms that build writes.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import site_links  # noqa: E402

BLOB, TREE = site_links.GITHUB + "/blob/main/", site_links.GITHUB + "/tree/main/"


class Links(unittest.TestCase):
    def run_on(self, *hrefs: str, base: str = "") -> tuple[list[str], int, list[str]]:
        """The page's hrefs afterwards, how many moved, and the problems."""
        site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (site / "docs" / "corpus").mkdir(parents=True)
        for name in ("index.html", "docs/index.html", "docs/commands.html", "docs/corpus/a.json"):
            (site / name).write_text("")
        page = site / "docs" / "page.html"
        page.write_text(f'<link rel="stylesheet" href="{base}/assets/css/style.css?v=1">\n'
                        + "\n".join(f'<a class="x" href="{href}">t</a>' for href in hrefs))
        moved, problems = site_links.rewrite(site)
        return [m[2] for m in site_links.LINK.finditer(page.read_text())], moved, problems

    def test_source_links_open_on_github(self):
        # Root-relative is what Jekyll writes for a file it copied; it leaves ../ on the others.
        after, moved, problems = self.run_on(
            "/diaktoros/cli/common.py", "../diaktoros/gate/__init__.py", "../.github/workflows/ci.yml",
            "../.github/scripts/./plugin_guard.py", "/ruff.toml", "../scripts/", "../tests/",
            "/diaktoros/cli/common.py#L10")
        self.assertEqual(after, [
            BLOB + "diaktoros/cli/common.py", BLOB + "diaktoros/gate/__init__.py",
            BLOB + ".github/workflows/ci.yml", BLOB + ".github/scripts/plugin_guard.py",
            BLOB + "ruff.toml", TREE + "scripts", TREE + "tests", BLOB + "diaktoros/cli/common.py#L10"])
        self.assertEqual((moved, problems), (8, []))

    def test_the_sites_own_and_other_sites_links_stay(self):
        hrefs = ["/", "/docs/", "/docs/commands.html#update", "commands.html", "#here",
                 "corpus/a.json", "https://example.com/tests/", "mailto:a@example.com"]
        self.assertEqual(self.run_on(*hrefs), (hrefs, 0, []))

    def test_a_site_under_a_subpath(self):
        after, moved, problems = self.run_on(
            "/diaktoros/", "/diaktoros/docs/commands.html", "/diaktoros/diaktoros/cli/common.py",
            "../diaktoros/gate/__init__.py", base="/diaktoros")
        self.assertEqual(after, ["/diaktoros/", "/diaktoros/docs/commands.html",
                                 BLOB + "diaktoros/cli/common.py", BLOB + "diaktoros/gate/__init__.py"])
        self.assertEqual((moved, problems), (2, []))

    def test_a_link_to_nowhere_is_a_problem(self):
        for href in ("../diaktoros/no_such_file.py", "/docs/no-such-page.html", "corpus/"):
            with self.subTest(href):
                after, moved, problems = self.run_on(href)
                self.assertEqual((after, moved, len(problems)), ([href], 0, 1))
                self.assertIn(f"docs/page.html links {href}", problems[0])

    def test_the_exit_code_says_so(self):
        site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (site / "docs").mkdir()
        for href, code in (("../ruff.toml", 0), ("../gone.py", 1)):
            (site / "docs" / "page.html").write_text(f'<a href="{href}">t</a>')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(site_links.main([str(site)]), code)


if __name__ == "__main__":
    unittest.main()
