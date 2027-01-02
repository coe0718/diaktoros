"""``hermes dk backup`` / ``hermes dk restore`` (#496), and the backup ``migrate`` takes first.

One gzip tarball holds everything this plugin owns: the loop files, the runtime file, pacing and
the gate-failure ledger, the run ledger (through SQLite's online backup, so it is consistent
while the loop is live), each loop's state directory, this plugin's route-registry entries, and
the watchdog job's schedule and delivery target. No new work starts while it copies
(``backup_pause.copying``, #1053); ``restore`` settles a run it caught in flight (``restore_settle``).

What the archive holds is a ``manifest.json`` (where every member goes back to, the routes, the
job) plus the members. Route entries carry their HMAC secrets so restored hooks keep working, so
the archive is created 0600 and nothing in it is ever printed. Left out: PATs, GitHub App private
keys, Hermes profiles and model logins. The manifest records the path of each credential file a
loop names; ``restore`` checks each before it writes and lists any that are missing or not
private as ``NOT FINISHED``, but it does not refuse on them: the write goes ahead and the notice
is printed with the final report.

Writer scaffolding is deliberately left out too (#1060, #1694): the plugin's own lock files
(an *empty* file directly in a state directory with a name a writer registered, ``_load_writers``;
a lock-named file holding data is archived) and in-progress temp files (``util.atomic_write``'s
name shape *and* held open by their writer), so ``restore`` never writes them back. A listed file
that is gone by the time it is read (a temp renamed into place, an ``artifacts/<n>/`` file
cleaned up) is left out as well, not a failed backup. The manifest's ``skipped`` names every temp
and vanished file left out (not the empty locks), and ``backup`` and ``migrate`` print their count
and the first five names (``cli.lifecycle._left_out``, #2417, #2459).

Retention (#1079): after a successful write to the default place, ``create`` deletes the oldest
archives it wrote there (``$HERMES_HOME/backups``) beyond the newest ``keep`` (``DEFAULT_KEEP``;
``hermes dk backup --keep N``; 0 keeps every archive). A candidate is a regular, non-symlink file
named like ``default_out``'s that carries ``DEFAULT_MARK`` as its first member (written only on a
write to the default place, so a file made by ``--out`` is never one, even with a default-shaped
name inside that directory) and that no run still holds open (each run takes ``util.hold_temp`` on
its archive before the first byte and keeps it until the command that made it is done with the
archive: after the write, the chmod, the prune, and for ``backup`` and ``migrate`` until they
return; see ``create``'s ``using``). Anything else in the directory is neither counted nor deleted.
Archives written before the mark existed carry none, so they are never pruned (delete them by
hand once). ``hermes dk migrate`` takes its backup through ``create`` too, so it prunes with the
default ``keep``. On a filesystem without ``flock`` the hold does not take (``util.hold_temp``
says the same), and an archive another run is still writing is then not kept out by the lock.

Retention is a flag with a built-in default, not a plugin setting. A setting would have to be
settable from the form, ``init``, ``setup``, ``set`` and the loop file, and the form's keys are
per-loop while a backup is per-install; ``--keep`` is per run, so a cron job that runs the backup
has to pass it to get a count other than ``DEFAULT_KEEP``. An output directory still has no knob.
``doctor``'s ``backup:fresh`` check and the record of future-dated archives it reads live in
``backup_fresh``.
"""
from __future__ import annotations

import contextlib
import functools
import io
import importlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time
import zlib

from . import backup_limits, backup_reads, backup_walk
from .ledger import read_only
from ..config import credentials
from ..config import install_marker
from .. import config, route_intent, run_supervisor, token_store, util

VERSION = 1
MANIFEST = "manifest.json"
WARNING = ("this archive holds route secrets (webhook HMAC keys): keep it private; "
           "it was written mode 0600 and its contents are never printed")


_DEFAULT_TRIES = 20     # re-picks of a default name that a concurrent run took first
DEFAULT_KEEP = 10       # default-named archives kept in the default directory; 0 keeps them all
_DEFAULT_NAME = re.compile(r"diaktoros-backup-(\d{8}-\d{6})(?:-(\d+))?\.tar\.gz")
# The first member of an archive ``create`` wrote to the default place: its provenance (#1079).
# ``prune`` deletes only archives that carry it, so a default-shaped file that came from ``--out``,
# or from a version before the mark, is never a candidate, whatever its name or directory.
DEFAULT_MARK = "default-place"


class BackupError(RuntimeError):
    pass


