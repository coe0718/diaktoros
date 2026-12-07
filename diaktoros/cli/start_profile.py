"""A reviewer profile that does not exist yet, or has no model: Hermes makes it, at the keyboard
(#2857).

A profile is Hermes's. The wizard does not write one, or any file in one: when the profile it
was given cannot review, it offers to run Hermes's own commands for it,

    hermes profile create NAME        (only when there is no such profile)
    hermes -p NAME model              (Hermes's picker for a provider and a model)

shows each before it runs, and hands it the terminal. The only thing passed is the name, and
only a name that cannot be read as an option. Whatever the person types into those commands (a
key, a login) goes to Hermes and is never seen here: nothing of theirs is captured.

Both commands need a person at a terminal, so this is offered only when the wizard is asking
questions. Whether the profile can review afterwards is not judged here: the caller asks Hermes
for its model again, the same way it did before.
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


def set_up(name: str) -> bool:
    """Offer Hermes's commands for ``name`` and run them when the person agrees. True when each
    one ran and exited 0; otherwise False, after saying what to run by hand."""
    if not NAME.fullmatch(name):
        print("   A profile's name is lowercase letters, digits, - and _, starting with a letter "
              "or digit.")
        return False
    steps = [f"hermes {' '.join(step)}" for step in commands(name)]
    later = f"   Then run `hermes dk start` again. By hand: {'; then '.join(steps)}"
    hermes = cli_common._hermes_bin()
    if hermes is None:
        print("   There is no `hermes` on PATH here to run that with.\n" + later)
        return False
    doing = "create it and choose its model" if len(steps) == 2 else "choose its model"
    print(f"   Hermes can {doing} now: {'; then '.join(steps)}\n"
          "   What you type there goes to Hermes. Diaktoros does not see it or keep it.")
    if input("   Run that now? [Y/n]: ").strip().lower() not in ("", "y", "yes"):
        print(later)
        return False
    for step, shown in zip(commands(name), steps):
        print(f"\n   $ {shown}", flush=True)
        if subprocess.run([hermes, *step], check=False).returncode != 0:
            print(f"\n   `{shown}` did not finish.\n" + later)
            return False
    print()
    return True
