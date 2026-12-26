"""Hold the redesigned launch page back until Hermes's catalog serves the release it is about.

    python3 tools/site_launch.py stage --published URL [--now]     # the deploy, before it renders
    python3 tools/site_launch.py watch --published URL             # site-launch.yml, on a timer

``docs/site/launch.json`` names the release and says ``launched: false``. The deploy publishes that
file too, and what is published is the memory: once that copy says true, or the published page is
the new one, every later deploy is launched, whatever the catalog answers then.

``stage`` decides, in this order: ``--now`` (a person's button), what is published, the live
catalog feed. Launched, it unhides what is marked ``data-launch`` on the page. Held, it puts back
the page files main had before the redesign was merged, so what visitors see does not change. If what
is published cannot be read, or its launch.json says anything but true or false, it fails, and the
site stays as it is: a guess here could take a launched page down. ``--now`` gets it going again.

``watch`` prints ``ready`` when the site is held and the feed serves the release, else why not. It
reads the small catalog entry on Hermes's main first, and the feed, which is large, only once
that entry has the release. The feed decides: it is what an installed Hermes reads
(``LIVE_CATALOG_URLS``), and it is published some minutes after the entry is merged.

Remove this file, launch.json, site-launch.yml and the deploy's stage step after the launch.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATE = "docs/site/launch.json"
PAGE = "docs/site/index.html"
# What the redesign changed that the old page also uses. Its new files are only reached from the
# new page, and data the site publishes (history/, stats.json) stays main's.
OLD_FILES = (PAGE, "docs/site/history.js")
# What tells the two pages apart where they are published: each has its own mark and not the other's.
NEW_MARK, OLD_MARK = b" data-launch", b'id="panel-triage"'
NAME, REPO = "diaktoros", "https://github.com/coe0718/diaktoros"
ENTRY = "https://raw.githubusercontent.com/NousResearch/hermes-agent/main/plugin-catalog/diaktoros.yaml"
FEEDS = ("https://hermes-assets.nousresearch.com/api/plugin-catalog.json",
         "https://hermes-agent.nousresearch.com/docs/api/plugin-catalog.json")
LIMIT = 32 * 1024 * 1024
_HIDDEN = re.compile(r"(<[a-z]+\b[^>]*\sdata-launch\b[^>]*?)\shidden(?=[\s>])")


class Unknown(Exception):
    """An answer that could not be read, which is not the same as a no."""


def fetch(url: str) -> bytes | None:
    """The body at ``url``; None when it answers 404; ``Unknown`` for anything else."""
    request = urllib.request.Request(url, headers={"User-Agent": "diaktoros-site-launch",
                                                   "Cache-Control": "no-cache"})
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            body = resp.read(LIMIT + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code == 404:
                return None
        raise Unknown(f"{url} answered {exc.code}") from exc
    except OSError as exc:
        raise Unknown(f"{url}: {exc}") from exc
    if len(body) > LIMIT:
        raise Unknown(f"{url} is over {LIMIT} bytes")
    return body


def number(version) -> tuple[int, ...] | None:
    """``0.8.0`` or ``v0.8.0`` as numbers to compare; None for anything else, a prerelease too."""
    found = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip()) if isinstance(version, str) else None
    return tuple(map(int, found.groups())) if found else None


def reached(version, wanted: str) -> bool:
    have = number(version)
    return have is not None and have >= number(wanted)


def published(url: str) -> bool:
    """Whether the site has launched, from its own launch.json and, when that does not say so, its
    page. The file is absent before the first deploy, and could be lost or stale after a launch;
    only a launch publishes the new page. A page that is neither (an error page answered with
    200) says nothing, so nothing is concluded from it."""
    body = fetch(url)
    if body is not None:
        try:
            launched = json.loads(body)["launched"]
        except (ValueError, KeyError, TypeError) as exc:
            raise Unknown(f"{url} is not a launch.json") from exc
        if not isinstance(launched, bool):
            raise Unknown(f"{url} says launched: {json.dumps(launched)}, not true or false")
        if launched:
            return True
    site = url.rsplit("/", 1)[0] + "/"
    page = fetch(site)
    new, old = NEW_MARK in (page or b""), OLD_MARK in (page or b"")
    if new == old:
        raise Unknown(f"{site} is neither the page from before the redesign nor the new one")
    return new


def merged(wanted: str) -> bool:
    """Whether the entry on Hermes's main names the release: a cheap first look, not the decision."""
    text = (fetch(ENTRY) or b"").decode("utf-8", "replace")
    found = re.search(r"""^version:\s*["']?([^"'\s#]+)""", text, re.M)
    return reached(found[1] if found else None, wanted)


