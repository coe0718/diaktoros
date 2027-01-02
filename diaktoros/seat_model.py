"""Which model, provider and credential a seat's isolated turn uses (issue #32).

Each seat — reviewer, fixer, adjudicator — runs as its own Hermes profile, and the profile decides
the model, the provider and the account. The isolated turn cannot read the profile itself (its
sandbox has no host home and no credentials), so the **host** resolves it, right before the turn:

* the seat's profile home (``$HERMES_HOME`` for ``default``, else ``profiles/<name>``) is handed to
  Hermes's own resolution — ``agent.secret_scope`` for the profile's ``.env`` and secret sources
  (#2374; ``load_hermes_dotenv`` on a Hermes without it), then
  ``hermes_cli.runtime_provider.resolve_runtime_provider`` — the
  same path ``hermes -p <name> chat`` takes, including ``auth.json`` credential pools and named
  ``custom_providers``. It runs in a **separate process per seat**, with an environment built from
  scratch (no inherited provider variables), so one seat's credential can never satisfy another
  seat's resolution. The key comes back over a pipe and lives only in the host inference proxy.
* the DirectSDK experimental provider is a host-only process backend: its installed Python
  client owns native CLI login and tool projection; the sandbox uses the ordinary bounded
  chat-completions socket and dummy credential. No native auth file is copied.
* the result must be one of the inference proxy's wire contracts — ``chat_completions``,
  ``codex_responses`` or ``anthropic_messages`` (see ``inference_proxy.CONTRACTS``) — over HTTPS
  with a non-empty credential. API-key providers and the OAuth/subscription providers Hermes
  resolves to one of those (``openai-codex`` and ``xai-oauth`` → Responses, ``qwen-oauth`` and
  ``nous`` → chat-completions, ``minimax-oauth`` → Messages with a bearer token, ``anthropic``
  with a Claude subscription token → Messages with the Claude Code identity) are accepted.
  Copilot, Bedrock, Vertex, Azure Foundry, MoA, the ``codex_app_server`` runtime and any other
  ``api_mode`` are refused *before* a credential is looked up.
* an OAuth credential is only its short-lived **access token**: Hermes keeps the refresh token
  in the profile's ``auth.json`` (under its own ``auth.lock``). The host re-runs the same
  isolated resolution when the token nears the expiry Hermes (or the token itself) states, or
  once after an upstream 401; every resolution of one profile is serialized (a per-profile
  thread lock plus a ``flock``), so two seats sharing a profile never refresh in parallel, and
  the second one simply reads the token the first refreshed. The sandbox only ever sees a dummy.

``diaktoros-runtime.json`` names host paths (``source``, ``venv``, ``runtime``, ``rust``). The
model may additionally be overridden there. Precedence, per seat:

1. ``seats.<seat>`` in the runtime file — ``{"model", "upstream", "key_file"}`` — an explicit,
   per-seat override (testing, or a profile whose provider the proxy cannot speak);
2. the seat's Hermes profile — the default, and the point of the design;
3. the legacy top-level ``model``/``upstream``/``key_file`` — used **only** when the profile cannot
   be resolved, so pre-#32 runtime files keep working; ``doctor`` and ``selftest`` warn whenever
   it is in effect, because it gives every such seat the same model.

Anything else fails closed: the turn is not launched and the ledger records the reason.
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import sys
import threading
from urllib.parse import urlsplit

from . import config, hostdirs, seat_resolver, util
from .config import host_guards

SEATS = ("reviewer", "fixer", "adjudicator", "triage", "shadow")
HOST_KEYS = ("source", "venv", "runtime")
OVERRIDE_KEYS = ("model", "upstream", "key_file")
RESOLVE_TIMEOUT = 90

# Providers refused by name before Hermes resolves (and possibly refreshes) anything: a token
# exchange with provider-specific client headers (Copilot), cloud IAM signing (Bedrock, Vertex,
# Azure Foundry), or a fan-out of several models (MoA).
UNSUPPORTED_PROVIDERS = frozenset({
    "copilot", "copilot-acp", "github-copilot", "bedrock", "aws-bedrock", "vertex",
    "google-vertex", "vertex-ai", "gcp-vertex", "vertexai", "azure-foundry", "moa",
})
# OAuth/subscription providers whose Hermes runtime speaks a proxied wire format, and that format.
# ``anthropic`` is not listed: it may hold an API key or a Claude subscription token, and Hermes's
# resolution decides (``client_identity == "claude_code"`` when it is the subscription).
# What Hermes accepts as agent.reasoning_effort (hermes_constants.VALID_REASONING_EFFORTS, plus
# "none" for off), the values a seat's profile may name (#874).
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
OAUTH_PROVIDERS = {"openai-codex": "codex_responses", "xai-oauth": "codex_responses",
                   "qwen-oauth": "chat_completions", "nous": "chat_completions",
                   "minimax-oauth": "anthropic_messages"}
ANTHROPIC_ALIASES = frozenset({"anthropic", "claude", "claude-code"})
REFUSED_API_MODES = frozenset({"bedrock_converse", "codex_app_server"})

# Optional Hermes extras a seat's sandboxed Hermes imports to talk to its provider (#118). Keyed
# by the extra's name in Hermes's ``pyproject.toml`` ``[project.optional-dependencies]``; every
# fact is from the pinned Hermes source. The sandbox runs on the wire (``api_mode``) the host's
# Hermes resolves for the seat, so the table predicts that resolution:
#
# * ``module`` — the import that proves the extra is installed (Hermes's own anchor for it,
#   ``pm/extras.py`` ``ANCHORS``), checked with ``find_spec`` by the runtime venv's python;
# * ``wires`` — the proxied ``api_mode``s whose Hermes client imports it (``anthropic_messages``:
#   ``agent/agent_init.py`` → ``anthropic_adapter.build_anthropic_client`` → ``import anthropic``,
#   for every provider on that wire, the Claude subscription included);
# * ``pinned`` — providers whose wire Hermes fixes whatever ``model.api_mode`` says:
#   ``anthropic`` (``runtime_provider``: ``provider == "anthropic"`` → ``anthropic_messages``) and
#   ``minimax-oauth`` (``_minimax_oauth_runtime``);
# * ``providers`` / ``hosts`` / ``url_suffixes`` / ``host_paths`` — providers whose overlay
#   transport is that wire (``hermes_cli/providers.py``) and base URLs Hermes maps onto it
#   (``runtime_provider._detect_api_mode_for_url``). These are *fallbacks*: a configured
#   ``model.api_mode`` wins over both (``_configured_or_fallback_api_mode``: configured, else
#   ``_fallback_api_mode``; ``_custom_runtime``: ``api_mode or _detect_api_mode_for_url``), so an
#   explicit non-Messages ``api_mode`` means the package is never imported;
# * ``models`` — provider families whose *model* picks the wire, by model-id prefix
#   (``hermes_cli/models.py`` ``_OPENCODE_API_MODE_PREFIXES``). For the built-in providers
#   (``builtin_models``) the model wins over a configured ``api_mode`` (``opencode_by_model``); a
#   custom provider named after a family keeps its own ``api_mode``;
# * ``possible`` — providers Hermes *can* put on that wire depending on what doctor does not read:
#   ``models`` prefixes (empty: any model), ``required_if`` / ``possible_if`` the profile settings
#   that make it certain / possible (neither matching: never), ``unless_configured`` when an
#   explicit ``api_mode`` decides instead, ``ignores_api_mode`` when Hermes derives
#   the wire itself (``nous``: ``nous_api_mode``), and ``why``. Without the package such a
#   seat is ⚠️, never ✅.
#
# The fix is Hermes's own command for a missing extra (``pm/extras.py`` ``install_hint``).
HERMES_EXTRAS = {
    "anthropic": {
        "module": "anthropic",
        "wires": frozenset({"anthropic_messages"}),
        "pinned": ANTHROPIC_ALIASES | {"minimax-oauth"},
        "providers": frozenset({"minimax", "minimax-cn", "tencent-tokenplan"}),
        "hosts": frozenset({"api.anthropic.com"}),
        "url_suffixes": ("/anthropic", "/anthropic/v1"),
        "host_paths": (("api.kimi.com", "/coding"),),
        "models": {"opencode-zen": ("claude-", "union-alpha", "qwen"),
                   "opencode-go": ("minimax-", "qwen", "union-alpha")},
        "builtin_models": frozenset({"opencode-zen", "opencode", "zen", "opencode-go", "go",
                                     "opencode-go-sub"}),
        "possible": {
            # hermes_cli/providers.py nous_api_mode: anthropic/* is on the Messages wire only with
            # nous.anthropic_wire: native; agent/nous_wire.py may promote a session to it only on
            # `auto`. Unset or `chat` never reaches it. nous ignores model.api_mode.
            "nous": {"models": ("anthropic/",),
                     "required_if": {"nous_anthropic_wire": "native"},
                     "possible_if": {"nous_anthropic_wire": "auto"}, "ignores_api_mode": True,
                     "why": "when nous.anthropic_wire: auto promotes the session"},
            # hermes_cli/auth_zai_kimi.py _resolve_kimi_base_url: a Kimi Code (sk-kimi-) key is
            # redirected to api.kimi.com/coding, which Hermes speaks on the Messages wire, whatever
            # model.base_url says.
            "kimi-coding": {"models": (), "unless_configured": True,
                            "why": "with a Kimi Code key (redirected to api.kimi.com/coding)"},
        },
    },
}
# Hermes's aliases for the provider families above (hermes_cli/auth.py, hermes_cli/models.py
# opencode_provider_family), so a profile's spelling finds its table entry.
PROVIDER_FAMILIES = {
    "opencode": "opencode-zen", "zen": "opencode-zen", "go": "opencode-go",
    "opencode-go-sub": "opencode-go",
    "nous-portal": "nous", "nousresearch": "nous",
    "kimi": "kimi-coding", "kimi-for-coding": "kimi-coding", "moonshot": "kimi-coding",
    "kimi-coding-cn": "kimi-coding", "kimi-cn": "kimi-coding", "moonshot-cn": "kimi-coding",
}
# Hermes's spellings of a configured api_mode (hermes_cli/config_providers.py _API_MODE_ALIASES,
# all 13). Used only when Hermes itself cannot be imported: the describe step asks Hermes's own
# ``runtime_provider._parse_api_mode`` whenever it can.
API_MODE_ALIASES = {
    "openai": "chat_completions", "openai_chat": "chat_completions",
    "openai-chat": "chat_completions", "chat-completions": "chat_completions",
    "chatcompletions": "chat_completions", "responses": "codex_responses",
    "openai_responses": "codex_responses", "openai-responses": "codex_responses",
    "anthropic": "anthropic_messages", "anthropic-messages": "anthropic_messages",
    "messages": "anthropic_messages", "bedrock": "bedrock_converse",
    "bedrock-converse": "bedrock_converse",
}


def provider_family(provider: str) -> str:
    provider = (provider or "").strip().lower()
    for family in ("opencode-go", "opencode-zen"):    # built-ins and custom names extending them
        if provider.startswith(family):
            return family
    return PROVIDER_FAMILIES.get(provider, provider)


def _bare_model(provider: str, family: str, model: str) -> str:
    model = (model or "").strip().lower()
    for prefix in (f"{provider}/", f"{family}/"):
        if model.startswith(prefix):
            return model[len(prefix):]
    # OpenCode's own providers take no vendor prefix, so Hermes drops whichever is there (#3636).
    return model.split("/", 1)[-1] if provider in HERMES_EXTRAS["anthropic"]["builtin_models"] else model


def _matches(facts: dict, wanted: dict) -> bool:
    return bool(wanted) and all(str(facts.get(k) or "").strip().lower() == v
                                for k, v in wanted.items())


def _canonical_mode(raw: str) -> str:
    """A configured api_mode as Hermes reads it (``runtime_provider._parse_api_mode``): aliases
    canonicalized, anything unknown ignored."""
    mode = (raw or "").strip().lower()
    mode = API_MODE_ALIASES.get(mode, mode)
    return mode if mode in {"chat_completions", "codex_responses", "anthropic_messages",
                            "bedrock_converse", "codex_app_server"} else ""


def _url_wire(spec: dict, url: str) -> bool:
    """Without Hermes: does this base URL map onto the extra's wire? Mirrors
    ``runtime_provider._detect_api_mode_for_url`` — the *parsed path* is tested, so a query or
    fragment does not hide an ``/anthropic`` endpoint. With Hermes, its own function answers."""
    raw = (url or "").strip().lower()
    parts = urlsplit(raw)
    host = parts.hostname or ""
    path = parts.path.rstrip("/")
    return bool(raw) and (host in spec["hosts"] or path.endswith(spec["url_suffixes"])
                          or any(host == h and p in path for h, p in spec["host_paths"]))


def _opencode_family(provider: str, url: str) -> str:
    """``runtime_provider_custom._opencode_family_for_custom``: by name, else an opencode.ai host."""
    family = provider_family(provider)
    if family in ("opencode-zen", "opencode-go"):
        return family
    url = (url or "").strip().lower()
    if (urlsplit(url).hostname or "") == "opencode.ai":
        return "opencode-go" if "/zen/go" in url else "opencode-zen"
    return ""


def _named_entry_extras(provider: str, model: str, entry: dict,
                        explain: dict) -> tuple[list[str], list[str]]:
    """A named custom provider: Hermes ignores ``model.api_mode`` and takes the wire from the
    entry — its ``api_mode``/``transport``, else URL detection, else chat
    (``_custom_runtime``) — except that an OpenCode-family entry with no ``api_mode`` re-derives
    it from the model on the direct path while a credential-pool hit keeps the URL's wire
    (``_try_resolve_from_custom_pool`` returns first). Doctor cannot see the pool, so when the two
    paths disagree the extra is only *possible*.

    ``entry`` comes from Hermes's own lookup when Hermes is importable (``url_wire``,
    ``family`` and ``model_wire`` computed by Hermes); the local fallbacks below only fill in a
    field it did not supply."""
    where = entry.get("where") or "the provider entry"
    pinned = _canonical_mode(str(entry.get("api_mode") or ""))
    url = str(entry.get("url") or "")
    effective = str(entry.get("model") or model or "")
    family = entry["family"] if "family" in entry else _opencode_family(provider, url)
    required, possible = [], []
    for extra, spec in HERMES_EXTRAS.items():
        wire = sorted(spec["wires"])[0]
        if pinned:
            if pinned in spec["wires"]:
                required.append(extra)
                explain[extra] = f"{where} sets api_mode {pinned}"
            explain["wire"] = pinned
            continue
        by_url = (entry["url_wire"] in spec["wires"] if "url_wire" in entry
                  else _url_wire(spec, url))
        if "model_wire" in entry:
            by_model = bool(family) and entry["model_wire"] in spec["wires"]
        else:
            bare = _bare_model(provider, family, effective) if family else ""
            by_model = bool(family) and bare.startswith(spec["models"].get(family, ()))
        if by_url and (by_model or not family):
            required.append(extra)
            explain[extra] = f"Hermes maps {where}'s URL to {wire}"
            explain["wire"] = wire
        elif by_url or by_model:
            possible.append(extra)
            explain[extra] = (f"{where} is an OpenCode-family endpoint: Hermes derives the wire "
                              f"from the model ({effective}) unless its credential comes from a "
                              "pool, which keeps the URL's wire")
            explain["wire"] = (entry.get("model_wire") if family and entry.get("model_wire")
                               else wire if by_model else "")
        else:
            explain["wire"] = ((entry.get("model_wire") if family else "")
                               or entry.get("url_wire") or "chat_completions")
    return required, possible


def _sure_wire(spec: dict, wire: str, provider: str, model: str, bare: str, url: str, mode: str,
               conf: str, hermes: dict | None) -> str:
    """Why a built-in provider is certainly on the extra's ``wire``, or "". ``conf`` is the
    profile's own api_mode, ``mode`` the expected one, ``hermes`` the describe step's answers. The
    wire Hermes itself gives the provider decides when it could say (#3990); this table does not
    know every provider, nor that some leave the wire on another host."""
    if provider in spec["pinned"]:
        return f"{provider} is always on {wire}"
    said = str((hermes or {}).get("wire") or "")
    if said and said != "by key":
        return f"Hermes puts {provider} on {wire}" if said in spec["wires"] else ""
    family = provider_family(provider)
    overridden = bool(conf) and conf not in spec["wires"]
    by_model = (family in spec["models"] and bare.startswith(spec["models"][family])
                and (provider in spec["builtin_models"] or not overridden))
    return (f"model.api_mode is {conf}" if conf in spec["wires"]
            else f"{provider}/{model} is routed to {wire}" if by_model
            else f"{provider} is on {mode}" if mode in spec["wires"]
            else f"{provider}'s default wire is {wire}"
            if provider in spec["providers"] and not overridden
            else f"Hermes maps {url} to {wire}" if not overridden and (
                hermes.get("url_wire") in spec["wires"] if hermes is not None
                else _url_wire(spec, url))
            else "")


def extras_for(provider: str, api_mode: str = "", base_url: str = "", *, model: str = "",
               configured: str = "", facts: dict | None = None, entry: dict | None = None,
               hermes: dict | None = None, entry_hint: bool = False,
               explain: dict | None = None) -> tuple[list[str], list[str]]:
    """``(required, possible)`` optional Hermes extras (``HERMES_EXTRAS`` keys) for a seat.

    ``api_mode`` is the wire the seat is expected on; ``configured`` the profile's own
    ``model.api_mode`` (empty when unset), which beats provider and URL fallbacks as it does in
    Hermes; ``facts`` carries profile settings ``required_if``/``possible_if`` read
    (``nous_anthropic_wire``) — never a credential. ``entry`` is the named custom provider the
    profile selects (``{"where", "url", "api_mode", "model"}``, from the describe step): Hermes
    resolves such a seat from the entry, not from ``model.api_mode``. ``explain``, when given,
    receives the reason per extra and ``"wire"`` — the wire Hermes will use when it is decided.
    ``hermes`` is the describe step's answer from Hermes's own functions (``url_wire`` for the
    model's base URL, ``entry``); ``None`` means Hermes could not be imported there, and then
    ``entry_hint`` — a config entry *might* decide this provider — makes anything not required
    only *possible*: without Hermes, doctor does not claim "not needed" for such a seat.
    Raises ValueError on a malformed URL.
    """
    explain = explain if explain is not None else {}
    provider = (provider or "").strip().lower()
    entry = entry or (hermes or {}).get("entry")
    if entry:
        return _named_entry_extras(provider, model, entry, explain)
    family = provider_family(provider)
    bare = _bare_model(provider, family, model)
    url = (base_url or "").strip().rstrip("/").lower()
    _ = urlsplit(url).hostname                          # a malformed URL raises here
    configured = _canonical_mode(configured)
    facts = facts or {}
    required, possible = [], []
    for extra, spec in HERMES_EXTRAS.items():
        maybe = spec["possible"].get(family)
        wire = sorted(spec["wires"])[0]
        # Hermes derives some providers' wire itself (nous), whatever model.api_mode says.
        mode, conf = ("", "") if maybe and maybe.get("ignores_api_mode") else (api_mode, configured)
        reason = _sure_wire(spec, wire, provider, model, bare, url, mode, conf, hermes)
        if reason:
            required.append(extra)
            explain[extra], explain["wire"] = reason, wire
            continue
        if not maybe and (hermes or {}).get("wire") == "by key":
            maybe = {"models": (), "why": f"when {provider} picks it for {model}, with its key"}
        if (not maybe or (maybe["models"] and not bare.startswith(maybe["models"]))
                or (maybe.get("unless_configured") and conf and conf not in spec["wires"])):
            continue
        if _matches(facts, maybe.get("required_if") or {}):
            required.append(extra)
            setting = ", ".join(f"{k.replace('_', '.', 1)}: {v}"
                                for k, v in maybe["required_if"].items())
            explain[extra], explain["wire"] = f"{setting} puts {model} on {wire}", wire
        elif "possible_if" not in maybe or _matches(facts, maybe["possible_if"]):
            possible.append(extra)
            explain[extra] = maybe["why"]
    if hermes is None and entry_hint:
        for extra in HERMES_EXTRAS:
            if extra not in required + possible:
                possible.append(extra)
                explain[extra] = ("when its providers:/custom_providers: entry puts it there — "
                                  "Hermes could not be imported from the runtime source to say")
    return required, possible


_SECRETISH = re.compile(r"(gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}"
                        r"|sk-[A-Za-z0-9_-]{12,}|Bearer\s+\S+|[A-Za-z0-9_-]{40,})")


# "claude_code": a Claude subscription token. "reasoning_echo": the endpoint refuses a tool call
# sent back with no ``reasoning_content`` (#3637, Hermes's ``model.reasoning_echo``).
CLIENTS = frozenset({"claude_code", "reasoning_echo"})


class SeatModelError(Exception):
    """The seat's model cannot be resolved; the message says why and what to change."""


class ProviderSettingsError(SeatModelError):
    """The profile's model resolves, but not what the profile sets for its provider (#3635). One of
    those can say who may read the prompt, so the seat is held: no legacy model stands in."""


@dataclass(frozen=True)
class SeatInference:
    """Everything the host needs to start one seat's inference proxy. ``key`` never prints."""
    seat: str
    profile: str
    origin: str          # "override" | "profile" | "legacy"
    provider: str
    model: str
    upstream: str
    key: str = field(repr=False, compare=False)
    warning: str = ""
    api_mode: str = "chat_completions"
    auth: str = "api_key"                 # "api_key" | "oauth"
    scheme: str = "bearer"                # how the upstream takes it: "bearer" | "x-api-key"
    headers: tuple = field(default=(), repr=False)   # host-chosen, non-credential
    expires_at: float | None = field(default=None, repr=False, compare=False)
    wire_model: str = ""                  # the model id on the wire, when Hermes normalizes it
    client_identity: str = ""             # what the sandbox's Hermes must be told: CLIENTS
    refreshable: bool = False
    settings: dict | None = field(default=None, repr=False, compare=False)
    # The profile's agent.reasoning_effort (#874), carried into the sandbox's Hermes config: the
    # turn thinks as hard as the operator set the seat to. "" = unset (Hermes's default).
    reasoning_effort: str = ""
    # What the profile sets for its provider, which the sandbox's Hermes cannot see (#3635):
    # ``body``, fields of every request (OpenRouter's provider_routing, a custom provider's
    # extra_body), added by the proxy; ``context_length``, written into the sandbox's config. They
    # travel on the credential, which every turn is given.
    provider_settings: dict = field(default_factory=dict, repr=False, compare=False)

    @property
    def host(self) -> str:
        return urlsplit(self.upstream).hostname or ""

    @property
    def proxy_model(self) -> str:
        """The model the proxy forces into every body (Hermes's wire spelling of it)."""
        return self.wire_model or self.model

    @property
    def auth_label(self) -> str:
        if self.auth == "external_process":
            return "native host process"
        return "OAuth (host-refreshed)" if self.auth == "oauth" else "API key"

    def identity(self) -> tuple:
        """Distinct (provider, model, endpoint, credential) — for once-per-resolution checks."""
        return (self.provider, self.model, self.upstream,
                self.profile if self.auth == "external_process" else
                hashlib.sha256(self.key.encode()).hexdigest())

    def describe(self) -> str:
        where = {"override": "runtime override seats." + self.seat,
                 "legacy": "LEGACY runtime model",
                 "profile": "profile " + self.profile}[self.origin]
        what = self.model if self.origin != "profile" else f"{self.provider} / {self.model}"
        return f"{where}: {what} via {self.host} [{self.api_mode}, {self.auth_label}]"

    def credential(self):
        """The first ``inference_proxy.Credential`` (host-side only)."""
        from .inference_proxy import Credential
        return Credential(self.key, self.scheme, self.headers, self.expires_at,
                          self.provider_settings)

    def credential_provider(self):
        """What the turn's proxy authenticates with: a static key, or a host-refreshed token."""
        from .inference_proxy import RefreshingCredential, StaticCredential
        if self.auth == "external_process":
            from .directsdk_backend import ProcessCredential
            return ProcessCredential(self.profile, self.settings)
        if not self.refreshable or self.origin != "profile":
            return StaticCredential(self.credential())
        return RefreshingCredential(self.credential(), self._refresh)

    def _refresh(self, stale: str):
        """Re-resolve this seat's profile through Hermes; a new credential or an exception."""
        fresh = resolve_profile(self.profile, self.seat, self.settings,
                                stale=hashlib.sha256(stale.encode()).hexdigest())
        if (fresh.api_mode, fresh.upstream, fresh.wire_model or fresh.model) != \
                (self.api_mode, self.upstream, self.wire_model or self.model):
            raise SeatModelError(f"profile {self.profile} changed provider or model mid-turn")
        return fresh.credential()


# -- the runtime file --------------------------------------------------------------------------

def rust_required() -> bool:
    """The native macOS backend mounts a toolchain on every turn; bubblewrap does not."""
    return sys.platform == "darwin"


def parse_runtime(settings: object) -> dict:
    """Validate the runtime file's shape; raise ``ValueError`` naming what is wrong.

    Required: the three host paths. Optional on Linux: ``rust``, a toolchain directory or ``""``
    for none. On macOS a non-empty ``rust`` is required here (``rust_required``, #2845).
    Optional: ``node``, a Node install root or ``""`` (#1149),
    the legacy global trio (all three or none) and a ``seats`` object of per-seat override trios.
    """
    if not isinstance(settings, dict):
        raise ValueError("runtime file must be a JSON object")
    allowed = set(HOST_KEYS) | set(OVERRIDE_KEYS) | {"seats", "node", "rust", "go"}
    extra = sorted(set(settings) - allowed)
    missing = [key for key in HOST_KEYS if key not in settings]
    if extra or missing:
        raise ValueError("runtime keys: " + "; ".join(
            ([f"missing {', '.join(missing)}"] if missing else []) +
            ([f"unexpected {', '.join(extra)}"] if extra else [])))
    bad = [key for key in HOST_KEYS if not isinstance(settings[key], str) or not settings[key]]
    if bad:
        raise ValueError(f"empty or non-string: {', '.join(bad)}")
    for key in ("rust", "go"):
        if not isinstance(settings.get(key, ""), str):
            raise ValueError(f'{key} must be a string: a toolchain directory, or "" for none')
    if rust_required() and not settings.get("rust"):
        # Refused here, where every reader of the file passes (the turn path included), not only
        # in setup, doctor and selftest: a native turn with no toolchain was counted against the
        # daily cap and then died on ``Path(None)`` (#2845).
        raise ValueError("runtime keys: missing rust (the native macOS backend mounts a Rust "
                         "toolchain on every turn: `hermes dk setup --rust PATH`)")
    if not isinstance(settings.get("node", ""), str):
        raise ValueError('node must be a string: a Node install root, or "" for none')
    present = [key for key in OVERRIDE_KEYS if key in settings]
    if present and len(present) != len(OVERRIDE_KEYS):
        raise ValueError("the legacy model override needs all of model, upstream, key_file "
                         f"(found only {', '.join(present)})")
    if present:
        _override_shape(settings, "runtime")
    seats = settings.get("seats", {})
    if not isinstance(seats, dict):
        raise ValueError("seats must be an object of per-seat overrides")
    for seat, block in seats.items():
        if seat not in SEATS:
            raise ValueError(f"seats.{seat}: unknown seat (use {', '.join(SEATS)})")
        if not isinstance(block, dict) or set(block) != set(OVERRIDE_KEYS):
            raise ValueError(f"seats.{seat} must have exactly model, upstream, key_file")
        _override_shape(block, f"seats.{seat}")
    return settings


def _override_shape(block: dict, where: str) -> None:
    bad = [key for key in OVERRIDE_KEYS if not isinstance(block.get(key), str) or not block[key]]
    if bad:
        raise ValueError(f"{where}: empty or non-string {', '.join(bad)}")


def load_runtime(path: Path) -> dict:
    return parse_runtime(json.loads(Path(path).read_text()))


def legacy_override(settings: dict) -> dict | None:
    return ({key: settings[key] for key in OVERRIDE_KEYS}
            if all(key in settings for key in OVERRIDE_KEYS) else None)


def seat_override(settings: dict, seat: str) -> dict | None:
    return (settings.get("seats") or {}).get(seat)


def check_upstream(upstream: str, where: str, api_mode: str = "chat_completions") -> str:
    from .inference_proxy import _NoRedirectConnection, contract_for
    suffix = contract_for(api_mode).upstream_suffix
    try:
        scheme = urlsplit(upstream).scheme
        if scheme == "https":
            _NoRedirectConnection(upstream, suffix)
    except ValueError:      # its text can quote the URL, credentials included: never repeated
        raise SeatModelError(f"{where}: upstream must be https://host[:port]/…{suffix} with a "
                             "valid host, a port from 1 to 65535 if any, and no credentials, "
                             "query or fragment") from None
    if scheme != "https":
        raise SeatModelError(f"{where}: inference must use HTTPS, got {scheme or '(none)'!r}")
    return upstream


def check_model(model: str, where: str) -> str:
    """An override's model name, refused when it is only whitespace."""
    if not model.strip():
        raise SeatModelError(f"{where}: model is blank")
    return model


def check_override(block: dict, where: str) -> None:
    """Refuse a runtime override (a seat's, or the legacy trio) no turn could use.

    Everything but the key file, which is never opened here: the turn applies this before it
    reads the key, and doctor's description applies it alone (#3669).
    """
    check_model(block["model"], where)
    check_upstream(block["upstream"], where)


def upstream_for(base_url: str, where: str, api_mode: str = "chat_completions") -> str:
    """A provider base URL → the proxy's fixed upstream URL for ``api_mode``.

    ``…/v1`` + ``/chat/completions``; a Responses base (``…/backend-api/codex``, ``…/v1``) +
    ``/responses``; an Anthropic base with any trailing ``/v1`` removed + ``/v1/messages`` (the
    Anthropic SDK's own rule).
    """
    from .inference_proxy import contract_for
    suffix = contract_for(api_mode).upstream_suffix
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise SeatModelError(f"{where}: the provider resolved without a base URL")
    if api_mode == "anthropic_messages":
        base = re.sub(r"/v1$", "", base)
    return check_upstream(base if base.endswith(suffix) else base + suffix, where, api_mode)


def key_text_is_one_line(key: str) -> bool:
    """The production rule for a stripped key file's text: non-empty and a single line.

    ``_read_key_file`` and selftest's key-file check both apply it.
    """
    return bool(key) and "\n" not in key and "\r" not in key


def _read_key_file(raw: str, where: str) -> str:
    path = Path(raw).expanduser()
    try:
        info = path.lstat()
    except OSError:
        raise SeatModelError(f"{where}: key file {path} does not exist") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() \
            or info.st_mode & 0o077 or not info.st_mode & 0o400:
        raise SeatModelError(f"{where}: key file {path} must be a regular 0600 file you own "
                             f"(`chmod 600 {path}`)")
    try:
        key = path.read_text().strip()
    except UnicodeDecodeError:
        raise SeatModelError(f"{where}: key file {path} is not UTF-8 text") from None
    except OSError as exc:
        raise SeatModelError(f"{where}: key file {path} could not be read ({exc.__class__.__name__}"
                             f"); it must be a readable 0600 file you own "
                             f"(`chmod 600 {path}`)") from None
    if not key_text_is_one_line(key):
        raise SeatModelError(f"{where}: key file {path} is empty or has more than one line")
    return key


LEGACY_WHERE = "runtime model/upstream/key_file"


def _override_where(seat: str) -> str:
    return f"runtime seats.{seat}"


def _from_override(block: dict, seat: str, profile: str, origin: str, where: str,
                   warning: str = "") -> SeatInference:
    check_override(block, where)
    return SeatInference(seat, profile, origin, "runtime", block["model"], block["upstream"],
                         _read_key_file(block["key_file"], where), warning)


# -- Hermes, run as the seat's profile ------------------------------------------------------------



def hermes_interpreter(settings: dict | None) -> tuple[str, str]:
    """(python, source) for running Hermes: the runtime's venv and checkout, else this process."""
    if settings and settings.get("venv") and settings.get("source"):
        return str(Path(settings["venv"]) / "bin" / "python"), str(settings["source"])
    try:
        import hermes_cli  # noqa: F401 — the plugin normally runs inside Hermes
    except ImportError:
        raise SeatModelError("Hermes is not importable here and no runtime file names its venv "
                             "and source; write $HERMES_HOME/diaktoros-runtime.json") from None
    return sys.executable, str(Path(hermes_cli.__file__).resolve().parents[1])


def _redact(text: str, key: str = "") -> str:
    text = str(text)
    if key and len(key) >= 4:
        text = text.replace(key, "[REDACTED]")
    return _SECRETISH.sub("[REDACTED]", text)[:400]


_PROFILE_LOCKS: dict[str, threading.Lock] = {}
_PROFILE_LOCKS_GUARD = threading.Lock()


def lock_dir() -> Path:
    """Where the cross-process profile locks live: review-loop's host state, not a profile."""
    return config.host_path("seat_locks")


@contextlib.contextmanager
def profile_lock(profile: str):
    """Serialize every credential resolution of one profile, across threads and processes.

    Two seats (or two turns) sharing a profile must not refresh its OAuth token in parallel: the
    second waits, then resolves the token the first one refreshed. Hermes's own ``auth.lock``
    still guards ``auth.json`` inside the resolution; this lock keeps review-loop from even
    starting a second resolution meanwhile. The lock file lives in review-loop's state
    directory, never in the profile.
    """
    home = str(config.profile_dir(profile).expanduser().resolve())
    with _PROFILE_LOCKS_GUARD:
        local = _PROFILE_LOCKS.setdefault(home, threading.Lock())
    with local:
        try:
            # The host (gate enqueue) creates it; a worker never recreates host state, and
            # without it falls back to the in-process lock below.
            directory = hostdirs.ensure(lock_dir(), mode=0o700)
            handle = open(directory / (hashlib.sha256(home.encode()).hexdigest()[:24] + ".lock"), "a")
        except OSError:
            handle = None                       # read-only state: the thread lock still holds
        try:
            if handle is not None:
                try:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except ImportError:
                    pass
            yield
        finally:
            if handle is not None:
                handle.close()                  # closing releases the flock


def child_env(home, *, launch: bool = False) -> dict:
    """The whole environment of a Hermes child run for ``home``: none of this process's own,
    which inside Hermes holds the launch profile's keys. ``launch``: one of Hermes's commands,
    not a program of ours run in its interpreter."""
    try:
        import pwd
        user_home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        user_home = os.environ.get("HOME", "/")
    if host_guards.test_guard_active():
        user_home = os.environ.get("HOME", "/")   # a guarded test never hands Hermes the real HOME
    env = {"PATH": "/usr/bin:/bin", "HOME": user_home,
           "HERMES_HOME": str(home), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
    if not launch:
        # A resolution, not a Hermes launch: a source checkout with a pending dependency sync
        # otherwise has Hermes's bootstrap (``venv_sync.prepare_launch``) re-exec this child
        # into its package manager's interpreter, keeping our ``-E`` -- which hides the
        # environment that interpreter needs, so Hermes is unimportable and the answer lands
        # on the swapped stdout. Hermes's own opt-out for launch preparation.
        env["HERMES_DISABLE_LAZY_INSTALLS"] = "1"
    return env


def run_resolver(profile: str, mode: str, settings: dict | None,
                 timeout: int = RESOLVE_TIMEOUT, stale: str = "") -> dict:
    """Run Hermes as ``profile`` in its own process and return its JSON answer.

    The child's environment is built from scratch: HOME, PATH, and HERMES_HOME set to the profile
    home. Nothing from this process's environment — which, inside Hermes, holds the launch
    profile's provider keys — reaches the seat's resolution. ``resolve`` and ``refresh`` (which
    may rotate an OAuth token) run under ``profile_lock``; ``stale`` is the SHA-256 of a token
    the upstream rejected, so Hermes rotates that token rather than hand it back.
    """
    home = config.profile_dir(profile)
    python, source = hermes_interpreter(settings)
    env = child_env(home)
    from .inference_proxy import SUPPORTED_MODES
    policy = json.dumps({"unsupported": sorted(UNSUPPORTED_PROVIDERS), "oauth": OAUTH_PROVIDERS,
                         "modes": sorted(SUPPORTED_MODES), "refused_modes": sorted(REFUSED_API_MODES),
                         "anthropic": sorted(ANTHROPIC_ALIASES), "stale": stale})
    locked = profile_lock(profile) if mode in ("resolve", "refresh") else contextlib.nullcontext()
    try:
        with locked:
            process, said_last = _run_child(
                [python, "-E", "-s", "-B", "-c", util.leak_guard_code(seat_resolver.RESOLVER),
                 source, mode, policy], util.leak_guard_env(env, pythonpath=False), home, timeout)
    except subprocess.TimeoutExpired:
        raise SeatModelError(f"profile {profile}: Hermes did not resolve within {timeout}s") from None
    except OSError as exc:
        raise SeatModelError(f"profile {profile}: cannot run Hermes at {python} "
                             f"({type(exc).__name__}); check venv/source in the runtime file") from None
    try:
        answer = json.loads(process.stdout[:65536].decode("utf-8"))
        if not isinstance(answer, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        # Name what the child said last (redacted): "no answer" alone sends the operator to the
        # runtime file when the reason -- an import error, a relaunch -- is right there.
        said = [line for line in said_last.decode("utf-8", "replace").splitlines()
                if line.strip()]
        why = f": {_redact(said[-1])[:200]}" if said else ""
        raise SeatModelError(f"profile {profile}: Hermes gave no answer "
                             f"(rc={process.returncode}){why}; check venv/source in the runtime "
                             "file") from None
    return answer


def _run_child(argv: list, env: dict, home, timeout) -> tuple[subprocess.CompletedProcess, bytes]:
    """Run the resolver: ``(the finished process, the last 4096 bytes it said on stderr)``.

    The answer comes on a pipe only the resolver holds (it is not inheritable, and the resolver
    closes it once it has answered), so reading it to its end waits for the resolver alone.

    What the resolver says on stderr is wanted only for the error that names it, and anything
    the resolver starts inherits that descriptor and may outlive it (#2936). So it is neither a
    pipe read to its end (that waits for every such process, holding the profile lock until the
    timeout and losing the answer) nor a file (one of them still writing would fill it with
    nobody reading). It is a pipe a thread empties while the resolver runs, keeping the last
    4096 bytes; when the resolver has gone, the reading end is closed. A process that still
    holds the other end and writes to it is then told so by the kernel (EPIPE), and nothing it
    writes is kept anywhere."""
    read_end, write_end = os.pipe()
    tail, stop = bytearray(), threading.Event()

    def drain() -> None:
        # ``selectors``, not ``select.select``: that one cannot watch a descriptor numbered
        # 1024 or more, which a long-running host with many files open hands out (#2936).
        with selectors.DefaultSelector() as ready:
            ready.register(read_end, selectors.EVENT_READ)
            while True:
                stopping = stop.is_set()    # then: one last look at what is already there
                if ready.select(0 if stopping else 0.05):
                    chunk = os.read(read_end, 65536)
                    if not chunk:
                        return              # every writer has closed
                    tail.extend(chunk)
                    del tail[:-4096]
                if stopping:
                    return
    reader = threading.Thread(target=drain, daemon=True)
    try:
        with os.fdopen(write_end, "wb", buffering=0) as errors:
            reader.start()
            process = subprocess.run(argv, env=env, cwd=str(home), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=errors, timeout=timeout,
                                     check=False)
    finally:
        stop.set()
        if reader.ident is not None:
            reader.join()
        os.close(read_end)
    return process, bytes(tail)


def seats_for(loop: dict) -> list[str]:
    """The seats this loop can run isolated turns for (the adjudicator and triage only with
    their routes, the shadow only with its profile, #218)."""
    return list(config.loop_seats(loop)) + (
        ["adjudicator"] if str((loop.get("adjudicator") or {}).get("route") or "") else []) + (
        ["triage"] if config.triage_enabled(loop) else []) + (
        ["shadow"] if config.shadow_profile(loop) else [])


# Credential files Hermes may read for an OAuth/subscription seat outside the profile directory
# (Claude Code's login, the Codex CLI's, Qwen's) — in the user's real home, never in the sandbox.
USER_CREDENTIAL_FILES = (".claude/.credentials.json", ".codex/auth.json", ".qwen/oauth_creds.json")
PROFILE_SECRET_FILES = (".env", "auth.json", "auth.lock", "config.yaml", ".anthropic_oauth.json")


def secret_paths(loop: dict, settings: dict | None) -> list[str]:
    """Host files holding a seat's provider credential — none may be readable in the sandbox."""
    paths: list[str] = []
    for block in [legacy_override(settings or {}), *((settings or {}).get("seats") or {}).values()]:
        if block:
            paths.append(str(Path(block["key_file"]).expanduser()))
    for seat in seats_for(loop):
        home = config.profile_dir(config.seat_profile(loop, seat))
        paths += [str(home / name) for name in PROFILE_SECRET_FILES]
    try:
        import pwd
        user_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        user_home = Path.home()
    paths += [str(user_home / name) for name in USER_CREDENTIAL_FILES]
    return list(dict.fromkeys(paths))


def profile_problem(profile: str, seat: str) -> str:
    """Why this profile name cannot be used at all, or ``""``."""
    if not profile:
        return f"no Hermes profile is configured for the {seat} seat"
    if not config.profile_exists(profile):
        return (f"profile {profile} does not exist at {config.profile_dir(profile)} "
                "(or has no config.yaml)")
    return ""


def _headers(raw: object) -> tuple:
    if not isinstance(raw, dict):
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in raw.items()))


_CACHE_HEADERS = frozenset(("x-openrouter-cache", "x-openrouter-cache-ttl"))


def _seat_headers(answer: dict, where: str) -> tuple:
    """The upstream headers of a resolved seat: Hermes's for the endpoint, then the profile's own
    (#3635). One of those the proxy sets itself, or could not send, is left out: none holds a seat."""
    from .inference_proxy import Credential
    try:
        headers = dict(Credential("-", headers=_headers(answer.get("headers"))).headers)
    except ValueError:
        raise SeatModelError(f"{where}: Hermes gave headers the proxy will not send "
                             "(credential-like or malformed)") from None
    for name, value in _headers(answer.get("own_headers")):
        with contextlib.suppress(ValueError):       # UnicodeEncodeError is one too
            Credential("-", headers=((name, value.encode("latin-1").decode("latin-1")),))
            headers = {k: v for k, v in headers.items() if k.lower() != name.lower()} | {name: value}
    headers = {k: v for k, v in headers.items() if k.lower() not in _CACHE_HEADERS}
    return _headers(headers)


def _expiry(raw: object) -> float | None:
    return float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else None


# Hermes moved or removed something a turn is built from: nothing in the profile is wrong (#3990).
DRIFT_FIX = ("update Diaktoros to a version that knows this Hermes, or point source/venv in the "
             "runtime file at the Hermes this one was tested with")


def _refused(answer: dict, where: str, fixes: dict, key: str) -> SeatModelError:
    """The resolver's own refusal, with what to change."""
    kind = str(answer.get("kind") or "")
    error = ProviderSettingsError if kind == "settings" else SeatModelError
    fix = DRIFT_FIX if kind == "drift" else fixes.get(kind, "see above")
    return error(f"{where}: {_redact(answer['error'], key)} — {fix}")


def resolve_profile(profile: str, seat: str, settings: dict | None, *,
                    stale: str = "") -> SeatInference:
    """The seat's model from its profile, via Hermes; ``SeatModelError`` with a fix otherwise.

    ``stale`` (a SHA-256 of a rejected access token) asks Hermes to rotate that token first —
    the host's refresh path; the caller never sees a refresh token either way.
    """
    problem = profile_problem(profile, seat)
    if problem:
        raise SeatModelError(problem)
    answer = run_resolver(profile, "refresh" if stale else "resolve", settings, stale=stale)
    key = answer.get("key") if isinstance(answer.get("key"), str) else ""
    where = f"profile {profile}"
    requested = str(answer.get("requested") or "")
    fixes = {"unsupported": "set this profile's model.provider to one whose Hermes runtime is "
                            "chat_completions, codex_responses or anthropic_messages (an API-key "
                            "provider, openai-codex, xai-oauth, qwen-oauth, nous, minimax-oauth, "
                            "anthropic), or add a seats." + seat + " override to the runtime file",
             "credential": f"give profile {profile} its provider login or key (`hermes -p {profile} "
                           "auth`, or its .env), or add a seats override",
             "config": f"repair {config.profile_dir(profile) / 'config.yaml'}",
             "interpreter": "name a venv with Hermes's own dependencies in the runtime file "
                            "($HERMES_HOME/diaktoros-runtime.json): the interpreter the host "
                            "picked cannot read YAML, so no profile's model can be resolved",
             "unavailable": "point source/venv in the runtime file at the Hermes install",
             "settings": "correct them, or point the runtime file's source/venv at the pinned Hermes"}
    if answer.get("error"):
        raise _refused(answer, f"{where}{' (' + requested + ')' if requested else ''}", fixes, key)
    from .inference_proxy import SUPPORTED_MODES
    model = str(answer.get("model") or "").strip()
    provider = str(answer.get("provider") or requested)
    api_mode = str(answer.get("api_mode") or "")
    if api_mode not in SUPPORTED_MODES:
        raise SeatModelError(f"{where} ({requested}): provider speaks {api_mode or 'an unknown API'}, "
                             "which the inference proxy cannot forward — " + fixes["unsupported"])
    if not model:
        raise SeatModelError(f"{where}: no model.default set — `hermes -p {profile} model`")
    effort = str(answer.get("effort") or "")
    if effort and effort not in REASONING_EFFORTS:
        raise SeatModelError(f"{where}: agent.reasoning_effort {effort!r} is not one Hermes "
                             f"accepts ({', '.join(REASONING_EFFORTS)}) — fix it in "
                             f"{config.profile_dir(profile) / 'config.yaml'}")
    if answer.get("auth") == "external_process":
        from .directsdk_backend import PROVIDER, UPSTREAM
        if requested != PROVIDER or provider != PROVIDER or api_mode != "chat_completions" or answer.get("base_url") != UPSTREAM:
            raise SeatModelError(f"{where}: unsupported process backend")
        return SeatInference(seat, profile, "profile", PROVIDER, model, UPSTREAM,
                             "host-process", api_mode=api_mode, auth="external_process",
                             client_identity="directsdk", settings=settings,
                             reasoning_effort=effort)
    if not key or "\n" in key or "\r" in key:
        raise SeatModelError(f"{where} ({requested}): resolved without a usable credential — "
                             f"{fixes['credential']}")
    upstream = upstream_for(str(answer.get("base_url") or ""), where, api_mode)
    auth = "oauth" if answer.get("auth") == "oauth" else "api_key"
    scheme = "x-api-key" if answer.get("scheme") == "x-api-key" else "bearer"
    wire = str(answer.get("wire_model") or "").strip()
    return SeatInference(seat, profile, "profile", requested or provider, model, upstream, key,
                         api_mode=api_mode, auth=auth, scheme=scheme,
                         headers=_seat_headers(answer, f"{where} ({requested})"),
                         expires_at=_expiry(answer.get("expires_at")),
                         wire_model=wire if wire and wire != model else "",
                         client_identity=answer["identity"] if answer.get("identity") in CLIENTS else "",
                         refreshable=bool(answer.get("refreshable")), settings=settings,
                         reasoning_effort=effort,
                         provider_settings=answer.get("provider_settings") or {})


def resolve_seat(loop: dict, seat: str, settings: dict, *, resolver=None) -> SeatInference:
    """Apply the precedence (override > profile > legacy) for one seat, or raise with the reason."""
    if seat not in SEATS:
        raise SeatModelError(f"unknown seat {seat!r}")
    resolver = resolver or resolve_profile
    profile = config.seat_profile(loop, seat)
    override = seat_override(settings, seat)
    if override is not None:
        return _from_override(override, seat, profile, "override", _override_where(seat))
    try:
        return resolver(profile, seat, settings)
    except ProviderSettingsError:
        raise
    except SeatModelError as exc:
        legacy = legacy_override(settings)
        if legacy is None:
            raise
        return _from_override(legacy, seat, profile, "legacy", LEGACY_WHERE,
                              warning=f"{exc}; using the legacy runtime model instead")


def expected_wire(requested: str, api_mode: str = "") -> tuple[str, str]:
    """``(api_mode, auth label)`` a provider is expected to resolve to — no credential lookup."""
    if requested == "claude-subscription-directsdk-experimental":
        return "chat_completions", "native host process (login checked by selftest)"
    if requested in OAUTH_PROVIDERS:
        return OAUTH_PROVIDERS[requested], "OAuth (host-refreshed)"
    if requested in ANTHROPIC_ALIASES:
        return "anthropic_messages", "API key, or Claude subscription OAuth (host-refreshed)"
    return api_mode or "chat_completions", "API key"


def describe_seat(loop: dict, seat: str, settings: dict | None) -> tuple[str, str, str]:
    """Read-only (no credential lookup) — ``(status, detail, fix)`` with status ok|warn|fail."""
    return describe_seat_wire(loop, seat, settings)[:3]


def _describe_override(override: dict, seat: str,
                       profile: str) -> tuple[str, str, str, dict | None]:
    """``describe_seat_wire`` for a seat with a runtime override: ``fail`` when the turn would
    refuse it. The key file is not opened."""
    try:
        check_override(override, _override_where(seat))
    except SeatModelError as exc:
        return ("fail", f"{exc}; the {seat} turn will be held",
                f"correct seats.{seat} in {config.host_path('runtime')}, or remove it to use the "
                "seat's profile", None)
    return ("ok", f"runtime override seats.{seat}: {override['model']} via "
                  f"{urlsplit(override['upstream']).hostname} [chat_completions, API key] "
                  f"(profile {profile or '-'} unused)", "",
            {"provider": "override", "api_mode": "chat_completions",
             "base_url": override["upstream"]})


def _describe_fallback(legacy: dict | None, seat: str, reason: str,
                       fix: str) -> tuple[str, str, str, dict | None]:
    """``describe_seat_wire`` for a seat whose profile cannot resolve (``reason``): the legacy
    runtime model when there is one the turn can use, else ``fail``."""
    if legacy is None:
        return ("fail", f"{reason}; the {seat} turn will be held", fix, None)
    try:
        check_override(legacy, LEGACY_WHERE)
    except SeatModelError as exc:
        return ("fail", f"{reason}; the LEGACY fallback cannot be used either ({exc}); the {seat} "
                        "turn will be held",
                f"{fix}; or correct the top-level model/upstream in {config.host_path('runtime')}",
                None)
    return ("warn", f"{reason}; falls back to the LEGACY runtime model {legacy['model']} "
                    "(every such seat shares it)", fix,
            {"provider": "legacy", "api_mode": "chat_completions",
             "base_url": legacy["upstream"]})


def _profile_wire(answer: dict, requested: str, model: str, configured: str, entry: dict | None,
                  hermes: dict | None, not_asked: str) -> dict:
    """The wire a readable profile's seat is expected to use, from the describe step's ``answer``."""
    base = str(answer.get("base_url") or "")
    mode = expected_wire(requested, configured)[0]
    wire = {"provider": requested, "api_mode": mode, "base_url": base,
            "model": model, "configured": configured, "entry": entry, "hermes": hermes,
            "entry_hint": bool(answer.get("entry_hint")), "not_asked": not_asked,
            "lacks": [str(name) for name in answer.get("messages_lacks") or []],
            "facts": {"nous_anthropic_wire": str(answer.get("nous_anthropic_wire") or "")}}
    explain: dict = {}
    _, possible = extras_for(requested, mode, base, model=model, configured=configured,
                             facts=wire["facts"], entry=entry, hermes=hermes,
                             entry_hint=wire["entry_hint"], explain=explain)
    # Why the turn may be on the Messages wire though this one is expected, or "" (#3990).
    wire["may_speak"] = explain["anthropic"] if "anthropic" in possible else ""
    # The wire Hermes will use, when decided — not the profile's own spelling.
    wire["api_mode"] = explain.get("wire") or mode
    return wire


def _endpoint_problem(profile: str, wire: dict) -> str:
    """Why the turn would refuse the endpoint this profile sets (``upstream_for``, the turn's own
    rule), or "". Judged when Hermes said the turn uses that URL, or could not say
    (``endpoint_unknown``, which the caller weighs), and never for one holding a ``${VAR}``, whose
    value is not read here."""
    url = str((wire["entry"] or {}).get("url") or (wire["hermes"] or {}).get("endpoint") or "")
    if not url or "${" in url:
        return ""
    try:
        upstream_for(url, f"profile {profile}", wire["api_mode"])
    except SeatModelError as exc:
        return str(exc)
    return ""


_OAUTH_ONLY_MESSAGES_NAMES = ("._OAUTH_ONLY_BETAS", "._get_claude_code_version")
_NON_OAUTH_ONLY_MESSAGES_NAMES = ("._auth_style",)


def _may_be_claude_oauth(provider: str, url: str) -> bool:
    """Whether a Messages-wire seat could take Hermes's Claude subscription branch."""
    if (provider or "").strip().lower() in ANTHROPIC_ALIASES:
        return True
    return (urlsplit((url or "").strip().lower()).hostname or "") == "api.anthropic.com"


def _messages_drift(wire: dict, url: str) -> str:
    """The Hermes names a turn on the Messages wire would miss, or "", for a seat that is on that
    wire or may be. Subscription-only names matter only when the seat can take the Claude OAuth
    branch, and ``_attribution_headers`` only for Kimi (by provider or ``url``)."""
    if wire["api_mode"] != "anthropic_messages" and not wire["may_speak"]:
        return ""
    kimi = provider_family(wire["provider"]) == "kimi-coding" or "kimi" in url.lower()
    oauth = _may_be_claude_oauth(wire["provider"], url)
    return ", ".join(
        name for name in wire["lacks"]
        if ("._attribution_headers" not in name or kimi)
        and (oauth or not any(part in name for part in _OAUTH_ONLY_MESSAGES_NAMES))
    )


def _describe_profile(answer: dict, wire: dict, profile: str, seat: str,
                      legacy: dict | None) -> tuple[str, str, str, dict | None]:
    """``describe_seat_wire`` for a seat whose profile names a provider and model the proxy can
    carry: its endpoint, its reasoning effort, and whether Hermes itself was asked."""
    config_file = config.profile_dir(profile) / "config.yaml"
    hermes, entry, not_asked = wire["hermes"] or {}, wire["entry"], wire["not_asked"]
    requested, mode = wire["provider"], wire["api_mode"]
    refused = _endpoint_problem(profile, wire)
    fix_url = f"correct the provider's base_url in {config_file}"
    # Hermes lacks a name doctor needs to tell whether the turn uses model.base_url.
    undecided = "" if entry else _redact(str(hermes.get("endpoint_unknown") or ""))
    if refused and not undecided:
        return _describe_fallback(legacy, seat, refused, fix_url)
    label = "API key" if entry else expected_wire(requested, wire["configured"])[1]
    shown = (entry or {}).get("url") or wire["base_url"]
    lacks = _messages_drift(wire, shown)
    if lacks and mode == "anthropic_messages":
        branch_only = _OAUTH_ONLY_MESSAGES_NAMES + _NON_OAUTH_ONLY_MESSAGES_NAMES
        if _may_be_claude_oauth(requested, shown) and all(
            any(suffix in name for suffix in branch_only)
            for name in (part.strip() for part in lacks.split(","))
        ):
            reason = (f"profile {profile}: {requested} speaks the Anthropic Messages API, and this "
                      f"Hermes lacks {lacks}, which a turn on it may need (depending on whether "
                      "its credential is a Claude subscription token or an API key)")
            if not legacy:
                return ("fail", f"{reason}; the {seat} turn may be held", DRIFT_FIX, None)
        else:
            reason = (f"profile {profile}: {requested} speaks the Anthropic Messages API, and this "
                      f"Hermes lacks {lacks}, which a turn on it needs")
        return _describe_fallback(legacy, seat, reason, DRIFT_FIX)
    detail = (f"profile {profile}: {requested} / {wire['model']}"
              + (f" via {urlsplit(shown).hostname}" if shown else "")
              + f" [{mode}, {label}]")
    # The turn thinks at the profile's agent.reasoning_effort (the sandbox's config).
    effort = str(answer.get("effort") or "")
    if effort and effort not in REASONING_EFFORTS:
        return ("fail", f"{detail}: agent.reasoning_effort {effort!r} is not one Hermes "
                        f"accepts; the {seat} turn will be held",
                f"set it to one of {', '.join(REASONING_EFFORTS)} in {config_file}", wire)
    detail += f" · reasoning {effort or 'Hermes default (unset)'}"
    if lacks:
        reason = f"this Hermes lacks {lacks} ({wire['may_speak']})"
        outcome = _describe_fallback(legacy, seat, reason, "")[1]
        return ("warn", f"{detail}: if the turn goes over the Anthropic Messages API, {outcome}",
                f"{DRIFT_FIX}; `hermes dk selftest` resolves the seat and settles it", wire)
    if not_asked:
        return ("warn", f"{detail} by doctor's own table, NOT by Hermes: {not_asked}",
                "point source/venv in the runtime file at the Hermes install the turn runs "
                "(then re-run doctor)", wire)
    if refused:
        outcome = _describe_fallback(legacy, seat, refused, "")[1]
        return ("warn", f"{detail}: doctor could not tell whether this Hermes sends the turn to "
                        f"model.base_url ({undecided}). If it does: {outcome}",
                f"{fix_url}, or run `hermes dk selftest`, which resolves the seat", wire)
    return ("ok", detail + " (the configured model, not necessarily the one a turn "
                           "resolves; credential and resolved model checked by selftest)",
            "", wire)


def _api_modes(answer: dict, hermes: dict | None, entry: dict | None) -> tuple[str, str]:
    """The profile's ``model.api_mode`` as typed, every alias read by Hermes when it can be asked,
    and as far as it decides the wire: not for a named custom provider, whose entry does, nor under
    an alias Hermes does not go by it for (``honoured``). The turn refuses the typed one either way
    (review of #4008)."""
    typed = (hermes.get("configured", "") if hermes is not None
             else _canonical_mode(str(answer.get("api_mode") or "")))
    return typed, "" if entry else (hermes or {}).get("honoured", typed)


def describe_seat_wire(loop: dict, seat: str,
                       settings: dict | None) -> tuple[str, str, str, dict | None]:
    """``describe_seat`` plus the wire the seat is expected to use — ``{"provider", "api_mode",
    "base_url"}`` when it is decided (a profile's provider, a runtime override, or the legacy
    fallback), else ``None``: a seat whose provider could not be read has no wire to reason
    about."""
    profile = config.seat_profile(loop, seat)
    override = seat_override(settings or {}, seat)
    if override is not None:
        return _describe_override(override, seat, profile)
    legacy = legacy_override(settings or {})
    problem = profile_problem(profile, seat)
    reason, fix = problem, ""
    if not problem:
        try:
            answer = run_resolver(profile, "describe", settings)
        except SeatModelError as exc:
            return ("warn", f"profile {profile}: {exc}", "run `hermes dk selftest`", None)
        requested = str(answer.get("requested") or "auto")
        model = str(answer.get("model") or "").strip()
        hermes = answer.get("hermes") if isinstance(answer.get("hermes"), dict) else None
        # Hermes could not be asked: say so. "missing" means the turn itself cannot run (it
        # resolves through the same import); "drift" means this Hermes lacks what doctor asks, so
        # the verdicts below rest on doctor's own table and are at most warnings.
        unavailable = str((hermes or {}).get("unavailable") or "")
        not_asked = _redact(str((hermes or {}).get("detail") or "")) if unavailable else ""
        if unavailable or hermes is None:
            not_asked = not_asked or "the describe step did not report Hermes's answers"
            hermes = None
        entry = (hermes or {}).get("entry") if isinstance((hermes or {}).get("entry"), dict) else None
        typed, configured = _api_modes(answer, hermes, entry)
        entry_mode = _canonical_mode(str((entry or {}).get("api_mode") or ""))
        if entry and entry.get("model"):
            model = str(entry["model"])
        if answer.get("error"):
            reason = f"profile {profile}: {_redact(answer['error'])}"
            if str(answer.get("kind") or "") == "interpreter":
                fix = ("name a venv with Hermes's own dependencies in "
                       f"{config.host_path('runtime')} — the interpreter the host "
                       "picked cannot read YAML at all (docs/configuration.md)")
                if legacy is None:
                    return ("fail", f"{reason}; the {seat} turn will be held", fix, None)
        elif requested in ("", "auto"):
            reason = f"profile {profile} names no model.provider"
        elif unavailable == "missing":
            reason = (f"profile {profile}: {not_asked} — the turn resolves its model through that "
                      "same import")
            fix_missing = ("point source/venv in "
                           f"{config.host_path('runtime')} at the Hermes install")
            if legacy is None:
                return ("fail", f"{reason}; the {seat} turn will be held", fix_missing, None)
        elif hermes is not None and hermes.get("error"):
            reason = f"profile {profile}: {_redact(str(hermes['error']))}"
        elif hermes is not None and hermes.get("url_error") and not entry:
            reason = (f"profile {profile}: Hermes cannot read model.base_url "
                      f"({_redact(str(hermes['url_error']))})")
        elif requested in UNSUPPORTED_PROVIDERS:
            reason = (f"profile {profile} uses {requested}, which the inference proxy cannot "
                      "speak (token exchange, cloud signing or several models)")
        elif answer.get("openai_runtime") == "codex_app_server":
            reason = (f"profile {profile} runs the codex_app_server runtime, which the inference "
                      "proxy cannot carry")
        elif entry_mode in REFUSED_API_MODES:
            reason = (f"profile {profile}'s {entry.get('where')} sets api_mode {entry_mode}, "
                      "which the proxy cannot speak")
        elif typed in REFUSED_API_MODES:
            reason = f"profile {profile} sets api_mode {typed}, which the proxy cannot speak"
        elif not model:
            reason = f"profile {profile} has no model.default"
        else:
            wire = _profile_wire(answer, requested, model, configured, entry, hermes, not_asked)
            return _describe_profile(answer, wire, profile, seat, legacy)
    fix = fix or (f"set a supported provider in profile {profile or '<name>'} (see "
                  f"`docs/configuration.md`), or add seats.{seat} to the runtime file")
    return _describe_fallback(legacy, seat, reason, fix)
