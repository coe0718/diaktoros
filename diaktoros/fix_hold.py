"""Hold an issue fix until the PR its finding came from is merged (#324).

An issue the reviewer filed (``filed_issues``, #247) is about code that may exist only in the PR
it was filed from. A fix turn starts from the base branch, so while that PR is open it would find
nothing. ``gate_triage`` holds such a hand-off here; the watchdog sweep releases it once the PR
merges, or drops it (with one comment) when the PR closes unmerged.

An issue a person opened has no ``filed_issues`` row. It is held only on an open PR it *declares*
it depends on ("depends on #N", "blocked by #N", "follow-up to #N", ...), never on one it merely
mentions (#686): a mention is an example or a link, and holding on it deadlocked an issue whose
fix the mentioned PR was waiting for.
"""

from __future__ import annotations

from . import config, fix_declined, gate, gh, issue_deps
from .util import log


def origin_pr(loop: dict, number: int) -> int | None:
    """The PR a reviewer-filed issue came from, else ``None`` (a person's issue)."""
    supervisor = gate.isolated_supervisor(loop)
    return supervisor.filed_origin_pr(loop["repo"], number)


def pr_state(loop: dict, pr: int) -> str | None:
    """``open``, ``merged`` or ``closed``; ``None`` when GitHub could not be read."""
    data = gh.api(loop, f"/repos/{loop['repo']}/pulls/{pr}", login=loop["read_token"])
    if not isinstance(data, dict) or data.get("number") != pr:
        return None
    if data.get("state") == "open":
        return "open"
    return "merged" if data.get("merged") or data.get("merged_at") else "closed"


def _notice(loop: dict, number: int, event: str, pr: int, outcome: str,
            outcome_kind: str = "") -> None:
    """The observer's notice for a hand-off step. A ``fixing`` notice names its outcome kind
    (``observer.OUTCOME_KINDS``), which the notice's key carries."""
    from . import observer, state as state_mod
    observer.notify(loop, state_mod.state_for(loop), event, number, "", identity=f"pr{pr}",
                    outcome=outcome, issue=True, outcome_kind=outcome_kind)


def queue_fix(loop: dict, number: int, turn_key: str = "issue-fix",
              settle: bool = False, resume: bool = False) -> tuple[str, str]:
    """Queue the fix turn from the base branch's current commit: ``(base, outcome)``. With
    ``settle`` (a maintainer's reply woke it, #2248) a new turn waits ``reply_settle_seconds``
    before it may start, so a close in that window ends it before launch (``fix_settle``).
    With ``resume`` (an answered ask or reply carries on the issue's last fix run), a run that
    restarted from a closed PR resumes as one (#2794, #3002 review F4): the restart's checks run
    again and the turn is queued at that PR's head (``fix_restart.resumes``). A batch (#2565)
    resumes as the same batch, its members checked again (``fix_batch.check``).

    Raises ``RuntimeError`` when the base is unreadable, the ledger is, or the restart or batch
    no longer passes its checks; ``fix_batch.Covered`` when a batch in flight covers the issue
    (checked and queued as one step, ``fix_batch.reserving``, #3012 review F2); or whatever the
    enqueue raises.
    """
    from . import fix_batch
    with fix_batch.reserving(loop):
        return _queue_fix(loop, number, turn_key, settle, resume)


