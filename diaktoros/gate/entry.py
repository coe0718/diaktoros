"""A gate's first step, split out of ``failures``, which is at its size cap."""
from __future__ import annotations

import io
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
