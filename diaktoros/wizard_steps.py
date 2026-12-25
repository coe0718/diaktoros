"""The first-run wizard's steps, as data (#2857).

One list, two faces. The terminal (``cli/start_command.py``) renders it as prompts and flags; the
desktop page will render the same list as a form. Neither holds the questions, their order, or
what counts as an answer: those are here. What a step *does* stays with the verb that already
does it (``try``, ``setup``), so the wizard adds no second way to run anything.

Each step asks only what its own result needs, and ends in something that worked. The next is
offered only after that. Stopping after any step is a normal outcome.

"fix" gives the loop the "review" step installed its fixer (#2966), and is offered after it.
The last step, "loop", is today's whole install, with webhooks; it is not a rung above "fix",
so a face offers nothing after "fix" and names "loop" as the other way in.
"""
from __future__ import annotations

import re
from typing import Callable, NamedTuple

# An owner has no dot, so a pasted "github.com/name" is not mistaken for owner/name.
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9._-]+")


class Ask(NamedTuple):
    """One answer a step needs. ``key`` is its name in the answers and the flag's destination."""
    key: str
    flag: str               # every answer is also a flag, so an unattended run needs no prompt
    question: str           # what a face asks, with no trailing punctuation
    why: str                # one line a face may show under the question, and the flag's help
    check: Callable[[str], str]   # "" when the text is an answer, else what is wrong with it
    read: Callable[[str], dict] | None = None   # what was typed -> the answers it gives (below)
    secret: bool = False    # a face must not echo it, store it, or put it on a command line
    optional: bool = False  # asked only when the step cannot go on without it
    listed: bool = False    # the earlier answers let a face show what there is to choose from


class Step(NamedTuple):
    key: str
    title: str
    asks: tuple            # of Ask
    needs: str             # said before the step is offered: what it will ask for
    result: str            # what it ends in when it works
    verb: str              # the ``hermes dk`` verb that does it, "" for a check with none
    covers: tuple = ()     # flags of ``verb`` that ``needs`` speaks for; a test checks they exist


# A pull request's address answers two questions at once, and is what people have to hand.
_ADDRESS = re.compile(r"(?:https?://)?(?:www\.)?github\.com/([^/\s]+/[^/\s#?]+?)(?:\.git)?"
                      r"(?:/pull/(\d+))?(?:[/#?].*)?", re.IGNORECASE)


def read_target(text: str) -> dict:
    """What ``text`` says about the target: ``repo`` and ``pr`` from a GitHub address, a bare
    ``owner/name``, ``owner/name#7``, or a number written ``7`` or ``#7``. Keys it does not speak to are absent;
    what it gives is still checked like any other answer."""
    text = text.strip()
    address = _ADDRESS.fullmatch(text)
    if address:
        return {key: value for key, value in zip(("repo", "pr"), address.groups(), strict=True)
                if value}
    short = re.fullmatch(r"([^/\s#]+/[^/\s#]+)?#(\d+)", text)        # "#7" or "owner/name#7"
    if short:
        return {key: value for key, value in zip(("repo", "pr"), short.groups(), strict=True)
                if value}
    return {"pr": text} if text.isascii() and text.isdigit() else {"repo": text}


def _repo(text: str) -> str:
    return "" if REPO.fullmatch(text) else "a repository is owner/name, as in its GitHub address"


def _pull(text: str) -> str:
    return "" if text.isascii() and text.isdigit() and int(text) > 0 else \
        "a pull request is its number, as in its GitHub address"


def _login(text: str) -> str:
    return "" if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:\[bot\])?", text) else \
        "a GitHub login is letters, digits and hyphens, as in the account's address"


def _profile(text: str) -> str:
    return "" if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", text) else \
        "a profile's name is lowercase letters, digits, - and _, starting with a letter or digit"


def _any(text: str) -> str:
    return "" if text.strip() else "nothing was given"


TRY_ASKS = (
    Ask("repo", "--repo", "GitHub repository (owner/name), or a pull request's address",
        "any repository the token can read, yours or not", _repo, read_target),
    Ask("token", "--token-file", "GitHub token that can read it",
        "read-only is enough: nothing is written. As a flag it is a file holding the token, "
        "never the token itself", _any, secret=True),
    Ask("pr", "--pr", "Pull request number",
        "an open pull request there; a fork's, a draft and your own all work", _pull,
        read_target, listed=True),
    Ask("reviewer_profile", "--reviewer-profile", "Hermes profile whose model reviews",
        "asked only when the launch profile has no model to give. One that is there, or a new "
        "name: Hermes is then asked to create it and choose its model", _any, optional=True),
)

REVIEW_ASKS = (
    Ask("reviewer_token", "--reviewer-token",
        "GitHub token of a second account, the one that posts the reviews",
        "not the first token's account: GitHub lets no account review its own pull requests, "
        "and the loop keeps its reader and its reviewer apart. It needs write access to the "
        "repository. As a flag it is a file holding the token, never the token itself",
        _any, secret=True),
    Ask("review_only", "--review-only", "GitHub login whose pull requests it reviews",
        "asked with the first token's account as the answer to take: your own pull requests",
        _login, optional=True),
)

# What the review step hands ``setup``, each phrase beside the flags it stands for (as below).
REVIEW_NEEDS = (
    ("a second GitHub account's token (the reviewer)", ("--reviewer", "--reviewer-token")),
    ("the first step's token again (the reader)", ("--read-token", "--read-token-file")),
    ("and your say-so before a token you typed is saved to a file",
     ("--no-fixer", "--ingress", "--review-only", "--host", "--reviewer-profile")),
)

