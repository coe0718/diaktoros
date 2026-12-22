"""The watchdog's check of whether the issues behind listed issue runs are still open (#2709).

The issue seats' runs (``triage``, ``issue_fixer``) are keyed by issue number, so the open-PR
listing cannot say their issue has closed. Each sweep reads the state of the issues of the runs
the views would list (failed, waiting or cancelled; not an uncertain one, which always stays),
``BATCH`` issues to a GraphQL query, and records in the loop's watch state::

    open_issues: {'at': <the sweep>, 'closed': [issue, ...], 'next': <cursor>, 'until': <end>,
                  'whole': <every listed issue's state read>, 'checked': [issue, ...]}

``closed``: the issues THIS sweep read closed, nothing else. ``run_supervisor.views`` leaves out
a run whose issue is in it and that is no newer than ``at``. Nothing is carried from one sweep to
the next (review of #3307, round 2, F3 and F5): an issue whose read failed, or that was not
read, is simply not in ``closed``, so unknown is never "closed" and a damaged record can never
be laundered into a fresh one. Only ``next`` and ``until`` are kept, and they only decide where
to start.

Bounded, and fair under any arrivals (reviews of #3307, F1): at most ``MAX_BATCHES`` queries a
sweep (``MAX_BATCHES * BATCH`` issues). Up to that many listed issues, every one is read every
sweep, so a closed issue's runs leave the views on the next sweep. Past it, issues are read in
passes, in number order from just past ``next``, the last issue reached, to ``until``, the
highest one listed when the pass began; the sweep that ends a pass starts the next with the room
it has left. A pass's end is fixed, so issues that arrive during it wait for the next one and
never keep an issue already read from its next turn. A closed issue's row may then stay, or
come back, until its next turn, as it may when a sweep is short of time: that is the scope the
maintainer set for "leaves the views on the next sweep" (#2709), as a closed row shown is the
safer mistake than an open one hidden. The reads have
their own budget, ``CHECK_S``, only out of what the sweep can spare past ``RESERVE_S``; running
out ends the reads, never the sweep (round 1, F2).

Reading only those issues, not a listing of every open one, costs nothing when no issue run
needs a person, and never competes with the triage sweep's issue listing for its read budget.

The reads are GraphQL POSTs, which ``gh_cache`` never makes conditional, so each costs a query
(#3346). A quiet pass skips them when it can say nothing new (``unchanged``): with triage on, the
quiet pass's fingerprint holds the repository's newest issue activity, and closing or reopening
an issue moves it, so a quiet run means no issue changed since the last full sweep; its record
stands if that sweep read every listed issue's state (the ledger was readable, every query
answered and every issue had a node), and the ledger lists no issue run it did not check and
none newer than it (review of #3356, F1-F3). Otherwise, triage off, a record that is not whole
or a ledger that changed, the quiet pass reads as before.
"""
from __future__ import annotations

import time

from . import config, gh, watch_quiet
from .run_supervisor import ISSUE_SEATS, views
from .util import log

BATCH = 100                 # issues a query
MAX_BATCHES = 10            # queries a sweep
CHECK_S = 60.0              # the reads' own budget, a sweep
PER_READ_S = 15.0
RESERVE_S = 120.0           # what the sweep keeps of its own budget for what comes after
MIN_ROOM_S = 5.0


def record(loop: dict, watch: dict, at: float) -> None:
    """Read the issues of the loop's listed issue runs and record those read closed in
    ``watch`` (saved by the sweep) as of ``at``, the time before the reads: an issue reopened
    after it, or a run created after it, is newer than the record, never closed by it. Never
    raises."""
    rows = _issue_rows(loop)
    listed = sorted({pr for pr, _created in rows or ()})
    cursor, until = _place(watch.get("open_issues"))
    rest = [n for n in listed if cursor < n <= until]                # this pass's
    turn = (rest + [n for n in listed if not cursor < n <= until])[:BATCH * MAX_BATCHES]
    closed: set[int] = set()
    failed: list[int] = []
    reached = _read(loop, turn, closed, failed)
    if reached == len(listed):                                       # all of them: no pass is on
        cursor, until = 0, 0
    elif reached:
        cursor = turn[reached - 1]
        until = until if reached <= len(rest) else listed[-1]        # else the next pass began
    watch["open_issues"] = {"at": at, "closed": sorted(closed), "next": cursor, "until": until,
                            "whole": rows is not None and reached == len(listed) and not failed,
                            "checked": listed}


