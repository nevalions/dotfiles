import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(path, name='codex_install'):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def completed(returncode=0, stdout='', stderr=''):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class EncodeTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_string(self):
        self.assertEqual(self.installer.encode('hello'), '"hello"')

    def test_bool(self):
        self.assertEqual(self.installer.encode(True), 'true')
        self.assertEqual(self.installer.encode(False), 'false')

    def test_numbers(self):
        self.assertEqual(self.installer.encode(3), '3')
        self.assertEqual(self.installer.encode(2.5), '2.5')

    def test_list(self):
        self.assertEqual(self.installer.encode([1, 'a']), '[1, "a"]')

    def test_dict(self):
        self.assertEqual(self.installer.encode({'a': 1}), '{ "a" = 1 }')

    def test_unsupported_type_raises(self):
        with self.assertRaises(ValueError):
            self.installer.encode(None)


class SerializeTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_flat(self):
        self.assertEqual(self.installer.serialize({'a': 1, 'b': 'x'}), '"a" = 1\n"b" = "x"\n')

    def test_nested_roundtrips_through_toml(self):
        data = {
            'model': {'default': 'gpt'},
            'skills': {'config': [{'name': 'beads', 'enabled': False}]},
            'n': 5,
        }
        output = self.installer.serialize(data)
        self.assertEqual(tomllib.loads(output), data)

    def test_prefix_section_roundtrips(self):
        output = self.installer.serialize({'x': 1}, ('table',))
        self.assertTrue(output.startswith('["table"]\n'))
        self.assertEqual(tomllib.loads(output), {'table': {'x': 1}})


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_recursive_merge_preserves_defaults(self):
        defaults = {'a': 1, 'nested': {'x': 1, 'y': 2}, 'keep': [1]}
        current = {'nested': {'y': 3}, 'b': 2}
        result = self.installer.merge(defaults, current)
        self.assertEqual(result, {'a': 1, 'nested': {'x': 1, 'y': 3}, 'keep': [1], 'b': 2})
        self.assertEqual(defaults, {'a': 1, 'nested': {'x': 1, 'y': 2}, 'keep': [1]})

    def test_non_dict_current_overwrites_dict_default(self):
        self.assertEqual(self.installer.merge({'nested': {'x': 1}}, {'nested': 'plain'}),
                         {'nested': 'plain'})


class IndependentHonchoTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')
        self.target = Path('/tmp/codex-target')

    def test_remote_http_is_independent(self):
        current = {
            'mcp_servers': {
                'honcho': {
                    'url': 'http://100.64.0.16:18080/mcp',
                    'http_headers_helper': 'honcho-headers',
                    'http_headers': {'X-Test': '1'},
                }
            }
        }
        self.assertTrue(self.installer.independent_honcho(current, self.target))

    def test_custom_command_is_independent(self):
        current = {'mcp_servers': {'honcho': {'command': '/opt/bin/custom-honcho-mcp'}}}
        self.assertTrue(self.installer.independent_honcho(current, self.target))

    def test_managed_command_and_launcher_are_not_independent(self):
        for cmd in ('codex-honcho-mcp', str(self.target / '.local/bin/codex-honcho-mcp')):
            with self.subTest(command=cmd):
                current = {'mcp_servers': {'honcho': {'command': cmd}}}
                self.assertFalse(self.installer.independent_honcho(current, self.target))

    def test_absent_empty_and_malformed_tables_are_not_independent(self):
        for current in (
            {},
            {'mcp_servers': {}},
            {'mcp_servers': {'honcho': {}}},
            {'mcp_servers': 'invalid'},
            {'mcp_servers': {'honcho': 'invalid'}},
        ):
            with self.subTest(current=current):
                self.assertFalse(self.installer.independent_honcho(current, self.target))


class BackupConfigTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_backup_copies_with_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / 'config.toml'
            source.write_text('secret\n')
            directory = base / 'backups'
            backup = self.installer.backup_config(source, directory, 'config.toml')
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_text(), 'secret\n')
            self.assertEqual(backup.parent, directory)
            self.assertTrue(backup.name.startswith('config.toml.'))
            self.assertEqual(backup.stat().st_mode & 0o077, 0)
            self.assertEqual(directory.stat().st_mode & 0o077, 0)


class PruneEmptyDirectoriesTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_removes_empty_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'a/b/c').mkdir(parents=True)
            self.installer.prune_empty_directories(base / 'a')
            self.assertFalse((base / 'a').exists())

    def test_preserves_nonempty(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / 'a').mkdir()
            (base / 'a/keep').write_text('x')
            self.installer.prune_empty_directories(base / 'a')
            self.assertTrue((base / 'a').exists())

    def test_skips_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / 'real'
            real.mkdir()
            link = base / 'link'
            link.symlink_to(real, target_is_directory=True)
            self.installer.prune_empty_directories(link)
            self.assertTrue(real.exists())
            self.assertTrue(link.is_symlink())

    def test_skips_regular_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / 'file'
            path.write_text('x')
            self.installer.prune_empty_directories(path)
            self.assertTrue(path.exists())


class ValidateAgentsDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.installer = load(ROOT / 'codex/install.py')

    def test_missing_path_is_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.installer.validate_agents_directory(base / 'nope', base / 'source')

    def test_symlink_to_source_is_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / 'source'
            source.mkdir()
            (source / 'a.toml').write_text('x')
            link = base / 'agents'
            link.symlink_to(source, target_is_directory=True)
            self.installer.validate_agents_directory(link, source)

    def test_symlink_elsewhere_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / 'source'
            source.mkdir()
            other = base / 'other'
            other.mkdir()
            link = base / 'agents'
            link.symlink_to(other, target_is_directory=True)
            with self.assertRaises(ValueError):
                self.installer.validate_agents_directory(link, source)

    def test_existing_file_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            path = base / 'agents'
            path.write_text('x')
            with self.assertRaises(ValueError):
                self.installer.validate_agents_directory(path, base / 'source')

    def test_regular_child_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / 'source'
            source.mkdir()
            (source / 'a.toml').write_text('x')
            agents = base / 'agents'
            agents.mkdir()
            (agents / 'a.toml').write_text('local')
            with self.assertRaises(ValueError):
                self.installer.validate_agents_directory(agents, source)

    def test_child_symlink_elsewhere_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / 'source'
            source.mkdir()
            (source / 'a.toml').write_text('x')
            other = base / 'other.toml'
            other.write_text('y')
            agents = base / 'agents'
            agents.mkdir()
            (agents / 'a.toml').symlink_to(other)
            with self.assertRaises(ValueError):
                self.installer.validate_agents_directory(agents, source)


