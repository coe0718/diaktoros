"""One sandboxed reviewer turn on one pull request, writing nothing (``hermes dk try``, #2857).

A look before anything is set up: no loop, no seats, one read-only GitHub token. This module runs
the reviewer exactly as the loop does (the same prompt, sandbox, inference proxy and turn budget,
through ``trusted_turn.run_turn``) with two parts swapped for ones that need no loop:

* **the checkout** comes from ``try_stage``, which reads with the one token and does not require
  the loop's three identities (its docstring says what it keeps and drops);
* **the broker** is ``TryBroker``. The loop's broker, even in its no-write mode, authorizes a
  verdict by reading GitHub as the reviewer and consults the loop's ledger. This one is given
  no loop and no credential. It accepts one review, records it in memory, and refuses every
  other operation before looking at it. It cannot write to GitHub: it has nothing to write with.

So what comes back is what this reviewer would say about this pull request. It is a sample of
the reviewer, not of the loop, and its first look (it is shown no earlier review). Of the
loop's checks on a verdict, ``TryBroker`` keeps the two that need no loop: an approval of a
change the reviewer could not be shown whole is refused, and so is a review with no
``Not verified:`` line. The rest are not applied: the live CI gate, the findings ledger and
citation checks, the ``Interactions:`` rule, human-path holds and the second opinion. The
reviewer's prompt still describes them, so it may write as if they held.

Everything the turn creates on the host lives under one private temporary directory, removed
when ``review`` returns or raises. While it runs, ``selftest.github_read_only`` also refuses any
GitHub call from this process that is not a read, whatever code makes it.
"""
from __future__ import annotations

import json
import pathlib
import tempfile
from typing import NamedTuple

from . import broker, runtime_detect, trusted_turn, try_stage
from .broker import ipc as broker_ipc
from .trusted_fetch import FetchDenied

VERDICTS = ("APPROVE", "REQUEST_CHANGES")
# What the reviewer is told if it tries to file an issue: where to put the finding instead.
NOT_FILED = ("this is a trial review: no issue is filed; put the finding in your review body. "
             "Nothing was written")
ROUND_CAP = 3            # the loop's default cap, so the prompt reads as a first round of a loop's


class TryFailed(Exception):
    """The turn ended without a review. ``output`` is the end of what the sandbox printed."""

    def __init__(self, message: str, output: str = ""):
        super().__init__(message)
        self.output = output


class Review(NamedTuple):
    verdict: str             # APPROVE or REQUEST_CHANGES
    body: str
    head: str                # the commit it looked at
    ref: str
    base: str
    author: str              # "" when GitHub's answer is not a login
    fork: bool
    draft: bool
    not_exported: list       # paths the export left out: symlinks, submodules, .gitmodules
    partial: str             # why the reviewer could not be shown the whole change, or ""
    tokens_in: int
    tokens_out: int


class TryBroker(broker_ipc.RunBroker):
    """The reviewer's broker with nothing behind it: one review, recorded, never sent.

    It reuses ``RunBroker``'s socket and framing, and replaces the whole of its dispatch. The
    loop it hands the base class is empty, so even a path this class did not mean to keep has no
    repository, token or ledger to act on."""

    def __init__(self, scope: broker_ipc.RunScope, directory):
        super().__init__({}, scope, directory, no_write=True)

    def _dispatch(self, raw: bytes) -> object:
        self.requests += 1
        request = json.loads(raw)
        if isinstance(request, dict) and request.get("operation") == "file_issue":
            raise broker_ipc.ProtocolError(NOT_FILED)
        if not isinstance(request, dict) or request.get("operation") != "review":
            raise broker_ipc.ProtocolError("operation out of scope")
        self._review_fields(request, raw)
        verdict, body = request["verdict"], request["body"]
        if (not isinstance(verdict, str) or not isinstance(body, str)
                or len(body.encode()) > broker_ipc.MAX_BODY):
            raise broker_ipc.ProtocolError("invalid review fields")
        if self._used:
            raise broker_ipc.ProtocolError("run capability already used")
        if verdict not in VERDICTS or not body.strip():
            raise broker.BrokerDenied("invalid review verdict or empty body")
        # The two refusals of the loop's broker that need no loop, in its order, so the reviewer
        # meets here what its prompt says it will. Neither spends the one review.
        if verdict == "APPROVE" and self.scope.partial_view:
            # It was not shown the whole change, so it cannot approve it (#93, #110).
            raise broker_ipc.ProtocolError(broker_ipc.PARTIAL_VIEW_REFUSAL.format(
                reason=self.scope.partial_view[:300]))
        if not broker.has_not_verified(body):
            raise broker_ipc.ProtocolError(broker.NOT_VERIFIED_REFUSAL)
        self._used = self.completed = True
        self.recorded.append({"verdict": verdict, "body": body})
        return {"recorded": True}


