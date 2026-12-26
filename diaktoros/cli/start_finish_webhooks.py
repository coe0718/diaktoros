"""The finish step's third part at a terminal: GitHub tells the loop at once (#3378).

The loop the wizard makes hears of a pull request from the watchdog's sweep, some minutes
after it happens, and needs no address GitHub can reach. This part moves it onto repository
webhooks, for a person whose Hermes gateway has such an address. A no is a normal answer and
is kept.

It adds no way of its own to do any of it. In order:

    ``set --host ADDRESS --ingress repo-hooks``, bound to the loop that was shown
        (``--if-config``): that loop is moved, or nothing is changed.
    ``apply --hooks``, which creates the loop's webhooks, paused.
    ``arm``, which makes them live and has GitHub ping each one.
    Then each ping is read back, and one that was not answered by the gateway is a failure
    (``hook_ping.answered``): ``arm`` alone takes a ping nobody saw arrive as a warning.

Any of those failing, or Ctrl-C, undoes what was done: the webhooks this part created are
deleted (never one that was there before: with such a hook on the repository the part does
not start), the loop is set back onto the sweep with its old address, again bound to the loop
as this part left it, and ``apply`` puts its routes back. What could not be undone is said,
with the command for it. Between the move and arming, a minute or less, nothing announces a
pull request; the watchdog's sweep of a loop on webhooks finds what was missed.

Webhooks are managed as an account the loop already has a token for, its reader unless
``--hook-admin`` names another; this part never sees a token, and asking for an admin's here
is not in it yet. A paused loop is not offered the part: arming is what proves the webhooks,
and a person who paused a loop did not ask for it to be started.
"""
from __future__ import annotations

import json
import shlex

from .. import config, gh, hook_ping
from .. import routes, wizard_finish, wizard_steps
from ..doctor import hook_checks
from . import as_seen, start_declined, start_finish, start_fix_paused
from . import common as cli_common
from .start_finish_triage import _answer
from .start_review import _yes
from .try_output import _line

STEP = wizard_finish.WEBHOOKS
_HOST, _ADMIN = STEP.asks
MOVE = "--ingress repo-hooks"


def _by_hand(lid: str, host: str = "https://YOUR-GATEWAY") -> str:
    return f"hermes dk set --loop {shlex.quote(lid)} --host {shlex.quote(host)} {MOVE}"


def _stop(repo: str) -> int:
    print("That is fine: the loop goes on hearing from the watchdog's sweep. When you want "
          f"webhooks: `hermes dk start --repo={shlex.quote(repo)} --webhook-host "
          "https://YOUR-GATEWAY`.")
    return 0


def _ours(loop: dict, hooks: list) -> list:
    """The hooks among ``hooks`` that post to one of this loop's route names, at any address."""
    names = set(cli_common._hook_route_names(loop))
    return [hook for hook in hooks
            if routes.route_name_of(str((hook.get("config") or {}).get("url") or "")) in names]


def _ready(loop: dict, moved: dict, admin: str) -> tuple[set | None, str]:
    """``(the IDs of every hook the repository has now, "")`` when the part may start, else
    ``(None, why not)``. ``moved``: the loop as it would be on webhooks."""
    lid = loop["id"]
    wrong = cli_common.admin_unmapped(loop, admin)
    if wrong:
        return None, wrong
    hooks, error = gh.hooks_read(loop, admin)
    if error:
        return None, (
            f"{admin} cannot read the webhooks of {loop['repo']} ({error}). Managing them takes "
            "an admin of the repository whose token allows it (a fine-grained token: Webhooks, "
            f"read and write). Give {admin}'s token that, or map an admin's token and name the "
            f"account: `hermes dk set --loop {lid} --token LOGIN=/abs/path/to/its/token`, then "
            f"`hermes dk start --webhook-host {moved['host']} --hook-admin LOGIN`")
    mine = _ours(moved, hooks)
    if mine:
        return None, (
            f"{loop['repo']} already has webhooks for this loop's routes "
            f"({', '.join(str(hook.get('id')) for hook in mine)}). This part creates the "
            "webhooks it then answers for, and would delete them to undo itself, so it does "
            f"not start over ones that are there. By hand: `{_by_hand(lid, moved['host'])}`, "
            f"then `hermes dk apply --loop {lid} --hooks` and `hermes dk arm --loop {lid}`")
    return {hook.get("id") for hook in hooks}, ""


