"""Issue #32: each seat's isolated turn runs its own Hermes profile's model, provider and key.

No real Hermes, credentials, ~/.hermes or network: a throwaway HERMES_HOME holds fake profiles,
and a fake ``hermes_cli`` package (the same entry points the resolver imports from the real
Hermes source tree) resolves them. The model upstream is never contacted.
"""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from diaktoros.state import ledger  # noqa: E402
from diaktoros.run_supervisor import turn_prompts  # noqa: E402
from diaktoros.run_supervisor import pr_facts  # noqa: E402
from diaktoros import cli, config, doctor, gh, seat_model, trusted_turn  # noqa: E402
from diaktoros.doctor import seat_checks  # noqa: E402
from diaktoros.run_supervisor import Supervisor  # noqa: E402

HEAD = "a" * 40
# What the parent process holds under a provider variable: a plain marker, not secret-shaped (a
# token-shaped literal is what the Hermes plugin guard flags, #36), that no seat may pick up.
PARENT_LEAK = "parent-process-leak-9999"
KEYS = {"rev": "REVIEWER-PROFILE-KEY-1111", "fix": "FIXER-PROFILE-KEY-2222",
        "adj": "ADJUDICATOR-PROFILE-KEY-3333"}

# The wire functions doctor's describe step asks Hermes (seat_model.HERMES_WIRE_FUNCTIONS), in
# miniature, appended to the fake modules below — and by test_oauth_seats.py to its own.
FAKE_WIRE_AUTH = """
BUILT_INS = {"openrouter", "custom", "deepseek", "nous", "anthropic", "claude", "claude-code",
             "minimax", "minimax-oauth", "kimi-coding", "opencode-zen", "opencode-go",
             "bedrock", "geminiish", "openai-codex", "xai-oauth", "qwen-oauth"}
def resolve_provider(requested=None, **_):
    name = (requested or "auto").strip().lower()
    if name in BUILT_INS:
        return name
    raise ValueError("Unknown provider '" + name + "'.")
"""
FAKE_WIRE_RUNTIME = """
_ALIASES = {"openai": "chat_completions", "chat-completions": "chat_completions",
            "responses": "codex_responses", "anthropic": "anthropic_messages",
            "anthropic-messages": "anthropic_messages", "messages": "anthropic_messages",
            "bedrock": "bedrock_converse"}
_MODES = {"chat_completions", "codex_responses", "anthropic_messages", "bedrock_converse",
          "codex_app_server"}
def _parse_api_mode(raw):
    mode = _ALIASES.get(str(raw or "").strip().lower(), str(raw or "").strip().lower())
    return mode if mode in _MODES else None
def _detect_api_mode_for_url(base_url):
    from urllib.parse import urlsplit
    parts = urlsplit((base_url or "").strip().lower())
    path = parts.path.rstrip("/")
    if parts.hostname == "api.anthropic.com" or path.endswith(("/anthropic", "/anthropic/v1")):
        return "anthropic_messages"
    return None
"""

# A miniature of the Hermes entry points the resolver uses. Resolution reads only HERMES_HOME
# and the environment load_hermes_dotenv fills from the profile's .env, like the real one.
FAKE_HERMES = {
    "hermes_cli/__init__.py": "",
    "hermes_cli/env_loader.py": """
        import os
        def load_hermes_dotenv(*, hermes_home=None, **_):
            path = os.path.join(str(hermes_home), ".env")
            if os.path.exists(path):
                with open(path) as handle:
                    for line in handle:
                        if "=" in line:
                            name, value = line.strip().split("=", 1)
                            os.environ[name] = value
    """,
    "hermes_cli/config.py": """
        import json, os
        def load_config():
            with open(os.path.join(os.environ["HERMES_HOME"], "config.yaml")) as handle:
                return json.load(handle)
        def get_compatible_custom_providers(config):
            return config.get("custom_providers") or []
    """,
    "hermes_cli/auth.py": """
        class _P:
            def __init__(self, auth_type):
                self.auth_type = auth_type
        PROVIDER_REGISTRY = {"deepseek": _P("api_key"), "someoauth": _P("oauth_device_code"),
                             "nous": _P("oauth_device_code")}
    """,
    "hermes_cli/runtime_provider.py": """
        import os
        from hermes_cli.config import load_config
        def _get_model_config():
            return dict(load_config().get("model") or {})
        def resolve_requested_provider(requested=None):
            return str(_get_model_config().get("provider") or "auto").lower()
        def resolve_runtime_provider(**_):
            open(os.path.join(os.environ["HERMES_HOME"], "resolved.marker"), "w").close()
            cfg = _get_model_config()
            provider = resolve_requested_provider()
            if provider == "openrouter":
                key = os.environ.get("OPENROUTER_API_KEY", "")
                if not key:
                    raise RuntimeError("No usable credentials found for provider 'openrouter'.")
                return {"provider": "openrouter", "api_mode": "chat_completions",
                        "base_url": "https://openrouter.test/api/v1", "api_key": key}
            if provider == "deepseek":
                return {"provider": "deepseek", "api_mode": "chat_completions",
                        "base_url": cfg.get("base_url", ""), "api_key": os.environ.get("DEEPSEEK_API_KEY", "")}
            if provider == "geminiish":
                return {"provider": "geminiish", "api_mode": "gemini_native",
                        "base_url": "https://gemini.test", "api_key": "G-KEY-0000"}
            if provider.startswith("custom:"):
                name = provider.split(":", 1)[1]
                for entry in load_config().get("custom_providers") or []:
                    if entry["name"].lower() == name:
                        return {"provider": "custom", "api_mode": "chat_completions",
                                "base_url": entry["base_url"], "api_key": entry["api_key"]}
            raise RuntimeError("Unknown provider " + provider)
    """,
    # The functions doctor's describe step asks (seat_model.HERMES_WIRE_FUNCTIONS): a miniature of
    # the pinned Hermes's own. HermesAgreement checks doctor against the real ones.
    "hermes_cli/runtime_provider_custom.py": """
        from hermes_cli.config import load_config
        _DIRECT_API_BASE_URLS = {"openai": "https://api.openai.com/v1"}
        def get_secret_str(name, default=""):
            raise AssertionError("doctor's describe step must never read a secret")
        def _get_named_custom_provider(requested):
            from hermes_cli.runtime_provider import _parse_api_mode
            name = requested.strip().lower()
            bare = name.split(":", 1)[1] if name.startswith("custom:") else name
            cfg = load_config()
            for key, entry in (cfg.get("providers") or {}).items():
                if bare in (key.lower(), str(entry.get("name") or "").lower()):
                    return {"name": entry.get("name", key), "provider_key": key,
                            "base_url": entry.get("base_url") or entry.get("url") or "",
                            "api_mode": _parse_api_mode(entry.get("api_mode") or entry.get("transport")),
                            "model": entry.get("default_model", "")}
            for entry in cfg.get("custom_providers") or []:
                if bare == str(entry.get("name") or "").lower():
                    return {"name": entry["name"], "base_url": entry.get("base_url") or "",
                            "api_mode": _parse_api_mode(entry.get("api_mode")),
                            "model": entry.get("model", "")}
            return None
        def _opencode_family_for_custom(requested, base_url):
            return None
    """,
    "hermes_cli/models.py": """
        def opencode_model_api_mode(family, model):
            return "chat_completions"
    """,
    "hermes_cli/model_catalog.py": """
        def _get_provider_block(provider):
            if provider == "openrouter":
                return {"models": [{"id": "vendor/model-a"}, {"id": "vendor/model-b"}]}
            return None
        def _block_ids(block):
            return [(m["id"], m) for m in (block or {}).get("models", [])]
    """,
}


# What a turn on the Messages wire is built from (``HERMES_MESSAGES_NAMES``), where Hermes defines
# each: doctor looks them up and calls none. A fixture with its own is left alone.
FAKE_MESSAGES = {
    "agent/__init__.py": "",
    "agent/anthropic_credentials.py": "def anthropic_route_is_oauth(*a, **k): raise AssertionError\n",
    "agent/anthropic_adapter.py": (
        "_OAUTH_ONLY_BETAS = []\n"
        "def _called(*a, **k): raise AssertionError('doctor must only look these up')\n"
        "_common_betas_for_base_url = _get_claude_code_version = _called\n"
        "_auth_style = _attribution_headers = _called\n"),
    "agent/anthropic_endpoints.py": "def _is_nous_portal_endpoint(*a, **k): raise AssertionError\n",
    "agent/anthropic_message_convert.py": "def normalize_model_name(*a, **k): raise AssertionError\n",
}


def add_wire_functions(source: pathlib.Path) -> None:
    """Append the miniature wire functions to a fake Hermes's auth and runtime_provider, and give
    it the Messages names it does not have."""
    for name, body in FAKE_MESSAGES.items():
        if not (source / name).exists():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(body)
    for name, extra in (("hermes_cli/auth.py", FAKE_WIRE_AUTH),
                        ("hermes_cli/runtime_provider.py", FAKE_WIRE_RUNTIME)):
        path = source / name
        path.write_text(path.read_text() + "\n" + extra)