def _queue_fix(loop: dict, number: int, turn_key: str, settle: bool,
               resume: bool) -> tuple[str, str]:
    from . import fix_batch, fix_restart, fix_settle
    last = fix_restart.last_key(loop, number) if resume else None
    restart, batch = fix_restart.from_pr(last), fix_batch.members(last)
    if not batch:
        fix_batch.ensure_uncovered(loop, number)
    if restart is not None:
        try:
            base = fix_restart.check(loop, number, restart)
        except fix_restart.Refused as exc:
            raise RuntimeError(f"the fix restarted from #{restart} can't resume: {exc}") from None
        turn_key = fix_restart.resumed_key(restart, turn_key)
    elif batch:
        try:
            base = fix_batch.check(loop, number, batch, resumed=True)
        except fix_batch.Refused as exc:
            raise RuntimeError(f"the batch with {', '.join(f'#{n}' for n in batch)} can't "
                               f"resume: {exc}") from None
        turn_key = fix_batch.resumed_key(batch, turn_key)
    else:
        base = _base_tip(loop)
    try:
        wait = fix_settle.seconds(loop) if settle else 0      # 0: starts at once, as before
        return base, gate.enqueue_isolated(loop, "issue_fixer", number, base, turn_key=turn_key,
                                           **({"settle": wait} if wait else {}))
    except Exception as exc:
        exc.fix_base = base  # the caller's notice needs the base the enqueue failed at
        raise


def _base_tip(loop: dict) -> str:
    """The base branch's current commit; raises ``RuntimeError`` when it can't be read."""
    ref = gh.api(loop, f"/repos/{loop['repo']}/git/ref/heads/{loop['base']}",
                 login=loop["read_token"])
    base = ((ref or {}).get("object") or {}).get("sha") if isinstance(ref, dict) else None
    if not isinstance(base, str) or len(base) != 40:
        raise RuntimeError(f"base branch {loop['base']} unreadable (GitHub read failed)")
    return base


# -- the fixer's one question, and plan-first issues (#483) -------------------------------------

PLAN_LABEL = "plan-first"
PLAN_BODY_MAX = 4000        # an issue body longer than this counts as large: plan before fix
ASK_MAX = 3                 # asks (questions and plans) per issue; each costs a fixer turn
ASK_REPLY_MAX = 4000
APPROVE = "/loop approve"
ASK_KINDS = ("question", "plan")


def plan_required(st, number: int, issue: dict | None) -> bool:
    """Whether the issue needs an approved plan before a fix may be opened: it carries the
    ``plan-first`` label or its body is large, and no maintainer has approved a plan yet. The one
    rule the prompt, the broker's ``open_pr`` and ``explain`` all use."""
    if st.fix_plan_approved(number) or not isinstance(issue, dict):
        return False
    labels = {str((x or {}).get("name") or "").casefold()
              for x in issue.get("labels") or [] if isinstance(x, dict)}
    return PLAN_LABEL in labels or len(str(issue.get("body") or "")) > PLAN_BODY_MAX


def _ask_wants(ask: dict, loop_id: str = "<loop>") -> str:
    """What an open ask waits for from a maintainer: the one wording ``ask_line`` (``status``,
    ``explain``) and ``ask_outcome`` (the ``fixed`` notice) share. A plan ``continue --post-plan``
    reserved but whose comment is unconfirmed (``pending``, #2334) waits on that command first,
    named whole with the loop it needs (#2367): run again, it confirms or drops the reservation."""
    if ask.get("pending"):
        return (f"its plan comment to be confirmed (`hermes dk continue --loop {loop_id} --run "
                f"{ask.get('run')} --post-plan` again)")
    return ("approval of its plan (`/loop approve`)" if ask.get("kind") == "plan"
            else "an answer to its question")


def posted_ask(kind: str | None, body: str) -> str:
    """The comment the broker posts for the fixer's ``body``: a plan gets one host-written line
    saying how a maintainer approves it, worded from ``APPROVE`` so it matches ``reply_to``
    (#2047). A question or a plain comment is posted as written."""
    if kind != "plan":
        return body
    return (f"{body.rstrip()}\n\nTo go ahead, a maintainer replies with exactly `{APPROVE}`. Any "
            "other reply is read by the next turn but does not start it.")


def ask_line(number: int, ask: dict, loop_id: str = "<loop>") -> str:
    """The one sentence ``status`` and ``explain`` use for an issue waiting on a maintainer."""
    return (f"issue #{number} fix waits for a maintainer: {_ask_wants(ask, loop_id)}; "
            "no fix turn starts until then")


