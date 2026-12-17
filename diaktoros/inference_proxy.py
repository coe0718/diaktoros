"""Per-run model capability: host-held credential, one Unix socket, fixed upstream per wire format.

The caller (the sandbox) supplies only request bodies. The upstream URL, the wire format
(``api_mode``), the credential and every authenticating header are constructor arguments on the
trusted side, never fields in the RPC request. This is a transport primitive, not a production
supervisor or billing policy.

Wire contracts (``CONTRACTS``), one per Hermes ``api_mode``:

=====================  ===========================  ====================  ====================
api_mode               sandbox-side local path      host upstream suffix  output-token field
=====================  ===========================  ====================  ====================
``chat_completions``   ``/v1/chat/completions``     ``/chat/completions`` ``max_tokens`` /
                                                                          ``max_completion_tokens``
``codex_responses``    ``/v1/responses``            ``/responses``        ``max_output_tokens``
``anthropic_messages`` ``/anthropic/v1/messages``   ``/v1/messages``      ``max_tokens``
=====================  ===========================  ====================  ====================

For every mode: the upstream is one fixed HTTP(S) URL with no userinfo, query or fragment whose
path ends in the mode's suffix; the sandbox may only POST the mode's fixed local path; the body's
``model`` is forced to the seat's model; the output-token cap is enforced in the mode's own field;
every call spends quota; and a streamed (``text/event-stream``) answer is relayed as it arrives.
Request headers from the sandbox are dropped, except a short per-mode allowlist of non-credential
headers (today only Codex's ``session_id`` and ``x-client-request-id``). ``Authorization``,
``x-api-key``, ``anthropic-beta``/``-version``, account and user-agent headers are always the host's
and can never be supplied by the sandbox. Any other ``api_mode`` (``bedrock_converse``, the
``codex_app_server`` runtime, …) is refused at construction.

Credentials: the capability takes a *credential provider* (``StaticCredential`` for an API key,
``RefreshingCredential`` for an OAuth access token the host re-resolves near expiry or once after
an upstream 401). Only the access token and host-chosen headers ever reach this module; refresh
tokens stay in the host's Hermes auth store (see ``seat_model``).

One thing it adds instead of forwarding: when the capability is created with the seat's step cap
(``nudge_steps``), every model request from five steps before that cap carries one extra
host-written message telling the agent to submit what it has verified now (#554). The host
appends it to each of those requests itself, since the agent's own history never contains it
(#1789), so a turn that finishes early never sees it.

And one more for the ChatGPT Codex backend: the session affinity Hermes's own Codex client sends.
Behind this proxy Hermes cannot see it is talking to that backend, so it sends no ``session_id``
or ``x-client-request-id`` header, and the backend's prompt cache served only about 45% of the input
of requests that only appended to the one before (#1790). The capability gives each
turn one session id and sends it, with the body's ``prompt_cache_key`` (set to that id when the
body has none), on every request of the turn. A header the sandbox sent itself is kept.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import http.client
import http.server
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

# One model request as the agent sends it: the whole conversation so far, as JSON. 1 MB stopped
# reviews of large files mid-turn (live, #281/#312: refused as "malformed", with no reason
# recorded) and is a fraction of what a 1M-token context needs. Host memory, not policy, is what
# this bounds. The in-sandbox bridge allows twice this, so an oversized request still reaches the
# host, which refuses it *with its reason recorded* (``last_error``).
MAX_REQUEST = 8_000_000
BRIDGE_MAX_REQUEST = 2 * MAX_REQUEST
MAX_RESPONSE = 4_000_000
# One reply's output ceiling on Chat Completions; the other modes' caps are set below. A request
# for more is *clamped* to the cap in every mode, never refused: the cap bounds output either
# way, and a refusal killed the turn (live: Hermes raised max_tokens on a long review and got
# "proxy refused: invalid output token limit"). A malformed limit is still refused.
MAX_OUTPUT_TOKENS = 16384
# The most model calls one turn's capability may grant: the largest step setting a seat may take
# (config.MAX_STEPS_RANGE, through config.model_calls), never more (#271). Each call stays bounded
# by MAX_REQUEST, MAX_OUTPUT_TOKENS and the turn's wall-clock budget.
MAX_CALLS = 250
MAX_CONNECTIONS = 8
CLIENT_TIMEOUT = 3
UPSTREAM_TIMEOUT = 120
# Each resolved upstream address gets this long to connect (#1993); UPSTREAM_TIMEOUT is for reads.
CONNECT_TIMEOUT = 10
BRIDGE_TIMEOUT = UPSTREAM_TIMEOUT + 15
BRIDGE_PORT = 18761
REFRESH_SKEW = 60
PATH = '/v1/chat/completions'          # the chat-completions local path (historical name)
UPSTREAM_SUFFIX = '/chat/completions'  # the chat-completions upstream suffix (historical name)

_TOKEN = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}$")
# ``\Z``, not ``$``: ``$`` also matches before a final newline, and a kept value goes into an
# outbound header, where a newline is a ValueError that drops the agent's connection (#2280).
_SAFE_VALUE = re.compile(r'^[A-Za-z0-9._:/=+-]{1,128}\Z')
# Never taken from the sandbox, and never accepted as a host "extra" header either: the proxy
# sets authentication itself, and the transport owns framing.
_RESERVED = frozenset({'authorization', 'x-api-key', 'proxy-authorization', 'cookie', 'host',
                       'content-length', 'transfer-encoding', 'connection', 'content-type',
                       'accept', 'te', 'upgrade', 'keep-alive', 'trailer'})


@dataclass(frozen=True)
class Contract:
    mode: str
    local_path: str
    upstream_suffix: str
    token_fields: tuple
    cap: int
    default_field: str | None     # set to the cap when the body names no output limit
    clamp: bool                   # lower an over-cap request instead of refusing it
    forward: frozenset = frozenset()   # sandbox headers allowed through (non-credential)
    fixed: tuple = ()             # host-fixed headers every request of this mode carries


CONTRACTS = {
    'chat_completions': Contract(
        'chat_completions', '/v1/chat/completions', '/chat/completions',
        ('max_tokens', 'max_completion_tokens'), MAX_OUTPUT_TOKENS, 'max_tokens', True),
    # Hermes sends no output cap on Responses unless configured; reasoning tokens count against
    # it, so this mode's cap is larger. Session-affinity headers are the only sandbox headers.
    'codex_responses': Contract(
        'codex_responses', '/v1/responses', '/responses', ('max_output_tokens',), 16384,
        'max_output_tokens', True, frozenset({'session_id', 'x-client-request-id'})),
    # Hermes always sends the model's native output ceiling (e.g. 64000) as max_tokens, so this
    # mode clamps to its cap (and keeps an extended-thinking budget below it) instead of refusing.
    'anthropic_messages': Contract(
        'anthropic_messages', '/anthropic/v1/messages', '/v1/messages', ('max_tokens',), 16384,
        'max_tokens', True, fixed=(('anthropic-version', '2023-06-01'),)),
}
SUPPORTED_MODES = frozenset(CONTRACTS)
LOCAL_PATHS = frozenset(c.local_path for c in CONTRACTS.values())
FORWARDABLE = frozenset().union(*(c.forward for c in CONTRACTS.values()))


def contract_for(mode: str) -> Contract:
    try:
        return CONTRACTS[mode]
    except (KeyError, TypeError):
        raise ValueError(f'unsupported api_mode {mode!r}') from None


def is_codex_backend(upstream: str) -> bool:
    """The ChatGPT Codex backend (subscription Responses), which rejects output-cap fields."""
    url = urlsplit(upstream)
    return (url.scheme == 'https' and url.hostname == 'chatgpt.com' and
            url.path.startswith('/backend-api/codex/'))


def is_deepseek(upstream: str) -> bool:
    """DeepSeek's own API, which implements only ``json_object`` structured output and answers a
    ``json_schema`` ``response_format`` with HTTP 400 "This response_format type is unavailable
    now" (#1789)."""
    url = urlsplit(upstream)
    return url.scheme == 'https' and url.hostname == 'api.deepseek.com'


