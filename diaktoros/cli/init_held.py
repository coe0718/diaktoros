"""How a new loop on the sweep is born: armed, or held until ``arm`` (#2991, #3017).

Plain ``init`` arms it at birth: pull requests opened from now on are its own. ``init --held``
(what ``setup`` runs) pauses it, so it is not live until ``setup``'s checks have passed and its
arm step, or ``hermes dk arm``, says so.

The pause is part of the install, not something done after it (#3024 review, F1 and F2). It is
written and read back while the loop is still marked as installing, when nothing runs it
(``config.install_marker``): there is no moment at which the watchdog can find the loop
installed and not yet paused, and an install that dies before the pause leaves a loop every
reader refuses. An install that cannot be held is taken back, and ``init`` returns 2.
"""
from __future__ import annotations

from .. import app_ingress, config, watch_sweep_ingress
from .. import state as state_mod


class Hold:
    """The pause of one ``init --held``; nothing at all for any other install."""

    def __init__(self, args, loop: dict):
        self.loop = loop
        self.under = getattr(args, "held_as", "") or ""
        self.wanted = (bool(getattr(args, "held", False) or self.under)
                       and config.sweep_ingress(loop))
        self.ours = False            # this install set the flag: taking it back unsets it

    def take(self) -> str:
        """Pause the loop and read the pause back: ``""``, or why it is not held."""
        if not self.wanted:
            return ""
        try:
            st = state_mod.state_for(self.loop)
            was = app_ingress.pause_flag(st)
            if was is None:
                return "the pause flag in its state directory cannot be read"
            self.ours = was is False     # before the write: an interrupt after it still undoes
            # The id it is held under, or none, and no arming time: never what an earlier
            # install of this id left in the state directory (#3024 review: F3, F7).
            app_ingress.set_paused(st, True, **{watch_sweep_ingress.HELD: self.under or None,
                                                watch_sweep_ingress.KEY: None})
            if (watch_sweep_ingress.snapshot(st) != (True, None)
                    or watch_sweep_ingress.held_as(st) != self.under):
                return "the pause flag was written and does not read back as set"
        except Exception as exc:
            return f"the pause flag could not be written ({exc})"
        return ""

    def let_go(self) -> None:
        """After an install was taken back: a flag this install set is unset, so a later
        ``init`` of the same id is not born paused by this one. Only when the loop's config is
        gone. An install that had finished when it was interrupted stays, and stays held; so
        does one whose rollback failed (#3024 review round 2, F1)."""
        if self.ours and not (config.config_dir() / f"{self.loop['id']}.json").exists():
            try:
                app_ingress.set_paused(state_mod.state_for(self.loop), False)
            except Exception:
                pass                 # the config is going too: nothing reads this flag


def born(args, loop: dict) -> None:
    """Say how the installed loop starts; an armed one gets its boundary recorded here."""
    lid = loop["id"]
    if getattr(args, "held", False) or getattr(args, "held_as", ""):
        print(f"  held: paused until `hermes dk arm --loop {lid}`; the watchdog delivers nothing "
              "for it yet")
    elif not watch_sweep_ingress.mark_armed(loop):
        print(f"  ⚠️ {watch_sweep_ingress.UNMARKED.format(lid=lid)}")
    elif app_ingress.pause_flag(state_mod.state_for(loop)) is not False:
        # `mark_armed` leaves the flag as it reads, and the state directory outlives
        # `uninstall`: a pause from an earlier install of this id (a held one never started,
        # say) is still there. Not changed here; said, so "armed at install" is not assumed.
        print(f"  ⚠️ paused: its state directory still holds a pause from an earlier install of "
              f"{lid!r}, so nothing is delivered for it. `hermes dk arm --loop {lid}` starts it")
