"""Which heads the sweep delivers for a loop that hears only from the sweep (#2991).

A loop on ``ingress: sweep`` has no repo hooks and no address GitHub has to reach, so nothing
tells it about a pull request except the watchdog, which lists the open ones on every run. For a
head with no verdict the watchdog already knows how to deliver a review request to the reviewer
gate itself (``review_kick.kick``, #532). What this module decides is when, for such a loop.

The rule is what a webhook loop would have reviewed, and no more. The gate's review triggers are
``opened``, ``ready_for_review``, ``reopened`` and ``review_requested`` (``gate.REVIEW_ACTIONS``);
a push (``synchronize``) is not one. So a head is delivered when:

    the reviewer is a pending requested reviewer on the pull request
        ``review_requested``. Also the only way a pull request older than the loop is reviewed,
        so a loop armed on a busy repository reviews nothing nobody asked for.
    or the pull request was opened after the loop was armed, and none of its heads has been
    delivered yet
        ``opened``, once: later heads are a push, and wait for a request as they would with
        webhooks. Request-only was not enough: GitHub does not let a pull request's author be
        a requested reviewer, so someone with one account on their own pull requests could
        never be reviewed.
    or the reviewer is an App and the head is newer than arming
        an App never shows as requested (#1163); unchanged from a webhook loop's sweep.

There is no wait: the fifteen minutes a webhook loop's sweep gives GitHub's own event to arrive
(``KICK_AFTER_MIN``) would only be delay, since none is coming. What happens after delivery is
the gate's, unchanged: its author rules, the ledger's dedup, the cap, holds. The dedup is by
the ledger, not by a webhook delivery, so a head delivered here and also announced by a leftover
hook is reviewed once.

"Armed" is when the operator armed it: ``arm``, ``init`` and a ``set`` onto this mode each
record the moment in the loop's state. It is not the first sweep. A pull request opened after
``arm`` and before the watchdog next ran would otherwise count as old for good, and its
author, who cannot request themselves, would never be reviewed. Only a loop with no such
record (a config edited by hand) falls back to the first sweep that listed the repository
(``watch["armed_since"]``).

The record is a key of the pause flag's own file (``app_ingress.FILE``), and ``arm`` writes the
cleared flag and the new time in one atomic publish (``arm``). So no reader can see the loop
armed with the boundary of before its pause, and a write that fails leaves it paused. The
sweep reads the two together again when it decides (``snapshot``): a pause that lands while a
sweep is running stops that sweep's deliveries.

GitHub gives a pull request's opening to the second and the arming is finer, so "after" is
"in the same second or later" (``opened_since``): one opened in the second of the arming may
be either side of it, and its author cannot ask, so it is reviewed. That is at most the pull
requests opened in one second; anything older stays old.

The first armed sweep delivers too (``watchdog._sweep_loop_locked``): a webhook loop's first
sweep only records what is there, which here would be a whole interval of nothing.

Paused means nothing wakes a seat: not the sweep, not a hook the loop still has from before
it moved onto this mode, not a re-drive of a delivery taken before the pause
(``app_ingress.redrive_held``, read by ``gate.context``). The operator's own
``hermes dk review`` still acts.
"""
from __future__ import annotations

import json
import math
import time

from . import app_ingress, config, review_kick, routes, verdict_delivery, watch_mode
from .util import iso_epoch, log

KEY = "sweep_armed_at"            # in the pause flag's file: epoch seconds of the arming


def snapshot(st) -> tuple[bool | None, float | None]:
    """``(pause flag, recorded arming time)`` from one read of the flag's file, so the two are
    of the same moment. The flag as ``app_ingress.pause_flag`` reads it (a missing file is
    armed, a damaged one unknown); the time is None with no record or one that is no time."""
    path = st.dir / app_ingress.FILE
    try:
        try:
            path.lstat()
        except FileNotFoundError:
            return False, None
        data = json.loads(path.read_text())
    except Exception:
        return None, None
    if not isinstance(data, dict) or type(data.get("paused")) is not bool:
        return None, None
    at = data.get(KEY)
    return data["paused"], (at if watch_mode.valid_clock(at, watch_mode.now()) is not None else None)


HELD = "held_as"       # beside the flag: the id an `init --held-as` held this install under


class NotHeld(Exception):
    """``arm(held_as=...)`` on a loop that is not the one held under that id."""


def held_as(st) -> str:
    """The id this loop's pause was written under by its install, or ``""``."""
    try:
        data = json.loads((st.dir / app_ingress.FILE).read_text())
        return data.get(HELD) or "" if isinstance(data, dict) else ""
    except Exception:
        return ""


