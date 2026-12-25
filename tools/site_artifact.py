"""Check a built Pages artifact the way the published site is reached (#3044).

    python3 tools/site_artifact.py SITE_DIR

SITE_DIR is what the deploy uploads: the Jekyll build with docs/site/ laid over it. This serves it
under /diaktoros/, a subpath on purpose: the site is published at the root of
diaktoros.patchhive.dev, and relative links that work under a subpath work there too. It reads the
launch page, resolves the poster's src against /diaktoros/ the way a browser does and fetches it.
It fails unless that answers 200 image/webp with the pinned bytes, and unless nothing on the page or
in the artifact still serves poster.js. Stdlib only; prints what it checked.
"""
from __future__ import annotations

import functools
import hashlib
import http.server
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PREFIX = "/diaktoros/"
# The payload docs/site/poster.js held as a base64 data URL before #3044, byte for byte.
POSTER_SHA256 = "c6bf9b937be8d94c70c960f54194984d91bdfd315dea49fa334214418abec5cf"
POSTER_IMG = re.compile(r'<img\s[^>]*src="([^"]*diaktoros-poster\.webp)"')


class _Prefixed(http.server.SimpleHTTPRequestHandler):
    """Serves the artifact under PREFIX only; anything else is a 404, as on Pages."""

    # Pages answers .webp as image/webp; older Pythons' mimetypes may not know it.
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map, ".webp": "image/webp"}

    def translate_path(self, path: str) -> str:
        if not path.startswith(PREFIX):
            return str(Path(self.directory) / ".no-such-path")
        return super().translate_path("/" + path[len(PREFIX):])

    def log_message(self, *args) -> None:  # quiet: the checks print what matters
        pass


def _get(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.headers.get_content_type(), resp.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, "", b""


def check(site: Path) -> list[str]:
    """The problems with the artifact at ``site``; empty when it serves the poster as #3044 asks."""
    handler = functools.partial(_Prefixed, directory=str(site))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}{PREFIX}"
    try:
        return _problems(site, base)
    finally:
        server.shutdown()
        server.server_close()


def _problems(site: Path, base: str) -> list[str]:
    status, _, page = _get(base)
    if status != 200:
        return [f"{PREFIX} answered {status}, not the launch page"]
    html = page.decode("utf-8", "replace")
    problems = []
    found = POSTER_IMG.search(html)
    if not found:
        problems.append("the launch page has no <img> for diaktoros-poster.webp")
    else:
        url = urllib.parse.urljoin(base, found[1])
        status, kind, body = _get(url)
        digest = hashlib.sha256(body).hexdigest()
        print(f"poster: src {found[1]!r} -> {urllib.parse.urlsplit(url).path}: "
              f"{status} {kind} {len(body)} bytes sha256 {digest}")
        if (status, kind) != (200, "image/webp"):
            problems.append(f"the poster answered {status} {kind or '(no type)'}, not 200 image/webp")
        elif digest != POSTER_SHA256:
            problems.append(f"the poster's sha256 is {digest}, not the old payload's {POSTER_SHA256}")
    if "poster.js" in html:
        problems.append("the launch page still names poster.js")
    status, _, _ = _get(urllib.parse.urljoin(base, "poster.js"))
    if status != 404 or any(site.rglob("poster.js")):
        problems.append("the artifact still holds a poster.js")
    return problems


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not Path(argv[0]).is_dir():
        print(__doc__.strip().splitlines()[0], "\nusage: site_artifact.py SITE_DIR", file=sys.stderr)
        return 2
    problems = check(Path(argv[0]))
    for problem in problems:
        print(f"::error::{problem}")
    print("artifact: ok" if not problems else f"artifact: {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
