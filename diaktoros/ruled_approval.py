"""#905: the adjudicator acts on its ACCEPT ruling, so the PR can merge.

An ACCEPT says the reviewer's remaining change request does not block. Left alone it changes
nothing on GitHub: the change request still blocks a base that requires a review, and ``ready``
waits for a person. With ``adjudicator_approves`` on, the host acts on it as the ruling lands
(``ruling_lands``, #2951) and the watchdog sweep again as the backstop, as the
adjudicator's own login (``seats.adjudicator.login``), once all of these hold, re-read live
before **each** write:

* the newest ruling on the PR at its current head is ACCEPT, and it overruled one review: the
  reviewer seat's latest verdict at that head, a change request submitted before the ruling (a
  shadow escalation's ACCEPT leaves an approval standing, so there is nothing to do);
* the required checks are green at that head, for the approval: the dismissal after it doesn't
  wait for them (#2402). The approval was CI's to gate, and the required checks still hold the
  merge, so lifting the overruled request on a red head strands nothing; waiting would hold the
  base merge (``base_merge``) that may be what turns the head green;
* the diff touches no ``human_paths`` path (those approvals are a person's, #478);
* no maintainer hold (#477), and the PR is open, not a draft, by an authorized fixer or a
  review-only author (#2952).

Then it **approves** the head and **dismisses** that one overruled review, both citing the ruling
(a link to its PR comment, or where to read it when it has none). The dismissal follows in the
same sweep once the posted approval reads back from GitHub, so the merge check turns green in
that sweep (#2619); an approval not read back yet leaves it to the next sweep. The loop's readers
count the approval only while an ACCEPT backs it and it is the head's newest verdict
(``gate.ruled_approvals``), so the dismissal never makes the head look unreviewed. A newer
verdict from the reviewer after the approval stops the dismissal for a person. Any other blocking
review (a maintainer's, one at another head) is never dismissed: the merge check names it.

Each write is recorded before it is sent (``ruled_approvals``, a record per ruling) and never
sent again; a later ACCEPT at the same head is acted on afresh, once every earlier ruling's write
there is settled. A lost
response is ``uncertain`` until a later sweep reads GitHub: the approval or dismissal is there
(``posted``) or it is not (``denied``). A refusal (a ``human_paths`` diff, a human hold at the
head, ``st.human_hold``, an identity or PR the broker refuses) is ``denied`` with its reason. A
denied step is never retried for that ruling, so once a human hold is cleared, a person (or a new
ACCEPT) finishes it. ``ready`` and the merge check show an uncertain or denied step with its
reason. A wait
(red or running CI before the approval, a maintainer hold, an unreadable read, including a GitHub
read the broker's check could not make, ``broker.BrokerUnchecked``, #1704, such as an App's token
mint, #2750) writes nothing and is checked again on the next sweep. The broker's is bounded
(``ruled_unchecked``, #2751): the merge check names its reason, and past an hour it is ``denied``.
"""
from __future__ import annotations

import time

from . import broker, ci, config, gate, gh, pr_hold, ruled_unchecked
from .run_supervisor import CI_WAIT_MAX_S, Supervisor, production_ledger, views
from .ruled_wording import cite, named, ruling_tag


def sweep(loop: dict, st, prs: list, log=lambda _msg: None) -> list[int]:
    """Act on each open loop PR's ACCEPT, as above; the PRs whose state moved. Never raises for
    one PR: its failure is logged and the next PR is tried."""
    if not config.adjudicator_approves(loop):
        return []
    db = production_ledger()
    moved = []
    from . import review_grant
    for pr in prs:
        if (listed := review_grant.served_pr(loop, st, pr)) is None:   # #2607: or granted
            continue
        number, head, _author = listed
        ruling = views.ruling_row(db, loop["repo"], number)
        if not ruling:
            continue
        if (ruling["head"], ruling["verdict"]) != (head, "ACCEPT"):
            # Not acted on: the newest ruling is not an ACCEPT at this head. An earlier one's
            # write still on the wire here is read back all the same, since ``base_merge`` waits
            # on it (#2375 review, F9).
            try:
                if _settle_in_flight(loop, db, number, head, log):
                    moved.append(number)
            except Exception as exc:  # noqa: BLE001 - one PR's failure never stops the sweep
                log(f"#{number}: reading back a write on an earlier ACCEPT failed: "
                    f"{type(exc).__name__}: {exc}")
            continue
        try:
            if _act(loop, st, Supervisor(db, create=False), pr, ruling, log):
                moved.append(number)
        except Exception as exc:  # noqa: BLE001 - one PR's failure never stops the sweep
            log(f"#{number}: acting on the ACCEPT failed: {type(exc).__name__}: {exc}")
    if moved:
        from . import merge_check
        for number in moved:
            merge_check.refresh_quietly(loop, number)
    return moved


