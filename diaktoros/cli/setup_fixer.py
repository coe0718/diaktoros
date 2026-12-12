"""``setup``'s questions about the fixer seat, and ``setup --no-fixer`` (#2965).

A loop that only reviews has no fixer to ask about. ``--no-fixer`` asks none of the fixer's
questions and hands ``init`` its own ``--no-fixer``; ``init`` is still what decides what such
a loop may be. A fixer flag beside it is refused here first, before ``setup`` writes the
runtime file or anything else: ``init`` would refuse it too, only later.
"""
from __future__ import annotations

from .. import app_ingress, config
from .. import state as state_mod
from . import seat_flags
from .prompts import _agree, _ask

# ``setup``'s flags that are about a fixer: those with a value, and the switches turned on.
VALUES = ("fixer", "fixer_token", "fixer_profile", "fixer_check")
SWITCHES = ("fix_ci", "fixer_scope_lock", "update_behind", "review_only_update")


def only_reviews(args) -> bool:
    return bool(getattr(args, "no_fixer", False))


def _fixer_flags(args) -> list[str]:
    """The fixer flags this command line set, as they are spelled."""
    seat = tuple(row.dest for row in seat_flags.rows("setup") if row.dest.startswith("fixer_"))
    given = [name for name in dict.fromkeys(VALUES + seat)
             if getattr(args, name, None) not in (None, "")]
    given += [name for name in SWITCHES if getattr(args, name, None) == "on"]
    return ["--" + name.replace("_", "-") for name in given]


def refused(args) -> bool:
    """Whether ``--no-fixer`` stands beside a fixer flag: said, with nothing written."""
    flags = _fixer_flags(args) if only_reviews(args) else []
    if flags:
        print(f"setup refused: --no-fixer installs a loop with no fixer seat, and "
              f"{', '.join(flags)} {'is' if len(flags) == 1 else 'are'} about a fixer: drop one "
              "or the other; nothing written")
    return bool(flags)


def answers(args, d: dict, ask, has_app, interactive: bool) -> tuple[str, str, list[str]]:
    """The fixer's login, its token file ("" for an App or none), and its part of the ``init``
    command line. With ``--no-fixer`` nothing is asked and that part is ``--no-fixer``."""
    if only_reviews(args):
        return "", "", ["--no-fixer"]
    fixer = ask(args.fixer, "fixer GitHub login (the account that pushes fixes)", d["fixer_login"])
    profile = ask(args.fixer_profile, "fixer's Hermes profile", d["fixer_profile"])
    file = "" if has_app(fixer) else ask(
        args.fixer_token, f"token file for {fixer or 'the fixer'}", d["fixer_token_file"])
    fix_ci = args.fix_ci or ("on" if _agree(
        "Give a failed CI check on a fixer's PR to the fixer (needs fixer pushes)?",
        d["fix_ci"], interactive, d["fix_ci"]) else "off")
    check = (args.fixer_check if args.fixer_check is not None else
             _ask("a command the fixer always runs before publishing, the checks CI always runs "
                  "(blank: none)", d["fixer_check"], interactive))
    return fixer, file, [f"--fixer={fixer}", f"--fixer-profile={profile}", f"--fix-ci={fix_ci}",
                         f"--fixer-check={check}"]


def review_only_question(args) -> str:
    if only_reviews(args):
        return ("GitHub logins whose pull requests this loop reviews, comma-separated (it "
                "reviews nobody else's)")
    return ("GitHub logins whose PRs the reviewer reviews but the fixer never touches, "
            "comma-separated (blank: none)")


def live_on_the_sweep(loop: dict) -> bool:
    """Whether ``setup``'s arm step has nothing to ask: a loop on the sweep is armed when it is
    installed (``init`` marks it, #2991), so unless it was paused since it is live already, and
    "not armed, run `arm`" would be wrong. Says so when it is."""
    if not config.sweep_ingress(loop) or app_ingress.paused(state_mod.state_for(loop)):
        return False
    print("   ✅ live already: a loop on the sweep is armed when it is installed, and the "
          "watchdog's next run delivers its pull requests (`hermes dk arm --loop "
          f"{loop['id']} --pause` holds it)")
    return True
