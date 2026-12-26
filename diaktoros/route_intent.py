"""The plugin's own record of the routes it installed, and self-heal against it (issue #1).

The gateway's ``webhook_subscriptions.json`` is shared with Hermes's CLI and dashboard. Current
Hermes and the plugin hold one lock for a write (``routes.CORE_LOCK``); an older Hermes or a hand
edit holds none, and can erase or rewrite this loop's routes — and a route whose secret changed is
one GitHub's hook can no longer authenticate against. So the plugin keeps a private copy of what it
wrote and puts it back.

* **Intent record** — ``<state_dir>/route-intent.json``, mode 0600, written atomically. Every
  plugin command that installs, rebinds or removes a route updates it as the last step of that
  command's transaction, so the record is always what the operator last asked the plugin for.
  It holds each route's full entry, secret included: it is the source of truth for what the
  loop expects, and the only place the original secret survives an erasure.
* **Self-heal** — every armed watchdog sweep (and ``doctor --repair``) compares the live
  registry with the record for this loop's own route names. A missing route, or one whose
  ``WATCHED`` fields differ (the observer route also watches its ``deliver``/``deliver_extra``
  destination), is restored under the registry lock with the *same* secret, and the
  operator is told what was restored. A name another writer now uses for a non-review-loop
  script is reported, never overwritten; names not in this loop's config are never read.
* **Adoption** — a loop installed before this record existed has none. A live route that
  provably is this loop's (its role's exact gate script and prompt, and a secret) is adopted
  into the record by the watchdog, so existing installs are protected without a reinstall.

A malformed registry is never "restored" over: the registry write fails closed, the heal alerts.
A malformed record is not trusted either: nothing is healed and the operator is told.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pathlib

from . import config, prompts, route_rebind, routes
from .util import atomic_write, register_lock

INTENT_FILE = "route-intent.json"
LOCK = register_lock(INTENT_FILE + ".lock")      # its flock file, beside it
VERSION = 1

# The fields that decide whether a route still wakes the right seat and still authenticates.
# ``enabled``: the plugin never writes the key, and an explicit ``false`` makes the gateway answer
# 403 to every event — a switched-off seat, so heal drops it like any other drifted field.
WATCHED = ("secret", "script", "prompt", "events", "profile", "deliver_only", "host", "enabled")
# The observer route also carries where its notices go: the feed refuses a route whose
# destination is not the one the loop authorized (``observer.route_contract``), so a changed
# ``deliver``/``deliver_extra`` is a dead feed, and restoring the recorded one is the repair.
OBSERVER_WATCHED = WATCHED + ("deliver", "deliver_extra")


def watched(role: str) -> tuple[str, ...]:
    return OBSERVER_WATCHED if role in ("observer", "observer_urgent") else WATCHED

GATE_SCRIPT = {"reviewer": "gate_reviewer.py", "fixer": "gate_fixer.py",
               "adjudicator": "gate_adjudicator.py", "triage": "gate_triage.py",
               "observer": "observe.py", "observer_urgent": "observe.py", "app": "gate_app.py"}
ROUTE_PROMPT = {"reviewer": prompts.REVIEWER, "fixer": prompts.FIXER,
                "adjudicator": prompts.ADJUDICATOR, "triage": prompts.TRIAGE,
                "observer": prompts.OBSERVER, "observer_urgent": prompts.OBSERVER,
                "app": prompts.APP_EVENTS}
PLUGIN_SCRIPTS = frozenset(GATE_SCRIPT.values()).union(*config.LEGACY_GATE_SCRIPTS.values())


class IntentError(ValueError):
    """The intent record exists but cannot be trusted."""


def routes_of(loop: dict) -> dict:
    """role → route name, from the loop's own config (the one spelling ``cli`` uses too)."""
    names: dict = {}
    for role in ("reviewer", "fixer"):
        name = str(((loop.get("seats") or {}).get(role) or {}).get("route") or "")
        if name:
            names[role] = name
    adjudicator = str((loop.get("adjudicator") or {}).get("route") or "")
    if adjudicator:
        names["adjudicator"] = adjudicator
    triage = str((loop.get("triage") or {}).get("route") or "")
    if triage:
        names["triage"] = triage
    observer_route = str((loop.get("observer") or {}).get("route") or "")
    if observer_route:
        names["observer"] = observer_route
    urgent_route = str((loop.get("observer") or {}).get("urgent_route") or "")
    if observer_route and urgent_route:
        names["observer_urgent"] = urgent_route
    app = config.app_route(loop)
    if app:
        names["app"] = app          # #1239: shared by every loop this App delivers for
    return names


