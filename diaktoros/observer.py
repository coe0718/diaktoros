"""The observer feed — short, read-only notices about the loop's transitions.

An observer is not a third seat and not a relay. The fixer and the reviewer keep driving each
other exactly as before; this is a second, one-way audience (a person's phone, a profile's
channel) that is told what the loop just decided. Nothing here can start, stop, delay or fail a
run.

**It rides the mechanism the loop already has.** The loop reaches a human the same way it
reaches an agent: it POSTs a signed payload at a webhook route and the gateway delivers it (see
:mod:`diaktoros.routes`). An observer destination *is* such a route — configured separately
from the seats' routes, registered with ``deliver_only`` so the gateway renders the notice and
sends it without waking a model. No second HTTP client, no token in the loop, no chat SDK.

**A notice is emitted from the transition, never from a narrative.** Every call site is the same
deterministic code that just changed the loop's durable state — the moment a seat is claimed,
the moment a breach marker is written, the moment the watchdog read a stall out of GitHub — so a
notice can never describe something the loop did not do. Agent text is never an input here.

**What a notice claims is checked against the loop's own record.** A transition hands the feed
*what to say* (``next_turn``), and the same call site runs on a gate's success path and on its
fail-closed hold path, so the claim is a claim — not evidence. Before it reaches a phone, the
claim that a turn was queued is put to the queue the gate itself wrote: a turn that could not be
handed to the isolated worker reads as *held*, with the reason recorded there, because telling an
operator a run is queued while nothing is armed is the one thing this feed must never do.

**One transition, one notice.** Every ledger entry is keyed by loop + PR + head + event and an
identity for the fact itself (a review id, an action, a stall kind), so a redelivered webhook, a
re-armed hook, or a sweep that runs twice cannot produce a second ping for the same fact.

The ledger (``observations.json`` in the loop's state dir) doubles as the outbox: definite
pre-POST failures can be retried, but an ambiguous POST result is quarantined for manual
reconciliation, not replayed. The claim is written *before* the POST so concurrent gates
cannot send the same fact twice.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from . import config, gh, hostdirs, prompts, route_intent, routes, state
from .util import atomic_write, log, now_iso, register_lock

# The transitions an observer may subscribe to. These names are the loop's vocabulary for what
# happened; the same strings are what `--observer-events` accepts and what the ledger stores.
EVENTS = ("opened", "handoff", "verdict", "approved", "escalation", "ruling", "stall", "closed",
          "triaged", "fixing", "fixed", "failed", "held", "conflict", "ci_failed", "updated",
          "main_red", "stale_approval", "human_paths", "ready_set", "protection", "ci_declined",
          "main_flaked", "granted", "retargeted", "shadow", "config_refused", "config_loaded")
# The issue-side events (#231) name an issue, not a PR: their link is /issues/N and they carry no
# head. ``failed`` (any isolated run's first failed attempt, and its final state) names whichever
# the run was about.
ISSUE_EVENTS = frozenset({"triaged", "fixing", "fixed"})
# The events whose one fact can end more than one way, and the outcome kinds each may carry. The
# kind is part of the idempotency key (:func:`key_for`), not something a caller's identity has to
# remember: a ``fixing`` notice that says the fix was held must not swallow the one that later
# says it was queued. A ``ci_declined`` notice declined a CI fix or a conflict resolution (#2667).
OUTCOME_KINDS = {"fixing": ("queued", "held"), "ci_declined": ("ci", "conflict"),
                 # #1424: what the shadow decided at an approved head under ``shadow.escalate``.
                 "shadow": ("approved", "disagrees", "no-verdict")}

# Two tiers. Urgent notices are the ones an operator acts on: they always go out at once, even
# with a digest set, and to ``urgent_route`` when one is configured. Everything else is
# progress and is batched when ``digest_min`` is set. The tier is fixed per event, here; an
# ``uncertain`` outcome is urgent whatever its event. ``stall`` and ``conflict`` ask the
# operator to act ("next: you"), so they are urgent too, and so is ``granted``: a maintainer's
# GitHub re-request bought a review past the cap (#2496), which no digest may hold back. So is
# ``config_refused``: every gate for a repository declines until a person fixes its config, and
# ``config_loaded``, whose all-clear carries the commands that re-ask the dropped reviews (#3085):
# a digest would render it as a bare event name.
URGENT_EVENTS = frozenset({"failed", "held", "escalation", "ruling", "stall", "conflict", "main_red",
                         "stale_approval", "human_paths", "protection", "ci_declined", "granted",
                         "config_refused", "config_loaded"})
ROUTINE_EVENTS = frozenset(EVENTS) - URGENT_EVENTS
# The outcome kinds of a routine event that the operator acts on all the same (#1424): a shadow
# review that disagrees with an approval, or ends with no verdict, while ``shadow.escalate`` holds
# the merge on it. Its approval stays routine.
URGENT_KINDS = frozenset({("shadow", "disagrees"), ("shadow", "no-verdict")})


def is_urgent(event: str, outcome: str = "", kind: str = "") -> bool:
    """Is this notice one the operator acts on (sent at once, to the urgent route if any)?
    ``kind`` is the notice's outcome kind (``OUTCOME_KINDS``), for ``URGENT_KINDS``."""
    return (event in URGENT_EVENTS or (event, kind or "") in URGENT_KINDS
            or "uncertain" in str(outcome or "").lower())


# The batched form: one message for many transitions (see ``observer.digest_min``).
DIGEST_EVENT = "digest"

# How a transition reads in a chat line. Derived from the event (or its outcome kind's KIND_LABEL),
# never from the payload: per-call-site phrasing would be a second, wrong source of truth.
# So ``escalation``'s label holds for every breach, a spent cap or an escalation raised before it
# (#2460); its outcome clause says which. It is sent before the adjudicator is woken, so it never
# says the PR was sent anywhere: ``next`` says whether a delivery is pending or a person decides.
EMOJI = {"opened": "📬", "handoff": "🔧", "verdict": "🔍", "approved": "✅",
         "escalation": "⚠️", "ruling": "⚖️", "stall": "⏳", "closed": "🧹", "digest": "🗂",
         "triaged": "🏷", "fixing": "🛠", "fixed": "📦", "failed": "❌", "held": "⏸",
         "conflict": "🔀", "ci_failed": "🔴", "updated": "🔁", "main_red": "🚨",
         "stale_approval": "🕸", "human_paths": "🧑", "ready_set": "🚦", "protection": "🛡",
         "ci_declined": "🙅", "main_flaked": "🎲", "granted": "🎟", "retargeted": "↪️",
         "shadow": "🌗", "config_refused": "⛔", "config_loaded": "🟢"}
