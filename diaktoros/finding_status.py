"""The fixer's status of each finding it answers (#2795), kept beside its answers.

The fixer's ``request_review --findings "F1=fixed,F2=not-fixed,F3=disputed"`` (the rule is
``wire.finding_status_error``, shared with the sandbox client) rides on the answers it posts. The
broker refuses an id that is not a finding open at the head (``findings.open_ids``) before the
request is spent, puts one host-written line naming every status at the end of the answers comment,
and keeps the map here, per PR, with the head it answered.

What the map is for: a head the fixer itself says is unfinished (any ``not-fixed``) goes back to
it before a review verdict is spent on it (#2795's bounce). So answers posted without the flag
clear it (they claim nothing), and a CI-fix turn, which posts no answers to findings, leaves it as
it was: a CI fix of a partial head is still partial.
"""
from __future__ import annotations

from . import findings, wire

FILE = "finding-status.json"     # {PR: {"head", "statuses": {"F1": "fixed", ...}}}
LABELS = {"fixed": "fixed", "not-fixed": "not fixed", "disputed": "disputed"}


def refusal(statuses: dict | None, entry: dict | None) -> str:
    """Why the broker refuses this request's statuses, ``""`` when it takes them (or there are
    none). ``entry`` is the PR's findings ledger (``State.findings_get``)."""
    if statuses is None:
        return ""
    error = wire.finding_status_error(statuses)
    if error:
        return error
    unknown = sorted(set(statuses) - set(findings.open_ids(entry or {})), key=findings.order)
    if unknown:
        open_now = ", ".join(findings.open_ids(entry or {})) or "none"
        return (f"--findings names {', '.join(unknown)}, which is not a finding open at this "
                f"head (open: {open_now})")
    return ""


def with_line(text: str, statuses: dict | None) -> str:
    """The answers ``text`` with the host's line naming each status after it; ``text`` as it is
    without statuses."""
    if not statuses:
        return text
    ids = sorted(statuses, key=findings.order)
    return (text.rstrip() + "\n\n**Fixer's status of each finding** (host-checked against the "
            "open findings): " + " · ".join(f"{key} {LABELS[statuses[key]]}" for key in ids))


def record(st, number: int, head: str, statuses: dict | None) -> None:
    """Keep the statuses the answers at ``head`` gave (none clears the PR's)."""
    with st.locked():
        data = st.kv_get(st.dir / FILE, {})
        data = data if isinstance(data, dict) else {}
        data[str(number)] = {"head": head, "statuses": dict(statuses or {})}
        st.kv_set(st.dir / FILE, data)


def read(st, number: int) -> tuple[str, dict]:
    """``(head, statuses)`` of the PR's last answers (``{}`` when they gave none), ``("", {})``
    when none were kept or the entry is junk."""
    with st.locked():
        data = st.kv_get(st.dir / FILE, {})
    entry = data.get(str(number)) if isinstance(data, dict) else None
    if not isinstance(entry, dict) or not isinstance(entry.get("statuses"), dict):
        return "", {}
    statuses = entry["statuses"]
    if statuses and wire.finding_status_error(statuses):
        return "", {}
    return str(entry.get("head") or ""), dict(statuses)


def not_fixed(st, number: int) -> list[str]:
    """The ids the fixer's last answers marked ``not-fixed``, in finding order."""
    return sorted((k for k, v in read(st, number)[1].items() if v == "not-fixed"),
                  key=findings.order)
