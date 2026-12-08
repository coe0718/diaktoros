"""A ruled round (#2793): the host grants one more round on a REJECT that says the work is unfinished.

When the cap is spent and the adjudicator rules REJECT with ``kind`` ``unfinished`` (both sides
agree on the goal and the findings; the work is incomplete), the ruling lists what the next round
must do (``must``, ``ruling_terms``). Before, the PR then waited for the operator. Now the host
grants that round on its own, once per PR, where the fixer answers the PR (unattended pushes on, a
fixer's PR: ``gate.shadows.fixer_answers_upheld``, the condition ``queue_shadow_fix`` uses) and
``adjudicator_ruled_round`` is on (the default):

- **The turn.** A fixer turn at the ruled head, keyed ``ruled:<ruling run id>`` (``RULED_KEY``), so
  the ruling's own delivery and the watchdog sweep queue it once. Its prompt carries the must-do
  list as its work order. The claim and the launch each re-check that the ruling still stands
  (``current_key``): a newer ruling or a moved head ends it. Otherwise it is a fix turn like any
  other: it answers the change request at the head, and its push needs that verdict to stand.
- **One more verdict.** Once the round is granted, the PR's cap is one higher at every head after
  the ruled one (``cap``), so the head the round pushes is reviewed, not handed straight back to
  the adjudicator. The ruled head itself keeps the loop's cap: its breach marker still parks it,
  and only the ruled turn is let through. A change request after the round reaches the raised cap
  and goes to the adjudicator again; a second unfinished REJECT finds the round spent
  (``granted``) and is the operator's, as every REJECT was before.

A ledger that cannot be read grants nothing: ``cap`` falls back to the loop's, so an unreadable
ledger never buys a verdict, and the claim and the launch of a ruled turn wait for it rather
than end the turn.
"""
from __future__ import annotations

import sqlite3

from . import config, ruling_terms

# The ruled turn's key prefix lives with the other turn keys (``run_supervisor.RULED_KEY``).


def enabled(loop: dict) -> bool:
    """``adjudicator_ruled_round``: whether an unfinished-work REJECT grants its ruled round. On
    unless set to false."""
    return loop.get("adjudicator_ruled_round") is not False


def _connect(db=None):
    from .run_supervisor import production_ledger, views
    con = views.read_only_connect(db or production_ledger())
    if con is not None:
        con.row_factory = sqlite3.Row
    return con


