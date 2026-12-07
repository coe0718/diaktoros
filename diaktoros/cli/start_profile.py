"""A reviewer profile that does not exist yet, or has no model: Hermes makes it, at the keyboard
(#2857).

A profile is Hermes's. The wizard does not write one, or any file in one: when the profile it
was given cannot review, it offers to run Hermes's own commands for it,

    hermes profile create NAME        (only when there is no such profile)
    hermes -p NAME model              (Hermes's picker for a provider and a model)

shows each before it runs, and hands it the terminal (the child inherits this process's stdin,
stdout and stderr: nothing is piped or captured). The only thing passed is the name, and only a
name that cannot be read as an option. Whatever the person types into those commands (a key, a
login) goes to Hermes and is never seen here.

What is run is exactly what was shown and agreed to: the commands are worked out once.

Both commands need a person at a terminal, so this is offered only when the wizard is asking
questions. Whether the profile can review afterwards is not judged here: the caller asks Hermes
for its model again, the same way it did before.

Where profiles live. Diaktoros looks for a profile under ``$HERMES_HOME/profiles`` (the launch
profile *is* the Hermes home, ``config.profile_dir``). Hermes, started from a named profile
(``hermes -p X dk start``), has ``$HERMES_HOME`` at ``<root>/profiles/X`` and makes profiles
under ``<root>/profiles``. The two then disagree, and a profile Hermes made would not be the
one Diaktoros reads. So nothing is offered from a named launch profile, and after a create the
profile is looked for where Diaktoros reads it before anything else is run.
"""
from __future__ import annotations

import re
import subprocess

from .. import config
from . import common as cli_common

NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}\Z")     # Hermes: "lowercase, alphanumeric"


def commands(name: str) -> list[list[str]]:
    """Hermes's arguments for what ``name`` still needs, in the order they are run."""
    pick = ["model"] if name == "default" else ["-p", name, "model"]
    return [pick] if config.profile_exists(name) else [["profile", "create", name], pick]


def _named_launch() -> str:
    """Why Hermes's profiles are not where Diaktoros looks, or ``""``."""
    home = config.home()
    if home.parent.name != "profiles":
        return ""
    return (f"   Diaktoros was started from a named Hermes profile ({home.name}). It looks for "
            f"profiles under {config.profiles_root()}, and Hermes would make this one under "
            f"{home.parent}, so the two would not be the same profile.\n   Start it from the "
            "default profile instead: `hermes dk start`, without `-p`.")


def _run(hermes: str, step: list[str]) -> str:
    """Run one Hermes command with the terminal; ``""``, or why it did not finish."""
    try:
        code = subprocess.run([hermes, *step], check=False).returncode
    except OSError as exc:
        return f"could not be started ({type(exc).__name__})"
    return "" if code == 0 else f"exited with status {code}"


def set_up(name: str) -> bool:
    """Offer Hermes's commands for ``name`` and run them when the person agrees. True when each
    one ran and exited 0; otherwise False, after saying what to run by hand."""
    if not NAME.fullmatch(name):
        print("   A profile's name is lowercase letters, digits, - and _, starting with a letter "
              "or digit.")
        return False
    if nested := _named_launch():
        print(nested)
        return False
    steps = commands(name)                                   # once: what is shown is what runs
    shown = [f"hermes {' '.join(step)}" for step in steps]
    later = f"   Then run `hermes dk start` again. By hand: {'; then '.join(shown)}"
    hermes = cli_common._hermes_bin()
    if hermes is None:
        print("   There is no `hermes` on PATH here to run that with.\n" + later)
        return False
    doing = "create it and choose its model" if len(steps) == 2 else "choose its model"
    print(f"   Hermes can {doing} now: {'; then '.join(shown)}\n"
          "   What you type there goes to Hermes. Diaktoros does not see it or keep it.")
    try:
        agreed = input("   Run that now? [Y/n]: ").strip().lower() in ("", "y", "yes")
    except EOFError:
        print()
        agreed = False
    if not agreed:
        print(later)
        return False
    for step, said in zip(steps, shown):
        print(f"\n   $ {said}", flush=True)
        if why := _run(hermes, step):
            print(f"\n   `{said}` {why}.\n" + later)
            return False
        if step[0] == "profile" and not config.profile_exists(name):
            print(f"\n   Hermes made profile {name}, but not under {config.profiles_root()}, "
                  "where Diaktoros looks for it. Nothing more was run. If you do not want that "
                  f"profile: `hermes profile delete {name}`.")
            return False
    print()
    return True
