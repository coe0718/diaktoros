"""Whether a ``hermes dk restore`` archive is safe to restore on this install (#496, #587, #783,
#917, #920): ``unsafe`` and the route and state-directory checks it is built from, and
``refusal``, what the install itself says against a restore now.

An archive is input from outside. ``backup`` reads and writes it; this module only judges what
it would write, and never writes anything. Split out of ``backup`` (#1049's PR took that file
over the size ratchet).
"""
from __future__ import annotations

import os
import pathlib
import shlex
import stat
import tarfile

from .. import config, route_intent, routes, run_supervisor
from ..gate import shims as gate_shims


def outside_state_dirs(manifest: dict) -> list[str]:
    """The archive's declared loop state directories that lie outside the Hermes home and the
    loop files' directory (a loop's ``state_dir`` is configurable)."""
    roots = [pathlib.Path(os.path.realpath(r)) for r in (config.home(), config.config_dir())]
    out = []
    for raw in manifest.get("state_dirs") or []:
        path = pathlib.Path(os.path.abspath(str(raw)))
        if not any(path == root or root in path.parents for root in roots):
            out.append(str(path))
    return sorted(set(out))


def archived_loops(archive: pathlib.Path, manifest: dict, problems: list[str]) -> list[dict]:
    """The loop configs that will be in place once this archive is restored: the archive's own
    loop files, plus every live loop it does not replace. An archived loop file that does not
    load is left out, so the routes it would have claimed are judged as unclaimed (stricter) —
    and it still replaces the live loop file of that name, so that loop's claims do not count
    either (review on #917: a broken archived file borrowed the live loop's routes). It is named
    in ``problems``: the restore would stop over it half way (#3884)."""
    from . import backup, backup_limits
    loops: dict = {}
    replaced: set[str] = set()
    place = backup_limits.loop_files()
    writes = {backup._path_key(entry["path"]) for entry in manifest["files"]}
    new, old = (config.home() / name for name in config.HOST_FILES["runtime"])
    isolated = (backup._path_key(new) in writes          # as ``host_path`` will choose (#3890)
                or backup._path_key(old) in writes and not os.path.lexists(new))
    with backup_limits.opened(archive) as tar:
        names = backup_limits.names(tar)
        for entry in manifest["files"]:
            target = pathlib.Path(entry["path"])
            if not backup_limits.loop_file(entry["path"], place):
                continue
            replaced.add(target.stem)        # a live loop's id is its file's stem
            try:
                member = backup_limits.regular(names, entry["member"], "it",
                                               backup_limits.LOOP_FILE_MAX)
                loop = config.load_file(target, tar.extractfile(member).read(), isolated=isolated)
            except (KeyError, OSError, AttributeError, tarfile.TarError, config.ConfigError,
                    backup.BackupError) as exc:
                problems.append(f"{target}: the archive's loop file does not load ({exc})")
                continue
            if loop["id"] == config.config_file_id(target.name):
                loops[loop["id"]] = loop
            else:
                problems.append(f"{target}: the archive's loop file has the id {loop['id']!r}, and "
                                "does not load as that from a file of this name")
    live, _ = config.readable_loops()
    return list(loops.values()) + [loop for loop in live if loop["id"] not in replaced]


def secret_problems(entry: dict, live, claims: list) -> list[str]:
    """An archived HMAC secret that is not the one this install holds for the route (#920).

    The live route's secret is the reference; with no live route, the claiming loops' intent
    record (``route_intent.load``) is. A restore onto a machine with neither has nothing to
    compare against, so the archive's secret is taken as given there. Returns [] when it matches
    or there is no reference.
    """
    known = []
    if isinstance(live, dict) and live.get("secret"):
        known.append(live["secret"])
    else:
        for loop, role in claims:
            name = route_intent.routes_of(loop).get(role) if loop else None
            try:
                recorded = (route_intent.load(loop) or {}).get(name) if loop else None
            except route_intent.IntentError:
                continue
            if isinstance(recorded, dict) and recorded.get("secret"):
                known.append(recorded["secret"])
    if known and entry.get("secret") not in known:
        return ["secret differs from the one this install holds for the route"]
    return []


def route_problems(entry: dict, live, claims: list) -> list[str]:
    """``secret_problems`` plus ``field_problems``: everything wrong with an archived route."""
    return secret_problems(entry, live, claims) + field_problems(entry, live, claims)


