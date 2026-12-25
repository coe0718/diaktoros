"""#479: the ready-to-merge queue behind ``hermes dk ready``.

Read-only: it lists the open PRs an operator can merge now, in the order to merge them, and names
the reason for every PR it leaves out. The loop never merges.

A PR is ready when it is approved at its head (the same effective-review predicate the gates use),
that approval is not stale (#473, ``stale_approval.is_stale``), the required checks at the head are
green (``ci.gating``), GitHub calls it mergeable, and nothing holds it: no draft, open gate failure,
human-paths hold, escalation, shadow-review hold (#1004) or same-head retarget quarantine. A retarget quarantine blocks only
while its fresh review is owed: a host-receipted approval at the head ends it (#791). Anything
unreadable is an exclusion, never a guess. An issue-fix hold (``st.fix_holds()``) is not a hold on a PR: it means
the issue waits for its origin PR to merge, so it never excludes that PR (#759).

Order: a stacked PR (its base is another PR's branch) comes after that parent, and is excluded
while the parent is not itself ready. PRs that change the same files are merged one after another
(lowest number first), each annotated with the one before it, since the later ones need
re-checking once the earlier one has landed.

The watchdog sweep (``sweep`` below, never ``hermes dk ready``) sends one ``ready_set`` notice on a change (#654).

Needs a ``required_checks`` list in the loop to mean "required": with none, every check that reports
gates, as everywhere else. Branch protection is not read; ``mergeable_state`` ``blocked`` excludes the PR.
"""
from __future__ import annotations

from . import (behind_declined, ci, config, explain, gate, gh, review_grant, ruled_round,
               ruled_unchecked, stale_approval, transition)
from .gate import failures as gate_failures

# GitHub mergeable_state values that leave a PR mergeable (``unstable`` is only a non-required
# check failing; the required ones are judged by ``ci.gating`` above).
MERGEABLE_STATES = ("clean", "has_hooks", "unstable")


def _changed_since_listing(pr: dict, detail: dict) -> list[str]:
    """Fields of the fresh single-PR read that differ from the listing the approval was judged on."""
    changed = []
    if detail.get("number") != pr.get("number"):
        changed.append("number differs")
    if detail.get("state") != "open":
        changed.append(f"state is {detail.get('state') or 'unknown'}")
    if detail.get("draft") is not False:
        changed.append("now a draft" if detail.get("draft") else "draft flag unreadable")
    if (detail.get("head") or {}).get("sha") != (pr.get("head") or {}).get("sha"):
        changed.append("head moved")
    if (detail.get("base") or {}).get("ref") != (pr.get("base") or {}).get("ref"):
        changed.append("base retargeted")
    return changed


# The kinds of reason ``assess_kinds`` gives (#1163 M2b), for the ``diaktoros/review`` merge check:
# PENDING can still clear on its own (a review, the shadow, CI or a ruling still out, or a read
# that failed and is retried); FAILURE needs a change or a person (changes requested, red CI, a
# conflict, a hold, a ruling the operator decides). GITHUB is GitHub's ``blocked``: with the merge
# check required GitHub reads ``blocked`` *because* the check is not green, so the check does not
# count it then (it would wait on itself); on a PR base (the branch the PR targets) known not to
# require the check it is a wait
# (``merge_check.decide``, #1227). OUTSIDE: not a loop PR.
PENDING, FAILURE, GITHUB, OUTSIDE = "pending", "failure", "github", "outside"
# GitHub's word for a PR's mergeable state, in a reason; ``BEHIND`` is the one ``base_merge``
# tells apart from every other (#2292: one string, so the two never drift). A behind head the
# host will not update says why after it (#2621), so it is told apart by its start.
GITHUB_REPORTS = "not mergeable: GitHub reports "
BEHIND = GITHUB_REPORTS + "behind"
# How a ruled reason ends when the ruling's PR comment was posted (#2889): the merge check's commit
# status takes the link as its target_url (``merge_check.ruling_target``); a check run shows it.
RULING_LINK = "; the ruling: "
# How a ruling a person still decides starts (#2868): the merge check leads with it, ahead of the
# change request it ruled on (``merge_check.decide``).
RULED = "escalated: the adjudicator ruled "


# A required check that has not reported yet is pending this long after its head is first seen:
# a workflow takes a moment to create its check runs after a push (shadow review of #1225).
MISSING_GRACE_S = 15 * 60


def _clock(value, now: float) -> float | None:
    """A persisted clock, or ``None`` when it is corrupt or in the future (#1235): the
    watchdog's ``valid_clock`` rule, so a bad value never ends a grace early."""
    import math
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 < value <= now else None


