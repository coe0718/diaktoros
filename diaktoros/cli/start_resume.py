"""Where ``hermes dk start`` stopped, kept so the next run can pick up there (#2857).

The wizard can stop short of a review for a reason that takes a while to fix: most often a
reviewer profile that has to be made, or given a model, in Hermes. Run again, it would ask
everything again. So once the pull request has been read, what was answered is kept:

    the repository, the pull request's number, a reviewer profile's name if one was named,
    the step it was on, and when.

Never the token: it is asked for again, every time. Nothing else is kept, and nothing here is
used without being checked like a typed answer, so the file is a convenience and no authority:
the pull request is read again with the token before anything is spent on it.

The file is Diaktoros's own, in its state under the Hermes home, beside its pacing file. It is
not one of Hermes's files, and nothing here writes a profile's configuration. It is removed when the review has been printed (so
a run that finished leaves the home as ``try`` leaves it), when the person says to start over,
when it is a day old, and when it is not exactly what this module writes.

Only a run at the keyboard keeps, offers or removes anything: with ``--yes`` or no terminal
the flags are the answers and the file is not touched. At the keyboard a target given as a
flag is a new one: nothing is offered, and it replaces what was kept once it has been read.
Failing to keep it is not an error: the wizard goes on, and the next run asks again.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import stat
import time

from .. import config, util, wizard_steps
from .try_output import _line

DAY = 24 * 60 * 60
BYTES = 2048                      # far more than the file this writes
STEP = "try"                      # the only step that can stop with answers worth keeping
KEYS = {"version", "step", "repo", "pr", "reviewer_profile", "at"}
FLAGS = ("repo", "pr", "reviewer_profile")      # given as a flag, each is a new target
LONGEST = 200                     # characters of a kept repository or number
NAME_MAX = 255                    # a profile is a directory: no name longer than this is one


def existing_name(name: object) -> bool:
    """Whether ``name`` is one Diaktoros takes for a profile that is there (``Vex.prod`` is).
    That is wider than what Hermes takes for a new one: ``start_profile`` checks that itself,
    before it offers to have Hermes make anything. The only bound on length is the file
    system's own on a directory's name, so no profile that can exist is left out."""
    return (isinstance(name, str) and len(name) <= NAME_MAX
            and bool(config._PROFILE_NAME.fullmatch(name)))


def path() -> pathlib.Path:
    return config.home() / "state" / "diaktoros-start.json"


def forget() -> None:
    """Remove the file. One that is not a file (a directory put there) is left: it is never
    read, and nothing is ever kept over it."""
    with contextlib.suppress(OSError):
        os.unlink(path())


def _read() -> dict | None:
    """The file's contents when it is a small regular file of this user's, never followed."""
    try:
        fd = os.open(path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > BYTES:
            return None
        found = json.loads(os.read(fd, BYTES + 1))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(fd)
    return found if isinstance(found, dict) else None


def _checked(found: dict, now: float) -> dict | None:
    """``found`` as answers, when it is exactly what ``keep`` writes and under a day old."""
    asks = {ask.key: ask for ask in wizard_steps.step(STEP).asks}
    profile, at = found.get("reviewer_profile"), found.get("at")
    if set(found) != KEYS or found["version"] != 1 or found["step"] != STEP:
        return None
    # Whole seconds, compared as integers: any integer JSON can hold is then just out of range.
    if type(at) is not int or not 0 <= int(now) - at < DAY:   # a time ahead of now is not kept
        return None
    if not all(isinstance(found[key], str) and found[key] == found[key].strip()[:LONGEST]
               and not wizard_steps.problem(asks[key], found[key]) for key in ("repo", "pr")):
        return None
    if profile != "" and not existing_name(profile):
        return None
    answers = {"repo": found["repo"], "pr": found["pr"]}
    return {**answers, "reviewer_profile": profile} if profile else answers


def peek(now: float | None = None) -> dict | None:
    """The kept answers ``load`` would give, read only: a file that is old or not this module's
    is ``None`` and stays where it is (the desktop page reads; only a terminal run removes)."""
    found = _read() if os.path.lexists(path()) else None
    return _checked(found, time.time() if now is None else now) if found else None


def load(now: float | None = None) -> dict | None:
    """The kept answers, or ``None`` after removing a file that is old or not this module's."""
    answers = peek(now)
    if answers is None and os.path.lexists(path()):
        forget()
    return answers


def keep(answers: dict, interactive: bool) -> None:
    """Keep the target in ``answers`` (it has been read with the token), and the profile's name
    when one was named.

    A name no profile can have is not kept, and then nothing is: a file without it would be
    picked up as "no profile was named", and the launch profile's model would review."""
    if not interactive:
        return
    profile = str(answers.get("reviewer_profile") or "")
    if profile and not existing_name(profile):
        return forget()
    kept = {"version": 1, "step": STEP, "repo": answers["repo"], "pr": answers["pr"],
            "reviewer_profile": profile, "at": int(time.time())}
    try:
        path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        util.atomic_write(path(), json.dumps(kept, sort_keys=True) + "\n")
    except OSError:
        pass


def offer(args, redact, interactive: bool) -> dict:
    """The answers to start from: the kept ones when the person takes them, else none.

    ``saved`` in what is returned marks them as kept ones, so a pull request that can no
    longer be reviewed is asked for again and does not end the run."""
    if not interactive or any(getattr(args, key, "") for key in FLAGS):
        return {}
    kept = load()
    if kept is None:
        return {}
    target = _line(redact, f"{kept['repo']}#{kept['pr']}")
    profile = kept.get("reviewer_profile")
    print(f"\nLast time this stopped before a review of {target}"
          + (f", with reviewer profile {_line(redact, profile)}" if profile else "")
          + ". The token was not kept and is asked for again.")
    try:
        again = input("   Pick up there? [Y/n]: ").strip().lower() in ("", "y", "yes")
    except EOFError:
        print()
        return {}
    if not again:
        forget()
        print("   Forgotten. Starting over.")
        return {}
    return {**kept, "saved": True}


def gone(answers: dict, key: str) -> bool:
    """Whether the pull request that just could not be read was a kept one. It is then dropped
    from ``answers`` to be asked for again; the file is replaced when the new one is read."""
    if not answers.pop("saved", False):
        return False
    answers.pop(key, None)
    print("   That is the pull request kept from last time, so it is asked for again.")
    return True


def again() -> str:
    """The command that runs this launch's wizard again: its own Hermes profile, named, since a
    bare ``hermes dk start`` launches whichever profile is sticky, and what is kept is under this
    launch's home (``path``; #2975, #2978)."""
    home = config.home()
    return f"hermes -p {home.name if home.parent.name == 'profiles' else 'default'} dk start"


def note() -> None:
    """Say what is kept, when a run stops with the file there."""
    if load() is not None:
        print(f"   Kept for a day so `{again()}` can pick up here: the repository, the "
              "pull request's number and a profile's name. Not the token.")
