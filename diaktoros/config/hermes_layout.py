"""Where Hermes keeps its profiles, as Hermes decides it (#2944).

Hermes's root holds the default profile and ``profiles/<name>`` for every other one. Started
from a named profile (``hermes -p X ...``), ``$HERMES_HOME`` is that profile's home, not the root;
Hermes walks back up (``hermes_constants.get_default_hermes_root``): a home under the native one
(``~/.hermes``, plus ``HERMES_DATA_DIR_SUFFIX``) has the native home as its root; a custom home
shaped ``<root>/profiles/<name>`` has ``<root>``; any other home is its own root. ``root_of``
applies the same rule, so Diaktoros reads the profiles Hermes lists and makes. It is not
imported from Hermes: the plugin is stdlib-only and must work on Hermes pins that predate it.

Only profiles follow the root. What the plugin keeps (loop files, runtime file, ledger, state,
token files, backups) stays under the launch home, ``config.home()``.
"""
from __future__ import annotations

import os
import pathlib


def native_home() -> pathlib.Path:
    """Hermes's platform default home (POSIX; the plugin does not run on Windows)."""
    return pathlib.Path.home() / (".hermes" + os.environ.get("HERMES_DATA_DIR_SUFFIX", ""))


def root_of(home: pathlib.Path) -> pathlib.Path:
    """The Hermes root that holds the Hermes home ``home``."""
    native = native_home()
    try:
        home.resolve().relative_to(native.resolve())
        return native
    except (ValueError, OSError):
        pass
    return home.parent.parent if home.parent.name == "profiles" else home