def ask_outcome(ask: dict) -> str:
    """The ``fixed`` notice's outcome when the fixer's one write opened this ask (#1523): the
    turn did what it should, and the next move is the maintainer's, worded as ``ask_line``."""
    did = "posted a plan" if ask.get("kind") == "plan" else "asked a question"
    return f"{did} on the issue — waits for a maintainer: {_ask_wants(ask)}"


def status_lines(loop: dict, st) -> list[str]:
    """``status``'s ``held:`` lines for issue fixes: waiting on a PR, a maintainer's answer, a
    prerequisite, or a fix label the host declined (#1794). Moved from ``cmd_status`` (#1794)."""
    from . import fix_declined
    lines = [f"issue #{issue_no} fix waits for PR #{origin} to merge"
             for issue_no, origin in sorted(st.fix_holds().items())]
    lines += [ask_line(issue_no, ask, loop["id"])
              for issue_no, ask in sorted(st.fix_ask_open().items())]
    from . import fix_reply
    lines += fix_reply.status_lines(st)
    try:
        declared = st.issue_deps(strict=True)
    except Exception:                             # #2150: held, and said so; never "?"
        declared = None
    for issue_no in st.dep_waits():
        names = ("its unreadable dependency record" if declared is None else
                 ", ".join(f"#{a}" for a in sorted(declared.get(issue_no) or {})) or "?")
        lines.append(f"issue #{issue_no} fix waits for prerequisite {names} "
                     f"(`hermes dk depends --loop {loop['id']} --issue {issue_no}` says why)")
    lines += [fix_declined.line(loop, issue_no, entry)
              for issue_no, entry in sorted(fix_declined.entries(st).items())]
    return lines


def explain_lines(st, number: int, loop_id: str = "<loop>") -> list[str]:
    """``explain``'s lines when ``number`` is an issue waiting on a maintainer: an open ask, or a
    reply to the fixer's comment (#663)."""
    from . import fix_reply
    ask = st.fix_ask_open().get(number)
    return (([ask_line(number, ask, loop_id)] if ask else [])
            + fix_reply.status_lines(st, only=number))


def explain_rows(loop: dict, st, number: int) -> list[tuple[str, str]]:
    """``explain``'s ``(label, line)`` rows when ``number`` may be an issue: ``held:`` for an ask
    or reply it waits on (``explain_lines``), then ``depends:`` for its declared dependencies and
    waivers, the same sentences ``hermes dk depends --issue N`` prints (#1301); ``batch:`` between
    them for a batch fix it is in (#2565)."""
    from . import fix_batch, issue_deps
    return ([("held:", line) for line in explain_lines(st, number, loop["id"])]
            + [("batch:", line) for line in fix_batch.explain_lines(loop, number)]
            + [("depends:", line) for line in issue_deps.explain_lines(loop, st, number)])


def check_ask(st, number: int) -> None:
    """Raise ``ValueError`` when the issue already has an open ask or its asks are spent."""
    if number in st.fix_ask_open():
        raise ValueError("this issue already has an open question or plan: wait for the reply")
    if st.fix_ask_count(number) >= ASK_MAX:
        raise ValueError(f"this issue has used its {ASK_MAX} questions/plans; fix it, or say "
                         "it cannot be fixed with a plain issue_comment")


def reply_to(loop: dict, ask: dict, comments: list) -> tuple[str, str] | None:
    """``(login, body)`` of the first maintainer comment after the ask that resumes it, else
    ``None``. Anyone else's comment is ignored; a plan is resumed only by ``/loop approve``."""
    allowed = config.maintainers(loop)
    after = ask.get("comment_id") if type(ask.get("comment_id")) is int else 0
    for comment in sorted((c for c in comments if isinstance(c, dict) and type(c.get("id")) is int),
                          key=lambda c: c["id"]):
        user = comment.get("user")
        login = str(user.get("login") or "").lower() if isinstance(user, dict) else ""
        body = str(comment.get("body") or "")
        if comment["id"] <= after or login not in allowed:
            continue
        if ask.get("kind") == "plan" and body.strip().lower() != APPROVE:
            continue
        return login, body
    return None


