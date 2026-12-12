"""The wizard's "review" step at a terminal: a loop that only reviews (#2965).

After ``try`` printed a review, this offers the next rung: reviews posted on real pull requests,
found by the watchdog's sweep. It needs one new thing from the person, a second GitHub account's
token for the reviewer; the token ``try`` used becomes the reader. What installs the loop is
``setup --no-fixer --ingress sweep``: this collects its answers and adds no second way to install.

Tokens. A loop reads its credentials from files. One the person gave as a file is used where it
is. One they typed (or the environment's) is saved to ``$HERMES_HOME/keys/<login>-pat``, mode
0600, and only at the last moment: after they have seen what will be installed and where each
token goes, and said yes. Stopping anywhere before that leaves no file. A file already there
is never written over, and the place must be the person's own (``start_keys``). ``try``
itself still saves nothing.

It installs a new loop and never stands in for one: where this host already has a loop for
the repository the step is not offered, and after ``setup`` the loop that is there is read
back before anything is called installed.
"""
from __future__ import annotations

import pathlib
import shlex

from .. import app_ingress, config, try_target, util, wizard_steps
from .. import state as state_mod
from ..gate import failures
from ..trusted_fetch import FetchDenied
from . import start_keys
from .try_output import _line

STEP = wizard_steps.step("review")
PORT = 8644                      # the Hermes webhook platform's own default
_TOKEN, _AUTHOR = STEP.asks