def field_problems(entry: dict, live, claims: list) -> list[str]:
    """The fields of an archived route entry that are not what this plugin writes (#783).

    Naming one of the plugin's scripts is not enough to be trusted: ``prompt`` is the observer's
    message, ``deliver``/``deliver_extra`` its destination, and ``profile``, ``host`` and
    ``events`` decide who is woken. ``claims`` is ``[(loop, role)]``, the restored loops that own
    the route's name; the entry must honour one of them (``gate_shims.contract_drift`` plus the
    seat's profile and delivery). A route no loop claims is held to what needs no config: its
    script's prompt, no delivery-only mode, not switched off, no extra destination — and its
    ``profile``, ``host`` and ``events`` must be the live route's of that name (a restore onto the
    install it came from), since no config says what they should be (review on #917). An
    unclaimed route with no live route to match, and an unclaimed observer route (its destination
    cannot be checked), are refused. A seat's
    ``deliver``/``deliver_extra`` may also equal the live route's own (a restore onto the install
    the backup came from keeps an operator's choice). Returns [] when the entry is fine.
    """
    live = live if isinstance(live, dict) else {}
    script = entry.get("script")
    if not claims:
        if script == route_intent.GATE_SCRIPT["observer"]:
            return ["no restored loop owns this observer route, so its destination cannot be checked"]
        if not live:
            return ["no restored loop owns this route and none is live under its name, so its "
                    "profile, host and events cannot be checked"]
        differ = [key for key in ("profile", "host", "events") if key == "profile"
                  and routes.route_profile(entry) != routes.route_profile(live)
                  or key != "profile" and entry.get(key) != live.get(key)]
        if differ:
            return [f"no restored loop owns this route, and its {', '.join(differ)} differ from "
                    "the live route's"]
        claims = [({}, role) for role in route_intent.GATE_SCRIPT
                  if script == route_intent.GATE_SCRIPT[role]
                  or script in config.LEGACY_GATE_SCRIPTS.get(role, ())]
    best: list[str] | None = None
    for loop, role in claims:
        if script != route_intent.GATE_SCRIPT[role] \
                and script not in config.LEGACY_GATE_SCRIPTS.get(role, ()):
            wrong = ["script"]
        elif loop:
            wrong = gate_shims.contract_drift(loop, role, entry)
            profile = config.seat_profile(loop, role)
            if profile and routes.route_profile(entry) != profile:
                wrong.append("profile")
        else:
            wrong = [key for key, bad in (
                ("prompt", entry.get("prompt") != route_intent.ROUTE_PROMPT[role]),
                ("deliver_only", bool(entry.get("deliver_only"))),
                ("enabled", entry.get("enabled", True) is False)) if bad]
        if role not in ("observer", "observer_urgent"):
            adjudicator = (loop.get("adjudicator") or {}) if loop else {}
            written = (adjudicator.get("deliver", "telegram") if role == "adjudicator"
                       else "discord")
            # "discord" is what every seat route is written with (and what older adjudicator
            # routes carry); "telegram" is the adjudicator's config default.
            allowed = {"discord", written, live.get("deliver")} | (
                set() if loop else {"telegram"})
            if entry.get("deliver") not in allowed:
                wrong.append("deliver")
            if entry.get("deliver_extra") and entry["deliver_extra"] != live.get("deliver_extra"):
                wrong.append("deliver_extra")
        if not wrong:
            return []                    # one claim it honours is enough
        best = sorted(set(wrong)) if best is None else best
    return [f"{', '.join(best or [])} not what this plugin writes for this route"]


def _gone(link) -> bool:
    """Whether what symlink ``link`` points to is not there. Only that: a target that is there
    and cannot be reached (no permission, a loop of links, an I/O error) is not gone, and the
    strict reads that follow say what is wrong with it."""
    try:
        os.stat(link)
    except FileNotFoundError:
        return True
    except OSError:
        pass
    return False


