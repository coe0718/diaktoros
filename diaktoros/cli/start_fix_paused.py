"""What is said of a loop's reviews once its fixer is in place, by whether it is paused (#3124).

The fix step is also offered for a loop found here on a later run (``start_fix_later``), and
``setup --add-fixer`` runs on any loop, so the loop may be paused. A paused loop reviews
nothing and fixes nothing, pushes on or off, so that is said, with the command that arms it,
in place of a review that will not come. A pause flag that cannot be read is said to be
unknown, never taken as armed (#1599).
"""
from __future__ import annotations

from .. import app_ingress, config
from .. import state as state_mod


def _paused(lid: str) -> bool | None:
    """Whether loop ``lid`` is paused; ``None`` when it or its flag cannot be read."""
    try:
        loop = config.load_id(lid)
    except config.ConfigError:
        return None
    return app_ingress.pause_flag(state_mod.state_for(loop))


def unless_armed(lid: str, what: str) -> str:
    """"" for an armed loop; else that it does ``what`` nothing until it is armed, and how, as
    sentences of their own: a call site puts them after its own, never joined to it (#3138)."""
    paused, arm = _paused(lid), f"`hermes dk arm --loop {lid}`"
    if paused is False:
        return ""
    if paused:
        return f"The loop is paused: it {what} nothing until you arm it with {arm}."
    return (f"Whether the loop is paused cannot be read. A paused loop {what} nothing until it "
            f"is armed: `hermes dk status --loop {lid}` says whether it is, and {arm} arms it.")


def after(lid: str, login: str, on: bool) -> str:
    """The fix step's sentence after its pushes question: ``on`` when they were turned on."""
    held = unless_armed(lid, "reviews and fixes" if on else "reviews")
    if not held:
        return (f"Fixer pushes are on. Open a pull request as {login} and the loop reviews it, "
                "fixes what the review asks for and reviews again." if on else
                "Fixer pushes stay off, and the loop goes on only reviewing.")
    return f"Fixer pushes {'are on' if on else 'stay off'}. {held}"