def _yes(question: str) -> bool:
    try:
        return input(f"   {question} [y/N]: ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def _who(token, repo: str, redact, whose: str) -> str:
    """The login ``token`` acts as, or "" after saying why GitHub would not tell."""
    try:
        return try_target.login(token, repo)
    except FetchDenied as exc:
        print(f"   can't tell whose token {whose} is: {_line(redact, try_target.why(exc))}")
        return ""


def _wrong_reviewer(token, answers: dict, reader: str, redact) -> tuple[str, str]:
    """``(login, "")`` when ``token`` can be this loop's reviewer, else ``("", why not)``."""
    try:
        login = try_target.login(token, answers["repo"])
        if util.login_key(login) == util.login_key(reader):
            return "", (f"that is {reader}'s token again, the account the loop reads as. The "
                        "reviewer is a second account: GitHub lets no account review its own "
                        "pull requests")
        try_target.readable(token, answers["repo"], int(answers["pr"]))
        return login, ""
    except FetchDenied as exc:
        return "", (f"that token can't read {_line(redact, answers['repo'])}#{answers['pr']}: "
                    f"{_line(redact, try_target.why(exc))}. Add its account to the repository "
                    "(a review needs write access)")


def _reviewer(args, answers: dict, scratch: pathlib.Path, reader: str, redact):
    """``(token file, login)`` of the reviewer: the flag's file where it is, else typed and held
    in ``scratch``; ``None`` after saying what is wrong. A flag is not asked again."""
    from . import start_command, try_command
    named = getattr(args, _TOKEN.key, "")
    for _attempt in range(1 if named else start_command.TRIES):
        typed = "" if named else start_command._typed(_TOKEN)
        if not named and not typed:
            print(f"   {_TOKEN.question}: not given. ({_TOKEN.flag})")
            return None
        held = scratch / "reviewer"
        held.mkdir(mode=0o700, exist_ok=True)
        token, wrong = try_command.token_file(held, named, typed)
        if token is None:
            print(f"   {_line(redact, wrong)}")
            return None
        redact.add_file(token)
        login, wrong = _wrong_reviewer(token, answers, reader, redact)
        if login:
            return token, login
        print(f"   {wrong}")
    return None


def _author(args, reader: str) -> str:
    """Whose pull requests it reviews: the flag's, else asked with the reader's login to take;
    "" after saying what is wrong."""
    given = getattr(args, _AUTHOR.key, "")
    try:
        text = given or input(f"   {_AUTHOR.question} [{reader}]: ").strip() or reader
    except EOFError:
        text = reader
    wrong = wizard_steps.problem(_AUTHOR, text)
    if wrong:
        print(f"   {_AUTHOR.flag}: {wrong}")
    return "" if wrong else text


def _host() -> str:
    """The gateway's own address for the sweep to hand pull requests to: nothing outside this
    machine has to reach it. "" after saying why it cannot be told."""
    port, where = failures.gateway_webhook_setting("port", PORT)
    if port is None:
        print(f"   can't tell which port the Hermes gateway's webhooks listen on ({where}). "
              "Install with it named: add `--host http://127.0.0.1:PORT` to the command below.")
        return ""
    return f"http://127.0.0.1:{port}"


def _destination(token: pathlib.Path, login: str, scratch: pathlib.Path) -> pathlib.Path:
    """Where the loop will read ``login``'s token: the person's own file where it is, else the
    file this step saves (``start_keys``)."""
    if scratch.resolve() not in token.resolve().parents:
        return token.resolve()
    return start_keys.destination(login)


def _existing(repo: str, redact) -> str:
    """What to say when this host already has a loop the install would run into, else "".

    ``setup`` keeps a loop that is there and applies none of its flags to it (#3016 review,
    F2): going on would save tokens and report a review-only loop while another one, with
    its own seats and authors, stayed as it was. So the step is not offered at all."""
    name, lid = _line(redact, repo), repo.split("/")[-1]
    mine = config.loop_ids_for_repo(repo)
    if mine:
        return (f"This host already has a loop for {name} ([{mine[0]}]), so there is nothing "
                "for the wizard to install: it never changes a loop that is there. What it "
                f"is: `hermes dk status --loop {mine[0]}`. To change it: `hermes dk set --loop "
                f"{mine[0]}`.")
    if (config.config_dir() / f"{lid}.json").exists():
        return (f"A loop named [{lid}] is already installed here for another repository, and "
                "the wizard installs under the repository's name. With a name of its own: "
                f"`hermes dk setup --no-fixer --ingress sweep --repo {name} --id NAME`.")
    return ""


def _not_as_asked(repo: str, reviewer: str, author: str) -> str:
    """After ``setup`` returned 0: how the loop that is here differs from the one this step
    asked for, or "". ``setup``'s status says its steps passed, not whose loop they ran on."""
    try:
        loop = config.load_id(repo.split("/")[-1])
    except config.ConfigError as exc:
        return f"it does not load ({exc})"
    key = util.login_key
    wrong = [what for what, bad in (
        (f"it serves {loop['repo']}", loop["repo"].lower() != repo.lower()),
        ("it has a fixer seat", config.has_fixer(loop)),
        (f"its pull requests arrive by {loop.get('ingress')}", not config.sweep_ingress(loop)),
        (f"its reviewer is not {reviewer}", key(reviewer) not in map(key, loop["reviewers"])),
        (f"it does not review {author}'s pull requests",
         key(author) not in map(key, loop["review_only"])),
        ("it is paused", app_ingress.paused(state_mod.state_for(loop)))) if bad]
    return ", ".join(wrong)


def _stop(repo: str, redact) -> int:
    name = _line(redact, repo)
    print("Stopping here is fine: nothing is installed and no token was saved. When you want "
          "it: `hermes dk start` again, or with your own token files, `hermes dk setup "
          f"--no-fixer --ingress sweep --repo {name}`. The whole loop, with a fixer and "
          f"webhooks: `hermes dk setup --repo {name}`.")
    return 0


def offer(args, answers: dict, token: pathlib.Path, scratch: pathlib.Path, redact,
          interactive: bool) -> int:
    """After ``try`` worked: what this step needs, then the step if the person goes on.
    0 when they stop or the loop is installed, 2 when it could not start, else ``setup``'s."""
    repo = answers["repo"]
    there = _existing(repo, redact)
    if there:
        print(f"\nThat worked. {there}")
        return 0
    print(f"\nThat worked. The next step is \"{STEP.title}\": {STEP.result}.")
    print(f"It needs {STEP.needs}.")
    if not interactive or not _yes("Continue?"):
        return _stop(repo, redact)
    print(f"\nStep 2. {STEP.title}")
    reader = _who(token, repo, redact, "the first one")
    if not reader:
        return 2
    print(f"   The first token is {reader}'s: the loop reads GitHub as that account.")
    found = _reviewer(args, answers, scratch, reader, redact)
    author = found and _author(args, reader)
    host = author and _host()
    if not host:
        return 2
    held = ((reader, token), (found[1], found[0]))
    files = {login: _destination(file, login, scratch) for login, file in held}
    typed = [(login, file) for login, file in held if files[login] != file.resolve()]
    for login, file in typed:             # before the person is asked: a place that is not safe
        wrong = start_keys.check(file.read_text().strip(), files[login])
        if wrong:
            print(f"   {wrong}\nNothing is installed and no token was saved.")
            return 2
    saved = [f"{login}'s to {files[login]}" for login, _file in typed]
    print(f"\n   This installs a loop on {_line(redact, repo)} that reviews {author}'s pull "
          f"requests as {found[1]}. It finds them itself, about every two minutes; nothing is "
          "ever pushed, and nothing outside this machine has to reach it.")
    if saved:
        print("   The loop reads its tokens from files, so each one not given as a file is "
              f"saved, mode 0600: {'; '.join(saved)}.")
    if not _yes("Install it?"):
        return _stop(repo, redact)
    for login, file in typed:
        wrong = start_keys.save(file.read_text().strip(), files[login])
        if wrong:
            print(f"   {wrong}\nNothing is installed.")
            return 2
    argv = ["--no-fixer", "--ingress=sweep", f"--repo={repo}", f"--reviewer={found[1]}",
            f"--reviewer-token={files[found[1]]}", f"--read-token={reader}",
            f"--read-token-file={files[reader]}", f"--review-only={author}", f"--host={host}",
            f"--reviewer-profile={answers.get('reviewer_profile') or 'default'}"]
    from . import setup_command
    code = setup_command._verb("setup", "--yes", *argv)
    again = _line(redact, "hermes dk setup " + " ".join(shlex.quote(part) for part in argv))
    if code:
        print(f"\nThe install did not finish; what it said is above. Re-running is safe, and "
              f"picks up from the token files: `{again}`")
        return code
    differs = _not_as_asked(repo, found[1], author)
    if differs:
        print(f"\nsetup finished, but the loop here is not the one this step asked for: "
              f"{differs}. Nothing more was changed; see `hermes dk status --loop "
              f"{repo.split('/')[-1]}`.")
        return 1
    print(f"\nThe loop is installed. Open a pull request as {author}, or ask {found[1]} for a "
          "review on one, and the review is posted within a few minutes. Adding a fixer to this "
          "loop is the next rung and is not built yet.")
    return 0
