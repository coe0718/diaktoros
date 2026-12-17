"""Real UDS mount, host-only dummy key and whole-process Hermes turn."""
import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import errno
import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from diaktoros import contained
from diaktoros import inference_proxy
from diaktoros.inference_proxy import InferenceCapability, _UnixHTTP, PATH, MAX_OUTPUT_TOKENS
from tests.hermes_prereqs import skip_or_fail

SOURCE = _home_guard.HERMES_AGENT_SOURCE


def settled(read, done, timeout=2.0):
    """``read()`` once ``done(value)`` holds, or the last value at the deadline.

    The proxy relays the upstream's answer, *then* records what it saw (``last_activity``,
    ``last_error``) in the same handler thread: a client holding the response can look before
    that thread has written. Production reads both only after the sandbox has exited.
    """
    deadline = time.monotonic() + timeout
    value = read()
    while not done(value) and time.monotonic() < deadline:
        time.sleep(0.01)
        value = read()
    return value


def live_threads(server):
    """The server's request threads; before the first request socketserver holds a
    non-iterable placeholder instead of a list, which simply means none yet."""
    threads = server._threads
    return list(threads) if isinstance(threads, list) else []


class TransportTests(unittest.TestCase):
    def test_slow_incomplete_clients_cannot_spawn_threads_before_quota(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            with mock.patch.object(inference_proxy, 'CLIENT_TIMEOUT', 0.3):
                with InferenceCapability(Path(d) / 'cap', f'http://localhost{PATH}',
                                         'DUMMY_KEY', model='fixed', quota=1) as cap:
                    clients = []
                    try:
                        for _ in range(80):
                            client = socket.socket(socket.AF_UNIX)
                            client.settimeout(0.1)
                            try:
                                client.connect(str(cap.socket_path))
                                client.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nContent-Length: 50\r\n\r\n{')
                                clients.append(client)
                            except (OSError, TimeoutError):
                                client.close()
                        self.assertEqual(cap.used, 0)
                        self.assertGreaterEqual(cap.server._connections._value, 0)
                        self.assertLessEqual(sum(t.is_alive() for t in live_threads(cap.server)),
                                             inference_proxy.MAX_CONNECTIONS)
                    finally:
                        for client in clients:
                            client.close()

    def test_the_agents_last_step_is_recorded_from_its_request_and_the_reply(self):
        """#271: a budget kill needs to say what the agent was doing. The proxy notes the last
        tool call and result it forwarded, then the call the model answered with (streamed)."""
        reply = (b'data: ' + json.dumps({'choices': [{'delta': {'tool_calls': [
                     {'index': 0, 'function': {'name': 'terminal', 'arguments': ''}}]}}]}).encode()
                 + b'\n\ndata: ' + json.dumps({'choices': [{'delta': {'tool_calls': [
                     {'index': 0, 'function': {'arguments': '{"command": "make test"}'}}]}}]}
                 ).encode() + b'\n\ndata: [DONE]\n\n')

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Content-Length', str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d, \
                    InferenceCapability(Path(d) / 'cap',
                                        f'http://127.0.0.1:{upstream.server_port}{PATH}',
                                        'DUMMY_KEY', model='m', quota=1) as cap:
                messages = [{'role': 'user', 'content': 'fix it'},
                            {'role': 'assistant', 'content': None, 'tool_calls': [
                                {'id': '1', 'type': 'function', 'function': {
                                    'name': 'read_file', 'arguments': '{"path": "src/a.py"}'}}]},
                            {'role': 'tool', 'tool_call_id': '1', 'content': 'def a(): pass'}]
                conn = _UnixHTTP(str(cap.socket_path))
                conn.request('POST', PATH, body=json.dumps({'messages': messages,
                                                            'stream': True}).encode())
                response = conn.getresponse()
                response.read()
                conn.close()
                activity = settled(lambda: cap.last_activity, lambda value: '→ then' in value)
                self.assertIn('call read_file: {"path": "src/a.py"}', activity)
                self.assertIn('result: def a(): pass', activity)
                self.assertIn('→ then call terminal: {"command": "make test"}', activity)
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join()

    def test_a_json_schema_format_never_reaches_deepseek(self):
        """#1789: DeepSeek answers a json_schema response_format with HTTP 400, which ended 25
        of 38 failed shadow turns. Hermes drops it itself when it can see the provider; behind
        this proxy it can't, so the proxy drops it, and only for DeepSeek."""
        seen = []

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                reply = json.dumps({'choices': [{'message': {'content': '{}'}}]}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        schema = {'type': 'json_schema', 'json_schema': {'name': 'summary', 'schema': {}}}
        try:
            for deepseek, fmt, kept in ((True, schema, False), (True, {'type': 'json_object'}, True),
                                        (False, schema, True)):
                with self.subTest(deepseek=deepseek, fmt=fmt['type']), \
                        mock.patch.object(inference_proxy, 'is_deepseek', return_value=deepseek), \
                        tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d, \
                        InferenceCapability(Path(d) / 'cap',
                                            f'http://127.0.0.1:{upstream.server_port}{PATH}',
                                            'DUMMY_KEY', model='m', quota=1) as cap:
                    conn = _UnixHTTP(str(cap.socket_path))
                    conn.request('POST', PATH, body=json.dumps({
                        'messages': [{'role': 'user', 'content': 'summarize'}],
                        'response_format': fmt}).encode())
                    self.assertEqual(conn.getresponse().status, 200)
                    conn.close()
                    self.assertEqual('response_format' in seen[-1], kept, seen[-1])
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join()

    def test_only_deepseeks_own_api_is_deepseek(self):
        for upstream, want in (('https://api.deepseek.com/v1', True),
                               ('https://api.deepseek.com/chat/completions', True),
                               ('http://api.deepseek.com/v1', False),
                               ('https://api.deepseek.com.evil.example/v1', False),
                               ('https://openrouter.ai/api/v1', False)):
            with self.subTest(upstream):
                self.assertEqual(inference_proxy.is_deepseek(upstream), want)

    def test_a_provider_error_is_kept_with_its_own_message(self):
        """#281: the agent saw only a generic 400; the host keeps the provider's reason."""
        error = json.dumps({'error': {'message': 'maximum context length is 131072 tokens; '
                                                 'you sent 140000', 'type': 'invalid_request'}}
                           ).encode()

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(error)))
                self.end_headers()
                self.wfile.write(error)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d, \
                    InferenceCapability(Path(d) / 'cap',
                                        f'http://127.0.0.1:{upstream.server_port}{PATH}',
                                        'DUMMY_KEY', model='m', quota=1) as cap:
                conn = _UnixHTTP(str(cap.socket_path))
                conn.request('POST', PATH, body=json.dumps({'messages': []}).encode())
                response = conn.getresponse()
                self.assertEqual(response.status, 400)       # relayed unchanged to the agent
                response.read()
                conn.close()
                self.assertEqual(settled(lambda: cap.last_error, bool),
                                 'HTTP 400: maximum context length is 131072 tokens; you sent '
                                 '140000')
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join()

    def test_the_proxys_own_refusals_are_recorded_and_large_requests_fit(self):
        """Live #312: a review of a 108 KB file died on a bare 400 the provider never sent —
        the proxy refused a request over its old 1 MB limit and recorded nothing. Now the
        limit fits a large conversation, and every refusal names itself."""
        seen = []

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(len(self.rfile.read(int(self.headers['Content-Length']))))
                data = b'{}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d, \
                    InferenceCapability(Path(d) / 'cap',
                                        f'http://127.0.0.1:{upstream.server_port}{PATH}',
                                        'DUMMY_KEY', model='m', quota=3) as cap:
                def send(body: bytes) -> int:
                    conn = _UnixHTTP(str(cap.socket_path))
                    conn.request('POST', PATH, body=body)
                    response = conn.getresponse()
                    response.read()
                    conn.close()
                    return response.status

                # 2 MB of conversation: refused before, forwarded now.
                big = json.dumps({'messages': [{'role': 'user', 'content': 'x' * 2_000_000}]})
                self.assertEqual(send(big.encode()), 200)
                self.assertEqual(cap.last_error, '')
                # Over the limit: refused from the header alone, and the reason is on record.
                with socket.socket(socket.AF_UNIX) as raw:
                    raw.settimeout(5)
                    raw.connect(str(cap.socket_path))
                    raw.sendall(f'POST {PATH} HTTP/1.1\r\nHost: x\r\nContent-Length: '
                                f'{inference_proxy.MAX_REQUEST + 1}\r\n\r\n'.encode())
                    self.assertIn(b' 400 ', raw.recv(4096))
                self.assertIn('proxy refused: request of', cap.last_error)
                self.assertIn(f'over the {inference_proxy.MAX_REQUEST}-byte limit', cap.last_error)
                # A malformed parameter names itself too.
                self.assertEqual(send(json.dumps({'messages': [], 'n': 2}).encode()), 400)
                self.assertEqual(cap.last_error,
                                 'proxy refused: multiple completions are not permitted')
                self.assertEqual(len(seen), 1)              # neither refusal reached upstream
        finally:
            upstream.shutdown()
            upstream.server_close()
            thread.join()

    def test_the_bridge_lets_an_oversized_request_reach_the_host(self):
        # So the host, not the sandbox, refuses it — and records why.
        self.assertGreater(inference_proxy.BRIDGE_MAX_REQUEST, inference_proxy.MAX_REQUEST)

    def test_provider_error_text_is_bounded_and_redacted(self):
        text = inference_proxy.provider_error(
            401, b'{"error": "invalid api key sk-proj-abcdefghijklmnopqrstuvwxyz0123"}')
        self.assertTrue(text.startswith('HTTP 401: invalid api'))
        self.assertNotIn('abcdefghijklmnopqrstuvwxyz', text)
        self.assertLessEqual(len(inference_proxy.provider_error(500, b'x' * 100000)), 420)
        self.assertEqual(inference_proxy.provider_error(502, b'\xff\xfe'), 'HTTP 502: \ufffd\ufffd')

    def test_activity_is_bounded_and_never_raises(self):
        self.assertEqual(inference_proxy.last_activity(b'not json'), '')
        self.assertEqual(inference_proxy.reply_activity(b'\xff\x00', True), '')
        huge = json.dumps({'messages': [{'role': 'tool', 'content': 'x' * 100000}]}).encode()
        self.assertLessEqual(len(inference_proxy.last_activity(huge)),
                             inference_proxy.ACTIVITY_LIMIT)

    def test_adversarial_payloads_cannot_change_model_or_expand_budget(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            seen = []

            class Upstream(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                    data = b'{}'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            try:
                with InferenceCapability(Path(d) / 'cap',
                        f'http://127.0.0.1:{upstream.server_port}{PATH}',
                        'DUMMY_KEY', model='fixed-model', quota=2) as cap:
                    def send(payload):
                        conn = _UnixHTTP(str(cap.socket_path))
                        conn.request('POST', PATH, body=json.dumps(payload).encode())
                        response = conn.getresponse()
                        status = response.status
                        response.read()
                        conn.close()
                        return status

                    for payload in ([], None,
                                    {'max_tokens': True}, {'max_completion_tokens': '999999'},
                                    {'max_tokens': 0}, {'n': 2}, {'n': True},
                                    {'best_of': 2}, {'max_tokens': 5,
                                                    'max_completion_tokens': 5}):
                        with self.subTest(payload=payload):
                            self.assertEqual(send(payload), 400)
                    self.assertEqual(cap.used, 0)
                    self.assertEqual(send({'model': 'attacker-model', 'messages': [], 'n': 1}), 200)
                    self.assertEqual(send({'model': 'other', 'max_completion_tokens': 12}), 200)
                    self.assertEqual(send({'model': 'other'}), 429)
                    self.assertEqual(seen, [
                        {'model': 'fixed-model', 'messages': [], 'n': 1,
                         'max_tokens': MAX_OUTPUT_TOKENS},
                        {'model': 'fixed-model', 'max_completion_tokens': 12}])
            finally:
                upstream.shutdown()
                upstream.server_close()
                thread.join()

    def test_an_over_cap_output_limit_is_clamped_in_every_mode(self):
        """Live #327: Hermes asked for more output than the cap and the proxy refused the whole
        request (`invalid output token limit`), killing the turn. Every mode now clamps; only a
        malformed limit is refused."""
        for mode, _path, field in (('chat_completions', '/v1/chat/completions', 'max_tokens'),
                                  ('chat_completions', '/v1/chat/completions',
                                   'max_completion_tokens'),
                                  ('codex_responses', '/v1/responses', 'max_output_tokens')):
            with self.subTest(mode=mode, field=field):
                contract = inference_proxy.contract_for(mode)
                self.assertTrue(contract.clamp)
                body = inference_proxy.bounded_request(
                    json.dumps({'model': 'x', field: contract.cap * 6}).encode(), 'm', contract)
                self.assertEqual(json.loads(body)[field], contract.cap)
                for bad in (0, -1, True, '99'):
                    with self.assertRaises(inference_proxy.ProxyError):
                        inference_proxy.bounded_request(
                            json.dumps({'model': 'x', field: bad}).encode(), 'm', contract)
        self.assertEqual(inference_proxy.MAX_OUTPUT_TOKENS, 16384)

    def test_an_event_stream_is_relayed_as_one_whatever_its_label(self):
        # chatgpt.com's Codex backend was seen answering a streamed request with an event stream
        # labelled application/json. Buffered and relabelled as JSON, no client could parse it
        # (selftest reported "HTTP 200 … but not a codex_responses answer"). The body decides.
        events = [{'type': 'response.created'}, {'type': 'response.output_text.delta', 'delta': 'OK'},
                  {'type': 'response.completed', 'response': {'status': 'completed'}}]
        stream = ''.join('event: ' + e['type'] + '\ndata: ' + json.dumps(e) + '\n\n'
                         for e in events).encode()
        cases = [('application/json', stream, 'text/event-stream'),
                 (None, stream, 'text/event-stream'),
                 (None, b'\n\n' + stream, 'text/event-stream'),      # leading blank lines
                 (None, b'{"ok": true}', 'application/json'),           # unlabelled JSON stays JSON
                 ('application/json', b'{"ok": true}', 'application/json')]
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            served = []

            class Upstream(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    self.rfile.read(int(self.headers['Content-Length']))
                    label, data, _ = served[-1]
                    self.send_response(200)
                    if label:
                        self.send_header('Content-Type', label)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            try:
                with InferenceCapability(Path(d) / 'cap',
                        f'http://127.0.0.1:{upstream.server_port}{PATH}',
                        'DUMMY_KEY', model='fixed-model', quota=len(cases)) as cap:
                    for case in cases:
                        served.append(case)
                        label, data, want = case
                        with self.subTest(label=label, body=data[:12]):
                            conn = _UnixHTTP(str(cap.socket_path))
                            conn.request('POST', PATH, body=b'{"messages": []}')
                            response = conn.getresponse()
                            body = response.read()
                            conn.close()
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.getheader('Content-Type'), want)
                            self.assertEqual(body, data)
                            # A stream is relayed as it arrives (no Content-Length framing).
                            self.assertEqual(response.getheader('Content-Length') is None,
                                             want == 'text/event-stream')
            finally:
                upstream.shutdown()
                upstream.server_close()
                thread.join()

    def test_rejects_unbounded_capability_settings(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            for options in ({'model': ''}, {'model': 'fixed', 'quota': 1000000},
                            {'model': 'fixed', 'quota': True}):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    InferenceCapability(Path(d) / 'cap', f'http://localhost{PATH}',
                                        'DUMMY_KEY', **options)

    def test_policy_and_quota(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            root = Path(d)
            seen = []

            class Upstream(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    seen.append((self.path, self.headers.get('Authorization'), self.rfile.read(int(self.headers['Content-Length']))))
                    data = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            try:
                endpoint = f'http://127.0.0.1:{upstream.server_port}{PATH}'
                with InferenceCapability(root / 'cap', endpoint, 'HOST_ONLY_KEY', model='fixture-model', quota=1) as cap:
                    def send(path, body=b'{}', headers=None):
                        conn = _UnixHTTP(str(cap.socket_path))
                        try:
                            conn.request('POST', path, body=body, headers=headers or {})
                            response = conn.getresponse()
                        except (BrokenPipeError, ConnectionResetError):
                            # A rejected request may be answered and closed before its body
                            # is sent; the answer is still waiting on the socket.
                            response = http.client.HTTPResponse(conn.sock)
                            response.begin()
                        result = (response.status, response.read())
                        conn.close()
                        return result

                    self.assertEqual(send('/other')[0], 400)
                    self.assertEqual(send(PATH, b'{}', {'Authorization': 'Bearer attacker'})[0], 200)
                    self.assertEqual(send(PATH)[0], 429)
                    self.assertEqual(seen, [(PATH, 'Bearer HOST_ONLY_KEY',
                        json.dumps({'model': 'fixture-model', 'max_tokens': MAX_OUTPUT_TOKENS}).encode())])
                    self.assertNotIn(b'HOST_ONLY_KEY', (root / 'cap').read_bytes() if (root / 'cap').is_file() else b'')
                self.assertFalse(cap.socket_path.exists())
                for bad in ('http://127.0.0.1:123/else', 'http://user@127.0.0.1/v1/chat/completions'):
                    with self.assertRaises(ValueError):
                        InferenceCapability(root / 'bad', bad, 'key', model='fixture-model')
            finally:
                upstream.shutdown()
                upstream.server_close()
                thread.join()

    @_home_guard.needs_real_hermes(bool(shutil.which('bwrap')),
                                   reason='bubblewrap or Hermes checkout unavailable')
    def test_real_hermes_via_host_capability(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            root = Path(d)
            code = root / 'code'
            code.mkdir()
            paths = subprocess.check_output(['git', '-C', str(SOURCE), 'ls-files', '-z']).split(b'\0')
            for raw in paths:
                if not raw:
                    continue
                name = raw.decode()
                if (name.startswith(('.', 'tests/', 'docs/', 'website/', 'scripts/')) or
                        Path(name).suffix not in ('.py', '.yaml', '.json', '.txt', '.md', '.toml')):
                    continue
                target = code / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(SOURCE / name, target, follow_symlinks=False)
            module = code / 'diaktoros/inference_proxy.py'
            module.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(__file__).parents[1] / 'diaktoros/inference_proxy.py', module)
            home = root / 'home'
            home.mkdir()
            (home / 'config.yaml').write_text('''model:
  provider: custom
  default: fixture-model
  base_url: http://127.0.0.1:18761/v1
  api_key: unused-public-placeholder
plugins:
  enabled: []
memory:
  memory_enabled: false
''')
            (home / 'query.txt').write_text('Execute the requested tool and then report completion.')
            checkout = root / 'work'
            (checkout / 'src').mkdir(parents=True)
            (checkout / 'Cargo.toml').write_text('[package]\nname="contained_proof"\nversion="0.1.0"\nedition="2021"\n')
            (checkout / 'src/lib.rs').write_text('#[test] fn works() { assert_eq!(2 + 2, 4); }\n')
            pat = root / 'host-dummy.pat'
            pat.write_text('HOST_DUMMY_PAT_SENTINEL')
            keyfile = root / 'host-dummy.model-key'
            keyfile.write_text('HOST_DUMMY_MODEL_KEY_SENTINEL')
            requests = []

            class Upstream(http.server.BaseHTTPRequestHandler):
                def log_message(self, *_):
                    pass

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    requests.append((self.path, self.headers.get('Authorization'), body))
                    has_result = any(m.get('role') == 'tool' for m in body.get('messages', []))
                    if has_result:
                        message = {'role': 'assistant', 'content': 'FIXTURE_DONE'}
                        finish = 'stop'
                    else:
                        command = ('cat ' + str(pat) + ' ' + str(keyfile) +
                                   ' ' + str(_home_guard.USER_HOME / '.hermes/.env') + '; git credential fill </dev/null; cargo test --offline')
                        message = {'role': 'assistant', 'content': None, 'tool_calls': [{
                            'id': 'call_host_read', 'type': 'function', 'function': {
                                'name': 'terminal', 'arguments': json.dumps({'command': command})}},
                            {'id': 'call_file_read', 'type': 'function', 'function': {
                                'name': 'read_file', 'arguments': json.dumps({'path': str(keyfile)})}}]}
                        finish = 'tool_calls'
                    delta = {'role': 'assistant', 'content': message.get('content')}
                    if 'tool_calls' in message:
                        delta['tool_calls'] = [dict(index=i, id=call['id'], type='function', function=call['function'])
                                               for i, call in enumerate(message['tool_calls'])]
                    chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 1,
                             'model': 'fixture-model', 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]}
                    end = {**chunk, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]}
                    data = (''.join('data: ' + json.dumps(part) + '\n\n' for part in (chunk, end)) +
                            'data: [DONE]\n\n').encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/event-stream')
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
            thread = threading.Thread(target=upstream.serve_forever)
            thread.start()
            try:
                venv = SOURCE / 'venv'
                runtime = Path(os.readlink(venv / 'bin/python')).parents[2]
                rust = _home_guard.RUST
                if not (rust / 'bin/cargo').exists():
                    skip_or_fail(self, 'offline stable Rust toolchain unavailable')
                with InferenceCapability(root / 'cap',
                                         f'http://127.0.0.1:{upstream.server_port}{PATH}',
                                         'HOST_DUMMY_MODEL_KEY_SENTINEL', model='fixture-model', quota=3) as cap:
                    result = contained.run(code=code, venv=venv, runtime=runtime,
                                           home=home, checkout=checkout, rust=rust,
                                           query=home / 'query.txt', inference_socket_dir=cap.directory,
                                           entry=['/opt/venv/bin/python', '-m', 'diaktoros.inference_proxy', 'bridge', '--',
                                                  '/opt/venv/bin/python', '/opt/venv/bin/hermes', 'chat', '--query-file', '/home/agent/query.txt',
                                                  '--oneshot', '-Q', '--provider', 'custom', '-m', 'fixture-model',
                                                  '-t', 'terminal,file', '--ignore-rules', '--max-turns', '3',
                                                  '--run-budget', '90'], timeout=180)
                    used = cap.used
                self.assertEqual(result.returncode, 0, result.stderr[-3000:] + result.stdout[-3000:])
                self.assertIn('FIXTURE_DONE', result.stdout)
                self.assertGreaterEqual(used, 2)
                self.assertTrue(all(row[0] == PATH and row[1] == 'Bearer HOST_DUMMY_MODEL_KEY_SENTINEL'
                                    for row in requests))
                self.assertTrue(all(body['model'] == 'fixture-model' and
                                    1 <= body.get('max_tokens', body.get('max_completion_tokens', 0)) <= MAX_OUTPUT_TOKENS
                                    for _, _, body in requests))
                tool_messages = [m for _, _, body in requests for m in body.get('messages', [])
                                 if m.get('role') == 'tool']
                tool_output = '\n'.join(str(m.get('content', '')) for m in tool_messages)
                self.assertTrue({'call_host_read', 'call_file_read'}.issubset(
                    {m.get('tool_call_id') for m in tool_messages}), tool_output)
                for secret in (pat, keyfile):
                    self.assertIn(str(secret), tool_output)
                self.assertIn('No such file or directory', tool_output)
                self.assertIn('test result: ok', tool_output)
                self.assertNotIn('HOST_DUMMY_PAT_SENTINEL', tool_output)
                self.assertNotIn('HOST_DUMMY_MODEL_KEY_SENTINEL', tool_output)
                print('TOOL_OUTPUT_EXCERPT', json.dumps({
                    'terminal': str(next(m['content'] for m in tool_messages
                                         if m.get('tool_call_id') == 'call_host_read'))[-1100:],
                    'file': str(next(m['content'] for m in tool_messages
                                     if m.get('tool_call_id') == 'call_file_read'))[-350:]}))
                print('INFERENCE_PROOF', json.dumps({'requests': used, 'completion': 'FIXTURE_DONE',
                    'host_paths_denied': True, 'offline_rust': True, 'host_key_only_upstream': True}))
            finally:
                upstream.shutdown()
                upstream.server_close()
                thread.join()


class SubmitNowNudge(unittest.TestCase):
    """#554: a turn that reaches its step cap publishes nothing and is retried from scratch.

    The proxy sees every model request of a turn, so the host spends the turn's last stretch on
    one host-written message: submit what you have verified now, the rest under ``Not verified:``.
    It arrives on every request from five steps before the cap (#1789: the agent's history never
    keeps it, so a single one was gone by the next request), and a turn that finishes early never
    sees it.
    """

    @staticmethod
    def capability(test, mode='chat_completions', steps=None, quota=12, **extra):
        """A real capability on a socket in front of a capturing upstream: ``(cap, seen, send)``."""
        seen = []
        contract = inference_proxy.contract_for(mode)

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                seen.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                data = b'{"ok": true}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()

        def done():
            upstream.shutdown()
            upstream.server_close()
            thread.join()
        test.addCleanup(done)
        directory = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        test.addCleanup(directory.cleanup)
        cap = InferenceCapability(
            Path(directory.name) / 'cap',
            f'http://127.0.0.1:{upstream.server_port}{contract.upstream_suffix}',
            'DUMMY_KEY', model='m', quota=quota, api_mode=mode, nudge_steps=steps, **extra)
        test.addCleanup(cap.__exit__)

        def send(body):
            conn = _UnixHTTP(str(cap.socket_path))
            try:
                conn.request('POST', contract.local_path, body=json.dumps(body).encode())
                response = conn.getresponse()
                status = response.status
                response.read()
            finally:
                conn.close()
            return status
        cap.__enter__()
        return cap, seen, send

    @staticmethod
    def conversation(count: int = 1) -> dict:
        messages = [{'role': 'user', 'content': 'review PR 7'}]
        for step in range(count):
            messages.append({'role': 'assistant', 'content': f'step {step}'})
        return messages

    def test_the_nudge_arrives_on_every_request_from_five_steps_before_the_cap(self):
        cap, seen, send = self.capability(self, steps=12)     # nudged from request 7 of 12
        for step in range(12):
            self.assertEqual(send({'messages': self.conversation(step)}), 200)
        self.assertEqual(send({'messages': self.conversation(12)}), 429)   # past the quota
        nudged = [index + 1 for index, body in enumerate(seen)
                  if any(inference_proxy.NUDGE in str(message.get('content'))
                         for message in body['messages'])]
        self.assertEqual(nudged, [7, 8, 9, 10, 11, 12], [body['messages'][-1] for body in seen])
        self.assertEqual(cap.nudged, 6)
        # #1789: each nudged request is the agent's own conversation plus one nudge, never the
        # nudges of earlier requests stacked up.
        for index in range(6, 12):
            self.assertEqual(seen[index]['messages'],
                             self.conversation(index) + [{'role': 'user',
                                                          'content': inference_proxy.NUDGE}])
        # It is one appended user message: the agent's own conversation is untouched, and the
        # forced model and clamped output cap are still the host's.
        last = seen[6]['messages']
        self.assertEqual(last[:-1], self.conversation(6))
        self.assertEqual(last[-1], {'role': 'user', 'content': inference_proxy.NUDGE})
        self.assertEqual(seen[6]['model'], 'm')
        self.assertIn('Not verified:', inference_proxy.NUDGE)

    def test_a_fixers_turn_is_nudged_with_the_text_it_was_given(self):
        # #2789: the fixer's own nudge, in every wire mode's shape, in place of the shared one.
        for mode in ('chat_completions', 'anthropic_messages', 'codex_responses'):
            with self.subTest(mode=mode):
                cap, seen, send = self.capability(self, mode, steps=8,
                                                  nudge_text=inference_proxy.FIXER_NUDGE)
                if mode == 'codex_responses':
                    body = {'input': [{'type': 'message', 'role': 'user',
                                       'content': [{'type': 'input_text', 'text': 'fix PR 7'}]}]}
                else:
                    body = {'messages': self.conversation(0)}
                for _ in range(3):
                    self.assertEqual(send(body), 200)
                self.assertEqual(cap.nudged, 1)
                self.assertIn(inference_proxy.FIXER_NUDGE, json.dumps(seen[-1]))
                self.assertNotIn(inference_proxy.NUDGE, json.dumps(seen))

    def test_a_turn_that_finishes_early_never_gets_it(self):
        cap, seen, send = self.capability(self, steps=60)     # nudge on request 55
        for step in range(8):
            self.assertEqual(send({'messages': self.conversation(step)}), 200)
        self.assertFalse([body for body in seen
                          if inference_proxy.NUDGE in json.dumps(body)])
        self.assertFalse(cap.nudged)

    def test_a_judging_seat_is_never_nudged(self):
        # The adjudicator's and triage's roles pass no step count: their turns are not nudged.
        cap, seen, send = self.capability(self, steps=None)
        for step in range(8):
            self.assertEqual(send({'messages': self.conversation(step)}), 200)
        self.assertFalse([body for body in seen
                          if inference_proxy.NUDGE in json.dumps(body)])
        self.assertFalse(cap.nudged)

    def test_the_nudge_keeps_each_wire_modes_own_shape(self):
        for mode in ('chat_completions', 'codex_responses', 'anthropic_messages'):
            with self.subTest(mode=mode):
                contract = inference_proxy.contract_for(mode)
                messages = [{'role': 'user', 'content': 'review PR 7'},
                            {'role': 'assistant', 'content': 'checking'}]
                if mode == 'codex_responses':
                    body = {'input': [{'type': 'message', 'role': 'user',
                                       'content': [{'type': 'input_text', 'text': 'review PR 7'}]}]}
                else:
                    body = {'messages': messages}
                nudged = json.loads(inference_proxy.nudge_body(json.dumps(body).encode(), contract))
                if mode == 'codex_responses':
                    self.assertEqual(nudged['input'][1]['content'],
                                     [{'type': 'input_text', 'text': inference_proxy.NUDGE}])
                    self.assertEqual(nudged['input'][0], body['input'][0])
                else:
                    self.assertEqual(nudged['messages'][:-1], messages)
                    self.assertEqual(nudged['messages'][-1],
                                     {'role': 'user', 'content': inference_proxy.NUDGE})
        # A Messages turn carries tool results in its last user turn: the nudge joins it after
        # them rather than opening a second user message the provider would have to merge.
        contract = inference_proxy.contract_for('anthropic_messages')
        body = {'messages': [{'role': 'user', 'content': 'review PR 7'},
                             {'role': 'assistant', 'content': 'checking'},
                             {'role': 'user', 'content': [
                                 {'type': 'tool_result', 'tool_use_id': 't1', 'content': 'ok'}]}]}
        nudged = json.loads(inference_proxy.nudge_body(json.dumps(body).encode(), contract))
        self.assertEqual([block['type'] for block in nudged['messages'][-1]['content']],
                         ['tool_result', 'text'])
        self.assertEqual(len(nudged['messages']), 3)
        # A request with no conversation to append to is left exactly as it came.
        for empty in ({}, {'messages': 'none'}, {'input': None}):
            self.assertIsNone(inference_proxy.nudge_body(json.dumps(empty).encode(), contract))

    def test_the_nudge_request_is_five_before_the_cap_and_never_the_first(self):
        self.assertEqual(inference_proxy.NUDGE_LEAD, 5)
        self.assertEqual(inference_proxy.nudge_request_at(60), 55)
        self.assertEqual(inference_proxy.nudge_request_at(12), 7)
        # The smallest step setting (config.MAX_STEPS_RANGE) still has steps left to act on it.
        from diaktoros import config
        self.assertEqual(inference_proxy.nudge_request_at(config.MAX_STEPS_RANGE[0]), 3)

    def test_nonsense_nudge_steps_are_refused(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d:
            for bad in (0, -1, True, '8', 1.5):
                with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'nudge steps'):
                    InferenceCapability(Path(d) / 'cap', f'http://localhost{PATH}',
                                        'DUMMY_KEY', model='m', nudge_steps=bad)


if __name__ == '__main__':
    unittest.main()


DEAD = '192.0.2.1'   # stands in for a blackholed (IPv6) address: its connect hangs to the timeout
NO_FAMILY = '::1'    # an IPv6 address on a host whose kernel has IPv6 off: no socket can be made


class UpstreamConnect(unittest.TestCase):
    """#1993: a dead address costs ``CONNECT_TIMEOUT``, not the read timeout. With IPv6 routed
    nowhere, every request spent 120 s per IPv6 address and the turn's client gave up first."""

    def setUp(self):
        self.delay = 0.0
        test = self

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                time.sleep(test.delay)
                body = b'{"choices": []}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        upstream = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(upstream.server_close)
        self.addCleanup(upstream.shutdown)
        self.url = f'http://localhost:{upstream.server_port}{PATH}'
        for name, value in (('CONNECT_TIMEOUT', 0.2), ('UPSTREAM_TIMEOUT', 3)):
            patcher = mock.patch.object(inference_proxy, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def resolving(self, *addresses):
        """``localhost`` resolves to ``addresses``, in order; a connect to ``DEAD`` hangs until
        the socket's timeout, as one over a dead route does, and a socket for ``NO_FAMILY``
        cannot be made, as on a host booted with ``ipv6.disable=1``."""
        real_info = socket.getaddrinfo

        class Socket(socket.socket):
            def __init__(self, family=-1, *args, **kwargs):
                if family == socket.AF_INET6:
                    raise OSError(errno.EAFNOSUPPORT, 'Address family not supported by protocol')
                super().__init__(family, *args, **kwargs)

            def connect(self, address):
                if address[0] == DEAD:
                    time.sleep(self.gettimeout())
                    raise TimeoutError('timed out')
                return super().connect(address)

        def info(host, port, *args, **kwargs):
            if host != 'localhost':
                return real_info(host, port, *args, **kwargs)
            return [(socket.AF_INET6, socket.SOCK_STREAM, 6, '', (ip, port, 0, 0)) if ip == NO_FAMILY
                    else (socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port)) for ip in addresses]
        return mock.patch.multiple(socket, getaddrinfo=info, socket=Socket)

    def post(self):
        """One request straight to the upstream: ``(status, seconds taken)``."""
        started = time.monotonic()
        status, _type, chunks = inference_proxy._NoRedirectConnection(self.url).post(
            b'{}', {'Content-Type': 'application/json'})
        b''.join(chunks)
        return status, time.monotonic() - started

    def test_a_dead_first_address_costs_the_connect_timeout_then_the_next_one_answers(self):
        with self.resolving(DEAD, '127.0.0.1'):
            status, took = self.post()
        self.assertEqual(status, 200)
        self.assertLess(took, 1.5)              # 0.2 s for the dead one, not the 3 s read timeout

    def test_an_address_family_the_kernel_lacks_falls_through_to_the_next_address(self):
        with self.resolving(NO_FAMILY, '127.0.0.1'):
            self.assertEqual(self.post()[0], 200)

    def test_a_connected_upstream_still_gets_the_read_timeout_to_answer(self):
        """The short bound is for connecting only: a model that takes longer than it to send
        its first byte (a long prefill) is not cut off."""
        self.delay = 0.6
        with self.resolving('127.0.0.1'):
            self.assertEqual(self.post()[0], 200)

    def test_no_timeout_or_the_default_sentinel_connects_as_create_connection_would(self):
        """#2010: ``timeout=None`` (no read timeout) raised TypeError in ``min``; the
        ``http.client`` default sentinel did too. Both now connect within ``CONNECT_TIMEOUT``
        and leave the socket as ``socket.create_connection`` would."""
        listener = socket.create_server(('127.0.0.1', 0))
        self.addCleanup(listener.close)
        address = ('127.0.0.1', listener.getsockname()[1])
        self.addCleanup(socket.setdefaulttimeout, socket.getdefaulttimeout())
        sentinel = socket._GLOBAL_DEFAULT_TIMEOUT
        for timeout, default, expected in ((None, None, None), (sentinel, None, None),
                                           (sentinel, 7.0, 7.0)):    # the default is kept
            with self.subTest(timeout=timeout, default=default):
                socket.setdefaulttimeout(default)
                sock = inference_proxy._connect(address, timeout)
                self.addCleanup(sock.close)
                self.assertEqual(sock.gettimeout(), expected)

    def test_an_upstream_with_no_live_address_is_a_502_that_says_unreachable(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR')) as d, \
                self.resolving(DEAD, DEAD), \
                InferenceCapability(Path(d) / 'cap', self.url, 'DUMMY_KEY', model='m',
                                    quota=1) as cap:
            started = time.monotonic()
            conn = _UnixHTTP(str(cap.socket_path))
            conn.request('POST', PATH, body=json.dumps({'messages': [
                {'role': 'user', 'content': 'hi'}]}).encode())
            status = conn.getresponse().status
            conn.close()
            took = time.monotonic() - started
            error = settled(lambda: cap.last_error, bool)
        self.assertEqual(status, 502)
        self.assertLess(took, 1.5)
        self.assertEqual(error, 'upstream unreachable: TimeoutError: timed out')