LABEL = {"opened": "opened — first look", "handoff": "fix pushed · review requested",
         "verdict": "review posted", "approved": "approved",
         "escalation": "loop stopped — a ruling is needed", "ruling": "adjudicator ruled",
         "stall": "stalled", "closed": "PR closed", "triaged": "issue triaged",
         "fixing": "issue handed to the fixer", "fixed": "issue fix", "failed": "run failed",
         "held": "run held", "conflict": "conflicts with its base", "ci_failed": "CI failed",
         "updated": "base merged in", "main_red": "main is red", "granted": "another round granted",
         "stale_approval": "approval is stale", "human_paths": "needs a human approval",
         "ready_set": "ready-to-merge set changed", "protection": "base protection changed",
         "ci_declined": "CI fix declined, no push", "main_flaked": "main flaked — rerun green",
         "retargeted": "retargeted to its base — fresh review queued",
         "shadow": "shadow review of the approved head",
         "config_refused": "loop config refused — every gate for it declines",
         "config_loaded": "loop config loads again"}
KIND_LABEL = {("ci_declined", "conflict"): "conflict resolution declined, no push"}

# A stale claim may have reached the gateway before its sender died. Never replay it:
# without a receiver-side idempotency guarantee, a replay can ping twice.
STALE_CLAIM_S = 15 * 60
# Written on every claim by a sender that records ``posting_at`` before its POST (#1314). Only a
# claim carrying it proves, by lacking ``posting_at``, that its POST never began: a claim from an
# older sender has neither field whatever happened, so it stays uncertain (#1319).
POSTING_MARKED = "posting_marked"
MAX_ATTEMPTS = 3

# How long a delivery receipt is kept. Long enough that "was the operator told?" is answerable for a
# month, short enough that the ledger stays a few kilobytes.
RETENTION_S = 30 * 86400

DIGEST_LIMIT = 25

# The reason ``gate.block_pr_agent`` writes into the queue when a turn could *not* be handed to
# the isolated worker — no valid private runtime, a ledger failure, a refused spawn — instead of
# the queue entry a successful handoff pops. That entry is the loop's only durable record of the
# hold (the operator sees it in ``pending.json``; the harness reads it as ``held()``), so the feed
# repeats it rather than a claim about a run that is not there. The wording is the gate's, not
# ours: keep it in step with ``diaktoros/gate/__init__.py``.
HOLD_PREFIX = "isolated worker unavailable"

# What a gate's claim about a turn looks like: "<seat> queued" — the seat it just tried to arm
# ("reviewer queued", "fixer queued", and the watchdog's "reviewer queued (fresh review)"). A
# clause in any other shape is not a queued-turn claim and is passed through untouched.
QUEUED_CLAIM = re.compile(r"^(\w+) queued\b")


# -- configuration -------------------------------------------------------------


def configured(loop: dict) -> str:
    """Why there is nothing to deliver to at all, or ``""`` when a feed is switched on.

    Config and mute only — deliberately *not* whether the route resolves, because a route that
    cannot be reached is a delivery failure the operator should see recorded and retried (see
    :func:`notify`), not a reason to pretend the feed does not exist.
    """
    observer = loop.get("observer") or {}
    if not observer:
        return "no observer configured"
    if observer.get("misconfigured"):
        return str(observer["misconfigured"])
    if observer.get("mute"):
        return "the observer feed is muted"
    return ""


def unusable(loop: dict, urgent: bool = False) -> str:
    """Why this loop's feed cannot deliver, or ``""`` when it can.

    Everything :func:`configured` knows, plus the registry: whether the route the gateway needs
    is actually there and carries a secret and a URL. Local reads only (no network, no lock), so
    ``status`` and every call site can afford to ask. ``urgent``: the route an urgent notice
    takes, ``urgent_route`` when one is set (as :func:`_post` picks it, #2501 review, F6).
    """
    reason = configured(loop)
    if reason:
        return reason
    observer = loop.get("observer") or {}
    urgent = bool(urgent and observer.get("urgent_route"))
    if _target(loop, urgent) is None:
        route = observer.get("urgent_route" if urgent else "route")
        return (f"route {route!r} is missing from the gateway's subscriptions, "
                f"has no secret/url, or does not match the observer delivery-only contract")
    return ""


def subscribes(loop: dict, event: str) -> bool:
    """Is this event in the loop's feed? No ``events`` key means every event."""
    wanted = (loop.get("observer") or {}).get("events")
    return not wanted or event in set(wanted)


def digest_wait(loop: dict) -> int:
    """Seconds a digest waits before the sweep flushes it (0 = one notice per transition)."""
    return int((loop.get("observer") or {}).get("digest_min") or 0) * 60


def describe(observer: dict) -> str:
    """One line about a destination, for ``status`` and for ``set``'s diff."""
    if not observer:
        return "not configured"
    if observer.get("misconfigured"):
        return f"misconfigured — {observer['misconfigured']}"
    line = f"{observer.get('route')} → {observer.get('deliver')} (profile {observer.get('profile')})"
    if observer.get("mute"):
        line += " [muted]"
    if observer.get("events"):
        line += " · " + ",".join(observer["events"])
    if observer.get("digest_min"):
        line += f" · digest every {observer['digest_min']}m"
    if observer.get("weekly_report"):
        line += f" · weekly report {observer['weekly_report']} UTC"
    if observer.get("urgent_route"):
        line += (f" · urgent → {observer['urgent_route']} "
                 f"({observer.get('urgent_deliver') or observer.get('deliver')})")
    return line

def route_contract(loop: dict, urgent: bool = False) -> dict:
    """Exact destination and no-model adapter the observer has authorized.

    ``urgent`` is the second destination for urgent notices (``observer.urgent_route``).
    """
    cfg = loop.get("observer") or {}
    deliver = ((cfg.get("urgent_deliver") or cfg.get("deliver") or "telegram") if urgent
               else cfg.get("deliver", "telegram"))
    return {"profile": config.seat_profile(loop, "observer_urgent" if urgent else "observer"),
            "deliver": deliver,
            "deliver_only": True, "prompt": prompts.OBSERVER, "script": "observe.py",
            "events": ["pull_request"], "deliver_extra": cfg.get("deliver_extra") or {},
            "enabled": True}

def route_remedy(loop: dict) -> str:
    """The command that puts this loop's observer route back to its contract, as a fix line.

    ``doctor --repair`` only when the plugin's intent record holds an entry for the route that
    itself honours the contract (repair restores exactly that entry); otherwise moving the feed
    to a fresh route name with ``set``, which writes a new route from the loop config and removes
    the old one. The feed is fired by the plugin itself, never by a GitHub hook, so its route name
    is free to change.
    """
    cfg = loop.get("observer") or {}
    name = str(cfg.get("route") or "")
    try:
        recorded = (route_intent.load(loop) or {}).get(name)
    except route_intent.IntentError:
        recorded = None
    if (isinstance(recorded, dict) and recorded.get("secret")
            and not routes.contract_mismatch(recorded, route_contract(loop))):
        return f"`hermes dk doctor --loop {loop['id']} --repair`"
    n = 2
    while routes.route(f"{name}-{n}") is not None:
        n += 1
    return f"`hermes dk set --loop {loop['id']} --observer-route {name}-{n}`"


