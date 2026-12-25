"""Numbered review findings, tracked across rounds (#475).

The reviewer numbers each blocking finding in its review body, one per line::

    F1 [test]: path/to/file.py: what is wrong   (a new finding, with its category)
    F2: missed earlier: what is wrong           (new, but about code not changed this round)
    F1: fixed | open | withdrawn [reason]       (the state of an earlier finding)
    F1: deferred #N                             (outside a ruled round's scope, filed as #N)
    F1 [unchecked]: path:line: what it could not check   (no defect found: ``unchecked``, #3398)

From the second round on, the review must give a state to every finding still open, and a new
finding must cite a file changed in that round or say ``missed earlier`` (the stats count those
against the reviewer). The broker checks a review with ``check`` before it spends the one write
and records it with ``record`` once it landed. State lives on the host (``LoopState``).
"""
from __future__ import annotations

import re
import time
import unicodedata

STATES = ("fixed", "open", "withdrawn", "deferred")
# #2793: ``deferred`` closes a still-valid finding outside a ruled round's scope, as a follow-up
# issue filed from the PR; the broker accepts it only there (``ruled_scope.deferred_refusal``).
CLOSED = ("fixed", "withdrawn", "deferred")
_WORDS = "|".join(STATES)
MISSED = "missed earlier"
# What kind of defect a blocking finding is (#220): the reviewer tags it after the id,
# `F1 [test]: …`. No tag, or one not listed, is `other`. The weekly report counts the findings a
# human overrode per category.
UNCHECKED = "unchecked"        # not a defect: a claim the reviewer could not check (#3398)
CATEGORIES = ("correctness", "test", "requirement", "docs", "security", UNCHECKED, "other")
_TAG = r"(?:\[[A-Za-z-]+\][\s:]*)?"
_CATEGORY = re.compile(r"^\s*\[([A-Za-z-]+)\]")
_LINE = re.compile(r"^\s*(?:[-*]\s*)?(?:\*\*)?(F\d+)\b(.*)$")
_ID = re.compile(r"F\d+")                  # an id the parser makes, of any length
_STATUS = re.compile(r"^[\s:*\-–—]*" + _TAG + rf"({_WORDS})\b", re.IGNORECASE)


# For an id not yet known a state needs the word to be the whole line plus an optional reason:
# 'F3: open file handle leaks' and 'F4: Fixed-size buffer' are new findings, not states.
# check_citations parses without the known ids, so a tagged state line must read as one here too.
_BARE_STATUS = re.compile(r"^[\s:*\-–—]*" + _TAG + rf"({_WORDS})" + r"(?:\*\*)?(?:\s*$|\s*[:;,.(]|\s+[-–—]\s)",
                          re.IGNORECASE)


def parse(body: str, known=()) -> list[tuple[str, str, str]]:
    """``(id, kind, rest)`` per finding line; kind is a state word or ``new``.

    A line is a state when its id is in ``known``, or when the state word is the whole line
    (plus an optional reason); otherwise it is a new finding."""
    out = []
    for line in body.splitlines():
        found = _LINE.match(line)
        if found:
            status = (_STATUS if found.group(1) in known else _BARE_STATUS).match(found.group(2))
            out.append((found.group(1), status.group(1).lower() if status else "new",
                        found.group(2).strip()))
    return out


_REASON_LEAD = re.compile(r"^[\s:*\-–—]*" + _TAG + rf"(?:{_WORDS})" + r"\b(?:\*\*)?[\s:;,.(\-–—]*",
                          re.IGNORECASE)


def state_reason(rest: str) -> str:
    """The reason after a state word: ``open — still no test`` gives ``still no test``; a bare
    state gives ''."""
    return _REASON_LEAD.sub("", rest or "", count=1).strip()


def tag_of(rest: str) -> str:
    """The tag on a finding line's text, listed in ``CATEGORIES`` or not; '' when it has none."""
    found = _CATEGORY.match(re.sub(r"^[\s:*\-–—]+", "", rest or ""))
    return found.group(1).lower() if found else ""


