"""The first-run wizard on the desktop page (#2967): the second face of ``wizard_steps``.

The page takes no GitHub token, and every step after the host check needs one. So it runs no
step. It is the wizard's guide: the steps, where this host is among them, the host check, and
for the next step the exact ``hermes dk start`` command to run in a terminal, built from the
person's answers that are not secret and checked by the same rules the terminal checks with.

Nothing here writes a file, runs a turn, reads GitHub or takes a secret. A token given to it
is refused before anything is read from it, and is in no answer and no log line.
"""
from __future__ import annotations

import pathlib
import re
import shlex
import tempfile

from . import config, wizard_finish, wizard_steps
from .desktop_api import BadRequest, NotFound, _bounded

ANSWER_MAX = 200            # characters of one answer: longer is no repository or number
PROFILE_MAX = 255           # a profile is a directory: the terminal's bound (start_resume.NAME_MAX)


def _longest(key: str) -> int:
    """The most characters the answer ``key`` may have. An answer is never cut to fit: a
    shortened profile name is another profile's name."""
    return PROFILE_MAX if key.endswith("_profile") else ANSWER_MAX
_LADDER = ("try", "review", "fix")      # the steps one `hermes dk start` walks, in order
SECRET = "a token is never given to this page: the terminal asks for it, and shows it to no one"
# What a token or a key pasted into the wrong box looks like, also cut short: a known prefix,
# or one long unbroken run. An answer like that is refused and never sent back: a command
# holding it would be copied into a shell's history and a process's arguments (#3282 F1).
_CREDENTIAL = re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_|sk-[A-Za-z0-9_-]{16,})"
                         r"|bearer\s|[A-Za-z0-9_+=-]{40,}", re.I)
CREDENTIAL = ("this looks like a token or a key, which this page never takes. It was not kept; "
              "if it was one, treat it as shown to this page and replace it")
# A profile's name may have that shape too (40 plain characters and up), and that a profile of
# the name is there does not make an answer a name: a key can be given the name of a profile, and
# an answer taken is an answer sent back and put in a command. So the page takes neither, and
# says where such a name is taken: the terminal, which shows a name to the person who typed it.
# Said of a target typed here while the terminal holds kept answers that this page withholds.
RESUME = ("the terminal kept answers from a run that stopped, and one of them is not shown on this "
          "page. A command that names a repository or a pull request starts again without them. Run "
          "`hermes dk start` with no flags in a terminal: it offers what it kept. To start afresh on "
          "purpose, name the reviewer profile here as well, or another repository")
CREDENTIAL_NAME = (CREDENTIAL + ". If it is the name of a profile, run `hermes dk start` in a "
                   "terminal, which takes a name this page cannot tell from a key")
# What to run for a loop that only reviews, by where it stands (#3285). `hermes dk start`
# offers the fixer only to the one loop of a repository, on the sweep; `setup --add-fixer`
# takes any loop on the sweep by its id; a loop not on the sweep has to move there first.
_FIXER_WAY = {"start": "hermes dk start --repo={repo}",
              "setup": "hermes dk setup --add-fixer --id={id}",
              "sweep": "hermes dk set --loop={id} --ingress=sweep"}


def _finish(loop: dict) -> dict:
    """Where ``loop`` stands on the finish step (#3378), by the terminal's own answers: the
    parts it lacks, and whether ``hermes dk start`` would offer it one (``start``), was told no
    to all of them (``declined``), or cannot reach it, as with two loops of one repository
    (``hand``). A loop with no fixer is not at this step yet, and lacks nothing here."""
    from .cli import start_declined, start_finish
    lacks = [part for part in start_declined.PARTS
             if config.has_fixer(loop) and not (loop.get(part) or {}).get("route")]
    kept = [part for part in lacks if start_declined.has(loop, part)]

    # ``unfinished`` answers only for the one loop of a repository, so its answer is this loop's.
    offered = [part for part in lacks
               if part not in kept and start_finish.unfinished(loop["repo"], part)]
    way = ("" if not lacks else "start" if offered else
           "declined" if kept == lacks else "hand")
    return {"finish_lacks": lacks, "finish_way": way, "finish_command":
            f"hermes dk start --repo={shlex.quote(loop['repo'])}" if way == "start" else ""}


