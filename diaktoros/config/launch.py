"""Diaktoros runs only from Hermes's default profile, for now (#2944).

Started from a named profile (``hermes -p X dk ...``), ``$HERMES_HOME`` is ``<root>/profiles/X``.
Hermes keeps its profiles under ``<root>/profiles``, but Diaktoros reads them under its launch
home, so the two disagree about every seat profile. Making them agree means sharing seat
profiles, gate shims, the route registry and seat locks between launch homes: #3172, not built.
Until then every profile lookup (``config.profile_dir``, ``config.profiles_root``) refuses a named
launch, with what to run instead. That covers every entry point that resolves a profile: the
CLI, a gate, and a worker a parent started, since a worker inherits the parent's
``HERMES_HOME``.
"""
from __future__ import annotations

import pathlib


def named(home: pathlib.Path) -> str:
    """The profile name when ``home`` is a named Hermes profile's home (``<root>/profiles/<name>``),
    else ``""``. Hermes's own deleted-profile tombstones (``profiles/.deleted``) are not profiles."""
    return home.name if home.parent.name == "profiles" and not home.name.startswith(".") else ""


def refusal(name: str) -> str:
    return (f"Diaktoros was started from the named Hermes profile {name!r}. For now it runs only "
            "from the default profile, where Hermes keeps the seat profiles it lists (#2944). "
            "Run it as `hermes -p default dk ...` instead.")


def refuse_named(home: pathlib.Path) -> None:
    """Raise ``config.ConfigError`` when ``home`` is a named profile's (``refusal``)."""
    if name := named(home):
        from . import ConfigError
        raise ConfigError(refusal(name))