def issue_closed(loop: dict, number: int) -> bool | None:
    """Whether the issue is closed, read as the reader: the read ``issue_fix_issue`` makes, so
    the two share one ETag. ``None`` when GitHub could not be read, or its ``state`` is neither
    ``open`` nor ``closed``, of any type (#2051 review F1, #2559 review F4): only an explicit
    ``closed`` drops an ask."""
    issue = gh.api(loop, f"/repos/{loop['repo']}/issues/{number}", login=loop["read_token"])
    if not isinstance(issue, dict) or issue.get("number") != number:
        return None
    state = issue.get("state")      # review F4: any type; only the two strings are read
    return True if state == "closed" else False if state == "open" else None


def drop_ask(st, number: int, ask: dict, why: str, quiet: bool = False) -> bool:
    """Abandon the issue's held ask ``ask`` (only that one, #2382 review F1) with its handoff and
    plan approval (review F2), and one log line; ``quiet`` when the caller's own line says it."""
    if not st.fix_ask_drop(number, expect=ask, discard=True):
        return False
    log(f"issue #{number}: ask dropped: {why}", quiet=quiet)
    return True


def drop_closed_ask(loop: dict, st, number: int) -> bool:
    """The triage gate's ``closed`` delivery (#2051): drop the issue's held ask once the live
    issue reads closed. The delivery is only the cue (#679); the sweep stays the backstop."""
    ask = st.fix_ask_open().get(number)
    if ask is None or issue_closed(loop, number) is not True:
        return False
    return drop_ask(st, number, ask, "the issue is closed")


def sweep_asks(loop: dict, st, lines: list[str], only: int | None = None) -> dict[int, str]:
    """Resume each open ask a maintainer answered: save the handoff, queue a fresh turn. ``only``:
    that issue's ask alone (a maintainer's comment on it, #680), whose caller logs any drop
    (review F3: one line on every path). An ask whose issue is closed is dropped before its
    comments are read (#2051), and one whose resume finds the issue no longer eligible is
    dropped, not retried (#2245). Returns ``{issue: why}`` of those dropped."""
    from . import run_supervisor
    from .run_supervisor import issue_inputs
    dropped: dict[int, str] = {}
    for number, ask in sorted(st.fix_ask_open().items()):
        if only is not None and number != only:
            continue
        closed = issue_closed(loop, number)
        if closed is None:
            log(f"issue #{number}: state unreadable, ask stays open")
            continue
        if closed:
            if drop_ask(st, number, ask, "the issue is closed", quiet=only is not None):
                dropped[number] = "the issue is closed"
            continue
        if ask.get("pending"):
            # #2334 review F4: `continue --post-plan` reserved this ask but its comment is not
            # confirmed; no reply is "after" a comment we do not know, so none resolves it yet.
            continue
        comments, error = gh.issue_comments_read(loop, number)
        if comments is None:
            log(f"issue #{number}: replies unreadable, ask stays open: {error}")
            continue
        found = reply_to(loop, ask, comments)
        if found is None:
            continue
        login, body = found
        # #2382 review F1: the reply was read for the snapshot `ask`, outside any lock; while it
        # was read, `continue` may have closed that ask and another may have opened. Resolve and
        # drop only that exact ask, so an old reply never answers (or closes) a newer one.
        if not st.fix_ask_resolve(number, body[:ASK_REPLY_MAX], login, ask.get("kind") == "plan",
                                  expect=ask):
            log(f"issue #{number}: the ask changed while its replies were read; not resolved")
            continue
        if ask.get("run"):
            # #2334: `continue` posted a pushed fix as the plan. The approval is recorded above;
            # the branch is already pushed, so no fresh turn: `continue` opens its PR.
            st.fix_ask_drop(number, expect=ask)
            log(f"issue #{number}: {login} approved the plan of run {ask['run']}; finish it with "
                f"`hermes dk continue --loop {loop['id']} --run {ask['run']}`")
            continue
        try:
            issue_inputs.issue_fix_issue(loop, number)
            base, outcome = queue_fix(loop, number, f"issue-fix:ask{st.fix_ask_count(number)}",
                                      settle=True, resume=True)   # #2248: the reply settles first
        except run_supervisor.IssueIneligible as exc:   # #2245: no resume can ever run
            if drop_ask(st, number, ask, str(exc), quiet=only is not None):
                dropped[number] = str(exc)
            continue
        except Exception as exc:
            lines.append(f"⚠️ issue #{number}: reply seen, fix not queued: "
                         f"{type(exc).__name__}: {exc}")
            continue                                # the ask stays open: retried next sweep
        st.fix_ask_drop(number, expect=ask)
        log(f"issue #{number}: {login} replied; fix turn resumed at {base[:7]}: {outcome}")
    return dropped


