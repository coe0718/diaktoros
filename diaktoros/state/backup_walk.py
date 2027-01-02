"""How a backup looks at the files it is about to archive: nothing it cannot see is taken for
absent, and every name it takes is stored with its bytes.

``Path.rglob`` and ``Path.is_file`` answer "nothing there" for a directory that cannot be listed
and a file that cannot be examined, so a state subtree without permission was left out of the
archive without a word, and the archive verified (#3538). Here the same questions raise
``error`` (the caller's ``BackupError``), and only an entry that is really gone is passed over.
"""
from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import stat
import tarfile

from .. import config, hostdirs

# The host's own files and directories (keys of ``config.HOST_FILES``) an archive holds, beside
# the loop files, each loop's state directory and the ledger. The host notice destination and its
# state were left out, so a restore came back with "not set" (#3540).
HOST_FILES = ("runtime", "pacing", "host_notice")
HOST_DIRS = ("gate_failures", "host_notice_state")


def host_files(error) -> list[pathlib.Path]:
    """The regular host files from ``HOST_FILES`` to archive. A symlinked host file raises
    ``error``, naming the link and its target."""
    found: list[pathlib.Path] = []
    for key in HOST_FILES:
        path = config.host_path(key)
        mode = kind(path, error) or 0
        if stat.S_ISLNK(mode):
            target = os.readlink(path)
            raise error(
                f"cannot back up symlinked host file {path} (-> {target}); "
                "put the file itself there and back up again"
            )
        if stat.S_ISREG(mode):
            found.append(path)
    return found


def plain_paths(manifest: dict) -> bool:
    """Whether each file ``manifest`` lists has a member and an absolute path with no ``..`` in it,
    and each of them, of its state directories and of its token paths is a name that a file can
    have: a restore asks about all three (#4133)."""
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) \
                or not isinstance(entry.get("member"), str) \
                or not pathlib.PurePath(entry["path"]).is_absolute() \
                or ".." in pathlib.PurePath(entry["path"]).parts or not nameable(entry["path"]):
            return False
    folders, tokens = manifest.get("state_dirs") or [], manifest.get("tokens") or {}
    if not isinstance(folders, list) or not isinstance(tokens, dict) \
            or not all(isinstance(held, dict) for held in tokens.values()):
        return False
    return all(isinstance(path, str) and nameable(path)
               for path in [*folders, *(path for held in tokens.values() for path in held.values())])


def nameable(path: str) -> bool:
    """Whether a file can have this name at all (#4106): every look at one with a NUL, or with a
    surrogate that stands for no byte, raises ``ValueError``. A name that is not UTF-8 is fine."""
    try:
        return b"\0" not in os.fsencode(path)
    except UnicodeEncodeError:
        return False


def kind(path: pathlib.Path, error, follow: bool = False) -> int | None:
    """``path``'s own mode (a symlink's, not its target's, unless ``follow``); None when it is
    not there. Anything else that keeps it from being examined raises ``error``.

    A symlink whose target is not there is not "not there": the link is, and what it stands for
    cannot be read. It is what a directory moved to another disk looks like while that disk is
    not mounted, and it raises (``_dead_link``), wherever on the path the link is."""
    try:
        return (path.stat() if follow else path.lstat()).st_mode
    except FileNotFoundError:
        _dead_link(path, error)
        return None
    except OSError as exc:
        raise error(f"cannot read {path}: {exc.strerror or exc}") from exc


def _dead_link(path: pathlib.Path, error) -> None:
    """Raise ``error`` when ``path`` is not there because a symlink on the way to it, or ``path``
    itself, points to nothing. Each name is looked at from the top down: the first that is
    really not there ends the search, and everything above it was there."""
    for step in [*reversed(path.parents), path]:
        try:
            if not stat.S_ISLNK(os.lstat(step).st_mode):
                continue
        except FileNotFoundError:
            return
        except OSError as exc:
            raise error(f"cannot read {step}: {exc.strerror or exc}") from exc
        try:
            os.stat(step)
        except FileNotFoundError:
            try:
                target = os.readlink(step)
            except OSError:
                target = "a place that cannot be read"
            raise error(f"cannot read {path}: {'it' if step == path else step} is a symlink to "
                        f"{target}, which is not there (is its disk mounted?)") from None
        except OSError as exc:
            raise error(f"cannot read {step}: {exc.strerror or exc}") from exc


def size(path: pathlib.Path, error) -> int | None:
    """The size of the file at ``path``; None when it is not there. Anything else that keeps it
    from being examined raises ``error``: "could not look" is not "empty" (#3963)."""
    try:
        return path.stat().st_size
    except FileNotFoundError:
        _dead_link(path, error)
        return None
    except OSError as exc:
        raise error(f"cannot read {path}: {exc.strerror or exc}") from exc