def _misplaced(target: pathlib.Path, linked: bool, folder: bool = False) -> tuple[str, bool]:
    """Why ``target`` (a directory when ``folder``) is not written, and whether that is a way
    out for a symlink that points to nothing. ``target`` comes from the
    archive, which is not trusted, so what it says to do is decided by this install alone: a way
    out is offered only for the one case it fits, a directory of the plugin's that was moved and
    linked back (#3961), its target there or not (#4009). The way out is always to move the
    outermost link aside, which clears the whole path, a dead link further down included."""
    plain = (f"{target}: outside this plugin's places (the Hermes home, the loop files' "
             "directory and the archive's state directories) or behind a symlink")
    links = [step for step in [*reversed(target.parents), target] if os.path.islink(step)]
    if not linked or not links:
        return plain, False
    link = links[0]
    home = pathlib.Path(os.path.abspath(config.home()))
    ours = home in link.parents or link in {pathlib.Path(os.path.abspath(config.state_dir(loop)))
                                            for loop in config.readable_loops()[0]}
    # The first link on the path that stands for a directory and points to nothing.
    dead = next((step for step in links if (folder or step != target) and _gone(step)), None)
    if not ours or not (dead or os.path.isdir(link)):   # one to a single file is no directory
        return f"{plain} ({link} is a symlink)", False
    gone = "which is not there (is its disk mounted?)"
    where = f"{os.readlink(link)}, {gone}" if dead == link else os.path.realpath(link)
    if dead not in (None, link):
        where += f"; below it {dead} is a symlink to {os.readlink(dead)}, {gone}"
    return (f"{link} is a symlink (to {where}): a restore never writes to a "
            f"path behind a symlink, so nothing under it can be put back. Move the link aside "
            f"(`mv {shlex.quote(str(link))} {shlex.quote(f'{link}.link')}`) and restore again: "
            "the files this archive holds for that directory are written to an ordinary "
            "directory at that path, and anything else in the directory stays where the link "
            "pointed. To keep them where the link pointed, move that directory "
            "there afterwards and link it back"), dead is not None


def gone_links(manifest: dict) -> list[str]:
    """What to say, once for each link, when a symlink on the way to a file or a state directory
    of the archive points to nothing (#4009, #4033): that is what a directory moved to another
    disk looks like once the disk has failed, which is when a restore is wanted. Asked before
    anything else is read or made, since every other look at such a path fails on the link.
    ``_misplaced`` decides what is gone and whose the link is, and says so itself: the words
    of its message are not searched, since a path is part of them."""
    from . import migrate
    asked: dict = {}
    paths = [(pathlib.Path(entry["path"]), False) for entry in manifest["files"]]
    paths += [(pathlib.Path(os.path.abspath(raw)), True) for raw in manifest.get("state_dirs") or []
              if isinstance(raw, str) and pathlib.PurePath(raw).is_absolute()]    # else: refused later
    # The folder a restore makes before anything else, for its marker (``migrate.hold``).
    paths.append((pathlib.Path(os.path.abspath(migrate.marker_path().parent)), True))
    for target, folder in paths:
        # Files of one directory share their answer: a file's own name, if it is a link, is
        # no directory's, and adds nothing here.
        key = (target, folder) if folder else target.parent
        if key not in asked:
            asked[key] = _misplaced(target, True, folder)
    return list(dict.fromkeys(note for note, dead in asked.values() if dead))


def live_readable(manifest: dict) -> None:
    """Raise ``BackupError`` when the live route registry or the scheduler's job store cannot be
    read, saying what to do about it (#3994): a damaged one is a reason to restore. The job
    store is read when the archive has a watchdog job to compare, and by the undo backup, which
    a restore takes when it overwrites anything (#4032): asked here, the dry run and the restore
    refuse alike."""
    from . import backup, backup_reads

    def read(what, cost):
        try:
            what(backup.BackupError)
        except backup.BackupError as exc:
            raise backup.BackupError(
                f"{exc}. Repair that file, or move it aside and restore again; moving {cost} "
                "with it (the archive does not hold those), so put them back afterwards") from exc
    read(backup_reads.all_routes, "the registry takes every route that is not this plugin's")
    if manifest.get("cron") or backup.existing(manifest):
        read(backup_reads.watchdog_job, "the job store takes every other scheduled job")