def write_profile(home: pathlib.Path, name: str, model: dict, env: dict | None = None,
                  extra: dict | None = None) -> pathlib.Path:
    path = home if name == "default" else home / "profiles" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "config.yaml").write_text(json.dumps({"model": model, **(extra or {})}))
    if env:
        (path / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        (path / ".env").chmod(0o600)
    return path


def write_yaml_profile(home: pathlib.Path, name: str, model: dict) -> pathlib.Path:
    """A profile whose config.yaml is YAML — comments and block mappings, as Hermes writes it.

    ``write_profile`` writes JSON, which the fake ``hermes_cli`` reads with ``json.load``. That
    covers the describe path only for readers that accept JSON, and a suite that never hands the
    resolver real YAML cannot tell a working reader chain from a broken one (#46).
    """
    path = home if name == "default" else home / "profiles" / name
    path.mkdir(parents=True, exist_ok=True)
    lines = ["# profile config, as Hermes writes it", "model:", f"  default: {model['default']}"]
    if model.get("provider"):
        lines.append(f"  provider: {model['provider']}")
    (path / "config.yaml").write_text("\n".join(lines) + "\n")
    return path


def block_reader(source: pathlib.Path, reader: str) -> None:
    """Shadow ``reader`` in the fake Hermes source, so importing it there raises ImportError.

    The resolver's child puts that directory first on ``sys.path``, so a module here wins over
    anything installed — the same way the interpreter the host picks decides it for real.
    """
    if reader == "yaml":
        (source / "yaml.py").write_text('raise ImportError("no PyYAML in this interpreter")\n')
        return
    (source / "ruamel").mkdir(exist_ok=True)
    (source / "ruamel" / "__init__.py").write_text(
        'raise ImportError("no ruamel.yaml in this interpreter")\n')


def resolver_venv(dest: pathlib.Path) -> str:
    """A venv whose child can import the YAML readers this interpreter has — and nothing else.

    A bare ``bin/python`` symlink is not a venv — no ``pyvenv.cfg``, no ``site-packages`` — so the
    child silently resolves its base interpreter's modules instead, and that is where a YAML reader
    is missing in the first place (#46). Linking the whole site-packages would also make a *real*
    Hermes importable inside the child, which the tests that simulate a broken install rely on not
    happening, so only the readers are linked.
    """
    import sysconfig
    (dest / "bin").mkdir(parents=True, exist_ok=True)
    python = dest / "bin" / "python"
    if not python.exists():
        python.symlink_to(sys.executable)
    (dest / "pyvenv.cfg").write_text(f"home = {pathlib.Path(sys.executable).parent}\n"
                                     "include-system-site-packages = false\n"
                                     f"version = {sys.version.split()[0]}\n")
    packages = dest / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    packages.mkdir(parents=True, exist_ok=True)
    # Scan every directory this interpreter actually resolves modules from — sys.path first (a
    # PYTHONPATH'd Hermes install venv puts its site-packages there and nowhere else), then the
    # sysconfig/site directories as the fallback for a plain install. Linking only purelib made
    # the venv invisible to a YAML reachable only through PYTHONPATH, so doctor reported
    # "no YAML library" under a Hermes profile while CI (yaml in purelib) stayed green.
    import site
    sources = [sysconfig.get_paths()["purelib"], sysconfig.get_paths()["platlib"],
               *site.getsitepackages(), *sys.path]
    for source in dict.fromkeys(pathlib.Path(p) for p in sources):
        if not source.is_dir():
            continue
        for entry in source.iterdir():
            if entry.name.split(".")[0] in ("yaml", "ruamel") or entry.name.startswith("_yaml"):
                link = packages / entry.name
                if not link.exists():
                    link.symlink_to(entry)
    return str(dest)


def _have(module: str) -> bool:
    """Is ``module`` importable here? ``find_spec`` raises for a dotted name whose parent is
    missing, which is not the same answer as "not installed"."""
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


HAS_RUAMEL = _have("ruamel.yaml")
HAS_READER = HAS_RUAMEL or _have("yaml")


# Runtime overrides no turn can use (#3669): (name, what is wrong in the block, the reason given).
BAD_OVERRIDES = (
    ("plain http", {"upstream": "http://o.test/v1/chat/completions"}, "must use HTTPS, got 'http'"),
    ("wrong suffix", {"upstream": "https://o.test/v1/completions"}, "upstream must be https://"),
    ("port not a number", {"upstream": "https://o.test:abc/v1/chat/completions"}, "a port from 1"),
    ("port too high", {"upstream": "https://o.test:70000/v1/chat/completions"}, "a port from 1"),
    ("port zero", {"upstream": "https://o.test:0/v1/chat/completions"}, "a port from 1"),
    ("open bracket", {"upstream": "https://[::1/v1/chat/completions"}, "a valid host"),
    ("blank model", {"model": "  "}, "model is blank"),
)


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.home = self.root / "hermes"
        self.home.mkdir()
        source = self.root / "hermes-agent"
        for name, body in FAKE_HERMES.items():
            (source / name).parent.mkdir(parents=True, exist_ok=True)
            (source / name).write_text(textwrap.dedent(body))
        add_wire_functions(source)
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin" / "python").symlink_to(sys.executable)
        self.settings = {"source": str(source), "venv": resolver_venv(venv),
                         "runtime": str(self.root), "rust": str(self.root)}
        write_profile(self.home, "rev", {"default": "vendor/rev-model", "provider": "openrouter"},
                      {"OPENROUTER_API_KEY": KEYS["rev"]})
        write_profile(self.home, "fix", {"default": "fix-model", "provider": "custom:acme",
                                         "base_url": "https://acme.test/v1"},
                      extra={"custom_providers": [{"name": "Acme", "base_url": "https://acme.test/v1",
                                                   "api_key": KEYS["fix"]}]})
        write_profile(self.home, "adj", {"default": "deepseek-chat", "provider": "deepseek",
                                         "base_url": "https://api.deepseek.test/v1"},
                      {"DEEPSEEK_API_KEY": KEYS["adj"]})
        write_profile(self.home, "default", {"default": "claude-x", "provider": "bedrock"})
        self.loop = {"id": "demo", "repo": "acme/widgets", "base": "main", "state_dir": str(self.root / "state"),
                     "unattended_fixer_push": True,
                     "read_token": "reader", "tokens": {},
                     "seats": {"reviewer": {"profile": "rev", "login": "reviewer"},
                               "fixer": {"profile": "fix", "login": "fixer"}},
                     "adjudicator": {"route": "breach", "profile": "adj"}}
        # The parent process holds a provider key of its own (Hermes loads the launch profile's
        # .env into os.environ): it must never satisfy a seat's resolution.
        env = {k: v for k, v in os.environ.items()
               if k not in ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY")}
        # DIAKTOROS_CONFIG_DIR too: an exported one would otherwise point the host policy (and
        # its lock) at the operator's review-loops.d, not this fixture's (as in #115).
        env.update(HERMES_HOME=str(self.home), OPENROUTER_API_KEY=PARENT_LEAK,
                   DIAKTOROS_CONFIG_DIR=str(self.home / "review-loops.d"))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def key_file(self, name: str, value: str) -> str:
        path = self.root / name
        path.write_text(value + "\n")
        path.chmod(0o600)
        return str(path)

    def override(self, **change) -> dict:
        """A usable runtime override (a seat's block, or the legacy trio), with ``change``."""
        return {"model": "o-model", "upstream": "https://o.test/v1/chat/completions",
                "key_file": self.key_file("o.key", "OVERRIDE-KEY-4444"), **change}

    def doctor_check(self, settings: dict, loop: dict | None = None):
        """Doctor's ``model:reviewer`` for ``settings``; reading any key file is an error."""
        path = self.home / "diaktoros-runtime.json"
        path.write_text(json.dumps(settings))
        path.chmod(0o600)
        with mock.patch.object(seat_model, "_read_key_file",
                               side_effect=AssertionError("read the key")):
            checks = {c.name: c for c in seat_checks.check_seat_models(loop or self.loop)}
        return checks["model:reviewer"]


class ProfileResolution(Base):
    def test_each_seat_gets_its_own_profile_model_provider_and_key(self):
        got = {seat: seat_model.resolve_seat(self.loop, seat, self.settings)
               for seat in ("reviewer", "fixer", "adjudicator")}
        self.assertEqual(
            {seat: (i.origin, i.profile, i.provider, i.model, i.upstream, i.key) for seat, i in got.items()},
            {"reviewer": ("profile", "rev", "openrouter", "vendor/rev-model",
                          "https://openrouter.test/api/v1/chat/completions", KEYS["rev"]),
             "fixer": ("profile", "fix", "custom:acme", "fix-model",
                       "https://acme.test/v1/chat/completions", KEYS["fix"]),
             "adjudicator": ("profile", "adj", "deepseek", "deepseek-chat",
                             "https://api.deepseek.test/v1/chat/completions", KEYS["adj"])})
        self.assertEqual(len({i.identity() for i in got.values()}), 3)
        for inference in got.values():
            self.assertNotIn(inference.key, repr(inference))
            self.assertNotIn(inference.key, inference.describe())

    def test_parent_environment_key_never_satisfies_a_seat(self):
        # The proof below is only as good as the value injected in setUp: pin that they agree, so
        # a one-sided merge of either line fails here instead of silently disarming the check.
        self.assertEqual(os.environ.get("OPENROUTER_API_KEY"), PARENT_LEAK)
        (self.home / "profiles" / "rev" / ".env").unlink()
        with self.assertRaises(seat_model.SeatModelError) as caught:
            seat_model.resolve_seat(self.loop, "reviewer", self.settings)
        self.assertIn("No usable credentials", str(caught.exception))
        self.assertNotIn(PARENT_LEAK, str(caught.exception))

    def test_unsupported_providers_are_refused_before_credentials_are_touched(self):
        for provider in ("bedrock", "copilot", "someoauth", "auto"):
            with self.subTest(provider=provider):
                path = write_profile(self.home, "rev", {"default": "m", "provider": provider})
                with self.assertRaisesRegex(seat_model.SeatModelError, "rev"):
                    seat_model.resolve_seat(self.loop, "reviewer", self.settings)
                self.assertFalse((path / "resolved.marker").exists())

    def test_unknown_api_mode_is_refused(self):
        write_profile(self.home, "rev", {"default": "m", "provider": "geminiish"})
        with self.assertRaisesRegex(seat_model.SeatModelError, "gemini_native.*cannot speak"):
            seat_model.resolve_seat(self.loop, "reviewer", self.settings)

    def test_plain_http_provider_is_refused(self):
        write_profile(self.home, "adj", {"default": "d", "provider": "deepseek",
                                         "base_url": "http://api.deepseek.test/v1"},
                      {"DEEPSEEK_API_KEY": KEYS["adj"]})
        with self.assertRaisesRegex(seat_model.SeatModelError, "HTTPS"):
            seat_model.resolve_seat(self.loop, "adjudicator", self.settings)

    def test_missing_profile_holds_with_a_reason(self):
        loop = {**self.loop, "seats": {**self.loop["seats"], "fixer": {"profile": "ghost"}}}
        with self.assertRaisesRegex(seat_model.SeatModelError, "profile ghost does not exist"):
            seat_model.resolve_seat(loop, "fixer", self.settings)
        with self.assertRaisesRegex(seat_model.SeatModelError, "no Hermes profile"):
            seat_model.resolve_seat({**loop, "seats": {"fixer": {}}}, "fixer", self.settings)

    def test_hermes_unavailable_fails_closed(self):
        settings = {**self.settings, "source": str(self.root / "nowhere")}
        with self.assertRaisesRegex(seat_model.SeatModelError, "not importable"):
            seat_model.resolve_seat(self.loop, "reviewer", settings)



class LaunchPreparation(Base):
    """Hermes's bootstrap may re-exec a process from a source checkout into its package manager's
    interpreter (``venv_sync.prepare_launch``, on a pending dependency sync), keeping its argv.
    The resolver keeps ``-E``, so the relaunched child cannot import Hermes and its answer lands on
    the swapped stdout: every seat read "Hermes gave no answer (rc=0)" on a live install."""

    def relaunching_hermes(self) -> None:
        # What that bootstrap does, in the fake Hermes the resolver imports: unless launch
        # preparation is disabled, re-exec once with the same command line; the relaunched
        # interpreter then lacks a dependency.
        loader = pathlib.Path(self.settings["source"]) / "hermes_cli" / "env_loader.py"
        loader.write_text(textwrap.dedent("""
            import os, sys
            if os.environ.get("HERMES_DISABLE_LAZY_INSTALLS") != "1":
                if not os.environ.get("FAKE_HERMES_RELAUNCHED"):
                    os.environ["FAKE_HERMES_RELAUNCHED"] = "1"
                    os.execv(sys.executable, sys.orig_argv)
                raise ModuleNotFoundError("No module named 'dotenv'")
        """) + loader.read_text())

    def test_the_resolver_is_not_relaunched_by_hermes_launch_preparation(self):
        self.relaunching_hermes()
        inference = seat_model.resolve_seat(self.loop, "reviewer", self.settings)
        self.assertEqual(inference.model, "vendor/rev-model")

    def test_no_answer_names_what_the_child_said(self):
        said = ('{"kind": "unavailable", "error": "Hermes is not importable from /src '
                '(ModuleNotFoundError: No module named \'dotenv\')"}')
        def run(*_argv, stderr, **_kw):          # what the child says goes to a file (#2936)
            stderr.write(("notice\n" + said + "\n").encode())
            return subprocess.CompletedProcess([], 0, b"", None)
        with mock.patch.object(seat_model.subprocess, "run", side_effect=run):
            with self.assertRaises(seat_model.SeatModelError) as caught:
                seat_model.run_resolver("rev", "resolve", self.settings)
        self.assertIn("No module named 'dotenv'", str(caught.exception))
        self.assertIn("Hermes gave no answer (rc=0)", str(caught.exception))

class Precedence(Base):
    def test_per_seat_override_beats_the_profile(self):
        settings = {**self.settings, "seats": {"fixer": {
            "model": "override-model", "upstream": "https://override.test/v1/chat/completions",
            "key_file": self.key_file("fixer.key", "OVERRIDE-KEY-4444")}}}
        fixer = seat_model.resolve_seat(self.loop, "fixer", settings)
        self.assertEqual((fixer.origin, fixer.model, fixer.key), ("override", "override-model",
                                                                  "OVERRIDE-KEY-4444"))
        self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).origin, "profile")

    def test_unreadable_override_key_file_is_a_seat_model_error(self):
        for mode in (0o000, 0o200):
            with self.subTest(mode=oct(mode)):
                key = self.key_file(f"unreadable{mode:o}.key", "OVERRIDE-KEY-4444")
                os.chmod(key, mode)
                self.addCleanup(os.chmod, key, 0o600)
                settings = {**self.settings, "seats": {"fixer": {
                    "model": "override-model", "upstream": "https://override.test/v1/chat/completions",
                    "key_file": key}}}
                with self.assertRaisesRegex(seat_model.SeatModelError, f"chmod 600 {key}"):
                    seat_model.resolve_seat(self.loop, "fixer", settings)

    def test_key_file_read_error_is_a_seat_model_error(self):
        key = self.key_file("racy.key", "OVERRIDE-KEY-4444")
        with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError(13, "denied")):
            with self.assertRaisesRegex(seat_model.SeatModelError, "could not be read"):
                seat_model._read_key_file(key, "seats.fixer")

    def test_legacy_trio_only_when_the_profile_cannot_resolve(self):
        settings = {**self.settings, "model": "legacy-model",
                    "upstream": "https://legacy.test/v1/chat/completions",
                    "key_file": self.key_file("legacy.key", "LEGACY-KEY-5555")}
        self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).origin, "profile")
        loop = {**self.loop, "adjudicator": {"route": "breach", "profile": "default"}}
        adj = seat_model.resolve_seat(loop, "adjudicator", settings)
        self.assertEqual((adj.origin, adj.model), ("legacy", "legacy-model"))
        self.assertIn("bedrock", adj.warning)

    @mock.patch("diaktoros.seat_model.rust_required", new=lambda: False)   # Linux's rule
    def test_runtime_file_shapes(self):
        base = {k: "/x" for k in seat_model.HOST_KEYS}
        seat_model.parse_runtime(base)
        seat_model.parse_runtime({**base, "model": "m", "upstream": "u", "key_file": "k"})
        seat_model.parse_runtime({**base, "seats": {"reviewer": {"model": "m", "upstream": "u",
                                                                 "key_file": "k"}}})
        for bad in ({**base, "model": "m"}, {k: "/x" for k in ("source", "venv")},
                    {**base, "rust": 1}, {**base, "rust": None}, {**base, "extra": 1}, {**base, "seats": {"observer": {}}},
                    {**base, "seats": {"fixer": {"model": "m"}}}, [], {**base, "source": ""},
                    {**base, "node": 22}, {**base, "node": None}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                seat_model.parse_runtime(bad)
        for rust in ("/opt/toolchain", ""):       # optional: a toolchain, or "" for none
            with self.subTest(rust=rust):
                seat_model.parse_runtime({**base, "rust": rust})
        for node in ("/opt/node-v22", ""):        # optional (#1149): a root, or "" for none
            with self.subTest(node=node):
                seat_model.parse_runtime({**base, "node": node})


@contextlib.contextmanager
def real_launch(seen: dict):
    """``trusted_turn.run_turn`` for real up to its sandbox: the code snapshot, the PR checkout's
    staging, the inference proxy and the bubblewrap run itself are faked, as
    ``test_contained_launch`` fakes them; ``seen['argv']`` is the command ``contained`` built."""
    from diaktoros import contained

    def stage(_loop, **kw):
        kw["sandbox_root"].mkdir()
        return kw["sandbox_root"]

    def run(**kw):
        seen["argv"] = contained.command(**{k: v for k, v in kw.items() if k not in ("timeout", "stop")})
        return subprocess.CompletedProcess([], 0, "", "")

    class Inference:
        def __init__(self, directory, *a, **k):
            self.directory, self.last_activity, self.last_error = directory, "", ""

        def __enter__(self):
            self.directory.mkdir()
            (self.directory / "model.sock").touch()     # is_socket is patched below
            return self

        def __exit__(self, *a):
            return False
    with mock.patch.object(trusted_turn, "_safe_code_snapshot",
                           side_effect=lambda src, dst: dst.mkdir() or []), \
            mock.patch.object(trusted_turn.trusted_fetch, "stage", side_effect=stage), \
            mock.patch.object(trusted_turn.inference_proxy, "InferenceCapability", Inference), \
            mock.patch.object(contained.Path, "is_socket", return_value=True), \
            mock.patch.object(contained, "run", side_effect=run):
        yield


class Worker(Base):
    """The production worker hands run_turn the row's own seat resolution, or holds the run."""

    def run_seat(self, seat: str, settings: dict | None = None, loop: dict | None = None,
                 turn=None, pr=None, calls: dict | None = None, prior_error=None,
                 launch: bool = False):
        """The worker's production turn for a ``seat`` row. ``run_turn`` is faked, unless
        ``launch``: then it runs for real up to its sandbox (``real_launch``), and ``seen['argv']``
        is the bubblewrap command it built."""
        runtime = self.root / "runtime.json"
        runtime.write_text(json.dumps(settings or self.settings))
        runtime.chmod(0o600)
        sup = Supervisor(self.root / "ledger.sqlite", production_config=runtime, hermes_home=self.home)
        with mock.patch.object(sup, "_spawn"):
            sup.enqueue(f"d-{seat}", "acme/widgets", 7, HEAD, seat)
        with ledger.connect(sup.db) as con:
            # A fixer row is launched only when admitted with pushes on (the gate holds it otherwise).
            con.execute("UPDATE runs SET state='launching', owner='w', generation='g', "
                        "push_admitted=1, error=? WHERE delivery=?", (prior_error, f"d-{seat}"))
            run_id = con.execute("SELECT id FROM runs WHERE delivery=?", (f"d-{seat}",)).fetchone()[0]
        seen = {}

        def run_turn(_loop, scope, **kw):
            seen.update(kw, role=scope.role)
            return turn(kw) if turn else 0
        pr = {"number": 7, "head": {"sha": HEAD, "ref": "fix-7"}} if pr is None else pr
        with mock.patch.object(config, "by_repo", return_value=loop or self.loop), \
             mock.patch.object(gh, "api", return_value=pr) as api, \
             mock.patch.object(gh, "reviews", return_value=[]), \
             mock.patch.object(gh, "review_state", return_value="CHANGES_REQUESTED"), \
             mock.patch("diaktoros.gate.latest_effective_review_at_head", return_value={}), \
             mock.patch.object(pr_facts, "adjudication_state",
                               return_value=("ok", {"reviews": [], "marker": {"rounds": 3}})), \
             mock.patch("diaktoros.state.state_for") as state_for, \
             mock.patch.object(turn_prompts, "isolated_prompt", return_value="PROMPT"), \
             mock.patch.object(pr_facts, "pr_change",
                               return_value=pr_facts.PRChange("CHANGE", "DIFF")), \
             (real_launch(seen) if launch
              else mock.patch.object(trusted_turn, "run_turn", side_effect=run_turn)), \
             mock.patch.object(sup, "recover"):
            state_for.return_value.breach_start.return_value = {"ok": True}
            sup._run_production(run_id, "w")
            called_github = api.called
            if calls is not None:
                calls["breach_resume"] = state_for.return_value.breach_resume.call_args_list
                with ledger.connect(sup.db) as con:
                    calls["detail"] = con.execute("SELECT detail FROM runs WHERE id=?",
                                                  (run_id,)).fetchone()[0]
        with ledger.connect(sup.db) as con:
            row = con.execute("SELECT state, error FROM runs WHERE id=?", (run_id,)).fetchone()
        return seen, row, called_github

    def test_a_native_turn_with_no_rust_is_held_before_it_is_launched_or_counted(self):
        """#2845: on macOS a runtime file without ``rust`` parsed, the turn was counted against
        the daily cap, and it then died on ``Path(None)`` in the native backend. The worker now
        refuses the file where it reads it: nothing is launched and nothing is counted."""
        from diaktoros import pacing, seat_model
        bare = {k: v for k, v in self.settings.items() if k != "rust"}
        for settings in (bare, {**bare, "rust": ""}):
            with self.subTest(recorded="rust" in settings), \
                    mock.patch.object(seat_model, "rust_required", return_value=True), \
                    mock.patch.object(pacing, "count_turn") as counted:
                seen, row, _ = self.run_seat("reviewer", settings=settings)
                self.assertEqual(seen, {}, "no turn was launched")
                self.assertIn("invalid production configuration", str(row[1]))
                self.assertNotEqual(row[0], "succeeded")
                counted.assert_not_called()
        with mock.patch.object(seat_model, "rust_required", return_value=True):
            seen, _, _ = self.run_seat("reviewer", settings=self.settings)
        self.assertEqual(seen.get("role"), "reviewer", "with a toolchain recorded the turn runs")
        with mock.patch.object(seat_model, "rust_required", return_value=False):
            seen, _, _ = self.run_seat("reviewer", settings=bare)
        self.assertEqual(seen.get("role"), "reviewer", "and on Linux none is needed")

    def test_the_turn_gets_the_runtime_files_node_under_the_workers_own_environment(self):
        """#1149: the worker is spawned with ``PATH=/usr/bin:/bin`` and ``HOME`` the Hermes home,
        which hide the operator's Node from any lookup. The turn mounts the runtime file's."""
        node = self.root / "operator" / ".hermes" / "node"
        (node / "bin").mkdir(parents=True)
        (node / "bin" / "node").write_text("#!/bin/sh\necho v22.0.0\n")
        (node / "bin" / "node").chmod(0o755)
        worker_env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "HERMES_HOME": str(self.home)}
        with mock.patch.dict(os.environ, worker_env, clear=True):
            seen, _, _ = self.run_seat("reviewer", settings={**self.settings, "node": str(node)})
            self.assertEqual(seen.get("node"), node)
            seen, _, _ = self.run_seat("fixer", settings=self.settings)   # none recorded
            self.assertIn("node", seen)
            self.assertIsNone(seen["node"])

    def test_the_workers_sandbox_command_mounts_the_runtime_files_node(self):
        """#1149, end to end: the worker, in its own environment, reads the runtime file, and the
        command its real ``run_turn`` builds binds that Node at /opt/node, first on PATH. With no
        ``node`` recorded there is neither, though the operator has a Node."""
        node = self.root / "operator" / ".hermes" / "node"
        (node / "bin").mkdir(parents=True)
        (node / "bin" / "node").write_text("#!/bin/sh\necho v22.0.0\n")
        (node / "bin" / "node").chmod(0o755)
        worker_env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "HERMES_HOME": str(self.home)}
        for settings, mounted in (({**self.settings, "node": str(node)}, True), (self.settings, False)):
            with self.subTest(mounted=mounted), mock.patch.dict(os.environ, worker_env, clear=True):
                seen, _, _ = self.run_seat("reviewer", settings=settings, launch=True)
                argv = seen["argv"]
                at = next(i for i in range(len(argv) - 1) if argv[i:i + 2] == ["--setenv", "PATH"])
                binds = [argv[i:i + 3] for i in range(len(argv) - 2) if argv[i + 2:i + 3] == ["/opt/node"]]
                if mounted:
                    self.assertEqual(binds, [["--ro-bind", str(node), "/opt/node"]])
                    self.assertEqual(argv[at + 2], "/opt/venv/bin:/opt/rust/bin:/opt/node/bin:/usr/bin:/bin")
                else:
                    self.assertEqual(binds, [])
                    self.assertNotIn("/opt/node", argv[at + 2])

    @mock.patch("diaktoros.seat_model.rust_required", new=lambda: False)   # Linux's rule
    def test_a_production_turn_with_no_recorded_rust_mounts_none_and_prefetches_with_none(self):
        """#2836 review, F3: the worker's real launch on a runtime file with no ``rust`` (absent
        or ``""``): the prefetch is asked with no toolchain and the sandbox mounts none."""
        from diaktoros import deps
        worker_env = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "HERMES_HOME": str(self.home)}
        bare = {k: v for k, v in self.settings.items() if k != "rust"}
        for settings in (bare, {**bare, "rust": ""}):
            with self.subTest(settings="rust" in settings), \
                    mock.patch.dict(os.environ, worker_env, clear=True), \
                    mock.patch.object(deps, "prepare", wraps=deps.prepare) as prepare:
                seen, row, _ = self.run_seat("reviewer", settings=settings, launch=True)
                argv = seen["argv"]
                self.assertIsNone(prepare.call_args.args[2], "the prefetch gets no toolchain")
                self.assertEqual(prepare.call_args.kwargs["seat"],
                                 (pathlib.Path(settings["venv"]), pathlib.Path(settings["runtime"]),
                                  None, None),
                                 "and can ask a sandbox mounted as this turn's is")
                self.assertNotIn("/opt/rust", argv)
                at = next(i for i in range(len(argv) - 1) if argv[i:i + 2] == ["--setenv", "PATH"])
                self.assertEqual(argv[at + 2], "/opt/venv/bin:/usr/bin:/bin")

    def test_a_review_whose_head_moved_before_launch_is_cancelled_for_the_new_head(self):
        """#2468: a head that moved between the claim and the launch cancels a review with the
        claim's own reason, so the watchdog delivers it to the new head. A fix still fails."""
        from diaktoros import run_supervisor
        moved = {"number": 7, "head": {"sha": "f" * 40, "ref": "fix-7"}}
        _, row, _ = self.run_seat("reviewer", pr=moved)
        self.assertEqual(row, ("cancelled", run_supervisor.REVIEW_HEAD_MOVED))
        _, row, _ = self.run_seat("fixer", pr=moved)
        self.assertEqual(row, ("failed", "isolated turn failed: ValueError: PR head moved"))

    def test_prewrite_turn_failures_keep_the_real_reason_and_retry(self):
        """#53: the exception's text and the sandbox output tail reach the ledger; a failure
        with nothing on the write-ahead record waits for a retry unless it is terminal."""
        def exits(code):
            def turn(kw):
                kw["observed"].update(stdout="thinking…", stderr="Error code: 503 - upstream overloaded")
                return code
            return turn

        def raises(exc):
            def turn(kw):
                raise exc
            return turn

        calls = {}
        _, row, _ = self.run_seat("reviewer", turn=exits(3), calls=calls)
        self.assertEqual(row, ("waiting", "turn exited with status 3"))
        self.assertIn("stderr: Error code: 503 - upstream overloaded", calls["detail"])
        _, row, _ = self.run_seat("reviewer", pr={"message": "Server Error"})
        self.assertEqual(row, ("failed", "isolated turn failed: ValueError: PR head moved"))
        _, row, _ = self.run_seat("fixer", pr=False)
        self.assertEqual(row, ("waiting", "isolated turn failed: RetryableError: PR unreadable "
                                          "before launch (GitHub read failed)"))
        _, row, _ = self.run_seat("reviewer", turn=raises(
            trusted_turn.TurnDenied("agent exited without a confirmed scoped write")))
        self.assertEqual(row, ("failed", "isolated turn failed: TurnDenied: agent exited without "
                                         "a confirmed scoped write"))
        _, row, _ = self.run_seat("reviewer", turn=raises(TimeoutError("sandbox run budget")))
        self.assertEqual(row, ("waiting", "isolated turn failed: TimeoutError: sandbox run budget"))
        _, row, _ = self.run_seat("reviewer", turn=raises(
            trusted_turn.TurnDenied("broker did not shut down")))
        self.assertEqual(row[0], "uncertain")
        calls = {}
        _, row, _ = self.run_seat("adjudicator", turn=exits(1), calls=calls)
        self.assertEqual(row, ("waiting", "turn exited with status 1"))
        self.assertEqual(len(calls["breach_resume"]), 1, "the marker is handed back for the retry")

    def test_an_exit_that_never_called_the_broker_is_retried_once_with_a_nudge(self):
        """#144: a turn that finished its work but never published (it never called the broker)
        waits for one retry, whose prompt opens with the nudge; a second such exit fails."""
        from diaktoros import run_supervisor

        def unpublished(kw):
            raise trusted_turn.TurnUnpublished(run_supervisor.UNPUBLISHED
                                               + " (it never called the broker)")
        for seat in ("fixer", "reviewer"):
            with self.subTest(seat=seat):
                seen, row, _ = self.run_seat(seat, turn=unpublished)
                self.assertEqual(seen["prompt"], "PROMPT")
                self.assertEqual(row[0], "waiting")
                self.assertIn("never called the broker", row[1])
                seen, row, _ = self.run_seat(seat, turn=unpublished, prior_error=row[1])
                self.assertEqual(seen["prompt"], run_supervisor.PUBLISH_NUDGE + "PROMPT")
                self.assertEqual(row[0], "failed")
        # An attempt that called the broker (a refused write) is never retried by this path.
        _, row, _ = self.run_seat("reviewer", turn=lambda kw: (_ for _ in ()).throw(
            trusted_turn.TurnDenied(run_supervisor.UNPUBLISHED)))
        self.assertEqual(row[0], "failed")

    def test_each_seat_turn_runs_with_its_own_model_and_key(self):
        expected = {"reviewer": ("vendor/rev-model", KEYS["rev"], "openrouter.test"),
                    "fixer": ("fix-model", KEYS["fix"], "acme.test"),
                    "adjudicator": ("deepseek-chat", KEYS["adj"], "api.deepseek.test")}
        for seat, (model, key, host) in expected.items():
            with self.subTest(seat=seat):
                seen, row, _ = self.run_seat(seat)
                self.assertEqual(row, ("succeeded", None))
                self.assertEqual((seen["role"], seen["model"], seen["key"]), (seat, model, key))
                self.assertIn(host, seen["upstream"])
                # Reviewer and fixer get the staged diff (#50); a ruling has none.
                self.assertEqual(seen["review_diff"], None if seat == "adjudicator" else "DIFF")
                others = {k for s, (_, k, _) in expected.items() if s != seat}
                self.assertFalse(others & {seen["key"]})

    def test_unresolvable_seat_is_held_before_any_github_read(self):
        loop = {**self.loop, "adjudicator": {"route": "breach", "profile": "default"}}
        seen, row, called_github = self.run_seat("adjudicator", loop=loop)
        self.assertEqual(seen, {})
        self.assertFalse(called_github)
        self.assertEqual(row[0], "failed")
        self.assertRegex(row[1], r"^seat model unresolved: profile default \(bedrock\).*cloud signing")

    def test_legacy_seven_key_runtime_still_runs(self):
        settings = {**self.settings, "model": "legacy-model",
                    "upstream": "https://legacy.test/v1/chat/completions",
                    "key_file": self.key_file("legacy.key", "LEGACY-KEY-5555")}
        loop = {**self.loop, "seats": {**self.loop["seats"], "reviewer": {"profile": "ghost"}}}
        seen, row, _ = self.run_seat("reviewer", settings, loop)
        self.assertEqual(row, ("succeeded", None))
        self.assertEqual((seen["model"], seen["key"]), ("legacy-model", "LEGACY-KEY-5555"))

    def test_a_bad_runtime_override_is_held_with_its_reason(self):
        """#3669: the worker holds the run as an unresolved seat, before any GitHub read; a port
        used to fail only when the proxy connected, an open bracket as a raw ValueError."""
        for name, change, reason in BAD_OVERRIDES:
            with self.subTest(name):
                settings = {**self.settings, "seats": {"reviewer": self.override(**change)}}
                seen, row, called_github = self.run_seat("reviewer", settings)
                self.assertEqual((seen, called_github, row[0]), ({}, False, "failed"))
                self.assertRegex(row[1], "^seat model unresolved: runtime seats.reviewer: .*" + reason)


