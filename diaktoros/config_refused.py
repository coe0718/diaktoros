"""A loop config the host refuses, said out loud (#3085).

When ``config.loop_for_repo`` refuses a repository's config (a file that will not load and may own
it, or two loop files for it), every gate for that repository declines with one stderr line that
nobody reads, and no gate decision is recorded. This module keeps a host-level record of each such
refusal and of the events dropped under it:

* the gates (``gate.payload_loop`` and the App dispatcher, ``scripts/gate_app.py``) record the
  cause and the event, best effort: nothing here changes a gate's answer or raises into it;
* the watchdog's sweep (:func:`sweep`) records the causes it finds itself, so a refusal is
  reported with no webhook at all, and sends one urgent ``config_refused`` notice per cause, again
  every ``REPEAT_S`` while it lasts, then one routine ``config_loaded`` all-clear once the config
  loads, listing each PR whose events were dropped with the command that re-asks for its review;
* ``explain`` and ``status`` read it (:func:`explain_lines`, :func:`status_lines`), and so does
  Desktop's ``/loops`` (:func:`desktop_texts`), for the loop header.

A notice can't use the refused config, so it goes through another loop's observer: a readable loop
for the same repository first, then any readable loop whose feed sends the event, then the
last-good snapshot of a loop's observer settings the sweep keeps here (``last_good``), then the
operator's host notice destination (``host_notice``, #3132). When none can take it, the
watchdog's own stdout says it.

With no watchdog sweeping (none recorded, or the last over ``GATE_SEND_STALE_S`` ago), a gate that
records a refusal not yet announced starts one sweep itself, detached, at most once per
``GATE_SEND_EVERY_S`` (#3132): its answer never waits on it, and the sweep's own dedupe keeps a
webhook burst to one notice. The snapshot holds the loop's id, repository,
host, base, cap, state directory and observer block: no credential (a loop file names token files,
never tokens, and none of those is kept).

One host file, ``state/diaktoros-config-refused.json`` (``config.HOST_FILES``), written under a
lock beside it. An unreadable record is never replaced: every writer refuses it, loudly, until a
person moves it aside.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import secrets
import subprocess
import sys
import time

from . import config, host_notice, hostdirs, observer, state as state_mod
from .util import atomic_write, iso_at, log

# How often a notice repeats while one cause persists. A constant, not a setting (#323).
REPEAT_S = 6 * 3600
# The events kept per refusal, for their detail: a burst past this keeps its count, and the oldest
# repeat of a PR goes first. Every PR is kept apart from them (``prs``), so none is ever lost.
EVENTS_KEPT = 50
# Up to this many PRs, an all-clear spells out each one's command; past it, one command and the
# full list of numbers.
NOTICE_PRS = 20
REASON_MAX = 300
NAME_MAX = 60          # one file name in Desktop's refusal text, when the list must shorten
# How long a cleared refusal stays, for ``explain`` to name the PRs whose events it dropped.
CLEARED_KEPT_S = 30 * 86400
# A gate waits this long for the record's lock, then gives up (logged): never longer.
GATE_LOCK_WAIT_S = 2.0
SWEEP_LOCK_WAIT_S = 30.0
# The loop keys a notice sent through a snapshot reads (``observer.notify`` and what it calls).
SNAPSHOT_KEYS = ("id", "repo", "host", "base", "cap", "state_dir", "observer")
# A gate sends (starts a sweep) only when the watchdog's last sweep is older than this or never
# ran, and starts at most one per cause per GATE_SEND_EVERY_S (#3132); its sweep's lines go to a
# log kept under GATE_LOG_MAX bytes. Constants, not settings (#323).
GATE_SEND_STALE_S = 15 * 60
GATE_SEND_EVERY_S = 60
GATE_LOG_MAX = 256 * 1024
FIX = "move the stray file to ~/.hermes/backups, or run `hermes dk doctor --loop {id}`"


class RecordUnreadable(Exception):
    """The record exists and can't be read: nothing writes it until a person moves it aside."""


def path():
    return config.host_path("config_refused")


