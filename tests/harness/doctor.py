"""``doctor``: a correct installation passes, and says nothing it cannot prove."""

from __future__ import annotations

from .fixture import *  # noqa: F403 - the shared harness namespace


def doctor_parser():
    """The real CLI tree, so `doctor` is exercised through the argparse wiring users get."""
    import argparse

    from diaktoros import cli

    fake = FakeCtx()
    cli.register_cli(fake)
    parser = argparse.ArgumentParser(prog="hermes dk")
    fake.setup(parser)
    return parser


def run_doctor_cli(*argv) -> tuple[int, str]:
    """Any `hermes dk` command, in-process, with its output."""
    parsed = doctor_parser().parse_args(list(argv))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = parsed.func(parsed)
    return rc, buf.getvalue()


def run_doctor(*argv) -> tuple[int, str]:
    parsed = doctor_parser().parse_args(["doctor", *argv])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = parsed.func(parsed)
    return rc, buf.getvalue()


def pinned_host_memory():
    """A host with room to spare, whatever machine the suite is running on.

    The sandbox caps are compared against the host's memory, so a small runner (CI's has ~7 GiB
    against caps of 10 GiB) would fail "a correct install passes" — and every other preflight that
    asserts doctor exits 0 — for a reason that has nothing to do with any fixture here. Pin it once,
    at module scope, where every section inherits it; the caps-vs-memory section overrides it
    locally on purpose.
    """
    return 256 * 1024 ** 3, 256 * 1024 ** 3


from diaktoros import doctor as _doctor_module  # noqa: E402 - the object the harness namespace re-exports
from diaktoros.doctor import hook_checks  # noqa: E402
from diaktoros.cli import lifecycle as cli_lifecycle  # noqa: E402

_doctor_module._host_memory = pinned_host_memory
# #556: /work is not a git checkout here; pin an installed commit (the stub answers "identical").
_doctor_module.installed_commit = lambda: "a" * 40


def loop_file() -> pathlib.Path:
    return LOOPS_DIR / "widgets.json"


def load_loop() -> dict:
    return json.loads(loop_file().read_text())


def save_loop(cfg: dict) -> None:
    loop_file().write_text(json.dumps(cfg, indent=2))


def edit_loop(**keys) -> dict:
    cfg = load_loop()
    cfg.update(keys)
    save_loop(cfg)
    return cfg


def profile_env(profile: str) -> pathlib.Path:
    return TMP / "hermes-home" / "profiles" / profile / ".env"


# The doctor runtime file's lifetime is owned by ``group_doctor``: ``install_doctor_fixture``
# stashes every path ``doctor_runtime_fixture`` creates here, and the group's last act removes
# them — later groups (gates, observer) rely on there being no runtime file (an eligible gate
# then holds, fail closed). See ``install_doctor_fixture``.
_runtime_added: list[pathlib.Path] = []


def install_watchdog_state(loop: dict) -> None:
    """A loop whose watchdog swept once, just now: the install a healthy host looks like.

    ``check_watchdog_last_run`` (#67) reads ``state/watchdog.json``'s ``last_run`` and fails
    when the watchdog has been gone longer than 2× its schedule — a freshly-init'ed loop that
    has never swept reports it ``unknown``, which is not what a *correct installation* looks
    like. The documented order is doctor → selftest → arm (init creates hooks paused and nothing
    has swept yet), so ``group_doctor``'s "a correct install passes" scenario — and its
    ``--strict`` sibling, where an unknown is a failure — must install the one fact only a real
    sweep stamps. Every other scenario calls ``install_doctor_fixture`` without it and sees the
    never-swept state, so ``check_watchdog_last_run``'s unknown path stays covered end to end.
    """
    from diaktoros import state as state_mod, config as config_mod
    from diaktoros.util import now_iso
    st = state_mod.state_for(loop)
    watch = st.watch()
    watch["last_run"] = now_iso()
    st.watch_save(watch)
    # This helper is the one place that writes state, so it is also the one place that may
    # create the state dir it writes into. The preflight itself must stay read-only.
    config_mod.state_dir(loop).mkdir(parents=True, exist_ok=True)


def install_backup_state() -> pathlib.Path:
    """A host that backed up just now: one archive in the Hermes home's ``backups/``.

    ``backup:fresh`` (#1081) warns when no ``hermes dk backup`` archive there is recent, so a
    *correct installation* — one every check verifies, including ``--strict`` — has taken one.
    The check looks at the file's name suffix, size and mtime, never inside it, so the file only
    needs to be there. ``reset()`` does not clear it, so every call re-stamps it as written now.
    """
    path = HOME / "backups" / "diaktoros-backup-fixture.tar.gz"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"archive")
    os.utime(path, None)
    return path


def install_doctor_fixture() -> dict:
    """A complete, correct installation — down to the pieces `reset()` does not build.

    `reset()` gives the loop, the clone and the three routes. The parts doctor exists to check
    beyond those are built here explicitly: the two profile homes (with the GH_TOKEN a seat
    pushes with, and the model doctor resolves as that profile), owner-only PAT files, the cron
    shim pinned to *this* plugin install, the scheduler's job store, two repo hooks pointing
    at this loop's own gateway, and the gate shims in each serving profile's scripts/.
    """
    from diaktoros import cli, config

    reset(prs={})
    cfg = load_loop()
    cfg["seats"]["reviewer"]["login"] = REVIEWER
    save_loop(cfg)
    edit_subs(lambda subs: subs["widgets-breach"].update(script="gate_adjudicator.py"))
    for profile in ("reviewer-profile", "fixer-profile"):
        home = TMP / "hermes-home" / "profiles" / profile
        home.mkdir(parents=True, exist_ok=True)
        (home / ".env").write_text("DISCORD_BOT_TOKEN=unused\nDISCORD_HOME_CHANNEL=0\n"
                                   "GH_TOKEN=unused\n")
    write_seat_models()
    for pat in (TMP / "rev.pat", TMP / "fix.pat", READ_PAT):
        pat.chmod(0o600)
    scripts = TMP / "hermes-home" / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    (scripts / cli.SHIM_NAME).write_text(cli.SHIM.format(watchdog=ROOT / "scripts" / "watchdog.py"))
    cron = TMP / "hermes-home" / "cron"
    cron.mkdir(parents=True, exist_ok=True)
    (cron / "jobs.json").write_text(json.dumps({"jobs": [{
        "id": "watchdog-job", "name": cli_lifecycle.watchdog_job_name({"id": "widgets"}),
        "script": cli.SHIM_NAME, "no_agent": True, "enabled": True, "state": "scheduled",
        "schedule": {"kind": "interval", "minutes": 15},
        "schedule_display": "every 15m", "next_run_at": PAST, "deliver": "local"}]}))
    DATA["world"]["hooks"] = [
        {"id": 41, "active": True, "events": ["pull_request"],
         "config": {"url": f"{HOST}/p/reviewer-profile/webhooks/widgets-review",
                    "content_type": "json"}},
        {"id": 42, "active": True, "events": ["pull_request_review"],
         "config": {"url": f"{HOST}/p/fixer-profile/webhooks/widgets-fix",
                    "content_type": "json"}},
    ]
    save_world()
    # The gate shims the gateway runs from each serving profile's scripts/ (issue #105).
    from diaktoros.gate import shims as gate_shims
    gate_shims.install(config.load_id("widgets"))
    loop = config.load_id("widgets")
    # #67's two checks belong to "a complete, correct installation": a healthy host has a watchdog
    # that swept once (state/watchdog.json's ``last_run``) and a runtime file whose
    # source/venv/runtime/rust all exist. So the fixture installs both, and every scenario that
    # only perturbs one *other* thing sees them verified. The watchdog stamp is just state (harmless
    # to later groups), but ``doctor_runtime_fixture``'s file is NOT: later groups (gates, observer)
    # rely on there being no runtime file — an eligible gate then holds, fail closed. So its paths
    # are stashed in ``_runtime_added`` and removed at the end of ``group_doctor`` (the one place
    # that owns the doctor runtime's lifetime). The ``--offline`` "two checks undecided" and the
    # never-swept/strict paths still call ``install_watchdog_state``/``doctor_runtime_fixture``
    # explicitly where they need to re-shape or re-remove that state.
    install_watchdog_state(loop)
    install_backup_state()
    _runtime_added.extend(doctor_runtime_fixture())
    return loop


def _have(module: str) -> bool:
    """Is ``module`` importable here? ``find_spec`` raises for a dotted name whose parent is
    missing (and ValueError for a module cached as None), which is not the same answer as "not
    installed" — a reader-less CI image would crash the group instead of being reported."""
    import importlib.util
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def seat_config_style() -> str:
    """``yaml`` or ``json``: what ``write_seat_models`` can hand this interpreter's resolver.

    Seat models are read by a child process running this interpreter, so a reader-less one (a
    stdlib-only CI image) can only be given JSON. Naming the style keeps that difference visible:
    JSON-mode coverage is not YAML-mode coverage, which is how #46 hid.
    """
    return "yaml" if any(_have(m) for m in ("yaml", "ruamel.yaml")) else "json"


