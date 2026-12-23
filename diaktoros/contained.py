"""Fail-closed whole-process bubblewrap launcher with per-run IPC capabilities and size bounds.

``MAX_CAPTURE`` bounds what the parent retains and the caller bounds wall-clock time; neither
bounds memory or disk, because bubblewrap's tmpfs default is half of RAM and a bind mount has no
size at all. A seat that spent its whole turn writing could therefore fill the same host
filesystem that holds the loop's ledger and state (issue #89). Every write surface the seat can
grow is now a named size instead of an inherited default — and the two that have to stay the
host's are named too, below:

* ``/tmp`` is a tmpfs of ``SCRATCH_SIZE``: TMPDIR, ``CARGO_HOME``/``RUSTUP_HOME`` and an
  unwritable checkout's build target.
* A writable ``/work`` is a tmpfs of ``CHECKOUT_SIZE``, which this launcher fills in-namespace
  from a read-only bind of the staged export before the seat starts. The seat needs to write
  there — the reviewer and the fixer build, test and edit in ``/work`` — and no host process
  reads it afterwards: a fixer's push carries file contents through the broker, and
  ``safe_push`` never opens the checkout. The host's export is mounted read-only, so a seat's
  edits cannot reach even the staged copy. An unwritable ``/work`` stays a plain read-only bind
  of that export: an adjudicator's ruling is judgement, not a change.
* The namespace root bubblewrap creates implicitly, and ``--dev``, are remounted read-only: both
  are tmpfs mounts of nobody's chosen size. ``/dev/shm`` is the exception inside ``/dev``: a small
  sized tmpfs of its own (``SHM_SIZE``), writable, because POSIX semaphores and shared memory live
  there and a repository's tests that use ``multiprocessing`` cannot run without it (#297). The
  read-only remount of ``/dev`` leaves that separate mount writable.

Two things stay the host's, and they are the honest limit of an in-namespace fix:

* ``/home/agent`` is a read-write bind of the per-turn host directory, because the host reads what
  the seat wrote there (Hermes state, fixture request logs). A bind mount has no size option.
* ``size=`` bounds tmpfs *data*, not inode metadata (an 8 MiB tmpfs accepts hundreds of thousands
  of empty files), and neither bound covers the host filesystem behind the ``/home/agent`` bind.
  The outer half of this bound belongs on the worker's unit — ``MemoryMax=`` for the RAM-backed
  tmpfs, ``IOWeight=`` or a disk quota for the host bind — not in a user namespace.
"""
from __future__ import annotations

import os
from pathlib import Path
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from . import envnames

MAX_CAPTURE = 256 * 1024
# The only PATH the launch sees: the parent environment is discarded, so bwrap must be here.
LAUNCH_PATH = "/usr/sbin:/usr/bin:/bin"

# Where each ecosystem's host-prefetched dependency cache (``diaktoros.deps``) is mounted, always
# read-only, and the environment that keeps its tool offline. Fixed here, not by the caller: a
# prefetched cache is the only extra host directory a turn may bind. Cargo's own home stays the
# writable scratch ``/tmp/cargo`` (locks, the last-use tracker); only its ``registry`` (index,
# downloaded ``.crate`` files, unpacked sources) comes from the host.
NPM_MOUNT = "/opt/npm-deps"            # npm's cache and each head's install (deps.npm_prefetch)
PYTHON_MOUNT = "/opt/python-deps"      # wheels and each head's install (deps.python_prefetch)
DEPENDENCY_MOUNTS = {"rust": ("registry", "/tmp/cargo/registry"), "npm": ("served", NPM_MOUNT),
                     "python": ("served", PYTHON_MOUNT)}
# Always set, cache or not: the sandbox has no network either way, and cargo's offline mode turns a
# resolver's DNS failure into a plain "not available offline" error.
OFFLINE_ENV = ("CARGO_NET_OFFLINE", "true")
# Named size bounds for the writable mounts above. tmpfs is charged page by page, so these are
# caps and not reservations: a seat that writes nothing costs nothing. ``SCRATCH_SIZE`` holds
# TMPDIR, the cargo and rustup homes and a scratch build target; ``CHECKOUT_SIZE`` holds the
# exported head (at most 100 MiB — ``trusted_fetch._MAX_BYTES``) plus the build output of a turn
# whose wall-clock bound is minutes. Both are orders of magnitude below the host filesystem free
# space they used to be able to consume.
#
# The defaults are sized against what this loop actually builds, not against what a test writes:
# a Rust debug target for the repos it watches is 2.2 GiB (one real workspace) and two other real
# workspaces' are 3.3 GiB and 3.9 GiB, all of which land in ``/work`` because ``CARGO_TARGET_DIR``
# points there. A cap below a real target does not fail loudly — the seat reports "could not
# verify" and every review requests changes, which is the failure the crate cache exists to fix.
# Overrides this resolver refused, so `doctor` can report them: a bound nobody can parse must not
# vanish into an unattended turn's stderr.
IGNORED_SIZE_OVERRIDES: list[tuple[str, str, str]] = []


