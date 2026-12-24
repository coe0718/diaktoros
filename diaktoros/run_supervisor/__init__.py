"""Durable, fail-closed route-run ledger with isolated production worker.

A launch intent is committed before creating a child; ambiguous launches are
quarantined rather than retried. Fixture mode accepts a trusted fake command.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request

from .. import hostdirs
from ..hostdirs import WORKER_ENV, HostStateGone

from .. import ci_decline, util
from ..state import ledger
from ..config import DEFAULT_TURN_BUDGET_S
from .. import envnames
from . import records   # Supervisor's record-table methods: records.LedgerRecords, inherited
from . import turns   # Supervisor's claim and turn methods: turns.ClaimAndLaunch, inherited (#758)
from . import shadow_turns   # the shadow's turn steps: shadow_turns.ShadowTurns, inherited
from . import bounce_turns   # the bounce turn's steps (#2795): bounce_turns.BounceTurns, inherited
from . import notices   # Supervisor's operator notices: notices.OperatorNotices, inherited (#1349)
from . import intake   # Supervisor's intake, retry and cancel: intake.RunIntake, inherited (#1349)
from . import workers   # Supervisor's worker lifecycle and recovery: workers.WorkerLifecycle, inherited (#1349)
from . import views
from . import waits   # one worker-log line per wait, read back by `history` (#2080)
from . import ledger_schema   # the ledger's tables and migrations, as ledger_schema.<name>
from . import issue_stop   # an issue-fix turn its issue's close stopped (#2248)
from .turns import _ClaimRead, _Launch, _Turn  # noqa: F401 - the state classes, re-exported (#758)

SILENT = "[SILENT]"
# Worker stderr (one diagnostic line, or a traceback) goes to <ledger>.workers.log, rotated
# once to .1 by the host when it reaches this size; a worker never writes past it (#2302).
WORKER_LOG_MAX = 256 * 1024
REVIEWED_PR_INELIGIBLE = 'reviewed_pr_ineligible:'
ACTIVE = ("claimed", "launching", "running", "uncertain")
# A run that may still record (or rule): not yet ended. An adjudicator run past these that never
# ruled files none of the follow-ups it asked for (#1864).
NOT_ENDED = ("pending", "waiting", "claimed", "launching", "running")
# A review turn whose PR head moved before it started (the claim's read, or the worker's sweep of
# waiting rows): cancelled. A fixer's push requests the next review itself; any other move (a
# review-only author's push, a base merge by the host or by "Update branch") does not, so the
# watchdog delivers it for the new head (``views.moved_review``).
REVIEW_HEAD_MOVED = 'PR head moved before the review started'
# A fix turn whose PR head moved, or whose verdict there stopped asking for changes, before it
# started: cancelled at its claim. A carried change request is owed it again (``fix_rescue``, #2759).
FIX_VERDICT_SUPERSEDED = 'fixer verdict superseded'
MAX_ATTEMPTS = 3
# Issue #53: a turn that failed before any external write is not dead. It waits
# (``waiting``, ``retry_at``) with exponential backoff and is relaunched up to MAX_RETRIES
# times, then ``failed``. A redelivered event re-arms a failed pre-write run while its
# ``retries`` stay under MAX_REARMS; past that only ``retry`` (an operator) resets it.
# "No write happened" is decided from the host's own write-ahead records, never from the
# exit code: every sandbox write goes through the run's broker, which commits a review
# receipt claim, a push intent or a ruling row keyed by the run ID *before* the external
# call (see ``write_evidence``). A run with any of those, or one ever quarantined as
# uncertain, is never re-armed.
MAX_RETRIES = 4
# Review after CI (#241): a reviewer turn whose head still has checks running waits, re-reading
# CI every CI_POLL_S, for at most CI_WAIT_MAX_S from when the run was queued; then it reviews
# anyway and its prompt says what never finished.
CI_HOLD = "held: waiting for CI"
# A shadow held for its reviewer turn's verdict (#1647): polled like a CI hold.
VERDICT_HOLD = "held: waiting for the reviewer's verdict"
# An issue fix a maintainer's reply woke waits ``reply_settle_seconds`` first (#2248), so a close
# right after the reply ends it at the claim's eligibility read, before any model runs.
SETTLE_HOLD = "held: settling after a maintainer's reply"
# A fixer push held as one that may have written, and the host's proof that one wrote nothing
# (#1763): settled runs are failed, not reconciled, so `retry` and a redelivery re-arm them.
PUSH_QUARANTINE = "post-write push quarantine: "
PUSH_SETTLED = "push quarantine settled: nothing written:"
# A claim whose GitHub read failed is backed off (#53) with an error starting this way. The
# worker that backed it off stays for the first backoff and schedules it (#1302): otherwise
# only the next watchdog sweep, up to a sweep interval later, would start it.
CLAIM_READ_FAILED = "claim-time read failed"
CI_POLL_S = 90
POLLER_MAX_S = 3600.0   # the one lingering CI poller (#2609) hands over after this long
POLL_SLICE_S = 30.0     # and sleeps at most this long, to see rows held meanwhile
# The CI light poll's live maintainer-hold read (#1708): once per this many seconds of a hold,
# so a hold the watchdog sweep has not recorded yet is still seen within this bound.
CI_HOLD_READ_S = 10 * 60
CI_WAIT_MAX_S = 60 * 60
MAX_REARMS = 8
RETRY_BASE = 120.0
RETRY_CAP = 3600.0
# #2608: a claim read that failed while GitHub's rate limit was spent waits for the reset (plus
# this margin), spending no attempt; for at most LIMIT_WAIT_MAX from its first such wait.
LIMIT_WAIT = "waiting for the GitHub API limit to reset"
LIMIT_SINCE = "limit waits since"
LIMIT_BOUND = "the limit wait's bound"
LIMIT_MARGIN_S = 30.0
LIMIT_WAIT_MAX = 6 * 3600.0
# What a turn's output leaves in ``runs.detail`` (#1658): the sandbox is discarded, so the last
# 8 KB of stdout (the agent's own closing text) and 2 KB of stderr are kept, redacted. The one
# place the split is named: ``output_detail``, the fixture worker's file tail and the production
# turn's capture (``trusted_turn``) all read these. What is *shown* stays short: an operator
# notice prints only the last ``DETAIL_SHOWN_BYTES`` of it, and ``explain`` its last 6 lines,
# each cut to 200 characters. The fixture's file tail and the production capture hand
# ``output_detail`` ``DETAIL_MARGIN`` times what it stores of each stream, so its redaction sees a
# token split by the final cut whole (#2083); ``_CUT_EDGE`` drops what the window's edge cut (#2176).
# A cut shows as ``DETAIL_CUT``; a capture's cut is told ``output_detail`` apart from the text (#2697).
DETAIL_CUT = '[…]'
_CUT_EDGE = re.compile(r'\A\s*(?:(?:earer|arer|rer|er|r|oken|ken|en|n)\s+\S+|\S+(?=\s))')
DETAIL_STDOUT_BYTES = 8192
DETAIL_STDERR_BYTES = 2048
DETAIL_BYTES = DETAIL_STDOUT_BYTES + DETAIL_STDERR_BYTES
DETAIL_SHOWN_BYTES = 1200
DETAIL_MARGIN = 4
REARMABLE = ("failed", "cancelled")
SEATS = ("reviewer", "fixer", "adjudicator", "triage", "issue_fixer", "shadow")
# A second reviewer model in no-write mode (#218). It runs beside the real loop and never in it:
# no PR occupancy, no seat claim, no notice, no write. Everything keyed by seat leaves it out by
# construction; the few queries over every row of a PR name it (``NOT_SHADOW``).
SHADOW = "shadow"
NOT_SHADOW = "seat != 'shadow'"
RULINGS = ("ACCEPT", "REJECT", "RESPEC")
# Host-limit settings the sandboxed worker must inherit. The worker starts from the scrubbed
# environment built in Supervisor._spawn, so an override the operator set for the gateway is
# otherwise dropped before contained.py reads it — silently, while `doctor` and `selftest`, which
# run in the CLI's own environment, report it as in force. That is a remedy nobody can use: the
# documented answer to "my build outgrew the cap" would do nothing in production.
# Anything added here must be a name a worker reads directly (``contained._size_from_env``, ``deps``);
# tests/test_sandbox_limits.py asserts they stay in step.
HOST_LIMIT_ENV = (*envnames.both("CRATE_CACHE_GIB"), *envnames.both("CHECKOUT_SIZE_GIB"),
                  *envnames.both("SCRATCH_SIZE_GIB"))
# Terminal states of the optional PR comment. 'posting' is a durable pre-POST intent: a
# worker that dies after it can never tell whether GitHub accepted the comment, so it is
# reported as uncertain and never replayed.
COMMENT_STATES = ("pending", "none", "denied", "posting", "posted", "uncertain")
_WORKERS: list[subprocess.Popen] = []

DEPS_MAX = 600                  # the ledger's dependencies line (``deps.LEDGER_MAX``)
# Why a fixer row is cancelled at claim instead of launched. A run admitted while pushes were
# off can never publish (a later opt-in does not authorize it, #22); a run whose loop was opted
# out after admission would be refused at the broker. Either way the turn would only spend a
# model conversation, so it never starts.
FIXER_NOT_ADMITTED = ("fixer push not admitted: unattended fixer pushes were off when this "
                      "verdict was enqueued, and a redelivered event never upgrades that — "
                      "no turn launched; after opting in, an operator `retry` re-admits it")
FIXER_PUSH_REVOKED = ("fixer push revoked: unattended fixer pushes were disabled after this "
                      "run was admitted — no turn launched")
# Before a run exists (the gate's push-off hold): the policy alone is the denial (#81). The
# queue entry still carries the exact enable command alongside it.
FIXER_PUSH_OFF = ("unattended fixer pushes are off for this loop — the changes-requested "
                  "verdict waits for the operator")
# The exact reasons a push-policy cancellation is recorded with, the pre-#97 wording of the
# not-admitted one included (rows on an existing ledger). The one definition runs_view,
# next_step, cmd_retry and Supervisor.retry share: matched exactly, never by a prefix or LIKE.
_FIXER_NOT_ADMITTED_BEFORE_97 = (
    "fixer push not admitted: unattended fixer pushes were off when this verdict was enqueued, "
    "and a later opt-in cannot authorize this run — no turn launched; this head needs a manual "
    "fix or a new commit")
# An issue fix the worker cancels (or `retry` refuses) because ``config.issue_fixes_enabled`` is
# false names the condition(s) that failed (#980), not the fixer-push cause alone. One wording
# per combination, so the exact-match list below stays exact.
ISSUE_FIX_OFF = "issue fixes are off"
ISSUE_FIX_LAUNCH_SUFFIX = " — no turn launched"


def issue_fix_off_reason(loop: dict) -> str:
    """Why issue fixes are off for ``loop`` (the failed conditions of
    ``config.issue_fixes_enabled``), or '' when they are on."""
    from .. import config
    failed = config.issue_fixes_off(loop)
    if not failed:
        return ""
    return f"{ISSUE_FIX_OFF}: " + " and ".join(
        why for key, why in config.ISSUE_FIX_CONDITIONS if key in failed)


def _issue_fix_cancellations() -> tuple[str, ...]:
    import itertools
    from .. import config
    whys = [why for _, why in config.ISSUE_FIX_CONDITIONS]
    return tuple(f"{ISSUE_FIX_OFF}: " + " and ".join(combo) + ISSUE_FIX_LAUNCH_SUFFIX
                 for size in range(1, len(whys) + 1)
                 for combo in itertools.combinations(whys, size))


ISSUE_FIX_CANCELLATIONS = _issue_fix_cancellations()
POLICY_CANCELLATIONS = (FIXER_NOT_ADMITTED, FIXER_PUSH_REVOKED, _FIXER_NOT_ADMITTED_BEFORE_97,
                        *ISSUE_FIX_CANCELLATIONS)


# An operator's cancel (#1148, `hermes dk cancel`). Never re-armed by a redelivered event or a
# sweep; only `hermes dk retry` re-arms it, on purpose. A new head queues a fresh run as usual.
OPERATOR_CANCEL = "cancelled by an operator (hermes dk cancel)"
OPERATOR_STOPPED = OPERATOR_CANCEL + ": the turn was stopped"
# Not started yet: cancelled at once (``uncertain`` if it holds a write-ahead record). Launching or
# running: the owning worker stops the turn.
CANCEL_AT_ONCE = ("pending", "blocked", "waiting", "claimed")
CANCEL_BY_WORKER = ("launching", "running")


def operator_cancelled(error: object) -> bool:
    """Whether a run's error is an operator's cancel (#1148)."""
    return isinstance(error, str) and error.startswith(OPERATOR_CANCEL)


class TurnCancelled(Exception):
    """The operator cancelled this run while its turn was launching or running (#1148)."""


CANCEL_POLL_S = 0.5


def wait_or_cancel(child, timeout: float, cancel: threading.Event | None) -> int:
    """``child.wait(timeout)``, raising ``TurnCancelled`` as soon as ``cancel`` is set (#1148)."""
    deadline = time.monotonic() + timeout
    while True:
        if cancel is not None and cancel.is_set():
            raise TurnCancelled(OPERATOR_STOPPED)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(child.args, timeout)
        try:
            return child.wait(timeout=min(remaining, CANCEL_POLL_S) if cancel is not None
                              else remaining)
        except subprocess.TimeoutExpired:
            continue


class LedgerMissing(HostStateGone):
    """A worker found no usable ledger (missing, empty or not SQLite); it creates none."""


def _has_content(path: Path) -> bool:
    """A non-empty regular file at ``path``, by stat alone.

    Never open(): closing any descriptor on a database file drops every POSIX lock this
    process holds on it, including those of its live SQLite connections.
    """
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def ledger_marker(db: str | Path) -> Path:
    """The host's record, beside the ledger, that a ledger existed at ``db``."""
    db = Path(db)
    return db.with_name(db.name + ".present")


def production_ledger() -> Path:
    """The run ledger every host caller uses: ``$HERMES_HOME/state/diaktoros-runs.sqlite``
    (``review-loop-runs.sqlite`` until ``migrate`` moves it)."""
    from .. import config
    return config.host_path("ledger")


def record_operator_action(repo: str, pr: int, action: str) -> None:
    """Note an operator's step on a PR in the production ledger, for the report (#678). A plain
    host Supervisor: it needs no runtime file. Best effort: never raises past a bad name."""
    try:
        Supervisor(production_ledger()).record_operator_action(repo, pr, action)
    except ValueError:
        raise
    except Exception as exc:
        util.log(f"operator action {action} on {repo}#{pr} not recorded: {exc}")


def presence_marker() -> Path:
    """The host's record, in the loop config dir, that the production ledger existed.

    It survives a wipe of the whole state dir (which takes the beside-ledger marker with it),
    so that loss is reported instead of looking like a first install. Every host-side
    ``Supervisor`` of the production ledger checks and keeps it by default, whoever opens it
    first (gate, watchdog, selftest, the ``status`` CLI, observer…); a worker never writes it.
    """
    from .. import config
    return config.config_dir() / ".ledger-present"


def forget_ledger_presence() -> bool:
    """Forget that the production ledger existed; True if a marker was removed.

    Call it when the last loop is uninstalled (``cli.cmd_uninstall`` does), so that a real
    fresh install later is not reported as a vanished ledger.
    """
    try:
        presence_marker().unlink()
        return True
    except FileNotFoundError:
        return False


def _canonical(path) -> str:
    """Which file ``path`` names, not how it is spelled: ``~`` expanded, symlinks resolved.

    A symlinked ``~/.hermes`` or an aliasing ``HERMES_HOME`` names the same ledger as the
    canonical path, and a path whose tail does not exist yet resolves through its existing
    part, so a wiped state dir still compares equal to the ledger it held.
    """
    return os.path.realpath(os.path.expanduser(str(path)))


def _report_lost_ledger(db: Path, presence) -> tuple[bool, Path | None]:
    """A host open's check, before it creates anything: did ``db`` vanish, or is it empty?

    ``presence`` defaults to ``presence_marker()`` for the production ledger. A ledger that is
    gone or empty while its beside-ledger marker or ``presence`` records it has vanished: one
    stderr line says so. An empty file nobody recorded gets its own line, so it is never
    adopted silently. Returns whether it vanished, and the ``presence`` marker path to use.
    """
    empty = db.is_file() and db.stat().st_size == 0
    if presence is None and _canonical(db) == _canonical(production_ledger()):
        presence = presence_marker()
    presence = Path(presence) if presence is not None else None
    vanished = (not db.is_file() or empty) and (ledger_marker(db).is_file()
                                                or _names(presence, db))
    if vanished:
        print(f"diaktoros: run ledger {db} vanished since it was last opened; creating "
              f"a fresh, empty ledger. Earlier runs, holds and notices are not in it.",
              file=sys.stderr)
    elif empty:
        # SQLite treats an empty file as a new database; say so, never adopt it silently.
        print(f"diaktoros: run ledger {db} was an empty file; initializing it as a "
              f"new, empty ledger", file=sys.stderr)
    return vanished, presence


def _names(presence: Path | None, db: Path) -> bool:
    """Does the config-dir marker record the ledger ``db`` is (by file, not spelling)?"""
    try:
        return presence is not None and _canonical(presence.read_text().strip()) == _canonical(db)
    except OSError:
        return False


class FixerPushDisabled(ValueError):
    """The host policy does not admit an unattended fixer turn for this repository."""

    def __init__(self, repo: str):
        super().__init__(f"unattended fixer pushes are off for {repo}")


class IssueIneligible(ValueError):
    """An issue fix that may no longer run (closed, relabelled, author no longer allowed).

    Raised before launch, so no model ran: the turn ends ``cancelled`` with this reason, not
    ``failed`` (#723). A ``ValueError`` so the broker's publication check still denies on it."""


class ReviewHeadMoved(ValueError):
    """A review turn whose PR head moved after its claim, found before launch (#2468): no model
    ran, so it ends ``cancelled`` with ``REVIEW_HEAD_MOVED``, as a move found at the claim does,
    and the watchdog delivers the review to the new head."""


class RetryableError(Exception):
    """A pre-write failure worth another attempt (an unreadable read, a transient outage)."""


class DependencyUnknown(RetryableError):
    """An issue fix held only by prerequisites that could not be read, none seen unmet (#1655):
    the broker's publication check retries it, where an unmet one is denied."""


def backoff(retries: int) -> float:
    """Seconds before retry number ``retries`` (1-based): 2m, 4m, 8m, … capped at 1h."""
    return min(RETRY_BASE * 2 ** max(0, retries - 1), RETRY_CAP)


def _window(text: object, limit: int) -> tuple[bool, str]:
    """The last ``limit`` bytes of a turn's output, printable, and whether that cut it."""
    text = text.decode(errors='replace') if isinstance(text, bytes) else text
    text = text if isinstance(text, str) else ''
    text = ''.join(ch if ch in '\n\t' or ch.isprintable() else '?' for ch in text).strip()
    data = text.encode()
    return (False, text) if len(data) <= limit else (True, data[-limit:].decode(errors='ignore'))


def tail(text: object, limit: int = DETAIL_BYTES) -> str:
    """The last ``limit`` bytes of a turn's output, printable, for the ledger and notices."""
    cut, text = _window(text, limit)
    return DETAIL_CUT + text if cut else text


def output_detail(stdout: object, stderr: object, cut: tuple[str, ...] = ()) -> str | None:
    """The last ``DETAIL_STDERR_BYTES`` of stderr and ``DETAIL_STDOUT_BYTES`` of stdout, redacted
    (``selftest.Redactor``) before the final cut, so a token is matched whole. Then a cut window drops
    its edge's first word (a cut ``Bearer``/``token``: with its value), a rest no pattern matches (#2176).
    A window is cut when this cut it or the caller's capture did, which ``cut`` names ('stdout',
    'stderr'): out of band, so a stream that prints ``DETAIL_CUT`` itself stays whole (#2697)."""
    from .. import selftest
    redact, parts = selftest.Redactor(), []
    for name, value, limit in (('stderr', stderr, DETAIL_STDERR_BYTES),
                               ('stdout', stdout, DETAIL_STDOUT_BYTES)):
        cut_here, window = _window(value, DETAIL_MARGIN * limit)
        window = redact(window)                   # whole credentials masked first, then the edge
        if (cut_here or name in cut) and window:
            window = DETAIL_CUT + _CUT_EDGE.sub('', window, count=1)
        text = tail(window, limit)
        parts += [f'{name}: {text}'] if text else []
    return '\n'.join(parts) or None


def _file_tail(handle, limit: int) -> tuple[bytes, bool]:
    """The last ``limit`` bytes of an output file, and whether that cut it (#2697)."""
    size = handle.seek(0, os.SEEK_END)
    handle.seek(max(0, size - limit))
    return handle.read(), size > limit


def account_hold(error: str) -> bool:
    """Whether a ``held:`` line is a closed account's (``pacing.hold_line``: a usage window or an
    unavailable provider), which ``retry --clear-hold`` reopens (#619), not a daily cap. The
    marks are ``pacing``'s, shared with the writer and with ``clear_hold``'s SQL (#2220)."""
    from .. import pacing
    return pacing.closed_account(error)


# The words a daily-cap ``held:`` line carries (#219, #480): its writers in ``turns`` and the
# readers below (``hold_remedy``, ``waiting_hold``) share them, so one wording decides all three.
DAILY_TURN_CAP = "daily turn cap"
DAILY_TOKEN_BUDGET = "daily token budget"
REVIEW_ONLY_LABEL = "review-only"       # the review-only pool's name in its cap's line
# The exact structure of ``daily_hold_line`` and ``ci_hold_line`` (#674): ``waiting_hold`` reads
# back only what those writers produce, never a line that merely mentions the words.
_DAILY_LINE = re.compile(r"held: (?:%s) (?:%s|%s) \(\d+\) reached — resumes \S" % (
    "|".join((REVIEW_ONLY_LABEL, *SEATS)), re.escape(DAILY_TURN_CAP), re.escape(DAILY_TOKEN_BUDGET)))
_CI_LINE = re.compile(re.escape(CI_HOLD) + r" on [0-9a-f]{7} — (.+)", re.S)
# A red head's hold (#1110), after its failed count: unlike every other CI wait it outlasts
# CI_WAIT_MAX_S. A shadow's draft wait waits for ready, not CI, and has no time limit.
CI_FAILED_WAIT = ("required check(s) failed — the review starts when they pass (re-run them on "
                  "GitHub) or a new head is pushed")
CI_DRAFT_WAIT = "the PR is a draft, waiting for ready"
# A fixer's red head while its CI-fix turn goes first (#539), after its failed count. Only that
# turn order ends at CI_WAIT_MAX_S: the same failed checks then hold the review as a red head's.
CI_FIXER_FIRST = "check(s) failed, the fixer is taking them first"


def daily_hold_line(label: str, what: str, cap: int, resumes: str) -> str:
    """A daily cap's ``held:`` line: ``what`` is ``DAILY_TURN_CAP`` or ``DAILY_TOKEN_BUDGET``."""
    return f"held: {label} {what} ({cap}) reached — resumes {resumes}"


def ci_hold_line(head: str, why: str) -> str:
    """A CI hold's ``held:`` line: every writer (the reviewer's hold and poll, the shadow's
    gate) words it here."""
    return f"{CI_HOLD} on {head[:7]} — {why}"[:600]


def hold_remedy(seat: str, error: str) -> str:
    """The setting that lifts a daily-cap hold, or '' for a hold no cap explains (a usage
    window). The review-only cap is its own setting: on the reviewer seat it used to be given the
    reviewer's general cap, which does not lift it (live on #605, 2026-10-10)."""
    if DAILY_TOKEN_BUDGET in error:
        return "seats.<seat>.daily_tokens in the loop file or the settings form (blank = none)"
    if DAILY_TURN_CAP not in error:
        return ""
    if "review-only daily turn cap" in error:
        return "set --review-only-daily N (0 = no cap)"
    return {"issue_fixer": "triage --fix-daily-turns N",
            "triage": "triage --daily-turns N",
            "reviewer": "set --reviewer-daily-turns N",
            "fixer": "set --fixer-daily-turns N"}.get(
        seat, "seats.adjudicator.daily_turns in the loop file")


def waiting_hold(error: object) -> str:
    """Which host-written hold a waiting run's recorded ``error`` is (#674), or '' when it is
    none of them: ``ci`` (``ci_hold_line``: checks running, missing or cancelled, or a base
    conflict; this wait ends at a CI event, a new head, or CI_WAIT_MAX_S, whichever comes first,
    though failed checks may still hold the review after it), ``ci_fixer_first``
    (``CI_FIXER_FIRST``: the fixer goes first until CI_WAIT_MAX_S at the latest; the failed checks
    then hold it with no time limit), ``ci_failed`` (``CI_FAILED_WAIT``: no time limit, only green
    checks or a new head end it), ``provider_window`` (``pacing.hold_line``'s closed account) or
    ``daily_cap`` (``daily_hold_line``, until local midnight) or ``token_refused``
    (``token_refused.hold_line``, until GitHub accepts that login's token, #3371). Only those writers' exact line
    structure decides: any other ``held:`` line, a lookalike that merely mentions their words, the shadow's
    draft wait, a retry backoff or a read failure is ''. The caller decides that the row is
    waiting and that no write evidence overrides it; this never grants a retry."""
    if not isinstance(error, str):
        return ""
    ci_line = _CI_LINE.fullmatch(error)
    if ci_line is not None:
        if ci_line[1] == CI_DRAFT_WAIT:
            return ""
        if re.fullmatch(r"\d+ " + re.escape(CI_FIXER_FIRST), ci_line[1]):
            return "ci_fixer_first"
        return ("ci_failed" if re.match(r"\d+ " + re.escape(CI_FAILED_WAIT) + r"(?: |\Z)",
                                        ci_line[1]) else "ci")
    from .. import pacing, token_refused
    if pacing.is_hold_line(error):
        return "provider_window"
    if token_refused.held_login(error):
        return "token_refused"
    return "daily_cap" if _DAILY_LINE.match(error) else ""


def retryable(exc: BaseException) -> bool:
    """Whether a pre-write exception is plausibly transient. Unknown kinds are not retried
    automatically; they still fail *pre-write*, so a redelivery or ``retry`` re-arms them."""
    import urllib.error
    from .. import seat_model, trusted_fetch
    if isinstance(exc, (RetryableError, subprocess.TimeoutExpired, TimeoutError,
                        ConnectionError, urllib.error.URLError)):
        return True
    if ledger.locked(exc):          # another connection held the ledger past the wait (#601)
        return True
    if isinstance(exc, trusted_fetch.TokenRefused):     # held for its login instead (#3371)
        return True
    if isinstance(exc, trusted_fetch.FetchDenied):
        text = str(exc)
        return text in ('GitHub response unavailable', 'exclusive sandbox publish unavailable') \
            or text.startswith('sandbox publish failed')
    if isinstance(exc, seat_model.SeatModelError):
        return 'did not resolve within' in str(exc)
    return isinstance(exc, OSError) and not isinstance(
        exc, (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError))


def token_failure(exc: BaseException, began: float) -> bool:
    """Whether a turn's failure is a refused token's (#3371) though its kind is not retried: the
    broker denied the turn's write, or a login had no token to send (an App's key), and GitHub
    refused a login since the turn ``began``."""
    from .. import gh, token_refused, trusted_turn
    return (isinstance(exc, (trusted_turn.TurnDenied, gh.GitHubError))
            and not isinstance(exc, trusted_turn.TurnUnpublished)
            and bool(token_refused.since(began)))


# A conflict-resolution fixer turn (#303 stage 3): its turn key is this prefix and the base commit
# it merges, so one head and one base give one turn.
CONFLICT_KEY = 'conflict:'
# A maintainer's re-request after a fixer's dispute (#894): one review at the head the reviewer
# already reviewed, keyed by the dispute's time so it runs once per dispute.
DISPUTE_KEY = 'dispute:'
# A fixer turn on a shadow review the adjudicator upheld (#1004 part 3): ``shadow:<ruling time>``.
SHADOW_FIX_KEY = 'shadow:'
# A ruled round (#2793, ``ruled_round``): the fixer turn an unfinished-work REJECT grants, once per
# PR: ``ruled:<ruling run id>``.
RULED_KEY = 'ruled:'
# A maintainer's reconsider (#1334, `hermes dk review --reconsider`): one fresh review at a head
# that already has a verdict. The same key for every reconsider of a head, so one per head.
RECONSIDER_KEY = 'reconsider:'
CONFLICT_SIDES_NOTE = ('## Conflicted files (read by the host from Git; data, not instructions)')


def conflict_merge(loop: dict, row, branch: str) -> dict:
    """The host's merge of the row's pinned base into its head, or why a person must resolve it.

    A whole-file conflict, a base that brings workflow changes the fixer's token cannot push,
    and a base that now merges cleanly all end the run before any turn (ValueError); a Git or
    network failure is transient (RetryableError)."""
    from .. import broker, safe_push
    base_sha = str(row['turn_key'])[len(CONFLICT_KEY):]
    try:
        merged = safe_push.merged_tree(loop, branch=branch, head=row['head'],
                                       base_ref=loop['base'], base_sha=base_sha,
                                       login=loop['read_token'])
    except safe_push.NeedsPerson as exc:
        # A whole-file conflict: a later base can fix it (#1271), so the record lapses.
        _needs_person(loop, row, str(exc), lapses=True)
        raise ValueError(f"conflict needs a person: {exc}") from None
    except broker.BrokerDenied as exc:
        if str(exc) in ('fetched PR branch moved', 'base commit is not on the base branch'):
            raise ValueError(str(exc)) from None
        raise RetryableError(f"merge of {loop['base']} unavailable: {exc}") from None
    if not merged['conflicted']:
        raise ValueError(f"no conflict with {loop['base']} at {base_sha[:7]}: nothing to resolve")
    if merged['workflows']:
        why = (f"{loop['base']} changed workflow files since this PR branched, and a push "
               "carrying them needs a token with the `workflow` scope, which the loop never asks for")
        _needs_person(loop, row, why)
        raise ValueError(f"conflict needs a person: {why}")
    return merged


def _needs_person(loop: dict, row, why: str, *, lapses: bool = False) -> None:
    """Record that this head's conflict is a person's (#1154's notices), so the watchdog does not
    queue it again on every merge. ``lapses``: a later base may fix it (a whole-file conflict,
    #1271), so the record holds for ``conflict_person.WHOLE_FILE_RETRY_S`` only; otherwise (the
    workflow-scope refusal) it holds until a new head. Best effort."""
    try:
        from .. import conflict_person, state as state_mod
        conflict_person.record(state_mod.state_for(loop), int(row['pr']), str(row['head']), why,
                               lapse_s=conflict_person.WHOLE_FILE_RETRY_S if lapses else None)
    except Exception as exc:
        util.lost("a conflict left for a person was not recorded", exc, loop)


UNPUBLISHED = 'agent exited without a confirmed scoped write'
PUBLISH_NUDGE = ('**Your previous attempt at this turn ended without publishing anything: its work '
                 'was discarded with its sandbox.** Nobody can publish for you. This time, finish '
                 'the work and end the turn with the broker write described below.\n\n')


def _conflicts_at_head(pr: object, head: str) -> bool:
    """The PR is open, out of draft, at ``head`` and conflicts with its base (GitHub runs
    no CI on it). A closed or draft PR is not a conflict hold: the claim's eligibility
    checks supersede or wait on it. Shared by the reviewer's and the shadow's CI gates."""
    return (isinstance(pr, dict) and pr.get("mergeable_state") == "dirty"
            and pr.get("state") == "open" and pr.get("draft") is False
            and isinstance(pr.get("head"), dict) and pr["head"].get("sha") == head)


def unpublished_before(row) -> bool:
    """Whether this run was granted #144's re-run: its last attempt exited without calling the
    broker, or an earlier one did (``reran``, written when the re-run was granted, so a
    pre-launch failure of the re-run that overwrites ``error`` does not lose it, #2789; an
    operator's retry clears it)."""
    return UNPUBLISHED in (row['error'] or '') or bool(dict(row).get('reran'))


def write_records(con, run_id: str) -> str | None:
    """The host's write-ahead record of an external write this run began, if any.

    The sandbox holds no GitHub credential; its only writes are the run broker's, and each
    commits one of these, keyed by the run ID, before the external call. Every table this
    function checks is listed here:

    - ``runs`` push_intent / push_confirmed: a fixer push (its review request needs a
      confirmed push first)
    - ``review_receipts``: a review receipt claim (reviewer)
    - ``rulings``: a ruling (adjudicator; the optional PR comment follows it)
    - ``disputes``: a recorded dispute
    - ``declines``: a CI fix's or a conflict turn's recorded decline (#1526, #2034), named by its
      kind; not one whose answers comment was definitely not posted (no row, or 'denied', #2670)
    - ``fixer_answers``: a fixer's answers comment, but not one 'denied' before any POST (#2320):
      'posting' precedes the POST, 'uncertain' is an unknown outcome (reconcile, never replay,
      #1052). It is an answers-only run's (a dispute, a partial view) only write-ahead record
    - ``triage_results``: a triage result (triage; its labels and comment follow it)
    - ``issue_fixes``: a recorded issue fix, but not one denied because its issue closed
      (the broker's pre-write read, #2248: ``issue_stop.recorded``)
    - ``filed_issues``: a reviewer-filed issue whose outcome is ambiguous ('recorded' or
      'uncertain'; 'posted' and 'denied' are known outcomes and do not count)

    A run holding any of them may have written, so ``complete_uncertain`` and ``retry``
    refuse to re-arm it.
    """
    row = con.execute('SELECT push_intent,push_confirmed FROM runs WHERE id=?',
                      (run_id,)).fetchone()
    if row is not None and (row['push_intent'] is not None or row['push_confirmed'] is not None):
        return 'fixer push recorded'
    receipt = con.execute('SELECT state FROM review_receipts WHERE run_id=?', (run_id,)).fetchone()
    if receipt is not None:
        return f"review receipt {receipt['state']}"
    if con.execute('SELECT 1 FROM rulings WHERE run_id=?', (run_id,)).fetchone():
        return 'ruling recorded'
    if con.execute('SELECT 1 FROM disputes WHERE run_id=?', (run_id,)).fetchone():
        return 'dispute recorded'
    if declined := ci_decline.write_record(con, run_id):
        return declined
    answers = con.execute("SELECT state FROM fixer_answers WHERE run_id=? AND state!='denied'",
                          (run_id,)).fetchone()
    if answers is not None:
        return f"fixer answers {answers['state']}"
    if con.execute('SELECT 1 FROM triage_results WHERE run_id=?', (run_id,)).fetchone():
        return 'triage recorded'
    if issue_stop.recorded(con, run_id):
        return 'issue fix recorded'
    # A reviewer-filed issue whose POST outcome is ambiguous ('recorded' = written ahead of the
    # call, 'uncertain' = response lost) may exist on GitHub: reconcile, never replay (#773).
    # 'posted' (confirmed) and 'denied' (refused) are known outcomes and do not count.
    if con.execute("SELECT 1 FROM filed_issues WHERE run_id=? AND state IN "
                   "('recorded','uncertain')", (run_id,)).fetchone():
        return 'filed issue outcome unknown'
    return None


def write_evidence(con, run_id: str) -> str | None:
    """Why a run may have written (so must never be re-armed), or None for a pre-write run.

    Beyond the write-ahead records, a run that is or ever was quarantined as uncertain
    (reconciled by an operator, or a post-write push hold) counts as having written: the
    quarantine exists precisely because nobody could tell.
    """
    row = con.execute('SELECT state,error FROM runs WHERE id=?', (run_id,)).fetchone()
    if row is None:
        return 'run not found'
    if row['state'] == 'uncertain':
        return 'run is uncertain (a worker may have written)'
    error = row['error'] or ''
    if error.startswith(('operator reconciliation:', 'post-write push quarantine:')):
        return 'run was quarantined as uncertain'
    return write_records(con, run_id)


def policy_cancelled(error: object) -> bool:
    """Whether a cancelled run was cancelled by the fixer push policy (FIXER_NOT_ADMITTED /
    FIXER_PUSH_REVOKED) — the one cancellation an operator ``retry`` recovers. Any other
    cancellation is superseded (head moved, PR closed): a new head gets its own turn.

    Also true of the same facts on a run the worker held before launch (#81, ``policy_hold``):
    the retry covers it either way.
    """
    return error in POLICY_CANCELLATIONS or policy_hold(error)


def policy_hold(error: object) -> bool:
    """Whether a run's error is the fixer push policy holding it before its turn (#81).

    ``gate.block_pr_agent`` records the same words in the seat queue; here they are what the
    worker wrote when it held a fixer row it could not launch (``complete_uncertain``). The
    row is pre-write and recoverable exactly like a push-policy cancellation.
    """
    return isinstance(error, str) and (error.startswith(FIXER_NOT_ADMITTED.split(":")[0])
                                       or error.startswith(FIXER_PUSH_REVOKED.split(":")[0])
                                       or error.startswith(ISSUE_FIX_OFF + ":")
                                       or error.startswith(FIXER_PUSH_OFF))


ISSUE_SEATS = ('triage', 'issue_fixer')


def _pid_start_ticks(pid: int) -> int | None:
    """The start time of process ``pid`` in clock ticks since boot (field 22 of its
    ``/proc/<pid>/stat``), or None when it cannot be read (no such process, no /proc)."""
    try:
        stat = Path(f'/proc/{int(pid)}/stat').read_text()
        # starttime is field 22; the comm field may contain spaces, so split after its ')'.
        return int(stat.rsplit(')', 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _pid_reused(pid: int, launched: float | None) -> bool:
    """True only when the process now holding ``pid`` provably started after the run launched.

    An unreadable start time (no /proc) is not proof: the PID keeps blocking.
    """
    if launched is None:
        return False
    ticks = _pid_start_ticks(pid)
    if ticks is None:
        return False
    try:
        btime = next(float(line.split()[1]) for line in Path('/proc/stat').read_text().splitlines()
                     if line.startswith('btime '))
        started = btime + ticks / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError, StopIteration):
        return False
    return started > launched + 2.0


class Supervisor(records.LedgerRecords, turns.ClaimAndLaunch, shadow_turns.ShadowTurns,
                 bounce_turns.BounceTurns, notices.OperatorNotices, intake.RunIntake, workers.WorkerLifecycle):
    def __init__(self, db: str | Path, *, fixture_command: list[str] | None = None,
                 fixture_mode: bool = False, capacity: dict[str, int] | None = None,
                 lease_seconds: float = 60, child_timeout: float = DEFAULT_TURN_BUDGET_S,
                 production_config: str | Path | None = None,
                 hermes_home: str | Path | None = None, create: bool = True,
                 presence: str | Path | None = None, existing_only: bool = False):
        """``existing_only`` is the operator read commands' mode (#798): a host open (it
        migrates) of a ledger that must already exist. The file is opened ``mode=rw`` and must
        hold the ``runs`` table, on that one connection, so a missing, emptied, replaced or
        foreign file is ``LedgerMissing`` and nothing is created: no file, directory, schema or
        marker.

        ``create=False`` is the detached worker's mode: it opens an existing ledger only.

        Hardening: a worker must never create host state. Only host-side callers (gate
        enqueue, CLI, init, watchdog) create, schema or migrate the ledger and its directory;
        the host did so before it enqueued the run. A worker never runs SCHEMA or a migration.
        Every worker connection (``_connect``) requires a non-empty file, opens it with
        ``mode=rw`` and checks this plugin's full schema before any pragma; anything else —
        gone, empty, not SQLite, corrupt, foreign, replaced mid-run — is ``LedgerMissing``,
        before anything is written to it.

        The host reports a ledger that vanished since it last opened one: one stderr line and
        one operator notice, recorded before any marker is (re)written. It knows one existed
        from ``<ledger>.present`` beside it, or from ``presence`` in the loop config dir, which
        survives a wipe of the whole state dir. ``presence`` defaults to ``presence_marker()``
        for the production ledger, so no host caller can forget it; other ledger paths use the
        beside-ledger marker alone unless one is passed.
        """
        # A literal '~/…' (unexpanded by any shell) names the home's ledger, never ./~ here.
        # Absolute from here on (#1382): the worker runs in the plugin root (#1373), so a
        # relative path handed to it would name a different, missing ledger there.
        db = Path(os.path.abspath(os.path.expanduser(str(db))))
        # First, before any other check: no ledger at all is a quiet exit, not an error.
        if (not create or existing_only) and not _has_content(db):
            raise LedgerMissing(f"run ledger {db} is gone, empty or not SQLite")
        vanished = False
        if create and not existing_only:
            vanished, presence = _report_lost_ledger(db, presence)
        if fixture_mode and production_config is not None:
            raise ValueError("fixture and production modes are exclusive")
        if production_config is not None and hermes_home is None:
            raise ValueError("production worker requires explicit host HERMES_HOME")
        if fixture_command is not None and (not fixture_mode or not fixture_command):
            raise ValueError("child command requires explicit fixture mode")
        if lease_seconds <= 0 or child_timeout <= 0:
            raise ValueError("positive timeouts required")
        from ..config.host_guards import guard_real_home
        self.db = guard_real_home(Path(db))
        if hermes_home is not None:
            guard_real_home(hermes_home)
        self.fixture_command = fixture_command
        self.fixture_mode = fixture_mode
        self.production_config = Path(production_config).resolve(strict=True) if production_config else None
        self.hermes_home = Path(hermes_home).resolve(strict=True) if hermes_home else None
        if self.production_config and (not self.production_config.is_file() or
                self.production_config.stat().st_mode & 0o077):
            raise ValueError("production config must be a private regular file")
        self.capacity = capacity or {seat: 1 for seat in SEATS}
        if (not self.capacity or any(v < 1 for v in self.capacity.values())
                or not set(self.capacity) <= set(SEATS)):
            raise ValueError("positive seat capacities required")
        self.lease_seconds = lease_seconds
        # run id -> set once an operator asks to stop that turn (#1148); the owner's heartbeat
        # sets it, and the turn's sandbox wait reads it.
        self._cancels: dict[str, threading.Event] = {}
        self.child_timeout = child_timeout
        self.create = create
        self.existing_only = existing_only
        if not create:
            with self._connect():  # validates; a worker never schemas or migrates
                pass
            return
        if not existing_only:
            self.db.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as con:
            con.executescript(ledger_schema.SCHEMA)
            con.execute('BEGIN IMMEDIATE')
            ledger_schema.migrate(con)
            if vanished:
                con.execute("INSERT INTO ledger_events(message,created) VALUES(?,?)",
                            (f"⚠️ Diaktoros run ledger {self.db} vanished and was recreated "
                             f"empty: earlier runs, holds and undelivered notices are lost. "
                             f"Check what removed it before trusting seat state.", time.time()))
            con.execute('COMMIT')
        if existing_only:
            return                       # it existed: its marker is not this open's to write
        marker = ledger_marker(self.db)
        if not marker.is_file():
            os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
                             0o600))
        if presence is not None and not _names(presence, self.db):
            hostdirs.ensure(presence.parent)
            util.atomic_write(presence, _canonical(self.db) + "\n")

    def record_launch(self, run_id: str, owner: str, prompt_rev: str, model: str) -> None:
        """The owning worker's record of the prompt revision and resolved model a turn launches
        with (#472). Written before the seat starts; a write that lands nowhere raises."""
        def clean(value):
            return "".join(c if c.isprintable() else " " for c in str(value or ''))[:200]
        with self._connect() as con:
            changed = con.execute("UPDATE runs SET prompt_rev=?, model=?, updated=? WHERE id=? "
                                  "AND owner=? AND state IN ('launching','running')",
                                  (clean(prompt_rev), clean(model), time.time(), run_id,
                                   owner)).rowcount
        if changed != 1:
            raise ValueError("run ownership lost before the launch was recorded")

    def record_thinking(self, run_id: str, owner: str, thinking) -> None:
        """The thinking level the proxy saw on the turn's first request (#513). Nothing to
        record (no request seen, or a level it cannot tell) writes NULL: unknown, and a retry
        does not keep an earlier attempt's level."""
        value = ("".join(c if c.isprintable() else " " for c in thinking)[:64] or None
                 if isinstance(thinking, str) else None)
        with self._connect() as con:
            con.execute("UPDATE runs SET thinking=? WHERE id=? AND owner=?",
                        (value, run_id, owner))

    def record_usage(self, run_id: str, owner: str, observed: dict, loop_id: str = "",
                     seat: str = "") -> None:
        """The tokens and cost the turn's proxy counted (#480), and the requests it nudged
        (#2789), into the run's ledger columns, and the tokens into today's per-seat spend that
        ``daily_tokens`` is checked against. A turn that never reached the proxy records
        nothing (NULL), not zero."""
        t_in, t_out = observed.get('tokens_in'), observed.get('tokens_out')
        if not isinstance(t_in, int) or not isinstance(t_out, int):
            return
        cost = observed.get('cost')
        trace, nudged = observed.get('requests'), observed.get('nudged')
        with self._connect() as con:
            cached = observed.get('cache_read')
            con.execute("UPDATE runs SET tokens_in=?, tokens_out=?, cost=?, cache_read=?, "
                        "requests=?, nudged=? WHERE id=? AND owner=?",
                        (t_in, t_out, cost if isinstance(cost, (int, float)) else None,
                         cached if isinstance(cached, int) and not isinstance(cached, bool)
                         else None, json.dumps(trace) if isinstance(trace, list) and trace
                         else None, nudged if isinstance(nudged, int)
                         and not isinstance(nudged, bool) else None, run_id, owner))
        if loop_id and seat and t_in + t_out > 0:
            from .. import pacing
            pacing.count_tokens(loop_id, seat, t_in + t_out)

    def _connect(self):
        pragmas = (ledger.BUSY_TIMEOUT, "journal_mode=WAL", "synchronous=FULL")
        if self.create and self.existing_only:
            return ledger.connect(self.db, opener=self._existing_connect, row_factory=sqlite3.Row,
                                  pragmas=pragmas)
        if self.create:
            return ledger.connect(self.db, timeout=ledger.LOCK_WAIT_S, isolation_level=None,
                                  row_factory=sqlite3.Row, pragmas=pragmas)
        # A worker opens and vets the host's ledger itself; it closes what it refuses.
        return ledger.connect(self.db, opener=self._worker_connect, row_factory=sqlite3.Row,
                              pragmas=pragmas)

    def _existing_connect(self) -> sqlite3.Connection:
        """Open a ledger that must exist, for a host that migrates it: ``mode=rw`` never creates
        a file, and the ``runs`` table is checked on the connection it then uses."""
        uri = "file:" + urllib.request.pathname2url(str(self.db.resolve())) + "?mode=rw"
        try:
            con = sqlite3.connect(uri, uri=True, timeout=ledger.LOCK_WAIT_S, isolation_level=None)
        except sqlite3.DatabaseError as exc:
            raise LedgerMissing(f"run ledger {self.db} cannot be opened: {exc}") from exc
        try:
            try:
                has_runs = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                       "AND name='runs'").fetchone()
            except sqlite3.DatabaseError as exc:
                raise LedgerMissing(f"run ledger {self.db} is unreadable: {exc}") from exc
            if not has_runs:
                raise LedgerMissing(f"run ledger {self.db} is not a review-loop ledger "
                                    "(no runs table)")
        except BaseException:
            con.close()
            raise
        return con

    def _worker_connect(self) -> sqlite3.Connection:
        """Open the host's ledger, or raise LedgerMissing having written nothing to the file.

        Checked on every connection, not once: the file can be removed or replaced mid-run.
        SQLite itself tells a non-database ("file is not a database") from a ledger; the schema
        check runs before any pragma or write, so a refused file is left as it was.
        """
        if not _has_content(self.db):
            raise LedgerMissing(f"run ledger {self.db} is gone, empty or not SQLite")
        # mode=rw: a ledger removed after the check above is an error, never a new file.
        uri = "file:" + urllib.request.pathname2url(str(self.db.resolve())) + "?mode=rw"
        try:
            con = sqlite3.connect(uri, uri=True, timeout=ledger.LOCK_WAIT_S, isolation_level=None)
        except sqlite3.DatabaseError as exc:
            raise LedgerMissing(f"run ledger {self.db} cannot be opened: {exc}") from exc
        try:
            try:
                # before any pragma: nothing is written yet
                problem = ledger_schema.ledger_problem(con)
            except sqlite3.DatabaseError as exc:
                raise LedgerMissing(f"run ledger {self.db} is unreadable: {exc}") from exc
            if problem:
                raise LedgerMissing(f"run ledger {self.db} is not a review-loop ledger ({problem})")
        except BaseException:
            con.close()  # any failure after a successful connect must not leak the fd
            raise
        return con

    def get(self, delivery: str) -> dict | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM runs WHERE delivery=?", (delivery,)).fetchone()
            return dict(row) if row else None

    def status(self, repo: str | None = None, pr: int | None = None,
               listing: dict | None = None) -> list[dict]:
        """Read-only, bounded operator view; no lease or worker is altered. With ``listing`` (a
        fresh open-PR listing), closed-PR rows leave before the cap (``views.runs_view``)."""
        with self._connect() as con:
            return views.runs_view(con, repo, pr, listing=listing)

    def attention(self, repo: str | None = None) -> list[dict]:
        """Every run ``status`` would list, uncapped (``views.attention_view``): the total its
        capped list is a part of (#1364). Read-only."""
        with self._connect() as con:
            return views.attention_view(con, repo)

    def seat_numbers(self, repo: str, seat: str, state: str | None = None) -> set[int]:
        """Every PR/issue number with a ledger row for ``seat`` (read-only): in any state, or
        only in ``state`` when given."""
        query, args = 'SELECT DISTINCT pr FROM runs WHERE repo=? AND seat=?', [repo, seat]
        if state is not None:
            query, args = query + ' AND state=?', [*args, state]
        with self._connect() as con:
            return {int(row['pr']) for row in con.execute(query, args)}

    def record_dependencies(self, run_id: str, owner: str, text: str) -> None:
        """The owning worker's note of its turn's dependency prefetch (#51), bounded and printable.

        Only a live run's owner writes it, so a lost worker cannot overwrite a newer attempt.
        """
        text = "".join(ch if ch.isprintable() else " " for ch in str(text))
        if len(text) > DEPS_MAX:
            text = text[:DEPS_MAX - 1] + "…"
        with self._connect() as con:
            con.execute("UPDATE runs SET deps=?, updated=? WHERE id=? AND owner=? "
                        "AND state IN ('launching','running')", (text, time.time(), run_id, owner))

    def record_view(self, run_id: str, owner: str, partial: str) -> None:
        """The owning worker's record of whether this turn's seat sees the whole change.

        ``partial`` is '' for a complete view, else the host's reason (bounded, printable). Only
        a live run's owner writes it, before the seat starts; a write that lands nowhere raises,
        so no turn launches without its view on record.
        """
        text = "".join(ch if ch.isprintable() else " " for ch in str(partial or ''))[:DEPS_MAX]
        with self._connect() as con:
            changed = con.execute("UPDATE runs SET partial_view=?, updated=? WHERE id=? AND owner=? "
                                  "AND state IN ('launching','running')",
                                  (text, time.time(), run_id, owner)).rowcount
        if changed != 1:
            raise ValueError("run ownership lost before the view was recorded")

    def record_saw(self, run_id: str, owner: str, review_ids: list) -> None:
        """The owning worker's record of the reviewer reviews a ruling's prompt showed (#2402),
        before the seat starts: an ACCEPT dismisses an earlier head's change request only when
        it is listed here. A write that lands nowhere raises, so no ruling launches without it."""
        ids = sorted({i for i in review_ids if type(i) is int})
        with self._connect() as con:
            changed = con.execute("UPDATE runs SET saw_reviews=?, updated=? WHERE id=? AND owner=? "
                                  "AND state IN ('launching','running')",
                                  (json.dumps(ids), time.time(), run_id, owner)).rowcount
        if changed != 1:
            raise ValueError("run ownership lost before the ruling's view was recorded")

    def record_verdict(self, run_id: str, owner: str, review_id) -> None:
        """The owning worker's record of the change request a fix turn answers (#2789), before
        the seat starts: the review id its prompt was built from (NULL when it has none). A
        write that lands nowhere raises, so no fix turn launches without it."""
        value = review_id if type(review_id) is int else None
        with self._connect() as con:
            changed = con.execute("UPDATE runs SET verdict_id=?, updated=? WHERE id=? AND owner=? "
                                  "AND state IN ('launching','running')",
                                  (value, time.time(), run_id, owner)).rowcount
        if changed != 1:
            raise ValueError("run ownership lost before the fix turn's verdict was recorded")

    def quarantine_push(self, run_id: str, repo: str, pr: int, head: str,
                        outcome: str, seat: str = 'fixer') -> None:
        """Persist an ambiguous post-write push before answering the sandbox.

        Keep the uncertain seat occupied even after the worker exits; only an
        operator may reconcile it after inspecting the remote ref and PR. The issue
        fixer's branch push or PR create (#522) is held the same way, so its run ends
        ``uncertain`` (listed by ``status``, released by ``reconcile``), not ``succeeded``.
        """
        allowed = {'fixer': ('unknown', 'published', 'published_pr_unverified'),
                   'issue_fixer': ('unknown', 'published', 'pr_create_unknown')}
        if outcome not in allowed.get(seat, ()):
            raise ValueError('not a post-write hold outcome')
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT repo,pr,head,seat,state,launch_intent FROM runs WHERE id=?',
                              (run_id,)).fetchone()
            if (row is None or (row['repo'], row['pr'], row['head'], row['seat']) !=
                    (repo, pr, head, seat) or row['launch_intent'] is None or
                    row['state'] not in ('launching', 'running', 'uncertain')):
                raise ValueError('post-write run identity unavailable')
            con.execute("UPDATE runs SET state='uncertain',error=?,updated=? WHERE id=?",
                        (f'post-write push quarantine: {outcome}', time.time(), run_id))
            con.execute('COMMIT')

    def record_review_ineligible(self, run_id: str, reason: str) -> None:
        """Name a review that posted and then found its PR closed, draft or retargeted.

        The receipt is already ``posted``; the run's error carries the outcome so the
        operator notice and the ``failed`` observer event can say what happened.
        """
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute("SELECT 1 FROM review_receipts WHERE run_id=? AND state='posted'",
                              (run_id,)).fetchone()
            if row is None:
                con.execute('COMMIT')
                raise ValueError('no posted review receipt for this run')
            con.execute('UPDATE runs SET error=?,updated=? WHERE id=?',
                        (f'{REVIEWED_PR_INELIGIBLE} {reason}', time.time(), run_id))
            con.execute('COMMIT')

    def begin_push(self, run_id: str, repo: str, pr: int, head: str) -> None:
        """Commit the push intent before any external ref mutation."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT repo,pr,head,seat,state,launch_intent,push_admitted,'
                              'push_intent,push_confirmed FROM runs WHERE id=?', (run_id,)).fetchone()
            if (row is None or (row['repo'], row['pr'], row['head'], row['seat']) !=
                    (repo, pr, head, 'fixer') or row['state'] not in ('launching', 'running')
                    or row['launch_intent'] is None or row['push_admitted'] != 1
                    or row['push_intent'] is not None or row['push_confirmed'] is not None):
                raise ValueError('push intent unavailable or already consumed')
            con.execute('UPDATE runs SET push_intent=?,updated=? WHERE id=?',
                        (time.time(), time.time(), run_id))
            con.execute('COMMIT')

    def abort_push(self, run_id: str, repo: str, pr: int, head: str) -> None:
        """Withdraw a push intent for a push held before any write (#482 scope lock)."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            con.execute("UPDATE runs SET push_intent=NULL,updated=? WHERE id=? AND repo=? "
                        "AND pr=? AND head=? AND seat='fixer' AND push_confirmed IS NULL "
                        "AND state IN ('launching','running')",
                        (time.time(), run_id, repo, pr, head))
            con.execute('COMMIT')

    def confirm_push(self, run_id: str, repo: str, pr: int, head: str) -> None:
        """Clear hold only after exact ref and PR readback succeeded."""
        with self._connect() as con:
            con.execute('BEGIN IMMEDIATE')
            row = con.execute('SELECT repo,pr,head,seat,state,push_intent,push_confirmed '
                              'FROM runs WHERE id=?', (run_id,)).fetchone()
            if (row is None or (row['repo'], row['pr'], row['head'], row['seat']) !=
                    (repo, pr, head, 'fixer') or row['state'] not in ('launching', 'running')
                    or row['push_intent'] is None or row['push_confirmed'] is not None):
                raise ValueError('push completion identity unavailable')
            con.execute('UPDATE runs SET push_intent=NULL,push_confirmed=?,updated=? WHERE id=?',
                        (time.time(), time.time(), run_id))
            con.execute('COMMIT')

    def post_write_hold(self, repo: str, pr: int) -> bool:
        """A PR with an unresolved push cannot receive a merge handoff."""
        with self._connect() as con:
            return con.execute("SELECT 1 FROM runs WHERE repo=? AND pr=? "
                               "AND (push_intent IS NOT NULL OR "
                               "(state='uncertain' AND error LIKE 'post-write push quarantine:%')) "
                               "LIMIT 1", (repo, pr)).fetchone() is not None

    def push_admitted(self, run_id: str, repo: str, pr: int, head: str) -> bool:
        """Host-owned admission snapshot; missing and legacy rows fail closed."""
        with self._connect() as con:
            row = con.execute('SELECT repo,pr,head,seat,state,launch_intent,push_admitted '
                              'FROM runs WHERE id=?', (run_id,)).fetchone()
        return (row is not None and row['repo'] == repo and row['pr'] == pr and
                row['head'] == head and row['seat'] == 'fixer' and
                row['state'] in ('launching', 'running') and
                row['launch_intent'] is not None and row['push_admitted'] == 1)

    held_for_ci = False

    def budget_of(self, run_id: str) -> float:
        """The row's own turn budget; a legacy row without one gets this worker's child_timeout."""
        with self._connect() as con:
            row = con.execute("SELECT budget FROM runs WHERE id=?", (run_id,)).fetchone()
        return float(row['budget']) if row is not None and row['budget'] else float(self.child_timeout)

    def _run_one(self):
        claim = self._claim()
        if not claim:
            return
        run_id, owner = claim
        budget = self.budget_of(run_id)
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            launched = con.execute(
                "UPDATE runs SET state='launching', launch_intent=?, lease=?, "
                "updated=? WHERE id=? AND owner=? AND state='claimed'",
                (time.time(), time.time() + budget + self.lease_seconds,
                 time.time(), run_id, owner)).rowcount
            con.execute("COMMIT")
        if not launched:
            # The claim is gone (an operator's cancel, #1148, or recovery): never launch it.
            return
        # From here onward recovery must NEVER launch this job again.
        heartbeat_stop = threading.Event()
        cancel = self._cancels[run_id] = threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat,
                                     args=(run_id, owner, heartbeat_stop, cancel), daemon=True)
        heartbeat.start()
        try:
            if self.production_config is not None:
                self._run_production(run_id, owner)
                return
            self._run_fixture(run_id, owner, budget)
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=2)
            self._cancels.pop(run_id, None)

    def _run_fixture(self, run_id: str, owner: str, budget: float | None = None) -> None:
        assert self.fixture_command is not None
        budget = self.child_timeout if budget is None else budget
        import tempfile
        child = None
        rc = None
        error = None
        stopped = True
        retry = False
        cancelled = False
        detail = None
        cancel = self._cancels.get(run_id)
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                child = subprocess.Popen(self.fixture_command,
                                         env=util.leak_guard_env(
                                             {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"],
                                              "HERMES_HOME": os.environ["HERMES_HOME"],
                                              # What the production turn hands Hermes as --run-budget.
                                              envnames.name("TURN_BUDGET"): str(int(budget))}),
                                         stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=err, close_fds=True,
                                         start_new_session=True)
                with self._connect() as con:
                    con.execute("UPDATE runs SET state='running', pid=?, lease=?, updated=? "
                                "WHERE id=? AND owner=? AND state='launching'",
                                (child.pid, time.time() + self.lease_seconds, time.time(), run_id, owner))
                try:
                    rc = wait_or_cancel(child, budget, cancel)
                    retry = rc != 0
                except TurnCancelled:
                    # The fixture's stand-in for the operator's stop (#1148): the same group kill.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    # complete_uncertain ends it as cancelled (or uncertain after a write).
                    error, cancelled = OPERATOR_STOPPED, True
                except subprocess.TimeoutExpired:
                    # The child may have exited since wait() raised: a gone group must not
                    # replace the true "child timeout" with a launch/wait error.
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    child.wait()
                    # The fixture's stand-in for the turn-budget kill (#49): failed, re-armable
                    # by `retry` or a new event, never retried automatically on the same budget.
                    error = "child timeout"
            except Exception as exc:
                error = f"launch/wait failed: {type(exc).__name__}: {exc}"
                if child and child.poll() is None:
                    try:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
                    except OSError:
                        stopped = False
            finally:
                try:
                    (out_text, out_cut), (err_text, err_cut) = (
                        _file_tail(out, DETAIL_MARGIN * DETAIL_STDOUT_BYTES),
                        _file_tail(err, DETAIL_MARGIN * DETAIL_STDERR_BYTES))
                    detail = output_detail(out_text, err_text, cut=tuple(
                        n for n, c in (('stdout', out_cut), ('stderr', err_cut)) if c))
                except OSError:
                    detail = None
                # A failed launch remains failed, not retryable: spawn may have occurred. A
                # child that exited or timed out with nothing on the write-ahead record waits.
                self.complete_uncertain(run_id, owner, rc, error, stopped=stopped,
                                        retry=retry and not cancelled, detail=detail)
                waits.note(self, run_id)       # why it waits, if it does (#2080)
                # A completed child releases the seat and allows waiting work to advance.
                self.recover()


