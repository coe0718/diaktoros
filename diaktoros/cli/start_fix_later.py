"""The wizard's "fix" step on a later run: a loop that is already here and only reviews (#3107).

The step is offered in the run that installed the loop (``start_fix.offer``). Someone who
stopped there and comes back had no way to it but ``setup --add-fixer`` by hand, with a token
file and a profile of their own making. So once the repository is known, and before anything
else is asked, the wizard looks for such a loop and offers the step for it.

The wizard never installs over a loop that is there, and changes one only after showing it
and a yes. What is shown is the loop as it is on disk, and the config file read for that is
what ``setup --add-fixer`` is then bound to (``as_seen``): the fixer goes onto the loop that
was shown, or nowhere.

It skips the first token and the ``try`` review. Nothing in the step needs the reader's token
(the logins come from the loop), and ``setup --add-fixer`` runs ``doctor`` and ``selftest``.
A no goes on with the wizard as it always went.
"""
from __future__ import annotations

import pathlib

from .. import app_ingress, config
from .. import state as state_mod
from . import as_seen, start_fix
from .start_review import _yes
from .try_output import _line


def reviewing(repo: str) -> tuple[dict, bytes] | None:
    """``(the loop, its config file as read)`` when this host has exactly one loop for
    ``repo`` and it is one the step can give a fixer: no fixer seat, on the sweep. ``None``
    otherwise, also for a loop that does not load or was being written while it was read."""
    mine = config.loop_ids_for_repo(repo)
    if len(mine) != 1:
        return None
    seen = as_seen.read(mine[0])
    try:
        loop = config.load_id(mine[0])
    except config.ConfigError:
        return None
    if not seen or as_seen.read(mine[0]) != seen:
        return None
    if config.has_fixer(loop) or not config.sweep_ingress(loop) \
            or loop["repo"].lower() != repo.lower():
        return None
    return loop, seen


def _shown(loop: dict, redact) -> tuple[str, str]:
    """``(the loop in a sentence, whose pull requests it reviews)``, as it is on disk."""
    authors = " and ".join(sorted(config.reviewed_authors(loop))) or "nobody"
    reviewer = config.seat_login(loop, "reviewer") or "nobody"
    paused = app_ingress.pause_flag(state_mod.state_for(loop))
    now = {True: "paused", False: "live", None: "in a state that cannot be read"}[paused]
    return (f"This host already has a loop for {_line(redact, loop['repo'])} ([{loop['id']}]) "
            f"that only reviews. It reads GitHub as {loop['read_token']}, reviews as "
            f"{reviewer} the pull requests of {authors}, and is {now}."), authors


def offer(args, repo: str, scratch: pathlib.Path, redact, interactive: bool,
          settings=None) -> int | None:
    """``None`` when there is no such loop, nobody to ask, or the person says no: the wizard
    goes on as it would have. Else the fix step's own exit status, on that loop."""
    found = reviewing(repo) if interactive else None
    if not found:
        return None
    loop, seen = found
    said, authors = _shown(loop, redact)
    step = start_fix.STEP
    print(f"\n   {said}\n   The step after that is \"{step.title}\": {step.result}.\n   It "
          f"needs {step.needs}.")
    if not _yes("Add a fixer to it?"):
        print("   Going on with one review, which changes nothing here.")
        return None
    seats = {"reader": loop["read_token"], "reviewer": config.seat_login(loop, "reviewer"),
             "profile": config.seat_profile(loop, "reviewer"), "seen": seen, "loop": loop["id"]}
    return start_fix.step(args, repo, seats, authors, scratch, redact, settings)