def unchanged(loop: dict, watch: dict) -> bool:
    """Whether a quiet pass may keep the last record instead of reading again (#3346): triage
    is on, so the quiet fingerprint covers issue activity; the record is valid, whole, and no
    older than the last full sweep that fingerprint was taken at (``watch_quiet.KEY``); and
    every issue run the ledger lists now was checked by it and is no newer than it."""
    raw, last = watch.get("open_issues"), watch.get(watch_quiet.KEY)
    rec = views._issue_record(raw)
    full = last.get("at") if isinstance(last, dict) else None
    if not (config.triage_enabled(loop) and rec is not None and raw.get("whole") is True
            and raw["next"] == 0 and raw["until"] == 0
            and type(full) in (int, float) and rec["at"] >= full):
        return False
    checked = raw.get("checked")
    rows = _issue_rows(loop)
    return (isinstance(checked, list) and rows is not None
            and all(pr in checked and created <= rec["at"] for pr, created in rows))


def _place(old) -> tuple[int, int]:
    """The last record's ``(next, until)``; ``(0, 0)``, a new pass, when either is malformed."""
    place = (old.get("next"), old.get("until")) if isinstance(old, dict) else (0, 0)
    return place if all(type(n) is int and n >= 0 for n in place) else (0, 0)


def _read(loop: dict, turn: list[int], closed: set[int], failed: list[int]) -> int:
    """Read ``turn`` a batch at a time inside the check's own budget, adding each issue read
    closed to ``closed``; how many of ``turn`` the reads reached. A failed query leaves its
    issues unknown and the reads go on; a batch not read whole adds its issues to ``failed``.
    Running out, or anything raised, ends them."""
    if not turn:
        return 0
    left = gh.remaining()                     # the sweep's budget, None outside one
    room = CHECK_S if left is None else min(CHECK_S, left - RESERVE_S)
    if room < MIN_ROOM_S:
        log(f"{loop['id']}: issue runs not checked: the sweep needs the time left")
        return 0
    reached = 0
    try:
        with gh.gate_scope(time.monotonic() + room, per_call=min(PER_READ_S, room)):
            for start in range(0, len(turn), BATCH):
                batch = turn[start:start + BATCH]
                answer, whole = _closed_of(loop, batch)
                if not whole:
                    failed.extend(batch)
                closed.update(answer)
                reached = start + len(batch)
    except (Exception, gh.GateBudgetExceeded) as exc:  # noqa: BLE001 - optional: say, never raise
        log(f"{loop['id']}: issue runs' check stopped: {type(exc).__name__}: {gh.one_line(str(exc))}")
    return reached


def query(numbers: list[int]) -> str:
    """One GraphQL query reading each issue's state, aliased ``i<number>``."""
    fields = " ".join(f"i{int(n)}: issue(number: {int(n)}) {{ state }}" for n in numbers)
    return ("query($owner: String!, $name: String!) "
            f"{{ repository(owner: $owner, name: $name) {{ {fields} }} }}")


def _closed_of(loop: dict, batch: list[int]) -> tuple[list[int], bool]:
    """``(closed, whole)``: the issues of ``batch`` GitHub answers CLOSED, and whether it
    answered every one OPEN or CLOSED. An issue it does not answer for (a failed query, an
    error for that issue, a missing or odd node) is unknown: not closed, and not whole."""
    owner, _, name = str(loop["repo"]).partition("/")
    data, error = gh.fetch(loop, "/graphql", "POST",
                           {"query": query(batch), "variables": {"owner": owner, "name": name}},
                           loop.get("read_token"))
    answer = data.get("data") if isinstance(data, dict) and not error else None
    repo = answer.get("repository") if isinstance(answer, dict) else None
    if not isinstance(repo, dict):
        return [], False
    states = {n: repo[f"i{n}"].get("state") if isinstance(repo.get(f"i{n}"), dict) else None
              for n in batch}
    return ([n for n in batch if states[n] == "CLOSED"],
            all(state in ("OPEN", "CLOSED") for state in states.values()))


def _issue_rows(loop: dict) -> list[tuple[int, float]] | None:
    """``(issue, created)`` of each of the loop's listed issue runs; None when the ledger cannot
    be read (never "no runs": a record taken then is not whole)."""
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
        return None
    return [(row["pr"], float(row.get("created") or 0)) for row in rows
            if row.get("seat") in ISSUE_SEATS and row.get("state") != "uncertain"
            and type(row.get("pr")) is int and row["pr"] > 0]