FIX_ASKS = (
    Ask("fixer_token", "--fixer-token",
        "GitHub token of a third account, the one that pushes the fixes",
        "not the reader's or the reviewer's account. It needs write access to the repository, "
        "and the loop fixes the pull requests this account opens. As a flag it is a file "
        "holding the token, never the token itself", _any, secret=True),
    Ask("fixer_profile", "--fixer-profile", "Hermes profile the fixer runs as",
        "not the reviewer's: the two seats may not share one. One that is there, or a new "
        "name: Hermes is then asked to create it and choose its model", _profile),
)

# What the fix step hands ``setup``, each phrase beside the flags it stands for (as below).
FIX_NEEDS = (
    ("a third GitHub account's token (the fixer)", ("--fixer", "--fixer-token")),
    ("a second Hermes profile, for it", ("--fixer-profile",)),
    ("and your say-so twice: before a token you typed is saved, and before the fixer may push",
     ("--add-fixer", "--id")),
)

# What installing a loop asks for, each phrase beside the ``setup`` flags it stands for. The
# sentence a face shows is built from this, so a flag ``setup`` drops fails a test. A new
# requirement of ``setup`` is not caught: this says what it needs, it does not derive it.
LOOP_NEEDS = (
    ("a reviewer and a fixer GitHub identity", ("--reviewer", "--fixer")),
    ("a token file for each", ("--reviewer-token", "--fixer-token")),
    ("a reader token", ("--read-token-file",)),
    ("two Hermes profiles", ("--reviewer-profile", "--fixer-profile")),
    ("and the public address GitHub's webhooks can reach", ("--ingress",)),
)

# The rung after "fix": what a loop that reviews and fixes still lacks of the whole loop, each
# part its own question that a person may decline (#3378). The adjudicator is the first part;
# triage and webhooks follow. It changes a loop that is there with ``set``, not ``setup``.
FINISH_ASKS = (
    Ask("adjudicator_profile", "--adjudicator-profile", "Hermes profile the adjudicator runs as",
        "not the reviewer's or the fixer's: it rules between them. One that is there, or a new "
        "name: Hermes is then asked to create it and choose its model", _profile, optional=True),
)

# What the finish step hands ``set``, each phrase beside the flags it stands for (as above).
FINISH_NEEDS = (
    ("a third Hermes profile, for an adjudicator", ("--adjudicator-profile",)),
    ("and your say-so before the loop is changed", ("--loop", "--if-config")),
)

# Not in STEPS yet: the terminal offers it (``cli/start_finish.py``), and it joins the list
# both faces show when the desktop page has its rung, so neither face lists a step the other
# cannot reach.
FINISH = Step("finish", "Finish the loop", FINISH_ASKS,
              ", ".join(phrase for phrase, _flags in FINISH_NEEDS),
              "the same loop with an adjudicator: when a review and its fixes go round without "
              "settling, it rules, and the ruling comes to you", "set",
              tuple(flag for _phrase, flags in FINISH_NEEDS for flag in flags))

STEPS = (
    Step("preflight", "Check this host", (), "nothing",
         "what is missing to run a sandboxed turn, each with its fix", ""),
    Step("try", "See one review", TRY_ASKS,
         "a repository, a GitHub token that can read it and a pull request number",
         "a review printed; nothing posted to GitHub and nothing installed", "try"),
    Step("review", "Review real pull requests", REVIEW_ASKS,
         ", ".join(phrase for phrase, _flags in REVIEW_NEEDS),
         "reviews posted on the pull requests it finds itself: no webhook, no public address, "
         "no fixer, nothing pushed", "setup",
         tuple(flag for _phrase, flags in REVIEW_NEEDS for flag in flags)),
    Step("fix", "Add a fixer", FIX_ASKS, ", ".join(phrase for phrase, _flags in FIX_NEEDS),
         "the same loop, now fixing what its reviews ask for on the pull requests the fixer's "
         "account opens, once you turn fixer pushes on", "setup",
         tuple(flag for _phrase, flags in FIX_NEEDS for flag in flags)),
    Step("loop", "Install a loop", (), ", ".join(phrase for phrase, _flags in LOOP_NEEDS),
         "reviews and fixes on every pull request, as `hermes dk setup` installs today", "setup",
         tuple(flag for _phrase, flags in LOOP_NEEDS for flag in flags)),
)


def step(key: str) -> Step:
    return next(found for found in STEPS if found.key == key)


def after(key: str) -> Step | None:
    """The step offered once ``key`` has worked, or ``None`` after the last."""
    keys = [found.key for found in STEPS]
    index = keys.index(key) + 1
    return STEPS[index] if index < len(STEPS) else None


def problem(ask: Ask, text: str) -> str:
    """Why ``text`` is not an answer to ``ask``, or ""."""
    return ask.check(str(text or "").strip())


def read(asks: tuple, ask: Ask, text: str) -> tuple[dict, str]:
    """What ``text``, given for ``ask``, answers among ``asks``, and what is wrong with it ("").

    A pull request's address answers two questions, so the answers can be more than ``ask``'s
    own, and every one is checked. Text that is no answer to ``ask`` itself is wrong whatever
    else it says. Both faces check through this, so neither has a rule of its own."""
    found = ask.read(text) if ask.read and text else {ask.key: text}
    if ask.key not in found:
        return found, problem(ask, text)
    return found, next((problem(a, found[a.key]) for a in asks
                        if a.key in found and problem(a, found[a.key])), "")


def describe() -> list[dict]:
    """The list as plain data, for a face that cannot import this module (the desktop page)."""
    return [{"key": found.key, "title": found.title, "needs": found.needs,
             "result": found.result, "verb": found.verb,
             "asks": [{"key": ask.key, "flag": ask.flag, "question": ask.question,
                       "why": ask.why, "secret": ask.secret, "optional": ask.optional,
                       "listed": ask.listed}
                      for ask in found.asks]}
            for found in STEPS]
