import contextlib
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
INSTALLER_PATH = ROOT / "hermes" / "install.py"


def load_installer():
    spec = importlib.util.spec_from_file_location("hermes_install", INSTALLER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def snapshot_tree(root: Path) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    if not root.exists() and not root.is_symlink():
        return entries
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            entries.append((rel, "symlink", os.readlink(path)))
        elif path.is_dir():
            entries.append((rel, "dir", ""))
        else:
            entries.append((rel, "file", path.read_text(encoding="utf-8")))
    return entries


def make_profile(profiles_dir: Path, name: str, settings: str, skills: list[str]) -> Path:
    profile = profiles_dir / name
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "SOUL.md").write_text(f"{name} soul\n", encoding="utf-8")
    (profile / "config.base.yaml").write_text(settings, encoding="utf-8")
    for rel in skills:
        skill_dir = profile / "skills" / rel
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(f"# {rel}\n", encoding="utf-8")
    return profile


def make_fake_hermes(bin_dir: Path, log_path: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    exe = bin_dir / "hermes"
    exe.write_text(
        f"""#!/usr/bin/env python3
import os
import sys
from pathlib import Path

log_file = Path({str(log_path)!r})
with log_file.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")

args = sys.argv[1:]
if args[:2] == ["config", "set"] and len(args) == 4:
    key, value = args[2], args[3]
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    cfg = home / "config.yaml"
    existing = cfg.read_text(encoding="utf-8") if cfg.exists() else ""
    cfg.write_text(existing + f"{{key}}: {{value}}\\n", encoding="utf-8")
    sys.exit(0)
if args[:2] == ["config", "get"] and len(args) == 3:
    key = args[2]
    home = Path(os.environ["HERMES_HOME"])
    cfg = home / "config.yaml"
    if cfg.exists():
        for line in cfg.read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{{key}}: "):
                print(line.split(": ", 1)[1])
                sys.exit(0)
    sys.exit(1)
sys.exit(2)
""",
        encoding="utf-8",
    )
    exe.chmod(0o755)
    return exe


class HermesInstallCheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.repo = self.base / "repo"
        self.pkg = self.repo / "hermes"
        self.profiles_dir = self.pkg / "profiles"
        self.settings_file = self.pkg / "config.base.yaml"
        self.soul_file = self.pkg / ".hermes" / "SOUL.md"
        self.soul_file.parent.mkdir(parents=True, exist_ok=True)
        self.soul_file.write_text("root soul\n", encoding="utf-8")
        self.settings_file.write_text("model.default: root-model\n", encoding="utf-8")
        self.profiles_dir.mkdir(parents=True, exist_ok=True)

        self.home = self.base / "home"
        self.hermes_home = self.home / ".hermes"
        self.hermes_home.mkdir(parents=True, exist_ok=True)

        self.log_path = self.base / "hermes-calls.log"
        self.bin_dir = self.base / "bin"
        self.fake_hermes = make_fake_hermes(self.bin_dir, self.log_path)

        make_profile(
            self.profiles_dir,
            "alpha",
            "model.default: alpha-model\n",
            ["conflict-flat", "alpha-clean", "note-taking/conflict-cat"],
        )
        make_profile(
            self.profiles_dir,
            "zeta",
            "model.default: zeta-model\n",
            ["conflict-zeta"],
        )

        self.installer = load_installer()

    def _run_in_process(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with (
            patch.object(self.installer, "PROFILES_DIR", self.profiles_dir),
            patch.object(self.installer, "SETTINGS_FILE", self.settings_file),
            patch.object(self.installer, "SOUL_FILE", self.soul_file),
            patch.object(self.installer, "hermes_bin", return_value=str(self.fake_hermes)),
            contextlib.redirect_stdout(buf),
        ):
            rc = self.installer.main(argv)
        return rc, buf.getvalue()

    def _seed_real_dir(self, profile: str, skill_rel: str, sentinel: str) -> Path:
        dest = self.hermes_home / "profiles" / profile / "skills" / skill_rel
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "local.txt").write_text(sentinel, encoding="utf-8")
        return dest

    def test_check_reports_all_real_dir_conflicts_and_continues(self):
        c1 = self._seed_real_dir("alpha", "conflict-flat", "alpha flat sentinel\n")
        c2 = self._seed_real_dir("alpha", "note-taking/conflict-cat", "alpha cat sentinel\n")
        c3 = self._seed_real_dir("zeta", "conflict-zeta", "zeta sentinel\n")
        before = snapshot_tree(self.home)

        rc, out = self._run_in_process(
            ["--check", "--home", str(self.hermes_home), "--skip-settings", "--skip-stow", "--skip-plugins"]
        )

        self.assertEqual(rc, 1)
        for conflict_dir in (c1, c2, c3):
            self.assertIn(
                f"  warn  {conflict_dir} is a real directory that would be replaced; "
                "re-run with --force after checking its contents (it is backed up first)",
                out,
            )
            self.assertNotIn(f"  link  {conflict_dir} ->", out)

        alpha_clean = self.hermes_home / "profiles" / "alpha" / "skills" / "alpha-clean"
        self.assertIn(f"  link  {alpha_clean} ->", out)
        self.assertIn("  would set model.default = alpha-model", out)
        self.assertIn("profile zeta ->", out)
        self.assertIn("  would set model.default = zeta-model", out)
        self.assertIn("dry run: 3 conflict(s) found; nothing written", out)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.log_path.exists())

    def test_check_with_zero_conflicts_exits_zero(self):
        before = snapshot_tree(self.home)

        rc, out = self._run_in_process(
            ["--check", "--home", str(self.hermes_home), "--skip-settings", "--skip-stow", "--skip-plugins"]
        )

        self.assertEqual(rc, 0)
        self.assertIn("profile alpha ->", out)
        self.assertIn("profile zeta ->", out)
        self.assertIn("dry run: nothing written", out)
        self.assertNotIn("conflict(s) found", out)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.log_path.exists())

    def test_check_with_force_allows_real_dir_without_writing(self):
        c1 = self._seed_real_dir("alpha", "conflict-flat", "alpha flat sentinel\n")
        before = snapshot_tree(self.home)

        rc, out = self._run_in_process(
            [
                "--check",
                "--force",
                "--home",
                str(self.hermes_home),
                "--skip-settings",
                "--skip-stow",
                "--skip-plugins",
            ]
        )

        self.assertEqual(rc, 0)
        self.assertNotIn("warn  ", out)
        self.assertIn(f"  link  {c1} ->", out)
        self.assertIn("dry run: nothing written", out)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertFalse(self.log_path.exists())

    def test_apply_without_force_fails_closed_and_preserves_real_dir(self):
        conflict_dir = self._seed_real_dir("alpha", "conflict-flat", "keep me\n")
        conflict_before = snapshot_tree(conflict_dir)

        with self.assertRaises(self.installer.InstallError) as ctx:
            self._run_in_process(
                ["--home", str(self.hermes_home), "--skip-settings", "--skip-stow", "--skip-plugins"]
            )

        self.assertIn(f"{conflict_dir} is a real directory that would be replaced", str(ctx.exception))
        self.assertFalse(conflict_dir.is_symlink())
        self.assertEqual(snapshot_tree(conflict_dir), conflict_before)
        backups = self.hermes_home / "profiles" / "alpha" / "backups" / "dotfiles"
        self.assertFalse(backups.exists())
        self.assertFalse((self.hermes_home / "profiles" / "zeta").exists())
        self.assertFalse(self.log_path.exists())

    def test_apply_with_force_backs_up_and_replaces_real_dir(self):
        c1 = self._seed_real_dir("alpha", "conflict-flat", "backed up flat\n")
        c2 = self._seed_real_dir("alpha", "note-taking/conflict-cat", "backed up cat\n")
        c3 = self._seed_real_dir("zeta", "conflict-zeta", "backed up zeta\n")

        with patch.object(self.installer, "verify", return_value=[]):
            rc, _out = self._run_in_process(
                [
                    "--force",
                    "--home",
                    str(self.hermes_home),
                    "--skip-settings",
                    "--skip-stow",
                    "--skip-plugins",
                    "--profiles",
                    "alpha,zeta",
                ]
            )

        self.assertEqual(rc, 0)

        expected = [
            ("alpha", c1, self.profiles_dir / "alpha" / "skills" / "conflict-flat", "conflict-flat", "backed up flat\n"),
            (
                "alpha",
                c2,
                self.profiles_dir / "alpha" / "skills" / "note-taking" / "conflict-cat",
                "conflict-cat",
                "backed up cat\n",
            ),
            ("zeta", c3, self.profiles_dir / "zeta" / "skills" / "conflict-zeta", "conflict-zeta", "backed up zeta\n"),
        ]
        for profile, dest, tracked, backup_prefix, sentinel in expected:
            self.assertTrue(dest.is_symlink(), dest)
            self.assertEqual(dest.resolve(), tracked.resolve())
            backup_dir = self.hermes_home / "profiles" / profile / "backups" / "dotfiles"
            matches = [p for p in backup_dir.iterdir() if p.name.startswith(f"{backup_prefix}.")]
            self.assertEqual(len(matches), 1, matches)
            self.assertTrue(matches[0].is_dir())
            self.assertFalse(matches[0].is_symlink())
            self.assertEqual((matches[0] / "local.txt").read_text(encoding="utf-8"), sentinel)

    def test_cli_subprocess_check_and_unforced_apply_exit_nonzero(self):
        shutil.copy2(INSTALLER_PATH, self.pkg / "install.py")
        c1 = self._seed_real_dir("alpha", "conflict-flat", "alpha sentinel\n")
        c2 = self._seed_real_dir("zeta", "conflict-zeta", "zeta sentinel\n")
        env = dict(
            os.environ,
            HOME=str(self.home),
            HERMES_HOME=str(self.hermes_home),
            PATH=str(self.bin_dir) + os.pathsep + os.environ.get("PATH", ""),
        )
        base_cmd = [
            sys.executable,
            str(self.pkg / "install.py"),
            "--home",
            str(self.hermes_home),
            "--skip-settings",
            "--skip-stow",
            "--skip-plugins",
        ]

        check_proc = subprocess.run([*base_cmd, "--check"], env=env, text=True, capture_output=True)
        self.assertEqual(check_proc.returncode, 1, check_proc.stderr)
        self.assertIn(f"  warn  {c1} is a real directory", check_proc.stdout)
        self.assertIn(f"  warn  {c2} is a real directory", check_proc.stdout)
        self.assertIn("dry run: 2 conflict(s) found; nothing written", check_proc.stdout)

        apply_proc = subprocess.run(base_cmd, env=env, text=True, capture_output=True)
        self.assertEqual(apply_proc.returncode, 1)
        self.assertIn(f"error: {c1} is a real directory that would be replaced", apply_proc.stderr)
        self.assertFalse(c1.is_symlink())
        self.assertFalse(c2.is_symlink())
        self.assertFalse(self.log_path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
