"""The watchdog's conflict step: which loop PRs conflict with their base, and the turn for each.

Moved from ``scripts/watchdog.py`` unchanged (#1349). The sweep and the merge-triggered conflict
scan (``conflict_scan``) both call it, so both detect and act the same way.
"""

from __future__ import annotations

import re
import time

from diaktoros import base_merge, config, conflict_person, gate, gh, merge_only, observer, pr_hold
from diaktoros import behind_declined, review_grant, review_only_conflict, ruled_round, safe_push
from diaktoros import watch_mode
from diaktoros import state as state_mod
from diaktoros.util import log

# fix_owed's answer when the PR's reviews could not be read: wait, a later read decides (#1907).
UNREAD = "its reviews could not be read"
# #2743 (review of #2757, F7, F8): nothing decides whether a change request carries to this head.
UNDECIDED = merge_only.UNDECIDED_WHY

# GitHub computes a PR's mergeability lazily: the first read after its base moves usually
# answers null/"unknown" and starts the computation. One short wait, then one re-read.
MERGEABILITY_WAIT_S = 5.0


def mergeability(loop: dict, live, head: str, author: str, granted: bool = False) -> str:
    """``conflict``, ``unknown`` (GitHub has not computed it yet) or ``""`` for a loop PR read
    live at ``head``. A PR that merely fell behind counts as a conflict too, when the host may
    update it: a review-only one with ``review_only_update``, any other with ``update_behind``
    (``base_merge``, #1785); and a ``granted`` one (#2607), which the host never updates, so
    that its author hears it is behind (``_review_only_next``)."""
    if not isinstance(live, dict) or (live.get("head") or {}).get("sha") != head:
        return ""
    update = (True if granted else config.review_only_update(loop)
              if author in config.review_only(loop) else config.update_behind(loop))
    stale = ("dirty", "behind") if update else ("dirty",)
    if live.get("mergeable_state") in stale:
        return "conflict"
    if live.get("mergeable") is None or live.get("mergeable_state") in (None, "unknown"):
        return "unknown"
    return ""


def recheck_unknown(loop: dict, unknown: list[tuple[int, str, str]],
                    conflict_live: dict[int, dict], st=None) -> list[tuple[int, str, str, str]]:
    """Re-read, once and after one shared wait, the PRs whose mergeability was not computed yet:
    otherwise a conflict a merge just caused waits for the next sweep."""
    if not unknown:
        return []
    if not watch_mode.TEST:
        time.sleep(MERGEABILITY_WAIT_S)
    found = []
    for number, head, author in unknown:
        live = gh.pr(loop, number)
        granted = st is not None and review_grant.granted_only(loop, st, number, author)
        if mergeability(loop, live, head, author, granted) == "conflict":
            found.append((number, head, str((live.get("base") or {}).get("sha") or ""), author))
            conflict_live[number] = live
    return found


def act_on_conflicts(loop: dict, st: state_mod.LoopState,
                     conflicts: list[tuple[int, str, str, str]],
                     conflict_live: dict[int, dict]) -> None:
    """Queue a conflict turn and say each conflicted head once (#303). The sweep and the
    merge-triggered conflict scan share it, so both act the same way; the turn key and the
    observer's per-head dedup keep a later pass from doing it twice. A loop PR that is only
    behind is the host's to bring up to date first (``base_merge``, #1785)."""
    conflicts = base_merge.act(loop, st, conflicts, conflict_live)
    resolving = config.unattended_fixer_push_enabled(loop)
    tip = base_tip(loop) if resolving and conflicts else None
    for number, head, _pr_base_sha, author in conflicts:
        # A review-only author's PR (#191) is never the fixer's, a conflict included; nor is a
        # granted one (#2607), which the host never pushes to either.
        granted = review_grant.granted_only(loop, st, number, author)
        review_only = granted or author in config.review_only(loop)
        # The turn is pinned to the base branch's tip, not the PR's ``base.sha``: GitHub leaves
        # that at the base commit of the PR's last update, so a conflict a later merge caused
        # would be merged against a base that never conflicted ("nothing to resolve").
        base_sha = tip or ""
        if resolving and not review_only and not base_sha:
            log(f"#{number} @ {head[:7]} conflict turn not queued: {loop['base']}'s tip "
                "unreadable (GitHub read failed); the next sweep retries")
        person = conflict_person.get(st, number, head) if resolving and not review_only else ""
        owed = ""
        if person:
            # #1154: this head's conflict was already handed to a person until a new push (or,
            # for a whole-file one, a day: #1271), so no turn and no repeated failure notice.
            log(f"#{number} @ {head[:7]} conflict needs a person ({person}): not requeued")
        elif resolving and not review_only and re.fullmatch(r"[0-9a-f]{40}", base_sha):
            owed = _queue_turn(loop, st, number, head, base_sha)
        next_review_only = ""
        if review_only:
            next_review_only = (_granted_next(loop, st, number, head, author, tip, conflict_live)
                                if granted else
                                _review_only_next(loop, st, number, head, author, tip,
                                                  conflict_live))
            if next_review_only is None:
                continue
        # Keyed by head (the observer dedups on it): a new push that still conflicts is a new
        # notice, a sweep that sees the same conflicted head again is not.
        observer.notify(loop, st, "conflict", number, head, identity="conflict",
                        outcome=f"conflicts with {loop['base']} — GitHub cannot merge it as it is",
                        next_turn=(next_review_only if review_only else owed if owed else
                                   f"the fixer will try to merge {loop['base']} into the branch "
                                   "and resolve it (a whole-file conflict or workflow changes "
                                   "come back to you)" if resolving else
                                   f"you: merge {loop['base']} into the branch (unattended fixer "
                                   "pushes are off, so the loop does not resolve it)"))


