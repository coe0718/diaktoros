"""A loop PR that opens behind its base is brought up to date before its review starts (#3015).

Without this, a PR that opened behind got its CI and its review on the stale head, and the host's
merge (``update_behind``, ``review_only_update``) landed later: it cancelled that CI run, left the
reviewer's verdict on a head that was no longer the PR's, and the review started over.

* **The gate hands the PR over.** When the reviewer gate sees ``opened``, ``ready_for_review`` or
  ``reopened`` on a loop PR the host may update, and GitHub reports it ``behind`` or has not yet
  computed it, the gate queues no review. It records the review as owed (``review_kick.owe``, so
  the watchdog's sweep delivers it if nothing else does), marks the PR, and starts this module's
  step, detached (``watchdog.py --open-behind``): a merge push does not fit in the gate's time.
  A fixer's own handoff, a maintainer's request and a granted PR (#2607: never pushed) are
  reviewed as before. On a loop that hears of PRs only through the sweep (``ingress: sweep``),
  the sweep's delivery is the opening, so a recovered request on a behind PR is handed over the
  same way. A mark that cannot be written hands nothing over: the review goes ahead as before.
* **The step merges, then asks for the review.** It waits for GitHub's mergeability. A PR still
  behind gets the same isolated merge the sweep makes (``base_merge.update``, or the review-only
  update in ``watch_conflicts``), with the same rules: only a clean merge with no workflow change
  is pushed, and one that is not is recorded as today (#2621). Then it marks the PR's head as it
  now is settled and delivers the review request there, merged or not, so the review starts
  once, on that head; a request at a settled head is reviewed as before.
* **A request meanwhile waits for the step.** A request or an opening at the marked head while the
  step runs (an author asking right after opening, the sweep delivering the review the gate
  recorded as owed) queues nothing: the step's own request follows. The gate leaves a recovered
  delivery owed (``set_aside``), so the sweep delivers it again if the step never asks. The mark
  lapses after ``MARK_S`` in any case (review on #3068, F1).
* **A head is handed over once.** A mark for the head, however old, means it was: a step that
  ended without settling (it died, or the watchdog stopped it) is a failed attempt, and once its
  mark lapses the review goes ahead on the head as it is; no second step is started (F6).
* **The review follows the head the merge made.** The step records the review as owed at that
  head before it asks, so the head change never loses it: a request that is not delivered stays
  owed there, and the watchdog's sweep delivers it, on a hooked loop too. A read of the PR that
  fails after the merge does not send the request to the old head (F7). A record that cannot be
  written, however long that lasts, leaves the debt at the head handed over: once the host's
  merge has moved the PR on from it, the sweep reads that debt as owed at the PR's head
  (``carried``) and delivers it there, as soon as a delivery can be recorded again.
* **The step's lines go to the loop's ``watchdog.log``** (``st.note``), as its stderr is
  discarded: a review it could not ask for is said where the operator looks.
"""
from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

from . import config, gh, review_grant, review_kick, watch_mode
from .util import log, lost

ACTIONS = frozenset({"opened", "ready_for_review", "reopened"})
MARKS = "open-behind.json"
MARK_S = 300.0                     # a step not done by then no longer holds the PR's requests
WAIT_S = 5.0                       # GitHub's mergeability, once more, after this
# The merged head's review is recorded as owed before it is asked for; a write that fails is tried
# again after each of these (seconds, about two minutes in all), the step being detached (#3068 F7).
OWE_RETRY_S = (2.0, 5.0, 15.0, 30.0, 60.0)
UNSETTLED = (None, "unknown")
# A debt left at a head handed over is carried to the merge's head until the gate decides it,
# however old the mark (#3078): a sweep that can't write for a day must not lose the review. Each
# head's first-parent answer is kept on the mark (``merges``, at most this many heads), so a moved
# PR's old debt costs the sweep one commit read per head, not one per sweep (review F7).
MERGES_KEPT = 8


def _state(live) -> object:
    return live.get("mergeable_state") if isinstance(live, dict) else None


def _updates(loop: dict, st, number: int, author: str) -> bool:
    """Whether the host may merge the base into this PR: the setting for its author's kind, and
    never a PR under a maintainer's grant alone (#2607)."""
    if review_grant.granted_only(loop, st, number, author):
        return False
    return (config.review_only_update(loop) if author in config.review_only(loop)
            else config.update_behind(loop))


