"""Fetch one registry file onto the host, for a dependency cache (#669, #3198).

The npm and Python prefetchers download what a pull request's lockfile names, so every byte
here is chosen by a stranger. One file is fetched only when all of this holds:

- **No credentials.** ``http.client`` is used directly: it reads no proxy variable and no netrc,
  and the request carries no ``Authorization``, cookie or token, only a generic user agent.
- **Fixed registries.** ``https`` to a host in ``HOSTS`` (exact, lower-case), on the default
  port, with no user info. A caller narrows the list (``allowed``) and can never widen it.
- **Public addresses only, and the checked one is the one used.** The host is resolved here,
  every address it resolves to must be public (``public_address``), and the connection goes to
  one of exactly those addresses, so a second lookup cannot swap in a private one. TLS is
  verified against the host name.
- **Every hop is checked.** Redirects are followed by hand, at most ``MAX_REDIRECTS``, and each
  new URL passes the same checks, including its addresses.
- **Bounded.** ``max_bytes`` caps the file (a larger ``Content-Length`` is refused before
  reading), and ``deadline`` bounds the whole fetch. The lookup runs on a thread waited for
  only that long; at the deadline a watchdog shuts the connection, so no network phase
  (connect, TLS handshake, headers, body) can outlast it however slowly the peer answers; and
  every disk step (open, write, sync, rename) runs on a writer thread, likewise waited for
  only that long and abandoned after (``_Writer``).
- **The hash must match.** ``integrity`` is a Subresource Integrity string (npm's lockfile
  form; Python digests are converted by ``sri_from_hex``). A mismatch writes nothing.
- **Atomic.** The file is written beside its target under a temporary name, opened without
  following links, and renamed into place only once its hash matched and it is synced.
- **Settled before the hold goes.** A refusal's ``settled`` event is set once nothing the
  fetch started can still change the cache: at once, unless the deadline left a writer
  running. A rename is the one step that cannot be called back, so a writer abandoned at or
  just before it may still land the whole, verified file later; the caller keeps its cache
  hold (``common.hold``) until ``settled``. A part file the writer could not remove is
  named by the refusal's ``leftover()``; it stays in the cache directory, so the cache's
  usage counts it.
- **One rename at a time per cache directory.** The decision to rename and the rename run
  under an exclusive ``flock`` on the opened directory: the directory itself, whatever path
  named it, and across processes. A writer waits for it only while not abandoned, so a
  late rename always finishes before a newer one starts and can never replace it.

Every refusal is a ``FetchRefused`` whose reason this module wrote, never server text or a
host path, so it can go into the seat's note and the ledger; that includes a cache directory
that cannot be opened or written. The cache's byte cap and holds stay the caller's
(``common.cache_cap``, ``common.hold``): pass the room left as ``max_bytes``.

``fetch_document`` reads a small document (a package version's metadata) into memory under
the same rules but the hash, which a document has none of.

Under the test guard, resolving a real host and connecting anywhere but loopback both raise
``RealNetworkError``: tests point ``_resolve`` at a loopback fake.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit
import uuid

# The public npm registry, and PyPI's file host (#3198) and index (#3201: where a version's files
# are); nothing else, whatever a caller asks.
HOSTS = frozenset({"registry.npmjs.org", "files.pythonhosted.org", "pypi.org"})
PORT = 443
MAX_REDIRECTS = 3
IO_TIMEOUT = 30.0              # the most any one connect or read may wait, within the deadline
CHUNK = 64 * 1024
USER_AGENT = "diaktoros-prefetch"
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# Strongest first: of several digests in one integrity string, the strongest supported is used.
_ALGORITHMS = {"sha512": hashlib.sha512, "sha384": hashlib.sha384, "sha256": hashlib.sha256,
               "sha1": hashlib.sha1}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,199}\Z")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


class FetchRefused(ValueError):
    """The file was not fetched; ``str()`` is a short reason this module wrote.

    ``settled`` is set once nothing this fetch started can still change the cache; keep the
    cache hold until then (``settled.wait(...)``). It is already set unless the deadline
    left the fetch's writer running. Once settled, ``leftover()`` names a part file the
    writer could not remove from the cache directory, or is None."""

    def __init__(self, reason: str, *, writer: "_Writer | None" = None):
        super().__init__(reason)
        self._writer = writer

    @property
    def settled(self) -> threading.Event:
        return _SETTLED if self._writer is None else self._writer.settled

    def leftover(self) -> str | None:
        return None if self._writer is None else self._writer.leftover   # set as it settles


class TooLarge(FetchRefused):
    """The file is larger than ``max_bytes``: a caller that gave it less than the most a file
    may be can tell its own limit from a bad download."""


_SETTLED = threading.Event()
_SETTLED.set()


@dataclass(frozen=True)
class Integrity:
    algorithm: str
    digest: bytes


def parse_integrity(sri: str) -> Integrity:
    """The strongest supported digest in a Subresource Integrity string (``sha512-<base64>`` …).

    Options after ``?`` are ignored, as the SRI spec says. Refused when no entry is a supported
    algorithm with a digest of that algorithm's length.
    """
    found = {}
    for entry in str(sri).split():
        algorithm, _, rest = entry.partition("-")
        algorithm = algorithm.lower()
        if algorithm not in _ALGORITHMS or algorithm in found:
            continue
        try:
            digest = base64.b64decode(rest.split("?", 1)[0], validate=True)
        except ValueError:
            continue
        if len(digest) == _ALGORITHMS[algorithm]().digest_size:
            found[algorithm] = digest
    for algorithm in _ALGORITHMS:
        if algorithm in found:
            return Integrity(algorithm, found[algorithm])
    raise FetchRefused("no usable integrity hash (sha512, sha384, sha256 or sha1)")


def sri_from_hex(algorithm: str, hexdigest: str) -> str:
    """A hex digest (PyPI's ``sha256``) as an integrity string; refused if it is not one."""
    algorithm = algorithm.lower()
    try:
        digest = bytes.fromhex(hexdigest)
    except (TypeError, ValueError):
        raise FetchRefused(f"the {algorithm} digest is not hexadecimal") from None
    if algorithm not in _ALGORITHMS or len(digest) != _ALGORITHMS[algorithm]().digest_size:
        raise FetchRefused(f"not a {algorithm} digest")
    return f"{algorithm}-{base64.b64encode(digest).decode()}"


def public_address(address: str) -> bool:
    """Whether an address is one the host may contact: globally routable, not multicast and not
    reserved.

    Loopback, private, link-local, shared (100.64/10), documentation and unspecified addresses
    all fail ``is_global``; reserved space is checked on its own, because ``is_global`` passes
    the unassigned IPv6 ranges (``4000::/2`` and the like). An IPv6 address that carries an IPv4 one (mapped, 6to4,
    NAT64's well-known prefix) is judged as that IPv4 address.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


def _checked_url(url: str, allowed: frozenset) -> tuple[str, str]:
    """``(host, path)`` of a URL the fetch may request; anything else is refused."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchRefused("not a valid URL") from None
    if parts.scheme != "https":
        raise FetchRefused("not an https URL")
    if parts.username is not None or parts.password is not None or port not in (None, PORT):
        raise FetchRefused("the URL carries user info or another port")
    host = (parts.hostname or "").lower()
    if host not in allowed:
        # Never named: a host the lockfile chose is PR text, and reasons reach the seat's note.
        raise FetchRefused("the URL's host is not an allowed registry host")
    path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    if not path.startswith("/") or any(ord(ch) < 33 or ord(ch) > 126 for ch in path):
        raise FetchRefused("the URL path is not plain")
    return host, path


def _resolve(host: str) -> list[tuple]:
    """``(family, sockaddr)`` for each address of ``host`` on ``PORT``: the seam tests replace."""
    from ..config.host_guards import guard_network
    guard_network(f"https://{host}/")       # under the test guard no real lookup happens
    return [(family, sockaddr) for family, _kind, _proto, _name, sockaddr
            in socket.getaddrinfo(host, PORT, type=socket.SOCK_STREAM)]


def _resolve_by(host: str, deadline: float) -> list[tuple]:
    """``_resolve(host)``, waiting no longer than the deadline allows.

    ``getaddrinfo`` cannot be interrupted, so it runs on a daemon thread that is abandoned, not
    waited for, when the time is up."""
    box: dict = {}

    def lookup() -> None:
        try:
            box["found"] = _resolve(host)
        except BaseException as exc:            # handed back to the caller's thread
            box["error"] = exc

    worker = threading.Thread(target=lookup, name="dk-fetch-resolve", daemon=True)
    worker.start()
    worker.join(_left(deadline))
    if worker.is_alive():
        raise FetchRefused(f"{host} did not resolve in time")
    if "error" in box:
        raise box["error"]
    return box["found"]


def _addresses(host: str, deadline: float) -> list[tuple]:
    """The addresses to connect to: all of ``host``'s, each one public, or a refusal."""
    try:
        found = _resolve_by(host, deadline)
    except OSError:
        raise FetchRefused(f"{host} did not resolve") from None
    if not found:
        raise FetchRefused(f"{host} did not resolve")
    if not all(public_address(sockaddr[0]) for _family, sockaddr in found):
        raise FetchRefused(f"{host} resolves to an address that is not public")
    return found


def _tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _left(deadline: float, *, capped: bool = True) -> float:
    """The time left before ``deadline``, at most ``IO_TIMEOUT`` if ``capped``; refused once
    none is left."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FetchRefused("the fetch timed out")
    return min(remaining, IO_TIMEOUT) if capped else remaining


class _Watch:
    """Shuts the fetch's socket when the deadline passes.

    A socket timeout bounds one receive, and a peer that sends a byte at a time resets it on
    every receive: header parsing and the TLS handshake make many. Shutting the socket from this
    timer ends whatever receive is waiting, so the fetch can never outlast its deadline."""

    def __init__(self, deadline: float):
        self.fired = False
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._timer = threading.Timer(max(0.0, deadline - time.monotonic()), self._fire)
        self._timer.daemon = True
        self._timer.start()

    def _fire(self) -> None:
        with self._lock:
            self.fired, sock = True, self._sock
        _shut_down(sock)

    def hold(self, sock: socket.socket) -> None:
        """Watch ``sock`` from now on; shut at once if the deadline has already passed."""
        with self._lock:
            self._sock, fired = sock, self.fired
        if fired:
            _shut_down(sock)

    def stop(self) -> None:
        self._timer.cancel()
        self._timer.join()


def _shut_down(sock: socket.socket | None) -> None:
    """End every receive waiting on ``sock``; the file descriptor stays its owner's to close."""
    if sock is None:
        return
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)   # the OS socket, under any TLS layer
    except OSError:
        pass                                             # never connected, or already closed


