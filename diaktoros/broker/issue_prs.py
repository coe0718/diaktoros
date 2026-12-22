"""The issue fixer's PR writes (#3028 split): authorizing an issue fix, opening its PR, labeling
it like its issue, requesting its review, and the fixer's one comment on an issue it could not
fix. Moved from ``broker`` unchanged. What they share with the broker's other writes
(``_write``, ``_signed``, ``_audit``, ``_denied``, the identity checks and the exceptions) is read
from ``broker`` at call time, so a patch there reaches them too.
"""
from __future__ import annotations

import re

from .. import broker


def authorize_issue_fix(loop: dict, *, repo: str, number: int, plan_first: bool = False) -> str:
    """Return the fixer login an issue fix (#214) writes as, or deny.

    The repository must have issue fixes on (which includes its unattended fixer pushes); the
    fixer, reviewer and reader must be distinct accounts whose tokens resolve to themselves; and
    the issue, re-read as the reader, must still be an open issue by an allowlisted author with
    the fix label a maintainer applied. An issue GitHub could not be read for raises
    ``broker.BrokerUnchecked`` (a ``broker.BrokerDenied``): the check failed, not the policy (#2335). With
    ``plan_first`` (a PR is about to be opened), that same read must also pass the plan-first
    rule (``fix_hold.plan_required``), else ``broker.PlanRequired``: one read decides both, so a label
    added between two reads cannot slip through (#2334).
    """
    from .. import config, run_supervisor
    from ..run_supervisor import issue_inputs
    if not broker._REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise broker.BrokerDenied("wrong repository")
    if type(number) is not int or number <= 0:
        raise broker.BrokerDenied("invalid issue number")
    if not config.has_fixer(loop):        # first: such a loop can never have them enabled,
        raise broker.BrokerDenied(broker.NO_FIXER)      # and "not enabled" would send the operator to enable it
    if not config.issue_fixes_enabled(loop):
        raise broker.BrokerDenied("issue fixes are not enabled by the host operator")
    fixer = config.seat_login(loop, "fixer")
    broker._verify_identities(loop, *broker.loop_identities(loop))
    try:
        live = issue_inputs.issue_fix_issue(loop, number)
    except run_supervisor.RetryableError as exc:      # the issue read failed, not the policy
        raise broker.BrokerUnchecked(str(exc)) from None
    except ValueError as exc:
        raise broker.BrokerDenied(str(exc)) from None
    try:
        issue_inputs.issue_fix_dependencies(loop, number)
    except run_supervisor.RetryableError as exc:      # unread, not unmet: retried (#1655)
        unread = isinstance(exc, run_supervisor.DependencyUnknown)
        raise (broker.BrokerUnchecked if unread else broker.BrokerDenied)(str(exc)) from None
    if plan_first:
        from .. import fix_hold, state as state_mod
        if fix_hold.plan_required(state_mod.state_for(loop), number, live):
            raise broker.PlanRequired(
                f"issue #{number} needs a plan first: it is plan-first (the "
                f"`{fix_hold.PLAN_LABEL}` label or a body over {fix_hold.PLAN_BODY_MAX} "
                f"characters) and no maintainer has approved a plan (`{fix_hold.APPROVE}`)")
    return fixer


ISSUE_PR_TITLE_MAX = 120               # the model's part; the host adds the issue numbers
_REF_GROUP = re.compile(r"\s*\(\s*(#\d+(?:\s*,\s*#\d+)*)\s*\)")
_CLOSING = ",.;:!?)]}"                  # needs no space before it


def issue_pr_title(title: str, numbers) -> str:
    """``title`` ending in the issues it fixes, ``(#12)`` or a batch's ``(#12, #13)``: the host's
    numbers, never the model's. Those numbers leave any ``(#...)`` group the model wrote, so
    none is doubled; another issue's number in one stays, as does a mention in the sentence.
    A group that goes leaves a space where text follows it at once, so no two words join: any
    text but a space, closing punctuation or another such group (which spaces itself), so
    markdown emphasis, a link or a bracket keeps its separator too (#3350)."""
    own = {str(n) for n in numbers}

    def others(group) -> str:
        kept = [n for n in re.findall(r"#(\d+)", group.group(1)) if n not in own]
        if kept:
            return f" ({', '.join(f'#{n}' for n in kept)})"
        after = group.string[group.end():group.end() + 1]
        if not after or after.isspace() or after in _CLOSING or _REF_GROUP.match(
                group.string, group.end()):
            return ""
        return " "
    title = _REF_GROUP.sub(others, title).strip()
    return f"{title} ({', '.join(f'#{n}' for n in numbers)})".strip()


