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

A finding still open after several fixes is ruled on before the cap too (``repeat_findings``,
#3399). Its unfinished REJECT sends the PR back to the fixer the same way, but as an ordinary round:
it raises no cap, scopes no review, and can happen again (``early``; ``granted`` never counts it).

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
    early escalation grants nothing, #2954 review F1) or, ``early``, on a finding still open after
    several fixes (#3399), REJECT, ``unfinished``, and not a shadow
    escalation's (an upheld shadow review has its own fix, ``queue_shadow_fix``).
    ``{"run", "created", "must", "body", "early"}``, else None. A ledger that cannot be read raises
    ``RetryableError`` (F2): the claim and the launch then wait, never take it for an overruled
    ruling."""
    from .run_supervisor import pr_facts
    row = _reject(loop, number, head, db)
    if row is None or "kind" not in row.keys() or row["kind"] != "unfinished":
        return None
    early = pr_facts.breach_rounds(row["turn_key"]) < loop["cap"]
    if early and not _on_a_repeat(loop, number, head):
        return None
    return {"run": str(row["run_id"]), "created": float(row["created"]), "must": ruling_terms.loaded(row),
            "body": str(row["body"] or ""), "early": early}


def _on_a_repeat(loop: dict, number: int, head: str) -> bool:
    """Whether ``head`` was parked for a ruling on a finding still open after several fixes."""
    from . import repeat_findings, state as state_mod
    marker = state_mod.state_for(loop).breach_get(number)
    return (marker.get("head") == head
            and (marker.get("escalated") or {}).get("by") == repeat_findings.KIND)


def _reject(loop: dict, number: int, head: str, db=None):
    """The PR's newest ruling, when it is a REJECT at ``head`` and not a shadow escalation's;
    else None. Raises ``RetryableError`` when the ledger cannot be read."""
    from .run_supervisor import RetryableError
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
            or ("shadow_run" in row.keys() and row["shadow_run"])):
        return None
    return row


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
    first one queued on a ruling at the cap (an ``early`` one is an ordinary round). None when there is none; raises when the ledger cannot be read or opened
    (never None then: that would read as no round yet, #2954 review F3)."""
    from .run_supervisor import RULED_KEY, RetryableError
    con = _connect(db)
    if con is None:
        raise RetryableError("the run ledger is unreadable")
    try:
        row = con.execute("SELECT head, turn_key, state FROM runs WHERE repo=? AND pr=? AND "
                          "seat='fixer' AND substr(COALESCE(turn_key, ''), 1, ?)=? AND NOT EXISTS "
                          "(SELECT 1 FROM rulings WHERE ? || rulings.run_id=runs.turn_key AND "
                          "CAST(substr(rulings.turn_key, 8) AS INTEGER) < ?) "
                          "ORDER BY created LIMIT 1",       # 8: past ``breach:``
                          (loop["repo"], number, len(RULED_KEY), RULED_KEY, RULED_KEY,
                           loop["cap"])).fetchone()
    finally:
        con.close()
    return dict(row) if row is not None else None


def turn_ended(loop: dict, number: int, key: str, db=None) -> bool:
    """Whether the ruled turn ``key`` ended with no push, and no watchdog sweep re-arms it (the
    rule ``gate.shadows.shadow_fix_turn`` reads for an upheld review's fix): the fixer no longer
    does the round, so a person decides. False while it is queued, running, re-armed or not in
    the ledger yet. Raises when the ledger cannot be read."""
    from .run_supervisor import NOT_ENDED, REARMABLE, RetryableError, intake
    con = _connect(db)
    if con is None:
        raise RetryableError("the run ledger is unreadable")
    try:
        row = con.execute("SELECT * FROM runs WHERE repo=? AND pr=? AND seat='fixer' AND "
                          "turn_key=?", (loop["repo"], number, key)).fetchone()
        return row is not None and row["state"] not in NOT_ENDED and not (
            row["state"] in REARMABLE and intake.redelivery_refusal(
                con, row, admitted=True, production=True, seat="fixer") is None)
    finally:
        con.close()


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


def _owed(loop: dict, number: int, head: str, db=None) -> tuple[str, dict | None]:
    """``("", ruling)`` when the ruled round ``ruling`` owes at ``head`` is the fixer's to take
    (``queue`` grants it, or already did), else why not, as ``queue`` reports it."""
    from . import gate
    from .run_supervisor import RetryableError
    try:
        found = ruling(loop, number, head, db=db)
    except RetryableError:
        return "unreadable", None
    if found is None:
        return "", None
    if not enabled(loop):
        return "off", found
    if not config.unattended_fixer_push_enabled(loop):
        return "push off", found     # the ruling stays the operator's: no turn that could not publish
    if not gate.shadows.fixer_answers_upheld(loop, number):
        return "not a fixer PR", found     # a review-only author answers their own PR
    try:
        before = granted(loop, number, db=db)
    except (sqlite3.Error, OSError, RetryableError):
        return "unreadable", found
    if before is not None and before["turn_key"] != key_for(found["run"]):
        return "spent", found        # once per PR: a second unfinished REJECT is the operator's
    return "", found


def queue(loop: dict, number: int, head: str, db=None) -> str:
    """Grant the ruled round ``ruling`` owes at ``head``: queue its fixer turn. What happened:
    ``""`` (no unfinished REJECT stands here), ``off`` (``adjudicator_ruled_round``), ``push
    off``, ``not a fixer PR``, ``spent`` (this PR's round was already granted, on another
    ruling), ``unreadable``, or the ledger's enqueue outcome (a redelivery dedups on the key)."""
    from . import gate
    why, found = _owed(loop, number, head, db=db)
    if why or found is None:
        return why
    return gate.enqueue_isolated(loop, "fixer", number, head, turn_key=key_for(found["run"]))


def standing(loop: dict, number: int, head: str, db=None) -> tuple[str, dict] | None:
    """What a REJECT at ``head`` leaves, for ``explain``, ``ready`` and the ruling notice (#2793
    part 2): ``("fixer", ruling)`` while its ruled round is the fixer's, ``("spent", ruling)``
    when the PR's round went to an earlier ruling, so this one is a person's. None for any other
    ruling, a PR or loop with no ruled round, or a ledger that cannot be read: a person decides."""
    why, found = _owed(loop, number, head, db=db)
    if found and why in ("", "spent"):
        return ("fixer" if not why else why, found)
    if found or why:
        return None
    from .run_supervisor import RetryableError
    try:        # #2959 review F6: a REJECT of any other kind after the round is spent too
        row = _reject(loop, number, head, db)
        before = granted(loop, number, db=db) if row is not None else None
    except (sqlite3.Error, OSError, RetryableError):
        return None
    if before is None or before["turn_key"] == key_for(str(row["run_id"])):
        return None
    return "spent", {"run": str(row["run_id"]), "created": float(row["created"]), "must": [],
                     "body": str(row["body"] or "")}


def after(loop: dict, number: int, head: str, db=None) -> dict | None:
    """The ruled round ``head`` comes after (#2793 part 2): ``{"head": the ruled head, "must":
    its list}`` when the PR's round was granted at another head and its ruling is still the PR's
    newest (no one has ruled since). The review of that head and the adjudicator's ruling on it
    are scoped to the list. None otherwise, and with no ledger file (no round was ever granted);
    ``RetryableError`` when one cannot be read, so the turn waits rather than run unscoped."""
    from pathlib import Path
    from .run_supervisor import RetryableError, production_ledger
    if not Path(db or production_ledger()).is_file():
        return None
    try:
        before = granted(loop, number, db=db)
        if before is None or before["head"] == head:
            return None
        con = _connect(db)
        if con is None:
            raise RetryableError("the run ledger is unreadable")
        try:
            row = con.execute("SELECT run_id, must FROM rulings WHERE repo=? AND pr=? ORDER BY "
                              "created DESC LIMIT 1", (loop["repo"], number)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError) as exc:
        raise RetryableError(f"the run ledger is unreadable: {type(exc).__name__}") from exc
    if row is None or key_for(str(row["run_id"])) != before["turn_key"]:
        return None
    return {"head": before["head"], "must": ruling_terms.loaded(row)}


SPENT = "this PR's ruled round is spent, so "


def granted_words(found: dict) -> str:
    """What the ruling ``found`` (``ruling``) granted: the PR's one extra round, or its next one."""
    return "its next fix round" if found.get("early") else "one extra round, once for this PR,"


def line(head: str, found: dict) -> str:
    """How ``explain`` and ``ready`` name a ruled round the fixer has at ``head``, items and all."""
    must = found["must"]
    listed = "; ".join(f"{n}) {item}" for n, item in enumerate(must, 1))
    return (f"ruled round: the adjudicator ruled the work unfinished at head {head[:7]}, and the "
            f"fixer does its {len(must)} must-do item{'' if len(must) == 1 else 's'} in "
            f"{granted_words(found).rstrip(',')}: {listed}")


def items(must: list[str]) -> str:
    """A must-do list as numbered lines, as the prompts show it."""
    return "\n".join(f"{n}. {item}" for n, item in enumerate(must, 1))