def _past_start_grace(st, number, head: str) -> bool:
    """Whether the head has been seen long enough that a missing required check is not just one
    still starting. A head the watchdog has not recorded yet (or an unreadable record) is not.
    The grace runs from when the watchdog first saw the head (#1236: a draft opened before arming
    and marked ready later is new to the loop then), else, for a record older than that field,
    from ``armed_since`` (#1232)."""
    import time
    now = time.time()
    watch = st.watch()
    entry = (watch.get("heads") or {}).get(str(number)) if isinstance(watch, dict) else None
    if not isinstance(entry, dict) or entry.get("sha") != head:
        return False
    for value in (entry.get("observed_at"), entry.get("first_seen_at"), watch.get("armed_since")):
        seen = _clock(value, now)
        if seen is not None:
            return now - seen >= MISSING_GRACE_S
    return False


def assess(loop: dict, st, pr: dict, reviews, ci_state, detail: dict | None) -> list[str]:
    """Why one open PR is not ready to merge; ``[]`` when nothing excludes it.

    ``reviews`` and ``ci_state`` are ``None`` when unreadable; ``detail`` is the single-PR read
    (it carries ``mergeable_state``), ``None`` when unreadable. Stacking is judged by the caller.
    """
    return [text for _kind, text in assess_kinds(loop, st, pr, reviews, ci_state, detail)]


def assess_kinds(loop: dict, st, pr: dict, reviews, ci_state,
                 detail: dict | None) -> list[tuple[str, str]]:
    """``assess``'s reasons, each with its kind (``PENDING``/``FAILURE``/``GITHUB``/``OUTSIDE``)."""
    why: list[tuple[str, str]] = []

    def add(kind: str, text: str) -> None:
        why.append((kind, text))

    approved, latest, raw = False, None, None
    number = pr.get("number")
    head = (pr.get("head") or {}).get("sha") or ""
    author = str((pr.get("user") or {}).get("login") or "").lower()
    if not head:
        return [(PENDING, "head missing or malformed")]
    if pr.get("draft"):
        add(PENDING, "draft PR")
    from . import review_grant
    if not review_grant.reviewed(loop, st, number, author):                  # #2607: or granted
        add(OUTSIDE, f"author {author or '?'} is not one of this loop's fixers or review-only authors")

    i = len(why)
    if not isinstance(reviews, list):
        add(PENDING, "review list unreadable: approval unknown")
    else:
        raw, reviews = reviews, transition.effective_reviews(loop, st, number, head, reviews)
        latest = (gate.latest_effective_review_at_head(reviews, loop, head)
                  if isinstance(reviews, list) else None)
        if not isinstance(reviews, list):
            add(PENDING, "review receipts unreadable: approval unknown")
        elif latest is not None and gh.review_state(latest) == "CHANGES_REQUESTED":
            # #1245: a red merge check names the verdict, with the budget explain counts.
            add(FAILURE, _changes_requested(loop, st, pr, head, reviews))
        elif latest is None or gh.review_state(latest) != "APPROVED":
            # No verdict at the head yet is a review still to come.
            add(PENDING, _not_approved(loop, st, number, head, reviews, author, pr))
        else:
            approved = True
            if stale_approval.is_stale(st.watch(), number, head):
                add(FAILURE, stale_approval.line(stale_approval.record(st.watch(), number)))
    why[i:i] = acting(loop, number, head, raw, latest)
    why.extend(_ci_reasons(loop, st, number, head, ci_state, author))

    why.extend(_mergeability(loop, st, pr, detail))

    try:
        for entry in gate_failures.open_for(loop, number):
            add(FAILURE, "open gate failure: " + explain.gate_failure_line(entry)[:200])
    except Exception as exc:
        add(PENDING, f"gate-failure ledger unreadable: {type(exc).__name__}")
    why.extend(_held_for_a_ruling(loop, st, number, head, reviews, latest))
    # The hold blocks only while the fresh review is still owed. ``reviews`` above are already the
    # host-receipted post-boundary ones, so an approval found there ends the hold's veto, as in
    # the gates (#791). An unreadable review list never counts as approved.
    if not approved and transition.hold(st, number, head):
        add(PENDING, "same-head base retarget hold")
    return why


