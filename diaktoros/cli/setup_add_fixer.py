"""``setup --add-fixer``: give a loop that only reviews its fixer seat, in place (#2966).

The loop ``setup --no-fixer`` installs has no fixer seat, and every other command refuses to
give it one by name (#3009). This is the one that does, for the wizard's next rung and for an
operator: the fixer's login, token file and profile, checked as ``init`` checks them, then one
config change with the fixer's route, intent record and gate shim, taken back together if any
of it fails; then ``doctor`` and ``selftest``, as ``setup`` runs them for a new loop.

What it does not do:

* It does not turn fixer pushes on. A fixer that may not push gets no turn, so the loop goes
  on only reviewing until ``fixer-push --enable`` is run, which is its own decision.
* It does not pause the loop. For that reason it has nothing to pause: until pushes are on, a
  change request is held by the fixer's gate, and the reviewer goes on as before.
* It does not add a fixer to a loop whose events arrive by repo hooks or an App's webhook.
  Those need the fixer's route wired to GitHub (a repo hook, the App's event list), which is
  not built here. A loop on the sweep needs nothing: the sweep hands the fixer's gate a
  change request itself.

Re-running is safe: a loop that has the seat is kept, and only the checks run.
"""
from __future__ import annotations

import shlex

from .. import config, route_intent, route_rebind, routes, util
from ..config import credentials
from ..gate import shims as gate_shims
from . import common as cli_common
from .prompts import _agree, _ask


def wanted(args) -> bool:
    return bool(getattr(args, "add_fixer", False))


def conflict(args) -> str:
    """The flag beside ``--add-fixer`` that is about installing a loop, which this does not."""
    return next((flag for flag, dest in (("--no-fixer", "no_fixer"), ("--new", "new"),
                                         ("--held-as", "held_as"), ("--arm", "arm"))
                 if getattr(args, dest, None)), "")


def _refused(why: str) -> int:
    print(f"setup --add-fixer refused: {why}; nothing written")
    return 2


def _answers(args, loop: dict, interactive: bool) -> tuple[str, str, str] | int:
    """The fixer's ``(login, profile, token file)`` from the flags or the questions; or 2."""
    ask = lambda flag, question: (flag or _ask(question, "", interactive) or "").strip()  # noqa: E731
    login = ask(args.fixer, "fixer GitHub login (the account that opens the pull requests it "
                            "fixes, and pushes the fixes)")
    profile = ask(args.fixer_profile, "fixer's Hermes profile (not the reviewer's)")
    file = ask(args.fixer_token, f"token file for {login or 'the fixer'} (it needs write access "
                                 "to the repository)")
    missing = [flag for flag, value in (("--fixer", login), ("--fixer-profile", profile),
                                        ("--fixer-token", file)) if not value]
    if missing:
        return _refused(f"it needs {', '.join(missing)}")
    return login, profile, file


def _updated(args, loop: dict, login: str, profile: str, file: str) -> dict:
    """The loop with its fixer seat, normalized and checked as ``init`` checks a new loop's:
    the token file, the profiles and logins (each identity its own), the route's ownership and
    the gate shim. Raises ``ConfigError``."""
    credentials.check_token_file(file, "--fixer-token")
    raw = {**loop, "fixers": [login],
           "tokens": {**(loop.get("tokens") or {}), login: str(config.expand_path(file))},
           "seats": {**loop["seats"], "fixer": {
               "profile": profile, "login": login, "agent": getattr(args, "fixer_agent", "") or "",
               "route": getattr(args, "fixer_route", "") or cli_common.routes_for(loop)["fixer"]}}}
    updated = config.normalize(raw)
    credentials.verify_seats(updated, {"fixer"})
    cli_common._verify_routes(updated, {"fixer"})
    gate_shims.install(updated, dry_run=True, report=False)     # refuses a foreign shim file
    return updated


