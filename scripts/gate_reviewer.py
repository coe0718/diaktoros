#!/usr/bin/env python3
"""Reviewer gate — decides whether this event starts a review run.

Route this at the reviewer's profile, on the ``pull_request`` event. It wakes the reviewer
when its turn *starts*:

* ``opened`` / ``ready_for_review`` / ``reopened`` — a new PR needs a first look;
* ``review_requested`` — the fixer asked for one, and only when the request names this
  seat and comes from the fixer side;
* **never** on ``synchronize``. A push is not a turn: the fixer pushes, *then* asks, and
  GitHub clears a review request the moment a verdict lands — so the explicit ask is the
  only signal that means "review me now". Intermediate pushes cost nothing.
* ``closed`` — the review is over (merged or abandoned): reclaim the PR's local disk and
  let it go. No agent runs, no tokens.

stdin : a GitHub webhook payload
stdout: ``[SILENT]`` (eligible runs queue; whole-agent isolation not available)
"""

from __future__ import annotations

import contextvars
import functools
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from diaktoros import ruled_round  # noqa: E402
from diaktoros import (  # noqa: E402
    app_ingress,
    bounce,
    config,
    drain_ack,
    gate,
    gh,
    merge_check,
    observer,
    open_behind,
    review_asks,
    review_grant,
    review_kick,
    state as state_mod,
    transition,
)
from diaktoros.util import log, silence  # noqa: E402

ACTIONS = gate.REVIEW_ACTIONS     # one list, shared with the watchdog's failed-read cover (#1959)


def refreshes_declined_head(decide_fn):
    """Wrap the gate so a decline leaves the merge check posted for the event's head (#1797).

    Whatever way ``decide`` ends the event (``silence``), a ``pull_request`` event at a head the
    merge check has not been decided for gets ``diaktoros/review`` now, naming why the head is not
    ready (a review-only author's push, a kick declined at the cap or by another hold), instead
    of at the next sweep. A head ``merge-check.json`` already holds spends nothing. Never changes
    the gate's answer. A paused App loop's watchdog re-drive, which ``gate.context`` drops, posts
    nothing either (#1297): its exit carries that drop (``app_ingress.held_drop``), so the pause
    flag is not read again (an ``arm`` in between would let the dropped delivery act).
    """
    @functools.wraps(decide_fn)
    def wrapper(payload: dict, *args, **kwargs):
        try:
            return decide_fn(payload, *args, **kwargs)
        except SystemExit as exc:
            if exc.code in (None, 0) and not app_ingress.held_drop(exc):
                refresh_declined(payload)
            raise
    return wrapper


# #2832: the loop whose recovered delivery this gate owes a decision; None once it is set aside.
OWED_TO: contextvars.ContextVar = contextvars.ContextVar("owed_to", default=None)


def concludes_delivery(decide_fn):
    """Wrap the gate so a recovered delivery the host recorded as owed (``review_kick.owe``,
    #2832) is owed no longer once ``decide`` answers it, whatever the answer
    (``review_kick.concluded``). Not when it set the event aside because its ledger cannot be
    read (``set_aside``), nor when it crashed: the watchdog's sweep delivers it again."""
    @functools.wraps(decide_fn)
    def wrapper(payload: dict, *args, **kwargs):
        token = OWED_TO.set(None)
        try:
            result = decide_fn(payload, *args, **kwargs)
        except SystemExit as exc:
            if exc.code in (None, 0):
                conclude(payload)
            raise
        else:
            conclude(payload)
            return result
        finally:
            OWED_TO.reset(token)
    return wrapper


def conclude(payload: dict) -> None:
    """``review_kick.concluded`` for the delivery this event is, when it is one still owed."""
    loop = OWED_TO.get()
    if loop is not None:
        pr = payload.get("pull_request") or {}
        review_kick.concluded(loop, pr.get("number") or payload.get("number"),
                              (pr.get("head") or {}).get("sha") or "",
                              payload.get(review_kick.DELIVERY))


def set_aside() -> None:
    """This event is not decided (an unreadable ledger): its delivery stays owed (#2832)."""
    OWED_TO.set(None)


