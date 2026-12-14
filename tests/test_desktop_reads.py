"""ASGI read contracts with real initialized loop/config/ledger artifacts.

No host configuration, network or credential fixture is needed. Optional web prerequisites
follow the same required-lane policy as the other Desktop integration tests.
"""
from __future__ import annotations

import _home_guard  # noqa: F401
import importlib.util
import json
import os
import pathlib
import re
import sys
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from hermes_prereqs import skip_or_fail  # noqa: E402
from diaktoros import config, desktop_api, run_supervisor, stats  # noqa: E402


class ReadRoutes(unittest.TestCase):
    def setUp(self):
        for module in ('fastapi', 'httpx'):
            if importlib.util.find_spec(module) is None:
                skip_or_fail(self, module + ' is not installed')
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        temp = tempfile.TemporaryDirectory(dir=os.environ.get('TMPDIR'))
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)
        env = mock.patch.dict(os.environ, {'DIAKTOROS_CONFIG_DIR': str(self.root / 'loops')})
        env.start()
        self.addCleanup(env.stop)
        config.config_dir().mkdir()
        raw = {'id': 'widgets', 'repo': 'acme/widgets', 'reviewers': ['reviewer'],
               'fixers': ['fixer'], 'read_token': 'reader',
               'tokens': {'reader': str(self.root / 'absent.pat')},
               'seats': {'reviewer': {'profile': 'reviewer', 'route': 'r-review'},
                         'fixer': {'profile': 'fixer', 'route': 'r-fix'}},
               'state_dir': str(self.root / 'state')}
        (config.config_dir() / 'widgets.json').write_text(json.dumps(raw))
        self.assertEqual(config.load_id('widgets')['repo'], 'acme/widgets')
        self.db = self.root / 'runs.sqlite'
        run_supervisor.Supervisor(self.db)
        patch = mock.patch.object(run_supervisor, 'production_ledger', return_value=self.db)
        patch.start()
        self.addCleanup(patch.stop)
        spec = importlib.util.spec_from_file_location('desktop_read_api', ROOT / 'dashboard/plugin_api.py')
        assert spec is not None and spec.loader is not None
        self.api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.app = app = FastAPI()
        app.include_router(self.api.router, prefix='/api/plugins/diaktoros')
        self.client = self.enterContext(TestClient(app, raise_server_exceptions=False))

    def get(self, path):
        return self.client.get('/api/plugins/diaktoros' + path)

    def test_initialized_read_routes_serve_real_artifacts(self):
        # None of the production projection functions is replaced. Missing runtime prerequisites
        # are honest unavailable/check results, not transport failures or invented green state.
        for path in ('/loops', '/stats?loop=widgets', '/health?loop=widgets', '/settings',
                     '/records?loop=widgets', '/hooks?loop=widgets', '/overview',
                     '/deps?loop=widgets'):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200, response.text[:200])
                self.assertIsInstance(response.json(), dict)
        self.assertEqual(self.get('/stats?loop=widgets').json()['repo'], 'acme/widgets')
        turns = self.get('/stats?view=turns&since=24h&loop=widgets').json()       # #3035
        self.assertEqual((set(turns), turns['turns']),
                         ({'repo', 'loop', 'since', 'until', 'turns'}, {}))
        self.assertEqual(self.get('/overview').json()['loops'][0]['id'], 'widgets')
        # No dependency declared: a verified empty list, read without any GitHub call (#1301).
        deps = self.get('/deps?loop=widgets').json()
        self.assertEqual({k: deps[k] for k in ('loop', 'repo', 'available', 'total', 'deps')},
                         {'loop': 'widgets', 'repo': 'acme/widgets', 'available': True,
                          'total': 0, 'deps': []})

    def test_corrupt_real_ledger_is_safe_unavailable_not_500_or_empty_stats(self):
        self.db.write_bytes(b'not a SQLite database')
        for path in ('/stats?loop=widgets', '/stats?view=turns&loop=widgets'):
            response = self.get(path)
            self.assertEqual(response.status_code, 503, response.text[:200])
            self.assertEqual(response.json(), {'detail': 'Desktop read unavailable; retry the read.'})
        # #3086 review F3: the turns view is its own read, not the full report's. With the full
        # collector answering, /stats is 200 while /stats?view=turns still reads the corrupt
        # ledger itself and answers 503: a route that ignored ``view`` would answer 200 twice.
        with mock.patch.object(stats, 'collect', return_value={'turns': {}, 'full': True}):
            self.assertEqual(self.get('/stats?loop=widgets').json(), {'turns': {}, 'full': True})
            response = self.get('/stats?view=turns&loop=widgets')
        self.assertEqual(response.status_code, 503, response.text[:200])
        self.assertEqual(response.json(), {'detail': 'Desktop read unavailable; retry the read.'})
        # Overview keeps its established per-loop error isolation contract.
        entry = self.get('/overview').json()['loops'][0]
        self.assertFalse(entry['available'])
        self.assertTrue(entry['error'])

    def test_read_exceptions_are_bounded_json_for_every_route(self):
        # Exercise the actual ASGI exception boundary, not direct route function calls.
        for path, name in (('/health?loop=widgets', 'health_view'),
                           ('/stats?loop=widgets', 'stats_view'),
                           ('/settings', 'settings_view'),
                           ('/records?loop=widgets', 'records_view'),
                           ('/deps?loop=widgets', 'deps_view'),
                           ('/actions?loop=widgets&action=depends&pr=2&on=1', 'action_view'),
                           ('/hooks?loop=widgets', 'hooks_view'),
                           ('/overview', 'overview_view'), ('/loops', 'loops'),
                           ('/actions?loop=widgets&action=escalate&pr=1', 'action_view'),
                           ('/now?loop=widgets', 'now_view'), ('/pr?loop=widgets&pr=1', 'pr_view')):
            with self.subTest(path=path), mock.patch.object(
                    desktop_api, name, side_effect=OSError('/private/secret.pat bearer secret')):
                response = self.get(path)
                self.assertEqual(response.status_code, 503, response.text[:200])
                self.assertEqual(response.json(), {'detail': 'Desktop read unavailable; retry the read.'})

    def write_cases(self):
        # Match the route validators and positional operation arguments, not GET payloads.
        head = 'a' * 40
        confirmation = 'b' * 64
        return (
            ('/retry', 'retry_view',
             {'loop': 'widgets', 'pr': 1, 'seat': 'reviewer', 'head': head},
             ('widgets', 1, 'reviewer', head)),
            ('/hooks', 'hooks_action_view',
             {'loop': 'widgets', 'action': 'pause', 'confirmation': confirmation},
             ('widgets', 'pause', confirmation)),
            ('/actions', 'action_perform_view',
             {'loop': 'widgets', 'action': 'escalate', 'pr': 1, 'seat': None,
              'confirmation': confirmation},
             ('widgets', 'escalate', 1, None, confirmation)),
            ('/actions', 'action_perform_view',
             {'loop': 'widgets', 'action': 'depends', 'pr': 2, 'seat': None, 'on': 1,
              'confirmation': confirmation},
             ('widgets', 'depends', 2, None, confirmation, 1)),
        )

    def test_unexpected_post_exceptions_remain_generic_500_not_read_unavailable(self):
        # A write may already have happened: the read boundary's retryable 503 would lie.
        # TestClient must deliver the actual ASGI response, not re-raise the operation error.
        secret = '/private/secret.pat bearer secret'
        for path, name, payload, args in self.write_cases():
            for error_type in (OSError, RuntimeError):
                with self.subTest(path=path, error=error_type.__name__), mock.patch.object(
                        desktop_api, name, side_effect=error_type(secret)) as operation:
                    response = self.client.post('/api/plugins/diaktoros' + path, json=payload)
                    operation.assert_called_once_with(*args)
                    self.assertEqual(response.status_code, 500, response.text[:200])
                    self.assertEqual(response.text, 'Internal Server Error')
                    self.assertNotIn(secret, response.text)
                    self.assertNotIn('Desktop read unavailable', response.text)

    def test_explicit_post_http_refusals_keep_status_and_detail(self):
        from fastapi import HTTPException
        for path, name, payload, args in self.write_cases():
            for status in (400, 403, 404, 409, 422):
                with self.subTest(path=path, status=status), mock.patch.object(
                        desktop_api, name, side_effect=HTTPException(
                            status_code=status, detail='Confirmed write refused.')) as operation:
                    response = self.client.post('/api/plugins/diaktoros' + path, json=payload)
                    operation.assert_called_once_with(*args)
                    self.assertEqual(response.status_code, status, response.text[:200])
                    self.assertEqual(response.json(), {'detail': 'Confirmed write refused.'})

    def test_real_host_mount_and_authenticated_reads(self):
        if importlib.util.find_spec('hermes_cli') is None:
            skip_or_fail(self, 'Hermes is not installed')
        # A fresh process resolves the real host's home globals from this fixture, never the
        # operator's. Import-time mounting, auth and plugin runtime gates are not mocked.
        home = self.root / 'host'
        (home / 'plugins').mkdir(parents=True)
        (home / 'plugins/diaktoros').symlink_to(ROOT, target_is_directory=True)
        (home / 'config.yaml').write_text('plugins:\n  enabled: [diaktoros]\n')
        script = '''
import json
from contextlib import closing
from fastapi.testclient import TestClient
from hermes_cli import web_server as server
from diaktoros import run_supervisor
run_supervisor.production_ledger = lambda: __import__('pathlib').Path(DB)
paths = ['/loops', '/stats?loop=widgets', '/health?loop=widgets', '/settings',
         '/records?loop=widgets', '/hooks?loop=widgets', '/overview']
# This acceptance owns import-time mounting and authenticated HTTP reads, not the
# host daemon lifecycle. Starting that lifecycle also boots provider discovery,
# hosted rooms and local runtimes; those workers do not belong to these reads.
assert not hasattr(server.app.state, 'event_lock')
# closing() closes HTTPX resources without TestClient.__enter__ starting ASGI
# lifespan. The actual app, middleware, plugin loader and request paths stay real.
with closing(TestClient(server.app, base_url='http://127.0.0.1', raise_server_exceptions=False)) as client:
    assert not hasattr(server.app.state, 'event_lock'), 'route fixture started host background services'
    assert client.get('/api/plugins/diaktoros/loops').status_code == 401
    assert client.get('/api/plugins/diaktoros/loops', headers={
        server._SESSION_HEADER_NAME: 'invalid-fixture-token'}).status_code == 401
    results = []
    for path in paths:
        response = client.get('/api/plugins/diaktoros' + path,
            headers={server._SESSION_HEADER_NAME: server._SESSION_TOKEN})
        results.append([path, response.status_code, response.headers.get('content-type', '')])
assert client.is_closed
assert not hasattr(server.app.state, 'event_lock'), 'request started host background services'
print('HOST_READS=' + json.dumps(results))
'''
        env = dict(os.environ, HERMES_HOME=str(home), HOME=str(home),
                   HERMES_REAL_HOME=str(home), PYTHONDONTWRITEBYTECODE='1')
        result = subprocess.run([sys.executable, '-B', '-c', 'DB=' + repr(str(self.db)) + '\n' + script],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=45)
        # Do not expose arbitrary imported-host logs, response bodies, tokens or paths.
        self.assertEqual(result.returncode, 0, 'isolated host initialization failed')
        lines = [line for line in (result.stdout + '\n' + result.stderr).splitlines()
                 if line.startswith('HOST_READS=')]
        self.assertEqual(len(lines), 1, 'host did not report its read results')
        results = json.loads(lines[0].split('=', 1)[1])
        self.assertEqual(len(results), 7)
        for path, status, content_type in results:
            with self.subTest(path=path):
                self.assertEqual(status, 200)
                self.assertIn('application/json', content_type)

    def test_a_probe_side_network_error_is_a_503_that_names_no_origin(self):
        # #2393 F1: the online doctor pass raises a network error while the offline local read
        # succeeds. The host still answers the probe with the same bounded 503 it gives a failed
        # local read, so that status cannot tell the two apart and the page must not guess.
        from fastapi.testclient import TestClient
        from diaktoros import doctor
        real = doctor.check_loop

        def check_loop(loop, offline):
            if not offline:
                raise ConnectionError('unexpected network failure /private/secret.pat')
            return real(loop, offline=offline)

        local = self.enterContext(TestClient(self.app, client=('127.0.0.1', 50000),
                                             raise_server_exceptions=False))
        with mock.patch.object(desktop_api.doctor, 'check_loop', side_effect=check_loop) as called:
            probed = local.get('/api/plugins/diaktoros/health?loop=widgets&probe=1')
            offline = local.get('/api/plugins/diaktoros/health?loop=widgets')
        self.assertEqual([c.kwargs['offline'] for c in called.call_args_list], [False, True])
        self.assertEqual(probed.status_code, 503, probed.text[:200])
        self.assertEqual(probed.json(), {'detail': 'Desktop read unavailable; retry the read.'})
        self.assertNotRegex(probed.text, r'(?i)local|state|github|network|private|secret')
        self.assertEqual(offline.status_code, 200, offline.text[:200])
        self.assertIs(offline.json()['offline'], True)
        self.assertTrue(offline.json()['checks'])           # the local read did succeed
        # The page's disclosure for that 503 claims only what the status proves: no origin.
        source = (ROOT / 'desktop/plugin.js').read_text(encoding='utf-8')
        shown = re.search(r"probeFailure === 'http503'\s*\?\s*'([^']*)'", source)
        self.assertIsNotNone(shown, 'the page names no 503 fallback disclosure')
        self.assertRegex(shown.group(1), r'HTTP 503.*does not say where or why')
        self.assertNotRegex(shown.group(1), r'(?i)local state|github|host read')

    def test_expected_selection_and_probe_refusals_keep_their_status(self):
        self.assertEqual(self.get('/stats?loop=absent').status_code, 404)
        self.assertEqual(self.get('/stats?loop=widgets&since=never').status_code, 400)
        self.assertEqual(self.get('/stats?loop=widgets&view=everything').status_code, 400)
        self.assertEqual(self.get('/health?loop=widgets&probe=1').status_code, 403)


if __name__ == '__main__':
    unittest.main()
