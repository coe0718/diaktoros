"""One shell command on one path that says whether it failed, for a test that must know which of
several reads was refused (#3403: ``tests/test_route_worker_vertical.py``).

It sits here, outside ``tests/``, so the host's base-failure proof (``change_proof``) runs a PR's
tests against the base's copy and not the PR's. What a test reads stays in the test: outside
``tests/``, Hermes's install scan calls a read of its secrets file critical, and refuses the install.
"""
from __future__ import annotations

import shlex


def attempt(command: str, path, name: str) -> str:
    """``command`` on ``path``, one operand whatever is in it; prints ``<name>-<status>`` if it fails."""
    return f"{command} {shlex.quote(str(path))} || echo {name}-$?"