def write_seat_models() -> list[pathlib.Path]:
    """Give every seat profile — and the runtime home — a model a resolver can report.

    doctor resolves a seat's model by running Hermes *as that profile*, so a profile home without a
    ``model.provider`` is a real failure wherever Hermes is importable — which is every installed
    machine, and not the interpreter a stdlib-only CI image hands you. A fixture that omits it is
    "a complete installation" only in the one mode no user runs.

    The document is real YAML (comments, block mappings) whenever this interpreter can read YAML:
    a profile's config.yaml looks like that on every machine a user has. Returns the paths it
    created, for the caller to remove.
    """
    home = TMP / "hermes-home"
    if seat_config_style() == "yaml":
        model = ("# the profile's config, as Hermes writes it\nmodel:\n"
                 "  default: test-model\n  provider: openrouter\n"
                 "platforms:\n  webhook:\n    extra:\n      rate_limit: 120\n")
    else:
        model = json.dumps({"model": {"default": "test-model", "provider": "openrouter"},
                            "platforms": {"webhook": {"extra": {"rate_limit": 120}}}}) + "\n"
    added = []
    for profile in ("reviewer-profile", "fixer-profile"):
        profile_home = home / "profiles" / profile
        profile_home.mkdir(parents=True, exist_ok=True)
        (profile_home / "config.yaml").write_text(model)
    if not (home / "config.yaml").exists():
        (home / "config.yaml").write_text(model)
        added.append(home / "config.yaml")
    return added


def resolver_venv(dest: pathlib.Path) -> str:
    """A venv whose child can import the YAML readers this interpreter has — and nothing else.

    A bare ``bin/python`` symlink is not a venv — no ``pyvenv.cfg``, no ``site-packages`` — so the
    child resolves its base interpreter's modules instead, and that is where a YAML reader is
    missing in the first place (#46). Without this the whole doctor group runs the resolver in a
    library-less child, where only JSON profile configs can ever pass. Linking the whole
    site-packages would also make a *real* Hermes importable inside the child, which the groups
    that simulate a broken install rely on not happening.
    """
    import sysconfig
    (dest / "bin").mkdir(parents=True, exist_ok=True)
    (dest / "bin" / "hermes").write_text("")   # the seat turn runs it; runtime:venv wants it (#787)
    python = dest / "bin" / "python"
    if not python.exists():
        python.symlink_to(sys.executable)
    (dest / "pyvenv.cfg").write_text(f"home = {pathlib.Path(sys.executable).parent}\n"
                                     "include-system-site-packages = false\n"
                                     f"version = {sys.version.split()[0]}\n")
    packages = dest / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    packages.mkdir(parents=True, exist_ok=True)
    # Every directory this interpreter resolves modules from, not just ``purelib``: distributions
    # put PyYAML in platlib (Fedora: /usr/lib64/…), and a PYTHONPATH'd Hermes install venv puts its
    # site-packages on ``sys.path`` and nowhere else — scanning only the sysconfig/site dirs linked
    # nothing there, so doctor reported "no YAML library" under a Hermes profile while CI (yaml in
    # purelib) stayed green. ``sys.path`` is the running process's own resolution path.
    import site
    sources = [sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"],
               *site.getsitepackages(), *sys.path]
    for source in dict.fromkeys(pathlib.Path(path) for path in sources):
        if not source.is_dir():
            continue
        for entry in source.iterdir():
            if entry.name.split(".")[0] in ("yaml", "ruamel") or entry.name.startswith("_yaml"):
                link = packages / entry.name
                if not link.exists():
                    link.symlink_to(entry)
    return str(dest)


# The functions doctor's describe step asks the runtime's Hermes (seat_model.HERMES_WIRE_FUNCTIONS),
# as a miniature: this fixture's profiles use built-in providers only. A runtime `source` without
# Hermes is a held turn, and doctor now says so (#118); the pinned Hermes's own answers are
# checked by tests/test_seat_models.py HermesAgreement.
FAKE_HERMES_SOURCE = {
    "hermes_cli/__init__.py": "",
    "hermes_cli/runtime_provider.py": (
        "def _parse_api_mode(raw):\n"
        "    mode = str(raw or '').strip().lower()\n"
        "    return mode if mode in ('chat_completions', 'codex_responses', 'anthropic_messages') else None\n"
        "def _detect_api_mode_for_url(base_url):\n"
        "    from urllib.parse import urlsplit\n"
        "    parts = urlsplit((base_url or '').strip().lower())\n"
        "    if parts.hostname == 'api.anthropic.com' or parts.path.rstrip('/').endswith('/anthropic'):\n"
        "        return 'anthropic_messages'\n"
        "    return None\n"),
    "hermes_cli/runtime_provider_custom.py": (
        "def get_secret_str(name, default=''):\n"
        "    raise AssertionError('doctor must never read a secret')\n"
        "def _get_named_custom_provider(requested):\n"
        "    return None\n"
        "def _opencode_family_for_custom(requested, base_url):\n"
        "    return None\n"),
    "hermes_cli/models.py": ("def opencode_model_api_mode(family, model):\n"
                             "    return 'chat_completions'\n"),
    "hermes_cli/auth.py": ("def resolve_provider(requested=None, **_):\n"
                           "    name = (requested or 'auto').strip().lower()\n"
                           "    if name in ('openrouter', 'nous', 'anthropic', 'custom'):\n"
                           "        return name\n"
                           "    raise ValueError('Unknown provider ' + name)\n"),
}


