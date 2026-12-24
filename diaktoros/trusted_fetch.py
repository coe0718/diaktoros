"""Bounded, credential-owning GitHub PR export into an unpublished checkout.

The caller must mount only the returned directory into a separately contained run.
A same-UID process is not isolated by this module.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import ctypes
import urllib.error
import urllib.parse
import urllib.request

from . import broker, gh, gh_calls, token_refused

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_MAX_FILES = 10_000
_MAX_BYTES = 100 * 1024 * 1024
_MAX_TREE_RESPONSE = 16 * 1024 * 1024
_MAX_METADATA_RESPONSE = 256 * 1024
_MAX_PATH_BYTES = 4096
_CHUNK = 64 * 1024

# The tarball endpoint 302-redirects to codeload.github.com, whose URL already carries a
# short-lived token, so the reader's PAT must NOT travel there. The redirect target must be
# exactly this origin; a test points it at loopback to run the real urllib path.
_TARBALL_REDIRECT = ("https", "codeload.github.com")


class FetchDenied(Exception):
    """The requested head cannot safely be staged."""


class TokenRefused(FetchDenied):
    """GitHub refused the token of the login that asked (HTTP 401), unlike an outage (#3371)."""


def _failed(login: str, status: int | None) -> FetchDenied:
    """What a failed read is raised as: a refused token by its login, anything else as before."""
    if status == 401:
        return TokenRefused(token_refused.words([login]))
    return FetchDenied("GitHub response unavailable")


def _publish_exclusive(private: pathlib.Path, root: pathlib.Path) -> None:
    """Atomically publish a staged directory without replacing an existing one."""
    libc = ctypes.CDLL(None, use_errno=True)
    darwin = sys.platform == 'darwin'
    rename = getattr(libc, 'renamex_np' if darwin else 'renameat2', None)
    if rename is None:
        raise FetchDenied("exclusive sandbox publish unavailable")
    rename.argtypes = ((ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint) if darwin else
                       (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint))
    rename.restype = ctypes.c_int
    # RENAME_EXCL and RENAME_NOREPLACE both atomically refuse an existing target.
    args = ((os.fsencode(private), os.fsencode(root), 4) if darwin else
            (-100, os.fsencode(private), -100, os.fsencode(root), 1))
    if rename(*args) != 0:
        raise FetchDenied(f"sandbox publish failed (errno={ctypes.get_errno()})")


def _count(login: str, path: str, status: int | None, headers=None) -> None:
    """Count one of this module's GitHub calls in ``gh_calls``, as ``gh._request`` counts its own
    (#1787): ``status`` is GitHub's answer, None when there was none (``error``)."""
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    gh_calls.record(login, "GET", path,
                    gh_calls.outcome(path, status, status == 304, headers), headers)


def _token(loop: dict, login: str, path: str) -> str:
    """The credential for ``login``; a call with none is counted ``unsent``, as in ``gh``."""
    try:
        return gh.token(loop, login)
    except gh.GitHubError:
        gh_calls.record(login, "GET", path, "unsent")
        raise


def _request(loop: dict, path: str, login: str, limit: int, accept: str) -> bytes:
    """Read at most limit+1 bytes, including for chunked and dishonest responses."""
    from .config.host_guards import guard_network
    guard_network(f"{gh.API}{path}")    # under the test guard: loopback fakes only
    credential, sent, answered = "", False, False
    try:
        credential = _token(loop, login, path)
        sent = True
        req = urllib.request.Request(
            f"{gh.API}{path}", headers={"Accept": accept,
                "Authorization": f"Bearer {credential}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "diaktoros"})
        with urllib.request.urlopen(req, timeout=30) as response:
            answered = True     # counted on the answer: a body that fails to read was spent
            _count(login, path, response.status, response.headers)
            token_refused.answered(login, response.status)
            if response.status != 200:
                raise FetchDenied("GitHub response unavailable")
            if int(response.headers.get("Content-Length", "0")) > limit:
                raise FetchDenied("GitHub response exceeds bounds")
            chunks, remaining = [], limit + 1
            while remaining:
                chunk = response.read(min(_CHUNK, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            if remaining == 0:
                raise FetchDenied("GitHub response exceeds bounds")
            return b"".join(chunks)
    except (OSError, ValueError, urllib.error.URLError, gh.GitHubError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()   # it holds the response open, and __cause__ would keep it alive
            _count(login, path, exc.code, exc.headers)    # safe after close(): over .hdrs
            gh.refusal(loop, login, credential, exc.code)      # a dead App token (#1780)
        elif sent and not answered:                     # sent, but no HTTP answer
            _count(login, path, None)
        raise _failed(login, getattr(exc, "code", None)) from exc


def _json(loop: dict, path: str, login: str, limit: int = _MAX_METADATA_RESPONSE):
    try:
        return json.loads(_request(loop, path, login, limit, "application/vnd.github+json"))
    except (ValueError, UnicodeError) as exc:
        raise FetchDenied("invalid GitHub response") from exc


def _identity(loop: dict, repo: str, number: int, head: str, ref: str, role: str) -> str:
    if not isinstance(repo, str) or not _REPO.fullmatch(repo) or repo != loop.get("repo"):
        raise FetchDenied("repository mismatch")
    if type(number) is not int or number <= 0 or not isinstance(head, str) or not _SHA.fullmatch(head):
        raise FetchDenied("invalid PR identity")
    # The adjudicator reads the same exact-head export; its mount is read-only (contained.py).
    if (role not in ("reviewer", "fixer", "adjudicator", "issue_fixer") or not isinstance(ref, str)
            or not ref or ref.startswith("-")):
        raise FetchDenied("invalid role or ref")
    reader = loop.get("read_token")
    if role in ("fixer", "issue_fixer") and not broker.has_fixer(loop):
        raise FetchDenied(broker.NO_FIXER)
    # The broker's one four-identity rule (#1498) over the identities this loop has
    # (``broker.loop_identities``), each principal read through this module's bounded
    # transport, so an oversized or failed read is still this module's FetchDenied.
    began = time.time()
    try:
        broker._verify_identities(
            loop, *broker.loop_identities(loop, the="the "), denied=FetchDenied,
            fetch=lambda login: (lambda path: _json(loop, path, login)))
    except FetchDenied as exc:
        # The rule stops at the first identity it cannot verify. One GitHub refused (a PAT, or
        # an App's key as it is minted with or read) is that refusal, not a broken rule (#3371).
        if names := token_refused.since(began):
            raise TokenRefused(token_refused.words(names)) from exc
        raise
    assert isinstance(reader, str)
    return reader


def _live_head(loop: dict, repo: str, number: int, head: str, ref: str, reader: str) -> None:
    pr = _json(loop, f"/repos/{repo}/pulls/{number}", reader)
    if not isinstance(pr, dict) or pr.get("number") != number or pr.get("state") != "open":
        raise FetchDenied("PR unavailable or closed")
    base, current = pr.get("base"), pr.get("head")
    if not isinstance(base, dict) or not isinstance(current, dict):
        raise FetchDenied("invalid PR repository or ref")
    base_repo, current_repo = base.get("repo"), current.get("repo")
    if not isinstance(base_repo, dict) or not isinstance(current_repo, dict):
        raise FetchDenied("invalid PR repository or ref")
    from . import review_grant      # #2607: a granted fork PR's head is in its fork
    if (base_repo.get("full_name") != repo or base.get("ref") != loop.get("base")
            or current.get("ref") != ref or (current_repo.get("full_name") != repo
                                             and not review_grant.fork_granted(loop, pr))):
        raise FetchDenied("PR repository, base or ref changed")
    if current.get("sha") != head:
        raise FetchDenied("stale PR head")


def _entries(tree: dict, skipped: list | None = None) -> list[tuple[str, str, int, bool]]:
    if not isinstance(tree, dict) or tree.get("truncated") is not False or not isinstance(tree.get("tree"), list):
        raise FetchDenied("truncated or invalid tree")
    entries, total, seen, files, parents = [], 0, set(), set(), set()
    for item in tree["tree"]:
        if not isinstance(item, dict):
            raise FetchDenied("unsafe tree entry")
        name, mode, kind, oid, length = (item.get(key) for key in ("path", "mode", "type", "sha", "size"))
        if not isinstance(name, str):
            raise FetchDenied("unsafe tree entry")
        parts = name.split("/")
        try:
            path_length = len(name.encode("utf-8"))
        except UnicodeError as exc:
            raise FetchDenied("unsafe tree entry") from exc
        if (path_length > _MAX_PATH_BYTES
                or any(not p or p in (".", "..") or p.casefold() == ".git"
                       or "\\" in p or any(ord(c) < 32 or ord(c) == 127 for c in p) for p in parts)
                or name in seen or (name in parents and kind != "tree")
                or any("/".join(parts[:index]) in files
                                          for index in range(1, len(parts)))):
            raise FetchDenied("unsafe tree entry")
        gitmodules = parts[-1].casefold() == ".gitmodules"
        if (gitmodules and kind == "tree") or any(p.casefold() == ".gitmodules" for p in parts[:-1]):
            raise FetchDenied("unsafe tree entry")
        seen.add(name)
        if len(seen) > _MAX_FILES:
            raise FetchDenied("tree exceeds export bounds")
        if gitmodules or (kind, mode) in (("blob", "120000"), ("commit", "160000")):
            # Symlinks, submodules and .gitmodules are not exported; the turn goes on without them.
            if skipped is not None:
                skipped.append(name)
            continue
        parents.update("/".join(parts[:index]) for index in range(1, len(parts)))
        if kind == "tree" and mode == "040000":
            continue
        if (kind != "blob" or mode not in ("100644", "100755")
                or not isinstance(oid, str) or not _SHA.fullmatch(oid)
                or type(length) is not int or length < 0):
            raise FetchDenied("unsafe tree entry")
        total += length
        files.add(name)
        entries.append((name, oid, length, mode == "100755"))
        if total > _MAX_BYTES:
            raise FetchDenied("tree exceeds export bounds")
    return entries


def _fetch_tarball(loop: dict, repo: str, reader: str, head: str, limit: int) -> bytes:
    """One GitHub call for the whole head: the commit's tarball, bounded by ``limit``.

    This replaces the old one-GET-per-blob export (≈1,660 calls for a mid-sized repository, against the read
    token's 5,000/h budget). The credential stays host-side on the first request; GitHub's
    tarball endpoint answers 302 to codeload.github.com, and urllib delivers a declined
    redirect as an ``HTTPError`` (never as a 302 response). We take exactly one hop, only
    to ``_TARBALL_REDIRECT``, and drop ``Authorization`` on it (codeload authenticates by the
    token in its URL). Nothing credentialed reaches the export.
    """
    from .config.host_guards import guard_network
    guard_network(f"{gh.API}/repos/{repo}/tarball/{head}")

    # First request: to the API with Authorization; do NOT follow redirects automatically.
    # A declined redirect is raised by urllib as HTTPError, caught below.
    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirectHandler)
    path = f"/repos/{repo}/tarball/{head}"
    credential, sent, answered = "", False, False
    try:
        credential = _token(loop, reader, path)
        sent = True
        req = urllib.request.Request(
            f"{gh.API}/repos/{repo}/tarball/{head}",
            headers={"Accept": "application/vnd.github+json",
                     "Authorization": f"Bearer {credential}",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "User-Agent": "diaktoros"})
        with opener.open(req, timeout=30) as response:
            answered = True
            _count(reader, path, response.status, response.headers)
            if response.status != 200:
                raise FetchDenied("GitHub response unavailable")
            return _read_bounded(response, limit)
    except urllib.error.HTTPError as exc:
        # urllib raises here for a declined redirect; the error IS the open response.
        # GitHub answered (its redirect too): the API call counts whatever codeload does next.
        _count(reader, path, exc.code, exc.headers)
        if exc.code not in (301, 302, 303, 307, 308):
            exc.close()
            gh.refusal(loop, reader, credential, exc.code)     # a dead App token (#1780)
            raise _failed(reader, exc.code) from exc
        location = exc.headers.get("Location")   # safe after close(): a property over .hdrs
        exc.close()
        if not location:
            raise FetchDenied("GitHub response unavailable") from exc
        return _fetch_tarball_hop(location, limit)
    except (OSError, ValueError, urllib.error.URLError, gh.GitHubError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        if sent and not answered:                       # sent, but no HTTP answer
            _count(reader, path, None)
        raise FetchDenied("GitHub response unavailable") from exc


def _fetch_tarball_hop(location: str, limit: int) -> bytes:
    """Take the one allowed redirect hop: validate the target, then fetch it with no credential."""
    from .config.host_guards import guard_network
    parsed = urllib.parse.urlparse(location)
    allowed_scheme, allowed_host = _TARBALL_REDIRECT
    if parsed.scheme != allowed_scheme or (parsed.hostname or "").lower() != allowed_host:
        raise FetchDenied(f"tarball redirect to non-codeload host: {location}")
    guard_network(location)   # the second URL is judged too, not only the first

    # A second redirect is refused: this handler never follows one, so the hop lands or fails.
    class _NoRedirectHandler2(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirectHandler2)
    # No Authorization: codeload authenticates by the token already in the URL.
    req = urllib.request.Request(
        location,
        headers={"Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28",
                 "User-Agent": "diaktoros"})
    try:
        with opener.open(req, timeout=30) as response:
            if response.status != 200:
                raise FetchDenied("GitHub response unavailable")
            return _read_bounded(response, limit)
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            exc.close()
            raise FetchDenied("GitHub response unavailable") from exc
        # A redirect from the redirect target is a second hop: refused.
        exc.close()
        raise FetchDenied("GitHub response unavailable") from exc
    except (OSError, ValueError, urllib.error.URLError, gh.GitHubError) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        raise FetchDenied("GitHub response unavailable") from exc


def _read_bounded(response, limit: int) -> bytes:
    """Read at most limit+1 bytes from response."""
    if int(response.headers.get("Content-Length", "0")) > limit:
        raise FetchDenied("GitHub response exceeds bounds")
    chunks, remaining = [], limit + 1
    while remaining:
        chunk = response.read(min(_CHUNK, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    if remaining == 0:
        raise FetchDenied("GitHub response exceeds bounds")
    return b"".join(chunks)


# Every refusal for an archive that is not its tree says what can make it so: the reader of the
# message has a repository to look at, not this code.
_CAUSES = ("(.gitattributes can cause it: export-subst, ident, export-ignore, "
           "working-tree-encoding, or eol=crlf on a file that holds both line endings)")
_DIFFERS = "archive differs from the tree " + _CAUSES
_MAX_BLOB_READS = 64
_MAX_BLOB_READ = 4 * 1024 * 1024
_TOO_DIFFERENT = ("archive differs from the tree in more files, or larger ones, than are read "
                  "one by one " + _CAUSES)


def _is_blob(data: bytes, oid: str, length: int) -> bool:
    return len(data) == length and hashlib.sha1(
        b"blob " + str(length).encode() + b"\0" + data).hexdigest() == oid


def _blob_reader(loop: dict, repo: str, reader: str):
    """Read one blob by id from GitHub, for a file the archive does not hold as committed.

    ``git archive`` changes more than line endings: ``export-subst`` and ``ident`` expand
    keywords, ``working-tree-encoding`` re-encodes, ``export-ignore`` leaves the file out, and
    ``eol=crlf`` cannot be undone for a blob holding both line endings. None of those can be
    worked back from the archive, so the blob itself is read. It is named by its id, so the
    caller (``_asked``) checks what comes back like everything else: it hashes to the tree's
    id or is refused.

    Bounded, because each is a call on the reader's budget and the tarball exists to avoid
    one call per file: at most ``_MAX_BLOB_READS`` blobs of at most ``_MAX_BLOB_READ`` bytes.
    Past either, the refusal names the attributes that cause it."""
    reads = 0

    def read(oid: str, length: int) -> bytes:
        nonlocal reads
        reads += 1
        if reads > _MAX_BLOB_READS or length > _MAX_BLOB_READ:
            raise FetchDenied(_TOO_DIFFERENT)
        # base64 is 4 bytes for 3, with a newline every 60 characters, inside a small object.
        found = _json(loop, f"/repos/{repo}/git/blobs/{oid}", reader, 2 * length + 4096)
        if (not isinstance(found, dict) or found.get("sha") != oid
                or found.get("encoding") != "base64" or not isinstance(found.get("content"), str)):
            raise FetchDenied("invalid blob response")
        try:
            return base64.b64decode(found["content"])
        except ValueError as exc:
            raise FetchDenied("invalid blob response") from exc
    return read


def _asked(blob, oid: str, length: int) -> bytes:
    """``blob``'s answer for ``oid``, believed only if it is that blob."""
    data = blob(oid, length)
    if not isinstance(data, bytes) or not _is_blob(data, oid, length):
        raise FetchDenied("blob differs from its id")
    return data


def _write_blob(source, target: pathlib.Path, oid: str, length: int, room: int,
                blob=None) -> int:
    """Write one archive member to ``target`` as the blob the tree names; return the bytes read.

    The rule is one line: the file is left holding bytes whose git blob id
    (``sha1("blob <len>\\0" + content)``) is ``oid``, or the export is refused. Nothing is
    published until every entry has passed, so a refusal here leaves nothing behind.

    Usually the member *is* the blob. It is not when the repository's ``.gitattributes`` gives
    the path ``eol=crlf`` (#2873): GitHub's tarball is a ``git archive``, which writes such a
    file with CRLF where the blob has LF. So a member longer than its blob (and no more than
    twice as long, the most that conversion can add) is read back with CRLF turned into LF
    and checked again, against the same id. What reaches the directory is then the file as
    committed, which is what the tree and the diff describe.

    Any other difference cannot be undone from the member. With ``blob`` (``_blob_reader``'s
    answer, when the export has GitHub to ask) the blob is read by id in its place; without,
    the export is refused, naming the attributes that can cause it. The merged-tree export
    passes none and should need none: its archive is made with those attributes turned off
    (``plain_archive``, #2876), so this refusal is its backstop, not its normal path.

    ``room`` is what is left of the export's byte bound; the member is counted at its size in
    the archive, the larger of the two.
    """
    raw, size = hashlib.sha1(b"blob " + str(length).encode() + b"\0"), 0
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as output, source:
        while chunk := source.read(_CHUNK):
            size += len(chunk)
            if size > room:
                raise FetchDenied("tree exceeds export bounds")
            raw.update(chunk)
            output.write(chunk)
    if size == length and raw.hexdigest() == oid:
        return size
    # CRLF for LF adds at most one byte per byte of the blob, and always at least one.
    committed = None
    if length < size <= 2 * length:
        committed = target.read_bytes().replace(b"\r\n", b"\n")
    if committed is None or not _is_blob(committed, oid, length):
        if blob is None:
            raise FetchDenied(_DIFFERS)
        committed = _asked(blob, oid, length)
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW), "wb") as output:
        output.write(committed)
    return size


def _extract(archive: bytes, directory: pathlib.Path,
             entries: list[tuple[str, str, int, bool]], skipped=(), blob=None) -> None:
    """Write the tarball's regular files into ``directory`` — nothing else.

    GitHub prefixes every member with ``{owner}-{repo}-{sha}/``; that one component is
    stripped, and the remainder must be a path in the verified tree (no ``..``, no absolute
    path, no symlink/device/hardlink, no duplicate, nothing extra). Each file is written by
    ``_write_blob``: only bytes that hash to the tree's own object id reach the directory. A
    member that is not its tree's blob, or a tree file the archive leaves out, is read by id
    through ``blob`` when the caller has one and refuses the turn otherwise; an extra entry
    always refuses it.
    Executable bits come from the tree, not the archive's metadata. Bytes read from the
    archive are bounded by ``_MAX_BYTES``.
    """
    import io
    import tarfile
    expected = {name: (oid, length, executable)
                for name, oid, length, executable in entries}
    total = 0
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        seen: set[str] = set()
        for member in tar:
            name = member.name
            # Drop the {owner}-{repo}-{sha} prefix (one component), keep the rest verbatim.
            name = name.split("/", 1)[1] if "/" in name else name
            parts = name.split("/")
            if member.isdir():
                # GitHub tarballs list directories; parent dirs are also created implicitly
                # by the files under them, so skip the entry. A directory named like a tree
                # file still cannot shadow one: `seen` only gains real files below.
                if any(not p or p in (".", "..") or "\\" in p for p in parts):
                    raise FetchDenied("unsafe tree entry")
                continue
            if name in skipped and not member.isdev() and not member.isdir():
                continue  # listed as "not exported" by _entries
            if (member.isdev() or member.issym() or member.islnk()
                    or any(not p or p in (".", "..") or "\\" in p for p in parts)
                    or name not in expected):
                raise FetchDenied("unsafe tree entry")
            if name in seen:
                raise FetchDenied("unsafe tree entry")
            seen.add(name)
            source = tar.extractfile(member)
            if source is None:
                raise FetchDenied("unsafe tree entry")
            oid, length, executable = expected[name]
            target = directory.joinpath(*parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            total += _write_blob(source, target, oid, length, _MAX_BYTES - total, blob)
            target.chmod(0o755 if executable else 0o644)
    for name in sorted(set(expected) - seen):       # in the tree, not in the archive
        oid, length, executable = expected[name]
        total += length
        if blob is None or total > _MAX_BYTES:
            raise FetchDenied(_DIFFERS if blob is None else "tree exceeds export bounds")
        target = directory.joinpath(*name.split("/"))
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            output.write(_asked(blob, oid, length))
        target.chmod(0o755 if executable else 0o644)


def _base_head(loop: dict, repo: str, head: str, reader: str) -> None:
    """An issue fix's base commit (#214): ``head`` must still be on the loop's base branch.

    Asked base-first (``base...head``): when ``head`` is on the base, the merge base is ``head``
    itself, so GitHub's answer lists no files and no commits however far the base has moved
    on. Asked the other way round it listed every file and commit since ``head``, which outgrew
    the metadata bound once the base was 50 commits ahead, and every queued issue fix failed
    staging with "GitHub response exceeds bounds" (2026-10-27).
    """
    compare = _json(loop, f"/repos/{repo}/compare/{loop.get('base')}...{head}", reader)
    if not isinstance(compare, dict) or compare.get("status") not in ("identical", "behind"):
        raise FetchDenied("base commit is no longer on the base branch")


def _stage(loop: dict, *, repo: str, number: int, head: str, ref: str,
           role: str, sandbox_root: pathlib.Path,
           not_exported: list | None = None, commit: str | None = None,
           reader: str | None = None, live=None, logins: tuple | None = None) -> pathlib.Path:
    """``commit``: export that commit's tree in place of the head's (the PR's merge base, #1782),
    with every check on the PR head kept: a commit's tree is fixed by its SHA, so only the PR's
    being at ``head`` can go stale. ``reader``: ``_identity``'s answer when the caller has it.

    ``live`` and ``logins`` are ``try_stage``'s (#2857), which reads with one token and no loop:
    its own "is the PR still at this head" check, and the identities whose credential files the
    sandbox root must not overlap. Left out, both are the loop's, exactly as before."""
    reader = reader or _identity(loop, repo, number, head, ref, role)
    if live is not None:
        pass
    elif role == "issue_fixer":
        def live(*_args) -> None:
            _base_head(loop, repo, head, reader)
    else:
        live = _live_head
    root = pathlib.Path(sandbox_root).absolute()
    if logins is None:                    # the reader, then each seat the loop has (#2965)
        logins = (reader, *broker.loop_identities(loop)[0][1:])
    token_paths = [path.resolve() for login in logins
                   if (path := gh.credential_path(loop, login)) is not None]
    if (root.exists() or root.is_symlink() or root.parent.resolve() != root.parent
            or any(root == token or root in token.parents for token in token_paths)):
        raise FetchDenied("sandbox root exists, follows a symlink or overlaps credential")
    live(loop, repo, number, head, ref, reader)
    staged = commit or head
    found = _json(loop, f"/repos/{repo}/git/commits/{staged}", reader)
    if not isinstance(found, dict) or found.get("sha") != staged:
        raise FetchDenied("commit SHA mismatch")
    commit_tree = found.get("tree")
    if not isinstance(commit_tree, dict):
        raise FetchDenied("invalid commit tree")
    tree_sha = commit_tree.get("sha")
    if not isinstance(tree_sha, str) or not _SHA.fullmatch(tree_sha):
        raise FetchDenied("invalid commit tree")
    tree = _json(loop, f"/repos/{repo}/git/trees/{tree_sha}?recursive=1", reader, _MAX_TREE_RESPONSE)
    if not isinstance(tree, dict) or tree.get("sha") != tree_sha:
        raise FetchDenied("tree SHA mismatch")
    skipped: list[str] = []
    entries = _entries(tree, skipped)
    if not_exported is not None:
        not_exported.extend(skipped)
    live(loop, repo, number, head, ref, reader)
    # Sibling on the same filesystem: none of the partial export is visible at root.
    with tempfile.TemporaryDirectory(prefix=".review-trusted-", dir=root.parent) as temp:
        private = pathlib.Path(temp)
        private.chmod(0o700)
        # NOTE: this bounds the *compressed* download by the same _MAX_BYTES that the tree check applies to
        # *uncompressed* content. That is deliberate: the cap is the security bound on what we will pull, and
        # it errs toward refusing (a repo just under the cap with poorly-compressing files, plus tar's ~1 KiB
        # per-entry headers/padding, may be refused here although its tree fits). Do not "fix" this into an
        # uncompressed-only check: that would let an unbounded download through.
        archive = _fetch_tarball(loop, repo, reader, staged, _MAX_BYTES)
        directory = private / "repo"
        directory.mkdir(mode=0o700)
        _extract(archive, directory, entries, frozenset(skipped),
                 _blob_reader(loop, repo, reader))
        live(loop, repo, number, head, ref, reader)
        if root.exists() or root.is_symlink():
            raise FetchDenied("sandbox root appeared during staging")
        _publish_exclusive(private, root)
    return root / "repo"


def stage_merge_base(loop: dict, *, repo: str, number: int, head: str, ref: str,
                     role: str, sandbox_root: pathlib.Path,
                     not_exported: list | None = None) -> tuple[pathlib.Path, str]:
    """Stage the merge base of an exact PR head and the loop's base branch (#1782): the tree the
    PR's diff is against. Returns ``(checkout, merge_base_sha)``; refuses as ``stage`` does, and
    lists what it leaves out in ``not_exported`` as ``stage`` does."""
    reader = _identity(loop, repo, number, head, ref, role)
    compare = _json(loop, f"/repos/{repo}/compare/{loop.get('base')}...{head}?per_page=1", reader)
    base = ((compare.get("merge_base_commit") or {}).get("sha")
            if isinstance(compare, dict) else None)
    if not isinstance(base, str) or not _SHA.fullmatch(base):
        raise FetchDenied("merge base unreadable")
    return _stage(loop, repo=repo, number=number, head=head, ref=ref, role=role,
                  sandbox_root=sandbox_root, commit=base, reader=reader,
                  not_exported=not_exported), base


def stage(loop: dict, *, repo: str, number: int, head: str, ref: str,
          role: str, sandbox_root: pathlib.Path,
          not_exported: list | None = None, live=None) -> pathlib.Path:
    """Stage an exact same-repository PR head; return a credentialless checkout path.

    Symlinks, submodules and ``.gitmodules`` are skipped; their paths are appended to
    ``not_exported`` when given. ``live``: the check that the head is still the one to stage,
    in place of the role's (a restarted issue fix's, #2794).
    """
    return _stage(loop, repo=repo, number=number, head=head, ref=ref, role=role,
                  sandbox_root=sandbox_root, not_exported=not_exported, live=live)