class _Pinned(http.client.HTTPSConnection):
    """An HTTPS connection to one of the checked addresses, TLS verified against ``host``."""

    def __init__(self, host: str, addresses: list[tuple], deadline: float, watch: _Watch):
        super().__init__(host, PORT, timeout=_left(deadline), context=_tls_context())
        self._addresses, self._deadline, self._watch = addresses, deadline, watch
        self.held: ssl.SSLSocket | None = None

    def connect(self) -> None:
        from ..config.host_guards import guard_network
        for family, sockaddr in self._addresses:
            guard_network(f"tcp://{sockaddr[0]}:{sockaddr[1]}")   # loopback only, under tests
            # Wrapped before connecting, so the one socket the watch holds is the one that
            # connects, shakes hands and reads.
            sock = self._context.wrap_socket(socket.socket(family, socket.SOCK_STREAM),
                                             server_hostname=self.host,
                                             do_handshake_on_connect=False)
            self._watch.hold(sock)
            try:
                sock.settimeout(_left(self._deadline))
                sock.connect(sockaddr)
                sock.do_handshake()
                self.sock = self.held = sock
                return
            except ssl.SSLError:
                sock.close()
                raise FetchRefused(f"{self.host} failed TLS verification") from None
            except OSError:
                sock.close()
        raise FetchRefused(f"could not connect to {self.host}")

    def close(self) -> None:
        """Kept open: ``http.client`` closes as soon as a closing answer starts, but the body is
        still read through this socket, each read bounded by the deadline. ``shut`` closes."""

    def shut(self) -> None:
        held, self.held = self.held, None
        super().close()
        if held is not None:
            held.close()


