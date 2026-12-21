import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(path, name='validate_module'):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def completed(returncode=0, stdout='', stderr=''):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class _Temp:
    """Fake context manager yielding a fixed string path."""

    def __init__(self, path):
        self.path = path

    def __enter__(self):
        return self.path

    def __exit__(self, *exc):
        return False


class RunTests(unittest.TestCase):
    def setUp(self):
        self.validate = load(ROOT / 'validate.py')

    def test_run_returns_true_on_zero_exit(self):
        with patch.object(self.validate.subprocess, 'run', return_value=completed(0)) as run:
            self.assertTrue(self.validate.run(['check']))
        self.assertEqual(run.call_args.kwargs['cwd'], self.validate.ROOT)
        self.assertIsNone(run.call_args.kwargs['env'])

    def test_run_returns_false_on_nonzero_exit(self):
        with patch.object(self.validate.subprocess, 'run', return_value=completed(1)):
            self.assertFalse(self.validate.run(['check']))

    def test_run_returns_false_on_oserror(self):
        with patch.object(self.validate.subprocess, 'run', side_effect=OSError('missing binary')), \
                patch.object(sys, 'stderr', io.StringIO()):
            self.assertFalse(self.validate.run(['missing']))


class ValidateCheckTests(unittest.TestCase):
    def setUp(self):
        self.validate = load(ROOT / 'validate.py')

    def test_stow_builds_both_commands_and_combines_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'target')
            with patch.object(self.validate.tempfile, 'TemporaryDirectory', return_value=_Temp(target)), \
                    patch.object(self.validate, 'run', side_effect=[True, True]) as run:
                self.assertTrue(self.validate.validate('stow'))
            self.assertEqual(run.call_count, 2)
            first, second = run.call_args_list
            self.assertEqual(first.args[0], [
                'stow', '--simulate', '--dir', str(self.validate.ROOT), '--target', target,
                'openclaude', 'claude-skills', 'codex-skills', 'git', 'kimi', 'zshrc'])
            self.assertEqual(first.kwargs['cwd'], target)
            self.assertEqual(first.kwargs['env']['HOME'], target)
            self.assertEqual(second.args[0], [
                'stow', '--simulate', '--no-folding', '--dir', str(self.validate.ROOT),
                '--target', target, 'agy', 'factory', 'herdr-app', 'pi', 'rbw'])
            self.assertEqual(second.kwargs['cwd'], target)
            self.assertEqual(second.kwargs['env']['HOME'], target)

    def test_stow_short_circuits_on_first_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, 'target')
            with patch.object(self.validate.tempfile, 'TemporaryDirectory', return_value=_Temp(target)), \
                    patch.object(self.validate, 'run', return_value=False) as run:
                self.assertFalse(self.validate.validate('stow'))
            self.assertEqual(run.call_count, 1)

    def test_lua_runs_stylua(self):
        with patch.object(self.validate, 'run', return_value=True) as run:
            self.assertTrue(self.validate.validate('lua'))
        self.assertEqual(run.call_args.args[0], ['stylua', '--check', '.'])

    def test_claude_no_mods_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(self.validate, 'ROOT', Path(tmp)), \
                    patch.object(self.validate, 'run') as run:
                self.assertFalse(self.validate.validate('claude'))
            run.assert_not_called()

    def test_claude_validates_and_tests_each_mod(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('mod-a', 'mod-b'):
                plugin = root / 'claude-mods' / name / '.claude-plugin'
                plugin.mkdir(parents=True)
                (plugin / 'plugin.json').write_text('{}')
            with patch.object(self.validate, 'ROOT', root), \
                    patch.object(self.validate, 'run', return_value=True) as run:
                self.assertTrue(self.validate.validate('claude'))
            self.assertEqual([c.args[0] for c in run.call_args_list], [
                ['claude', 'plugin', 'validate', 'claude-mods/mod-a'],
                ['claude', 'plugin', 'test', 'claude-mods/mod-a'],
                ['claude', 'plugin', 'validate', 'claude-mods/mod-b'],
                ['claude', 'plugin', 'test', 'claude-mods/mod-b'],
            ])

    def test_claude_fails_if_any_mod_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / 'claude-mods' / 'mod-a' / '.claude-plugin'
            plugin.mkdir(parents=True)
            (plugin / 'plugin.json').write_text('{}')
            with patch.object(self.validate, 'ROOT', root), \
                    patch.object(self.validate, 'run', side_effect=[True, False]) as run:
                self.assertFalse(self.validate.validate('claude'))
            self.assertEqual(run.call_count, 2)

    def test_herdr_sets_config_path(self):
        with patch.object(self.validate, 'run', return_value=True) as run:
            self.assertTrue(self.validate.validate('herdr'))
        self.assertEqual(run.call_args.args[0], ['herdr', 'config', 'check'])
        self.assertEqual(run.call_args.kwargs['env']['HERDR_CONFIG_PATH'],
                         str(self.validate.ROOT / 'herdr/.config/herdr/config.toml'))

    def test_skills_passes_valid_skills_and_relative_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_skill = root / 'codex-skills/.agents/skills/sample-skill'
            codex_skill.mkdir(parents=True)
            (codex_skill / 'SKILL.md').write_text(
                '---\nname: sample-skill\ndescription: Use when testing valid skills.\n---\n'
                'Follow normal conventions.\n',
                encoding='utf-8',
            )
            claude_skills_dir = root / 'claude-skills/.claude/skills'
            claude_skills_dir.mkdir(parents=True)
            (claude_skills_dir / 'sample-skill').symlink_to('../../../codex-skills/.agents/skills/sample-skill')
            with patch.object(self.validate, 'ROOT', root), patch('sys.stdout', io.StringIO()):
                self.assertTrue(self.validate.validate('skills'))

    def test_skills_fails_on_broken_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_skill = root / 'codex-skills/.agents/skills/sample-skill'
            codex_skill.mkdir(parents=True)
            (codex_skill / 'SKILL.md').write_text(
                '---\nname: sample-skill\ndescription: Use when testing valid skills.\n---\n',
                encoding='utf-8',
            )
            claude_skills_dir = root / 'claude-skills/.claude/skills'
            claude_skills_dir.mkdir(parents=True)
            (claude_skills_dir / 'broken-skill').symlink_to('../../../codex-skills/.agents/skills/does-not-exist')
            with patch.object(self.validate, 'ROOT', root), patch('sys.stderr', io.StringIO()):
                self.assertFalse(self.validate.validate('skills'))

    def test_skills_fails_on_tier1_static_finding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codex_skill = root / 'codex-skills/.agents/skills/bad-skill'
            codex_skill.mkdir(parents=True)
            (codex_skill / 'SKILL.md').write_text(
                '---\nname: bad-skill\ndescription: Use when testing machine paths.\n---\n'
                'Read /home/developer/secret.txt first.\n',
                encoding='utf-8',
            )
            claude_skill = root / 'claude-skills/.claude/skills/ok-skill'
            claude_skill.mkdir(parents=True)
            (claude_skill / 'SKILL.md').write_text(
                '---\nname: ok-skill\ndescription: Use when testing ok skill.\n---\n',
                encoding='utf-8',
            )
            with patch.object(self.validate, 'ROOT', root), patch('sys.stderr', io.StringIO()):
                self.assertFalse(self.validate.validate('skills'))


class MainTests(unittest.TestCase):
    def setUp(self):
        self.validate = load(ROOT / 'validate.py')

    def test_unknown_check_exits_with_error(self):
        with patch.object(sys, 'argv', ['validate.py', 'bogus']), patch('sys.stderr', io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                self.validate.main()
            self.assertEqual(ctx.exception.code, 2)

    def test_main_returns_one_when_a_check_fails(self):
        with patch.object(sys, 'argv', ['validate.py', 'stow']), \
                patch.object(self.validate, 'validate', return_value=False) as validate, \
                patch('sys.stderr', io.StringIO()):
            self.assertEqual(self.validate.main(), 1)
        validate.assert_called_once_with('stow')

    def test_main_runs_all_checks_in_order(self):
        with patch.object(sys, 'argv', ['validate.py']), \
                patch.object(self.validate.shutil, 'which', return_value='/usr/bin/tool'), \
                patch.object(self.validate, 'validate', return_value=True) as validate:
            self.assertEqual(self.validate.main(), 0)
        self.assertEqual([c.args[0] for c in validate.call_args_list], list(self.validate.CHECKS))

    def test_main_skips_missing_binaries_on_default_run(self):
        present = {'stow': '/usr/bin/stow', 'stylua': '/usr/bin/stylua'}
        stdout = io.StringIO()
        with patch.object(sys, 'argv', ['validate.py']), \
                patch.object(self.validate.shutil, 'which', side_effect=present.get), \
                patch.object(self.validate, 'validate', return_value=True) as validate, \
                patch('sys.stdout', stdout):
            self.assertEqual(self.validate.main(), 0)
        self.assertEqual([c.args[0] for c in validate.call_args_list], ['stow', 'lua', 'skills'])
        self.assertIn('SKIP: claude', stdout.getvalue())
        self.assertIn('SKIP: herdr', stdout.getvalue())

    def test_main_fails_when_explicit_check_binary_is_missing(self):
        with patch.object(sys, 'argv', ['validate.py', 'claude']), \
                patch.object(self.validate.shutil, 'which', return_value=None), \
                patch.object(self.validate, 'validate', return_value=False) as validate, \
                patch('sys.stderr', io.StringIO()):
            self.assertEqual(self.validate.main(), 1)
        validate.assert_called_once_with('claude')

    def test_main_fails_when_all_default_checks_are_skipped(self):
        with patch.object(sys, 'argv', ['validate.py']), \
                patch.object(self.validate, 'CHECKS', ('stow', 'lua', 'claude', 'herdr')), \
                patch.object(self.validate.shutil, 'which', return_value=None), \
                patch.object(self.validate, 'validate') as validate, \
                patch('sys.stdout', io.StringIO()), \
                patch('sys.stderr', io.StringIO()):
            self.assertEqual(self.validate.main(), 1)
        validate.assert_not_called()

    def test_main_dedupes_duplicate_checks(self):
        with patch.object(sys, 'argv', ['validate.py', 'stow', 'stow', 'lua']), \
                patch.object(self.validate, 'validate', return_value=True) as validate:
            self.assertEqual(self.validate.main(), 0)
        self.assertEqual([c.args[0] for c in validate.call_args_list], ['stow', 'lua'])


if __name__ == '__main__':
    unittest.main()
