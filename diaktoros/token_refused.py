"""A login whose token GitHub refuses (HTTP 401): told apart from an outage, and waited for (#3371).

A dead token (expired, revoked) refuses every call its login makes, while the loop's other
tokens still work. Counted like an outage it uses up every retry and re-drive, and nothing runs
again once it is replaced. So each 401 is noted here by login, and the work it stopped is held:

* a turn ends ``waiting`` with ``hold_line``'s error and no retry spent (``settle``; a claim-time
  read in ``claim_reads``). It is started again every ``POLL_S`` at the earliest; while the token
  is refused that costs a few GitHub reads and no model call.
* a gate event's ledger entry names the logins (``refused_logins``), and the watchdog re-drives
  it only once each of them is accepted again (``Probe``).

Only a 401 counts. A 5xx, a timeout, a 403 and a rate limit are handled as before. Every path
that sends a token reports its answer (``answered``), so a call the login makes successfully
after a 401 (an App's new token, #1780) withdraws the note. The words here never hold a token or
GitHub's answer.

Not covered: a token refused between a review's last check and its POST. The write is recorded
by then, so the run is never replayed, as with any other write that may have landed.
"""
from __future__ import annotations

import re
import threading
import time

from .util import log

# How soon a held turn may ask again. Under the watchdog's 15 minutes, so each sweep finds it due.
POLL_S = 10 * 60
_LINE = re.compile(r"held: GitHub refused (?P<who>.+)'s token \(HTTP 401\) — .+", re.S)
# GitHub's answer after the status, whatever its format: ``gh`` puts it on one line, unmarked, so
# the whole rest of that line goes. ``words``' own "(HTTP 401)" is followed by no answer.
_BODY = re.compile(r"(\bHTTP 401\b)(?!\))[^\n]*")

_lock = threading.Lock()
_seen: dict[str, tuple[str, float]] = {}    # login (any case) -> (login, when it was refused)


def answered(login: str | None, status: int | None) -> None:
    """GitHub answered ``status`` to a call made as ``login``. A 401 notes the refusal; any other
    answer below 500 means the token was accepted, so it withdraws one. A 5xx or no answer says
    nothing about the token."""
    name = str(login or "")
    if not name or status is None:
        return
    with _lock:
        if status == 401:
            _seen[name.casefold()] = (name, time.time())
        elif status < 500:
            _seen.pop(name.casefold(), None)


def since(started: float) -> list[str]:
    """The logins refused in this process at or after ``started`` (``time.time()``) and not
    accepted since, by name."""
    with _lock:
        return sorted(name for name, at in _seen.values() if at >= started)


def words(logins: list[str]) -> str:
    """The refusal in one phrase: whose token, and GitHub's status."""
    return "GitHub refused " + " and ".join(f"{name}'s token" for name in logins) + " (HTTP 401)"


def without_body(text: str) -> str:
    """``text`` with GitHub's answer to a 401 cut down to its status, and the rest of that line
    with it: nothing marks where the answer ends."""
    return _BODY.sub(r"\1", str(text or ""))


def hold_line(login: str) -> str:
    """The error of a run held for ``login``'s token."""
    return (f"held: {words([login])} — it runs by itself once GitHub accepts that login's "
            "token again")


def held_login(error: object) -> str:
    """The login a run's ``hold_line`` error names, or ``""`` for any other error."""
    found = _LINE.fullmatch(error) if isinstance(error, str) else None
    return found["who"] if found else ""


def notice_kind(row) -> str:
    """Which ``held`` notice a held run's is: one per hold. A token's hold is rechecked with a new
    time each poll, so it is told by its login, once; any other hold by when it resumes."""
    login = held_login(row["error"])
    return f"held:token:{login}" if login else f"held:{int(row['retry_at'] or 0)}"