def hold(loop: dict, st, number: int, pr: int, why: str = "") -> None:
    """Record the held hand-off and say so once; ``why`` is the person's own words that declared
    the dependency, quoted in the comment (empty for a reviewer's finding)."""
    st.fix_hold_set(number, pr)
    if st.fix_hold_say(number):                   # claimed under the lock: only one process posts
        if not _wait_comment(loop, number, pr, why):
            st.fix_hold_unsay(number)             # POST failed: not "said"; a later sweep retries
            return
        _notice(loop, number, "held", pr,
                f"#{number} waits for PR #{pr} to merge: its finding is about code only there")


def _wait_comment(loop: dict, number: int, pr: int, why: str = "") -> bool:
    """Post the wait comment; ``False`` when the POST failed (``gh.api`` returned ``None``)."""
    login = config.triage_login(loop)
    if not login:
        return True                               # nobody to say it as: retrying cannot help
    text = (f"waiting for #{pr} to merge — this issue says “{why}”. Re-apply the fix label once "
            "that no longer holds." if why else
            f"waiting for #{pr} to merge — this finding is about code only on that branch")
    return gh.api(loop, f"/repos/{loop['repo']}/issues/{number}/comments", method="POST",
                  body={"body": text}, login=login) is not None


def _drop_comment(loop: dict, number: int, pr: int, declared: bool = False) -> None:
    from . import config as cfg
    login = cfg.triage_login(loop)
    if login:
        text = (f"PR #{pr}, which this issue says it depends on, closed without merging; not "
                "handing it to the fixer. Re-apply the fix label if it should go ahead without it."
                if declared else
                f"PR #{pr} closed without merging, so the finding in this issue is moot; not "
                "handing it to the fixer. The label stays for a person to decide.")
        gh.api(loop, f"/repos/{loop['repo']}/issues/{number}/comments", method="POST",
               body={"body": text}, login=login)