class OverrideAgreement(Base):
    """#3669: doctor and the turn judge a runtime override by the same rule."""

    def test_doctor_fails_a_bad_seat_override_as_the_turn_does(self):
        for name, change, reason in BAD_OVERRIDES:
            with self.subTest(name):
                settings = {**self.settings, "seats": {"reviewer": self.override(**change)}}
                with self.assertRaisesRegex(seat_model.SeatModelError, reason) as caught:
                    seat_model.resolve_seat(self.loop, "reviewer", settings)
                check = self.doctor_check(settings)
                self.assertEqual(check.status, doctor.ABSENT)
                self.assertIn(str(caught.exception), check.detail)
                self.assertIn("will be held", check.detail)
                self.assertIn("seats.reviewer", check.fix)

    def test_doctor_fails_a_bad_legacy_fallback_as_the_turn_does(self):
        ghost = {**self.loop, "seats": {**self.loop["seats"], "reviewer": {"profile": "ghost"}}}
        for name, change, reason in BAD_OVERRIDES:
            with self.subTest(name):
                settings = {**self.settings, **self.override(**change)}
                with self.assertRaisesRegex(seat_model.SeatModelError, reason) as caught:
                    seat_model.resolve_seat(ghost, "reviewer", settings)
                check = self.doctor_check(settings, ghost)
                self.assertEqual(check.status, doctor.ABSENT)
                self.assertIn(str(caught.exception), check.detail)
                self.assertIn("will be held", check.detail)
                # A seat whose profile resolves never uses the trio, so it is not failed for it.
                self.assertEqual(self.doctor_check(settings).status, doctor.VERIFIED)

    def test_custom_paths_ports_and_ipv6_stay_valid(self):
        for upstream in ("https://o.test/chat/completions",
                         "https://o.test/custom/path/v2/chat/completions",
                         "https://o.test:8443/v1/chat/completions",
                         "https://o.test:65535/v1/chat/completions",
                         "https://o.test:/v1/chat/completions",
                         "https://[::1]/v1/chat/completions",
                         "https://[2001:db8::1]:8443/v1/chat/completions"):
            with self.subTest(upstream):
                settings = {**self.settings, "seats": {"reviewer": self.override(upstream=upstream)}}
                self.assertEqual(self.doctor_check(settings).status, doctor.VERIFIED)
                self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).upstream,
                                 upstream)

    def test_a_refused_upstream_never_repeats_its_credentials(self):
        settings = {**self.settings, "seats": {"reviewer": self.override(
            upstream="https://user:hunter2@o.test:abc/v1/chat/completions")}}
        check = self.doctor_check(settings)
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertNotIn("hunter2", check.detail + check.fix)