def _note_ignored_override(name: str, raw: str, why: str) -> None:
    """Record a refusal for ``name``, replacing any earlier one.

    One entry per name, not an ever-growing log: a name that is still broken must not be reported
    twice, and a long-lived supervisor must not accumulate entries for the life of the process.
    """
    IGNORED_SIZE_OVERRIDES[:] = [o for o in IGNORED_SIZE_OVERRIDES if o[0] != name]
    IGNORED_SIZE_OVERRIDES.append((name, raw, why))


def live_ignored_overrides() -> list[tuple[str, str, str]]:
    """The refusals that are still true in *this* environment.

    A refusal matters while the bad value is still set, and stops mattering the moment it is gone:
    a caller that provoked one (a test, a probe, an operator who has since fixed the value) must
    not inherit a permanent failure, and a green install must not stay red for a value that was
    corrected — this record is process-wide and the resolution is read once per process.
    """
    return [o for o in IGNORED_SIZE_OVERRIDES
            if (envnames.get(f"{o[0]}_GIB") or "").strip() == o[1]]


def _size_from_env(name: str, gib: int) -> int:
    """A mount bound, overridable with ``DIAKTOROS_<NAME>_GIB``.

    These are environment settings rather than config keys because the number that matters is a
    property of the *host* — its RAM, and how large a build in the repos it watches grows — not of
    one loop. A value nobody can parse is reported and ignored rather than fatal: a bound that
    cannot be read must not take an unattended loop down.
    """
    raw = (envnames.get(f"{name}_GIB") or "").strip()
    try:
        value = int(raw) if raw else gib
        if not 1 <= value <= 1024:
            raise ValueError("outside 1..1024")
    except ValueError as exc:
        if raw:
            print(f"contained: ignoring DIAKTOROS_{name}_GIB={raw!r} ({exc}); using {gib} GiB",
                  file=sys.stderr)
            _note_ignored_override(name, raw, str(exc))
        value = gib
    return value * 1024 ** 3


SCRATCH_SIZE = _size_from_env("SCRATCH_SIZE", 2)
# /dev/shm (#297): semaphores and shared-memory segments for a seat's tests, not build output.
# Fixed, not an override: it never holds more than a test suite's queues and locks.
SHM_SIZE = 256 * 1024 ** 2
CHECKOUT_SIZE = _size_from_env("CHECKOUT_SIZE", 8)

# The smallest cap that still holds what a seat is told to build: a scoped `cargo test -p <crate>
# --no-run` for the largest crate. Measured on a real workspace's largest crate into a fresh target: 2.4 GiB
# (154 rlibs; deps alone 1.8 GiB). For contrast, a whole-workspace `cargo build` plus
# `cargo test --no-run` is 8.0 GiB, and a mature clone's *accumulated* target reaches tens of GB
# (70 GB and 113 GB measured) — which is why a check that measures a working clone must not treat
# that figure as a seat's build. Rounded up: a floor, not a measurement.
SCOPED_BUILD_FLOOR = 3 * 1024 ** 3

# Where a writable checkout's read-only source export is mounted, and the loader that stages it
# into the sized tmpfs at /work before the seat runs. bubblewrap has no "copy this tree" mount, so
# the copy happens inside the namespace, where it is also charged to the budget it fills. Its
# failure is the shell's: the entry never runs against a half-staged tree.
EXPORT_DIR = "/opt/export"
LOAD_CHECKOUT = f'cp -a {EXPORT_DIR}/. /work/ && exec "$@"'


def _sized_tmpfs(destination: str, size: int) -> list[str]:
    """``--size`` applies to the *next* ``--tmpfs``, so the two options must stay adjacent.

    The ``--tmpfs DEST,size=N`` spelling is not accepted by every bubblewrap build, and one that
    does not know it takes the whole string as the mount point — silently creating a directory
    named ``tmp,size=N`` and no ``/tmp`` at all. The adjacent form fails loudly instead.
    """
    return ["--size", str(size), "--tmpfs", destination]

