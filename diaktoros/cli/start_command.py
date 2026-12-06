"""``hermes dk start``: the first-run wizard, in a terminal (#2857).

The steps, their questions and what counts as an answer are ``wizard_steps``. This module is the
terminal's face of that list: it prints a step, asks what the step still needs, runs the verb
that does it, and offers the next step only when that one worked. It has no questions of its own.

Every answer is also a flag, so nothing here needs a terminal: with ``--yes`` it never asks, and
stops with the flag that is missing. A token typed at the prompt is not echoed, is never an
argument, and is held only in ``try``'s temporary directory for the run.
"""
from __future__ import annotations

import getpass
import pathlib
import sys
import tempfile

from .. import wizard_steps
from . import try_command


def add_start(sub) -> None:  # noqa: ANN001
    """The ``start`` subcommand's parser: one flag per answer in ``wizard_steps``."""
    cmd = sub.add_parser("start", help="First run: check this host, see one review of a pull "
                                       "request with nothing posted, then choose whether to "
                                       "install a loop")
    for step in wizard_steps.STEPS:
        for ask in step.asks:
            cmd.add_argument(ask.flag, dest=ask.key, default="", help=ask.why)
    cmd.add_argument("--yes", action="store_true",
                     help="ask nothing: take the flags as the answers, and stop after the review")
    cmd.set_defaults(func=cmd_start)


def _typed(ask, interactive: bool) -> str:
    """One answer from the keyboard; "" without a terminal or at end of input."""
    if not interactive:
        return ""
    try:
        if ask.secret:
            return getpass.getpass(f"   {ask.question} (not shown): ").strip()
        return input(f"   {ask.question}: ").strip()
    except EOFError:
        return ""


def _answer(ask, given: str, interactive: bool) -> str | None:
    """A checked answer to ``ask``: the flag's, else typed. ``None`` after saying what is wrong."""
    text = str(given or "").strip() or _typed(ask, interactive)
    wrong = wizard_steps.problem(ask, text)
    if not wrong:
        return text
    if text:
        print(f"   {ask.flag}: {wrong}")
    else:
        print(f"   {ask.question}: not given. {ask.why[:1].upper()}{ask.why[1:]} ({ask.flag})")
    return None


def _ladder() -> None:
    print("hermes dk start: from nothing to a real review, one step at a time. Each step asks "
          "only what it needs, and the next is offered only when it worked.")
    for number, step in enumerate(wizard_steps.STEPS):
        print(f"  {number}. {step.title}: {step.result}.")


def _reviewer(args, settings: dict, redact, interactive: bool):
    """The reviewer's model: from the flag's profile, else the launch profile, else (asked only
    then) one the person names."""
    ask = next(a for a in wizard_steps.step("try").asks if a.key == "reviewer_profile")
    reviewer = try_command.reviewer_for(args.reviewer_profile or "default", settings, redact)
    if reviewer or args.reviewer_profile or not interactive:
        return reviewer
    named = _answer(ask, "", interactive)
    return named and try_command.reviewer_for(named, settings, redact)


def _offer_next(done: str, repo: str, redact, interactive: bool) -> int:
    """After a step worked: what the next needs, and whether to go on. Stopping is exit 0."""
    step = wizard_steps.after(done)
    if step is None:
        return 0
    resume = f"hermes dk {step.verb} --repo {try_command._line(redact, repo)}"
    print(f"\nThat worked. The next step is \"{step.title}\": {step.result}.")
    print(f"It needs {step.needs}.")
    if interactive:
        try:
            go = input("   Continue? [y/N]: ").strip().lower() in ("y", "yes")
        except EOFError:
            go = False
        if go:
            from . import setup_command
            return setup_command._verb(step.verb, "--repo", repo)
    print(f"Stopping here is fine: nothing is installed. When you want it: `{resume}`")
    return 0


def cmd_start(args) -> int:
    """0 when the review was printed (whether or not a loop was then installed), 1 when the turn
    gave none, 2 when a step could not start."""
    interactive = not args.yes and sys.stdin.isatty()
    _ladder()
    redact = try_command.redactor()
    with tempfile.TemporaryDirectory(prefix="dk-try-cmd-") as tmp:
        scratch = pathlib.Path(tmp)
        print(f"\nStep 0. {wizard_steps.step('preflight').title}")
        settings = try_command.host_ready(scratch, redact)
        if settings is None:
            print("Fix the above and run `hermes dk start` again; nothing was asked or changed.")
            return 2
        print("  this host can run a sandboxed turn")

        step = wizard_steps.step("try")
        print(f"\nStep 1. {step.title}. It needs {step.needs}.")
        answers = {}
        for ask in step.asks:
            if ask.secret or ask.optional:
                continue
            answers[ask.key] = _answer(ask, getattr(args, ask.key), interactive)
            if answers[ask.key] is None:
                return 2
        reviewer = _reviewer(args, settings, redact, interactive)
        if not reviewer:
            return 2
        secret = next(ask for ask in step.asks if ask.secret)
        typed = ""
        if not args.token and not try_command.token_file(scratch)[0]:   # no file, no environment
            typed = _answer(secret, "", interactive) or ""
            if not typed:
                return 2
        token, wrong = try_command.token_file(scratch, args.token, typed)
        if token is None:
            print(f"   {try_command._line(redact, wrong)}")
            return 2
        redact.add_file(token)
        print(f"  one reviewer turn on {try_command._line(redact, answers['repo'])}"
              f"#{answers['pr']}. Nothing is posted; nothing is installed.")
        code = try_command.run(redact, repo=answers["repo"], number=int(answers["pr"]),
                               token=token, settings=settings, reviewer=reviewer)
    if code != 0:
        print("The next step is offered once this one has worked.")
        return code
    return _offer_next("try", answers["repo"], redact, interactive)