def _granted_next(loop: dict, st: state_mod.LoopState, number: int, head: str, author: str,
                  tip: str | None, conflict_live: dict[int, dict]) -> str:
    """A behind or conflicting granted PR's next step (#2607): its author's, and only a notice
    (``review_grant.NO_PUSH``). A conflict's cause, files and commands come from a dry merge on
    the host, as for a review-only PR, kept per (head, base tip) as that one is (#504, #3021):
    a sweep that sees the same pair again reads it instead of fetching. Its ``update`` key is
    False: nothing is pushed, whatever ``review_only_update`` says."""
    live = conflict_live.get(number) or {}
    if live.get("mergeable_state") == "behind":
        return (f"{author}: merge {loop['base']} into the branch, or update it on GitHub "
                f"({review_grant.NO_PUSH})")
    try:
        base = tip or base_tip(loop) or ""
        cached = st.review_only_conflict(number, head, base, False) if base else None
        if cached:
            facts = cached[0]
        else:
            facts = review_only_conflict.assess(loop, number, head, live)
            if base and "clean" in facts:            # the dry merge ran: keep it for its tip
                st.review_only_conflict_set(number, head, facts.get("tip") or base, False,
                                            facts, "")
        return review_only_conflict.message(loop, author, facts) + "; " + review_grant.NO_PUSH
    except Exception as exc:
        log(f"#{number} granted PR conflict facts unavailable: {type(exc).__name__}: {exc}")
        return f"{author}: merge {loop['base']} into the branch ({review_grant.NO_PUSH})"


def _review_only_next(loop: dict, st: state_mod.LoopState, number: int, head: str, author: str,
                      tip: str | None, conflict_live: dict[int, dict],
                      merged: list | None = None) -> str | None:
    """A conflicted review-only PR's next step for its notice, or None when there is nothing to
    say: the host merged the base in (``review_only_update``; the head it pushed is appended to
    ``merged``, #3015), or it is only behind."""
    # The cause, the files and the commands (a dry merge on the host, nothing pushed);
    # with review_only_update on, a clean merge is pushed first, once, under a lease.
    tried = ""
    # #2468: a merge pushed under a queued or running turn cancels the review (the head moved
    # before it started) or strands it: wait for it, as update_behind does (base_merge._waits).
    busy = base_merge.in_flight(loop, number) if config.review_only_update(loop) else ""
    if busy and (conflict_live.get(number) or {}).get("mergeable_state") == "behind":
        behind_declined.waiting(loop, st, number, head, lambda: tip or base_tip(loop))  # #2621
        log(f"#{number} @ {head[:7]} behind {loop['base']}, not merged in: {busy}")
        return None
    try:
        # The dry merge, and an attempt that stopped, are kept per (head, base tip): a
        # sweep that sees the same pair again reads them instead of fetching (#504).
        key = (number, head, tip or base_tip(loop) or "", config.review_only_update(loop))
        cached = st.review_only_conflict(*key) if key[2] else None
        if cached:
            facts, tried, attempt = cached
            facts = {"tip": key[2], **facts}         # a pre-#2621 entry: its own pair's tip
        else:
            facts, attempt = review_only_conflict.assess(
                loop, number, head, conflict_live.get(number) or {}), True
            if key[2] and facts.get("tip"):          # kept for the tip it merged (#2621 F6)
                key = (number, head, facts["tip"], key[3])
        if (conflict_live.get(number) or {}).get("mergeable_state") == "behind" \
                and facts["error"]:
            return None               # behind, no dry merge ran: nothing to say
        pushed = ""
        # A stop that is not a fact about the pair (pushes off, a broker refusal, a
        # failed push) keeps the dry merge but is attempted again (shadow on #1151).
        if attempt and not busy:
            pushed, tried = review_only_conflict.update(loop, number, head, facts)
            if not pushed and key[2] and "clean" in facts:   # the dry merge ran
                st.review_only_conflict_set(
                    *key, facts, tried,
                    retry=isinstance(tried, review_only_conflict.Retry))
        if not pushed and behind_declined.workflow_only(facts) and key[2] and key[3] \
                and (conflict_live.get(number) or {}).get("mergeable_state") == "behind":
            behind_declined.notify(loop, st, number, head, key[2],         # #2621, cached too
                                   f"{loop['base']} {safe_push.WORKFLOWS}")
        if pushed:
            merged is not None and merged.append(pushed)
            base_merge.carry_grant(loop, st, number, head, pushed)
            log(f"#{number} @ {head[:7]} merged {loop['base']} in: {pushed[:7]}")
            observer.notify(loop, st, "updated", number, pushed, identity="updated",
                            outcome=f"merged {loop['base']} into #{number} at "
                                    f"{pushed[:7]}; review resumes",
                            next_turn="reviewer: the new head is reviewed as usual")
            return None
        next_review_only = review_only_conflict.message(loop, author, facts, tried)
    except Exception as exc:
        log(f"#{number} review-only conflict facts unavailable: "
            f"{type(exc).__name__}: {exc}")
        next_review_only = (f"{author}: merge {loop['base']} into the branch "
                            "(review-only — no fixer)")
    if (conflict_live.get(number) or {}).get("mergeable_state") == "behind":
        return None                   # behind and the host did not update: no conflict
    return next_review_only


