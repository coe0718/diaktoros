"""The watchdog's check of whether the issues behind listed issue runs are still open (#2709).

The issue seats' runs (``triage``, ``issue_fixer``) are keyed by issue number, so the open-PR
listing cannot say their issue has closed. Each sweep reads the state of some of the issues of
the runs the views would list (failed, waiting or cancelled; not an uncertain one, which always
stays), and records in the loop's watch state::

    open_issues: {'at': <the sweep>, 'closed': [[issue, at], ...], 'tried': [[issue, at], ...]}

``closed``: each issue last read closed, as of when; ``tried``: when each issue was last tried.
``run_supervisor.views`` leaves out a run whose issue is in ``closed`` as of a time no older than
``views.ISSUE_TRUST_S`` and no earlier than the run.

Fair and bounded (review of #3307, F1, F2): at most ``MAX_CHECKED`` reads a sweep, the issues
tried longest ago (never tried first, then the newest runs'), so a closed issue whose run stays
in the ledger is read again in its turn, never in every sweep ahead of the rest; an issue is
marked tried before its read, so one whose read fails goes to the back. The reads have their own
budget, ``CHECK_S``, and only out of what the sweep's own budget can spare past ``RESERVE_S``;
running out ends the reads, never the sweep, and what was read is still recorded.

Reading only those issues, not a listing of every open one, costs nothing when no issue run
needs a person, and never competes with the triage sweep's issue listing for its read budget.
Each read is a conditional GET (``gh_cache``): an unchanged issue is a 304. An issue not read
(not its turn, or its read failed) keeps what was last read of it, until that is too old to
trust; an issue read open loses its ``closed`` entry at once. Unknown is never "closed".
"""
from __future__ import annotations

import time

from . import config, gh
from .run_supervisor import ISSUE_SEATS, views
from .util import log

MAX_CHECKED = 50
CHECK_S = 60.0              # the reads' own budget, a sweep
PER_READ_S = 10.0
RESERVE_S = 120.0           # what the sweep keeps of its own budget for what comes after
MIN_ROOM_S = 5.0


def record(loop: dict, watch: dict, at: float) -> None:
    """Check the issues of the loop's listed issue runs, in turn, and record them in ``watch``
    (saved by the sweep) as of ``at``, the time before the reads: an issue reopened after it, or
    a run created after it, is newer than the record, never closed by it. Never raises."""
    listed = _issues_to_check(loop)
    old = watch.get("open_issues")
    keep = set(listed)
    tried = {n: t for n, t in _pairs(old, "tried").items() if n in keep}
    closed = {n: t for n, t in _pairs(old, "closed").items() if n in keep}
    turn = sorted(listed, key=lambda n: tried.get(n, float("-inf")))[:MAX_CHECKED]  # stable
    _read(loop, turn, at, tried, closed)
    watch["open_issues"] = {"at": at, "closed": sorted([n, t] for n, t in closed.items()),
                            "tried": sorted([n, t] for n, t in tried.items())}


def _read(loop: dict, turn: list[int], at: float, tried: dict, closed: dict) -> None:
    """Read each issue in ``turn`` inside the check's own budget, updating ``tried`` and
    ``closed``; running out, or anything raised, ends the reads with what was read kept."""
    if not turn:
        return
    left = gh.remaining()                     # the sweep's budget, None outside one
    room = CHECK_S if left is None else min(CHECK_S, left - RESERVE_S)
    if room < MIN_ROOM_S:
        log(f"{loop['id']}: issue runs not checked: the sweep needs the time left")
        return
    try:
        with gh.gate_scope(time.monotonic() + room, per_call=min(PER_READ_S, room)):
            for number in turn:
                tried[number] = at            # first: a failing read goes to the back
                issue, error = gh.fetch(loop, f"/repos/{loop['repo']}/issues/{number}")
                state = issue.get("state") if isinstance(issue, dict) and not error else None
                if state == "closed":
                    closed[number] = at
                elif state == "open":
                    closed.pop(number, None)
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - optional: say, never raise
        log(f"{loop['id']}: issue runs' check stopped: {type(exc).__name__}: {gh.one_line(str(exc))}")


def _pairs(raw, key: str) -> dict[int, float]:
    """``raw[key]``'s well-formed ``[issue, at]`` pairs as a dict; anything else is dropped
    (the views refuse a malformed record whole; the next check just starts over for it)."""
    pairs = raw.get(key) if isinstance(raw, dict) else None
    out: dict[int, float] = {}
    for pair in pairs if isinstance(pairs, list) else ():
        if (isinstance(pair, list) and len(pair) == 2 and type(pair[0]) is int
                and views.valid_time(pair[1])):
            out[pair[0]] = float(pair[1])
    return out


def _issues_to_check(loop: dict) -> list[int]:
    """The issue numbers of the loop's listed issue runs, newest run first; none when the
    ledger cannot be read."""
    try:
        con = views.read_only_connect(config.host_path("ledger"))
        if con is None:
            return []
        try:
            rows = views.attention_view(con, loop["repo"])
        finally:
            con.close()
    except Exception as exc:
        log(f"{loop['id']}: issue runs not checked: the run ledger is unreadable "
            f"({type(exc).__name__})")
        return []
    numbers: dict[int, None] = {}                  # ordered, and unique
    for row in reversed(rows):                    # attention_view is oldest first
        number = row.get("pr")
        if (row.get("seat") in ISSUE_SEATS and row.get("state") != "uncertain"
                and type(number) is int):
            numbers.setdefault(number)
    return list(numbers)
