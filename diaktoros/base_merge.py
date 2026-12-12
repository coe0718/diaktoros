"""The host merges the base into a loop PR that fell behind, and a clean merge keeps its approval
(#1785, ``update_behind``, off unless set).

GitHub reports a PR ``behind`` when its base requires branches to be up to date and has moved on.
Such a loop PR waited for a person or a fixer turn, and its new head cost a full review round even
when the merge touched nothing the PR changed. With the setting on, the sweep and the conflict scan
hand each behind loop PR (never a review-only author's: that is ``review_only_update``) to ``act``:

* **The merge.** With no turn of the PR queued or in flight, no change request at the head (the
  fixer's to answer, or a ruling's at the cap), no hold for a person or escalation, and no
  adjudicator's ACCEPT still being acted on (its approval or dismissal not yet settled, #2364:
  a merge moves the head out from under both), the host merges the base's tip
  into the head as the fixer seat, with a lease on the head (``safe_push.update_branch``, as for a
  review-only PR). Only a clean merge that brings no workflow change is pushed; one that is not is
  remembered for the (head, base tip) pair and not tried again.
* **The approval carries over.** When the head before was ready to merge but for being behind (the
  reviewer's approval at the head, or the adjudicator's on its ACCEPT ruling, #2364, and nothing
  else ``ready`` names: CI, the shadow, a hold, a change request still to dismiss), and the merge is an exact tree identity (``safe_push.tree_identity``: the base's new
  commits touch no path the PR changed, and the merged tree is the base's with the PR's diff
  applied), the host records the new head as carried from the old one, before it pushes. ``gate``
  then counts that approval at the new head (``carried``), so the reviewer gate queues no review
  there, and ``ready``, the merge check, ``explain`` and the shadow all read the same record. CI
  must still pass at the new head. Anything short of that is reviewed as usual.

The carried approval is read live, from the PR's reviews: once the approval at the old head is
dismissed, or a later verdict lands there, nothing is carried. A carried ruled approval also needs
its ACCEPT to stay the PR's newest ruling at the old head (``gate.ruled_approvals``), so a later
ruling voids it at the new head too, and the watchdog raises no second breach for a spent cap.
GitHub itself moves an approval to the merged head after a clean base merge (a change request
stays), so the adjudicator's approval then reads at the new head while its ruling stays at the old
one; ``ruled_at`` follows the records back to the ruled head by the approval's review id (#2402).
"""
from __future__ import annotations

import contextvars
import time

from . import (behind_declined, broker, ci, config, gate, gh, merge_only, observer, safe_push,
               transition)
from . import review_grant, state as state_mod
from .util import log

FILE = "carried-approvals.json"
TRIED = "behind-updates.json"
KEEP = 200
WHY_MAX = 200        # a kept reason is cut here; behind_declined.said reads one cut (#2621)
# A head carried from a head that was itself carried: followed this deep at most.
CHAIN_MAX = 8
IN_FLIGHT = ("pending", "waiting", "claimed", "launching", "running", "uncertain")
_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar("base_merge_depth", default=0)


def _records(loop: dict) -> dict:
    try:
        st = state_mod.LoopState(loop)
        data = st.kv_get(st.dir / FILE, {})
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def carried(loop: dict, reviews: list, head: str) -> list:
    """The approval the host's base merge carried to ``head``, as a copy at ``head`` marked
    ``carried_from``; ``[]`` when there is none. ``gate`` counts it with the head's own reviews.
    The approval must still be the old head's latest effective verdict, the recorded review (the
    reviewer's, or the adjudicator's on its ACCEPT), on the recorded PR: the carried one is never
    more than the old head's own."""
    depth = _DEPTH.get()
    record = _records(loop).get(head) if head and depth < CHAIN_MAX else None
    if not isinstance(record, dict) or not isinstance(reviews, list):
        return []
    old = str(record.get("from") or "")
    token = _DEPTH.set(depth + 1)
    try:
        latest = gate.latest_effective_review_at_head(reviews, loop, old) if old else None
    finally:
        _DEPTH.reset(token)
    if (latest is None or gh.review_state(latest) != "APPROVED"
            or latest.get("id") != record.get("review")
            or gate._review_pr(latest, loop["repo"]) != record.get("number")):
        return []
    return [{**latest, "commit_id": head, "carried_from": old}]