@contextlib.contextmanager
def _locked(wait: float):
    file = path()
    hostdirs.ensure(file.parent)
    with (file.parent / f".{file.stem}.lock").open("a+b") as lock:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{file.name}'s lock is held past {wait:g}s") from None
                time.sleep(0.05)
        try:
            yield file
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _read(file) -> dict:
    """The record, or ``RecordUnreadable``: an existing file that is not one is never replaced."""
    try:
        text = file.read_text()
    except FileNotFoundError:
        return {"repos": {}, "last_good": {}}
    except OSError as exc:
        raise RecordUnreadable(f"{file}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise RecordUnreadable(f"{file}: not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise RecordUnreadable(f"{file}: not a refusal record")
    for part in ("repos", "last_good"):
        table = data.setdefault(part, {})
        if not isinstance(table, dict) or not all(isinstance(v, dict) for v in table.values()):
            raise RecordUnreadable(f"{file}: its {part!r} is not a table of records")
    return data


def _write(file, data: dict) -> None:
    atomic_write(file, json.dumps(data, indent=2, sort_keys=True))


def unreadable_line(exc: Exception) -> str:
    return (f"⚠️ Diaktoros config-refusal record unreadable — {exc}: nothing writes it until it "
            "is moved aside to ~/.hermes/backups, so no refusal notice is sent meanwhile")


def peek() -> dict:
    """The record, read without a lock (it is replaced whole), for ``explain`` and ``status``."""
    return _read(path())


# -- the causes ------------------------------------------------------------------------------


def _raw_repo(file) -> str:
    """The repo a file names, read raw ("" when it can't be read: it may own any repository)."""
    try:
        raw = json.loads(file.read_text())
        return str(raw.get("repo") or "").strip().lower() if isinstance(raw, dict) else ""
    except Exception:
        return ""


def _cause(files: list, reason: str) -> dict:
    reason = " ".join(str(reason).split())[:REASON_MAX]
    digest = hashlib.sha256(json.dumps([sorted(files), reason]).encode()).hexdigest()[:16]
    return {"files": sorted(files), "reason": reason, "key": digest}


def scan(extra=()) -> tuple[dict, list]:
    """``({repo: cause}, orphans)``: each repository whose config the host refuses now, by the rule
    ``config.loop_for_repo`` refuses by, and each refused file that names no known repository.

    A file that won't load refuses its raw ``repo``, or, when that can't be read, every repository
    known: those of the loops that load, ``extra`` (the record's and the gate's), and the raw
    repos of the other refused files. Two loops that load for one repository refuse it too.
    """
    directory = config.config_dir()
    if not directory.exists():
        return {}, []
    owners: dict = {}
    refused = []
    for file in sorted(directory.glob("*.json")):
        try:
            loop = config.load_id(file.stem)
        except config.ConfigError as exc:
            refused.append((file.name, _raw_repo(file), str(exc)))
            continue
        owners.setdefault(loop["repo"], []).append(file.name)
    repos = set(owners) | {raw for _, raw, _ in refused if raw}
    repos |= {str(r).strip().lower() for r in extra if str(r or "").strip()}
    found = {}
    for repo in sorted(repos):
        mine = [(name, reason) for name, raw, reason in refused if not raw or raw == repo]
        if mine:
            found[repo] = _cause([n for n, _ in mine], " · ".join(r for _, r in mine))
        elif len(owners.get(repo, ())) > 1:
            found[repo] = _cause(owners[repo], f"duplicate loop configs for {repo}: "
                                               "unattended writes denied")
    orphans = [(name, reason) for name, raw, reason in refused if not raw and not repos]
    return found, orphans


def _ids(files) -> str:
    return ", ".join(str(f).removesuffix(".json") for f in files) or "?"


# -- the gates' side -------------------------------------------------------------------------


def _event(payload, gate: str, now: float) -> dict:
    from .gate import decisions
    entry = decisions._entry(gate, payload, "refused", "")
    payload = payload if isinstance(payload, dict) else {}
    issue = payload.get("issue") if isinstance(payload.get("issue"), dict) else {}
    pr = (isinstance(payload.get("pull_request"), dict) or isinstance(payload.get("review"), dict)
          or "pull_request" in issue)
    return {"at": now, "gate": entry["gate"], "event": entry["event"], "action": entry["action"],
            "number": entry["number"], "pr": bool(pr and entry["number"])}


def _open(data: dict, repo: str, cause: dict, now: float) -> dict:
    """``repo``'s open entry, started when there is none (or the last one cleared), with
    ``cause`` as its cause."""
    entry = data["repos"].get(repo)
    if not entry or entry.get("cleared_at"):
        entry = {"repo": repo, "first_at": now, "episode": secrets.token_hex(8), "events": [],
                 "prs": [], "dropped": 0, "notices": 0, "notified_at": None,
                 "notified_key": "", "last_via": "", "cleared_at": None,
                 "earlier": _earlier(entry, now)}
        data["repos"][repo] = entry
    entry.update(files=cause["files"], reason=cause["reason"], key=cause["key"], last_at=now)
    return entry


def _earlier(prior: dict | None, now: float) -> list:
    """The cleared episodes a new one keeps, so their dropped PRs stay listed for
    ``CLEARED_KEPT_S`` after each cleared, whatever came since."""
    if not prior:
        return []
    kept = [e for e in prior.get("earlier") or [] if isinstance(e, dict)]
    if _prs(prior):
        kept.append({"first_at": prior.get("first_at"), "cleared_at": prior.get("cleared_at"),
                     "prs": _prs(prior)})
    return [e for e in kept if now - float(e.get("cleared_at") or 0) <= CLEARED_KEPT_S]


def _keep_event(entry: dict, event: dict) -> None:
    events = [e for e in entry.get("events") or [] if isinstance(e, dict)] + [event]
    while len(events) > EVENTS_KEPT:
        numbers = [e.get("number") for e in events]
        # The oldest event of a PR that has a later one goes first; else the oldest.
        drop = next((i for i, n in enumerate(numbers) if n and n in numbers[i + 1:]), 0)
        events.pop(drop)
    entry["events"] = events
    entry["dropped"] = int(entry.get("dropped") or 0) + 1
    if event.get("pr") and event.get("number") not in (entry.get("prs") or []):
        entry["prs"] = list(entry.get("prs") or []) + [event["number"]]


def record_gate(full: str, payload, reason: str, gate: str = "") -> None:
    """A gate refused ``full``'s config: keep the cause and the event. Never raises."""
    try:
        repo = str(full or "").strip().lower()
        if not repo:
            return                              # an unknown repository: nothing to key it by
        now = time.time()
        cause = scan([repo])[0].get(repo) or _cause([], reason)
        event = _event(payload, gate, now)
        with _locked(GATE_LOCK_WAIT_S) as file:
            data = _read(file)
            entry = _open(data, repo, cause, now)
            _keep_event(entry, event)
            send = _gate_sends(data, entry, now)
            if send:
                entry["gate_send_at"], entry["gate_send_key"] = now, entry.get("key")
            _write(file, data)
        if send and not _start_sweep():
            _unsend(repo, now)
    except RecordUnreadable as exc:
        log(f"config refusal not recorded: {unreadable_line(exc)}")
    except Exception as exc:  # noqa: BLE001 - best effort: never the gate's answer
        log(f"config refusal not recorded: {type(exc).__name__}: {exc}")


def _gate_sends(data: dict, entry: dict, now: float) -> bool:
    """Whether a gate recording ``entry`` starts a sweep (#3132): no watchdog sweep recorded or
    the last stale, this cause not announced within ``REPEAT_S``, and no gate started one for it
    within ``GATE_SEND_EVERY_S``. Per cause: a burst is one sweep, and another cause in the same
    minute still gets its own, whether it is another repository's or this one's, changed: the
    stamp counts only for the cause it was made for (#3162 review F2, both rounds)."""
    swept = data.get("watchdog_at")
    stale = not isinstance(swept, (int, float)) or now - swept > GATE_SEND_STALE_S
    started = entry.get("gate_send_at")
    recent = (isinstance(started, (int, float)) and 0 <= now - started < GATE_SEND_EVERY_S
              and entry.get("gate_send_key") == entry.get("key"))
    return stale and not recent and _due(entry, now)


def gate_log():
    """Where a gate-started sweep's lines go, beside the record: its stdout has no reader."""
    return path().with_name(path().stem + "-gate.log")


def _start_sweep() -> bool:
    """One sweep, in its own detached process: the gate's answer never waits for a notice. Its
    lines are appended to :func:`gate_log` (kept under ``GATE_LOG_MAX`` bytes). Whether it
    started."""
    root = str(pathlib.Path(__file__).resolve().parents[1])
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from diaktoros import config_refused; "
            "[print(line, flush=True) for line in config_refused.sweep(source='gate')]")
    try:
        out = gate_log()
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.exists() and out.stat().st_size > GATE_LOG_MAX:
            out.write_text("")                  # a log, not a record: the newest lines matter
        with open(out, "a", encoding="utf-8") as sink:
            _STARTED.append(subprocess.Popen(
                [sys.executable, "-c", code, root], stdin=subprocess.DEVNULL, stdout=sink,
                stderr=subprocess.STDOUT, close_fds=True, start_new_session=True,
                env=dict(os.environ)))
    except OSError as exc:
        log(f"config refusal sweep not started: {type(exc).__name__}: {exc}")
        return False
    return True


