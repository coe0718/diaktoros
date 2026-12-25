#!/usr/bin/env python3
"""Render docs/site/release.json into the launch page's "New in" section (#3438).

``release.json`` is committed in the release pull request, so a person has read it before it is
live. ``hermes dk release --format site`` drafts it; it can also be written by hand. Read here:

- ``version`` (``v0.8.0``) and ``headline``, a person's words;
- ``counts``, pull requests by kind, for one sentence;
- ``highlights``, in the order the page shows them: ``number``, ``url``, ``title``, ``note``;
  A card links to its ``url``; ``more`` (``text`` and ``url``) adds a second link, to a guide;
- ``cards``, how many highlights with a ``note`` get a card: 4 when absent, and never more.

The section keeps its size whatever the release holds: those cards, one line naming at most six
other highlights and how many more there are, and one sentence of counts with the link to the notes.

Every string is set as text, never as markup. The section and the header's link to it are hidden
when the file is missing, cannot be used, or is about another version than data.json's latest
release, so the page never shows one release's news under another's name. The checked-in page holds
the checked-in file, rendered (tests/test_site_release.py). Standard library only.

``render-release.py [--check-in]``: the deploy's, after build-data.py; or, with ``--check-in``,
write the section for the file as it is, for the release pull request.
"""
import html
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_URL = "https://github.com/coe0718/diaktoros"
BLOCK = re.compile(r"(<!-- release:start[^>]*-->\n).*?([ \t]*<!-- release:end -->)", re.S)
PARTS = re.compile(r"(<(?:section|a)\b[^>]*\sdata-release)(?: hidden)?(?=[\s>])")
CARDS, ALSO = 4, 6
KINDS = (("breaking", "breaking change"), ("feature", "feature"), ("fix", "fix"),
         ("docs", "docs change"), ("internal", "internal change"), ("other", "other change"))


class Unusable(ValueError):
    """The file says something the page cannot show."""


def _text(value, what, empty=False):
    if not isinstance(value, str) or not (value.strip() or empty):
        raise Unusable("%s is not text" % what)
    return html.escape(" ".join(value.split()))


def _link(url, text):
    if not isinstance(url, str) or not url.startswith(REPO_URL + "/"):
        raise Unusable("%r is not a link into this repository" % (url,))
    return '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (html.escape(url), text)


def _whole(value, what):
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise Unusable("%s is not a count" % what)
    return value


def counted(counts):
    """``31 features, 142 fixes and 18 docs changes.``, or nothing when the file counts none."""
    if not isinstance(counts, dict):
        raise Unusable("counts is not an object")
    said = []
    for kind, one in KINDS:
        n = _whole(counts.get(kind, 0), "counts." + kind)
        if n:
            said.append("%s %s" % (f"{n:,}", one if n == 1 else "fixes" if kind == "fix" else one + "s"))
    if not said:
        return ""
    return (", ".join(said[:-1]) + " and " if said[1:] else "") + said[-1] + ". "


def section(data):
    """The section's HTML; ``Unusable`` when the file does not hold one."""
    if not isinstance(data, dict):
        raise Unusable("release.json is not an object")
    version = data.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"v\d+\.\d+\.\d+", version):
        raise Unusable("version is not a release's, such as v0.8.0")
    notes, rows = REPO_URL + "/releases/tag/" + version, data.get("highlights", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise Unusable("highlights is not a list of pull requests")
    most = min(_whole(data.get("cards", CARDS), "cards"), CARDS)
    cards = [row for row in rows if row.get("note")][:most]
    also = [row for row in rows if not any(row is card for card in cards)]
    out = ['      <div class="section-head">', "        <div>",
           '          <div class="section-index">05 / New in %s</div>' % version,
           '          <h2 id="release-title">%s</h2>' % (
               _text(data["headline"], "headline") if data.get("headline") else "What&rsquo;s new."),
           "        </div>",
           '        <p class="section-intro">%s%s</p>' % (counted(data.get("counts", {})),
                                                          _link(notes, "Read the %s notes" % version)),
           "      </div>"]
    if cards:
        out.append('      <div class="release-points" data-count="%d">' % len(cards))
        for row in cards:
            links, more = [_link(row.get("url"), "See #%d" % _whole(row.get("number"), "a number"))], row.get("more")
            if more:
                if not isinstance(more, dict):
                    raise Unusable("more is not a link's text and url")
                links.append(_link(more.get("url"), _text(more.get("text"), "a link's text")))
            out += ['        <article class="proof-point">',
                    "          <h3>%s</h3>" % _text(row.get("title"), "a title"),
                    "          <p>%s</p>" % _text(row["note"], "a note"),
                    "          <p>%s</p>" % " &middot; ".join(links),
                    "        </article>"]
        out.append("      </div>")
    if also:
        named = [_link(row.get("url"), _text(row.get("title"), "a title")) for row in also[:ALSO]]
        if len(also) > ALSO:
            named.append(_link(notes, "and %d more" % (len(also) - ALSO)))
        out.append('      <p class="release-also">Also: %s</p>' % ", ".join(named))
    return "\n".join(out) + "\n"


def show(page, made):
    """``page`` with the section ``made``, or with it and its link hidden when that is None."""
    page = PARTS.sub(r"\1" if made else r"\1 hidden", page)
    return BLOCK.sub(lambda m: m[1] + (made or "") + m[2], page, count=1)


def _load(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        return json.load(f)


def _write(path, text):
    """render-stats.py's one writer, whole or not at all."""
    spec = importlib.util.spec_from_file_location("render_stats", os.path.join(HERE, "render-stats.py"))
    stats = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(stats)
    stats._replace(path, text)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv not in ([], ["--check-in"]):
        print("usage: render-release.py [--check-in]", file=sys.stderr)
        return 2
    try:
        data = _load("release.json")
        made, said = section(data), "the section is %s's" % data["version"]
        latest = data["version"] if argv else _load("data.json").get("version")
        if latest != data["version"]:
            made, said = None, "release.json is %s's and the latest release is %s" % (data["version"], latest)
    except (OSError, ValueError) as exc:           # JSONDecodeError and Unusable are ValueErrors
        if argv:
            print("render-release: %s" % exc, file=sys.stderr)
            return 1
        made, said = None, str(exc)
    path = os.path.join(HERE, "index.html")
    with open(path, encoding="utf-8", newline="") as f:
        page = f.read()
    if BLOCK.search(page):                         # the page from before the redesign has none
        _write(path, show(page, made))
    print("render-release: " + said if made else "::warning::render-release: hidden: " + said)
    return 0


if __name__ == "__main__":
    sys.exit(main())