def refresh_declined(payload: dict) -> None:
    """Best-effort ``merge_check.refresh_new_head`` for the PR and head this event names."""
    try:
        pr = payload.get("pull_request")
        if not isinstance(pr, dict) or payload.get("action") == "closed":
            return
        number = pr.get("number") or payload.get("number")
        head = (pr.get("head") or {}).get("sha") or ""
        # No ``warn``: the gate already named any skipped sibling file when it chose its loop.
        loop = config.loop_for_repo((payload.get("repository") or {}).get("full_name") or "")
        author = ((pr.get("user") or {}).get("login") or "").lower()
        # A PR outside the loop gets no check: don't spend reads on its events. The base is not
        # asked: the sweep judges a stacked child too (ready.py), so its push gets a check now.
        st = state_mod.state_for(loop) if loop else None
        if loop and number and head and review_grant.reviewed(loop, st, number, author):   # #2607
            merge_check.refresh_new_head(loop, st, int(number), head)
    except Exception as exc:  # noqa: BLE001 - the gate's answer is already decided
        log(f"merge check not refreshed for a declined event: {type(exc).__name__}: {exc}")


def loop_worked_on(loop: dict, st, number: int, pr: dict) -> bool:
    """Whether the loop has any stake in this PR: a fixer's, or one its state has an entry for."""
    author = ((pr or {}).get("user") or {}).get("login") or ""
    if author.lower() in config.reviewed_authors(loop):
        return True
    try:                                    # #2607: a granted PR; unreadable, the rest decides
        if review_grant.granted(st, number, author.lower()):
            return True
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        if st.breach_get(number) or st.transition_get(number):
            return True
        key = gate.seat_key(loop, number)
        if any(isinstance(items, dict) and key in items for items in st.queue_all().values()):
            return True
        prefix = f"{loop.get('id') or loop.get('repo') or 'loop'}:{number}:"
        data = json.loads(st.observations.read_text())
        return any(k.startswith(prefix) for k in (data.get("entries") or {}))
    except Exception:  # noqa: BLE001 - unreadable state: unknown, so stay quiet
        return False


def main() -> None:
    payload = json.load(sys.stdin)
    if isinstance(payload, dict) and (isinstance(payload.get("rule"), dict)
                                      or isinstance(payload.get("repository_ruleset"), dict)):
        from diaktoros import protection_event         # #683: the base's protection changed
        protection_event.gate(*gate.context(payload), payload)
    decide(payload)


def breach_at_cap(loop: dict, st, number: int, head: str, rounds: int) -> None:
    """The review cap is spent: park the PR for a ruling; always ends the gate with ``silence``.

    Only a parked outcome is logged as a handover (#1273): a ``stale`` breach (the head moved
    under the breach lock) parked nothing, and the next cap event tries the breach again."""
    outcome = gate.breach(loop, st, number, head, rounds,
                          f"review cap reached — {rounds} verdicts, no approval; another "
                          f"review would loop forever")
    if outcome not in gate.BREACH_PARKED:
        silence(f"cap reached on #{number} — but the breach was {outcome}: nothing parked, "
                "no review queued; the next cap event tries again")
    silence(f"cap reached on #{number} — handed to adjudication")


