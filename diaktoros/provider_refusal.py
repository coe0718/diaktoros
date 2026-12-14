"""A model provider's refusal of a seat's turn, named and retried once (#3025).

When a provider's safety filter refuses a request, the turn exits non-zero and used to be
reported as ``turn exited with status 1`` and retried like a crash, up to ``MAX_RETRIES``
attempts: on #3016 the reviewer's probe scripts drew the same refusal again, and each attempt
read hundreds of thousands of tokens. The turn's own output says what happened, so it is read
here, before that fallback: a refused turn's ``error`` names the refusal, and it is retried at
most ``RETRIES`` times before it fails with that reason and a next step.

``MARKERS`` is data, not code: each entry is the kind of refusal it names and a pattern for the
answer Hermes prints for it. Only Hermes's own answer counts (review of #3091, F2, F5, F6):
``hermes chat -Q`` writes nothing to stdout but its tool previews and then its final answer
(Hermes's ``_configure_quiet_agent`` neutralizes every other stdout writer, and the gateway view prints
nothing else when quiet). The previews are inline diffs printed through prompt_toolkit
(``_cprint``, behind a ``│`` gutter in the modern layout, ``gateway_agent``), which ends every
line with CRLF; the answer is one ``print(response)``, which ends its lines with LF
(every one of ~97,000 recorded ``│`` lines ends with CR). So the final answer starts at the
first line that is not CR-ended (or blank), and runs to the end of stdout whatever its lines
hold: a provider line of its own that starts with ``│`` is still the answer (F6). A refusal is a
final answer that *begins* with the refusal copy and ends stdout with the provider's words. The
same words quoted in a preview, in output before the answer, or after anything else in the
answer are not a refusal, nor is an answer a ``│`` preview line follows; nor is anything on
stderr, where Hermes never prints this answer. What the host appends after the turn's stdout
(the proxy's last provider error) is not part of that answer (F3); a stdout the host kept only
the end of starts at the answer only when the cut fell inside the previews. Hermes passes the
provider's explanation on unchanged, so it may run to several lines (F4): those count only when
stderr ends with ``session_id: <id>``, the line Hermes writes there after printing its answer
as it exits. A crash ends stderr with its traceback instead. What no output can tell apart
(F5): a final answer that itself begins with Hermes's exact refusal copy, a model quoting it
word for word, reads as that refusal; and a provider line that is both ``│``-led and
CRLF-ended reads as a preview, so that refusal keeps the usual retries.
A provider's words are redacted like the run's ``detail`` before they are clipped and kept
(F1), their lines joined by spaces.
A turn whose work was already recorded (#1361), or that has an error of its own, is left alone.
"""
from __future__ import annotations

import re

# (what refused, the pattern of the start of its answer up to the provider's text, which runs to
# the end of stdout). Hermes answers a content-policy refusal with "⚠️ " + "<provider>'s safety
# filter refused this request, so the model didn't answer. <next steps>" + "\n\nProvider said:
# <the provider's text>" (agent/turn_failure_copy.py ``content_policy_copy``, from
# turn_truncation and turn_recovery; the text is the response's content, reasoning or
# stop_details explanation, its newlines kept), and ``-Q`` prints that answer last
# (hermes_cli/cli_single_query.py ``_run_quiet_single_query``, hermes_cli/gateway_chat_view.py
# ``run``).
MARKERS = (
    ("safety filter", re.compile(
        r"⚠️ ?[^\n]*?'s safety filter refused this request, so the model didn't "
        r"answer\.[^\n]*\n\nProvider said:[ \t]*")),
)
# How every line of a tool preview ends on ``-Q`` stdout, as prompt_toolkit writes it, and how
# a modern-layout preview line starts (the final answer follows them and ends with "\n", F5, F6).
PRINTED, PREVIEW = "\r", "│"
# What Hermes writes last on stderr when it exits after printing its answer: the same two sites
# print f"\nsession_id: {id}" to stderr right after it. A provider's text of several lines counts
# only then (F4).
EXITED = re.compile(r"(?:\A|\n)session_id: \S*\Z")
SAID_MAX = 120      # the provider's words kept in the error, so a notice line stays readable
PREFIX = "the model provider refused the turn"
# A refused turn is tried this many more times: once, in case the refusal was a one-off. The
# same diff usually draws the same refusal again, so more attempts only spend tokens.
RETRIES = 1


def classify(stdout: object, stderr: object = None, cut: bool = False) -> str | None:
    """The refusal Hermes answered with, ``"safety filter: <provider's words>"``, or None: only
    when the final answer on ``stdout`` (``cut``: only its end was kept) begins with the refusal
    and ends with its words, and, for words of several lines, ``stderr`` ends with Hermes's exit
    line (see the module). The words are redacted before the cut."""
    if not isinstance(stdout, str):
        return None
    text = final_answer(stdout.rstrip(), cut)
    text = text.replace("\r\n", "\n") if text else text
    exited = isinstance(stderr, str) and EXITED.search(stderr.replace("\r\n", "\n").rstrip())
    for kind, pattern in MARKERS:
        head = pattern.match(text) if text else None
        said = text[head.end():] if head else ""
        if not head or ("\n" in said and not exited):
            continue
        from . import selftest
        said = selftest.Redactor()(" ".join(said.split())).strip()
        if not said:
            return kind
        return f"{kind}: {said if len(said) <= SAID_MAX else said[:SAID_MAX - 1] + '…'}"
    return None


def final_answer(text: str, cut: bool = False) -> str | None:
    """Hermes's final answer on a ``-Q`` turn's stdout ``text``: what follows its previews (lines
    ending in ``PRINTED``, and blank ones), whatever its own lines hold (F6), or None when it is
    not known. A ``PREVIEW`` line printed after it means that text was not the final answer. A
    ``cut`` stdout starts mid-line, so its answer's start is known only when the cut fell in a
    preview: a ``PRINTED`` line comes before it."""
    lines = text.split("\n")
    first = 0
    while first < len(lines) and (lines[first].endswith(PRINTED) or not lines[first].strip()):
        first += 1
    if cut and not any(line.endswith(PRINTED) for line in lines[:first]):
        return None
    if any(line.startswith(PREVIEW) and line.endswith(PRINTED) for line in lines[first:]):
        return None
    return "\n".join(lines[first:])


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
    observed = turn.observed or {}
    reason = classify(answer(observed), observed.get("stderr"),
                      cut="stdout" in (observed.get("detail_cut") or ()))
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