def sweep(loop: dict, st) -> list[str]:
    """Re-check held hand-offs; queue the fix of those whose PR merged; stop a running fix turn
    whose issue closed (#2248). Best effort."""
    lines: list[str] = []
    fix_declined.reconcile(loop, st)
    from . import fix_settle
    try:
        fix_settle.stop_closed(loop)            # #2248: a running fix turn whose issue closed
    except Exception as exc:  # noqa: BLE001 - the next sweep tries again; the rest still runs
        log(f"running fix turns not checked: {type(exc).__name__}: {exc}")
    if not config.issue_fixes_enabled(loop):
        return lines
    sweep_asks(loop, st, lines)
    from . import fix_reply
    fix_reply.sweep(loop, st, lines)            # #663: a reply to the fixer's comment
    for number, pr in sorted(st.fix_holds().items()):
        state = pr_state(loop, pr)
        if state is None:
            continue                              # unreadable: retry on the next sweep
        if state == "open":
            hold(loop, st, number, pr)            # says so once, if the gate could not
            continue
        if state == "closed":
            try:
                declared = origin_pr(loop, number) is None    # a person's declared dependency
            except Exception:  # noqa: S112
                continue                                       # lineage unreadable: retry
            _drop_comment(loop, number, pr, declared)
            st.fix_hold_drop(number)
            log(f"issue #{number}: PR #{pr} closed unmerged; hand-off dropped")
            continue
        blockers = issue_deps.blocking(loop, st, number)
        if blockers:                              # the PR merged; a prerequisite still waits
            st.fix_hold_drop(number)
            issue_deps.wait(loop, st, number, blockers)
            continue
        _release(loop, st, number, lines, st.fix_hold_drop, pr,
                 f"PR #{pr} merged")
    for number in st.dep_waits():                 # #671: waits on declared prerequisites
        if number in st.fix_holds():
            continue                              # the PR wait above owns it
        blockers = issue_deps.blocking(loop, st, number)
        if blockers:
            issue_deps.wait(loop, st, number, blockers)   # says so once, if not yet said
            continue
        _release(loop, st, number, lines, st.dep_wait_drop, 0, "its prerequisites merged")
    _batch_waits(loop, st, lines)
    return lines


def _batch_waits(loop: dict, st, lines: list[str]) -> None:
    """#3012 review F4: release each hand-off that waited for a batch, once no batch in flight
    covers it. ``_release`` drops it when the batch's open PR fixes it, and otherwise queues
    its own fix (a batch that ended without a PR, or with one that no longer says so)."""
    from . import fix_batch
    for key, primary in sorted(fix_batch.waits(st).items()):
        if not str(key).isdigit():
            continue
        try:
            if fix_batch.covering(loop, int(key)) is not None:
                continue
        except fix_batch.Refused as exc:
            log(f"issue #{key}: whether its batch still runs is unreadable, release waits: {exc}")
            continue
        _release(loop, st, int(key), lines, lambda n: fix_batch.wait_drop(st, n), 0,
                 f"the batch fix of #{primary} ended")


def _release(loop: dict, st, number: int, lines: list[str], drop, pr: int, why: str) -> None:
    """Queue a waiting issue's fix from the base's current commit, after re-checking that it is
    still eligible; ``drop`` clears the wait it came from. Best effort, like the sweep."""
    from . import run_supervisor
    from .run_supervisor import issue_inputs
    try:
        live = issue_inputs.issue_fix_issue(loop, number)
    except run_supervisor.RetryableError:
        return
    except Exception as exc:                      # closed, unlabelled, ...: nothing to fix now
        drop(number)
        log(f"issue #{number}: held hand-off dropped: {exc}")
        return
    prs, error = gh.open_prs_read(loop)           # the guard hand_off applies, at every release
    if prs is None:
        log(f"issue #{number}: open PR listing unreadable, release waits: {error}")
        return                                    # retry on the next sweep
    existing = _closing(loop, prs, number)
    if existing is not None:                      # a PR opened during the wait already fixes it
        _skip_comment(loop, number, existing)
        drop(number)
        log(f"issue #{number}: open PR #{existing} already fixes it; held hand-off dropped")
        return
    present = {str((x or {}).get("name") or "").casefold()
               for x in live.get("labels") or [] if isinstance(x, dict)}
    auto = loop["triage"]["fix_label"].casefold() not in present   # no maintainer's label
    if auto and _capped(loop):
        return                                    # the day's cap is spent: held till tomorrow
    from . import fix_batch
    try:
        base, outcome = queue_fix(loop, number)
    except fix_batch.Covered as exc:              # its batch ends first (#3012 review F4)
        log(f"issue #{number}: {exc}; release waits")
        return
    except Exception as exc:
        lines.append(f"⚠️ issue #{number}: held fix not queued: {type(exc).__name__}: {exc}")
        return
    drop(number)
    if auto and outcome in ("enqueued", "rearmed", "pending"):
        from . import pacing
        pacing.count_turn(loop["id"], AUTO_FIX_SEAT)
    log(f"issue #{number} released at {base[:7]}: {outcome}")
    if outcome in ("enqueued", "rearmed", "pending"):
        _notice(loop, number, "fixing", pr,
                f"{why}; fix turn queued from {loop['base']} at {base[:7]}", "queued")


