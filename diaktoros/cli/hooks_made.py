"""The repository webhooks a command created, by ID, for a caller that must take them back.

``apply --hooks`` creates what is missing and says so in lines. A caller that runs it as a verb
and may have to undo it (the wizard's webhooks part, #3378) must delete the hooks that run
created and no other: a hook with the same route name can be another installation's, made a
moment before. ``common._create_hooks`` notes each hook GitHub confirmed here; ``recording``
collects them for the length of a ``with``. While one is open, the cleanup inside that create
(``hook_rollback``) deletes confirmed hooks alone too, and names one it cannot be sure of.
"""
from __future__ import annotations

import contextlib

_open: list[list[int]] = []


@contextlib.contextmanager
def recording():
    made: list[int] = []
    _open.append(made)
    try:
        yield made
    finally:
        _open[:] = [each for each in _open if each is not made]


def tracked() -> bool:
    """Whether a caller is recording: it deletes by these IDs, so nothing is to be guessed."""
    return bool(_open)


def note(hook_id: int) -> None:
    for made in _open:
        made.append(hook_id)
