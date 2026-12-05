"""One reviewer verdict or set of fixer answers, clipped for the PR record (#2734).

A verdict cut by bytes stopped partway through a finding, and the findings after it never reached
the fixer or the adjudicator: on #2724 two blocking findings went three rounds with nobody able to
say what they were. So a clip ends where a finding ends when it can, and its note names every
finding it leaves out and the one it may cut short, so the seat can say which ones it could not see.
"""
from __future__ import annotations

import re

# A finding's own line, recognised exactly as the broker's parser recognises it (``F7 [test]: ...``,
# ``F7: fixed``, ``**F7**``, ``- F7``, ``-F7``), so the two never disagree on where findings start.
from ..findings import _LINE as FINDING_LINE

NOTE_BUDGET = 1024   # bytes of finding ids one note may name; the rest are counted, not named
LONG_ID = 64         # bytes; an id longer than this is counted, not named
_BREAK = re.compile(r'\r?\n[ \t]*\r?\n')   # a paragraph break


def _starts(text: str) -> list[tuple[int, str]]:
    """``(offset, id)`` of each finding's own line, in order."""
    out, at = [], 0
    for raw in text.splitlines(keepends=True):
        found = FINDING_LINE.match(raw.splitlines()[0])
        if found:
            out.append((at, found.group(1)))
        at += len(raw)
    return out


def _cuts(text: str, starts: list[tuple[int, str]], limit: int) -> list[tuple[int, int, bool]]:
    """Where a clip may end, longest first: ``(offset, k, partial)``. A cut before finding ``k``
    leaves out findings ``k`` on (``partial`` False). A cut at a paragraph break inside finding
    ``k`` may cut that finding short (``partial`` True) and leaves out the ones after it: a finding
    may run to several paragraphs, and the last one's end is not known, so it is never assumed."""
    cuts = [(at, k, False) for k, (at, _) in enumerate(starts) if k and at <= limit]
    for k, (at, _) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(text)
        cuts += [(m.start(), k, True) for m in _BREAK.finditer(text, at, min(end, limit + 2))
                 if m.start() <= limit]
    return sorted(cuts, key=lambda cut: cut[0], reverse=True)


def _named(ids: list[str], first: int, budget: int) -> str:
    """The ids from ``first`` on, as many as fit in ``budget`` bytes, then a count of the rest."""
    named, used, more = [], 0, 0
    for fid in ids[first:]:
        size = len(fid.encode()) + 2
        if len(fid.encode()) > LONG_ID or used + size > budget:   # counted, and the next is tried
            more += 1
            continue
        named.append(fid)
        used += size
    if more:
        named.append(f"{more} more finding{'s' if more > 1 else ''}")
    return ', '.join(named[:-1]) + ' and ' + named[-1] if len(named) > 1 else ''.join(named)


def _note(ids: list[str], first: int, budget: int, partial: str | None = None,
          how: str = 'may go on past here') -> str:
    """The host's note at a clip: the finding it may cut short, then what it leaves out."""
    lead = ''
    if partial is not None:
        name = partial if len(partial.encode()) <= LONG_ID else 'the last finding shown'
        lead = f"{name} {how}; "
    left = _named(ids, first, budget)
    rest = (f"{left} and the rest of this text are left out" if left
            else "the rest of this text is left out")
    return f"\n\n[…truncated by the host: {lead}{rest}]"


def clip(text: object, limit: int) -> str:
    """``text`` whole if it fits in ``limit`` bytes; otherwise its longest part that ends at a
    finding or paragraph and fits, with a note naming the findings left out and any it may cut
    short. A text with no findings, or whose first paragraph alone is past the limit, is cut by
    bytes. The note names at most ``NOTE_BUDGET`` bytes of ids, so it never outgrows the limit."""
    text = text if isinstance(text, str) else ''
    data = text.encode()
    if len(data) <= limit:
        return text
    starts = _starts(text)
    if not starts:
        return data[:limit].decode(errors='ignore') + ' […truncated]'
    ids, budget = [fid for _, fid in starts], min(NOTE_BUDGET, limit // 4)
    for at, k, partial in _cuts(text, starts, limit):
        note = _note(ids, k + 1 if partial else k, budget, ids[k] if partial else None)
        clipped = text[:at].rstrip() + note
        if len(clipped.encode()) <= limit:
            return clipped
    head = data[:max(limit - budget - LONG_ID - 200, 0)].decode(errors='ignore')   # the longest note
    inside = [k for k, (at, _) in enumerate(starts) if at < len(head)]
    if not inside:
        return head + _note(ids, 0, budget)
    k = inside[-1]
    return head + _note(ids, k + 1, budget, ids[k], 'is cut short here')


def shares(sizes: list[int], total: int, cap: int, floor: int) -> list[int]:
    """Bytes for each item of a record, newest first, out of ``total``: each gets its whole size
    up to ``cap``, while every older item keeps ``floor`` for itself (or its whole size, if less).
    So long recent verdicts and answers clip an older verdict, whose note names what it leaves out,
    and never push it out of the record unseen (review on #2890, F4)."""
    keep = [min(size, floor) for size in sizes]
    out, left, kept = [], total, sum(keep)
    for size, own in zip(sizes, keep):
        kept -= own                                   # what the older items still keep
        give = max(min(size, cap, left - kept), 0)
        out.append(give)
        left -= give
    return out