def path(loop: dict) -> pathlib.Path:
    return config.state_dir(loop) / INTENT_FILE


def owned(entry: dict) -> bool:
    """Is a live entry still one of this plugin's gates (so restoring it takes nothing over)?"""
    return entry.get("script") in PLUGIN_SCRIPTS


def plugin_gate(role: str, script) -> bool:
    """Is ``script`` a gate this plugin installs (or once installed) for ``role``?"""
    return script == GATE_SCRIPT[role] or script in config.LEGACY_GATE_SCRIPTS.get(role, ())


def recorded_ours(loop: dict, role: str, name: str, entry, intent) -> bool:
    """Does the intent record prove the live route ``name`` is this loop's ``role`` route,
    whatever its prompt says (#1451)?

    The prompt's wording changes between versions, so after a reword it no longer proves
    anything; the record is the plugin's own. It vouches for the live entry when it holds
    ``name`` with the live entry's script (this role's gate or one it once installed, see
    ``plugin_gate``), the live entry's profile, and the live entry's secret — a foreign route
    re-created under a recorded name carries another secret, and the repo hook could not reach
    it anyway.

    The record is compared with the *live* entry, not with the config: after the seat's profile
    moves in the config, its route (and the record) stay on the old profile until ``apply``
    rebinds them, and that is exactly the route ``apply`` must be allowed to rebind (#2052 F1).
    """
    want = intent.get(name) if isinstance(intent, dict) else None
    if not isinstance(want, dict) or not isinstance(entry, dict):
        return False
    script = entry.get("script")
    secret = entry.get("secret")
    return (plugin_gate(role, script) and want.get("script") == script
            and routes.route_profile(want) is not None
            and routes.route_profile(want) == routes.route_profile(entry)
            and bool(secret) and want.get("secret") == secret)


def refreshable(loop: dict, role: str, name: str, entry, intent) -> bool:
    """Does the intent record vouch for the live route ``name`` except for a stale profile the
    heal refreshes (``routes.profile_verdict`` says ``"refresh"``, #1446)? Same gate and secret
    as the live entry, which already serves the loop config's profile: the repair keeps that
    profile, brings the record up to it and restores the other recorded fields."""
    want = intent.get(name) if isinstance(intent, dict) else None
    if not isinstance(want, dict) or not isinstance(entry, dict):
        return False
    secret = entry.get("secret")
    return (plugin_gate(role, entry.get("script")) and want.get("script") == entry.get("script")
            and bool(secret) and want.get("secret") == secret
            and routes.profile_verdict(config.seat_profile(loop, role), want, entry) == "refresh")


def provably_ours(loop: dict, role: str, name: str, entry, intent) -> bool:
    """Is the live route ``name`` provably this loop's ``role`` route, so ``apply``/``set`` may
    rewrite it (secret kept)? It must run one of this role's gates (``plugin_gate``) and either
    carry this version's prompt or be vouched for by the intent record (``recorded_ours``).

    The one ownership rule for ``cli.common._verify_routes``, ``cli.route_sync``'s repair
    filters and the fix ``gate_shims.divergence`` names: they never disagree.
    """
    if not isinstance(entry, dict) or not plugin_gate(role, entry.get("script")):
        return False
    return (entry.get("prompt") == ROUTE_PROMPT[role]
            or recorded_ours(loop, role, name, entry, intent))


def load_or_empty(loop: dict) -> dict:
    """The record, or ``{}`` when there is none or it cannot be trusted (it then vouches for
    nothing: fail closed)."""
    try:
        return load(loop) or {}
    except IntentError:
        return {}