def category_of(rest: str) -> str:
    """The category a finding line's text is tagged with, or ``other``."""
    name = tag_of(rest)
    return name if name in CATEGORIES else "other"


def order(fid) -> tuple[int, str, str]:
    """A finding id's sort key: in number order at any length, and never raising (``int`` refuses
    a run past 4,300 digits), so no id the parser accepts is dropped to sort it (review on #2589,
    F6). Its digits are read as the parser reads them (``\\d``: any decimal digit, '٣' as 3) and
    leading zeroes do not count (F7); the id itself settles a tie (F0001 and F1)."""
    raw = str(fid)[1:]
    number = "".join(str(unicodedata.decimal(ch, ch)) for ch in raw).lstrip("0") or "0"
    return len(number), number, raw


def open_ids(entry: dict) -> list[str]:
    found = entry.get("findings") if isinstance(entry, dict) else None
    found = found if isinstance(found, dict) else {}
    # Host state may hold a key the parser never makes (hand edit, partial write): skip it.
    return sorted((k for k, v in found.items()
                   if isinstance(k, str) and _ID.fullmatch(k)
                   and isinstance(v, dict) and v.get("state") == "open"), key=order)


# GitHub lists at most 300 files in a /compare response and sets no flag when it cut the list.
COMPARE_FILES_CAP = 300


def changed_files(loop: dict, number: int, prev_head: str | None, head: str) -> set[str] | None:
    """Files changed in this round (the whole PR in the first), or None when unreadable.

    A compare listing that reaches GitHub's cap may be cut, so it is not a complete set: the
    round's files are then taken as the whole PR's (paginated, like the first round).
    That covers every file that still differs from base, up to GitHub's own 3,000-file limit
    on a PR's file listing (``gh.PR_FILES_LISTING_LIMIT``): a PR past it lists only its
    first 3,000 files here too, so a finding citing a file beyond them is refused (it can say
    `missed earlier`). A file the round reverted to base is not in the PR's list, so a
    finding citing it is still refused."""
    from . import gh
    if prev_head:
        data = gh.api(loop, f"/repos/{loop['repo']}/compare/{prev_head}...{head}")
        files = data.get("files") if isinstance(data, dict) else None
        if isinstance(files, list) and len(files) >= COMPARE_FILES_CAP:
            files, _ = gh.pr_files_read(loop, number)
    else:
        files, _ = gh.pr_files_read(loop, number)
    if not isinstance(files, list):
        return None
    return {f["filename"] for f in files if isinstance(f, dict) and isinstance(f.get("filename"), str)}


_PATH_START = r"(?<![\w./-])"     # a path token starts here: ``a.py`` is not in ``data.py``


def cites(rest: str, name: str) -> bool:
    """Whether ``rest`` names the path ``name`` as a whole token (``a.py`` is not in ``data.py``)."""
    return re.search(_PATH_START + re.escape(name) + r"(?![\w-]|\.\w)", rest) is not None