class _Writer:
    """The cache side of one fetch, on its own daemon thread: a slow or hung filesystem can
    hold that thread, never the fetch.

    The thread opens the cache directory (no links followed) and a private part file beside
    the target, writes the chunks it is handed, and on ``commit`` syncs the file and renames
    it into place. The fetch waits for each step only as long as its deadline allows; past
    it, the fetch is refused and the writer abandoned. Abandoned before it decides to rename,
    a writer stops at its next step, removes its part file when (if ever) the filesystem lets
    it, and never starts the rename. That decision (``_may_rename``, under ``abandon``'s lock)
    is the commit point: abandoned after it, even past the fetch's deadline, the writer still
    renames, so the whole, verified file may land late, never a part of it. ``settled`` is set
    when the thread is done with the disk, landed or not.

    Renames are one at a time per cache directory (``_publish_lock``), so a late rename
    finishes before a newer one starts. A part file it cannot remove is ``leftover``.
    """

    _COMMIT, _POLL, _LOCK_POLL = object(), 0.5, 0.05

    def __init__(self, directory: Path, name: str):
        self._directory, self._name = directory, name
        self.leftover: str | None = None
        self._chunks: queue.Queue = queue.Queue(maxsize=16)
        self._lock = threading.Lock()
        self._abandoned = self._renaming = False
        self._opened, self._done = threading.Event(), threading.Event()
        self._error: str | None = None
        threading.Thread(target=self._run, name="dk-fetch-write", daemon=True).start()

    # The fetch's side: each call waits no longer than the deadline allows.

    @property
    def settled(self) -> threading.Event:
        return self._done

    def opened(self, deadline: float) -> None:
        self._wait(self._opened, deadline)

    def write(self, chunk: bytes, deadline: float) -> None:
        try:
            self._chunks.put(chunk, timeout=_left(deadline, capped=False))
        except queue.Full:
            self._give_up()
        self._raise_error()

    def commit(self, deadline: float) -> None:
        self.write(self._COMMIT, deadline)
        self._wait(self._done, deadline)

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True

    def discard(self, deadline: float) -> None:
        """Abandon the file, and wait (while time is left) for its part file to be removed."""
        self.abandon()
        try:
            self._chunks.put_nowait(None)       # wakes a writer waiting for its next chunk
        except queue.Full:
            pass                                # it is busy: it sees the flag at its next step
        self._done.wait(max(0.0, deadline - time.monotonic()))

    def _wait(self, event: threading.Event, deadline: float) -> None:
        if not event.wait(_left(deadline, capped=False)):
            self._give_up()
        self._raise_error()

    def _give_up(self):
        self.abandon()
        raise FetchRefused("the fetch timed out")

    def _raise_error(self) -> None:
        if self._error is not None:
            raise FetchRefused(self._error)

    # The writer thread's side.

    def _run(self) -> None:
        try:
            dir_fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:     # the error's text names host paths: the reason must not
            self._finish("the cache directory could not be opened")
            return
        part, published = f".{self._name}.{uuid.uuid4().hex}.part", False
        error = "the file could not be written to the cache"
        try:
            fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=dir_fd)
            try:
                self._opened.set()
                committed = self._write_all(fd)
            finally:
                os.close(fd)
            if committed and self._publish_lock(dir_fd):
                try:
                    if self._may_rename():
                        os.replace(part, self._name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                        published = True
                finally:
                    fcntl.flock(dir_fd, fcntl.LOCK_UN)
            error = None
        except OSError:
            pass
        finally:
            if not published:
                try:
                    os.unlink(part, dir_fd=dir_fd)
                except FileNotFoundError:
                    pass
                except OSError:
                    self.leftover = part    # still in the cache: the refusal names it
            os.close(dir_fd)
            self._finish(error)     # last: "done" means the part file is gone or ``leftover``

    def _write_all(self, fd: int) -> bool:
        """Write each chunk handed over; True at ``commit`` once synced, False if abandoned."""
        while True:
            try:
                chunk = self._chunks.get(timeout=self._POLL)
            except queue.Empty:
                chunk = None
            if self._is_abandoned():
                return False
            if chunk is self._COMMIT:
                os.fsync(fd)
                return True
            view = memoryview(chunk or b"")
            while view:
                view = view[os.write(fd, view):]

    def _is_abandoned(self) -> bool:
        with self._lock:
            return self._abandoned

    def _publish_lock(self, dir_fd: int) -> bool:
        """Take the directory's exclusive ``flock``, held through the rename; False if the
        writer is abandoned while it waits. ``flock`` belongs to the opened directory, so
        it holds for every path to it and for every process."""
        while True:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if self._is_abandoned():
                    return False
                time.sleep(self._LOCK_POLL)

    def _may_rename(self) -> bool:
        with self._lock:
            self._renaming = not self._abandoned
            return self._renaming

    def _finish(self, error: str | None) -> None:
        self._error = error
        self._opened.set()
        while True:     # frees a fetch blocked handing over a chunk: it sees the error at once
            try:
                self._chunks.get_nowait()
            except queue.Empty:
                break
        self._done.set()


def _store(sock: socket.socket, response, integrity: Integrity, directory: Path, name: str,
           max_bytes: int, deadline: float) -> Path:
    """Write the response body to ``directory/name`` if, and only if, its hash matches.

    ``sock`` is the connection's socket: each read waits no longer than the deadline allows.
    The disk work is the ``_Writer``'s, so it cannot hold the fetch past the deadline either."""
    try:
        declared = int(response.headers.get("Content-Length") or 0)
    except ValueError:
        declared = 0
    if declared > max_bytes:
        raise TooLarge(f"the file is larger than the {max_bytes}-byte limit")
    writer, committed = _Writer(directory, name), False
    try:
        writer.opened(deadline)
        digest, size = _ALGORITHMS[integrity.algorithm](), 0
        while True:
            sock.settimeout(_left(deadline))
            try:
                chunk = response.read1(CHUNK)    # one receive: a dribble cannot outwait the deadline
            except (OSError, http.client.HTTPException):
                raise FetchRefused("the download was cut off or timed out") from None
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                raise TooLarge(f"the file is larger than the {max_bytes}-byte limit")
            digest.update(chunk)
            writer.write(chunk, deadline)
        if not hmac.compare_digest(digest.digest(), integrity.digest):
            raise FetchRefused(f"the file's {integrity.algorithm} does not match its integrity")
        writer.commit(deadline)
        committed = True
        return Path(directory) / name
    except FetchRefused as refused:
        refused._writer = writer                # the hold stays until the writer is done
        raise
    finally:
        if not committed:
            writer.discard(deadline)


def fetch(url: str, integrity: str, directory: Path, name: str, *, allowed: frozenset,
          max_bytes: int, deadline: float) -> Path:
    """Download ``url`` to ``directory/name`` under every rule in this module's docstring.

    ``allowed`` must be a subset of ``HOSTS``; ``deadline`` is a ``time.monotonic()`` value.
    Returns the written path, or raises ``FetchRefused``: once its ``settled`` is set, no
    part file is left but its ``leftover()``, and nothing was published unless the deadline
    caught a writer at its rename, which lands the whole, verified file (module docstring).
    """
    allowed = frozenset(allowed)
    if not allowed or not allowed <= HOSTS:
        raise ValueError("allowed must be a non-empty subset of fetch.HOSTS")
    wanted = parse_integrity(integrity)
    if not _NAME.match(name) or ".." in name:
        raise FetchRefused("not a plain file name")
    return _watched(url, allowed, deadline, lambda sock, response: _store(
        sock, response, wanted, Path(directory), name, max_bytes, deadline))


def fetch_document(url: str, *, allowed: frozenset, max_bytes: int, deadline: float) -> bytes:
    """A small registry document (a package version's metadata), read into memory.

    Every rule in this module's docstring holds but the hash, which a document has none of:
    the same fixed hosts, public addresses, redirect checks, size and time bounds. Nothing is
    written to disk. Trust in what it says comes from the host being fixed and TLS-verified.
    """
    allowed = frozenset(allowed)
    if not allowed or not allowed <= HOSTS:
        raise ValueError("allowed must be a non-empty subset of fetch.HOSTS")
    return _watched(url, allowed, deadline, lambda sock, response: _read_document(
        sock, response, max_bytes, deadline))


def _watched(url: str, allowed: frozenset, deadline: float, deliver):
    """``_hops`` under the deadline's watchdog; a refusal after it fires reads as time."""
    watch = _Watch(deadline)
    try:
        delivered = _hops(url, allowed, deadline, watch, deliver)
        if watch.fired:     # the shut socket read as the end: what came may be cut short
            raise FetchRefused("the fetch timed out")
        return delivered
    except FetchRefused as refused:
        if watch.fired:     # whatever the cut-off connection looked like, the cause was time
            raise FetchRefused("the fetch timed out", writer=refused._writer) from None
        raise
    finally:
        watch.stop()


def _read_document(sock: socket.socket, response, max_bytes: int, deadline: float) -> bytes:
    """The response body, in memory, refused past ``max_bytes`` (declared or streamed)."""
    try:
        declared = int(response.headers.get("Content-Length") or 0)
    except ValueError:
        declared = 0
    if declared > max_bytes:
        raise FetchRefused(f"the document is larger than the {max_bytes}-byte limit")
    body = bytearray()
    while True:
        sock.settimeout(_left(deadline))
        try:
            chunk = response.read1(CHUNK)
        except (OSError, http.client.HTTPException):
            raise FetchRefused("the download was cut off or timed out") from None
        if not chunk:
            if declared and len(body) != declared:
                raise FetchRefused("the download was cut off or timed out")
            return bytes(body)
        body += chunk
        if len(body) > max_bytes:
            raise FetchRefused(f"the document is larger than the {max_bytes}-byte limit")


def _hops(url: str, allowed: frozenset, deadline: float, watch: _Watch, deliver):
    """The request loop: one checked connection per hop, redirects followed by hand; the final
    answer's socket and response go to ``deliver``."""
    for _hop in range(MAX_REDIRECTS + 1):
        host, path = _checked_url(url, allowed)
        conn, response = _Pinned(host, _addresses(host, deadline), deadline, watch), None
        try:
            try:
                conn.request("GET", path, headers={"User-Agent": USER_AGENT, "Accept": "*/*",
                                                   "Accept-Encoding": "identity"})
                response = conn.getresponse()
            except (OSError, http.client.HTTPException):
                raise FetchRefused(f"{host} did not answer") from None
            if response.status in _REDIRECTS and response.getheader("Location"):
                url = urljoin(url, response.getheader("Location"))
                continue
            if response.status != 200:
                raise FetchRefused(f"{host} answered HTTP {response.status}")
            return deliver(conn.held, response)
        finally:
            if response is not None:
                response.close()        # it holds the socket open until closed
            conn.shut()
    raise FetchRefused(f"more than {MAX_REDIRECTS} redirects")
