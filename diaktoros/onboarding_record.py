"""What ``selftest`` and ``arm`` write to the onboarding record (#1617, part 3b of #677).

No check logic lives here and none is copied: each caller hands over the result it already
computed, and ``onboarding.record`` turns it into a stage entry. Which command owns which stage:

* ``selftest`` records ``identities``, ``loop``, ``model`` (``skipped`` for ``--no-model``, never
  ``passed``) and, only when it ran a live turn on a PR, ``live_turn``.
* ``arm`` records ``armed``, only for a confirmed arm (not ``--pause``, ``perform`` ok, and a fresh
  ``arm_action.plan`` that reports ``armed``).
* ``doctor`` records nothing: it only produces the ``runtime:*`` checks.

A record that cannot be written never changes a command's result or exit code: every write goes
through ``attempt``, which prints that the stage could not be recorded and carries on.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
import threading
import time

from . import config, gh, hostdirs, onboarding, util

PASS, FAIL, SKIP = "pass", "fail", "skip"      # selftest's status words
TURN_CHECK = "turn:reviewer"                   # reported only once a turn has started
_STAGE_OF = {"identities": ("github:",), "loop": onboarding.FAILURE_SCOPE["loop"],
             "model": onboarding.FAILURE_SCOPE["model"],
             "live_turn": onboarding.FAILURE_SCOPE["live_turn"]}


def attempt(say, loop: dict, stage: str, *args, **kwargs) -> bool:
    """``onboarding.record`` that cannot fail the caller: on any error say so and return False."""
    return _attempt_entry(say, loop, stage, *args, **kwargs) is not None


def _attempt_entry(say, loop: dict, stage: str, *args, **kwargs) -> dict | None:
    """``attempt`` that returns the stored entry, or ``None`` when it could not be recorded."""
    try:
        return onboarding.record(loop, stage, *args, **kwargs)
    except Exception as exc:       # noqa: BLE001 - the check's own result must stand
        say(f"  (onboarding: the {stage} stage could not be recorded: "
            f"{type(exc).__name__}: {exc}; the result above stands)")
        return None


def _summary(results, stage: str) -> str:
    """One line from the results already in the report: how many checks, and which failed."""
    scope = _STAGE_OF.get(stage)
    rows = [r for r in results if scope is None or r[1].startswith(scope)]
    bad = [r[1] for r in rows if r[2] in (FAIL, "warn")]
    skipped = [r[1] for r in rows if r[2] == SKIP]
    text = f"{len(rows)} checks"
    if bad:
        text += f"; not passing: {', '.join(bad)}"
    if skipped:
        text += f"; skipped: {', '.join(skipped)}"
    return text


def _secrets(loop: dict, seats: dict) -> list:
    """The credentials the checks saw: each resolved seat's key and each PAT file's text."""
    found = [inference.key for inference in (seats or {}).values() if inference is not None]
    for login in (loop.get("tokens") or {}):
        try:
            path = gh.token_path(loop, login)
            found.append(path.read_text().strip() if path else "")
        except Exception:          # noqa: BLE001, S112 - record() withholds when a file is unreadable
            continue
    return [secret for secret in found if secret]


def selftest_command(loop: dict, *, pr, model: bool, live_turn: bool) -> str:
    flags = ("" if model else " --no-model") + (f" --pr {pr}" if pr is not None else "")
    return f"hermes dk selftest --loop {loop['id']}{flags}" + (" --live-turn" if live_turn else "")


LOOP_FILE = "loop file"      # ``inputs_before``'s key for whether the loop's config file is there


class LoopFromFile(dict):
    """A loop the ``selftest`` command loaded from its config file (``from_file``). selftest
    reads that file again to see a setting changed during the run (#2525); a loop built in
    memory (as tests do) has no file to read. Kept on the loop itself, not inferred from the
    file being there, so a file removed before the first snapshot still fails (#2561 F2)."""


def from_file(loop: dict) -> LoopFromFile:
    """``loop``, as ``config.load_id`` returned it, marked as loaded from its config file."""
    return LoopFromFile(loop)


def _loop_file(loop: dict) -> str:
    """``"in memory"`` for a loop not loaded from a file; for one that was, ``"on disk"`` while
    its config file is there and ``""`` (never matches) once it is gone or cannot be told."""
    if not isinstance(loop, LoopFromFile):
        return "in memory"
    try:
        path = config.config_dir() / f"{loop['id']}.json"
        there = path.is_file() and not path.is_symlink()
    except Exception:              # noqa: BLE001 - unknown never matches
        return ""
    return "on disk" if there else ""


def inputs_before(loop: dict, *, runtime_file: Path, resolver=None) -> dict:
    """``{stage: fingerprint}`` for the stages selftest checks, taken before its checks run
    (#1714), and whether the loop's config file is there (``LOOP_FILE``). ``record_selftest`` hands
    each stage's to ``onboarding.record`` as ``inputs``, so a token, key, setting or runtime
    file that changes during the run is never credited as checked. ``""`` (cannot be
    computed) never matches, so that stage is not recorded as current."""
    prints = {stage: onboarding.fingerprint_now(loop, stage, runtime_file=runtime_file,
                                                resolver=resolver)
              for stage in ("identities", "loop", "model")}
    return {**prints, LOOP_FILE: _loop_file(loop)}


def changed_during_run(loop: dict, inputs: dict, *, runtime_file: Path, resolver=None) -> list:
    """The stages in ``inputs`` (``inputs_before``'s answer) whose inputs no longer hash to it:
    a token, key, setting or runtime file that changed while the checks ran (#1714 review F3).
    The checks saw the old inputs, so the run must not end as a pass on the new ones.

    A loop loaded from its file (``LoopFromFile``) is read from it again (#2525): ``loop`` is
    the copy loaded before the checks, so a ``set`` or a hand edit made during the run is only
    seen on disk. A file that is gone or cannot be loaded now changes every stage; a loop
    built in memory is compared as it is."""
    current = loop
    if isinstance(loop, LoopFromFile):
        try:
            current = from_file(config.load_id(loop["id"]))
        except Exception:          # noqa: BLE001 - a loop that cannot be read verifies nothing
            return list(inputs)
    now = inputs_before(current, runtime_file=runtime_file, resolver=resolver)
    return [stage for stage, before in inputs.items() if now.get(stage) != before]


def record_selftest(loop: dict, report, *, say, pr: int | None, live_pr: dict | None,
                    model: bool, live_turn: bool, seats: dict | None,
                    runtime_file: Path, resolver=None, inputs: dict | None = None) -> list:
    """Record the stages this selftest run covers; returns the stages written, in order.

    ``inputs`` is ``inputs_before``'s answer from the start of the run; ``None`` (a caller that
    took none) records against the inputs as they are now. A stage stored against other inputs
    than those (they changed after selftest's last ``inputs:changed`` check, so
    ``onboarding.record`` stored it with no fingerprint) adds an ``inputs:changed`` FAIL to
    ``report`` (#2526): the run's result must match what was recorded. ``record`` fingerprints
    the in-memory loop, so once every stage is written its inputs are compared again with the
    loop file read again (``changed_during_run``), and a stage stored as current against
    inputs that changed meanwhile is stored again as failed (#2561 F1)."""
    results = report.results
    checks = onboarding.report_checks(results)
    command = selftest_command(loop, pr=pr, model=model, live_turn=live_turn)
    common = {"runtime_file": runtime_file, "resolver": resolver,
              "secrets": _secrets(loop, seats)}
    written = []
    plan = [("identities", onboarding.PASSED, {}),
            ("loop", onboarding.PASSED, {}),
            ("model", onboarding.PASSED if model else onboarding.SKIPPED, {})]
    # A live turn is recorded only when one ran: the turn's own verdict check, not a SKIP, on a PR.
    # ``turn:prompt`` is no evidence: run_live_turn reports it FAIL and returns before any turn.
    ran = any(r[1] == TURN_CHECK and r[2] != SKIP for r in results)
    if live_turn and live_pr is not None and ran:
        head = str((live_pr.get("head") or {}).get("sha") or "")
        plan.append(("live_turn", onboarding.PASSED, {"pr": (live_pr.get("number"), head)}))
    downgraded, current = [], {}
    for stage, status, extra in plan:
        if inputs is not None and stage in inputs:
            extra = {**extra, "inputs": inputs[stage]}
        entry = _attempt_entry(say, loop, stage, status, command, _summary(results, stage),
                               checks=checks, **common, **extra)
        if entry is not None:
            written.append(stage)
            if "inputs" in extra and entry.get("fingerprint") != extra["inputs"]:
                downgraded.append(stage)
            elif "inputs" in extra:
                current[stage] = (status, extra)
    for stage in _changed_since(loop, inputs, current, runtime_file, resolver):
        status, extra = current[stage]
        _attempt_entry(say, loop, stage, onboarding.FAILED if status == onboarding.PASSED
                       else status, command, _summary(results, stage), checks=checks,
                       **common, **{**extra, "inputs": ""})
        downgraded.append(stage)
    _report_downgraded(report, loop, downgraded)
    return written


def _changed_since(loop: dict, inputs, current: dict, runtime_file: Path, resolver) -> list:
    """The stages in ``current`` (stored as current against ``inputs``) whose inputs, with the
    loop file read again, no longer hash to ``inputs``: changed while they were recorded."""
    if not current:
        return []
    return changed_during_run(loop, {stage: inputs[stage] for stage in current},
                              runtime_file=runtime_file, resolver=resolver)


def _report_downgraded(report, loop: dict, stages: list) -> None:
    """An ``inputs:changed`` FAIL naming ``stages``, unless the run already failed one."""
    if not stages or any(r[1] == "inputs:changed" and r[2] == FAIL for r in report.results):
        return
    report.add("inputs", "inputs:changed", FAIL,
               f"changed before the result was recorded: {', '.join(stages)} (recorded as "
               "failed: what passed above was checked against the old inputs)",
               f"re-run `hermes dk selftest --loop {loop.get('id') or '<id>'}` once the "
               "token, key or setting is no longer changing")


class HookChangeRefused(config.ConfigError):
    """A hook change that was not started, so no hook was changed (#2124)."""


class ArmRecordUnwritable(HookChangeRefused):
    """The onboarding record's ``armed`` entry could not be superseded before a hook change, so
    the change was not made (#2124 review F1)."""


class HookChangeBusy(HookChangeRefused):
    """Another hook change for the loop held ``HOOK_CHANGE_LOCK`` past ``HOOK_CHANGE_WAIT_S``,
    or this thread already holds it, so this one was not started (#2124 review round 4, F1)."""


class HookChangeUnlocked(HookChangeRefused):
    """``HOOK_CHANGE_LOCK`` could not be taken for a reason other than another holder (no
    ``flock`` on the state directory's filesystem, ``ENOLCK``, ...), so the change was not
    started: the generation token alone does not order a pause that superseded first and
    changes the hooks last (#2124 review round 5, F1)."""


HOOK_CHANGE_LOCK = util.register_lock(".hook-change.lock")   # beside the onboarding record
HOOK_CHANGE_WAIT_S = 60.0       # an operator action: a few GitHub calls, then it lets go


class _Held(threading.local):
    """The lock paths this thread holds: a nested change can't wait. A plain attribute, not a
    ``__dict__`` write the vocabulary audit can't read (``tools/audit_args.module_bindings``)."""

    def __init__(self):
        self.paths: set = set()


_HELD = _Held()


@contextlib.contextmanager
def hook_change(loop: dict, why: str, *, create: bool = False):
    """One local hook change of ``loop``, whole: hold ``hook_change_lock`` from the supersede
    (``invalidate_arm``, whose token this yields) through the hook writes, the fresh read and
    the record, so no other arm, pause, hook creation or uninstall of the loop starts in
    between or finishes after (#2124 review round 4, F1: a pause that superseded first and
    changed the hooks last left a later arm's ``passed`` over paused hooks)."""
    with hook_change_lock(loop):
        yield invalidate_arm(loop, why, create=create)


@contextlib.contextmanager
def hook_change_lock(loop: dict):
    """Hold the loop's ``HOOK_CHANGE_LOCK``. Every hook changing path takes it, around its
    supersede and everything after: ``arm`` and ``arm --pause``, Desktop's confirmed pause or
    resume, ``_install_hooks`` (init, a route repair) and ``uninstall``'s hook removal.

    A concurrent change waits up to ``HOOK_CHANGE_WAIT_S``, then ``HookChangeBusy``: nothing
    was changed. A change nested in one this thread already holds could never get the lock, so
    it is refused at once. The record's own lock is taken inside this one, never around it.
    A lock that can't be prepared, opened or taken for any other reason (no ``flock``,
    ``ENOLCK``, ``ENOSPC``, a permission error) is ``HookChangeUnlocked``: nothing is changed unserialized. The generation token stays as a
    second guard. The lock file is empty and is left in place."""
    try:                                 # #2124 review round 6, F5: no raw OSError escapes
        lock = str(hostdirs.ensure(config.state_dir(loop), 0o700) / HOOK_CHANGE_LOCK)
    except Exception as exc:  # noqa: BLE001 - any failure: refuse before anything changes
        raise _unlocked(loop, exc) from None
    held = _HELD.paths
    if lock in held:
        raise HookChangeBusy(_busy(loop, "this command is already changing them"))
    try:
        fd = os.open(lock, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:               # ENOSPC, EACCES, a read-only state directory, ...
        raise _unlocked(loop, exc) from None
    try:                                 # closing the descriptor releases the lock
        _take(fd, loop)
        held.add(lock)
        try:
            yield
        finally:
            held.discard(lock)
    finally:
        os.close(fd)


def _take(fd: int, loop: dict) -> None:
    """``flock`` ``fd`` exclusively, waiting up to ``HOOK_CHANGE_WAIT_S``."""
    until = time.monotonic() + HOOK_CHANGE_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= until:
                raise HookChangeBusy(_busy(loop, f"still running after {HOOK_CHANGE_WAIT_S:g}s")
                                     ) from None
            time.sleep(0.05)
        except OSError as exc:  # ENOLCK, no flock on this filesystem, ...: refuse (round 5, F1)
            raise _unlocked(loop, exc) from None


def _unlocked(loop: dict, exc: Exception) -> HookChangeUnlocked:
    """The refusal when the hook-change lock can't be prepared, opened or taken."""
    why = getattr(exc, "strerror", None) or str(exc)
    return HookChangeUnlocked(
        f"the hook-change lock for loop {loop.get('id') or '?'} could not be taken "
        f"({type(exc).__name__}: {why}); no hook was changed. Without it an earlier pause could "
        "land after a later arm's confirmation. Fix the loop's state directory (a local, "
        "writable filesystem with flock), then run the command again")


def _busy(loop: dict, how: str) -> str:
    return (f"another hook change for loop {loop.get('id') or '?'} is in progress (an arm, a "
            f"pause, an init, a route repair or an uninstall; {how}); no hook was changed. "
            "Let it finish, then run the command again")


def invalidate_arm(loop: dict, why: str, *, create: bool = False) -> str:
    """Before anything changes the loop's hooks (or its sweep pause flag): store a recorded
    ``armed`` as ``failed``, naming ``why``, so neither ``onboard`` nor ``setup`` takes an
    earlier arm's confirmation as current once the hooks have changed (#2124 review F1, F3).
    Only an ``arm`` whose fresh read confirms every hook active records ``passed`` again.

    Strict: raises ``ArmRecordUnwritable`` when the record exists and can't be read, or the
    write fails, and the caller must then change nothing. Returns the record's new generation
    token: ``record_arm(generation=...)`` records ``passed`` only while no later hook change
    (another arm, a pause, a hook creation) has renewed it (#2124 review round 3, F1). Only
    ``arm`` passes ``create``: a missing record is made just to hold its token."""
    try:
        return onboarding.supersede_armed(loop, why, create=create)
    except Exception as exc:       # noqa: BLE001 - any failure leaves the old record trusted
        raise ArmRecordUnwritable(
            f"the onboarding record ({onboarding.FILE}) could not be updated before changing "
            f"the hooks ({type(exc).__name__}); no hook was changed. Fix the loop's state "
            "directory, then run the command again") from None


def record_arm(loop: dict, *, say, pause: bool, ok: bool, login: str | None = None,
               generation: str | None = None) -> bool:
    """Record ``armed`` after ``arm`` for one loop; True when written.

    Only for a confirmed arm: not ``--pause``, ``perform`` ok, and a fresh plan whose state is
    ``armed`` (which is also the ``hook_state`` stored). The plan reads the hooks as ``login``
    (``arm --admin-token``), else as the reader. Nothing is recorded otherwise; a confirmed arm
    whose fresh plan is not ``armed`` says why. Any earlier record was already superseded
    before the hooks changed (``invalidate_arm``), so a pause, an arm GitHub did not confirm,
    or one whose fresh read is not ``armed`` leaves it ``failed``. ``generation`` is this arm's
    ``invalidate_arm`` token: once a later change has renewed it, the fresh read may predate
    that change, so nothing is recorded (``onboarding.ArmSuperseded``, said as any failed write).
    """
    if pause or not ok:
        return False
    try:
        from . import arm_action
        fresh = arm_action.plan(loop, login or None)
        state = str(fresh.get("state") or "unknown")
    except Exception as exc:       # noqa: BLE001
        say(f"  (onboarding: the armed stage could not be recorded: {type(exc).__name__}: {exc}; "
            "the result above stands)")
        return False
    if state != "armed":
        say(f"  (onboarding: the armed stage was not recorded: a fresh read of the hooks says "
            f"{state!r}, not 'armed' ({fresh.get('reason') or 'no reason given'}); "
            "the result above stands)")
        return False
    return attempt(say, loop, "armed", onboarding.PASSED, f"hermes dk arm --loop {loop['id']}",
                   "GitHub confirmed every loop hook active (read back)",
                   checks=[("arm:hooks", PASS)], hook_state=lambda _loop: state,
                   confirmed_as=login or "the reader", generation=generation)