def _mergeability(loop: dict, st, pr: dict, detail) -> list[tuple[str, str]]:
    """``assess_kinds``'s reasons from the single-PR read: conflicts and GitHub's merge state."""
    found: list[tuple[str, str]] = []
    number, head = pr.get("number"), (pr.get("head") or {}).get("sha") or ""
    if not isinstance(detail, dict):
        found.append((PENDING, "mergeability unreadable"))
    elif changed := _changed_since_listing(pr, detail):
        found.append((PENDING, "not ready (changed since listing): " + ", ".join(changed)))
    else:
        mstate = detail.get("mergeable_state")
        if detail.get("mergeable") is False or mstate == "dirty":
            found.append((FAILURE, "not mergeable: conflicts with its base"))
        elif mstate not in MERGEABLE_STATES:
            # Only ``blocked`` is GitHub reflecting the rules (the merge check among them) back:
            # ``behind`` needs an update, and an unknown or uncomputed state is not decided yet.
            said = GITHUB_REPORTS + (mstate or "no merge state yet")
            if mstate == "blocked" and config.reviewer_is_app(loop):
                # #1163 M2c: GitHub never counts an App's approval, so a base that still requires
                # approvals blocks every PR until a person approves; doctor reads the base.
                said += (" (the reviewer is a GitHub App, whose approvals GitHub never counts: "
                        "a base that requires approvals needs a person's; `hermes dk doctor` "
                        "reads it)")
            elif mstate == "behind" and (declined := behind_declined.short(
                    loop, st, number, head, behind_declined.tip_of(detail))):
                said += f"; {declined}"           # #2621: the host will not update it; a person can
            kind = GITHUB if mstate == "blocked" else FAILURE if mstate == "behind" else PENDING
            found.append((kind, said))
    return found


def _ci_reasons(loop: dict, st, number: int, head: str, ci_state,
                author: str = "") -> list[tuple[str, str]]:
    """The required checks' reason at this head, if any: unreadable, or not green. A review the
    failed checks hold (``views.red_ci_hold``, #1110) gets its next step, as ``explain`` and the
    ``ci_failed`` notice give it (#1123): the review waits for a re-run or a push, or, on a
    fixer's merge-only head red on the base it merged, for the base's fix (#2797, #2743)."""
    gating = ci.gating(ci_state, config.required_checks(loop))
    if gating is None:
        return [(PENDING, "CI unreadable at this head")]
    if gating.green:
        return []
    bits = [f"{label} {ci._names(names)}" for label, names in
            (("failed:", gating.failed), ("cancelled:", gating.cancelled),
             ("still running:", gating.pending), ("never reported:", gating.missing))
            if names]
    said = "required checks not green — " + "; ".join(bits)
    if gating.failed:
        from . import ci_fix
        from .run_supervisor import production_ledger, views
        if views.red_ci_hold(production_ledger(), loop["repo"], number, head):
            from . import ci_infra       # the base first, whoever takes the red (#3103)
            base = (ci_fix.base_red(loop, head, list(gating.failed))
                    if ci_fix.fixable(loop, author) or ci_infra.classify(
                        loop, head, ci_state, list(gating.failed)) else "")
            said += " — the review is held: " + (
                f"the base: {ci_fix.base_red_why(base, list(gating.failed))}" if base
                else ci_fix.red_hold_step())
    # A required check that never reported is for the operator (a misnamed or dropped
    # workflow, ci.approval_refusal): nothing ends that wait on its own.
    return [(FAILURE if gating.failed or gating.cancelled
             or (gating.missing and _past_start_grace(st, number, head)) else PENDING, said)]


def _held_for_a_ruling(loop: dict, st, number: int, head: str, reviews,
                       latest) -> list[tuple[str, str]]:
    """What holds the head for a person or a ruling: a human-paths hold, an escalation or parked
    cap marker (``_escalation``), and the shadow review. ``reviews`` are the effective reviews
    (``None`` when unreadable) and ``latest`` the head's effective verdict."""
    why: list[tuple[str, str]] = []
    held = st.human_hold(number, head)
    if isinstance(held, dict):
        why.append((FAILURE, f"waiting for a person: {held.get('why') or 'touches human_paths'}"))
    marker = st.breach_get(number)
    # The live verdict count, as the watchdog and explain count it; None when unreadable.
    spent = len(gate.verdicts(reviews, loop)) if isinstance(reviews, list) else None
    if not gate.is_ruled_approval(latest, loop):   # #905: approved on the ACCEPT, no person waits
        why.extend(_escalation(loop, number, head, marker, spent))
    shadow_kind, shadow_held, _note = gate.shadows.shadow_state(loop, number, head, marker=marker)
    if shadow_held:
        why.append((shadow_kind or PENDING, "shadow review: " + shadow_held))
    return why


def _not_approved(loop: dict, st, number: int, head: str, reviews: list, author: str,
                  pr: dict | None = None) -> str:
    """Why a head has no approval yet. A review-only author's PR that has spent its verdict cap
    (#1797) says so: no review is coming until a maintainer grants another round, and how (#2620:
    the re-request only once the reviewer is no longer pending)."""
    from . import bounce
    from .run_supervisor import production_ledger
    if bounce.open_at(loop, number, head, production_ledger()):     # #2795: with the fixer
        return _with_turn(loop, number, head, "fixer", f"not approved at head {head[:7]}: sent "
                          "back to the fixer before its review; the review runs once that turn ends")
    said = f"not approved at head {head[:7]}" + _cap_reached(loop, st, number, head, reviews,
                                                            author, pr, push_first=False)
    return _with_turn(loop, number, head, "reviewer", said)


