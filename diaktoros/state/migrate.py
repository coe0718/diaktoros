"""One-time move from the ``hermes-review-loop`` plugin to its new name (#425).

Hermes knows a plugin by its manifest ``name``: the install folder, ``plugins.enabled`` and
``plugins.entries.<name>.settings`` are all keyed by it. A renamed plugin is therefore a new
plugin to Hermes: it starts with a blank settings form, and the gate and watchdog shims still run
the old folder's scripts. A renamed GitHub repository is the same story for the loop: the loop
file, the run ledger and the loop's state all name the repository, and a webhook from the
renamed repository matches no loop at all.

``migrate`` closes those gaps, in an order that a crash or a re-run cannot hurt, while the
install is paused (below):

1. **settings** — every setting the old plugin's form holds and this plugin's form does not is
   copied, through Hermes's own settings writer (``ctx.set_config``). A value already set here is
   never overwritten.
2. **repository** — a loop whose repository GitHub now reports under another name (the same
   repository id, read twice) has every record moved to that name: the run ledger in one
   transaction, the loop's state files under its locks, and the loop file last, so a re-run
   finishes whatever an interrupted one began. Refused while a run is in flight or uncertain.
3. **shims** — the gate shims and the watchdog shim are pointed at this plugin's scripts.
4. **doctor** — every check that is not verified is listed.

``--dry-run`` reports each step and writes nothing.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib
import re
import shlex
import sqlite3
import time

from .ledger import LOCK_WAIT_S
from ..config import settings_form
from .. import config, gh, state as state_mod
from ..gate import shims as gate_shims
from .. import envnames
from ..util import make_dirs, register_lock
from ..util import atomic_write

OLD_PLUGIN = "hermes-review-loop"


# -- the pause (#431) ------------------------------------------------------------------------
# While a migration moves records from one name to another, nothing may write under either: a
# gate that wrote between the ledger move and the loop file would leave rows a re-run never
# finds. So ``migrate`` holds a host-wide marker for its whole run, and while it exists every
# gate records its delivery for a later re-drive instead of acting (``gate_failures.run``), the
# worker claims no run, and the watchdog sweeps nothing. A marker left by a migrate that died
# keeps the loop paused — its records may be half moved — until ``migrate`` runs again.

MARKER_FILE = "migrating.json"


class RunsUnknown(RuntimeError):
    """The host ledger exists but its active runs could not be read (#767)."""


class MigrationBusy(RuntimeError):
    """Another migrate is running now."""


def marker_path() -> pathlib.Path:
    return config.home() / "state" / MARKER_FILE


def migrating() -> dict | None:
    """The marker's facts while a migration holds (or held) the install; ``None`` otherwise.

    An unreadable marker still pauses: it says a migration started, and not who or when."""
    path = marker_path()
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return None
    except OSError:
        return {"unreadable": True}
    try:
        data = json.loads(raw)
    except ValueError:
        return {"unreadable": True}
    return data if isinstance(data, dict) else {"unreadable": True}


def lock_path() -> pathlib.Path:
    return marker_path().with_suffix(".lock")


def copy_locks() -> pathlib.Path:
    """One lock file per backup copying the install, each held exclusive by its backup for the
    copy (``backup_pause.copying``); a file no one holds is a crashed backup's, and means nothing."""
    return marker_path().with_name("backup-copying")


def backup_copying() -> dict | None:
    """A copying backup's facts plus ``"backup": True`` while any backup holds its lock in
    ``copy_locks`` (#1053), else None. A lock that cannot be asked counts as free: this check
    never stops work on its own failure, as an unreadable gate check acts.

    A hidden name is a lock its backup has not published yet, and is not asked: asking takes
    the lock shared for an instant, and in that instant the backup's own exclusive take failed
    and the backup refused (#3193, about 1 in 30 backups made beside a busy pause check)."""
    folder = copy_locks()
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for name in names:
        if name.startswith("."):
            continue
        try:
            fd = os.open(folder / name, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                continue               # free: no backup holds it (closing releases it)
            except BlockingIOError:
                pass
            except OSError:
                continue
            try:
                facts = json.loads(os.pread(fd, 4096, 0) or b"{}")
            except ValueError:
                facts = None
            return {**(facts if isinstance(facts, dict) else {}), "backup": True}
        finally:
            os.close(fd)
    return None


def paused() -> dict | None:
    """What holds new work off now: the migration marker's facts (#431), else a backup copying
    the install (#1053, ``backup_copying``); None when neither. ``describe`` words either."""
    info = migrating()
    return info if info is not None else backup_copying()


ADMISSION_LOCK = register_lock("admission.lock")


def admission_path() -> pathlib.Path:
    """The lock every start of new work holds shared from its pause check until what it starts
    is written (``admitting``), and a backup takes exclusive once its copy lock is up, to wait
    out the starts already past their check (#1053 review, F2). Never removed."""
    return marker_path().with_name(ADMISSION_LOCK)


def admission_homes() -> list[pathlib.Path]:
    """What a start holds instead of ``admission_path`` while the state directory does not exist:
    the first of these that is a directory, the home it would be made in or, with no home yet,
    the nearest parent. A first backup makes them, so it waits out every one (review F7)."""
    home = marker_path().parent.parent
    return [home, *home.parents]


@contextlib.contextmanager
def admitting():
    """``paused()``, held true until the block ends (#1053 review, F2): a backup that starts
    after this check waits for the block before it copies anything, so what the block starts is
    written before the copy, never during it. A block that finds work paused starts nothing.
    Taking the lock never stops work on its own failure, as ``backup_copying`` reads; a backup
    holding it exclusive (only while it waits out these blocks, its copy lock already up)
    reads as that backup's pause."""
    fd = None
    try:
        try:
            fd = os.open(admission_path(), os.O_CREAT | os.O_RDWR, 0o600)
        except FileNotFoundError:
            # No state directory yet, and none made here (it would leave a home with state where
            # it had none): the nearest directory there is, the home or one of its parents, is
            # held instead, and a backup waits out each of them too (#1053 F7). One this
            # process may pass through but not read is skipped, as the backup skips it (F8).
            fd = _hold_nearest()
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        fd = None
        yield paused() or {"backup": True, "pid": None}
        return
    except OSError:
        if fd is not None:
            os.close(fd)
        fd = None
    try:
        yield paused()
    finally:
        if fd is not None:
            os.close(fd)               # closing the descriptor releases the lock


def admit() -> tuple[dict | None, contextlib.ExitStack]:
    """``admitting`` for a caller that cannot nest a ``with`` (the gate's ``run``): what holds
    work off, and the stack whose ``close()`` ends the hold."""
    stack = contextlib.ExitStack()
    return stack.enter_context(admitting()), stack


def _hold_nearest() -> int:
    """A descriptor on the first of ``admission_homes`` that is a directory this process can
    open; ``OSError`` when there is none."""
    for there in admission_homes():
        if there.is_dir():
            try:
                return os.open(there, os.O_RDONLY)
            except PermissionError:
                continue               # traversable, not readable: a backup skips it too
    raise FileNotFoundError("no directory to hold for the admission")


def holder(info: dict | None) -> str:
    """Who ``paused``'s answer says holds the install: "a backup" or "a migration"."""
    return "a backup" if isinstance(info, dict) and info.get("backup") else "a migration"


def _running() -> bool:
    """Whether a migrate holds the lock right now (#447): the lock, not a PID, says so. The probe is
    shared, so a backup's shared hold (#2322) never passes for a migrate's exclusive one."""
    try:
        fd = os.open(lock_path(), os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)             # closing releases a lock this probe took
    return False


def dead(info: dict | None) -> bool:
    """Whether a held marker was left by a migrate that is no longer running (#1077): the
    install stays paused until someone runs ``migrate`` again, so it needs a person. The same
    test ``describe`` words; an unreadable marker that no run holds counts too."""
    return info is not None and not _running()


def finish(info: dict) -> str:
    """What ends the pause of a marker whose holder died: ``migrate``; or only the ``restore`` it
    names, since ``migrate`` would lift the pause over a half-restored install; or either, for a
    restore that stopped with nothing changed (``untouched``)."""
    run, half = info.get("restore") or info.get("untouched"), info.get("restore")
    if not isinstance(run, list):
        return "`hermes dk migrate`"
    again = f"`{shlex.join(['hermes', 'dk', 'restore', *map(str, run), '--force'])}`"
    return again if half else f"{again}, or `hermes dk migrate` to go on without it"


def half_restored(info: dict) -> str:
    """What a restore that stopped may have left, and what to do next (#3842)."""
    return (f"a restore (pid {info.get('pid')}) did not finish: some files may be the archive's "
            "and others, such as the run ledger, from before it. Run "
            f"{finish(info)} to finish it, or restore the pre-restore backup it made to undo it")


def describe(info: dict | None) -> str:
    """One line for the watchdog, explain and the worker about a held marker."""
    if info is None:
        return ""
    if info.get("unreadable"):
        return f"a migration marker {marker_path()} exists but cannot be read"
    since = info.get("started")
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(since)) if isinstance(
        since, (int, float)) else "an unknown time"
    if info.get("backup"):
        return f"a backup is copying the install (pid {info.get('pid')}, since {when})"
    if not dead(info):
        return (f"`{'restore' if info.get('restore') or info.get('untouched') else 'migrate'}` is running "
                f"(pid {info.get('pid')}, since {when})")
    if info.get("restore"):
        return half_restored(info)
    if info.get("untouched"):
        return f"a restore (pid {info.get('pid')}) stopped with nothing changed: run {finish(info)}"
    return (f"a `migrate` started {when} did not finish (pid {info.get('pid')} is gone): its "
            "records may be half moved — run `migrate` again to finish it")


@contextlib.contextmanager
def hold(untouched: list[str] | None = None):
    """Hold the marker for one migration; yields what an interrupted one left, if anything.
    ``untouched``: a restore's arguments, its archive first, which the marker has under that name
    until ``restoring``. A half-done restore that was left stays named beside it."""
    path = marker_path()
    make_dirs(path.parent)
    fd, owned = os.open(lock_path(), os.O_CREAT | os.O_RDWR, 0o600), False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MigrationBusy(describe(migrating()) or "a backup, migrate or restore is running: try again once it is done") from None
        owned, left, kept = True, migrating(), _kept_path()
        kept.unlink(missing_ok=True)       # a dead holder's leftover: the lock is ours now
        if left is not None:
            # The interrupted run's own marker, kept before ours replaces it: ``keep_left`` puts
            # it back by a rename, which a full disk cannot refuse as it can a write (#2630). A
            # second name for its file where the filesystem has them, else a copy; when neither
            # can be made, this raises with the marker as it was and nothing written.
            try:
                os.link(path, kept)
            except OSError:
                atomic_write(kept, path.read_bytes())
        mine = {"pid": os.getpid(), "started": time.time(), "untouched": untouched,
                "restore": (left or {}).get("restore")}
        try:
            state_mod._atomic_write(path, mine)
        except BaseException:              # it may be in place, and only not synced: nothing has
            path.unlink(missing_ok=True) if left is None else keep_left(left)   # run, so neither
            raise                          # does the pause start (#4123)
        yield left
        # Only a normal exit clears the marker (#766): an exception (KeyboardInterrupt too) may
        # come after a step committed, and migration has no global rollback, so the pause stays
        # until a re-run finishes. Callers refuse before any write by returning, not raising.
        # A marker that is no longer the one written here was put back by ``keep_paused`` (a
        # restore of an archive taken mid-migration, #1054) or ``keep_left``: it stays.
        now = migrating() or {}
        if all(now.get(key) == mine[key] for key in ("pid", "started")):
            path.unlink(missing_ok=True)
    finally:
        if owned:                          # only the holder's: a refused one leaves it alone
            with contextlib.suppress(OSError):
                _kept_path().unlink(missing_ok=True)
        os.close(fd)


def restoring() -> None:
    """A restore's first live write is next: from here its marker names it under ``restore``, as
    the one to finish, and holds what it was (``before``) for ``put_back``."""
    info = migrating()
    if info and info.get("untouched"):
        rewrite({**info, "restore": info["untouched"], "untouched": None, "before": info})


def put_back() -> None:
    """Every live file is as it was before ``restoring``, and so is its marker again. One that
    cannot be written goes on asking for the restore."""
    before = (migrating() or {}).get("before")
    if before:
        with contextlib.suppress(OSError):
            rewrite(before)


def rewrite(info: dict) -> None:
    state_mod._atomic_write(marker_path(), info)


def _kept_path() -> pathlib.Path:
    """Where ``hold`` keeps an interrupted run's marker while it holds its own."""
    return marker_path().with_suffix(".left")


def snapshot_refusal() -> str:
    """Why a backup must not be taken now, or ``""`` (#1054).

    While the marker exists (a migrate or restore holds it, or one died holding it) records may
    be half moved, and they are only safe under the pause. A snapshot of them restored later
    would come back with no marker, and the loop would run on them unpaused. ``migrate``'s own
    backup is taken under its own marker and does not ask this; it records what an interrupted
    run left instead (``backup.create``'s ``half_moved``)."""
    info = migrating()
    if info is None:
        return ""
    return (f"the install is paused by a migration or restore ({describe(info)}); its records "
            "may be half moved and would be restored without the pause — back up once it has "
            "finished")


def keep_paused(info: dict) -> None:
    """Put the marker back after restoring an archive taken mid-migration (#1054), so the
    install stays paused until ``finish``'s command runs. ``hold`` leaves a marker it did not
    write in place when it exits. Of a half-done restore only the archive is taken over: which
    directories outside the home it may write is asked again, since an archive says this one."""
    half = info.get("restore")
    rewrite({"pid": info.get("pid"), "started": info.get("started"), "restored": time.time(),
             "restore": half[:1] if isinstance(half, list) else None})


def keep_left(left: dict | None) -> None:
    """Keep the pause after a run that picked up an interrupted one (``hold`` yielded ``left``)
    and then refused before any move (#2323): the interrupted run's records may still be half
    moved, so its marker is put back, and ``hold`` leaves a marker it did not write. Its own file,
    by a rename, so a disk too full to write cannot lose it (#2630 review); written again only
    if the kept file is gone, which ``hold`` never leaves so."""
    if left is None:
        return
    try:
        os.replace(_kept_path(), marker_path())
    except FileNotFoundError:
        state_mod._atomic_write(marker_path(), left)


def _hermes_config() -> dict:
    """Hermes's own config, read-only (in-process: the plugin runs inside Hermes)."""
    from hermes_cli.config import load_config_readonly  # noqa: PLC0415 - Hermes-only import
    return load_config_readonly() or {}


def old_settings(read=_hermes_config) -> dict:
    """The old plugin's settings-form values, limited to keys this plugin still has."""
    cfg = read() or {}
    plugins = cfg.get("plugins") if isinstance(cfg, dict) else None
    entries = plugins.get("entries") if isinstance(plugins, dict) else None
    entry = entries.get(OLD_PLUGIN) if isinstance(entries, dict) else None
    if not isinstance(entry, dict):
        return {}
    out: dict = {}
    for subtree in ("config", "settings"):        # Hermes's legacy subtree, then the current one
        values = entry.get(subtree)
        if isinstance(values, dict):
            out.update({key: value for key, value in values.items()
                        if key in settings_form.SETTINGS_SCHEMA and value not in (None, "")})
    return out


def settings_step(ctx, *, dry_run: bool, read=_hermes_config) -> list[str]:
    if ctx is None:
        return ["settings: no Hermes plugin context — run this through `hermes`; skipped"]
    if getattr(ctx, "plugin_id", OLD_PLUGIN) == OLD_PLUGIN:
        return [f"settings: this is still the {OLD_PLUGIN} plugin — nothing to copy"]
    try:
        old = old_settings(read)
    except Exception as exc:  # noqa: BLE001 - an unreadable config is reported, not guessed
        return [f"settings: could not read the {OLD_PLUGIN} settings ({type(exc).__name__}: "
                f"{exc}) — nothing copied"]
    if not old:
        return [f"settings: {OLD_PLUGIN} has no settings to copy"]
    copy = {key: value for key, value in old.items() if ctx.get_config(key, None) in (None, "")}
    lines = []
    for key in sorted(copy):
        if not dry_run:
            ctx.set_config(key, copy[key])
        lines.append(f"settings: {'would copy' if dry_run else 'copied'} {key}")
    for key in sorted(set(old) - set(copy)):
        lines.append(f"settings: {key} already set here — kept")
    return lines


# -- repository rename ----------------------------------------------------------------------

def renamed_to(loop: dict) -> tuple[str | None, str]:
    """``(new name, "")`` when GitHub reports the loop's repository under another name,
    ``(None, "")`` when it has not moved, ``(None, why)`` when that cannot be told.

    The new name is lowercased, as ``config.normalize`` does to every loop's ``repo``: GitHub's
    ``full_name`` keeps the owner's casing, and the ledger compares names case-sensitively, so a
    mixed-case name written there would never be read back by the loop."""
    old = loop["repo"]
    first = gh.api(loop, f"/repos/{old}", login=loop.get("read_token"))
    if not isinstance(first, dict) or not isinstance(first.get("full_name"), str) \
            or type(first.get("id")) is not int:
        return None, f"could not read {old} from GitHub"
    new = first["full_name"]
    if new.lower() == old.lower():
        return None, ""
    # The name reached by redirect is only trusted when it is the same repository read by name.
    second = gh.api(loop, f"/repos/{new}", login=loop.get("read_token"))
    if not isinstance(second, dict) or second.get("id") != first["id"] \
            or second.get("full_name") != new:
        return None, f"GitHub answered {old} with {new}, but {new} is not the same repository"
    return new.lower(), ""


def _swap(value, old: str, new: str):
    """``value`` with the repository's name moved: an exact name, a ``name#N`` key, and the
    repository's github.com URLs. Nothing else is touched."""
    if isinstance(value, str):
        if value == old:
            return new
        if value.startswith(old + "#"):
            return new + value[len(old):]
        return value.replace(f"github.com/{old}/", f"github.com/{new}/")
    if isinstance(value, list):
        return [_swap(item, old, new) for item in value]
    if isinstance(value, dict):
        return {_swap(key, old, new): _swap(item, old, new) for key, item in value.items()}
    return value


def _ledger_tables(con) -> list[str]:
    names = [row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    return [name for name in names
            if any(col[1] == "repo" for col in con.execute(f'PRAGMA table_info("{name}")'))]


def _active_runs(con, repo: str | None = None) -> int:
    """Active runs (all repos, or just ``repo``) on an open ledger connection. A ledger without a
    ``runs`` table (empty file, a crash before the schema was written) has none in flight."""
    from ..run_supervisor import ACTIVE  # noqa: PLC0415 - heavy module, only when migrating
    where = f"state IN ({','.join('?' * len(ACTIVE))})"
    args: tuple = tuple(ACTIVE)
    if repo is not None:
        where, args = "repo=? AND " + where, (repo, *args)
    try:
        return con.execute(f"SELECT COUNT(*) FROM runs WHERE {where}", args).fetchone()[0]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise


def _count_active(db: pathlib.Path, repo: str | None = None) -> int:
    """Active runs (all repos, or just ``repo``) in the ledger file ``db`` (0 without one).
    #767: an unreadable ledger is not proof that no run is active, so it raises ``RunsUnknown``."""
    if not db.exists():
        return 0
    try:
        con = sqlite3.connect(db, timeout=LOCK_WAIT_S)
        try:
            return _active_runs(con, repo)      # no runs table yet: nothing can be in flight
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise RunsUnknown(_unreadable(db, exc)) from exc


def _unreadable(db: pathlib.Path, exc: sqlite3.Error) -> str:
    """Why a ledger that exists but raised ``exc`` rules no run out (#767), and what to do."""
    return (f"the run ledger {db} exists but could not be read ({exc}), so active runs "
            "cannot be ruled out; stop the workers, then restore the ledger from a backup or "
            "move the damaged file aside (or retry if it was locked)")


def busy_runs(db: pathlib.Path, repo: str) -> int:
    """Runs for ``repo`` that are claimed, launching, running or uncertain: none may be renamed
    under. A ledger that exists but cannot be read raises ``RunsUnknown`` (as ``runs_in_flight``
    does), never a raw ``sqlite3.Error``."""
    return _count_active(db, repo)


def _move_ledger(db: pathlib.Path, old: str, new: str, *, dry_run: bool) -> tuple[int, str]:
    """Rows moved (or that would be); a refusal reason instead while a run is in flight, or
    when the ledger exists but cannot be read (#1702: the reason ``busy_runs`` raises as
    ``RunsUnknown``, never a raw ``sqlite3.Error``)."""
    if not db.exists():
        return 0, ""
    try:
        return _move_ledger_rows(db, old, new, dry_run=dry_run)
    except _LedgerWriteFailed as exc:
        return 0, (f"the run ledger {db} could not be written ({exc.__cause__}); no row was "
                   "moved — fix what SQLite names (permissions, free space, a trigger), then "
                   "run migrate again")
    except sqlite3.Error as exc:
        return 0, _unreadable(db, exc)


class _LedgerWriteFailed(Exception):
    """A ledger write or COMMIT failed (#2426): the ledger was read, so it is not unreadable."""


def _write(con, sql: str, args: tuple = ()) -> None:
    try:
        con.execute(sql, args)
    except sqlite3.Error as exc:
        raise _LedgerWriteFailed from exc


def _move_ledger_rows(db: pathlib.Path, old: str, new: str, *, dry_run: bool) -> tuple[int, str]:
    """``_move_ledger`` on a ledger file that exists, in one ``BEGIN IMMEDIATE`` transaction."""
    con = sqlite3.connect(db, timeout=LOCK_WAIT_S, isolation_level=None)
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            busy = _active_runs(con, old)
            if busy:
                con.execute("ROLLBACK")
                return 0, (f"{busy} run(s) for {old} are in flight or uncertain — wait for them "
                           "(or reconcile them), then run migrate again")
            moved = 0
            for table in _ledger_tables(con):
                moved += con.execute(f'SELECT COUNT(*) FROM "{table}" WHERE repo=?',
                                     (old,)).fetchone()[0]
                if not dry_run:
                    _write(con, f'UPDATE "{table}" SET repo=? WHERE repo=?', (new, old))
            if dry_run:
                con.execute("ROLLBACK")
            else:
                _write(con, "COMMIT")
            return moved, ""
        except BaseException:
            if con.in_transaction:        # a failed write or COMMIT may have ended it
                con.execute("ROLLBACK")
            raise
    finally:
        con.close()


def _move_state(loop: dict, old: str, new: str, *, dry_run: bool) -> int:
    """State files rewritten (or that would be), under both of the loop's state locks."""
    st = state_mod.state_for(loop)
    if not st.dir.is_dir():
        return 0
    changed = 0
    with st.locked(), st.breach_lock():
        for path in sorted(st.dir.rglob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError):
                continue                       # unreadable state is the loop's own problem
            moved = _swap(data, old, new)
            if moved != data:
                changed += 1
                if not dry_run:
                    state_mod._atomic_write(path, moved)
    return changed


def repo_step(loops: list[dict], write_loop, *, dry_run: bool, ledger: pathlib.Path) -> list[str]:
    lines = []
    for loop in loops:
        new, why = renamed_to(loop)
        old = loop["repo"]
        if why:
            lines.append(f"repo: {loop['id']}: {why} — left as {old}")
            continue
        if new is None:
            lines.append(f"repo: {loop['id']}: {old} has not been renamed")
            continue
        rows, refused = _move_ledger(ledger, old, new, dry_run=dry_run)
        if refused:
            lines.append(f"repo: {loop['id']}: REFUSED — {refused}")
            continue
        files = _move_state(loop, old, new, dry_run=dry_run)
        if not dry_run:
            write_loop(loop, new)
        verb = "would move" if dry_run else "moved"
        lines.append(f"repo: {loop['id']}: {verb} {old} → {new} ({rows} ledger row(s), "
                     f"{files} state file(s), the loop file)")
    return lines


# -- loop id rename (opt-in) ----------------------------------------------------------------
# ``--rename-loop OLD=NEW`` gives a loop a new id. A loop's id names its file, its default state
# directory, its routes (``<id>-review`` and so on) and through them the URLs its GitHub hooks
# post to. The orchestration (routes, hooks, pings) is ``cli_lifecycle._rename_loop``; the pieces
# that only move host files are here.

LOOP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


def route_renames(loop: dict, old_id: str, new_id: str) -> dict[str, str]:
    """``{old route name: new}`` for the routes ``loop`` names under either id's convention
    (``<id>-…``). A route the operator named otherwise keeps its name.

    ``loop`` may be the old loop or the renamed one, so a re-run after a crash that left only
    the new loop file still knows which old routes to clear."""
    from ..route_intent import routes_of
    out: dict[str, str] = {}
    for name in routes_of(loop).values():
        for this, other in ((old_id, new_id), (new_id, old_id)):
            if name.startswith(f"{this}-"):
                old, new = ((name, other + name[len(this):]) if this == old_id
                            else (other + name[len(this):], name))
                out[old] = new
                break
    return out


def default_state_dir(loop_id: str) -> pathlib.Path:
    return config.default_state_dir(loop_id)


def renamed_loop(loop: dict, new_id: str, renames: dict[str, str]) -> dict:
    """``loop`` under ``new_id``: its routes renamed, and its state directory too when it is the
    default one (a directory the operator chose stays where it is)."""
    new = json.loads(json.dumps(loop))
    new["id"] = new_id
    for seat in ("reviewer", "fixer"):
        entry = (new.get("seats") or {}).get(seat)
        if isinstance(entry, dict) and entry.get("route") in renames:
            entry["route"] = renames[entry["route"]]
    for block in ("adjudicator", "triage"):
        entry = new.get(block)
        if isinstance(entry, dict) and entry.get("route") in renames:
            entry["route"] = renames[entry["route"]]
    observer = new.get("observer")
    if isinstance(observer, dict):
        for key in ("route", "urgent_route"):
            if observer.get(key) in renames:
                observer[key] = renames[observer[key]]
    if config.is_default_state_dir(loop.get("state_dir") or "", loop["id"]):
        new["state_dir"] = str(default_state_dir(new_id))
    return new


def move_state_dir(old: dict, new: dict, *, dry_run: bool) -> str:
    """Move the loop's state directory with its id, once; a re-run finds it already moved."""
    source, target = pathlib.Path(old["state_dir"]), pathlib.Path(new["state_dir"])
    if source == target:
        return "state: kept where it is (not the default directory)"
    if target.exists() and not source.exists():
        return f"state: already at {target}"
    if target.exists():
        raise config.ConfigError(f"both {source} and {target} exist — move one aside by hand")
    if not source.exists():
        return f"state: {source} does not exist yet — nothing to move"
    if not dry_run:
        os.rename(source, target)
    return f"state: {'would move' if dry_run else 'moved'} {source} → {target}"


# -- host files (#425 stage 4) ---------------------------------------------------------------
# The files this plugin keeps under $HERMES_HOME carried the old name (``config.HOST_FILES``).
# Until they move, every reader uses them where they are (``config.host_path``); this step moves
# them, with the install paused and no run in flight anywhere, so nothing holds one open.

# Moved in this order: the run ledger first (it is the record a half-done move must not lose),
# the loop files' own directory last (it is what names everything else).
HOST_MOVES = ("ledger", "state_root", "gate_failures", "pacing", "seat_locks", "runtime",
              "config_dir")


def _old_new(key: str) -> tuple[pathlib.Path, pathlib.Path]:
    new, old = config.HOST_FILES[key]
    return config.home() / old, config.home() / new


def _quiet_ledger(path: pathlib.Path) -> None:
    """Fold the ledger's WAL into the file, so the move carries everything in one file."""
    con = sqlite3.connect(path, timeout=LOCK_WAIT_S)
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def ledger_sides(old: pathlib.Path) -> list[pathlib.Path]:
    """The files that belong to the ledger at ``old``: every ``<old>…`` beside it but itself."""
    try:
        return sorted(path for path in old.parent.iterdir()
                      if path.name.startswith(old.name) and path.name != old.name)
    except OSError:
        return []


def _move_ledger_file(old: pathlib.Path, new: pathlib.Path, *, dry_run: bool) -> list[str]:
    """The ledger, then everything that belongs to it, in that order: its WAL is folded into the
    file before anything moves, so no write is left behind in a side file. The side files move
    even when the ledger itself already did (an earlier run that missed them)."""
    lines = []
    if os.path.lexists(old):
        if os.path.lexists(new):
            return [f"files: REFUSED — both {old} and {new} exist; move one aside by hand"]
        if not dry_run:
            _quiet_ledger(old)
            new.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old, new)
        lines.append(f"files: {'would move' if dry_run else 'moved'} {old} → {new}")
    for side in ledger_sides(old):
        target = new.with_name(new.name + side.name[len(old.name):])
        if os.path.lexists(target):
            lines.append(f"files: REFUSED — both {side} and {target} exist; move one aside by hand")
            continue
        if not dry_run:
            os.rename(side, target)
        lines.append(f"files: {'would move' if dry_run else 'moved'} {side} → {target}")
    return lines


def runs_in_flight() -> int:
    """Runs that are in flight or uncertain in the host ledger (0 without one). Moving or
    overwriting host files under such a run could tear its state: migrate and restore refuse."""
    return _count_active(config.host_path("ledger"))


def files_step(write_loop, *, dry_run: bool) -> list[str]:
    """Move each host file from its old name to its new one; rewrite the loops' state paths."""
    lines: list[str] = []
    try:
        busy = runs_in_flight()
    except RunsUnknown as exc:
        return [f"files: REFUSED — {exc}"]
    if busy:
        return [f"files: REFUSED — {busy} run(s) are in flight or uncertain; wait for them (or "
                "reconcile them), then run migrate again"]
    old_root, new_root = _old_new("state_root")
    for key in HOST_MOVES:
        if key == "config_dir" and envnames.get("CONFIG_DIR"):
            lines.append("files: the loop files' directory is set by DIAKTOROS_CONFIG_DIR — kept")
            continue
        old, new = _old_new(key)
        if key == "ledger":
            lines += _move_ledger_file(old, new, dry_run=dry_run)
            continue
        if not os.path.lexists(old):
            continue
        if os.path.lexists(new):
            lines.append(f"files: REFUSED — both {old} and {new} exist; move one aside by hand")
            continue
        if not dry_run:
            new.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old, new)
        lines.append(f"files: {'would move' if dry_run else 'moved'} {old} → {new}")
    if dry_run:
        return lines or ["files: every host file already has its new name"]
    for loop in config.all_loops():
        state = pathlib.Path(str(loop.get("state_dir") or ""))
        try:
            rest = state.relative_to(old_root)
        except ValueError:
            continue
        if os.path.lexists(state):
            # #541: the move of its root was refused (or not reached), so the state is still
            # here. Repointing the loop would start it from empty state at the new root.
            lines.append(f"files: {loop['id']}: state_dir kept at {state} — its state was not "
                         "moved; move it by hand, then run migrate again")
            continue
        write_loop({**loop, "state_dir": str(new_root / rest)})
        lines.append(f"files: {loop['id']}: state_dir now {new_root / rest}")
    return lines or ["files: every host file already has its new name"]