class OutputLimitExceeded(RuntimeError):
    """The sandbox produced more output than the control plane will retain."""


class ContainmentUnavailable(RuntimeError):
    """No sandbox can start on this host. The turn is refused, never run without one (#16)."""


def unavailable() -> str:
    """Why no sandbox can start here, with the fix, or "" when bubblewrap is present."""
    if sys.platform == 'darwin':
        from . import native_backend
        return native_backend.unavailable()
    if shutil.which("bwrap", path=LAUNCH_PATH) is None:
        return (f"bubblewrap (bwrap) is not installed in {LAUNCH_PATH}, and a turn never runs "
                "without it: install the bubblewrap package, confirm with `hermes dk "
                "selftest`, then `hermes dk retry`")
    return ""


# The bwrap argv below keeps --die-with-parent and --unshare-all for more than containment
# (#1769): run_supervisor.workers' WorkerLifecycle.recover() ends a cancelled lost run once its
# worker PID is gone, which proves the sandbox gone only because bwrap, the worker's direct
# child (contained._run), dies with it and takes the sandbox's PID namespace along.
def command(*, code: Path, venv: Path, runtime: Path, home: Path,
            checkout: Path, rust: Path | None, query: Path, entry: list[str],
            network: bool = False, inference_socket_dir: Path | None = None,
            broker_socket_dir: Path | None = None,
            client_code: Path | None = None,
            checkout_writable: bool = True,
            dependency_caches: dict[str, Path] | None = None,
            review_dir: Path | None = None,
            etc_dir: Path | None = None,
            node: Path | None = None, go: Path | None = None) -> list[str]:
    """Build an allowlisted mount namespace for the *entire* process tree.

    code must be a separately staged, audited, credentialless source snapshot;
    none of these directories may be the user's actual home or source checkout.
    There is deliberately no caller-selectable arbitrary host bind.

    ``node`` is the Node root the runtime file records (``runtime_detect.recorded_node``, #1149),
    bound read-only at ``/opt/node`` with ``/opt/node/bin`` on PATH (#685), the shape of the Rust
    mount. ``None`` mounts nothing, and a seat then has no ``node``. ``rust`` and ``go`` likewise.

    A writable ``checkout`` is never bound into the namespace directly: it is staged into a sized
    tmpfs that the seat cannot grow past, and the old, unbounded ``--bind`` of the host filesystem
    is gone. See the module docstring for what that costs and what it does not cover.
    """
    if network:
        raise ValueError("host networking is forbidden")
    for p in (code, venv, runtime, home, checkout, query, rust, node, go):
        if p and not Path(p).exists():
            raise FileNotFoundError(p)
    if inference_socket_dir is not None:
        socket_dir = Path(inference_socket_dir)
        if not (socket_dir.is_dir() and (socket_dir / 'model.sock').is_socket()):
            raise FileNotFoundError('live inference capability required')
        if list(socket_dir.iterdir()) != [socket_dir / 'model.sock']:
            raise ValueError('inference mount must contain only the capability socket')
    if broker_socket_dir is not None:
        broker_dir = Path(broker_socket_dir)
        if not broker_dir.is_dir() or not (broker_dir / 'broker.sock').is_socket():
            raise FileNotFoundError('live broker capability required')
        if set(broker_dir.iterdir()) != {broker_dir / 'broker.sock'}:
            raise ValueError('broker mount must contain only the capability socket')
    if review_dir is not None:
        review = Path(review_dir)
        diff = review / 'pr.diff'
        if (review.is_symlink() or not review.is_dir() or diff.is_symlink()
                or not diff.is_file() or list(review.iterdir()) != [diff]):
            raise ValueError('review mount must contain only the staged pr.diff')
    etc_binds = []
    if etc_dir is not None:
        # The sandbox's /etc is a host-written directory (#240), never any part of the host's: the
        # user and group entry for the sandbox's own uid, and an empty mount point the host's
        # /etc/alternatives symlink farm is bound onto below. Without a user entry the uid has no
        # name, and pwd.getpwuid — this repo's test bootstrap, getpass, some build tools — fails.
        etc = Path(etc_dir)
        entries = {etc / "passwd", etc / "group", etc / "alternatives"}
        if (etc.is_symlink() or not etc.is_dir() or set(etc.iterdir()) != entries
                or any(etc_file.is_symlink() or not etc_file.is_file()
                       for etc_file in (etc / "passwd", etc / "group"))
                or (etc / "alternatives").is_symlink() or not (etc / "alternatives").is_dir()
                or any((etc / "alternatives").iterdir())):
            raise ValueError("the sandbox /etc must hold only the staged user and group entries "
                             "and an empty alternatives mount point")
        etc_binds = ["--ro-bind", str(etc), "/etc"]
    if client_code is not None and not (Path(client_code) / 'diaktoros/broker_client.py').is_file():
        raise FileNotFoundError('staged broker client required')
    dependency_binds = []
    for ecosystem, cache in sorted((dependency_caches or {}).items()):
        if ecosystem not in DEPENDENCY_MOUNTS:
            raise ValueError(f'no dependency mount for {ecosystem!r}')
        subdir, target = DEPENDENCY_MOUNTS[ecosystem]
        source = Path(cache) / subdir
        if source.is_symlink() or not source.is_dir():
            raise FileNotFoundError(f'{ecosystem} dependency cache missing')
        dependency_binds += ["--ro-bind", str(source), target]
    # The venv's interpreter symlinks point at the runtime's absolute host path, so the
    # runtime is mounted at that same path; its ancestors are empty directories.
    runtime_parents = [arg for parent in reversed(Path(runtime).parents[:-1])
                       for arg in ("--dir", str(parent))]
    if checkout_writable:
        # The seat's tree is a tmpfs it cannot outgrow, filled by LOAD_CHECKOUT from a read-only
        # bind of the staged export: edits and build output are charged to CHECKOUT_SIZE and reach
        # neither the host filesystem nor the export the host staged.
        checkout_mount = [*_sized_tmpfs("/work", CHECKOUT_SIZE),
                          "--ro-bind", str(checkout), EXPORT_DIR]
        target_mount = []
    else:
        checkout_mount = ["--ro-bind", str(checkout), "/work"]
        # A read-only seat still builds: the adjudicator verifies a PR it must not modify. Its tree
        # stays a read-only bind, so the build target gets a sized writable mount of its own — the
        # 2 GiB scratch cannot hold a real Rust build, and pointing CARGO_TARGET_DIR into the
        # read-only tree fails outright. This adds no writable path to the checkout itself.
        target_mount = _sized_tmpfs("/target", CHECKOUT_SIZE)
    mounts = ["bwrap", "--unshare-all", "--die-with-parent", "--new-session",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/bin", "/bin",
            "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
            # Debian/Ubuntu resolve cc, c++ and friends through /etc/alternatives;
            # without it Rust cannot link. It holds only symlinks.
            *etc_binds,
            "--ro-bind-try", "/etc/alternatives", "/etc/alternatives",
            "--proc", "/proc", "--dev", "/dev", *_sized_tmpfs("/dev/shm", SHM_SIZE),
            *_sized_tmpfs("/tmp", SCRATCH_SIZE),
            "--dir", "/opt", *runtime_parents,
            "--ro-bind", str(runtime), str(runtime),
            "--ro-bind", str(venv), "/opt/venv",
            "--ro-bind", str(code), "/opt/code",
            *_toolchain_binds(rust, node, go),
            "--bind", str(home), "/home/agent",
            *checkout_mount,
            *target_mount,
            "--ro-bind", str(query), "/opt/query",
            # After the /tmp tmpfs above, so the read-only cache sits inside it.
            *dependency_binds]
    if inference_socket_dir is not None:
        mounts += ["--dir", "/opt/inference", "--ro-bind", str(Path(inference_socket_dir)), "/opt/inference"]
    if broker_socket_dir is not None:
        mounts += ["--dir", "/run", "--dir", "/run/review-loop",
                   "--ro-bind", str(Path(broker_socket_dir)), BROKER_MOUNT]
    if client_code is not None:
        mounts += ["--ro-bind", str(Path(client_code)), "/opt/client"]
    if review_dir is not None:
        # Read-only and outside /work: the diff is something to read, never something to push.
        # Mounted before the remount-ro below, which seals the root and /dev.
        mounts += ["--ro-bind", str(Path(review_dir)), "/opt/review"]
    # Last, after every mount point above exists: the root and /dev are tmpfs mounts of no chosen
    # size, and the seat has no business writing to either (its scratch lives in /tmp, /work and
    # /home/agent). Nothing after this creates a directory.
    mounts += ["--remount-ro", "/", "--remount-ro", "/dev"]
    launch = ["/bin/sh", "-c", LOAD_CHECKOUT, "sh", *entry] if checkout_writable else list(entry)
    return mounts + [
            "--setenv", "HOME", "/home/agent", "--setenv", "HERMES_HOME", "/home/agent",
            "--setenv", "PYTHONPATH", "/opt/code:/opt/client" if client_code else "/opt/code", "--setenv", "CARGO_HOME", "/tmp/cargo",
            "--setenv", "RUSTUP_HOME", "/tmp/rustup", "--setenv", "CARGO_TARGET_DIR",
            "/work/target" if checkout_writable else "/target",
            "--setenv", "TMPDIR", "/tmp", "--setenv", "PATH",
            _sandbox_path(rust, node, go), *(GO_ENV if go else []),
            "--setenv", "GIT_CONFIG_GLOBAL", "/dev/null", "--setenv", "GIT_CONFIG_SYSTEM", "/dev/null",
            "--setenv", "GIT_TERMINAL_PROMPT", "0", "--setenv", "USER", SANDBOX_USER,
            "--setenv", "LOGNAME", SANDBOX_USER, "--setenv", *OFFLINE_ENV, "--chdir", "/work",
            "--", *launch]