class ProfileEndpointAgreement(Base):
    """#3669: a profile endpoint the turn refuses is not verified by doctor, and doctor makes the
    turn's own choice between holding the seat and the legacy fallback."""

    BAD_URLS = (("port too high", "https://api.test:70000/v1", "a port from 1"),
                ("port not a number", "https://api.test:abc/v1", "a port from 1"),
                ("port zero", "https://api.test:0/v1", "a port from 1"),
                ("plain http", "http://api.test/v1", "must use HTTPS, got 'http'"))

    def bad_profiles(self):
        """Write each bad URL as a built-in provider's ``model.base_url``, then as a named entry's
        own; yields ``(case, reason)`` with the profile in place."""
        for name, url, reason in self.BAD_URLS:
            write_profile(self.home, "rev", {"default": "profile-model", "provider": "deepseek",
                                             "base_url": url}, {"DEEPSEEK_API_KEY": KEYS["rev"]})
            yield f"{name}, built-in", reason
            write_profile(self.home, "rev", {"default": "profile-model", "provider": "custom:acme"},
                          extra={"custom_providers": [{"name": "Acme", "base_url": url,
                                                       "api_key": KEYS["rev"]}]})
            yield f"{name}, named entry", reason

    def test_a_bad_profile_endpoint_without_a_fallback_fails_as_the_turn_does(self):
        for case, reason in self.bad_profiles():
            with self.subTest(case):
                with self.assertRaisesRegex(seat_model.SeatModelError, reason) as caught:
                    seat_model.resolve_seat(self.loop, "reviewer", self.settings)
                check = self.doctor_check(self.settings)
                self.assertEqual(check.status, doctor.ABSENT)
                self.assertIn(str(caught.exception), check.detail)
                self.assertIn("will be held", check.detail)
                self.assertIn("base_url", check.fix)

    def test_a_bad_profile_endpoint_with_a_fallback_names_the_model_that_runs(self):
        for case, reason in self.bad_profiles():
            with self.subTest(case):
                settings = {**self.settings, **self.override(model="fallback-model")}
                turn = seat_model.resolve_seat(self.loop, "reviewer", settings)
                self.assertEqual((turn.origin, turn.model), ("legacy", "fallback-model"))
                check = self.doctor_check(settings)
                self.assertEqual(check.status, doctor.UNKNOWN)
                self.assertIn("LEGACY runtime model fallback-model", check.detail)
                self.assertRegex(check.detail, reason)

    # Names ``profile_endpoint`` reads that ``HERMES_WIRE_FUNCTIONS`` does not require: (what this
    # Hermes lacks, the module, the line that removes it, the provider whose endpoint needs it).
    DRIFTS = (("registry", "auth", "del PROVIDER_REGISTRY", "deepseek"),
              ("registry row", "auth", "del PROVIDER_REGISTRY['deepseek']", "deepseek"),
              ("row's auth type", "auth", "del PROVIDER_REGISTRY['deepseek'].auth_type", "deepseek"),
              ("direct aliases", "runtime_provider_custom", "del _DIRECT_API_BASE_URLS", "deepseek"),
              ("anthropic helper", "runtime_provider", "", "anthropic"),
              ("codex helper", "runtime_provider", "", "openai-codex"))

    def drifted(self):
        """Each of ``DRIFTS`` in turn, as ``(case, provider)`` with the fake Hermes changed."""
        for case, module, line, provider in self.DRIFTS:
            path = pathlib.Path(self.settings["source"]) / "hermes_cli" / f"{module}.py"
            whole = path.read_text()
            path.write_text(f"{whole}\n{line}\n")
            try:
                yield case, provider
            finally:
                path.write_text(whole)

    def endpoint_profile(self, provider: str, url: str, **extra) -> None:
        write_profile(self.home, "rev", {"default": "profile-model", "provider": provider,
                                         "base_url": url}, {"DEEPSEEK_API_KEY": KEYS["rev"]}, extra)

    def test_a_bad_endpoint_hermes_cannot_place_is_unknown_never_verified(self):
        """A Hermes lacking a name the endpoint question needs: the turn still refuses the URL (or
        falls back), so doctor says it could not tell, and what happens if the URL is used."""
        legacy = {**self.settings, **self.override(model="fallback-model")}
        for case, provider in self.drifted():
            self.endpoint_profile(provider, "https://api.test:70000/v1")
            for settings, outcome in ((self.settings, "the reviewer turn will be held"),
                                      (legacy, "LEGACY runtime model fallback-model")):
                with self.subTest(case, outcome=outcome):
                    if provider == "deepseek" and settings is legacy:
                        turn = seat_model.resolve_seat(self.loop, "reviewer", settings)
                        self.assertEqual((turn.origin, turn.model), ("legacy", "fallback-model"))
                    elif provider == "deepseek":
                        with self.assertRaisesRegex(seat_model.SeatModelError, "a port from 1"):
                            seat_model.resolve_seat(self.loop, "reviewer", settings)
                    check = self.doctor_check(settings)
                    self.assertEqual(check.status, doctor.UNKNOWN)
                    self.assertIn("could not tell whether this Hermes sends the turn", check.detail)
                    self.assertIn("a port from 1", check.detail)
                    self.assertIn(outcome, check.detail)
                    self.assertIn("selftest", check.fix)

    def test_an_undecided_endpoint_does_not_soften_or_invent_a_problem(self):
        """A usable URL is fine whether or not Hermes uses it, and a bad effort still holds."""
        for case, provider in self.drifted():
            with self.subTest(case):
                self.endpoint_profile(provider, "https://api.test/v1")
                self.assertEqual(self.doctor_check(self.settings).status, doctor.VERIFIED)
                self.endpoint_profile(provider, "https://api.test:70000/v1",
                                      agent={"reasoning_effort": "bogus"})
                self.assertEqual(self.doctor_check(self.settings).status, doctor.ABSENT)

    def test_a_blank_profile_model_fails_as_the_turn_does(self):
        write_profile(self.home, "rev", {"default": "  ", "provider": "openrouter"},
                      {"OPENROUTER_API_KEY": KEYS["rev"]})
        with self.assertRaisesRegex(seat_model.SeatModelError, "no model.default"):
            seat_model.resolve_seat(self.loop, "reviewer", self.settings)
        check = self.doctor_check(self.settings)
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertIn("no model.default", check.detail)

    def test_an_endpoint_the_turn_does_not_use_or_doctor_cannot_read_is_not_judged(self):
        entry = {"custom_providers": [{"name": "Acme", "base_url": "https://acme.test/v1"}]}
        for model, extra in (({"provider": "custom:acme", "base_url": "http://old.test/v1"}, entry),
                             ({"provider": "nous", "base_url": "http://old.test/v1"}, {}),
                             ({"provider": "deepseek", "base_url": "${DEEPSEEK_URL}"}, {})):
            with self.subTest(**model):
                write_profile(self.home, "rev", {"default": "m", **model}, extra=extra)
                self.assertEqual(self.doctor_check(self.settings).status, doctor.VERIFIED)


class DoctorAndModels(Base):
    def write_runtime(self, settings: dict) -> None:
        path = self.home / "diaktoros-runtime.json"
        path.write_text(json.dumps(settings))
        path.chmod(0o600)

    def test_doctor_shows_each_seat_without_touching_credentials(self):
        self.write_runtime(self.settings)
        checks = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        self.assertEqual({n: c.status for n, c in checks.items()},
                         {"model:reviewer": doctor.VERIFIED, "model:fixer": doctor.VERIFIED,
                          "model:adjudicator": doctor.VERIFIED})
        self.assertIn("rev: openrouter / vendor/rev-model", checks["model:reviewer"].detail)
        self.assertIn("custom:acme / fix-model via acme.test", checks["model:fixer"].detail)
        self.assertIn("the configured model", checks["model:fixer"].detail)
        self.assertIn("selftest", checks["model:fixer"].detail)
        for name in ("rev", "fix", "adj"):
            self.assertFalse((self.home / "profiles" / name / "resolved.marker").exists())
        text = json.dumps([vars(c) for c in checks.values()])
        for key in KEYS.values():
            self.assertNotIn(key, text)

    def test_doctor_fails_an_unresolvable_seat_and_warns_on_legacy(self):
        loop = {**self.loop, "adjudicator": {"route": "breach", "profile": "default"}}
        self.write_runtime(self.settings)
        checks = {c.name: c for c in seat_checks.check_seat_models(loop)}
        self.assertEqual(checks["model:adjudicator"].status, doctor.ABSENT)
        self.assertIn("will be held", checks["model:adjudicator"].detail)
        self.write_runtime({**self.settings, "model": "legacy-model",
                            "upstream": "https://legacy.test/v1/chat/completions",
                            "key_file": self.key_file("legacy.key", "LEGACY-KEY-5555")})
        checks = {c.name: c for c in seat_checks.check_seat_models(loop)}
        self.assertEqual(checks["model:adjudicator"].status, doctor.UNKNOWN)
        self.assertIn("LEGACY", checks["model:adjudicator"].detail)
        self.assertEqual(checks["runtime:legacy-model"].status, doctor.UNKNOWN)

    def models(self, **kw):
        self.write_runtime(self.settings)
        out = io.StringIO()
        args = argparse.Namespace(profile=kw.get("profile"), seat=kw.get("seat"), loop=None)
        with redirect_stdout(out), mock.patch.object(config, "all_loops", return_value=[self.loop]):
            rc = cli.cmd_models(args)
        return rc, out.getvalue()

    def test_models_lists_the_catalog_for_a_profile_or_seat(self):
        rc, text = self.models(profile="rev")
        self.assertEqual(rc, 0, text)
        self.assertIn("provider openrouter", text)
        self.assertIn("vendor/model-a", text)
        self.assertIn("not in this list", text)            # current model vendor/rev-model
        rc, text = self.models(seat="reviewer")
        self.assertEqual(rc, 0, text)
        self.assertIn("profile rev (seat reviewer)", text)
        self.assertNotIn(KEYS["rev"], text)

    def test_models_seat_without_loop_distinguishes_zero_from_many_loops(self):
        self.write_runtime(self.settings)
        texts = {}
        for name, loops in (("none", []), ("many", [self.loop, {**self.loop, "id": "other"}])):
            out = io.StringIO()
            args = argparse.Namespace(profile=None, seat="reviewer", loop=None)
            with redirect_stdout(out), mock.patch.object(config, "all_loops", return_value=loops):
                self.assertEqual(cli.cmd_models(args), 2)
            texts[name] = out.getvalue()
        self.assertIn("no loops configured", texts["none"])
        self.assertIn("hermes dk setup", texts["none"])
        self.assertNotIn("more than one", texts["none"])
        self.assertIn("more than one loop is configured", texts["many"])
        self.assertNotIn("no loops configured", texts["many"])

    def test_models_seat_shadow_uses_the_shadow_profile(self):
        # #1071: --seat rejected "shadow" although config.seat_profile resolves it.
        from diaktoros.cli import reports
        parser = argparse.ArgumentParser()
        reports.add_models(parser.add_subparsers())
        args = parser.parse_args(["models", "--seat", "shadow"])
        self.loop = {**self.loop, "shadow": {"profile": "rev"}}
        self.write_runtime(self.settings)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(config, "all_loops", return_value=[self.loop]):
            rc = args.func(args)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("profile rev (seat shadow)", out.getvalue())
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(args.func(argparse.Namespace(profile=None, seat=None, loop=None)), 2)
        self.assertIn("--seat reviewer|fixer|adjudicator|triage|shadow", out.getvalue())

    def test_models_seat_triage_uses_the_triage_profile(self):
        # #2333: --seat rejected "triage" although config.seat_profile resolves it.
        from diaktoros.cli import reports
        self.assertEqual(set(reports.MODELS_SEATS), set(seat_model.SEATS))
        parser = argparse.ArgumentParser()
        reports.add_models(parser.add_subparsers())
        args = parser.parse_args(["models", "--seat", "triage"])
        self.loop = {**self.loop, "triage": {"profile": "rev"}}
        self.write_runtime(self.settings)
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(config, "all_loops", return_value=[self.loop]):
            rc = args.func(args)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("profile rev (seat triage)", out.getvalue())
        # A loop without a triage profile is reported cleanly (exit 1), not a crash.
        self.loop = {k: v for k, v in self.loop.items() if k != "triage"}
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(config, "all_loops", return_value=[self.loop]):
            self.assertEqual(args.func(args), 1)
        self.assertIn("no Hermes profile is configured for the triage seat", out.getvalue())

    def test_models_is_loud_about_unknown_providers_and_profiles(self):
        rc, text = self.models(profile="adj")
        self.assertEqual(rc, 1)
        self.assertIn("unknown to the Hermes model catalog", text)
        rc, text = self.models(profile="ghost")
        self.assertEqual(rc, 1)
        self.assertIn("does not exist", text)


    def test_resolver_venv_links_a_yaml_this_interpreter_can_import(self):
        # resolver_venv scanned only sysconfig purelib (this copy) / purelib+platlib+site
        # (harness copy), so a YAML reachable only through PYTHONPATH (a Hermes install venv that
        # puts site-packages on sys.path) was invisible: the built venv linked nothing and doctor
        # reported "no YAML library". The venv must link whatever THIS interpreter can import —
        # the same paths the running process resolves through — not a hardcoded site-dir list.
        # Deterministic on every interpreter: a stand-in ``yaml`` package is reachable only
        # through sys.path, and the site directories are emptied, so nothing else can satisfy it.
        only_on_path = self.root / "pythonpath-only"
        (only_on_path / "yaml").mkdir(parents=True)
        (only_on_path / "yaml" / "__init__.py").write_text("")
        empty = self.root / "empty-site"
        empty.mkdir()
        import site
        import sysconfig
        dest = self.root / "resolver-venv-yaml"
        with mock.patch.object(sys, "path", [str(only_on_path), *sys.path]), \
                mock.patch.object(sysconfig, "get_paths",
                                  return_value={"purelib": str(empty), "platlib": str(empty)}), \
                mock.patch.object(site, "getsitepackages", return_value=[str(empty)]):
            resolver_venv(dest)
        linked = next((dest / "lib").glob("python*/site-packages")) / "yaml"
        self.assertTrue(linked.is_symlink(), f"resolver_venv linked no yaml into {linked.parent}")
        self.assertEqual(linked.resolve(), (only_on_path / "yaml").resolve())