def overruled(reviews: list, loop: dict, head: str, ruled_at: float,
              saw: frozenset[int] | None = None) -> dict | None:
    """The one review an ACCEPT at ``head`` overruled: the reviewer seat's latest effective
    verdict there, a change request submitted before the ruling. GitHub dates a review to the
    second, so one dated within the ruling's own second may have come after it. With no reviewer
    verdict at ``head`` (the head moved after an earlier ruling, #2402), it is the reviewer's
    standing change request from an earlier head, the one GitHub still counts, if the ruling's
    prompt showed it (``saw``, recorded at its launch; None: nothing was). None when there is
    none, or when it can't be told (an unproved order): then nothing is dismissed."""
    mine = [r for r in reviews if isinstance(r, dict) and gate.is_reviewer(r, loop)]
    latest = gate.latest_effective_review_at_head(mine, loop, head)
    if latest is None:
        # A reviewer review at ``head`` that reads as no verdict (undatable, unfamiliar) is an
        # unknown verdict, not none: nothing from an earlier head is overruled over it. What the
        # gate counts as no verdict at all (``gate.NOT_VERDICTS``: a comment, a dismissal, a
        # pending review) is none here too.
        if any(r.get("commit_id") == head and gh.review_state(r) not in gate.NOT_VERDICTS
               for r in mine):
            return None
        standing = [r for r in gate.blocking_reviews(mine) if r.get("commit_id") != head]
        latest = standing[0] if len(standing) == 1 and saw and standing[0].get("id") in saw else None
    if latest is None or gh.review_state(latest) != "CHANGES_REQUESTED":
        return None
    when = gate._review_when(latest)
    return latest if when is not None and when[0].timestamp() + 1 <= float(ruled_at) else None


def _saw(ruling: dict) -> frozenset[int] | None:
    """The reviewer reviews this ruling's prompt showed, as its launch recorded them (#2402)."""
    return views.ruling_saw(production_ledger(), str(ruling.get("run_id") or ""))


def _act(loop: dict, st, sup, pr: dict, ruling: dict, log, reviews=None) -> bool:
    """Approve, then dismiss, for one PR whose newest ruling at its head is ACCEPT, as this
    ruling's record says; an earlier ruling's record there is only settled (its write in flight
    stops this ruling's claim, ``ruled_approval_step(claim=True)``). ``reviews``: read already."""
    repo, number, head, run = loop["repo"], int(pr["number"]), ruling["head"], ruling["run_id"]
    reviews = gh.reviews(loop, number) if reviews is None else reviews
    if not isinstance(reviews, list):
        return False
    rows = sup.ruled_approvals(repo, number, head)
    settled = [_reconcile(loop, sup, r, reviews, number, log) for r in rows]   # every one
    if any(settled):
        return True                                    # an uncertain step, settled from GitHub
    row = next((r for r in rows if r["ruling"] == run), {})
    if row.get("dismiss", "pending") != "pending" or row.get("approve") in ("denied", "uncertain", "posting"):
        return False                                   # done, left for a person, or being written
    step = "approve" if row.get("approve", "pending") == "pending" else "dismiss"
    wait, deny = _wait_or_deny(loop, st, number, head, checks=step == "approve")
    if wait or not _still_ruled(loop, number, ruling):
        return False                                   # a newer ruling since: the next sweep sees it
    if deny:
        return sup.ruled_approval_step(repo, number, head, run, step, "denied", error=deny[:200])
    branch = str((pr.get("head") or {}).get("ref") or "")
    latest = gate.latest_effective_review_at_head(reviews, loop, head)
    if step == "approve":
        found = overruled(reviews, loop, head, ruling["created"], _saw(ruling))
        if found is None:
            return False                               # no change request it overruled
        if gate.is_ruled_approval(latest, loop):       # approved already, by hand
            return sup.ruled_approval_step(repo, number, head, run, "approve", "none",
                                           overruled=found["id"])
        if not _approve(loop, sup, ruling, number, branch, found["id"], log):
            return False
        try:                                           # the same sweep (#2619), best effort:
            _dismiss_now(loop, st, sup, pr, ruling, log)
        except Exception as exc:  # noqa: BLE001 - the approval moved: its refresh stands
            log(f"#{number}: the same-sweep dismissal failed: {type(exc).__name__}: {exc}")
        return True
    if not gate.is_ruled_approval(latest, loop):
        if latest is None:
            return False                               # the approval not readable yet: wait
        if gh.review_state(latest) == "APPROVED":      # the reviewer approved: its own block
            return sup.ruled_approval_step(repo, number, head, run, "dismiss", "none")   # is lifted
        return sup.ruled_approval_step(
            repo, number, head, run, "dismiss", "denied",
            error=f"a newer verdict at the head ({named(latest)}) supersedes the approval")
    return _dismiss(loop, sup, ruling, reviews, number, branch, row.get("overruled"), log)


