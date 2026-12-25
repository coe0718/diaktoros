"""Point the built docs' links to repository files at GitHub, and refuse a link to nowhere (#3431).

    python3 tools/site_links.py SITE_DIR

SITE_DIR is what the deploy uploads: the Jekyll build with docs/site/ laid over it. A docs page
links source as ``../diaktoros/cli/common.py``, which is right on GitHub. On the site that is a
download, or a 404 where the build leaves the file out. So a docs page's link to anything in the
repository outside docs/ is rewritten, in the artifact only, to that file or folder on GitHub.
Any other local link a docs page is left with must lead to something in the artifact.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

REPO = Path(__file__).resolve().parents[1]
GITHUB = "https://github.com/coe0718/diaktoros"
LINK = re.compile(r'(<a\s(?:[^>]*\s)?href=")([^"]*)(")')
# The site's own path ("" at a domain's root, /diaktoros on github.io), as Jekyll wrote it.
BASE = re.compile(r'<link rel="stylesheet" href="(/[^"]*)?/assets/css/style\.css')
HOST = "https://site.invalid"


def _served(site: Path, path: str) -> bool:
    """Whether Pages would answer ``path`` (relative to the site's root) with a file."""
    target = site / path
    return any(p.is_file() for p in (target, target / "index.html", site / f"{path}.html"))


def rewrite(site: Path, repo: Path = REPO) -> tuple[int, list[str]]:
    """Rewrite the docs pages under ``site``: how many links moved, and the links to nowhere."""
    moved, problems = 0, []
    for page in sorted((site / "docs").glob("*.html")):
        html = page.read_text(encoding="utf-8")
        found = BASE.search(html)
        root = f"{HOST}{found[1] or '' if found else ''}/"

        def link(match: re.Match, page: Path = page, root: str = root) -> str:
            nonlocal moved
            url = urlsplit(urljoin(f"{root}docs/{page.name}", match[2]))
            if not url.geturl().startswith(root):
                return match[0]                      # another site, or mailto:
            path = unquote(url.geturl()[len(root):].partition("#")[0].partition("?")[0]).rstrip("/")
            source = repo / path
            if path and path.split("/")[0] != "docs" and source.exists():
                moved += 1
                kind = "tree" if source.is_dir() else "blob"
                fragment = f"#{url.fragment}" if url.fragment else ""
                return f"{match[1]}{GITHUB}/{kind}/main/{path}{fragment}{match[3]}"
            if not _served(site, path):
                problems.append(f"docs/{page.name} links {match[2]}, which the site does not have")
            return match[0]

        page.write_text(LINK.sub(link, html), encoding="utf-8")
    return moved, problems


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not (Path(argv[0]) / "docs").is_dir():
        print(__doc__.strip().splitlines()[0], "\nusage: site_links.py SITE_DIR", file=sys.stderr)
        return 2
    moved, problems = rewrite(Path(argv[0]))
    for problem in problems:
        print(f"::error::{problem}")
    print(f"docs links: {moved} pointed at GitHub, {len(problems)} to nowhere")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