def unsafe(manifest: dict, *, allowed_state_dirs=(), archive=None) -> list[str]:
    """Why this archive must not be restored here, or [] (#496 hardening).

    An archive is input from outside: a tampered one must not write outside what this plugin
    owns, install a route that runs anything but this plugin's gates, or replace a route that is
    someone else's. Every file must land inside the Hermes home or the loop files' directory,
    with no symlink in its path; every route must be one of this plugin's gates *and* carry the fields this
    plugin writes for it (prompt, events, profile, host, delivery: ``route_problems``, which also refuses a secret differing from this install's, #920); a live route of
    the same name that is not this plugin's is never overwritten, even with --force.

    A loop's ``state_dir`` may lie elsewhere. The archive declares it, and the archive is not
    trusted (#587): such a directory is written only when the operator named that exact directory
    (``--allow-state-dir DIR``, after the dry run listed it). Naming a parent does not cover it,
    and a named directory the archive does not declare allows nothing.
    """
    roots = [pathlib.Path(os.path.realpath(r)) for r in (config.home(), config.config_dir())]
    outside = [pathlib.Path(d) for d in outside_state_dirs(manifest)]
    named = {pathlib.Path(os.path.abspath(os.path.expanduser(str(d)))) for d in allowed_state_dirs}
    problems = []
    asked = set()

    def judge(target, parent, linked, what):
        inside = any(parent == root or root in parent.parents for root in roots)
        home_dir = next((d for d in outside if parent == d or d in parent.parents), None)
        if linked or not (inside or home_dir):
            note = _misplaced(target, linked)[0]
            problems.extend([] if note in problems else [note])    # one per link, not per file
        elif not inside and home_dir not in named and home_dir not in asked:
            asked.add(home_dir)  # one notice per state directory, not one per path in it
            problems.append(f"{target}: {what} in a loop state directory outside the Hermes home, "
                            f"named by the archive — check it, then re-run with "
                            f"--allow-state-dir {shlex.quote(str(home_dir))} to write it")

    for entry in manifest["files"]:
        target = pathlib.Path(entry["path"])
        parent = pathlib.Path(os.path.realpath(target.parent))
        linked = os.path.islink(target) or parent != pathlib.Path(os.path.abspath(target.parent))
        judge(target, parent, linked, "a file")
    # backup.put_files() also creates every absolute state directory, with or without member files
    # (#768): the directory itself gets the same rules.
    for raw in manifest.get("state_dirs") or []:
        if not pathlib.PurePath(raw).is_absolute():
            continue
        target = pathlib.Path(os.path.abspath(str(raw)))
        real = pathlib.Path(os.path.realpath(target))
        judge(target, real, real != target, "a directory")
    live = routes.all_routes()
    loops = (archived_loops(pathlib.Path(archive), manifest, problems) if archive
             else config.readable_loops()[0])
    claims: dict = {}
    for loop in loops:
        for role, route_name in route_intent.routes_of(loop).items():
            claims.setdefault(route_name, []).append((loop, role))
    for name, entry in (manifest.get("routes") or {}).items():
        if not isinstance(entry, dict) or not route_intent.owned(entry):
            problems.append(f"route {name}: not one of this plugin's gates")
        elif name in live and isinstance(live[name], dict) and not route_intent.owned(live[name]):
            problems.append(f"route {name}: a live route of that name belongs to something else")
        else:
            problems += [f"route {name}: {why}"
                         for why in route_problems(entry, live.get(name), claims.get(name, []))]
    return problems + _job_problems(manifest.get("cron"))


def _job_problems(job) -> list[str]:
    """Why an archive's watchdog job is not one a backup writes (#4135), or []. Its destination
    cannot be checked against anything here: ``watchdog_line`` says where it sends."""
    from ..cli.common import SHARED_JOB_NAMES  # noqa: PLC0415 - heavy module
    if not job or isinstance(job, dict) and all(      # printable: the line shows all of it
            isinstance(job.get(key), str) and job[key].strip() and job[key].isprintable()
            and not job[key].startswith("-") for key in ("name", "schedule", "deliver")) \
            and job["name"] in SHARED_JOB_NAMES:
        return []
    return ["the watchdog job: not one this plugin writes (its name, a schedule and where it sends)"]


def watchdog_line(manifest: dict) -> list[str]:
    """What a dry run says of the archive's watchdog job (#4135), once ``unsafe`` passed it."""
    from . import backup, backup_reads
    job = manifest.get("cron")
    if not job:
        return []
    if backup_reads.watchdog_job(backup.BackupError):
        return ["restore: keeps the watchdog job this host has"]
    return [f"restore: creates the watchdog job {job['name']!r} ({job['schedule']}), which sends its "
            f"messages to {job['deliver']}: the archive says so, so check it"]