@contextlib.contextmanager
def _lock(loop: dict):
    target = path(loop)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target.with_name(LOCK),
                 os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield target
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def load(loop: dict) -> dict | None:
    """name → entry, or ``None`` when no record exists. Raises ``IntentError`` if malformed."""
    if not loop.get("state_dir"):
        return None
    target = path(loop)
    try:
        raw = target.read_text()
    except (FileNotFoundError, NotADirectoryError):
        return None                     # no record (a state_dir that is a file is doctor's to flag)
    except (OSError, UnicodeDecodeError) as exc:   # bytes that are not UTF-8 too (#1701)
        raise IntentError(f"{target} is unreadable ({exc})") from exc
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise IntentError(f"{target} is not readable JSON ({exc})") from exc
    entries = data.get("routes") if isinstance(data, dict) else None
    if not isinstance(entries, dict) or not all(
            isinstance(entry, dict) and entry.get("secret") for entry in entries.values()):
        raise IntentError(f"{target} must hold {{\"routes\": {{name: entry with a secret}}}}")
    return entries


def _write(target: pathlib.Path, loop: dict, entries: dict, written=None) -> None:
    """Write the record; with ``written``, first note its bytes before (``record``'s undo)."""
    body = json.dumps({"version": VERSION, "loop": loop.get("id"), "repo": loop.get("repo"),
                       "routes": entries}, indent=2, sort_keys=True)
    if written is not None:
        try:
            before = target.read_bytes()
        except FileNotFoundError:
            before = None
        written.append((loop, target, before))
    atomic_write(target, body)


def record(loop: dict, entries: dict, *, replace: bool = False, written=None) -> None:
    """Remember routes the plugin just wrote (name → entry). ``replace`` drops every other name.

    A malformed existing record is replaced only with ``replace``: a merge into bytes nobody can
    read would silently forget the routes it held. A record of an App's route is every sharing
    loop's (``_share``): all are written, or on a failure each one written is put back before
    this raises, so the caller's rollback of the registry leaves no record ahead of it (#2996
    review F4). ``written``, when given, is filled with each record written, so a caller that
    takes its step back later can put them back too (``cli.init_routes``, #2996 review F6).
    """
    written = [] if written is None else written
    try:
        _record(loop, entries, replace, written)
        _share(loop, entries, written)
    except Exception as exc:
        unrestored = _put_back(written)
        if unrestored:
            raise IntentError(f"{exc}; and could NOT put back the intent record(s) "
                              f"{', '.join(unrestored)}: restore them by hand") from exc
        raise


def _record(loop: dict, entries: dict, replace: bool = False, written=None) -> None:
    for name, entry in entries.items():
        if not isinstance(entry, dict) or not entry.get("secret"):
            raise IntentError(f"route {name!r} has no readable entry to record")
    with _lock(loop) as target:
        current = {} if replace else (load(loop) or {})
        current.update({name: dict(entry) for name, entry in entries.items()})
        _write(target, loop, current, written)


def _share(loop: dict, entries: dict, written: list) -> None:
    """A rebind of an App's route (#1239) is every sharing loop's too: each other loop whose
    record holds that route records the new entry, or its heal would put the old one back
    (#2996 review F1). A record it cannot read fails the rebind (F10). Only a rebinder's record
    shares; a heal's adoption records for itself."""
    app = routes_of(loop).get("app")
    if app not in entries:
        return
    try:
        others = [other for other in config.all_loops() if other.get("state_dir")
                  and routes_of(other).get("app") == app and path(other) != path(loop)]
    except config.ConfigError as exc:
        raise IntentError(f"cannot read the loops sharing route {app!r}: {exc}") from exc
    for other in others:
        with _lock(other) as target:
            try:
                current = load(other)
            except IntentError as exc:  # may hold the old entry, and read again by its next heal:
                raise IntentError(      # fail the rebind, never skip the record (#2996 review F10)
                    f"cannot bring loop {other.get('id')!r}'s record of route {app!r} up to "
                    f"this rebind: {exc}") from exc
            if isinstance(current, dict) and app in current:
                _write(target, other, {**current, app: dict(entries[app])}, written)