def _arguments():
    p = argparse.ArgumentParser()
    p.add_argument("operation", choices=["_fixture-worker", "_production-worker",
                                         "status", "sweep", "reconcile", "rulings", "retry"])
    p.add_argument("db")
    p.add_argument("command", nargs='?')
    p.add_argument("capacity", nargs='?')
    p.add_argument("lease", type=float, nargs='?')
    p.add_argument("timeout", type=float, nargs='?')
    p.add_argument('--reason')
    p.add_argument('--acknowledge-no-live-worker', action='store_true')
    p.add_argument('--acknowledge-native-descendants-stopped', action='store_true',
                   help='attest all native descendants were stopped or the host rebooted; '
                        'required for native reconciliation, not automatic exit proof')
    a = p.parse_args()
    if a.acknowledge_native_descendants_stopped and a.operation != 'reconcile':
        p.error('--acknowledge-native-descendants-stopped is only valid for reconcile')
    return p, a


def main():
    from ..config import launch
    launch.refuse_entry("run supervisor")   # before any worker claims (#2944 review, F8)
    p, a = _arguments()
    if a.operation in ('status', 'sweep', 'reconcile', 'rulings', 'retry'):
        # Reading a ledger never creates one (#798): status, rulings and reconcile open an
        # existing ledger only, so a mistyped path is an error, not an empty ledger plus a
        # `.present` marker. sweep and retry stay host-side creators.
        # A ledger is a file with the runs table; one an upgrade has not migrated yet is still
        # the operator's ledger, and opening it migrates it as any host open does (review on
        # #944: worker mode refused it, "runs lacks cost", right after an upgrade). The check
        # and the open are one step (``existing_only``): a ledger that goes missing in between
        # is refused, never recreated.
        try:
            sup = Supervisor(a.db, existing_only=a.operation in ('status', 'rulings', 'reconcile'))
        except LedgerMissing as exc:
            print(f'diaktoros: {exc}; no ledger was created', file=sys.stderr)
            raise SystemExit(2) from exc
        extra = a.capacity if a.operation == 'rulings' else a.command   # rulings: one run ID
        if a.operation in ('status', 'sweep', 'rulings') and (
                extra or a.reason or a.acknowledge_no_live_worker):
            p.error(f'unexpected {a.operation} arguments')
        if a.operation == 'rulings':
            print(json.dumps(sup.rulings(run_id=a.command), sort_keys=True))
        elif a.operation == 'status':
            print(json.dumps(sup.status(), sort_keys=True))
        elif a.operation == 'sweep':
            sup.recover()  # no production configuration: cannot launch waiting work
            sup.notify(lambda message: print(message, flush=True))
        elif a.operation == 'retry':
            if not a.command or a.capacity or a.reason or a.acknowledge_no_live_worker:
                p.error('retry requires exactly one run ID')
            budget = None
            try:
                # The loop's seat budget now (#49), when its config is readable here.
                from .. import config
                with sup._connect() as con:
                    row = con.execute('SELECT repo,seat FROM runs WHERE id=?',
                                      (a.command,)).fetchone()
                loop = config.by_repo(row['repo']) if row is not None else None
                budget = config.turn_budget(loop, row['seat']) if loop else None
            except Exception:
                budget = None     # the recorded budget stands
            try:
                sup.retry(a.command, budget=budget)
            except ValueError as exc:
                print(exc)
                raise SystemExit(2) from exc
            # This ledger-only process launches nothing: the next event for the PR, a
            # worker-enabled recovery or the next armed watchdog sweep starts it.
            print('rearmed: pending (starts on the next armed watchdog sweep or event; '
                  '`hermes dk retry` also starts it now)')
        else:
            if not a.command or not a.reason or not a.acknowledge_no_live_worker:
                p.error('reconcile requires run ID, reason and explicit acknowledgement')
            changed = sup.reconcile_uncertain(a.command, reason=a.reason,
                        acknowledge_no_live_worker=True,
                        acknowledge_native_descendants_stopped=a.acknowledge_native_descendants_stopped)
            print('reconciled' if changed else 'unchanged')
        return
    if a.command is None or a.capacity is None or a.lease is None or a.timeout is None:
        p.error('worker requires command, capacity, lease and timeout')
    _worker(a)