# -- credentials ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Credential:
    """One upstream credential: the token, how it authenticates, host-chosen extra headers."""
    token: str = field(repr=False)
    scheme: str = 'bearer'                # 'bearer' | 'x-api-key'
    headers: tuple = ()                   # ((name, value), ...) — non-credential, host-chosen
    expires_at: float | None = None       # epoch seconds, when the provider says

    def __post_init__(self):
        if (not isinstance(self.token, str) or not self.token or '\r' in self.token or
                '\n' in self.token or self.scheme not in ('bearer', 'x-api-key')):
            raise ValueError('invalid credential')
        for name, value in self.headers:
            if (not isinstance(name, str) or not _TOKEN.match(name) or
                    name.lower() in _RESERVED or not isinstance(value, str) or
                    len(value) > 512 or any(ord(c) < 32 or ord(c) == 127 for c in value)):
                raise ValueError('invalid host header')

    def auth_header(self) -> tuple[str, str]:
        return (('Authorization', 'Bearer ' + self.token) if self.scheme == 'bearer'
                else ('x-api-key', self.token))


class StaticCredential:
    """An API key: never refreshed. A 401 is final."""
    refreshable = False

    def __init__(self, credential: Credential):
        self._credential = credential

    def current(self) -> Credential:
        return self._credential

    def refresh(self, stale: str) -> Credential | None:
        return None

    def close(self) -> None:
        self._credential = None


class RefreshingCredential:
    """An OAuth access token the host re-resolves; the sandbox never sees any of it.

    ``refresh(stale_token)`` is the host callback (``seat_model`` re-runs Hermes's resolver for
    the seat's profile, serialized per profile); it returns a new ``Credential`` or raises.
    Near expiry (``expires_at - skew``) the next request refreshes first; an upstream 401 forces
    one refresh and one retry. Concurrent requests of this capability share one refresh.
    """
    refreshable = True

    def __init__(self, initial: Credential, refresh, *, skew: int = REFRESH_SKEW, clock=time.time):
        self._credential = initial
        self._refresh = refresh
        self._skew = skew
        self._clock = clock
        self._lock = threading.Lock()
        self._quiet_until = 0.0
        self.refreshes = 0

    def _renew(self, stale: str) -> Credential | None:
        """Under ``self._lock``: ask the host for a token that is not ``stale``."""
        if self._credential is None:
            return None
        if self._credential.token != stale:        # someone else already renewed it
            return self._credential
        self.refreshes += 1
        try:
            fresh = self._refresh(stale)
        except Exception:
            fresh = None
        if not isinstance(fresh, Credential) or fresh.token == stale:
            # Nothing newer yet: keep the token, and do not hammer the resolver.
            self._quiet_until = self._clock() + 30
            return None
        self._credential = fresh
        return fresh

    def current(self) -> Credential:
        with self._lock:
            credential = self._credential
            if credential is None:
                raise ProxyError('credential closed')
            expires = credential.expires_at
            now = self._clock()
            if expires is not None and now >= expires - self._skew and now >= self._quiet_until:
                credential = self._renew(credential.token) or credential
            return credential

    def refresh(self, stale: str) -> Credential | None:
        with self._lock:
            return self._renew(stale)

    def close(self) -> None:
        with self._lock:
            self._credential = None


# -- request policy ---------------------------------------------------------------------------

class ProxyError(Exception):
    pass


def _cap_field(payload: dict, name: str, contract: Contract) -> None:
    value = payload[name]
    if type(value) is not int or value < 1:
        raise ProxyError('invalid output token limit')
    if value > contract.cap:
        if not contract.clamp:
            raise ProxyError('invalid output token limit')
        payload[name] = contract.cap


ACTIVITY_LIMIT = 1200
REPLY_COPY = 64 * 1024


# The input an Anthropic reply reports beside ``input_tokens`` (which excludes them). OpenAI-style
# ``prompt_tokens`` already includes its cached part, so nothing is added there.
ANTHROPIC_CACHE_FIELDS = ('cache_read_input_tokens', 'cache_creation_input_tokens')


