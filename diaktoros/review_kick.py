"""Start a review that GitHub will not announce (#532).

A fixer's review request is what wakes the reviewer gate: GitHub sends ``review_requested``.
But GitHub sends nothing when the reviewer is *already* requested, which is the case whenever the
fixer pushes before the reviewer's first verdict (a CI-fix or conflict turn): that request is
still pending, so asking again changes nothing and no review ever starts.

The host then delivers the event itself: the same signed ``review_requested`` payload, through
the reviewer's own route and gate, so every eligibility rule, cap and dedup is the gate's as for
a real delivery. The watchdog's drain sends the same event for a queued review.
"""
from __future__ import annotations

import json
import time

from . import config, routes


# Marks a request the host recovered (#2795): its sender is the PR author by stand-in, not
# proof that the author handed the head over, so the gate never sends it back to the fixer.
RECOVERED = "diaktoros_recovered"
# A recovered delivery's token (#2832): the gate concludes, in ``OWED``, only the delivery it got.
DELIVERY = "diaktoros_delivery"


def review_requested(loop: dict, pr: dict, head: str, sender: str,
                     recovered: bool | str = False) -> dict:
    """The ``pull_request`` / ``review_requested`` payload for ``pr`` at ``head``; ``recovered``
    marks a pending request whose real sender the host does not know (``RECOVERED``), and when
    it is a string, is that delivery's ``owe`` token (``DELIVERY``)."""
    number = pr.get("number")
    short = {"number": number, "draft": False,
             "base": {"ref": (pr.get("base") or {}).get("ref") or loop["base"]},
             "user": {"login": ((pr.get("user") or {}).get("login") or "")},
             "head": {"sha": head, "ref": (pr.get("head") or {}).get("ref")},
             "title": pr.get("title", ""), "html_url": pr.get("html_url", "")}
    event = {"repository": {"full_name": loop["repo"]}, "action": "review_requested",
             "requested_reviewer": {"login": loop["reviewer_seat"]},
             "sender": {"login": sender}, "number": number, "pull_request": short}
    if recovered:
        event[RECOVERED] = True
    if isinstance(recovered, str):
        event[DELIVERY] = recovered
    return event


def already_requested(loop: dict, pr: object) -> bool:
    """Whether the reviewer seat is a pending requested reviewer on ``pr`` (so a request again
    makes GitHub send no event)."""
    if not isinstance(pr, dict):
        return False
    seat = str(loop.get("reviewer_seat") or "").lower()
    pending = pr.get("requested_reviewers")
    return bool(seat) and isinstance(pending, list) and any(
        isinstance(user, dict) and str(user.get("login") or "").lower() == seat
        for user in pending)


HANDOFFS = "review-handoffs.json"


def _handoffs_path(loop: dict):
    """The loop's record of the head of each PR whose review the gateway acknowledged."""
    return config.state_dir(loop) / HANDOFFS


HANDOFF_HEADS_KEPT = 16


def _acknowledged_heads(entry: object) -> list[str]:
    """The heads one PR's record entry names, oldest request first (``_requested_at``)."""
    return list(_requested_at(entry))


def _requested_at(entry: object) -> dict[str, float]:
    """One PR's record entry as ``{head: when its delivery was requested}``, oldest request
    first. An earlier record's entry (a list of heads, or a single head) has no times: its heads
    count as requested before every timed one, in their order. Anything else names none."""
    if isinstance(entry, str):
        return {entry: 0.0} if entry else {}
    if isinstance(entry, list):
        return {h: 0.0 for h in entry if isinstance(h, str) and h}
    if isinstance(entry, dict):
        timed = {h: float(t) for h, t in entry.items() if isinstance(h, str) and h
                 and isinstance(t, (int, float)) and not isinstance(t, bool)}
        return dict(sorted(timed.items(), key=lambda item: item[1]))
    return {}


def _record_handoff(loop: dict, number: object, head: str, requested_at: float) -> None:
    """Remember that ``head`` of PR ``number`` reached the reviewer gate (#1213), under the
    loop's state lock so two deliveries for different PRs do not lose each other's entry.

    Every acknowledged head is kept (the ``HANDOFF_HEADS_KEPT`` most recently requested), not
    only the latest one to complete (Vex F3 on #1943). Deliveries complete out of order, so the
    heads are ranked by when their delivery was *requested* (``requested_at``), not by when it
    was acknowledged (#1946): late acknowledgements for older heads, however many, never evict
    the head requested last, which is the PR's live head."""
    from . import state as state_mod      # here: state imports much more than this module needs
    st = state_mod.state_for(loop)
    path = _handoffs_path(loop)
    with st.locked():
        record = st.kv_get(path, {})
        record = record if isinstance(record, dict) else {}
        heads = _requested_at(record.get(str(number)))
        heads[head] = max(requested_at, heads.get(head, requested_at))
        kept = sorted(heads.items(), key=lambda item: item[1])[-HANDOFF_HEADS_KEPT:]
        record[str(number)] = dict(kept)
        st.kv_set(path, record)