def _commit(loop: dict, updated: dict) -> int:
    """Write the config, the fixer's route and its intent record as one change: a failure puts
    the config and the registry back (as ``set`` adds an adjudicator, ``set_adjudication``).
    Then the gate shim, whose failure is reported and leaves the rest."""
    path, route = config.config_dir() / f"{loop['id']}.json", updated["seats"]["fixer"]["route"]
    with route_rebind.rebinding(updated):
        previous_config, previous_route = path.read_bytes(), {route: routes.route(route)}
        try:
            # A plain write keeps the push switch as the file has it, which is off: config
            # refuses to load a loop with no fixer seat and the switch on.
            cli_common._write_config(updated)
            cli_common._install_routes(updated, roles=("fixer",))
            route_intent.record_live(updated, [route])
        except Exception as exc:
            try:
                routes.restore_entries(previous_route)
                cli_common._restore_config(path, previous_config)
            except Exception as rollback_exc:
                print(f"ROLLBACK FAILED: {rollback_exc} — inspect {path} and route {route}")
                return 2
            print(f"adding the fixer seat FAILED: {exc}; config and route restored")
            return 2
    print(f"   ✅ fixer seat added: {updated['seats']['fixer']['login']}, profile "
          f"{updated['seats']['fixer']['profile']}, route {route}")
    return 0 if cli_common._install_shims(updated) else 1


def _seat(args, loop: dict, interactive: bool) -> int | None:
    """Step 1 for a loop with no fixer yet: ask, check, show, confirm, write. None: go on."""
    if not config.sweep_ingress(loop):
        return _refused(
            f"[{loop['id']}] gets its events by {loop.get('ingress') or 'repo hooks'}, and a "
            "fixer there needs its route wired to GitHub, which this does not do yet. Move the "
            f"loop onto the sweep first (`hermes dk set --loop {loop['id']} --ingress sweep`), "
            "or install it again with a fixer")
    answers = _answers(args, loop, interactive)
    if isinstance(answers, int):
        return answers
    try:
        updated = _updated(args, loop, *answers)
    except config.ConfigError as exc:
        return _refused(str(exc))
    login, profile, _file = answers
    print(f"   adds to [{loop['id']}]: fixer {login} (profile {profile}, route "
          f"{updated['seats']['fixer']['route']}, token file "
          f"{updated['tokens'][util.login_key(login)]}). It fixes the pull requests {login} "
          "opens; pull requests by "
          f"{', '.join(loop.get('review_only') or []) or 'anyone else'} stay review-only. "
          "Fixer pushes stay off.")
    if args.dry_run:
        print("   dry run: nothing written")
        return 0
    if not _agree("Add the fixer seat?", True, interactive, True):
        print("   not added; nothing written")
        return 0
    return _commit(loop, updated) or None


def run(args, repo: str, loop_id: str, interactive: bool) -> int:
    """``setup --add-fixer``: the seat (kept when it is there), then the checks."""
    from . import setup_command               # here: it imports this module
    if conflict(args):
        return _refused(f"{conflict(args)} is about installing a loop, and --add-fixer changes "
                        "one that is installed: drop one or the other")
    print("\n1. The fixer seat")
    try:
        loop = config.load_id(loop_id)
    except config.ConfigError as exc:
        return _refused(f"loop {loop_id!r} cannot be used ({exc})")
    if loop["repo"].lower() != repo.lower():
        return _refused(f"loop {loop_id!r} is for {loop['repo']}, not {repo}")
    if config.has_fixer(loop):
        print(f"   ✅ [{loop_id}] has its fixer seat "
              f"({(loop['seats'].get('fixer') or {}).get('login') or '?'}): kept, nothing asked")
    elif (rc := _seat(args, loop, interactive)) is not None:
        return rc
    print("\n2. Checks")
    failed = (setup_command._verb("doctor", f"--loop={loop_id}")
              or setup_command._verb("selftest", f"--loop={loop_id}", "--no-model"))
    again = f"hermes dk setup --add-fixer --repo {shlex.quote(repo)}"
    if failed:
        print(f"\nsetup --add-fixer stopped at the checks: fix each ❌ above (its fix line says "
              f"how), then re-run `{again}` — the seat is kept. Fixer pushes are off, so the "
              "loop goes on only reviewing meanwhile.")
        return 1
    print(f"\nThe fixer seat is in place and the checks pass. Fixer pushes are OFF, so nothing "
          f"is fixed yet. To turn them on: hermes dk fixer-push --loop {loop_id} --enable "
          "--acknowledge-pr-race")
    return 0
