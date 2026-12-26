"""The finish step on the desktop Set up page (#3378): where each loop stands on it, and the
``hermes dk start`` command that gives one loop what it lacks.

Like the rest of that page it is a guide. It takes no token (this step asks for none), runs
nothing, and holds no rule of its own: which parts a loop lacks, whether the terminal would
offer one, and whether an answer is an answer are the terminal's (``start_finish``,
``start_declined``, ``wizard_steps``, ``wizard_finish``).
"""
from __future__ import annotations

import shlex

from . import config, wizard_finish, wizard_steps
from .desktop_api import BadRequest, NotFound

# The asks of each part, by the name ``start_declined`` keeps a no under.
PARTS = {"adjudicator": wizard_steps.FINISH.asks, "triage": wizard_finish.TRIAGE.asks}
TAKEN = ("{name} is {whose} profile. The adjudicator rules between the reviewer and the fixer, "
         "so it runs as neither's")
DECLINED = ("you said no to this for this loop, so the wizard does not ask again by itself. "
            "Name its profile here and the command will ask")
UNREACHED = ("the wizard does not offer that loop a part of this step: it has all of it, has no "
             "fixer yet, or is one of two loops of its repository")


def asks() -> list[dict]:
    """The step's asks as the page is sent them: every part's, each saying whose it is."""
    return [{"key": ask.key, "flag": ask.flag, "question": ask.question, "why": ask.why,
             "secret": ask.secret, "optional": ask.optional, "listed": ask.listed, "part": part}
            for part, found in PARTS.items() for ask in found]


def where(loop: dict) -> dict:
    """Where ``loop`` stands on the finish step (#3378), by the terminal's own answers: the
    parts it lacks, and whether ``hermes dk start`` would offer it one (``start``), was told no
    to all of them (``declined``), or cannot reach it, as with two loops of one repository
    (``hand``). A loop with no fixer is not at this step yet, and lacks nothing here.

    Whether the terminal can reach the loop is asked first and of every part, a part told no
    included: a kept no says nothing about that, and a loop it cannot reach has no command and
    no boxes whatever was declined (#3452 F1). ``finish_declined`` is told only for a loop it
    can reach, where naming the part's profile is the way to be asked again."""
    from .cli import start_declined, start_finish
    # The page's own parts: webhooks is the terminal's alone until the page shows it (#3378).
    lacks = [part for part in PARTS
             if config.has_fixer(loop) and not (loop.get(part) or {}).get("route")]
    # ``unfinished`` answers only for the one loop of a repository, so its answer is this loop's.
    reached = all(start_finish.unfinished(loop["repo"], part) for part in lacks)
    kept = [part for part in lacks if reached and start_declined.has(loop, part)]
    way = ("" if not lacks else "hand" if not reached else
           "declined" if kept == lacks else "start")
    return {"finish_lacks": lacks, "finish_declined": kept, "finish_way": way, "finish_command":
            f"hermes dk start --repo={shlex.quote(loop['repo'])}" if way == "start" else ""}


def state(loops: list, earlier_next: bool) -> str:
    """The finish step's badge: next only where the terminal would offer a part and no earlier
    step is next; "declined" when parts are missing only where the person said no."""
    ways = {loop["finish_way"] for loop in loops if loop["fixer"]}
    if not any(loop["fixer"] for loop in loops):
        return "later"
    if "start" in ways:
        return "later" if earlier_next else "next"
    return "blocked" if "hand" in ways else "declined" if "declined" in ways else "done"


def command_view(loop_id: object, given: object) -> dict:
    """``given`` checked as answers to the parts the loop ``loop_id`` lacks, and the command
    that runs the wizard for that loop with them. As ``desktop_setup.command_view``: ``problems``
    says what is wrong with each answer, and the command is "" while any is."""
    from . import desktop_setup
    found, _unreadable = config.readable_loops()
    loop = next((one for one in found if one["id"] == loop_id), None) if isinstance(loop_id, str) else None
    if loop is None:
        raise NotFound("no loop here by that id")
    stands = where(loop)
    if stands["finish_way"] not in ("start", "declined"):
        raise BadRequest(UNREACHED)
    lacks = stands["finish_lacks"]
    mine = tuple(ask for part in lacks for ask in PARTS[part])
    answers, problems = desktop_setup.checked(mine, given)
    taken = {config.seat_profile(loop, "reviewer"): "the reviewer's",
             config.seat_profile(loop, "fixer"): "the fixer's"}
    name = answers.get("adjudicator_profile")
    if name in taken:                   # the terminal's rule (start_finish._profile), said here
        problems["adjudicator_profile"] = TAKEN.format(name=name, whose=taken[name])
        del answers["adjudicator_profile"]
    # A part told no is asked about again only when one of its flags is given. With none
    # given, and nothing else the terminal would offer, the command would ask nothing.
    asked = {part for part in lacks if any(ask.key in answers or ask.key in problems
                                           for ask in PARTS[part])}
    if stands["finish_way"] == "declined" and not asked:
        problems[PARTS[lacks[0]][0].key] = DECLINED
    flags = [f"{ask.flag}={shlex.quote(answers[ask.key])}" for ask in mine if ask.key in answers]
    start = f"hermes dk start --repo={shlex.quote(loop['repo'])}"
    return {"step": "finish", "loop": loop["id"], "problems": problems,
            "profiles": desktop_setup._profiles(answers),
            "command": "" if problems else " ".join([start, *flags]), "terminal": []}