def _target(loop: dict, urgent: bool = False):
    """Refuse gateway-side destination overrides not authorized by this loop."""
    cfg = loop.get("observer") or {}
    name = (cfg.get("urgent_route") if urgent else cfg.get("route")) or ""
    # The registry is mutable gateway state, not authority for where a private PR
    # link may go. A hostless loop must not inherit its host from that registry.
    if not loop.get("host"):
        log(f"observer route {name!r} has no loop-authorized webhook host")
        return None
    entry = routes.route(name)
    if not isinstance(entry, dict) or (entry.get("deliver_extra") or {}) != (cfg.get("deliver_extra") or {}):
        log(f"observer route {name!r} has an unauthorized deliver_extra destination")
        return None
    return routes.target(name, loop.get("host"), expected=route_contract(loop, urgent))


# -- the ledger ----------------------------------------------------------------


def lock_path(path: pathlib.Path) -> pathlib.Path:
    """The flock file ``_lock`` keeps beside a ledger file."""
    return path.with_name(path.name + ".lock")


register_lock(lock_path(pathlib.Path(state.OBSERVATIONS_FILE)).name)   # the loop's ledger's lock


@contextlib.contextmanager
def _lock(path: pathlib.Path):
    """Serialize ledger read-modify-write against a sibling lock inode.

    The same shape the route registry uses, and held only across a read and a write — never
    across the POST. A delivery that hangs must not hold a lock that the next transition needs.
    """
    hostdirs.ensure(path.parent)
    fd = os.open(lock_path(path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _read(path: pathlib.Path) -> dict:
    """An unreadable existing ledger must never erase claims and allow duplicates."""
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"entries": {}}
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError("observer ledger has invalid entries")
    return data

def unsettled(st) -> int:
    """Count claims that could still send to an old destination."""
    with _lock(st.observations):
        return sum(isinstance(entry, dict) and entry.get("status") in
                   {"queued", "digesting", "pending", "failed", "uncertain"}
                   for entry in _read(st.observations)["entries"].values())


def _save(path: pathlib.Path, data: dict) -> None:
    """Durably publish a claim; callers catch failures without blocking their seat."""
    try:
        atomic_write(path, json.dumps(data, indent=2))
    except Exception as exc:
        log(f"observer ledger write failed ({path.name}): {exc}")
        raise


def _prune(data: dict, now: float) -> None:
    for key, entry in list(data["entries"].items()):
        if not isinstance(entry, dict):
            data["entries"].pop(key, None)
            continue
        if entry.get("status") in ("delivered", "failed"):
            at = state.mark_at(entry)  # the one reading rule for ``at`` (#80)
            # A finished entry whose age cannot be read is junk: drop it rather than raise.
            if at is None or now - at > RETENTION_S:
                data["entries"].pop(key, None)


def owed(st) -> dict:
    """What the feed still owes: ``{status: count}`` over the ledger, for ``status`` to print."""
    counts: dict = {}
    with _lock(st.observations):
        data = _read(st.observations)
        for entry in (data.get("entries") or {}).values():
            if isinstance(entry, dict):
                status = str(entry.get("status") or "?")
                counts[status] = counts.get(status, 0) + 1
    return counts


def owed_entries(st) -> list:
    """The ``uncertain`` entries a person can settle: ``[(key, entry)]``, oldest first."""
    with _lock(st.observations):
        data = _read(st.observations)
    rows = [(k, dict(e)) for k, e in data["entries"].items()
            if isinstance(e, dict) and e.get("status") == "uncertain"]
    return sorted(rows, key=lambda row: state.mark_at(row[1]) or 0)


def recorded(st, key: str) -> dict:
    """A copy of the ledger's entry for ``key``, or ``{}``: what became of that notice."""
    with _lock(st.observations):
        entry = _read(st.observations)["entries"].get(key)
    return dict(entry) if isinstance(entry, dict) else {}


class SettleError(ValueError):
    """The entry cannot be settled; the message names why."""


class NotRecorded(Exception):
    """``notify(strict=True)`` failed before its ledger entry was written (#2902): nothing exists
    for the observer's sweep to retry, so the caller must keep the event and send it again."""


def settle(st, key: str, delivered: bool, now: float | None = None) -> str:
    """Settle one ``uncertain`` entry after a person checked the chat by hand (#724).

    ``delivered``: record a receipt (status ``delivered``, ``settled_by`` operator); nothing is
    sent. Otherwise the entry becomes a ``failed`` + ``retryable`` one with a single attempt left,
    so the next sweep's ``retry`` sends it once with its original delivery id. Only ``uncertain``
    entries qualify. Returns a one-line description; raises ``SettleError`` when refused.
    """
    now = time.time() if now is None else now
    with _lock(st.observations):
        data = _read(st.observations)
        entries = data["entries"]
        entry = entries.get(key)
        if not isinstance(entry, dict):
            owed_keys = sorted(k for k, e in entries.items()
                               if isinstance(e, dict) and e.get("status") == "uncertain")
            raise SettleError(f"no observer entry {key!r}; uncertain (settleable) keys: "
                              + (", ".join(owed_keys) or "none"))
        status = entry.get("status")
        if status != "uncertain":
            raise SettleError(f"{key!r} is {status!r}, not 'uncertain': only an uncertain "
                              "entry can be settled")
        for other, rec in entries.items():
            if isinstance(rec, dict) and key in (rec.get("batch") or []):
                raise SettleError(f"{key!r} belongs to the digest {other!r}: settle that key")
        members = [m for m in entry.get("batch") or [] if isinstance(entries.get(m), dict)]
        if delivered:
            entry.update(status="delivered", error="", retryable=False, at=now,
                         delivered_at=now, settled_by="operator", settled_at=now)
            for m in members:
                entries[m].update(status="delivered", error="", at=now)
            result = f"{key}: recorded as delivered (nothing sent)"
        else:
            entry.update(status="failed", retryable=True, at=now, settled_by="operator",
                         settled_at=now, error="operator: not delivered; one retry allowed",
                         attempts=max(0, MAX_ATTEMPTS - 1))
            for m in members:
                if entries[m].get("status") == "uncertain":
                    entries[m]["status"] = "digesting"
            result = (f"{key}: will be sent once by the next sweep with its original "
                      "delivery id")
        _save(st.observations, data)
    return result


# -- the notice ----------------------------------------------------------------


def key_for(loop: dict, number, head: str, event: str, identity: object = "",
            outcome: str = "") -> str:
    """The idempotency key: what fact is this?

    Loop + PR + head + event + an identity for the fact itself. The identity is what makes the
    key honest rather than merely unique: a review id for a verdict, the action for a handoff,
    the stall kind for a stall — so the *same* fact redelivered is one entry, and a genuinely new
    fact at the same head is a new one.

    For an event in ``OUTCOME_KINDS`` the identity alone cannot say it: the same issue at the
    same base is handed to the fixer *or* held, and both are facts. ``outcome`` is that kind and
    is a component of the key — required for those events and one of their listed kinds, so two
    outcomes cannot share a key, whatever identity the caller chose. Any other event takes no
    outcome kind (its key is unchanged), because the registry is the only list of what the key
    treats as structural.
    """
    kinds = OUTCOME_KINDS.get(event)
    if (outcome or "") not in (kinds or ("",)):
        raise ValueError(f"{event} notice: outcome kind {outcome!r} is not one of "
                         f"{kinds}" if kinds else f"{event} notice takes no outcome kind")
    parts = [str(loop.get("id") or loop.get("repo") or "loop"), str(number),
             head or "nohead", event, str(identity or "-")]
    return ":".join(parts + [f"outcome={outcome}"] if outcome else parts)


def claimed_seat(claim: str) -> str:
    """The seat a next-turn clause says was queued, or ``""`` for any other clause.

    The gate scripts word their claim after the turn they tried to arm — "reviewer queued",
    "fixer queued" — because that is what a person needs to know. The name is the seat whose own
    state has to back the claim; without it there is nothing to check, so anything else (``you
    merge``, ``nothing — cleanup attempted``, an adjudicator handoff) reads unchanged.
    """
    match = QUEUED_CLAIM.match(str(claim or ""))
    return match.group(1) if match else ""


def hold_reason(loop: dict, st, seat: str, number, head: str) -> str:
    """Why the loop's own queue says this seat's turn for this PR is held, or ``""``.

    ``gate.block_pr_agent`` *pops* the queue entry when the turn really was committed to the host
    run ledger and *replaces* it with the failure reason when it was not, so for one seat, one
    PR and one head this entry is the single place the two outcomes differ — and reading it is
    read-only and local (no lock, no network, no gh). Only this head counts: a hold recorded for
    an older head is not this turn's, and a queue entry for another reason (waiting for capacity,
    the other seat working this PR) is a real queue, not a hold.

    What it does not prove: a queue that cannot be read at all (a corrupt file — the writers
    publish atomically, so this is the one way an entry goes missing) reads as empty here, as it
    does to every other reader of ``pending.json``. The claim is then left exactly as the
    transition worded it rather than reworded from a guess.
    """
    from . import gate            # lazy: gate imports this module at import time
    if seat not in (loop.get("seats") or {}):
        return ""
    entry = st.queue_items(seat).get(gate.seat_key(loop, number))
    if not isinstance(entry, dict) or entry.get("head") != head:
        return ""
    reason = str(entry.get("reason") or "")
    return reason if reason.startswith(HOLD_PREFIX) else ""


def verified_turn(loop: dict, st, number, head: str, claim: str) -> str:
    """The next-turn clause the loop can back, not the one the caller was handed.

    ``on_queued`` fires on the gate's hold path as well as its success path, so a caller told to
    say "reviewer queued" says it whether or not a run was armed. A held turn becomes "held —
    <reason>"; everything else, including a genuine queue wait, is left exactly as the transition
    worded it.
    """
    seat = claimed_seat(claim)
    reason = hold_reason(loop, st, seat, number, head) if seat else ""
    return f"held — {reason}" if reason else claim


def summarize(loop: dict, event: str, number, head: str, *, outcome: str = "",
              next_turn: str = "", round_no=None, actor: str = "", issue: bool = False,
              outcome_kind: str = "") -> str:
    """The one-line summary of a transition: seat/event, head, outcome, next turn.

    No review body, no diff, no token, no secret — a ping carries the facts a person needs to
    decide whether to look, and the link to look at. Anything longer belongs on the PR.
    """
    emoji, label = EMOJI.get(event, "•"), KIND_LABEL.get((event, outcome_kind))
    # An issue has no head of its own, nor has a repository-level notice (the ready set, #1247):
    # the notice names no head rather than an empty one.
    at = "" if issue or not head else f" `{head[:7]}`"
    ref = f" #{number}" if has_pr(number) else ""      # a main-level notice names no PR
    parts = [f"{emoji} [{loop.get('id')}]{ref}{at} {label or LABEL.get(event, event)}"]
    if outcome:
        parts.append(f" — {outcome}")
    if actor:
        parts.append(f" ({actor})")
    if round_no:
        parts.append(f" · round {round_no}/{loop.get('cap')}")
    if next_turn:
        parts.append(f" · next: {next_turn}")
    return "".join(parts)


def render(loop: dict, event: str, number, head: str, **fields) -> str:
    """The full notice: the summary, then the direct PR link on its own line."""
    return f"{summarize(loop, event, number, head, **fields)}\n{link(loop, number)}"


# How a transition reads inside a digest line: short, in order, outcome only where it matters.
_DIGEST_WORD = {"opened": "opened", "handoff": "fixed", "verdict": "reviewed",
                "approved": "approved", "closed": "closed", "triaged": "triaged",
                "fixing": "handed to fixer", "fixed": "fix posted"}


# An event in ``OUTCOME_KINDS`` reads by its kind where the kind changes the fact (#1879): a
# ``fixing`` notice that was held is not a hand-off, and a digest must not say it was. A
# ``shadow`` notice (#1424) says what the shadow decided, and its merge check's state with it.
_DIGEST_KIND_WORD = {("fixing", "held"): "fix held", ("shadow", "approved"): "shadow approved",
                     ("shadow", "disagrees"): "shadow disagrees",
                     ("shadow", "no-verdict"): "shadow ended with no verdict"}
_MERGE_CHECK_WORD = re.compile(r"merge check: ([a-z ]+)")


def _digest_word(entry: dict) -> str:
    event = str(entry.get("event") or "")
    kind = str(entry.get("outcome_kind") or "")
    if not kind and event == "fixing" and str(entry.get("outcome") or "").startswith("held"):
        kind = "held"   # queued before the kind was recorded: its text is all that says so
    word = _DIGEST_KIND_WORD.get((event, kind)) or _DIGEST_WORD.get(event, event)
    if event == "shadow":
        check = _MERGE_CHECK_WORD.search(str(entry.get("outcome") or ""))
        if check:
            word += f" (merge check: {check.group(1).strip()})"
    if event == "verdict":
        outcome = str(entry.get("outcome") or "").lower()
        if "change" in outcome:
            word += " (changes)"
        elif "approv" in outcome:
            word += " (approve)"
    return word


def render_digest(loop: dict, entries: list) -> str:
    """One compact message for historical transitions, grouped by PR or issue, in order.

    No next-turn advice is carried: a batched transition is history, not live state.
    """
    groups: dict = {}
    for entry in entries:
        event = str(entry.get("event") or "")
        issue = bool(entry.get("issue", event in ISSUE_EVENTS))
        # A number-less entry (an empty ready set) names no PR or issue: group it by event.
        key = (issue, entry.get("number")) if has_pr(entry.get("number")) else (None, event)
        group = groups.setdefault(key, {"words": [], "url": entry.get("url") or ""})
        word = _digest_word(entry)
        if not group["words"] or group["words"][-1] != word:
            group["words"].append(word)
    prs = sum(1 for issue, _ in groups if issue is False)
    issues = sum(1 for issue, _ in groups if issue)
    notices = len(groups) - prs - issues
    counts = []
    if prs:
        counts.append(f"{prs} PR{'s' if prs != 1 else ''}")
    if issues:
        counts.append(f"{issues} issue{'s' if issues != 1 else ''}")
    if notices:
        counts.append(f"{notices} notice{'s' if notices != 1 else ''}")
    window = int((loop.get("observer") or {}).get("digest_min") or 0)
    span = f"last {window}m" if window else "Diaktoros digest"
    lines = [f"🗂 [{loop.get('id')}] {span} — {', '.join(counts)}"]
    for (issue, number), group in list(groups.items())[:DIGEST_LIMIT]:
        if issue is None:  # no PR: the event name is the label, never a PR number or "main"
            lines.append(f"{str(number).replace('_', ' ')} · {group['url']}")
            continue
        label = f"#{number} (issue)" if issue else f"#{number}"
        lines.append(f"{label} {' → '.join(group['words'])} · {group['url']}")
    if len(groups) > DIGEST_LIMIT:
        lines.append(f"…and {len(groups) - DIGEST_LIMIT} more")
    return "\n".join(lines)


def _without_next_turn(text: str) -> str:
    """Queued/retried facts remain historical; a cached instruction is not live state."""
    # A legacy cached digest has its URL later on the same line. Keep that link.
    return re.sub(r" · next: [^\n]*?(?= · https://|\n|$)", "", text)

def base_identity(loop: dict, pr: object) -> str:
    """The configured, same-repo base in PR metadata, or unknown."""
    base = pr.get("base") if isinstance(pr, dict) else None
    if not isinstance(base, dict) or base.get("ref") != loop.get("base"):
        return ""
    sha = base.get("sha")
    repo = base.get("repo")
    if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not isinstance(repo, dict) or repo.get("full_name") != loop.get("repo")):
        return ""
    return sha