def arm(st, now: float | None = None, held_as_id: str = "") -> None:
    """``arm``'s write: the flag cleared, and with it, in the same publish, the arming time when
    this arming starts a new boundary. It does out of a pause, out of a flag nobody can read,
    and with no time on record. A loop armed already keeps its boundary: a second ``arm`` must
    not make a pull request opened since the first one old. Raises ``OSError`` with nothing
    changed: the loop is as paused, and its boundary as old, as it was.

    With ``held_as_id`` it starts only the install that was held under that id (#3024 review,
    F3), and raises ``NotHeld`` for any other: the check and the write are one step under the
    state lock, which every install's own hold takes too. Any arming forgets the id."""
    with st.locked():                     # the read and the write are one step to `arm --pause`
        flag, at = snapshot(st)
        under = held_as(st)
        if held_as_id and (flag is not True or under != held_as_id):
            raise NotHeld("it is not paused under the id it was installed with: it was started, "
                          "or installed again, by someone else since")
        fresh = flag is not False or at is None
        also = {KEY: time.time() if now is None else now} if fresh else {}
        app_ingress.set_paused(st, False, **also, **_forgotten(st))


def mark_armed(loop: dict, now: float | None = None) -> bool:
    """A loop that has just become a sweep loop (``init``, ``set``): record now as its boundary
    and leave its flag as it reads. False when that could not be done (the flag is unreadable,
    or the write failed): the first sweep is then the boundary, and ``arm`` writes a new one."""
    from . import state as state_mod      # here: state imports much more than this module needs
    st = state_mod.state_for(loop)
    try:
        # Under the state lock every flag write takes: the flag written back is the one read
        # here, so a pause that lands meanwhile waits and is not undone by this write.
        with st.locked():
            flag, _at = snapshot(st)
            if flag is None:
                return False
            app_ingress.set_paused(st, flag, **{KEY: time.time() if now is None else now},
                                   **_forgotten(st))
    except OSError:
        return False
    return True


def _forgotten(st) -> dict:
    """What to write with the flag so that an id an install was held under is gone. Every
    write of the flag that is not that install's own hold passes it (#3024): the id says
    "paused by its install and untouched since", and anyone's arm or pause ends that."""
    return {HELD: None} if held_as(st) else {}


def pause(st) -> None:
    """``arm --pause``'s write. An operator's pause is theirs: the install's id goes, so an
    ``arm --held-as`` that comes after it is refused and does not undo it."""
    with st.locked():
        app_ingress.set_paused(st, True, **_forgotten(st))


def born_armed(loop: dict, now: float | None = None) -> bool:
    """A new install on the sweep (plain ``init``): unpaused, its boundary now, and no id,
    whatever an earlier install of this id left in the state directory (#3063). ``mark_armed``
    keeps the flag as it reads, which is right for a loop that already exists (``set``) and
    wrong for a new one: a pause is somebody's word about the install that had it. False when
    the write failed or does not read back; the loop is then as the old flag has it."""
    from . import state as state_mod      # here: state imports much more than this module needs
    st = state_mod.state_for(loop)
    try:
        with st.locked():
            app_ingress.set_paused(st, False, **{KEY: time.time() if now is None else now},
                                   **_forgotten(st))
            flag, at = snapshot(st)
    except OSError:
        return False
    return flag is False and at is not None


UNBORN = ("the loop could not be armed at install: its pause flag could not be written, so it may "
          "be paused, and pull requests open at the first sweep count as old (`hermes dk arm "
          "--loop {lid}` starts it and records the time)")
UNMARKED = ("the arming time could not be recorded: pull requests open at the first sweep count "
            "as old (`hermes dk arm --loop {lid}` records it)")


def switched(before: dict, after: dict) -> list[str]:
    """A loop moved onto the sweep by ``set``: its arming boundary is now (what was open before
    was the hooks' to announce), and what ``set`` says about what stands and what it needs."""
    if not config.sweep_ingress(after) or config.sweep_ingress(before):
        return []
    lid = after["id"]
    marked = mark_armed(after)
    return ([] if marked else [f"  ⚠️ [{lid}] " + UNMARKED.format(lid=lid)]) + [
            f"  note: [{lid}] now hears from the watchdog's sweep. Repo hooks it had stay until "
            "you delete them: a head a hook and the sweep both deliver is reviewed once, and a "
            "paused loop acts on neither.",
            f"  next: it hears nothing without the watchdog job; `hermes dk doctor --loop {lid}` "
            "checks it is scheduled"] + _job_lines(after)


def _job_lines(loop: dict) -> list[str]:
    from .doctor import sweep_wait        # here: doctor imports far more than a sweep needs
    waits, caveat = sweep_wait.line(loop), sweep_wait.caveat(loop)
    if caveat:
        return [f"  ⚠️ [{loop['id']}] {caveat}"]
    return [f"  note: {waits}"] * bool(waits)


