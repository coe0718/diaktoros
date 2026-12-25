"""tools/site_links.py: a docs page's link to source opens on GitHub, and none leads nowhere (#3431).

The deploy and CI's site-artifact job run it on the real Jekyll build; these cases run it on
pages laid out by hand, with the link forms that build writes and those raw HTML allows.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import functools
import http.server
import io
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import site_links  # noqa: E402

BLOB, TREE = site_links.GITHUB + "/blob/main/", site_links.GITHUB + "/tree/main/"
SOURCES = {"diaktoros/", "diaktoros/cli/", "diaktoros/cli/common.py", "diaktoros/gate/__init__.py",
           ".github/workflows/ci.yml", ".github/scripts/plugin_guard.py", "ruff.toml", "scripts/",
           "tests/", "docs/", "docs/page.md"}


class Links(unittest.TestCase):
    def site(self, base: str = "/") -> Path:
        site = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("index.html", "docs/commands.html", "docs/corpus/a.json", "docs/nested/other.html"):
            (site / name).parent.mkdir(parents=True, exist_ok=True)
            (site / name).write_text("")
        (site / "docs" / "index.html").write_text(
            f'<link rel="canonical" href="https://dk.example{base}docs/" />')
        return site

    def run_on(self, *hrefs: str, base: str = "/", page: str = "docs/page.html"):
        """The page's hrefs afterwards, how many moved, and the problems."""
        site = self.site(base)
        (site / page).write_text("\n".join(f'<a class="x" href="{href}">t</a>' for href in hrefs))
        moved, problems = site_links.rewrite(site, SOURCES)
        return [link[2] for link in site_links._Tags((site / page).read_text()).links], moved, problems

    def refused(self, href: str, **where):
        after, moved, problems = self.run_on(href, **where)
        self.assertEqual((after, moved, len(problems)), ([href], 0, 1), problems)
        self.assertIn(f"{where.get('page', 'docs/page.html')} links {href}", problems[0])

    def test_source_links_open_on_github(self):
        # Root-relative is what Jekyll writes for a file it copied; it leaves ../ on the others.
        after, moved, problems = self.run_on(
            "/diaktoros/cli/common.py", "../diaktoros/gate/__init__.py", "../.github/workflows/ci.yml",
            "../.github/scripts/./plugin_guard.py", "/ruff.toml", "../scripts/", "../tests",
            "/diaktoros/cli/common.py#L10", "https://dk.example/ruff.toml")
        self.assertEqual(after, [
            BLOB + "diaktoros/cli/common.py", BLOB + "diaktoros/gate/__init__.py",
            BLOB + ".github/workflows/ci.yml", BLOB + ".github/scripts/plugin_guard.py",
            BLOB + "ruff.toml", TREE + "scripts", TREE + "tests", BLOB + "diaktoros/cli/common.py#L10",
            BLOB + "ruff.toml"])
        self.assertEqual((moved, problems), (9, []))

    def test_the_sites_own_and_other_sites_links_stay(self):
        hrefs = ["/", "/docs/", "/docs", "/docs/commands.html#update", "commands.html", "commands",
                 "#here", "", "corpus/a.json", "nested/other.html", "https://dk.example/docs/",
                 "https://example.com/tests/", "https://example.com/missing.html", "mailto:a@example.com"]
        self.assertEqual(self.run_on(*hrefs), (hrefs, 0, []))

    def test_a_site_under_a_subpath(self):
        after, moved, problems = self.run_on(
            "/diaktoros/", "/diaktoros/docs/commands.html", "/diaktoros/diaktoros/cli/common.py",
            "../diaktoros/gate/__init__.py", base="/diaktoros/")
        self.assertEqual(after, ["/diaktoros/", "/diaktoros/docs/commands.html",
                                 BLOB + "diaktoros/cli/common.py", BLOB + "diaktoros/gate/__init__.py"])
        self.assertEqual((moved, problems), (2, []))

    def test_a_link_to_nowhere_is_refused(self):
        for href in ("../diaktoros/no_such_file.py", "/docs/no-such-page.html", "corpus/", "http://[",
                     "https://dk.example/docs/missing.html", "http://dk.example/docs/missing.html"):
            with self.subTest(href):
                self.refused(href)

    def test_a_nested_page_is_read_from_where_it_is(self):
        # Vex, PR #3432 r1 F1: only docs/*.html was read.
        page = "docs/nested/page.html"
        self.refused("missing.html", page=page)
        self.refused("commands.html", page=page)     # in docs/, not in docs/nested/
        after, moved, problems = self.run_on("other.html", "../commands.html", "../../ruff.toml", page=page)
        self.assertEqual((after, moved, problems),
                         (["other.html", "../commands.html", BLOB + "ruff.toml"], 1, []))

    def test_a_link_off_the_subpath_is_refused(self):
        # Vex, PR #3432 r1 F2: a browser asks the domain's root for these, outside the site.
        for href in ("/docs/missing.html", "/docs/commands.html", "/ruff.toml", "../../docs/commands.html"):
            with self.subTest(href):
                self.refused(href, base="/diaktoros/")
        self.assertEqual(self.run_on("https://example.com/missing.html", base="/diaktoros/")[2], [])

    def test_every_way_html_writes_a_link(self):
        # Vex, PR #3432 r1 F3: only href="..." was read.
        forms = ("<a href='{}'>", "<a href={}>", "<A HREF = '{}' class=x>", '<a\n  title="a > b href=no"\n  href="{}">',
                 "<a href='{}' href='/'>", '<area href="{}"/>')
        for form in forms:
            with self.subTest(form):
                site = self.site()
                page = site / "docs" / "page.html"
                page.write_text("é\r\n<p>" + form.format("missing.html"), newline="")
                self.assertEqual(len(site_links.rewrite(site, SOURCES)[1]), 1)
                page.write_text("é\r\n<p>" + form.format("../ruff.toml") + "t", newline="")
                self.assertEqual(site_links.rewrite(site, SOURCES), (1, []))
                quoted = form.replace("'{}'", "{}").replace('"{}"', "{}").format(f'"{BLOB}ruff.toml"')
                self.assertEqual(page.read_bytes().decode(), "é\r\n<p>" + quoted + "t")

    def test_text_that_is_not_a_link_stays(self):
        site = self.site()
        page = site / "docs" / "page.html"
        text = ('<!-- <a href="gone.html"> --><script>x = \'<a href="gone.html">\'</script>'
                '<pre>&lt;a href="gone.html"&gt;</pre><a name="x">t</a>')
        page.write_text(text)
        self.assertEqual(site_links.rewrite(site, SOURCES), (0, []))
        self.assertEqual(page.read_text(), text)

    def test_a_trailing_slash_means_a_folder_as_it_does_when_served(self):
        # Vex, PR #3432 r1 F4: commands.html/ passed on the strength of commands.html.
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), functools.partial(Quiet, directory=str(self.site())))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for path, status in (("docs/commands.html", 200), ("docs/commands.html/", 404), ("docs/", 200)):
            with self.subTest(path):
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/{path}") as got:
                        answered = got.status
                except urllib.error.HTTPError as exc:
                    answered = exc.code
                    exc.close()
                self.assertEqual(answered, status)
                self.assertEqual(not self.run_on("/" + path)[2], status == 200)
        self.refused("commands/")
        self.refused("../ruff.toml/")

    def test_a_build_without_its_address_is_refused(self):
        site = self.site()
        (site / "docs" / "index.html").write_text("")
        self.assertIn("no canonical link", site_links.rewrite(site, SOURCES)[1][0])

    def test_source_is_what_git_tracks(self):
        # The build leaves site/ and _jekyll/ in the checkout; a link there is not a link to source.
        repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (repo / "a" / "b").mkdir(parents=True)
        (repo / "a" / "b" / "c.py").write_text("")
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        (repo / "site").mkdir()
        (repo / "site" / "index.html").write_text("")
        self.assertEqual(site_links.tracked(repo), {"a/", "a/b/", "a/b/c.py"})

    def test_the_exit_code_says_so(self):
        site = self.site()
        for href, code in (("../ruff.toml", 0), ("../gone.py", 1)):
            (site / "docs" / "page.html").write_text(f'<a href="{href}">t</a>')
            with contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(site_links, "tracked", return_value=SOURCES):
                self.assertEqual(site_links.main([str(site)]), code)


if __name__ == "__main__":
    unittest.main()