def base_tip(loop: dict) -> str:
    """The configured base branch's current commit, read from the ref itself, or unknown."""
    branch = loop["base"]
    path = f"/repos/{loop['repo']}/git/ref/heads/{quote(branch, safe='/')}"
    try:
        ref = gh.api(loop, path)
        obj = ref.get("object") if isinstance(ref, dict) else None
        if (ref.get("ref") == f"refs/heads/{branch}" and isinstance(obj, dict)
                and obj.get("type") == "commit" and isinstance(obj.get("sha"), str)
                and re.fullmatch(r"[0-9a-f]{40}", obj["sha"])):
            return obj["sha"]
    except Exception:  # noqa: S110  unread is unknown: the caller gets no head
        pass
    return ""


def verified_base_sha(loop: dict, pr: object) -> str:
    """Read the exact configured base ref; PR metadata alone is not ref authority."""
    sha = base_identity(loop, pr)
    return sha if sha and base_tip(loop) == sha else ""


def has_pr(number) -> bool:
    """Does this notice name a real PR (or issue)? ``0``, ``None`` and ``""`` mean it does not."""
    return bool(number) and str(number) != "0"


def link(loop: dict, number, issue: bool = False) -> str:
    """Where a notice points: the issue for an issue-side notice, else the PR.

    A notice about no PR (main went red and the merges cannot be named) points at the
    repository, as the weekly report does, never at ``/pull/0``.
    """
    if not has_pr(number):
        return f"https://github.com/{loop['repo']}"
    return gh.issue_url(loop, number) if issue else gh.pr_url(loop, number)


