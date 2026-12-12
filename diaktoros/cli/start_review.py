"""The wizard's "review" step at a terminal: a loop that only reviews (#2965).

After ``try`` printed a review, this offers the next rung: reviews posted on real pull requests,
found by the watchdog's sweep. It needs one new thing from the person, a second GitHub account's
token for the reviewer; the token ``try`` used becomes the reader. What installs the loop is
``setup --no-fixer --ingress sweep``: this collects its answers and adds no second way to install.

Tokens. A loop reads its credentials from files. One the person gave as a file is used where it
is. One they typed (or the environment's) is saved to ``$HERMES_HOME/keys/<login>-pat``, mode
0600, and only at the last moment: after they have seen what will be installed and where each
token goes, and said yes. Stopping anywhere before that leaves no file. A file already there
is never written over. ``try`` itself still saves nothing.
"""
from __future__ import annotations

import os
import pathlib
import shlex

from .. import config, try_target, util, wizard_steps
from ..gate import failures
from ..trusted_fetch import FetchDenied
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
    file this step saves."""
    if scratch.resolve() not in token.resolve().parents:
        return token.resolve()
    return config.home() / "keys" / f"{login}-pat"


def _save(token: pathlib.Path, to: pathlib.Path) -> str:
    """Save ``token`` at ``to``, mode 0600, never over a file that is there. "" when it is
    there (now, or already and the same token), else what stopped it."""
    if to == token.resolve():
        return ""
    value = token.read_text().strip()
    try:
        to.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(to, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        try:
            same = not to.is_symlink() and to.read_text().strip() == value
        except (OSError, UnicodeError):
            same = False
        return "" if same else (f"{to} is already there and holds something else. Nothing was "
                                "written over it: move it away, or give the token as a file")
    except OSError as exc:
        return f"could not write {to}: {exc.strerror or exc}"
    with os.fdopen(fd, "w") as out:
        out.write(value + "\n")
        out.flush()
        os.fsync(out.fileno())
    return ""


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
    print(f"\nThat worked. The next step is \"{STEP.title}\": {STEP.result}.")
    print(f"It needs {STEP.needs}.")
    repo = answers["repo"]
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
    saved = [f"{login}'s to {files[login]}" for login, file in held
             if files[login] != file.resolve()]
    print(f"\n   This installs a loop on {_line(redact, repo)} that reviews {author}'s pull "
          f"requests as {found[1]}. It finds them itself, about every two minutes; nothing is "
          "ever pushed, and nothing outside this machine has to reach it.")
    if saved:
        print("   The loop reads its tokens from files, so each one not given as a file is "
              f"saved, mode 0600: {'; '.join(saved)}.")
    if not _yes("Install it?"):
        return _stop(repo, redact)
    for login, file in held:
        wrong = _save(file, files[login])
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
    print(f"\nThe loop is installed. Open a pull request as {author}, or ask {found[1]} for a "
          "review on one, and the review is posted within a few minutes. Adding a fixer to this "
          "loop is the next rung and is not built yet.")
    return 0