def _changes_requested(loop: dict, st, pr: dict, head: str, reviews: list) -> str:
    """A change request at the head, with the budget ``explain`` counts (#1245), a review-only
    PR's spent cap (#2622 review, F2) and the fixer's turn answering it (#753). One a ruling
    answers (#3398, #3399) waits for no push, so it names no cap."""
    from . import ruling_rescue
    number = pr.get("number")
    author = str((pr.get("user") or {}).get("login") or "").lower()
    latest = gate.latest_effective_review_at_head(reviews, loop, head) or {}
    return _with_turn(loop, number, head, "fixer",
                      f"changes requested at head {head[:7]} "
                      f"({len(gate.verdicts(reviews, loop))} of "
                      f"{ruled_round.cap(loop, number, head)} verdicts)"
                      + ("" if ruling_rescue.answers(loop, st, number, head, latest) else
                         _cap_reached(loop, st, number, head, reviews, author, pr, push_first=True)))


def _cap_reached(loop: dict, st, number: int, head: str, reviews: list, author: str, pr,
                 push_first: bool) -> str:
    """" — review cap reached; …" for a review-only PR at its spent cap (#1797), with how a
    maintainer grants the next round (#2620: the re-request only once the reviewer is no longer
    pending); "" otherwise. ``push_first``: this head has its verdict, so the author pushes a new
    head before a grant, as ``explain`` says."""
    from . import review_asks
    if not gate.review_cap_hit(loop, st, number, head, len(gate.verdicts(reviews, loop)), author):
        return ""
    hint = review_asks.rerequest_hint(loop, pr)
    return (" — review cap reached; " + ("the author pushes a new head first (this head already "
                                         "has a verdict), then " if push_first else "")
            + f"a maintainer grants another round: `hermes dk review --loop {loop['id']} --pr "
            f"{number} --another-round`" + (f", or {hint}" if hint else ""))


def _with_turn(loop: dict, number: int, head: str, seat: str, said: str) -> str:
    """``said`` with the newest ``seat`` turn at this head, when the ledger has one (#753): a
    review held for a usage window or by a maintainer, queued or failed shows on the PR's merge
    check, not only in ``status``. Words only: the check's state is decided without it, so an
    approved, green head a maintainer holds stays green (the hold pauses the loop's turns, not a
    merge)."""
    from . import pr_hold
    from .run_supervisor import claims, production_ledger, views

    def held():         # a maintainer's hold keeps a queued turn from starting (#477)
        return pr_hold.read(loop, number)[0] if seat in claims.PR_HOLD_SEATS else None
    db = production_ledger()
    note = views.turn_note(db, loop["repo"], number, head, seat, held)
    # A turn a failed claim read ended waits for no one: say how to re-arm it (#2608).
    rearm = views.rearm_note(db, loop["repo"], number, head, seat, loop["id"]) if note else ""
    return f"{said} — {note}" + (f"; {rearm}" if rearm else "") if note else said


def _escalation(loop: dict, number: int, head: str, marker,
                spent: int | None) -> list[tuple[str, str]]:
    """An escalated or parked head waits for its ruling; once it is in, the decision is the
    operator's. With no adjudicator route no ruling ever comes: a person decides (shadow, #1225).
    The reason says which (#1245): a stale "awaiting" after the ruling misled. An upheld shadow
    review the fixer answers waits on no person: the shadow line says so (#1353), or this one
    with ``shadow.escalate`` off (#2269), while that fixer turn has not ended unanswered
    (``_shadow_fix_ended``, #2263).

    A parked cap marker holds the head only while ``gate.breach_holds`` says so (#1468): a
    dismissed verdict or a raised cap ends it, as in the watchdog and ``explain``. ``spent`` is
    the live verdict count, ``None`` when the reviews are unreadable: the marker then still
    holds, since nothing shows it has expired. An operator's escalation stands either way."""
    if gate.shadows.shadow_overruled(loop, marker, head):        # #1004: ACCEPT, approval stands
        return []
    if gate.shadows.shadow_fix_owed(loop, marker, head):   # #1004 part 3: REJECT, the fixer answers
        return _shadow_fix_ended(number, head, loop)
    parked = gate.breach_delivery_status(marker if isinstance(marker, dict) else {}, head) in {
        "awaiting-adjudication", "adjudicating"}
    if not (gate.escalated(marker, head) or parked and (
            spent is None or gate.breach_holds(marker, head, spent,
                                               ruled_round.cap(loop, number, head)))):
        return []
    ruled = explain._ruled(loop, number, head, marker)
    if ruled == "REJECT" and gate.shadows.fixer_takes_upheld(loop, marker, head):
        # #2269: ``shadow.escalate`` off, so no shadow hold: this line is the hold, and the fixer
        # still answers the upheld findings (``queue_shadow_fix`` never reads the setting).
        return _shadow_fix_ended(number, head, loop) or [(FAILURE, (
            f"escalated: {gate.shadows.upheld_fix_line(head[:7], '', '')} (with "
            "`shadow.escalate` off, this ruling's line is the hold)"))]
    if ruled:
        link = explain.ruling_link(loop, number, head, marker)
        link = f"{RULING_LINK}{link}" if link else ""
        owed = ruled_round.standing(loop, number, head) if ruled == "REJECT" else None
        if owed and owed[0] == "fixer":      # #2793: the round is the fixer's, not a person's
            return _ruled_ended(loop, number, head, owed[1]) or [(PENDING, _with_turn(
                loop, number, head, "fixer", ruled_round.line(head, owed[1]["must"]) + link))]
        return [(FAILURE, f"{RULED}{ruled} at head {head[:7]}; "
                          + (ruled_round.SPENT if owed else "") + "a person "
                          "decides (merge, close, or push a new head)" + link)]
    if not (loop.get("adjudicator") or {}).get("route"):
        return [(FAILURE, "escalated, and this loop has no adjudicator route: a person decides")]
    return [(PENDING, _with_turn(loop, number, head, "adjudicator",
                                 "escalated: parked awaiting adjudication"))]