def _unsend(repo: str, at: float) -> None:
    """A sweep that didn't start: its cause's stamp is cleared, so the next gate tries again."""
    try:
        with _locked(GATE_LOCK_WAIT_S) as file:
            data = _read(file)
            entry = data["repos"].get(repo) or {}
            if entry.get("gate_send_at") == at:
                del entry["gate_send_at"]
                entry.pop("gate_send_key", None)
                _write(file, data)
    except Exception as exc:  # noqa: BLE001 - best effort, as the record is
        log(f"config refusal sweep stamp not cleared: {type(exc).__name__}: {exc}")


# The sweeps this process started, held so none is collected (and warned about) while it runs;
# its own session outlives the gate.
_STARTED: list = []


# -- the sweep -------------------------------------------------------------------------------


def _snapshot(loop: dict) -> dict | None:
    snap = {key: loop[key] for key in SNAPSHOT_KEYS if key in loop}
    snap["state_dir"] = str(snap.get("state_dir") or "")
    try:
        json.dumps(snap)
    except (TypeError, ValueError):
        return None
    return snap


def _keep_snapshots(data: dict, loops: list) -> bool:
    """Store each readable loop's snapshot; drop those whose file is gone. Whether it changed."""
    before = json.dumps(data["last_good"], sort_keys=True)
    directory = config.config_dir()
    kept: dict = {}
    for repo, table in data["last_good"].items():
        for loop_id, snap in table.items():
            if isinstance(snap, dict) and (directory / f"{loop_id}.json").is_file():
                kept.setdefault(repo, {})[loop_id] = snap
    for loop in loops:
        snap = _snapshot(loop)
        if snap:
            kept.setdefault(loop["repo"], {})[loop["id"]] = snap
    data["last_good"] = kept
    return json.dumps(kept, sort_keys=True) != before