# Where the broker's private socket directory appears in the sandbox. Every client connects to
# BROKER_MOUNT + "/broker.sock"; the two shipped clients are stdlib-only and repeat the literal,
# and tests/test_broker_ipc.py pins them to this value.
BROKER_MOUNT = "/run/review-loop/broker"
SANDBOX_USER = "agent"
NODE_MOUNT = "/opt/node"
# The toolchain the runtime file records (``runtime_detect.recorded_rust``), bound read-only here.
# None recorded mounts nothing and leaves its bin off PATH. That is not "no cargo": /usr/bin and
# /opt/venv/bin stay on PATH; ``deps.seat_tools`` asks the sandbox what they hold.
RUST_MOUNT = "/opt/rust"


GO_MOUNT = "/opt/go"
# Go in a sandbox with no network: its caches live in the /tmp scratch, it never downloads a module
# (GOPROXY=off) or another toolchain (GOTOOLCHAIN=local), and it runs no telemetry. So `go build`
# and `go test` work for the standard library and a vendored tree; ``toolchain_notes`` tells
# the seat about the rest.
GO_ENV = [arg for name, value in (("GOPATH", "/tmp/go"), ("GOCACHE", "/tmp/go-build"),
                                  ("GOPROXY", "off"), ("GOTOOLCHAIN", "local"),
                                  ("GOTELEMETRY", "off"))
          for arg in ("--setenv", name, value)]


