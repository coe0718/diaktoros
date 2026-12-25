#!/usr/bin/env python3
"""Render the latest release's notes into the launch page's "New in" section at deploy.

The section is what a person wrote or picked in the release notes, and nothing else:

- the heading is the release's name after its version (``v0.7.0: first light on Mac``);
- the line beside it is the first sentence of the notes' opening paragraph;
- the cards are the first four items under a ``Highlights`` heading, as
  ``hermes dk release --format release`` writes them. Notes with no such heading give their first
  two sections instead: each one's heading and first paragraph.

So the section moves with every release and nobody edits the page for it. The notes are Markdown
from GitHub and are never trusted as HTML: all of it is escaped, and only code, bold, https links
and ``#123`` are made again. The page's text between the two ``release`` comments is replaced.

Never fatal, like render-stats.py: notes that cannot be read, or that give no card, leave the
section as checked in, which names the release it is about. Standard library only.

``render-release.py [RELEASE_JSON]`` (default: ask GitHub for the latest published release).
"""
import html
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "index.html")
BLOCK = re.compile(r"(<!-- release:start[^>]*-->\n).*?([ \t]*<!-- release:end -->)", re.S)
REPO_URL = "https://github.com/coe0718/diaktoros"
MOST, SECTIONS = 4, 2
_INLINE = re.compile(r"`([^`\n]+)`|\*\*(.+?)\*\*|\[([^\]\n]+)\]\((https://[^\s)\"]+)\)"
                     r"|(?<![\w/&#])#(\d+)\b")


def _beside(name):
    """A script of this folder as a module: their names have a hyphen."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _link(url, text):
    return '<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>' % (html.escape(url), text)


def inline(text):
    """One run of Markdown as HTML: everything escaped but the few marks named above."""
    out, last = [], 0
    for m in _INLINE.finditer(text):
        out.append(html.escape(text[last:m.start()], quote=False))
        code, bold, label, url, number = m.groups()
        if code:
            out.append("<code>%s</code>" % html.escape(code, quote=False))
        elif bold:
            out.append("<strong>%s</strong>" % inline(bold))
        elif url:
            out.append(_link(url, html.escape(label, quote=False)))
        else:
            out.append(_link("%s/issues/%s" % (REPO_URL, number), "#" + number))
        last = m.end()
    out.append(html.escape(text[last:], quote=False))
    return "".join(out)


def blocks(body):
    """``[(heading, [paragraph or list item])]``: the notes outside fences, comments and folds.
    What comes before the first heading is under ``""``."""
    body = re.sub(r"<!--.*?-->|<details\b.*?</details\s*>", "", body.replace("\r\n", "\n"), flags=re.S)
    body = re.sub(r"^(```|~~~).*?^\1[^\n]*$", "", body, flags=re.S | re.M)
    found, lines = [("", [])], []

    def close():
        if lines:
            found[-1][1].append(" ".join(lines))
            lines.clear()

    for line in body.split("\n"):
        heading = re.match(r"#{1,6}\s+(.*?)\s*#*$", line)
        item = re.match(r"[-*]\s+(.*)", line)
        if heading or item or not line.strip():
            close()
        if heading:
            found.append((heading[1], []))
        elif line.strip():
            lines.append("- " + item[1] if item else line.strip())
    close()
    return found


def cards(body):
    """``[(title, text, url)]``, Markdown still; empty when the notes give none."""
    found = blocks(body)
    for heading, parts in found:
        if heading.lower() == "highlights":
            return [_highlight(p[2:]) for p in parts if p.startswith("- ")][:MOST]
    # "Diaktoros 0.7.0" over the opening paragraph is the notes' own title, not a section.
    sections = [(h, next((p for p in parts if not p.startswith("- ")), "")) for h, parts in found[1:]
                if not re.search(r"\d+\.\d+\.\d+", h)]
    return [(h, text, "") for h, text in sections if text][:SECTIONS]


def _highlight(item):
    """A drafted line is ``Title ([#1](url)) · @who · ...``: the title and the pull request. One a
    person rewrote is ``**Title.** words``, or only words."""
    drafted = re.match(r"(.*?)\s*\(\[#\d+\]\((https://[^\s)]+)\)\)(?:\s+·.*)?$", item)
    if drafted:
        return drafted[1], "", drafted[2]
    written = re.match(r"\*\*(.+?)\*\*[\s:.—–-]*(.*)", item)
    return (written[1], written[2], "") if written else (item, "", "")


def _sentence(text):
    """``first light on Mac.``: a capital and a full stop, for a heading."""
    text = text.strip().rstrip(".")
    return text[:1].upper() + text[1:] + "." if text else ""


def section(release):
    """The section's HTML for a release as GitHub's API gives it, or None with no card."""
    tag, url = release["tag_name"], release["html_url"]
    if not re.fullmatch(r"v[\w.-]+", tag) or not url.startswith(REPO_URL + "/"):
        raise ValueError("not this repository's release: %r" % tag)
    body = release.get("body") or ""
    shown = cards(body)
    if not shown:
        return None
    name = (release.get("name") or "").strip()
    title = _sentence(name[len(tag):].lstrip(" :—–-")) if name.startswith(tag) else _sentence(name)
    opening = [p for heading, parts in blocks(body) for p in parts if not p.startswith("- ")][:1]
    lead = re.match(r".*?[.!?](?=\s|$)|.*", opening[0], re.S)[0] if opening else ""
    if lead and lead == shown[0][1]:              # the first card already says it
        lead = ""
    out = ['      <div class="section-head">', "        <div>",
           '          <div class="section-index">05 / New in %s</div>' % html.escape(tag),
           '          <h2 id="release-title">%s</h2>' % (inline(title) or "What&rsquo;s new."),
           "        </div>",
           '        <p class="section-intro">%s%s</p>' % (
               inline(lead) + " " if lead else "", _link(url, "Read the %s notes" % html.escape(tag))),
           "      </div>", '      <div class="release-points" data-count="%d">' % len(shown)]
    for heading, text, link in shown:
        out += ['        <article class="proof-point">', "          <h3>%s</h3>" % inline(heading)]
        if text:
            out.append("          <p>%s</p>" % inline(text))
        if link:
            out.append("          <p>%s</p>" % _link(link, "See #%s" % html.escape(link.rsplit("/", 1)[-1])))
        out.append("        </article>")
    return "\n".join(out + ["      </div>"]) + "\n"


def render(page, release):
    """``page`` with the release's section; unchanged when either has none."""
    made = section(release)
    return page if made is None else BLOCK.sub(lambda m: m[1] + made + m[2], page, count=1)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) > 1:
        print("usage: render-release.py [RELEASE_JSON]", file=sys.stderr)
        return 2
    try:
        if argv:
            with open(argv[0], encoding="utf-8") as f:
                release = json.load(f)
        else:
            release = _beside("build-data").api("/repos/coe0718/diaktoros/releases/latest")
        with open(PAGE, encoding="utf-8", newline="") as f:
            page = f.read()
        rendered = render(page, release)
        if rendered == page:
            print("::warning::render-release: nothing to show for %s; the section stays as checked in"
                  % release.get("tag_name"))
            return 0
        _beside("render-stats")._replace(PAGE, rendered)
        print("render-release: the section is %s's" % release["tag_name"])
    except Exception as exc:  # never fatal: the section stays as checked in
        print("::warning::render-release: %s: %s; the section stays as checked in"
              % (type(exc).__name__, exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
