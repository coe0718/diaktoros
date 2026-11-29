"""The watchdog's GitHub health check: can the sweep read GitHub, as whom, for how long.

Moved from ``scripts/watchdog.py`` unchanged (#1349): the read alert on #54's cadence, the
token-expiry warning, a gate's last failed read, the budget-spent sweep, and settling it all
once the sweep's per-PR reads are in.
"""

from __future__ import annotations

import json
import re
import time

from diaktoros import config, gh, run_supervisor, watch_mode
from diaktoros.gate import failures as gate_failures
from diaktoros import state as state_mod

# A 401/403 is a verdict about the token and alerts at once; a 5xx or no answer at all can be a
# blip, so it alerts once reads have failed this many sweeps in a row.
READ_FAILURE_SWEEPS = 3
EXPIRY_WARN_DAYS = 7
EXPIRY_WARN_EVERY_SEC = 86400


def budget_spent_line(where: str, budget: float, exc: BaseException) -> str:
    return (f"⚠️ Diaktoros {where} watchdog stopped: the sweep ran out of its {budget:g}s "
            f"budget — GitHub reads were slow or did not answer ({exc}); the rest of this run "
            f"was skipped, and the next sweep starts fresh")


def sweep_budget_spent(loop: dict, st: state_mod.LoopState, budget: float,
                       exc: BaseException) -> list[str]:
    """A sweep that ran out of its budget is a failed-read sweep in #54's sense — but not proof
    that GitHub gave no answer: thirty slow, answered reads spend it just as surely. So it is
    counted in the health check's ``github_read`` record, described as what it is ("ran out of
    time"), and said like any failure short of a 401/403: after ``READ_FAILURE_SWEEPS`` sweeps
    in a row, then once per cooldown (alert key ``read:slow``). Its end is said once by the
    health check ("GitHub reads work again")."""
    now = watch_mode.now()
    watch = st.watch()
    record = watch.get("github_read") if isinstance(watch.get("github_read"), dict) else {}
    sweeps = record["sweeps"] + 1 if type(record.get("sweeps")) is int else 1
    since = watch_mode.valid_clock(record.get("since"), now) or now
    login = str(loop.get("read_token") or "the read token")
    record = {**record, "sweeps": sweeps, "since": since, "status": None, "login": login,
              "error": gh.one_line(f"the sweep ran out of its {budget:g}s budget "
                                   f"(reads slow or unanswered): {exc}", 200)}
    cooldown = 0.0 if watch_mode.TEST else float(loop.get("cooldown_h") or 6) * 3600
    lines = []
    if sweeps >= READ_FAILURE_SWEEPS and watch_mode.alert_due(watch, "read:slow", now, cooldown):
        record["alerted"] = True
        lines.append(budget_spent_line(f"[{loop.get('id', '?')}] {loop.get('repo', '')}".rstrip(),
                                       budget, exc)
                     + f" — reading as {login} ({sweeps} sweep(s) in a row since "
                       f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(since))})")
    watch["github_read"] = record
    st.watch_save(watch)
    st.note(f"run: stopped — the sweep ran out of its {budget:g}s budget ({sweeps} sweep(s))")
    return lines


def live_turn(loop: dict, number: int, head: str, seat: str) -> bool:
    """Whether ``seat``'s turn on this PR head is queued or running in the run ledger: one of
    ``run_supervisor.NOT_ENDED``. An ``uncertain`` turn is not one, nor is a ledger that is
    absent or cannot be read (unknown is never live). The sweep's stall scan and its
    failed-read alert both ask this (#1503, #1959)."""
    from diaktoros.run_supervisor import views
    state = views.turn_state(config.host_path("ledger"), loop["repo"], number, head, seat)
    return state in run_supervisor.NOT_ENDED


# The gate whose failed PR read a queued turn can cover (#1959), and that turn's seat. Only the
# reviewer gate: its event asks for the one review a live reviewer turn at the head will give.
# A read failed under an App-ingress loop is recorded as ``gate_app.py``, which does not say
# which gate it ran, so it is always alerted.
COVERED_GATE, COVERED_SEAT = "gate_reviewer.py", "reviewer"
# Where the sweep keeps the failure a live turn covered, so a later sweep can tell a covering
# turn that then succeeded (the review was given: stay quiet) from one that did not (alert).
COVERED_KEY = "gate_failure_covered"


