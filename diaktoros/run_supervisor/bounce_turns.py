"""The bounce turn's steps (#2795), out of ``turns`` at its size limit: its launch, and its end.

``BounceTurns`` is a mixin like ``shadow_turns.ShadowTurns``: ``Supervisor`` inherits it, so a
test's ``patch.object(Supervisor, ...)`` works with one binding. ``ClaimAndLaunch`` calls the steps
as ``self.<step>``.
"""
from __future__ import annotations

from .. import bounce
from . import turn_prompts
from .turns import _Launch, _Turn


class BounceTurns:
    def _prepare_bounce_launch(self, turn: _Turn, head: dict) -> _Launch | None:
        """The gate sent this head back to the fixer before its review. No verdict is
        answered; why is re-read now, and a head with nothing left to send back ends the run
        (``bounce.after_turn`` then hands it to the reviewer gate)."""
        from .. import config, state as state_mod
        from ..broker import ipc as broker_ipc
        row, loop = turn.row, turn.loop
        if self._policy_hold(turn):
            return None
        if not config.bounce_before_review(loop):
            raise ValueError('bounces before review are off for this loop')
        st = state_mod.state_for(loop)
        why = bounce.reason(loop, row['pr'], self.db, bounce.round_of(row['turn_key']))
        if not why:
            raise ValueError(bounce.NOTHING_LEFT)
        return _Launch(turn_prompts.bounce_prompt(loop, row, st, why, self.db), broker_ipc.RunScope(
            row["repo"], row["pr"], row["head"], row["seat"], head["ref"], row['id'],
            str(self.db), row['generation'], bounce=True))

    def _bounce_failed_at_claim(self, row) -> None:
        """A bounce whose claim-time read failed for good never reaches a worker's end: its
        head is handed on here, as ``_bounce_ended`` does (#2795 review). Best effort."""
        from .. import config
        loop = config.by_repo(row['repo']) if bounce.is_bounce(row['turn_key']) else None
        if loop is not None:
            bounce.after_turn(loop, row, 'failed', self.db)

    def _bounce_ended(self, turn: _Turn, state) -> None:
        """A bounce turn that ended without a push hands its head to the reviewer gate
        (``bounce.after_turn``). Best effort, like every notice of a turn's end."""
        if turn.row is not None and turn.loop is not None and bounce.is_bounce(turn.row['turn_key']):
            bounce.after_turn(turn.loop, turn.row, state, self.db)
