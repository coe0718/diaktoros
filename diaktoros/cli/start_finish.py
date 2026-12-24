"""The wizard's "finish" step at a terminal: the loop that reviews and fixes gets what the whole
loop has and it does not (#3378). The first part, and the only one here yet, is an adjudicator.

Offered once the fix step has put the fixer in place, in the same run, and on a later run for a
loop found here that has a fixer and no adjudicator. Each part is its own question, and a no is
a normal answer: the loop is complete without any of them.

An adjudicator rules when a review and its fixes go round without settling (the verdict cap is
spent). It needs no GitHub account: the ruling goes to the operator and the host's ledger, and
is posted on the pull request only if an account is named for that later
(``set --adjudicator-login``). So this asks one thing, a Hermes profile, which may not be the
reviewer's or the fixer's: it rules between them.

What turns adjudication on is ``hermes dk set --adjudicator-profile``; this collects the answer
and adds no second way to do it. The profile is Hermes's (``start_profile``): one that is not
there is made by Hermes's own commands, at the keyboard, and no file of a profile is written
here. The wizard changes a loop only after showing it and a yes, and the change is bound to the
loop that was shown (``--if-config``): that loop gets its adjudicator, or nothing is changed.
"""
from __future__ import annotations

import json
import shlex

from .. import config, seat_model, wizard_steps
from . import as_seen, start_fix_paused, start_profile
from .start_review import _yes
from .try_output import _line

STEP = wizard_steps.FINISH
_PROFILE, = STEP.asks


def unfinished(repo: str) -> tuple[dict, bytes] | None:
    """``(the loop, its config file as read)`` when this host has exactly one loop for ``repo``
    and it is one this step can finish: it has a fixer and no adjudicator. ``None`` otherwise,
    also for a loop that does not load or was being written while it was read."""
    mine = config.loop_ids_for_repo(repo)
    if len(mine) != 1:
        return None
    seen = as_seen.read(mine[0])
    try:
        loop = config.load_id(mine[0])
    except config.ConfigError:
        return None
    if not seen or as_seen.read(mine[0]) != seen or loop["repo"].lower() != repo.lower():
        return None
    if not config.has_fixer(loop) or (loop.get("adjudicator") or {}).get("route"):
        return None
    return loop, seen


def _by_hand(lid: str, profile: str = "PROFILE") -> str:
    return f"hermes dk set --loop {shlex.quote(lid)} --adjudicator-profile {shlex.quote(profile)}"


def _stop(lid: str) -> int:
    print("Stopping here is fine: the loop goes on as it is, with no adjudicator. When you want "
          f"one: `{_by_hand(lid)}`.")
    return 0


def _has_model(name: str, settings) -> bool:
    """Whether Hermes gives ``name`` a model to rule with; says why not."""
    try:
        seat_model.resolve_profile(name, "adjudicator", settings)
    except seat_model.SeatModelError as exc:
        print(f"   profile {name} cannot run the adjudicator yet: {exc}")
        return False
    return True


def _profile(args, taken: dict, settings, lid: str) -> str:
    """The adjudicator's profile: the flag's, else asked. One that is not there, or has no
    model, is offered to Hermes to make. "" after saying what is wrong. ``taken``: each profile
    a seat of the loop runs as, with whose it is."""
    from . import start_command
    named = getattr(args, _PROFILE.key, "")
    for _attempt in range(1 if named else start_command.TRIES):
        name = named or start_command._typed(_PROFILE)
        if not name:
            print(f"   {_PROFILE.question}: not given. ({_PROFILE.flag})")
            return ""
        wrong = wizard_steps.problem(_PROFILE, name)
        if wrong:
            print(f"   {wrong}.")
        elif name in taken:
            print(f"   {name} is {taken[name]} profile. The adjudicator rules between the "
                  "reviewer and the fixer, so it runs as neither's: a loop whose adjudicator "
                  "shares a seat's profile is refused.")
        elif config.profile_exists(name) and _has_model(name, settings):
            return name
        elif (start_profile.set_up(name, lambda name=name: f"`{_by_hand(lid, name)}`")
              and config.profile_exists(name) and _has_model(name, settings)):
            return name
    return ""