def _effective_reviews(loop: dict, st: state_mod.LoopState, number: int, head: str):
    from diaktoros import transition
    reviews = gh.reviews(loop, number)
    if isinstance(reviews, list):
        return transition.effective_reviews(loop, st, number, head, reviews)
    return reviews


def _ruling_wait(loop: dict, st: state_mod.LoopState, number: int, head: str) -> str:
    """What a held head waits for: the ruling, or (once it has ruled) the operator or the fixer."""
    from diaktoros import ruled_approval, ruled_round
    verdict = ruled_approval.ruled_verdict(loop, st.breach_get(number), number, head)
    if not verdict:
        return f"it waits for the ruling (or merge {loop['base']} into the branch by hand)"
    standing = ruled_round.standing(loop, number, head) if verdict == "REJECT" else None
    if standing and standing[0] == "fixer":
        return f"the ruling was REJECT and the fixer's turn is next; it then merges {loop['base']}"
    return (f"the ruling was {verdict} but it does not release the turn; merging {loop['base']} "
            "into the branch is the operator's")


def _queue_turn(loop: dict, st: state_mod.LoopState, number: int, head: str, base_sha: str) -> str:
    """Queue the resolving fixer turn for a conflicted head (#303 stage 3), or say why it waits.

    One turn per (head, base): the ledger's turn key dedups every later sweep. The worker merges
    and may still hand it to a person (a whole-file conflict, or workflow changes the fixer's token
    cannot push). ``enqueue_isolated``, not ``block_pr_agent``: that one is a gate's and ends the
    process. Returns ``""``, or the notice's next step when the turn waits for the fixer's answer
    (``fix_owed``) or for an adjudication ruling (``ruled_approval.awaits_ruling``, #3966)."""
    owed = fix_owed(loop, st, number, head)
    if owed:
        log(f"#{number} @ {head[:7]} conflict turn not queued: {owed}")
        if owed in (UNREAD, UNDECIDED):   # nothing decided: no fix turn to retry
            return (f"{owed} at {head[:7]}, so {loop['base']} is not merged in yet; a later sweep "
                    "re-reads them, then merges it or waits for the fixer's answer")
        return (f"the fixer answers the changes requested at {head[:7]} first ({owed}); the "
                f"next sweep then merges {loop['base']} into the fixed head. If that fix turn "
                f"failed, `hermes dk retry` re-arms it")
    from diaktoros import ruled_approval
    if ruled_approval.awaits_ruling(loop, st.breach_get(number), number, head,
                                    lambda: _effective_reviews(loop, st, number, head)):
        log(f"#{number} @ {head[:7]} conflict turn not queued: escalated to adjudication")
        return (f"escalated to adjudication at {head[:7]}, so no conflict turn is queued; "
                + _ruling_wait(loop, st, number, head))
    from diaktoros.run_supervisor import CONFLICT_KEY
    try:
        outcome = gate.enqueue_isolated(loop, "fixer", number, head,
                                        turn_key=f"{CONFLICT_KEY}{base_sha}")
        log(f"#{number} @ {head[:7]} conflict with {loop['base']} at {base_sha[:7]}: "
            f"fixer {outcome}")
    except Exception as exc:
        log(f"#{number} @ {head[:7]} conflict turn at {base_sha[:7]} not queued: "
            f"{type(exc).__name__}: {exc}")
    return ""