def review_only_cap(loop: dict, st, number: int, head: str, rounds: int, reviews: list,
                    action: str, sender: str, pr: dict | None = None) -> None:
    """A review-only author's PR (#191) has its own verdict cap (review_only_cap, default `cap`).
    At the cap the gate declines with nothing spent, whoever asks: the author re-requesting their
    own PR is no bypass, so this ends the gate with ``silence``. Only a maintainer's
    --another-round (one verdict, this head) lifts it, or, with review_only_rerequest_grants on
    (#2496), a maintainer's GitHub re-request of a head with no verdict yet, which grants the same
    one verdict once its urgent ``granted`` notice is delivered, and only where one can be sent.
    At the cap the reviewer's pending request (``pr``, the live PR) is removed (#2620): GitHub
    sends nothing for a re-request of a pending reviewer, so without that the button grants none."""
    ro_cap = config.review_only_cap(loop)
    waits = ""
    if rounds >= ro_cap and not gate.reviewed_at_head(reviews, loop, head):
        waits = review_asks.grant_by_rerequest(
            loop, st, number, head, rounds, sender if action == "review_requested" else "")
    if rounds >= ro_cap and not st.review_cap_granted(number, head, rounds):
        if review_asks.clear_pending_request(loop, st, number, head, rounds, pr):
            pr = {**pr, "requested_reviewers": []}
        hint = review_asks.rerequest_hint(loop, pr)
        ask = f", or {hint}" if hint else ""
        if st.review_cap_notice_once(number, head):
            observer.notify(
                loop, st, "held", number, head, identity=f"review-cap:{head}",
                outcome=(f"review cap reached on #{number} ({rounds} verdicts): no further "
                         "review until a maintainer grants another round — merge, close, or "
                         f"`hermes dk review --loop {loop['id']} --pr {number} "
                         f"--another-round`{ask}"),
                next_turn="nothing — waiting for a maintainer")
        why = (review_asks.unannounced(loop) if review_asks.rerequest_grants(loop)
               and action == "review_requested" and sender in config.maintainers(loop) else "")
        silence(f"review cap reached on #{number} ({rounds} verdicts) — no further review "
                "until a maintainer grants another round"
                + (f"; {waits}" if waits else f"; a re-request grants nothing here: {why}" if why
                   else ""))


def on_closed(payload: dict, loop: dict, st, pr: dict) -> None:
    """A ``closed`` event: reclaim the PR's local disk, and notify the close for a PR the loop
    worked on. Always ends the gate with ``silence``."""
    number = gate.number_of(payload, pr)
    # A delayed close can arrive after a reopen, or while GitHub is unavailable. Neither
    # the event snapshot nor cleanup's quiet zero exit code proves anything was removed.
    current = gh.pr(loop, number)
    if (not isinstance(current, dict) or current.get("number") != number
            or current.get("state") != "closed"):
        silence("close event is stale or current PR state is unavailable")
    closing = "merged" if (current.get("merged") or current.get("merged_at")) else "closed"
    if closing == "merged" and (current.get("base") or {}).get("ref") == loop["base"]:
        # The base moved: other loop PRs may conflict now. Checked in a minute, not at the
        # next sweep (conflict_scan); any PR's merge counts, not only the loop's.
        gate.schedule_conflict_scan(loop, st)
    gate.reclaim(loop, number, closing)
    # Cleanup above is unconditional; the notice is only for PRs the loop worked on.
    if not loop_worked_on(loop, st, number, current):
        silence()
    # Reclaim is best-effort and has no success receipt. Report the close, not freed disk.
    observer.notify(loop, st, "closed", number, (current.get("head") or {}).get("sha") or "",
                    identity=closing, outcome=closing, next_turn="nothing — cleanup attempted")
    silence()


def on_edited(payload: dict, loop: dict, st, pr: dict) -> None:
    """An ``edited`` event: start a base retarget's fresh review when one is due. Always ends
    the gate with ``silence``.

    A base edit is only a hint to re-read the live PR. A stacked child now on trunk at the same
    head starts a fresh review situation: the transition's one isolated reviewer turn,
    deduplicated by its turn key against redeliveries and the sweep."""
    number = gate.number_of(payload, pr)
    live = gh.pr(loop, number)
    if (isinstance(live, dict) and live.get("number") == number and
            live.get("state") == "open" and
            (live.get("base") or {}).get("ref") == loop["base"]):
        if transition.record(loop, st, number, (live.get("head") or {}).get("sha"),
                             loop["base"]):
            status, detail = transition.start_fresh_review(loop, st, number, live=live)
            log(f"#{number} retarget: fresh review {status} ({detail})")
            silence(f"base retarget: fresh review {status} — {detail}")
    silence("base edit observed — no reviewer run")