def _put_back(written: list) -> list[str]:
    """Each record ``record`` wrote, back to its bytes before (none: removed); the paths that
    could not be."""
    unrestored = []
    for owner, target, before in reversed(written):
        try:
            with _lock(owner):
                if before is None:
                    target.unlink(missing_ok=True)
                else:
                    atomic_write(target, before)
        except OSError:
            unrestored.append(str(target))
    return unrestored


def forget(loop: dict, names) -> None:
    """The operator removed or renamed these routes through the plugin: stop healing them."""
    names = set(names)
    with _lock(loop) as target:
        try:
            current = load(loop)
        except IntentError:
            return          # an unreadable record heals nothing anyway; leave it for the operator
        if not current or not names & set(current):
            return
        _write(target, loop, {k: v for k, v in current.items() if k not in names})


def record_live(loop: dict, names, *, replace: bool = False, written=None) -> None:
    """Record the registry's current entries for ``names`` (read back after a plugin write)."""
    registry = routes.all_routes()
    record(loop, {name: registry[name] for name in names
                  if isinstance(registry.get(name), dict)}, replace=replace, written=written)


def _adoptable(loop: dict, registry: dict, known: dict) -> dict:
    """This loop's live routes with no record yet whose gate and prompt prove they are ours."""
    found = {}
    for role, name in routes_of(loop).items():
        entry = registry.get(name)
        if name in known or not isinstance(entry, dict):
            continue
        if (entry.get("script") == GATE_SCRIPT[role] and entry.get("prompt") == ROUTE_PROMPT[role]
                and entry.get("secret")):
            found[name] = entry
    return found


def _upgrade_prompts(loop: dict, intent: dict, label: str,
                     held: frozenset = frozenset()) -> tuple[set, str]:
    """Bring this loop's recorded routes up to this version's gate prompts (an upgrade).

    The record is the plugin's own, so it is the proof a route is ours, not the prompt's wording,
    which changes between versions. A recorded route of the right gate script whose prompt is
    not this version's has its record's prompt replaced; the heal then writes it to the live
    registry with the same secret. ``intent`` is updated in place. Returns the upgraded names
    and an alert line when the record could not be written ("" otherwise).

    ``held`` names routes whose record is left exactly as it is (``_profile_conflicts``): a
    profile conflict touches neither the route nor the record (#1446).
    """
    stale = {name: (role, want.get("prompt")) for role, name in routes_of(loop).items()
             if name not in held
             and isinstance(want := intent.get(name), dict) and want.get("script") == GATE_SCRIPT[role]
             and want.get("prompt") != ROUTE_PROMPT[role]}
    upgraded = set()
    for name, (role, seen) in sorted(stale.items()):
        try:
            if _set_prompt(loop, name, role, seen):
                upgraded.add(name)
        except (OSError, IntentError) as exc:
            return upgraded, (f"⚠️ Diaktoros {label} — could not upgrade the recorded prompt of "
                              f"route {name}: {exc}")
    if upgraded:
        # Re-read the record (#1418 review, F1): whatever a concurrent rebind or rotation
        # recorded meanwhile is what the heal restores, never this sweep's older snapshot.
        try:
            fresh = load(loop) or {}
        except (OSError, IntentError) as exc:
            # The record cannot be trusted now, so nothing is restored from the older snapshot
            # (fail closed): an empty ``intent`` leaves the heal nothing to write.
            intent.clear()
            return upgraded, (f"⚠️ Diaktoros {label} — route intent record unreadable after a "
                              f"prompt upgrade, routes NOT self-healed: {exc}. Re-run "
                              "`hermes dk apply` or restore the file.")
        intent.clear()
        intent.update(fresh)
    return upgraded, ""


