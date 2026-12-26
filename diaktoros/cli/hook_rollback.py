"""Removing the repo hooks an unfinished hook install made (#2920).

``cli.common._install_hooks`` creates a loop's hooks one POST at a time. When one fails, or
the operator presses Ctrl-C partway, the ones already made are deleted here, so the repo is
left as it was found. Ctrl-C is held off while that runs, and the whole of it is given
``LIMIT`` seconds (``shield``): a GitHub call's own timeout starts only when the request is
sent, and what comes before it (a credential, a cache read) can wait with no end.

It does not import ``cli.common``, which uses it: the caller passes its own hook listing.
"""
from __future__ import annotations

from .. import config, gh
from .shield import Stalled, bounded, shielded

LIMIT = 120.0         # seconds for the whole cleanup: a few GitHub calls, each with a timeout


def take_back(loop: dict, login: str | None, baseline: list, unsure_urls: set, created: list,
              listing, guess: bool = True) -> list[str]:
    """Delete the hooks made since ``baseline``; what could not be undone, as lines.

    ``created`` is the ids GitHub confirmed. A POST whose response was lost may still have made
    a hook, and Ctrl-C in the middle of one leaves exactly that. ``unsure_urls`` is the URL of
    such a POST (empty when every POST was answered, a refusal included: then only ``created``
    is deleted). ``listing()`` (the repo's hooks now) is compared with ``baseline``: a hook at
    one of ``unsure_urls`` that was not there before is taken to be this install's and deleted.

    That is a guess: the hook can be someone else's, made at the same address in the same
    moment. A caller that answers for exactly the hooks it created (``hooks_made``, the
    wizard's webhooks part, #3487) passes ``guess=False``: such a hook is left and named."""
    failures = []
    try:
        with shielded(), bounded(LIMIT):
            try:
                known = {hook["id"] for hook in baseline} | set(created)
                maybe = [hook["id"] for hook in (listing() if unsure_urls else [])
                         if hook["id"] not in known and hook["config"]["url"] in unsure_urls]
                if guess:
                    created = [*created, *maybe]
                else:
                    failures += [
                        f"hook {number} appeared while a hook's creation went unanswered. It may "
                        "be that hook or someone else's, so it was left: `gh api -X DELETE "
                        f"repos/{loop['repo']}/hooks/{number}`" for number in maybe]
            except Stalled:
                raise
            except Exception as read_exc:
                failures.append(f"cannot identify newly created hooks: {read_exc}")
            for hook_id in created:
                try:
                    gh.api(loop, f"/repos/{loop['repo']}/hooks/{hook_id}", method="DELETE",
                           login=login)
                    if any(hook["id"] == hook_id for hook in listing()):
                        raise config.ConfigError("still present after DELETE")
                except Stalled:
                    raise
                except Exception as rollback_exc:
                    failures.append(f"hook {hook_id}: {rollback_exc}")
    except Stalled as stop:
        failures.append(f"the hook cleanup was {stop}; hooks it created may still be there")
    return failures