def check_requester(payload: dict, loop: dict, st, pr: dict, sender: str) -> None:
    """A ``review_requested`` event counts only when it names this seat and comes from a fixer,
    the reviewer, a loop maintainer (#375) or a review-only author on their own PR (#191), or on
    their PR under a maintainer's review grant (#2607); otherwise it ends the gate with
    ``silence``."""
    # Only an explicit request for THIS seat counts, and only from the fixer side or a loop
    # maintainer (#375): a request aimed at another reviewer, or from a stranger, is
    # somebody else's business.
    requested = ((payload.get("requested_reviewer") or {}).get("login") or "").lower()
    if requested != loop["reviewer_seat"]:
        silence(f"review requested from {requested or 'nobody'} — not this seat")
    # A review-only author (#191) may ask again for a review of their own PR.
    own = sender == ((pr.get("user") or {}).get("login") or "").lower() and \
        review_grant.review_only(loop, st, gate.number_of(payload, pr), sender)
    if (sender not in set(loop["fixers"]) and sender not in loop["reviewers"]
            and sender not in config.maintainers(loop) and not own):
        silence(f"sender {sender or 'unknown'} is not a fixer, the reviewer or a maintainer "
                "(maintainers)")


def eligible_author(loop: dict, st, number: int, pr: dict, granter: str = "") -> str:
    """The event snapshot's eligibility (not a draft, on the loop's base, by a reviewed author or
    under a maintainer's grant, #2607): returns the author's lowercased login, or ends the gate
    with ``silence``. ``granter``: the maintainer whose request for this seat this is, or ''."""
    if pr.get("draft"):
        silence("draft PR")
    if (pr.get("base") or {}).get("ref") != loop["base"]:
        silence(f"base is not {loop['base']}")
    author = ((pr.get("user") or {}).get("login") or "").lower()
    if granter and review_grant.grant(loop, st, pr, granter):
        log(f"#{number}: {granter} granted a review of {author}'s PR (#2607)")
    if not review_grant.reviewed(loop, st, number, author):
        why = review_grant.refusal(loop, pr, granter) if granter else ""
        silence(f"author {author or 'unknown'} is not a fixer or a review-only author for "
                "this loop, and no maintainer granted a review of this PR"
                + (f" ({why})" if why else ""))
    return author


def live_pr(loop: dict, st, number: int, head: str, pr: dict) -> tuple[dict, str]:
    """``(current, fresh_key)``: the live PR at the event's head, and the base retarget's fresh
    turn key (``""`` when there is no retarget boundary).

    Ends the gate with ``silence`` when the trigger is stale, the live PR is no longer eligible,
    the trigger is from an older stacked base generation, or a retarget's turn can't be named."""
    # Every trigger can arrive after a push or close. Never claim a seat or escalate
    # using the event snapshot if GitHub now points at another head.
    current = gh.pr(loop, number)
    if (not isinstance(current, dict) or current.get("number") != number
            or current.get("state") != "open"
            or (current.get("head") or {}).get("sha") != head):
        silence("review trigger is stale or current PR is unavailable")
    # Eligibility must be judged against current facts, not only the old snapshot.
    if (current.get("draft") or (current.get("base") or {}).get("ref") != loop["base"]
            or not review_grant.reviewed(
                loop, st, number, ((current.get("user") or {}).get("login") or "").lower())):
        silence("current PR is no longer eligible for this review")
    snapshot_base_sha = (pr.get("base") or {}).get("sha")
    # Only a stacked base's generation decides which diff is under review; trunk moving on
    # does not make a direct-trunk review request stale.
    if (snapshot_base_sha and (pr.get("base") or {}).get("ref") != loop["base"]
            and snapshot_base_sha != (current.get("base") or {}).get("sha")):
        silence("review trigger is from an older base generation")
    boundary = transition.record(loop, st, number, head, loop["base"])
    if boundary and transition.baseline_missing(boundary):
        silence(f"base retarget hold: {transition.MISSING_BASELINE}")
    fresh_key = transition.turn_key(boundary) if boundary else ""
    if boundary and not fresh_key:
        silence("base retarget hold: transition time unreadable — cannot name its fresh turn")
    return current, fresh_key