def _dismiss_now(loop: dict, st, sup, pr: dict, ruling: dict, log) -> None:
    """Right after a posted approval, the dismissal in the same sweep (#2619), by every check ``_act``
    takes for it, once the approval reads back; else (or on an error) the next sweep takes it."""
    number, run = int(pr["number"]), ruling["run_id"]
    row = next((r for r in sup.ruled_approvals(loop["repo"], number, ruling["head"])
                if r["ruling"] == run), {})
    if row.get("approve") != "posted" or (landed := row.get("review_id")) is None:
        return
    reviews = gh.reviews(loop, number)
    if isinstance(reviews, list) and any(isinstance(r, dict) and r.get("id") == landed
                                         for r in reviews):
        _act(loop, st, sup, pr, ruling, log, reviews)


def awaits_ruling(loop: dict, marker, number: int, head: str, read_reviews) -> bool:
    """Whether ``head`` is escalated and still waits for its ruling (#3951). The marker stays
    ``adjudicating`` once the ruling lands, so ``gate.escalated`` alone can't tell. It waits no
    more only when an ACCEPT answers this escalation and the head is approved:

    * the ACCEPT is the PR's newest ruling, at this head and on the marker's own round: a head
      escalated again after it (``breach_reopen``) waits for the next round's;
    * it is the ruling ``ready`` and ``explain`` read (``explain._ruled``), so an ACCEPT of an
      older shadow review doesn't answer a newer dissent;
    * the head's latest effective verdict is an approval: the adjudicator's on that ACCEPT, or the
      reviewer's own. With ``adjudicator_approves`` off nothing posts the former.

    A ruling that can't be read is none. ``read_reviews`` gives the PR's effective reviews (not a
    list: unreadable, so it waits), and is called only once the ACCEPT is found."""
    if not gate.escalated(marker, head):
        return False
    if marker.get("status") != "adjudicating":
        return True                            # its ruling has not started
    ruling = views.ruling_row(production_ledger(), loop["repo"], number) or {}
    if (ruling.get("head"), ruling.get("verdict"), ruling.get("turn_key")) != (
            head, "ACCEPT", f"breach:{marker.get('rounds')}"):
        return True
    from . import explain
    if explain._ruled(loop, number, head, marker) != "ACCEPT":
        return True
    reviews = read_reviews()
    if not isinstance(reviews, list):
        return True
    latest = gate.latest_effective_review_at_head(reviews, loop, head)
    return latest is None or gh.review_state(latest) != "APPROVED"


def ruled_verdict(loop: dict, marker, number: int, head: str) -> str:
    """The verdict already ruled on this head's escalation (its own round, as ``awaits_ruling``
    reads it), or ``""`` when it has none yet or the ruling can't be read."""
    if not isinstance(marker, dict) or marker.get("status") != "adjudicating":
        return ""
    ruling = views.ruling_row(production_ledger(), loop["repo"], number) or {}
    if (ruling.get("head"), ruling.get("turn_key")) != (head, f"breach:{marker.get('rounds')}"):
        return ""
    return str(ruling.get("verdict") or "")