def _count(value) -> int | None:
    """A token count, or None for a missing or malformed one (a bool is not a count)."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage_in(event) -> tuple[int, int, float | None]:
    """(tokens in, tokens out, cost) one reply object reports, wherever its mode puts it: a
    top-level ``usage`` (chat, Responses buffered), ``message.usage`` (Anthropic stream start),
    ``response.usage`` (Responses stream end). Missing or malformed token fields count as 0; cost
    is None when none is reported, and a reported 0 stays 0.0 (known, free)."""
    best = [0, 0, None]
    if not isinstance(event, dict):
        return 0, 0, None
    for holder in (event, event.get('message'), event.get('response')):
        usage = holder.get('usage') if isinstance(holder, dict) else None
        if not isinstance(usage, dict):
            continue
        for slot, names in ((0, ('prompt_tokens', 'input_tokens')),
                            (1, ('completion_tokens', 'output_tokens'))):
            for name in names:
                value = _count(usage.get(name))
                if name == 'input_tokens' and value is not None:
                    # Anthropic's input_tokens leaves out the prompt cache (#1336): the reads and
                    # writes come separately, and on an agent turn they are nearly all of it.
                    value += sum(_count(usage.get(extra)) or 0 for extra in ANTHROPIC_CACHE_FIELDS)
                if value is not None and value > best[slot]:
                    best[slot] = value
        cost = usage.get('cost')
        if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0 \
                and (best[2] is None or cost > best[2]):
            best[2] = float(cost)
    return best[0], best[1], best[2]


def _cache_read(event) -> int | None:
    """The input tokens one reply object says the provider's prompt cache served (#1649), or
    None when it reports no such field: unknown, never 0. A reported 0 stays 0 (a cache miss).
    Anthropic puts it at ``usage.cache_read_input_tokens``, chat completions at
    ``usage.prompt_tokens_details.cached_tokens``, the Responses API at
    ``usage.input_tokens_details.cached_tokens``, and DeepSeek at
    ``usage.prompt_cache_hit_tokens`` (part of its ``prompt_tokens``, so only read here)."""
    found = None
    if not isinstance(event, dict):
        return None
    for holder in (event, event.get('message'), event.get('response')):
        usage = holder.get('usage') if isinstance(holder, dict) else None
        if not isinstance(usage, dict):
            continue
        details = [usage.get(name) for name in ('prompt_tokens_details', 'input_tokens_details')]
        for source in [usage] + [d for d in details if isinstance(d, dict)]:
            for name in ('cache_read_input_tokens', 'cached_tokens', 'prompt_cache_hit_tokens'):
                value = _count(source.get(name))
                if value is not None and (found is None or value > found):
                    found = value
    return found


class UsageMeter:
    """What one upstream reply cost in tokens (#480), read from the bytes as they are relayed.

    Streams split usage over events (Anthropic: input at the start, output at the end), so each
    field keeps its largest value across the reply. Cost is only what the provider reports; a
    reply that reports none adds 0 and ``cost_known`` stays False. Never raises."""

    def __init__(self, entry: dict | None = None):
        self.entry = entry    # the request's ``request_trace`` entry (#1790), filled at the end
        self.tokens_in = self.tokens_out = 0
        self.cache_read: int | None = None    # served by the provider's prompt cache; None: not reported
        self.cost = 0.0
        self.cost_known = False
        self._tail = b''
        self._whole = bytearray()
        self._stream = False

    def feed(self, chunk: bytes, stream: bool) -> None:
        try:
            self._stream = stream
            if not stream:
                if len(self._whole) < MAX_RESPONSE:
                    self._whole.extend(chunk)
                return
            lines = (self._tail + chunk).split(b'\n')
            self._tail = lines.pop()[-MAX_REQUEST:]
            for line in lines:
                self._line(line)
        except Exception:  # noqa: S110  metering reads the provider's stream and must never break it
            pass

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if line.startswith(b'data:') and b'usage' in line:
            try:
                self._add(json.loads(line[5:]))
            except ValueError:
                pass

    def _add(self, event) -> None:
        t_in, t_out, cost = _usage_in(event)
        self.tokens_in = max(self.tokens_in, t_in)
        self.tokens_out = max(self.tokens_out, t_out)
        cached = _cache_read(event)
        if cached is not None:
            self.cache_read = max(self.cache_read or 0, cached)
        if cost is not None:
            self.cost, self.cost_known = max(self.cost, cost), True

    def finish(self) -> None:
        try:
            if self._stream:
                self._line(self._tail)
                self._tail = b''
            elif self._whole:
                self._add(json.loads(bytes(self._whole)))
        except Exception:  # noqa: S110  metering reads the provider's stream and must never break it
            pass


_SECRETISH = re.compile(r'(?i)\b(?:sk|pk|rk|key|token|bearer)[-_a-z0-9]*[\s:=]*[A-Za-z0-9_\-\.]{16,}'
                        r'|[A-Za-z0-9_\-]{40,}')


def provider_error(status: int, raw: bytes) -> str:
    """A failed upstream call, as an operator needs it: the status and the provider's message
    (the JSON ``error.message`` when there is one), bounded and with anything key-shaped
    redacted. Never raises."""
    try:
        text = raw.decode('utf-8', 'replace')
        try:
            payload = json.loads(text)
            error = payload.get('error') if isinstance(payload, dict) else None
            if isinstance(error, dict):
                text = str(error.get('message') or error.get('type') or text)
            elif isinstance(error, str):
                text = error
        except ValueError:
            pass
        return f'HTTP {status}: ' + _SECRETISH.sub('[REDACTED]', _text(text, 400))
    except Exception:
        return f'HTTP {status}'


def reply_activity(raw: bytes, stream: bool) -> str:
    """The tool call(s) a model reply asked for — the step the agent is now running — from a
    bounded copy of the reply (buffered JSON or chat-completions SSE). Never raises."""
    try:
        calls: dict[int, dict] = {}
        if stream:
            for line in raw.decode(errors="replace").splitlines():
                if not line.startswith("data:") or line.strip() == "data: [DONE]":
                    continue
                try:
                    event = json.loads(line[5:])
                except ValueError:
                    continue
                for choice in event.get("choices") or []:
                    for delta in ((choice.get("delta") or {}).get("tool_calls") or []):
                        slot = calls.setdefault(int(delta.get("index") or 0),
                                                {"name": "", "arguments": ""})
                        function = delta.get("function") or {}
                        slot["name"] += function.get("name") or ""
                        slot["arguments"] += function.get("arguments") or ""
        else:
            message = ((json.loads(raw).get("choices") or [{}])[0].get("message") or {})
            for index, call in enumerate(message.get("tool_calls") or []):
                function = (call or {}).get("function") or {}
                calls[index] = {"name": function.get("name") or "",
                                "arguments": function.get("arguments") or ""}
        return "; ".join(f"call {slot['name'] or '?'}: {_text(slot['arguments'], 300)}"
                         for _, slot in sorted(calls.items())[:3])
    except Exception:
        return ""


def _text(value: object, limit: int) -> str:
    """Model text or JSON, flattened to one bounded string (a part list becomes its text)."""
    if isinstance(value, list):
        value = " ".join(str(part.get("text") or part.get("content") or "")
                         if isinstance(part, dict) else str(part) for part in value)
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def last_activity(body: bytes) -> str:
    """The agent's latest step, from one validated request: its last tool call(s) and the
    result it is about to read. Bounded; never raises (it is diagnostics, not policy).

    Chat-completions shape (assistant ``tool_calls`` and ``tool`` messages); other wire shapes
    fall back to the last message's text. The sandbox's own words: an operator diagnostic, not
    a fact the loop acts on.
    """
    try:
        payload = json.loads(body)
        messages = payload.get("messages") or payload.get("input") or []
        if not isinstance(messages, list) or not messages:
            return ""
        lines = []
        for message in reversed(messages):
            if not isinstance(message, dict):
                continue
            if message.get("role") == "assistant" and message.get("tool_calls"):
                for call in message["tool_calls"][:3]:
                    function = (call or {}).get("function") or {}
                    lines.append(f"call {function.get('name') or '?'}: "
                                 f"{_text(function.get('arguments') or '', 300)}")
                break
        last = messages[-1] if isinstance(messages[-1], dict) else {}
        if last.get("role") == "tool":
            lines.append(f"result: {_text(last.get('content') or '', 500)}")
        elif not lines:
            lines.append(f"{last.get('role') or 'message'}: {_text(last.get('content') or '', 500)}")
        return _text("\n".join(lines), ACTIVITY_LIMIT) if lines else ""
    except Exception:
        return ""


def bounded_request(body: bytes, model: str, contract: Contract,
                    codex_backend: bool = False, deepseek: bool = False) -> bytes:
    """Validate one sandbox body for ``contract``; force the model and the output cap."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ProxyError('invalid JSON request') from exc
    if not isinstance(payload, dict):
        raise ProxyError('request must be a JSON object')
    present = [name for name in contract.token_fields if name in payload]
    if len(present) > 1:
        raise ProxyError('ambiguous output token limits')
    for name in present:
        _cap_field(payload, name, contract)
    if contract.mode == 'chat_completions':
        for name in ('n', 'best_of'):
            if name in payload and (type(payload[name]) is not int or payload[name] != 1):
                raise ProxyError('multiple completions are not permitted')
    elif contract.mode == 'codex_responses':
        if payload.get('background') not in (None, False):
            raise ProxyError('background responses are not permitted')
    elif contract.mode == 'anthropic_messages':
        thinking = payload.get('thinking')
        if isinstance(thinking, dict) and thinking.get('type') == 'enabled':
            budget = thinking.get('budget_tokens')
            limit = payload.get('max_tokens', contract.cap)
            if type(budget) is not int or budget < 1:
                raise ProxyError('invalid thinking budget')
            if budget >= limit:
                if limit <= 1024:
                    raise ProxyError('thinking budget does not fit the output cap')
                thinking['budget_tokens'] = limit - 1
    payload['model'] = model
    if not present and contract.default_field:
        payload[contract.default_field] = contract.cap
    if codex_backend:
        # The ChatGPT Codex backend answers 400 to an output cap (and to these fields), exactly
        # as Hermes's own codex client omits them; its cap is validated above, then dropped.
        for name in ('max_output_tokens', 'temperature', 'top_p', 'prompt_cache_retention'):
            payload.pop(name, None)
        payload['store'] = False
    fmt = payload.get('response_format')
    if deepseek and isinstance(fmt, dict) and fmt.get('type') == 'json_schema':
        # Hermes drops this for DeepSeek itself (its provider profile's unsupported_response_formats)
        # when it can see the provider; behind this proxy it can't, and the 400 ends the turn (#1789).
        del payload['response_format']
    return json.dumps(payload).encode('utf-8')


# -- the submit-now nudge (#554) ---------------------------------------------------------------

# A turn that spends its step cap without publishing loses everything it did and is retried from
# scratch (#536). The proxy sees every model request of the turn, so the host can spend the turn's
# last stretch telling the agent to submit what it has. This is host policy text, appended to each
# request from the one named below to the cap. The agent's own history never carries it, so a
# message on that one request alone was gone by the next: four shadow turns read it, made another
# tool call and ran out of steps unsubmitted (#1789). A turn that finishes early never sees it.
NUDGE_LEAD = 5
NUDGE = ("You are near the end of this turn's steps. Submit now through the broker with what you "
         "have verified, and put the rest under `Not verified:`.")
# A fixer's (#2789): a partial push spends a verdict on unfinished work, and a fixer that ran out
# of steps lost its drafted answers with its sandbox (#2773), so it is told to keep them instead.
FIXER_NUDGE = ("You are near the end of this turn's steps. If fixes are done and tested, push them "
               "now and request the review, answering each finding you did not finish as not "
               "fixed. If nothing is ready, do not push unfinished work: leave your draft answers "
               "and plan with the broker's `note` operation (see your instructions), which keeps "
               "them for the next fix turn at this head.")


def nudge_text(role: str) -> str:
    """The submit-now nudge a turn of ``role`` gets (#554): the fixer's own (#2789), else NUDGE."""
    return FIXER_NUDGE if role == 'fixer' else NUDGE


def nudge_request_at(steps: int) -> int:
    """The (1-based) model request of a ``steps``-step turn from which every request carries
    the nudge (#554, #1789).

    Five steps before the cap, so five more steps still run after it — and the smallest seat
    setting (8 steps, ``config.MAX_STEPS_RANGE``) is nudged on its third request, three steps
    after the turn began rather than at its first. The count is of model requests, which is what
    the proxy sees: a step that retried or compressed its request spends quota without spending
    a step, so the nudge can land a step early — never after the cap.
    """
    return max(1, steps - NUDGE_LEAD)


def nudge_body(body: bytes, contract: Contract, text: str = NUDGE) -> bytes | None:
    """``body`` with the nudge ``text`` appended as one trailing message, or None when the request
    has no conversation this module can append to (it is then forwarded unchanged)."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if contract.mode == 'codex_responses':
        items = payload.get('input')
        if isinstance(items, list):
            items.append({'type': 'message', 'role': 'user',
                          'content': [{'type': 'input_text', 'text': text}]})
        elif isinstance(items, str):
            payload['input'] = items + '\n\n' + text
        else:
            return None
    else:
        messages = payload.get('messages')
        if not isinstance(messages, list):
            return None
        last = messages[-1] if messages else None
        if (contract.mode == 'anthropic_messages' and isinstance(last, dict)
                and last.get('role') == 'user'):
            # Messages carries tool results in a user turn: the nudge joins that turn after them
            # instead of opening a second user message.
            content = last.get('content')
            if isinstance(content, str):
                last['content'] = content + '\n\n' + text
            elif isinstance(content, list):
                content.append({'type': 'text', 'text': text})
            else:
                return None
        else:
            messages.append({'role': 'user', 'content': text})
    return json.dumps(payload).encode('utf-8')


def thinking_level(body: bytes, contract: Contract) -> str | None:
    """The thinking level a (clamped) request runs at (#513): ``budget:<tokens>``,
    ``effort:<level>``, ``adaptive`` (Messages adaptive thinking at the API's default effort),
    or ``off`` when it asks for none. None when it cannot be told."""
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if contract.mode == 'anthropic_messages':
        thinking = payload.get('thinking')
        if isinstance(thinking, dict) and thinking.get('type') == 'disabled':
            return 'off'
        if isinstance(thinking, dict) and thinking.get('type') == 'enabled':
            budget = thinking.get('budget_tokens')
            if type(budget) is int and budget > 0:
                return f'budget:{budget}'
            return None
        # Adaptive thinking, or a request stating only an effort, carries its level in
        # output_config.effort (#1929).
        # A key that is present but null is not an absent key: an explicit null output_config
        # or effort is unreadable, so unknown, never off or adaptive (review of #2456, F1).
        output_config = payload.get('output_config', {})
        if not isinstance(output_config, dict):
            return None    # an output_config we cannot read: unknown, never off
        if 'effort' in output_config and output_config['effort'] is None:
            return None
        effort = output_config.get('effort')
        if effort is None:
            if thinking is None:
                return 'off'
            if isinstance(thinking, dict) and thinking.get('type') == 'adaptive':
                return 'adaptive'
            return None    # a thinking object we cannot read
        if thinking is not None and not (isinstance(thinking, dict)
                                         and thinking.get('type') == 'adaptive'):
            return None
    elif contract.mode == 'codex_responses':
        reasoning = payload.get('reasoning')
        effort = reasoning.get('effort') if isinstance(reasoning, dict) else None
        if reasoning is None or (isinstance(reasoning, dict) and effort is None):
            return 'off'
    else:
        effort = payload.get('reasoning_effort')
        reasoning = payload.get('reasoning')    # OpenRouter-style object
        if effort is None and reasoning is not None:
            if not isinstance(reasoning, dict):
                return None
            effort = reasoning.get('effort')
            budget = reasoning.get('max_tokens')
            if effort is None and type(budget) is int and budget > 0:
                return f'budget:{budget}'
            if effort is None:
                return None    # a reasoning object we cannot read: unknown, never off
        if effort is None:
            return 'off'
    if isinstance(effort, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,32}', effort):
        return f'effort:{effort}'
    return None


def _bounded_request(body: bytes, model: str) -> bytes:
    """Chat-completions policy (kept for callers of the pre-``api_mode`` API)."""
    return bounded_request(body, model, CONTRACTS['chat_completions'])


def forwarded_headers(headers, contract: Contract) -> dict:
    """The sandbox headers ``contract`` lets through: allowlisted names, plain values only."""
    kept = {}
    for name in contract.forward:
        value = headers.get(name)
        if isinstance(value, str) and _SAFE_VALUE.match(value):
            kept[name] = value
    return kept


# -- upstream ---------------------------------------------------------------------------------

def _connect(address, timeout, source_address=None):
    """``socket.create_connection``, but each resolved address gets at most ``CONNECT_TIMEOUT``
    to connect; the socket then waits ``timeout`` for reads (#1993). Otherwise a host whose
    IPv6 route is dead spends the whole read timeout on each IPv6 address before IPv4 is tried,
    and every request fails while the provider is fine. ``timeout`` None (no read timeout) or
    ``http.client``'s default sentinel mean what they do to ``create_connection`` (#2010)."""
    host, port = address
    if timeout is socket._GLOBAL_DEFAULT_TIMEOUT:
        timeout = socket.getdefaulttimeout()
    error = None
    for family, kind, proto, _name, sockaddr in socket.getaddrinfo(host, port, 0,
                                                                    socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(family, kind, proto)   # inside: a family the kernel lacks falls through
            sock.settimeout(CONNECT_TIMEOUT if timeout is None else min(CONNECT_TIMEOUT, timeout))
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            sock.settimeout(timeout)
            return sock
        except OSError as exc:
            error = exc
            if sock is not None:
                sock.close()
    raise error or OSError(f'no address for {host}')


class _NoRedirectConnection:
    """Open a fresh connection to the one trusted endpoint per request."""

    def __init__(self, upstream: str, suffix: str = UPSTREAM_SUFFIX):
        url = urlsplit(upstream)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username or
                url.password or url.query or url.fragment or
                not url.path.endswith(suffix) or '//' in url.path or
                any(part in ('.', '..') for part in url.path.split('/')) or
                any(ord(char) < 33 or ord(char) == 127 for char in url.path)):
            raise ValueError(f'upstream must be a fixed …{suffix} URL')
        self.url = url

    def post(self, body: bytes, headers: dict):
        """POST once; return ``(status, content_type, chunks)``.

        ``chunks`` yields the body as it arrives (bounded by ``MAX_RESPONSE``) and closes the
        connection when exhausted or closed. Redirects are never followed.
        """
        from .config.host_guards import guard_network
        guard_network(self.url.geturl())
        cls = http.client.HTTPSConnection if self.url.scheme == 'https' else http.client.HTTPConnection
        conn = cls(self.url.hostname or '', self.url.port, timeout=UPSTREAM_TIMEOUT)
        conn._create_connection = _connect
        try:
            conn.request('POST', self.url.path, body=body, headers=headers)
            response = conn.getresponse()
        except BaseException:
            conn.close()
            raise
        # Kept for the caller that has to read a 429's reset time (#219); never a credential:
        # these are the upstream's *response* headers.
        self.last_headers = {k.lower(): v for k, v in response.getheaders()}
        content_type = response.getheader('Content-Type')
        first = b''
        if content_type is None or content_type.startswith('application/json'):
            # The body decides, not the label: an event stream sent unlabelled or labelled JSON
            # (as chatgpt.com's Codex backend was seen to) is still a stream, and buffering it as
            # one JSON body would hand the client something no JSON parser accepts.
            try:
                first = _leading(response)
            except BaseException:
                conn.close()
                raise
            if first.lstrip().startswith(_SSE_STARTS):
                content_type = 'text/event-stream'
            elif content_type is None:
                content_type = 'application/json'

        def chunks():
            total = len(first)
            try:
                if total > MAX_RESPONSE:
                    raise ProxyError('upstream response too large')
                if first:
                    yield first
                while True:
                    data = response.read1(65536)
                    if not data:
                        return
                    total += len(data)
                    if total > MAX_RESPONSE:
                        raise ProxyError('upstream response too large')
                    yield data
            finally:
                conn.close()
        return response.status, content_type, chunks()


# How an event stream's first line starts (a field, or a ``:`` comment). No JSON text starts so.
_SSE_STARTS = (b'event:', b'data:', b'id:', b'retry:', b':')


def _leading(response, limit: int = 4096) -> bytes:
    """The body's first bytes, read until something other than whitespace (or EOF, or ``limit``)
    arrived, so the shape can be judged from them; the caller relays them first."""
    head = b''
    while len(head) < limit and not head.strip():
        data = response.read1(limit - len(head))
        if not data:
            break
        head += data
    return head


def _chunks(data):
    """A buffered body (bytes) or a chunk iterator, as an iterator."""
    return iter([bytes(data)]) if isinstance(data, (bytes, bytearray)) else data


def _close(data) -> None:
    close = getattr(data, 'close', None)
    if close is not None:
        close()


def _is_stream(content_type: str) -> bool:
    return content_type.startswith('text/event-stream')


class InferenceCapability:
    """One run's model capability on a Unix socket.

    ``InferenceCapability(dir, upstream, key, model=…)`` keeps the pre-``api_mode`` call shape (a
    static bearer key, chat-completions). Pass ``credential=`` (a ``StaticCredential`` or
    ``RefreshingCredential``) and ``api_mode=`` for the other contracts.
    """

    def __init__(self, socket_dir: Path, upstream: str, key: str | None = None, *, model: str,
                 quota: int = 8, api_mode: str = 'chat_completions', credential=None,
                 nudge_steps: int | None = None, nudge_text: str = NUDGE):
        contract = contract_for(api_mode)   # unsupported modes: refused before any credential use
        credential = self._checked(key, credential, model, quota, nudge_steps)
        self.contract = contract
        self.process_backend = getattr(credential, 'backend', '') == 'directsdk'
        if self.process_backend:
            from .directsdk_backend import DirectSDKBackend, UPSTREAM
            if upstream != UPSTREAM or api_mode != 'chat_completions':
                raise ValueError('invalid DirectSDK destination or contract')
            self.endpoint = DirectSDKBackend(credential.profile, credential.settings)
        else:
            self.endpoint = _NoRedirectConnection(upstream, contract.upstream_suffix)
        self.codex_backend = contract.mode == 'codex_responses' and is_codex_backend(upstream)
        self.deepseek = contract.mode == 'chat_completions' and is_deepseek(upstream)
        self.credential = credential
        # When the upstream last answered 429, the time its usage window reopens (#219), so the
        # host can hold the seat instead of retrying into a closed window.
        self.rate_limited_until: float | None = None
        # What the agent was last doing, read from its latest request (``last_activity``): a turn
        # killed at its budget leaves no output of its own, and this is how the operator learns
        # whether it hung on a test, a build or the model.
        self.last_activity = ''
        # The provider's own words the last time a call failed (HTTP status and a bounded,
        # redacted body), host-side: the agent sees only a generic error, and an operator needs
        # to know whether it was a context-length limit, a bad parameter or an outage.
        self.last_error = ''
        # The thinking level of the turn's first model request, after the clamp (#513). None
        # until a request is seen (or when its level cannot be told): unknown, never "off".
        self.thinking: str | None = None
        self._thinking_seen = False
        # Tokens in and out of every reply this turn (#480), and the cost the provider reported
        # (cost_known False: it reported none, so cost is unknown, not zero).
        self.tokens_in = self.tokens_out = 0
        # Of those, the input tokens the provider's prompt cache served (#1649); None until a
        # reply reports the field, so a provider that never does reads as unknown, not 0.
        self.cache_read: int | None = None
        # True once a reply with input did not report it: the total is then incomplete, so
        # ``cache_read`` stays None (unknown) rather than count that reply's input as uncached.
        self.cache_gap = False
        self.cost = 0.0
        self.cost_known = False
        # What each request kept of the one before it, and what the cache served (#1790).
        from . import request_trace
        self.trace = request_trace.Trace(contract.mode)
        self.model = model
        self.quota = quota
        # The seat's step cap when this turn gets the submit-now nudge (#554), else None: only
        # the writing seats are nudged. ``nudged`` counts the requests it was on.
        self.nudge_steps = nudge_steps
        self.nudge_text = nudge_text
        self.nudged = 0
        # Replies the provider answered (below 400) that reached the agent, whole or in part,
        # whether or not they reported usage (#2789): what tells a turn the model answered.
        self.answered = 0
        self.used = 0
        self.lock = threading.Lock()
        self.directory = Path(socket_dir)
        self.socket_path = self.directory / 'model.sock'
        self.server = None
        self.thread = None

    @staticmethod
    def _checked(key, credential, model, quota, nudge_steps):
        """The turn's credential provider, once every constructor argument is checked. Moved out
        of ``__init__`` unchanged (#2789)."""
        if credential is None:
            if not isinstance(key, str) or not key or '\r' in key or '\n' in key:
                raise ValueError('invalid key, model or quota')
            credential = StaticCredential(Credential(key))
        elif key is not None or not hasattr(credential, 'current'):
            raise ValueError('pass either a key or a credential provider')
        if (not isinstance(model, str) or not model or type(quota) is not int or
                not 1 <= quota <= MAX_CALLS):
            raise ValueError('invalid key, model or quota')
        if nudge_steps is not None and (type(nudge_steps) is not int or nudge_steps < 1):
            raise ValueError('invalid nudge steps')
        return credential

    @property
    def key(self) -> str:
        """The current token (host-side only; kept for callers and tests of the old API)."""
        try:
            return self.credential.current().token
        except Exception:
            return ''

    @property
    def session(self) -> str:
        """This turn's Codex session id (#1790), '' elsewhere: a hash of the capability's own socket
        directory, which is new for every turn, so it is stable within one and names nothing."""
        if not self.codex_backend:
            return ''
        return hashlib.sha256(os.fsencode(self.directory)).hexdigest()[:32]

    def _headers(self, credential: Credential, sandbox_headers, cache_key: str = '') -> dict:
        headers = forwarded_headers(sandbox_headers, self.contract)
        if self.codex_backend:
            # What Hermes's Codex client sends when it can see the backend (#1790).
            headers.setdefault('session_id', self.session)
            headers.setdefault('x-client-request-id', cache_key or self.session)
        headers.update(self.contract.fixed)
        headers.update(credential.headers)
        headers['Content-Type'] = 'application/json'
        headers['Accept'] = 'text/event-stream, application/json'
        name, value = credential.auth_header()
        headers[name] = value
        return headers

    def forward(self, body: bytes, sandbox_headers):
        """Send one policy-checked body upstream; refresh and retry once on a 401."""
        if self.process_backend:
            return self.endpoint.post(body, {})
        body, key = self.with_cache_key(body)
        credential = self.credential.current()
        status, content_type, data = self.endpoint.post(
            body, self._headers(credential, sandbox_headers, key))
        if status == 401 and getattr(self.credential, 'refreshable', False):
            _close(data)
            fresh = self.credential.refresh(credential.token)
            if fresh is None:
                return 401, 'application/json', iter([b'{"error": "upstream rejected the credential"}'])
            status, content_type, data = self.endpoint.post(
                body, self._headers(fresh, sandbox_headers, key))
        return status, content_type, data

    def with_cache_key(self, body: bytes) -> tuple[bytes, str]:
        """``body`` with a ``prompt_cache_key`` on the Codex backend, and that key: the agent's
        own when it is a plain value, else this turn's session (#1790). Elsewhere unchanged."""
        if not self.codex_backend:
            return body, ''
        payload = json.loads(body)           # policy-checked already: a JSON object
        key = payload.get('prompt_cache_key')
        if isinstance(key, str) and _SAFE_VALUE.match(key):
            return body, key
        payload['prompt_cache_key'] = self.session
        return json.dumps(payload).encode('utf-8'), self.session

    def saw(self, body: bytes) -> None:
        """Note one validated request, as the agent sent it: its last step and the turn's
        thinking level (its first request's)."""
        self.last_activity = last_activity(body)
        with self.lock:
            if not self._thinking_seen:
                self._thinking_seen = True
                self.thinking = thinking_level(body, self.contract)

    def maybe_nudge(self, body: bytes) -> bytes:
        """``body`` with the submit-now nudge appended when this request is at or past the
        turn's nudge request, else unchanged (#554).

        Every request from there to the cap carries it (#1789): the agent's history never does,
        so a nudge on one request alone is gone from the next. A request shape this module
        cannot edit is forwarded unchanged and not counted. A turn that never reaches the request
        named by ``nudge_request_at`` (one that finished early) never gets it.
        """
        with self.lock:
            if self.nudge_steps is None or self.used < nudge_request_at(self.nudge_steps):
                return body
            nudged = nudge_body(body, self.contract, self.nudge_text)
            if nudged is None:
                return body
            self.nudged += 1
            return nudged

    def add_usage(self, meter: 'UsageMeter', status: int = 0, seen: bytes = b'') -> None:
        """Add one reply's tokens (and the cost the provider reported) to this turn's totals (#480),
        and count it ``answered`` when it is the provider's answer (``status`` below 400) and some
        of it (``seen``) reached the agent (#2789)."""
        with self.lock:
            if status < 400 and seen:
                self.answered += 1
            self.tokens_in += meter.tokens_in
            self.tokens_out += meter.tokens_out
            if meter.cache_read is None and meter.tokens_in > 0:
                self.cache_gap = True
            if self.cache_gap:
                self.cache_read = None
            elif meter.cache_read is not None:
                self.cache_read = (self.cache_read or 0) + meter.cache_read
            self.cost += meter.cost
            self.cost_known = self.cost_known or meter.cost_known
        self.trace.usage(meter.entry, meter.tokens_in, meter.cache_read)

    def note_rate_limit(self, headers: dict, body: bytes) -> None:
        """Record when a 429'd window reopens — only when the provider *says* when. A bare 429
        (often a per-minute limit) stays an ordinary failure with the ordinary backoff: the
        host never guesses a usage window."""
        from . import pacing
        until = pacing.parse_reset(headers or {}, body, time.time())
        if until is None:
            return
        with self.lock:
            self.rate_limited_until = max(self.rate_limited_until or 0.0, until)

    def __enter__(self):
        self.directory.mkdir(mode=0o700)
        os.chmod(self.directory, 0o700)
        if self.socket_path.exists():
            raise FileExistsError(self.socket_path)
        capability = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def refuse(self, reason: str) -> None:
                # Every refusal names itself host-side: the agent only ever sees a bare 400,
                # which Hermes reports as "the provider rejected a malformed request".
                capability.last_error = f'proxy refused: {reason}'
                self.send_error(400)

            def do_POST(self):
                length = self.headers.get('Content-Length', '')
                if self.headers.get('Transfer-Encoding') or not length.isdecimal():
                    self.refuse('request without a plain Content-Length')
                    return
                if not 0 < int(length) <= MAX_REQUEST:
                    self.refuse(f'request of {int(length)} bytes is over the {MAX_REQUEST}-byte '
                           'limit (the conversation has outgrown one request)')
                    return
                body = self.rfile.read(int(length))
                if self.path != capability.contract.local_path:
                    # Refused after reading the (bounded) body, so the client gets its 400
                    # instead of a reset while it is still sending.
                    self.refuse(f'unexpected path {self.path[:80]!r}')
                    return
                if len(body) != int(length):
                    self.refuse('request body shorter than its Content-Length')
                    return
                try:
                    body = bounded_request(body, capability.model, capability.contract,
                                           capability.codex_backend, capability.deepseek)
                except ProxyError as exc:
                    self.refuse(str(exc))
                    return
                capability.saw(body)
                # Reserve quota before contacting provider, including failed requests. A
                # refresh-and-retry after a 401 is part of the same call.
                with capability.lock:
                    if capability.used >= capability.quota:
                        self.send_error(429)
                        return
                    capability.used += 1
                # #554: the turn's last stretch is spent telling the agent to submit what it has.
                # After last_activity, which records the agent's own last step, not host text.
                body = capability.maybe_nudge(body)
                entry = capability.trace.see(body)    # as sent: past the quota, nudge included
                try:
                    status, content_type, data = capability.forward(body, self.headers)
                except (OSError, ProxyError, http.client.HTTPException) as exc:
                    capability.last_error = f'upstream unreachable: {type(exc).__name__}: {exc}'[:300]
                    self.send_error(502)
                    return
                if not (content_type.startswith('application/json') or _is_stream(content_type)):
                    _close(data)
                    self.send_error(502)
                    return
                if status == 429:
                    # The provider's own 429 (the quota refusal above never reaches here): note
                    # when its window reopens, then relay the answer unchanged.
                    try:
                        data = b''.join(_chunks(data))[:MAX_RESPONSE]
                    except (OSError, ProxyError, http.client.HTTPException):
                        data = b''
                    capability.note_rate_limit(getattr(capability.endpoint, 'last_headers', {}), data)
                if hasattr(data, "set_peer"):
                    data.set_peer(self.connection)
                seen = bytearray()
                meter = UsageMeter(entry)
                try:
                    _relay(self, status, content_type, data, seen, meter)
                finally:
                    meter.finish()
                    capability.add_usage(meter, status, seen)
                    reply = reply_activity(bytes(seen), _is_stream(content_type))
                    capability.last_activity = (f"{capability.last_activity} → then {reply}"
                                                if reply else capability.last_activity)
                    if status >= 400:
                        capability.last_error = provider_error(status, bytes(seen))

            def do_GET(self):
                self.send_error(405)

        class Server(_BoundedThreads, socketserver.UnixStreamServer):
            pass

        self.server = Server(str(self.socket_path), Handler)
        os.chmod(self.socket_path, 0o600)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *_):
        if self.process_backend:
            self.endpoint.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.socket_path.unlink(missing_ok=True)
        # Do not retain the credential beyond the capability lifetime.
        self.credential.close()


def _relay(handler, status: int, content_type: str, data, seen: bytearray | None = None,
           meter: 'UsageMeter | None' = None) -> None:
    """Answer ``handler`` with an upstream reply: buffered JSON, or SSE streamed as it arrives.

    A stream is sent without ``Content-Length`` and ends when the connection closes (HTTP/1.0
    framing), so the client sees every event when the upstream sends it. ``seen``, when given,
    receives a bounded copy of what was relayed (diagnostics: ``reply_activity``).
    """
    chunks = _chunks(data)
    try:
        if not _is_stream(content_type):
            try:
                body = b''.join(chunks)
            except (OSError, ProxyError, http.client.HTTPException):
                handler.send_error(502)
                return
            if len(body) > MAX_RESPONSE:
                handler.send_error(502)
                return
            if seen is not None:
                seen.extend(body[:REPLY_COPY])
            if meter is not None:
                meter.feed(body, False)
            handler.send_response(status)
            handler.send_header('Content-Type', content_type)
            handler.send_header('Content-Length', str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return
        handler.send_response(status)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Cache-Control', 'no-cache')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        handler.close_connection = True
        try:
            for chunk in chunks:
                handler.wfile.write(chunk)
                handler.wfile.flush()
                if meter is not None:
                    meter.feed(chunk, True)
                if seen is not None and len(seen) < REPLY_COPY:
                    seen.extend(chunk[:REPLY_COPY - len(seen)])
        except (OSError, ProxyError, http.client.HTTPException):
            return  # truncated stream: the client sees an incomplete event stream
    finally:
        _close(chunks)


class _BoundedThreads(socketserver.ThreadingMixIn):
    daemon_threads = True
    request_queue_size = MAX_CONNECTIONS

    def __init__(self, *args, **kwargs):
        self._connections = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(CLIENT_TIMEOUT)
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            # The client timeout bounds a slow *request*; once it is read, the answer may take
            # as long as the upstream does.
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError, TimeoutError)):
            return
        socketserver.BaseServer.handle_error(self, request, client_address)


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = BRIDGE_TIMEOUT):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def bridge(entry: list[str], socket_path: str = '/opt/inference/model.sock') -> int:
    """Run localhost HTTP and the real Hermes CLI in the same sandbox process tree.

    Runs inside the sandbox, so it is not a trust boundary: it forwards only the known local
    paths with a JSON content type (plus the non-credential allowlisted headers) and relays the
    host's answer, streaming it when it is an event stream. The host capability enforces policy.
    """
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            length = self.headers.get('Content-Length', '')
            if (self.headers.get('Transfer-Encoding') or
                    not length.isdecimal() or not 0 < int(length) <= BRIDGE_MAX_REQUEST):
                self.send_error(400)
                return
            body = self.rfile.read(int(length))
            if self.path not in LOCAL_PATHS:
                self.send_error(400)
                return
            conn = _UnixHTTP(socket_path)
            try:
                # Never forward Hermes's dummy Authorization or caller-selected headers.
                headers = {'Content-Type': 'application/json'}
                headers.update({name: self.headers[name] for name in FORWARDABLE
                                if self.headers.get(name) is not None})
                conn.request('POST', self.path, body=body, headers=headers)
                response = conn.getresponse()
                content_type = response.getheader('Content-Type', 'application/json')

                def chunks():
                    total = 0
                    while True:
                        data = response.read1(65536)
                        if not data:
                            return
                        total += len(data)
                        if total > MAX_RESPONSE:
                            raise ProxyError('response too large')
                        yield data
                _relay(self, response.status, content_type, chunks())
            except (OSError, ProxyError, http.client.HTTPException):
                self.send_error(502)
            finally:
                conn.close()

    class Server(_BoundedThreads, http.server.HTTPServer):
        pass

    server = Server(('127.0.0.1', BRIDGE_PORT), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        return subprocess.call(entry)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == '__main__':
    if len(sys.argv) < 3 or sys.argv[1] != 'bridge' or sys.argv[2] != '--':
        raise SystemExit('usage: python -m diaktoros.inference_proxy bridge -- COMMAND...')
    raise SystemExit(bridge(sys.argv[3:]))
