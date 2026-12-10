"""A loop whose events arrive through a GitHub App's own webhook (#1239).

One App's webhook URL serves every repository it is installed on, so its route is shared by every
loop it delivers for (``config.app_route``), and its script (``scripts/gate_app.py``) picks the
gate from the payload's shape: the Hermes gateway runs a route script with the payload only, not
the event name.

GitHub cannot pause an App's webhook for one repository, so pausing such a loop is a flag in the
loop's own state that the dispatcher reads before any gate runs; other loops on the same App are
unaffected.
"""
from __future__ import annotations

import json
import pathlib
import sys

FILE = "app-ingress.json"

# The gate each event shape belongs to. A review payload also carries ``pull_request``, so it is
# tested first. A comment on an issue or PR (``issue_comment``, #680) is triage's; a review comment
# (``pull_request_review_comment``) carries a ``comment`` and is not a loop event. A protection
# change (``branch_protection_rule``'s ``rule``, ``repository_ruleset``, #683) is the reviewer's.
GATES = ("gate_fixer", "gate_reviewer", "gate_triage")


def gate_for(payload: dict) -> tuple[str, str]:
    """``(gate script name, "")``, or ``("", why it is not a loop event)``."""
    if not isinstance(payload, dict):
        return "", "payload is not an object"
    if "zen" in payload:
        return "", "ping"
    if not isinstance(payload.get("repository"), dict):
        return "", "no repository (an installation event)"
    if "comment" in payload:
        if isinstance(payload.get("issue"), dict):
            return "gate_triage", ""            # a maintainer's reply may wake the fixer (#680)
        return "", "a review comment, not one the loop acts on"
    if isinstance(payload.get("rule"), dict) or isinstance(payload.get("repository_ruleset"), dict):
        return "gate_reviewer", ""              # the base's protection may have changed (#683)
    if isinstance(payload.get("review"), dict) or isinstance(payload.get("check_suite"), dict):
        return "gate_fixer", ""                 # a finished CI run is the fixer gate's (#681)
    if isinstance(payload.get("pull_request"), dict):
        return "gate_reviewer", ""
    if isinstance(payload.get("issue"), dict):
        return "gate_triage", ""
    return "", "an event the loop does not act on"


def woken_by_repo_hook() -> bool:
    """Whether this process is a gate the gateway ran straight from a repo hook's route: the gate's
    own script is ``__main__``. The App dispatcher (``gate_app.py`` is ``__main__``), the CLI's
    in-process runs (``hermes dk review``) and a watchdog re-drive (its environment mark) are not.
    For a loop on its App's webhook such a wake is a leftover repo hook (#1239): acting on it would
    run the gate twice, and act while ``arm --pause`` says the loop is paused.

    When ``__main__`` has no script file (an embedded interpreter, ``python -c``, a REPL) the
    process cannot say how it was started, so the wake is treated as a leftover and dropped
    (#1289): fail closed. An in-process gate call (``util.gate_call``: the CLI's and the
    Desktop's reviews) says how it was started itself, so it is never dropped here."""
    from . import util
    if redriven() or util.in_gate_call():
        return False
    main = sys.modules.get("__main__")
    stem = pathlib.Path(getattr(main, "__file__", "") or "").stem
    return not stem or stem in GATES


def redriven() -> bool:
    """Whether this process is a watchdog re-drive (``gate_failures.redrive`` sets its mark)."""
    from . import envnames
    return bool(envnames.get("GATE_REDRIVE"))  # either spelling (#2300)


def paused_reason(loop: dict) -> str:
    """Why a paused loop's App delivery is dropped, as both the dispatcher (``gate_app.py``) and a
    watchdog re-drive of a delivery it took before the pause (``gate.context``, #1297) say it."""
    return f"{loop['id']} is paused: {_whose(loop)} delivery is dropped (`hermes dk arm` resumes)"


def _whose(loop: dict) -> str:
    from . import config
    return "the" if config.sweep_ingress(loop) else "the App's"


