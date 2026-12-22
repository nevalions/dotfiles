import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

PACKAGES = {
    'agy': {
        'bytecode_dir': '.gemini/antigravity-cli',
        'expected_links': (
            '.gemini/antigravity-cli/osc7577.py',
            '.gemini/config/plugins/workflow/plugin.json',
            '.gemini/config/plugins/workflow/hooks.json',
            '.gemini/config/plugins/workflow/model_guard.py',
        ),
    },
    'factory': {
        'bytecode_dir': '.config/factory/lib',
        'expected_links': (
            '.local/bin/factory-ctl',
            '.config/factory/lib/controller.py',
        ),
    },
    'rbw': {
        'bytecode_dir': '.local/bin',
        'expected_links': (
            '.local/bin/rbw-env',
            '.config/systemd/user/rbw-pinentry-reap.service',
        ),
    },
    'codex': {
        'bytecode_dir': '.codex/honcho',
        'expected_links': (
            '.codex/AGENTS.md',
            '.codex/honcho/gateway.py',
        ),
    },
    'pi': {
        'bytecode_dir': '.pi/agent/honcho-cli',
        'expected_links': (
            '.pi/agent/AGENTS.md',
            '.pi/agent/extensions/agy-worker.ts',
        ),
    },
}


@unittest.skipUnless(shutil.which('stow'), 'stow not found on PATH')
class StowIgnoreBytecodeTests(unittest.TestCase):
    def test_packages_ignore_pycache_pyc_and_stow_local_ignore(self):
        for pkg, spec in PACKAGES.items():
            with self.subTest(package=pkg):
                with tempfile.TemporaryDirectory(prefix=f'{pkg}-stow-ignore-') as tmp:
                    tmp_path = Path(tmp)
                    stow_dir = tmp_path / 'stow'
                    target = tmp_path / 'target'
                    pkg_dir = stow_dir / pkg
                    shutil.copytree(ROOT / pkg, pkg_dir)
                    target.mkdir()

                    bytecode_dir = pkg_dir / spec['bytecode_dir']
                    nested_pyc = bytecode_dir / '__pycache__' / 'sample.cpython-314.pyc'
                    nested_pyc.parent.mkdir(parents=True, exist_ok=True)
                    nested_pyc.write_bytes(b'dummy')

                    loose_pyc = bytecode_dir / 'loose.pyc'
                    loose_pyc.write_bytes(b'dummy')

                    env = {**os.environ, 'HOME': str(target)}
                    result = subprocess.run(
                        [
                            'stow',
                            '--simulate',
                            '--no-folding',
                            '--verbose=2',
                            '--dir',
                            str(stow_dir),
                            '--target',
                            str(target),
                            pkg,
                        ],
                        cwd=target,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    output = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 0, msg=output)

                    linked_paths = set()
                    for line in output.splitlines():
                        if line.startswith('LINK: '):
                            rel = line[len('LINK: '):].split(' => ', 1)[0]
                            linked_paths.add(rel)

                    self.assertNotIn('.stow-local-ignore', linked_paths)
                    self.assertFalse(
                        any('__pycache__' in path for path in linked_paths),
                        msg=sorted(linked_paths),
                    )
                    self.assertFalse(
                        any(path.endswith('.pyc') for path in linked_paths),
                        msg=sorted(linked_paths),
                    )
                    for expected in spec['expected_links']:
                        self.assertIn(expected, linked_paths)


if __name__ == '__main__':
    unittest.main()
