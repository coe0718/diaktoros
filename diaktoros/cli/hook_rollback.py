"""Removing the repo hooks an unfinished hook install made (#2920).

``cli.common._install_hooks`` creates a loop's hooks one POST at a time. When one fails, or
the operator presses Ctrl-C partway, the ones already made are deleted here, so the repo is
left as it was found. Ctrl-C is held off while that runs (``shield``).

It does not import ``cli.common``, which uses it: the caller passes its own hook listing.
"""
from __future__ import annotations

from .. import config, gh
from .shield import shielded


def take_back(loop: dict, login: str | None, baseline: list, target_urls: set, created: list,
              listing) -> list[str]:
    """Delete the hooks made since ``baseline``; what could not be undone, as lines.

    ``created`` is the ids GitHub confirmed. A POST whose response was lost may still have made
    a hook, and Ctrl-C in the middle of one leaves exactly that, so ``listing()`` (the repo's
    hooks now) is compared with ``baseline`` too: a hook at one of ``target_urls`` that was not
    there before is this install's."""
    failures = []
    with shielded():
        try:
            known = {hook["id"] for hook in baseline}
            created = list(set(created) | {hook["id"] for hook in listing()
                           if hook["id"] not in known and hook["config"]["url"] in target_urls})
        except Exception as read_exc:
            failures.append(f"cannot identify newly created hooks: {read_exc}")
        for hook_id in created:
            try:
                gh.api(loop, f"/repos/{loop['repo']}/hooks/{hook_id}", method="DELETE",
                       login=login)
                if any(hook["id"] == hook_id for hook in listing()):
                    raise config.ConfigError("still present after DELETE")
            except Exception as rollback_exc:
                failures.append(f"hook {hook_id}: {rollback_exc}")
    return failures