def drop_reason(loop: dict, flag: bool | None) -> str:
    """Why a delivery is dropped when ``pause_flag`` read ``flag`` (``True`` or ``None``). An
    unreadable or malformed flag drops too (#1295: fail closed), but is said to be unknown, not
    paused, by the dispatcher and a held re-drive alike (#1975, #1976)."""
    if flag:
        return paused_reason(loop)
    return (f"⚠️ {loop['id']}'s pause flag ({FILE}) cannot be read or is malformed: "
            f"{_whose(loop)} delivery is dropped, not guessed armed (`hermes dk arm --loop "
            f"{loop['id']}` rewrites it)")


def redrive_held(loop: dict, st) -> str:
    """Why this process, a watchdog re-drive of an App delivery for a loop that is paused or whose
    pause flag is unknown, is held (#1297), or '' when it is not. The dispatcher (``gate_app.py``)
    never sees a re-drive, so the gate drops it itself (``gate.context``), and nothing the gate
    does on its way out acts either (the reviewer's declined-head merge-check refresh sees the
    drop's mark, ``held_drop``, and does not ask this again). The operator's in-process runs
    (``hermes dk review``) are not re-drives and still act. The flag is read once: the reason is
    the one that read gave (#1975)."""
    from . import config
    # A loop on the sweep (#2991) has no dispatcher at all: every wake of its gates by a route
    # (the sweep's own delivery, a hook left from before it moved onto the sweep) and every
    # re-drive is read against the flag here, so "paused" holds on each path.
    woken = redriven() or (config.sweep_ingress(loop) and woken_by_repo_hook())
    if not (config.hookless(loop) and woken):
        return ""
    flag = pause_flag(st)
    return "" if flag is False else drop_reason(loop, flag)


_HELD_MARK = "diaktoros_paused_redrive"


def drop_held_redrive(reason: str):
    """End a re-drive ``redrive_held`` held (#1297): ``silence`` with its reason, the
    ``SystemExit`` marked as this drop so the gate's exit (the reviewer's declined-head refresh,
    ``scripts/gate_reviewer.refreshes_declined_head``) knows nothing may act, without reading
    the pause flag again: an ``arm`` between two reads would let a dropped delivery act."""
    from .util import silence
    try:
        silence(reason)
    except SystemExit as exc:
        setattr(exc, _HELD_MARK, True)
        raise


def held_drop(exc: BaseException) -> bool:
    """Whether this exit is a held re-drive's drop (``drop_held_redrive``): nothing acts on it."""
    return bool(getattr(exc, _HELD_MARK, False))


def paused(st) -> bool:
    """Whether this loop's App deliveries are dropped (``arm --pause``). Lock-free and read-only.
    Fails closed (#1295): only a flag that reads as armed (``pause_flag`` is ``False``: a missing
    file, or ``{"paused": false}``) delivers; an unreadable or malformed one drops, as the repo-hook
    path's "start nothing unless armed" callers do with an unreadable hook list."""
    return pause_flag(st) is not False


def pause_flag(st) -> bool | None:
    """Like ``paused`` but ``None`` when the flag cannot be read or is malformed: a missing file is
    armed (``False``), a corrupt one is unknown, never a guess (#1599).

    "Missing" is only an entry that is not there at all (``lstat`` raises ``FileNotFoundError``).
    ``Path.exists`` follows symlinks, so a dangling flag symlink would read as missing and so as
    armed; that entry exists and cannot be read, which is unknown (#1295 review, F2)."""
    try:
        path = st.dir / FILE
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        data = json.loads(path.read_text())
    except Exception:
        return None
    if not isinstance(data, dict) or type(data.get("paused")) is not bool:
        return None         # ``set_paused`` always writes a bool: an object without one is damaged
    return data["paused"]


