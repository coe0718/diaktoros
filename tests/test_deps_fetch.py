"""The registry fetcher (#3198): each rule it enforces, against a real loopback TLS server.

``fetch._resolve`` is pointed at the fake (the one seam), and loopback is let through
``public_address`` only in the tests that are not about addresses. Everything else is the real
code path: ``http.client``, TLS verified against the registry's host name, the redirect loop,
the bounded write.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import base64
import hashlib
import http.server
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from diaktoros.deps import fetch  # noqa: E402

NPM = "registry.npmjs.org"
BODY = b"a package tarball's bytes " * 100
SHA512 = "sha512-" + base64.b64encode(hashlib.sha512(BODY).digest()).decode()
_REAL_PUBLIC = fetch.public_address


def _cert(directory: Path, name: str) -> tuple[Path, Path] | None:
    """A self-signed certificate for ``name`` (a registry's covers every registry host), or None."""
    if not shutil.which("openssl"):
        return None
    key, cert = directory / f"{name}.key", directory / f"{name}.pem"
    names = sorted(fetch.HOSTS) if name in fetch.HOSTS else [name]
    sans = ",".join(f"DNS:{host}" for host in names)
    run = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                          "-keyout", str(key), "-out", str(cert), "-days", "2",
                          "-subj", f"/CN={name}", "-addext", f"subjectAltName={sans}"],
                         capture_output=True, timeout=60)
    return (cert, key) if run.returncode == 0 else None