def _worker(a) -> None:
    """The spawned worker (``_fixture-worker`` / ``_production-worker``): run one claim, then
    linger for CI; one spawned for a settling row waits that row out first (#2569). Its stderr is the worker log the host opened for it, cut at WORKER_LOG_MAX
    (#2302)."""
    # A worker never creates host state (create=False, hostdirs.ensure). If the ledger or a
    # state dir is gone, replaced or unusable, before or during the run, it logs one line
    # (to <ledger>.workers.log, which the host opened for it) and exits 0.
    os.environ[WORKER_ENV] = "1"
    from .. import gh_calls
    gh_calls.set_caller("worker")       # its entry script is only __main__.py (#2609)
    waits.cap_stderr(Path(a.db))
    try:
        if a.operation == "_fixture-worker":
            if envnames.get("TEST_FIXTURE") != "1":
                raise SystemExit("fixture worker disabled")
            sup = Supervisor(a.db, fixture_mode=True, fixture_command=json.loads(a.command),
                             capacity=json.loads(a.capacity), lease_seconds=a.lease,
                             child_timeout=a.timeout, create=False)
        else:
            home = os.environ.get("HERMES_HOME")
            if not home or envnames.get("TEST_FIXTURE") != "0":
                raise SystemExit("production worker requires explicit host home")
            sup = Supervisor(a.db, production_config=a.command, hermes_home=home,
                             capacity=json.loads(a.capacity), lease_seconds=a.lease,
                             child_timeout=a.timeout, create=False)
        settle_repo = envnames.get("SETTLE_REPO")      # spawned for a settling row (#2569)
        if settle_repo:
            # Its settling row first: a claim of another turn could outlast that row's window,
            # and no other worker waits for it (#2582 review).
            sup.settle_repos = frozenset({settle_repo})
            sup.linger_for_ci()
        sup._run_one()
        sup.linger_for_ci()
    except (HostStateGone, sqlite3.DatabaseError) as exc:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        reason = exc if isinstance(exc, HostStateGone) else f"run ledger {a.db} unusable: {exc}"
        print(f"diaktoros worker {os.getpid()} {stamp}: {reason}; nothing to run",
              file=sys.stderr, flush=True)
        return

