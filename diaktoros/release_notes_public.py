"""Release notes in the shape a release page wants (#3154, third cut): ``--format release``.

The Markdown format is the whole changelog, to read through and edit. This one is the same
data for a reader who came to see what is new: a title, one line of counts, who to thank, the
highlights, and then each kind folded shut with the same lines inside. Nothing is added that
the other format does not have, and nothing a reader must know is dropped: what the range is,
that it is a draft, and every gap."""
from __future__ import annotations

from .release_notes_entry import KINDS
from .release_notes_text import HEADINGS, _line, _since, _to, kind_lines, split


def _n(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else many or one + 's'}"


def release(data: dict) -> str:
    changes, undone = split(data)
    turns = sum(sum(e["turns"].values()) for e in changes)
    outside = sorted({e["author"] for e in changes if e["who"] == "outside"})
    counts = [_n(len(changes), "pull request")] + [
        text for count, text in ((turns, _n(turns, "loop turn")),
                                 (len(outside), _n(len(outside), "outside contributor")))
        if count]
    out = [f"# {data['repo']}: what changed since {data['since']['tag']}", "",
           " · ".join(counts), "",
           f"From {_since(data)} to {_to(data)}."]
    if outside:
        out += ["", "Thank you to " + ", ".join(f"@{name}" for name in outside) + "."]
    picked = sorted((e for e in changes if e["highlight"]), key=lambda e: e["number"])
    if picked:
        out += ["", "## Highlights", "", *map(_line, picked)]
    folded = [(f"{HEADINGS[kind]} ({len(rows)})", kind_lines(rows, after_blank=True))
              for kind in KINDS if (rows := [e for e in changes if e["kind"] == kind])]
    if undone:
        folded.append((f"Reverted within the range ({len(undone)})", [
            _line(e) + (f" · reverted by #{e['reverted_by']}" if e["reverted_by"] else "")
            for e in sorted(undone, key=lambda e: e["number"])]))
    if data["direct"]:
        folded.append((f"Direct commits ({len(data['direct'])})", [
            f"- `{c['sha'][:7]}` {c['subject']} · "
            + (f"@{c['login']}" if c["login"] else "author not read") for c in data["direct"]]))
    for summary, lines in folded:
        out += ["", f"<details><summary>{summary}</summary>", "", *lines, "", "</details>"]
    if data["gaps"]:
        out += ["", "## Gaps in what was read", *(f"- {gap}" for gap in data["gaps"])]
    return "\n".join(out) + "\n"