class NothingWritten(BackupError):
    """A restore failed before any live file was swapped (#2594 review): in ``put_files``'
    staging, or in the reads before it. It wrote nothing, so its caller may treat it as a
    refusal."""


@contextlib.contextmanager
def nothing_written():
    """Raise any ``Exception`` inside as :class:`NothingWritten`: for the steps of a restore before
    its first live write (a ``KeyboardInterrupt`` is not wrapped)."""
    try:
        yield
    except NothingWritten:
        raise
    except Exception as exc:
        raise NothingWritten(str(exc)) from exc


def backups_dir() -> pathlib.Path:
    """Where ``create`` puts a default-named archive, and the one place ``doctor``'s
    ``backup:fresh`` check looks for one (#1081)."""
    return config.home() / "backups"


def _free_name(prefix: str) -> pathlib.Path:
    """``backups_dir()/<prefix>-<stamp>.tar.gz``, with ``-2``, ``-3`` ... appended to the stamp
    while that name is taken: two runs in one second must not collide."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = backups_dir()
    path = base / f"{prefix}-{stamp}.tar.gz"
    n = 1
    while path.exists() or path.is_symlink():
        n += 1
        path = base / f"{prefix}-{stamp}-{n}.tar.gz"
    return path


def default_out() -> pathlib.Path:
    return _free_name("diaktoros-backup")


def pre_restore_out() -> pathlib.Path:
    """Where ``restore`` writes its snapshot of the live install before it overwrites anything
    (#1049): in ``backups_dir()``, but not named like ``default_out`` and written as an ``--out``
    archive (no ``DEFAULT_MARK``), so ``prune`` never counts or deletes it and taking it never
    prunes another archive (which could be the one being restored)."""
    return _free_name("diaktoros-pre-restore")


def check_keep(keep: int) -> None:
    """``--keep`` is a count of archives: 0 (keep all) or more."""
    if keep < 0:
        raise BackupError(f"--keep must be 0 (keep all) or more, not {keep}")


def made_by_default(path: pathlib.Path) -> bool:
    """Did ``create`` write the archive at ``path`` to the default place? Its first member says so
    (``DEFAULT_MARK``); only that header is read. An archive from ``--out`` or from before the
    mark, and a file that is not a readable tar.gz, is not."""
    try:
        with tarfile.open(path, "r:gz") as tar:
            first = tar.next()
    except (OSError, EOFError, zlib.error, tarfile.TarError):
        return False
    return first is not None and first.name == DEFAULT_MARK


def prune(keep: int, protect: pathlib.Path | None = None) -> list[pathlib.Path]:
    """Delete the oldest default-place archives in the default directory beyond the newest ``keep``.

    A candidate is a regular, non-symlink file whose name is one ``default_out`` makes, that
    carries ``DEFAULT_MARK`` (``made_by_default``: so not an ``--out`` archive that happens to be
    named alike), and that no writer still holds open (``util.temp_in_use``: ``create`` holds a
    lock on its file until it is whole, and its caller may keep holding it while it uses the
    path, so another run's archive in either state is neither counted nor deleted). Anything
    else in the directory is left alone. Candidates are ordered by the
    stamp in the name and then its collision suffix (not mtime, which a copy resets).
    ``protect`` (the archive just written) is never deleted. ``keep`` 0 deletes nothing. A file
    that cannot be removed is left: retention never fails a backup that was written. Returns what
    was deleted.
    """
    check_keep(keep)
    base = backups_dir()
    if not keep or not base.is_dir():
        return []
    mine = protect.absolute() if protect is not None else None
    found = []
    for path in base.iterdir():
        match = _DEFAULT_NAME.fullmatch(path.name)
        # ``protect`` is counted but never skipped as held: the run that wrote it holds it (see
        # ``create``'s ``using``) and it is the newest archive that run made.
        if match and path.is_file() and not path.is_symlink() and made_by_default(path) \
                and (path.absolute() == mine or not util.temp_in_use(path)):
            # Mark first, then the lock: ``create`` takes its lock before it writes a byte, so a
            # readable mark means the lock is already held or the archive is whole. The other
            # order could see "unlocked" just before a run's lock and its first flushed bytes.
            found.append(((match[1], int(match[2] or 1)), path))
    found.sort(key=lambda item: item[0], reverse=True)
    removed = []
    for _, path in found[keep:]:
        if path.absolute() == mine:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return removed


# The flock files the plugin's own writers keep directly in a state directory (or the gate-failure
# directory). Each writer registers its lock where it names it (``util.register_lock``). The
# registrations happen when a writer's module is imported, and a backup process imports few of
# them, so ``_load_writers`` imports every module of the package whose source calls
# ``register_lock(``: found by that call, not by a list here, so a new writer needs nothing else.
# Exact names, not a ``*.lock`` pattern: a user's ``user.lock`` is state (#1060).
#
# Run when a file is first classified by its name (``_transient``), not when this module is
# imported (#3607): it returns only once every writer is imported, so the set is whole before
# it is first consulted, and the same for the rest of the process. A writer that does not import
# stops that backup by name; the failure is not kept, and the next call tries again.
@functools.cache
def _load_writers() -> frozenset[str]:
    root = pathlib.Path(__file__).resolve().parents[1]   # the plugin, not this state/ package
    for path in sorted(root.rglob("*.py")):
        parts = path.relative_to(root).with_suffix("").parts
        if parts[-1] == "__main__" or "register_lock(" not in path.read_text(errors="replace"):
            continue
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts and parts != ("util",) and parts != ("state", "backup"):
            try:
                importlib.import_module("." + ".".join(parts), __package__.rpartition(".")[0])
            except Exception as exc:
                raise BackupError(f"cannot tell which files are the plugin's own locks: "
                                  f"{'.'.join(parts)} does not import ({type(exc).__name__}: "
                                  f"{exc})") from exc
    return frozenset(util.LOCK_NAMES)


def _transient(path: pathlib.Path, root: pathlib.Path) -> bool:
    """Is ``path`` writer scaffolding that a restore would write back as litter (#1060)?

    Only what is known to be scaffolding, and only where the writers put it: directly in the
    directory they own (``root``), never below it (``artifacts/<n>/`` holds a loop's work product,
    which may legitimately contain any name):
    - an *empty* file with one of the plugin's own lock names (``_load_writers``): flock files never
      hold data. Any other ``*.lock`` (``Cargo.lock``, ``user.lock``) is state and is kept;
    - a temp file a writer holds right now: a name of ``util.atomic_write``'s shape
      (``.<name>.<8 chars>.dktmp``) *and* an ``flock`` held on the file (``util.hold_temp``, taken
      for as long as the writer has it open). A first write has no target beside it and is still
      recognised. The name alone proves nothing: a user's file of that name, or a crashed
      writer's leftover, nobody holds, and it is archived, never dropped (#1651).
    What is left out is never silent: ``_regular_files`` reports a temp and the manifest lists it."""
    if path.parent != root:
        return False
    if path.name in _load_writers():
        return not backup_walk.size(path, BackupError)   # empty, or gone since the listing
    return util.is_temp_name(path.name) and util.temp_in_use(path)


def _regular_files(root: pathlib.Path, skipped: list[str] | None = None,
                   keep: frozenset[str] = frozenset(), prune=()) -> list[pathlib.Path]:
    """The regular files to archive under ``root``. Each temp-shaped name left out is appended to
    ``skipped`` when given, so the archive says what it did not take. Scaffolding whose
    ``_path_key`` is in ``keep`` is taken too: a restore overwrites it (#3535). A file or
    directory that is there and cannot be read raises ``BackupError`` (``backup_walk``, #3538)."""
    mode = backup_walk.kind(root, BackupError) or 0
    if stat.S_ISREG(mode):
        return [root]
    if stat.S_ISLNK(mode):  # a state directory moved elsewhere and linked back (#3961)
        mode = backup_walk.kind(root, BackupError, follow=True) or 0
    if not stat.S_ISDIR(mode):
        return []           # not there, a link to nothing or to a file, or no file of ours
    from .. import app_tokens
    shared, real = app_tokens.directory().resolve(), root.resolve()
    found = []
    for path in backup_walk.entries(root, BackupError, prune, skipped):
        if (real / path.relative_to(root)).is_relative_to(shared):  # no symlink is below ``root``
            continue        # live App tokens (#1780), even under a state_dir set to state/ itself
        if _transient(path, root) and _path_key(path) not in keep:
            if skipped is not None and util.is_temp_name(path.name):
                skipped.append(str(path))
            continue
        found.append(path)
    return found


def _snapshot_ledger(src: pathlib.Path, dest: pathlib.Path) -> None:
    """SQLite's online backup: a consistent copy while other connections write."""
    source = read_only(src)
    try:
        target = sqlite3.connect(dest)  # private new file
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def token_paths(loop: dict) -> dict[str, str]:
    """Every identity's credential path: PAT files and GitHub App private keys (#1163). Paths
    only, never contents: the archive does not hold the files. ``restore`` does check them
    before it writes: ``missing_tokens`` runs ``credentials.token_file_problem`` on each path in
    the manifest. The check only reports, it never refuses (``restore_checks.unsafe``, which can refuse, does not
    read the manifest's tokens). A missing or non-private file does not stop the write: the
    archive is restored in full, and the notices are printed as ``NOT FINISHED`` in the final
    report (exit 1; a dry run prints them too and exits 0), so the files can be put back
    afterwards."""
    return {str(login): str(path) for login, path in config.credentials_map(loop).items() if path}


def _open_new(out: pathlib.Path, chosen: bool) -> tuple[int, pathlib.Path]:
    """Create the archive file exclusively (0600) and return ``(fd, path)``. A default name that
    another run took after ``default_out`` looked is re-picked, up to ``_DEFAULT_TRIES`` times; an
    ``--out`` that exists is refused. The new file is locked (``util.hold_temp``) before anything
    is written and until the caller closes ``fd``, so ``prune`` in another run skips an archive
    that is not whole yet (#1079)."""
    for attempt in range(_DEFAULT_TRIES):
        try:
            fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            if chosen:
                raise BackupError(f"{out} already exists — pick another --out") from None
            # A default name another run took after default_out() looked: pick the next free one.
            if attempt < _DEFAULT_TRIES - 1:
                out = default_out().absolute()
    else:
        # Every try was taken: the loop's own bound gives up, so ``fd`` is bound past here (#1694).
        raise BackupError(f"{out} already exists and no free default name was found; "
                          "retry, or pass --out")
    util.hold_temp(fd)
    return fd, out


def _loop_files(lock: bool = True, listed=None) -> list[tuple[pathlib.Path, bytes, str]]:
    """Every loop's config, and the marker of one whose install has not finished (#2923), as
    ``(target, its bytes, "file")``: the marker first, so a restore never has a config in
    place without it.

    They are read here, all of them, while the host's install lock is held, so each config and
    its marker are of one moment: no ``init`` or ``uninstall`` can begin or end a write in
    between. Listed now and read when the archive is written, a loop could be removed and
    installed again in the gap, and the archive would hold the new, unfinished config with the
    old answer that it was not marked (#2938 review F10). The marker's bytes are always empty:
    it marks by being there, and what is on disk is never opened. Not ``lock``: only look, for a
    dry run, which must not make the lock's file either (#3861)."""
    files: list[tuple[pathlib.Path, bytes, str]] = []
    with _loops_at_rest() if lock else contextlib.nullcontext():
        for path in backup_reads.loop_files(BackupError) if listed is None else listed:
            if stat.S_ISREG(backup_walk.kind(path, BackupError) or 0):
                data = path.read_bytes()
                if backup_walk.kind(install_marker.path(path.stem), BackupError) is not None:
                    files.append((install_marker.path(path.stem), b"", "file"))
                files.append((path, data, "file"))
    return files


@contextlib.contextmanager
def _loops_at_rest():
    """Hold the host's install lock for the block (``install_marker.held``), as a backup's
    refusal when it cannot: no loop is installed or removed while it is held."""
    try:
        with install_marker.held():
            yield
    except install_marker.Busy:
        raise BackupError("a loop is being installed or removed on this host right now; back "
                          "up again when that has finished") from None
    except install_marker.Unusable as exc:
        raise BackupError(f"cannot read the loop files: {exc}") from exc


def _listed_files(loops: list[dict], lock: bool = True, listed=None) -> tuple[
        list[tuple[pathlib.Path, pathlib.Path | None, str]], list[str]]:
    """The files ``create`` archives, as ``(target, source, kind)``, and what it leaves out
    (``skipped``: temp-shaped names, cache directories and symlinks; the manifest lists them):
    the loop files, the host's own files and directories (``backup_walk``), and each loop's
    state directory. The ledger is added later."""
    files: list[tuple[pathlib.Path, pathlib.Path | bytes | None, str]] = []
    files += _loop_files(lock, listed)
    for path in backup_walk.host_files(BackupError):
        files.append((path, path, "file"))
    skipped: list[str] = []
    dirs = [config.state_dir(loop) for loop in loops]
    prune = backup_walk.caches(dirs, BackupError)     # for every walk, the host's too (#4029)
    for root in [*map(config.host_path, backup_walk.HOST_DIRS), *dirs]:
        files += [(path, path, "file") for path in _regular_files(root, skipped, prune=prune)]
    return files, skipped


def _manifest(loops: list[dict], skipped: list[str], half_moved: dict | None) -> dict:
    """``create``'s manifest before any member is added; ``migrating`` is ``half_moved``."""
    return {"version": VERSION, "created": time.time(), "loops": [loop["id"] for loop in loops],
            "files": [], "skipped": skipped,
            "state_dirs": sorted({str(config.state_dir(loop)) for loop in loops}),
            "routes": {name: entry for name, entry in backup_reads.all_routes(BackupError).items()
                       if isinstance(entry, dict) and route_intent.owned(entry)},
            "cron": backup_reads.watchdog_job(BackupError),
            "tokens": {loop["id"]: token_paths(loop) for loop in loops}, "migrating": half_moved}


def _path_key(path: str | os.PathLike) -> str:
    """The one spelling ``create`` compares a listed path and a ``must_read`` path by (#2413):
    the real path of the parent directory plus the normalized last name, so ``/./``, repeated
    slashes, a leading ``//`` and a symlinked directory on the way all name the same entry. The
    last name itself is not followed: the entry may be gone, or a symlink, when this is asked.
    A restore archive's manifest may spell a target any way ``read_manifest`` accepts; the
    listing spells it as ``pathlib`` does."""
    head, name = os.path.split(os.path.normpath(os.fspath(path)))
    return os.path.join(os.path.realpath(head), name)


def _add_files(tar: tarfile.TarFile, files: list[tuple[pathlib.Path, pathlib.Path | None, str]],
               manifest: dict, must_read: frozenset[str]) -> None:
    """Add each listed ``(target, source, kind)`` to ``tar`` as ``files/<index>`` and record it
    in ``manifest["files"]``. A listed regular file gone by the read is named in ``skipped``
    instead (#1694), unless it is a ``must_read`` path (#2413; both compared by ``_path_key``);
    any other read error, and a vanished ledger snapshot, raises ``BackupError``."""
    must_read = frozenset(_path_key(path) for path in must_read)
    for index, (target, source, kind) in enumerate(files):
        member = f"files/{index}"
        if isinstance(source, bytes):    # read already, under the install lock (_loop_files)
            try:                         # the file's own header, as ``tar.add`` would write
                info = tar.gettarinfo(target, arcname=member)
                if not info.isreg():
                    raise OSError
            except OSError:              # gone since, or not a file (a marker of another kind)
                info = tarfile.TarInfo(member)
                info.mode, info.mtime = 0o600, int(time.time())
            info.size = len(source)
            tar.addfile(info, io.BytesIO(source))
            manifest["files"].append({"member": member, "path": str(target), "kind": kind})
            continue
        try:
            backup_walk.add(tar, source, member)
        except FileNotFoundError as exc:
            if kind == "file" and _path_key(target) not in must_read:
                # Removed or renamed away since the listing (a temp renamed into place,
                # an ``artifacts/<n>/`` file cleaned up): there is nothing left to archive,
                # so it is left out and named, not a failed backup (#1694).
                manifest["skipped"].append(str(target))
                continue
            raise BackupError(f"cannot read {source}: {exc}") from exc
        except OSError as exc:
            raise BackupError(f"cannot read {source}: {exc}") from exc
        manifest["files"].append({"member": member, "path": str(target), "kind": kind})


def create(out: pathlib.Path | None = None, keep: int = DEFAULT_KEEP,
           pruned: list[pathlib.Path] | None = None,
           using: contextlib.ExitStack | None = None, *, held: bool = False,
           half_moved: dict | None = None,
           must_read: frozenset[str] = frozenset()) -> pathlib.Path:
    """Write the archive and return its path. Refuses to overwrite a file.

    A default-named archive (no ``out``) is followed by ``prune(keep)``; what it deleted is
    appended to ``pruned`` when given. An ``out`` archive is never followed by a prune.

    The archive is locked from before its first byte (``_open_new``) until ``create`` returns, so
    no other run's ``prune`` can take it while it is written, chmodded or pruned around. With
    ``using`` (an ``ExitStack`` the caller owns) the lock is kept until the caller closes the
    stack, so a caller that goes on to read or print the archive has it for as long as it needs
    it; without, the lock ends when ``create`` returns.

    Refused while ``migrate``'s marker exists (#1054); no migrate or restore starts during the
    write (#2322, ``backup_pause.held_off``). Unless the caller holds it (``held``: ``migrate``'s
    own backup), which passes an interrupted run's marker as ``half_moved``: ``restore`` puts it back.

    A listed file that is gone by the time it is read is left out and named in ``skipped``
    (#1694), unless its path is in ``must_read``: then the backup fails with ``BackupError``.
    ``restore``'s undo snapshot passes every path it is about to write, so a file removed (and
    perhaps recreated) while the snapshot reads it is never overwritten without being in it. It
    takes those a backup leaves out too, or fails (``restore_checks``, #3535)."""
    check_keep(keep)
    from .backup_pause import held_off  # noqa: PLC0415 - imports backup
    with held_off(held):         # no migrate or restore starts until the archive is whole (#2322)
        chosen = bool(out)
        out = (pathlib.Path(out).expanduser() if chosen else default_out()).absolute()
        # One moment for what makes a loop an install: its config and marker (``_loop_files``)
        # and its routes, watchdog job and token paths (``_manifest``). With the lock let go in
        # between, a loop removed there was archived as a finished config without its routes,
        # which restores as a loop that loads and has no gates (#2938 review F13).
        from .backup_pause import copying  # noqa: PLC0415 - imports backup
        with contextlib.ExitStack() as pause:
            if not held:     # migrate's and restore's own backups: the marker pauses already
                pause.enter_context(copying())     # files and ledger of one moment (#1053)
            fd, out = _write(out, chosen, half_moved, must_read)
    with contextlib.ExitStack() as own:
        (own if using is None else using).callback(os.close, fd)
        if not chosen:
            removed = prune(keep, protect=out)
            if pruned is not None:
                pruned.extend(removed)
    return out


def _write(out: pathlib.Path, chosen: bool, half_moved: dict | None,
           must_read: frozenset[str]) -> tuple[int, pathlib.Path]:
    """``create``'s archive, written and chmodded under its lock; ``(fd, path)``, the lock
    still held on ``fd``. On failure the archive is removed and ``fd`` closed."""
    from . import restore_checks  # noqa: PLC0415 - imports the gates
    ledger = run_supervisor.production_ledger()     # examined before an archive exists
    has_ledger = stat.S_ISREG(backup_walk.kind(ledger, BackupError, follow=True) or 0)
    util.make_dirs(out.parent)
    fd, out = _open_new(out, chosen)
    try:
        # ``closefd=False``: the lock is on ``fd`` and must outlive the stream (see ``using``).
        with os.fdopen(fd, "wb", closefd=False) as stream, \
                tarfile.open(fileobj=stream, mode="w:gz") as tar, \
                tempfile.TemporaryDirectory() as scratch:
            if not chosen:
                tar.addfile(tarfile.TarInfo(DEFAULT_MARK))   # provenance: first member, see prune
            if has_ledger:
                snap = pathlib.Path(scratch) / "ledger"
                _snapshot_ledger(ledger, snap)
            # A run completed in the snapshot must have written its state before the listing,
            # including files created for the first time by that run.
            with _loops_at_rest():
                listed = backup_reads.loop_files(BackupError)
                loops = backup_reads.loops(listed)
                files, skipped = _listed_files(loops, listed=listed)
                files += [(path, path, "file")
                          for path in restore_checks.unlisted_state(must_read, files, loops)]
                # The archive now exists during the walk; never include it in itself.
                files = [entry for entry in files if _path_key(entry[0]) != _path_key(out)]
                manifest = _manifest(loops, skipped, half_moved)
            if has_ledger:
                files.append((ledger, snap, "ledger"))
            _add_files(tar, files, manifest, must_read)
            restore_checks.require_covered(must_read, manifest)
            raw = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size, info.mtime, info.mode = len(raw), int(time.time()), 0o600
            tar.addfile(info, io.BytesIO(raw))
        os.chmod(out, 0o600)           # still locked: no other run's prune can take it from here
        os.fsync(fd)                   # whole on disk before a restore overwrites what it holds
        util.sync_dir(out.parent)
    except BaseException:
        try:
            out.unlink(missing_ok=True)
        finally:
            os.close(fd)
        raise
    return fd, out


def read_manifest(archive: pathlib.Path) -> dict:
    try:
        with backup_limits.opened(archive) as tar:
            manifest = backup_limits.manifest(tar, archive)      # no larger than its limit
    except (OSError, EOFError, KeyError, ValueError, tarfile.TarError, zlib.error) as exc:
        raise BackupError(f"{archive} is not a diaktoros backup ({type(exc).__name__}: {exc})") from exc
    if not isinstance(manifest, dict) or manifest.get("version") != VERSION \
            or not isinstance(manifest.get("files"), list):
        raise BackupError(f"{archive}: unsupported backup manifest")
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) \
                or not isinstance(entry.get("member"), str) \
                or not pathlib.PurePath(entry["path"]).is_absolute() \
                or ".." in pathlib.PurePath(entry["path"]).parts:
            raise BackupError(f"{archive}: manifest names an unsafe path")
    return manifest


def verify(archive: pathlib.Path, staging: bool = False) -> tuple[int, list[str]]:
    """Read a backup back as a restore would, writing nothing outside a temp directory (#1078).

    Re-reads the manifest (``read_manifest``), asks what the archive would expand to and whether
    the disk has room for it (for a restore's staging too when ``staging``) before it expands
    anything (``backup_limits``, #3537), reads every member the manifest names to its
    end, reads the whole gzip stream to its end so the trailer is checked too
    (``backup_limits.stream``: a cut or damaged tail fails here even when every member reads)
    and opens each ledger snapshot with SQLite's integrity check. Returns ``(members read, problems)``; no problems means the
    archive is restorable as far as its bytes go. Whether it is *safe* to restore here is
    ``restore_checks.unsafe``'s question. ``restore`` asks both, dry run or not. A manifest
    that does not read raises ``BackupError``."""
    from . import restore_settle  # noqa: PLC0415 - backup is imported early, this rarely
    manifest = read_manifest(archive)
    problems: list[str] = []
    read = 0
    try:
        with backup_limits.opened(archive) as tar, tempfile.TemporaryDirectory() as scratch:
            names = backup_limits.names(tar)
            entries = backup_limits.members(names, manifest)     # what a restore puts back:
            backup_limits.room(names, entries, scratch, staging)    # only those were asked about,
            for index, entry in enumerate(entries):                 # so only those are expanded
                member = names.get(entry["member"])
                if member is None:
                    problems.append(f"{entry['path']}: member {entry['member']} is missing")
                    continue
                if not member.isfile():
                    problems.append(f"{entry['path']}: {entry['member']} is not a regular file")
                    continue
                copy = pathlib.Path(scratch) / str(index)
                with open(copy, "wb") as out:
                    shutil.copyfileobj(tar.extractfile(member), out)
                read += 1
                if copy.stat().st_size != member.size:
                    problems.append(f"{entry['path']}: {entry['member']} is truncated")
                elif entry.get("kind") == "ledger":
                    why = restore_settle.ledger_problem(copy)
                    if why:
                        problems.append(f"{entry['path']}: {why}")
                copy.unlink()        # one member's room at a time: every restore needs it (#3534)
        backup_limits.stream(archive)
    except (OSError, EOFError, tarfile.TarError, zlib.error) as exc:
        problems.append(f"the archive cannot be read to its end ({type(exc).__name__}: {exc})")
    except BackupError as exc:              # over a limit: named, with the size found
        problems.append(str(exc))
    return read, problems


def existing(manifest: dict) -> list[str]:
    """What a restore would overwrite: files, route entries and the watchdog job."""
    found = [e["path"] for e in manifest["files"]
             if backup_walk.kind(pathlib.Path(e["path"]), BackupError) is not None]
    live = backup_reads.all_routes(BackupError)
    found += [f"route {name}" for name in manifest.get("routes") or {} if name in live]
    if manifest.get("cron") and backup_reads.watchdog_job(BackupError):
        found.append("the watchdog cron job")
    return found


def missing_tokens(manifest: dict) -> list[str]:
    """Each credential file (a PAT file or an App private key) the manifest names that is
    missing or not private on this host, as ``<loop>: credential file for <login> (<path>):
    <problem>``. Only metadata is inspected. ``restore`` calls this before it writes, but the
    result is notices to print with the final report, not a reason to refuse or to skip the
    write."""
    out = []
    for loop_id, tokens in sorted((manifest.get("tokens") or {}).items()):
        for login, path in sorted(tokens.items()):
            if token_store.kept(path):
                problem = credentials.kept_problem(login)
                if problem:
                    out.append(f"{loop_id}: {problem}")
                continue
            problem = credentials.token_file_problem(path)
            if problem:
                out.append(f"{loop_id}: credential file for {login} ({path}): {problem}")
    return out


def _stage(data, target: pathlib.Path) -> pathlib.Path:
    """Stream one archive member to a private temp file beside ``target`` and return its path.
    The file is new, 0600 and of an unpredictable name (``mkstemp``): nothing that was there, a
    planted symlink included, is written through or reused (#3536). Nothing live is touched: ``put_files`` swaps the staged
    files in only once every member has been read and written."""
    util.make_dirs(target.parent)
    fd, name = tempfile.mkstemp(prefix=util.prefix_beside(target, "restore"), dir=target.parent)
    tmp = pathlib.Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)          # ``mkstemp`` leaves it to the umask
            while chunk := data.read(1 << 20):
                stream.write(chunk)
            stream.flush()
            os.fsync(fd)                  # in place for good before the ledger commits
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp


def put_files(archive: pathlib.Path, manifest: dict, settled: list[dict] | None = None,
              found: dict | None = None) -> int:
    """``_put_files`` with the host's install lock held (#2923): the loop files a restore puts
    back are the ones ``init`` and ``uninstall`` write, and a config and its marker go back
    together. While a loop is being installed or removed nothing is written, and the restore
    is refused (``NothingWritten``)."""
    try:
        with install_marker.held(make_dir=True):
            return _put_files(archive, manifest, [] if settled is None else settled, found)
    except install_marker.Busy:
        raise NothingWritten("a loop is being installed or removed on this host right now; "
                             "restore again when that has finished") from None
    except install_marker.Unusable as exc:
        raise NothingWritten(str(exc)) from None


def _put_files(archive: pathlib.Path, manifest: dict, settled: list[dict],
               found: dict | None) -> int:
    """Put the archive's files back, all or none (#1049).

    Every member is first streamed to a temp file beside its target (``_stage``), so a member that
    cannot be read or a full disk fails before anything live is touched; such a failure is raised
    as ``NothingWritten`` (a ``KeyboardInterrupt`` is not wrapped). Only then are the staged files
    swapped in (``restore_undo.swap_in``), each displaced file renamed aside and journalled; if a
    swap fails, the journal is rolled back and the live files are what they were. A rollback that
    itself fails is named in the ``BackupError``, with where each original was left. Directories
    made for new targets stay; every absolute state directory the manifest declares is made last.
    The ledger's rows go into the live file after the swaps (``restore_undo.put_rows``), and then
    nothing is rolled back. The runs marked uncertain in it are appended to ``settled``. A target
    that is not as ``found`` (before the undo backup) is not overwritten (#3535)."""
    from . import migrate, restore_checks, restore_undo  # noqa: PLC0415 - as above
    staged: list[tuple[pathlib.Path, pathlib.Path]] = []
    ledgers: list[tuple[pathlib.Path, pathlib.Path]] = []
    undo: list[tuple[pathlib.Path, pathlib.Path | None]] = []
    committed: list[bool] = []
    try:
        with nothing_written(), backup_limits.opened(archive) as tar:   # no live file swapped yet
            names = backup_limits.names(tar)
            backup_limits.room(names, backup_limits.members(names, manifest), None, True)
            for entry in manifest["files"]:
                member = names[entry["member"]]
                if not member.isfile():
                    raise BackupError(f"{archive}: {entry['member']} is not a regular file")
                target = pathlib.Path(entry["path"])
                (ledgers if entry.get("kind") == "ledger" else staged).append(
                    (_stage(tar.extractfile(member), target), target))
            if len(ledgers) > 1:
                raise BackupError(f"{archive}: lists more than one run ledger")
            for _, target in staged + ledgers:        # and again as each is swapped
                restore_checks.require_same(target, target, found)
            for tmp, target in ledgers:
                settled += restore_undo.make_ready(tmp, target)
                if not os.path.lexists(target):       # an empty one goes in like any other file
                    staged.append((_stage(io.BytesIO(), target), target))
                    found = {**(found or {}), target: restore_checks.as_found(staged[-1][0])}
                    found.pop(pathlib.Path(f"{target}-wal"), None)
            restore_undo.require_links(staged)
            made = {tmp: restore_checks.as_found(tmp) for tmp, _ in staged}
        try:
            with nothing_written():
                migrate.restoring()
            restore_undo.swap_in(staged, undo, found)
            restore_undo.require_untouched(undo, found)
            for tmp, target in ledgers:
                restore_undo.put_rows(tmp, target, undo, found, committed)
            committed.append(True)
        except BaseException as exc:
            left = [] if committed else restore_undo.roll_back(undo, staged, made)
            if left:
                raise BackupError(f"restore failed ({exc}) and could not be undone for: "
                                  + "; ".join(left)) from exc
            if not committed:
                migrate.put_back()
            raise
    finally:
        for _, aside in undo if committed else ():
            if aside is not None:
                aside.unlink(missing_ok=True)
        for tmp, _ in staged + ledgers:
            for suffix in ("", "-wal", "-shm", "-journal"):      # what a failed copy left, too
                pathlib.Path(f"{tmp}{suffix}").unlink(missing_ok=True)
    for directory in manifest.get("state_dirs") or []:
        if pathlib.PurePath(directory).is_absolute():
            pathlib.Path(directory).mkdir(parents=True, exist_ok=True)
    return len(manifest["files"])
