"""``hermes dk try``: one sandboxed reviewer turn on one pull request, nothing posted (#2857).

The command is the thin part. It collects four answers (repository, pull request, a GitHub token
that can read it, a Hermes profile for the model), checks what the turn needs before spending
anything, calls ``try_turn.review``, and prints what came back and what it is not.

It installs nothing: no loop config, hook, job, ledger row or onboarding record. Its own files
are in one private temporary directory, gone when it returns. A token given in the environment
is held there for the length of the run; one given as a file is read where it is.

Two things outside that directory can change, neither written by this command's code. Asking for
the profile's model takes that profile's lock (``seat_model.profile_lock``), the same empty file
under the Hermes home's ``state/diaktoros-seat-locks`` a loop's seats take: it is what keeps two
processes from refreshing one OAuth token at once, so it is created if it is not there and
stays. And Hermes, asked for the model, does what Hermes does: it may refresh that profile's
OAuth token, and it stages a copy of a home-level provider plugin under
``runtime/provider-plugins`` (#2899 is why that copy outlives the call).
"""
from __future__ import annotations

import io
import json
import os
import pathlib
import re
import sys
import tempfile

from .. import config, wizard_steps

REPO = wizard_steps.REPO
# Printed text comes from a model and from GitHub: no escape sequence reaches the terminal.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
WHAT_IT_IS = ("This is one first-look turn of the reviewer, not the loop: no fixer, no adjudicator, "
              "no earlier rounds, and the loop's CI gate, findings history and human-path holds "
              "were not applied to the verdict.")


BAR = "  | "              # before each line of the review body, and of the sandbox's last output


def add_try(sub) -> None:  # noqa: ANN001
    """The ``try`` subcommand's parser, registered by ``cli.register_cli``."""
    cmd = sub.add_parser("try", help="Run one sandboxed reviewer turn on a pull request and "
                                     "print its review. Posts nothing and installs nothing")
    cmd.add_argument("--repo", required=True, help="owner/name of the repository")
    cmd.add_argument("--pr", required=True, type=int, help="pull request number")
    cmd.add_argument("--reviewer-profile", default="default",
                     help="Hermes profile whose model reviews (default: the launch profile)")
    cmd.add_argument("--token-file", default="",
                     help="file holding a GitHub token that can read the repository (default: "
                          "$GH_TOKEN or $GITHUB_TOKEN). It is only read with; never an argument")
    cmd.add_argument("--timeout", type=int, default=None,
                     help="seconds the turn may run (default: a reviewer turn's budget)")
    cmd.set_defaults(func=cmd_try)


def _shown(redact, text: object) -> str:
    """``text`` as it may be printed: control characters out first, then secrets.

    In that order. Redacting first would miss a secret with an escape character inside it, and
    taking the character out afterwards would print the secret whole."""
    return redact(_CONTROL.sub("", str(text)))


def _line(redact, text: object) -> str:
    """``_shown`` for text that belongs on one line: a newline in a check name, a branch or an
    error would otherwise start a line of its own, dressed as this command's output (#2908)."""
    return " ".join(_shown(redact, text).split())


def token_file(scratch: pathlib.Path, named: str = "",
               typed: str = "") -> tuple[pathlib.Path | None, str]:
    """``(token file, "")`` or ``(None, what to do)``.

    ``named`` is a file the person pointed at, read where it is. Otherwise the token is ``typed``
    (the wizard's prompt) or the environment's, and is held in ``scratch``, mode 0600, for the
    run."""
    if named:
        path = pathlib.Path(named).expanduser()
        try:
            empty = not path.read_text().strip()
        except (OSError, UnicodeError):
            return None, f"no readable token file at {path}"
        if empty:                                # before anything is checked or resolved (#2900)
            return None, f"the token file at {path} is empty"
        return path, ""
    value = (typed or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
             or "").strip()
    if not value:
        return None, ("no GitHub token: pass --token-file PATH, or set GH_TOKEN, to a token that "
                      "can read the repository (read-only is enough; nothing is written)")
    path = scratch / "token"
    path.touch(mode=0o600)
    path.write_text(value)
    return path, ""


def _runtime(report, scratch: pathlib.Path):
    """The runtime settings a turn can start from, or ``None`` with the reasons in ``report``.

    The runtime file when there is one (it is read, never written). Without one, the host paths
    are detected and checked the same way from a copy in ``scratch``: nothing is installed."""
    from .. import runtime_detect, selftest
    path = selftest.runtime_path()
    if path.exists():
        return selftest.check_runtime(report, path)
    found = runtime_detect.detect()
    missing = [key for key in selftest.RUNTIME_KEYS if key not in found]
    if missing:
        report.add("runtime", "runtime:detect", selftest.FAIL,
                   f"no runtime file at {path}, and this host's {', '.join(missing)} could not "
                   "be found", "install Hermes as a Git checkout with its own venv (see Getting "
                   f"started), or write {path} naming them")
        return None
    copy = scratch / "runtime.json"
    copy.touch(mode=0o600)
    copy.write_text(json.dumps(found))
    settings = selftest.check_runtime(report, copy)
    # A problem with a detected path is reported against the file that would hold it: the copy
    # is gone when this command ends.
    report.results[:] = [(step, name, status, detail.replace(str(copy), f"{path} (not written: "
                          "these are the paths detected on this host)"),
                          fix.replace(str(copy), str(path)))
                         for step, name, status, detail, fix in report.results]
    return settings


def _say(failed: list, redact) -> None:
    for name, detail, fix in failed:
        print(f"  ✗ {_line(redact, name)}: {_line(redact, detail)}")
        if fix:
            print(f"      fix: {_line(redact, fix)}")