def reviewed_head_keys(loop: dict, number: int, head: str, reviews: list, action: str,
                       sender: str, reconsider: str | None) -> tuple[str, str]:
    """``(reconsider_key, dispute_key)`` for a head that already has a verdict; both ``""`` for
    a head with none. A reviewed head with neither a reconsider (#1334) nor a maintainer's
    request after a dispute (#894) ends the gate with ``silence``."""
    reconsider_key = dispute_key = ""
    if gate.reviewed_at_head(reviews, loop, head) and reconsider is not None:
        # #1334: a maintainer sends a reviewed head back for one fresh review. One per head: the
        # turn key is the same for every reconsider of it, so the ledger keeps only the first.
        from diaktoros.run_supervisor import RECONSIDER_KEY
        reconsider_key = RECONSIDER_KEY
    elif gate.reviewed_at_head(reviews, loop, head):
        # #894: after the fixer disputed the verdict at this head, a maintainer's request asks
        # for one review there, keyed by the dispute so it runs once per dispute. Everything
        # else at a reviewed head is still refused (#401: a dispute itself never re-requests).
        disputed = None
        if action == "review_requested" and sender in config.maintainers(loop):
            from diaktoros import run_supervisor
            latest = gate.latest_effective_review_at_head(reviews, loop, head)
            # The shared rule (#1493): a dispute at this head, newer than the verdict. With no
            # effective verdict to compare, any dispute there counts, as it did before.
            disputed = run_supervisor.views.disputed(
                run_supervisor.production_ledger(), loop["repo"], number, head, latest)
        if disputed is None:
            silence(f"head {head[:7]} already has a reviewer's verdict")
        from diaktoros.run_supervisor import DISPUTE_KEY
        dispute_key = f"{DISPUTE_KEY}{int(disputed)}"
    return reconsider_key, dispute_key


def check_caps(loop: dict, st, number: int, head: str, reviews: list, action: str,
               sender: str, author: str, current: dict, dispute_key: str) -> int:
    """The escalation and verdict-cap holds: returns the verdict rounds so far, or ends the gate
    with ``silence`` (escalated, or at the review-only or the fixer cap)."""
    marker = st.breach_get(number)
    if gate.escalated(marker, head) and not (
            dispute_key and ((marker or {}).get("escalated") or {}).get("by") == "dispute"):
        silence(f"#{number} @ {head[:7]} is escalated to adjudication — no further review here")
    rounds = len(gate.verdicts(reviews, loop))
    # A review-only author's PR (#191) spends no fixer rounds and gets no ruling at a cap: the author
    # answers each verdict by pushing and asking again, up to its own verdict cap (review_only_cap).
    if review_grant.review_only(loop, st, number, author):     # #2607: or granted
        review_only_cap(loop, st, number, head, rounds, reviews, action, sender, current)
    elif rounds >= ruled_round.cap(loop, number, head):     # #2793: +1 after a ruled round
        breach_at_cap(loop, st, number, head, rounds)
    return rounds


