"""How ``config`` refuses a loop whose install has not finished (``install_marker``, #2923).

The loaders are in ``config/__init__.py``, which is at its size limit; the rule for each is the
decorator it wears, here:

* ``load_id`` (and the reader-repair loader) refuse a marked loop: asked for by name, a loop
  is asked for to be acted on. The loader's own refusals come first (no such loop, a broken
  file), so a marker with no config beside it marks nothing.
* ``all_loops`` lists a marked loop all the same: it exists, it owns its routes and its
  repository, and one loop's install must not stop every other loop.
* ``by_repo`` refuses when the loop it found for the repository is marked: that repository's
  loop is not installed yet. Every other repository's is returned as before.
"""
from __future__ import annotations

import functools

from . import install_marker


def _refuse(loop_id: str) -> None:
    if unfinished := install_marker.refusal(loop_id):
        from . import ConfigError
        raise ConfigError(unfinished)


def guarded(load):
    """For a loader taking a loop's id first: what it returns, unless that loop is marked."""
    @functools.wraps(load)
    def loaded(loop_id, *args, **kwargs):
        loop = load(loop_id, *args, **kwargs)
        if loop is not None:
            _refuse(loop_id)
        return loop
    return loaded


def lists(listed):
    """For ``config.all_loops``: marked loops are listed with the rest."""
    @functools.wraps(listed)
    def every(*args, **kwargs):
        with install_marker.listing():
            return listed(*args, **kwargs)
    return every


def guarded_repo(find):
    """For ``config.by_repo``: the loop it finds, unless that loop is marked."""
    @functools.wraps(find)
    def found(*args, **kwargs):
        loop = find(*args, **kwargs)
        if loop:
            _refuse(loop["id"])
        return loop
    return found


def loops_to_run(loop_id: str | None = None) -> list[dict]:
    """The loop named, or every loop, for a verb that acts on them (``doctor``, ``arm``): all
    or nothing, as ``all_loops`` is, and a loop whose install has not finished is a refusal,
    not something to act on."""
    from . import all_loops, load_id
    loops = [load_id(loop_id)] if loop_id else all_loops()
    for loop in loops:
        _refuse(loop["id"])
    return loops