def covered_read(loop: dict, failure: dict, heads: dict | None) -> tuple[int, str] | None:
    """``(pr, head)`` when a gate's failed read cost nothing (#1959): a GET of ``/pulls/N`` by
    the reviewer gate, for an event that only asks for a review (``gate.REVIEW_ACTIONS``), while
    a reviewer turn is queued or running in the run ledger at PR N's current head (``heads``:
    PR number -> head SHA), so the event it dropped would only have found that turn. None
    otherwise — a write, another gate, an event that does something else or is not recorded
    (``edited`` records a base retarget and starts its own fresh review; ``closed`` cleans up),
    a path that names no PR, a head that is not known, no live turn, a turn at an older head,
    or a ledger that cannot be read (unknown is never covered): those are alerted as before.
    Nor while the fixer's seat still holds PR N (:func:`fixer_holds`): a ``review_requested``
    from the fixer side is also the handoff that frees that seat (``scripts/gate_reviewer.py``),
    and the dropped event did not free it, so the queued reviewer turn may be waiting on the
    very release that was lost."""
    from diaktoros import gate
    if ((failure.get("method") or "GET") != "GET" or not heads
            or failure.get("where") != COVERED_GATE
            or failure.get("event") not in gate.REVIEW_ACTIONS):
        return None
    number = re.search(r"/pulls/(\d+)$", str(failure.get("path") or ""))
    head = heads.get(int(number.group(1))) if number else None
    if (not head or fixer_holds(loop, int(number.group(1)))
            or not live_turn(loop, int(number.group(1)), head, COVERED_SEAT)):
        return None
    return int(number.group(1)), head


def fixer_holds(loop: dict, number: int) -> bool:
    """Whether the fixer's seat holds PR ``number`` (an unexpired claim in the lock ledger), or
    that cannot be read: unknown counts as held, so it never covers a failed read (#1959).
    ``live_locks`` reads a ledger it cannot parse as empty (``_load``), so this reads locks.json
    once itself (:func:`_fixer_entries`) and judges the claims of that same snapshot with
    ``live_entries``, ``live_locks``' own rule: a second read could find a file corrupted after
    the check (#2680). It writes nothing, because ``explain`` asks it too."""
    from diaktoros import gate
    try:
        st = state_mod.state_for(loop)
        entries = _fixer_entries(st.locks)
        if entries is None:
            return True
        held = st.live_entries("fixer", entries)
    except Exception:
        return True
    return gate.seat_key(loop, number) in held