def check(loop: dict, entry: dict, number: int, head: str, body: str, verdict: str = "",
          db=None) -> str:
    """The reason this review must be refused, or ''. Reads only; writes nothing. ``db``: the
    run ledger a ``deferred`` state is checked against (the production one when None)."""
    known = entry.get("findings") if isinstance(entry.get("findings"), dict) else {}
    lines = parse(body, known)
    # #2199: a first-round body that gave states or repeated an id cost shadow turns their steps.
    # #2275/#2278: "first round" is ``last_head`` unset, the round-N rules' own test below; an
    # empty findings dict is also a later round that recorded none, which this hint must not call
    # the first.
    later = bool(entry.get("last_head"))
    first = ("" if later else " This is the PR's first review round: no finding has a state yet, "
             "so number each finding once (F1, F2, …) and give no `fixed`/`open` lines.")
    from . import unchecked
    reason = unchecked.refusal(lines)
    if reason:
        return reason
    stated = {}
    new = []
    for fid, kind, rest in lines:
        if kind != "new" and fid in known:
            stated[fid] = kind
        elif kind != "new":
            return (f"no such finding {fid}: '{fid}: {kind}' states a finding that was never "
                    "recorded; check the id (a new finding needs a description, not just a "
                    f"state); nothing was written, resubmit.{first}")
        elif fid in known:
            return (f"finding {fid} already exists: give it a state ({'/'.join(STATES)}) rather "
                    "than restating it; nothing was written, resubmit")
        elif fid in [n[0] for n in new]:
            line = fid + ("" if rest.startswith(":") else " ") + rest[:80]
            return (f"finding {fid} appears twice (the second: '{line}'); nothing was written, "
                    f"resubmit.{first}")
        else:
            new.append((fid, rest))
    if verdict == "APPROVE":
        still = [f for f in open_ids(entry) if stated.get(f) not in CLOSED]
        still += [fid for fid, _ in new]
        if still:
            return (f"cannot APPROVE with open finding(s) {', '.join(sorted(set(still)))}: mark each "
                    "one fixed or withdrawn, or request changes; nothing was written, resubmit")
    deferred = {fid: rest for fid, kind, rest in lines if kind == "deferred" and fid in known}
    if deferred:
        from . import ruled_scope
        reason = ruled_scope.deferred_refusal(loop, number, head, deferred, db=db)
        if reason:
            return reason
    if later:
        omitted = [f for f in open_ids(entry) if f not in stated]
        if omitted:
            return (f"open finding(s) {', '.join(omitted)} left out: mark each one "
                    f"{', '.join(STATES)} (e.g. '{omitted[0]}: fixed'); nothing was written, "
                    "resubmit")
        # #703: a finding kept open after it was answered must deal with the answer.
        kept = {fid: rest for fid, kind, rest in lines if kind == "open" and fid in known}
        if kept:
            from . import finding_answers
            reason = finding_answers.refusal(loop, number, entry, kept)
            if reason:
                return reason
        needs = [(fid, rest) for fid, rest in new if MISSED not in rest.lower()]
        if needs:
            changed = changed_files(loop, number, entry["last_head"], head)
            if changed is None:
                return ("the host could not read what changed this round, so a new finding "
                        f"({needs[0][0]}) cannot be checked: this is a GitHub read failure, "
                        "not the finding's fault; nothing was written, retry shortly")
            for fid, rest in needs:
                if not any(cites(rest, name) for name in changed):
                    return (f"new finding {fid} cites no file changed this round: name a changed "
                            f"file in it, or mark it '{MISSED}'; nothing was written, resubmit")
    return ""


# A blocking finding's citation (#476): ``path:12``, ``path:12-20`` or ``path#L12``; an absence
# (a missing test or docs update) may name the changed file alone.
_ABSENCE = re.compile(r"\b(missing|absent|absence|no (?:tests?|docs?|documentation)|untested|"
                      r"undocumented|not (?:updated|tested|covered|documented))\b", re.IGNORECASE)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)
CITATION_HINT = ("cite a file and line inside this PR's diff (e.g. 'F1: src/a.py:12: ...'), or "
                 "for a missing test/docs update name a changed file and say 'missing'; anything "
                 "outside the diff is an issue to file, not a block")


def diff_ranges(files: list) -> dict:
    """``{path: [(first, last), ...]}`` of new-side lines per changed file; None = no patch text."""
    out = {}
    for f in files:
        if isinstance(f, dict) and isinstance(f.get("filename"), str):
            patch = f.get("patch")
            out[f["filename"]] = None if not isinstance(patch, str) else [
                (int(m.group(1)), int(m.group(1)) + max(int(m.group(2) or 1), 1) - 1)
                for m in _HUNK.finditer(patch)]
    return out


def _cited(rest: str, ranges: dict, failing=()) -> bool:
    # A failed or missing required check is a block the diff need not contain: the broker refuses
    # an APPROVE on it and tells the reviewer to request changes naming the check.
    if any(name and name.lower() in rest.lower() for name in failing):
        return True
    for name, spans in ranges.items():
        if not cites(rest, name):
            continue
        for m in re.finditer(_PATH_START + re.escape(name) + r"(?::|#L)(\d+)(?:-L?(\d+))?", rest):
            first, last = int(m.group(1)), int(m.group(2) or m.group(1))
            if spans is None or any(first <= b and last >= a for a, b in spans):
                return True
        if _ABSENCE.search(rest):
            return True
    return False