PRUNE_CONFIRMS_PER_SWEEP = 20
PRUNE_CURSOR = "review-handoffs-prune.json"   # {"after": the last PR number a prune read}


def _pr_key(key: object) -> int | None:
    """The PR number a handoff record key names, or None for a key that names none (#2663)."""
    try:
        return int(key)
    except (TypeError, ValueError):
        return None


def _prune_candidates(st, current: dict, keep: set[str]) -> list[str]:
    """Up to ``PRUNE_CONFIRMS_PER_SWEEP`` record keys missing from the listing, to read this
    sweep (#2663). A key that names no PR costs no read and is skipped. The rest are taken in
    PR-number order starting after the last one the previous prune read (``PRUNE_CURSOR``) and
    wrapping round, so entries whose reads keep failing cannot starve the ones after them: every
    candidate is read within ``ceil(candidates / PRUNE_CONFIRMS_PER_SWEEP)`` sweeps. The cursor
    is best effort: a missing or unreadable one starts from the lowest number."""
    numbered = sorted((n, k) for k in current if k not in keep
                      for n in [_pr_key(k)] if n is not None)
    cursor = st.kv_get(st.dir / PRUNE_CURSOR, {})
    after = cursor.get("after") if isinstance(cursor, dict) else None
    if not isinstance(after, int) or isinstance(after, bool):
        after = None
    if after is not None:
        numbered = [nk for nk in numbered if nk[0] > after] + \
                   [nk for nk in numbered if nk[0] <= after]
    taken = numbered[:PRUNE_CONFIRMS_PER_SWEEP]
    if taken:
        st.kv_set(st.dir / PRUNE_CURSOR, {"after": taken[-1][0]})
    return [k for _, k in taken]


def _confirmed_closed(loop: dict, number: str) -> bool:
    """Whether a fresh read of PR ``number`` says it is closed (merged or not; #1946, Vex F1 on
    #2654). A failed or malformed read, or another PR's answer, confirms nothing: unknown keeps
    the entry. A key that names no PR (``_pr_key``) is never read."""
    from . import gh
    wanted = _pr_key(number)
    if wanted is None:
        return False
    live = gh.pr(loop, wanted)
    return (isinstance(live, dict) and live.get("number") == wanted
            and live.get("state") == "closed")


def prune(loop: dict, st, open_numbers) -> list[str]:
    """Drop the handoff record of every PR no longer open (#1946), as ``conflict_person.prune``
    does with the open PR numbers the watchdog's sweep already listed; returns those dropped.

    The listing is older than the prune, so a PR opened or reopened since is missing from it
    (Vex F1 on #2654), whether or not a handoff was written for it in between. A PR missing from
    the listing is only a candidate: its entry goes once a fresh read of that PR
    (``_confirmed_closed``) says it is closed, and only if the entry is unchanged since the
    candidates were taken (a handoff written meanwhile keeps it for a later sweep). Each
    confirmed entry is dropped right after its own read, before the next candidate is read
    (#2664): a PR reopened while later candidates are read has its entry dropped only if it was
    closed when its read answered, never after a batch of further reads. At most
    ``PRUNE_CONFIRMS_PER_SWEEP`` PRs are read per call; the rest wait for a later sweep, which
    starts after the last one this call read (``_prune_candidates``, #2663)."""
    from . import state as state_mod
    keep = {str(n) for n in open_numbers}
    current = state_mod.read_record(st, HANDOFFS)
    dropped = []
    for key in _prune_candidates(st, current, keep):
        if _confirmed_closed(loop, key) and _drop_unchanged(st, key, current[key]):
            dropped.append(key)
    return dropped


def _drop_unchanged(st, key: str, seen) -> bool:
    """Drop the handoff entry ``key`` under the state lock if it still holds ``seen`` (#2664):
    a handoff written since the candidates were taken keeps it. Whether it was dropped."""
    path = st.dir / HANDOFFS
    with st.locked():
        record = st.kv_get(path, {})
        if not isinstance(record, dict) or key not in record or record[key] != seen:
            return False
        st.kv_set(path, {k: v for k, v in record.items() if k != key})
    return True