def _due(entry: dict, now: float) -> bool:
    at = entry.get("notified_at")
    return (entry.get("notified_key") != entry.get("key") or not isinstance(at, (int, float))
            or now - at >= REPEAT_S)


def _identity(entry: dict, what) -> str:
    episode = entry.get("episode") or f"{entry.get('first_at', 0)!r}"
    return f"{entry['repo']}|{episode}|{entry.get('key')}|{what}"


def _prs(entry: dict) -> list:
    """Every PR whose events were dropped in this episode, in arrival order."""
    seen = [n for n in entry.get("prs") or [] if n]
    for event in entry.get("events") or []:
        if isinstance(event, dict) and event.get("pr") and event.get("number") not in seen:
            seen.append(event["number"])
    return seen


def _fix(files: list, reason, loop_id: str) -> str:
    fix = FIX.format(id=loop_id)
    if len(files) > 1 and "duplicate" in str(reason):
        fix = "move one of them to ~/.hermes/backups, " + fix.split(", ", 1)[1]
    return fix


def refused_text(entry: dict) -> str:
    files = entry.get("files") or []
    fix = _fix(files, entry.get("reason"), _ids(files[:1]))
    return (f"{entry['repo']}: {', '.join(files) or 'a loop file'} — "
            f"{entry.get('reason')}; {int(entry.get('dropped') or 0)} event(s) dropped since "
            f"{iso_at(entry.get('first_at') or 0)}. Fix: {fix}")