def _set_prompt(loop: dict, name: str, role: str, seen) -> bool:
    """Replace only this route's recorded prompt, under the record's lock and only if the record
    still holds the prompt that was read: a concurrent rebind or secret rotation is kept."""
    with _lock(loop) as target:
        current = load(loop) or {}
        entry = current.get(name)
        if (not isinstance(entry, dict) or entry.get("script") != GATE_SCRIPT[role]
                or entry.get("prompt") != seen):
            return False
        current[name] = dict(entry, prompt=ROUTE_PROMPT[role])
        _write(target, loop, current)
        return True


def configured_profiles(loop: dict) -> dict:
    """route name → the profile the loop config says it serves (``config.seat_profile``): the
    third side the heal weighs a drifted profile against (#1446)."""
    return {name: config.seat_profile(loop, role) for role, name in routes_of(loop).items()}


STALE_PROFILE = "stale record profile"


def drift(loop: dict, registry: dict, intent: dict) -> dict:
    """name → differing watched fields (``["missing"]`` when erased), for this loop's names only.

    A drifted route's profile is named by what the heal does with it (``routes.profile_verdict``,
    the rule ``routes.heal_entries`` applies, #1446): ``"profile"`` when it is restored,
    ``STALE_PROFILE`` when the live route already serves the config's profile (the heal refreshes
    the record instead), ``routes.PROFILE_CONFLICT`` when the record, the config and the live
    route (or its absence) disagree (the heal touches nothing).
    """
    role_of = {name: role for role, name in routes_of(loop).items()}
    profiles = configured_profiles(loop)
    out = {}
    for name, want in intent.items():
        if name not in role_of:
            continue
        live = registry.get(name)
        if live is not None and not isinstance(live, dict):
            out[name] = ["entry"]
            continue
        diff = ["missing"] if live is None else [
            key for key in watched(role_of[name]) if live.get(key) != want.get(key)]
        if diff:
            out[name] = _name_profile(diff, routes.profile_verdict(profiles[name], want, live))
    return out


def _name_profile(diff: list, verdict: str) -> list:
    """``drift``'s fields with the profile named by the heal's ``verdict`` on it."""
    named = {"refresh": STALE_PROFILE, "conflict": routes.PROFILE_CONFLICT}.get(verdict)
    if not named:
        return diff
    if "profile" not in diff:
        return diff + [named]               # a missing route: its profile is decided too
    return [named if key == "profile" else key for key in diff]


def _refresh_profile(loop: dict, name: str, stale, live: dict) -> bool:
    """Bring the record's profile of ``name`` up to the live entry's, which is the loop config's
    (#1446), under the record's lock and only if the record still holds the ``stale`` profile
    that was read: a concurrent rebind is kept. The key is copied as the live entry has it
    (present or absent), so the record serves exactly the live profile."""
    with _lock(loop) as target:
        current = load(loop) or {}
        entry = current.get(name)
        if not isinstance(entry, dict) or entry.get("profile", _ABSENT) != stale:
            return False
        current[name] = routes._keep_live_profile(entry, live)
        _write(target, loop, current)
        return True


_ABSENT = object()


def _profile_conflicts(loop: dict, registry: dict, intent: dict) -> frozenset:
    """This loop's recorded routes whose profile is a ``"conflict"`` (``routes.profile_verdict``)
    against the registry as ``heal`` read it: the heal touches nothing of them, so the prompt
    upgrade must not rewrite their record either (review of #2756, F1)."""
    profiles = configured_profiles(loop)
    held = set()
    for name, want in intent.items():
        live = registry.get(name)
        if (name in profiles and isinstance(want, dict) and (live is None or isinstance(live, dict))
                and routes.profile_verdict(profiles[name], want, live) == "conflict"):
            held.add(name)
    return frozenset(held)


def _apply_lines(loop: dict, label: str, registry: dict, expected: dict) -> list[str]:
    """The heal's line for each route the record and the live registry agree on, on a profile
    the loop config does not name (``routes.profile_verdict`` says ``"apply"``, #1446): the
    operator changed the config without ``apply``. The heal moves nothing; it says so."""
    profiles = configured_profiles(loop)
    lines = []
    for name, want in sorted(expected.items()):
        live = registry.get(name)
        if (isinstance(live, dict) and name in profiles
                and routes.profile_verdict(profiles[name], want, live) == "apply"):
            lines.append(f"⚠️ Diaktoros {label} — route {name} serves profile "
                         f"{routes.route_profile(live)!r}, as the intent record says, but the "
                         f"loop config names {profiles[name]!r}: NOT moved by the heal. Run "
                         f"`hermes dk apply --loop {loop.get('id', '?')}` to rebind it.")
    return lines