def fix_owed(loop: dict, st: state_mod.LoopState, number: int, head: str) -> str:
    """Why a conflict turn at this head waits for the fixer (#1907), or ``""`` when it need not.

    It waits while the live latest effective verdict at the head requests changes and the PR is
    not held for a ruling (``gate.breach_holds``): the fixer owes that verdict an answer. Merging
    first moves the head under it, so the fix turn is left answering a stale head and the merged
    head is reviewed as a round with the findings still open. On #1875 a fix turn timed out, the
    merge went first, and its review spent the PR's last round. Reviews that cannot be read wait
    too, until a later sweep reads them, and so does a merge-only head whose carried change
    request could not be read (``merge_only.undecided``, #2743). Approved, unreviewed, or at the
    cap: no wait, as before.
    The sweep asks before queueing the turn, the worker again at its claim and launch (a verdict
    can land after it was queued), and ``safe_push`` once more right before the merge is pushed.
    """
    from diaktoros import transition
    reviews = gh.reviews(loop, number)
    if isinstance(reviews, list):
        reviews = transition.effective_reviews(loop, st, number, head, reviews)
    if not isinstance(reviews, list):
        return UNREAD
    with merge_only.decision():           # the carry and its undecided check read one answer
        latest = gate.latest_effective_review_at_head(reviews, loop, head)
        if latest is None and merge_only.undecided(loop, reviews, head):
            return UNDECIDED
    if latest is None or gh.review_state(latest) != "CHANGES_REQUESTED":
        return ""
    if gate.breach_holds(st.breach_get(number), head, len(gate.verdicts(reviews, loop)),
                         ruled_round.cap(loop, number, head)):
        return ""                         # the adjudicator's or the operator's, not the fixer's
    from diaktoros import ruling_rescue
    if ruling_rescue.answers(loop, st, number, head, latest):
        return ""                         # so too with no marker here (#3398, #3399)
    return "its changes-requested verdict is not answered yet"


def scan_conflicts(loop: dict, st: state_mod.LoopState) -> int:
    """The sweep's conflict step alone, for the scan a merge requests (``conflict_scan``).

    The same PRs as the sweep (reviewed authors, not drafts, on the loop's base, not held), the
    same detection and the same action. Nothing else: stalls and alerts stay the sweep's,
    whose output is the one delivered. Returns how many conflicts it acted on.
    """
    armed = True if watch_mode.TEST else gate.hooks_read(loop)[0]
    if armed is not True:
        log("conflict scan skipped: hooks paused or unreadable")
        return 0
    prs = gh.open_prs(loop)
    if not isinstance(prs, list):
        log("conflict scan skipped: open PRs could not be listed")
        return 0
    conflicts: list[tuple[int, str, str, str]] = []
    conflict_live: dict[int, dict] = {}
    unknown: list[tuple[int, str, str]] = []
    for pr in prs:
        if (listed := review_grant.served_pr(loop, st, pr)) is None:   # #2607: or granted
            continue
        number, head, author = listed
        hold, hold_error = pr_hold.read(loop, number)
        if hold or hold_error:
            continue                          # a held or unreadable hold: the sweep's to judge
        live = gh.pr(loop, number)
        verdict = mergeability(loop, live, head, author,
                               review_grant.granted_only(loop, st, number, author))
        if verdict == "conflict":
            conflicts.append((number, head, str((live.get("base") or {}).get("sha") or ""), author))
            conflict_live[number] = live
        elif verdict == "unknown":
            unknown.append((number, head, author))
    conflicts += recheck_unknown(loop, unknown, conflict_live, st)
    act_on_conflicts(loop, st, conflicts, conflict_live)
    observer.flush(loop, st, wait_s=0 if watch_mode.TEST else observer.digest_wait(loop))
    log(f"conflict scan: {len(conflicts)} conflicted PR(s) acted on")
    return len(conflicts)


def base_tip(loop: dict) -> str | None:
    """The base branch's current commit, or None when it cannot be read.

    A conflict turn merges this, not a PR's ``base.sha`` (the base as of the PR's last update).
    """
    ref = gh.api(loop, f"/repos/{loop['repo']}/git/ref/heads/{gh.ref_path(loop['base'])}",
                 login=loop["read_token"])
    obj = ref.get("object") if isinstance(ref, dict) else None
    sha = obj.get("sha") if isinstance(obj, dict) else None
    if (not isinstance(ref, dict) or ref.get("ref") != f"refs/heads/{loop['base']}"
            or not isinstance(obj, dict) or obj.get("type") != "commit"
            or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha)):
        return None
    return sha.lower()