AUTO_FIX_SEAT = "auto_fix"      # pacing counter key for automatic hand-offs (#232)


def _capped(loop: dict) -> bool:
    from . import pacing
    return pacing.turns_today(loop["id"], AUTO_FIX_SEAT) >= config.auto_fix_daily(loop)


def _closing(loop: dict, prs: list[dict], number: int) -> int | None:
    """The open PR whose body says it fixes issue ``number`` (#308), else ``None``. A body's
    closing references read as ``issue_facts.closing_references`` reads them (#2310)."""
    from . import issue_facts
    for pr in prs:
        if type(pr.get("number")) is int and number in issue_facts.closing_references(
                loop["repo"], str(pr.get("body") or "")):
            return pr["number"]
    return None


# Only phrases that say "this waits for that". "after #N" or "needs #N" read as prose as often
# as not ("it broke after #12 merged"), and a false hold is the bug this replaced.
DEPENDS = (r"depends\s+on|depend\s+on|blocked\s+by|builds?\s+on|follow[-\s]?up\s+(?:to|of|on)|"
           r"requires")


def declared_open_pr(loop: dict, prs: list[dict], body: str) -> tuple[int, str] | None:
    """The first open PR of this repo an issue body says it depends on, with those words, else
    ``None`` (#686). A declaration is one of ``DEPENDS`` right before the PR (``#N``, ``PR #N``,
    ``owner/repo#N`` or its URL), as in "Depends on #12" or "Follow-up to PR #12"; a PR the body
    only mentions ("as #12 showed", a bare link) is never one. A merged or closed PR, or an
    issue, is not in the open listing: never held."""
    import re
    repo = re.escape(str(loop["repo"]))
    open_numbers = {pr["number"] for pr in prs if type(pr.get("number")) is int}
    pattern = re.compile(rf"\b(?:{DEPENDS})\s*:?\s+(?:(?:PR|pull\s+request)\s+)?"
                         rf"(?:(?:{repo})?#(\d+)(?!\d)|https://github\.com/{repo}/pull/(\d+)(?!\d))",
                         re.IGNORECASE)
    for match in pattern.finditer(str(body or "")):
        number = int(match.group(1) or match.group(2))
        if number in open_numbers:
            return number, " ".join(match.group(0).split())
    return None


def _skip_comment(loop: dict, number: int, pr: int) -> None:
    """Say once, as the triage login, why the issue is not handed to the fixer (best effort)."""
    login = config.triage_login(loop)
    if login:
        gh.api(loop, f"/repos/{loop['repo']}/issues/{number}/comments", method="POST",
               body={"body": f"PR #{pr} already fixes this; not handing it to the fixer."},
               login=login)


