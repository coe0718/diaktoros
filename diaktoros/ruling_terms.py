"""What a REJECT ruling says about the next round (#2793): its ``kind`` and its ``must`` list.

A REJECT is either ``unfinished`` (both sides agree on the goal and the findings; the work is
incomplete) or a ``disagreement`` about the work itself. An unfinished one lists what the next
round must do, 1 to ``MUST_MAX`` short items. ACCEPT and RESPEC carry neither: an ACCEPT leaves
nothing to do, and a RESPEC's next round is about the goal, said in its body.

One check for the broker (which refuses a malformed ruling before it is spent, so the
adjudicator can resubmit) and the ledger (which never stores one), and the text the ruling's
comment and notice show for them. The sandbox's ``broker_client`` keeps a copy of the limits,
since it runs standalone; ``tests/test_ruling_terms.py`` keeps them in step.
"""
from __future__ import annotations

import json

KINDS = ("unfinished", "disagreement")
MUST_MAX = 10
ITEM_MAX = 400


def check(verdict: str, kind: object, must: object) -> tuple[str | None, list[str] | None]:
    """``(kind, must)`` as the ledger stores them, or ValueError saying what to fix.

    ``kind`` and ``must`` are what the request carried: None when it left them out."""
    if verdict != "REJECT":
        if kind is not None or must is not None:
            raise ValueError(f"only a REJECT takes --kind and --must; resubmit the {verdict} "
                             "without them")
        return None, None
    if kind not in KINDS:
        raise ValueError("a REJECT needs --kind unfinished (the goal is agreed and the work is "
                         "incomplete) or --kind disagreement (the sides disagree about the work)")
    if kind == "disagreement":
        if must is not None:
            raise ValueError("--must lists an unfinished REJECT's next round; a disagreement "
                             "takes none")
        return kind, None
    if (not isinstance(must, list) or not 1 <= len(must) <= MUST_MAX
            or not all(isinstance(item, str) and item.strip() for item in must)):
        raise ValueError(f"an unfinished REJECT lists what the next round must do: 1 to "
                         f"{MUST_MAX} --must items, none empty")
    items = [" ".join(item.split()) for item in must]
    if any(len(item) > ITEM_MAX for item in items):
        raise ValueError(f"each --must item is at most {ITEM_MAX} characters; cite the "
                         "finding and keep its reason in the body")
    return kind, items


def stored(must: list[str] | None) -> str | None:
    """The ledger's text for a ``must`` list: a JSON array, or NULL for none."""
    return None if must is None else json.dumps(must)


def loaded(row) -> list[str]:
    """A ruling row's ``must`` list; empty for none, a legacy row, or an unreadable value."""
    try:
        raw = row["must"]
    except (KeyError, IndexError):
        return []
    try:
        items = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [item for item in items if isinstance(item, str)] if isinstance(items, list) else []


def comment_text(kind: str | None, must: list[str] | None) -> str:
    """The ruling comment's paragraph for its kind and list; "" for a ruling without a kind."""
    if kind == "disagreement":
        return "**A disagreement about the work**, not unfinished work."
    if kind != "unfinished":
        return ""
    lines = "\n".join(f"{n}. {item}" for n, item in enumerate(must or [], 1))
    return f"**Unfinished work.** The next round must:\n\n{lines}"


def notice_clause(row) -> str:
    """The ruling notice's words for its kind: facts only, never the items' text."""
    try:
        kind = row["kind"]
    except (KeyError, IndexError):
        return ""
    if kind == "unfinished":
        count = len(loaded(row))
        return f" (unfinished: {count} item{'' if count == 1 else 's'})"
    return " (a disagreement)" if kind == "disagreement" else ""