def _in_place(lid: str, before: bytes, profile: str) -> str:
    """After ``set`` returned 0: how the loop differs from the one this step showed plus the
    adjudicator it asked for, or "". ``set`` says "already on" and exits 0 for a loop that has
    one, so its status alone does not say whose the loop has; and adjudication is the only
    thing that may have changed."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid))
        block = dict(now.get("adjudicator") or {})
        rest = {**now, "adjudicator": {},
                "seats": {name: at for name, at in now["seats"].items() if name != "adjudicator"}}
        base = {**was, "adjudicator": {},
                "seats": {name: at for name, at in was["seats"].items() if name != "adjudicator"}}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return f"it cannot be read ({type(exc).__name__})"
    wrong = [what for what, bad in (
        ("something other than its adjudicator has changed since this step showed it to you",
         rest != base),
        (f"its adjudicator runs as profile {block.get('profile') or 'none'}, not {profile}",
         block.get("profile") != profile),
        ("its adjudicator has no route to be woken by", not block.get("route")),
        ("its rulings are posted on GitHub as an account this step did not name",
         bool(((now["seats"].get("adjudicator") or {}).get("login"))))) if bad]
    return ", ".join(wrong)


def offer(args, repo: str, redact, interactive: bool, settings=None,
          later: bool = False) -> int | None:
    """``None`` when there is no loop here this step can finish, or nobody to ask: the caller
    goes on as it would have. Else 0 when the person stops or the adjudicator is in place, 2
    when it could not start, 1 when the loop is not as asked, else ``set``'s own status.

    ``later``: the loop was found here on a later run, on the way to something else (one
    review). A no is then ``None`` too, and the wizard goes on as it always went."""
    found = unfinished(repo) if interactive else None
    if not found:
        return None
    loop, seen = found
    lid, name = loop["id"], _line(redact, loop["repo"])
    reviewer, fixer = config.seat_profile(loop, "reviewer"), config.seat_profile(loop, "fixer")
    print(f"\nThe next step is \"{STEP.title}\": {STEP.result}.\nIt needs {STEP.needs}.")
    print(f"   The loop on {name} ([{lid}]) reviews as profile {reviewer} and fixes as profile "
          f"{fixer}, and has no adjudicator: when its verdict cap is spent it stops and tells "
          "you. An adjudicator needs no GitHub account. Its ruling comes to you and is kept in "
          "this host's ledger; nothing is posted on the pull request unless you name an "
          f"account for that later (`hermes dk set --loop {lid} --adjudicator-login`).")
    if not _yes("Add an adjudicator to it?" if later else "Continue?"):
        if later:
            print("   Going on with one review, which changes nothing here.")
            return None
        return _stop(lid)
    print(f"\nStep 4. {STEP.title}")
    profile = _profile(args, {reviewer: "the reviewer's", fixer: "the fixer's"}, settings, lid)
    if not profile:
        return 2
    print(f"\n   This gives the loop on {name} an adjudicator running as profile {profile}. "
          "Nothing else about the loop changes.")
    if not _yes("Add the adjudicator?"):
        return _stop(lid)
    from . import setup_command
    args.dk_loop = lid                    # from here an interrupt has a changed loop to speak of
    # --if-config: the adjudicator goes onto the loop that was shown, or nowhere. Not in the
    # command the person is shown: theirs is run on the loop as they then find it.
    code = setup_command._verb("set", f"--loop={lid}", f"--adjudicator-profile={profile}",
                               f"{as_seen.FLAG}={as_seen.digest(seen)}")
    if code:
        print("\nThe adjudicator was not added; what `set` said is above. Nothing else was "
              f"changed. Again: `{_by_hand(lid, profile)}`")
        return code
    differs = _in_place(lid, seen, profile)
    if differs:
        print(f"\nset finished, but the loop is not the one this step asked for: {differs}. "
              f"Nothing more was changed; see `hermes dk status --loop {lid}`.")
        return 1
    held = start_fix_paused.unless_armed(lid, "reviews, fixes and rules")
    print(f"\nThe adjudicator is in place: when a pull request spends its verdict cap, profile "
          f"{profile} rules and the ruling comes to you. To turn it off: `hermes dk set --loop "
          f"{lid} --adjudicator off`." + (f" {held}" if held else ""))
    return 0
