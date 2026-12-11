import json
from io import BytesIO
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

_CODEX_HONCHO = Path(__file__).resolve().parents[1] / 'codex/.codex/honcho'
_saved_path = list(sys.path)
_saved_gateway = sys.modules.pop('gateway', None)
sys.path.insert(0, str(_CODEX_HONCHO))
try:
    from gateway import Denied, dispatch
    from rest import RestHoncho, resolve_connection
finally:
    sys.path[:] = _saved_path
    if _saved_gateway is None:
        sys.modules.pop('gateway', None)
    else:
        sys.modules['gateway'] = _saved_gateway


class Fixture(RestHoncho):
    def __init__(self):
        super().__init__('http://127.0.0.1:18000', 'fixture', 'hermes-personal')
        self.calls = []
        self.session = None
        self.missing = False
        self.fail_append = False

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith('/peers/list'):
            return {'items': [] if self.missing else [{'id': body['filters']['id']}]}
        if path.startswith('/sessions/list'):
            return {'items': [self.session] if self.session else []}
        if path == '/sessions':
            self.session = {'id': body['id'], 'workspace_id': self.workspace, 'metadata': body['metadata']}
            return self.session
        if path == '/conclusions' and self.fail_append:
            raise URLError('ambiguous append response')
        return {'items': []}