def unsettled(loop: dict, number: int, head: str, reviews: list, *, ruled: bool = True) -> str:
    """Why acting on an ACCEPT at ``head`` is not finished, or '' (#2364). ``base_merge`` waits on
    it: a merge moves the head, and the sweep acts only on a ruling at the current head.

    * Any ruling's write that may be on the wire at this head (``posting``, ``uncertain``) holds
      it, whichever verdict is now the head's latest: once the head moves, nothing reconciles it.
    * Then the newest ruling decides, as ``_act`` does, when it is an ACCEPT at this head: a step
      ``_act`` will still take waits (the approval while pending, then the dismissal while
      pending, unless the approval was denied); no record yet is not settled while a change
      request is still there to dismiss (``overruled``: the sweep has not acted, or an approval
      was posted by hand), and is nothing owed when there is none. An older ruling's pending step
      is never acted on again, so it waits on nothing.
    * No record here and no adjudicator's approval as the head's verdict (``ruled`` false):
      nothing to act on, unless an ACCEPT here overruled the reviewer's standing request from an
      earlier head that it saw (#2402): its approval is still owed. A record or ruling that can't
      be read is not settled.
    * With ``adjudicator_approves`` off, the sweep acts on nothing and reads nothing back, so no
      wait could end: ''."""
    if not config.adjudicator_approves(loop):
        return ""
    db = production_ledger()
    rows, error = views.ruled_approvals(db, loop["repo"], number, head)
    if error:
        return f"the record of acting on the adjudicator's ACCEPT can't be read ({error[:120]})"
    for row in rows:
        for step in ("approve", "dismiss"):
            if (state := row.get(step) or "pending") in ("posting", "uncertain"):
                return f"the adjudicator's ACCEPT is still being acted on ({step}: {state})"
    ruling = views.ruling_row(db, loop["repo"], number) or {}
    if not rows and not ruled:
        return _owed_at_a_moved_head(loop, db, ruling, reviews, head)
    newest = ruling.get("run_id")
    if not newest:
        return "the adjudicator's ruling can't be read"
    if (ruling.get("head"), ruling.get("verdict")) != (head, "ACCEPT"):
        return ""                              # superseded: its pending steps are never acted on
    mine = next((row for row in rows if row.get("ruling") == newest), None)
    if mine is None:
        found = overruled(reviews, loop, head, ruling.get("created") or 0,
                          views.ruling_saw(db, newest))
        if found is None:
            return ""                          # no change request to dismiss: nothing to act on
        if found.get("commit_id") != head:     # an earlier head's request: its wait is bounded
            return _owed_at_a_moved_head(loop, db, ruling, reviews, head)
        return "the adjudicator's ACCEPT has not been acted on yet"
    # Only what ``_act`` still takes: the approval, then the dismissal, while the dismissal is
    # pending and the approval was not denied (a denied approval leaves its dismissal pending for
    # good: left for a person, #2375 review F10). Posting/uncertain steps are the scan above.
    approve, dismiss = mine.get("approve") or "pending", mine.get("dismiss") or "pending"
    if dismiss == "pending" and approve != "denied":
        step, state = ("approve", approve) if approve == "pending" else ("dismiss", dismiss)
        return f"the adjudicator's ACCEPT is still being acted on ({step}: {state})"
    return ""


def _owed_at_a_moved_head(loop: dict, db, ruling: dict, reviews: list, head: str) -> str:
    """``unsettled`` when the newest ruling has no record yet (#2402), whatever older rulings'
    records at this head say (#2544 review, round 5, F6): an ACCEPT here that overruled the
    reviewer's standing request from an earlier head still owes its approval, and a merge now
    would strand that request again. With nothing it can overrule (no record, not
    seen), nothing waits; nor while a required check is red or cancelled here, since the approval
    waits for green and the merge may be what turns it green (#2544 review, F6); nor past
    ``CI_WAIT_MAX_S`` since the ruling, so a required check that never reports or never finishes
    can't hold it for good. The merged head then goes for a ruling again, and that ACCEPT
    dismisses the request it sees."""
    if (ruling.get("head"), ruling.get("verdict")) != (head, "ACCEPT") or overruled(
            reviews, loop, head, ruling.get("created") or 0,
            views.ruling_saw(db, str(ruling.get("run_id") or ""))) is None:
        return ""
    gating = ci.gating(ci.read(loop, head), config.required_checks(loop))
    if gating is not None and (gating.failed or gating.cancelled):
        return ""
    if time.time() - float(ruling.get("created") or 0) >= CI_WAIT_MAX_S:
        return ""
    return "the adjudicator's ACCEPT has not been acted on yet"


POSTING_STALE_S = 300   # a write is answered in well under this: a posting step older is cut off


def _settle_in_flight(loop: dict, db, number: int, head: str, log) -> bool:
    """Read back the writes at ``head`` that may still be on the wire (``posting``, ``uncertain``)
    when no ACCEPT there is acted on: whether any moved. Only ``_reconcile``, never a new write: a
    superseded ruling's pending steps are left as they are, since nothing acts on them again."""
    rows, error = views.ruled_approvals(db, loop["repo"], number, head)
    rows = [row for row in rows if any(row.get(step) in ("posting", "uncertain")
                                       for step in ("approve", "dismiss"))]
    if error or not rows:
        return False
    reviews = gh.reviews(loop, number)
    if not isinstance(reviews, list):
        return False
    sup = Supervisor(db, create=False)
    return any([_reconcile(loop, sup, row, reviews, number, log) for row in rows])