# -- shims and the closing check ------------------------------------------------------------

def shim_step(loops: list[dict], write_watchdog_shim, watchdog_shim: pathlib.Path, wanted: str,
              *, dry_run: bool) -> list[str]:
    lines = []
    for loop in loops:
        try:
            written = gate_shims.install(loop, dry_run=dry_run, report=False) or []
        except (gate_shims.ShimError, OSError) as exc:
            lines.append(f"shims: {loop['id']}: NOT rewritten — {exc}")
            continue
        lines += [f"shims: {loop['id']}: {line}" for line in written]
    if watchdog_shim.is_file() and not watchdog_shim.is_symlink():
        if watchdog_shim.read_text() != wanted:
            if not dry_run:
                write_watchdog_shim()
            lines.append(f"shims: watchdog shim {'would be ' if dry_run else ''}pointed at "
                         "this plugin")
    if not lines:
        lines.append("shims: already point at this plugin")
    return lines


def doctor_step(loops: list[dict]) -> list[str]:
    from .. import doctor  # noqa: PLC0415 - heavy module
    from ..config import install_marker  # noqa: PLC0415
    lines = []
    for loop in loops:
        if unfinished := install_marker.refusal(loop["id"]):
            # ``loops`` is a listing (``all_loops``), which holds unfinished installs too. Its
            # checks would run on the dict and could all pass; it is not a loop that runs.
            lines.append(f"doctor: {loop['id']}: NOT INSTALLED — {unfinished}")
            continue
        for check in doctor.check_loop(loop):
            if check.status not in (doctor.VERIFIED, doctor.SKIPPED):
                lines.append(f"doctor: {loop['id']}: {check.name} {check.status} — {check.detail}"
                             + (f" (fix: {check.fix})" if check.fix else ""))
    return lines or ["doctor: every check verified"]


def old_plugin_note(plugins_dir: pathlib.Path) -> list[str]:
    """Name the old plugin for removal only when that folder still holds it: an in-place update
    keeps the folder's old name, and then it is this plugin, not a leftover."""
    try:
        manifest = (plugins_dir / OLD_PLUGIN / "plugin.yaml").read_text()
    except OSError:
        return []
    found = re.search(r"^name:\s*['\"]?([A-Za-z0-9_.-]+)", manifest, re.M)
    if not found or found.group(1) != OLD_PLUGIN:
        return []
    return [f"next: once you are happy, remove the old plugin: "
            f"`hermes plugins remove {OLD_PLUGIN}` (its settings stay in config.yaml)"]