def carried_at(loop: dict, number: int, head: str, review) -> float | None:
    """When the host's merge made ``head`` and carried ``review`` there (#2291): its record's
    time, when ``review`` is the approval it recorded on this PR, whether as ``carried``'s copy or
    as the review GitHub itself moved to the merged head (#2402). None otherwise: a new approval
    at ``head`` is another review, with its own time."""
    record = _records(loop).get(head) if head else None
    if (not isinstance(record, dict) or not isinstance(review, dict)
            or review.get("id") != record.get("review") or record.get("number") != number
            or gate._review_pr(review, loop["repo"]) != number):
        return None
    at = record.get("at")
    return float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None


def ruled_at(loop: dict, reviews: list, ruling: dict, head: str, approval: dict) -> bool:
    """Whether the ACCEPT ``ruling`` backs the adjudicator's ``approval`` at ``head`` (#905): it
    was ruled at ``head``, or at a head this PR's clean base merges carried that approval from
    (#2402). GitHub moves an approval's ``commit_id`` to the merged head while the ruling stays
    at the old one, so ``carried`` finds nothing at the old head: the records, each naming the
    approval's review id and the head it came from, link the new head back to the ruled one. A
    verdict left at any of those heads after the approval (a change request stays put) voids it,
    as it would have there (#2503 review, F1)."""
    number = gate._review_pr(approval, loop["repo"])
    if ruling.get("verdict") != "ACCEPT" or number is None:
        return False
    start, records = head, _records(loop) if ruling.get("head") != head else {}
    for _ in range(CHAIN_MAX + 1):
        if head != start and _later_verdict(loop, reviews, head, approval):
            return False
        if head == ruling.get("head"):
            return True
        record = records.get(head)
        if (not isinstance(record, dict) or record.get("number") != number
                or record.get("review") != approval.get("id")):
            return False
        head = str(record.get("from") or "")
    return False


def _later_verdict(loop: dict, reviews: list, head: str, approval: dict) -> bool:
    """Whether the reviewer or the adjudicator left a verdict at ``head`` after ``approval``, or
    one whose order can't be told: unknown order never counts as earlier."""
    after = gate._review_when(approval)
    seats = set(loop["reviewers"]) | {config.adjudicator_login(loop).lower()}
    for review in reviews:
        if (not isinstance(review, dict) or review.get("commit_id") != head
                or gate.reviewer_login(review) not in seats
                or gh.review_state(review) in gate.NOT_VERDICTS):
            continue
        when = gate._review_when(review)
        if after is None or when is None or when > after:
            return True
    return False


def said(loop: dict, review) -> str:
    """``explain``'s words for a carried approval, or ''."""
    old = review.get("carried_from") if isinstance(review, dict) else None
    if not old:
        return ""
    return (f" (carried from {str(old)[:7]}: the host merged {loop['base']} in, touching nothing "
            "the PR changed)")


def act(loop: dict, st, conflicts: list, conflict_live: dict) -> list:
    """Bring each behind loop PR in ``conflicts`` up to date (see the module) and return the rest,
    the real conflicts and the review-only PRs, for ``watch_conflicts.act_on_conflicts``."""
    rest = []
    for item in conflicts:
        number, head, _base_sha, author = item
        live = conflict_live.get(number) or {}
        if (live.get("mergeable_state") != "behind" or author in config.review_only(loop)
                or review_grant.granted_only(loop, st, number, author)):   # #2607: never pushed
            rest.append(item)
            continue
        try:
            update(loop, st, number, head, live)
        except Exception as exc:
            log(f"#{number} @ {head[:7]} not brought up to date: {type(exc).__name__}: {exc}")
    return rest