def _state(lid: str, before: bytes, host: str) -> str:
    """Where the loop is against the one this part showed: ``"moved"`` (that loop, on webhooks
    at ``host``, nothing else different), ``"as it was"``, ``"other"`` or ``"unknown"``."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid))
    except (ValueError, TypeError, OSError, config.ConfigError):
        return "unknown"
    if now == was:
        return "as it was"
    return "moved" if now == {**was, "host": host, "ingress": "repo-hooks"} else "other"


def _proven(lid: str, admin: str) -> str:
    """"" when every webhook the loop needs is there and its ping was answered; else what is
    not."""
    try:
        loop = config.load_id(lid)
    except config.ConfigError as exc:
        return f"the loop cannot be read ({exc})"
    hooks, error = cli_common._loop_hooks(loop, admin)
    if hooks is None:
        return f"the repository's webhooks cannot be read ({error})"
    if len(hooks) < len(config.hook_roles(loop)):
        return (f"the loop needs {len(config.hook_roles(loop))} webhooks and the repository "
                f"has {len(hooks)} of them")
    silent = [str(hook["id"]) for hook in hooks if not hook_ping.answered(loop, hook["id"], admin)]
    return (f"GitHub's ping of webhook {', '.join(silent)} was not answered by the gateway at "
            f"{loop.get('host')}") if silent else ""


def _undo(lid: str, seen: bytes, host: str, kept: set, admin: str, verb) -> list[str]:
    """Put back what this part did; what could not be, each with its command. The loop is set
    back only while it is the one this part moved, and bound to that (``--if-config``)."""
    left, was = [], json.loads(seen)
    moved = {**was, "host": host, "ingress": "repo-hooks"}
    hooks, error = gh.hooks_read(moved, admin)
    if error:
        left.append(f"the repository's webhooks could not be read ({error}), so none was "
                    f"deleted: see `gh api repos/{was['repo']}/hooks`")
    for hook in _ours(moved, hooks or []):
        if hook.get("id") in kept:
            continue
        _, error = gh.fetch(moved, f"/repos/{was['repo']}/hooks/{hook['id']}", method="DELETE",
                            login=admin)
        if error:
            left.append(f"webhook {hook['id']} was not deleted ({error}): `gh api -X DELETE "
                        f"repos/{was['repo']}/hooks/{hook['id']}`")
    now, old = as_seen.read(lid), [f"--host={was['host']}"] * bool(was.get("host"))
    by_hand = (f"`hermes dk set --loop {lid} "
               + (f"--host {shlex.quote(was['host'])} " if was.get("host") else "")
               + "--ingress sweep`")
    if _state(lid, seen, host) != "moved":
        left.append("the loop is no longer as this part left it, so it was not set back onto "
                    f"the sweep. Look first (`hermes dk status --loop {lid}`), then: {by_hand}")
    elif verb("set", f"--loop={lid}", *old, "--ingress=sweep",
              f"{as_seen.FLAG}={as_seen.digest(now)}"):
        left.append(f"the loop was not set back onto the sweep: {by_hand}")
    elif verb("apply", f"--loop={lid}"):
        left.append(f"its routes were not put back: `hermes dk apply --loop {lid}`")
    return left


def _failed(lid: str, name: str, what: str, left: list[str]) -> int:
    print(f"\nWebhooks were not set up: {what}.")
    if left:
        print("Undoing it did not finish. Still to do, in this order:\n   "
              + "\n   ".join(left) + f"\nThen check: `hermes dk doctor --loop {lid}`.")
    else:
        print("It was undone: the webhooks this part created are deleted and the loop on "
              f"{name} hears from the watchdog's sweep again, as before. A pull request opened "
              "in the last few minutes may need a review requested to be seen. Nothing was "
              "saved.")
    return 1


def _move(args, loop: dict, seen: bytes, host: str, admin: str, kept: set, name: str) -> int:
    from . import setup_command
    lid, verb = loop["id"], setup_command._verb
    flag = [] if admin == loop.get("read_token") else [f"--admin-token={admin}"]
    args.dk_loop = lid                    # from here an interrupt has a changed loop to speak of
    code = verb("set", f"--loop={lid}", f"--host={host}", "--ingress=repo-hooks",
                f"{as_seen.FLAG}={as_seen.digest(seen)}")
    at = _state(lid, seen, host)
    if at != "moved":
        print(f"\nWebhooks were not set up: `set` {'did not finish' if code else 'finished'} "
              f"(exit {code}), and what it said is above. "
              + ("The loop is as it was; nothing was changed." if at == "as it was" else
                 "The loop is not the one this part showed you, so nothing more was done here. "
                 f"Look before running anything again: `hermes dk status --loop {lid}`."))
        return code or 1
    was = json.loads(seen)
    try:
        what = (f"`set` did not finish (exit {code})" if code else
                "`apply --hooks` could not create them" if verb("apply", f"--loop={lid}", "--hooks", *flag) else
                "`arm` could not make them live, or the gateway refused GitHub's ping"
                if verb("arm", f"--loop={lid}", *flag) else _proven(lid, admin))
    except KeyboardInterrupt:
        print("\nInterrupted: undoing the move to webhooks.")
        _failed(lid, name, "it was interrupted", _undo(lid, seen, host, kept, admin, verb))
        raise
    if what:
        return _failed(lid, name, what, _undo(lid, seen, host, kept, admin, verb))
    print(f"\nWebhooks are in place: GitHub tells the loop on {name} of a pull request when it "
          f"happens, at {host}, and each webhook's ping was answered. The watchdog's sweep "
          f"still catches what a webhook misses. To go back: `hermes dk set --loop {lid} "
          + (f"--host {shlex.quote(was['host'])} " if was.get("host") else "")
          + "--ingress sweep`, then delete the webhooks on the repository's settings page.")
    return 0


def offer(args, repo: str, redact, interactive: bool, settings=None,
          later: bool = False) -> int | None:
    """``None`` when there is no loop here on the sweep to move, nobody to ask, the loop is
    paused, or (on a later run) a no. Else 0 when the person declines or the webhooks are in
    place and proven, 2 when it could not start, 1 when it failed and was undone."""
    found = start_finish.unfinished(repo, STEP.key) if interactive else None
    if not found:
        return None
    loop, seen = found
    if start_finish.kept_no(args, loop, STEP.key, STEP.asks, later):
        return None
    lid, name = loop["id"], _line(redact, loop["repo"])
    if start_fix_paused._paused(lid) is not False:
        if getattr(args, _HOST.key, ""):
            print(f"\n{_HOST.flag}: the loop on {name} is paused, and setting up webhooks would "
                  f"start it. Arm it first: `hermes dk arm --loop {lid}`.")
        return None
    print(f"\nAnother part of \"{start_finish.STEP.title}\", if you want it: {STEP.title.lower()}."
          f"\nIt needs {STEP.needs}.")
    print(f"   The loop on {name} ([{lid}]) hears of a pull request from the watchdog's sweep, "
          "some minutes after it happens. With webhooks GitHub tells it at once. That takes an "
          "address GitHub can reach your Hermes gateway at from the internet; without one, "
          "say no: the sweep needs none and loses nothing but the minutes.")
    if not _yes("Set up webhooks?"):
        return start_finish.declined(args, loop, STEP.key, "webhooks", _HOST) \
            if later else (start_declined.said_no(loop, STEP.key) or _stop(loop['repo']))
    print(f"\n{STEP.title}")
    host = _answer(args, _HOST)
    admin = getattr(args, _ADMIN.key, "") or str(loop.get("read_token") or "")
    if not host or wizard_steps.problem(_ADMIN, admin):
        if host:
            print(f"   {_ADMIN.flag}: {wizard_steps.problem(_ADMIN, admin)}.")
        return 2
    host = config.webhook_host(host, required=True)
    kept, wrong = _ready(loop, {**loop, "host": host, "ingress": "repo-hooks"}, admin)
    if kept is None:
        print(f"   {wrong}.\nNothing was changed.")
        return 2
    listening, how = hook_checks.gateway_reachable(host)
    print(f"\n   This moves the loop on {name} onto webhooks: its address becomes {host}, "
          f"{_line(redact, admin)} creates the loop's webhooks on the repository, and GitHub "
          "pings each one. If a ping is not answered, all of it is undone and the loop stays "
          "on the sweep. " + ("" if listening else
                              f"From this host nothing answers at that address ({how}); it may "
                              "still answer GitHub, and the ping is what finds out. "))
    if not _yes("Move the loop onto webhooks?"):
        return _stop(loop['repo'])
    return _move(args, loop, seen, host, admin, kept, name)