def _entry(st, number: int, head: str) -> dict | None:
    """PR ``number``'s mark for ``head``, however old, with ``fresh`` added (under ``MARK_S``),
    else None. Marks that can't be read hold nothing back: the request goes on as it did
    before #3015."""
    try:
        entry = (st.kv_get(st.dir / MARKS, {}) or {}).get(str(number))
        if not (isinstance(entry, dict) and entry.get("head") == head):
            return None
        return {**entry, "fresh": time.time() - float(entry.get("at") or 0) < MARK_S}
    except Exception:
        return None


def pending(st, number: int, head: str) -> bool:
    """Whether a step for ``head`` is running: marked under ``MARK_S`` ago, not yet settled."""
    entry = _entry(st, number, head)
    return entry is not None and entry["fresh"] and not entry.get("settled")


def _mark(st, number: int, head: str | None, settled: bool = False, came: str = "") -> None:
    """Mark PR ``number`` (None: unmark it), or raise: a mark the gate relies on is written or
    nothing is handed over (review on #3068, F4). ``came``: the head handed over, when the step
    settles the one its merge made (``carried`` reads it)."""
    with st.locked():
        marks = st.kv_get(st.dir / MARKS, {})
        marks = marks if isinstance(marks, dict) else {}
        if head is None:
            marks.pop(str(number), None)
        else:
            marks[str(number)] = {"head": head, "at": time.time(), "settled": settled,
                                  **({"from": came} if came else {})}
        st.kv_set_strict(st.dir / MARKS, marks)


def _settle(st, number: int, head: str, came: str = "") -> None:
    """Mark ``head`` settled: a request there is reviewed as it is. A write that fails leaves the
    step's own mark to lapse after ``MARK_S``; the head is never handed over again (F6)."""
    try:
        _mark(st, number, head, settled=True, came=came)
    except Exception as exc:
        _say(st, f"#{number} @ {head[:7]}: not marked settled ({type(exc).__name__}: {exc}); its "
             f"review waits up to {int(MARK_S)}s for the mark to lapse")


def _say(st, message: str) -> None:
    """A line of the detached step: its stderr is discarded, so it goes to the loop's
    ``watchdog.log`` too (``st.note``; review on #3068, F7)."""
    log(message)
    st.note(f"open-behind: {message}")


def carried(loop: dict, st, number: int, head: str) -> bool:
    """Whether PR ``number``'s review is owed at ``head`` though its debt names another head:
    one this module handed over (its mark names it, however long ago: #3078) and that the host's
    merge moved on from (``head``'s first parent, a merge). The step's own record at the merged
    head is what normally moves the debt; this is the sweep's way when that record could not be
    written (review on #3068, F7). The carry ends when the gate decides the debt (it is then owed
    nowhere) or a new hand-over replaces the mark. A debt with no such mark is read as before."""
    old = review_kick.owed_head(loop, number)
    if not old or old == head:
        return False
    try:
        mark = (st.kv_get(st.dir / MARKS, {}) or {}).get(str(number))
        if not isinstance(mark, dict) or old not in (mark.get("head"), mark.get("from")):
            return False
        known = (mark.get("merges") or {}).get(head)
    except Exception:
        return False
    if not isinstance(known, str):
        known = _first_parent(loop, head)
        if known is None:
            return False
        _keep(st, number, mark, head, known)
    return known == old


def _first_parent(loop: dict, head: str) -> str | None:
    """``head``'s first parent when it is a two-parent merge, '' when it is not, None when it
    can't be read (asked again next sweep)."""
    commit = gh.api(loop, f"/repos/{loop['repo']}/commits/{head}", login=loop.get("read_token"))
    parents = commit.get("parents") if isinstance(commit, dict) else None
    if not isinstance(parents, list):
        return None
    first = parents[0].get("sha") if len(parents) == 2 and isinstance(parents[0], dict) else ""
    return first if isinstance(first, str) else ""


