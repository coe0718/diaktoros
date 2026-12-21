"""The draft release notes as text, from ``release_notes.collect``'s facts (#3154).

Markdown, a short announcement, or the facts as they are (JSON, by the caller). Every number
printed is a count of entries printed with it, and the same facts give the same text: entries
are sorted, never taken in the order GitHub listed them. The facts arrive already redacted
(``release_notes.collect``), so nothing here handles a string GitHub supplied unredacted.
"""
from __future__ import annotations

from collections import Counter

from .release_notes_entry import HIGHLIGHT_LABEL, KINDS

HEADINGS = {"breaking": "Breaking changes", "feature": "Features", "fix": "Fixes",
            "docs": "Documentation", "internal": "Internal changes", "other": "Other changes"}
# Who made a change: its heading, and how the announcement says it.
WHO = {"agent": ("The loop's agents", "by the loop's agents"),
       "marked": ("Agent-marked", "marked agent-authored"),
       "bot": ("Bots", "by bots"),
       "maintainer": ("Maintainers' accounts", "under maintainers' accounts"),
       "outside": ("Outside contributors", "by outside contributors"),
       "unattributed": ("Unattributed", "unattributed")}
FOLDED = "internal"       # listed in full, inside a block a reader opens
ONE = {"breaking": "breaking change", "feature": "feature", "fix": "fix",
       "docs": "documentation", "internal": "internal change", "other": "other change"}


def _count(kind: str, n: int) -> str:
    """"1 fix", "2 fixes": a kind's count as a phrase."""
    return f"{n} {ONE[kind] if n == 1 else HEADINGS[kind].lower()}"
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
    if entry["kind_by_title"]:
        notes.append("kind from its title")
    return f"- {entry['title']} ([#{entry['number']}]({entry['url']})) · " + " · ".join(notes)


def _summary(changes: list) -> list:
    """The header's counts, each a count of the lines below: by kind, how many kinds came
    from a title, the loop's turns on these pull requests, and who to thank."""
    kinds = Counter(e["kind"] for e in changes)
    out = []
    if changes:
        out.append("- By kind: " + ", ".join(_count(k, kinds[k]) for k in KINDS if kinds[k]) + ".")
    titled = sum(e["kind_by_title"] for e in changes)
    if titled:
        out.append(f"- {titled} of these had no label for {'their' if titled != 1 else 'its'} kind "
                   f"(feature, fix, documentation) and {'were' if titled != 1 else 'was'} sorted "
                   "by the title's prefix; each says so.")
    turns = Counter()
    for entry in changes:
        turns.update(entry["turns"])
    seats = [f"{turns[seat]} {word}" for seat, word in SEATS if turns[seat]]
    if seats:
        out.append(f"- Loop turns on these: {', '.join(seats)}.")
    outside = sorted({e["author"] for e in changes if e["who"] == "outside"})
    if outside:
        out.append("- Outside contributors: " + ", ".join(f"@{name}" for name in outside) + ".")
    return out


# The heading over a kind's pull requests that share no area. In brackets, which a title's
# prefix cannot hold, so it is never also the name of a real area ("other: ...", #3187 F2).
NO_AREA = "(no shared area)"


def kind_lines(rows: list, after_blank: bool) -> list:
    """One kind's pull requests as lines, under their areas. ``after_blank``: the line before
    these is blank, so the first sub-heading needs no blank line of its own."""
    # An area is a sub-heading only when AREA_MIN pull requests of the kind share it: a
    # title's prefix is often one of a kind, and a heading per pull request divides nothing.
    # A longer area whose first word is itself an area here joins it ("desktop retry").
    exact = {e["area"] for e in rows}

    def home(area: str) -> str:
        first = area.split(" ")[0]
        return first if first != area and first in exact else area
    shared = Counter(home(e["area"]) for e in rows if e["area"])

    def under(entry: dict) -> str:
        return home(entry["area"]) if shared[home(entry["area"])] >= AREA_MIN else ""
    # The pull requests that share no area come last under their own heading, unless they
    # are the larger part: then they are the section's list, first and unheaded (#3195).
    loose = sum(not under(e) for e in rows)
    lead = loose > len(rows) - loose
    out, last, headed = [], "" if lead else None, any(under(e) for e in rows)
    for entry in sorted(rows, key=lambda e: ((under(e) == "") != lead, under(e), e["number"])):
        if headed and under(entry) != last:
            last = under(entry)
            out += [""] * (not (after_blank if not out else out[-1] == "")) + [
                f"### {last or NO_AREA}"]
        out.append(_line(entry))
    return out


