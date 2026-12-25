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
import warnings

from .. import wizard_finish, wizard_steps
from . import start_finish, start_fix_later, start_profile, start_resume, start_review
from . import start_target
from . import try_command, try_runtimes


_STEP = wizard_steps.step("try")


def add_start(sub) -> None:  # noqa: ANN001
    """The ``start`` subcommand's parser: one flag per answer in ``wizard_steps``."""
    cmd = sub.add_parser("start", help="First run: check this host, see one review of a pull "
                                       "request with nothing posted, then choose whether to "
                                       "install a loop that reviews")
    for step in (*wizard_steps.STEPS, wizard_steps.FINISH, *wizard_finish.PARTS):
        for ask in step.asks:
            cmd.add_argument(ask.flag, dest=ask.key, default="", help=ask.why)
    cmd.add_argument("--yes", action="store_true",
                     help="ask nothing: take the flags as the answers, and stop after the review")
    cmd.set_defaults(func=cmd_start)


TRIES = 3            # a typo at the keyboard is asked again; a wrong flag is not


def _typed(ask) -> str:
    """One line from the keyboard; "" at end of input.

    A secret is read only if the terminal can be told not to show it. ``getpass`` falls back
    to an echoing read with a warning when it cannot; that warning is made an error here, which
    is raised before anything is read, and the person is told to give the secret another way."""
    try:
        if not ask.secret:
            return input(f"   {ask.question}: ").strip()
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(f"   {ask.question} (not shown): ").strip()
    except getpass.GetPassWarning:
        print(f"\n   This terminal cannot hide what is typed, so the token is not read here. "
              f"Give it as a file ({ask.flag}) or in $GH_TOKEN.")
        return ""
    except EOFError:
        return ""


def _answer(ask, answers: dict, given: str, interactive: bool, also=None) -> bool:
    """Put a checked answer to ``ask`` into ``answers``: the flag's, else typed, asked again on
    a typo (``TRIES`` times in all). False after saying what is wrong.

    ``also(answers as they would become)`` is one more check, "" when it passes. It shares the
    same tries, and an answer it refuses changes nothing in ``answers``."""
    text = str(given or "").strip()
    for _attempt in range(TRIES if interactive and not text else 1):
        text = text or (_typed(ask) if interactive else "")
        found, wrong = wizard_steps.read(_STEP.asks, ask, text)
        if not wrong and also:
            wrong = also({**answers, **found})
        if not wrong:
            for key, value in found.items():     # an address can change an earlier answer
                if answers.get(key) not in (None, value):
                    print(f"   taking {key} {value} from that")
            answers.update(found)
            return True
        if not text:
            print(f"   {ask.question}: not given. {ask.why[:1].upper()}{ask.why[1:]} ({ask.flag})")
            return False
        print(f"   {wrong}" if interactive and not given else f"   {ask.flag}: {wrong}")
        text = ""
    return False


def _ladder() -> None:
    print("hermes dk start: from nothing to a real review, one step at a time. Each step asks "
          "only what it needs, and the next is offered only when it worked.")
    *rungs, whole = wizard_steps.STEPS
    for number, step in enumerate((*rungs, wizard_steps.FINISH)):
        print(f"  {number}. {step.title}: {step.result}.")
    for part in wizard_finish.PARTS:
        print(f"     Then, if you want it, {part.title.lower()}: {part.result}.")
    print(f"  Or all at once, with webhooks: {whole.title.lower()} with `hermes dk {whole.verb}`.")


def _token(args, ask, answers: dict, scratch: pathlib.Path, redact, interactive: bool):
    """The token's file: the flag's, else the environment's, else typed; ``None`` after saying
    what is wrong. What was typed leaves ``answers`` here."""
    if not args.token and not try_command.token_file(scratch)[0]:     # no file, no environment
        if not _answer(ask, answers, "", interactive):
            return None
    token, wrong = try_command.token_file(scratch, args.token, answers.pop("token", ""))
    if token is None:
        print(f"   {try_command._line(redact, wrong)}")
        return None
    redact.add_file(token)
    return token


def _pull(args, ask, answers: dict, token, redact, interactive: bool) -> bool:
    """The pull request, read once with the token before anything is spent on it. At the
    keyboard the open ones are shown first. One the token cannot read is no answer: it is asked
    again like a typo, within the same tries, and leaves the repository as it was."""
    def unread(now: dict) -> str:
        return start_target.unreadable(now["repo"], int(now["pr"]), token, redact)
    if not args.pr and ask.key in answers:          # the repository's address answered it
        wrong = unread(answers)
        if wrong:
            print(f"   {wrong}")
        if not wrong or not start_resume.gone(answers, ask.key):
            return not wrong
    if interactive and not args.pr and not start_target.show_open(answers["repo"], token, redact):
        return False
    return _answer(ask, answers, args.pr, interactive, also=unread)