def _keep(st, number: int, mark: dict, head: str, parent: str) -> None:
    """Keep ``head``'s first-parent answer on PR ``number``'s mark, only while the mark is the one
    read (a new hand-over replaces it); a write that fails only costs the next sweep a read."""
    try:
        with st.locked():
            marks = st.kv_get(st.dir / MARKS, {})
            entry = marks.get(str(number)) if isinstance(marks, dict) else None
            if not (isinstance(entry, dict) and entry.get("head") == mark.get("head")
                    and entry.get("at") == mark.get("at")):
                return
            merges = entry.get("merges") if isinstance(entry.get("merges"), dict) else {}
            merges = {**{k: v for k, v in merges.items() if k != head}, head: parent}
            entry["merges"] = dict(list(merges.items())[-MERGES_KEPT:])
            st.kv_set(st.dir / MARKS, marks)
    except Exception as exc:
        lost("a merge of the base was not recorded", exc, st)


def _asked(loop: dict, payload: dict) -> bool:
    """Whether this event is a maintainer's own request for the review: never held (review on
    #3068, F2). A recovered delivery's sender is a stand-in, so it is not one."""
    sender = str((payload.get("sender") or {}).get("login") or "").lower()
    return (payload.get("action") == "review_requested" and sender in config.maintainers(loop)
            and payload.get(review_kick.RECOVERED) is not True)


def _opening(loop: dict, payload: dict) -> bool:
    """Whether this event opens the PR to the gate: ``ACTIONS``, or on a loop that hears of PRs
    only through the sweep, its recovered request (review on #3068, F1)."""
    action = payload.get("action")
    return action in ACTIONS or (action == "review_requested" and config.sweep_ingress(loop)
                                 and payload.get(review_kick.RECOVERED) is True)


def hand_off(loop: dict, st, payload: dict, number: int, head: str, author: str, live,
             decided: bool) -> str:
    """The reviewer gate's question: why this event queues no review because the PR is being
    brought up to date (the gate ends with it), or '' to go on as before. ``decided``: the event
    is a fixer's recorded handoff or a maintainer's reconsider or dispute, never held here."""
    if decided or _asked(loop, payload):
        return ""
    entry = _entry(st, number, head)
    if entry is not None:                         # handed over once: never a second step (F6)
        if not entry.get("settled") and entry["fresh"]:
            return (f"head {head[:7]} is being brought up to date with {loop['base']}: its "
                    "review is requested once that is done (#3015)")
        if not entry.get("settled"):
            log(f"#{number} @ {head[:7]}: its bring-up-to-date step never finished; reviewed "
                "as it is")
        return ""
    if not _opening(loop, payload) or not _updates(loop, st, number, author):
        return ""
    if _state(live) in UNSETTLED:                     # one more read: often computed by now
        again = gh.pr(loop, number)
        if isinstance(again, dict) and (again.get("head") or {}).get("sha") == head:
            live = again
    if _state(live) not in (*UNSETTLED, "behind"):
        return ""
    try:
        token = review_kick.owe(loop, number, head)
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: not handed over to be brought up to date: its review "
            f"could not be recorded as owed ({type(exc).__name__}: {exc})")
        return ""
    try:
        _mark(st, number, head)
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: not handed over to be brought up to date: its mark could "
            f"not be written ({type(exc).__name__}: {exc})")
        review_kick.concluded(loop, number, head, token)
        return ""
    if not _spawn(loop, number, head):
        _settle(st, number, head)                 # reviewed as it is, never handed over again
        review_kick.concluded(loop, number, head, token)
        return ""
    return (f"head {head[:7]} may be behind {loop['base']}: the host brings it up to date first, "
            "then its review starts (#3015)")


