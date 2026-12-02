"""The fixer's status of each finding it answers (#2795), kept with its answers.

The fixer's ``request_review --findings "F1=fixed,F2=not-fixed,F3=disputed"`` (the rule is
``wire.finding_status_error``, shared with the sandbox client) rides on the answers it posts. The
broker refuses an id that is not a finding open at the head (``findings.open_ids``) before the
request is spent, and puts one host-written line naming every status at the end of the answers
comment.

The statuses are kept in the answers' own ledger row (``fixer_answers.statuses``), written in the
transaction that records the answers' intent before their POST (#2808 review F1): they are durable
exactly when the answers are, and a failed or interrupted write loses neither alone. Answers given
without the flag keep ``{}`` (they claim nothing). A CI fix's answers (a decline) and a conflict
resolution's (its decline, or its merge's summary) answer no finding and keep NULL, so the PR's
last statuses still stand (#2808 review F2): a CI fix or a base merge of an unfinished head is
still unfinished. What reads them: #2795's bounce, which sends a head the fixer itself calls
unfinished back to it before a review verdict is spent on it.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import findings, wire

LABELS = {"fixed": "fixed", "not-fixed": "not fixed", "disputed": "disputed"}


def refusal(statuses: dict | None, entry: dict | None) -> str:
    """Why the broker refuses this request's statuses, ``""`` when it takes them (or there are
    none). ``entry`` is the PR's findings ledger (``State.findings_get``)."""
    if statuses is None:
        return ""
    error = wire.finding_status_error(statuses)
    if error:
        return error
    open_now = findings.open_ids(entry or {})
    unknown = sorted(set(statuses) - set(open_now), key=findings.order)
    if unknown:
        return (f"--findings names {', '.join(unknown)}, which is not a finding open at this "
                f"head (open: {', '.join(open_now) or 'none'})")
    return ""


def with_line(text: str, statuses: dict | None) -> str:
    """The answers ``text`` with the host's line naming each status after it; ``text`` as it is
    without statuses."""
    if not statuses:
        return text
    ids = sorted(statuses, key=findings.order)
    return (text.rstrip() + "\n\n**Fixer's status of each finding** (host-checked against the "
            "open findings): " + " · ".join(f"{key} {LABELS[statuses[key]]}" for key in ids))


def read(db, repo: str, number: int, *, strict: bool = False) -> tuple[str, dict]:
    """``(head, statuses)`` of the PR's last answers that state any (``{}`` when they gave
    none), from the run ledger ``db``; ``("", {})`` when there are none or it cannot be read
    (``strict``: its ``sqlite3.Error`` raised instead). A 'denied' row made no POST, so it states
    nothing."""
    from .state import ledger
    path = Path(db)
    if not path.exists():
        return "", {}
    try:
        with ledger.connect(path, timeout=ledger.LOCK_WAIT_S) as con:
            row = con.execute(
                "SELECT head, statuses FROM fixer_answers WHERE repo=? AND pr=? AND statuses IS "
                "NOT NULL AND state != 'denied' ORDER BY created DESC, rowid DESC LIMIT 1",
                (repo, number)).fetchone()
    except sqlite3.Error:
        if strict:
            raise
        return "", {}
    if row is None:
        return "", {}
    try:
        statuses = json.loads(row[1])
    except (TypeError, ValueError):
        return "", {}
    if not isinstance(statuses, dict) or (statuses and wire.finding_status_error(statuses)):
        return "", {}
    return str(row[0] or ""), statuses


def not_fixed(db, repo: str, number: int, *, strict: bool = False) -> list[str]:
    """The ids the fixer's last answers marked ``not-fixed``, in finding order (``strict``:
    see ``read``)."""
    return sorted((k for k, v in read(db, repo, number, strict=strict)[1].items()
                   if v == "not-fixed"), key=findings.order)