def host_ready(scratch: pathlib.Path, redact):
    """The runtime settings when this host can run a sandboxed turn, or ``None`` after printing
    each thing missing with its fix. Asks nothing and resolves no profile."""
    from .. import selftest
    report = selftest.Report(io.StringIO(), redact)
    settings = _runtime(report, scratch)
    selftest._sandbox_prerequisites(report, sys.platform == "darwin")
    failed = [(name, detail, fix) for _step, name, status, detail, fix in report.results
              if status == selftest.FAIL]
    _say(failed, redact)
    return None if failed else settings


def reviewer_for(profile: str, settings: dict, redact, asking: bool = False):
    """The model ``profile`` gives a reviewer, or ``None`` after printing why not and the fix.

    ``asking``: the caller is about to ask for a profile, so the fix is the names to choose
    from, not a flag to pass."""
    from .. import seat_model
    try:
        return seat_model.resolve_profile(profile, "reviewer", settings)
    except seat_model.SeatModelError as exc:
        others = sorted(p.name for p in config.profiles_root().glob("*")
                        if config.profile_exists(p.name))
        here = f"profiles here: {', '.join(others)}" if others else "no other profile here"
        fix = (here if asking and others else
               "pass --reviewer-profile NAME" + (f" ({here})" if others else "")
               + ", or create one with `hermes profile create NAME`")
        _say([("profile", str(exc), fix)], redact)
        return None


def _barred(redact, text: object) -> None:
    """Print text that is several lines of someone else's (a review body, the sandbox's last
    output), each line behind the bar, so none can pass for one of this command's own.

    A line is printed exactly as it is after the bar: trailing spaces are content (two of them
    are a Markdown line break), and a blank line is the bar alone. Only blank lines before and
    after the whole text are dropped. LF is the one line break left by ``_shown``, which removes
    CR and the other control-character breaks; the two Unicode ones (U+2028, U+2029) are turned
    into LF first, so a reader that splits on them finds a bar there too (#2913)."""
    shown = _shown(redact, text).replace("\u2028", "\n").replace("\u2029", "\n")
    for line in shown.strip("\n").split("\n") if shown.strip("\n") else ():
        print(f"{BAR}{line}")


def _print_review(got, redact) -> None:
    print(f"\n== the review it would post: {got.verdict} ==")
    _barred(redact, got.body)
    print("== end ==\n")
    origin = (", from a fork" if got.fork else "") + (", a draft" if got.draft else "")
    print(f"  head {_line(redact, got.head[:12])} ({_line(redact, got.ref)} into "
          f"{_line(redact, got.base)}){origin}")
    if got.partial:
        print(f"  the reviewer was not shown the whole change: {_line(redact, got.partial)}")
    if got.not_exported:
        print(f"  left out of the sandbox's copy: {len(got.not_exported)} path(s) "
              "(symlinks, submodules)")
    print(f"  model tokens: {got.tokens_in:,} in / {got.tokens_out:,} out")
    print(f"\n{WHAT_IT_IS}\nNothing was posted to GitHub and nothing was installed.")


def run(redact, *, repo: str, number: int, token: pathlib.Path, settings: dict, reviewer,
        timeout: int | None = None) -> int:
    """The turn and what it prints: 0 with a review, 1 without one."""
    from .. import try_turn
    from ..trusted_fetch import FetchDenied
    redact.add(reviewer.key)
    timeout = timeout or config.turn_budget({}, "reviewer")
    print(f"  reviewer: {_line(redact, reviewer.describe())}")

    def before_turn(state) -> None:
        # Check names are GitHub's text: each is cleaned whole, before ci_note shortens it.
        print("  " + try_turn.ci_note(state, clean=lambda name: _line(redact, name)))
        print(f"  running in the sandbox (up to {timeout}s)...", flush=True)
    try:
        got = try_turn.review(token, repo=repo, number=number, settings=settings,
                              reviewer=reviewer, timeout=timeout, before_turn=before_turn)
    except (FetchDenied, try_turn.TryFailed) as exc:
        print(f"no review: {_line(redact, exc)}")
        _barred(redact, getattr(exc, "output", ""))
        print("Nothing was posted to GitHub and nothing was installed.")
        return 1
    _print_review(got, redact)
    return 0


def redactor():
    """A redactor that already knows the environment's tokens, used or not."""
    from .. import selftest
    redact = selftest.Redactor()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        redact.add(os.environ.get(name, "").strip())
    return redact


def cmd_try(args) -> int:
    """0 with a review printed; 1 when the turn could not produce one; 2 when it could not start."""
    if not REPO.fullmatch(args.repo or "") or args.pr < 1:
        print("cannot try: --repo is owner/name and --pr a pull request number")
        return 2
    redact = redactor()
    with tempfile.TemporaryDirectory(prefix="dk-try-cmd-") as tmp:
        scratch = pathlib.Path(tmp)
        token, problem = token_file(scratch, args.token_file)
        if token is None:
            print(f"cannot try: {_line(redact, problem)}")       # it names a path the user gave
            return 2
        redact.add_file(token)
        print(f"hermes dk try: one reviewer turn on {_line(redact, args.repo)}#{args.pr}. "
              "Nothing is posted; nothing is installed.")
        settings = host_ready(scratch, redact)
        reviewer = settings and reviewer_for(args.reviewer_profile, settings, redact)
        if not reviewer:
            print("cannot try until the above is fixed")
            return 2
        return run(redact, repo=args.repo, number=args.pr, token=token, settings=settings,
                   reviewer=reviewer, timeout=args.timeout)
