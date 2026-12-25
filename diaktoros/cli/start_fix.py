"""The wizard's "fix" step at a terminal: the loop that reviews gets its fixer (#2966).

Offered once the review step has installed and started its loop, in the same run, and on a
later run for a loop that only reviews (``start_fix_later``). It needs a third GitHub account's
token and a second Hermes profile. What gives the loop its fixer seat is
``setup --add-fixer``, and what lets the fixer push is ``fixer-push --enable``: this collects
their answers and adds no second way to do either.

What it says before it asks for anything: the token needs write access, since the fixer
pushes commits; the fixer fixes the pull requests its own account opens, and the person's own
stay review-only; the fixer runs as a profile of its own.

Tokens are the review step's (``start_keys``): one given as a file is used where it is, one
typed is saved mode 0600 only after the person has seen where and said yes. The profile is
Hermes's (``start_profile``): one that is not there is made by Hermes's own commands, at the
keyboard, and no file of a profile is written here.

Fixer pushes are their own question, after the seat is in place and read back, and its answer
to take is no. Until they are on the loop goes on only reviewing, and a paused loop does
neither until it is armed (``start_fix_paused``).
"""
from __future__ import annotations

import json
import pathlib
import shlex

from .. import config, seat_model, try_target, util, wizard_steps
from ..trusted_fetch import FetchDenied
from . import as_seen, start_fix_paused, start_keys, start_loop, start_profile, start_target
from .start_review import _yes
from .try_output import _line

STEP = wizard_steps.step("fix")
_TOKEN, _PROFILE = STEP.asks


def _stop(repo: str, lid: str, redact) -> int:
    print("Stopping here is fine: the loop goes on reviewing, it has no fixer, and no token was "
          "saved by this step. When you want one: `hermes dk setup --add-fixer --repo "
          f"{_line(redact, repo)} --id {lid}`.")
    return 0


def _wrong_fixer(token, repo: str, taken: dict, redact) -> tuple[str, str]:
    """``(login, "")`` when ``token`` can be this loop's fixer, else ``("", why not)``.
    ``taken``: each login the loop already acts as, with what it does there."""
    try:
        login = try_target.login(token, repo)
    except FetchDenied as exc:
        return "", (f"can't tell whose token that is: {_line(redact, try_target.why(exc))}")
    role = taken.get(util.login_key(login))
    if role:
        return "", (f"that is {login}'s token, the account the loop {role}. The fixer is an "
                    "account of its own: it opens the pull requests it fixes, and GitHub lets "
                    "no account review its own")
    wrong = start_target.unwritable(repo, login, token, redact)
    return ("", wrong) if wrong else (login, "")


def _fixer(args, repo: str, taken: dict, scratch: pathlib.Path, redact):
    """``(token file, login)`` of the fixer: the flag's file where it is, else typed and held
    in ``scratch``; ``None`` after saying what is wrong. A flag is not asked again."""
    from . import start_command, try_command
    named = getattr(args, _TOKEN.key, "")
    for _attempt in range(1 if named else start_command.TRIES):
        typed = "" if named else start_command._typed(_TOKEN)
        if not named and not typed:
            print(f"   {_TOKEN.question}: not given. ({_TOKEN.flag})")
            return None
        held = scratch / "fixer"
        held.mkdir(mode=0o700, exist_ok=True)
        token, wrong = try_command.token_file(held, named, typed)
        if token is None:
            print(f"   {_line(redact, wrong)}")
            return None
        redact.add_file(token)
        login, wrong = _wrong_fixer(token, repo, taken, redact)
        if login:
            return token, login
        print(f"   {wrong}")
    return None


def _has_model(name: str, settings) -> bool:
    """Whether Hermes gives ``name`` a model to run the fixer with; says why not."""
    try:
        seat_model.resolve_profile(name, "fixer", settings)
    except seat_model.SeatModelError as exc:
        print(f"   profile {name} cannot run the fixer yet: {exc}")
        return False
    return True


def _ready(name: str, settings, again) -> bool:
    """Whether ``name`` is there with a model, after Hermes was offered whatever it lacked: a
    seat whose profile has no model is found by nothing until its first turn fails."""
    if config.profile_exists(name) and _has_model(name, settings):
        return True
    return (start_profile.set_up(name, again) and config.profile_exists(name)
            and _has_model(name, settings))