def _ruled_ended(loop: dict, number: int, head: str, ruling: dict) -> list[tuple[str, str]]:
    """A ruled round's fixer turn that ended with no push and that no sweep re-arms
    (``ruled_round.turn_ended``, as the ruling's notice reads it): a person decides, not the
    fixer (#2959 review F7). Nothing while it is queued, running or re-armed, or when the ledger
    cannot be read (the round then still reads as the fixer's, which is never green)."""
    import sqlite3
    from .run_supervisor import RetryableError
    try:
        if not ruled_round.turn_ended(loop, number, ruled_round.key_for(ruling["run"])):
            return []
    except (sqlite3.Error, OSError, RetryableError):
        return []
    return [(FAILURE, f"ruled round: the fixer's ruled-round turn at head {head[:7]} ended with no "
                      "fix pushed, and no watchdog sweep re-arms it: a person decides (retry it, "
                      f"or fix it by hand and push; `hermes dk explain --loop {loop['id']} --pr "
                      f"{number}` names the step)")]


def _shadow_fix_ended(number: int, head: str, loop: dict) -> list[tuple[str, str]]:
    """An upheld shadow review's fixer turn that ended with no push and that no sweep re-arms
    (#2263), read as ``explain`` reads it (``gate.shadows.shadow_fix_turn``, #2262): the fixer no
    longer answers the findings, so a person does. Nothing while it is queued, running, re-armed
    by the sweep, or not in the ledger yet. The ``explain`` it names carries ``--loop``, which
    it needs with more than one loop configured (#2263 review F2)."""
    state, how, _key = gate.shadows.shadow_fix_turn(loop, number, head)
    if not state or how:
        return []
    return [(FAILURE, f"shadow fix: the shadow-fix fixer turn at head {head[:7]} is {state} with "
                      "no fix pushed, and no watchdog sweep re-arms it: a person decides (retry "
                      f"it, or fix it by hand and push; `hermes dk explain --loop {loop['id']} --pr "
                      f"{number}` names the step)")]