def unlisted_state(writes, listed, loops: list[dict]) -> list[pathlib.Path]:
    """The plugin's own state among ``writes`` (the paths a restore overwrites) that a backup of
    this install leaves out, so the undo backup takes it too (#3535): the kept state of a loop no
    config names any more (``uninstall`` keeps it), and an empty lock file where the plugin keeps
    its locks. ``listed`` is what the backup takes already. Only under the plugin's state root, the
    gate-failure ledger and the state directories of ``loops`` (the live ones): a path is not the
    plugin's because an archive names it."""
    from . import backup, backup_walk
    keys = frozenset(backup._path_key(path) for path in writes)
    wanted = {pathlib.Path(key) for key in keys - {backup._path_key(entry[0]) for entry in listed}
              if backup_walk.kind(pathlib.Path(key), backup.BackupError) is not None}
    if not wanted:
        return []
    root = pathlib.Path(backup._path_key(config.host_path("state_root")))
    # Each directory in the state root is one loop's (``config.default_state_dir``); a file that is
    # directly in the root is no loop's, so it stays uncovered and refuses the restore.
    places = {root / path.relative_to(root).parts[0] for path in wanted
              if root in path.parent.parents}
    places |= {pathlib.Path(backup._path_key(place)) for place in
               [*map(config.host_path, backup_walk.HOST_DIRS),
                *(config.state_dir(loop) for loop in loops)]}
    # The loops' caches are left out, as in any backup (#3612), but not one that holds a file
    # this restore overwrites: a restore writes whatever its archive holds, caches included.
    prune = backup_walk.caches(places, backup.BackupError, wanted)
    return sorted({path for place in places
                   for path in backup._regular_files(place, keep=keys, prune=prune)
                   if path in wanted})


def require_covered(writes, manifest: dict) -> None:
    """Raise ``BackupError`` when something exists now among ``writes`` (the paths a restore
    overwrites) that the undo backup described by ``manifest`` does not hold, so restoring that
    backup could not bring it back (#3535)."""
    from . import backup, backup_walk
    held = {backup._path_key(entry["path"]) for entry in manifest["files"]}
    left = sorted(path for path in writes if backup._path_key(path) not in held
                  and backup_walk.kind(pathlib.Path(path), backup.BackupError) is not None)
    if left:
        raise backup.BackupError(
            f"it would not hold {len(left)} file(s) the restore overwrites, which are not this "
            "plugin's to back up; move them aside: " + ", ".join(left[:5])
            + (" ..." if len(left) > 5 else ""))


def preview_backup() -> tuple[list, list[dict]]:
    """What a backup made now would list, and the loops, for a dry run that says one comes first
    (#4054): raises what that backup would be refused for, and writes nothing. Each listed file,
    the ledger and the place for the archive are tried too (#4132)."""
    from . import backup, backup_reads, backup_walk
    files = backup_reads.loop_files(backup.BackupError)
    loops = backup_reads.loops(files)
    listed, skipped = backup._listed_files(loops, lock=False, listed=files)
    backup._manifest(loops, skipped, None)               # the route registry and the job store
    _try_each(entry[1] for entry in listed if not isinstance(entry[1], bytes))
    ledger = run_supervisor.production_ledger()
    if stat.S_ISREG(backup_walk.kind(ledger, backup.BackupError, follow=True) or 0):   # as there
        try:                       # its first bytes: SQLite would make files beside it
            with open(ledger, "rb") as handle:
                if handle.read(16) not in (b"", b"SQLite format 3\0"):
                    raise OSError("it is not SQLite")
        except OSError as exc:
            raise backup.BackupError(f"cannot read the run ledger {ledger}: {exc}") from exc
    place = backup.backups_dir()
    place = next(folder for folder in (place, *place.parents)
                 if backup_walk.kind(folder, backup.BackupError, follow=True) is not None)
    if not os.access(place, os.W_OK | os.X_OK):
        raise backup.BackupError(f"cannot write in {place}")
    return listed, loops


def _try_each(sources) -> None:
    """Open and close each file, as the backup would to read it; raises what it would."""
    from . import backup, backup_walk
    for source in sources:
        try:
            os.close(backup_walk._open(source))
        except FileNotFoundError:
            pass                                         # cleaned up since: left out, as there
        except OSError as exc:
            raise backup.BackupError(f"cannot read {source}: {exc}") from exc