def _fixer_entries(path) -> dict | None:
    """The fixer's claims in the lock ledger at ``path``, from one read, or None when the file
    is present but cannot be read as a ledger (#2680): it will not read or parse, is not a
    mapping, or its fixer entry is not a mapping. An absent or empty (whitespace-only) file is
    a ledger with no claims, ``{}``. Only this read-only question is strict: the gate and the
    drain keep reading such a file as empty (and ``active`` heals it), so this decides only
    that a failed read is alerted."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except Exception:
        return None
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    entries = data.get("fixer", {})
    return entries if isinstance(entries, dict) else None


def covered_done(loop: dict, failure: dict, watch: dict) -> tuple[int, str] | None:
    """``(pr, head)`` when an earlier sweep found this failure covered (:data:`COVERED_KEY`)
    and that turn has since succeeded: the review the dropped event asked for was given. None
    when it failed, was cancelled, is uncertain, or the ledger cannot be read."""
    from diaktoros.run_supervisor import views
    kept = watch.get(COVERED_KEY)
    if (not isinstance(kept, dict) or kept.get("at") != failure.get("at")
            or type(kept.get("pr")) is not int or not isinstance(kept.get("head"), str)):
        return None
    state = views.turn_state(config.host_path("ledger"), loop["repo"], kept["pr"],
                             kept["head"], COVERED_SEAT)
    return (kept["pr"], kept["head"]) if state == "succeeded" else None


def read_cover(loop: dict, failure: dict, heads: dict | None,
               watch: dict) -> tuple[str, tuple[int, str]] | None:
    """The one rule the sweep and ``explain`` share (#1959): ``("live", (pr, head))`` while a
    reviewer turn at the head covers the failed read, ``("done", (pr, head))`` once the turn
    an earlier sweep saw covering it has succeeded, else None (alert)."""
    if (cover := covered_read(loop, failure, heads)):
        return "live", cover
    if (done := covered_done(loop, failure, watch)):
        return "done", done
    return None


def covered_note(kind: str, covered: tuple[int, str]) -> str:
    """What a covered failed read cost: nothing. ``explain`` says it; the sweep stays quiet."""
    if kind == "done":
        return (f"harmless: a later event's read failed; the {COVERED_SEAT} turn at "
                f"{covered[1][:7]} that covered it has succeeded")
    return (f"harmless: a later event's read failed; the {COVERED_SEAT} turn queued at "
            f"{covered[1][:7]} is unaffected")


def parse_expiry(value: str) -> float | None:
    """GitHub's expiry header (``2026-10-01 12:00:00 UTC``, or a numeric offset) as epoch."""
    return gh.parse_token_expiry(value)


READ_ALERT = "cannot read GitHub as {who}"   # the health alert's opening words


class Health:
    """What this sweep's health check found, as data rather than wording.

    ``alerted`` — the read alert fired this sweep (so a per-read line would repeat it);
    ``failing`` — one of the reads it covers failed this sweep. Recovery is not announced
    here: :func:`settle_health` does that once the sweep's other reads are in.
    """

    def __init__(self, lines: list[str], who: str, alerted: bool, failing: bool):
        self.lines, self.who, self.alerted, self.failing = lines, who, alerted, failing


def _read_failed(loop: dict, watch: dict, now: float, who: str, error: str,
                 status: int | None, skipped: str) -> tuple[list[str], bool]:
    """Count one failed sweep and alert on #54's cadence (401/403 at once, anything else after
    ``READ_FAILURE_SWEEPS`` sweeps in a row, re-raised every cooldown). ``(lines, alerted)``."""
    header = f"[{loop['id']}] {loop['repo']}"
    cooldown = 0.0 if watch_mode.TEST else float(loop.get("cooldown_h") or 6) * 3600
    record = watch.get("github_read") if isinstance(watch.get("github_read"), dict) else {}
    sweeps = record["sweeps"] + 1 if type(record.get("sweeps")) is int else 1
    since = watch_mode.valid_clock(record.get("since"), now) or now
    record = {**record, "sweeps": sweeps, "since": since, "error": error[:200],
              "status": status, "login": who}
    lines: list[str] = []
    if status in (401, 403) or sweeps >= READ_FAILURE_SWEEPS:
        if watch_mode.alert_due(watch, f"read:{status or 'none'}", now, cooldown):
            record["alerted"] = True
            hint = gh.failure_hint(status)
            lines.append(
                f"⚠️ Diaktoros {header}: {READ_ALERT.format(who=who)}: {error}"
                f"{f' — {hint}' if hint else ''} ({sweeps} sweep(s) since "
                f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(since))}). "
                + skipped + "route self-heal and notices continue.")
    watch["github_read"] = record
    return lines, bool(lines)


def _outage_like(error: str) -> bool:
    """A failed read that says GitHub (or the token) is the problem, not this one resource:
    401/403, a 5xx, or no HTTP answer at all."""
    status = gh.status_of(error)
    if status is None:
        return "invalid" not in error and "exceeds" not in error
    return status in (401, 403) or status >= 500


def _pr_list(failures: list[tuple[int, str]]) -> str:
    """Every failed PR, by number: the first three with their reason, the rest as numbers."""
    listed = "; ".join(f"#{n}: {gh.one_line(e, 120)}" for n, e in failures[:3])
    rest = [f"#{n}" for n, _ in failures[3:]]
    return listed + (f"; also {', '.join(rest)}" if rest else "")