def ruling(loop: dict, number: int, head: str, db=None) -> dict | None:
    """The ruling a ruled round answers at ``head``: the PR's newest ruling, made at this head on
    a spent cap (its turn ``breach:<verdicts>`` counted at least the loop's cap: an operator's
    early escalation grants nothing, #2954 review F1), REJECT, ``unfinished``, and not a shadow
    escalation's (an upheld shadow review has its own fix, ``queue_shadow_fix``).
    ``{"run", "created", "must", "body"}``, else None. A ledger that cannot be read raises
    ``RetryableError`` (F2): the claim and the launch then wait, never take it for an overruled
    ruling."""
    from .run_supervisor import RetryableError, pr_facts
    try:
        con = _connect(db)
        if con is None:
            raise RetryableError("the run ledger is unreadable")
        try:
            row = con.execute("SELECT * FROM rulings WHERE repo=? AND pr=? ORDER BY created DESC "
                              "LIMIT 1", (loop["repo"], number)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        raise RetryableError(f"the run ledger is unreadable: {type(exc).__name__}") from exc
    if (row is None or row["head"] != head or row["verdict"] != "REJECT"
            or "kind" not in row.keys() or row["kind"] != "unfinished"
            or ("shadow_run" in row.keys() and row["shadow_run"])
            or pr_facts.breach_rounds(row["turn_key"]) < loop["cap"]):
        return None
    return {"run": str(row["run_id"]), "created": float(row["created"]), "must": ruling_terms.loaded(row),
            "body": str(row["body"] or "")}


def key_for(run: str) -> str:
    """A ruled turn's key: its ruling's adjudicator run, unique per ruling (two rulings in one
    second would share a time, #2954 review round 3)."""
    from .run_supervisor import RULED_KEY
    return f"{RULED_KEY}{run}"


def current_key(loop: dict, number: int, head: str, db=None) -> str | None:
    """The turn key of the ruled round ``ruling`` owes at ``head`` now, or None. The claim, the
    launch and the push compare their row's key with it: a different key, or none, ends the turn.
    Raises ``RetryableError`` when the ledger cannot be read."""
    found = ruling(loop, number, head, db=db)
    return key_for(found["run"]) if found else None


def stale(loop: dict, row, db=None) -> bool:
    """Whether ``row`` is a ruled round whose ruling no longer stands (``current_key``): the claim
    and the launch end it. Any other row is never stale here. Raises ``RetryableError`` when the
    ledger cannot be read: the claim retries its read, the launch its attempt."""
    from .run_supervisor import RULED_KEY
    key = str(row['turn_key'] or '')
    return key.startswith(RULED_KEY) and current_key(loop, row['pr'], row['head'], db=db) != key


def granted(loop: dict, number: int, db=None) -> dict | None:
    """The PR's ruled round, once granted: its fixer row (``head``, ``turn_key``, ``state``), the
    first one queued. None when there is none; raises when the ledger cannot be read or opened
    (never None then: that would read as no round yet, #2954 review F3)."""
    from .run_supervisor import RULED_KEY, RetryableError
    con = _connect(db)
    if con is None:
        raise RetryableError("the run ledger is unreadable")
    try:
        row = con.execute("SELECT head, turn_key, state FROM runs WHERE repo=? AND pr=? AND "
                          "seat='fixer' AND substr(COALESCE(turn_key, ''), 1, ?)=? "
                          "ORDER BY created LIMIT 1",
                          (loop["repo"], number, len(RULED_KEY), RULED_KEY)).fetchone()
    finally:
        con.close()
    return dict(row) if row is not None else None


def cap(loop: dict, number: int, head: str, db=None) -> int:
    """The PR's verdict cap at ``head``: the loop's, plus one at a head after its ruled round's
    (``granted``). The ruled head keeps the loop's cap. An unreadable ledger reads the loop's."""
    from .run_supervisor import RetryableError
    base = loop["cap"]
    try:
        found = granted(loop, number, db=db)
    except (sqlite3.Error, OSError, RetryableError):
        return base
    return base + 1 if found is not None and found["head"] != head else base


def queue(loop: dict, number: int, head: str, db=None) -> str:
    """Grant the ruled round ``ruling`` owes at ``head``: queue its fixer turn. What happened:
    ``""`` (no unfinished REJECT stands here), ``off`` (``adjudicator_ruled_round``), ``push
    off``, ``not a fixer PR``, ``spent`` (this PR's round was already granted, on another
    ruling), ``unreadable``, or the ledger's enqueue outcome (a redelivery dedups on the key)."""
    from . import gate
    from .run_supervisor import RetryableError
    try:
        found = ruling(loop, number, head, db=db)
    except RetryableError:
        return "unreadable"
    if found is None:
        return ""
    if not enabled(loop):
        return "off"
    if not config.unattended_fixer_push_enabled(loop):
        return "push off"        # the ruling stays the operator's: no turn that could not publish
    if not gate.shadows.fixer_answers_upheld(loop, number):
        return "not a fixer PR"  # a review-only author answers their own PR
    key = key_for(found["run"])
    try:
        before = granted(loop, number, db=db)
    except (sqlite3.Error, OSError, RetryableError):
        return "unreadable"
    if before is not None and before["turn_key"] != key:
        return "spent"           # once per PR: a second unfinished REJECT is the operator's
    return gate.enqueue_isolated(loop, "fixer", number, head, turn_key=key)
