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


def test_only(base: Path, head: Path) -> bool:
    """Whether every exported file the head adds, changes or deletes is under a test path
    (#3073): the base with the head's tests applied is then the head, so no base failure is
    attainable. The exports leave out symlinks, submodules and ``.gitmodules``: ``note`` says
    whether any off the test paths were left out, whose change only the diff shows."""
    def files(root: Path) -> set[str]:
        return {p.relative_to(root).as_posix() for p in root.rglob("*")
                if ".git" not in p.relative_to(root).parts and (p.is_file() or p.is_symlink())}
    old, new = files(base), files(head)
    return all(ci_fix.TEST_PATH.search(rel) or (rel in old & new and _same(base / rel, head / rel))
               for rel in old | new)


MISSING_TEST = (" A changed test that passes on the base is a missing test, unless the change has no "
                "behaviour to test (say which). A failure on the base is read as failing whatever "
                "its cause, so a test that fails there only for want of a file the PR adds outside "
                "its test paths reads as proven: the diff shows which.")
_MUTATION = ("Judge by mutation instead (a test fails with the behaviour it covers reverted inside "
             "the tests meets #427).")


def note(unseen: int | None) -> str:
    """The reviewer's words for a test-only proof. ``unseen``: how many paths off the test paths
    an export left out; whether the PR changes any, the diff shows, and the note says so (an
    unchanged ``.gitmodules`` is left out of both exports alike; review on #3077)."""
    if not unseen:
        return (" TEST-ONLY PR (#3073): every file it changes is under a test path, so the base "
                "with its tests applied is this head and no base failure is attainable: \"base ok"
                f"\" here is not a missing test. {_MUTATION}")
    return (f" TEST-ONLY AS EXPORTED (#3073): every exported file it changes is under a test path, "
            f"but {unseen} symlink, submodule or .gitmodules path(s) off the test paths were not "
            "exported. If the diff changes none of them, no base failure is attainable and \"base "
            f"ok\" is not a missing test. {_MUTATION} If it changes one, that change is the "
            "PR's behaviour:" + MISSING_TEST)

