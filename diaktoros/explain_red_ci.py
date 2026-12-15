"""``explain``'s reading of the red-CI review hold (#1110, #1123): the reviewer turn the
worker holds for failed required checks, reconciled with the head's CI as read now, its
blocker line and its next step. Split from ``explain.py`` and ``explain_next.py``, both at
their size limits (#1349).

``read_hold`` sets ``c.red_hold``, ``c.red_now`` and ``c.red_failed`` while ``explain`` walks
its guards; ``blocker`` and ``next_step`` read only those.
"""
from __future__ import annotations

from . import config


def _ci_now(c, created: float) -> tuple[str, list[str]]:
    """What the head's required checks say now, beside a recorded red-CI hold (#1123 review F1).
    First, as the worker's ``_ci_hold_reason`` asks it, ``("conflict", [])`` while the PR as
    read now conflicts with its base inside the CI wait: GitHub runs no CI on it, so the turn
    stays held for that whatever the checks say, until a merge push supersedes the head (#2775).
    Then ``("unread", [])`` when CI could not be read (``explain_facts`` reads it only under a
    red hold; a test's facts may carry none); ``("red", failed)`` while required checks still
    fail (every name, from CI, not the bounded held line, F2); ``("cancelled" | "missing" |
    "pending", names)`` while none fails but the worker's own rule (``turns.unsettled_ci``,
    inside the CI wait from ``created``) still holds the turn for them (review F3); else
    ``("settled", names)``: nothing holds it (the held turn's next CI poll starts the review,
    nobody need act), ``names`` the required checks still cancelled or missing, which past the
    CI wait no longer hold it (#2776; inside it there are none)."""
    from . import ci, run_supervisor
    from .run_supervisor import turns as sup_turns
    expired = sup_turns.ci_wait_expired({"created": created})
    if not expired and run_supervisor._conflicts_at_head(c.pr, c.head):
        return "conflict", []
    if not c.facts.get("ci_read"):
        return "unread", []
    gating = ci.gating(c.facts.get("ci"), config.required_checks(c.loop))
    if gating is None:
        return "unread", []
    if gating.failed:
        return "red", list(gating.failed)
    held = "" if expired else sup_turns.unsettled_ci(gating, config.review_after_ci(c.loop))
    if held:
        return held, list(getattr(gating, held))
    return "settled", list(gating.cancelled) + list(gating.missing)


def read_hold(c, db) -> None:
    """The reviewer turn held for failed required checks (#1110), as `status` shows it (#1123):
    ``c.red_hold`` its recorded line, reconciled with the head's CI as read now in
    ``c.red_now`` and ``c.red_failed`` (``_ci_now``, #1123 review F1/F2/F3)."""
    from .run_supervisor import views
    held = views.red_ci_held_row(db, c.repo, c.number, c.head) if c.head else None
    c.red_hold = held["error"] if held else ""
    c.red_now, c.red_failed = _ci_now(c, held["created"]) if held else ("", [])


def next_step(c) -> tuple[str, str] | None:
    """Next event while failed required checks hold the reviewer's turn at this head (#1110,
    #1123): a re-run or a push, never the verdict its seat lock or in-flight mark would suggest.
    The step is the ``ci_failed`` notice's, with the checks failing now (``explain_facts`` reads
    CI under this hold, review F1/F2). Once none fails, a cancelled or missing check still
    holds it (the operator's), a running one under ``review_after_ci`` too (a wait, F3); only
    once nothing holds it does the held turn's own CI poll lift it: a wait, not a step for you.
    A PR that now conflicts with its base is held for that first, as the worker holds it: the
    step is to merge the base in (#2775)."""
    if not c.red_hold:
        return None
    from . import ci_fix, ci_infra, run_supervisor
    if c.red_now == "conflict":
        return "operator", (f"merge {_base(c)} into the branch: the PR conflicts with it, so "
                            "GitHub runs no CI on it and the worker holds the review until the "
                            f"merge push supersedes head {c.short} or the CI wait ({_wait()}) "
                            "runs out, whichever comes first; past the wait the conflict no "
                            "longer holds it, only a failed required check does (#2831) — the "
                            "reviewer's turn is held, nothing spent")
    if c.red_now == "settled":
        return "wait", (f"the reviewer's held turn at head {c.short} re-reads CI on its next poll "
                        f"(every {run_supervisor.CI_POLL_S}s while a worker lingers; the watchdog "
                        f"sweep is the backstop) and starts the review: {_settled_why(c)}; if it "
                        f"stays held, `hermes dk status --loop {c.loop['id']}` shows its row")
    if c.red_now in _UNSETTLED_STEP:
        return _next_unsettled(c)
    if (c.red_now == "red" and (ci_fix.fixable(c.loop, c.author) or ci_infra.classify(
            c.loop, c.head, c.facts.get("ci"), c.red_failed))   # the base first (#3103)
            and (base := ci_fix.base_red(c.loop, c.head, c.red_failed))):
        # #2743: red on the base this merge-only head merged, as the worker's hold line says it:
        # a re-run or a push of the PR does not turn it green, the base's fix does.
        return "operator", (f"the base: {ci_fix.base_red_why(base, c.red_failed)} — at head "
                            f"{c.short}, the reviewer's turn is held, nothing spent; CI read now")
    if c.red_now == "red" and (infra := ci_infra.hold(c.loop, c.number, c.head,
                                                     c.facts.get("ci"), c.red_failed)):
        # #670: every failed check stopped before any test ran; the sweep re-runs it once.
        return ("operator" if infra[0] else "wait"), (
            f"{infra[1]} — at head {c.short}, the reviewer's turn is held, nothing spent")
    return "operator", (f"{ci_fix.red_hold_step(c.red_failed)} at head {c.short}: the reviewer's "
                        f"turn is held, nothing spent — {_source(c)}")


