import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PI_DIR = ROOT / 'pi'


@unittest.skipUnless(shutil.which('stow'), 'stow not found on PATH')
class PiStowIgnoreTests(unittest.TestCase):
    def test_stow_ignores_bytecode_and_pi_site_maintenance_template_units(self):
        with tempfile.TemporaryDirectory(prefix='pi-stow-test-') as tmp:
            tmp_path = Path(tmp)
            stow_dir = tmp_path / 'stow'
            target = tmp_path / 'target'
            pkg_dir = stow_dir / 'pi'
            shutil.copytree(PI_DIR, pkg_dir)
            target.mkdir()

            pycache_file = pkg_dir / '.pi' / 'agent' / 'honcho-cli' / '__pycache__' / 'gateway.cpython-314.pyc'
            pycache_file.parent.mkdir(parents=True, exist_ok=True)
            pycache_file.write_bytes(b'dummy')

            loose_pyc = pkg_dir / '.pi' / 'agent' / 'honcho-cli' / 'stale.pyc'
            loose_pyc.write_bytes(b'dummy')

            unit_dir = pkg_dir / '.config' / 'systemd' / 'user'
            non_template_unit = unit_dir / 'pi-site-maintenance'
            non_template_unit.write_text('[Unit]\n')

            target_unit_dir = target / '.config' / 'systemd' / 'user'
            target_unit_dir.mkdir(parents=True, exist_ok=True)
            (target_unit_dir / 'pi-site-maintenance@.service').write_text('[Unit]\n')
            (target_unit_dir / 'pi-site-maintenance@.timer').write_text('[Unit]\n')

            env = {**os.environ, 'HOME': str(target)}
            result = subprocess.run(
                ['stow', '--simulate', '--no-folding', '--verbose=2',
                 '--dir', str(stow_dir), '--target', str(target), 'pi'],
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
            self.assertFalse(any('__pycache__' in p for p in linked_paths), msg=sorted(linked_paths))
            self.assertFalse(any(p.endswith('.pyc') for p in linked_paths), msg=sorted(linked_paths))
            self.assertNotIn('.config/systemd/user/pi-site-maintenance@.service', linked_paths)
            self.assertNotIn('.config/systemd/user/pi-site-maintenance@.timer', linked_paths)

            self.assertIn('.config/systemd/user/pi-team-watch.service', linked_paths)
            self.assertIn('.config/systemd/user/pi-team-dispatch.service', linked_paths)
            self.assertIn('.config/systemd/user/pi-team-delivery@.service', linked_paths)
            self.assertIn('.config/systemd/user/pi-site-maintenance', linked_paths)
            self.assertIn('.pi/agent/extensions/agy-worker.ts', linked_paths)
            self.assertIn('.pi/agent/AGENTS.md', linked_paths)


if __name__ == '__main__':
    unittest.main()
