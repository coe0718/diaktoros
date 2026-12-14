"""Whether a PR changes nothing outside its test paths (#3073), for ``change_proof``.

When it doesn't, the merge base with the head's test paths applied is the head itself, so no
changed test can fail there, and "base ok" is no sign of a missing test.
"""
from __future__ import annotations

import filecmp
import os
from pathlib import Path

from . import ci_fix


def _same(a: Path, b: Path) -> bool:
    """Same to Git: a symlink's target, or a file's bytes and executable bit (review on #3077)."""
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    return (a.stat().st_mode & 0o100) == (b.stat().st_mode & 0o100) and filecmp.cmp(a, b, False)


def test_only(base: Path, head: Path, omitted=()) -> bool:
    """Whether every file the head adds, changes or deletes is under a test path (#3073): the
    base with the head's tests applied is then the head, so no base failure is attainable.
    ``omitted``: paths either export left out (symlinks, submodules, ``.gitmodules``). One off
    the test paths may have changed unseen, so the answer is then no (review on #3077)."""
    if any(not ci_fix.TEST_PATH.search(str(rel)) for rel in omitted):
        return False
    def files(root: Path) -> set[str]:
        return {p.relative_to(root).as_posix() for p in root.rglob("*")
                if ".git" not in p.relative_to(root).parts and (p.is_file() or p.is_symlink())}
    old, new = files(base), files(head)
    return all(ci_fix.TEST_PATH.search(rel) or (rel in old & new and _same(base / rel, head / rel))
               for rel in old | new)