def block_for(loop: dict, event: str, number, head: str, text: str, url: str = "") -> dict:
    """The ``_observer`` block the route prompt renders (``{_observer.message}``).

    Shaped like the ``_loop`` block the seats get, and for the same reason: the gateway renders
    a template against this payload, so everything the message needs must be in here and nothing
    the message must not carry (credentials, diffs) may be.
    """
    return {"event": event, "loop": loop.get("id"),
            "pr": number if has_pr(number) else "", "head": head,
            "url": url or link(loop, number), "at": now_iso(), "message": text}


# -- delivery ------------------------------------------------------------------


def _post(loop: dict, block: dict, tag: str, delivery: str = "", urgent: bool = False) -> tuple:
    """Return (delivered, error, uncertain); a POST without a 2xx may have landed.

    ``delivery`` is the id this notice was issued with. A caller sending a notice for the first
    time leaves it empty and gets a fresh one from ``routes.fire``; a caller re-sending one
    logical delivery passes the id it used before, so the gateway's idempotency window can
    recognise it.
    """
    cfg = loop.get("observer") or {}
    urgent = bool(urgent and cfg.get("urgent_route"))
    route = (cfg.get("urgent_route") if urgent else cfg.get("route")) or ""
    contract = route_contract(loop, urgent)
    if _target(loop, urgent) is None:
        return False, (f"route {route!r} is missing from the gateway's subscriptions, or has no "
                       f"secret/url, or violates the observer delivery-only contract"), False
    payload = {"repository": {"full_name": loop["repo"]}, "_observer": block}
    if routes.fire(route, "pull_request", payload, tag, loop.get("host"), expected=contract,
                   delivery=delivery):
        return True, "", False
    return False, "POST result unverified; manual reconciliation required (not automatically retried)", True


def _claim(entry: dict) -> dict:
    """``entry`` as a ``pending`` claim of this writer: one whose sender marks ``posting_at``
    before its POST (see :data:`POSTING_MARKED`). Every claim is written through here. A claim is
    a new attempt whose POST has not begun, so an earlier attempt's ``posting_at`` is dropped
    (#1968): kept, it would make a claim killed before its own mark look as if it had posted.
    So is ``manual_resend``: only :func:`resend` sets it, on its own claim (#2611). Each claim
    gets its own ``claim`` id, which its sender's mark and receipt must match: a late sender
    whose stale claim was taken over writes nothing on the new one (#2611 review, F1)."""
    fresh = {k: v for k, v in entry.items() if k not in ("posting_at", "manual_resend")}
    return {**fresh, "status": "pending", POSTING_MARKED: True, "claim": uuid.uuid4().hex}


def _ours(entry, claim: str) -> bool:
    """Is ``entry`` still the ``pending`` claim ``claim`` (its sender's), not one taken over?"""
    return (isinstance(entry, dict) and entry.get("status") == "pending"
            and str(entry.get("claim") or "") == claim)


def _quarantine(entries: dict, entry: dict, error: str) -> None:
    """Make a claim the sweep will not resend, and a digest's waiting members, ``uncertain``: the
    one state ``settle`` accepts and ``owed_entries`` lists (#1320, #1970). Members are
    ``digesting``, or ``queued`` again after a pre-POST failure, which ``flush`` never rebuilds
    under a ``failed`` digest key."""
    entry["status"] = "uncertain"
    entry["error"] = error
    for member in entry.get("batch") or []:
        record = entries.get(member)
        if isinstance(record, dict) and record.get("status") in ("digesting", "queued"):
            record["status"] = "uncertain"