def loaded_text(entry: dict, loop_id: str, now: float) -> str:
    prs = _prs(entry)
    head = (entry["repo"] + (f" ({loop_id})" if loop_id else " (no loop file claims it now)")
            + f"; refused {iso_at(entry.get('first_at') or 0)} to {iso_at(now)}, "
              f"{int(entry.get('dropped') or 0)} event(s) dropped")
    if not int(entry.get("notices") or 0):     # repaired before any sweep sent the refusal
        files = ", ".join(entry.get("files") or []) or "a loop file"
        head += f"; never announced while it lasted: {files} — {entry.get('reason')}"
    earlier = [n for e in entry.get("earlier") or [] for n in e.get("prs") or [] if n not in prs]
    tail = (f". Earlier refusals in the last {CLEARED_KEPT_S // 86400} days also dropped "
            f"{', '.join(f'#{n}' for n in dict.fromkeys(earlier))}; re-ask them the same way"
            if earlier else "")
    if not prs:
        return head + "; no PR event was dropped" + tail
    numbers = ", ".join(f"#{n}" for n in prs)
    if not loop_id:
        return head + f"; PRs with dropped events: {numbers}" + tail
    if len(prs) <= NOTICE_PRS:
        asks = " · ".join(f"`hermes dk review --loop {loop_id} --pr {n}`" for n in prs)
        return head + f". Re-ask each review: {asks}" + tail
    return (head + f". Re-ask each review with `hermes dk review --loop {loop_id} --pr N` for "
            f"each of the {len(prs)} PRs: {numbers}" + tail)


def _candidates(repo: str, loops: list, snapshots: dict, event: str) -> list:
    """The loops a notice about ``repo`` may go through, in order: readable for ``repo``, readable
    for another, ``repo``'s snapshots, the other snapshots, the host notice destination. Only
    feeds that send ``event``."""
    snaps = [s for r, table in sorted(snapshots.items(), key=lambda kv: kv[0] != repo)
             for _, s in sorted(table.items())]
    host = host_notice.pseudo_loop(repo)               # the operator's last resort (#3132)
    ordered = ([lp for lp in loops if lp.get("repo") == repo]
               + [lp for lp in loops if lp.get("repo") != repo] + snaps + ([host] if host else []))
    out, seen = [], set()
    for loop in ordered:
        # The host destination is never deduplicated by id: a real loop may be named like it and
        # still be unable to take the notice (review of #3162, F9).
        if (isinstance(loop, dict) and (loop is host or loop.get("id") not in seen)
                and loop.get("state_dir") and not observer.configured(loop)
                and observer.subscribes(loop, event)):
            seen.add(loop.get("id"))
            out.append(loop)
    return out


def _send(repo: str, event: str, identity: str, outcome: str, loops: list, snapshots: dict) -> str:
    """Send through the first loop that takes it: how it went, or "" when none could."""
    for loop in _candidates(repo, loops, snapshots, event):
        try:
            st = state_mod.state_for(loop)
            if not st.dir.is_dir():
                continue
            if event == "config_refused":       # literal events, for the event-literal audit
                observer.notify(loop, st, "config_refused", 0, "", identity=identity,
                                outcome=outcome, next_turn="you")
            else:
                observer.notify(loop, st, "config_loaded", 0, "", identity=identity,
                                outcome=outcome)
            got = observer.recorded(st, observer.key_for(loop, 0, "", event, identity))
        except Exception as exc:  # noqa: BLE001 - try the next one
            log(f"config refusal notice via {loop.get('id')} failed: {type(exc).__name__}: {exc}")
            continue
        if got:
            status = got.get("status")
            return (f"notice sent via [{loop['id']}]" if status == "delivered"
                    else f"notice recorded via [{loop['id']}] ({status}: {got.get('error') or 'owed'})")
    return ""