def named(folder: pathlib.Path, suffix: str, error) -> list[pathlib.Path]:
    """The entries of ``folder`` whose name ends with ``suffix``, sorted; none when ``folder`` is
    not there. A symlink to a directory is followed, as it always was; one to nothing, or a
    ``folder`` that is no directory, raises ``error`` (``kind``).
    ``Path.glob`` answers "nothing" for a directory that may not be listed: with the loop files'
    directory that was a backup with no loops in it, which verified and pruned (#3538)."""
    try:
        with os.scandir(folder) as listing:
            return sorted(folder / entry.name for entry in listing if entry.name.endswith(suffix))
    except FileNotFoundError:
        kind(folder, error, follow=True)        # a link to nothing is there, and raises
        return []
    except OSError as exc:
        raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_ROOT = os.O_RDONLY | os.O_DIRECTORY                 # a walked root: its own name may be a symlink
# Every directory ``entries`` has walked, as it was spelled, with what it was then (device and
# inode). A file under one is opened by ``add`` through it, a component at a time, and only when
# the root is still that directory: what was listed below a root is read below that root.
_roots: dict[pathlib.Path, tuple[int, int]] = {}


class Pruned(set):
    """``caches``' answer: the cache directories, and in ``roots`` the state directories asked
    about; in ``secrets`` the loops' token and key files. Each as device and inode."""
    roots: frozenset = frozenset()
    secrets: frozenset = frozenset()


def _secrets(held: dict, error) -> frozenset:
    """What the credential files in ``held`` (each loop's ``backup.token_paths``) are, each as its
    device and inode, so a walk knows one under any name (#4136). A path that no file can have
    raises ``error``: an archive that lists it is one no restore takes (``plain_paths``)."""
    found = set()
    for loop, login, path in ((loop, *token) for loop, tokens in held.items() for token in tokens.items()):
        if not nameable(path):
            raise error(f"loop {loop}: no file can have the token path it gives {login}, "
                        f"{ascii(path)}; correct it in the loop file")
        path = os.path.expanduser(path)
        with contextlib.suppress(OSError):          # not there: nothing to leave out
            if os.path.isabs(path):                 # else Hermes keeps it, not a file
                found.add(_same(path))
    return frozenset(found)


def caches(state_dirs, error, wanted=(), secrets=None) -> Pruned:
    """What the cache directories of these loop state directories are, each as its device and
    inode: ``hostdirs.CACHE_DIRS`` directly in one. By what it is, not by how it is spelled or
    where a walk meets it: one loop's state directory inside another's, or two loops sharing one,
    still name each cache once, and no walk takes what another left out (#4019). A regular file
    of such a name is not a cache.

    Nor, for this call, is one with a ``wanted`` path below it (told by real path, whichever
    name reaches it): the undo backup of a restore takes the files that restore overwrites, and
    a restore writes whatever its archive holds, in a cache directory or not. ``secrets``: each
    loop's credential files (``_secrets``), which no walk takes either."""
    found, above, roots = Pruned(), set(), set()
    for folder in {os.path.dirname(want) for want in wanted}:
        folder = os.path.realpath(folder)
        while folder not in above:
            above.add(folder)
            folder = os.path.dirname(folder)
    for root in state_dirs:
        try:
            roots.add(_same(root))
        except OSError:                 # not there, or not to be examined: its walk says which
            pass
        for name in sorted(hostdirs.CACHE_DIRS):
            path = pathlib.Path(root) / name
            try:
                seen = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                # No such cache, no state directory, or a file where it should be (#4023): the
                # walk of that directory says which, and stops on a dead link.
                continue
            except OSError as exc:
                raise error(f"cannot read {path}: {exc.strerror or exc}") from exc
            if not stat.S_ISREG(seen.st_mode):
                if os.path.realpath(path) not in above:
                    found.add((seen.st_dev, seen.st_ino))
    found.roots, found.secrets = frozenset(roots), _secrets(secrets or {}, error)
    return found