def _waits(loop: dict, st, number: int, head: str, live: dict, reviews) -> str:
    """Why the host does not merge the base into this behind head now, or ''. ``reviews`` are
    the head's effective reviews (None: unreadable)."""
    pr_head = live.get("head") or {}
    if not config.unattended_fixer_push_enabled(loop):
        return "unattended fixer pushes are off"
    if (pr_head.get("repo") or {}).get("full_name") != loop["repo"] or not pr_head.get("ref"):
        return "a fork branch, which the host cannot push"
    busy = in_flight(loop, number)
    if busy:
        return busy
    if isinstance(st.human_hold(number, head), dict):
        return "the head waits for a person"
    if gate.escalated(st.breach_get(number), head):
        return "the head is escalated"
    return _review_waits(loop, number, head, reviews)


def _review_waits(loop: dict, number: int, head: str, reviews) -> str:
    """The part of ``_waits`` the head's reviews decide, or ''. ``update`` asks it twice: at the
    sweep's read and again right before the push (#2288)."""
    if not isinstance(reviews, list):
        return "its reviews could not be read"
    with merge_only.decision():           # the carry and its undecided check read one answer
        latest = gate.latest_effective_review_at_head(reviews, loop, head)
        if latest is None and any(gh.review_state(r) not in gate.NOT_VERDICTS
                                  for r in gate._verdicts_at(reviews, loop, head)):
            # A verdict is here but none is provably the latest (an undated or unfamiliar one):
            # a change request may stand, so the merge waits (review on #2576). None: nothing.
            return "its verdicts at the head cannot be ordered"
        if latest is None and merge_only.undecided(loop, reviews, head):
            # #2743 (review of #2757, F7, F8): a change request carried over a merge-only head
            # may stand here, and nothing decides it; the merge waits for a read that does.
            return merge_only.UNDECIDED_WHY
    if latest is not None and gh.review_state(latest) == "CHANGES_REQUESTED":
        # The fixer answers it, or a ruling does at the cap (#1907): a merge would move the head
        # under either, and the merged head would be reviewed with the findings still open.
        return "changes are requested at the head"
    # #2364: the sweep approves and dismisses at this head; a merge before both settle strands
    # the overruled change request at a head no ruling names any more. Read whichever verdict is
    # now the latest: a write still on the wire holds the head too. At a head the approval was
    # carried to, no change request is left to dismiss: nothing waits.
    from . import ruled_approval
    return ruled_approval.unsettled(loop, number, head, reviews,
                                    ruled=gate.is_ruled_approval(latest, loop))


def in_flight(loop: dict, number: int) -> str:
    """'' when no turn of this PR is queued or in flight, else what is (an unreadable ledger
    is not idle). The review-only update waits on it too (#2468)."""
    from .run_supervisor import production_ledger, views
    path = production_ledger()
    if not path.exists():
        return ""
    con = views.read_only_connect(path)
    if con is None:
        return "the run ledger is unreadable"
    try:
        marks = ",".join("?" * len(IN_FLIGHT))
        row = con.execute(f"SELECT seat, state FROM runs WHERE repo=? AND pr=? AND state IN ({marks}) "
                          "LIMIT 1", (loop["repo"], number, *IN_FLIGHT)).fetchone()
    finally:
        con.close()
    return f"a {row[0]} turn is {row[1]}" if row else ""