class Registry:
    """A loopback HTTPS server: ``routes`` maps a path to ``(status, headers, body, pace)``.

    A negative ``pace`` dribbles the headers instead: one filler header line every ``-pace``
    seconds, 40 of them, before the real ones."""

    def __init__(self, cert: Path, key: Path):
        self.routes, self.seen = {}, []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002 - the base class's signature
                pass

            def do_GET(self):
                outer.seen.append((self.path, dict(self.headers)))
                status, headers, body, pace = outer.routes.get(
                    self.path, (404, {"Content-Length": "0"}, b"", 0))
                self.send_response(status)
                if pace < 0:
                    self.dribble_headers(-pace)     # the client gives up before this ends
                    return
                for header, value in headers.items():
                    self.send_header(header, value)
                self.end_headers()
                try:
                    for start in range(0, len(body), 1024 if pace else len(body) or 1):
                        self.wfile.write(body[start:start + (1024 if pace else len(body))])
                        self.wfile.flush()
                        if pace:
                            time.sleep(pace)
                except OSError:
                    pass

            def dribble_headers(self, every):
                try:
                    self.flush_headers()                # the status line goes out now
                    for line in range(40):
                        self.wfile.write(f"X-Filler-{line}: x\r\n".encode())
                        self.wfile.flush()
                        time.sleep(every)
                except OSError:
                    pass

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def serve(self, path, body=BODY, status=200, headers=None, pace=0.0):
        given = {"Content-Length": str(len(body))} if headers is None else headers
        self.routes[path] = (status, given, body, pace)

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class FetchCase(unittest.TestCase):
    """One registry for the class; each test gets an empty cache directory."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        made = _cert(Path(cls.tmp.name), NPM)
        wrong = _cert(Path(cls.tmp.name), "wrong.example")
        if made is None or wrong is None:
            cls.tmp.cleanup()
            raise unittest.SkipTest("openssl could not make a test certificate")
        cls.cert, cls.wrong = made, wrong
        cls.registry = Registry(*made)

    @classmethod
    def tearDownClass(cls):
        cls.registry.close()
        cls.tmp.cleanup()

    def setUp(self):
        self.registry.routes.clear()
        self.registry.seen.clear()
        self.dir = Path(tempfile.mkdtemp(dir=self.tmp.name))
        trusted = ssl.create_default_context(cafile=str(self.cert[0]))
        self.resolved = [(socket.AF_INET, ("127.0.0.1", self.registry.port))]
        for patch in (mock.patch.object(fetch, "_resolve", side_effect=lambda host: self.resolved),
                      mock.patch.object(fetch, "_tls_context", return_value=trusted),
                      mock.patch.object(fetch, "public_address",
                                        side_effect=lambda a: a == "127.0.0.1" or _REAL_PUBLIC(a))):
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, path="/pkg/-/pkg-1.0.0.tgz", integrity=SHA512, *, url=None, name="pkg.tgz",
            max_bytes=1 << 20, seconds=10.0, allowed=frozenset({NPM})):
        return fetch.fetch(url or f"https://{NPM}{path}", integrity, self.dir, name,
                           allowed=allowed, max_bytes=max_bytes,
                           deadline=time.monotonic() + seconds)

    def refused(self, why: str, *, timed_out: bool = False, **kwargs) -> None:
        """Refused for ``why``, leaving nothing behind: at once, or, after a timeout
        (``timed_out``), once the abandoned writer has removed its part file."""
        with self.assertRaises(fetch.FetchRefused) as caught:
            self.get(**kwargs)
        self.assertIn(why, str(caught.exception))
        if not timed_out:
            self.assertTrue(caught.exception.settled.is_set(), "nothing left running: settled")
        left = self.settled() if timed_out else os.listdir(self.dir)
        self.assertEqual(left, [], "a refused fetch leaves nothing behind")

    def settled(self, seconds: float = 3.0) -> list:
        """The cache directory's names once every writer thread has ended. A refusal waits for
        the writer's cleanup only while time is left: after a timeout, the abandoned writer
        removes its part file on its own, a moment later."""
        give_up = time.monotonic() + seconds
        for thread in threading.enumerate():
            if thread.name == "dk-fetch-write":
                thread.join(max(0.0, give_up - time.monotonic()))
        return sorted(os.listdir(self.dir))


class Fetches(FetchCase):
    def test_a_file_whose_hash_matches_is_written_privately_and_atomically(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        path = self.get()
        self.assertEqual(path, self.dir / "pkg.tgz")
        self.assertEqual(path.read_bytes(), BODY)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(os.listdir(self.dir), ["pkg.tgz"])

    def test_the_request_carries_no_credential_and_ignores_proxy_settings(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        dead = "http://127.0.0.1:9"     # a proxy that would refuse: the fetch must not use it
        with mock.patch.dict(os.environ, {"HTTPS_PROXY": dead, "https_proxy": dead,
                                          "ALL_PROXY": dead, "NETRC": "/dev/null"}):
            self.get()
        (_path, headers), = self.registry.seen
        lowered = {key.lower(): value for key, value in headers.items()}
        self.assertEqual(lowered["host"], NPM)
        self.assertEqual(lowered["user-agent"], fetch.USER_AGENT)
        self.assertEqual(lowered["accept-encoding"], "identity")
        for secret in ("authorization", "cookie", "proxy-authorization"):
            self.assertNotIn(secret, lowered)

    def test_a_redirect_to_an_allowed_host_is_followed_and_checked_again(self):
        self.registry.serve("/old", b"", 302, {"Location": "/pkg/-/pkg-1.0.0.tgz",
                                               "Content-Length": "0"})
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        self.assertEqual(self.get("/old").read_bytes(), BODY)
        self.assertEqual([path for path, _ in self.registry.seen], ["/old", "/pkg/-/pkg-1.0.0.tgz"])

    def test_the_strongest_digest_in_an_integrity_string_is_the_one_checked(self):
        weak_ok = "sha1-" + base64.b64encode(hashlib.sha1(BODY).digest()).decode()
        strong_bad = "sha512-" + base64.b64encode(hashlib.sha512(b"other").digest()).decode()
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        self.refused("does not match", integrity=f"{weak_ok} {strong_bad}")
        self.assertEqual(self.get(integrity=f"{weak_ok} {SHA512}").read_bytes(), BODY)


class Refuses(FetchCase):
    def test_a_wrong_hash_writes_nothing(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", BODY + b"!")
        self.refused("does not match")

    def test_a_host_off_the_list_is_never_contacted(self):
        self.refused("not an allowed registry host", url="https://evil.example/pkg.tgz")
        self.refused("not an allowed registry host",          # a registry, but not allowed here
                     url="https://files.pythonhosted.org/x.whl")
        self.assertEqual(self.registry.seen, [])

    def test_the_fixed_hosts_are_the_npm_registry_and_pypis_file_host_and_index_only(self):
        self.assertEqual(fetch.HOSTS, frozenset({NPM, "files.pythonhosted.org", "pypi.org"}))
        with self.assertRaises(ValueError) as caught:       # another index is not PyPI's
            self.get(url="https://test.pypi.org/x.whl", allowed=frozenset({"test.pypi.org"}))
        self.assertNotIsInstance(caught.exception, fetch.FetchRefused)
        self.refused("not an allowed registry host", url="https://test.pypi.org/x.whl",
                     allowed=fetch.HOSTS)
        self.assertEqual(self.registry.seen, [])

    def test_a_caller_cannot_widen_the_host_list(self):
        for allowed in (frozenset({NPM, "evil.example"}), frozenset()):
            with self.subTest(allowed=sorted(allowed)):
                with self.assertRaises(ValueError) as caught:
                    self.get(url="https://evil.example/pkg.tgz", allowed=allowed)
                self.assertNotIsInstance(caught.exception, fetch.FetchRefused)
                self.assertIn("subset of fetch.HOSTS", str(caught.exception))
        self.assertEqual(self.registry.seen, [])

    def test_a_redirect_off_the_list_is_refused_before_it_is_followed(self):
        # PyPI's file host is a registry host the fixture's certificate covers and that resolves
        # to the fake, so only the allowed-host check stands between the redirect and a good
        # download.
        self.registry.serve("/pkg.tgz")
        for location, why in (("https://files.pythonhosted.org/pkg.tgz",
                               "not an allowed registry host"),
                              ("http://registry.npmjs.org/pkg.tgz", "not an https URL"),
                              ("https://registry.npmjs.org:8443/pkg.tgz", "another port")):
            with self.subTest(location=location):
                self.registry.seen.clear()
                self.registry.serve("/old", b"", 302, {"Location": location,
                                                       "Content-Length": "0"})
                self.refused(why, path="/old")
                self.assertEqual([path for path, _ in self.registry.seen], ["/old"])
        self.assertEqual(self.get(url="https://files.pythonhosted.org/pkg.tgz",
                                  allowed=frozenset({"files.pythonhosted.org"})).read_bytes(),
                         BODY, "allowed, that target would have been fetched")

    def test_too_many_redirects(self):
        self.registry.serve("/loop", b"", 302, {"Location": "/loop", "Content-Length": "0"})
        self.refused("redirects", path="/loop")
        self.assertEqual(len(self.registry.seen), fetch.MAX_REDIRECTS + 1)

    def test_an_answer_other_than_200(self):
        self.refused("HTTP 404", path="/missing")

    def test_a_declared_size_over_the_limit_is_refused_before_reading(self):
        # It declares far more than it sends: read, it would end as a cut-off download instead.
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", headers={"Content-Length": str(10 ** 9)})
        self.refused("larger than")

    def test_an_undeclared_size_over_the_limit_is_cut_off(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", headers={})   # no Content-Length: read to close
        self.refused("larger than", max_bytes=len(BODY) - 1)

    def test_a_download_slower_than_the_deadline_is_cut_off(self):
        # 1 KiB every 0.2 s, about 4 s in all: each read takes one receive, so the fetch stops
        # near its 0.3 s deadline instead of after a read that waits for the whole body.
        body = BODY * 8
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", body, pace=0.2)
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(body).digest()).decode()
        started = time.monotonic()
        self.refused("timed out", timed_out=True, seconds=0.3, integrity=integrity)
        self.assertLess(time.monotonic() - started, 2)

    def test_a_download_that_stalls_is_cut_off_long_before_a_far_deadline(self):
        # 1 KiB, then nothing for 3 s: with ten seconds left, only the per-receive cap stops it.
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", BODY * 2, pace=3)
        started = time.monotonic()
        with mock.patch.object(fetch, "IO_TIMEOUT", 0.3):
            self.refused("cut off or timed out", seconds=10)
        self.assertLess(time.monotonic() - started, 2)

    def test_headers_slower_than_the_deadline_are_cut_off(self):
        # A header line every 0.1 s for 4 s: each receive is quick, so only a bound on the whole
        # response, not on one receive, stops it near the 0.3 s deadline. ``http.client`` takes
        # the shut socket's end for the end of the headers, so the fetch can get as far as
        # starting a writer before it is refused: its part file goes a moment later.
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", pace=-0.1)
        started = time.monotonic()
        self.refused("timed out", timed_out=True, seconds=0.3)
        self.assertLess(time.monotonic() - started, 2)

    def test_a_lookup_slower_than_the_deadline_is_given_up(self):
        release = threading.Event()
        self.addCleanup(release.set)            # lets the abandoned lookup thread finish

        def stuck(host):
            release.wait(5)
            return self.resolved

        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        started = time.monotonic()
        with mock.patch.object(fetch, "_resolve", side_effect=stuck):
            with self.assertRaises(fetch.FetchRefused) as caught:
                self.get(seconds=0.3)
        self.assertLess(time.monotonic() - started, 2)
        self.assertRegex(str(caught.exception), "timed out|in time")
        self.assertEqual(self.registry.seen, [])

    def held(self, step: str, only=None):
        """``os.<step>`` made to hang (only for calls ``only`` picks) until ``release`` is set:
        a filesystem that stalls, or, until the test lets it go, never answers."""
        release, real = threading.Event(), getattr(os, step)
        self.addCleanup(release.set)            # lets the abandoned writer thread finish

        def stalled(*args, **kwargs):
            if only is None or only(*args, **kwargs):
                release.wait(5)
            return real(*args, **kwargs)

        return release, mock.patch.object(fetch.os, step, side_effect=stalled)

    def test_a_disk_step_that_stalls_cannot_hold_the_fetch_or_publish_late(self):
        # Large enough that, with writes stalled, the chunks waiting for the writer fill its
        # queue: handing over one more must wait no longer than the deadline either.
        body = BODY * 350
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", body)
        integrity = "sha512-" + base64.b64encode(hashlib.sha512(body).digest()).decode()
        for step, only in (("open", lambda *a, **k: "dir_fd" in k),     # the part file's open
                           ("write", None), ("fsync", None)):
            with self.subTest(step=step):
                release, patch = self.held(step, only)
                started = time.monotonic()
                with patch:
                    with self.assertRaises(fetch.FetchRefused) as caught:
                        self.get(seconds=0.5, integrity=integrity)
                    self.assertLess(time.monotonic() - started, 2)
                    self.assertEqual(str(caught.exception), "the fetch timed out")
                    release.set()               # the stalled step returns, after the deadline
                    self.assertEqual(self.settled(), [], "no rename starts after the deadline")

    def test_a_refusal_with_time_left_waits_for_the_part_file_to_go(self):
        # The cleanup is slow but the deadline far: the refusal returns only once it is done.
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", BODY + b"!")
        release, patch = self.held("unlink")
        threading.Timer(0.3, release.set).start()
        started = time.monotonic()
        with patch:
            with self.assertRaises(fetch.FetchRefused):
                self.get(seconds=10)
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertEqual(os.listdir(self.dir), [])

    def test_short_writes_are_finished(self):
        real_write = os.write
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        with mock.patch.object(fetch.os, "write",
                               side_effect=lambda fd, data: real_write(fd, bytes(data[:100]))):
            self.assertEqual(self.get().read_bytes(), BODY)

    def test_a_rename_under_way_at_the_deadline_is_refused_unsettled_and_lands_whole(self):
        # The rename is the commit point: once decided it cannot be called back. The fetch
        # still ends at its deadline, its refusal unsettled so the caller keeps its hold, and
        # what lands later is the whole, verified file.
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        release, patch = self.held("replace")   # paused after the decision, before the rename
        started = time.monotonic()
        with patch:
            with self.assertRaises(fetch.FetchRefused) as caught:
                self.get(seconds=0.5)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(str(caught.exception), "the fetch timed out")
            self.assertFalse(caught.exception.settled.is_set(), "the hold must stay")
            release.set()
            self.assertTrue(caught.exception.settled.wait(3))
        self.assertEqual(self.settled(), ["pkg.tgz"])
        self.assertEqual((self.dir / "pkg.tgz").read_bytes(), BODY)

    def test_a_late_rename_never_replaces_a_newer_copy_however_the_directory_is_named(self):
        # The older fetch's writer is paused after its decision to rename, before the rename;
        # the newer fetches name the directory by the same path, or through a symlinked parent.
        for alias in (False, True):
            with self.subTest(alias=alias):
                self.dir = Path(tempfile.mkdtemp(dir=self.tmp.name))
                newer_dir = self.dir
                if alias:
                    link = Path(tempfile.mkdtemp(dir=self.tmp.name)) / "alias"
                    link.symlink_to(self.dir.parent)
                    newer_dir = link / self.dir.name
                self.late_rename_then_newer_copy(newer_dir)

    def late_rename_then_newer_copy(self, newer_dir: Path) -> None:
        newer = b"the next release's bytes " * 60
        newer_sri = "sha512-" + base64.b64encode(hashlib.sha512(newer).digest()).decode()
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        self.registry.serve("/pkg/-/pkg-1.0.1.tgz", newer)

        def newer_fetch(seconds):
            return fetch.fetch(f"https://{NPM}/pkg/-/pkg-1.0.1.tgz", newer_sri, newer_dir,
                               "pkg.tgz", allowed=frozenset({NPM}), max_bytes=1 << 20,
                               deadline=time.monotonic() + seconds)

        calls = []
        release, patch = self.held("replace", only=lambda *a, **k: (calls.append(1), len(calls) == 1)[1])
        with patch:
            with self.assertRaises(fetch.FetchRefused) as first:
                self.get(seconds=0.5)
            # Out of time while the first may still rename, the newer fetch is refused and
            # its writer, waiting for the rename lock, gives up without renaming.
            with self.assertRaises(fetch.FetchRefused) as second:
                newer_fetch(0.3)
            self.assertIn("timed out", str(second.exception))
            self.assertTrue(second.exception.settled.wait(2), "an abandoned writer stops waiting")
            self.assertNotIn("pkg.tgz", os.listdir(self.dir))
            self.assertFalse(first.exception.settled.is_set())
            # With time to wait, it waits: the first lands, then the newer copy replaces it.
            threading.Timer(0.3, release.set).start()
            path = newer_fetch(5)
            self.assertTrue(first.exception.settled.wait(2))
        self.assertEqual(self.settled(), ["pkg.tgz"])
        self.assertEqual(path.read_bytes(), newer, "the late rename did not replace the newer copy")

    def test_a_rename_waits_for_another_process_renaming_in_the_same_directory(self):
        # Another process holds the directory's rename lock, as a fetch renaming there would.
        holder = subprocess.Popen(
            [sys.executable, "-c", "import fcntl, os, sys\n"
             "fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)\n"
             "fcntl.flock(fd, fcntl.LOCK_EX)\nprint('held', flush=True)\nsys.stdin.read()\n",
             str(self.dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
            self.refused("timed out", timed_out=True, seconds=0.5)
        finally:
            holder.stdin.close()
            holder.wait(10)
            holder.stdout.close()
        self.assertEqual(self.get().read_bytes(), BODY, "once it lets go, the rename runs")

    def test_a_part_file_that_cannot_be_removed_is_named_by_the_refusal(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", BODY + b"!")
        stuck = OSError(16, "Device or resource busy", str(self.dir))
        with mock.patch.object(fetch.os, "unlink", side_effect=stuck):
            with self.assertRaises(fetch.FetchRefused) as caught:
                self.get()
        self.assertTrue(caught.exception.settled.is_set())
        leftover = caught.exception.leftover()
        self.assertIsNotNone(leftover, "the refusal says what it left behind")
        self.assertEqual(os.listdir(self.dir), [leftover])
        self.assertNotIn(str(self.dir), str(caught.exception), "the reason names no host path")

    def test_a_cache_directory_that_cannot_be_opened(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        missing = self.dir / "gone"
        with self.assertRaises(fetch.FetchRefused) as caught:
            fetch.fetch(f"https://{NPM}/pkg/-/pkg-1.0.0.tgz", SHA512, missing, "pkg.tgz",
                        allowed=frozenset({NPM}), max_bytes=1 << 20,
                        deadline=time.monotonic() + 10)
        self.assertEqual(str(caught.exception), "the cache directory could not be opened")

    def test_a_write_that_fails_is_a_refusal_that_keeps_the_earlier_copy(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        for step in ("fsync", "replace"):
            with self.subTest(step=step):
                (self.dir / "pkg.tgz").write_bytes(b"the copy already cached")
                full = OSError(28, "No space left on device", str(self.dir))
                with mock.patch.object(fetch.os, step, side_effect=full):
                    with self.assertRaises(fetch.FetchRefused) as caught:
                        self.get()
                self.assertEqual(str(caught.exception), "the file could not be written to the cache")
                self.assertEqual(os.listdir(self.dir), ["pkg.tgz"], "the part file is removed")
                self.assertEqual((self.dir / "pkg.tgz").read_bytes(), b"the copy already cached")

    def test_a_refused_fetch_leaves_an_earlier_copy_untouched(self):
        (self.dir / "pkg.tgz").write_bytes(b"the copy already cached")
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz", BODY + b"!")
        with self.assertRaises(fetch.FetchRefused):
            self.get()
        self.assertEqual(os.listdir(self.dir), ["pkg.tgz"])
        self.assertEqual((self.dir / "pkg.tgz").read_bytes(), b"the copy already cached")
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        self.assertEqual(self.get().read_bytes(), BODY)       # a good copy replaces it

    def test_tls_must_verify_for_the_registry_host(self):
        # Trusted, but issued to another name: only the host-name check can refuse it.
        other = Registry(*self.wrong)
        self.addCleanup(other.close)
        fetch._tls_context().load_verify_locations(cafile=str(self.wrong[0]))
        other.serve("/pkg/-/pkg-1.0.0.tgz")
        self.resolved = [(socket.AF_INET, ("127.0.0.1", other.port))]
        self.refused("TLS")
        self.assertEqual(other.seen, [])

    def test_urls_that_are_not_plain_https_to_the_registry(self):
        for url, why in (("http://registry.npmjs.org/pkg.tgz", "not an https URL"),
                         ("https://user:pw@registry.npmjs.org/pkg.tgz", "user info"),
                         ("https://registry.npmjs.org:444/pkg.tgz", "another port"),
                         ("https://registry.npmjs.org/a b", "not plain"),
                         ("https://[::1/pkg.tgz", "not a valid URL")):
            with self.subTest(url=url):
                self.refused(why, url=url)
        self.assertEqual(self.registry.seen, [])

    def test_a_name_that_is_not_a_plain_file_name(self):
        for name in ("../x.tgz", "a/b.tgz", ".hidden", "", "x" * 300):
            with self.subTest(name=name):
                self.refused("plain file name", name=name)

    def test_an_integrity_string_with_no_usable_digest(self):
        for integrity in ("", "md5-" + base64.b64encode(hashlib.md5(BODY).digest()).decode(),
                          "sha512-not*base64", "sha512-" + base64.b64encode(b"short").decode()):
            with self.subTest(integrity=integrity):
                self.refused("no usable integrity", integrity=integrity)
        self.assertEqual(self.registry.seen, [])


class Documents(FetchCase):
    """``fetch_document``: the same rules but the hash, read into memory, nothing on disk."""

    def doc(self, path="/left-pad/1.3.0", *, url=None, max_bytes=1 << 20, seconds=10.0,
            allowed=frozenset({NPM})):
        return fetch.fetch_document(url or f"https://{NPM}{path}", allowed=allowed,
                                    max_bytes=max_bytes, deadline=time.monotonic() + seconds)

    def test_a_document_is_read_into_memory(self):
        self.registry.serve("/old", b"", 302, {"Location": "/left-pad/1.3.0",
                                               "Content-Length": "0"})
        self.registry.serve("/left-pad/1.3.0", b'{"name": "left-pad"}')
        self.assertEqual(self.doc("/old"), b'{"name": "left-pad"}')
        self.assertEqual(os.listdir(self.dir), [])

    def test_the_same_host_and_scheme_rules(self):
        for url in ("https://evil.example/x", "https://files.pythonhosted.org/x",
                    "http://registry.npmjs.org/x"):
            with self.subTest(url=url):
                with self.assertRaises(fetch.FetchRefused):
                    self.doc(url=url)
        with self.assertRaisesRegex(ValueError, "subset of fetch.HOSTS"):
            self.doc(allowed=frozenset({"test.pypi.org"}))
        self.assertEqual(self.registry.seen, [])

    def test_a_document_over_its_bound_declared_or_streamed(self):
        self.registry.serve("/big", headers={"Content-Length": str(10 ** 9)})
        with self.assertRaisesRegex(fetch.FetchRefused, "larger than"):
            self.doc("/big")
        self.registry.serve("/big", headers={})
        with self.assertRaisesRegex(fetch.FetchRefused, "larger than the 100-byte limit"):
            self.doc("/big", max_bytes=100)

    def test_a_slow_document_is_cut_off_at_the_deadline(self):
        # Declared or not: the watchdog's shut socket reads as the document's end, and what
        # was read by then is not the document. (A file is saved by its hash; this has none.)
        for headers in (None, {}):
            with self.subTest(declared=headers is None):
                self.registry.serve("/slow", BODY * 8, headers=headers, pace=0.2)
                started = time.monotonic()
                with self.assertRaisesRegex(fetch.FetchRefused, "timed out"):
                    self.doc("/slow", seconds=0.3)
                self.assertLess(time.monotonic() - started, 2)

    def test_whatever_is_delivered_after_the_watchdog_fired_is_refused(self):
        # How a shut socket reads depends on the platform (an error here, an early end on CI's
        # 3.14): a result delivered once the deadline's watchdog fired is never trusted.
        self.registry.serve("/x", b"{}")

        def deliver_late(sock, response):
            time.sleep(0.6)
            return b"partial"

        with self.assertRaisesRegex(fetch.FetchRefused, "timed out"):
            fetch._watched(f"https://{NPM}/x", frozenset({NPM}), time.monotonic() + 0.3,
                           deliver_late)

    def test_a_document_shorter_than_declared_is_refused(self):
        self.registry.serve("/short", BODY, headers={"Content-Length": str(len(BODY) + 100)})
        with self.assertRaisesRegex(fetch.FetchRefused, "cut off"):
            self.doc("/short")


class Addresses(FetchCase):
    """Real ``public_address`` here: what a host resolves to decides whether it is contacted."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(fetch, "public_address", _REAL_PUBLIC)
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_host_that_resolves_to_a_private_address_is_never_contacted(self):
        self.registry.serve("/pkg/-/pkg-1.0.0.tgz")
        for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fd00::5",
                        "::ffff:192.168.0.1"):
            with self.subTest(address=address):
                family = socket.AF_INET6 if ":" in address else socket.AF_INET
                self.resolved = [(family, (address, self.registry.port))]
                self.refused("not public")
        self.assertEqual(self.registry.seen, [])

    def test_one_private_address_among_public_ones_is_enough_to_refuse(self):
        self.resolved = [(socket.AF_INET, ("151.101.0.223", 443)),
                         (socket.AF_INET, ("10.0.0.5", 443))]
        self.refused("not public")

    def test_which_addresses_are_public(self):
        for address in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "192.0.2.1",
                        "240.0.0.1", "::1", "::", "fe80::1", "fd00::1", "ff02::1",
                        "4000::1", "5f00::1", "8000::1",     # reserved, yet ``is_global``
                        "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::a00:1", "not an ip"):
            with self.subTest(address=address):
                self.assertFalse(fetch.public_address(address))
        for address in ("104.16.1.34", "151.101.0.223", "2606:4700::6810:122",
                        "64:ff9b::6810:122"):
            with self.subTest(address=address):
                self.assertTrue(fetch.public_address(address))

    def test_a_host_that_does_not_resolve(self):
        self.resolved = []
        self.refused("did not resolve")


class Helpers(unittest.TestCase):
    def test_a_hex_digest_becomes_an_integrity_string_the_fetch_accepts(self):
        sri = fetch.sri_from_hex("sha256", hashlib.sha256(BODY).hexdigest())
        self.assertEqual(fetch.parse_integrity(sri),
                         fetch.Integrity("sha256", hashlib.sha256(BODY).digest()))
        for algorithm, digest in (("sha256", "zz"), ("sha256", "ab" * 31), ("md5", "ab" * 16)):
            with self.subTest(digest=digest):
                with self.assertRaises(fetch.FetchRefused):
                    fetch.sri_from_hex(algorithm, digest)

    def test_a_real_lookup_is_refused_under_the_test_guard(self):
        from diaktoros.config.host_guards import RealNetworkError, test_guard_active
        if not test_guard_active():
            self.skipTest("the test guard is not armed (run through tests/leakguard.py)")
        with self.assertRaises(RealNetworkError):
            fetch._resolve(NPM)


if __name__ == "__main__":
    unittest.main()