def settle_health(loop: dict, watch: dict, now: float, health: Health,
                  pr_failures: list[tuple[int, str]]) -> tuple[list[str], set[int]]:
    """After the sweep's per-PR reads: outage-like per-PR failures count as a failed read
    (same cadence, same alert, naming every one of those PRs); "reads work again" is said only
    when *every* read this sweep made succeeded. ``(lines, covered)`` — the PRs the alert
    named, which therefore need no line of their own."""
    if health.failing:
        return [], set()
    outage = [(n, e) for n, e in pr_failures if _outage_like(e)]
    if outage:
        said, alerted = _read_failed(
            loop, watch, now, health.who,
            gh.one_line(f"PR review read: {_pr_list(outage)}", 1000),
            gh.status_of(outage[0][1]),
            "Those PRs' stall checks are skipped (nothing guessed); ")
        return said, ({n for n, _ in outage} if alerted else set())
    if pr_failures:
        return [], set()                 # not healthy yet, and not an outage: no recovery
    record = watch.get("github_read") if isinstance(watch.get("github_read"), dict) else {}
    lines = []
    if record.get("alerted"):
        lines.append(f"✅ Diaktoros [{loop['id']}] {loop['repo']}: GitHub reads work again as "
                     f"{health.who} (after {record.get('sweeps', '?')} failed sweep(s))")
    watch.pop("github_read", None)
    marks = watch.get("github_alerts")
    if isinstance(marks, dict):
        for key in [k for k in marks if k.startswith("read:")]:
            marks.pop(key)
    return lines, set()


def github_health(loop: dict, st: state_mod.LoopState, watch: dict, now: float,
                  armed: bool | None, armed_error: str, listing_error: str = "",
                  heads: dict | None = None) -> list[str]:
    """The health check with nothing else read this sweep (see :func:`read_health`)."""
    health = read_health(loop, st, watch, now, armed, armed_error, listing_error, heads)
    return health.lines + settle_health(loop, watch, now, health, [])[0]


def read_health(loop: dict, st: state_mod.LoopState, watch: dict, now: float,
                armed: bool | None, armed_error: str, listing_error: str = "",
                heads: dict | None = None) -> Health:
    """Can this sweep read GitHub at all, as whom, and for how much longer?

    Runs every armed-or-unknown sweep, before anything that needs GitHub. Blindness is said out
    loud (with the login and HTTP status), re-raised every cooldown until reads work, and its
    end is said once (by :func:`settle_health`, after the sweep's per-PR reads). Also surfaces
    a gate's last failed read, which otherwise reached only the gateway's stderr while the
    event it could not verify was dropped as "unavailable".
    """
    lines: list[str] = []
    header = f"[{loop['id']}] {loop['repo']}"
    configured = str(loop.get("read_token") or "the read token")
    probe = gh.auth_probe(loop)
    who = (probe.data.get("login") if isinstance(probe.data, dict) else None) or configured

    error, status = "", None
    if probe.error:
        error, status = probe.error, probe.status if probe.status is not None else gh.status_of(probe.error)
    elif listing_error:
        # The open-PR listing is a read like the others: a 403 there (a token that can see the
        # hooks but not the pulls) is the same blindness, on the same cadence.
        error, status = f"open PR list: {listing_error}", gh.status_of(listing_error)
    error = gh.one_line(error, 300)

    alerted = False
    if error:
        said, alerted = _read_failed(
            loop, watch, now, who, error, status,
            "Open PRs unknown: stall scan and queue drain are skipped; "
            if listing_error and not probe.error else "")
        lines.extend(said)

    expiry = (probe.headers or {}).get(gh.TOKEN_EXPIRY_HEADER) if not probe.error else None
    expires = parse_expiry(expiry) if expiry else None
    if expires is not None and expires - now < EXPIRY_WARN_DAYS * 86400:
        if watch_mode.alert_due(watch, f"expiry:{int(expires)}", now,
                     0.0 if watch_mode.TEST else EXPIRY_WARN_EVERY_SEC):
            days = (expires - now) / 86400
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(expires))
            named = who if who == configured else f"{who} ({configured})"
            lines.append(f"⚠️ Diaktoros {header}: the read token for {named} "
                         + (f"expires {when} — in {days:.1f} day(s); rotate it before then or "
                            "this loop goes blind" if days > 0 else
                            f"expired {when}; rotate it now"))

    lines.extend(_gate_failure_lines(loop, st, watch, now, configured, heads))
    return Health(lines, who, alerted, bool(error))


