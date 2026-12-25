"""What a gate failure says and waits for when GitHub refused a login's token (#3371), and an
operator's own claim on one: the parts of ``failures`` that keep a dead token from using up an
event's re-drives, and that let a given-up event run again (``redrive_action``).
"""
from __future__ import annotations

import time
import traceback

from .. import config, token_refused
from ..util import log


def told(kind: str, exc, code: int, failed_reads: list, paused, refused: list[str]) -> tuple:
    """``(error_type, message, traceback)`` of ``failures.run``'s failure. A refused token (#3371) is
    named by its login first, and GitHub's answer to it is cut down to its status."""
    from .failures import DEFERRED
    if kind == "incomplete":
        # Each read's own answer is cut, so the next read named after it stays.
        return "GitHubReadFailed", (f"{token_refused.words(refused)}: " if refused else "") + "; ".join(
            f"{m} {p}: {token_refused.without_body(e)}" for m, p, e in failed_reads[:4]), ""
    if kind == DEFERRED:
        from ..state import migrate
        said = "MigrationInProgress", f"deferred: {migrate.describe(paused)}", ""
    else:
        said = (type(exc).__name__,
                str(exc) if not isinstance(exc, SystemExit) else f"exit code {code}",
                "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
    if not refused:
        return said
    kept = token_refused.without_body
    return (said[0], f"{token_refused.words(refused)}: {kept(said[1])}", kept(said[2]))


def dropped(ledgers: list, key: str, exc) -> bool:
    """Whether a re-driven gate only dropped its event: the loop is paused, or its pause flag
    cannot be read (``app_ingress.drop_held_redrive``), which may have changed since the re-drive
    was let through. Nothing ran, so the failure stays open, marked ``dropped_at``."""
    from .. import app_ingress, drain_ack
    if not app_ingress.held_drop(exc):
        return False
    for ledger in ledgers:
        try:
            ledger.update(key, {"dropped_at": time.time()})
        except Exception as err:  # noqa: BLE001 - unmarked, it is still open
            log(f"dropped re-drive not marked for {key}: {type(err).__name__}: {err}")
    drain_ack.gate_ended({"kind": "dropped", "error_type": "the loop is not armed"})
    return True


def dropped_last(entry: dict) -> bool:
    """Whether the entry's latest re-drive was ``dropped``, not run."""
    from .failures import _number
    return _number(entry.get("dropped_at")) > _number(entry.get("last_at"))


def outcome(entry: dict, proc) -> str:
    """What the re-drive ``proc`` ran came to, by the ``entry`` it left."""
    if entry.get("resolved"):
        said = proc.stdout.strip()[:40]
        return "re-driven — completed" + (f" ({said})" if said else "")
    if dropped_last(entry):
        return ("not run: its loop is paused, or its pause flag cannot be read; the event is kept "
                "(`hermes dk arm --loop <loop>` resumes it)")
    return f"re-driven — failed again (exit {proc.returncode})"


def spent_nothing(entry: dict, began: float) -> bool:
    """Whether the re-drive begun at ``began`` takes none of the allowance: its gate dropped the
    event, or found a login's token refused, which the next sweeps wait for (``accepted``). Only
    what this re-drive itself recorded counts, never an earlier refusal."""
    from .failures import _number
    return (_number(entry.get("dropped_at")) >= began
            or bool(entry.get("refused_logins")) and _number(entry.get("last_at")) >= began)


def token_hold(entry: dict) -> str:
    """What an entry whose token GitHub refused waits for (#3371); ``""`` for any other."""
    if not entry.get("refused_logins"):
        return ""
    whose = " and ".join(f"{name}'s token" for name in entry.get("refused_logins") or [])
    return (f"held, no re-drive spent: the sweep runs it again once GitHub accepts {whose}; "
            "replace the token if it expired or was revoked")


def run_again(entry: dict) -> str:
    """How an entry the watchdog gave up on is run again: its stored event (``redrive_action``),
    or GitHub's redelivery when the stored payload is gone."""
    if entry.get("payload_missing"):
        from .failures import redeliver_hint
        return "its stored payload is missing, so " + redeliver_hint(entry)
    return f"run it again: `hermes dk redrive {entry.get('id') or '<id>'}`"


def accepted(entry: dict, probe: token_refused.Probe) -> set[str]:
    """The refused logins of ``entry`` whose token GitHub accepts now. Nothing is asked for an
    entry that would not be re-driven anyway."""
    from .failures import MAX_REDRIVES
    names = entry.get("refused_logins") or []
    if not names or not entry.get("redrivable") or int(entry.get("redrives") or 0) >= MAX_REDRIVES:
        return set()
    try:
        loop = config.by_repo(entry.get("repo"))
    except config.ConfigError:
        return set()                    # its gate would decline: it waits for the config too
    return {name for name in names if probe(loop, name) == "accepted"}


def can_drive(ledger, key: str, entry: dict, ok: set[str], scripts_dir) -> bool:
    """Whether the sweep can run ``entry``: its script and payload are there, and GitHub accepts
    every login it was refused for (``ok``, from ``accepted``)."""
    return (ok.issuperset(entry.get("refused_logins") or [])
            and (scripts_dir / f"{entry.get('gate')}.py").is_file()
            and (ledger.payload_dir / f"{key}.json").is_file())


def claim_by_hand(ledger, key: str, who: str, now: float) -> tuple[dict, str]:
    """Claim ``key`` for an operator's re-run (#3371): ``(entry, "")``, or why not. It takes
    no re-drive from the watchdog's allowance, and needs none left."""
    from .failures import CLAIM_LEASE_S, _number
    said: tuple[dict, str] = ({}, "no such gate failure")

    def fields(entry: dict) -> dict:
        nonlocal said
        held = entry.get("claim")
        if entry.get("resolved"):
            said = entry, f"already settled: {entry.get('resolution') or 'resolved'}"
            return {}
        if isinstance(held, dict) and _number(held.get("until")) > now:
            said = entry, "a watchdog sweep or another command is running it now; try again shortly"
            return {}
        new = {"claim": {"sweep": who, "until": now + CLAIM_LEASE_S}, "last_redrive_at": now}
        said = {**entry, **new}, ""
        return new
    ledger.update(key, fields)
    return said