def _finish_state(loops: list, earlier_next: bool) -> str:
    """The finish step's badge: next only where the terminal would offer a part and no earlier
    step is next; "declined" when parts are missing only where the person said no."""
    ways = {loop["finish_way"] for loop in loops if loop["fixer"]}
    if not any(loop["fixer"] for loop in loops):
        return "later"
    if "start" in ways:
        return "later" if earlier_next else "next"
    return "blocked" if "hand" in ways else "declined" if "declined" in ways else "done"


def _asks(step_key: str) -> tuple:
    """The asks of ``step_key`` and of the steps before it on the ladder: one command walks
    them all, so an answer to an earlier step is a flag of the same command."""
    if step_key not in _LADDER:
        raise NotFound(f"that step takes no answers: {', '.join(_LADDER)} do")
    return tuple(ask for key in _LADDER[:_LADDER.index(step_key) + 1]
                 for ask in wizard_steps.step(key).asks)


def _profile(name: str) -> dict:
    """Whether the Hermes profile ``name`` is there, and Hermes's own commands that make it
    when it is not: the ones the terminal shows and offers to run (``start_profile``). One that
    is there may have a name Hermes would not give a new one (``Vex.prod``), and the terminal
    takes it (``start_resume.existing_name``), so that is asked first; ``valid`` is then whether
    the name is there or could be made. A name that cannot be a profile's is asked about
    nowhere, so this probes no other path."""
    from .cli import start_profile, start_resume
    exists = start_resume.existing_name(name) and config.profile_exists(name)
    valid = exists or bool(start_profile.NAME.fullmatch(name))
    return {"name": name, "valid": valid, "exists": exists,
            "commands": ["hermes " + " ".join(step) for step in start_profile.commands(name)]
            if valid and not exists else []}


def _profiles(answers: dict) -> dict:
    """Each profile named in ``answers``, or none when where profiles live cannot be told (a
    named launch profile, #2944): then nothing is said of them, not that they are missing."""
    try:
        return {key: _profile(value) for key, value in answers.items()
                if key.endswith("_profile")}
    except config.ConfigError:
        return {}


def setup_view() -> dict:
    """The steps as the terminal has them, the loops here, what the terminal kept from a run
    that stopped, and which step is next. A loop's fixer is read from its own file."""
    from .cli import start_fix_later, start_resume
    found, _unreadable = config.readable_loops()
    loops = []
    for loop in found:
        # Whether the terminal would offer this loop its fixer is the terminal's own answer.
        way = "" if config.has_fixer(loop) else (
            "start" if start_fix_later.reviewing(loop["repo"]) else
            "setup" if config.sweep_ingress(loop) else "sweep")
        loops.append({"id": loop["id"], "repo": loop["repo"], "fixer": not way, "fixer_way": way,
                      "fixer_command": _FIXER_WAY[way].format(
                          id=shlex.quote(loop["id"]), repo=shlex.quote(loop["repo"])) if way else "",
                      **_finish(loop)})
    kept = start_resume.peek() or {}       # read only: the terminal's `load` removes a stale file
    ways = {loop["fixer_way"] for loop in loops}
    # The fixer rung is next only where `hermes dk start` reaches it. A loop it cannot reach
    # is "blocked", with its own command; one loop with a fixer does not finish another's.
    state = {"preflight": "check", "loop": "other",
             "try": "done" if loops else "next", "review": "done" if loops else "later",
             "fix": "next" if "start" in ways else "blocked" if ways - {""} else
                    "done" if loops else "later"}
    state["finish"] = _finish_state(loops, "next" in state.values())
    shown, withheld = _kept(kept)
    # The finish step's parts after the adjudicator are steps of their own (``wizard_finish``);
    # on the page they are what that one step needs.
    more = "".join(f"; for {part.title.lower()}: {part.needs}" for part in wizard_finish.PARTS)
    steps = [dict(step, state=state[step["key"]], needs=step["needs"] + (
        more if step["key"] == "finish" else "")) for step in wizard_steps.describe()]
    return {"steps": steps,
            "next": next((key for key in (*_LADDER, "finish") if state[key] == "next"), ""),
            "loops": loops,
            "kept": shown, "withheld": withheld, "profiles": _profiles(shown)}