def _gate_failure_lines(loop: dict, st: state_mod.LoopState, watch: dict, now: float,
                        configured: str, heads: dict | None) -> list[str]:
    """The alert for a gate's last failed call, once per failure and cooldown: nothing when its
    gate-failure entry owns it, or when a reviewer turn at the PR's head covers it (#1959,
    :func:`read_cover`): left unseen while that turn is live, so it is alerted after all if
    the turn ends without succeeding."""
    cooldown = 0.0 if watch_mode.TEST else float(loop.get("cooldown_h") or 6) * 3600
    lines: list[str] = []
    failure = st.github_failure()
    at = watch_mode.valid_clock(failure.get("at"), now)
    seen = watch_mode.valid_clock(watch.get("gate_failure_seen"), now) or 0.0
    # A gate's failed read that its gate-failure entry owns is alerted (and re-driven) by that
    # ledger's sweep; saying it here too would report one read twice.
    # Owned only while a ledger still backs the owner: a marker whose entry is gone (its ledger
    # was moved aside) must not keep this read silent.
    owner = gate_failures.owner_state(loop, failure) if failure.get("owned_by") else ""
    done = bool(failure.get("resolved_by")) or owner == "resolved"
    settled = done or owner == "open"        # "gone" or "unreadable": nothing else will say it
    if at is not None and at > seen and done:
        watch["gate_failure_seen"] = at      # its gate-failure entry said it, and it resolved
    if at is not None and at > seen and not settled:
        status = failure.get("status") if type(failure.get("status")) is int else None
        cover = read_cover(loop, failure, heads, watch)
        if cover and cover[0] == "live":
            # Not marked seen: a later sweep alerts it after all if this turn ends without
            # succeeding (failed, cancelled, uncertain) or its ledger can no longer be read.
            watch[COVERED_KEY] = {"at": failure.get("at"), "pr": cover[1][0], "head": cover[1][1]}
            return lines
        watch["gate_failure_seen"] = at
        if cover:
            # Kept (keyed by this failure's ``at``) so ``explain`` still says the turn that
            # covered it succeeded, as the sweep decided; a later failure never matches it.
            return lines                     # the turn that covered it gave its review
        watch.pop(COVERED_KEY, None)
        if watch_mode.alert_due(watch, f"gate:{failure.get('where')}:{status or 'none'}", now,
                                cooldown):
            lines.append(_gate_failure_alert(loop, failure, at, status, configured))
    return lines


def _gate_failure_alert(loop: dict, failure: dict, at: float, status: int | None,
                        configured: str) -> str:
    """The alert line for a gate's failed call that nothing covered: who could not do what,
    when, why, and what that cost (a GET: the PR treated as unavailable)."""
    header = f"[{loop['id']}] {loop['repo']}"
    hint = gh.failure_hint(status)
    number = re.search(r"/pulls/(\d+)", str(failure.get("path") or ""))
    return (f"⚠️ Diaktoros {header}: {failure.get('where') or 'a gate'} could not "
            f"{failure.get('method') or 'GET'} {failure.get('path') or '?'} as "
            f"{failure.get('login') or configured} at "
            f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(at))}: "
            f"{gh.one_line(failure.get('error') or 'unknown error', 300)}"
            f"{f' — {hint}' if hint else ''}; "
            + ("it treated the PR as unavailable and started nothing"
               if (failure.get("method") or "GET") == "GET" else
               gh.write_outcome(str(failure.get("method")), str(failure.get("path") or ""),
                                status))
            + (f" — `hermes dk explain --loop {loop['id']} --pr {number.group(1)}`"
               " shows it" if number else ""))


def finish_reads(loop: dict, watch: dict, now: float, health: Health | None,
                 pr_failures: list[tuple[int, str]], lines: list[str]) -> None:
    """Say which PRs' review reads failed this sweep, and settle the health check now that
    every read is in. Every failed PR appears in some line: the ones the read alert named are
    not repeated, every other one is in a single bounded line."""
    covered: set[int] = set()
    if health is not None:
        said, covered = settle_health(loop, watch, now, health, pr_failures)
        lines.extend(said)
    rest = [(n, e) for n, e in pr_failures if n not in covered]
    if rest:
        lines.append(gh.one_line(
            f"⚠️ Diaktoros [{loop['id']}] {loop['repo']}: could not read reviews for "
            f"{len(rest)} PR(s) — {_pr_list(rest)} — their stall check skipped this sweep "
            f"(no verdict guessed)", 1000))
