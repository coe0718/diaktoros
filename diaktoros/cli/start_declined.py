"""A no to one of the finish step's parts, remembered (#3378).

``hermes dk start`` offers a loop the parts it lacks each time it is run. A person who said no
to an adjudicator, to labels on issues or to webhooks meant it for more than that run, so the no is kept
and that part is not offered for that loop again.

What is kept is the loop's ID, its repository and the part's name, and nothing else. It is a
file of Diaktoros's own, in its state under the Hermes home beside the wizard's kept answers.
It is not in the loop's config (a no changes no loop) and it is not one of Hermes's files.

It is a convenience and no authority: a file that is not exactly what this module writes is
read as empty, so the question is asked. Failing to keep a no is not an error either. Giving a
part's flag is asking for it, so the part is offered and its no is dropped (``asked``).
``uninstall`` drops a loop's noes with its config (``gone``).
"""
from __future__ import annotations

import json
import os
import pathlib
import stat

from .. import config, util

PARTS = ("adjudicator", "triage", "webhooks")
BYTES = 64 * 1024
MOST = 200                        # noes kept; the oldest go first


def path() -> pathlib.Path:
    return config.home() / "state" / "diaktoros-start-declined.json"


def _entry(loop: dict, part: str) -> list:
    return [str(loop["id"]), str(loop["repo"]).lower(), part]


def _read() -> list:
    """The noes kept: each ``[loop ID, repository, part]``. ``[]`` unless the file is a small
    regular file of this user's, never followed, holding exactly what ``_write`` writes."""
    try:
        fd = os.open(path(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > BYTES:
            return []
        found = json.loads(os.read(fd, BYTES + 1))
    except (OSError, ValueError, RecursionError):
        return []
    finally:
        os.close(fd)
    if not isinstance(found, dict) or set(found) != {"version", "declined"} or found["version"] != 1:
        return []
    noes = found["declined"]
    good = (isinstance(noes, list) and len(noes) <= MOST and all(
        isinstance(no, list) and len(no) == 3 and all(isinstance(part, str) for part in no)
        and no[2] in PARTS for no in noes))
    return noes if good else []


def _write(noes: list) -> None:
    try:
        path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        util.atomic_write(path(), json.dumps({"version": 1, "declined": noes[-MOST:]}) + "\n")
    except OSError:
        pass


def has(loop: dict, part: str) -> bool:
    """Whether a no to ``part`` is kept for this loop."""
    return _entry(loop, part) in _read()


def said_no(loop: dict, part: str) -> None:
    entry = _entry(loop, part)
    _write([no for no in _read() if no != entry] + [entry])


def asked(loop: dict, part: str) -> None:
    """Drop a kept no: the part was asked for by its flag, or is now in place."""
    noes, entry = _read(), _entry(loop, part)
    if entry in noes:
        _write([no for no in noes if no != entry])


def gone(loop_id: str) -> None:
    """The loop was uninstalled: drop every no kept for it, so nothing of it is left behind
    and a loop installed later under the same ID is asked afresh. Never raises."""
    noes = _read()
    kept = [no for no in noes if no[0] != loop_id]
    if len(kept) != len(noes):
        _write(kept)