# What a red hold's checks turned into, once none fails but the worker still holds the turn
# (``turns.unsettled_ci``, #1123 review F3): the kind of next step and its wording.
_UNSETTLED_STEP = {
    "cancelled": ("operator", "re-run the cancelled required check(s) ({names}) on GitHub or "
                  "push: nothing ends that hold by itself until the CI wait ({wait}) runs out"),
    "missing": ("operator", "check the required check name(s) ({names}) and their workflow: "
                "they never reported, so the review is held until they do, a push, or the CI "
                "wait ({wait}) runs out"),
    "pending": ("wait", "required check(s) ({names}) still running, and `review_after_ci` holds "
                "the review for them (at most {wait}); the held turn's next CI poll after they "
                "finish starts the review, or holds it again if one fails"),
}


def _next_unsettled(c) -> tuple[str, str]:
    """``next_step`` once no required check fails but a cancelled, missing or running one
    still holds the turn: the step the worker's own hold line gives for it (``_ci_hold_text``)."""
    from . import ci
    kind, text = _UNSETTLED_STEP[c.red_now]
    return kind, (text.format(names=ci._names(c.red_failed), wait=_wait())
                  + f" — at head {c.short}, the reviewer's turn is held, nothing spent; CI read now")


def _settled_why(c) -> str:
    """Why nothing holds a settled red hold: nothing is cancelled or missing, or, past the CI
    wait, the ones that are no longer hold it, though they still stand (#2776)."""
    if not c.red_failed:
        return ("no required check fails, is cancelled or is missing now, and none still running "
                "holds it, so nothing is yours to do")
    from . import ci
    return (f"no required check fails, and the CI wait ({_wait()}) has run out, so the required "
            f"check(s) cancelled or never reported ({ci._names(c.red_failed)}) no longer hold it: "
            "nothing is yours to do for the review to start, though they still stand (`hermes dk "
            "ready` still reports them, and an APPROVE is refused until they pass)")


def _wait() -> str:
    """The worker's CI wait, as the hold steps word it."""
    from . import run_supervisor
    return f"{run_supervisor.CI_WAIT_MAX_S // 60} min from when the turn was queued"


def _base(c) -> str:
    """The PR's base branch as read now, worded as the worker's conflict hold words it."""
    return c.base or "its base"


def _source(c) -> str:
    """Where the failed checks named come from: the head's CI as read now, or, when it could
    not be read, the hold's recorded line, said to be the last poll's."""
    if c.red_now == "red":
        return "CI read now"
    return f"CI unreadable now; the hold as last recorded: {c.red_hold}"


def blocker(c) -> str:
    """``explain``'s blocker line for the red-CI hold (#1123), agreeing with ``next_step``."""
    if c.red_now == "conflict":
        return (f"the review at head {c.short}, held for red CI, is now held because the PR "
                f"conflicts with {_base(c)} — GitHub runs no CI on it")
    if c.red_now == "settled":
        return (f"the review at head {c.short} was held for red CI, which no longer fails or "
                f"holds it — the held turn's next CI poll lifts it")
    if c.red_now in _UNSETTLED_STEP:
        from . import ci
        return (f"the review at head {c.short}, held for red CI, is now held for {len(c.red_failed)} "
                f"required check(s) {c.red_now} ({ci._names(c.red_failed)})")
    if c.red_now == "red":
        from . import ci
        return (f"red CI holds the review at head {c.short} — {len(c.red_failed)} required "
                f"check(s) failed ({ci._names(c.red_failed)})")
    return f"red CI holds the review at head {c.short} — {_source(c)}"