class ReaderChain(Base):
    """#46: which YAML reader the resolver's interpreter has decides whether a seat can run.

    A packaged install runs Hermes on its own bundled python, which ships neither PyYAML nor
    ruamel.yaml. The child had one reader and a JSON fallback, so on that interpreter every seat
    failed with "profile config.yaml unreadable" — for a config that was perfectly fine.
    """

    def describe(self, profile: str = "rev") -> dict:
        return seat_model.run_resolver(profile, "describe", self.settings)

    @unittest.skipUnless(HAS_READER, "needs a YAML reader in this interpreter")
    def test_a_real_yaml_config_is_read(self):
        write_yaml_profile(self.home, "rev",
                           {"default": "vendor/rev-model", "provider": "openrouter"})
        answer = self.describe()
        self.assertEqual((answer.get("model"), answer.get("requested")),
                         ("vendor/rev-model", "openrouter"))

    @unittest.skipUnless(HAS_RUAMEL, "needs ruamel.yaml, the reader Hermes itself ships")
    def test_ruamel_alone_is_enough(self):
        block_reader(self.root / "hermes-agent", "yaml")
        write_yaml_profile(self.home, "rev",
                           {"default": "vendor/rev-model", "provider": "openrouter"})
        answer = self.describe()
        self.assertNotIn("error", answer)
        self.assertEqual(answer.get("model"), "vendor/rev-model")

    def test_no_reader_at_all_names_the_interpreter_not_the_config(self):
        for reader in ("yaml", "ruamel"):
            block_reader(self.root / "hermes-agent", reader)
        write_yaml_profile(self.home, "rev",
                           {"default": "vendor/rev-model", "provider": "openrouter"})
        answer = self.describe()
        self.assertEqual(answer.get("kind"), "interpreter")
        self.assertIn("no YAML library", str(answer.get("error")))
        self.assertIn("diaktoros-runtime.json", str(answer.get("error")))
        self.assertNotIn("config.yaml unreadable", str(answer.get("error")))

    def test_a_json_config_still_resolves_with_no_reader(self):
        for reader in ("yaml", "ruamel"):
            block_reader(self.root / "hermes-agent", reader)
        answer = self.describe()                    # the fixture's profiles are JSON documents
        self.assertEqual(answer.get("model"), "vendor/rev-model")

    def test_doctor_names_the_runtime_file_when_the_interpreter_cannot_read_yaml(self):
        for reader in ("yaml", "ruamel"):
            block_reader(self.root / "hermes-agent", reader)
        # the seat's own config, in the form a reader-less interpreter cannot parse at all
        write_yaml_profile(self.home, "rev",
                           {"default": "vendor/rev-model", "provider": "openrouter"})
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text(json.dumps(self.settings))
        runtime.chmod(0o600)
        checks = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        self.assertEqual(checks["model:reviewer"].status, doctor.ABSENT)
        self.assertIn("will be held", checks["model:reviewer"].detail)
        self.assertIn("diaktoros-runtime.json", checks["model:reviewer"].fix)
        self.assertNotIn("set a supported provider", checks["model:reviewer"].fix)

    def no_reader(self, **legacy) -> dict:
        """Neither YAML reader, a YAML reviewer profile, and the runtime ``legacy`` adds."""
        for reader in ("yaml", "ruamel"):
            block_reader(self.root / "hermes-agent", reader)
        write_yaml_profile(self.home, "rev",
                           {"default": "vendor/rev-model", "provider": "openrouter"})
        return {**self.settings, **legacy}

    def legacy(self, key_file: str = "") -> dict:
        return {"model": "legacy-model", "upstream": "https://legacy.test/v1/chat/completions",
                "key_file": key_file or self.key_file("legacy.key", "LEGACY-KEY-5555")}

    def test_with_a_legacy_fallback_doctor_predicts_what_the_resolver_picks(self):
        settings = self.no_reader(**self.legacy())
        status, detail, fix, wire = seat_model.describe_seat_wire(self.loop, "reviewer", settings)
        self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).origin,
                         "legacy")
        self.assertEqual((status, wire["provider"]), ("warn", "legacy"))
        self.assertIn("no YAML library", detail)
        self.assertIn("LEGACY runtime model legacy-model", detail)
        self.assertNotIn("will be held", detail)
        self.assertIn("diaktoros-runtime.json", fix)
        self.assertNotIn("set a supported provider", fix)

    def test_without_a_fallback_the_turn_is_still_held(self):
        status, detail, fix, wire = seat_model.describe_seat_wire(self.loop, "reviewer",
                                                                  self.no_reader())
        self.assertEqual((status, wire), ("fail", None))
        self.assertIn("will be held", detail)
        self.assertIn("diaktoros-runtime.json", fix)

    def test_a_seat_override_and_a_readable_profile_still_come_first(self):
        settings = self.no_reader(**self.legacy(), seats={"reviewer": {
            "model": "o-model", "upstream": "https://o.test/v1/chat/completions",
            "key_file": self.key_file("o.key", "OVERRIDE-KEY-4444")}})
        self.assertEqual(seat_model.describe_seat_wire(self.loop, "reviewer", settings)[0], "ok")
        self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).origin,
                         "override")
        write_profile(self.home, "rev", {"default": "vendor/rev-model", "provider": "openrouter"},
                      {"OPENROUTER_API_KEY": KEYS["rev"]})
        settings = {**self.settings, **self.legacy()}
        self.assertEqual(seat_model.describe_seat_wire(self.loop, "reviewer", settings)[0], "ok")
        self.assertEqual(seat_model.resolve_seat(self.loop, "reviewer", settings).origin,
                         "profile")

    def test_the_prediction_never_reads_the_fallback_key(self):
        settings = self.no_reader(**self.legacy(str(self.root / "absent.key")))
        with mock.patch.object(seat_model, "_read_key_file",
                               side_effect=AssertionError("read the key")):
            status, detail, _fix, _wire = seat_model.describe_seat_wire(self.loop, "reviewer",
                                                                        settings)
        self.assertEqual(status, "warn")
        self.assertIn("falls back", detail)
        with self.assertRaises(seat_model.SeatModelError):
            seat_model.resolve_seat(self.loop, "reviewer", settings)

    def test_doctor_warns_on_the_fallback_and_keeps_the_venv_fix(self):
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text(json.dumps(self.no_reader(**self.legacy())))
        runtime.chmod(0o600)
        check = {c.name: c for c in seat_checks.check_seat_models(self.loop)}["model:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("LEGACY", check.detail)
        self.assertIn("diaktoros-runtime.json", check.fix)


class ProviderExtras(Base):
    """#118: a seat whose provider needs an optional Hermes extra (``anthropic`` for a Claude
    subscription or any Messages-wire provider) fails at model setup when the runtime's venv lacks
    it. doctor asks that venv's own python — ``find_spec``, read-only — and never a credential.

    The two venvs are throwaway directories around this interpreter (no packages installed, no
    network): one gets a stub ``anthropic`` package in its site-packages, the other does not.
    """

    def setUp(self):
        super().setUp()
        self.bare = self.settings["venv"]                       # Base's venv: no anthropic
        full = self.root / "venv-with-anthropic"
        resolver_venv(full)
        site = next((full / "lib").glob("python*/site-packages"))
        (site / "anthropic").mkdir()
        (site / "anthropic" / "__init__.py").write_text("")
        self.full = str(full)
        write_profile(self.home, "rev", {"default": "claude-sonnet", "provider": "anthropic"})

    def extras(self, venv: str | None = None, loop: dict | None = None, settings: dict | None = None):
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text(json.dumps(settings or {**self.settings, "venv": venv or self.bare}))
        runtime.chmod(0o600)
        return {c.name: c for c in seat_checks.check_seat_extras(loop or self.loop)}

    def test_the_table_names_the_anthropic_extra_and_its_import(self):
        self.assertEqual(seat_model.HERMES_EXTRAS["anthropic"]["module"], "anthropic")
        def need(*a, **k):
            return seat_model.extras_for(*a, **k)[0]
        self.assertEqual(need("anthropic", "anthropic_messages", ""), ["anthropic"])
        self.assertEqual(need("claude-code", "", ""), ["anthropic"])
        self.assertEqual(need("minimax-oauth", "anthropic_messages", ""), ["anthropic"])
        self.assertEqual(need("custom:acme", "anthropic_messages", ""), ["anthropic"])
        self.assertEqual(need("custom:acme", "", "https://gw.test/anthropic"), ["anthropic"])
        self.assertEqual(need("custom:acme", "", "https://gw.test/anthropic/v1"), ["anthropic"])
        self.assertEqual(need("custom:acme", "", "https://api.kimi.com/coding/v1"), ["anthropic"])
        self.assertEqual(seat_model.extras_for("openrouter", "chat_completions", ""), ([], []))

    def test_a_model_that_picks_the_messages_wire_needs_it(self):
        # OpenCode's per-model wire table (hermes_cli/models.py _OPENCODE_API_MODE_PREFIXES)
        def need(p, m):
            return seat_model.extras_for(p, "chat_completions", "", model=m)
        self.assertEqual(need("opencode-zen", "claude-sonnet-4-6"), (["anthropic"], []))
        self.assertEqual(need("opencode", "opencode-zen/qwen3-coder"), (["anthropic"], []))
        self.assertEqual(need("opencode-go", "minimax-m2.7"), (["anthropic"], []))
        self.assertEqual(need("opencode-zen", "gpt-5"), ([], []))
        self.assertEqual(need("opencode-go", "deepseek-v4-flash"), ([], []))

    def test_a_provider_that_can_switch_wire_is_possible(self):
        # hermes_cli/providers.py nous_api_mode: Messages only with nous.anthropic_wire native;
        # agent/nous_wire.py promotes only on auto. Unset/chat never reaches it: no extra at all.
        def nous(**facts):
            return seat_model.extras_for("nous", "chat_completions", "",
                                         model="anthropic/claude-x", facts=facts)
        self.assertEqual(nous(), ([], []))
        self.assertEqual(nous(nous_anthropic_wire="chat"), ([], []))
        self.assertEqual(nous(nous_anthropic_wire="auto"), ([], ["anthropic"]))
        self.assertEqual(nous(nous_anthropic_wire="native"), (["anthropic"], []))
        self.assertEqual(seat_model.extras_for("nous", "chat_completions", "", model="openai/gpt-5",
                                               facts={"nous_anthropic_wire": "native"}), ([], []))
        self.assertEqual(seat_model.extras_for("kimi-coding", "", "", model="kimi-k2.6"),
                         ([], ["anthropic"]))
        # A Kimi Code key is redirected whatever model.base_url says (review of #4008).
        self.assertEqual(seat_model.extras_for("kimi", "", "https://api.moonshot.ai/v1",
                                               model="kimi-k2.6"), ([], ["anthropic"]))

    def test_hermes_own_answer_for_a_built_in_beats_doctors_table(self):
        # Review of #4008: the table did not know commandcode-anthropic, and put MiniMax on the
        # Messages wire behind a proxy that Hermes speaks chat completions to.
        def need(provider, wire, **k):
            return seat_model.extras_for(provider, "chat_completions", k.pop("url", ""),
                                         hermes={"url_wire": "", "wire": wire}, **k)
        self.assertEqual(need("commandcode-anthropic", "anthropic_messages"), (["anthropic"], []))
        self.assertEqual(need("opencode-go", "anthropic_messages", model="claude-x"), (["anthropic"], []))
        self.assertEqual(need("minimax", "chat_completions", url="https://proxy.test/v1"), ([], []))
        self.assertEqual(need("minimax", ""), (["anthropic"], []))          # Hermes could not say
        self.assertEqual(need("routed", "by key", model="m"), ([], ["anthropic"]))
        self.assertEqual(need("anthropic", "chat_completions"), (["anthropic"], []))        # pinned
        self.assertEqual(need("kimi", "chat_completions", url="https://proxy.test/v1"), ([], ["anthropic"]))

    def test_a_name_only_kimi_needs_is_missed_by_every_kimi_seat(self):
        name = "agent.anthropic_adapter._attribution_headers"
        for provider, url, told in (("moonshot", "", name), ("kimi-cn", "", name), ("minimax", "", ""),
                                    ("custom:moon", "https://api.kimi.com/coding", name)):
            with self.subTest(provider):
                wire = {"api_mode": "anthropic_messages", "may_speak": "", "lacks": [name],
                        "provider": provider}
                self.assertEqual(seat_model._messages_drift(wire, url), told)

    def test_ok_line_notes_unread_base_url_env_when_messages_names_are_missing(self):
        # #4024: a *_BASE_URL in .env can put a built-in provider on the Messages wire; doctor
        # does not read .env, so its ok line must note that variable when Messages names are gone.
        lacks = ["agent.anthropic_message_convert.normalize_model_name"]
        def describe(*, env_var="GLM_BASE_URL", missing=lacks, configured="", entry=None):
            hermes = {"wire": "chat_completions", "honoured": configured}
            if env_var:
                hermes["base_url_env_var"] = env_var
            if entry is not None:
                hermes["entry"] = entry
            wire = {"provider": "zai", "api_mode": "chat_completions", "base_url": "",
                    "model": "glm-5", "configured": configured, "entry": entry, "hermes": hermes,
                    "entry_hint": False, "not_asked": "", "lacks": list(missing),
                    "facts": {"nous_anthropic_wire": ""}, "may_speak": ""}
            return seat_model._describe_profile({}, wire, "zai", "builder", None)

        status, detail, fix, _ = describe()
        self.assertEqual((status, fix), ("ok", ""))
        self.assertIn("GLM_BASE_URL in .env was not read", detail)
        self.assertIn("agent.anthropic_message_convert.normalize_model_name", detail)

        # No note when Hermes has all names, has no base_url_env_var, pins chat_completions,
        # uses a named custom provider, or only lacks the Kimi-only attribution helper.
        for label, kw in (("healthy", {"missing": []}),
                          ("no env var", {"env_var": ""}),
                          ("configured chat", {"configured": "chat_completions"}),
                          ("named entry", {"entry": {"where": "providers.z", "url": "https://z.test/v1"}}),
                          ("kimi-only name", {"missing": ["agent.anthropic_adapter._attribution_headers"]})):
            with self.subTest(label):
                status, detail, _, _ = describe(**kw)
                self.assertEqual(status, "ok")
                self.assertNotIn("was not read", detail)

    def test_built_in_wire_reports_base_url_env_var(self):
        # #4024: describe mode carries row.base_url_env_var so doctor can note unread *_BASE_URL.
        import types
        from diaktoros import seat_resolver
        start = seat_resolver.RESOLVER.index("def built_in_wire(")
        end = seat_resolver.RESOLVER.index("\n\ndef _hermes_facts(")
        row = types.SimpleNamespace(auth_type="api_key", inference_base_url="https://api.z.ai/v1",
                                    base_url_env_var="GLM_BASE_URL")
        auth = types.SimpleNamespace(resolve_provider=lambda name: "zai",
                                     PROVIDER_REGISTRY={"zai": row})
        rp = types.SimpleNamespace(
            _per_model_profile=lambda known: None,
            _api_key_provider_api_mode=lambda *a, **k: "chat_completions",
            _configured_api_mode=lambda known, block: "",
        )
        hermes_cli = types.ModuleType("hermes_cli")
        hermes_cli.auth, hermes_cli.runtime_provider = auth, rp
        ns = {"oauth_providers": {}, "sent_model": lambda m, p: m}
        with mock.patch.dict("sys.modules", {"hermes_cli": hermes_cli,
                                             "hermes_cli.auth": auth,
                                             "hermes_cli.runtime_provider": rp}):
            exec(seat_resolver.RESOLVER[start:end], ns)
            facts = ns["built_in_wire"]("zai", {"default": "glm-5"}, "")
        self.assertEqual(facts, {"wire": "chat_completions", "honoured": "",
                                 "base_url_env_var": "GLM_BASE_URL"})

    def test_an_explicit_api_mode_beats_a_provider_or_host_match(self):
        # runtime_provider: a configured model.api_mode beats URL detection and the overlay's
        # transport (_configured_or_fallback_api_mode, _custom_runtime) ...
        def need(*a, **k):
            return seat_model.extras_for(*a, **k)
        self.assertEqual(need("custom:acme", "chat_completions", "https://api.anthropic.com",
                              configured="chat_completions"), ([], []))
        self.assertEqual(need("custom:acme", "chat_completions", "https://gw.test/anthropic",
                              configured="openai"), ([], []))            # Hermes's alias for chat
        self.assertEqual(need("minimax", "chat_completions", "", configured="chat_completions"),
                         ([], []))
        self.assertEqual(need("kimi-coding", "chat_completions", "", model="kimi-k2.6",
                              configured="chat_completions"), ([], []))
        self.assertEqual(need("custom:acme", "chat_completions", "https://api.anthropic.com"),
                         (["anthropic"], []))                            # nothing configured
        # ... except where Hermes pins the wire itself: anthropic (runtime_provider.py: provider
        # anthropic → anthropic_messages), minimax-oauth (_minimax_oauth_runtime), nous
        # (nous_api_mode) and the built-in OpenCode families (opencode_by_model).
        self.assertEqual(need("anthropic", "anthropic_messages", "", configured="chat_completions"),
                         (["anthropic"], []))
        self.assertEqual(need("minimax-oauth", "anthropic_messages", "",
                              configured="chat_completions"), (["anthropic"], []))
        self.assertEqual(need("opencode-zen", "chat_completions", "", model="claude-sonnet-4-6",
                              configured="chat_completions"), (["anthropic"], []))
        # A NAMED custom provider resolves from its providers.<name> entry, not model.api_mode
        # (runtime_provider_custom._resolve_named_custom_runtime): an OpenCode-family entry with no
        # api_mode of its own re-derives the wire from the model — unless its credential comes
        # from a pool (_try_resolve_from_custom_pool returns first), which doctor cannot see.
        bridge = {"url": "https://gw.test/v1", "api_mode": "", "model": ""}
        self.assertEqual(need("opencode-go-bridge", "chat_completions", "", model="minimax-m2",
                              configured="chat_completions", entry=bridge), ([], ["anthropic"]))
        self.assertEqual(need("acme", "chat_completions", "", model="claude-sonnet-4-6",
                              configured="chat_completions",
                              entry={"url": "https://api.anthropic.com", "api_mode": "", "model": ""}),
                         (["anthropic"], []))
        self.assertEqual(need("acme", "anthropic_messages", "https://api.anthropic.com",
                              entry={"url": "https://api.anthropic.com",
                                     "api_mode": "chat_completions", "model": ""}), ([], []))

    def test_a_possible_switch_without_the_package_is_a_warning_with_the_fix(self):
        write_profile(self.home, "rev", {"default": "anthropic/claude-x", "provider": "nous"},
                      extra={"nous": {"anthropic_wire": "auto"}})
        check = self.extras(self.bare)["extras:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("may need the anthropic extra: nous can use Anthropic's native wire for "
                      "anthropic/claude-x", check.detail)
        self.assertIn("hermes pm install --extra anthropic", check.detail)
        self.assertEqual(self.extras(self.full)["extras:reviewer"].status, doctor.VERIFIED)
        for extra in ({}, {"nous": {"anthropic_wire": "chat"}}):       # never the Messages wire
            write_profile(self.home, "rev", {"default": "anthropic/claude-x", "provider": "nous"},
                          extra=extra)
            check = self.extras(self.bare)["extras:reviewer"]
            self.assertEqual(check.status, doctor.VERIFIED, extra)
            self.assertIn("needs no optional", check.detail)

    def test_a_malformed_url_is_unknown_and_never_escapes_the_preflight(self):
        # Hermes itself raises on it (_detect_api_mode_for_url: "Invalid IPv6 URL"), so the
        # turn is held: the model line fails with the reason, and the extras line is skipped.
        write_profile(self.home, "rev", {"default": "m", "provider": "custom",
                                         "base_url": "https://[::1"})
        self.extras(self.full)
        models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        self.assertEqual(models["model:reviewer"].status, doctor.ABSENT)
        self.assertIn("Invalid IPv6 URL", models["model:reviewer"].detail)
        check = self.extras(self.full)["extras:reviewer"]
        self.assertEqual(check.status, doctor.SKIPPED)
        # a named entry never reads model.base_url, as in Hermes
        write_profile(self.home, "rev", {"default": "m", "provider": "custom:acme",
                                         "base_url": "https://[::1"},
                      extra={"custom_providers": [{"name": "Acme",
                                                   "base_url": "https://acme.test/v1"}]})
        self.assertEqual(self.extras(self.full)["extras:reviewer"].status, doctor.VERIFIED)
        # and doctor's own reading of a malformed URL is a warning, never an escape
        wire = ("ok", "", "", {"provider": "custom:acme", "api_mode": "chat_completions",
                               "base_url": "https://[::1", "model": "m", "facts": {}})
        with mock.patch.object(seat_model, "describe_seat_wire", return_value=wire):
            check = self.extras(self.full)["extras:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("ValueError", check.detail)
        with mock.patch.object(seat_model, "describe_seat",
                               side_effect=ValueError("Invalid IPv6 URL")):
            models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        self.assertEqual(models["model:reviewer"].status, doctor.UNKNOWN)
        self.assertIn("ValueError", models["model:reviewer"].detail)
        write_profile(self.home, "rev", {"default": "m", "provider": "custom",
                                         "base_url": "https://[::1"})
        names = [c.name for c in doctor.check_loop(self.loop, offline=True)]
        self.assertIn("extras:reviewer", names)

    def test_nous_native_wire_in_the_profile_is_required(self):
        write_profile(self.home, "rev", {"default": "anthropic/claude-x", "provider": "nous"},
                      extra={"nous": {"anthropic_wire": "native"}})
        check = self.extras(self.bare)["extras:reviewer"]
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertIn("[anthropic_messages]", check.detail)            # the wire Hermes will use
        self.assertNotIn("[chat_completions]", check.detail)
        self.assertIn("nous.anthropic_wire: native", check.detail)      # and why

    def named(self, entry: dict, model: str = "claude-sonnet-4-6", legacy: bool = False,
              api_mode: str = "chat_completions") -> "doctor.Check":
        block = {"default": model, "provider": "custom:acme" if legacy else "acme"}
        if api_mode:
            block["api_mode"] = api_mode
        extra = ({"custom_providers": [{"name": "Acme", **entry}]} if legacy
                 else {"providers": {"acme": entry}})
        write_profile(self.home, "rev", block, extra=extra)
        return self.extras(self.bare)["extras:reviewer"]

    def test_a_source_without_hermes_fails_the_model_line(self):
        # Arbiter, 255c875: the turn resolves through this same import, so it would be held.
        empty = self.root / "no-hermes-here"
        empty.mkdir()
        settings = {**self.settings, "source": str(empty)}
        self.extras(settings=settings)
        models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        extras = {c.name: c for c in seat_checks.check_seat_extras(self.loop)}
        for seat in ("reviewer", "fixer", "adjudicator"):
            self.assertEqual(models[f"model:{seat}"].status, doctor.ABSENT, seat)
            self.assertIn("Hermes is not importable from", models[f"model:{seat}"].detail)
            self.assertIn("will be held", models[f"model:{seat}"].detail)
            self.assertEqual(extras[f"extras:{seat}"].status, doctor.SKIPPED, seat)

    def test_a_hermes_that_cannot_answer_is_never_a_pass(self):
        # A pin that moves one of the functions doctor asks: both lines say Hermes was not asked,
        # and a "not needed" from doctor's own table is a warning, not a pass.
        (self.root / "hermes-agent" / "hermes_cli" / "runtime_provider_custom.py").unlink()
        self.extras(self.bare)
        models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        extras = {c.name: c for c in seat_checks.check_seat_extras(self.loop)}
        for seat in ("fixer", "adjudicator"):
            self.assertEqual(models[f"model:{seat}"].status, doctor.UNKNOWN, seat)
            self.assertIn("NOT by Hermes", models[f"model:{seat}"].detail)
            self.assertIn("runtime_provider_custom", models[f"model:{seat}"].detail)
            self.assertEqual(extras[f"extras:{seat}"].status, doctor.UNKNOWN, seat)
            self.assertNotIn("✅", extras[f"extras:{seat}"].detail)
        self.assertIn("Hermes was not asked", extras["extras:adjudicator"].detail)
        # a seat that certainly needs the package still fails when it is missing
        self.assertEqual(extras["extras:reviewer"].status, doctor.ABSENT)
        # and with the package present, only the "not needed" verdict stays a warning
        self.extras(self.full)
        extras = {c.name: c for c in seat_checks.check_seat_extras(self.loop)}
        self.assertEqual(extras["extras:reviewer"].status, doctor.VERIFIED)
        self.assertEqual(extras["extras:adjudicator"].status, doctor.UNKNOWN)

    def test_a_hermes_that_raises_fails_the_model_line(self):
        # Arbiter, bed4a28: Hermes WAS asked and raised reading the profile — the turn would fail the
        # same way — so the model line is ❌ and the preflight exits 1, as before; ⚠️ is only for
        # "doctor could not ask" (a Hermes missing the functions).
        rt = self.root / "hermes-agent" / "hermes_cli" / "runtime_provider.py"
        rt.write_text(rt.read_text() + "\ndef _parse_api_mode(raw):\n"
                      "    raise ValueError('bad model.api_mode')\n")
        self.extras(self.full)
        models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        check = models["model:reviewer"]
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertIn("bad model.api_mode", check.detail)
        self.assertIn("will be held", check.detail)
        self.assertNotIn("NOT by Hermes", check.detail)
        self.assertEqual({c.name: c for c in seat_checks.check_seat_extras(self.loop)}[
            "extras:reviewer"].status, doctor.SKIPPED)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.report(self.loop, list(models.values())), 1)

    def test_without_hermes_a_named_entry_is_never_verified(self):
        # Hermes present but unable to answer: doctor must not guess an entry's wire, so every
        # such seat is ⚠️ — never ✅ — until Hermes decides.
        (self.root / "hermes-agent" / "hermes_cli" / "runtime_provider_custom.py").unlink()
        for entry, api_mode in (({"base_url": "https://api.anthropic.com"}, "chat_completions"),
                                ({"base_url": "https://api.anthropic.com",
                                  "api_mode": "chat_completions"}, ""),
                                ({"base_url": "https://gw.test/v1"}, "")):
            check = self.named(entry, api_mode=api_mode)
            self.assertEqual(check.status, doctor.UNKNOWN, entry)
            self.assertIn("may need the anthropic extra", check.detail)
            self.assertIn("Hermes could not be imported", check.detail)

    def hermes_answer(self, entry: dict | None = None, error: str = "", **model) -> dict:
        """What the describe step returns when it could ask Hermes (a real Hermes gives these
        values; HermesAgreement checks them against the pinned resolver)."""
        hermes = {"configured": "", "url_wire": ""}
        if entry is not None:
            hermes["entry"] = {"where": "providers.acme", "url": "https://gw.test/v1", "api_mode": "",
                               "model": "", "url_wire": "", "family": "", "model_wire": "", **entry}
        if error:
            hermes["error"] = error
        return {"requested": "acme", "model": "claude-sonnet-4-6", "api_mode": "chat_completions",
                "base_url": "", "hermes": hermes, **model}

    def with_answer(self, answer: dict, venv: str | None = None) -> dict:
        real = seat_model.run_resolver

        def fake(profile, mode, settings, *a, **k):
            return answer if profile == "rev" else real(profile, mode, settings, *a, **k)
        with mock.patch.object(seat_model, "run_resolver", side_effect=fake):
            return (self.extras(venv or self.bare),
                    {c.name: c for c in seat_checks.check_seat_models(self.loop)})

    def test_with_hermes_the_entry_decides_not_model_api_mode(self):
        # Arbiter's repro, as Hermes answers it: entry at api.anthropic.com, model.api_mode chat.
        extras, models = self.with_answer(self.hermes_answer(
            {"url": "https://api.anthropic.com", "url_wire": "anthropic_messages"}))
        check = extras["extras:reviewer"]
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertIn("[anthropic_messages]", check.detail)
        self.assertIn("providers.acme", check.detail)
        self.assertIn("[anthropic_messages", models["model:reviewer"].detail)   # the model line too
        extras, _ = self.with_answer(self.hermes_answer({"api_mode": "anthropic_messages"}))
        self.assertEqual(extras["extras:reviewer"].status, doctor.ABSENT)

    def test_with_hermes_an_entry_pinned_to_chat_needs_nothing(self):
        extras, models = self.with_answer(self.hermes_answer(
            {"url": "https://api.anthropic.com", "url_wire": "anthropic_messages",
             "api_mode": "chat_completions"}))
        self.assertEqual(extras["extras:reviewer"].status, doctor.VERIFIED)
        self.assertIn("needs no optional", extras["extras:reviewer"].detail)
        self.assertIn("[chat_completions", models["model:reviewer"].detail)

    def test_with_hermes_an_opencode_bridge_is_decided_by_its_model(self):
        bridge = {"url": "https://opencode.ai/zen/go/v1", "family": "opencode-go"}
        extras, _ = self.with_answer(self.hermes_answer({**bridge, "model_wire": "anthropic_messages"}))
        check = extras["extras:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)                  # pool-dependent: may need
        self.assertIn("may need the anthropic extra", check.detail)
        self.assertIn("hermes pm install --extra anthropic", check.detail)
        extras, _ = self.with_answer(self.hermes_answer({**bridge, "model_wire": "chat_completions"}))
        self.assertEqual(extras["extras:reviewer"].status, doctor.VERIFIED)
        extras, _ = self.with_answer(self.hermes_answer({**bridge, "api_mode": "anthropic_messages",
                                                         "model_wire": ""}))
        self.assertEqual(extras["extras:reviewer"].status, doctor.ABSENT)

    def test_with_hermes_a_refused_provider_holds_the_seat(self):
        for answer in (self.hermes_answer(error="Hermes knows no provider acme (disabled)"),
                       self.hermes_answer({"api_mode": "bedrock_converse"})):
            extras, models = self.with_answer(answer)
            self.assertEqual(models["model:reviewer"].status, doctor.ABSENT, answer)
            self.assertIn("will be held", models["model:reviewer"].detail)
            self.assertEqual(extras["extras:reviewer"].status, doctor.SKIPPED)

    def test_without_hermes_urls_and_aliases_are_read_as_hermes_reads_them(self):
        # the fallback: every Hermes api_mode alias, and the URL's parsed path
        self.assertEqual(seat_model._canonical_mode("messages"), "anthropic_messages")
        self.assertEqual(seat_model._canonical_mode("anthropic-messages"), "anthropic_messages")
        self.assertEqual(seat_model._canonical_mode("bedrock"), "bedrock_converse")
        self.assertEqual(len(seat_model.API_MODE_ALIASES), 13)
        def need(*a, **k):
            return seat_model.extras_for(*a, **k)[0]
        self.assertEqual(need("custom", "chat_completions", "https://gw.test/anthropic?x=1"),
                         ["anthropic"])
        self.assertEqual(need("custom", "chat_completions", "https://gw.test/anthropic#f"),
                         ["anthropic"])
        self.assertEqual(need("custom", "chat_completions", "https://gw.test/v1",
                              configured="messages"), ["anthropic"])
        # and when Hermes answers, its answer is used, not the local reading
        self.assertEqual(need("custom", "chat_completions", "https://gw.test/v1",
                              hermes={"url_wire": "anthropic_messages", "configured": ""}),
                         ["anthropic"])

    def test_an_unresolved_model_skips_the_extras_line(self):
        write_profile(self.home, "fix", {"default": "fix-model"})              # no provider
        self.write_runtime_for(self.full)
        models = {c.name: c for c in seat_checks.check_seat_models(self.loop)}
        self.assertEqual(models["model:fixer"].status, doctor.ABSENT)
        check = {c.name: c for c in seat_checks.check_seat_extras(self.loop)}["extras:fixer"]
        self.assertEqual(check.status, doctor.SKIPPED)
        self.assertFalse(check.failed)
        self.assertEqual(check.detail, "skipped: model unresolved (see model:fixer)")
        out = io.StringIO()
        with redirect_stdout(out):
            doctor.report(self.loop, [check])
        self.assertIn("skipped: model unresolved (see model:fixer)", out.getvalue())
        self.assertIn("0 unknown", out.getvalue())
        self.assertIn("1 skipped", out.getvalue())

    def write_runtime_for(self, venv: str) -> None:
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text(json.dumps({**self.settings, "venv": venv}))
        runtime.chmod(0o600)

    def test_a_venv_with_the_package_passes(self):
        checks = self.extras(self.full)
        self.assertEqual(checks["extras:reviewer"].status, doctor.VERIFIED)
        self.assertIn("anthropic", checks["extras:reviewer"].detail)
        self.assertIn(self.full, checks["extras:reviewer"].detail)
        self.assertEqual(checks["extras:fixer"].status, doctor.VERIFIED)       # custom:acme
        self.assertIn("no optional", checks["extras:fixer"].detail)

    def test_a_venv_without_the_package_fails_with_the_install_command(self):
        checks = self.extras(self.bare)
        check = checks["extras:reviewer"]
        self.assertEqual(check.status, doctor.ABSENT)
        self.assertTrue(check.failed)
        self.assertIn("anthropic", check.detail)
        self.assertIn(self.bare, check.detail)
        self.assertIn("hermes pm install --extra anthropic", check.fix)
        self.assertIn("diaktoros-runtime.json", check.fix)
        # custom:acme: Hermes resolves its entry (acme.test/v1) to chat_completions
        self.assertEqual(checks["extras:fixer"].status, doctor.VERIFIED)
        self.assertEqual(checks["extras:adjudicator"].status, doctor.VERIFIED)

    def test_a_messages_wire_provider_needs_it_too(self):
        write_profile(self.home, "fix", {"default": "m2", "provider": "minimax-oauth"})
        checks = self.extras(self.bare)
        self.assertEqual(checks["extras:fixer"].status, doctor.ABSENT)

    def test_it_never_resolves_a_credential(self):
        write_profile(self.home, "rev", {"default": "claude-sonnet", "provider": "anthropic"},
                      {"ANTHROPIC_TOKEN": "SUBSCRIPTION-TOKEN-7777"})
        checks = self.extras(self.bare)
        for name in ("rev", "fix", "adj"):
            self.assertFalse((self.home / "profiles" / name / "resolved.marker").exists())
        text = json.dumps([vars(c) for c in checks.values()])
        for secret in (*KEYS.values(), "SUBSCRIPTION-TOKEN-7777"):
            self.assertNotIn(secret, text)

    def test_an_unreadable_provider_is_skipped_or_unknown_never_verified(self):
        (self.home / "profiles" / "rev" / "config.yaml").write_text("{ not: [valid")
        write_profile(self.home, "fix", {"default": "fix-model"})              # no provider
        loop = {**self.loop, "seats": {**self.loop["seats"], "adjudicator": {"profile": "ghost"}},
                "adjudicator": {"route": "breach", "profile": "ghost"}}
        checks = self.extras(self.full, loop)
        for seat in ("reviewer", "fixer", "adjudicator"):
            self.assertEqual(checks[f"extras:{seat}"].status, doctor.SKIPPED, seat)
        undecided = ("warn", "profile rev: Hermes gave no answer", "run selftest", None)
        with mock.patch.object(seat_model, "describe_seat_wire", return_value=undecided):
            check = self.extras(self.full)["extras:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("could not be read", check.detail)

    def test_the_probe_asks_the_venvs_own_python(self):
        full, bare = (str(pathlib.Path(v) / "bin" / "python") for v in (self.full, self.bare))
        self.assertIs(seat_checks.venv_has_module(full, "anthropic"), True)
        self.assertIs(seat_checks.venv_has_module(bare, "anthropic"), False)
        self.assertIs(seat_checks.venv_has_module(bare, "anthropic.types"), False)   # parent missing

    def test_a_python_that_cannot_answer_is_undecided(self):
        odd = self.root / "odd" / "python"
        odd.parent.mkdir()
        odd.write_text("#!/bin/sh\nexit 3\n")
        odd.chmod(0o755)
        self.assertIsNone(seat_checks.venv_has_module(str(odd), "anthropic"))
        odd.write_text("#!/bin/sh\nexec sleep 5\n")
        with mock.patch.object(seat_checks, "EXTRA_PROBE_TIMEOUT", 0.3):
            self.assertIsNone(seat_checks.venv_has_module(str(odd), "anthropic"))
        self.assertIsNone(seat_checks.venv_has_module(str(self.root / "missing" / "python"), "anthropic"))

    def test_an_undecided_probe_is_unknown_not_verified(self):
        with mock.patch.object(seat_checks, "venv_has_module", return_value=None):
            check = self.extras(self.full)["extras:reviewer"]
        self.assertEqual(check.status, doctor.UNKNOWN)
        self.assertIn("could not answer", check.detail)

    def test_no_runtime_file_is_unknown(self):
        checks = {c.name: c for c in seat_checks.check_seat_extras(self.loop)}
        self.assertEqual(checks["extras:reviewer"].status, doctor.UNKNOWN)
        self.assertIn("diaktoros-runtime.json", checks["extras:reviewer"].detail)

    def test_a_runtime_override_needs_no_extra(self):
        settings = {**self.settings, "seats": {"reviewer": {
            "model": "m", "upstream": "https://o.test/v1/chat/completions",
            "key_file": self.key_file("o.key", "OVERRIDE-KEY-8888")}}}
        self.assertEqual(self.extras(settings=settings)["extras:reviewer"].status, doctor.VERIFIED)

    def test_the_legacy_fallback_is_chat_completions(self):
        loop = {**self.loop, "seats": {**self.loop["seats"], "reviewer": {"profile": "ghost"}}}
        settings = {**self.settings, "model": "legacy-model",
                    "upstream": "https://legacy.test/v1/chat/completions",
                    "key_file": self.key_file("legacy.key", "LEGACY-KEY-5555")}
        self.assertEqual(self.extras(loop=loop, settings=settings)["extras:reviewer"].status,
                         doctor.VERIFIED)

    def test_the_preflight_runs_the_check(self):
        self.extras(self.bare)
        with mock.patch.object(seat_checks, "check_seat_extras", wraps=seat_checks.check_seat_extras) as spy:
            checks = doctor.check_loop(self.loop, offline=True)
        spy.assert_called_once()
        self.assertIn("extras:reviewer", [c.name for c in checks])


# The Hermes checkout to compare against: HERMES_AGENT_SOURCE only, as _home_guard captured it —
# never a default, and a source inside the live install fails loudly (_home_guard.needs_real_hermes),
# since probing it can complete a pending source update. Off a prepared host it skips; with
# DIAKTOROS_REQUIRE_HERMES_SOURCE=1 (CI's `verticals` job) a missing checkout fails instead.
HERMES_SOURCE = str(_home_guard.HERMES_AGENT_SOURCE or "")
_TRUTH = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from hermes_cli import runtime_provider as rp
try:
    print(json.dumps({"api_mode": rp.resolve_runtime_provider().get("api_mode")}))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__}))