def _reviewer(args, answers: dict, settings: dict, redact, interactive: bool):
    """The reviewer's model: from the flag's profile, else the launch profile, else (asked only
    then) one the person names, or named last time. A profile that was named is in
    ``answers`` (the flag's from the start, so nothing is ever kept without it), and kept. A named one that cannot review yet (not there, or no model) is
    offered to Hermes to make."""
    ask = next(a for a in _STEP.asks if a.key == "reviewer_profile")
    asking = interactive and not args.reviewer_profile
    reviewer = None if asking and answers.get(ask.key) else try_command.reviewer_for(
        args.reviewer_profile or "default", settings, redact, asking=asking)
    if reviewer or not asking:
        return reviewer
    for _attempt in range(TRIES):
        if not answers.get(ask.key) and not _answer(ask, answers, "", interactive):
            return None
        start_resume.keep(answers, interactive)
        reviewer = try_command.reviewer_for(answers[ask.key], settings, redact, asking=True)
        if not reviewer and start_profile.set_up(answers[ask.key]):    # Hermes's own commands
            reviewer = try_command.reviewer_for(answers[ask.key], settings, redact, asking=True)
        if reviewer:
            return reviewer
        answers.pop(ask.key)             # not this one: the next try asks
    return None


def cmd_start(args) -> int:
    """0 when the review was printed and the person stopped there or a loop was then installed,
    1 when the turn gave none, 2 when a step could not start, 130 when it was interrupted; the
    review step's own failure is ``setup``'s exit status."""
    stopped = False
    try:
        code = _start(args, not args.yes and sys.stdin.isatty())
    except KeyboardInterrupt:
        stopped, code = True, 130
    if code and not args.yes and sys.stdin.isatty():
        start_resume.note()              # what a run that stopped short left for the next
    if stopped:
        print("\n" + _stopped(getattr(args, "dk_loop", "")))
    return code


def _stopped(lid: str) -> str:
    """What an interrupt leaves. Once the review step has begun installing its loop, nothing
    here can say what is there (review of #3111, F3): the loop may be installed, live and
    reviewing, with or without a fixer. So it says where to look, and no more."""
    if not lid:
        return "Stopped. Nothing was posted to GitHub, and nothing was installed by this command."
    return (f"Stopped. This command had begun installing or changing the loop [{lid}], and it "
            "may be installed and reviewing now, with or without a fixer: `hermes dk status "
            f"--loop {lid}` says what is there. To stop it: `hermes dk arm --loop {lid} --pause`.")


def _start(args, interactive: bool) -> int:
    _ladder()
    redact = try_command.redactor()
    with tempfile.TemporaryDirectory(prefix="dk-try-cmd-") as tmp:
        scratch = pathlib.Path(tmp)
        print(f"\nStep 0. {wizard_steps.step('preflight').title}")
        settings = try_command.host_ready(scratch, redact)
        if settings is None:
            print(f"Fix the above and run `{start_resume.again()}` again; nothing was asked or "
                  "changed.")
            return 2
        print("\n".join(["  this host can run a sandboxed turn",
                         *try_runtimes.host(settings, redact)]))
        answers = start_resume.offer(args, redact, interactive)
        if args.reviewer_profile:        # in the answers before anything is asked or kept
            answers["reviewer_profile"] = args.reviewer_profile

        print(f"\nStep 1. {_STEP.title}. It needs {_STEP.needs}.")
        for ask in _STEP.asks:           # a flag that is no answer ends it before any question
            given = "" if ask.secret or ask.optional else getattr(args, ask.key)
            if given and not _answer(ask, {}, given, False):
                return 2
        token = None
        for ask in _STEP.asks:           # in the list's order: the token before what it reads
            if ask.optional:
                continue
            if ask.secret:
                token = _token(args, ask, answers, scratch, redact, interactive)
                ok = token is not None
            elif ask.listed:
                ok = _pull(args, ask, answers, token, redact, interactive)
            else:
                ok = ask.key in answers or _answer(ask, answers, getattr(args, ask.key),
                                                   interactive)
            if not ok:
                return 2
            if ask.key == "repo":         # #3107: a loop here that only reviews, before the token
                code = start_fix_later.offer(args, answers["repo"], scratch, redact, interactive,
                                             settings)
                if code is None:          # #3378: or one with a fixer and no adjudicator
                    code = start_finish.offer(args, answers["repo"], redact, interactive,
                                              settings, later=True)
                if code is not None:
                    return code
        start_resume.keep(answers, interactive)
        reviewer = _reviewer(args, answers, settings, redact, interactive)
        if not reviewer:
            return 2
        print(f"  one reviewer turn on {try_command._line(redact, answers['repo'])}"
              f"#{answers['pr']}. Nothing is posted; nothing is installed.")
        code = try_command.run(redact, repo=answers["repo"], number=int(answers["pr"]),
                               token=token, settings=settings, reviewer=reviewer)
        if code != 0:
            print("The next step is offered once this one has worked.")
            return code
        if interactive:
            start_resume.forget()        # the step worked: nothing is left to pick up
        # Inside the scratch directory: the next step reads the token ``try`` was given.
        return start_review.offer(args, answers, token, scratch, redact, interactive,
                                  settings)