def entries(root: pathlib.Path, error, prune=(), pruned=None) -> list[pathlib.Path]:
    """Every regular file under directory ``root``, sorted. A directory that cannot be listed,
    or an entry that cannot be examined, raises ``error``; one gone by its turn was cleaned up,
    and is passed over. A symlink is neither entered nor taken: it is added to ``pruned`` as
    the pair ``[path, target]`` (no path is taken for one, #4034), so the archive says so
    (#4015), unless it leads to a loop's state directory (``prune.roots``), which that loop's
    own walk takes.

    What a caller gets was a regular file when the walk held its directory open. Nothing here is
    for asking again by name: a name is resolved through directories that may have changed, and
    "not there" by name once dropped a file the walk had found.

    The walk holds each directory open and examines, lists and enters its entries through that
    handle, never following a symlink: a directory replaced by a symlink after it was examined is
    an error, not a way into another tree. Each entry is told from a directory by its own
    ``lstat``; ``os.walk`` asks ``DirEntry.is_dir()`` and takes an error there for "a file".

    ``root`` itself is opened by name, and a symlink to a directory is followed: a state
    directory moved to another disk and linked back is backed up under its usual path (#3961).

    An entry that is one of ``prune`` (device and inode: the loops' caches, ``caches``, #3612)
    is passed over wherever the walk meets it: a directory is not entered, and a symlink to one,
    which is never followed, is not taken either. Each is added to ``pruned`` when given, once,
    with a trailing ``/``, so the archive says what it did not take. A directory that merely has
    such a name, anywhere, is like any other."""
    found: list[pathlib.Path] = []
    named = {tuple(link) for link in pruned or () if isinstance(link, list)}    # to look up (#4050)

    def enter(name, folder: pathlib.Path, parent: int | None) -> None:
        try:
            handle = os.open(name, _DIR if parent is not None else _ROOT, dir_fd=parent)
        except FileNotFoundError:
            if parent is None:          # the root: a caller examined it a moment ago (#4014)
                _dead_link(root, error)
                raise error(f"cannot read {root}: it was there a moment ago and is gone") from None
            return
        except OSError as exc:
            raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc
        try:
            if parent is None:
                _roots[root] = _same(handle)
            try:
                with os.scandir(handle) as listing:
                    names = sorted(entry.name for entry in listing)
            except OSError as exc:
                raise error(f"cannot read {folder}: {exc.strerror or exc}") from exc
            for name in names:
                try:
                    seen = os.lstat(name, dir_fd=handle)
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    raise error(f"cannot read {folder / name}: {exc.strerror or exc}") from exc
                mode = seen.st_mode
                if (seen.st_dev, seen.st_ino) in getattr(prune, "secrets", ()):
                    if pruned is not None and str(folder / name) not in pruned:
                        pruned.append(str(folder / name))
                elif (seen.st_dev, seen.st_ino) in prune:
                    if pruned is not None and f"{folder / name}/" not in pruned:
                        pruned.append(f"{folder / name}/")
                elif stat.S_ISDIR(mode):
                    enter(name, folder / name, handle)
                elif stat.S_ISREG(mode):
                    found.append(folder / name)
                elif stat.S_ISLNK(mode) and pruned is not None:
                    try:
                        if _same(name, handle) in getattr(prune, "roots", ()):
                            continue
                    except OSError:     # dead, or not to be followed: named all the same
                        pass
                    try:
                        link = [str(folder / name), os.readlink(name, dir_fd=handle)]
                    except OSError:
                        continue        # gone since
                    if tuple(link) not in named:
                        named.add(tuple(link))
                        pruned.append(link)
        finally:
            os.close(handle)
    enter(root, root, None)
    return sorted(found)


def _same(what, folder: int | None = None) -> tuple[int, int]:
    """Device and inode of ``what``: an open descriptor, or a name (in ``folder`` when given),
    a symlink followed."""
    seen = os.stat(what, dir_fd=folder)
    return seen.st_dev, seen.st_ino


def _open(source: pathlib.Path) -> int:
    """A read-only descriptor on file ``source``, no symlink followed below the walked root it
    is under (``_roots``; the deepest one), nor at the file itself. The root must still be the
    directory that was walked: with one walked root inside another, a symlink put between the two
    after the walk leads the inner root's name elsewhere (#3962)."""
    under = [root for root in _roots if root in source.parents]
    if not under:
        return os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    root = max(under, key=lambda found: len(found.parts))
    *folders, name = source.relative_to(root).parts
    try:
        handle = os.open(root, _ROOT)
    except FileNotFoundError as exc:    # the walked root, not a file cleaned up below it (#4014)
        raise OSError(errno.ESTALE, "is gone since it was listed", str(root)) from exc
    try:
        if _same(handle) != _roots[root]:
            raise OSError(errno.ESTALE, "is not the directory that was listed", str(root))
        for folder in folders:
            deeper = os.open(folder, _DIR, dir_fd=handle)
            os.close(handle)
            handle = deeper
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=handle)
    finally:
        os.close(handle)


def add(tar: tarfile.TarFile, source, member: str) -> None:
    """Add regular file ``source`` to ``tar`` as ``member``, with its bytes.

    The file is opened once (``_open``), and the member's size and bytes are that open file's: a
    name or a directory above it replaced between the listing and the read is never followed to
    another file (a symlink there is an ``OSError``). ``tarfile`` stores a second name of a file
    it has already taken as a link to the first; verify and restore take regular members only,
    so each name is stored whole (#3539)."""
    with os.fdopen(_open(pathlib.Path(source)), "rb") as handle:
        info = tar.gettarinfo(arcname=member, fileobj=handle)
        if info.islnk():
            info.type, info.linkname = tarfile.REGTYPE, ""
            info.size = os.fstat(handle.fileno()).st_size
        if not info.isreg():
            raise OSError(errno.EINVAL, "not a regular file", str(source))
        tar.addfile(info, handle)
