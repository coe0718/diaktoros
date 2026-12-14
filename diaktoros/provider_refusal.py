"""A model provider's refusal of a seat's turn, named and retried once (#3025).

When a provider's safety filter refuses a request, the turn exits non-zero and used to be
reported as ``turn exited with status 1`` and retried like a crash, up to ``MAX_RETRIES``
attempts: on #3016 the reviewer's probe scripts drew the same refusal again, and each attempt
read hundreds of thousands of tokens. The turn's own output says what happened, so it is read
here, before that fallback: a refused turn's ``error`` names the refusal, and it is retried at
most ``RETRIES`` times before it fails with that reason and a next step.

``MARKERS`` is data, not code: each entry is the kind of refusal it names and a pattern for the
text that says so. A provider's own words come from its ``Provider said:`` line. A turn whose
work was already recorded (#1361), or that has an error of its own, is left alone.
"""
from __future__ import annotations

import re

# (what refused, the pattern its message matches). Hermes writes a content-policy refusal as
# "<provider>'s safety filter refused this request, so the model didn't answer." (agent/
# turn_failure_copy.py, ``content_policy_copy``), then "Provider said: <the provider's text>".
MARKERS = (
    ("safety filter", re.compile(r"safety filter refused this request", re.IGNORECASE)),
)
_SAID = re.compile(r"Provider said:[ \t]*(?P<said>[^\r\n]+)")
SAID_MAX = 120      # the provider's words kept in the error, so a notice line stays readable
PREFIX = "the model provider refused the turn"
# A refused turn is tried this many more times: once, in case the refusal was a one-off. The
# same diff usually draws the same refusal again, so more attempts only spend tokens.
RETRIES = 1


def classify(*texts: object) -> str | None:
    """The refusal a turn's output records, ``"safety filter: <provider's words>"``, or None."""
    text = "\n".join(t for t in texts if isinstance(t, str))
    kind = next((name for name, pattern in MARKERS if pattern.search(text)), None)
    if kind is None:
        return None
    said = [m.group("said").strip() for m in _SAID.finditer(text) if m.group("said").strip()]
    if not said:
        return kind
    words = said[-1] if len(said[-1]) <= SAID_MAX else said[-1][:SAID_MAX - 1] + "…"
    return f"{kind}: {words}"


def error(reason: str) -> str:
    """The run's ``error`` for a refused turn."""
    return f"{PREFIX} ({reason})"


def final(reason: str, loop_id: str, seat: str, pr: object) -> str:
    """The ``error`` of a refused turn that has had its retry: the reason and what to do."""
    where = f" --pr {pr}" if pr is not None else ""
    return (f"{error(reason)}; it refused again after {RETRIES} retry, so it is not retried: "
            f"re-arm it later with `hermes dk retry --loop {loop_id}{where} --seat {seat}`, or "
            "run the seat on another model (its Hermes profile's model)")


def refused(err: object) -> bool:
    """Whether a run's ``error`` names a provider refusal."""
    return isinstance(err, str) and err.startswith(PREFIX)


def attempts(err: object) -> int:
    """How many attempts a run whose last ``error`` is ``err`` gets in all: ``1 + RETRIES`` for
    a refusal, the supervisor's ``MAX_RETRIES`` for anything else (the first-failure notice)."""
    from .run_supervisor import MAX_RETRIES
    return 1 + RETRIES if refused(err) else MAX_RETRIES


def settle(supervisor, turn) -> None:
    """Name a refused turn's ``error`` and, past ``RETRIES`` earlier attempts, end its retries.
    Only a non-zero exit with no error of its own (a turn whose verdict was recorded has one,
    #1361) and whose output carries a ``MARKERS`` refusal is touched."""
    if turn.rc in (None, 0) or turn.error is not None or turn.row is None:
        return
    observed = turn.observed or {}
    reason = classify(observed.get("stdout"), observed.get("stderr"))
    if reason is None:
        return
    try:
        with supervisor._connect() as con:
            row = con.execute("SELECT retries FROM runs WHERE id=?", (turn.run_id,)).fetchone()
        retries = int((row[0] if row is not None else 0) or 0)
    except Exception:
        retries = 0         # unread, it is named and keeps the usual retries
    if retries < RETRIES:
        turn.error = error(reason)
        return
    turn.error = final(reason, turn.loop["id"], turn.row["seat"], turn.row["pr"])
    turn.retry, turn.paced_until = False, None
