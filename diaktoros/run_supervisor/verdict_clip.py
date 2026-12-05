"""One reviewer verdict or set of fixer answers, clipped for the PR record (#2734).

A verdict cut by bytes stopped partway through a finding, and the findings after it never reached
the fixer or the adjudicator: on #2724 two blocking findings went three rounds with nobody able to
say what they were. So a clip ends where a finding ends, and names every finding it leaves out, so
the seat can say which ones it could not see.
"""
from __future__ import annotations

import re

# A finding's own line, as the reviewer and the fixer's answers write it: ``F7 [correctness]: ...``,
# ``F7: fixed``, ``**F7** ...`` or ``- F7 ...``.
FINDING = re.compile(r'^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?F(\d+)\b', re.M)


def _cuts(text: str) -> list[tuple[int, list[str]]]:
    """Where a clip may end, longest first, with the findings each leaves out: before any finding
    but the first, and at the end of the last finding's paragraph (dropping only what follows)."""
    starts = [(m.start(), m.group(1)) for m in FINDING.finditer(text)]
    cuts = [(at, [n for later, n in starts if later >= at]) for at, _ in starts[1:]]
    if starts:
        end = text.find('\n\n', starts[-1][0])
        if end != -1:
            cuts.append((end, []))
    return sorted(cuts, reverse=True)


def _note(left: list[str], cut_short: str | None = None) -> str:
    named = ([f'F{cut_short} (cut short)'] if cut_short else []) + [f'F{n}' for n in left]
    which = ', '.join(named[:-1]) + ' and ' + named[-1] if len(named) > 1 else ''.join(named)
    return (f"\n\n[…truncated by the host: {which} and the rest of this text are left out]"
            if named else "\n\n[…truncated by the host: the rest of this text is left out]")


def clip(text: object, limit: int) -> str:
    """``text`` whole if it fits in ``limit`` bytes; otherwise its longest part that ends with a
    finding and fits, with a note naming the findings left out. A text with no findings, or whose
    first finding alone is past the limit, is cut by bytes, naming any finding it cuts short."""
    text = text if isinstance(text, str) else ''
    data = text.encode()
    if len(data) <= limit:
        return text
    for at, left in _cuts(text):
        clipped = text[:at].rstrip() + _note(left)
        if len(clipped.encode()) <= limit:
            return clipped
    starts = [(m.start(), m.group(1)) for m in FINDING.finditer(text)]
    if not starts:
        return data[:limit].decode(errors='ignore') + ' […truncated]'
    room = limit - len(_note([n for _, n in starts], starts[0][1]).encode())   # the longest note
    head = data[:max(room, 0)].decode(errors='ignore')
    inside = [n for at, n in starts if at < len(head)]
    return head + _note([n for at, n in starts if at >= len(head)], inside[-1] if inside else None)