def acting(loop: dict, number: int, head: str, reviews: list | None,
           latest) -> list[tuple[str, str]]:
    """What still holds a head approved on the adjudicator's ACCEPT (#905), and how the sweep's
    acting on an ACCEPT at this head stands; ``explain`` reads the same. ``reviews`` is the PR's
    review list and ``latest`` the head's effective verdict (None: unknown). A change request
    GitHub still counts, an uncertain or denied step, or the newest ruling's pending step waiting
    on a check the broker could not make (``ruled_unchecked``, #2751), each with its reason, keeps
    the check red. Once the reviewer approves, the record no longer holds the head, but where the
    sweep acted, every other account's change request GitHub counts does. Any ruling's record may be
    unconfirmed; only the newest's denial stands (#905). These go first, the unlifted request last (#2769)."""
    from .run_supervisor import production_ledger, views
    on_ruling = gate.is_ruled_approval(latest, loop)
    db = production_ledger()
    rows, error = views.ruled_approvals(db, loop["repo"], number, head)
    if latest is not None and not on_ruling and gh.review_state(latest) == "APPROVED":
        return [(FAILURE, f"{gate.reviewer_login(r) or '?'}'s changes-requested review "
                          f"{r.get('id')} still blocks GitHub's merge until it is dismissed")
                for r in gate.blocking_reviews(reviews or [])] if rows or error else []
    lifted = [(FAILURE, line) for line in unlifted(reviews or [])] if on_ruling else []
    if error:
        return [(FAILURE, f"the record of acting on the ACCEPT can't be read ({error[:120]})")] + lifted if on_ruling else []
    found, newest = [], (views.ruling_row(db, loop["repo"], number) or {}).get("run_id")
    for row in rows:
        for step, what in (("approve", "approval"), ("dismiss", "dismissal")):
            state = row.get(step)
            if state in ("uncertain", "posting"):
                found.append((FAILURE, f"the {what} on the adjudicator's ACCEPT is unconfirmed "
                                       f"({row.get('error') or 'being written, or interrupted'}); "
                                       "a later sweep reads GitHub to settle it"))
            elif state == "denied" and row.get("ruling") == newest:
                found.append((FAILURE, f"the {what} on the adjudicator's ACCEPT was not made: "
                                       f"{row.get('error') or 'no reason recorded'}; a person "
                                       "decides"))
    mine = next((row for row in rows if row.get("ruling") == newest), {})
    waits = [(FAILURE, why) for why in ruled_unchecked.waiting_lines(loop, number, head, newest, mine)]
    return found + waits + lifted


def unlifted(reviews: list) -> list[str]:
    """Approved on the adjudicator's ACCEPT ruling (#905), but GitHub still counts a reviewer's
    change request until it is dismissed: the merge stays blocked, and the check (and
    ``explain``) say why. A review with no login is named ``?``, as ``acting`` names it."""
    return [f"approved on the adjudicator's ACCEPT ruling, but {gate.reviewer_login(r) or '?'}'s "
            f"changes-requested review {r.get('id')} still blocks GitHub's merge until it is "
            "dismissed" for r in gate.blocking_reviews(reviews)]


def _depth(by_number: dict, number: int) -> int:
    depth, seen = 0, {number}
    pr = by_number[number]
    while True:
        parent = pr["_parent"]
        if parent is None or parent in seen:
            return depth
        seen.add(parent)
        depth += 1
        pr = by_number[parent]


def build(loop: dict, st, prs: list[dict], reads: dict) -> tuple[list[dict], list[dict]]:
    """``(ready in merge order, excluded)`` from the open PRs and per-number reads.

    ``reads[number]`` is ``{"reviews", "ci", "detail", "files"}`` (``files``: names, or None when
    unreadable). Each ready entry is ``{"number","title","after":[...],"note","grant"}``; each
    excluded one is ``{"number","title","why":[...],"grant"}``. ``grant``: who granted a review
    of an outsider's PR (``review_grant.by_whom``, #2607), or ``""``.
    """
    out, kinds = build_kinds(loop, st, prs, reads)
    listed = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)]
    titles = {p["number"]: str(p.get("title") or "")[:80] for p in listed}
    grants = {p["number"]: review_grant.by_whom(
        loop, st, p["number"], str((p.get("user") or {}).get("login") or "").lower()) for p in listed}
    for entry in out:
        entry["grant"] = grants.get(entry["number"], "")
    excluded = [{"number": n, "title": titles.get(n, ""), "why": [text for _k, text in why],
                 "grant": grants.get(n, "")} for n, why in sorted(kinds.items()) if why]
    return out, excluded


def build_kinds(loop: dict, st, prs: list[dict],
                reads: dict) -> tuple[list[dict], dict[int, list[tuple[str, str]]]]:
    """``(ready in merge order, {number: reasons with their kind})`` for every open PR: ``build``'s
    whole judgement, the stacking and merge-order reasons included, for the merge check (#1163)."""
    open_prs = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)]
    by_branch = {(p.get("head") or {}).get("ref"): p["number"] for p in open_prs
                 if (p.get("head") or {}).get("ref")}
    info: dict[int, dict] = {}
    for pr in open_prs:
        number, read = pr["number"], reads.get(pr["number"]) or {}
        why = assess_kinds(loop, st, pr, read.get("reviews"), read.get("ci"), read.get("detail"))
        base = (pr.get("base") or {}).get("ref")
        parent = by_branch.get(base) if base and base != loop["base"] else None
        if base and base != loop["base"] and parent is None:
            # #1228: its parent merged or closed, and nothing in the loop retargets the child or
            # reopens the parent, so this never clears on its own: a person retargets or closes it.
            why.append((FAILURE, f"stacked on {base}, which is not an open PR branch: base "
                                 "unverified"))
        info[number] = {"number": number, "title": str(pr.get("title") or "")[:80], "why": why,
                        "_parent": parent, "files": read.get("files")}
    # A stacked PR is ready only once its parent is; parents are judged first (shallowest first).
    for number in sorted(info, key=lambda n: (_depth(info, n), n)):
        entry = info[number]
        parent = entry["_parent"]
        if parent is not None and info[parent]["why"]:
            entry["why"].append((PENDING, f"stacked on #{parent}, which is not ready"))
        if entry["files"] is None and not entry["why"]:
            entry["why"].append((PENDING, "changed files unreadable: merge order unknown"))
    ready = sorted((e for e in info.values() if not e["why"]),
                   key=lambda e: (_depth(info, e["number"]), e["number"]))
    out: list[dict] = []
    for entry in ready:
        after = [f"#{entry['_parent']}"] if entry["_parent"] is not None else []
        shared = []
        for earlier in out:
            common = set(entry["files"]) & set(info[earlier["number"]]["files"])
            if common:
                shared.append((earlier["number"], sorted(common)))
        note = "; ".join(
            f"same files as #{n} ({', '.join(f[:3])}{'…' if len(f) > 3 else ''}): merge after it, "
            "then re-check this one" for n, f in shared)
        out.append({"number": entry["number"], "title": entry["title"],
                    "after": after, "note": note})
    return out, {n: e["why"] for n, e in info.items()}