def undone_lines(undone: list) -> list:
    return [_line(e) + (f" · reverted by #{e['reverted_by']}" if e["reverted_by"] else "")
            for e in sorted(undone, key=lambda e: e["number"])]


def direct_lines(data: dict) -> list:
    """The commits pushed with no pull request, as they landed, newest first: each with the
    pull request it is part of or names, and whether it could be checked for one."""
    return [f"- `{c['sha'][:7]}` {c['subject']} · "
            + (f"@{c['login']}" if c["login"] else "author not read")
            + (f" · part of or names #{c['names']}, not its merge commit" if c["names"] else "")
            + ("" if c["checked"] else " · not checked for a pull request")
            for c in data["direct"]]


def markdown(data: dict) -> str:
    changes, undone = split(data)
    out = [f"# Draft release notes: {data['repo']} since {data['since']['tag']}", "",
           f"- Since: {_since(data)}.", f"- To: {_to(data)}.",
           f"- {len(changes)} pull request{'s' * (len(changes) != 1)}"
           + (f", {len(undone)} more reverted within the range" if undone else "")
           + (f", {len(data['direct'])} direct commit{'s' * (len(data['direct']) != 1)}"
              if data["direct"] else "") + ".", *_summary(changes)]
    picked = sorted((e for e in changes if e["highlight"]), key=lambda e: e["number"])
    if picked:
        out += ["", f"## Highlights ({len(picked)})",
                f"Chosen by the `{HIGHLIGHT_LABEL}` label. Each is listed again under its kind "
                "below, and counted there.", "", *map(_line, picked)]
    for kind in KINDS:
        rows = [e for e in changes if e["kind"] == kind]
        if not rows:
            continue
        out += ["", f"## {HEADINGS[kind]} ({len(rows)})"]
        if kind == FOLDED:
            # The heading names the kind; the summary claims nothing about what is inside, since
            # an `internal` label folds any change here, not only tests, CI, lint and refactors.
            out += ["<details><summary>Open to list them</summary>", ""]
        out += kind_lines(rows, after_blank=kind == FOLDED)
        if kind == FOLDED:
            out += ["", "</details>"]
    if undone:
        out += ["", f"## Reverted within the range ({len(undone)})"]
        out += undone_lines(undone)
    if data["direct"]:
        out += ["", f"## Direct commits ({len(data['direct'])})", *direct_lines(data)]
    out += ["", "## Who made the changes"]
    for who, (heading, _said) in WHO.items():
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
    parts = [_count(k, kinds[k]) for k in KINDS if kinds[k]]
    made = [f"{who[w]} {WHO[w][1]}" for w in WHO if who[w]]
    lines = [f"{data['repo']}: {len(changes)} pull request{'s' * (len(changes) != 1)} "
             f"since {data['since']['tag']}" + (f" ({', '.join(parts)})" if parts else "") + ".",
             ("Made: " + ", ".join(made) + ".") if made else "",
             f"https://github.com/{data['repo']}/compare/{data['since']['tag']}..."
             f"{data['to']['sha'][:7] or data['to']['ref']}"]
    if data["gaps"]:
        lines.append(f"Draft: {len(data['gaps'])} gap{'s' * (len(data['gaps']) != 1)} in what "
                     "was read; see the notes.")
    return "\n".join(line for line in lines if line) + "\n"