def _profile(args, reviewers: str, settings, again="") -> str:
    """The fixer's profile: the flag's, else asked. One that is not there, or has no model, is
    offered to Hermes to make. "" after saying what is wrong."""
    from . import start_command
    named = getattr(args, _PROFILE.key, "")
    for _attempt in range(1 if named else start_command.TRIES):
        name = named or start_command._typed(_PROFILE)
        if not name:
            print(f"   {_PROFILE.question}: not given. ({_PROFILE.flag})")
            return ""
        if name == reviewers:
            print(f"   {name} is the reviewer's profile. The fixer runs as one of its own: a "
                  "loop whose two seats share a profile is refused.")
        elif _ready(name, settings, again):
            return name
    return ""


def _in_place(lid: str, before: bytes, login: str, file: pathlib.Path,
              profile: str) -> tuple[str, bytes]:
    """After ``setup --add-fixer`` returned 0: ``(how the loop differs from the one this step
    confirmed plus the fixer it asked for, or "", the config file that was judged)``.

    ``setup`` keeps a seat that is already there and asks nothing, so its exit status alone
    does not say whose fixer the loop has. And the fixer is the only thing that may have
    changed (review of #3111, F1): ``before`` is the loop the person was shown. Everything is
    judged from one read of the file, whose bytes are what ``fixer-push`` is then bound to."""
    now = as_seen.read(lid)
    try:
        was, raw = json.loads(before or b"{}"), json.loads(now)
        seat = dict(raw["seats"]).pop("fixer", None) or {}
        key, tokens = util.login_key(login), dict(raw["tokens"])
        held = [tokens.pop(name) for name in list(tokens) if util.login_key(name) == key]
        rest = {**raw, "fixers": [], "tokens": tokens,
                "seats": {name: at for name, at in raw["seats"].items() if name != "fixer"}}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return f"it cannot be read ({type(exc).__name__})", now
    wrong = [what for what, bad in (
        ("something other than its fixer has changed since this step showed it to you",
         rest != {**was, "fixers": []}),
        (f"its fixer is {seat.get('login') or 'nobody'}, not {login}",
         util.login_key(seat.get("login") or "") != key),
        (f"it fixes the pull requests of {', '.join(raw['fixers']) or 'nobody'}, not "
         f"{login}'s alone", sorted(util.login_key(name) for name in raw["fixers"]) != [key]),
        (f"its fixer runs as profile {seat.get('profile') or 'none'}, not {profile}",
         seat.get("profile") != profile),
        ("the fixer's token file is not the one this step named", held != [str(file)]),
        ("fixer pushes are already on", raw.get("unattended_fixer_push") is True)) if bad]
    return ", ".join(wrong), now


def _pushes(lid: str, login: str, seen: bytes) -> int:
    """The step's last question, on its own and with no as the answer to take. ``seen``: the
    loop as it was read back; pushes are turned on for that loop or not at all."""
    from . import setup_command
    enable = config.fixer_push_enable_command(lid)
    print(f"\n   The fixer is in place and fixer pushes are OFF, so nothing is fixed yet. "
          f"Turning them on lets the fixer push commits to {login}'s pull requests with nobody "
          "watching. One risk stays, and the command that turns them on makes you name it: a "
          "pull request closed, made a draft or retargeted in the moment between the fixer's "
          "last check and its push can still be pushed to.")
    if not _yes("Turn on fixer pushes now?"):
        print(f"{start_fix_paused.after(lid, login, False)} To turn them on: `{enable}`")
        return 0
    code = setup_command._verb(*enable.split()[2:], f"{as_seen.FLAG}={as_seen.digest(seen)}")
    if code:
        print(f"\nFixer pushes were not turned on; what `fixer-push` said is above. The "
              f"fixer seat is kept. Again: `{enable}`")
        return code
    print(f"\n{start_fix_paused.after(lid, login, True)} To turn them off: "
          f"`{enable.split(' --enable')[0]} --disable`")
    return 0