class RestTests(unittest.TestCase):
    def setUp(self):
        self.remote = Fixture()
        self.scope = dict(workspace_id='hermes-personal', peer_id='pi-coordinator',
                          target_peer_id='dotfiles', session_id='task-session', task='task-id')
        self.bound = {k: v for k, v in self.scope.items() if k != 'task'}

    def test_read_routes_and_filters_never_create_sessions(self):
        self.remote.call('get_peer_card', self.bound)
        self.remote.call('chat', {**self.bound, 'query': 'Prior decisions?'})
        self.remote.call('list_conclusions', self.bound)
        self.assertEqual(self.remote.calls[0][:2], ('GET', '/peers/pi-coordinator/card?target=dotfiles'))
        self.assertEqual(self.remote.calls[1][2], {'target': 'dotfiles', 'query': 'Prior decisions?', 'reasoning_level': 'low', 'stream': False})
        self.assertEqual(self.remote.calls[2][2]['filters'], {'observer_id': 'pi-coordinator', 'observed_id': 'dotfiles', 'session_id': 'task-session'})
        self.assertIsNone(self.remote.session)

    def test_private_pi_key_and_endpoint_precede_vault(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            path.write_text(json.dumps({'environmentUrl': 'http://127.0.0.1:18000', 'hosts': {'pi': {
                'workspace': 'hermes-personal', 'apiKey': 'fixture-key'}}}))
            path.chmod(0o600)
            with patch('rest.subprocess.check_output') as vault:
                self.assertEqual(resolve_connection(env={}, config_path=path),
                                 ('http://127.0.0.1:18000', 'fixture-key', 'hermes-personal'))
                vault.assert_not_called()

    def test_config_requires_owner_and_mode_0600(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'config.json'
            path.write_text(json.dumps({'environmentUrl': 'http://127.0.0.1:18000', 'hosts': {'pi': {
                'workspace': 'hermes-personal', 'apiKey': 'fixture-key'}}}))
            path.chmod(0o644)
            with self.assertRaises(Denied):
                resolve_connection(env={}, config_path=path)
            path.chmod(0o600)
            self.assertEqual(resolve_connection(env={}, config_path=path),
                             ('http://127.0.0.1:18000', 'fixture-key', 'hermes-personal'))

    def test_publish_preparation_is_exact_metadata_only_and_idempotent(self):
        self.remote.prepare_session(self.scope)
        self.remote.prepare_session(self.scope)
        creates = [body for _, path, body in self.remote.calls if path == '/sessions']
        self.assertEqual(len(creates), 1)
        self.assertEqual(set(creates[0]), {'id', 'metadata', 'peers'})
        self.assertEqual(creates[0]['id'], self.scope['session_id'])
        self.assertEqual(creates[0]['metadata']['codex_task'], self.scope['task'])
        self.assertEqual(creates[0]['peers'], {peer: {'observe_me': False, 'observe_others': False}
                                             for peer in ['pi-coordinator', 'dotfiles']})
        self.remote.session['metadata']['codex_task'] = 'another-task'
        with self.assertRaises(Denied):
            self.remote.prepare_session(self.scope)
        self.remote.missing = True
        with self.assertRaises(Denied):
            self.remote.prepare_session({**self.scope, 'session_id': 'new-session'})
        self.assertEqual(len([1 for _, path, _ in self.remote.calls if path == '/sessions']), 1)
        self.assertFalse(any(path == '/peers' for _, path, _ in self.remote.calls))

    def test_http_denial_does_not_retry_or_switch_credentials_or_transport(self):
        remote = RestHoncho('http://127.0.0.1:18000', 'fixture', 'hermes-personal')
        with patch.object(remote.opener, 'open', side_effect=HTTPError('fixture', 403, '', {}, None)) as request:
            with self.assertRaisesRegex(Denied, 'HTTP 403'):
                remote.call('get_peer_card', self.bound)
            self.assertEqual(request.call_count, 1)

    def validation_failure(self, body, status=422):
        remote = RestHoncho('http://127.0.0.1:18000', 'fixture', 'hermes-personal')
        stream = BytesIO(body)
        error = HTTPError('fixture', status, '', {}, stream)
        try:
            with patch.object(remote.opener, 'open', side_effect=error) as request:
                with self.assertRaises(Denied) as caught:
                    remote.request('POST', '/conclusions', {'conclusions': []})
                self.assertEqual(request.call_count, 1)
            return str(caught.exception), stream.tell()
        finally:
            error.close()

    def test_embedding_validation_reports_counts_without_private_details(self):
        body = json.dumps({'detail': [{'loc': ['body', 'conclusions', 0], 'type': 'value_error',
            'msg': 'Value error, Content exceeds maximum embedding token limit of 512 (got 531 tokens)',
            'input': 'SECRET-NOTE', 'ctx': {'error': 'SECRET-CONTEXT'}}]}).encode()
        message, _ = self.validation_failure(body)
        self.assertIn('body.conclusions.0 (value_error): embedding token limit 512, actual 531 tokens', message)
        self.assertNotIn('SECRET', message)

    def test_validation_rejects_reflected_content_and_malformed_bodies(self):
        for detail in (
            [{'loc': ['body', 'conclusions', 0, 'content'], 'type': 'string_type', 'msg': 'SECRET-NOTE'}],
            [{'loc': ['body', 'SECRET-FIELD'], 'type': 'value_error', 'msg': 'SECRET-NOTE'}],
            [{'loc': ['body'], 'type': 'SECRET-TYPE', 'msg': 'SECRET-NOTE'}],
            [{'loc': ['body'], 'type': [], 'msg': 'SECRET-NOTE'}],
            'SECRET-NOTE',
        ):
            with self.subTest(detail=detail):
                message, _ = self.validation_failure(json.dumps({'detail': detail}).encode())
                self.assertNotIn('SECRET', message)
        message, _ = self.validation_failure(b'not json SECRET-NOTE')
        self.assertNotIn('Validation:', message)
        message, consumed = self.validation_failure(b' ' * 65537)
        self.assertNotIn('Validation:', message)
        self.assertEqual(consumed, 65536)

    def test_non_validation_error_does_not_read_or_expose_body(self):
        message, consumed = self.validation_failure(b'SECRET-NOTE', status=403)
        self.assertEqual(message, 'Honcho REST request denied or failed (HTTP 403); no credential or transport fallback was attempted.')
        self.assertEqual(consumed, 0)

    def test_ambiguous_append_is_not_retried_and_readback_is_read_only(self):
        self.remote.fail_append = True
        request = {'method': 'tools/call', 'params': {'name': 'publish_verified', 'arguments': {
            'scope': self.scope, 'candidate': 'source', 'checks': 'passed',
            'verification': 'independent verification', 'conclusion': 'synthetic test'}}}
        self.assertTrue(dispatch(request, self.scope, self.remote)['isError'])
        self.assertEqual(len([1 for _, path, _ in self.remote.calls if path == '/conclusions']), 1)
        dispatch({'method': 'tools/call', 'params': {'name': 'readback', 'arguments': {'scope': self.scope}}}, self.scope, self.remote)
        self.assertEqual(len([1 for _, path, _ in self.remote.calls if path == '/conclusions']), 1)
        self.assertEqual(self.remote.calls[-1][2]['filters']['session_id'], self.scope['session_id'])

    def test_rbw_fallback_checks_unlocked_and_strips_tty(self):
        with tempfile.TemporaryDirectory() as directory:
            missing_cfg = Path(directory) / 'missing.json'
            with patch.dict(os.environ, {'RBW_TTY': '/dev/pts/77'}, clear=False), \
                    patch('rest.shutil.which', return_value='/usr/bin/rbw'), \
                    patch('rest.subprocess.run', return_value=subprocess.CompletedProcess(['rbw', 'unlocked'], 1)) as run_mock, \
                    patch('rest.subprocess.check_output') as check_mock:
                with self.assertRaises(Denied):
                    resolve_connection(env={}, config_path=missing_cfg)
                check_mock.assert_not_called()
                self.assertEqual(run_mock.call_args.kwargs['stdin'], subprocess.DEVNULL)
                self.assertEqual(run_mock.call_args.kwargs['stderr'], subprocess.DEVNULL)
                self.assertNotIn('RBW_TTY', run_mock.call_args.kwargs['env'])
                self.assertLessEqual(run_mock.call_args.kwargs['timeout'], 10)

            with patch.dict(os.environ, {'RBW_TTY': '/dev/pts/77'}, clear=False), \
                    patch('rest.shutil.which', return_value='/usr/bin/rbw'), \
                    patch('rest.subprocess.run', side_effect=subprocess.TimeoutExpired(['rbw', 'unlocked'], 3)):
                with self.assertRaises(Denied):
                    resolve_connection(env={}, config_path=missing_cfg)

            with patch.dict(os.environ, {'RBW_TTY': '/dev/pts/77'}, clear=False), \
                    patch('rest.shutil.which', return_value='/usr/bin/rbw'), \
                    patch('rest.subprocess.run', return_value=subprocess.CompletedProcess(['rbw', 'unlocked'], 0)) as run_mock, \
                    patch('rest.subprocess.check_output', return_value=b'rbw-secret\n') as check_mock:
                url, key, workspace = resolve_connection(env={}, config_path=missing_cfg)
                self.assertEqual(key, 'rbw-secret')
                self.assertEqual(workspace, 'hermes-personal')
                self.assertEqual(url, 'http://100.64.0.16:18000')
                self.assertEqual(check_mock.call_args.args[0], ['/usr/bin/rbw', 'get', 'Honcho Codex'])
                self.assertEqual(check_mock.call_args.kwargs['stdin'], subprocess.DEVNULL)
                self.assertEqual(check_mock.call_args.kwargs['stderr'], subprocess.DEVNULL)
                self.assertNotIn('RBW_TTY', check_mock.call_args.kwargs['env'])
                self.assertLessEqual(check_mock.call_args.kwargs['timeout'], 10)


if __name__ == '__main__':
    unittest.main()