def preview_covered(manifest: dict) -> None:
    """``require_covered`` for a dry run (#3835): raise ``BackupError`` when the undo backup of a
    restore of ``manifest`` made now would refuse it. Lists what that backup would hold and writes
    nothing."""
    writes = [entry["path"] for entry in manifest["files"]]
    listed, loops = preview_backup()
    more = unlisted_state(writes, listed, loops)
    _try_each(more)
    held = [entry[0] for entry in listed] + more
    require_covered(writes, {"files": [{"path": path} for path in
                                       [*held, run_supervisor.production_ledger()]]})


def one_each(manifest: dict) -> list[dict]:
    """The entries of ``manifest`` a restore puts back, one for each file. A backup lists a file
    once for every loop whose ``state_dir`` holds it, and the ledger with its sidecars again where
    one holds that. The last entry of a file is the one that counts, as when each was put back in
    turn, and a ledger's snapshot has what its sidecars held. The files of the pause this
    restore holds are not among them: a new lock file would let a second restore in, and the marker
    of the pause a backup was taken under would outlast this one (#3834). A migration that was
    unfinished then is in ``migrating``."""
    from . import backup, migrate
    last = {backup._path_key(entry["path"]): entry for entry in manifest["files"]}
    for key in [key for key, entry in last.items() if entry.get("kind") == "ledger"]:
        for suffix in ("-wal", "-shm", "-journal"):
            last.pop(key + suffix, None)
    for path in (migrate.marker_path(), migrate.lock_path(), migrate._kept_path()):
        last.pop(backup._path_key(path), None)
    return list(last.values())


def as_found(path, *, wal: bool = False) -> tuple | None:
    """What is at ``path`` now, as an identity that a write or a replacement changes and a rename
    does not; ``None`` when nothing is there, or a ledger's ``wal`` that is empty: reading the
    ledger makes one."""
    try:
        at = os.lstat(path)
    except FileNotFoundError:
        return None
    if wal and not at.st_size:
        return None
    return at.st_dev, at.st_ino, at.st_size, at.st_size and at.st_mtime_ns


def found_now(manifest: dict) -> dict:
    """``as_found`` for each target of ``manifest``, and for a ledger's ``-wal``: a commit goes
    there first and leaves the ledger file as it was."""
    wals = [f["path"] + "-wal" for f in manifest["files"] if f.get("kind") == "ledger"]
    return {**{pathlib.Path(wal): as_found(wal, wal=True) for wal in wals},
            **{pathlib.Path(f["path"]): as_found(f["path"]) for f in manifest["files"]}}


def written_meanwhile(path: pathlib.Path) -> Exception:
    """The ``BackupError`` for a target a program outside the pause wrote since the undo backup:
    what it wrote is not in that backup, so it is not overwritten (#3535)."""
    from . import backup
    return backup.BackupError(f"{path} was written while the restore ran, after the backup of the "
                              "live install; run restore again")


def require_same(path: pathlib.Path, at: pathlib.Path, found: dict | None, *,
                 wal: bool = False) -> None:
    """Raise ``written_meanwhile`` unless what is ``at`` (``path``, or where it was set aside) is
    what was at ``path`` before the undo backup (``found``: each target's ``as_found`` then).
    ``wal``: it is a ledger's."""
    if found is not None and as_found(at, wal=wal) != found[path]:
        raise written_meanwhile(path)


def refusal(manifest: dict, *, force: bool) -> str:
    """Why ``restore`` must not write now, or "": a run in flight or uncertain (a ledger that
    cannot be read counts), or existing state it would overwrite without ``--force``. Asked under
    migrate's marker; a refusal writes nothing, so the restore keeps the pause of an interrupted
    migration it picked up (#2594)."""
    from . import backup, migrate, restore_settle
    try:
        busy = migrate.runs_in_flight()
    except migrate.RunsUnknown as exc:
        return str(exc)
    if busy:
        return (f"{busy} run(s) are in flight or uncertain; wait for them (or reconcile them), "
                "then run restore again" + restore_settle.to_reconcile())
    clash = backup.existing(manifest)
    if clash and not force:
        return ("existing state would be overwritten (use --force):\n  " + "\n  ".join(clash[:20])
                + (f"\n  … {len(clash) - 20} more" if len(clash) > 20 else ""))
    return ""
