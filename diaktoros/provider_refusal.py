"""A model provider's refusal of a seat's turn, named and retried once (#3025).

When a provider's safety filter refuses a request, the turn exits non-zero and used to be
reported as ``turn exited with status 1`` and retried like a crash, up to ``MAX_RETRIES``
attempts: on #3016 the reviewer's probe scripts drew the same refusal again, and each attempt
read hundreds of thousands of tokens. The turn's own output says what happened, so it is read
here, before that fallback: a refused turn's ``error`` names the refusal, and it is retried at
most ``RETRIES`` times before it fails with that reason and a next step.

``MARKERS`` is data, not code: each entry is the kind of refusal it names and a pattern for the
answer Hermes prints for it. Only Hermes's own answer counts (review of #3091, F2): ``hermes chat
-Q`` prints its tool previews to stdout as the turn goes and its final answer last, so a refusal is
stdout *ending* with the refusal copy, its first line starting a line, and a one-line ``Provider
said:``. The same words quoted in a tool's output, a diff or a test, with anything after them, are
not a refusal; nor is anything on stderr, where Hermes never prints this answer. What the host
appends after the turn's stdout (the proxy's last provider error) is not part of that answer (F3).
A provider's words are redacted like the run's ``detail`` before they are clipped and kept (F1).
A turn whose work was already recorded (#1361), or that has an error of its own, is left alone.
"""
from __future__ import annotations

import re

# (what refused, the pattern its whole answer matches at the end of stdout). Hermes answers a
# content-policy refusal with "⚠️ " + "<provider>'s safety filter refused this request, so the
# model didn't answer. <next steps>" + "\n\nProvider said: <the provider's text>" (agent/
# turn_failure_copy.py ``content_policy_copy``, from turn_truncation and turn_recovery), and
# ``-Q`` prints that answer last (hermes_cli/cli_single_query.py). A provider's text that runs to
# more lines than one is not matched: the turn then ends as an ordinary failure, as before.
MARKERS = (
    ("safety filter", re.compile(
        r"(?:\A|\n)⚠️ ?[^\n]*?'s safety filter refused this request, so the model didn't "
        r"answer\.[^\n]*\n\nProvider said:[ \t]*(?P<said>[^\n]*)\Z")),
)
SAID_MAX = 120      # the provider's words kept in the error, so a notice line stays readable
PREFIX = "the model provider refused the turn"
# A refused turn is tried this many more times: once, in case the refusal was a one-off. The
# same diff usually draws the same refusal again, so more attempts only spend tokens.
RETRIES = 1


def classify(stdout: object) -> str | None:
    """The refusal Hermes answered with, ``"safety filter: <provider's words>"``, or None: only
    when ``stdout`` ends with the answer (see the module). The words are redacted before the cut."""
    if not isinstance(stdout, str):
        return None
    text = stdout.replace("\r\n", "\n").rstrip()
    for kind, pattern in MARKERS:
        if (found := pattern.search(text)) is None:
            continue
        from . import selftest
        said = selftest.Redactor()(found.group("said")).strip()
        if not said:
            return kind
        return f"{kind}: {said if len(said) <= SAID_MAX else said[:SAID_MAX - 1] + '…'}"
    return None


def answer(observed: object) -> object:
    """What the turn itself printed on stdout: the observed ``stdout`` without the diagnostics
    the host appends after it (``host_note``: the proxy's last provider error, #281, or a kill's
    last activity). Those would otherwise end stdout and hide Hermes's answer (review of #3091,
    F3); the run's ``detail`` still keeps them."""
    if not isinstance(observed, dict):
        return None
    stdout, note = observed.get("stdout"), observed.get("host_note")
    if isinstance(stdout, str) and isinstance(note, str) and note and stdout.endswith(note):
        return stdout[:-len(note)]
    return stdout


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
    reason = classify(answer(turn.observed or {}))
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
