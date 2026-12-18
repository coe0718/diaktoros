"""The draft release notes as text, from ``release_notes.collect``'s facts (#3154).

Markdown, a short announcement, or the facts as they are (JSON, by the caller). Every number
printed is a count of entries printed with it, and the same facts give the same text: entries
are sorted, never taken in the order GitHub listed them. The facts arrive already redacted
(``release_notes.collect``), so nothing here handles a string GitHub supplied unredacted.
"""
from __future__ import annotations

from collections import Counter

from .release_notes_entry import KINDS

HEADINGS = {"breaking": "Breaking changes", "feature": "Features", "fix": "Fixes",
            "docs": "Documentation", "other": "Other changes"}
WHO = {"agent": "Agents", "human": "People", "bot": "Bots", "unattributed": "Unattributed"}
SEATS = (("reviewer", "review"), ("fixer", "fix"), ("adjudicator", "ruling"))
AREA_MIN = 2


def _since(data: dict) -> str:
    since, release = data["since"], data["since"]["release"]
    if release is None:
        return f"`{since['tag']}`, a tag with no release on GitHub"
    if release["kind"] == "unknown":
        return f"`{since['tag']}`, a tag whose release could not be read (see Gaps)"
    day = str(release.get("published_at") or "")[:10]
    return f"`{since['tag']}`, a {release['kind']} release" + (f" ({day})" if day else "")


def _to(data: dict) -> str:
    to = data["to"]
    at = f"`{to['ref']}` at " + (f"`{to['sha'][:7]}`" if to["sha"] else "a commit that could "
                                 "not be read (see Gaps)")
    if (to["release"] or {}).get("kind") == "published":
        return f"{at}, a published release"
    if (to["release"] or {}).get("kind") == "unknown":
        return f"{at}; whether it is a published release could not be read (see Gaps)"
    return f"{at}, not a published release: this is a draft, and nothing was tagged or published"


def split(data: dict) -> tuple[list, list]:
    """The PRs that are changes, and those that are not: reverted in the range by a revert
    that stands, or a revert of a PR in the range. A change whose revert was itself reverted
    stands, and is a change."""
    return ([e for e in data["pulls"] if not (e["reverted_by"] or e["cancels"])],
            [e for e in data["pulls"] if e["reverted_by"] or e["cancels"]])


def _line(entry: dict) -> str:
    notes = [f"@{entry['author']}" if entry["author"] else "author not read"]
    turns = [f"{entry['turns'][seat]} {word}" for seat, word in SEATS if entry["turns"].get(seat)]
    if turns:
        notes.append("loop turns: " + ", ".join(turns))
    if entry["backport"]:
        notes.append("backport" + (f" of {entry['backport_of']}" if entry["backport_of"] else ""))
    if entry["reverts_ref"]:
        notes.append(f"reverts {entry['reverts_ref']}")
    if entry["restored"]:
        notes.append("reverted by " + ", ".join(f"#{n}" for n in entry["restored"])
                     + ", which was reverted in turn: it stands")
    return f"- {entry['title']} ([#{entry['number']}]({entry['url']})) · " + " · ".join(notes)


def markdown(data: dict) -> str:
    changes, undone = split(data)
    out = [f"# Draft release notes: {data['repo']} since {data['since']['tag']}", "",
           f"- Since: {_since(data)}.", f"- To: {_to(data)}.",
           f"- {len(changes)} pull request{'s' * (len(changes) != 1)}"
           + (f", {len(undone)} more reverted within the range" if undone else "")
           + (f", {len(data['direct'])} direct commit{'s' * (len(data['direct']) != 1)}"
              if data["direct"] else "") + "."]
    for kind in KINDS:
        rows = [e for e in changes if e["kind"] == kind]
        if not rows:
            continue
        # An area is a sub-heading only when AREA_MIN pull requests of the kind share it: a
        # title's prefix is often one of a kind, and a heading per pull request divides nothing.
        shared = Counter(e["area"] for e in rows if e["area"])

        def under(entry: dict, shared=shared) -> str:
            return entry["area"] if shared[entry["area"]] >= AREA_MIN else ""
        rows.sort(key=lambda e: (under(e) == "", under(e), e["number"]))
        out += ["", f"## {HEADINGS[kind]} ({len(rows)})"]
        last, headed = None, any(under(e) for e in rows)
        for entry in rows:
            if headed and under(entry) != last:
                last = under(entry)
                out += ["", f"### {last or 'other'}"]
            out.append(_line(entry))
    if undone:
        out += ["", f"## Reverted within the range ({len(undone)})"]
        out += [_line(e) + (f" · reverted by #{e['reverted_by']}" if e["reverted_by"] else "")
                for e in sorted(undone, key=lambda e: e["number"])]
    if data["direct"]:
        out += ["", f"## Direct commits ({len(data['direct'])})"]
        out += [f"- `{c['sha'][:7]}` {c['subject']} · "
                + (f"@{c['login']}" if c["login"] else "author not read")
                + (f" · part of or names #{c['names']}, not its merge commit" if c["names"] else "")
                + ("" if c["checked"] else " · not checked for a pull request")
                for c in data["direct"]]                    # as they landed, newest first
    out += ["", "## Who made the changes"]
    for who, heading in WHO.items():
        rows = [e for e in changes if e["who"] == who]
        if rows:
            names = Counter(e["author"] or "?" for e in rows)
            why = sorted({e["why"] for e in rows})
            out.append(f"- {heading}: {len(rows)} ("
                       + ", ".join(f"@{n} {c}" for n, c in sorted(names.items())) + "). Told by: "
                       + "; ".join(why) + ".")
    out += ["", "## Gaps"]
    out += [f"- {gap}" for gap in data["gaps"]] or ["- none: everything in the range was read"]
    return "\n".join(out) + "\n"


def announce(data: dict) -> str:
    """A few lines for an announcement, from the same counts as the notes."""
    changes, _undone = split(data)
    kinds = Counter(e["kind"] for e in changes)
    who = Counter(e["who"] for e in changes)
    parts = [f"{kinds[k]} {HEADINGS[k].lower()}" for k in KINDS if kinds[k]]
    made = [f"{who[w]} by {WHO[w].lower()}" for w in WHO if who[w]]
    lines = [f"{data['repo']}: {len(changes)} pull request{'s' * (len(changes) != 1)} "
             f"since {data['since']['tag']}" + (f" ({', '.join(parts)})" if parts else "") + ".",
             ("Made: " + ", ".join(made) + ".") if made else "",
             f"https://github.com/{data['repo']}/compare/{data['since']['tag']}..."
             f"{data['to']['sha'][:7] or data['to']['ref']}"]
    if data["gaps"]:
        lines.append(f"Draft: {len(data['gaps'])} gap{'s' * (len(data['gaps']) != 1)} in what "
                     "was read; see the notes.")
    return "\n".join(line for line in lines if line) + "\n"
