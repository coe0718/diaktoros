"""A PR file listing for tests whose GitHub fake predates the `Interactions:` check (#538).

The broker reads the PR's file list (``gh.pr_files_read``, through ``gh.fetch``) on a review
whose body has no `Interactions:` line, to tell whether the diff touches the broker, gate or
check paths. A fixture that fakes only ``gh.api`` lets that read reach the network guard.
``listed(case)`` answers every PR's file listing (one file outside those paths, unless told
otherwise) and hands every other ``gh.fetch`` call on unchanged, so a later patch of
``gh.fetch`` in the same test still wins. ``tests/test_interactions.py`` covers the check itself.
"""
import re
from unittest import mock

from diaktoros import gh

NEUTRAL = [{"filename": "src/lib.rs"}]
_LISTING = re.compile(r"^/repos/[^/]+/[^/]+/pulls/\d+/files\?per_page=100(&page=(\d+))?$")


def listed(case, files=None) -> None:
    """Answer each PR file listing with ``files`` for the rest of ``case``."""
    files = NEUTRAL if files is None else files
    real = gh.fetch

    def fetch(loop, path, *args, **kwargs):
        match = _LISTING.match(path)
        if match:
            page = int(match.group(2) or 1)
            return files[(page - 1) * 100:page * 100], ""
        return real(loop, path, *args, **kwargs)
    patch = mock.patch.object(gh, "fetch", side_effect=fetch)
    patch.start()
    case.addCleanup(patch.stop)