def _toolchains(rust, node, go) -> list[tuple[str, str]]:
    """``(host root, mount point)`` for each optional runtime that is recorded, in PATH order."""
    return [(str(root), mount) for root, mount in
            ((rust, RUST_MOUNT), (node, NODE_MOUNT), (go, GO_MOUNT)) if root]


def _toolchain_binds(rust, node, go) -> list[str]:
    return [arg for root, mount in _toolchains(rust, node, go)
            for arg in ("--ro-bind", root, mount)]


def _sandbox_path(rust, node, go=None) -> str:
    """A seat's PATH: the venv, then each optional toolchain that is mounted, then the system."""
    return ":".join(["/opt/venv/bin", *(mount + "/bin" for _, mount in _toolchains(rust, node, go)),
                     "/usr/bin", "/bin"])


def write_etc(directory: Path, uid: int | None = None, gid: int | None = None) -> Path:
    """Write the sandbox's whole ``/etc`` (#240): ``passwd`` and ``group`` with one entry each, for
    the uid and gid the sandbox runs as (bubblewrap keeps the host's), named ``agent`` with
    ``/home/agent``, and an empty ``alternatives`` mount point. Nothing is copied from the host.
    Returns ``directory``."""
    uid = os.getuid() if uid is None else uid
    gid = os.getgid() if gid is None else gid
    directory = Path(directory)
    (directory / "passwd").write_text(
        f"{SANDBOX_USER}:x:{uid}:{gid}:review-loop seat:/home/agent:/bin/sh\n")
    (directory / "group").write_text(f"{SANDBOX_USER}:x:{gid}:\n")
    for name in ("passwd", "group"):
        (directory / name).chmod(0o444)
    (directory / "alternatives").mkdir(mode=0o555)
    return directory


class Stopped(Exception):
    """The caller's ``stop`` event was set: the sandbox's process group was killed (#1148).
    ``output`` and ``stderr`` are what it printed before, like a ``TimeoutExpired``'s."""

    def __init__(self, output: bytes = b"", stderr: bytes = b""):
        super().__init__("stopped by the caller")
        self.output, self.stderr = output, stderr