def open_issue_pr(loop: dict, *, repo: str, number: int, branch: str, title: str, body: str,
                  login: str, restarts: int | None = None, batch=()) -> int:
    """Open the issue fix's PR as the fixer, against the loop's base; its number, or raise.
    ``restarts``: the closed PR a restarted fix builds on (#2794), named host-side. ``batch``:
    the other issues it fixes (#2565), each with its own ``Fixes`` line. The title ends in every
    issue's number (``issue_pr_title``)."""
    again = (f"\n\nRestarts #{restarts}, closed after its ruled round: this fix starts from its "
             "last head.") if restarts else ""
    fixes = "\n".join(f"Fixes #{n}" for n in (number, *batch))
    text = f"{body.strip()}{again}\n\n{fixes}"
    result, why = broker._write(loop, f"/repos/{repo}/pulls", method="POST", login=login,
                    body={"title": issue_pr_title(title, (number, *batch)), "head": branch, "base": loop["base"],
                          "body": broker._signed(loop, text, "fixer", ""), "draft": False})
    if (not isinstance(result, dict) or type(result.get("number")) is not int
            or (result.get("head") or {}).get("ref") != branch):
        raise broker._denied("GitHub PR create did not return a successful response", why)
    broker._audit(loop, repo, result["number"], "", branch, "issue_fixer", "open_pr", login)
    label_issue_pr(loop, repo=repo, number=number, pr=result["number"], login=login, batch=batch)
    return result["number"]


def issue_pr_labels(loop: dict, issue: dict) -> list[str]:
    """The labels an issue fix's PR copies from its issue (#2031): every label on the issue the
    host re-read, minus the ones that hand work to the loop — ``triage.fix_label``, every
    ``triage.auto_fix_labels`` entry (set or not in force) and the hold label — so that no label
    on a PR ever reads as a hand-off. Type, priority, area and provenance labels go as they are."""
    from .. import pr_hold
    triage = loop.get("triage") or {}
    triggers = {str(x).casefold() for x in triage.get("auto_fix_labels") or []}
    triggers |= {str(triage.get("fix_label") or "").casefold(), pr_hold.LABEL.casefold()}
    names = [str((label or {}).get("name") or "") for label in issue.get("labels") or []
             if isinstance(label, dict)]
    return [name for name in names if name and name.casefold() not in triggers]


def label_issue_pr(loop: dict, *, repo: str, number: int, pr: int, login: str,
                   batch=()) -> None:
    """Label the issue fix's new PR like its issue (#2031), as the fixer: one write, right after
    the PR exists; a batch's (#2565), its issues' labels (``fix_batch.pr_labels``). The labels come from the host's own re-read of the issue
    (``issue_fix_issue``), never from the model. Best effort: a failure is logged and audited
    (``labels_failed``) and never raised, so the PR open, the review request and the ledger's
    ``opened`` state stand. Only a failed write is ``labels_failed``: the audit line is written
    after the write is judged, so a failure to write it never says confirmed labels failed (#2035)."""
    from ..run_supervisor import issue_inputs
    from ..util import log
    operation = "labels"
    try:
        labels = [issue_pr_labels(loop, issue_inputs.issue_fix_issue(loop, n))
                  for n in (number, *batch)]
        from ..fix_batch import pr_labels
        labels = pr_labels(labels) if batch else labels[0]
        if not labels:
            return
        result, why = broker._write(loop, f"/repos/{repo}/issues/{pr}/labels", method="POST",
                             body={"labels": labels}, login=login)
        if not isinstance(result, list):
            raise broker._denied("GitHub label write did not return a successful response", why)
    except Exception as exc:  # noqa: BLE001 - the PR is open: its outcome stands
        log(f"PR #{pr} (fix of #{number}) not labeled like its issue: "
            f"{type(exc).__name__}: {exc}")
        operation = "labels_failed"
    try:
        broker._audit(loop, repo, pr, "", "", "issue_fixer", operation, login)
    except Exception as audit_exc:  # noqa: BLE001
        log(f"audit record {operation} not written for PR #{pr}: {audit_exc}")


def request_issue_pr_review(loop: dict, *, repo: str, pr: int, login: str) -> None:
    """Ask the loop's reviewer seat to review the issue fix's PR, as the fixer (the handoff)."""
    from .. import config
    reviewer = config.seat_login(loop, "reviewer")
    if config.reviewer_is_app(loop):
        # An App reviewer cannot be requested (#1163); the PR's `opened` wakes the reviewer gate.
        broker._audit(loop, repo, pr, "", "", "issue_fixer", "request_review", login)
        return
    result, why = broker._write(loop, f"/repos/{repo}/pulls/{pr}/requested_reviewers", method="POST",
                    login=login, body={"reviewers": [reviewer]})
    if not isinstance(result, dict) or type(result.get("number")) is not int:
        raise broker._denied("GitHub review request did not return a successful response", why)
    broker._audit(loop, repo, pr, "", "", "issue_fixer", "request_review", login)


def post_issue_comment(loop: dict, *, repo: str, number: int, login: str, body: str) -> int:
    """The issue fixer's one comment when it could not fix the issue; its id, or raise."""
    result, why = broker._write(loop, f"/repos/{repo}/issues/{number}/comments", method="POST",
                    body={"body": broker._signed(loop, body, "fixer", "")}, login=login)
    if not isinstance(result, dict) or type(result.get("id")) is not int:
        raise broker._denied("GitHub comment write did not return a successful response", why)
    broker._audit(loop, repo, number, "", "", "issue_fixer", "issue_comment", login)
    return result["id"]