class _Sample:
    """``trusted_turn.run_turn``'s ``sample``: this turn's checkout and broker."""

    def __init__(self, token_file: pathlib.Path, on_staged=None):
        self._token_file, self._on_staged = token_file, on_staged
        self.staged: try_stage.Staged | None = None

    def checkout(self, _loop, scope, sandbox_root, not_exported: list) -> pathlib.Path:
        staged = try_stage.stage(self._token_file, repo=scope.repo, number=scope.number,
                                 sandbox_root=sandbox_root)
        if staged.head != scope.head:        # the prompt was built for another commit
            raise FetchDenied("stale PR head")
        not_exported.extend(staged.not_exported)
        self.staged = staged
        if self._on_staged is not None:
            self._on_staged(staged)
        return staged.checkout

    def broker(self, scope, directory) -> TryBroker:
        return TryBroker(scope, directory)


def _loop(repo: str, token_file: pathlib.Path, state: pathlib.Path) -> dict:
    """The least a turn reads of a loop: where to read (one token) and where to put its files."""
    return {**try_stage._loop(repo, token_file), "id": "try", "state_dir": str(state),
            "cap": ROUND_CAP, "seats": {}}


FAILED_HEAD = ("The reviewer is told this, and a failed check is a blocking finding for it "
               "whether or not this repository requires that check; expect a block that is about "
               "CI, not the diff.")
REFUSED_HEAD = ("The reviewer is told an approval is refused while CI is cancelled, unread or "
                "missing a required check; expect no approval, for CI, not the diff.")
LISTED, NAME_MAX = 3, 60        # names shown per kind, and each name's length (docs/commands.md)


def ci_note(state, clean=str) -> str:
    """One line on the head's CI (``ci.read``'s answer) for someone about to spend a turn on it.

    The reviewer's prompt carries the same facts, and tells it a *failed* check is a blocking
    finding. On a repository whose policy is not the loop's, that turns a failing optional check
    into the review's first finding; saying so first costs no model tokens. A failed check gets
    that warning. Every other head ``ci.approval_refusal`` refuses (cancelled, unreadable, a
    required check not reported) gets ``REFUSED_HEAD``, since the prompt says an approval is
    refused there too (#2912). A head that is only still running gets neither: it is not a pass,
    and nothing refuses it.

    ``clean`` is applied to each check name *before* it is cut to length. Names are GitHub's
    text; a caller that redacts must do it on the whole name, because a secret cut in half no
    longer matches anything (#2903)."""
    from .ci import approval_refusal
    if state is None:
        return "CI at head: could not be read. " + REFUSED_HEAD
    kinds = [("passed", state.passed), ("failed", state.failed), ("cancelled", state.cancelled),
             ("still running", state.pending), ("required but not reported", state.missing)]
    if not any(names for _kind, names in kinds):
        return "CI at head: no checks reported."
    parts = []
    for kind, names in kinds:
        if names:
            shown = ", ".join(str(clean(name))[:NAME_MAX] for name in names[:LISTED])
            more = f", and {len(names) - LISTED} more" if len(names) > LISTED else ""
            parts.append(f"{len(names)} {kind}" + ("" if kind == "passed" else f" ({shown}{more})"))
    warn = FAILED_HEAD if state.failed else REFUSED_HEAD if approval_refusal(state) else ""
    return f"CI at head: {', '.join(parts)}." + (" " + warn if warn else "")


def _prompt(loop: dict, repo: str, number: int, head: str):
    """``(change, prompt, CI state)`` for a first look at ``head``: the loop's own reviewer
    prompt, and the head's CI exactly as that prompt was written from it."""
    from .run_supervisor.pr_facts import pr_change
    from .run_supervisor.turn_prompts import isolated_prompt
    row = {"seat": "reviewer", "repo": repo, "pr": number, "head": head}
    ci_seen: list = []
    try:
        change = pr_change(loop, row)
        # A first look: no earlier verdict or answer is shown (as ``corpus.live_review``).
        prompt = isolated_prompt(loop, row, [], change=change, ci_seen=ci_seen)
    except ValueError as exc:     # unreadable just now, or the head moved under the read
        raise TryFailed(f"could not read the pull request: {exc}") from exc
    return change, prompt, ci_seen[-1]


