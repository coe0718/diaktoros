"""``setup``'s arm step for a loop that hears from the watchdog's sweep (#2991, #3017).

``setup`` arms only after a clean ``doctor`` and ``selftest``, and only when asked. A loop on
the sweep has no hooks to leave paused, and ``init`` on its own arms one at birth, so the
``init`` that ``setup`` runs installs it held (``init --held``: paused, no arming time) and
this step is what starts it. Until it does, the watchdog delivers nothing for the loop: a
``setup`` that stopped at a failed check has not left a live loop behind.
"""
from __future__ import annotations

from .. import app_ingress, config
from .. import state as state_mod
from .prompts import _agree


def arm_step(args, loop: dict, interactive: bool, verb) -> int | None:
    """The arm step for ``loop`` when it is on the sweep; ``None`` when it is not (the caller
    goes on to the repo hooks). ``verb`` runs a ``hermes dk`` verb, as ``setup`` runs them."""
    if not config.sweep_ingress(loop):
        return None
    lid = loop["id"]
    flag = app_ingress.pause_flag(state_mod.state_for(loop))
    if flag is False:
        # Installed by `init` itself (armed at birth), or armed since: nothing to ask.
        print("   ✅ live already: the watchdog's next run delivers this loop's pull requests "
              f"(`hermes dk arm --loop {lid} --pause` holds it)")
        return 0
    if flag is None:
        # Unreadable or malformed (#3062): the sweep drops deliveries (fails closed), but this is
        # damaged state, not a pause, so it is not called held and setup does not end as done.
        print(f"   ⚠️ the pause flag ({app_ingress.FILE}) cannot be read or is malformed: nothing "
              "is delivered, but the loop is not known to be held")
    if not (args.arm or _agree("Start the loop now? The watchdog's next run delivers its pull "
                               "requests.", False, interactive, False)):
        if flag is None:
            print(f"   not started. `hermes dk arm --loop {lid}` rewrites the flag and starts "
                  f"the loop; `hermes dk arm --loop {lid} --pause` rewrites it held")
            return 1
        print(f"   held: paused, so nothing is delivered. When ready: hermes dk arm --loop {lid}")
        return 0
    rc = verb("arm", f"--loop={lid}")
    print("\nsetup complete: the loop is live" if rc == 0 else
          "\narm was not confirmed — see above; re-running setup is safe")
    return rc