def _kept(kept: dict) -> tuple[dict, bool]:
    """(the answers the terminal kept that the page shows, whether any is withheld). An answer
    is shown whole or not at all, and the answers are shown together or not at all: a repository
    and pull request shown without the reviewer profile kept with them would build a command
    that starts that review afresh, as whoever the launch profile is (#3373 F7)."""
    mine = {key: kept[key] for key in ("repo", "pr", "reviewer_profile") if kept.get(key) not in (None, "")}
    fit = all(isinstance(text, str) and len(text) <= _longest(key) and text.isprintable()
              and text == text.strip() and not _CREDENTIAL.search(text) for key, text in mine.items())
    return (mine, False) if fit else ({}, True)


def preflight_view() -> dict:
    """The terminal's step 0: whether this host can run a sandboxed turn, each thing missing
    with its fix, and the runtimes a turn here would have."""
    from .cli import try_command, try_runtimes
    redact = try_command.redactor()

    def line(text: object) -> str:
        return _bounded(redact(str(text or "")), 400)
    with tempfile.TemporaryDirectory(prefix="dk-setup-") as scratch:
        settings, failed = try_command.host_check(pathlib.Path(scratch), redact)
        runtimes = [] if failed else [text.strip() for text in try_runtimes.host(settings, redact)]
    return {"ready": not failed, "runtimes": [line(text) for text in runtimes],
            "missing": [{"name": line(name), "detail": line(detail), "fix": line(fix)}
                        for name, detail, fix in failed]}


def command_view(step_key: object, given: object) -> dict:
    """``given`` checked as answers up to ``step_key``, and the command that runs the wizard
    with them. ``problems`` says what is wrong with each; the command is "" while any is.
    An answer left out is no problem: the terminal asks for whatever its flags do not give.
    ``terminal`` is what the command will still ask for there: the tokens, which this page
    never takes. ``profiles`` says of each profile named whether Hermes has it, and how it is
    made when not."""
    asks = _asks(str(step_key or ""))
    if not isinstance(given, dict):
        raise BadRequest("answers must be an object of the step's own keys")
    by_key = {ask.key: ask for ask in asks}
    for key in given:
        if key not in by_key:           # said without the key: it is the caller's text
            raise BadRequest("one of those is not an answer this step takes")
        if by_key[key].secret:
            raise BadRequest(SECRET)
    answers, problems = {}, {}
    for ask in asks:
        text = given.get(ask.key)
        if text in (None, ""):                  # a secret is never here: refused above
            continue
        if not isinstance(text, str) or len(text) > _longest(ask.key) or not text.isprintable():
            problems[ask.key] = f"one line of at most {_longest(ask.key)} characters"
            continue
        if _CREDENTIAL.search(text):
            problems[ask.key] = CREDENTIAL_NAME if ask.key.endswith("_profile") else CREDENTIAL
            continue
        found, wrong = wizard_steps.read(asks, ask, text.strip())
        if wrong:
            problems[ask.key] = wrong
        else:
            answers.update(found)
    # Any target flag stops the terminal offering what it kept (start_resume.FLAGS), a pull
    # request alone included: the repository is then asked for there, and the kept reviewer
    # profile is never offered. Only another repository, or a reviewer named here, is a new start.
    target = [key for key in ("repo", "pr") if key in answers]
    if target and not {"reviewer_profile"} & {*answers, *problems}:
        from .cli import start_resume
        kept = start_resume.peek() or {}
        same = "repo" not in answers or str(kept.get("repo", "")).lower() == answers["repo"].lower()
        if _kept(kept)[1] and same:
            problems[target[0]] = RESUME
    # --flag=value: an answer that begins with a dash is still that flag's value (#3283).
    flags = [f"{ask.flag}={shlex.quote(answers[ask.key])}" for ask in asks if ask.key in answers]
    return {"step": str(step_key), "problems": problems, "profiles": _profiles(answers),
            "command": "" if problems else " ".join(["hermes dk start", *flags]),
            "terminal": [{"question": ask.question, "why": ask.why} for ask in asks if ask.secret]}
