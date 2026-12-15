#!/usr/bin/env python3
"""Render docs/site/data.json into docs/site/index.html at deploy (#3040, review F1).

The page's script reads data.json after load, but without JavaScript, and
until that read answers, a visitor sees the text in the HTML itself. The
deploy workflow (.github/workflows/deploy-site.yml) runs this after
build-data.py refreshes the snapshot and before the page is copied into the
artifact, so the deployed HTML already shows the snapshot it was built with,
dated by it. The checked-in page shows the checked-in figures and says so.

Each figure is shown as the page's script shows it: counts as en-US numbers
with thousands separators, the last push as an absolute day only, the
release as a non-empty string. A value it cannot show keeps the checked-in
text, and the note then says some figures are the checked-in values; a
snapshot with no figure it can show leaves the page as checked in.

Never fatal: on any error the page is left as checked in, a warning is
printed, and the exit status is 0, so a bad snapshot cannot hold the docs
back. The page is replaced whole or not at all. Standard library only.

``render-stats.py [DATA_JSON PAGE_HTML]`` (default: the files beside it).
"""
import html
import json
import math
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data.json")
PAGE = os.path.join(HERE, "index.html")
# The page script's lists (index.html); tests/test_site_render.py keeps them equal.
DISPLAY_KEYS = ["loop_prs_merged", "loop_share", "prs_merged", "issues_closed",
                "prs_open", "issues_open", "commits_year", "last_activity",
                "stars", "forks", "version"]
COUNT_KEYS = ["loop_prs_merged", "prs_merged", "issues_closed", "prs_open",
              "issues_open", "commits_year", "stars", "forks"]
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
STAMP = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})T")
SOME_MISSING = " · some figures are the last checked-in values"
# Markup whose text is not page content: the replacements never reach inside it.
_SKIP = re.compile(r"<script\b.*?</script\s*>|<style\b.*?</style\s*>|<!--.*?-->",
                   re.S | re.I)
_NOTE = re.compile(r'(<span\b[^>]*\sclass="(?:[^"]*\s)?stats-freshness-text(?:\s[^"]*)?"'
                   r'[^>]*>)[^<]*(</span\s*>)')


def _count(v):
    """``v.toLocaleString('en-US')`` for a finite number: grouped digits, at most
    three decimals."""
    if isinstance(v, int):
        return f"{v:,}"
    if v.is_integer():
        return f"{int(v):,}"
    return f"{v:,.3f}".rstrip("0").rstrip(".")


def shown(key, v):
    """The text a snapshot value displays as, or None when it can't be shown
    (the page script's ``shown``)."""
    if key in COUNT_KEYS:
        number = isinstance(v, (int, float)) and not isinstance(v, bool)
        return _count(v) if number and math.isfinite(v) else None
    if key == "last_activity":
        return v if isinstance(v, str) and DAY.match(v) else None
    return v if isinstance(v, str) and v else None


def dates(data):
    """``(taken, count_date)``: the snapshot's day, that of ``refreshed_at`` (when build-data.py
    last read every other figure) or else ``generated``, and a note for a commit count dated
    otherwise. build-data.py keeps the last count, with its own ``generated`` date, when GitHub's
    commit activity can't be read, so one snapshot can hold figures of two ages (Vex, PR #3119
    r2 F4); the page script reads the same."""
    generated = data.get("generated")
    generated = generated if isinstance(generated, str) and DAY.match(generated) else None
    stamp = data.get("refreshed_at")
    found = STAMP.match(stamp) if isinstance(stamp, str) else None
    taken = found.group(1) if found else generated
    count_date = ""
    if found and generated != taken and shown("commits_year", data.get("commits_year")):
        count_date = " · commit count as of " + generated if generated else " · commit count undated"
    return taken, count_date


def figures(data):
    """``(texts, note)``: the text for each element key, ``generated`` included,
    and the freshness note; None when ``data`` holds no figure the page can show."""
    if not isinstance(data, dict):
        return None
    texts = {key: shown(key, data.get(key)) for key in DISPLAY_KEYS}
    texts = {key: text for key, text in texts.items() if text is not None}
    if not texts:
        return None
    missing = len(DISPLAY_KEYS) - len(texts)
    taken, count_date = dates(data)
    texts["generated"] = taken or "unknown"
    note = ("Snapshot of " + taken if taken else "Snapshot date unknown") + count_date
    if missing:
        note += SOME_MISSING
    return texts, note


def _fill(part, texts, note):
    """Set the text of each simple (text-only) data-site element and freshness note."""
    for key, text in texts.items():
        pattern = (r'(<([a-zA-Z][a-zA-Z0-9]*)\b[^>]*\sdata-site="' + re.escape(key)
                   + r'"[^>]*>)[^<]*(</\2\s*>)')
        value = html.escape(text, quote=False)
        part = re.sub(pattern, lambda m, v=value: m.group(1) + v + m.group(3), part)
    value = html.escape(note, quote=False)
    return _NOTE.sub(lambda m: m.group(1) + value + m.group(2), part)


def render(page, data):
    """``page`` with ``data``'s figures in it; ``page`` unchanged when ``data``
    holds none. Text inside scripts, styles and comments is never touched."""
    found = figures(data)
    if found is None:
        return page
    out, last = [], 0
    for skip in _SKIP.finditer(page):
        out.append(_fill(page[last:skip.start()], *found))
        out.append(skip.group(0))
        last = skip.end()
    out.append(_fill(page[last:], *found))
    return "".join(out)


def _not_json(name):
    """NaN and Infinity are not JSON: the page's JSON.parse refuses the file, so this does."""
    raise ValueError("%s is not JSON" % name)


def _replace(path, text):
    """Write ``text`` to ``path`` whole or not at all, keeping its mode: the plugin's one atomic
    writer (diaktoros/util.py), from the checkout this runs in, as build-data.py does."""
    root = os.path.dirname(os.path.dirname(HERE))
    if root not in sys.path:
        sys.path.insert(0, root)
    from diaktoros import util
    util.atomic_write(path, text, mode=os.stat(path).st_mode & 0o777)


def main(argv=None):
    """Render; returns 0 whatever happens (2 only for a usage error)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) not in (0, 2):
        print("usage: render-stats.py [DATA_JSON PAGE_HTML]", file=sys.stderr)
        return 2
    data_path, page_path = argv or (DATA, PAGE)
    try:
        with open(data_path, encoding="utf-8") as f:
            data = json.load(f, parse_constant=_not_json)
        with open(page_path, encoding="utf-8", newline="") as f:
            page = f.read()
        if figures(data) is None:
            print("::warning::render-stats: %s holds no figure to show; "
                  "the page keeps its checked-in figures" % data_path)
            return 0
        rendered = render(page, data)
        if rendered != page:
            _replace(page_path, rendered)
        print("render-stats: %s shows %s" % (page_path, figures(data)[1]))
    except Exception as exc:  # never fatal: the page stays as checked in
        print("::warning::render-stats: %s: %s; the page keeps its checked-in figures"
              % (type(exc).__name__, exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