def _reads(loop: dict, prs: list) -> dict:
    """GitHub, once per open PR: its reviews, CI, single-PR read and changed files."""
    reads: dict = {}
    for pr in prs:
        number = pr.get("number") if isinstance(pr, dict) else None
        head = (pr.get("head") or {}).get("sha") or "" if isinstance(pr, dict) else ""
        if not isinstance(number, int) or not head:
            continue
        reads[number] = {**_fixed(loop, number), **_live(loop, number, head)}
    return reads


def _fixed(loop: dict, number: int) -> dict:
    """A PR's reads that its listing entry vouches for: its reviews (a review bumps
    ``updated_at``) and its changed files (fixed by the head)."""
    reviews, _ = gh.reviews_read(loop, number)
    files, _ = gh.pr_files_read(loop, number)
    return {"reviews": reviews,
            "files": ([str(f.get("filename")) for f in files if isinstance(f, dict)]
                      if isinstance(files, list) else None)}


def _live(loop: dict, number: int, head: str) -> dict:
    """A PR's reads that can change under an unchanged listing entry: CI, and the single-PR read
    (mergeability moves with the base). Never reused (review of #3128, F1)."""
    detail, _ = gh.fetch(loop, gh.pr_path(loop, number))
    return {"ci": ci.read(loop, head), "detail": detail}


class SweepReads:
    """One full watchdog sweep's per-PR reads (#3034), shared by the ready-set notice (``sweep``)
    and the merge check's ``refresh``: the second reuses only what its listing vouches for.

    Made by the watchdog for one sweep of one loop and dropped with it; nothing module-wide. Each
    consumer still lists the open PRs itself (the merge check snapshots its store before its own
    listing, and a new head shows there) and still judges every PR afresh: ``build_kinds`` reads
    the loop's own state, which a step between the two changes (a reconciled ruling's link). Only
    a PR's reviews and changed files are reused (:func:`_fixed`), and only when its listing entry
    is the very one they were read for and both answered: a new head, base, draft flag or
    ``updated_at`` (a review bumps it), or a failed read, is read again. That stamp is a whole
    second, so a review in the second of an earlier change would leave the entry as it was: reads
    are kept only for an entry whose ``updated_at`` had settled before they were made
    (``watch_quiet``'s rule), and a stamp missing, unparseable or recent keeps nothing. CI and
    the single-PR read are always read again (:func:`_live`): a check can go red, or the base
    move, with no change to the listing, and the merge check enforces."""

    def __init__(self, loop: dict):
        self.key = (loop.get("id"), loop.get("repo"))
        self._kept: dict[int, tuple[dict, dict]] = {}

    def read(self, loop: dict, prs: list) -> dict:
        """``_reads(loop, prs)``, reusing each PR's reads this sweep already made for it."""
        if (loop.get("id"), loop.get("repo")) != self.key:
            return _reads(loop, prs)                   # another loop's PRs: nothing to reuse
        import copy
        out, todo = {}, []
        for pr in prs:
            kept = self._kept.get(pr.get("number")) if isinstance(pr, dict) else None
            if kept is not None and kept[0] == pr:
                out[pr["number"]] = {**kept[1], **_live(loop, pr["number"],
                                                        (pr.get("head") or {}).get("sha") or "")}
            else:
                todo.append(pr)
        import time
        from .watch_quiet import _settled
        now = time.time()                              # before the reads: settled before them
        fresh = _reads(loop, todo)
        for pr in todo:
            read = fresh.get(pr.get("number")) if isinstance(pr, dict) else None
            if read is not None and _answered(read) and _settled(pr.get("updated_at"), now):
                self._kept[pr["number"]] = (copy.deepcopy(pr), {"reviews": read["reviews"],
                                                                "files": read["files"]})
        return {**out, **fresh}