def set_paused(st, value: bool, **also) -> None:
    """Write the flag, and ``also`` beside it, in the one atomic publish: a reader sees the flag
    and what was written with it together, or neither (a sweep loop's arming time, #2991)."""
    with st.locked():
        memory = st.kv_get(st.dir / FILE, {})
        memory = memory if isinstance(memory, dict) else {}
        memory.update(also)
        memory["paused"] = bool(value)
        st.kv_set_strict(st.dir / FILE, memory)


# The events an App's webhook must subscribe to for a loop: triage's only when it is on, and a
# finished CI run's only with ``ci_webhook`` (#681), a comment's only with ``comment_webhook``
# (#680), and a protection change's only with ``protection_webhook`` (#683).
def events_needed(loop: dict) -> tuple[str, ...]:
    from . import config
    return (("pull_request", "pull_request_review")
            + (("issues",) if config.triage_enabled(loop) else ())
            + ((config.CI_EVENT,) if config.ci_webhook(loop) else ())
            + ((config.COMMENT_EVENT,) if config.comment_webhook(loop) else ())
            + (config.PROTECTION_EVENTS if config.protection_webhook(loop) else ()))


def webhook_state(loop: dict) -> dict:
    """What the ingress App's webhook says against what this loop needs, read with the App's own
    JWT: ``{"url", "want_url", "content_type", "events", "missing_events", "error"}``."""
    from . import config, github_app, routes
    app = str(loop.get("ingress_app") or "")
    name = config.app_route(loop)
    target = routes.target(name, loop.get("host")) if name else None
    out = {"url": "", "want_url": target[0] if target else "", "content_type": "", "events": [],
           "missing_events": [], "error": ""}
    cfg = github_app._as_app(loop, app, "/app/hook/config")
    if cfg.error or not isinstance(cfg.data, dict):
        out["error"] = f"the App's webhook config could not be read: {cfg.error or 'no answer'}"
        return out
    out.update(url=str(cfg.data.get("url") or ""), content_type=str(cfg.data.get("content_type") or ""))
    meta = github_app._as_app(loop, app, "/app")
    if meta.error or not isinstance(meta.data, dict):
        out["error"] = f"the App's events could not be read: {meta.error or 'no answer'}"
        return out
    out["events"] = [str(e) for e in meta.data.get("events") or []]
    out["missing_events"] = [e for e in events_needed(loop) if e not in out["events"]]
    return out


def webhook_problem(state: dict) -> str:
    """Why the App's webhook (``webhook_state``) would not deliver this loop's events; "" when it
    would: its URL is the route's, its content type JSON, and it subscribes to every needed event."""
    if state["error"]:
        return state["error"]
    problems = []
    if state["url"] != state["want_url"]:
        problems.append(f"it posts to {state['url'] or '(nowhere)'}, not the route's "
                        f"{state['want_url'] or '(no route installed)'}")
    if state["content_type"] != "json":         # its own defect: named even beside a wrong URL
        problems.append(f"its content type is {state['content_type'] or '(none)'}, not json")
    if state["missing_events"]:
        problems.append(f"it does not subscribe to {', '.join(state['missing_events'])}")
    return "; ".join(problems)


def set_webhook(loop: dict) -> tuple[bool, str]:
    """Point the ingress App's webhook at its route, with the route's secret (never printed)."""
    from . import config, github_app, routes
    name = config.app_route(loop)
    target = routes.target(name, loop.get("host")) if name else None
    if not target:
        return False, f"route {name or '(none)'} is not installed with a secret: run `apply` first"
    url, secret = target
    done = github_app._as_app(loop, str(loop.get("ingress_app") or ""), "/app/hook/config",
                              "PATCH", {"url": url, "content_type": "json",
                                        "secret": secret.decode() if isinstance(secret, bytes) else secret,
                                        "insecure_ssl": "0"})
    if done.error or not isinstance(done.data, dict):
        return False, f"GitHub refused the webhook config: {done.error or 'no answer'}"
    return done.data.get("url") == url, f"{loop.get('ingress_app')}'s webhook → {url} (secret set)"