def _plan(data: dict, loops: list, now: float) -> tuple[list, list, bool]:
    """Update the record from what the config directory says now: ``(due, orphans, changed)``,
    ``due`` being ``(kind, entry copy)`` for each notice to send."""
    changed = _keep_snapshots(data, loops)
    for repo, entry in list(data["repos"].items()):      # a cleared episode is kept a while
        if entry.get("cleared_at") and now - float(entry["cleared_at"]) > CLEARED_KEPT_S:
            del data["repos"][repo]
            changed = True
    open_repos = [r for r, e in data["repos"].items() if not e.get("cleared_at")]
    found, orphans = scan(open_repos + list(data["last_good"]))
    due = []
    for repo, cause in found.items():
        entry = _open(data, repo, cause, now)
        changed = True
        if _due(entry, now):
            due.append(("config_refused", dict(entry)))
    for repo, entry in data["repos"].items():
        if repo not in found and not entry.get("cleared_at"):
            due.append(("config_loaded", dict(entry)))
    return due, orphans, changed


def _mark(data: dict, kind: str, sent: dict, how: str, now: float) -> None:
    entry = data["repos"].get(sent["repo"])
    if not entry or (entry.get("episode"), entry.get("first_at")) != (
            sent.get("episode"), sent.get("first_at")):
        return                                   # a new episode began meanwhile: leave it be
    if kind == "config_loaded":
        # Cleared only if nothing was recorded since the plan. The count and the cause change only
        # under this lock; a gate's timestamp is sampled before it, so it can't say (#3115, F6).
        if (int(entry.get("dropped") or 0), entry.get("key")) == (
                int(sent.get("dropped") or 0), sent.get("key")):
            entry["cleared_at"] = now
            entry["last_via"] = how
        return
    entry.update(notified_at=now, notified_key=sent.get("key"), last_via=how,
                 notices=int(entry.get("notices") or 0) + 1)


def _line(kind: str, entry: dict, text: str, how: str) -> str:
    where = how or ("no observer could take the notice (no readable loop, snapshot or host notice "
                    f"destination whose feed sends {kind}), so this line is the notice; set one "
                    "with `hermes dk set --host-notice-route NAME --host URL`")
    if kind == "config_loaded":
        return f"✅ Diaktoros config loads again — {text} ({where})"
    prior = entry.get("notified_at")
    again = f"; last notice at {iso_at(prior)}" if isinstance(prior, (int, float)) else ""
    return f"⚠️ Diaktoros [{_ids(entry.get('files') or [])}] config refused — {text} ({where}{again})"


def sweep(now: float | None = None, source: str = "watchdog") -> list[str]:
    """The watchdog's pass (or, with ``source="gate"``, one a gate started: #3132): the lines for
    its stdout, one per notice sent. Only the watchdog's stamps ``watchdog_at``. Never raises."""
    now = time.time() if now is None else now
    try:
        loops, _skipped = config.readable_loops()
        with _locked(SWEEP_LOCK_WAIT_S) as file:
            data = _read(file)
            due, orphans, changed = _plan(data, loops, now)
            if source == "watchdog":
                data["watchdog_at"] = now
                changed = True
            if changed:
                _write(file, data)
            snapshots = json.loads(json.dumps(data["last_good"]))
        lines = [f"⚠️ Diaktoros [{_ids([name])}] config refused: {reason} (it names no repository "
                 "the host knows, so no notice can say which)" for name, reason in orphans]
        done = []
        for kind, entry in due:
            if kind == "config_loaded":
                loop_id = _owner(entry["repo"])
                text = loaded_text(entry, loop_id, now)
                # Keyed by the events it names: a gate that records one between this plan and
                # its mark leaves the episode open, and the next all-clear, naming it, is a new
                # notice rather than a duplicate of this one (review of #3115, F6).
                what = f"cleared-{int(entry.get('dropped') or 0)}"
            else:
                text, what = refused_text(entry), int(entry.get("notices") or 0)
            how = _send(entry["repo"], kind, _identity(entry, what), text, loops, snapshots)
            lines.append(_line(kind, entry, text, how))
            if how or source == "watchdog":
                # A gate's sweep that reached no one marks nothing: its line goes only to a log,
                # so the cause stays due for the watchdog or a destination set later (#3162 F3).
                done.append((kind, entry, how))
        if done:
            with _locked(SWEEP_LOCK_WAIT_S) as file:
                data = _read(file)
                for kind, entry, how in done:
                    _mark(data, kind, entry, how, now)
                _write(file, data)
        return lines
    except RecordUnreadable as exc:
        return [unreadable_line(exc)] + [
            f"⚠️ Diaktoros [{_ids(c['files'])}] config refused — {repo}: {c['reason']}"
            for repo, c in _safe_scan().items()]
    except Exception as exc:  # noqa: BLE001 - one line, never the whole sweep
        return [f"⚠️ Diaktoros config refusal sweep failed: {type(exc).__name__}: {exc}"]


