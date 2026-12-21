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
import shlex
import tempfile

from . import config, wizard_steps
from .desktop_api import BadRequest, NotFound, _bounded

ANSWER_MAX = 200            # characters of one answer: longer is no repository, number or name
_LADDER = ("try", "review", "fix")      # the steps one `hermes dk start` walks, in order
SECRET = "a token is never given to this page: the terminal asks for it, and shows it to no one"


def _asks(step_key: str) -> tuple:
    """The asks of ``step_key`` and of the steps before it on the ladder: one command walks
    them all, so an answer to an earlier step is a flag of the same command."""
    if step_key not in _LADDER:
        raise NotFound(f"no step {_bounded(step_key, 40)!r} takes answers: "
                       f"{', '.join(_LADDER)} do")
    return tuple(ask for key in _LADDER[:_LADDER.index(step_key) + 1]
                 for ask in wizard_steps.step(key).asks)


def setup_view() -> dict:
    """The steps as the terminal has them, the loops here, what the terminal kept from a run
    that stopped, and which step is next. A loop's fixer is read from its own file."""
    from .cli import start_resume
    found, _unreadable = config.readable_loops()
    loops = [{"id": loop["id"], "repo": loop["repo"], "fixer": config.has_fixer(loop)}
             for loop in found]
    kept = start_resume.load() or {}
    done = {"review": bool(loops), "fix": any(loop["fixer"] for loop in loops)}
    following = "" if done["fix"] else "fix" if done["review"] else "try"
    fixed = {"preflight": "check", "loop": "other"}     # neither is a rung to be on or past
    return {"steps": [dict(step, state=fixed.get(step["key"]) or (
                          "done" if done.get(step["key"]) else
                          "next" if step["key"] == following else "later"))
                      for step in wizard_steps.describe()],
            "next": following, "loops": loops,
            "kept": {key: _bounded(kept[key], ANSWER_MAX)
                     for key in ("repo", "pr", "reviewer_profile") if kept.get(key)}}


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
    never takes."""
    asks = _asks(str(step_key or ""))
    if not isinstance(given, dict):
        raise BadRequest("answers must be an object of the step's own keys")
    by_key = {ask.key: ask for ask in asks}
    for key in given:
        if key not in by_key:
            raise BadRequest(f"{_bounded(key, 40)!r} is not an answer this step takes")
        if by_key[key].secret:
            raise BadRequest(SECRET)
    answers, problems = {}, {}
    for ask in asks:
        text = given.get(ask.key)
        if text in (None, ""):                  # a secret is never here: refused above
            continue
        if not isinstance(text, str) or len(text) > ANSWER_MAX or not text.isprintable():
            problems[ask.key] = f"one line of at most {ANSWER_MAX} characters"
            continue
        found, wrong = wizard_steps.read(asks, ask, text.strip())
        if wrong:
            problems[ask.key] = wrong
        else:
            answers.update(found)
    flags = [part for ask in asks if ask.key in answers
             for part in (ask.flag, shlex.quote(answers[ask.key]))]
    return {"step": str(step_key), "problems": problems,
            "command": "" if problems else " ".join(["hermes dk start", *flags]),
            "terminal": [{"question": ask.question, "why": ask.why} for ask in asks if ask.secret]}
