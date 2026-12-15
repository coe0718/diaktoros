"""The fixer's broker writes (#2789): its one push, moved unchanged out of ``RunBroker._dispatch``,
and its note (``fixer_notes``). Methods of :class:`~diaktoros.broker.ipc.RunBroker`. Shared names
are read from ``broker_ipc`` at call time, so a patch there reaches them, as in ``issues``.
"""
from __future__ import annotations

from .. import broker, config, fixer_notes, safe_push


class FixerWrites:
    """The fixer-side methods of :class:`~diaktoros.broker.ipc.RunBroker`."""

    def _push(self, request: dict) -> dict:
        """The fixer's one push: its checks, then the push under its intent
        (``_push_under_intent``). Moved unchanged out of ``RunBroker._dispatch`` (#2789)."""
        if set(request) != {"operation", "manifest"} or self.scope.role != "fixer":
            raise broker_ipc.ProtocolError("operation out of scope")
        hold = self._policy_hold()
        if hold:
            # (#81) Every write this turn would make is refused: say so before anything
            # else, instead of an unrelated "must publish a confirmed push first" or
            # "run capability already used" (or a late post-capability policy read).
            raise broker_ipc.ProtocolError(broker_ipc.FIXER_WRITE_DENIED.format(reason=hold))
        if self._used:
            raise broker_ipc.ProtocolError("run capability already used")
        reason = self._partial_view()
        if reason:
            # Before the capability, the policy reads and any Git call: a fixer that was not
            # shown the whole change cannot publish a change to it (#93, #110).
            raise broker_ipc.ProtocolError(broker_ipc.PARTIAL_VIEW_PUSH_REFUSAL.format(reason=reason[:300]))
        # The socket request and launch-time loop snapshot are not policy sources.
        # Reload the host-owned repository configuration at the write boundary.
        current_loop = config.by_repo(self.scope.repo)
        if current_loop is None or not config.unattended_fixer_push_enabled(current_loop):
            raise broker_ipc.ProtocolError("unattended fixer push is not enabled by the host operator")
        if (self._loop.get("repo") != current_loop.get("repo")
                or self._loop.get("id") != current_loop.get("id")
                or self._loop.get("state_dir") != current_loop.get("state_dir")):
            raise broker_ipc.ProtocolError("run configuration changed")
        # Validation precedes consuming the capability, but no write can be replayed.
        safe_push._manifest(request["manifest"])
        self._used = True
        try:
            # Lock covers the final host policy read and the complete ref operation.
            # Disable cannot return while an authorized push is still in progress.
            with config.push_policy_lock():
                current_loop = config.by_repo(self.scope.repo)
                if (current_loop is None or
                        not config.unattended_fixer_push_enabled(current_loop) or
                        current_loop.get('id') != self._loop.get('id') or
                        current_loop.get('state_dir') != self._loop.get('state_dir')):
                    raise broker_ipc.ProtocolError('unattended fixer push policy changed before write')
                # A newly enabled config must not authorize a worker that
                # was admitted while the policy was off (or a legacy row).
                if not self.scope.run_id or not self.scope.ledger_db:
                    raise broker_ipc.ProtocolError('host run admission unavailable')
                from ..run_supervisor import Supervisor
                supervisor = Supervisor(self.scope.ledger_db, create=False)
                if not supervisor.push_admitted(
                        self.scope.run_id, self.scope.repo, self.scope.number,
                        self.scope.head):
                    raise broker_ipc.ProtocolError('fixer push not authorized at run admission')
                result = self._push_under_intent(supervisor, current_loop, request)
        except (broker.BrokerDenied, broker_ipc.ProtocolError):
            raise
        except Exception:
            # Failure to obtain the policy lock or reload configuration is
            # pre-write; the capability was consumed but Git was not called.
            raise
        self._pushed_head = result["new_head"]
        return result

    def _record_note(self, request: dict) -> dict:
        """Keep the fixer's note on the host (#2789, ``fixer_notes``) for the next fix turn at
        this head. It spends no write and is no write record: a turn that leaves only a note
        still ends unpublished. Any other role is refused, and a no-write broker never gets here."""
        if set(request) != {"operation", "body"} or self.scope.role != "fixer":
            raise broker_ipc.ProtocolError("operation out of scope")
        body = request["body"]
        if (not isinstance(body, str) or not body.strip()
                or len(body.encode()) > fixer_notes.NOTE_MAX):
            raise broker_ipc.ProtocolError(f"a note must be non-empty text of at most "
                                f"{fixer_notes.NOTE_MAX} bytes; nothing was recorded")
        if not self.scope.run_id or not self.scope.ledger_db:
            raise broker_ipc.ProtocolError("host run ledger unavailable")
        from ..run_supervisor import Supervisor
        try:
            Supervisor(self.scope.ledger_db, create=False).record_note(
                self.scope.run_id, self.scope.repo, self.scope.number, self.scope.head, body)
        except ValueError as exc:
            raise broker_ipc.ProtocolError(f"{exc}; nothing was recorded") from exc
        return {"accepted": True}


# Last, so either module may be imported first: broker_ipc's class statement needs FixerWrites
# defined, and these methods read broker_ipc only when they run.
from . import ipc as broker_ipc  # noqa: E402