# How often a running sandbox checks its caller's ``stop`` event (#1148).
STOP_POLL_S = 1.0


def run(*, timeout: int = 180, **kwargs) -> subprocess.CompletedProcess:
    # Refused by name before anything is staged or started (#16), not left to a bare
    # FileNotFoundError from Popen.
    missing = unavailable()
    if missing:
        raise ContainmentUnavailable(missing)
    if sys.platform == 'darwin':
        from . import native_backend
        return native_backend.run(timeout=timeout, **kwargs)
    # Each launch gets its own /etc (#240), written fresh and removed with the run.
    with tempfile.TemporaryDirectory(prefix="rl-etc-") as etc:
        return _run(timeout=timeout, etc_dir=write_etc(Path(etc)), **kwargs)


def _run(*, timeout: int, stop=None, stdin: bytes | None = None,
         **kwargs) -> subprocess.CompletedProcess:
    """``stop``, when given, is a ``threading.Event``: once set, the sandbox's process group is
    killed exactly as at the deadline and ``Stopped`` is raised (an operator's cancel, #1148).
    ``stdin``: bytes the sandboxed command reads on its standard input (a change proof's key,
    #2865); without, it inherits the host's, as before."""
    # Parent environment is discarded, not merely filtered by a fragile denylist.
    home = str(Path(kwargs["home"]).resolve(strict=True))
    argv = command(**kwargs)
    return capture(argv, env={"PATH": LAUNCH_PATH, "HOME": home, "HERMES_HOME": home},
                   timeout=timeout, stop=stop, stdin=stdin)


def capture(argv: list[str], *, env: dict[str, str], timeout: int,
            cwd: Path | None = None, stop=None,
            stdin: bytes | None = None) -> subprocess.CompletedProcess:
    """Capture an already-contained command; this function supplies no sandbox. ``stdin`` is
    written to a pipe and closed before any output is read: it must fit the pipe (a key does)."""
    process = subprocess.Popen(argv, env=env, cwd=cwd, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, start_new_session=True,
                               stdin=None if stdin is None else subprocess.PIPE)
    if stdin is not None:
        try:
            process.stdin.write(stdin)
        except BrokenPipeError:     # it exited without reading: its output says why
            pass
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass
    return capture_process(process, argv=argv, timeout=timeout, stop=stop)


def capture_process(process: subprocess.Popen, *, argv: list[str], timeout: int,
                    stop=None, abort=None) -> subprocess.CompletedProcess:
    """Keep shared bounds; a native guardian supplies its own verified abort."""
    output = {"stdout": bytearray(), "stderr": bytearray()}
    deadline = time.monotonic() + timeout
    try:
        with selectors.DefaultSelector() as selector:
            for name, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
                selector.register(stream, selectors.EVENT_READ, name)
            while selector.get_map():
                if stop is not None and stop.is_set():
                    raise Stopped(bytes(output["stdout"]), bytes(output["stderr"]))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout, bytes(output["stdout"]),
                                                    bytes(output["stderr"]))
                wait = remaining if stop is None else min(remaining, STOP_POLL_S)
                for key, _ in selector.select(wait):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    data = output[key.data]
                    if len(data) + len(chunk) > MAX_CAPTURE:
                        raise OutputLimitExceeded(f"sandbox {key.data} exceeded {MAX_CAPTURE} bytes")
                    data.extend(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # What the sandbox printed before the kill goes with it: a budget-killed turn is the
            # one whose last output the operator needs most.
            raise subprocess.TimeoutExpired(argv, timeout, bytes(output["stdout"]),
                                            bytes(output["stderr"]))
        while process.poll() is None:
            if stop is not None and stop.is_set():
                raise Stopped(bytes(output["stdout"]), bytes(output["stderr"]))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout, bytes(output["stdout"]),
                                                bytes(output["stderr"]))
            try:
                process.wait(timeout=remaining if stop is None else min(remaining, STOP_POLL_S))
            except subprocess.TimeoutExpired:
                continue
        return subprocess.CompletedProcess(argv, process.returncode,
                                           output["stdout"].decode(errors="replace"),
                                           output["stderr"].decode(errors="replace"))
    except BaseException:
        if abort is not None:
            abort()
            raise
        # The parent may have exited while descendants still hold the pipes.
        # Kill the isolated process group even when the direct child is gone.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        raise
    finally:
        process.stdout.close()
        process.stderr.close()
