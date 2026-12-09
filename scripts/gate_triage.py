#!/usr/bin/env python3
"""Triage gate (#213) — decides whether a new issue is queued for the isolated triage turn.

Route this at the triage profile, on the ``issues`` event. Only ``opened`` counts, and only for
an issue whose author is in the loop's ``triage.authors``: anyone else's issue is dropped here,
before any model sees its text (spam and prompt injection on a public repo stop at the gate).
The issue is re-read from GitHub first; one that is closed, is a pull request, changed author,
or already carries a label from the triage list (a person got there first) is left alone.

It also hands an issue to the fixer (#214): when a maintainer (``maintainers``) applies
``triage.fix_label`` to an open issue by an allowlisted author, and the repository's unattended
fixer pushes are on, one isolated issue-fix turn is queued from the base branch's current commit.
Only a person's ``labeled`` event counts, never the triage seat's own labels: ``fix_label`` is
not one of the labels triage may apply.

stdin : a GitHub webhook payload
stdout: ``[SILENT]`` (an eligible issue queues an isolated turn)
"""

from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from diaktoros import config, gate, gh  # noqa: E402
from diaktoros.util import log, silence  # noqa: E402


def fix(loop: dict, payload: dict) -> None:
    """``labeled`` with the fix label, by a maintainer: queue one issue-fix turn (#214)."""
    triage = loop["triage"]
    label = str((payload.get("label") or {}).get("name") or "")
    if not triage.get("fix_label") or label.casefold() != triage["fix_label"].casefold():
        silence(f"issues labeled {label or '(no label)'}: not the fix label")
    issue = payload.get("issue")
    if not isinstance(issue, dict) or type(issue.get("number")) is not int or issue["number"] < 1:
        silence("payload has no issue number")
    number = issue["number"]
    sender = str((payload.get("sender") or {}).get("login") or "").lower()
    if sender not in config.maintainers(loop):      # maintainers, the operator, operator_agents (#757)
        silence(f"issue #{number}: {sender or 'an unknown account'} applied the fix label, and "
                "is not a maintainer")
    from diaktoros import fix_declined
    if not config.issue_fixes_enabled(loop):
        # A maintainer's request too, declined for the loop's policy, not the issue (#1804, F3).
        fix_declined.declined(loop, number, "issue fixes need unattended fixer pushes on")
        silence(f"issue #{number}: issue fixes need unattended fixer pushes on — "
                f"{config.fixer_push_enable_command(loop)}")
    from diaktoros.run_supervisor import IssueIneligible, issue_inputs
    try:
        live = issue_inputs.issue_fix_issue(loop, number)
    except Exception as exc:
        if isinstance(exc, IssueIneligible):        # said, not only recorded (#1794)
            fix_declined.declined(loop, number, str(exc))
        silence(f"issue #{number} not handed to the fixer: {exc}")
    from diaktoros import fix_hold
    try:
        kind, text, base, outcome = fix_hold.hand_off(loop, number, live, auto=False)
    except RuntimeError as exc:
        silence(f"issue #{number}: {exc}")
    except Exception as exc:
        reason = f"isolated worker unavailable: {type(exc).__name__}: {exc}"
        failed_base = getattr(exc, "fix_base", None)
        if failed_base:
            _fix_notice(loop, number, failed_base, f"held — {reason}", "held")
        silence(f"issue #{number} fix held: {reason}")
    # Handed off, so an earlier decline's reason is stale: the fix is queued, or a wait the
    # sweep follows is recorded (review of #1804, F6). Not before: a hand-off that failed
    # leaves nothing else that says the request is outstanding (F7).
    from diaktoros import state as state_mod
    fix_declined.resolved(state_mod.state_for(loop), number)
    if kind != "queued":
        silence(f"issue #{number}: {text}; not handed to the fixer")
    if outcome in ("enqueued", "rearmed", "pending"):
        _fix_notice(loop, number, base, f"fix turn queued from {loop['base']} at {base[:7]}",
                    "queued")
    # Recorded like the reviewer gate's acceptances (#1244): explain and Desktop show the event
    # that started the fix, not only the ones declined around it.
    silence(f"issue #{number} handed to the fixer at {base[:7]}: {outcome}", "accepted")