def hand_off(loop: dict, number: int, issue: dict, auto: bool) -> tuple[str, str, str, str]:
    """The steps both triggers share: the maintainer's label (#214) and the auto-offer (#232).

    The caller has checked who asked and that the live issue is eligible. Returns
    ``(kind, text, base, outcome)``; ``kind`` is ``skipped`` (an open PR already fixes it),
    ``dropped`` (the PR it waits on closed unmerged), ``held`` (waits for an open PR),
    ``unreadable`` (that PR is unreadable; the sweep retries), ``capped`` (``auto`` and the
    daily cap is spent) or ``queued``. Raises when GitHub state is unreadable or the enqueue
    fails (the exception then carries ``fix_base``).
    """
    from . import pacing, state as state_mod
    prs, error = gh.open_prs_read(loop)
    if prs is None:
        raise RuntimeError(f"open PR listing unreadable: {error}")
    existing = _closing(loop, prs, number)
    if existing is not None:
        _skip_comment(loop, number, existing)
        return "skipped", f"open PR #{existing} already fixes it", "", ""
    try:
        origin = origin_pr(loop, number)             # a seat's finding (#324) ...
    except Exception as exc:
        raise RuntimeError(f"lineage unreadable: {exc}") from exc
    why = ""
    if origin is None:                               # ... or a person's declared dependency
        declared = declared_open_pr(loop, prs, str((issue or {}).get("body") or ""))
        origin, why = declared if declared else (None, "")
    st = state_mod.state_for(loop)
    if number in st.fix_ask_open():               # #483: waiting for a maintainer's reply
        return "held", "waits for a maintainer's reply to the fixer's question or plan", "", ""
    if origin is None:
        st.fix_hold_drop(number)                     # an earlier hold no longer applies (#686)
    else:
        origin_state = pr_state(loop, origin)
        if origin_state is None:
            st.fix_hold_set(number, origin)          # the sweep retries
            return "unreadable", f"PR #{origin} unreadable; held", "", ""
        if origin_state == "open":
            hold(loop, st, number, origin, why)
            return "held", f"held until PR #{origin} merges", "", ""
        if origin_state == "closed":
            _drop_comment(loop, number, origin, bool(why))
            st.fix_hold_drop(number)
            return "dropped", f"PR #{origin} closed unmerged; finding is moot", "", ""
        st.fix_hold_drop(number)
    blockers = issue_deps.blocking(loop, st, number)   # #671: declared prerequisites
    if blockers:                                        # (#2150: an unreadable record holds)
        issue_deps.wait(loop, st, number, blockers)
        return "held", f"waits for prerequisite {issue_deps.names(blockers)}", "", ""
    st.dep_wait_drop(number)
    if auto and _capped(loop):
        return "capped", f"daily cap ({config.auto_fix_daily(loop)}) reached", "", ""
    from . import fix_batch
    try:
        base, outcome = queue_fix(loop, number)
    except fix_batch.Covered as exc:              # #3012 review F4: kept, not dropped
        fix_batch.wait(st, number, exc.primary)
        return "held", f"waits for the batch fix of #{exc.primary} to end", "", ""
    if auto and outcome in ("enqueued", "rearmed", "pending"):
        pacing.count_turn(loop["id"], AUTO_FIX_SEAT)
    return "queued", "", base, outcome


def auto_offer(loop: dict, number: int) -> str:
    """Host-side hand-off of a triaged issue to the fixer (#232); returns what happened.

    Called after the triage write is recorded; the triage seat never applies ``fix_label``. The
    same guards as a maintainer's label: the live issue must carry an ``auto_fix_labels`` label
    and no P0/P1/P2, no open PR may already fix it, a finding from an unmerged PR is held, and
    the lineage depth and the daily cap bound it. Best effort: never raises.
    """
    from .run_supervisor import issue_inputs
    try:
        if not config.auto_fix_labels(loop):
            return ""
        try:
            live = issue_inputs.issue_fix_issue(loop, number)   # open, allowlisted, eligible
        except Exception as exc:
            return f"not auto-offered: {exc}"
        depth = gate.isolated_supervisor(loop).filed_depth(loop["repo"], number)
        if depth is not None and depth > config.AUTO_FIX_MAX_DEPTH:
            return f"not auto-offered: lineage depth {depth} needs a person"
        kind, text, base, outcome = hand_off(loop, number, live, auto=True)
        if kind == "held":
            return text
        if kind != "queued":
            return f"not auto-offered: {text}"
        if outcome in ("enqueued", "rearmed", "pending"):
            _notice(loop, number, "fixing", 0,
                    f"auto-offered; fix turn queued from {loop['base']} at {base[:7]}", "queued")
        return f"auto-offered at {base[:7]}: {outcome}"
    except Exception as exc:
        return f"not auto-offered: {type(exc).__name__}: {exc}"