def unlisted_ranges(loop: dict, number: int, files: list, head: str) -> dict:
    """``{path: None}`` for the changed files a PR past GitHub's listing limit does not list.

    Named from the merge-base and head trees, as the seat's view of the change is built
    (``pr_facts.unlisted_changes``). They carry no patch, so a line cited in one cannot be
    checked and any line counts, like a listed file with no patch text. Empty when the listing
    is under the limit or the trees cannot be read: the citation is then refused as before."""
    from . import gh
    if len(files) < gh.PR_FILES_LISTING_LIMIT:
        return {}
    from .run_supervisor import pr_facts
    pr = gh.api(loop, gh.pr_path(loop, number), login=loop.get("read_token"))
    base = pr.get("base") if isinstance(pr, dict) else None
    if not isinstance(base, dict) or not isinstance(base.get("sha"), str) or not head:
        return {}
    named = {n for f in files if isinstance(f, dict)
             for n in (f.get("filename"), f.get("previous_filename")) if isinstance(n, str)}
    try:
        return {path: None for _, path in
                pr_facts.unlisted_changes(loop, loop["repo"], base["sha"], head, named)}
    except (ValueError, KeyError):
        return {}


def check_citations(loop: dict, number: int, verdict: str, body: str, failing=(),
                    head: str = "") -> str:
    """The reason a REQUEST_CHANGES must be refused for an uncited blocking finding, or ''.

    ``failing``: the failed or missing required checks at the head; a finding that names one is
    cited by CI itself, whatever file the failure lives in. ``head``: the reviewed commit. A PR
    past GitHub's 3,000-file listing limit lists only a prefix, so a finding on a file beyond it
    is cited by the host's own naming of those files (``unlisted_ranges``). Whether such a
    finding may be *new* in a later round is ``check``'s question (`missed earlier`)."""
    if verdict != "REQUEST_CHANGES":
        return ""
    parsed = parse(body)
    new = [(fid, rest) for fid, kind, rest in parsed if kind == "new"]
    if not new and not any(kind == "open" for _, kind, _ in parsed):
        return ("REQUEST_CHANGES has no numbered blocking finding: " + CITATION_HINT
                + "; nothing was written, resubmit")
    if not new:
        return ""
    from . import gh
    files, _ = gh.pr_files_read(loop, number)
    if not isinstance(files, list):
        return ("the host could not read the PR's diff, so a blocking finding cannot be checked "
                "against it; nothing was written, resubmit")
    ranges = diff_ranges(files)
    beyond = None
    for fid, rest in new:
        if not _cited(rest, ranges, failing):
            if beyond is None:
                beyond = unlisted_ranges(loop, number, files, head)
            if _cited(rest, beyond, failing):
                continue
            return (f"blocking finding {fid} does not cite this PR's diff: {CITATION_HINT}; "
                    "nothing was written, resubmit")
    return ""


def _kept(text: str, category) -> str:
    """What the record keeps of a finding line: its start, or all of an ``unchecked`` one, whose end
    says what is missing and where the reviewer looked, for the ruling on it (#3398; the broker's
    limit on a review's body bounds it)."""
    return text if category == UNCHECKED else text[:300]


def apply(entry: dict, head: str, body: str, at: float | None = None, review=None) -> dict:
    """The entry after this review: new findings open, states updated, ``last_head`` moved. A
    new finding keeps the id of the GitHub review that raised it (``review``), when known."""
    entry = {**entry, "findings": {k: dict(v) for k, v in (entry.get("findings") or {}).items()}}
    later = bool(entry.get("last_head"))
    now = time.time() if at is None else at
    for fid, kind, rest in parse(body, entry["findings"]):
        if kind == "new":
            text = _kept(rest, category_of(rest))
            entry["findings"][fid] = {
                "state": "open", "text": text, "head": head, "category": category_of(rest),
                "missed": later and MISSED in rest.lower(), "at": now,
                "stated_at": now, "last_text": text}
            if review is not None:
                entry["findings"][fid]["review"] = review
        elif fid in entry["findings"]:
            item = entry["findings"][fid]
            item["state"] = kind
            # What the answers check (finding_answers) compares with: when this review stated
            # the finding, and the last text it carried (a bare restatement adds none).
            item["stated_at"] = now
            # #3398: a tag on a state line moves a finding to or from ``unchecked``, nothing else.
            if kind == "open" and tag_of(rest) and UNCHECKED in (tag_of(rest), item.get("category")):
                item["category"] = category_of(rest)
            if kind == "open" and state_reason(rest):
                item["last_text"] = _kept(state_reason(rest), item.get("category"))
    entry["last_head"] = head
    return entry