def opened_since(pr: dict, armed_since) -> bool:
    """Whether ``pr`` was opened in the second the loop was armed or later. Unknown on either
    side is no. GitHub's ``created_at`` is the second the pull request was opened in, with the
    fraction dropped, so one opened right after an arming in the same second reads as earlier
    than it. The arming is therefore compared by its second too."""
    armed = watch_mode.valid_clock(armed_since, watch_mode.now())
    opened = iso_epoch(str(pr.get("created_at") or ""))     # None when unreadable: not opened since
    return armed is not None and opened is not None and opened >= math.floor(armed)


def asked(sweep, pr: dict, number: int, fresh: bool, head_postdates_arming: bool,
          due_after_wait: bool) -> tuple[bool, bool]:
    """``(due, requested)`` for ``watchdog._reviewer_kind``, which delivers when both hold.

    A webhook loop: due once its wait is over, and requested as GitHub or an App shows it, or
    as the host recorded it, a delivery still owed (``review_kick.owe``: it promises the sweep
    delivers it again; review on #3068, F7). A loop on the sweep: due by ``due`` below, with no
    wait, and that already says who asked."""
    loop = sweep.loop
    if config.sweep_ingress(loop):
        return due(loop, pr, number, fresh, head_postdates_arming, sweep), True
    head = str((pr.get("head") or {}).get("sha") or "")
    return due_after_wait, (review_kick.already_requested(loop, pr) or config.reviewer_is_app(loop)
                            or _owed(sweep, number, head))


VERDICTS = "verdicts_delivered"    # in the watch: PR -> [review id, head] the gateway took


def verdict_decided(sweep, number: int, head: str, latest: dict) -> bool:
    """Whether the fixer's gate has had this change request at this head and decided it: the
    gateway took the event, and the gate removed the delivery's record (``verdict_delivery``).
    Not when the gate crashed, ran out of time, could not read GitHub or tell, dropped the
    event because the loop was paused, chose a ruling that did not park, or found a fix
    already out, which it will look at again when that fix has ended."""
    sent = (sweep.watch.get(VERDICTS) or {}).get(str(number))
    return (isinstance(sent, list) and sent[:2] == [latest.get("id"), head]
            and not verdict_delivery.owed(sweep.loop, number, latest.get("id"), head))


def back_to_the_gate(sweep, number: int, head: str) -> bool:
    """For ``watchdog._rescued_fix``, which has found a change request with no fix turn at the
    head and nothing parked. False on a webhook loop: the sweep queues the turn itself, a
    backstop behind GitHub's event (#2759). True on a sweep loop, where no fix turn is the
    sweep's own to queue (review of #3084: each such enqueue skips a decision the gate makes).
    The gate decided this verdict and no turn came of it, so its delivery is forgotten and the
    next sweep hands the verdict to the gate again."""
    if not config.sweep_ingress(sweep.loop):
        return False
    if redeliver(sweep, number):
        log(f"#{number} @ {head[:7]}: decided by the fixer's gate, and no fix turn or ruling "
            "came of it: handed to the gate again at the next sweep")
    return True


def redeliver(sweep, number: int) -> bool:
    """Forget that the pull request's verdict was delivered, so the next sweep hands it to the
    fixer's gate again. True when there was a delivery to forget."""
    sent = dict(sweep.watch.get(VERDICTS) or {})
    if sent.pop(str(number), None) is None:
        return False
    sweep.watch[VERDICTS] = sent
    return True


UNDECIDED_AFTER_MIN = 15     # owed this long, an undecided verdict is said as a stall
UNDECIDED = ("change request delivered to the fixer's gate by the sweep and not decided after "
             f"{UNDECIDED_AFTER_MIN} minutes: the gateway is refusing or losing the event, or the "
             "gate is failing (`hermes dk doctor`, the gateway's log). Nothing is fixed until it "
             "decides; the sweep keeps delivering")
UNRECORDED = ("change request not delivered to the fixer's gate: the sweep cannot write its "
              "delivery record in the loop's state directory, so nothing is fixed")