def offer(args, repo: str, seats: dict, author: str, scratch: pathlib.Path, redact,
          interactive: bool, settings=None) -> int:
    """After the review step's loop is live: what this step needs, then the step if the person
    goes on. 0 when they stop or the seat is in place, 2 when it could not start, else the
    status of the verb that failed.

    ``seats``: as ``step`` takes them."""
    print(f"\nThe next step is \"{STEP.title}\": {STEP.result}.\nIt needs {STEP.needs}.")
    if not interactive or not _yes("Continue?"):
        return _stop(repo, seats.get("loop") or start_loop.loop_id(repo), redact)
    return step(args, repo, seats, author, scratch, redact, settings)


def step(args, repo: str, seats: dict, author: str, scratch: pathlib.Path, redact,
         settings=None) -> int:
    """The step itself, once the person has said to go on: from the review step in the same
    run (``offer``), or for a loop found here on a later one (``start_fix_later``, #3107).

    ``seats``: the loop as it was shown: ``reader`` and ``reviewer`` (their logins),
    ``profile`` (the reviewer's), ``seen`` (its config file as it was read: the loop the person
    was asked about, and the only one this step changes) and ``loop`` (its id, when that is
    not the repository's name). ``author``: whose pull requests it reviews, as said to them."""
    lid, name = seats.get("loop") or start_loop.loop_id(repo), _line(redact, repo)
    print(f"\nStep 3. {STEP.title}")
    print(f"   The fixer pushes commits, so its token needs write access to {name}. It fixes "
          f"the pull requests its own account opens. {author}'s stay review-only: reviewed, "
          "never pushed to.")
    taken = {util.login_key(seats["reader"]): "reads GitHub as",
             util.login_key(seats["reviewer"]): "reviews as"}
    found = _fixer(args, repo, taken, scratch, redact)
    profile = found and _profile(args, seats["profile"], settings,
                                 lambda: start_loop.fixer_again(repo, lid, name))   # #3116
    if not profile:
        return 2
    token, login = found
    file = token.resolve() if scratch.resolve() not in token.resolve().parents \
        else start_keys.destination(login)
    typed = file != token.resolve()
    wrong = typed and start_keys.check(token.read_text().strip(), file)
    if wrong:                             # before the person is asked: a place that is not safe
        print(f"   {wrong}\nNothing was changed and no token was saved.")
        return 2
    print(f"\n   This gives the loop on {name} a fixer: {login}, running as profile {profile}. "
          "Fixer pushes stay off until you turn them on, which is asked next.")
    if typed:
        print(f"   The loop reads its tokens from files, so {login}'s is saved, mode 0600, to "
              f"{file}.")
    if not _yes("Add the fixer?"):
        return _stop(repo, lid, redact)
    wrong = typed and start_keys.save(token.read_text().strip(), file)
    if wrong:
        print(f"   {wrong}\nNothing was changed.")
        return 2
    from . import setup_command
    argv = ["--add-fixer", f"--repo={repo}", f"--id={lid}", f"--fixer={login}",
            f"--fixer-profile={profile}", f"--fixer-token={file}"]
    args.dk_loop = lid                    # from here an interrupt has a changed loop to speak of
    # --if-config: the seat goes onto the loop that was shown, or nowhere (#3111 review, F1).
    # Not in the command the person is shown: theirs is run on the loop as they then find it.
    code = setup_command._verb("setup", "--yes", *argv,
                               f"{as_seen.FLAG}={as_seen.digest(seats['seen'])}")
    if code:
        again = "hermes dk setup " + " ".join(shlex.quote(part) for part in argv)
        print("\nThe fixer was not added, or its checks did not pass; what `setup` said is "
              f"above. Re-running is safe: `{_line(redact, again)}`")
        return code
    differs, seen = _in_place(lid, seats["seen"], login, file, profile)
    if differs:
        print(f"\nsetup finished, but the loop's fixer is not the one this step asked for: "
              f"{differs}. Nothing more was changed; see `hermes dk status --loop {lid}`.")
        return 1
    from . import start_finish            # the next rung, for the loop as it now is (#3378)
    return _pushes(lid, login, seen) or start_finish.offer(args, repo, redact, True, settings) or 0