def _spawn(loop: dict, number: int, head: str) -> bool:
    if watch_mode.TEST:
        return True                               # tests drive ``run`` themselves
    try:
        subprocess.Popen([sys.executable, str(pathlib.Path(__file__).resolve().parents[1]
                                              / "scripts" / "watchdog.py"),
                          "--loop", loop["id"], "--open-behind", f"{number}:{head}"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True,
                         env=dict(os.environ))
        return True
    except Exception as exc:
        log(f"#{number} @ {head[:7]}: bring-up-to-date step not started ({type(exc).__name__}: "
            f"{exc}); reviewed as it is")
        return False


def _read(loop: dict, number: int):
    try:
        return gh.pr(loop, number)
    except Exception as exc:
        log(f"#{number}: not read: {type(exc).__name__}: {exc}")
        return None


def _settled(loop: dict, number: int, head: str):
    """The live PR at ``head`` once GitHub has computed its mergeability (one wait at most), or
    None when it is gone, moved or unreadable."""
    for attempt in range(2):
        live = _read(loop, number)
        if not isinstance(live, dict) or (live.get("head") or {}).get("sha") != head:
            return None
        if _state(live) not in UNSETTLED or attempt:
            return live
        if not watch_mode.TEST:
            time.sleep(WAIT_S)
    return None


def _merge(loop: dict, st, number: int, head: str, live: dict, author: str) -> str:
    """The sweep's own merge of the base into this behind PR, notices and records included: the
    head it pushed, or '' when it pushed none."""
    from . import base_merge, watch_conflicts
    if author in config.review_only(loop):
        pushed: list[str] = []
        watch_conflicts._review_only_next(loop, st, number, head, author, None, {number: live},
                                          merged=pushed)
        return pushed[-1] if pushed else ""
    return base_merge.update(loop, st, number, head, live) or ""


def _now(loop: dict, number: int, head: str, merged: str, live: dict) -> dict:
    """The PR after the merge: read again, as its head may have moved on since. A read that
    fails, or that still shows ``head`` after ``merged`` was pushed, gives ``live`` at the merged
    head: the request never goes to the head the merge replaced (review on #3068, F7)."""
    now = _read(loop, number)
    sha = (now.get("head") or {}).get("sha") if isinstance(now, dict) else None
    if sha and not (merged and sha == head):
        return now
    return {**live, "head": {**(live.get("head") or {}), "sha": merged or head}}


def _owe(loop: dict, st, number: int, target: str) -> bool:
    """Record the review owed at ``target``, trying again after each ``OWE_RETRY_S`` wait; False
    when every attempt failed, the debt then left at the head handed over (``carried``)."""
    for wait in (0.0, *OWE_RETRY_S):
        time.sleep(wait)
        try:
            review_kick.owe(loop, number, target)
            return True
        except Exception as exc:
            failure = f"{type(exc).__name__}: {exc}"
    _say(st, f"#{number} @ {target[:7]}: review not asked for: it could not be recorded as owed "
         f"after {1 + len(OWE_RETRY_S)} tries ({failure}); the watchdog's sweep asks for it once "
         f"a delivery can be recorded, or `hermes dk review --loop {loop['id']} --pr {number}`")
    return False


def _deliver(loop: dict, st, live: dict, number: int, target: str, author: str) -> None:
    """Ask for the review at ``target``, recorded as owed there first: the head change keeps
    it, and a request not delivered is the sweep's (F7). A record that can't be written is tried
    again (``OWE_RETRY_S``), so a passing storage failure loses no review."""
    if not _owe(loop, st, number, target):
        return
    try:
        sent = review_kick.kick(loop, live, target, author, "open-behind", recovered=True)
    except Exception as exc:
        sent = False
        _say(st, f"#{number} @ {target[:7]}: review request failed: {type(exc).__name__}: {exc}")
    if not sent:
        _say(st, f"#{number} @ {target[:7]}: review request not delivered; it stays owed, and the "
             "watchdog's sweep delivers it")


def run(loop: dict, st, number: int, head: str) -> str:
    """The detached step: bring PR ``number`` at ``head`` up to date if it is behind, then ask
    for its review at its head as it now is. Returns that head ('' when none was asked). Every
    way out settles a mark, or leaves the step's own to lapse: the head is handed over once."""
    live = _settled(loop, number, head)
    if live is None:
        _say(st, f"#{number} @ {head[:7]}: moved or unreadable; its owed review is the sweep's")
        _settle(st, number, head)
        return ""
    author = str((live.get("user") or {}).get("login") or "").lower()
    if _state(live) == "behind" and _updates(loop, st, number, author):
        merged = ""
        try:
            merged = _merge(loop, st, number, head, live, author)
        except Exception as exc:
            _say(st, f"#{number} @ {head[:7]} not brought up to date: {type(exc).__name__}: {exc}")
        live = _now(loop, number, head, merged, live)
    target = str((live.get("head") or {}).get("sha") or head)
    _settle(st, number, target, came=head if target != head else "")
    _deliver(loop, st, live, number, target, author)
    return target


def from_watchdog(loops: list, arg: str) -> None:
    """``watchdog.py --open-behind PR:HEAD``: ``run`` for each of ``loops`` (the one named)."""
    from . import state as state_mod
    number, _, head = arg.partition(":")
    for loop in loops:
        run(loop, state_mod.state_for(loop), int(number), head)
