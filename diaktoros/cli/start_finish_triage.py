"""The finish step's second part at a terminal: the loop labels new issues (#3378).

Offered after the adjudicator question, whatever its answer, and on a later run for a loop
found here that has a fixer and no triage. A no is a normal answer.

Triage reads each new issue of the people named and applies up to three of the labels named.
It needs no new GitHub account and no token: the labels are applied as the reviewer's account,
whose token must be allowed to write issues. It asks three things: a Hermes profile (one the
loop already uses will do), whose issues, and which labels.

The loop the wizard makes has no webhook, so nothing tells it at once that an issue was opened:
the sweep that finds its pull requests finds new issues too, once they are a few minutes old.

What turns triage on is ``hermes dk triage --enable``; this collects the answers and adds no
second way to do it. It changes a loop only after showing the change and a yes, and the change
is bound to the loop that was shown (``--if-config``): that loop gets its triage, or nothing is
changed. Handing issues to the fixer (``--fix-label``) is not asked here: it needs unattended
pushes on and a maintainer named, and is one command when wanted.
"""
from __future__ import annotations

import json
import shlex

from .. import config, triage_sweep, wizard_finish, wizard_steps
from . import as_seen, start_declined, start_finish, start_fix_paused
from .start_review import _yes
from .try_output import _line

STEP = wizard_finish.TRIAGE
_PROFILE, _AUTHORS, _LABELS = STEP.asks


def _by_hand(lid: str, profile: str = "PROFILE", authors=("LOGIN",), labels=("LABELS",)) -> str:
    who = " ".join(f"--author {shlex.quote(name)}" for name in authors)
    return (f"hermes dk triage --loop {shlex.quote(lid)} --enable --triage-profile "
            f"{shlex.quote(profile)} {who} --labels {shlex.quote(','.join(labels))}")


def _stop(lid: str) -> int:
    print(f"That is fine: the loop goes on as it is and labels no issues. When you want it: "
          f"`{_by_hand(lid)}`.")
    return 0


def _answer(args, ask) -> str:
    """One answer: the flag's, else asked (a typo is asked again). "" after saying why."""
    from . import start_command
    given = getattr(args, ask.key, "")
    for _attempt in range(1 if given else start_command.TRIES):
        text = given or start_command._typed(ask)
        if not text:
            print(f"   {ask.question}: not given. ({ask.flag})")
            return ""
        wrong = wizard_steps.problem(ask, text)
        if not wrong:
            return text
        print(f"   {wrong}.")
    return ""


def _in_place(lid: str, before: bytes, want: dict) -> tuple[str, str]:
    """After ``triage`` ran: ``(what the loop's triage is, how the loop differs from the one
    this part showed plus the triage it asked for, or "")``. The first is ``"asked"``,
    ``"none"`` (triage is off), ``"other"`` (on, and not as asked) or ``"unknown"`` (the loop
    cannot be read). The verb's exit status alone says none of this: it writes the config and
    the route as one change and the gate shim after, so it can exit nonzero with triage on."""
    try:
        was, now = json.loads(before), json.loads(as_seen.read(lid))
        block = dict(now.get("triage") or {})
        seats = lambda loop: {k: v for k, v in loop["seats"].items() if k != "triage"}  # noqa: E731
        rest = {**now, "triage": {}, "seats": seats(now)}
        base = {**was, "triage": {}, "seats": seats(was)}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return "unknown", f"it cannot be read ({type(exc).__name__})"
    asked = {key: block.get(key) for key in want} == want and bool(block.get("route"))
    extra = sorted(key for key in ("login", "fix_label", "auto_fix_labels") if block.get(key))
    wrong = [what for what, bad in (
        ("something other than its triage has changed since this part showed it to you",
         rest != base),
        ("its triage is not the one asked for", bool(block) and not asked),
        (f"its triage has settings this part did not ask for ({', '.join(extra)})", bool(extra)),
    ) if bad]
    has = "none" if not block.get("route") else "asked" if asked else "other"
    return has, ", ".join(wrong)