def review(token_file, *, repo: str, number: int, settings: dict, reviewer,
           timeout: int, before_turn=None, on_staged=None) -> Review:
    """Run one reviewer turn on pull request ``number`` of ``repo`` and return its review.

    ``token_file`` holds a GitHub token that can read the repository; nothing needs it to write.
    ``settings`` is the runtime file's content (``runtime_detect``) and ``reviewer`` a
    ``seat_model.SeatInference``: the sandbox and the model, both the caller's to choose.

    ``before_turn``, when given, is called once with the head's CI state as the reviewer's
    prompt has it (``ci.read``'s answer, for ``ci_note``), after the prompt is built and before
    the sandbox starts: the last moment nothing has been spent. ``on_staged``, when given, is
    called once with the ``try_stage.Staged`` checkout, after the head is on disk and still
    before the sandbox starts: the first moment the repository's own files can be read.

    Raises ``FetchDenied`` when the pull request cannot be staged, ``TryFailed`` when it cannot be
    read for the prompt, the turn ends without a review or runs past ``timeout``, and whatever
    ``run_turn`` raises for a sandbox it could not run."""
    from . import selftest
    token_file = pathlib.Path(token_file)
    # Belt and braces around a turn that has no way to write anyway: any GitHub call from this
    # process that is not a read is refused while it runs, and its sockets get the short temp
    # directory the worker's do.
    with selftest.github_read_only(), selftest.worker_tempdir(), \
            tempfile.TemporaryDirectory(prefix="dk-try-") as tmp:
        root = pathlib.Path(tmp)
        loop = _loop(repo, token_file, root / "state")
        pr = try_stage._pull(loop, repo, number)
        head = pr["head"]["sha"]
        change, prompt, ci_state = _prompt(loop, repo, number, head)
        # Host-built, like every field of a scope: a reviewer that could not be shown the whole
        # change is told so in its prompt, and ``TryBroker`` refuses its approval.
        scope = broker_ipc.RunScope(repo, number, head, "reviewer", pr["head"]["ref"],
                                    partial_view=change.partial)
        if before_turn is not None:
            # The very state the prompt was written from, not a second read: a check can finish
            # between two reads, and the person would be told the opposite of the reviewer (#2906).
            before_turn(ci_state)
        sample, observed = _Sample(token_file, on_staged), {}
        try:
            code = trusted_turn.run_turn(
                loop, scope, **runtime_detect.turn_paths(settings), upstream=reviewer.upstream,
                key=reviewer.key, model=reviewer.model, prompt=prompt, review_diff=change.diff,
                api_mode=reviewer.api_mode, credential=reviewer.credential_provider(),
                proxy_model=reviewer.proxy_model, client_identity=reviewer.client_identity,
                reasoning_effort=getattr(reviewer, "reasoning_effort", "") or "",
                timeout=timeout, work_root=root / "runs", no_write=True, observed=observed,
                sample=sample)
        except trusted_turn.TurnDenied as exc:
            raise TryFailed(str(exc), _tail(observed)) from exc
        except trusted_turn.TurnBudgetExceeded as exc:     # the sandbox was killed (#2901)
            raise TryFailed(f"the reviewer ran past its {exc.budget}s budget and was stopped",
                            _tail(observed)) from exc
        submissions = observed.get("submissions") or []
        if code != 0 or not submissions:
            raise TryFailed(f"the reviewer ended without a review (exit status {code})",
                            _tail(observed))
        last, staged = submissions[-1], sample.staged
        return Review(last["verdict"], last["body"], staged.head, staged.ref, staged.base,
                      staged.author, staged.fork, staged.draft, list(staged.not_exported),
                      change.partial,
                      int(observed.get("tokens_in") or 0), int(observed.get("tokens_out") or 0))


def _tail(observed: dict, lines: int = 20) -> str:
    text = (observed.get("stderr") or observed.get("stdout") or "").strip()
    return "\n".join(text.splitlines()[-lines:])