def _reconcile(loop: dict, sup, row: dict, reviews: list, number: int, log) -> bool:
    """Settle an ``uncertain`` step of one ruling's record from what GitHub now shows, never by
    writing again: the adjudicator's approval at the head naming that ruling is there, or the
    overruled review is dismissed. A step
    left ``posting`` past ``POSTING_STALE_S`` (the process stopped after claiming the write) is
    uncertain too: its write may or may not have landed."""
    repo, head, run = loop["repo"], row["head"], row["ruling"]
    for step in ("approve", "dismiss"):
        if row.get(step) == "posting" and time.time() - float(row.get("updated") or 0) > \
                POSTING_STALE_S and sup.ruled_approval_step(
                    repo, number, head, run, step, "uncertain",
                    error="interrupted after the write was claimed; outcome unknown"):
            row = {**row, step: "uncertain"}
    if row.get("approve") == "uncertain":
        found = _landed(loop, reviews, head, run)
        state = "posted" if found else "denied"
        sup.ruled_approval_step(repo, number, head, run, "approve", state,
                                review_id=found[0]["id"] if found else None)
    elif row.get("dismiss") == "uncertain":
        target = next((r for r in reviews if isinstance(r, dict)
                       and r.get("id") == row.get("overruled")), None)
        state = "posted" if target and gh.review_state(target) == "DISMISSED" else "denied"
        sup.ruled_approval_step(repo, number, head, run, "dismiss", state)
    else:
        return False
    log(f"#{number} @ {head[:7]}: an uncertain write on the ACCEPT read back as {state}")
    return True


def _landed(loop: dict, reviews: list, head: str, run: str) -> list:
    """The adjudicator's approval at ``head`` that names ruling ``run`` in its text: only that
    write's own review, never one an earlier ruling at the head posted."""
    login = config.adjudicator_login(loop).lower()
    return [r for r in reviews if isinstance(r, dict) and gate.reviewer_login(r) == login
            and r.get("commit_id") == head and gh.review_state(r) == "APPROVED"
            and ruling_tag(run) in str(r.get("body") or "")]


def _wait_or_deny(loop: dict, st, number: int, head: str, checks: bool = True) -> tuple[str, str]:
    """``(wait, deny)``: why the next write waits for a later sweep, or why it is a person's.
    ``checks``: whether it waits for green required checks (the approval does, the dismissal
    doesn't, #2402)."""
    if checks:
        gating = ci.gating(ci.read(loop, head), config.required_checks(loop))
        if gating is None or not gating.green:
            return "the required checks are not green yet", ""
    held = st.human_hold(number, head)
    if isinstance(held, dict):
        return "", f"waiting for a person: {held.get('why') or 'touches human_paths'}"
    refusal, reserved = broker.human_paths_check(loop, number)
    if refusal or reserved:
        return refusal, (f"its approval is a person's (human_paths): {reserved}" if reserved else "")
    hold, error = pr_hold.read(loop, number)
    if error:
        return f"the maintainer hold could not be read: {error[:120]}", ""
    if hold:
        return "a maintainer holds the PR", ""
    return "", ""


def _still_ruled(loop: dict, number: int, ruling: dict) -> bool:
    """Whether ``ruling`` is still the PR's newest, read again right before a write: an
    adjudication that lands while this sweep reads GitHub supersedes it, and nothing is written."""
    now = views.ruling_row(production_ledger(), loop["repo"], number) or {}
    return now.get("run_id") == ruling.get("run_id") and now.get("verdict") == "ACCEPT"


def _still_current(loop: dict, number: int, ruling: dict, step: str, target) -> bool:
    """Right before a write, read the reviews again: the write goes ahead only if they still call
    for this exact write. A verdict the reviewer posts while the sweep reads CI, paths or holds
    supersedes the snapshot it began with, and nothing is written. The ruling is checked after
    this, in the ledger transaction that claims the write (``ruled_approval_step(claim=True)``)."""
    reviews, head = gh.reviews(loop, number), ruling["head"]
    if not isinstance(reviews, list):
        return False
    if step == "approve":
        found = overruled(reviews, loop, head, ruling["created"], _saw(ruling))
        return found is not None and found.get("id") == target
    latest = gate.latest_effective_review_at_head(reviews, loop, head)
    review = next((r for r in reviews if isinstance(r, dict) and r.get("id") == target), None)
    return (gate.is_ruled_approval(latest, loop) and review is not None
            and gh.review_state(review) == "CHANGES_REQUESTED")


