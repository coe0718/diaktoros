"""A gate's first step, split out of ``failures``, which is at its size cap."""
from __future__ import annotations

import io
import pathlib
import sys

from ..config import launch


def read_delivery(gate: str) -> str:
    """The delivery on stdin, read once and put back for the gate's ``main``. Started from a named
    Hermes launch profile the gate is refused first, before it reads or writes anything (#2944
    review, F8; ``launch.refuse_entry``)."""
    launch.refuse_entry(gate)
    raw = sys.stdin.read()
    sys.stdin = io.StringIO(raw)
    return raw


SERVING_ENV = "GATEWAY_HOME"   # read through envnames; ``shims.SHIM`` sets it by its full name


def serving_home():
    """The home the gateway running this gate serves: the ``HERMES_HOME`` it gave the gate's shim,
    which pins ``HERMES_HOME`` to the launch home and hands the gateway's on in ``SERVING_ENV``
    (``gate.shims``). A standalone profile gateway reads its own script timeout, so the gate fits
    its budget to that home's (#3182). Only the launch home or one of its profiles counts; anything
    else, or no value (a gate not run through a shim), is the launch home."""
    from .. import config, envnames
    home = config.home()
    handed = envnames.get(SERVING_ENV)
    if handed:
        try:
            served = launch.layout_home(pathlib.Path(handed))   # its ``..`` as Hermes reads them
            if served.resolve() == home.resolve():
                return home
            # By its parent, so a profile home that is itself a link still counts as that profile.
            if (served.parent.resolve() == (home / "profiles").resolve()
                    and served.name and not served.name.startswith(".")):
                return home / "profiles" / served.name
        except (OSError, RuntimeError, ValueError):
            pass
    return home
