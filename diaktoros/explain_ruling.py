"""What ``explain`` says of a ruling recorded at the PR's head (#2868): the escalation line names
the ruling, not the adjudication it ended, and the next step says where its comment is as the
ledger stores it, as the operator notice reads it (``notices._ruling_message``). Split from
``explain.py`` and ``explain_next.py``, both near their size limits (#1349).
"""
from __future__ import annotations

from . import config
from .util import iso_at

READ_IT = "read it with `python -m diaktoros.run_supervisor rulings DB`"


def record(loop: dict, number: int, head: str, marker=None) -> dict | None:
    """The ruling ``explain._ruled`` reads at ``head``, as ``{verdict, created, comment,
    comment_id, comment_error}`` (only ``verdict`` when its row cannot be read); None when the
    adjudicator has not ruled there."""
    from . import explain
    from .run_supervisor import views
    found = explain._ruling(loop, number, head, marker)
    if not found:
        return None
    row = views.ruling_comment(config.host_path("ledger"), loop["repo"], number, head, found[1])
    return {**(row or {}), "verdict": found[0]}


def escalation_line(c) -> str:
    """The escalation line once a ruling at the marker's head ended its adjudication, or "" while
    none has: the marker still says ``adjudicating`` there, as the decision is a person's now."""
    marker = c.marker
    if not (c.parked and c.head and marker.get("head") == c.head):
        return ""
    found = record(c.loop, c.number, c.head, marker)
    if not found:
        return ""
    created = found.get("created")
    when = iso_at(float(created)) if isinstance(created, (int, float)) else ""
    return (f"ruled {found['verdict']} at head {c.head[:7]}" + (f" at {when}" if when else "")
            + f" (escalated at {marker.get('at') or 'an unrecorded time'} — "
            + f"{marker.get('reason') or 'no reason recorded'})")


def head_of(c) -> str:
    """The head the ruling was at: the PR's, or the one before a base merge carried the verdict
    here (``ruling_rescue.settled``, #3398)."""
    return getattr(c, "ruled_head", "") or c.head


def comment_words(c) -> str:
    """Where the ruling's PR comment is, for the next step: on the PR with its link, not posted
    (read it from the ledger), or a POST whose outcome is unknown."""
    from . import explain
    found = record(c.loop, c.number, head_of(c), c.marker) or {}
    comment = found.get("comment")
    link = explain.ruling_link(c.loop, c.number, head_of(c), c.marker) if comment == "posted" else ""
    if link:
        return f"its comment is on the PR: {link}"
    if comment == "denied":
        return (f"not posted on the PR ({found.get('comment_error') or 'authorization denied'}); "
                + READ_IT)
    if comment == "pending":                  # as the notice words it (``notices``)
        return f"not posted on the PR (not attempted: delivery interrupted); {READ_IT}"
    if comment == "none":
        return f"not posted on the PR; {READ_IT}"
    return "the comment's POST outcome is unknown; check the PR before reposting"