def _unfinished(code: int, has: str, differs: str, lid: str, name: str, again: str) -> None:
    """Say what a ``triage`` that exited nonzero left, from the loop as it now is."""
    said, look = "what `triage` said is above", f"`hermes dk status --loop {lid}`"
    if has == "asked":
        print(f"\nTriage was turned on: the loop on {name} has it as asked. But `triage` did "
              f"not finish (exit {code}), and {said}, with the command that repairs it. Until "
              f"that is done it may not be able to run. Then check: `hermes dk doctor --loop "
              f"{lid}`." + (f" The loop also differs from the one you were shown: {differs}."
                            if differs else ""))
    elif has == "none":
        also = (f" The loop does differ from the one you were shown: {differs}; see {look}."
                if differs else " Nothing else was changed.")
        print(f"\nTriage was not turned on; {said}.{also} Again: `{again}`")
    else:
        print(f"\n`triage` did not finish (exit {code}), and "
              + (f"the loop on {name} has a triage that is not the one this part asked for: "
                 f"{differs}" if has == "other" else
                 f"the loop cannot be read back ({differs}), so whether triage is on is not known")
              + f". {said.capitalize()}. Look before running anything again: {look}.")


def offer(args, repo: str, redact, interactive: bool, settings=None,
          later: bool = False) -> int | None:
    """``None`` when there is no loop here this part can add triage to, nobody to ask, or (on a
    later run) a no. Else 0 when the person declines or triage is in place, 2 when it could not
    start, 1 when the loop is not as asked, else ``triage``'s own status."""
    found = start_finish.unfinished(repo, "triage") if interactive else None
    if not found:
        return None
    loop, seen = found
    if start_finish.kept_no(args, loop, "triage", STEP.asks, later):
        return None
    lid, name = loop["id"], _line(redact, loop["repo"])
    reviewer, account = config.seat_profile(loop, "reviewer"), loop["seats"]["reviewer"]["login"]
    wait = int(triage_sweep.GRACE_S // 60)
    print(f"\nAnother part of \"{start_finish.STEP.title}\", if you want it: {STEP.title.lower()}."
          f"\nIt needs {STEP.needs}.")
    print(f"   The loop on {name} ([{lid}]) can read each new issue of the people you name and "
          f"apply up to three of the labels you name. It needs no new GitHub account: it labels "
          f"as {_line(redact, account)}, the reviewer's account, whose token must be allowed to "
          "write issues (a fine-grained token: Issues, read and write). The loop has no webhook, "
          f"so an issue is picked up by its sweep once it is about {wait} minutes old, not at "
          "once.")
    if not _yes("Label new issues too?"):
        return start_finish.declined(args, loop, "triage", "labels on new issues", _PROFILE) \
            if later else (start_declined.said_no(loop, "triage") or _stop(lid))
    print(f"\n{STEP.title}")
    print(f"   The profile may be one the loop already uses, such as {reviewer}.")
    profile = start_finish._profile(args, {}, settings, lid, _PROFILE, "triage", _by_hand)
    authors = profile and wizard_finish.logins(_answer(args, _AUTHORS))
    labels = authors and wizard_finish.labels(_answer(args, _LABELS))
    if not labels:
        return 2
    again = _by_hand(lid, profile, authors, labels)
    print(f"\n   This turns issue triage on for the loop on {name}: profile {profile} reads the "
          f"new issues of {', '.join(authors)} and applies up to three of: {', '.join(labels)}. "
          "The labels must exist on the repository. Nothing else about the loop changes.")
    if not _yes("Turn issue triage on?"):
        return _stop(lid)
    from . import setup_command
    args.dk_loop = lid                    # from here an interrupt has a changed loop to speak of
    # --if-config: triage goes onto the loop that was shown, or nowhere. Not in the command the
    # person is shown: theirs is run on the loop as they then find it.
    code = setup_command._verb(
        "triage", f"--loop={lid}", "--enable", f"--triage-profile={profile}",
        *[f"--author={login}" for login in authors], f"--labels={','.join(labels)}",
        f"{as_seen.FLAG}={as_seen.digest(seen)}")
    want = {"profile": profile, "authors": [login.lower() for login in authors], "labels": labels}
    has, differs = _in_place(lid, seen, want)
    if code:
        _unfinished(code, has, differs, lid, name, again)
        return code
    if differs or has != "asked":
        print(f"\ntriage finished, but the loop is not the one this part asked for: "
              f"{differs or 'triage is not on'}. Nothing more was changed; see `hermes dk status "
              f"--loop {lid}`.")
        return 1
    held = start_fix_paused.unless_armed(lid, "labels")
    print(f"\nIssue triage is on: a new issue from {', '.join(authors)} gets its labels once it "
          f"is about {wait} minutes old. To turn it off: `hermes dk triage --loop {lid} "
          "--disable`. To let a label hand an issue to the fixer: `hermes dk triage --loop "
          f"{lid} --fix-label LABEL --maintainer LOGIN`." + (f" {held}" if held else ""))
    return 0