def deliver_verdict(sweep, pr: dict, number: int, head: str, reviews: list,
                    latest: dict | None) -> str | None:
    """On a loop the sweep is the only ears of, hand the fixer's gate the change request at
    this head: the ``pull_request_review`` event GitHub would have sent (#2966).

    None when the sweep goes on to its own look at the pull request (``watchdog._stall_kind``):
    another kind of loop, no change request at the head, one the gate has decided, or one the
    gate is holding for a fix that is out, which is delivered again here first so the gate
    looks at it in full when that fix has ended. That answer of the gate's holds only while
    the fix's in-flight mark does (review of #3084, F12): once the mark is gone the verdict
    is owed a decision like any other, timed from then. Otherwise a string, and the sweep does
    nothing else with the pull request: the verdict is delivered now, or was delivered before
    and is not decided yet, in which case it is delivered again. The string is ``""``, or the
    stall to raise: an undecided verdict is safe and silent only for so long (review of #3084,
    F7), since a gateway that refuses or loses the event runs no gate and so records no failure.

    The gate decides everything, as it does for a webhook: a ruling in place of a fix (an
    operator's pending escalation, a finding that names the PR's own work), the cap, a hold
    while fixer pushes are off, the author's own turn on a review-only pull request, and
    whether the loop is paused when it runs."""
    from . import gate, gh                # here: gate imports much more than this module needs
    loop = sweep.loop
    route = ((loop.get("seats") or {}).get("fixer") or {}).get("route")
    if not (config.sweep_ingress(loop) and route and latest is not None
            and gh.review_state(latest) == "CHANGES_REQUESTED"
            and gate.changes_at_head(reviews, loop, head)):
        return None
    if verdict_decided(sweep, number, head, latest):
        return None
    if snapshot(sweep.st)[0] is not False:   # paused since this sweep began: nothing is sent
        return ""
    rid = latest.get("id")
    try:
        token = verdict_delivery.owe(loop, number, rid, head)
    except Exception as exc:
        log(f"#{number}: verdict not delivered to the fixer's gate, its record could not be "
            f"written: {type(exc).__name__}: {exc}")
        return UNRECORDED
    payload = {"repository": {"full_name": loop["repo"]}, "action": "submitted",
               "review": latest, "pull_request": pr, "sender": latest.get("user") or {},
               verdict_delivery.FIELD: token}
    if routes.fire(route, "pull_request_review", payload, f"sweep-verdict-{number}",
                   loop.get("host")):
        sent = {key: value for key, value in (sweep.watch.get(VERDICTS) or {}).items()
                if key in sweep.current_heads}   # open pull requests only
        sent[str(number)] = [rid, head]
        sweep.watch[VERDICTS] = sent
    if verdict_delivery.waiting(loop, number, rid, head):
        if sweep.st.inflight(f"fix:{number}:{head}"):
            return None                      # a fix is out: the sweep's live-turn look is due
        try:                                 # F12: that fix is over, so the gate's answer is too
            verdict_delivery.wait_over(loop, number, rid, head)
        except Exception as exc:
            log(f"#{number}: its verdict's wait for a fix not recorded as over: "
                f"{type(exc).__name__}: {exc}")
    owed = verdict_delivery.owed_minutes(loop, number, rid, head)   # refused: owed still
    return UNDECIDED if owed is not None and owed >= UNDECIDED_AFTER_MIN else ""


def while_armed(sweep, queue):
    """Run ``queue()``, one of the sweep's own enqueues of a fix turn, only while the loop is
    armed: its outcome, or a line saying it was not queued when a hookless loop does not read
    as armed. The read and the
    enqueue are one step to ``arm --pause``, which takes the same state lock to write the flag
    (review of #3084, F2), so a pause either lands first and nothing is queued, or waits for
    the turn that was already being queued. A loop on repo hooks has no flag: ``queue()``."""
    if not config.hookless(sweep.loop):
        return queue()
    with sweep.st.locked():
        return queue() if snapshot(sweep.st)[0] is False else "not queued: the loop is paused"


def _owed(sweep, number: int, head: str) -> bool:
    """Whether the host owes the gate a delivery at ``head``: recorded there (``review_kick.owe``),
    or recorded at the head the host handed over to be brought up to date when its merge has
    moved the PR on and the step could not record it again (``open_behind.carried``, F7)."""
    from . import open_behind
    return (review_kick.owed(sweep.loop, number, head)
            or open_behind.carried(sweep.loop, sweep.st, number, head))


def due(loop: dict, pr: dict, number: int, fresh: bool, head_postdates_arming: bool,
        sweep) -> bool:
    """Whether the sweep delivers this head's review to the gate now. ``fresh``: a delivery is
    owed and no hold stands in its way (``watchdog._reviewer_kind``). ``sweep`` is the
    watchdog's own record of this run: its state and watch (``snapshot``), and ``sweep.kicks``,
    the pull requests a head of has been delivered, which is what makes ``opened`` fire once."""
    flag, recorded = snapshot(sweep.st)
    if not fresh or flag is not False:    # paused since this sweep began: it delivers nothing
        return False
    armed_at = recorded if recorded is not None else sweep.watch.get("armed_since")
    return (review_kick.already_requested(loop, pr)
            # Delivered already, and the gate decided nothing (it was paused in between,
            # ``app_ingress.redrive_held``): still owed, whichever rule first asked for it.
            or _owed(sweep, number, str((pr.get("head") or {}).get("sha") or ""))
            or (opened_since(pr, armed_at) and str(number) not in sweep.kicks)
            or (config.reviewer_is_app(loop) and head_postdates_arming))
