"""``--if-config SHA256``: change a loop only if it is still the one that was looked at (#2966).

A person at the wizard is shown a loop, asked about it, and may take as long as they like to
answer. The verb that then changes the loop reads it afresh, so its own checks say nothing of
what happened in between: a ``set``, or an uninstall and another install under the same id
(review of #3111, F1). With this flag the verb refuses unless the loop's config file is, byte
for byte, the one whose SHA-256 it was given. Each verb compares under the lock its own write
takes, so nothing can change between the comparison and the write.

It binds the config file and nothing else. A loop uninstalled and installed again with the
very same file is the same loop to it.
"""
from __future__ import annotations

import hashlib

from .. import config

FLAG = "--if-config"


def add(parser) -> None:  # noqa: ANN001
    parser.add_argument(FLAG, dest="if_config", default="", metavar="SHA256",
                        help="change the loop only if its config file is exactly the one with "
                             "this SHA-256, else refuse. `hermes dk start` passes this")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(loop_id: str) -> bytes:
    """The loop's config file as it is now; ``b""`` when it is not there or cannot be read."""
    try:
        return (config.config_dir() / f"{loop_id}.json").read_bytes()
    except OSError:
        return b""


def changed(args, data: bytes) -> str:
    """Why ``data``, the config file as the verb just read it, is not what ``--if-config``
    named, or "" (also when the flag was not given)."""
    wanted = getattr(args, "if_config", "") or ""
    if not wanted or digest(data) == wanted.strip().lower():
        return ""
    return ("the loop is not as it was when this change was confirmed: its config file has "
            f"changed since ({FLAG}). Look at it again (`hermes dk status`) before changing it")
