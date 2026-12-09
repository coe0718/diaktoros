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

from .. import wizard_steps
from . import start_profile, start_resume, start_target, try_command, try_runtimes


_STEP = wizard_steps.step("try")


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
    for attempt in range(TRIES if interactive and not text else 1):
        text = text or (_typed(ask) if interactive else "")
        found = ask.read(text) if ask.read and text else {ask.key: text}
        if ask.key not in found:          # not an answer to this question, whatever else it is
            wrong = wizard_steps.problem(ask, text)
        else:                             # an address is checked in every answer it gives
            wrong = next((wizard_steps.problem(a, found[a.key]) for a in _STEP.asks
                          if a.key in found and wizard_steps.problem(a, found[a.key])), "")
            wrong = wrong or (also({**answers, **found}) if also else "")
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
    for number, step in enumerate(wizard_steps.STEPS):
        print(f"  {number}. {step.title}: {step.result}.")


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


def _offer_next(done: str, answers: dict, redact, interactive: bool) -> int:
    """After a step worked: what the next needs, and whether to go on. Stopping is exit 0.

    What was answered and still applies goes with it: the repository, and a reviewer profile
    the person named (the launch profile is left to the next step's own default)."""
    step = wizard_steps.after(done)
    if step is None:
        return 0
    carried = ["--repo", answers["repo"]]
    if answers.get("reviewer_profile"):
        carried += ["--reviewer-profile", answers["reviewer_profile"]]
    resume = try_command._line(redact, " ".join(["hermes dk", step.verb, *carried]))
    print(f"\nThat worked. The next step is \"{step.title}\": {step.result}.")
    print(f"It needs {step.needs}.")
    if interactive:
        try:
            go = input("   Continue? [y/N]: ").strip().lower() in ("y", "yes")
        except EOFError:
            go = False
        if go:
            from . import setup_command
            return setup_command._verb(step.verb, *carried)
    print(f"Stopping here is fine: nothing is installed. When you want it: `{resume}`")
    return 0


def cmd_start(args) -> int:
    """0 when the review was printed (whether or not a loop was then installed), 1 when the turn
    gave none, 2 when a step could not start, 130 when it was interrupted."""
    stopped = False
    try:
        code = _start(args, not args.yes and sys.stdin.isatty())
    except KeyboardInterrupt:
        stopped, code = True, 130
    if code and not args.yes and sys.stdin.isatty():
        start_resume.note()              # what a run that stopped short left for the next
    if stopped:
        print("\nStopped. Nothing was posted to GitHub, and nothing was installed by this command.")
    return code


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
        start_resume.forget()            # the step worked: nothing is left to pick up
    return _offer_next("try", answers, redact, interactive)