@refreshes_declined_head
@concludes_delivery
def decide(payload: dict, reconsider: str | None = None) -> None:
    """The gate itself, on one payload: queue the review, or ``silence`` with the reason.

    ``main`` feeds it the webhook's stdin; the host's review entry point
    (``one_shot_action.review``, #1046) calls it directly inside a gate call, so nothing
    process-wide is touched. ``reconsider`` (#1334) is only ever the host's: a maintainer's
    reason for one fresh review at a head that already has a verdict. No webhook sets it.
    """
    loop, st = gate.context(payload)
    if payload.get(review_kick.DELIVERY):
        OWED_TO.set(loop)               # #2832: decided by any answer but ``set_aside``
    pr = gate.pr_of(payload)
    action = payload.get("action", "")
    if action == "closed":
        on_closed(payload, loop, st, pr)
    if action == "edited":
        on_edited(payload, loop, st, pr)
    if action not in ACTIONS:
        silence(f"action {action!r} is not a review trigger")

    sender = ((payload.get("sender") or {}).get("login") or "").lower()
    if action == "review_requested":
        check_requester(payload, loop, st, pr, sender)
    number = gate.number_of(payload, pr)
    granter = sender if (action == "review_requested"
                         and sender in config.maintainers(loop)) else ""
    author = eligible_author(loop, st, number, pr, granter)
    head = gate.head_of(pr)
    current, fresh_key = live_pr(loop, st, number, head, pr)

    # After a same-head retarget, only host-receipted post-boundary reviews count: a request
    # is neither a receipt nor a second fresh turn. It can only re-drive the transition's own
    # turn (same turn key, so the ledger dedups it against the sweep and the edited hook).
    reviews = transition.effective_reviews(loop, st, number, head, gate.fetch_reviews(loop, number))
    if not isinstance(reviews, list):
        silence("host review receipts unreadable — not guessing which reviews count")
    reconsider_key, dispute_key = reviewed_head_keys(loop, number, head, reviews, action,
                                                     sender, reconsider)
    held = st.human_hold(number, head)
    if isinstance(held, dict):
        # #478: the loop's review of this head ended with its approval left to a person.
        silence(f"head {head[:7]} waits for a person's approval (human_paths: "
                f"{held.get('why') or 'reserved paths'})")
    turn_key = reconsider_key or dispute_key or gate.dismissed_key(reviews, loop, head) or fresh_key
    if st.inflight(f"review:{number}:{head}"):
        silence(f"a review for head {head[:7]} is already out")

    rounds = check_caps(loop, st, number, head, reviews, action, sender, author, current,
                        dispute_key)
    explicit = bool(reconsider_key or dispute_key)
    if not explicit:
        wait_for_bounce(loop, number, head)     # before the record: a deferred event keeps it
    where = head_source(current or pr)                  # this PR's, not the commit's
    on_record = bounce.handed_off(loop, where, head, reviews)
    recovered = payload.get(review_kick.RECOVERED) is True
    own = by_author(loop, sender, author)
    behind = open_behind.hand_off(loop, st, payload, number, head, author, current,
                                  explicit or on_record)
    if behind:
        set_aside()
        silence(behind)
    why = bounced(loop, number, head, author, rounds,
                  held=own and not explicit and authors_handoff(action, recovered, on_record))
    # Decided: only now is the handoff acted on (round 15), so a decision the ledger cut short
    # keeps the record and the seat for the sweep's later delivery.
    if spends(action, recovered, on_record, own):
        bounce.forget_handoff(loop, where, head)    # acted on now: a later event is not it
    if why:
        release_handoff(loop, st, number, action, sender, author)
        silence(why)
    queue_review(loop, st, number, head, turn_key, action, sender, author, rounds,
                 handoff=on_record or not recovered, drain_claim=drain_ack.claim_of(payload))


def bounced(loop: dict, number: int, head: str, author: str, rounds: int, held: bool) -> str:
    """#2795: why a fixer head that is not ready goes back to the fixer instead of to its review
    (``bounce.hold``, which queues its bounce turn), ``""`` when it does not. Only on the fixer's
    handoff of its own PR (``held``: ``authors_handoff``); another fixer's request is not its
    author's handoff. Never when a maintainer asked for this review (their request, a
    reconsider) or the fixer disputed it. Ends the gate with ``silence``, having acted on
    nothing, when the ledger cannot be read: the sweep delivers the request once it can."""
    if not held:
        return ""
    try:
        return bounce.hold(loop, number, head, author, rounds, log=log)
    except bounce.Unreadable as exc:
        set_aside()                             # #2832: the sweep delivers it again
        silence(f"head {head[:7]}: what its bounce depends on could not be read ({exc}); "
                "nothing decided (the sweep delivers it once it reads)")


def wait_for_bounce(loop: dict, number: int, head: str) -> None:
    """#2795: while a bounce turn at ``head`` is queued, paced or running, no request queues its
    review, whoever sent it; the bounce's end hands the head to the review. Nor while the ledger
    cannot be read (round 13): whether one is open is unknown, and the watchdog's sweep
    delivers the request once it reads. Ends the gate with ``silence`` when it waits, before the
    fixer's handoff record is read or spent (round 14): the event is not acted on, so the
    record still proves the request the sweep delivers later."""
    held = bounce.open_at(loop, number, head)
    if held is None:
        set_aside()                             # #2832: the sweep delivers it again
        silence(f"head {head[:7]}: its bounce turns could not be read, so whether it is back "
                "with the fixer is unknown; nothing queued (the sweep delivers it once they read)")
    if held:
        silence(f"head {head[:7]} is back with the fixer before its review (a bounce turn is "
                "open); its end hands the head to the review")