def settle(sup, turn) -> None:
    """Hold a turn that failed because a token was refused: ``waiting``, no retry spent.

    Only a failure that would be retried, or one ``run_supervisor.token_failure`` names, is held:
    a final reason (a moved head, a policy) stands whatever else was refused, and an agent that
    never tried to write (#144) was not stopped by a token. A shadow turn is
    held only if its model never ran (it is a sample, never run twice). A turn with a write on
    record is never replayed: it ends as it did, its error naming the refused login."""
    from . import run_supervisor, trusted_turn
    names = since(turn.began)
    if names and turn.error:            # whatever becomes of the run, GitHub's answer is not kept
        turn.error = without_body(turn.error)
    if (not names or not turn.retry or turn.cancel or not turn.stopped
            or turn.paced_until is not None or trusted_turn.NEVER_CALLED in (turn.error or "")):
        return
    turn.retry = False
    with sup._connect() as con:
        wrote = run_supervisor.write_records(con, turn.run_id)
    if wrote is not None:
        turn.error = f"{words(names)}; {turn.error or 'the turn failed'}"[:600]
        return
    turn.error, turn.paced_until = hold_line(names[0]), time.time() + POLL_S


class Probe:
    """Whether GitHub accepts a login's token, asked at most once per login. One per sweep."""

    def __init__(self) -> None:
        self._said: dict[tuple[str, str], str] = {}

    def __call__(self, loop: dict | None, login: str) -> str:
        """``accepted``, ``refused``, or ``unknown`` when GitHub gave no answer about the token.
        A login the loop no longer has a credential for is ``accepted``: nothing waits for it."""
        if loop is None:
            return "accepted"
        key = (str(loop.get("repo") or ""), login.casefold())
        if key not in self._said:
            try:
                self._said[key] = self._ask(loop, login)
            except Exception as exc:  # noqa: BLE001 - its credential file is unreadable, say: the
                # work waiting for this login stays held, and the sweep goes on to the next
                log(f"cannot tell whether GitHub accepts {login}'s token: {type(exc).__name__}")
                self._said[key] = "unknown"
        return self._said[key]

    @staticmethod
    def _ask(loop: dict, login: str) -> str:
        from . import gh, github_app
        if gh.credential_path(loop, login) is None:
            return "accepted"
        if gh.token_path(loop, login) is None and github_app.is_app(loop, login):
            # The key itself, and first: a token minted before GitHub refused it works for up to
            # an hour more, and every turn asks who the key is (``github_app.principal``).
            key = github_app.key_answer(loop, login).status
            if key is None or key == 401 or key >= 500:
                return "refused" if key == 401 else "unknown"
        began = time.time()
        answer = gh.auth_probe(loop, login)
        if login.casefold() in {name.casefold() for name in since(began)}:
            return "refused"
        return "accepted" if answer.status is not None and answer.status < 500 else "unknown"


def waiting(loop: dict, entries: dict) -> dict[str, tuple[int, int]]:
    """What waits for each refused login of ``loop``: ``{login: (turns, gate events)}``, from the
    run ledger and the loop's gate-failure ``entries``."""
    from . import config
    from .state import ledger
    turns: dict[str, int] = {}
    events: dict[str, int] = {}
    db = config.host_path("ledger")
    if db.exists():
        con = ledger.read_only(db)
        try:
            rows = con.execute("SELECT error FROM runs WHERE repo=? AND state='waiting' AND "
                               "error LIKE 'held: GitHub refused %'", (loop["repo"],)).fetchall()
        finally:
            con.close()
        for (error,) in rows:
            if name := held_login(error):
                turns[name] = turns.get(name, 0) + 1
    for entry in entries.values():
        if isinstance(entry, dict) and not entry.get("resolved"):
            for name in entry.get("refused_logins") or []:
                events[name] = events.get(name, 0) + 1
    return {name: (turns.get(name, 0), events.get(name, 0)) for name in {**turns, **events}}


def sweep(loop: dict, watch: dict, now: float, cooldown: float, entries: dict) -> list[str]:
    """One alert per login whose refused token holds work, once per cooldown. A read token GitHub
    refuses has its own alert (#54, ``watch_health``); a read App whose key alone is refused still
    reads, so it is told here."""
    from . import gh, watch_mode
    lines, probe = [], Probe()
    for login, (turns, events) in sorted(waiting(loop, entries).items()):
        reads = login.casefold() == str(loop.get("read_token") or "").casefold()
        if (probe(loop, login) != "refused" or (reads and gh.auth_probe(loop).error)
                or not watch_mode.alert_due(watch, f"token:{login}", now, cooldown)):
            continue
        lines.append(f"⚠️ Diaktoros [{loop['id']}] {loop['repo']}: {words([login])} — expired or "
                     f"revoked? {turns} turn(s) and {events} gate event(s) wait for it. Replace "
                     "the token; they then run by themselves, no retry spent")
    return lines