def _never_posted(entry: dict) -> bool:
    """Does this ``pending`` claim prove its POST never began? Only when a sender that marks the
    POST wrote it (#1319) and it carries no mark (#1314)."""
    return entry.get(POSTING_MARKED) is True and not entry.get("posting_at")


def _mark_posting(st, key: str, claim: str) -> bool:
    """Record, just before the POST, that this claim's POST is starting (#1314). A stale claim
    without the mark provably never reached the gateway, so ``retry`` may send it; one with the
    mark may have, so it stays uncertain, as does a legacy claim written without
    :data:`POSTING_MARKED` (#1319). False: the claim is gone, no longer pending, or no longer
    ``claim``, this sender's (``_ours``)."""
    with _lock(st.observations):
        data = _read(st.observations)
        entry = data["entries"].get(key)
        if not _ours(entry, claim):
            return False
        entry["posting_at"] = time.time()
        _save(st.observations, data)
    return True


def _receipt(st, key: str, claim: str, delivered: bool, error: str = "",
             uncertain: bool = False) -> None:
    """Record how claim ``claim``'s delivery ended, and free the members of a digest batch when
    it lands. Nothing when the entry is no longer that claim (``_ours``)."""
    with _lock(st.observations):
        data = _read(st.observations)
        entry = data["entries"].get(key)
        if not _ours(entry, claim):
            return
        entry["status"] = "delivered" if delivered else "uncertain" if uncertain else "failed"
        # Only a known pre-POST failure is safe to replay. Old writer versions
        # recorded ambiguous POST failures as `failed` without this evidence.
        entry["retryable"] = not delivered and not uncertain
        entry["at"] = time.time()
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["error"] = "" if delivered else (error or "delivery failed")
        if delivered:
            entry["delivered_at"] = entry["at"]
            for member in entry.get("batch") or []:
                record = data["entries"].get(member)
                if isinstance(record, dict):
                    record["status"] = "delivered"
                    record["at"] = entry["at"]
                    record["error"] = ""
        elif entry.get("batch"):
            # A possibly accepted batch must keep members attached, not queue duplicates.
            for member in entry.get("batch") or []:
                record = data["entries"].get(member)
                if isinstance(record, dict) and record.get("status") == "digesting":
                    record["status"] = "uncertain" if uncertain else "queued"
        _save(st.observations, data)


def notify(loop: dict, st, event: str, number, head: str = "", *, identity: object = "",
           outcome: str = "", next_turn: str = "", round_no=None, actor: str = "",
           base_sha: str = "", issue: bool | None = None, outcome_kind: str = "",
           strict: bool = False) -> bool:
    """Send one notice about one transition. Best effort, never fatal, never a gate.

    ``outcome`` is the text the notice shows; ``outcome_kind`` is the word the idempotency key
    carries for an event in ``OUTCOME_KINDS`` (see :func:`key_for`). An event that needs one and
    gets none, or a kind it does not list, sends nothing and logs why.

    Returns ``True`` only when *this* call got a receipt. Every other outcome — no destination,
    muted, filtered out, already recorded, batched for a digest, or a POST that failed — logs
    and returns ``False``, because a caller in the middle of a handoff must not have to care.

    ``strict``: a failure before the notice's ledger entry is written raises
    :class:`NotRecorded` instead (#2902). Every ``False`` above is then settled: a deliberate
    no-send, or an entry the sweep retries. Only a caller that keeps its event to send again
    asks for it.
    """
    recorded = False
    try:
        reason = configured(loop)
        if reason:
            log(f"observer: no notice for {event} #{number} — {reason}")
            return False
        if not subscribes(loop, event):
            log(f"observer: {event} is not in the feed for #{number} — not sent")
            return False

        # The caller's next turn is a claim, not evidence: the gate's hold path calls on_queued
        # too. Put a "queued" claim to the queue the gate just wrote before it reaches a phone.
        if issue is None:
            issue = event in ISSUE_EVENTS
        turn = verified_turn(loop, st, number, head, next_turn)
        summary = summarize(loop, event, number, head, outcome=outcome, next_turn=turn,
                            round_no=round_no, actor=actor, issue=issue, outcome_kind=outcome_kind)
        url = link(loop, number, issue)
        text = f"{summary}\n{url}"
        key = key_for(loop, number, head, event, identity, outcome_kind)
        urgent = is_urgent(event, outcome, outcome_kind)
        queued = bool((loop.get("observer") or {}).get("digest_min")) and not urgent
        tag = f"{event}-{number}"
        # Minted here rather than at POST time so the ledger can hold it: this notice's retries are
        # the same logical delivery and must present the same id (see routes.fire). A digest member
        # is not itself a delivery — its digest is — so it carries no id of its own.
        delivery = "" if queued else routes.delivery_id(tag)
        claim = _record(st.observations, key, {
            "event": event, "number": number, "head": head, "identity": str(identity or ""),
            "summary": summary, "base_sha": base_sha, "issue": bool(issue),
            "outcome": str(outcome or "")[:200], "urgent": urgent,
            "outcome_kind": str(outcome_kind or ""), "message": text, "url": url,
            "attempts": 0, "error": ""}, queued, delivery)
        if claim is None:
            return False
        recorded = True
        if queued:
            log(f"observer: queued {event} #{number} for the next digest")
            return False
        return _deliver(loop, st, (key, claim), text, tag, event, number, head, delivery, url,
                        urgent)
    except Exception as exc:
        log(f"observer: {event} notice for #{number} failed: {type(exc).__name__}: {exc}")
        if strict and not recorded:
            raise NotRecorded(f"{type(exc).__name__}: {exc}") from exc
        return False


def _record(path, key: str, entry: dict, queued: bool, delivery: str) -> str | None:
    """Write ``notify``'s new ledger entry: queued for a digest, or claimed for ``delivery``. Its
    claim id ("" when queued), or None after logging that ``key`` is already recorded."""
    now = time.time()
    with _lock(path):
        data = _read(path)
        _prune(data, now)
        prior = data["entries"].get(key)
        if isinstance(prior, dict):
            log(f"observer: {entry['event']} #{entry['number']} at {(entry['head'] or '')[:7]} "
                f"is already recorded ({prior.get('status')}) — not sending it twice")
            _save(path, data)
            return None
        entry = {"status": "queued" if queued else "pending", **entry, "at": now}
        if queued:
            entry["queued_at"] = now
        else:
            entry = {**_claim(entry), "delivery": delivery}
        data["entries"][key] = entry
        _save(path, data)
        return "" if queued else entry["claim"]