def _owner(repo: str) -> str:
    try:
        return (config.loop_for_repo(repo) or {}).get("id", "")
    except config.ConfigError:
        return ""


def _safe_scan() -> dict:
    try:
        return scan()[0]
    except Exception:  # noqa: BLE001
        return {}


# -- explain and status ----------------------------------------------------------------------


def _entry_for(repo: str) -> tuple[dict, str]:
    try:
        return dict(peek()["repos"].get(repo) or {}), ""
    except RecordUnreadable as exc:
        return {}, str(exc)
    except Exception as exc:  # noqa: BLE001
        return {}, f"{type(exc).__name__}: {exc}"


def _since(entry) -> str:
    """What the record says of an open refusal, or "": a record whose fields are damaged (valid
    JSON, wrong values) drops only this, never the live cause or the caller (review of #3127)."""
    try:
        if not isinstance(entry, dict) or not entry or entry.get("cleared_at"):
            return ""
        notice = (f"last notice at {iso_at(entry['notified_at'])}"
                  if isinstance(entry.get("notified_at"), (int, float)) else "no notice sent yet")
        return (f" (since {iso_at(float(entry.get('first_at') or 0))}, "
                f"{int(entry.get('dropped') or 0)} event(s) dropped, {notice})")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def status_lines(loop: dict) -> list[str]:
    """``status``: the loop's repository refused now (a stray file, or duplicates), with what
    the record says of it, or an open record the config has since outgrown."""
    repo = loop["repo"]
    lines = []
    cause = _safe_scan_for(repo)
    entry, error = _entry_for(repo)
    if error:
        lines.append(f"⚠️  refused:  the record is unreadable ({error}) — move it aside")
    if cause:
        lines.append(f"⚠️  REFUSED: {', '.join(cause['files'])} — {cause['reason']}: every gate "
                     f"for {repo} declines until it loads{_since(entry)}")
    elif entry and not entry.get("cleared_at"):
        lines.append(f"refused:    {repo} loads again; the watchdog's next sweep sends the "
                     f"all-clear{_since(entry)}")
    return lines


def _safe_scan_for(repo: str) -> dict | None:
    try:
        return scan([repo])[0].get(repo)
    except Exception:  # noqa: BLE001
        return None


def _count(files: list) -> str:
    return f"{len(files)} file{'s' if len(files) != 1 else ''}"


def _files_within(files: list, room: int) -> str:
    """The refused files in at most ``room`` characters when they can be (#3129): every name if
    they fit, then long names shortened, then fewer names and how many more; at worst only the
    count. One pass, so a directory of thousands of strays costs linear time and memory."""
    whole = ", ".join(files)
    if len(whole) <= room:
        return whole
    used, shown = -2, 0
    for i, name in enumerate(files):
        used += 2 + min(len(name), NAME_MAX)
        if used > room:
            break
        rest = len(files) - i - 1
        if used + (len(f" and {rest} more") if rest else 0) <= room:
            shown = i + 1
    if not shown:
        return _count(files)
    names = ", ".join(f if len(f) <= NAME_MAX else f[:NAME_MAX - 1] + "…" for f in files[:shown])
    return names + (f" and {len(files) - shown} more" if shown < len(files) else "")


