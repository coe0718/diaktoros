"""The watchdog's check of whether the issues behind listed issue runs are still open (#2709).

The issue seats' runs (``triage``, ``issue_fixer``) are keyed by issue number, so the open-PR
listing cannot say their issue has closed. Each sweep reads, for the issues of the runs the
views would list (failed, waiting or cancelled; not an uncertain one, which always stays), each
issue's state, and records ``open_issues: {'at', 'checked', 'numbers'}`` in the loop's watch
state: ``checked`` the issues read, ``numbers`` those open. ``run_supervisor.views`` then leaves
out such a run whose issue was checked and is not open.

Reading only those issues, not a listing of every open one, costs nothing when no issue run
needs a person, and never competes with the triage sweep's issue listing for its read budget.
Each read is a conditional GET (``gh_cache``): an unchanged issue is a 304. At most
``MAX_CHECKED`` issues a sweep, the newest runs' first; an issue not checked (past the bound, or
its read failed) is unknown, and an unknown issue's runs stay: unknown is never "closed".
"""
from __future__ import annotations

from . import config, gh
from .run_supervisor import ISSUE_SEATS, views
from .util import log

MAX_CHECKED = 50


def record(loop: dict, watch: dict, at: float) -> None:
    """Check the issues of the loop's listed issue runs and record them in ``watch`` (saved by
    the sweep) as of ``at``, the time before the reads: an issue reopened after it, or a run
    created after it, is newer than the record, never closed by it."""
    checked, open_ = [], []
    for number in _issues_to_check(loop):
        issue, error = gh.fetch(loop, f"/repos/{loop['repo']}/issues/{number}")
        state = issue.get("state") if isinstance(issue, dict) and not error else None
        if state not in ("open", "closed"):
            continue                              # unknown: its runs stay
        checked.append(number)
        if state == "open":
            open_.append(number)
    watch["open_issues"] = {"at": at, "checked": sorted(checked), "numbers": sorted(open_)}


def _issues_to_check(loop: dict) -> list[int]:
    """The issue numbers of the loop's listed issue runs, newest run first, at most
    ``MAX_CHECKED``; none when the ledger cannot be read."""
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
    numbers: list[int] = []
    for row in reversed(rows):                    # attention_view is oldest first
        number = row.get("pr")
        if (row.get("seat") in ISSUE_SEATS and row.get("state") != "uncertain"
                and type(number) is int and number not in numbers):
            numbers.append(number)
    return numbers[:MAX_CHECKED]
