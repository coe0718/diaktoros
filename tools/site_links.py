"""Point the built docs' links to repository files at GitHub, and refuse a link to nowhere (#3431).

    python3 tools/site_links.py SITE_DIR

SITE_DIR is what the deploy uploads: the Jekyll build with docs/site/ laid over it. A docs page
links source as ``../diaktoros/cli/common.py``, which is right on GitHub. On the site that is a
download, or a 404 where the build leaves the file out. So a link on any page under docs/ to a
tracked file or folder outside docs/ is rewritten, in the artifact only, to that path on GitHub.
Every other link to the site's own host must lead to something in the artifact. Anchors
(``#section``) are not checked.
"""
from __future__ import annotations

import html
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit

REPO = Path(__file__).resolve().parents[1]
GITHUB = "https://github.com/coe0718/diaktoros"
# One attribute of a start tag: its name, and its value with any quotes.
ATTR = re.compile(r"""[\s/]+([^\s/>=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?""")


class _Tags(HTMLParser):
    """A page's links as (start, end, href), the span being the quoted value; and its canonical."""

    def __init__(self, text: str):
        super().__init__()
        self.links: list[tuple[int, int, str]] = []
        self.canonical = ""
        self._lines = [0, *(m.end() for m in re.finditer("\n", text))]
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        first = dict(reversed(attrs))                # a browser keeps the first of a repeated name
        href = (first.get("href") or "").strip()
        if tag == "link" and first.get("rel") == "canonical":
            self.canonical = href
        if tag not in ("a", "area") or first.get("href") is None:
            return
        line, column = self.getpos()
        at = self._lines[line - 1] + column
        value = next(m for m in ATTR.finditer(self.get_starttag_text(), len(tag) + 1)
                     if m[1].lower() == "href")
        self.links.append((at + value.start(2), at + value.end(2), href))


def tracked(repo: Path = REPO) -> set[str]:
    """Every tracked file and folder: not what a build left in the checkout."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, check=True, capture_output=True, text=True)
    files = set(filter(None, listed.stdout.split("\0")))
    return files | {f"{folder}/" for name in files for folder in PurePosixPath(name).parents[:-1]}


def _served(site: Path, path: str) -> bool:
    """Whether Pages answers ``path``, relative to the site's root, with a page or a file."""
    if not path or path.endswith("/"):               # a folder: only its index, never page.html/
        return (site / path / "index.html").is_file()
    return any(p.is_file() for p in (site / path, site / f"{path}.html", site / path / "index.html"))


def rewrite(site: Path, sources: set[str]) -> tuple[int, list[str]]:
    """Rewrite the pages under ``site``/docs: how many links moved, and the links to nowhere."""
    index = site / "docs" / "index.html"
    canonical = _Tags(index.read_bytes().decode()).canonical if index.is_file() else ""
    if not canonical.endswith("/docs/"):
        return 0, ["docs/index.html has no canonical link to say where the site is published"]
    # The published address, whether that is a domain's root or a path such as /diaktoros/.
    root = urljoin("https://site.invalid/", canonical).removesuffix("docs/")
    host, base = urlsplit(root).netloc, urlsplit(root).path
    moved, problems = 0, []
    for page in sorted((site / "docs").rglob("*.html")):
        name = page.relative_to(site).as_posix()
        text = page.read_bytes().decode()
        out, done = [], 0
        for start, end, href in _Tags(text).links:
            try:
                url = urlsplit(urljoin(root + quote(name), href))
            except ValueError:
                problems.append(f"{name} links {href}, which is not an address")
                continue
            if url.scheme not in ("http", "https") or url.netloc != host:
                continue                             # another site, or mailto:
            path = unquote(url.path.removeprefix(base))
            source = path if path in sources else f"{path}/"
            if url.path.startswith(base) and not source.startswith("docs/") and source in sources:
                kind = "tree" if source.endswith("/") else "blob"
                target = f"{GITHUB}/{kind}/main/{quote(source.rstrip('/'))}"
                target += f"#{url.fragment}" if url.fragment else ""
                out += [text[done:start], f'"{html.escape(target)}"']
                done = end
                moved += 1
            elif not (url.path.startswith(base) and _served(site, path)):
                problems.append(f"{name} links {href}, which the site does not have")
        if out:
            page.write_bytes("".join([*out, text[done:]]).encode())
    return moved, problems


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not (Path(argv[0]) / "docs").is_dir():
        print(__doc__.strip().splitlines()[0], "\nusage: site_links.py SITE_DIR", file=sys.stderr)
        return 2
    moved, problems = rewrite(Path(argv[0]), tracked())
    for problem in problems:
        print(f"::error::{problem}")
    print(f"docs links: {moved} pointed at GitHub, {len(problems)} to nowhere")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