def recorded_before(entry: dict, review) -> dict:
    """The ids ``entry`` records, less those the GitHub review ``review`` (its id) raised (review
    on #2573): the broker records a review before the gate reads it, so its new ``F1: fixed-size
    buffer`` must still read as new, not as ``fixed``. Told by the id the record keeps, never by
    text, which an earlier finding can share with this review's state line for it (F6). One
    recorded with no id reads as recorded before."""
    found = entry.get("findings") if isinstance(entry, dict) else None
    found = found if isinstance(found, dict) else {}
    return {fid: item for fid, item in found.items() if review is None
            or not (isinstance(item, dict) and item.get("review") == review)}


def including(entry: dict, review: dict | None, head: str) -> dict:
    """``entry`` as it reads once the GitHub review ``review`` is in it. The broker records a
    review after GitHub has it, and best effort, so a reader that acts on a review must not take
    the record for complete (review of #3401, F2). The same whether it is recorded or not."""
    if not isinstance(review, dict) or not isinstance(review.get("body"), str):
        return entry
    known = {**entry, "findings": recorded_before(entry, review.get("id"))}
    return apply(known, head, review["body"], review=review.get("id"))


def record(loop: dict, number: int, head: str, body: str, review=None) -> None:
    from . import state as state_mod
    st = state_mod.state_for(loop)
    with st.locked():
        st.findings_put(number, apply(st.findings_get(number), head, body, review=review))


def record_once(loop: dict, number: int, head: str, body: str, review: int) -> bool:
    """``record``, unless the review ``review`` was recorded this way before (#1927): a watchdog
    sweep that settles a review the turn could not confirm may be interrupted and repeat this.
    Whether it recorded."""
    from . import state as state_mod
    st = state_mod.state_for(loop)
    with st.locked():
        entry = st.findings_get(number)
        done = entry.get("settled_reviews") if isinstance(entry.get("settled_reviews"), list) \
            else []
        if review in done:
            return False
        entry = apply(entry, head, body, review=review)
        entry["settled_reviews"] = (done + [review])[-20:]
        st.findings_put(number, entry)
    return True


def lines(entry: dict) -> list[str]:
    found = entry.get("findings") if isinstance(entry.get("findings"), dict) else {}
    out = []
    for fid in sorted(found, key=order):
        item = found[fid]
        if isinstance(item, dict):
            out.append(f"{fid} {item.get('state', '?')}"
                       f"{' (missed earlier)' if item.get('missed') else ''}: "
                       f"{str(item.get('text') or '').lstrip(' :')[:120]}")
    return out


def missed_count(loop: dict, since: float | None = None, until: float | None = None) -> int:
    """Findings reviewers marked as missed earlier, across the loop's PRs.

    With ``since``/``until`` only findings recorded in that window count; a finding stored before
    the time was recorded (no ``at``) cannot be placed in a window, so it is left out."""
    from . import state as state_mod
    data = state_mod.state_for(loop).findings_all()

    def inside(v: dict) -> bool:
        if since is None and until is None:
            return True
        at = v.get("at")
        if not isinstance(at, (int, float)):
            return False
        return (since is None or at >= since) and (until is None or at <= until)
    return sum(1 for e in data.values() if isinstance(e, dict)
               for v in (e.get("findings") or {}).values()
               if isinstance(v, dict) and v.get("missed") and inside(v))