def heal(loop: dict, *, adopt: bool = True) -> list[str]:
    """Restore this loop's routes from the record. Returns alert lines ([] when all is well).

    Never raises for a registry or record problem: the watchdog must keep sweeping. Every
    failure is an alert line instead, and nothing is written over bytes that cannot be parsed.
    It reads, adopts and restores only while no rebind is under way (``route_rebind``, #1419):
    a rebind's registry write and its record are one step to it. Finding one, it writes nothing,
    and says so when this loop's routes drifted (#2996 review F3).
    """
    if not loop.get("state_dir"):
        return []                       # nowhere to keep a record: nothing to heal from
    label = f"[{loop.get('id', '?')}] {loop.get('repo', '')}".rstrip()
    try:
        with route_rebind.quiet() as free:
            if free:
                return _heal(loop, label, adopt)
    except OSError as exc:
        return [f"⚠️ Diaktoros {label} — route rebind lock unavailable, routes NOT self-healed: "
                f"{exc}"]
    return _busy(loop, label)


def _busy(loop: dict, label: str) -> list[str]:
    """A heal that found a rebind under way: one line naming the drifted routes it left alone, or
    saying it could not tell (#2996 review F3); [] only when the routes match the record."""
    held = ("a route rebind is under way: NOT restored this sweep. The next sweep restores "
            "whatever the rebind did not record; if this repeats, a `hermes dk` command is stuck "
            "mid-rebind.")
    try:
        try:
            registry = json.loads(routes.subs_path().read_bytes())
        except FileNotFoundError:
            registry = {}
        if not isinstance(registry, dict):
            raise ValueError(f"route registry {routes.subs_path()} is malformed")
        found = drift(loop, registry, load(loop) or {})
    except (OSError, ValueError) as exc:     # IntentError is a ValueError
        return [f"⏳ Diaktoros {label} — routes NOT checked or restored ({exc}), and {held}"]
    if not found:
        return []
    return [f"⏳ Diaktoros {label} — route(s) {', '.join(sorted(found))} differ from the intent "
            f"record, but {held}"]


def _heal(loop: dict, label: str, adopt: bool) -> list[str]:
    try:
        intent = load(loop)
    except IntentError as exc:
        return [f"⚠️ Diaktoros {label} — route intent record unreadable, routes NOT self-healed: "
                f"{exc}. Re-run `hermes dk apply` or restore the file."]
    subs = routes.subs_path()
    try:
        raw = subs.read_bytes()
    except FileNotFoundError:
        registry = {}
    except OSError as exc:
        return [f"⚠️ Diaktoros {label} — route registry unreadable, routes NOT self-healed: {exc}"]
    else:
        try:
            registry = json.loads(raw)
        except ValueError as exc:
            registry = exc
        if not isinstance(registry, dict):
            return [f"⚠️ Diaktoros {label} — route registry {subs} is malformed; it was NOT "
                    "overwritten and no route was restored. Repair it by hand (the plugin's "
                    f"copy of this loop's routes is in {path(loop)})."]
    lines = []
    intent = dict(intent or {})
    if adopt:
        found = _adoptable(loop, registry, intent)
        if found:
            try:
                _record(loop, found)
                intent.update(found)
            except (OSError, IntentError) as exc:
                lines.append(f"⚠️ Diaktoros {label} — could not record route intent: {exc}")
    upgraded, line = _upgrade_prompts(loop, intent, label,
                                      _profile_conflicts(loop, registry, intent))
    lines += [line] if line else []
    expected = {name: entry for name, entry in intent.items()
                if name in set(routes_of(loop).values())}
    lines += _apply_lines(loop, label, registry, expected)
    if not expected or not drift(loop, registry, expected):
        return lines
    try:
        role_of = {name: role for role, name in routes_of(loop).items()}
        names = set(expected)

        def current():
            # Read under the registry lock (#1418 F1): a rebind recorded after this sweep's read
            # is what is restored, never the older snapshot.
            fresh = load(loop) or {}
            return {name: entry for name, entry in fresh.items() if name in names}
        restored, conflicts, refreshed = routes.heal_entries(
            current, {name: watched(role_of[name]) for name in expected}, owned,
            profiles=configured_profiles(loop))
    except routes.RegistryBusyError as exc:
        return lines + [f"⏳ Diaktoros {label} — routes differ from the intent record, but {exc}: NOT "
                        "restored this sweep. The next sweep tries again; if this repeats, a Hermes "
                        "or `hermes dk` process is stuck holding it."]
    except (OSError, ValueError) as exc:
        return lines + [f"⚠️ Diaktoros {label} — route registry changed by another writer and "
                        f"could NOT be restored (fail closed): {exc}"]
    return lines + _heal_report(loop, label, upgraded, restored, conflicts, refreshed)


