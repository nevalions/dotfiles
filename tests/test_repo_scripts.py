import dataclasses
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
STOP_STACKS = ROOT / 'herdr/.config/herdr/scripts/stop-stacks.sh'
Q_QUIT = ROOT / 'hermes/.hermes/plugins/q-quit/__init__.py'


class StopStacksTests(unittest.TestCase):
    """Cover herdr/.config/herdr/scripts/stop-stacks.sh."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.code = base / 'code'
        self.code.mkdir()
        self.log = base / 'bin.log'
        self.bindir = base / 'bin'
        self.bindir.mkdir()
        (self.bindir / 'docker').write_text(
            '#!/bin/sh\n'
            f'echo "docker $*" >> "{self.log}"\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = "ps" ]; then\n'
            '    if [ "${FAKE_DOCKER_RUNNING:-0}" = "1" ]; then\n'
            '      printf "container123\\n"\n'
            '    fi\n'
            '    exit 0\n'
            '  fi\n'
            'done\n'
            'exit 0\n'
        )
        (self.bindir / 'docker').chmod(0o755)
        (self.bindir / 'herdr').write_text(
            '#!/bin/sh\n'
            f'echo "herdr $*" >> "{self.log}"\n'
            'exit 0\n'
        )
        (self.bindir / 'herdr').chmod(0o755)

    def run_script(self, args, running='0'):
        env = dict(os.environ)
        env['PATH'] = f"{self.bindir}:/usr/bin:/bin"
        env['CODE_DIR'] = str(self.code)
        env['FAKE_DOCKER_RUNNING'] = running
        return subprocess.run(
            ['bash', str(STOP_STACKS), *args],
            capture_output=True, text=True, env=env,
        )

    def log_text(self):
        return self.log.read_text() if self.log.exists() else ''

    def test_unknown_stack_exits_2(self):
        result = self.run_script(['bogus'])
        self.assertEqual(result.returncode, 2)
        self.assertIn('unknown stack: bogus', result.stderr)
        self.assertIn('expected one of: stills-bank news-writer news statsboard stream-cms all', result.stderr)
        self.assertEqual(self.log_text(), '')

    def test_dry_run_prints_would_run_and_does_not_stop(self):
        (self.code / 'stills-bank').mkdir()
        result = self.run_script(['stills-bank', '--dry-run'], running='1')
        self.assertEqual(result.returncode, 0)
        self.assertIn('would run:', result.stdout)
        self.assertIn(f'env -C {self.code / "stills-bank"} docker compose stop', result.stdout)
        self.assertIn('stopped: stills-bank', result.stdout)
        self.assertNotIn('compose stop', self.log_text())

    def test_not_running_stack_is_skipped(self):
        (self.code / 'stills-bank').mkdir()
        result = self.run_script(['stills-bank'], running='0')
        self.assertEqual(result.returncode, 0)
        self.assertIn('stopped: none', result.stdout)
        self.assertIn('already down: stills-bank', result.stdout)
        self.assertNotIn('compose stop', self.log_text())

    def test_running_stack_is_stopped(self):
        (self.code / 'stills-bank').mkdir()
        result = self.run_script(['stills-bank'], running='1')
        self.assertEqual(result.returncode, 0)
        self.assertIn('stopped: stills-bank', result.stdout)
        self.assertIn('compose stop', self.log_text())


@dataclasses.dataclass(frozen=True)
class CommandDef:
    name: str
    aliases: tuple = ()


def install_stub(registry):
    """Install a fake hermes_cli.commands module and return it."""
    pkg = types.ModuleType('hermes_cli')
    mod = types.ModuleType('hermes_cli.commands')
    mod.COMMAND_REGISTRY = registry
    mod._COMMAND_LOOKUP = {}
    pkg.commands = mod
    sys.modules['hermes_cli'] = pkg
    sys.modules['hermes_cli.commands'] = mod
    return mod


def load_qquit():
    spec = importlib.util.spec_from_file_location('q_quit', Q_QUIT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class QQuitTests(unittest.TestCase):
    """Cover hermes/.hermes/plugins/q-quit/__init__.py registry rewire."""

    def setUp(self):
        self._saved = {k: sys.modules.get(k) for k in ('hermes_cli', 'hermes_cli.commands')}

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def test_rewire_moves_alias_from_queue_to_quit(self):
        mod = install_stub([CommandDef('queue', ('q',)), CommandDef('quit', ())])
        load_qquit()
        self.assertEqual(mod.COMMAND_REGISTRY[0].aliases, ())
        self.assertIn('q', mod.COMMAND_REGISTRY[1].aliases)
        self.assertIs(mod._COMMAND_LOOKUP['q'], mod.COMMAND_REGISTRY[1])
        self.assertIs(mod._COMMAND_LOOKUP['queue'], mod.COMMAND_REGISTRY[0])
        self.assertIs(mod._COMMAND_LOOKUP['quit'], mod.COMMAND_REGISTRY[1])

    def test_rewire_returns_true_then_idempotent_false(self):
        install_stub([CommandDef('queue', ('q',))])
        plugin = load_qquit()
        mod = install_stub([CommandDef('queue', ('q',)), CommandDef('quit', ())])
        self.assertTrue(plugin._rewire())
        self.assertEqual(mod.COMMAND_REGISTRY[0].aliases, ())
        self.assertIn('q', mod.COMMAND_REGISTRY[1].aliases)
        self.assertFalse(plugin._rewire())

    def test_rewire_false_when_quit_missing(self):
        mod = install_stub([CommandDef('queue', ('q',))])
        plugin = load_qquit()
        self.assertEqual(mod.COMMAND_REGISTRY[0].aliases, ('q',))
        self.assertFalse(plugin._rewire())

    def test_rewire_false_when_quit_already_has_alias(self):
        mod = install_stub([CommandDef('queue', ('q',)), CommandDef('quit', ('q',))])
        plugin = load_qquit()
        self.assertEqual(mod.COMMAND_REGISTRY[0].aliases, ('q',))
        self.assertEqual(mod.COMMAND_REGISTRY[1].aliases, ('q',))
        self.assertFalse(plugin._rewire())

    def test_rewire_adds_alias_when_queue_missing(self):
        mod = install_stub([CommandDef('quit', ())])
        load_qquit()
        self.assertIn('q', mod.COMMAND_REGISTRY[0].aliases)
        self.assertIs(mod._COMMAND_LOOKUP['q'], mod.COMMAND_REGISTRY[0])

    def test_apply_swallows_internals_moved(self):
        mod = install_stub(None)
        with self.assertLogs('q_quit', level='WARNING') as captured:
            load_qquit()
        self.assertIsNone(mod.COMMAND_REGISTRY)
        self.assertTrue(any('could not rebind' in msg for msg in captured.output))


if __name__ == '__main__':
    unittest.main()
