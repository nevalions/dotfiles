import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(path, name='codex_mcp_env'):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def completed(stdout='', returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, '')


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.module = load(ROOT / 'codex/.local/bin/codex-mcp-env')

    def test_too_few_args_exits_with_usage(self):
        with patch.object(sys, 'argv', ['codex-mcp-env']), patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code,
                             'usage: codex-mcp-env <perplexity|forgejo> <command> [args...]')

    def test_unknown_server_exits_with_usage(self):
        with patch.object(sys, 'argv', ['codex-mcp-env', 'other', 'cmd']), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code,
                             'usage: codex-mcp-env <perplexity|forgejo> <command> [args...]')


class McpEnvTests(unittest.TestCase):
    def setUp(self):
        self.module = load(ROOT / 'codex/.local/bin/codex-mcp-env')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)

    def write_claude_json(self, payload):
        (self.home / '.claude.json').write_text(json.dumps(payload))

    def test_perplexity_env_present_execs(self):
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': 'k'}, clear=False), \
                patch.object(self.module.os, 'execvpe') as execvpe:
            self.module.main()
        command, args, env = execvpe.call_args.args
        self.assertEqual(command, 'npx')
        self.assertEqual(args, ['npx', '-y', 'x'])
        self.assertEqual(env['PERPLEXITY_API_KEY'], 'k')

    def test_perplexity_falls_back_to_claude_json(self):
        self.write_claude_json({'mcpServers': {'perplexity': {'env': {'PERPLEXITY_API_KEY': 'fallback-key'}}}})
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': '', 'MISSING': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch.object(self.module.os, 'execvpe') as execvpe:
            self.module.main()
        self.assertEqual(execvpe.call_args.args[2]['PERPLEXITY_API_KEY'], 'fallback-key')

    def test_missing_key_exits(self):
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': '', 'MISSING': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code, 'Missing MCP environment variables: PERPLEXITY_API_KEY')

    def test_malformed_claude_json_falls_back_to_missing(self):
        (self.home / '.claude.json').write_text('not json')
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': '', 'MISSING': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code, 'Missing MCP environment variables: PERPLEXITY_API_KEY')

    def test_non_string_fallback_ignored(self):
        self.write_claude_json({'mcpServers': {'perplexity': {'env': {'PERPLEXITY_API_KEY': 123}}}})
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': '', 'MISSING': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code, 'Missing MCP environment variables: PERPLEXITY_API_KEY')

    def test_empty_substitution_does_not_set_key(self):
        self.write_claude_json({'mcpServers': {'perplexity': {'env': {'PERPLEXITY_API_KEY': '${MISSING}'}}}})
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': '', 'MISSING': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code, 'Missing MCP environment variables: PERPLEXITY_API_KEY')

    def test_env_var_substitution_in_fallback(self):
        self.write_claude_json({'mcpServers': {'forgejo': {'env': {
            'FORGEJO_TOKEN': 'tok',
            'FORGEJO_URL': 'https://${HOST}/x',
        }}}})
        argv = ['codex-mcp-env', 'forgejo', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'HOST': 'example.com', 'FORGEJO_TOKEN': '', 'FORGEJO_URL': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch.object(self.module.os, 'execvpe') as execvpe:
            self.module.main()
        env = execvpe.call_args.args[2]
        self.assertEqual(env['FORGEJO_URL'], 'https://example.com/x')
        self.assertEqual(env['FORGEJO_TOKEN'], 'tok')

    def test_forgejo_token_from_rbw(self):
        argv = ['codex-mcp-env', 'forgejo', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'FORGEJO_URL': 'https://git.example.com', 'FORGEJO_TOKEN': '', 'RBW_TTY': '/dev/pts/1'}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch.object(self.module.subprocess, 'run', side_effect=[completed('', 0), completed('rbw-token\n', 0)]) as run_mock, \
                patch.object(self.module.os, 'execvpe') as execvpe:
            self.module.main()
        env = execvpe.call_args.args[2]
        self.assertEqual(env['FORGEJO_TOKEN'], 'rbw-token')
        self.assertEqual(env['FORGEJO_URL'], 'https://git.example.com')
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(run_mock.call_args_list[0].args[0], ['rbw', 'unlocked'])
        self.assertEqual(run_mock.call_args_list[1].args[0], ['rbw', 'get', 'Forgejo token (claude-mcp)'])
        for call in run_mock.call_args_list:
            self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('RBW_TTY', call.kwargs['env'])
            self.assertLessEqual(call.kwargs['timeout'], 10)
        self.assertEqual(run_mock.call_args_list[0].kwargs['stderr'], subprocess.DEVNULL)

    def test_forgejo_url_from_rbw_when_invalid(self):
        argv = ['codex-mcp-env', 'forgejo', 'npx', '-y', 'x']
        admin = json.dumps({'data': {'uris': [{'uri': 'https://git.example.com'}]}})
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'FORGEJO_TOKEN': 'tok', 'FORGEJO_URL': '', 'RBW_TTY': '/dev/pts/1'}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch.object(self.module.subprocess, 'run', side_effect=[completed('', 0), completed(admin + '\n', 0)]) as run_mock, \
                patch.object(self.module.os, 'execvpe') as execvpe:
            self.module.main()
        env = execvpe.call_args.args[2]
        self.assertEqual(env['FORGEJO_URL'], 'https://git.example.com')
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(run_mock.call_args_list[0].args[0], ['rbw', 'unlocked'])
        self.assertEqual(run_mock.call_args_list[1].args[0], ['rbw', 'get', 'Forgejo admin', '--raw'])
        for call in run_mock.call_args_list:
            self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)
            self.assertNotIn('RBW_TTY', call.kwargs['env'])
            self.assertLessEqual(call.kwargs['timeout'], 10)

    def test_forgejo_locked_vault_exits_without_rbw_get(self):
        for env_overrides, expected_msg in (
            ({'FORGEJO_URL': 'https://git.example.com', 'FORGEJO_TOKEN': ''}, 'Cannot load Forgejo MCP token'),
            ({'FORGEJO_TOKEN': 'tok', 'FORGEJO_URL': ''}, 'Cannot load Forgejo URL'),
        ):
            with self.subTest(expected_msg=expected_msg):
                argv = ['codex-mcp-env', 'forgejo', 'npx', '-y', 'x']
                with patch.object(sys, 'argv', argv), \
                        patch.dict(os.environ, env_overrides, clear=False), \
                        patch.object(self.module.Path, 'home', return_value=self.home), \
                        patch.object(self.module.subprocess, 'run', return_value=completed('', 1)) as run_mock, \
                        patch('sys.stderr', io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        self.module.main()
                    self.assertIn(expected_msg, str(ctx.exception.code))
                    self.assertEqual(run_mock.call_count, 1)
                    self.assertEqual(run_mock.call_args.args[0], ['rbw', 'unlocked'])

    def test_forgejo_rbw_failure_exits(self):
        argv = ['codex-mcp-env', 'forgejo', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'FORGEJO_URL': 'https://git.example.com', 'FORGEJO_TOKEN': ''}, clear=False), \
                patch.object(self.module.Path, 'home', return_value=self.home), \
                patch.object(self.module.subprocess, 'run', side_effect=OSError('no rbw')), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertIn('Cannot load Forgejo MCP token', str(ctx.exception.code))

    def test_exec_failure_exits(self):
        argv = ['codex-mcp-env', 'perplexity', 'npx', '-y', 'x']
        with patch.object(sys, 'argv', argv), \
                patch.dict(os.environ, {'PERPLEXITY_API_KEY': 'k'}, clear=False), \
                patch.object(self.module.os, 'execvpe', side_effect=OSError('missing')), \
                patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.module.main()
            self.assertEqual(ctx.exception.code, 'Cannot start MCP executable: npx')


if __name__ == '__main__':
    unittest.main()
