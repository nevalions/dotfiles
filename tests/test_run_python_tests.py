#!/usr/bin/env python3
"""Unit tests for tests/run_python_tests.py and FactoryLedger synchronous mode."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = REPO_ROOT / "tests"
FACTORY_LIB_PARENT = REPO_ROOT / "factory" / ".config" / "factory"
for _path in (str(TESTS_DIR), str(FACTORY_LIB_PARENT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import run_python_tests as runner  # noqa: E402
from lib.ledger import FactoryLedger, _sqlite_synchronous_mode  # noqa: E402


class RunPythonTestsUnitTests(unittest.TestCase):
    def _make_repo(self, root: Path) -> Path:
        tdir = root / "tests"
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "__init__.py").write_text("", encoding="utf-8")
        return tdir

    def test_default_ignores_explicit_ignore_include_ignored_and_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = self._make_repo(root)
            for name in (
                "test_alpha.py",
                "test_beta.py",
                "test_pi_team_mailbox.py",
                "test_pi_team_run.py",
            ):
                (tdir / name).write_text("import unittest\n", encoding="utf-8")

            default_targets = [
                u.target
                for u in runner.build_work_units(
                    targets=[], ignores=[], include_ignored=False, repo_root=root, tests_dir=tdir, shard=False
                )
            ]
            self.assertEqual(default_targets, ["tests.test_alpha", "tests.test_beta"])

            extra_ignored = [
                u.target
                for u in runner.build_work_units(
                    targets=[], ignores=["test_beta.py"], include_ignored=False, repo_root=root, tests_dir=tdir, shard=False
                )
            ]
            self.assertEqual(extra_ignored, ["tests.test_alpha"])

            rel_ignored = [
                u.target
                for u in runner.build_work_units(
                    targets=[],
                    ignores=["tests/test_alpha.py"],
                    include_ignored=False,
                    repo_root=root,
                    tests_dir=tdir,
                    shard=False,
                )
            ]
            self.assertEqual(rel_ignored, ["tests.test_beta"])

            all_targets = [
                u.target
                for u in runner.build_work_units(
                    targets=[], ignores=[], include_ignored=True, repo_root=root, tests_dir=tdir, shard=False
                )
            ]
            self.assertEqual(
                all_targets,
                ["tests.test_alpha", "tests.test_beta", "tests.test_pi_team_mailbox", "tests.test_pi_team_run"],
            )

            explicit_targets = [
                u.target
                for u in runner.build_work_units(
                    targets=["tests/test_pi_team_run.py"],
                    ignores=[],
                    include_ignored=False,
                    repo_root=root,
                    tests_dir=tdir,
                    shard=False,
                )
            ]
            self.assertEqual(explicit_targets, ["tests.test_pi_team_run"])

    def test_build_worker_env_defaults_and_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = runner.build_worker_env({}, include_integration=False, repo_root=root)
            self.assertEqual(env["FACTORY_SQLITE_SYNCHRONOUS"], "OFF")
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(env["PYTHONPATH"], str(root))
            self.assertNotIn("PI_TEAM_DISPATCH_INTEGRATION", env)

            overridden = runner.build_worker_env(
                {"FACTORY_SQLITE_SYNCHRONOUS": "NORMAL", "PYTHONPATH": "/existing"},
                include_integration=True,
                repo_root=root,
            )
            self.assertEqual(overridden["FACTORY_SQLITE_SYNCHRONOUS"], "NORMAL")
            self.assertEqual(overridden["PI_TEAM_DISPATCH_INTEGRATION"], "1")
            self.assertTrue(overridden["PYTHONPATH"].startswith(f"{root}{os.pathsep}"))
            self.assertIn("/existing", overridden["PYTHONPATH"])

    def test_class_sharding_preserves_inherited_methods_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = "synth_shard_pkg"
            tdir = root / pkg
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "__init__.py").write_text("", encoding="utf-8")
            pad = "# " + ("x" * 90000) + "\n"

            sharded_file = tdir / "test_sharded_synth.py"
            sharded_file.write_text(
                "import unittest\n"
                + pad
                + "class BaseMix:\n"
                + "    def test_inherited(self):\n"
                + "        self.assertTrue(True)\n"
                + "class AlphaTests(BaseMix, unittest.TestCase):\n"
                + "    def test_one(self):\n"
                + "        self.assertTrue(True)\n"
                + "class BetaTests(unittest.TestCase):\n"
                + "    def test_two(self):\n"
                + "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            load_tests_file = tdir / "test_load_tests_synth.py"
            load_tests_file.write_text(
                "import unittest\n"
                + pad
                + "def load_tests(loader, tests, pattern):\n"
                + "    return tests\n"
                + "class OneTests(unittest.TestCase):\n"
                + "    def test_a(self):\n"
                + "        pass\n"
                + "class TwoTests(unittest.TestCase):\n"
                + "    def test_b(self):\n"
                + "        pass\n",
                encoding="utf-8",
            )
            broken_file = tdir / "test_broken_import_synth.py"
            broken_file.write_text("raise RuntimeError('boom')\n" + pad, encoding="utf-8")

            try:
                units = runner.build_work_units(
                    targets=[], ignores=[], include_ignored=False, repo_root=root, tests_dir=tdir, shard=True
                )
                targets = [u.target for u in units]
                self.assertIn(f"{pkg}.test_sharded_synth.AlphaTests", targets)
                self.assertIn(f"{pkg}.test_sharded_synth.BetaTests", targets)
                self.assertNotIn(f"{pkg}.test_sharded_synth", targets)
                self.assertIn(f"{pkg}.test_load_tests_synth", targets)
                self.assertIn(f"{pkg}.test_broken_import_synth", targets)

                env = runner.build_worker_env({}, repo_root=root)
                alpha_unit = next(u for u in units if u.target == f"{pkg}.test_sharded_synth.AlphaTests")
                alpha_res = runner.run_unit(alpha_unit, env=env, timeout=10.0, repo_root=root)
                self.assertEqual(alpha_res.returncode, 0, alpha_res.stderr)
                self.assertEqual(alpha_res.tests_run, 2)
            finally:
                for name in list(sys.modules):
                    if name == pkg or name.startswith(f"{pkg}."):
                        sys.modules.pop(name, None)

    def test_synthetic_pass_fail_timeout_and_durations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tdir = self._make_repo(root)
            (tdir / "test_pass_a.py").write_text(
                "import unittest\n"
                "class PassA(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
                "    @unittest.skip('reason')\n"
                "    def test_skip(self):\n"
                "        pass\n",
                encoding="utf-8",
            )
            (tdir / "test_fail_b.py").write_text(
                "import unittest\n"
                "class FailB(unittest.TestCase):\n"
                "    def test_bad(self):\n"
                "        self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            (tdir / "test_slow_c.py").write_text(
                "import time, unittest\n"
                "class SlowC(unittest.TestCase):\n"
                "    def test_hang(self):\n"
                "        time.sleep(30)\n",
                encoding="utf-8",
            )

            out_pass = io.StringIO()
            err_pass = io.StringIO()
            with contextlib.redirect_stdout(out_pass), contextlib.redirect_stderr(err_pass):
                rc_pass = runner.main(
                    ["--jobs", "2", "--durations", "2", "tests/test_pass_a.py"],
                    repo_root=root,
                    tests_dir=tdir,
                )
            self.assertEqual(rc_pass, 0, err_pass.getvalue())
            self.assertIn("Ran 2 tests (1 skipped) across 1 units", out_pass.getvalue())
            self.assertIn("Slowest 1 units:", out_pass.getvalue())

            out_fail = io.StringIO()
            err_fail = io.StringIO()
            with contextlib.redirect_stdout(out_fail), contextlib.redirect_stderr(err_fail):
                rc_fail = runner.main(
                    ["--jobs", "1", "tests/test_fail_b.py"],
                    repo_root=root,
                    tests_dir=tdir,
                )
            self.assertEqual(rc_fail, 1)
            self.assertIn("FAILED (rc=1): tests.test_fail_b", err_fail.getvalue())
            self.assertIn("1 failed", err_fail.getvalue())

            out_to = io.StringIO()
            err_to = io.StringIO()
            with contextlib.redirect_stdout(out_to), contextlib.redirect_stderr(err_to):
                rc_to = runner.main(
                    ["--jobs", "1", "--timeout", "0.5", "tests/test_slow_c.py"],
                    repo_root=root,
                    tests_dir=tdir,
                )
            self.assertEqual(rc_to, 1)
            self.assertIn("TIMEOUT after 0.5s: tests.test_slow_c", err_to.getvalue())


class FactoryLedgerSynchronousModeTests(unittest.TestCase):
    def test_sqlite_synchronous_mode_defaults_and_validation(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(_sqlite_synchronous_mode(), "FULL")
        for valid in ("OFF", "normal", " Full ", "EXTRA"):
            with mock.patch.dict(os.environ, {"FACTORY_SQLITE_SYNCHRONOUS": valid}, clear=True):
                self.assertEqual(_sqlite_synchronous_mode(), valid.strip().upper())
        for invalid in ("", "BOGUS", "1; DROP TABLE lanes;--"):
            with mock.patch.dict(os.environ, {"FACTORY_SQLITE_SYNCHRONOUS": invalid}, clear=True):
                self.assertEqual(_sqlite_synchronous_mode(), "FULL")

    def test_ledger_applies_synchronous_mode_and_persists_wal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.db"
            expected_sync = {"OFF": 0, "NORMAL": 1, "FULL": 2, "EXTRA": 3}
            for mode in ("OFF", "NORMAL", "FULL"):
                with mock.patch.dict(os.environ, {"FACTORY_SQLITE_SYNCHRONOUS": mode}):
                    ledger = FactoryLedger(db_path=db_path)
                    with ledger._connect() as conn:
                        jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
                        sync = conn.execute("PRAGMA synchronous").fetchone()[0]
                        self.assertEqual(str(jm).lower(), "wal")
                        self.assertEqual(int(sync), expected_sync[mode])

            with mock.patch.dict(os.environ, {"FACTORY_SQLITE_SYNCHRONOUS": "INVALID"}):
                ledger = FactoryLedger(db_path=db_path)
                with ledger._connect() as conn:
                    jm = conn.execute("PRAGMA journal_mode").fetchone()[0]
                    sync = conn.execute("PRAGMA synchronous").fetchone()[0]
                    self.assertEqual(str(jm).lower(), "wal")
                    self.assertEqual(int(sync), 2)

            ro = FactoryLedger(db_path=db_path, read_only=True)
            with ro._connect() as conn:
                self.assertEqual(str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower(), "wal")
                self.assertIsInstance(conn.execute("PRAGMA schema_version").fetchone()[0], int)


if __name__ == "__main__":
    unittest.main()