def fake_hermes_source() -> str:
    root = TMP / "hermes-source"
    for name, body in FAKE_HERMES_SOURCE.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(body)
    # #67's ``runtime:source`` checks the install shape a worker actually mounts: a hermes-agent
    # Git checkout with run_agent.py at the top. A bare module tree passes ``load_runtime`` but
    # would fail ``runtime:source``'s shape check, so the fixture must be a checkout like any
    # real install.
    (root / "run_agent.py").write_text("")
    if not (root / ".git").exists():
        # #924: doctor asks Git whether run_agent.py is in HEAD, so the fixture is a real
        # repository with it committed (turns snapshot HEAD, never the working tree).
        import subprocess
        env = {"PATH": "/usr/bin:/bin", "HOME": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for args in (["init", "-q"], ["add", "run_agent.py"], ["commit", "-q", "-m", "fixture"]):
            subprocess.run(["/usr/bin/git", "-C", str(root), *args], check=True, env=env,
                           capture_output=True)
    return str(root)


# The operator's own home as it was *before* this group pinned a fake one (#690), so a check can
# still digest what must not move.
_real_home_at_entry: str | None = None


def _outside_tmp(path: pathlib.Path) -> str:
    """Why writing ``path`` would escape this run's temp root — the harness's only writable world.

    The harness's fixtures may create a whole fake host (homes, toolchains, state) — inside ``TMP``.
    Anything outside it belongs to the operator, and a test that writes there is a bug whether or
    not it notices: #690 wrote a stub Node over the live ``~/.hermes/node/bin/node``.
    """
    resolved = pathlib.Path(path).resolve()
    root = pathlib.Path(TMP).resolve()
    if resolved != root and root not in resolved.parents:
        return f"{resolved} is outside the harness temp root {root}"
    return ""


def inside_tmp(path: pathlib.Path) -> pathlib.Path:
    """``path`` when it lies inside ``TMP``, else an ``AssertionError``: the write guard fixtures use."""
    outside = _outside_tmp(path)
    if outside:
        raise AssertionError(f"harness fixture would write outside its sandbox: {outside}")
    return path


def fixture_path(*parts: str) -> pathlib.Path:
    """A path inside ``TMP``, refused by the same guard. The name a fixture writes through."""
    return inside_tmp(pathlib.Path(TMP, *parts))


# The fake operator home: every host path the checks under test read as "the operator's" is
# resolved inside here, and the fixtures that need a host build it here (#690).
OPERATOR_HOME = fixture_path("operator-home")


@contextlib.contextmanager
def fake_operator_home():
    """Pin ``HERMES_REAL_HOME`` at a home inside ``TMP`` for the duration, and restore it after.

    ``runtime_detect._real_home()`` resolves the host Node through that variable, and a Hermes-run
    shell exports it naming the operator's live home (a profile-run gateway points ``HOME`` at the
    profile instead, so the plugin needs the real one). A fixture that needs a host Node must
    therefore pin the variable to a home *it* owns rather than write wherever it happens to point
    — #690 replaced the operator's real Node with a stub that way.
    """
    global _real_home_at_entry
    OPERATOR_HOME.mkdir(parents=True, exist_ok=True)
    _real_home_at_entry = os.environ.get("HERMES_REAL_HOME")
    os.environ["HERMES_REAL_HOME"] = str(OPERATOR_HOME)
    try:
        yield OPERATOR_HOME
    finally:
        if _real_home_at_entry is None:
            os.environ.pop("HERMES_REAL_HOME", None)
        else:
            os.environ["HERMES_REAL_HOME"] = _real_home_at_entry
        _real_home_at_entry = None


def operator_home_node() -> list[pathlib.Path]:
    """The operator's own ``node`` paths — the real binary and the ``~/.local/bin`` link into it.

    Named from the home as it stood before the pin, never from the pinned fake: these are the paths
    a fixture that escapes the temp root would damage.
    """
    raw = _real_home_at_entry or os.environ.get("DIAKTOROS_TEST_USER_HOME") or ""
    if not raw:
        return []
    home = pathlib.Path(raw)
    return [home / ".hermes" / "node" / "bin" / "node", home / ".local" / "bin" / "node"]


def binary_digest(path: pathlib.Path) -> str:
    """``size:sha256`` of a file, or ``absent`` — a before/after digest of what must not move."""
    import hashlib
    try:
        data = path.read_bytes()
    except OSError:
        return "absent"
    return f"{len(data)}:{hashlib.sha256(data).hexdigest()[:16]}"


def doctor_runtime_fixture() -> list[pathlib.Path]:
    """A runtime file whose "Hermes" is this interpreter, and a provider in each seat profile.

    Returns the paths it created, for the caller to remove: later groups rely on there being no
    runtime file (eligible gates then hold, fail closed).
    """
    home = TMP / "hermes-home"
    venv = TMP / "doctor-venv"
    rust = TMP / "doctor-rust"
    (rust / "bin").mkdir(parents=True, exist_ok=True)
    # #67's ``runtime:rust`` checks for the toolchain's cargo: a Rust toolchain dir, not the
    # Python install root. Give it one so the fixture is a complete, correct installation.
    # ``runtime:rust:seat`` (#2841) asks a seat's sandbox which cargo and rustc it runs, so the
    # fixture's toolchain is a pair that runs.
    for tool in ("cargo", "rustc"):
        (rust / "bin" / tool).write_text(f"#!/bin/sh\necho '{tool} 1.81.0'\n")
        (rust / "bin" / tool).chmod(0o755)
    # #685's ``runtime:node`` reports the host Node; a complete install has one (the absent case
    # is a reported skip, pinned in tests/test_node_runtime.py). The host here is the fake operator
    # home ``fake_operator_home`` pins — the check resolves it through ``HERMES_REAL_HOME``, and the
    # stub goes under the temp root whatever that variable names (#690: writing at
    # ``$HERMES_REAL_HOME/.hermes/node/bin/node`` put it over the operator's live Node). The
    # runtime file records it, as ``setup`` does: seats get only a recorded Node (#1149).
    node = inside_tmp(OPERATOR_HOME / ".hermes" / "node" / "bin" / "node")
    node.parent.mkdir(parents=True, exist_ok=True)
    node.write_text("#!/bin/sh\necho v22.0.0\n")
    node.chmod(0o755)
    # ``runtime:go`` (the toolchain registry): a complete install records a Go root too; none
    # recorded is a reported skip, pinned in tests/test_toolchains.py.
    go = TMP / "doctor-go"
    (go / "bin").mkdir(parents=True, exist_ok=True)
    # ``runtime:go`` is verified by running ``go version`` in a seat's sandbox, so the
    # fixture's go answers it.
    (go / "bin" / "go").write_text("#!/bin/sh\necho 'go version go1.23.4 linux/amd64'\n")
    (go / "bin" / "go").chmod(0o755)
    (go / "VERSION").write_text("go1.23.4\n")      # a Go distribution's top-level marker
    runtime = home / "diaktoros-runtime.json"
    runtime.write_text(json.dumps({"source": fake_hermes_source(), "venv": resolver_venv(venv),
                                   "runtime": str(TMP), "rust": str(rust),
                                   "node": str(node.parent.parent), "go": str(go)}))
    runtime.chmod(0o600)
    return [runtime, node] + write_seat_models()


def edit_subs(mutate) -> dict:
    subs = json.loads(SUBS.read_text())
    mutate(subs)
    SUBS.write_text(json.dumps(subs, indent=2))
    return subs


def tree_digest(root: pathlib.Path) -> str:
    """A digest of every path under `root` with its size and mtime: a preflight that wrote
    anything changes it. A digest rather than the tree itself, so a passing check stays a
    one-line line of output."""
    lines = []
    for path in sorted(root.rglob("*")):
        try:
            stat = path.stat()
        except OSError:
            continue
        lines.append(f"{path}:{stat.st_size}:{stat.st_mtime_ns}")
    body = "\n".join(lines).encode()
    return f"{len(lines)} entries, sha256 {hashlib.sha256(body).hexdigest()[:16]}"


def doctor_summary(out: str, loop_id: str) -> dict | None:
    """The counts on ``report()``'s summary line, by name rather than by position (#150).

    ``report()`` inserts ``, N skipped`` before ``(of M checks)`` when a check was skipped, so a
    pattern that needs "unknown (of M checks)" adjacent misses a real summary line.
    """
    import re
    line = re.search(rf"^{re.escape(loop_id)}: (.*\(of \d+ checks\))$", out, re.M)
    if not line:
        return None
    counts = {name: int(n) for n, name in
              re.findall(r"(\d+) (verified|failed|unknown|skipped)\b", line.group(1))}
    if not {"verified", "failed", "unknown"} <= counts.keys():
        return None
    counts.setdefault("skipped", 0)
    counts["total"] = int(re.search(r"\(of (\d+) checks\)$", line.group(1)).group(1))
    return counts


# Every check doctor emits for the fixture loop, by name (#160). Deleting a check's ``append`` from
# ``doctor.check_loop`` fails the green-install section, and so does adding one: a new check is a
# decision someone makes here, not a line the harness never looks at. The per-seat and per-route
# families are spelled out for the fixture's three seats, three routes and three serving profiles.
DOCTOR_FIXTURE_CHECKS = frozenset({
    "config", "turn-budget", "host-names",
    "profile:reviewer", "profile:fixer", "profile:adjudicator",
    "credential:reviewer", "credential:fixer",
    "model:reviewer", "model:fixer", "model:adjudicator",
    "extras:reviewer", "extras:fixer", "extras:adjudicator",
    # The fixture opts in (unattended_fixer_push), so the fix leg reads as enabled.
    "fixer-push", "sandbox:caps",
    # Signing what the loop posts (#197): on by default, so the fixture reads as on.
    "attribution",
    # #1222: who directs the loop, triage on or off (the reader's login counts as the operator).
    "maintainers",
    # Commit authorship (#757): commits that show as a seat's with no seat turn behind them.
    "authorship",
    "token:rev-coach", "token:dev-fixer", "token:read-acct", "read_token",
    "route:widgets-review", "route:widgets-fix", "route:widgets-breach",
    # Route/role isolation (#105): each route runs its own seat's gate shim.
    "gateway-script:widgets-review", "gateway-script:widgets-fix",
    "gateway-script:widgets-breach",
    "scripts",
    "gate:timeout:reviewer-profile", "gate:timeout:fixer-profile", "gate:timeout:default",
    # #849: the gateway's rate_limit, one line for every gateway serving the loop's routes.
    "gate:rate_limit",
    "cron:shim", "cron:job", "clone", "state_dir", "roots", "gateway",
    "hook:widgets-review", "hook:widgets-fix",
    # #67/#164: the watchdog's last-run staleness check, plus the runtime-path family (the runtime
    # root, the rust toolchain, the source tree, the venv). #164's branch predated this roster, so
    # its five new checks merged unnamed and main went red here — which is the roster working: a
    # new check is a decision, and this is the decision.
    "watchdog:run",
    # #1081: whether a recent `hermes dk backup` archive exists (a warning, not a failure).
    "backup:fresh",
    # #526: whether a failed required check on a fixer's PR becomes a fixer turn (off by default).
    "fix-ci",
    # #474: per login with a token file, expiry and scopes.
    "token-expiry:rev-coach", "token-expiry:dev-fixer", "token-expiry:read-acct",
    "token-scopes:rev-coach", "token-scopes:dev-fixer", "token-scopes:read-acct",
    "runtime:runtime", "runtime:rust", "runtime:source", "runtime:venv", "runtime:node",
    # The toolchain registry: the recorded Go root, and whether the repository's root names a
    # runtime this host does not record (``toolchains:repo``; the stub's root names none).
    "runtime:go", "toolchains:repo",
    # #2841: whether the recorded Rust toolchain is the cargo and rustc a seat's PATH finds.
    "runtime:rust:seat",
    # #556: the installed plugin against the latest release and main (skipped with --offline).
    "plugin-version",
})


def doctor_checks(out: str, loop_id: str) -> list[tuple[str, str]] | None:
    """``(mark, name)`` for every check line ``report()`` printed for ``loop_id``, in order.

    The block runs from the ``[loop_id] …`` header to the first blank line; each line in it is a
    check (``  <mark> <name> <detail>``) or the ``      fix:`` line under a failed one. Anything
    else — a second header, an unknown mark, a line of another shape — returns ``None``: a report
    this cannot read is not a green one, and a skipped line would be a check nobody counted.
    """
    import re
    from diaktoros import doctor
    lines = out.splitlines()
    headers = [i for i, line in enumerate(lines) if line.startswith(f"[{loop_id}] ")]
    if len(headers) != 1:
        return None
    marks = "|".join(re.escape(mark) for mark in dict.fromkeys(doctor.MARKS.values()))
    # ``report()`` prints ``  {mark} {name:<20} {detail}``. The name is that padded field, not the
    # first whitespace token: a name containing a space (a *replacement* check like ``config extra``)
    # must parse whole, so the set-difference rule below can tell it from the real name (#166).
    # A name longer than 20 overflows the field, so it runs to the single space before the detail.
    shape = re.compile(rf"^  ({marks}) (.*)$")
    found = []
    for line in lines[headers[0] + 1:]:
        if not line:
            return found
        if line.startswith("      fix: "):
            continue
        match = shape.match(line)
        if not match:
            return None
        rest = match.group(2)
        # report() emits f"{name:<20} {detail}", so the separator sits at max(20, len(name)).
        # If the name fits, rest[20] is that separator; if it overflows, the name runs to the
        # first space at index >= 20 (splitting at the *first* space re-admits a space-bearing
        # replacement past column 20 — #178 review).
        if len(rest) >= 21 and rest[20] == " ":
            name = rest[:20].rstrip()          # name fit in the 20-wide field
        else:
            i = 20
            while i < len(rest) and rest[i] != " ":
                i += 1
            name = rest[:i].rstrip()           # name overflowed 20: to the separator, spaces kept
        found.append((match.group(1), name))
    return None


def group_doctor() -> None:
    """`hermes dk doctor` — the read-only preflight of an installation."""
    from diaktoros import cli, doctor

    section("doctor — a correct installation passes, and says nothing it cannot prove")
    check("doctor and init agree on the shim name", doctor.SHIM_NAME, cli.SHIM_NAME)
    check("doctor and init agree on the watchdog job name",
          doctor.watchdog_job_name({"id": "x"}), cli_lifecycle.watchdog_job_name({"id": "x"}))
    check("the seat configs match what this interpreter can read",
          seat_config_style(), "yaml" if any(_have(m) for m in ("yaml", "ruamel.yaml")) else "json")

    # report()'s skipped form parses too (#150): a summary it cannot read is not a green one.
    check("the summary parser reads report()'s skipped form",
          doctor_summary("demo: 0 verified, 3 failed, 0 unknown, 3 skipped (of 6 checks)", "demo"),
          {"verified": 0, "failed": 3, "unknown": 0, "skipped": 3, "total": 6})
    check("  and the form without it",
          doctor_summary("demo: 6 verified, 0 failed, 0 unknown (of 6 checks)", "demo"),
          {"verified": 6, "failed": 0, "unknown": 0, "skipped": 0, "total": 6})

    # The check-line parser reads report()'s real output, every mark and a fix line included.
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        doctor.report({"id": "demo", "repo": "acme/demo"}, [
            doctor.Check("a-verified-check-with-a-name-past-the-column", doctor.VERIFIED, "ok"),
            doctor.Check("absent", doctor.ABSENT, "gone", "put it back"),
            doctor.Check("mismatch", doctor.MISMATCH, "", "fix it"),
            doctor.Check("unknown", doctor.UNKNOWN, "undecided"),
            doctor.Check("skipped", doctor.SKIPPED, "not asked")])
    # Compared by word, not by mark, so a passing line of this log never shows a red mark.
    word = {doctor.MARKS[doctor.VERIFIED]: "verified", doctor.MARKS[doctor.ABSENT]: "failed",
            doctor.MARKS[doctor.UNKNOWN]: "unknown", doctor.MARKS[doctor.SKIPPED]: "skipped"}
    check("the check-line parser reads report()'s real lines",
          [(word[mark], name) for mark, name in doctor_checks(buf.getvalue(), "demo") or ()],
          [("verified", "a-verified-check-with-a-name-past-the-column"), ("failed", "absent"),
           ("failed", "mismatch"), ("unknown", "unknown"), ("skipped", "skipped")])
    check("  and refuses a line it cannot read",
          doctor_checks("[demo] acme/demo — preflight\n  ✅ config  ok\n  ?? odd  line\n\n", "demo"),
          None)
    # #166: the parser took the first whitespace token as the name, so a check whose *name*
    # contains a space (``Check("config extra", ...)`` — a replacement for the real ``config``)
    # parsed as ``config`` and the replacement passed unnoticed. The name is report()'s padded
    # ``{name:<20} `` field, not the first token; parse it whole so a replaced name is a different
    # name and the set-difference rule below flags it.
    buf2 = io.StringIO()
    with contextlib.redirect_stdout(buf2):
        doctor.report({"id": "demo", "repo": "acme/demo"}, [
            doctor.Check("config extra", doctor.VERIFIED, "ok"),
            doctor.Check("turn-budget", doctor.VERIFIED, "ok")])
    check("a check name containing a space parses whole, not as its first token",
          [name for _mark, name in doctor_checks(buf2.getvalue(), "demo") or ()],
          ["config extra", "turn-budget"])
    # And the replacement is then *not* mistaken for the real check by name equality.
    check("  so a 'config extra' replacement is not the real 'config' by name",
          "config" in [name for _m, name in doctor_checks(buf2.getvalue(), "demo") or ()],
          False)
    # #178 review: a replacement whose name is longer than 20 *and* contains a space must parse
    # whole too — the padded field is max(20, len(name)) wide, so the separator sits past index 20.
    # Truncating at the first space re-admits the false green this check exists to close.
    overlong = "config extraordinarilylongreplacementwithoutspaces"
    buf3 = io.StringIO()
    with contextlib.redirect_stdout(buf3):
        doctor.report({"id": "demo", "repo": "acme/demo"}, [
            doctor.Check(overlong, doctor.VERIFIED, "ok"),
            doctor.Check("turn-budget", doctor.VERIFIED, "ok")])
    parsed3 = [name for _m, name in doctor_checks(buf3.getvalue(), "demo") or ()]
    check("an over-20 space-bearing replacement parses whole, not its first token",
          parsed3, [overlong, "turn-budget"])
    check("  so it is not mistaken for the real 'config'", "config" in parsed3, False)
    # #690: the fixture installs a host Node for ``runtime:node``, and it must build that host
    # inside this run's temp root. Digest the operator's own Node — the path their home names, taken
    # before this group pinned a fake one — across the install: this is the check that would have
    # caught the stub written over the live ``~/.hermes/node/bin/node``, after which every
    # JavaScript suite exited 0 without running a test. The resolution is pinned as well, so what
    # the check under test sees is the fixture's Node, not whatever Node this machine happens to have.
    operator_node = {str(path): binary_digest(path) for path in operator_home_node()}
    install_doctor_fixture()
    from diaktoros import runtime_detect
    check("the preflight fixture writes nothing into the operator's home",
          {str(path): binary_digest(path) for path in operator_home_node()}, operator_node)
    check("  and builds the host Node it needs inside the temp root",
          _outside_tmp(OPERATOR_HOME / ".hermes" / "node" / "bin" / "node"), "")
    node_root, node_version = runtime_detect.node_version()
    check("  and runtime:node reports that fixture Node, not the host's",
          (str(node_root) if node_root else None, node_version),
          (str(OPERATOR_HOME / ".hermes" / "node"), "v22.0.0"))
    install_watchdog_state(load_loop())
    added = doctor_runtime_fixture()
    before_files = tree_digest(TMP)
    before_posts = len(RECEIVED)
    rc, out = run_doctor("--loop", "widgets")   # host memory is pinned at module scope
    check("a correct install passes", rc, 0)
    # The invariant, not a count: every check verified, none failed or unknown. A hard-coded
    # total breaks each time a branch adds a check (#104's gate:timeout lines, main's own).
    summary = doctor_summary(out, "widgets")
    check("  every check verified",
          summary is not None and summary["verified"] == summary["total"]
          and summary["failed"] == summary["unknown"] == 0, True)
    check("  nothing is marked failed", "❌" in out, False)
    check("  the header says it is read-only",
          "read-only: it writes nothing and fires nothing" in out, True)
    # By name, both ways (#160): a check that disappears and a check nobody listed both fail.
    emitted = doctor_checks(out, "widgets")
    names = [name for _, name in emitted or ()]
    check("  the report's check lines parse", emitted is not None, True)
    check("  one line per counted check",
          summary is not None and len(names) == summary["total"], True)
    check("  no check is emitted twice", len(names), len(set(names)))
    check("  no expected check is missing", sorted(DOCTOR_FIXTURE_CHECKS - set(names)), [])
    check("  no check is emitted that the harness does not name",
          sorted(set(names) - DOCTOR_FIXTURE_CHECKS), [])
    # #178: no emitted check name may contain a space — the parser uses the padded field
    # boundary, so a space in the name is either a malformed check or a replacement attack.
    check("no emitted check name contains a space",
          any(" " in name for name in names), False)
    check("  and every one is verified",
          [name for mark, name in emitted or () if mark != doctor.MARKS[doctor.VERIFIED]], [])
    check("  it writes nothing", tree_digest(TMP), before_files)

    # #496 (adjudication on #537): the round trip on a correct install. Backup, remove everything
    # the archive says restore owns (its files, its routes, the watchdog job), restore: it exits 0,
    # its own doctor step says every check verified, and doctor afterwards is all green again.
    from diaktoros import routes
    from diaktoros.state import backup
    archive = TMP / "round-trip.tar.gz"
    rc, out = run_doctor_cli("backup", "--out", str(archive))
    check("round trip: backup of a correct install", rc, 0)
    manifest = backup.read_manifest(archive)
    for entry in manifest["files"]:
        pathlib.Path(entry["path"]).unlink(missing_ok=True)
    live = routes.all_routes()
    routes.subs_path().write_text(json.dumps(
        {name: entry for name, entry in live.items() if name not in manifest["routes"]}))
    jobs = TMP / "hermes-home" / "cron" / "jobs.json"
    stored = json.loads(jobs.read_text())
    stored["jobs"] = [job for job in stored["jobs"]
                      if str(job.get("name") or "").strip() not in cli.SHARED_JOB_NAMES]
    jobs.write_text(json.dumps(stored))
    rc, _ = run_doctor("--loop", "widgets")
    check("  the wiped install is not green", rc != 0, True)
    # This install's state dir is outside the Hermes home: restore names it and asks first.
    rc, refused = run_doctor_cli("restore", str(archive))
    check("  a state dir outside the home is refused without consent", rc, 2)
    check("  and named", f"outside the Hermes home: {STATE_DIR}" in refused, True)
    rc, restored = run_doctor_cli("restore", str(archive), "--allow-state-dir", str(STATE_DIR))
    check("  restore exits 0", rc, 0)
    check("  and its doctor step says every check verified",
          "doctor: every check verified" in restored, True)
    rc, out = run_doctor("--loop", "widgets")
    summary = doctor_summary(out, "widgets")
    check("  doctor after restore: every check verified",
          (rc, summary is not None and summary["verified"] == summary["total"]), (0, True))
    check("  no route secret appears in what restore printed",
          hashlib.sha256(b"widgets-review").hexdigest() in restored, False)

    # #118: nous on an anthropic/* model with nous.anthropic_wire unset (Hermes's "chat") never
    # reaches the Messages wire, so a venv without the anthropic package is healthy — even --strict.
    fixer_config = TMP / "hermes-home" / "profiles" / "fixer-profile" / "config.yaml"
    original = fixer_config.read_text()
    if seat_config_style() == "yaml":
        fixer_config.write_text("model:\n  default: anthropic/claude-sonnet-4.6\n  provider: nous\n"
                                "platforms:\n  webhook:\n    extra:\n      rate_limit: 120\n")
    else:
        fixer_config.write_text(json.dumps({"model": {"default": "anthropic/claude-sonnet-4.6",
                                                     "provider": "nous"},
                                           "platforms": {"webhook": {"extra": {"rate_limit": 120}}}})
                                + "\n")
    install_watchdog_state(load_loop())   # this run is --strict: never-swept is unknown
    rc, out = run_doctor("--loop", "widgets", "--strict")
    check("a nous anthropic/* seat on the chat wire passes --strict without the package", rc, 0)
    check("  its extras line is verified", "✅ extras:fixer" in out, True)
    fixer_config.write_text(original)
    for path in added:   # the model check reads profiles through the runtime's Hermes (#32)
        path.unlink()
    check("  it fires no webhook", len(RECEIVED), before_posts)
    check("  no token value appears in the report", "token-reviewer" in out, False)
    check("  nor a route secret",
          hashlib.sha256(b"widgets-review").hexdigest() in out, False)

    section("doctor — the sandbox caps against the host's memory")
    install_doctor_fixture()
    doctor._host_memory = lambda: (4 * 1024 ** 3, 8 * 1024 ** 3)
    rc, out = run_doctor("--loop", "widgets")
    doctor._host_memory = pinned_host_memory
    check("caps that cannot fit the host fail the preflight", rc, 1)
    check("  and the line carries both numbers",
          "sandbox:caps" in out and "more than the 4.0 GiB available" in out, True)

    section("doctor — route/profile/secret correspondence")
    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-fix"].update(profile="someone-else"))
    rc, out = run_doctor("--loop", "widgets")
    check("a route waking another profile fails", rc, 1)
    check("  and it names the route", "❌ route:widgets-fix" in out, True)
    check("  and both profiles", "someone-else" in out and "fixer-profile" in out, True)
    # A command that works on an existing loop (init refuses one): apply rebinds the route.
    check("  with a remediation", "hermes dk apply --loop widgets" in out
          and "re-run init" not in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs.pop("widgets-fix"))
    rc, out = run_doctor("--loop", "widgets")
    check("a missing route fails", rc, 1)
    check("  named, not guessed at", "❌ route:widgets-fix" in out and "not in" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-review"].update(secret=""))
    rc, out = run_doctor("--loop", "widgets")
    check("a route with no secret fails", rc, 1)
    check("  and says why", "❌ route:widgets-review" in out and "without a secret" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-fix"].update(prompt=""))
    rc, out = run_doctor("--loop", "widgets")
    check("a route with no prompt fails", rc, 1)
    check("  and says why", "❌ route:widgets-fix" in out and "without a prompt" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-review"].update(script="gate_fixer.py"))
    rc, out = run_doctor("--loop", "widgets")
    check("a route running the wrong gate fails", rc, 1)
    check("  and names both scripts",
          "❌ route:widgets-review" in out and "'gate_fixer.py'" in out
          and "'gate_reviewer.py'" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-fix"].update(events=["pull_request"]))
    rc, out = run_doctor("--loop", "widgets")
    check("a route subscribed to the wrong event fails", rc, 1)
    check("  and names the event", "❌ route:widgets-fix" in out
          and "pull_request_review" in out, True)

    for malformed in (42, "pull_request", [42]):
        install_doctor_fixture()
        edit_subs(lambda subs, *, malformed=malformed: subs["widgets-review"].update(events=malformed))
        rc, out = run_doctor("--loop", "widgets")
        check(f"malformed reviewer route events {malformed!r} fail without crashing", rc, 1)
        check("  route is not verified", "❌ route:widgets-review" in out, True)

    for field, value in (("prompt", ""), ("events", ["push"]), ("events", 42)):
        install_doctor_fixture()
        edit_subs(lambda subs, *, field=field, value=value: subs["widgets-breach"].update({field: value}))
        rc, out = run_doctor("--loop", "widgets")
        check(f"adjudicator {field}={value!r} fails without crashing", rc, 1)
        check("  adjudicator route is not verified", "❌ route:widgets-breach" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-fix"].update(host="https://old-gateway.example"))
    rc, out = run_doctor("--loop", "widgets")
    check("a route still registered at the old gateway fails", rc, 1)
    check("  and reports mismatched origins without echoing URLs",
          "❌ route:widgets-fix" in out and "registered gateway origin differs" in out
          and "https://old-gateway.example" not in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs.pop("widgets-breach"))
    rc, out = run_doctor("--loop", "widgets")
    check("a missing adjudicator route fails", rc, 1)
    check("  and says what is lost", "❌ route:widgets-breach" in out
          and "breach marker" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-breach"].update(profile="critic"))
    rc, out = run_doctor("--loop", "widgets")
    check("an adjudicator route waking a seat fails", rc, 1)
    check("  and names adjudicator.profile", "❌ route:widgets-breach" in out
          and "adjudicator.profile" in out, True)

    install_doctor_fixture()
    cfg = load_loop()
    cfg["adjudicator"]["profile"] = "missing-judge"
    save_loop(cfg)
    edit_subs(lambda subs: subs["widgets-breach"].update(profile="missing-judge"))
    rc, out = run_doctor("--loop", "widgets")
    check("a correctly routed adjudicator without a profile home fails", rc, 1)
    check("  adjudicator profile is absent, never verified", "❌ profile:adjudicator" in out
          and "✅ route:widgets-breach" in out, True)
    check("  remediation names the missing profile", "hermes profile create missing-judge" in out, True)

    install_doctor_fixture()
    SUBS.unlink()
    rc, out = run_doctor("--loop", "widgets")
    check("no route registry at all fails", rc, 1)
    check("  and says so once", "❌ routes" in out and "no route registry" in out, True)

    install_doctor_fixture()
    SUBS.write_text("{ not json")
    rc, out = run_doctor("--loop", "widgets")
    check("an unreadable registry fails", rc, 1)
    check("  without pretending to know the routes", "not readable JSON" in out, True)

    section("doctor — credentials, without ever printing one")
    install_doctor_fixture()
    (TMP / "fix.pat").unlink()
    rc, out = run_doctor("--loop", "widgets")
    check("a missing token file fails", rc, 1)
    check("  named with its path", "❌ token:dev-fixer" in out and "no file at" in out, True)

    install_doctor_fixture()
    (TMP / "rev.pat").chmod(0o644)
    rc, out = run_doctor("--loop", "widgets")
    check("a world-readable PAT fails", rc, 1)
    check("  with the mode it has", "mode 644" in out, True)
    check("  and the chmod to run", "chmod 600" in out, True)

    install_doctor_fixture()
    (TMP / "rev.pat").write_text("\n")
    rc, out = run_doctor("--loop", "widgets")
    check("an empty PAT file fails", rc, 1)
    check("  and says it is empty", "❌ token:rev-coach" in out and "is empty" in out, True)

    install_doctor_fixture()
    edit_loop(tokens={})
    rc, out = run_doctor("--loop", "widgets")
    check("no credential mapping at all fails", rc, 1)
    check("  reported once, not per seat", "❌ tokens" in out and "❌ read_token" in out, True)

    install_doctor_fixture()
    edit_loop(tokens={}, read_token="")
    rc, out = run_doctor("--loop", "widgets")
    # The reader is never inferred (not from the first token either): a file without one is
    # refused on load, with the key to add, before any check runs.
    check("no reader named is refused on load", rc, 2)
    check("  saying it is never inferred and what to add",
          "'read_token' is not set, and the reader is never inferred" in out
          and '"read_token": "<login>"' in out, True)

    install_doctor_fixture()
    edit_loop(read_token="who-is-that")
    rc, out = run_doctor("--loop", "widgets")
    check("a read_token with no file fails", rc, 1)
    check("  and names the login", "❌ read_token" in out and "who-is-that" in out, True)

    # The shape the README once printed: the reader on the reviewer seat. The broker refuses
    # every write in it, so a doctor that passed it would pass a loop that can never post.
    install_doctor_fixture()
    edit_loop(read_token=REVIEWER)
    rc, out = run_doctor("--loop", "widgets")
    check("a reader that is the reviewer seat fails", rc, 1)
    check("  and states the four-identity rule",
          "❌ read_token" in out and "four-identity rule" in out, True)
    check("  and points at set --read-token", "--read-token" in out, True)

    install_doctor_fixture()
    cfg = load_loop()
    cfg["tokens"].pop(FIXER)
    save_loop(cfg)
    profile_env("fixer-profile").write_text("DISCORD_BOT_TOKEN=unused\n")
    rc, out = run_doctor("--loop", "widgets")
    check("a seat with no credential at all fails", rc, 1)
    check("  and names the seat", "❌ credential:fixer" in out, True)
    check("  and names the login", FIXER in out, True)
    # #2240: a seat's credential maps through the settings (`set --token` refuses a seat's login).
    check("  the fix is a token file or an App, never a GH_TOKEN in the profile",
          "fixer_token_file (a PAT) or fixer_app_id" in out and "GH_TOKEN=<pat>" not in out, True)
    check("  the reviewer keeps its mapped token", "✅ credential:reviewer" in out, True)

    section("doctor — profiles, scripts and the cron shim")
    install_doctor_fixture()
    shutil.rmtree(TMP / "hermes-home" / "profiles")
    (TMP / "fix.pat").unlink()
    before_files = tree_digest(TMP)
    rc, out = run_doctor("--loop", "widgets", "--offline")
    check("an offline run finds a missing profile", "❌ profile:reviewer" in out, True)
    check("  and the profile home it looked for", "no profile home at" in out, True)
    check("  and offers the profile command", "hermes profile create reviewer-profile" in out, True)
    check("  and finds the missing token", "❌ token:dev-fixer" in out, True)
    check("  it fails", rc, 1)
    check("  and writes nothing", tree_digest(TMP), before_files)

    install_doctor_fixture()
    (TMP / "hermes-home" / "scripts" / cli.SHIM_NAME).unlink()
    rc, out = run_doctor("--loop", "widgets")
    check("a missing cron shim fails", rc, 1)
    check("  and says how to write it", "❌ cron:shim" in out
          and "hermes dk apply --loop widgets --watchdog-shim" in out, True)

    install_doctor_fixture()
    shim = TMP / "hermes-home" / "scripts" / cli.SHIM_NAME
    shim.write_text(shim.read_text().replace(
        str(ROOT / "scripts" / "watchdog.py"), "/opt/old/plugins/hermes-review-loop/scripts/watchdog.py"))
    rc, out = run_doctor("--loop", "widgets")
    check("a shim pinned to a stale plugin path fails", rc, 1)
    check("  and names the expected path", "❌ cron:shim" in out
          and str(ROOT / "scripts" / "watchdog.py") in out, True)
    check("  and explains the mismatch", "differs from init's executable shim" in out, True)

    install_doctor_fixture()
    (TMP / "hermes-home" / "scripts" / cli.SHIM_NAME).write_text("#!/usr/bin/env python3\n")
    rc, out = run_doctor("--loop", "widgets")
    check("a shim that runs nothing fails", rc, 1)
    check("  and says so", "❌ cron:shim" in out and "differs from init" in out, True)

    install_doctor_fixture()
    shim = TMP / "hermes-home" / "scripts" / cli.SHIM_NAME
    shim.write_text("# WATCHDOG = pathlib.Path(" + repr(str(ROOT / "scripts" / "watchdog.py"))
                    + ")\nprint('inert shim')\n")
    rc, out = run_doctor("--loop", "widgets")
    check("a shim with only matching text fails", rc, 1)
    check("  executable content is checked", "❌ cron:shim" in out, True)

    # Exercise the actual init template as a subprocess, but point it at a harmless
    # scratch watchdog. This proves that the exact bytes the doctor accepts do forward.
    fake_watchdog = TMP / "mock-watchdog.py"
    fake_watchdog.write_text("import sys\nprint('MOCK_WATCHDOG ' + ' '.join(sys.argv[1:]))\n")
    shim.write_text(cli.SHIM.format(watchdog=fake_watchdog))
    proc = subprocess.run([sys.executable, str(shim), "--mock-probe"],
                          capture_output=True, text=True, check=False)
    check("init's accepted shim executes mock watchdog", (proc.returncode, proc.stdout.strip()),
          (0, "MOCK_WATCHDOG --mock-probe"))

    real_scripts_dir = doctor.scripts_dir
    doctor.scripts_dir = lambda: TMP / "no-scripts"
    try:
        install_doctor_fixture()
        rc, out = run_doctor("--loop", "widgets")
    finally:
        doctor.scripts_dir = real_scripts_dir
    check("missing plugin scripts fail", rc, 1)
    check("  all four named", "❌ scripts" in out
          and "cleanup.py" in out and "gate_fixer.py" in out, True)
    check("  and the shim is stale against them", "❌ cron:shim" in out, True)
    check("  the plugin's scripts are untouched", (ROOT / "scripts" / "watchdog.py").exists(), True)

    section("doctor — the scheduled job")
    install_doctor_fixture()
    cron_file = TMP / "hermes-home" / "cron" / "jobs.json"
    cron_file.write_text(json.dumps([{"id": "watchdog-job",
                                      "name": cli_lifecycle.watchdog_job_name({"id": "widgets"}),
                                      "script": cli.SHIM_NAME, "enabled": True,
                                      "state": "scheduled", "no_agent": True,
                                      "schedule": {"kind": "interval", "minutes": 15},
                                      "schedule_display": "every 15m", "next_run_at": PAST}]))
    rc, out = run_doctor("--loop", "widgets")
    check("a bare-list job store is still read", rc, 0)
    check("  and the job counts as verified", "✅ cron:job" in out, True)

    # The scheduler's runnable predicate rejects pause markers even if enabled stays true.
    for marker in ({"paused_at": "2026-09-24T10:00:00+00:00"}, {"state": "paused"}):
        install_doctor_fixture()
        cron_file = TMP / "hermes-home" / "cron" / "jobs.json"
        jobs = json.loads(cron_file.read_text())
        jobs["jobs"][0].update(marker)
        cron_file.write_text(json.dumps(jobs))
        rc, out = run_doctor("--loop", "widgets")
        check(f"enabled watchdog with {marker!r} cannot fire", rc, 1)
        check("  reports pause marker rather than a verified wake",
              "❌ cron:job" in out and "✅ cron:job" not in out
              and "hermes cron resume watchdog-job" in out, True)

    install_doctor_fixture()
    cron_file.write_text(json.dumps({"jobs": [{"id": "watchdog-job",
                                               "name": cli_lifecycle.watchdog_job_name({"id": "widgets"}),
                                               "script": cli.SHIM_NAME, "enabled": False,
                                               "state": "paused"}]}))
    rc, out = run_doctor("--loop", "widgets")
    check("a paused watchdog job fails", rc, 1)
    check("  with the command to resume it", "❌ cron:job" in out
          and "hermes cron resume watchdog-job" in out, True)

    for enabled in (None, 0, ""):
        install_doctor_fixture()
        cron_file = TMP / "hermes-home" / "cron" / "jobs.json"
        jobs = json.loads(cron_file.read_text())
        jobs["jobs"][0]["enabled"] = enabled
        cron_file.write_text(json.dumps(jobs))
        rc, out = run_doctor("--loop", "widgets")
        check(f"falsey enabled={enabled!r} cannot verify a wake", rc, 1)
        check("  job is a mismatch, not verified", "❌ cron:job" in out
              and "✅ cron:job" not in out, True)

    install_doctor_fixture()
    cron_file = TMP / "hermes-home" / "cron" / "jobs.json"
    jobs = json.loads(cron_file.read_text())
    jobs["jobs"][0]["state"] = "completed"
    cron_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    check("completed watchdog cannot verify a wake", rc, 1)
    check("  terminal state is identified", "❌ cron:job" in out and "completed" in out, True)

    install_doctor_fixture()
    jobs = json.loads(cron_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "cron", "expr": "*/15 * * * *"}
    cron_file.write_text(json.dumps(jobs))
    with mock.patch.dict(sys.modules, {"croniter": None}):
        rc, out = run_doctor("--loop", "widgets")
        strict_rc, strict_out = run_doctor("--loop", "widgets", "--strict")
    check("missing croniter leaves cron expression undecided", rc, 0)
    check("  reports unknown validation, not invalid stored job",
          "⚠️ cron:job" in out and "❌ cron:job" not in out and "croniter" in out, True)
    check("  strict mode fails undecided validation", strict_rc, 1)
    check("  strict mode keeps the unknown label", "⚠️ cron:job" in strict_out, True)

    for next_run in (None, "", "not-a-date"):
        install_doctor_fixture()
        cron_file = TMP / "hermes-home" / "cron" / "jobs.json"
        jobs = json.loads(cron_file.read_text())
        jobs["jobs"][0]["next_run_at"] = next_run
        cron_file.write_text(json.dumps(jobs))
        rc, out = run_doctor("--loop", "widgets")
        check(f"enabled watchdog with next_run_at={next_run!r} fails", rc, 1)
        check("  cannot claim the watchdog will fire", "❌ cron:job" in out
              and "next_run_at" in out, True)
        check("  does not claim the scheduler will never select it",
              "will never select it" in out, False)

    install_doctor_fixture()
    cron_file.write_text(json.dumps({"jobs": []}))
    rc, out = run_doctor("--loop", "widgets")
    check("an unscheduled watchdog fails", rc, 1)
    check("  with the command init runs", "❌ cron:job" in out
          and "hermes cron create 15m" in out, True)

    install_doctor_fixture()
    cron_file.unlink()
    rc, out = run_doctor("--loop", "widgets")
    check("no job store at all fails", rc, 1)
    check("  named by path", "no cron store at" in out, True)

    section("doctor — clone, worktree safety and the gateway")
    install_doctor_fixture()
    edit_loop(clone=str(TMP / "nowhere"))
    rc, out = run_doctor("--loop", "widgets")
    check("a clone that is not there fails", rc, 1)
    check("  and says how to repoint it", "❌ clone" in out
          and "set --loop widgets --clone" in out, True)

    install_doctor_fixture()
    plain = TMP / "not-a-repo"
    shutil.rmtree(plain, ignore_errors=True)
    plain.mkdir()
    edit_loop(clone=str(plain))
    rc, out = run_doctor("--loop", "widgets")
    check("a clone that is not a git checkout fails", rc, 1)
    check("  and says why it matters", "❌ clone" in out and "isolation clones from it" in out, True)

    install_doctor_fixture()
    inside = STATE_DIR / "artifacts" / "9" / "repo"
    (inside / ".git").mkdir(parents=True)
    edit_loop(clone=str(inside))
    rc, out = run_doctor("--loop", "widgets")
    check("a clone inside the artifacts root fails", rc, 1)
    check("  and explains the deletion it would suffer", "❌ clone" in out
          and "would be your working copy" in out, True)

    install_doctor_fixture()
    edit_loop(state_dir=str(WORLD_FILE))
    rc, out = run_doctor("--loop", "widgets")
    check("a state_dir that is a file fails", rc, 1)
    check("  and says so", "❌ state_dir" in out and "is not a directory" in out, True)

    install_doctor_fixture()
    edit_loop(roots=[str(WORLD_FILE)])
    rc, out = run_doctor("--loop", "widgets")
    check("a cleanup root that is a file fails", rc, 1)
    check("  and says so", "❌ roots" in out and "not directories" in out, True)

    install_doctor_fixture()
    edit_loop(roots=[])
    rc, out = run_doctor("--loop", "widgets")
    check("no cleanup roots is not a failure", rc, 0)
    check("  but it says what is lost", "reclaims nothing" in out, True)

    install_doctor_fixture()
    edit_loop(host="")
    rc, out = run_doctor("--loop", "widgets")
    check("no host fails", rc, 1)
    check("  with what to pass", "❌ gateway" in out and "--host" in out, True)

    install_doctor_fixture()
    edit_loop(host="http://127.0.0.1:1")
    rc, out = run_doctor("--loop", "widgets")
    check("a gateway nothing listens at fails", rc, 1)
    check("  and says to start it", "❌ gateway" in out
          and "hermes gateway status" in out, True)

    reachable, detail = hook_checks.gateway_reachable("http://127.0.0.1:1")
    check("the probe itself refuses a dead port", reachable, False)
    check("  with the address it tried", "127.0.0.1:1" in detail, True)
    reachable, detail = hook_checks.gateway_reachable(HOST)
    check("and accepts the live gateway", reachable, True)

    section("doctor — unknown is not absent")
    install_doctor_fixture()
    DATA["world"]["hooks"] = None            # an API denial: no list, and no claim about hooks
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("a denied hooks read is not a failure", rc, 0)
    check("  reported as unknown", "⚠️ hooks" in out and "could not read" in out, True)
    check("  never as a missing hook", "❌ hook:" in out, False)
    check("  with the permission to fix", "read:repo_hook" in out, True)

    install_doctor_fixture()
    denial = os.environ["DIAKTOROS_GH_STUB"]
    os.environ["DIAKTOROS_GH_STUB"] = "/bin/false"
    try:
        rc, out = run_doctor("--loop", "widgets")
    finally:
        os.environ["DIAKTOROS_GH_STUB"] = denial
    check("an unreachable GitHub is not a failure either", rc, 0)
    check("  and is also unknown, not absent", "⚠️ hooks" in out and "❌ hook:" in out, False)

    install_doctor_fixture()
    DATA["world"]["hooks"] = []
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("a repo with no hooks does fail", rc, 1)
    check("  per hook, with its URL", "❌ hook:widgets-review" in out
          and "no repo hook posts to" in out, True)
    check("  and the admin fix", "admin:repo_hook" in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"][1]["active"] = False
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    # init creates hooks paused and the documented order is doctor → selftest → arm, so a paused
    # hook is the expected pre-arm state: reported plainly, never a failure.
    check("a paused hook is not a failure", rc, 0)
    check("  it is marked paused, with how to arm", "✅ hook:widgets-fix" in out
          and "PAUSED" in out and "arm --loop widgets" in out, True)
    check("  and the summary does not claim the loop can wake a seat",
          "can wake a seat" not in out and "nothing fires yet" in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"][0]["config"]["url"] = (
        f"{HOST}/p/reviewer-profile/webhooks/widgets-review".replace(HOST, "https://old.example"))
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("a hook pointing at another gateway fails", rc, 1)
    check("  and redacts both URLs", "not [webhook URL redacted]" in out
          and "https://old.example" not in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"][0]["events"] = ["push"]
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("a hook that never delivers this event fails", rc, 1)
    check("  and names the event", "❌ hook:widgets-review" in out and "pull_request" in out, True)

    for content_type in ("form", None):
        install_doctor_fixture()
        hook_config = DATA["world"]["hooks"][0]["config"]
        if content_type is None:
            hook_config.pop("content_type")
        else:
            hook_config["content_type"] = content_type
        save_world()
        rc, out = run_doctor("--loop", "widgets")
        check(f"{content_type!r} hook content type fails", rc, 1)
        check("  reviewer hook is not verified", "❌ hook:widgets-review" in out
              and "✅ hook:widgets-fix" in out, True)
        check("  JSON requirement is explicit", "content_type" in out and "json" in out, True)

    section("doctor — adversarial preflight")
    install_doctor_fixture()
    sentinel = "DOCTOR_SECRET_SENTINEL"
    cfg = load_loop()
    edit_subs(lambda subs: subs["widgets-review"].update(
        host=f"https://user:{sentinel}@old.example/{sentinel}?key={sentinel}"))
    DATA["world"]["hooks"][0]["config"]["url"] = (
        f"https://user:{sentinel}@old.example/{sentinel}/webhooks/widgets-review?key={sentinel}")
    save_world()
    rc, out = run_doctor("--loop", "widgets", "--offline")
    check("secret-bearing URL fails safely", rc, 1)
    check("secret URL never appears in detail or remediation", sentinel in out, False)

    install_doctor_fixture()
    sentinel = "SECOND_SENTINEL"
    edit_subs(lambda subs: subs["widgets-review"].update(
        host=f"https://old.example/?token='{sentinel}"))
    DATA["world"]["hooks"][0]["config"]["url"] = (
        f"https://old.example/p/reviewer-profile/webhooks/widgets-review?token='{sentinel}")
    save_world()
    rc, out = run_doctor("--loop", "widgets", "--offline")
    check("apostrophe-bearing URL does not leak", sentinel in out, False)
    rc, out = run_doctor("--loop", "widgets")
    check("apostrophe-bearing URL stays hidden during hooks read", sentinel in out, False)

    install_doctor_fixture()
    cfg = load_loop()
    cfg["tokens"].pop(FIXER)
    save_loop(cfg)  # GH_TOKEN remains present in the fixer's .env
    rc, out = run_doctor("--loop", "widgets", "--offline")
    check("unmapped fixer fails despite GH_TOKEN", rc, 1)
    check("  mapped file requirement explicit", "❌ credential:fixer" in out
          and "profile environment alone" in out, True)

    install_doctor_fixture()
    edit_subs(lambda subs: subs["widgets-breach"].update(script="gate_reviewer.py"))
    rc, out = run_doctor("--loop", "widgets")
    check("wrong adjudicator gate fails", rc, 1)
    check("  requires gate_adjudicator.py", "gate_adjudicator.py" in out, True)
    # A pre-#21 loop: `init` refuses an existing loop, so the hint must name apply, and apply
    # must actually rebind the route it names.
    check("  and names the command that repairs it",
          "hermes dk apply --loop widgets" in out and "re-run init" not in out, True)
    from diaktoros import prompts as prompts_mod
    edit_subs(lambda subs: subs["widgets-breach"].update(prompt=prompts_mod.ADJUDICATOR))
    secret = json.loads(SUBS.read_text())["widgets-breach"]["secret"]
    rc, out = run_cli(parser_for({}).parse_args(["apply", "--loop", "widgets", "--dry-run"]))
    check("apply --dry-run shows the legacy gate repair",
          (rc, "script gate_reviewer.py → gate_adjudicator.py" in out), (0, True))
    rc, out = run_cli(parser_for({}).parse_args(["apply", "--loop", "widgets"]))
    breach = json.loads(SUBS.read_text())["widgets-breach"]
    check("apply rebinds a legacy breach route", (rc, breach["script"]), (0, "gate_adjudicator.py"))
    check("  keeping its secret", breach["secret"], secret)
    check("  and doctor is satisfied", "❌ route:widgets-breach" in run_doctor("--loop", "widgets")[1],
          False)
    check("  a second apply is a no-op", "already matches" in
          run_cli(parser_for({}).parse_args(["apply", "--loop", "widgets"]))[1], True)
    edit_subs(lambda subs: subs["widgets-breach"].update(script="someone_elses.py"))
    run_cli(parser_for({}).parse_args(["apply", "--loop", "widgets"]))
    check("apply never rebinds a foreign script",
          json.loads(SUBS.read_text())["widgets-breach"]["script"], "someone_elses.py")

    install_doctor_fixture()
    profile_env("reviewer-profile").write_text("GH_TOKEN=  # unset\n")
    cfg = load_loop()
    cfg["tokens"].pop(REVIEWER)
    save_loop(cfg)
    rc, out = run_doctor("--loop", "widgets")
    check("empty GH_TOKEN is not a credential", "❌ credential:reviewer" in out, True)

    install_doctor_fixture()
    cfg = load_loop()
    cfg["seats"]["reviewer"]["login"] = "someone-else"
    save_loop(cfg)
    rc, out = run_doctor("--loop", "widgets")
    check("unmapped identity not claimed verified", "✅ credential:reviewer" in out, False)

    install_doctor_fixture()
    job_file = TMP / "hermes-home" / "cron" / "jobs.json"
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["script"] = "another-task.py"
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    check("named cron job with wrong script fails", "❌ cron:job" in out, True)

    install_doctor_fixture()
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "interval", "minutes": 0}
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    check("invalid stored schedule fails", "❌ cron:job" in out, True)

    # Match Hermes' persisted schedule shape without requiring Hermes as a test dependency.
    install_doctor_fixture()
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "interval", "minutes": 15, "display": "every 15m"}
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    check("real Hermes 15m interval passes", rc, 0)

    install_doctor_fixture()
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "cron", "expr": "0 9 * * *", "display": "0 9 * * *"}
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    # A standalone checkout deliberately has no croniter; installed Hermes does.
    import importlib.util
    if importlib.util.find_spec("croniter") is None:
        check("cron schedule is undecided without croniter", rc == 0
              and "⚠️ cron:job" in out and "❌ cron:job" not in out, True)
    else:
        check("real Hermes cron schedule passes", rc, 0)

    install_doctor_fixture()
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "cron", "expr": "61 25 * * *"}
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    if importlib.util.find_spec("croniter") is None:
        check("invalid cron expression cannot be diagnosed without validator",
              "⚠️ cron:job" in out and "❌ cron:job" not in out, True)
    else:
        check("invalid cron expression fails", "❌ cron:job" in out, True)

    install_doctor_fixture()
    jobs = json.loads(job_file.read_text())
    jobs["jobs"][0]["schedule"] = {"kind": "at", "at_ms": 1800000000000}
    job_file.write_text(json.dumps(jobs))
    rc, out = run_doctor("--loop", "widgets")
    check("one-shot watchdog is not recurring", "❌ cron:job" in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"] = ([{"id": n, "active": True, "events": ["push"],
        "config": {"url": f"https://other.example/hooks/{n}"}} for n in range(100)]
        + DATA["world"]["hooks"])
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("hooks on second page verified", "✅ hook:widgets-review" in out and
          "✅ hook:widgets-fix" in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"] = ([{"id": n, "active": True, "events": ["push"],
        "config": {"url": f"https://other.example/hooks/{n}"}} for n in range(100)]
        + DATA["world"]["hooks"])
    save_world()
    from diaktoros import gh
    original_api = gh.api
    gh.api = lambda loop, path, **kw: None if "page=2" in path else original_api(loop, path, **kw)
    try:
        rc, out = run_doctor("--loop", "widgets")
    finally:
        gh.api = original_api
    check("failed second page means unknown, never absent", "⚠️ hooks" in out and
          "❌ hook:" not in out, True)

    for malformed in ({"events": 42}, {"events": [42]}, {"active": 42},
                      {"config": {"url": 42}}, {"config": 42}):
        install_doctor_fixture()
        DATA["world"]["hooks"][0].update(malformed)
        save_world()
        rc, out = run_doctor("--loop", "widgets")
        check(f"malformed hook {malformed} fails closed/unknown", "⚠️ hooks" in out
              and "✅ hook:" not in out and "❌ hook:" not in out, True)

    install_doctor_fixture()
    DATA["world"]["hooks"][0]["config"]["url"] += "-impostor"
    save_world()
    rc, out = run_doctor("--loop", "widgets")
    check("route-name suffix impostor not verified", "✅ hook:widgets-review" in out, False)

    # #1081: no recent backup archive is a warning, never a failure — exit 0, and exit 1 only
    # with --strict. (The fixture's own archive is what makes "a correct install passes" green.)
    install_doctor_fixture()
    shutil.rmtree(HOME / "backups")
    rc, out = run_doctor("--loop", "widgets")
    check("no backup archive warns without failing doctor", rc, 0)
    check("  as an unknown line that names the command",
          "⚠️ backup:fresh" in out and "hermes dk backup" in out, True)
    rc, out = run_doctor("--loop", "widgets", "--strict")
    check("  and --strict makes it a failure", rc, 1)
    install_doctor_fixture()
    rc, out = run_doctor("--loop", "widgets", "--strict")
    check("a fresh archive verifies backup:fresh, even --strict",
          (rc, "✅ backup:fresh" in out), (0, True))

    section("doctor — reading it")
    install_doctor_fixture()
    rc, out = run_doctor()
    check("without --loop it preflights every configured loop", rc, 0)
    check("  naming the loop", "[widgets] acme/widgets" in out, True)

    install_doctor_fixture()
    install_watchdog_state(load_loop())
    added = doctor_runtime_fixture()
    rc, out = run_doctor("--loop", "widgets", "--offline")
    check("--offline leaves eight checks undecided", rc, 0)
    # authorship (PR commits), gateway, hooks, the three token-expiry reads (#474), the
    # plugin version (#809) and the repository's root listing (toolchains:repo)
    check("  and counts them", "0 failed, 8 unknown" in out, True)
    check("  the repository's root is among them",
          "⚠️ toolchains:repo" in out and "the repository's root was not read" in out, True)
    check("  authorship is among them", "⚠️ authorship" in out, True)
    check("  the gateway is not probed", "⚠️ gateway" in out and "not probed" in out, True)
    check("  nor the hooks", "⚠️ hooks" in out, True)
    check("  and it says what to do about it", "verify the ⚠️ lines by hand" in out, True)

    # The runtime file must still be here for the --strict run: #67's ``runtime:*`` checks are
    # verified when it is present, so the only undecided lines are the two --offline probes
    # (gateway, hooks) and ``report``'s ``--strict`` note — "N undecided count as a failure" —
    # prints. Removing it first would turn ``runtime:*`` absent (a ❌), which ``report`` treats as
    # a real failure and (by design) does not dress up as a --strict verdict. Clean up after.
    rc, out = run_doctor("--loop", "widgets", "--offline", "--strict")
    check("--strict fails on an undecided check", rc, 1)
    check("  and says why", "--strict" in out, True)
    for path in added:
        path.unlink()

    install_doctor_fixture()
    for path in LOOPS_DIR.glob("*.json"):
        path.unlink()
    rc, out = run_doctor()
    check("no loops configured is not an error", (rc, out.strip()),
          (0, f"no loops configured in {LOOPS_DIR} — run "
              "`hermes dk setup` to create one"))
    rc, out = run_doctor("--loop", "nope")
    check("an unknown loop is refused", rc, 2)
    check("  with the reason", "cannot preflight loop" in out, True)

    # Own the doctor runtime file's lifetime: remove every path ``install_doctor_fixture`` created
    # so later groups (gates, observer) find no runtime file — an eligible gate then holds, fail
    # closed. Idempotent: a path a scenario already removed is skipped.
    for path in _runtime_added:
        path.unlink(missing_ok=True)
    _runtime_added.clear()


def _pinned_operator_home(func):
    """Run a group with ``HERMES_REAL_HOME`` pinned inside the temp root (#690).

    Every host path the checks in this area read resolves through ``runtime_detect._real_home()``.
    Without the pin a group resolves the *operator's* live home, and a fixture that needs a host
    Node (``runtime:node``) writes one there — over the real one.
    """
    import functools

    @functools.wraps(func)
    def run(*args, **kwargs):
        with fake_operator_home():
            return func(*args, **kwargs)

    return run


GROUPS = {
    "doctor": _pinned_operator_home(group_doctor),
}
