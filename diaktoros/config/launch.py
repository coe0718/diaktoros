"""Diaktoros runs only from Hermes's default profile, for now (#2944).

Started from a named profile (``hermes -p X dk ...``), ``$HERMES_HOME`` is ``<root>/profiles/X``.
Hermes keeps its profiles under ``<root>/profiles``, but Diaktoros reads them under its launch
home, so the two disagree about every seat profile. Making them agree means sharing seat
profiles, gate shims, the route registry and seat locks between launch homes: #3172, not built.
Until then a named launch is refused, with what to run instead, at every entry point: every
``dk`` command (``cli._guard``), every gate before it reads its delivery or writes anything
(``refuse_entry``, from ``gate.failures.run``), and the run supervisor before a worker claims
anything (``refuse_entry``, from its ``main``). Every profile lookup (``config.profiles_root``,
``profile_dir``, ``profile_exists``) refuses too, as a backstop.
"""
from __future__ import annotations

import pathlib


def named(home: pathlib.Path) -> str:
    """The profile name when ``home`` is a named Hermes profile's home (``<root>/profiles/<name>``),
    as written or once its symlinks are resolved (review F9: an alias to a named profile is still
    that profile to Hermes), else ``""``. A symlinked default root resolves to a directory that is
    not under ``profiles``, so it stays default. Hermes's own deleted-profile tombstones
    (``profiles/.deleted``) are not profiles."""
    for path in (home, home.resolve()):
        if path.parent.name == "profiles" and not path.name.startswith("."):
            return path.name
    return ""


def refusal(name: str) -> str:
    return (f"Diaktoros was started from the named Hermes profile {name!r}. For now it runs only "
            "from the default profile, where Hermes keeps the seat profiles it lists (#2944). "
            "Run it as `hermes -p default dk ...` instead.")


def refuse_named(home: pathlib.Path) -> None:
    """Raise ``config.ConfigError`` when ``home`` is a named profile's (``refusal``)."""
    if name := named(home):
        from . import ConfigError
        raise ConfigError(refusal(name))


def refuse_entry(what: str) -> None:
    """At a process's entry, before it reads or writes anything: say why on stderr and exit 2
    when it runs from a named launch profile (#2944 review, F8: a gate or a worker that only
    refused once it resolved a profile had already enqueued or claimed work). Nothing is
    recorded, so nothing is re-driven: every attempt refuses the same way."""
    import sys
    from . import home
    if name := named(home()):
        print(f"[diaktoros] {what} refused: {refusal(name)}", file=sys.stderr)
        raise SystemExit(2)
