"""The wizard's "finish" step at a terminal: the loop that reviews and fixes gets what the whole
loop has and it does not (#3378). The first part, here, is an adjudicator; the second, labels
on new issues, is ``start_finish_triage``, and ``offer`` asks about each in turn.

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

from .. import config, seat_model, wizard_finish, wizard_steps
from . import as_seen, start_declined, start_fix_paused, start_profile
from .start_review import _yes
from .try_output import _line

STEP = wizard_steps.FINISH
_PROFILE, = STEP.asks


def unfinished(repo: str, part: str = "adjudicator") -> tuple[dict, bytes] | None:
    """``(the loop, its config file as read)`` when this host has exactly one loop for ``repo``
    and it is one this step can add ``part`` to: it has a fixer and is without the part
    (``wizard_finish.lacks``). ``None`` otherwise, also for a loop that does not load.

    The loop is parsed from the very bytes that are returned, which are the bytes ``set`` is
    later bound to: what the person is shown, the profiles the question refuses, and what the
    change may be made on are one read, not two with a load between them that could have seen
    another file (#3394 F1)."""
    mine = config.loop_ids_for_repo(repo)
    if len(mine) != 1:
        return None
    path = config.config_dir() / f"{mine[0]}.json"
    try:
        config.load_id(mine[0])                   # the loader's own refusals; what it read is not used
        seen = path.read_bytes()
        loop = config.normalize(json.loads(seen), path)
    except (OSError, ValueError, config.ConfigError):
        return None
    if loop["id"] != mine[0] or loop["repo"].lower() != repo.lower():
        return None
    if not config.has_fixer(loop) or not wizard_finish.lacks(loop, part):
        return None
    return loop, seen


def _by_hand(lid: str, profile: str = "PROFILE") -> str:
    return f"hermes dk set --loop {shlex.quote(lid)} --adjudicator-profile {shlex.quote(profile)}"


def _stop(lid: str) -> int:
    print("That is fine: the loop goes on as it is, with no adjudicator. When you want "
          f"one: `{_by_hand(lid)}`.")
    return 0


def _has_model(name: str, settings, seat: str = "adjudicator") -> bool:
    """Whether Hermes gives ``name`` a model to run ``seat`` with; says why not."""
    try:
        seat_model.resolve_profile(name, seat, settings)
    except seat_model.SeatModelError as exc:
        print(f"   profile {name} cannot run {'the adjudicator' if seat == 'adjudicator' else seat} "
              f"yet: {exc}")
        return False
    return True


def _profile(args, taken: dict, settings, lid: str, ask=_PROFILE, seat: str = "adjudicator",
             by_hand=None) -> str:
    """A part's profile (the adjudicator's unless ``ask``, ``seat`` and ``by_hand`` say whose):
    the flag's, else asked. One that is not there, or has no model, is offered to Hermes to
    make. "" after saying what is wrong. ``taken``: each profile this one may not be, with
    whose it is."""
    from . import start_command
    named, by_hand = getattr(args, ask.key, ""), by_hand or _by_hand
    for _attempt in range(1 if named else start_command.TRIES):
        name = named or start_command._typed(ask)
        if not name:
            print(f"   {ask.question}: not given. ({ask.flag})")
            return ""
        wrong = wizard_steps.problem(ask, name)
        if wrong:
            print(f"   {wrong}.")
        elif name in taken:
            print(f"   {name} is {taken[name]} profile. The adjudicator rules between the "
                  "reviewer and the fixer, so it runs as neither's: a loop whose adjudicator "
                  "shares a seat's profile is refused.")
        elif config.profile_exists(name) and _has_model(name, settings, seat):
            return name
        elif (start_profile.set_up(name, lambda name=name: f"`{by_hand(lid, name)}`")
              and config.profile_exists(name) and _has_model(name, settings, seat)):
            return name
    return ""


def _in_place(lid: str, before: bytes, profile: str) -> tuple[str, str]:
    """After ``set`` ran: ``(what the loop's adjudicator is, how the loop differs from the one
    this step showed plus the adjudicator it asked for, or "")``.

    The first is ``"asked"`` (it runs as ``profile`` and has a route), ``"none"`` (the loop has
    no adjudicator), ``"other"`` (it has one that is not the one asked for) or ``"unknown"``
    (the loop cannot be read). They are kept apart because they are different things to tell a
    person: only ``"none"`` means the adjudicator was not added, and only then is running
    ``set`` again the thing to do. ``set``'s exit status alone says none of this: it exits 0
    with "already on" for a loop that has one, and nonzero after a change it committed."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid))
        block = dict(now.get("adjudicator") or {})
        posts_as = (now["seats"].get("adjudicator") or {}).get("login")
        rest = {**now, "adjudicator": {},
                "seats": {name: at for name, at in now["seats"].items() if name != "adjudicator"}}
        base = {**was, "adjudicator": {},
                "seats": {name: at for name, at in was["seats"].items() if name != "adjudicator"}}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return "unknown", f"it cannot be read ({type(exc).__name__})"
    has = ("none" if not block.get("profile") and not block.get("route") else
           "asked" if block.get("profile") == profile and block.get("route") else "other")
    wrong = [what for what, bad in (
        ("something other than its adjudicator has changed since this step showed it to you",
         rest != base),
        (f"its adjudicator runs as profile {block.get('profile') or 'none'}, not {profile}",
         block.get("profile") != profile),
        ("its adjudicator has no route to be woken by", not block.get("route")),
        ("its rulings are posted on GitHub as an account this step did not name",
         bool(posts_as))) if bad]
    return has, ", ".join(wrong)


def _unfinished_set(code: int, has: str, differs: str, lid: str, name: str, profile: str) -> None:
    """Say what a ``set`` that exited nonzero left, from the loop as it now is. A retry is
    offered only when the loop has no adjudicator: ``set`` writes the config and the route as
    one change and installs the gate shims after it, so it can fail with the adjudicator on,
    and run again it would say "already on" and repair nothing."""
    said = "what `set` said is above"
    look = f"`hermes dk status --loop {lid}`"
    if has == "asked":
        also = f" The loop also differs from the one you were shown: {differs}." if differs else ""
        print(f"\nThe adjudicator was added: the loop on {name} has it, as profile {profile}. "
              f"But `set` did not finish (exit {code}), and {said}, with the command that "
              "repairs it. Until that is done the adjudicator may not be able to run. Then "
              f"check: `hermes dk doctor --loop {lid}`. Do not run `set` again for this: it "
              f"would find the adjudicator on and repair nothing.{also}")
    elif has == "none":
        also = f" The loop does differ from the one you were shown: {differs}; see {look}." \
            if "something other" in differs else " Nothing else was changed."
        print(f"\nThe adjudicator was not added; {said}.{also} Again: `{_by_hand(lid, profile)}`")
    elif has == "other":
        print(f"\n`set` did not finish (exit {code}), and the loop on {name} has an adjudicator "
              f"that is not the one this step asked for: {differs}. {said.capitalize()}. Nothing "
              f"more was changed here; look before doing anything else: {look}.")
    else:
        print(f"\n`set` did not finish (exit {code}), and the loop cannot be read back "
              f"({differs}), so whether the adjudicator was added is not known. "
              f"{said.capitalize()}. Look before running anything again: {look}.")


def offer(args, repo: str, redact, interactive: bool, settings=None,
          later: bool = False) -> int | None:
    """The step's parts in turn, each its own question: the adjudicator, then triage
    (``start_finish_triage``), which is offered whatever the first answer was. A part that did
    not end well ends the step with its status. ``None`` when no part had a loop to offer
    itself for, or (``later``) every offer was declined and the person then said yes to one
    review (or named a pull request): the caller goes on as it would have. 0 when they said no
    to that too."""
    from . import start_finish_triage
    code = _adjudicator(args, repo, redact, interactive, settings, later)
    if code:
        return code
    more = start_finish_triage.offer(args, repo, redact, interactive, settings, later)
    if not more:
        from . import start_finish_webhooks
        hooks = start_finish_webhooks.offer(args, repo, redact, interactive, settings, later)
        more = more if hooks is None else hooks
    if code is None and more is None and getattr(args, "dk_declined", False):
        # A part was declined and nothing turned on. What the run was for is not known: the
        # same command finishes a loop and shows a review. The review asks for a token, so it
        # is asked about first (#3475), unless the run named a pull request, which is asking.
        if not getattr(args, "pr", "") and not _yes(
                "See one review of a pull request now? It asks for a GitHub token."):
            print(f"   Stopping here; nothing was changed. For one review: `hermes dk start "
                  f"--repo={shlex.quote(repo)} --pr=NUMBER`.")
            return 0
        print("   Going on with one review, which changes nothing here.")
    return code if more is None else more


def kept_no(args, loop: dict, part: str, asks, later: bool) -> bool:
    """Whether ``part`` is left unoffered on this later run because of a no kept for this loop
    (``start_declined``). One of the part's flags given is asking for it: it is offered, and
    the kept no is dropped."""
    if any(getattr(args, ask.key, "") for ask in asks):
        start_declined.asked(loop, part)
        return False
    return later and start_declined.has(loop, part)


def declined(args, loop: dict, part: str, what: str, ask) -> None:
    """A no to a part on a later run: kept, and said with the way to be asked again."""
    start_declined.said_no(loop, part)
    args.dk_declined = True
    print(f"   Kept: this loop is not offered {what} again. To be asked: `hermes dk start "
          f"{ask.flag} PROFILE`.")


def _adjudicator(args, repo: str, redact, interactive: bool, settings=None,
                 later: bool = False) -> int | None:
    """``None`` when there is no loop here this part can finish, or nobody to ask: the caller
    goes on as it would have. Else 0 when the person stops or the adjudicator is in place, 2
    when it could not start, 1 when the loop is not as asked, else ``set``'s own status.

    ``later``: the loop was found here on a later run, on the way to something else (one
    review). A no is then ``None`` too, and the wizard goes on as it always went."""
    found = unfinished(repo) if interactive else None
    if not found:
        return None
    loop, seen = found
    if kept_no(args, loop, "adjudicator", STEP.asks, later):
        return None
    lid, name = loop["id"], _line(redact, loop["repo"])
    reviewer, fixer = config.seat_profile(loop, "reviewer"), config.seat_profile(loop, "fixer")
    print(f"\nThe next step is \"{STEP.title}\": {STEP.result}.\nIt needs {STEP.needs}.")
    print(f"   The loop on {name} ([{lid}]) reviews as profile {reviewer} and fixes as profile "
          f"{fixer}, and has no adjudicator: when its verdict cap is spent it stops and tells "
          "you. An adjudicator needs no GitHub account. Its ruling comes to you and is kept in "
          "this host's ledger; nothing is posted on the pull request unless you name an "
          f"account for that later (`hermes dk set --loop {lid} --adjudicator-login LOGIN`).")
    if not _yes("Add an adjudicator to it?" if later else "Continue?"):
        return declined(args, loop, "adjudicator", "an adjudicator", _PROFILE) if later else (
            start_declined.said_no(loop, "adjudicator") or _stop(lid))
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
    has, differs = _in_place(lid, seen, profile)
    if code:
        _unfinished_set(code, has, differs, lid, name, profile)
        return code
    if differs:
        print(f"\nset finished, but the loop is not the one this step asked for: {differs}. "
              f"Nothing more was changed; see `hermes dk status --loop {lid}`.")
        return 1
    held = start_fix_paused.unless_armed(lid, "reviews, fixes and rules")
    print(f"\nThe adjudicator is in place: when a pull request spends its verdict cap, profile "
          f"{profile} rules and the ruling comes to you. To turn it off: `hermes dk set --loop "
          f"{lid} --adjudicator off`." + (f" {held}" if held else ""))
    return 0