def _approve(loop: dict, sup, ruling: dict, number: int, branch: str, target: int, log) -> bool:
    """The approval step, with the review it overrules recorded first."""
    repo, head, run = loop["repo"], ruling["head"], ruling["run_id"]
    try:
        login = ruled_unchecked.adjudicator_or_wait(loop, number=number, head=head, branch=branch, run=run,
                                          step="approve", log=log)
    except broker.BrokerDenied as exc:
        sup.ruled_approval_step(repo, number, head, run, "approve", "denied", error=str(exc)[:200])
        log(f"#{number} @ {head[:7]}: not approved on the ACCEPT: {exc}")
        return True
    if login is None:                                    # a failed read, not a refusal: wait
        return False
    if not _still_current(loop, number, ruling, "approve", target) or not sup.ruled_approval_step(
            repo, number, head, run, "approve", "posting", overruled=target, claim=True):
        return False
    text = (f"Approved on the adjudicator's ACCEPT ruling at `{head[:7]}` ({ruling_tag(run)}, "
            f"{cite(loop, number, ruling)}): the ruling found the remaining change request "
            "does not block. The reviewer did not re-review this head; this is the "
            "adjudicator's decision.")
    try:
        review_id = broker.approve_on_ruling(loop, repo=repo, number=number, head=head,
                                             branch=branch, login=login, text=text)
    except Exception as exc:  # noqa: BLE001 - the POST may have landed: never replayed
        sup.ruled_approval_step(repo, number, head, run, "approve", "uncertain",
                                error=f"POST outcome unknown: {type(exc).__name__}: {exc}"[:200])
        log(f"#{number} @ {head[:7]}: the approval on the ACCEPT is uncertain: {exc}")
        return True
    sup.ruled_approval_step(repo, number, head, run, "approve", "posted", review_id=review_id)
    log(f"#{number} @ {head[:7]}: approved on the adjudicator's ACCEPT (review {review_id})")
    return True


def _dismiss(loop: dict, sup, ruling: dict, reviews: list, number: int, branch: str,
             target, log) -> bool:
    """The dismissal step: the one review the ruling overruled, never another."""
    repo, head, run = loop["repo"], ruling["head"], ruling["run_id"]
    review = next((r for r in reviews if isinstance(r, dict) and r.get("id") == target), None)
    if review is None or gh.review_state(review) != "CHANGES_REQUESTED":
        return sup.ruled_approval_step(repo, number, head, run, "dismiss", "none")
    try:
        login = ruled_unchecked.adjudicator_or_wait(loop, number=number, head=head, branch=branch, run=run,
                                          step="dismiss", log=log)
    except broker.BrokerDenied as exc:
        return sup.ruled_approval_step(repo, number, head, run, "dismiss", "denied",
                                       error=str(exc)[:200])
    if login is None:                                    # a failed read, not a refusal: wait
        return False
    if not _still_current(loop, number, ruling, "dismiss", target) or not sup.ruled_approval_step(
            repo, number, head, run, "dismiss", "posting", claim=True):
        return False
    message = (f"Dismissed on the adjudicator's ACCEPT ruling at {head[:7]}, which overruled "
               f"this change request: {cite(loop, number, ruling)}")
    try:
        broker.dismiss_on_ruling(loop, repo=repo, number=number, head=head, branch=branch,
                                 login=login, review_id=target, message=message)
    except Exception as exc:  # noqa: BLE001 - the PUT may have landed: never replayed
        sup.ruled_approval_step(repo, number, head, run, "dismiss", "uncertain",
                                error=f"dismissal outcome unknown: {type(exc).__name__}: {exc}"[:200])
        log(f"#{number} @ {head[:7]}: the dismissal on the ACCEPT is uncertain: {exc}")
        return True
    sup.ruled_approval_step(repo, number, head, run, "dismiss", "posted")
    others = [r for r in gate.blocking_reviews(reviews) if r.get("id") != target]
    log(f"#{number} @ {head[:7]}: dismissed review {target} on the ACCEPT; "
        + (f"{named(others[0])} still blocks, for a person" if others else
           "nothing else blocks the merge"))
    return True