class TurnHold:
    """A merge push's hold on its PR (``run_supervisor.merge_hold``, #2468). ``take`` is the
    push's ``before_push``: it holds the PR in the one transaction that finds no turn of it
    queued or in flight, so none is claimed until the push is done; or it stops the push
    (``BrokerDenied``: the next sweep tries again). ``release`` after the push, whatever came
    of it; a hold never released expires on its own."""

    def __init__(self, loop: dict, number: int, head: str):
        self.loop, self.number, self.head, self.token = loop, number, head, ""

    def take(self, *_push) -> None:
        from .run_supervisor import Supervisor, merge_hold, production_ledger
        path = production_ledger()
        # The host's own open, as a gate enqueue or the watchdog's sweep makes it: it creates a
        # missing ledger (one may be created and claimed before the push) or brings one from
        # before an upgrade up to date (``merge_holds``), so the hold serializes with any claim.
        # A worker never does this; every worker is spawned by a host that already has.
        try:
            Supervisor(path)
        except Exception as exc:
            raise broker.BrokerDenied(f"the run ledger could not be opened ({type(exc).__name__}): "
                                      "the merge waits for it") from exc
        self.token, busy = merge_hold.take(path, self.loop["repo"], self.number, self.head,
                                           IN_FLIGHT)
        if busy:
            raise broker.BrokerDenied(f"{busy}: the merge waits for it")

    def confirm(self) -> None:
        """The hold is still this push's and nothing was claimed under it (F3 on #2576)."""
        from .run_supervisor import merge_hold, production_ledger
        why = merge_hold.confirm(production_ledger(), self.loop["repo"], self.number,
                                 self.token, IN_FLIGHT)
        if why:
            raise broker.BrokerDenied(f"{why}: the merge waits for it")

    def release(self) -> None:
        if not self.token:
            return
        from .run_supervisor import merge_hold, production_ledger
        try:
            merge_hold.release(production_ledger(), self.loop["repo"], self.number, self.token)
        except Exception as exc:
            log(f"#{self.number}: merge hold not released ({type(exc).__name__}); it expires "
                f"in {merge_hold.HOLD_S // 60} minutes")
        self.token = ""


def source(loop: dict, st, head: str, live: dict, raw, reviews):
    """``(review, '')``: the approval at ``head`` that may carry over (the reviewer's, or the
    adjudicator's on its ACCEPT), the head being ready to merge but for being behind; else
    ``(None, why not)``. ``raw`` is the PR's review list and ``reviews`` the effective ones."""
    latest = gate.latest_effective_review_at_head(reviews, loop, head) if isinstance(reviews, list) else None
    if latest is None or gh.review_state(latest) != "APPROVED":
        return None, f"{head[:7]} was not approved by the reviewer or on an ACCEPT ruling"
    from . import ready
    left = [text for _kind, text in ready.assess_kinds(loop, st, live, raw, ci.read(loop, head), live)
            if not text.startswith(ready.BEHIND)]
    if left:
        return None, f"{head[:7]} was not ready to merge but for being behind: {left[0]}"
    return latest, ""


def update(loop: dict, st, number: int, head: str, live: dict) -> str:
    """Merge the base into one behind loop PR, carrying its approval when it may; the new head,
    or '' with the reason logged."""
    from . import watch_conflicts
    tip = watch_conflicts.base_tip(loop)
    key = f"{number}:{head}:{tip}"
    tried = st.kv_get(st.dir / TRIED, {})
    tried = tried if isinstance(tried, dict) else {}
    raw = gh.reviews(loop, number) if tip and key not in tried else None
    reviews = transition.effective_reviews(loop, st, number, head, raw) if isinstance(raw, list) else None
    why = (f"{loop['base']}'s tip is unreadable" if not tip else
           f"already tried at {tip[:7]}: {tried[key]}" if key in tried else
           _waits(loop, st, number, head, live, reviews))
    if why:
        if key in tried:                # a declined pair is said once, by the observer (#2621)
            behind_declined.notify(loop, st, number, head, tip, tried[key])
        log(f"#{number} @ {head[:7]} behind {loop['base']}, not merged in: {why}")
        return ""
    approval, no_carry = source(loop, st, head, live, raw, reviews)
    carry: dict = {}
    hold = TurnHold(loop, number, head)

    def record(new_head: str, base: str, identity: str) -> None:
        hold.take()
        # #2288: a change request (or a ruling's write) may land while the merge is built; read
        # the reviews again, so the push never moves the head out from under it.
        again = gh.reviews(loop, number)
        why = _review_waits(loop, number, head, transition.effective_reviews(
            loop, st, number, head, again) if isinstance(again, list) else None)
        if why:
            raise broker.BrokerDenied(f"{why}, read again before the push")
        hold.confirm()
        if approval is not None and not identity:
            _record(st, new_head, {"number": number, "from": head, "review": approval.get("id"),
                                   "base": base, "at": time.time()})
            carry["done"] = True
        else:
            carry["why"] = no_carry or identity

    try:
        done = safe_push.update_branch(loop, repo=loop["repo"], number=number, head=head,
                                       branch=str((live.get("head") or {}).get("ref") or ""),
                                       behind=True, before_push=record)
    except safe_push.NotClean as exc:
        # The merge refused was of the tip the push read, which may have moved since ``tip``:
        # the record and the notice are of that pair (review F6 on #2905).
        at = exc.tip or tip
        _remember(st, tried, f"{number}:{head}:{at}", str(exc))
        behind_declined.notify(loop, st, number, head, at, str(exc))         # #2621
        log(f"#{number} @ {head[:7]} behind {loop['base']}, not merged in: {exc}")
        return ""
    except broker.BrokerDenied as exc:       # a PushFailure too: the next sweep tries again
        log(f"#{number} @ {head[:7]} behind {loop['base']}, merge push stopped: {exc}")
        return ""
    finally:
        hold.release()
    new = done["new_head"]
    carry_grant(loop, st, number, head, new)
    log(f"#{number} @ {head[:7]} merged {loop['base']} in: {new[:7]}"
        + (" (approval carried over)" if carry.get("done") else ""))
    _notify(loop, st, number, head, new, carry)
    return new