class InstallMainCheckTests(unittest.TestCase):
    def copy_package(self, tmp):
        repo = Path(tmp) / 'repo'
        shutil.copytree(ROOT / 'codex', repo / 'codex', symlinks=True)
        generated = repo / 'codex/.codex/config.toml'
        if generated.exists() or generated.is_symlink():
            generated.unlink()
        return repo

    @staticmethod
    def run_main(installer, *args):
        with patch.object(sys, 'argv', ['codex-install', *args]):
            return installer.main()

    def test_check_mode_exits_zero_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_ok')
            target = Path(tmp) / 'target'
            with patch.object(installer.subprocess, 'run', return_value=completed(0)), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
                self.assertEqual(ctx.exception.code, 0)
            self.assertFalse(target.exists())
            self.assertFalse((repo / 'codex/.codex/config.toml').exists())

    def test_check_mode_reports_stow_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_conflict')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('model = "local"\n')
            runs = [completed(0), completed(1, stderr='conflict: config.toml\n'), completed(0)]
            with patch.object(installer.subprocess, 'run', side_effect=runs), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
                self.assertEqual(ctx.exception.code, 1)

    def test_foreign_config_symlink_errors_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_foreign_cfg')
            base = Path(tmp)
            target = base / 'target'
            (target / '.codex').mkdir(parents=True)
            other = base / 'other.toml'
            other.write_text('model = "x"\n')
            (target / '.codex/config.toml').symlink_to(other)
            with patch.object(installer.subprocess, 'run') as run, \
                    patch.dict(os.environ, {'CODEX_HOME': ''}), \
                    patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--skip-plugins')
                self.assertEqual(ctx.exception.code, 2)
            run.assert_not_called()

    def test_foreign_agents_symlink_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_foreign_agents')
            base = Path(tmp)
            target = base / 'target'
            (target / '.codex').mkdir(parents=True)
            other = base / 'other'
            other.mkdir()
            (target / '.codex/agents').symlink_to(other, target_is_directory=True)
            with patch.object(installer.subprocess, 'run') as run, \
                    patch.dict(os.environ, {'CODEX_HOME': ''}), \
                    patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--skip-plugins')
                self.assertEqual(ctx.exception.code, 2)
            run.assert_not_called()

    def test_codex_home_conflict_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_home_conflict')
            target = Path(tmp) / 'target'
            with patch.object(installer.subprocess, 'run') as run, \
                    patch.dict(os.environ, {'CODEX_HOME': '/somewhere/else'}), \
                    patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--skip-plugins')
                self.assertEqual(ctx.exception.code, 2)
            run.assert_not_called()

    def test_check_mode_skips_honcho_for_remote_http_and_preserves_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_remote_honcho')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            config_text = (
                'model = "local"\n'
                '[mcp_servers.honcho]\n'
                'url = "http://100.64.0.16:18080/mcp"\n'
                'http_headers_helper = "honcho-headers"\n'
                '[mcp_servers.honcho.http_headers]\n'
                'Authorization = "Bearer test-token"\n'
            )
            live = target / '.codex/config.toml'
            live.write_text(config_text)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            stdout = io.StringIO()
            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', stdout):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
                self.assertEqual(ctx.exception.code, 0)
            self.assertFalse(any('honcho/install.py' in str(part) for cmd in calls for part in cmd))
            self.assertIn('honcho: independently managed server preserved (skipping stdio shim)', stdout.getvalue())
            self.assertEqual(live.read_text(), config_text)

    def test_check_mode_skips_honcho_for_custom_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_custom_honcho')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            config_text = (
                '[mcp_servers.honcho]\n'
                'command = "/opt/bin/custom-honcho-mcp"\n'
                'args = ["--custom"]\n'
            )
            live = target / '.codex/config.toml'
            live.write_text(config_text)
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            stdout = io.StringIO()
            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', stdout):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
                self.assertEqual(ctx.exception.code, 0)
            self.assertFalse(any('honcho/install.py' in str(part) for cmd in calls for part in cmd))
            self.assertIn('honcho: independently managed server preserved (skipping stdio shim)', stdout.getvalue())
            self.assertEqual(live.read_text(), config_text)

    def test_check_mode_invokes_honcho_when_absent_or_managed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / 'target'
            launcher = str(target.resolve() / '.local/bin/codex-honcho-mcp')
            cases = [
                ('missing_file', None),
                ('absent_table', 'model = "local"\n'),
                ('empty_table', '[mcp_servers.honcho]\n'),
                ('bare_command', '[mcp_servers.honcho]\ncommand = "codex-honcho-mcp"\n'),
                ('launcher_command', f'[mcp_servers.honcho]\ncommand = "{launcher}"\n'),
            ]
            for name, content in cases:
                with self.subTest(case=name):
                    case_dir = base / name
                    repo = self.copy_package(case_dir)
                    installer = load(repo / 'codex/install.py', name=f'codex_install_check_{name}')
                    case_target = case_dir / 'target' if name != 'launcher_command' else target
                    live = case_target / '.codex/config.toml'
                    if content is not None:
                        live.parent.mkdir(parents=True, exist_ok=True)
                        live.write_text(content)
                    calls = []

                    def fake_run(cmd, **kwargs):
                        calls.append(cmd)
                        return completed(0)

                    with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                            patch.dict(os.environ, {'HOME': str(case_target), 'CODEX_HOME': ''}), \
                            patch('sys.stdout', io.StringIO()):
                        with self.assertRaises(SystemExit) as ctx:
                            self.run_main(installer, '--target', str(case_target), '--check', '--skip-plugins')
                        self.assertEqual(ctx.exception.code, 0)
                    honcho_calls = [cmd for cmd in calls if any('honcho/install.py' in str(part) for part in cmd)]
                    self.assertEqual(len(honcho_calls), 1)
                    self.assertIn('--check', honcho_calls[0])

    def test_check_mode_malformed_toml_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_bad_toml')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('[mcp_servers.honcho\nurl = "broken"\n')
            with patch.object(installer.subprocess, 'run') as run, \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}):
                with self.assertRaises(tomllib.TOMLDecodeError):
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
            run.assert_not_called()

    def test_check_mode_non_dict_honcho_does_not_skip_honcho(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_check_nondict_honcho')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('[mcp_servers]\nhoncho = "invalid"\n')
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--check', '--skip-plugins')
                self.assertEqual(ctx.exception.code, 0)
            self.assertTrue(any('honcho/install.py' in str(part) for cmd in calls for part in cmd))

    def test_honcho_installer_check_still_exits_two_for_remote_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text(
                '[mcp_servers.honcho]\n'
                'url = "http://100.64.0.16:18080/mcp"\n'
                'http_headers_helper = "honcho-headers"\n'
                '[mcp_servers.honcho.http_headers]\n'
                'Authorization = "Bearer test-token"\n'
            )
            result = subprocess.run(
                [sys.executable, str(repo / 'codex/honcho/install.py'), '--target', str(target), '--check'],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn('An independently managed Honcho server exists; preserved.', result.stderr)


class InstallMainApplyTests(unittest.TestCase):
    def copy_package(self, tmp):
        repo = Path(tmp) / 'repo'
        shutil.copytree(ROOT / 'codex', repo / 'codex', symlinks=True)
        generated = repo / 'codex/.codex/config.toml'
        if generated.exists() or generated.is_symlink():
            generated.unlink()
        return repo

    @staticmethod
    def run_main(installer, *args):
        with patch.object(sys, 'argv', ['codex-install', *args]):
            return installer.main()

    def test_apply_generates_config_and_backs_up_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_apply')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('model = "local"\n')
            source = repo / 'codex/.codex/config.toml'
            with patch.object(installer.subprocess, 'run', return_value=completed(0)), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}):
                self.run_main(installer, '--target', str(target), '--skip-plugins')
            data = tomllib.loads(source.read_text())
            self.assertEqual(data['model'], 'local')
            self.assertEqual(data['approval_policy'], 'on-request')
            backups = list((target / '.codex/backups').iterdir())
            self.assertEqual(len(backups), 1)
            self.assertTrue(backups[0].name.startswith('config.toml.'))
            self.assertEqual(backups[0].read_text(), 'model = "local"\n')
            self.assertFalse((target / '.codex/config.toml').exists())

    def test_recover_generated_config_regenerates_and_backs_up_both(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_recover')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('model = "recovered"\n')
            source = repo / 'codex/.codex/config.toml'
            source.write_text('stale = true\n')
            with patch.object(installer.subprocess, 'run', return_value=completed(0)), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}):
                self.run_main(installer, '--target', str(target), '--skip-plugins', '--recover-generated-config')
            self.assertEqual(tomllib.loads(source.read_text())['model'], 'recovered')
            names = sorted(p.name for p in (target / '.codex/backups').iterdir())
            self.assertEqual(len(names), 2)
            self.assertTrue(any(n.startswith('config.generated.toml.') for n in names))
            self.assertTrue(any(n.startswith('config.toml.') and 'generated' not in n for n in names))

    def test_stale_source_without_recover_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_stale')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('model = "x"\n')
            source = repo / 'codex/.codex/config.toml'
            source.write_text('stale = true\n')
            with patch.object(installer.subprocess, 'run', return_value=completed(0)), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--skip-plugins')
                self.assertEqual(ctx.exception.code, 2)
            self.assertEqual(source.read_text(), 'stale = true\n')

    def test_recover_requires_existing_regular_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_recover_req')
            target = Path(tmp) / 'target'
            source = repo / 'codex/.codex/config.toml'
            source.write_text('stale = true\n')
            with patch.object(installer.subprocess, 'run', return_value=completed(0)), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stderr', io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    self.run_main(installer, '--target', str(target), '--skip-plugins', '--recover-generated-config')
                self.assertEqual(ctx.exception.code, 2)

    def test_apply_preserves_remote_http_honcho_and_skips_honcho_installer(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_apply_remote_honcho')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            config_text = (
                'model = "local"\n'
                '[mcp_servers.honcho]\n'
                'url = "http://100.64.0.16:18080/mcp"\n'
                'http_headers_helper = "honcho-headers"\n'
                '[mcp_servers.honcho.http_headers]\n'
                'Authorization = "Bearer test-token"\n'
            )
            (target / '.codex/config.toml').write_text(config_text)
            source = repo / 'codex/.codex/config.toml'
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            stdout = io.StringIO()
            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', stdout):
                self.run_main(installer, '--target', str(target), '--skip-plugins')
            self.assertFalse(any('honcho/install.py' in str(part) for cmd in calls for part in cmd))
            self.assertEqual(stdout.getvalue().count('honcho: independently managed server preserved (skipping stdio shim)'), 1)
            data = tomllib.loads(source.read_text())
            self.assertEqual(data['model'], 'local')
            self.assertEqual(data['approval_policy'], 'on-request')
            self.assertEqual(
                data['mcp_servers']['honcho'],
                {
                    'url': 'http://100.64.0.16:18080/mcp',
                    'http_headers_helper': 'honcho-headers',
                    'http_headers': {'Authorization': 'Bearer test-token'},
                },
            )
            backups = list((target / '.codex/backups').iterdir())
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(), config_text)

    def test_apply_preserves_custom_command_honcho_and_skips_honcho_installer(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_apply_custom_honcho')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text(
                '[mcp_servers.honcho]\n'
                'command = "/opt/bin/custom-honcho-mcp"\n'
                'args = ["--custom"]\n'
            )
            source = repo / 'codex/.codex/config.toml'
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', io.StringIO()):
                self.run_main(installer, '--target', str(target), '--skip-plugins')
            self.assertFalse(any('honcho/install.py' in str(part) for cmd in calls for part in cmd))
            data = tomllib.loads(source.read_text())
            self.assertEqual(
                data['mcp_servers']['honcho'],
                {'command': '/opt/bin/custom-honcho-mcp', 'args': ['--custom']},
            )

    def test_apply_invokes_honcho_installer_when_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.copy_package(tmp)
            installer = load(repo / 'codex/install.py', name='codex_install_apply_honcho_default')
            target = Path(tmp) / 'target'
            (target / '.codex').mkdir(parents=True)
            (target / '.codex/config.toml').write_text('model = "local"\n')
            calls = []

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                return completed(0)

            with patch.object(installer.subprocess, 'run', side_effect=fake_run), \
                    patch.dict(os.environ, {'HOME': str(target), 'CODEX_HOME': ''}), \
                    patch('sys.stdout', io.StringIO()):
                self.run_main(installer, '--target', str(target), '--skip-plugins')
            honcho_calls = [cmd for cmd in calls if any('honcho/install.py' in str(part) for part in cmd)]
            self.assertEqual(len(honcho_calls), 2)
            self.assertIn('--check', honcho_calls[0])
            self.assertNotIn('--check', honcho_calls[1])


if __name__ == '__main__':
    unittest.main()