def _deliver(loop: dict, st, claimed: tuple, text: str, tag: str, event: str, number, head: str,
             delivery: str = "", url: str = "", urgent: bool = False) -> bool:
    """POST one rendered notice and record the receipt. The claim already exists in the ledger:
    ``claimed`` is its ``(key, claim id)``."""
    key, claim = claimed
    if event == "approved" and " · next: you merge" in text:
        # An approval can be dismissed between the gate's check and this POST. A merge
        # instruction is justified only by the same review id at the live open head.
        with _lock(st.observations):
            entry = _read(st.observations)["entries"].get(key) or {}
        current = gh.pr(loop, number)
        reviews = gh.reviews(loop, number) if (isinstance(current, dict)
            and current.get("number") == number and current.get("state") == "open"
            and (current.get("head") or {}).get("sha") == head) else None
        # Re-evaluate the latest verdict at delivery time, not merely whether the original
        # approval is still present. A later rejection on this same head supersedes it.
        from . import gate
        latest = (gate.latest_effective_review_at_head(reviews, loop, head)
                  if isinstance(reviews, list) else None)
        # A fixer push may be quarantined after the gate checked the ledger,
        # including during these live reads. Check immediately before delivery;
        # on an unreadable ledger, omit the instruction rather than guessing.
        try:
            from . import config
            from .run_supervisor import Supervisor
            ledger = config.host_path("ledger")
            held = ledger.exists() and Supervisor(ledger).post_write_hold(loop["repo"], number)
        except Exception:
            held = True
        if not (not held and entry.get("base_sha")
                and entry["base_sha"] == verified_base_sha(loop, current)
                and latest and gh.review_state(latest) == "APPROVED"
                and str(latest.get("id")) == entry.get("identity")):
            text = _without_next_turn(text)
    if not _mark_posting(st, key, claim):
        log(f"observer: {event} #{number} claim is no longer pending — not sent")
        return False
    delivered, error, uncertain = _post(loop, block_for(loop, event, number, head, text, url),
                                        tag, delivery, urgent)
    _receipt(st, key, claim, delivered, error, uncertain)
    if delivered:
        log(f"observer: notified {event} #{number} at {(head or '')[:7]}")
    else:
        log(f"observer: {event} #{number} not verified ({error})")
    return delivered


# -- the weekly report (#658) ---------------------------------------------------

REPORT_CHARS = 3500          # under Telegram's 4096 per message, with room for the link


def weekly_due(spec: str, now: float) -> float | None:
    """The latest scheduled instant at or before ``now`` for ``mon 09:00`` (UTC), as an epoch;
    None for an unreadable spec. The report it sends covers the seven days before it."""
    try:
        day, clock = config.check_weekly_report(spec).split()
    except ValueError:
        return None
    hour, minute = (int(part) for part in clock.split(":"))
    current = datetime.fromtimestamp(now, timezone.utc)
    at = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    at -= timedelta(days=(current.weekday() - config.WEEKDAYS.index(day)) % 7)
    if at > current:
        at -= timedelta(days=7)
    return at.timestamp()


def report_claimed(loop: dict, st, identity: str) -> bool:
    """Is the weekly report for this window already in the observer ledger (in any state)?"""
    with _lock(st.observations):
        entry = _read(st.observations)["entries"].get(key_for(loop, 0, "", "report", identity))
    return isinstance(entry, dict)


def send_report(loop: dict, st, identity: str, text: str) -> bool:
    """Send one weekly report, once per ``identity`` (the window's end, ISO).

    The loop's opt-in is ``observer.weekly_report`` itself, so the ``events`` filter and the
    digest do not apply: it is never batched. Claimed in the observer ledger before the POST,
    like a notice, so a second sweep, a restart or a concurrent run finds the claim and sends
    nothing; a definite failure is retried by :func:`retry`, an unverified one is left for the
    operator. Returns True only when this call got a receipt. Never raises."""
    try:
        reason = configured(loop)
        if reason:
            log(f"observer: no weekly report — {reason}")
            return False
        if len(text) > REPORT_CHARS:
            text = text[:REPORT_CHARS].rsplit("\n", 1)[0] + "\n… (cut; `hermes dk report` has it all)"
        url = f"https://github.com/{loop['repo']}"
        key = key_for(loop, 0, "", "report", identity)
        tag = f"report-{loop.get('id')}"
        delivery = routes.delivery_id(tag)
        with _lock(st.observations):
            data = _read(st.observations)
            _prune(data, time.time())
            if isinstance(data["entries"].get(key), dict):
                _save(st.observations, data)
                return False
            data["entries"][key] = _claim({"event": "report", "number": 0,
                                    "head": "", "identity": identity, "summary": text[:200],
                                    "base_sha": "", "issue": False, "outcome": "",
                                    "urgent": False, "message": text, "url": url,
                                    "delivery": delivery, "attempts": 0, "error": "",
                                    "at": time.time()})
            claim = data["entries"][key]["claim"]
            _save(st.observations, data)
        block = {"event": "report", "loop": loop.get("id"), "pr": "", "head": "", "url": url,
                 "at": now_iso(), "message": text}
        if not _mark_posting(st, key, claim):
            return False
        delivered, error, uncertain = _post(loop, block, tag, delivery)
        _receipt(st, key, claim, delivered, error, uncertain)
        log(f"observer: weekly report {identity} " + ("delivered" if delivered else
                                                      f"not verified ({error})"))
        return delivered
    except Exception as exc:
        log(f"observer: weekly report failed: {type(exc).__name__}: {exc}")
        return False