"""
# Every spelling of every built-in this Hermes signs in to with an API key, each with a few models
# and URLs, and the API mode this Hermes resolves a turn on it to: one process for all of them.
_EVERY_BUILT_IN = r"""
import json, os, pathlib, sys
sys.path.insert(0, sys.argv[1])
dummy, config = sys.argv[2], pathlib.Path(os.environ["HERMES_HOME"], "config.yaml")
config.write_text("{}")
from hermes_cli import auth, runtime_provider as rp
rows = []
for name in sorted({*auth.PROVIDER_REGISTRY, *auth._PROVIDER_ALIASES, *auth._plugin_aliases()}):
    try:
        known = auth.resolve_provider(name)
    except Exception:
        continue
    row = auth.PROVIDER_REGISTRY.get(known)
    if known == "minimax-oauth":            # a sign-in, which this process has not got
        rows.append({"known": known, "model": {"provider": name, "default": "MiniMax-M2.7"},
                     "mode": "anthropic_messages", "kimi_code": False})
    if row is None or row.auth_type != "api_key":
        continue
    cases = [("claude-sonnet-4-6", "", "", dummy), ("some-model", "", "", dummy),
             ("some-model", "https://proxy.test/v1", "", dummy),
             ("some-model", "", "chat_completions", dummy), ("some-model", "", "anthropic_messages", dummy)]
    if known.startswith("opencode"):        # a vendor prefix is repaired before the wire is picked
        cases += [("anthropic/claude-opus-4.5", "", "", dummy), ("minimax/minimax-m2.7", "", "", dummy)]
    if known.startswith("kimi"):
        cases += [("kimi-k2.6", url, mode, "sk-kimi-" + dummy)
                  for url in ("", "https://api.moonshot.ai/v1", "https://proxy.test/v1")
                  for mode in ("", "chat_completions")]
    for model, url, mode, key in cases:
        block = {"provider": name, "default": model, **({"base_url": url} if url else {}),
                 **({"api_mode": mode} if mode else {})}
        config.write_text(json.dumps({"model": block, "n": len(rows)}))
        for variable in row.api_key_env_vars:
            os.environ[variable] = key
        try:
            runtime = rp.resolve_runtime_provider()
            if known.startswith("opencode-"):       # as the turn's own resolution does
                from hermes_cli.model_normalize import normalize_model_for_provider
                sent = normalize_model_for_provider(model, known) or model
                runtime = rp.resolve_runtime_provider(target_model=sent)
            mode = str(runtime.get("api_mode"))
        except Exception as exc:
            mode = "error:" + type(exc).__name__
        for variable in row.api_key_env_vars:
            del os.environ[variable]
        rows.append({"known": known, "model": block, "mode": mode, "kimi_code": key != dummy})