def app_handoff_delivered(loop: dict, number: int, head: str) -> bool:
    """Whether the host's delivery of ``head`` of PR ``number`` reached an App reviewer's gate
    (#1213). GitHub never lists an App reviewer in ``requested_reviewers`` (#1163), so for an
    App seat this is what a pending request is.

    Only a delivery the gateway acknowledged counts: ``kick`` records it after ``routes.fire``
    answers 2xx, whoever called it (the broker's ``request_review``, the watchdog sweep,
    ``hermes dk continue``). A request the broker audited but could not deliver is no pending
    request, so ``explain`` keeps saying none exists until the sweep's retry lands. The caller
    ends it at a verdict at the head, as GitHub ends a request. Always False for a PAT reviewer
    and for an unreadable record (unknown is never a request). ``hermes dk review`` and the
    watchdog's queue drain do not go through ``kick``, so their deliveries are not seen."""
    if not config.reviewer_is_app(loop) or not head:
        return False
    try:
        record = json.loads(_handoffs_path(loop).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(record, dict) and head in _acknowledged_heads(record.get(str(number)))


def kick(loop: dict, pr: dict, head: str, sender: str, tag: str, recovered: bool = False) -> bool:
    """Deliver the reviewer gate the ``review_requested`` GitHub did not send. True when the
    gateway acknowledged it; the gate still decides whether a review starts. An acknowledged
    delivery is recorded for ``app_handoff_delivered`` (#1213); a failed one is not.
    ``recovered``: see ``review_requested``."""
    route = ((loop.get("seats") or {}).get("reviewer") or {}).get("route")
    if not route:
        return False
    requested_at = time.time()            # ranks this head among the PR's handoffs (#1946)
    if recovered:
        try:
            recovered = owe(loop, pr.get("number"), head)
        except Exception as exc:          # unrecorded, it could be set aside for good: not sent
            from .util import log
            log(f"#{pr.get('number')} @ {str(head)[:7]}: review request not delivered: its "
                f"delivery not recorded as owed: {type(exc).__name__}: {exc}")
            return False
    sent = routes.fire(route, "pull_request", review_requested(loop, pr, head, sender, recovered),
                       tag, loop.get("host"))
    if sent:
        try:
            _record_handoff(loop, pr.get("number"), head, requested_at)
        except Exception as exc:          # the delivery happened; only explain learns less
            from .util import log
            log(f"#{pr.get('number')} @ {str(head)[:7]}: review handoff not recorded: "
                f"{type(exc).__name__}: {exc}")
    return sent


OWED = "owed-deliveries"   # one file per PR, ``<pr>.json``: [head, token], not yet decided


def _owed_path(loop: dict, number: object):
    """PR ``number``'s own record of a recovered delivery not yet decided (``owe``). One file
    per PR (#2834 review F3): recording one PR's delivery never reads or rewrites another's, so
    a read that fails, or a record that is malformed, cannot erase another PR's debt."""
    from . import state as state_mod      # here: state imports much more than this module needs
    return state_mod.state_for(loop).dir / OWED / f"{int(number)}.json"


def owe(loop: dict, number: object, head: str) -> str:
    """Record, before the host delivers a recovered request for ``head`` (``kick``), that the
    reviewer gate owes it a decision (#2832); returns the delivery's token, which the event
    carries (``DELIVERY``). The gate removes the record when it decides (``concluded``), and not
    when it sets the event aside because its ledger cannot be read, so the watchdog's sweep,
    seeing it still there (``owed``), delivers the request again. Every other failure leaves it
    too: a gate that crashed, or whose removal failed, is delivered again rather than never.
    This delivery replaces the PR's earlier one, whatever its record held: it is delivered now.
    Raises when it cannot be written: a delivery with no such record is not made."""
    from . import state as state_mod
    st, token = state_mod.state_for(loop), f"{time.time_ns():x}"
    with st.locked():
        st.kv_set_strict(_owed_path(loop, number), [head, token])
    return token


def owed(loop: dict, number: object, head: str) -> bool:
    """Whether a recovered delivery of ``head`` is still owed a decision (``owe``). A record
    that cannot be read, or is malformed (anything but two non-empty strings, #2834 review F4),
    is: it is delivered again, and that delivery's ``owe`` replaces it. Only a well-formed
    record of another head is not."""
    try:
        entry = json.loads(_owed_path(loop, number).read_text())
    except FileNotFoundError:
        return False
    except Exception:
        return True
    well_formed = (isinstance(entry, list) and len(entry) == 2
                   and all(isinstance(part, str) and part for part in entry))
    return not well_formed or entry[0] == head


def concluded(loop: dict, number: object, head: str, token: object) -> None:
    """The reviewer gate decided the recovered delivery ``token`` of ``head``: it is owed no
    longer (``owe``). A later delivery's record is left to its own event. Best effort: a removal
    that fails leaves the request to be delivered again."""
    from . import state as state_mod
    from .util import log
    try:
        st, path = state_mod.state_for(loop), _owed_path(loop, number)
        with st.locked():
            if st.kv_get(path, None) == [head, token]:
                path.unlink()
    except Exception as exc:
        log(f"#{number} @ {str(head)[:7]}: its delivery not recorded as decided: "
            f"{type(exc).__name__}: {exc}")