def _heal_report(loop: dict, label: str, upgraded: set, restored: dict, conflicts: dict,
                 refreshed: dict) -> list[str]:
    """``heal``'s lines for what ``routes.heal_entries`` did, after it refreshes the record of
    each route whose live profile was kept because it is the loop config's (#1446)."""
    lines = []
    for name, (want, live) in sorted(refreshed.items()):
        try:
            done = _refresh_profile(loop, name, want.get("profile", _ABSENT), live)
        except (OSError, IntentError) as exc:
            lines.append(f"⚠️ Diaktoros {label} — route {name}: could not refresh its recorded "
                         f"profile to the loop config's: {exc}")
            continue
        if done:
            lines.append(f"🔧 Diaktoros {label} — route {name}: the intent record's profile "
                         f"{routes.route_profile(want)!r} was stale; refreshed to "
                         f"{routes.route_profile(live)!r}, which the route already serves and "
                         "the loop config names (nothing moved)")
    for name in [n for n, fields in restored.items() if n in upgraded and fields == ["prompt"]]:
        lines.append(f"🔧 Diaktoros {label} — route {name}: its gate prompt was upgraded to this "
                     "version's (same secret, so GitHub's hook still authenticates)")
        del restored[name]
    if restored:
        lines.append(f"🔧 Diaktoros {label} — restored {len(restored)} route(s) another "
                     "registry writer erased or changed (same secret, so GitHub's hook still "
                     "authenticates):")
        for name, fields in sorted(restored.items()):
            what = "was missing" if fields == ["missing"] else "had changed " + ", ".join(fields)
            lines.append(f"  {name}: {what}")
    for name, reason in sorted(conflicts.items()):
        then = (f"`hermes dk doctor --loop {loop.get('id', '?')}` names the fix"
                if reason.startswith(routes.PROFILE_CONFLICT)
                else "Pick another route name or remove the other entry")
        lines.append(f"⚠️ Diaktoros {label} — route {name} NOT restored: "
                     f"{_conflict_outcome(reason, name in upgraded)}. {then}.")
    return lines


def _conflict_outcome(reason: str, upgraded: bool) -> str:
    """A conflict's ``reason`` with what this sweep did to that route (#2761). ``upgraded``: its
    record's prompt was upgraded before the conflict was found (``_upgrade_prompts`` reads the
    registry before ``routes.heal_entries`` does, and the registry lock is not held between the two), so
    "nothing was touched" would be false; the route, its profile and its seat were not changed."""
    done = ("only the intent record's gate prompt was upgraded to this version's text, earlier "
            "in this sweep")
    if reason.startswith(routes.PROFILE_CONFLICT):
        return reason + (f", so the live route, the recorded profile and the seat were not "
                         f"changed; {done}" if upgraded else ", so nothing was touched")
    return reason + (f"; the live entry was left as it is, and {done}" if upgraded else "")