def head_source(pr: dict) -> str:
    """#2795: the repository and branch of ``pr``'s head (``bounce.source``): a fork's branch
    is not the loop repository's of the same name."""
    head = pr.get("head") or {}
    return bounce.source((head.get("repo") or {}).get("full_name") or "", head.get("ref") or "")


def by_author(loop: dict, sender: str, author: str) -> bool:
    """#2795: the event's sender is the PR's author, a fixer: only its events can be its handoff."""
    return sender in set(loop["fixers"]) and sender.lower() == author.lower()


def authors_handoff(action: str, recovered: bool, on_record: bool) -> bool:
    """#2795: whether an event from the PR author is its handoff of the head, the one a bounce
    may hold. Its review request as GitHub sent it is. A request the host recovered
    (``review_kick.RECOVERED``: the sweep's, an unstick's) names the author by stand-in, so it
    is only with the fixer's handoff of the head on record (``bounce.handed_off``); without
    that it may be a maintainer's or another fixer's, reviewed and freeing no seat. An opened,
    reopened or ready PR may still be work in progress (its request comes once it is done), so
    it is not, except an issue fix's ``opened``: its fix was pushed, and its handoff recorded,
    before the PR was opened."""
    if action == "review_requested":
        return on_record or not recovered
    return action == "opened" and on_record


def spends(action: str, recovered: bool, on_record: bool, own: bool) -> bool:
    """#2795: whether this event spends the fixer's handoff record of its head. Only the author's
    own (``own``, ``by_author``): a maintainer's or another fixer's request leaves the record
    to the fixer's. Its request as GitHub sent it, or an ``opened``, does, even while the record
    is pending (``bounce.handing_off``): it may be the in-flight request's own event, beating
    its return. A recovered request spends only a record that proves it; one of another origin,
    recovered while the fixer's request is in flight, leaves that request's record to it."""
    return own and action in ("review_requested", "opened") and (on_record or not recovered)


def release_handoff(loop: dict, st, number: int, action: str, sender: str, author: str) -> None:
    """Free the fixer's seat when this event is the fixer's handoff (see ``queue_review``): the
    PR author's own request, the fixer working it (#2795: another fixer's request on its PR is
    not the author finishing)."""
    handoff = action == "review_requested" and (by_author(loop, sender, author)
                                                or sender in loop["reviewers"])
    if handoff and st.release_if("fixer", gate.seat_key(loop, number)):
        log(f"released fixer seat for {gate.seat_key(loop, number)}")


def queue_review(loop: dict, st, number: int, head: str, turn_key: str, action: str,
                 sender: str, author: str, rounds: int, handoff: bool = True,
                 drain_claim: str = "") -> None:
    """Free the fixer's seat on a handoff, then claim the reviewer seat (or queue for it).
    ``handoff`` False: a recovered request of unknown origin (``recovered_elsewhere``) frees
    no seat. ``drain_claim``: a confirmed drain's claim, acknowledged if the turn is scheduled
    (#1417)."""
    # A request *is* the handoff: the fixer pushes, then asks. That is the only signal that means
    # the fixer is finished with this PR, so it is what frees the fixer's slot. A review must never
    # start against a PR the fixer is still working — and everything else (opened, ready_for_review,
    # reopened) is *not* a handoff, so if the fixer still holds this PR the claim below queues us.
    # A maintainer's request (#375) asks for a review; it is not the fixer finishing, so it never
    # frees the fixer's slot — if the fixer still holds the PR, the claim below queues the review.
    if handoff:
        release_handoff(loop, st, number, action, sender, author)
    gate.drain_seat(loop, "fixer")

    gate.block_pr_agent(
        loop, st, "reviewer", number, head, turn_key=turn_key, drain_claim=drain_claim,
        on_queued=lambda: observer.notify(
            loop, st, "handoff" if action == "review_requested" else "opened", number, head,
            identity=action, actor=sender if action == "review_requested" else author,
            next_turn="reviewer queued", round_no=rounds + 1))


if __name__ == "__main__":
    # Crash, overrun or a silence after a failed read is recorded for the watchdog (#75).
    from diaktoros.gate import failures as gate_failures  # noqa: E402
    gate_failures.run("gate_reviewer", main)