def _within(files: list, reason: str, since: str, fix: str, limit: int) -> str:
    """One Desktop text in ``limit`` characters (#3129). The fix, with the loop's id in its
    command, is never cut; the file list gives way first, then the since-when, then the reason."""
    for when in (since, ""):
        tail = f" — {reason}{when}. Fix: {fix}"
        if limit - len(tail) >= len(_count(files)):
            return _files_within(files, limit - len(tail)) + tail
    room = limit - len(f"{_count(files)} — …. Fix: {fix}")
    return f"{_count(files)} — {reason[:max(room, 0)]}…. Fix: {fix}"


def desktop_texts(loops: list, limit: int | None = None) -> dict:
    """Desktop's ``/loops``: ``{loop id: text}`` for each readable loop whose repository the host
    refuses now, by the gates' rule (:func:`scan`): the files, the loader's reason, what the
    record says of it, and the fix. A loop that loads is left out. Never raises: a scan that
    fails says nothing, as ``status`` does, and an unreadable record only drops the since-when.
    With ``limit``, a text is kept within it by :func:`_within`, never by cutting the fix (#3129)."""
    try:
        found = scan([loop["repo"] for loop in loops])[0]
    except Exception:  # noqa: BLE001 - the page's list of loops must still load
        return {}
    try:
        repos = peek()["repos"]
    except Exception:  # noqa: BLE001
        repos = {}
    out = {}
    for loop in loops:
        cause = found.get(loop["repo"])
        if cause:
            fix = _fix(cause["files"], cause["reason"], loop["id"]).replace("`", "")
            since = _since(repos.get(loop["repo"]) or {})
            out[loop["id"]] = (f"{', '.join(cause['files'])} — {cause['reason']}{since}. Fix: {fix}"
                               if limit is None else
                               _within(cause["files"], cause["reason"], since, fix, limit))
    return out


def orphan_lines(loops: list) -> list[str]:
    """``status``/``list``: open refusals for repositories no readable loop names."""
    try:
        repos = peek()["repos"]
        live = scan([r for r, e in repos.items() if not e.get("cleared_at")])[0]
    except Exception:  # noqa: BLE001 - each loop's own lines say it
        return []
    mine = {loop.get("repo") for loop in loops}
    return [f"refused: {repo} — {', '.join(c['files'])}: {c['reason']}{_since(repos.get(repo))}"
            for repo, c in sorted(live.items()) if repo not in mine and repo in repos]


def explain_lines(loop: dict, number: int) -> list[str]:
    """``explain``: the repository's config is refused, so no gate decides anything for this PR;
    or this PR's events were dropped under a refusal that has cleared, and how to re-ask."""
    repo = loop["repo"]
    cause = _safe_scan_for(repo)
    entry, error = _entry_for(repo)
    lines = [f"⚠️ refusal record unreadable ({error})"] if error else []
    if cause:
        dropped = "; this PR's events were among them" if number in _prs(entry) else ""
        lines.append(f"⚠️ CONFIG REFUSED — {', '.join(cause['files'])}: {cause['reason']}"
                     f"{_since(entry)}{dropped}. Every gate for {repo} declines without a "
                     f"decision. Fix: {FIX.format(id=_ids(cause['files'][:1]))}")
    for first, cleared in _cleared_windows(entry, number):
        lines.append(f"this PR's events were dropped while the config was refused ({iso_at(first)}"
                     f" to {iso_at(cleared)}): re-ask with `hermes dk review --loop {loop['id']} "
                     f"--pr {number}`")
    return lines


def _cleared_windows(entry: dict, number: int) -> list:
    """``(first_at, cleared_at)`` of each cleared episode that dropped PR ``number``'s events:
    issue events never count, since a PR review is what the command re-asks."""
    episodes = list(entry.get("earlier") or [])
    if entry.get("cleared_at"):
        episodes.append({"first_at": entry.get("first_at"), "cleared_at": entry["cleared_at"],
                         "prs": _prs(entry)})
    return [(e.get("first_at") or 0, e["cleared_at"]) for e in episodes
            if isinstance(e, dict) and e.get("cleared_at") and number in (e.get("prs") or [])]