def carry_grant(loop: dict, st, number: int, old: str, new: str) -> None:
    """After the host's own base merge moves ``old`` to ``new`` (``update_behind`` here,
    ``review_only_update`` in ``watch_conflicts``): a maintainer's unspent review-cap grant at
    ``old`` holds at ``new`` (#2401). A grant is only given at a head with no verdict
    (``review_asks``), so a verdict there since, an approval included, spent it. The reviews are
    read here, after the push, so a grant made or a verdict landed at any point before is seen
    (#2543 review, F6, F7): a change request stays at ``old``, and GitHub moves an approval at
    ``old`` to ``new``, so a verdict at either head spent it. Written as a locked swap of that
    very grant, so a newer one is never overwritten. Best effort: a lost carry leaves the cap to
    be granted again, as before."""
    try:
        grant = st.review_cap_entry(number).get("grant")
        if not (new and isinstance(grant, dict) and grant.get("head") == old
                and isinstance(grant.get("rounds"), int)):
            return
        reviews = gh.reviews(loop, number)
        if (isinstance(reviews, list)
                and not any(gate.reviewed_at_head(reviews, loop, h) for h in (old, new))
                and st.review_cap_grant(number, new, grant["rounds"], replacing=grant)):
            log(f"#{number} @ {new[:7]} the review-cap grant at {old[:7]} carries over")
    except Exception as exc:
        log(f"#{number} @ {new[:7]} review-cap grant not carried: {type(exc).__name__}")


def _notify(loop: dict, st, number: int, head: str, new: str, carry: dict) -> None:
    base = loop["base"]
    if carry.get("done"):
        outcome = (f"merged {base} into #{number} at {new[:7]}; the approval at {head[:7]} carries "
                   f"over, since the merge touched nothing the PR changed")
        next_turn = "none: the merge check turns green once CI passes at the new head"
    else:
        outcome = (f"merged {base} into #{number} at {new[:7]}; review resumes"
                   + (f" (no approval carried: {carry['why']})" if carry.get("why") else ""))
        next_turn = "reviewer: the new head is reviewed as usual"
    observer.notify(loop, st, "updated", number, new, identity="updated", outcome=outcome,
                    next_turn=next_turn)


def _record(st, new_head: str, entry: dict) -> None:
    """Record a carried approval before the push (#1785): written strictly, so no merge is pushed
    without it. The newest ``KEEP`` are kept."""
    path = st.dir / FILE
    data = st.kv_get(path, {})
    data = data if isinstance(data, dict) else {}
    data[new_head] = entry
    newest = sorted(data.items(), key=lambda item: (item[1] or {}).get("at") or 0)[-KEEP:]
    st.kv_set_strict(path, dict(newest))


def _remember(st, tried: dict, key: str, why: str) -> None:
    """A merge that is not clean, kept for its (head, base tip) pair: not tried again."""
    tried[key] = why[:WHY_MAX]
    st.kv_set(st.dir / TRIED, dict(list(tried.items())[-KEEP:]))
