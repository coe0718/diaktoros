"""Point the built docs' links to repository files at GitHub, and refuse a link to nowhere (#3431).

    python3 tools/site_links.py SITE_DIR

SITE_DIR is what the deploy uploads: the Jekyll build with docs/site/ laid over it. A docs page
links source as ``../diaktoros/cli/common.py``, which is right on GitHub. On the site that is a
download, or a 404 where the build leaves the file out. So a link on any page under docs/ to a
tracked file or folder outside docs/ is rewritten, in the artifact only, to that path on GitHub.
Every other link to the site's own host must lead to something in the artifact. A link or base
with a backslash is refused, whatever its host: a browser reads it as a slash (#3446). Anchors
(``#section``) are not checked.
"""
from __future__ import annotations

import html
import posixpath
import re
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit

REPO = Path(__file__).resolve().parents[1]
GITHUB = "https://github.com/coe0718/diaktoros"
# One attribute of a start tag: its name, and its value with any quotes.
ATTR = re.compile(r"""[\s/]+([^\s/>=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?""")

BLANK = "".join(map(chr, range(33)))                 # what a browser drops around an address


class _Tags(HTMLParser):
    """A page's links as (start, end, href), the span being the quoted value; its canonical and base."""

    def __init__(self, text: str):
        super().__init__()
        self.links: list[tuple[int, int, str]] = []
        self.canonical = self.base = ""
        self._lines = [0, *(m.end() for m in re.finditer("\n", text))]
        self.feed(text)
        self.close()

    def handle_starttag(self, tag, attrs):
        first = dict(reversed(attrs))                # a browser keeps the first of a repeated name
        href = (first.get("href") or "").strip(BLANK)
        if tag == "link" and first.get("rel") == "canonical":
            self.canonical = href
        if tag == "base":
            self.base = self.base or href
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


def _host(url: SplitResult) -> tuple[str, int | None]:
    """The host and port asked, however they are spelled: no port is the scheme's own."""
    port = None if url.port == {"http": 80, "https": 443}.get(url.scheme) else url.port
    return unquote(url.hostname or "").lower().rstrip("."), port


def _path(url: SplitResult) -> str:
    """The path Pages looks up: decoded, then its dots and doubled slashes resolved.

    A browser stops plain dots at the host's root before it asks. Encoded slashes can still climb
    above it, which Pages answers 400: such a path keeps its leading ``..``.
    """
    folder = unquote(url.path).endswith(("/", "/.", "/.."))
    asked = unquote(posixpath.normpath(f"/{url.path}"))
    path = posixpath.normpath(asked.lstrip("/"))
    if path == ".." or path.startswith("../"):
        return path
    path = "" if path == "." else path
    return f"/{path}/" if folder and path else f"/{path}"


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
    host, base = _host(urlsplit(root)), _path(urlsplit(root))
    moved, problems = 0, []
    for page in sorted((site / "docs").rglob("*.html")):
        name = page.relative_to(site).as_posix()
        text = page.read_bytes().decode()
        out, done = [], 0
        tags = _Tags(text)
        if "\\" in tags.base:                       # every relative link would be read through it
            problems.append(f"{name} has the base {tags.base}, which has a backslash")
            continue
        for start, end, href in tags.links:
            if "\\" in href:
                problems.append(f"{name} links {href}, which has a backslash")
                continue
            try:
                # A browser reads %2e as a dot before it resolves the address.
                url = urlsplit(urljoin(urljoin(root + quote(name), tags.base),
                                       re.sub("%2e", ".", href, flags=re.I)))
                own = url.scheme in ("http", "https") and _host(url) == host
            except ValueError:
                problems.append(f"{name} links {href}, which is not an address")
                continue
            if not own:
                continue                             # another site, or mailto:
            path = _path(url)
            path = base if f"{path}/" == base else path
            inside, path = path.startswith(base), path.removeprefix(base)
            source = path if path in sources else f"{path}/"
            if inside and not source.startswith("docs/") and source in sources:
                kind = "tree" if source.endswith("/") else "blob"
                target = f"{GITHUB}/{kind}/main/{quote(source.rstrip('/'))}"
                target += f"#{url.fragment}" if url.fragment else ""
                out += [text[done:start], f'"{html.escape(target)}"']
                done = end
                moved += 1
            elif not (inside and _served(site, path)):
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