def served(wanted: str) -> bool:
    """Whether the live feed serves this repository's plugin at the release. The feeds are tried in
    the order Hermes tries them, and the first that can be read answers."""
    problems = []
    for url in FEEDS:
        try:
            entries = json.loads(fetch(url) or b"")["entries"]
            mine = [e for e in entries if isinstance(e, dict) and e.get("name") == NAME]
        except (Unknown, ValueError, KeyError, TypeError) as exc:
            problems.append(f"{url}: {exc}")
            continue
        return any(str(e.get("repo", "")).removesuffix(".git").rstrip("/") == REPO
                   and reached(e.get("version"), wanted) for e in mine)
    raise Unknown("; ".join(problems))


def before_redesign(root: Path) -> str:
    """The commit main was at before launch.json arrived. Needs main's history, not a shallow clone."""
    def git(*args):
        return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True,
                              text=True).stdout.split()
    added = git("log", "--first-parent", "-m", "--diff-filter=A", "--format=%H", "--", STATE)
    if not added:
        raise SystemExit(f"no commit on this branch adds {STATE}: is the checkout shallow?")
    return git("rev-parse", "--verify", added[-1] + "^1")[0]


def hold(root: Path) -> None:
    commit = before_redesign(root)
    subprocess.run(["git", "checkout", "--quiet", commit, "--", *OLD_FILES], cwd=root, check=True)
    page = (root / PAGE).read_bytes()
    if OLD_MARK not in page or NEW_MARK in page:       # the next deploy could not tell it either
        raise SystemExit(f"{PAGE} at {commit[:12]} is not the page from before the redesign")
    print(f"held: the page is {commit[:12]}'s")


def launch(root: Path, state: dict) -> None:
    page = root / PAGE
    text, shown = _HIDDEN.subn(r"\1", page.read_text(encoding="utf-8"))
    page.write_text(text, encoding="utf-8")
    (root / STATE).write_text(json.dumps({**state, "launched": True}, indent=2) + "\n")
    print(f"launched: {shown} parts of the page are now shown")


def stage(root: Path, state: dict, url: str, now: bool) -> None:
    if now or state["launched"] or published(url):
        return launch(root, state)
    try:
        ready = served(state["version"])
    except Unknown as exc:                     # not launched, and nothing says it may: hold
        print(f"::warning::the catalog feed could not be read: {exc}")
        ready = False
    return launch(root, state) if ready else hold(root)


def watch(state: dict, url: str) -> str:
    try:
        if published(url):
            return "launched already: site-launch.yml can go"
        if not merged(state["version"]):
            return f"the catalog entry is not at {state['version']} yet"
        return "ready" if served(state["version"]) else "merged; the live feed does not serve it yet"
    except Unknown as exc:
        return f"could not tell, so not now: {exc}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=("stage", "watch"))
    parser.add_argument("--published", required=True, help="the site's published launch.json")
    parser.add_argument("--now", action="store_true", help="launch without asking the catalog")
    args = parser.parse_args(argv)
    state = json.loads((ROOT / STATE).read_text())
    if args.command == "watch":
        print(watch(state, args.published))
        return 0
    try:
        stage(ROOT, state, args.published, args.now)
    except Unknown as exc:
        print(f"::error::cannot tell whether the site has launched, so it stays as it is: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