def retry(loop: dict, st) -> int:
    """Retry only definite pre-POST failures; quarantine stale claims as uncertain.

    Called by the watchdog sweep. Bounded by ``MAX_ATTEMPTS``; a destination that stays broken
    leaves its entries visible in ``status`` rather than retrying for ever, and nothing here
    touches a seat, a lock or the queue.
    """
    try:
        if configured(loop):
            return 0                     # muted or unconfigured: retrying would defeat the point
        now = time.time()
        with _lock(st.observations):
            data = _read(st.observations)
            for entry in data["entries"].values():
                if (isinstance(entry, dict) and entry.get("status") == "failed"
                        and entry.get("retryable") is not True):
                    entry["status"] = "uncertain"
                    entry["error"] = "legacy failure has unknown POST outcome; reconcile manually"
            _prune(data, now)
            pending = []
            for key, entry in data["entries"].items():
                if not isinstance(entry, dict):
                    continue
                status = entry.get("status")
                if (status == "failed" and entry.get("retryable") is True
                        and int(entry.get("attempts") or 0) < MAX_ATTEMPTS):
                    pending.append((key, dict(entry)))
                elif status == "failed" and entry.get("retryable") is True and entry.get("batch"):
                    # #1970: a digest whose last allowed attempt failed before its POST. Left
                    # `failed`, its members stay `queued` for ever; settle it like #1320's.
                    _quarantine(data["entries"], entry,
                                       "the POST failed before it began on its last attempt; settle it")
                elif (status == "pending" and now - float(entry.get("at") or 0) > STALE_CLAIM_S
                        and _never_posted(entry)
                        and (int(entry.get("attempts") or 0) < MAX_ATTEMPTS
                             or not entry.get("batch"))):
                    # #1314: the sender stopped before the POST began (no posting mark), so the
                    # gateway never saw it: a definite pre-POST failure, resent like one. A
                    # legacy claim, written before senders marked the POST, proves nothing and
                    # falls to the uncertain branch below (#1319).
                    # `attempts` counts POSTs and `_receipt` counts the resend's, so the sweep
                    # does not add one here (the failed-retryable branch above does the same).
                    entry.update(status="failed", retryable=True,
                                 error="the sender stopped before the POST; resending")
                    # A digest's members stay `digesting`: the resent batch carries them.
                    # #2611: a manual resend's claim may be past the cap; it never reached its
                    # POST, so it is resent once (the sweep's own claim drops the flag).
                    if (int(entry.get("attempts") or 0) < MAX_ATTEMPTS
                            or entry.get("manual_resend")):
                        pending.append((key, dict(entry)))
                elif status == "pending" and now - float(entry.get("at") or 0) > STALE_CLAIM_S:
                    # #1320: this also takes a digest's pre-POST claim already at the cap. It is
                    # not resent, so its members must not stay `digesting`: claim and members
                    # become `uncertain`, the one state `settle` accepts and `owed_entries` lists.
                    _quarantine(data["entries"], entry,
                                       "sender died before receipt; POST outcome unknown; reconcile manually"
                                       if not _never_posted(entry) else
                                       "sender stopped before the POST on its last attempt; settle it")
            pending = [(key, {**_claim(entry), "at": now}) for key, entry in pending]
            data["entries"].update(pending)
            _save(st.observations, data)
    except Exception as exc:
        log(f"observer retry scan failed: {type(exc).__name__}: {exc}")
        return 0
    return _resend(loop, st, pending, now)


def resend(loop: dict, st, key: str) -> bool:
    """Send one notice whose POST definitely failed again, now, at a person's request (#2501
    review, F7): only a ``failed`` entry marked ``retryable`` (it never reached the gateway, so
    no copy can land twice), not a digest's, and whatever its attempts, so a route fixed after
    ``retry`` gave up still gets it. An ``uncertain`` one is never replayed. True if delivered.
    Its claim is marked ``manual_resend`` so that, killed before its POST past the cap, the next
    sweep still resends it once (#2611)."""
    now = time.time()
    with _lock(st.observations):
        data = _read(st.observations)
        entry = data["entries"].get(key)
        if (not isinstance(entry, dict) or entry.get("status") != "failed"
                or entry.get("retryable") is not True or entry.get("batch")):
            return False
        data["entries"][key] = claim = {**_claim(entry), "at": now, "manual_resend": True}
        _save(st.observations, data)
    return _resend(loop, st, [(key, claim)], now) == 1


def _resend(loop: dict, st, pending: list, now: float) -> int:
    """Send each entry ``retry`` claimed again (``pending``: ``(key, entry)``); how many were
    delivered."""
    sent = 0
    for key, entry in pending:
        text = _without_next_turn(str(entry.get("message") or ""))
        if not text:
            continue
        tag = f"retry-{entry.get('event')}-{entry.get('number')}"
        # A retry is the *same* logical delivery, so it re-presents the id the claim was issued
        # with: if the first attempt did reach the gateway after all, the header makes the retry a
        # duplicate of one notice rather than a second copy of it. A claim written before the loop
        # recorded ids (a legacy ledger) has none, and gets a fresh one — it can only be a notice
        # whose first attempt the loop has already ruled out as delivered.
        delivery = str(entry.get("delivery") or routes.delivery_id(tag))
        # Built by hand rather than through block_for: a digest batch has no single PR, and a
        # synthesized link to "pull/" would be worse than no link at all.
        block = {"event": entry.get("event") or "notice", "loop": loop.get("id"),
                 "pr": entry.get("number") or "", "head": entry.get("head") or "",
                 "url": entry.get("url") or "", "at": now_iso(), "message": text}
        if entry.get("batch"):
            block["count"] = len(entry["batch"])
        if not _mark_posting(st, key, entry["claim"]):
            continue
        delivered, error, uncertain = _post(loop, block, tag, delivery,
                                            bool(entry.get("urgent")))
        _receipt(st, key, entry["claim"], delivered, error, uncertain)
        if delivered:
            sent += 1
            log(f"observer: retried {entry.get('event')} #{entry.get('number')} — delivered")
        else:
            log(f"observer: retry failed for {entry.get('event')} #{entry.get('number')}: {error}")
    return sent


def flush(loop: dict, st, wait_s: int = 0) -> bool:
    """Send one compact digest for the transitions that are queued for a batch.

    ``wait_s`` is the batching window (``digest_min``), passed by the caller so the sweep owns
    the cadence: with no scheduled watchdog there is no flush, which is why the digest is
    documented as "batched until the next sweep" rather than "batched for N minutes".
    """
    try:
        reason = configured(loop)
        if reason:
            return False
        path = st.observations
        now = time.time()
        members: list = []
        text = ""
        key = ""
        with _lock(path):
            data = _read(path)
            _prune(data, now)
            queued = sorted((k for k, e in data["entries"].items()
                             if isinstance(e, dict) and e.get("status") == "queued"),
                            key=lambda k: data["entries"][k].get("queued_at") or 0)
            if not queued:
                return False
            oldest = float(data["entries"][queued[0]].get("queued_at") or now)
            if now - oldest < wait_s:
                return False
            key = key_for(loop, "-", "", DIGEST_EVENT, queued[0])
            prior = data["entries"].get(key)
            if isinstance(prior, dict) and prior.get("status") in {"pending", "uncertain", "delivered", "failed"}:
                return False
            members = [data["entries"][k] for k in queued]
            text = render_digest(loop, members)
            tag = f"digest-{len(members)}"
            delivery = routes.delivery_id(tag)
            data["entries"][key] = _claim({"event": DIGEST_EVENT, "number": "",
                                    "head": "", "identity": queued[0], "summary": "",
                                    "message": text, "url": "", "batch": queued,
                                    "delivery": delivery,
                                    "attempts": int(prior.get("attempts") or 0) if isinstance(prior, dict) else 0,
                                    "error": "", "at": now, "queued_at": oldest})
            for member in queued:
                data["entries"][member]["status"] = "digesting"
            claim = data["entries"][key]["claim"]
            _save(path, data)

        if not _mark_posting(st, key, claim):
            return False
        delivered, error, uncertain = _post(loop, {"event": DIGEST_EVENT, "loop": loop.get("id"),
                                        "count": len(members), "at": now_iso(), "message": text},
                                 tag, delivery)
        _receipt(st, key, claim, delivered, error, uncertain)
        if delivered:
            log(f"observer: digest of {len(members)} transition(s) delivered")
        else:
            log(f"observer: digest could not be delivered ({error}) — members left queued")
        return delivered
    except Exception as exc:
        log(f"observer digest failed: {type(exc).__name__}: {exc}")
        return False
