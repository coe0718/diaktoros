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
    """The profile name when ``home`` is a named Hermes profile's home, else ``""``, decided the
    way Hermes decides its root (``hermes_constants._hermes_root_of``):

    - a home that resolves inside the native home (``~/.hermes``) is that root's: named only when
      it resolves to ``<native>/profiles/<name>``. So an alias inside the root to a profile is
      named (review F9), and a native home that is itself a symlink stays default whatever its
      target is called (review F10);
    - any other home is a custom root, read as written once its ``..`` are applied as the OS
      applies them (``layout_home``): ``<root>/profiles/<name>`` is named (review round 8, F11).

    Hermes's deleted-profile tombstones (``profiles/.deleted``) are not profiles. In a worker the
    run supervisor started, ``home`` is read as its parent spelled it (``as_launched``)."""
    home = as_launched(home)
    try:
        parts = home.resolve().relative_to(native_home().resolve()).parts
    except ValueError:
        spelled = layout_home(home)
        parts = (spelled.parent.name, spelled.name)
    if len(parts) == 2 and parts[0] == "profiles" and not parts[1].startswith("."):
        return parts[1]
    return ""


def layout_home(home: pathlib.Path) -> pathlib.Path:
    """``home`` with its ``..`` applied as the OS applies them, as Hermes's
    ``hermes_constants._apply_pardir`` does before it reads a profile layout: on POSIX a ``..``
    after a symlink climbs the link's target, and any other ``..`` drops the component before it,
    which keeps the spelling of a symlinked root; Windows collapses them lexically. Unchanged
    with no ``..``. So ``<root>/profiles/x/../work`` is the profile ``work``."""
    import os
    spelled = str(home)
    if os.pardir not in home.parts or "\0" in spelled:
        return home
    if os.name == "nt":
        return pathlib.Path(os.path.normpath(spelled))
    path = os.sep
    for part in (spelled if os.path.isabs(spelled) else os.path.join(os.getcwd(), spelled)).split(os.sep):
        if part == os.pardir:
            path = os.path.dirname(os.path.realpath(path) if os.path.islink(path) else path)
        elif part and part != os.curdir:
            path = os.path.join(path, part)
    return pathlib.Path(path)


NATIVE_ENV = "LAUNCH_NATIVE_HOME"  # read through envnames: DIAKTOROS_ or the old prefix


def native_home() -> pathlib.Path:
    """Hermes's native home (``~/.hermes`` plus ``HERMES_DATA_DIR_SUFFIX``), or, in a worker the
    run supervisor started, its parent's, which it hands down in ``NATIVE_ENV``: the worker runs
    with ``HOME`` and ``HERMES_HOME`` both set to the resolved launch home, so its own ``~`` says
    nothing about where the native home is (#2944 review round 6, F10)."""
    import os
    from .. import envnames
    if handed := envnames.get(NATIVE_ENV):
        return pathlib.Path(handed)
    return pathlib.Path.home() / (".hermes" + os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))


LAUNCH_ENV = "LAUNCH_HOME"  # read through envnames, as NATIVE_ENV


def as_launched(home: pathlib.Path) -> pathlib.Path:
    """``home`` as the run supervisor's parent spelled it, when the parent handed down a home
    (``LAUNCH_ENV``) that resolves to the same place; else ``home``. The worker gets the resolved
    home, and a custom default root that is an alias of ``<root>/profiles/<name>`` reads as named
    resolved, but as its own root as written (#2944 review round 7, F10)."""
    from .. import envnames
    handed = envnames.get(LAUNCH_ENV)
    if handed:
        try:
            if pathlib.Path(handed).resolve() == home.resolve():
                return pathlib.Path(handed)
        except OSError:
            pass
    return home


def handed_down() -> dict[str, str]:
    """What a worker's environment carries for ``native_home`` and ``as_launched``: the run
    supervisor builds it from scratch, with ``HOME`` and ``HERMES_HOME`` set to the resolved
    launch home (``run_supervisor.workers``), so the parent's own spelling goes with it. Both are
    made absolute against the parent's working directory, which the worker does not share, without
    resolving a link or a ``..`` away (review round 9, F13: a relative alias missed its home)."""
    from .. import envnames
    from . import home
    return {envnames.name(NATIVE_ENV): str(native_home().absolute()),
            envnames.name(LAUNCH_ENV): str(as_launched(home()).absolute())}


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
