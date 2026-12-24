"""What a gate failure says and waits for when GitHub refused a login's token (#3371), and an
operator's own claim on one: the parts of ``failures`` that keep a dead token from using up an
event's re-drives, and that let a given-up event run again (``redrive_action``).
"""
from __future__ import annotations

import traceback

from .. import config, token_refused


def told(kind: str, exc, code: int, failed_reads: list, paused, refused: list[str]) -> tuple:
    """``(error_type, message, traceback)`` of ``failures.run``'s failure. A refused token (#3371) is
    named by its login first, and GitHub's answer to it is cut down to its status."""
    from .failures import DEFERRED
    if kind == "incomplete":
        said = "GitHubReadFailed", "; ".join(f"{m} {p}: {e}" for m, p, e in failed_reads[:4]), ""
    elif kind == DEFERRED:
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
    with ledger._locked():
        data = ledger._load_for_write()
        entry = data.get(key)
        if not isinstance(entry, dict):
            return {}, "no such gate failure"
        if entry.get("resolved"):
            return entry, f"already settled: {entry.get('resolution') or 'resolved'}"
        held = entry.get("claim")
        if isinstance(held, dict) and _number(held.get("until")) > now:
            return entry, "a watchdog sweep or another command is running it now; try again shortly"
        data[key] = {**entry, "claim": {"sweep": who, "until": now + CLAIM_LEASE_S},
                     "last_redrive_at": now}
        ledger._save(data)
        return dict(data[key]), ""