print(json.dumps(rows))
"""
# A dummy, non-secret-shaped value for the placeholder credentials Hermes needs before it will
# resolve a provider at all. It is never sent anywhere: nothing here makes a request.
_DUMMY = "placeholder-value-0000111122223333"


@_home_guard.needs_real_hermes(reason="set HERMES_AGENT_SOURCE to a disposable hermes-agent "
                                      "checkout with its venv/ to compare doctor with Hermes's own "
                                      "resolver")
class HermesAgreement(unittest.TestCase):
    """#118, differential: for each profile, the pinned Hermes resolver's api_mode against
    doctor's verdict. Hermes on the Messages wire ⇒ doctor lists the extra (required or possible);
    Hermes elsewhere ⇒ doctor never *requires* it. Throwaway HOME and HERMES_HOME, placeholder
    credentials only, no network."""

    CASES = {
        # named custom providers: the entry decides, model.api_mode does not
        "acme-host": ({"model": {"provider": "acme", "default": "claude-sonnet-4-6",
                                 "api_mode": "chat_completions"},
                       "providers": {"acme": {"base_url": "https://api.anthropic.com",
                                              "key_env": "ACME_KEY"}}}, {"ACME_KEY": _DUMMY}),
        "acme-host-inline": ({"model": {"provider": "acme", "default": "claude-sonnet-4-6",
                                        "api_mode": "chat_completions"},
                              "providers": {"acme": {"base_url": "https://api.anthropic.com",
                                                     "api_key": _DUMMY}}}, {}),
        "acme-entry-chat": ({"model": {"provider": "acme", "default": "claude-sonnet-4-6"},
                             "providers": {"acme": {"base_url": "https://api.anthropic.com",
                                                    "api_mode": "chat_completions",
                                                    "key_env": "ACME_KEY"}}}, {"ACME_KEY": _DUMMY}),
        "acme-transport": ({"model": {"provider": "acme", "default": "m"},
                            "providers": {"acme": {"base_url": "https://gw.test/v1",
                                                   "transport": "anthropic_messages",
                                                   "key_env": "ACME_KEY"}}}, {"ACME_KEY": _DUMMY}),
        "legacy-anthropic-url": ({"model": {"provider": "custom:acme", "default": "m",
                                            "api_mode": "chat_completions"},
                                  "custom_providers": [{"name": "Acme",
                                                        "base_url": "https://gw.test/anthropic",
                                                        "api_key": _DUMMY}]}, {}),
        "bridge-minimax": ({"model": {"provider": "bridge", "default": "minimax-m2.7",
                                      "api_mode": "chat_completions"},
                            "providers": {"bridge": {"base_url": "https://opencode.ai/zen/go/v1",
                                                     "key_env": "BRIDGE_KEY"}}},
                           {"BRIDGE_KEY": _DUMMY}),
        "bridge-minimax-pool": ({"model": {"provider": "bridge", "default": "minimax-m2.7"},
                                 "providers": {"bridge": {"base_url": "https://opencode.ai/zen/go/v1",
                                                          "api_key": _DUMMY}}}, {}),
        "bridge-deepseek": ({"model": {"provider": "bridge", "default": "deepseek-v4-flash"},
                             "providers": {"bridge": {"base_url": "https://opencode.ai/zen/go/v1",
                                                      "key_env": "BRIDGE_KEY"}}},
                            {"BRIDGE_KEY": _DUMMY}),
        # built-ins: a configured model.api_mode wins over the provider default, except where
        # Hermes pins the wire
        "minimax": ({"model": {"provider": "minimax", "default": "MiniMax-M2"}},
                    {"MINIMAX_API_KEY": _DUMMY}),
        "minimax-chat": ({"model": {"provider": "minimax", "default": "MiniMax-M2",
                                    "api_mode": "chat_completions"}}, {"MINIMAX_API_KEY": _DUMMY}),
        "kimi": ({"model": {"provider": "kimi-coding", "default": "kimi-k2.6"}},
                 {"KIMI_API_KEY": _DUMMY}),
        "kimi-code-key": ({"model": {"provider": "kimi-coding", "default": "kimi-k2.6"}},
                          {"KIMI_API_KEY": "sk-kimi-" + _DUMMY}),
        "opencode-zen-claude": ({"model": {"provider": "opencode-zen", "default": "claude-sonnet-4-6",
                                           "api_mode": "chat_completions"}},
                                {"OPENCODE_ZEN_API_KEY": _DUMMY}),
        "anthropic": ({"model": {"provider": "anthropic", "default": "claude-sonnet-4-6",
                                 "api_mode": "chat_completions"}}, {"ANTHROPIC_API_KEY": _DUMMY}),
        "openrouter-anthropic-url": ({"model": {"provider": "openrouter", "default": "x/y",
                                                "base_url": "https://gw.test/anthropic"}},
                                     {"OPENROUTER_API_KEY": _DUMMY}),
        "openrouter": ({"model": {"provider": "openrouter", "default": "x/y"}},
                       {"OPENROUTER_API_KEY": _DUMMY}),
        "bare-custom-chat": ({"model": {"provider": "custom", "default": "m", "api_key": _DUMMY,
                                        "base_url": "https://api.anthropic.com",
                                        "api_mode": "chat_completions"}}, {}),
        "bare-custom": ({"model": {"provider": "custom", "default": "m", "api_key": _DUMMY,
                                   "base_url": "https://api.anthropic.com"}}, {}),
        # Arbiter's review of 70e5765: routes a re-implementation got wrong
        "entry-alias-messages": ({"model": {"provider": "acme", "default": "m"},
                                  "providers": {"acme": {"base_url": "https://gw.test/v1",
                                                         "api_mode": "messages",
                                                         "key_env": "ACME_KEY"}}},
                                 {"ACME_KEY": _DUMMY}),
        "entry-alias-anthropic-messages": ({"model": {"provider": "acme", "default": "m"},
                                            "providers": {"acme": {"base_url": "https://gw.test/v1",
                                                                   "transport": "anthropic-messages",
                                                                   "key_env": "ACME_KEY"}}},
                                           {"ACME_KEY": _DUMMY}),
        "entry-bedrock": ({"model": {"provider": "acme", "default": "m"},
                           "providers": {"acme": {"base_url": "https://gw.test/v1",
                                                  "api_mode": "bedrock", "key_env": "ACME_KEY"}}},
                          {"ACME_KEY": _DUMMY}),
        "legacy-transport": ({"model": {"provider": "custom:acme", "default": "m"},
                              "custom_providers": [{"name": "Acme", "base_url": "https://gw.test/v1",
                                                    "transport": "anthropic_messages",
                                                    "api_key": _DUMMY}]}, {}),
        "legacy-url-key": ({"model": {"provider": "custom:acme", "default": "m"},
                            "custom_providers": [{"name": "Acme", "url": "https://gw.test/anthropic",
                                                  "api_key": _DUMMY}]}, {}),
        "legacy-no-name": ({"model": {"provider": "custom:acme", "default": "m"},
                            "custom_providers": [{"provider_key": "acme",
                                                  "base_url": "https://gw.test/anthropic",
                                                  "api_key": _DUMMY}]}, {}),
        "entry-named-custom": ({"model": {"provider": "custom", "default": "m"},
                                "providers": {"custom": {"base_url": "https://gw.test/v1",
                                                         "api_mode": "anthropic_messages",
                                                         "key_env": "ACME_KEY"}}},
                               {"ACME_KEY": _DUMMY}),
        "entry-enabled-empty": ({"model": {"provider": "acme", "default": "m"},
                                 "providers": {"acme": {"base_url": "https://api.anthropic.com",
                                                        "enabled": "", "key_env": "ACME_KEY"}}},
                                {"ACME_KEY": _DUMMY}),
        "entry-disabled": ({"model": {"provider": "acme", "default": "m"},
                            "providers": {"acme": {"base_url": "https://api.anthropic.com",
                                                   "enabled": False, "key_env": "ACME_KEY"}}},
                           {"ACME_KEY": _DUMMY}),
        "entry-url-query": ({"model": {"provider": "acme", "default": "m"},
                             "providers": {"acme": {"base_url": "https://gw.test/anthropic?x=1",
                                                    "key_env": "ACME_KEY"}}}, {"ACME_KEY": _DUMMY}),
        "openrouter-url-query": ({"model": {"provider": "openrouter", "default": "x/y",
                                            "base_url": "https://gw.test/anthropic#frag"}},
                                 {"OPENROUTER_API_KEY": _DUMMY}),
    }

    # Hermes resolves these, but the turn refuses the endpoint (a query or a fragment), so doctor
    # fails them too (#3669). Their wire is still checked, in the ``extras_for`` tests.
    REFUSED_ENDPOINTS = frozenset({"entry-url-query", "openrouter-url-query"})

    # Size of CASES when this guard was added; raise it when cases are added.
    MIN_CASES = 29

    def setUp(self):
        self.source = pathlib.Path(HERMES_SOURCE)
        self.venv = self.source / "venv"
        self.python = self.venv / "bin" / "python"
        self.assertTrue(self.python.exists(), f"{self.python}: HERMES_AGENT_SOURCE must name a "
                                              "Hermes checkout with a venv/ that can import it")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        self.home = self.root / "hermes"
        patcher = mock.patch.dict(os.environ, {"HERMES_HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = {"source": str(self.source), "venv": str(self.venv),
                         "runtime": str(self.root), "rust": str(self.root)}

    def test_a_seat_knows_where_this_hermes_echoes_reasoning(self):
        """#3637: by this Hermes's own rule, for the provider and address it resolves."""
        moon = {"moon": {"base_url": "https://api.moonshot.ai/v1", "api_key": _DUMMY}}
        for provider, entries, told in (("kimi-coding", {}, "reasoning_echo"), ("moon", moon, "reasoning_echo"),
                                        ("openrouter", {}, "")):
            with self.subTest(provider):
                write_profile(self.home, "echo", {"provider": provider, "default": "kimi-k2.6"},
                              {"KIMI_API_KEY": _DUMMY, "OPENROUTER_API_KEY": _DUMMY}, {"providers": entries})
                seat = seat_model.resolve_profile("echo", "reviewer", self.settings)
                self.assertEqual((seat.api_mode, seat.client_identity), ("chat_completions", told))

    def truth(self, profile: pathlib.Path, env: dict) -> str:
        user = self.root / "user-home"
        user.mkdir(exist_ok=True)
        run = subprocess.run([str(self.python), "-E", "-s", "-B", "-c", _TRUTH, str(self.source)],
                             env={"PATH": "/usr/bin:/bin", "HOME": str(user), "LANG": "C.UTF-8",
                                  "HERMES_HOME": str(profile), **env},
                             cwd=str(profile), capture_output=True, timeout=120, check=False)
        answer = json.loads(run.stdout.decode().strip().splitlines()[-1])
        return answer.get("api_mode") or "error:" + str(answer.get("error"))

    def test_a_seat_sends_the_id_this_hermes_repairs(self):
        """#3636: with this Hermes's own tables, and the wire OpenCode serves the repaired id on."""
        for provider, model, sent, wire in (
                ("deepseek", "deepseek-chat", "deepseek-flash", "chat_completions"),
                ("zai", "zai/glm-5.1", "glm-5.1", "chat_completions"),
                ("xiaomi", "MiMo-V2.5-Pro", "mimo-v2.5-pro", "chat_completions"),
                ("anthropic", "anthropic:claude-opus-4.6", "claude-opus-4-6", "anthropic_messages"),
                ("opencode-zen", "anthropic/claude-opus-4.6", "claude-opus-4-6", "anthropic_messages"),
                ("openrouter", "claude-opus-4.6", "claude-opus-4.6", "chat_completions")):
            with self.subTest(provider, model=model):
                keys = ("DEEPSEEK", "GLM", "XIAOMI", "ANTHROPIC", "OPENCODE_ZEN", "OPENROUTER")
                write_profile(self.home, "sent", {"provider": provider, "default": model},
                              {f"{name}_API_KEY": _DUMMY for name in keys})
                seat = seat_model.resolve_profile("sent", "reviewer", self.settings)
                self.assertEqual((seat.model, seat.proxy_model, seat.api_mode), (model, sent, wire))

    def test_doctor_judges_the_endpoint_this_hermes_uses(self):
        """#3669: a bad ``model.base_url`` fails doctor exactly when this Hermes sends the turn
        there; one it ignores (another vendor's host, an unregistered alias) does not."""
        bad = "https://gw.test:70000/v1"
        for provider, url, used in (("deepseek", bad, True), ("openrouter", bad, True),
                                    ("custom", bad, True), ("xai", bad, True),
                                    ("openrouter", "http://openrouter.ai/api/v1", False),
                                    ("anthropic", "https://api.anthropic.com:70000", True),
                                    ("anthropic", bad, False), ("claude", bad, False),
                                    ("kimi", bad, False)):
            with self.subTest(provider, url=url):
                write_profile(self.home, "url", {"provider": provider, "default": "m", "base_url": url,
                                                 "api_key": _DUMMY},
                              {f"{name}_API_KEY": _DUMMY for name in
                               ("DEEPSEEK", "OPENROUTER", "XAI", "ANTHROPIC", "KIMI")})
                loop = {"id": "d", "seats": {"reviewer": {"profile": "url"}}}
                try:
                    seat_model.resolve_seat(loop, "reviewer", self.settings)
                    turn = "ok"
                except seat_model.SeatModelError:
                    turn = "fail"
                self.assertEqual(turn, "fail" if used else "ok")
                self.assertEqual(seat_model.describe_seat(loop, "reviewer", self.settings)[0], turn)

    def test_doctor_agrees_with_the_pinned_hermes_resolver(self):
        """Hermes on the Messages wire ⇒ doctor lists the extra; elsewhere ⇒ never requires it.
        Hermes refusing the provider (an error, or a wire the proxy cannot speak) ⇒ doctor's
        ``model:`` line fails too. A decided seat's ``model:`` wire is the one Hermes uses."""
        rows = []
        for name, (cfg, env) in self.CASES.items():
            profile = self.home / "profiles" / name
            profile.mkdir(parents=True)
            (profile / "config.yaml").write_text(json.dumps(cfg))
            hermes = self.truth(profile, env)
            loop = {"id": "d", "seats": {"reviewer": {"profile": name}, "fixer": {"profile": name}}}
            status, _, _, wire = seat_model.describe_seat_wire(loop, "reviewer", self.settings)
            required = possible = None
            if wire is not None:
                required, possible = seat_model.extras_for(
                    wire["provider"], wire["api_mode"], wire["base_url"], model=wire["model"],
                    configured=wire["configured"], facts=wire["facts"], entry=wire["entry"],
                    hermes=wire["hermes"])
            rows.append((name, hermes, status, wire and wire["api_mode"], required, possible))
        if os.environ.get("DIAKTOROS_SHOW_AGREEMENT"):
            for row in rows:
                print(*row, file=sys.stderr)
        self.assertEqual(len(rows), len(self.CASES))
        # The CI gate counts tests, not comparisons: an emptied or shrunk table would still print
        # "Ran 1 test / OK". Pin the table's size so dropping cases is a deliberate edit.
        self.assertGreaterEqual(len(rows), self.MIN_CASES)
        for name, hermes, status, mode, required, possible in rows:
            with self.subTest(name, hermes=hermes, status=status, mode=mode, required=required,
                              possible=possible):
                if hermes.startswith("error:") or hermes in seat_model.REFUSED_API_MODES:
                    self.assertEqual(status, "fail")
                    continue
                if name in self.REFUSED_ENDPOINTS:
                    self.assertEqual(status, "fail")
                    write_profile(self.home, name, self.CASES[name][0]["model"], self.CASES[name][1],
                                  {"providers": self.CASES[name][0].get("providers", {})})
                    with self.assertRaisesRegex(seat_model.SeatModelError, "query or fragment"):
                        seat_model.resolve_profile(name, "reviewer", self.settings)
                    continue
                self.assertEqual(status, "ok")
                if hermes == "anthropic_messages":
                    self.assertIn("anthropic", required + possible)
                else:
                    self.assertNotIn("anthropic", required)
                if not possible:
                    self.assertEqual(mode, hermes)

    def test_an_api_mode_the_turn_refuses_fails_under_every_spelling(self):
        """Review of #4008: the turn refuses it as typed, also where Hermes would not go by it: an
        alias, a named entry (#4025)."""
        entry = {"acme": {"base_url": "https://gw.test/v1", "api_key": _DUMMY}}
        for provider in ("anthropic", "claude", "kimi-coding", "kimi", "glm", "zen", "mini-max", "acme"):
            for mode in ("bedrock_converse", "codex_app_server", "bedrock"):
                with self.subTest(provider, mode=mode):
                    write_profile(self.home, "refused", {"provider": provider, "default": "m",
                                                         "api_mode": mode},
                                  {f"{name}_API_KEY": _DUMMY for name in
                                   ("ANTHROPIC", "KIMI", "GLM", "OPENCODE_ZEN", "MINIMAX")},
                                  {"providers": entry})
                    with self.assertRaisesRegex(seat_model.SeatModelError, "proxy cannot speak"):
                        seat_model.resolve_profile("refused", "reviewer", self.settings)
                    loop = {"id": "d", "seats": {"reviewer": {"profile": "refused"}}}
                    status, detail, _ = seat_model.describe_seat(loop, "reviewer", self.settings)
                    self.assertEqual(status, "fail", detail)
                    self.assertIn("which the proxy cannot speak", detail)

    def test_no_built_in_seat_on_the_messages_wire_is_verified_when_a_name_is_gone(self):
        """#3990: for every API-key provider and alias this Hermes knows, with a name the Messages
        wire needs gone, doctor verifies no seat this Hermes puts on that wire, and fails none it
        puts elsewhere. Compared with Hermes itself, not with a list kept here: review of #4008
        found four seats that doctor's list had missed."""
        from concurrent.futures import ThreadPoolExecutor
        from diaktoros import seat_resolver
        user = self.root / "user-home"
        user.mkdir()
        run = subprocess.run([str(self.python), "-E", "-s", "-B", "-c", _EVERY_BUILT_IN,
                              str(self.source), _DUMMY],
                             env={"PATH": "/usr/bin:/bin", "HOME": str(user), "LANG": "C.UTF-8",
                                  "HERMES_HOME": str(user)},
                             capture_output=True, timeout=300, check=True)
        cases, elsewhere = [], set()
        for row in json.loads(run.stdout.decode().strip().splitlines()[-1]):
            other = (row["known"], bool(row["model"].get("base_url")), row["model"].get("api_mode"))
            # Every seat on the wire; of those that are not, one per provider, URL or not, and api_mode.
            if row["mode"] == "anthropic_messages" or (row["mode"] == "chat_completions"
                                                       and other not in elsewhere):
                if row["mode"] == "chat_completions":
                    elsewhere.add(other)
                cases.append(row)

        def describe(item):
            number, row = item
            write_profile(self.home, f"p{number}", row["model"])
            loop = {"id": "d", "seats": {"reviewer": {"profile": f"p{number}"}}}
            return row, seat_model.describe_seat(loop, "reviewer", self.settings)

        here = '("agent.anthropic_message_convert", "normalize_model_name")'
        self.assertIn(here, seat_resolver.RESOLVER)
        moved = seat_resolver.RESOLVER.replace(here, '("agent.gone", "normalize_model_name")')
        with mock.patch.object(seat_resolver, "RESOLVER", moved), ThreadPoolExecutor(4) as pool:
            rows = list(pool.map(describe, enumerate(cases)))
        speak = [row for row, _ in rows if row["mode"] == "anthropic_messages"]
        self.assertGreater(len(speak), 30)
        self.assertGreater(len(rows) - len(speak), 30)
        self.assertTrue(any(row["kimi_code"] and row["model"].get("base_url") for row in speak))
        for row, (status, detail, _) in rows:
            with self.subTest(row["model"], mode=row["mode"], doctor=status):
                if row["mode"] == "anthropic_messages":
                    self.assertEqual(status, "warn" if row["kimi_code"] else "fail", detail)
                    self.assertIn("agent.gone.normalize_model_name", detail)
                else:
                    self.assertNotEqual(status, "fail", detail)

    def test_a_seat_carries_what_the_profile_sets_for_its_provider(self):
        """#3635: the resolver asks this Hermes's own functions; a pin that moves one fails here."""
        entry = {"base_url": "https://gw.test/v1", "api_key": _DUMMY, "extra_headers": {"x-org": "two"},
                 "extra_body": {"thinking": False}, "models": {"m": {"context_length": 99000}}}
        gateway = ({"body": {"thinking": False}, "context_length": 99000}, "two")
        for name, cfg, want in (
                ("routing", {"model": {"provider": "openrouter", "default": "v/m"}, "provider_routing": {
                    "data_collection": "deny", "sort": " Price ", "models": {"m": {"only": ["one"]}}}},
                 ({"body": {"provider": {"data_collection": "deny", "sort": "price", "only": ["one"]}},
                   "context_length": 0}, None)),
                ("named", {"model": {"provider": "acme", "default": "m",
                                     "default_headers": {"X-Org": "one"}}, "providers": {"acme": entry}},
                 gateway),
                ("messages", {"model": {"provider": "acme", "default": "m",
                                        "default_headers": {"X-Org": "one"}},
                              "providers": {"acme": {**entry, "base_url": "https://gw.test/anthropic"}}},
                 ({"body": {}, "context_length": 99000}, "two")),
                ("by address", {"model": {"provider": "custom", "default": "m", "api_key": _DUMMY,
                                          "base_url": entry["base_url"]},
                                "custom_providers": [{"name": "Acme", **entry}]}, gateway)):
            with self.subTest(name):
                write_profile(self.home, "set", cfg.pop("model"), {"OPENROUTER_API_KEY": _DUMMY}, cfg)
                seat = seat_model.resolve_profile("set", "reviewer", self.settings)
                self.assertEqual((seat.provider_settings, dict(seat.headers).get("x-org")), want)

if __name__ == "__main__":
    unittest.main()