def _fix_notice(loop: dict, number: int, base: str, outcome: str, kind: str) -> None:
    """The observer's "handed to the fixer" notice (#231): once per issue, base and outcome.

    ``kind`` (``observer.OUTCOME_KINDS["fixing"]``: ``queued`` or ``held``) is part of the
    notice's key, so a hand-off that was held at a base and then queued at the same base (the
    worker came back) is two notices, not one swallowed by the first (#1057, #1080).
    """
    from diaktoros import observer, state as state_mod
    observer.notify(loop, state_mod.state_for(loop), "fixing", number, base, identity=base,
                    outcome=outcome, issue=True, outcome_kind=kind)


def _resolve_declined(loop: dict, payload: dict) -> None:
    """A declined fix label is settled by the issue closing or the label coming off (#1794), as
    the live issue shows it: the event is only the cue (review of #1804, F8)."""
    issue, label = payload.get("issue") or {}, (payload.get("label") or {}).get("name")
    fix_label = str((loop.get("triage") or {}).get("fix_label") or "")
    if type(issue.get("number")) is int and (
            payload.get("action") == "closed" or (payload.get("action") == "unlabeled" and fix_label
                                                  and str(label).casefold() == fix_label.casefold())):
        from diaktoros import fix_declined, state as state_mod
        fix_declined.settle(loop, state_mod.state_for(loop), issue["number"])


def _drop_closed_ask(loop: dict, payload: dict) -> None:
    """A closed issue's held question or plan is dropped (#2051), and its running fix turn is
    stopped (#2248). Only the number is taken from the payload: the live issue decides (#679),
    and the watchdog sweep is the backstop."""
    issue = payload.get("issue")
    if isinstance(issue, dict) and type(issue.get("number")) is int \
            and payload.get("action") == "closed":
        from diaktoros import fix_hold, fix_settle, state as state_mod
        try:
            fix_hold.drop_closed_ask(loop, state_mod.state_for(loop), issue["number"])
        except Exception as exc:  # noqa: BLE001 - the watchdog sweep is the backstop
            log(f"held ask of #{issue['number']} not checked: {type(exc).__name__}: {exc}")
        try:
            fix_settle.stop_closed(loop, issue["number"])
        except Exception as exc:  # noqa: BLE001 - likewise
            log(f"fix turn of #{issue['number']} not checked: {type(exc).__name__}: {exc}")


def main() -> None:
    payload = json.load(sys.stdin)
    if "zen" in payload and "action" not in payload:
        silence("hook ping")
    loop, _st = gate.context(payload)
    triage = loop.get("triage") or {}
    if not triage.get("route"):
        silence("issue triage is off for this loop")
    if "comment" in payload:
        from diaktoros import fix_reply
        fix_reply.on_comment(loop, payload)         # issue_comment (#680): always silences
    if payload.get("action") == "labeled":
        fix(loop, payload)
    _resolve_declined(loop, payload)
    _drop_closed_ask(loop, payload)
    if payload.get("action") != "opened":
        silence(f"issues {payload.get('action') or '(no action)'}: only a new issue is triaged")
    issue = payload.get("issue")
    if not isinstance(issue, dict) or type(issue.get("number")) is not int or issue["number"] < 1:
        silence("payload has no issue number")
    number = issue["number"]
    author = str((issue.get("user") or {}).get("login") or "").lower()
    if author not in triage["authors"]:
        silence(f"issue #{number} by {author or 'an unknown author'}: not in triage.authors")
    live = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}", login=loop["read_token"])
    if not isinstance(live, dict) or live.get("number") != number:
        silence(f"issue #{number} unreadable (GitHub read failed)")
    if "pull_request" in live:
        silence(f"#{number} is a pull request, not an issue")
    if live.get("state") != "open":
        silence(f"issue #{number} is not open")
    if str((live.get("user") or {}).get("login") or "").lower() != author:
        silence(f"issue #{number} author changed")
    present = {str((label or {}).get("name") or "").casefold() for label in live.get("labels") or []
               if isinstance(label, dict)}
    if present & {name.casefold() for name in triage["labels"]}:
        silence(f"issue #{number} already carries a triage label: a person labelled it")
    try:
        outcome = gate.enqueue_isolated(loop, "triage", number, config.TRIAGE_HEAD,
                                        turn_key="triage")
    except Exception as exc:
        silence(f"issue #{number} triage held: isolated worker unavailable: "
                f"{type(exc).__name__}: {exc}")
    silence(f"issue #{number} triage {outcome}", "accepted")       # #1244: recorded


if __name__ == "__main__":
    from diaktoros.gate import failures as gate_failures  # noqa: E402
    gate_failures.run("gate_triage", main)