def _answered(read: dict) -> bool:
    """Whether a PR's reusable reads both answered; a partial set is read again, never reused."""
    return isinstance(read.get("reviews"), list) and read.get("files") is not None


def collect(loop: dict, st, reads: SweepReads | None = None) -> tuple[list[dict], list[dict], str]:
    """Read GitHub once per open PR and build the queue; the last item is a listing error.
    ``reads``: the sweep's shared reads (#3034), else every PR is read here."""
    prs, error = gh.open_prs_read(loop)
    if prs is None:
        return [], [], error or "open PR listing unreadable"
    ready, excluded = build(loop, st, prs, (reads.read if reads else _reads)(loop, prs))
    return ready, excluded, ""


def collect_kinds(loop: dict, st, only: set[int] | None = None, reads: SweepReads | None = None,
                  ) -> tuple[list[dict], dict[int, list[tuple[str, str]]], str]:
    """``(open PRs, {number: reasons with kinds}, listing error)``: ``collect``'s reads and
    judgement, kept per PR for the merge check (#1163 M2b). With ``only``, just those PRs and the
    open PRs they are stacked on are read and judged (#1645): a verdict's refresh of one PR reads
    that PR, not every open one. The listing returned is always the whole one. ``reads``: as in
    ``collect``."""
    prs, error = gh.open_prs_read(loop)
    if prs is None:
        return [], {}, error or "open PR listing unreadable"
    listed = [p for p in prs if isinstance(p, dict) and isinstance(p.get("number"), int)]
    judged = listed
    if only is not None:                       # the parents walked once, not once per PR (#3034)
        selected = _with_parents(loop, listed, only)
        judged = [p for p in listed if p["number"] in selected]
    _ready, kinds = build_kinds(loop, st, judged, (reads.read if reads else _reads)(loop, judged))
    return listed, kinds, ""


def _with_parents(loop: dict, prs: list[dict], numbers: set[int]) -> set[int]:
    """``numbers`` and every open PR they are stacked on, however deep: a stacked PR's reasons
    depend on its parent's (``build_kinds``)."""
    by_number = {p["number"]: p for p in prs}
    by_branch = {(p.get("head") or {}).get("ref"): p["number"] for p in prs
                 if (p.get("head") or {}).get("ref")}
    found: set[int] = set()
    todo = [n for n in numbers if n in by_number]
    while todo:
        number = todo.pop()
        if number in found:
            continue
        found.add(number)
        base = (by_number[number].get("base") or {}).get("ref")
        if base and base != loop["base"] and base in by_branch:
            todo.append(by_branch[base])
    return found


FILE = "ready-set.json"


def _outcome(numbers: list[int], grants: dict | None = None) -> str:
    """The ready-set notice's words; a granted PR names its grant (#2607)."""
    if not numbers:
        return "nothing is ready to merge now"
    grants = grants or {}
    return "ready to merge, in order: " + ", ".join(
        f"#{n} ({grants[n]})" if grants.get(n) else f"#{n}" for n in numbers)


def sweep(loop: dict, st, log=lambda _msg: None, reads: SweepReads | None = None) -> bool:
    """One watchdog pass over the ready set (#654). True when a notice was raised now. ``reads``:
    the sweep's reads, shared with the merge check's refresh (#3034).

    The last set is kept beside ``main-ci.json``. No baseline means no news: the first set is
    recorded silently. A set that becomes empty is a change. Nothing is read from GitHub while the
    feed is unconfigured or does not subscribe to ``ready_set``; an unreadable listing is no news.
    """
    import time

    from . import observer
    if observer.configured(loop) or not observer.subscribes(loop, "ready_set"):
        return False
    ready, _excluded, error = collect(loop, st, reads)
    if error:
        log(f"ready set unreadable: {error}")
        return False
    numbers = [e["number"] for e in ready]
    grants = {e["number"]: e.get("grant") or "" for e in ready}
    path = st.dir / FILE
    with st.locked():
        memory = st.kv_get(path, {})
        previous = memory.get("ready") if isinstance(memory, dict) else None
        st.kv_set(path, {"ready": numbers})
    if not isinstance(previous, list) or previous == numbers:
        return False                                  # first run, or nothing changed
    observer.notify(loop, st, "ready_set", numbers[0] if numbers else 0, "",
                    identity=f"{','.join(map(str, numbers)) or 'none'}#{int(time.time())}",
                    outcome=_outcome(numbers, grants), next_turn="you merge" if numbers else "")
    log(f"ready set changed: {_outcome(numbers, grants)}")
    return True
