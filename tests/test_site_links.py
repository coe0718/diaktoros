"""tools/site_links.py: a docs page's link to source opens on GitHub, and none leads nowhere (#3431).

The deploy and CI's site-artifact job run it on the real Jekyll build; these cases run it on
pages laid out by hand, with the link forms that build writes and those raw HTML allows.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import functools
import html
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

    def test_the_sites_own_host_however_it_is_spelled(self):
        # Vex, PR #3432 r2 F5: DK.EXAMPLE and dk.example:443 passed for other sites.
        for own in ("https://DK.EXAMPLE", "https://dk.example:443", "http://dk.example:80",
                    "https://dk.example.", "https://me@dk.example", "https://dk%2Eexample", "//Dk.Example"):
            with self.subTest(own):
                self.refused(own + "/docs/missing.html")
                self.assertEqual(self.run_on(own + "/ruff.toml", own + "/docs/commands.html", own),
                                 ([BLOB + "ruff.toml", own + "/docs/commands.html", own], 1, []))
        others = ["https://elsewhere.example/docs/missing.html", "https://dk.example:8443/docs/missing.html",
                  "https://dk.example.org/missing.html", "https://www.dk.example/missing.html"]
        self.assertEqual(self.run_on(*others), (others, 0, []))
        self.refused("https://dk.example:port/docs/")

    def test_a_backslash_is_refused_whatever_the_host(self):
        # #3446: a browser reads it as "/", so the first asks dk.example for a page it doesn't have.
        for href in (r"https://dk.example\@elsewhere.example/docs/missing.html",
                     r"https:\\dk.example\docs\missing.html", r"https://elsewhere.example\page.html",
                     r"..\ruff.toml", "https://elsewhere.example/&#92;page.html"):
            with self.subTest(href):
                after, moved, problems = self.run_on(href)
                self.assertEqual((after, moved, len(problems)), ([html.unescape(href)], 0, 1), problems)
                self.assertIn("which has a backslash", problems[0])
        plain = ["https://elsewhere.example/docs/missing.html", "https://elsewhere.example/a%5cb"]
        self.assertEqual(self.run_on(*plain), (plain, 0, []))
        self.assertIn("does not have", self.run_on("a%5cb")[2][0])      # looked up as any other name

    def test_a_path_is_decoded_and_resolved_before_it_is_looked_up(self):
        # Vex, PR #3432 r2 F6: encoded dots reached a file beside the site.
        site = self.site()
        inner = site / "inner"
        (inner / "docs").mkdir(parents=True)
        (inner / "docs" / "index.html").write_text((site / "docs" / "index.html").read_text())
        (site / "outside.txt").write_text("")
        for up in ("%2e%2e/%2e%2e/", "..%2f..%2f", "%2E%2E%2F%2e.%2F", "../../"):
            with self.subTest(up):
                (inner / "docs" / "page.html").write_text(f'<a href="/docs/{up}outside.txt">t</a>')
                self.assertEqual(len(site_links.rewrite(inner, SOURCES)[1]), 1)
        served = ["/docs/%2e%2e/docs/commands.html", "/docs%2fcommands.html", "%63ommands.html",
                  "/docs//commands.html", "./commands.html", "nested/..",
                  "nested/%2e%2e/../docs/commands.html",        # up twice, as a browser counts it
                  "https://dk.example/..", "https://dk.example/%2e%2e/docs/"]   # stops at the root
        self.assertEqual(self.run_on(*served), (served, 0, []))
        self.assertEqual(self.run_on("%2e%2e/ruff.toml", "..%2fscripts/")[0],
                         [BLOB + "ruff.toml", TREE + "scripts"])
        self.refused("/diaktoros/%2e%2e/docs/commands.html", base="/diaktoros/")
        self.refused("commands.html%20")
        self.refused("..%2f../")                                # above the root: Pages answers 400
        self.assertEqual(self.run_on("/diaktoros", base="/diaktoros/"), (["/diaktoros"], 0, []))

    def test_a_pages_base_moves_its_links(self):
        site = self.site()
        (site / "docs" / "page.html").write_text('<base href="nested/"><a href="other.html">t</a>'
                                                 '<a href="commands.html">t</a>')
        self.assertEqual(site_links.rewrite(site, SOURCES), (
            0, ["docs/page.html links commands.html, which the site does not have"]))

    def test_a_base_with_a_backslash_is_refused(self):
        # Vex, PR #3448 r1 F2: a browser asks dk.example for missing.html; it passed as another site's.
        site = self.site()
        for base in (r"https://dk.example\@elsewhere.example/docs/", r"nested\\"):
            with self.subTest(base):
                (site / "docs" / "page.html").write_text(f'<base href="{base}"><a href="missing.html">t</a>')
                self.assertEqual(site_links.rewrite(site, SOURCES), (
                    0, [f"docs/page.html has the base {base}, which has a backslash"]))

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
