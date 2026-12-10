#!/usr/bin/env python3
"""Regression tests for the rbw-env secret-injection wrapper.

Each case spawns the wrapper as a subprocess with a fake ``rbw`` executable on
``PATH``, so no real Vaultwarden access is needed and the wrapper's parsing,
validation, and fail-closed behavior can be exercised directly.
"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RBW_ENV = REPO_ROOT / "rbw" / ".local" / "bin" / "rbw-env"


class RbwEnvTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.env = dict(os.environ)
        self.env["PATH"] = str(self.bin_dir) + os.pathsep + self.env.get("PATH", "")

    def tearDown(self):
        self._tmp.cleanup()

    def write_fake_rbw(self, body):
        """Install a fake ``rbw`` whose body runs under ``bash -euo pipefail``."""
        path = self.bin_dir / "rbw"
        path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def run_rbw_env(self, *args):
        return subprocess.run(
            ["bash", str(RBW_ENV), *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )

    def test_exports_secret_and_runs_command(self):
        self.write_fake_rbw('printf %s "s3cr3t-value"')
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", 'printf %s "$SECRET"')
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout, "s3cr3t-value")
        self.assertEqual(proc.stderr, "")

    def test_multiple_assignments_and_identifier_forms(self):
        self.write_fake_rbw('printf %s "value"')
        for var in ("TOKEN", "TOKEN_1", "_private", "a1b2c3"):
            with self.subTest(var=var):
                proc = self.run_rbw_env(f"{var}=item", "--", "sh", "-c", f'printf %s "${var}"')
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(proc.stdout, "value")

    def test_passes_item_user_and_field_to_rbw(self):
        log = self.root / "rbw.log"
        self.write_fake_rbw(
            f'printf "%s\\\\n" "$*" >> "{log}"\n'
            'if [ "${1:-}" = "unlocked" ]; then exit 0; fi\n'
            'printf "secret"'
        )
        proc = self.run_rbw_env("TOKEN=myitem/alice:notes", "--", "sh", "-c", 'printf %s "$TOKEN"')
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout, "secret")
        self.assertEqual(
            log.read_text(encoding="utf-8").splitlines(),
            ["unlocked", "get myitem alice --field notes"],
        )

    def test_invalid_variable_name_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        marker = self.root / "marker"
        for bad in ("BAD-VAR", "1VAR", "VAR NAME", "PATH.with.dot", ""):
            with self.subTest(var=bad):
                proc = self.run_rbw_env(f"{bad}=item", "--", "sh", "-c", f'touch "{marker}"')
                self.assertEqual(proc.returncode, 2, msg=proc.stderr)
                self.assertIn("invalid variable name", proc.stderr)
                self.assertFalse(marker.exists())

    def test_locked_vault_aborts_before_rbw_get_and_command(self):
        log = self.root / "rbw.log"
        self.write_fake_rbw(
            f'printf "%s\\\\n" "$*" >> "{log}"\n'
            'if [ "${1:-}" = "unlocked" ]; then exit 1; fi\n'
            'printf "should-not-run"'
        )
        marker = self.root / "marker"
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", f'touch "{marker}"')
        self.assertEqual(proc.returncode, 1, msg=proc.stderr)
        self.assertIn("locked or unavailable", proc.stderr)
        self.assertFalse(marker.exists())
        self.assertEqual(log.read_text(encoding="utf-8").splitlines(), ["unlocked"])

    def test_rbw_get_failure_after_unlock_propagates_code_and_stderr(self):
        self.write_fake_rbw(
            'if [ "${1:-}" = "unlocked" ]; then exit 0; fi\n'
            'echo "item not found" >&2; exit 7'
        )
        marker = self.root / "marker"
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", f'touch "{marker}"')
        self.assertEqual(proc.returncode, 7, msg=proc.stderr)
        self.assertIn("item not found", proc.stderr)
        self.assertFalse(marker.exists())

    def test_strips_rbw_tty_and_detaches_stdin_and_stderr_from_tty(self):
        log = self.root / "rbw.log"
        self.env["RBW_TTY"] = "/dev/pts/99"
        self.write_fake_rbw(
            f'printf "%s|RBW_TTY=%s|stdin=%s|stderr=%s\\\\n" "$1" "${{RBW_TTY:-unset}}" '
            '"$([ -t 0 ] && echo tty || echo notty)" "$([ -t 2 ] && echo tty || echo notty)" >> '
            f'"{log}"\n'
            'if [ "${1:-}" = "unlocked" ]; then exit 0; fi\n'
            'printf "ok"'
        )
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", 'printf %s "$SECRET"')
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout, "ok")
        self.assertEqual(
            log.read_text(encoding="utf-8").splitlines(),
            [
                "unlocked|RBW_TTY=unset|stdin=notty|stderr=notty",
                "get|RBW_TTY=unset|stdin=notty|stderr=notty",
            ],
        )

    def test_invalid_timeout_env_rejected_before_rbw(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        self.env["RBW_ENV_TIMEOUT"] = "0"
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", "true")
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("RBW_ENV_TIMEOUT", proc.stderr)

    def test_zero_assignments_skips_rbw(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        proc = self.run_rbw_env("--", "sh", "-c", 'printf %s "no-rbw"')
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertEqual(proc.stdout, "no-rbw")

    def test_empty_secret_rejected(self):
        self.write_fake_rbw('true')
        marker = self.root / "marker"
        proc = self.run_rbw_env("SECRET=item", "--", "sh", "-c", f'touch "{marker}"')
        self.assertEqual(proc.returncode, 1, msg=proc.stderr)
        self.assertIn("empty secret", proc.stderr)
        self.assertFalse(marker.exists())

    def test_empty_item_spec_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        marker = self.root / "marker"
        proc = self.run_rbw_env("SECRET=", "--", "sh", "-c", f'touch "{marker}"')
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("empty item spec", proc.stderr)
        self.assertFalse(marker.exists())

    def test_empty_item_name_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        marker = self.root / "marker"
        proc = self.run_rbw_env("SECRET=/alice", "--", "sh", "-c", f'touch "{marker}"')
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("empty item name", proc.stderr)
        self.assertFalse(marker.exists())

    def test_trailing_colon_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        proc = self.run_rbw_env("SECRET=item:", "--", "sh", "-c", "true")
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("empty field", proc.stderr)

    def test_trailing_slash_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        proc = self.run_rbw_env("SECRET=item/", "--", "sh", "-c", "true")
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("empty user", proc.stderr)

    def test_ambiguous_item_spec_rejected(self):
        self.write_fake_rbw('echo "must not run" >&2; exit 99')
        proc = self.run_rbw_env("SECRET=item:field:extra", "--", "sh", "-c", "true")
        self.assertEqual(proc.returncode, 2, msg=proc.stderr)
        self.assertIn("ambiguous", proc.stderr)

    def test_missing_command_after_separator_rejected(self):
        proc = self.run_rbw_env("SECRET=item", "--")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("no command after --", proc.stderr)

    def test_unexpected_argument_rejected(self):
        proc = self.run_rbw_env("not-an-assignment")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("expected VAR=item or --", proc.stderr)


if __name__ == "__main__":
    unittest.main()
