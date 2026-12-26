"""Unit tests for repo_policy validation manifests, detection, and recursive worktree includes."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.repo_policy import (  # noqa: E402
    _detect_validation_commands,
    _read_validation_manifest,
    copy_worktree_includes,
    resolve_repo_policy,
)


def _git_init(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)


def _write_manifest(repo: Path, doc: object) -> None:
    factory_dir = repo / ".factory"
    factory_dir.mkdir(parents=True, exist_ok=True)
    (factory_dir / "validation.json").write_text(json.dumps(doc), encoding="utf-8")


class TestReadValidationManifest(unittest.TestCase):
    def test_valid_manifest_commands_are_stripped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, {"validation_commands": ["  git diff --check  ", "python3 validate.py"]})
            self.assertEqual(_read_validation_manifest(repo), ["git diff --check", "python3 validate.py"])

    def test_missing_manifest_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(_read_validation_manifest(Path(td)), [])

    def test_invalid_json_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".factory").mkdir()
            (repo / ".factory" / "validation.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_non_dict_document_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, ["python3 validate.py"])
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_missing_key_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, {"other": ["python3 validate.py"]})
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_empty_list_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, {"validation_commands": []})
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_non_list_commands_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, {"validation_commands": "python3 validate.py"})
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_non_string_item_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_manifest(repo, {"validation_commands": ["python3 validate.py", 3]})
            self.assertEqual(_read_validation_manifest(repo), [])

    def test_blank_or_empty_item_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            for bad in ("", "   "):
                _write_manifest(repo, {"validation_commands": ["python3 validate.py", bad]})
                self.assertEqual(_read_validation_manifest(repo), [])

    def test_manifest_path_as_directory_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".factory" / "validation.json").mkdir(parents=True)
            self.assertEqual(_read_validation_manifest(repo), [])


class TestManifestPriorityInResolve(unittest.TestCase):
    def test_manifest_overrides_all_detected_commands(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _git_init(repo)
            (repo / "validate.py").write_text("", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_ui.mjs").write_text("", encoding="utf-8")
            (repo / "uv.lock").write_text("", encoding="utf-8")
            _write_manifest(repo, {"validation_commands": ["  python3 validate.py  ", "git diff --check"]})
            pol = resolve_repo_policy(repo)
            self.assertEqual(pol.validation_commands, ["python3 validate.py", "git diff --check"])

    def test_invalid_manifest_falls_back_to_detector(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _git_init(repo)
            (repo / "validate.py").write_text("", encoding="utf-8")
            _write_manifest(repo, {"validation_commands": ["", "git diff --check"]})
            pol = resolve_repo_policy(repo)
            self.assertEqual(pol.validation_commands, ["python3 validate.py"])

    def test_no_manifest_uses_detector(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _git_init(repo)
            (repo / "tests").mkdir()
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            pol = resolve_repo_policy(repo)
            self.assertEqual(pol.validation_commands, ["python3 -m pytest"])

    def test_no_manifest_and_no_gates_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _git_init(repo)
            self.assertEqual(resolve_repo_policy(repo).validation_commands, [])


class TestDetectValidationCommands(unittest.TestCase):
    def test_validate_py_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "validate.py").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["python3 validate.py"])

    def test_unittest_requires_tests_init(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            self.assertNotIn("python3 -m unittest", _detect_validation_commands(repo))
            (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
            self.assertIn("python3 -m unittest", _detect_validation_commands(repo))

    def test_pytest_section_with_uv_lock_uses_uv(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pyproject.toml").write_text(
                "[project]\nname = 'demo'\n\n[tool.pytest.ini_options]\ntestpaths = ['tests']\n",
                encoding="utf-8",
            )
            (repo / "uv.lock").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["uv run pytest -q"])

    def test_pytest_section_without_uv_lock_uses_python3(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pyproject.toml").write_text("[tool.pytest.ini_options]\n", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["python3 -m pytest"])

    def test_pytest_from_test_files_without_pyproject(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            (repo / "tests" / "test_parser.py").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["python3 -m pytest"])
            (repo / "uv.lock").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["uv run pytest -q"])

    def test_no_pytest_without_markers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pyproject.toml").write_text("[tool.black]\nline-length = 100\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "helpers.py").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), [])

    def test_commented_pytest_section_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "pyproject.toml").write_text("# [tool.pytest.ini_options]\n", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), [])

    def test_node_tests_use_explicit_sorted_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            for name in ("test_b_ui.mjs", "test_a_ui.mjs", "helpers.mjs", "e2e_browser.mjs"):
                (repo / "tests" / name).write_text("", encoding="utf-8")
            self.assertEqual(
                _detect_validation_commands(repo),
                ["node --test tests/test_a_ui.mjs tests/test_b_ui.mjs"],
            )

    def test_pytest_and_node_suppressed_when_validate_py_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "validate.py").write_text("", encoding="utf-8")
            (repo / "uv.lock").write_text("", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_ui.mjs").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), ["python3 validate.py"])

    def test_no_node_command_without_mjs_tests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            (repo / "tests" / "helpers.mjs").write_text("", encoding="utf-8")
            self.assertEqual(_detect_validation_commands(repo), [])

    def test_combined_detection_order_with_validate_py(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "validate.py").write_text("", encoding="utf-8")
            (repo / "uv.lock").write_text("", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_ui.mjs").write_text("", encoding="utf-8")
            self.assertEqual(
                _detect_validation_commands(repo),
                ["python3 validate.py", "python3 -m unittest"],
            )

    def test_combined_detection_order_without_validate_py(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "uv.lock").write_text("", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_ui.mjs").write_text("", encoding="utf-8")
            self.assertEqual(
                _detect_validation_commands(repo),
                ["python3 -m unittest", "uv run pytest -q", "node --test tests/test_ui.mjs"],
            )

    def test_pytest_and_node_without_validate_py(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "tests").mkdir()
            (repo / "tests" / "test_sample.py").write_text("", encoding="utf-8")
            (repo / "tests" / "test_ui.mjs").write_text("", encoding="utf-8")
            self.assertEqual(
                _detect_validation_commands(repo),
                ["python3 -m pytest", "node --test tests/test_ui.mjs"],
            )


class TestCopyWorktreeIncludesRecursive(unittest.TestCase):
    def _setup_src(self, base: Path) -> tuple[Path, Path]:
        src = base / "src"
        dst = base / "dst"
        _git_init(src)
        dst.mkdir()
        (src / ".gitignore").write_text(".env.prod\n.env\n", encoding="utf-8")
        for rel in ("init/.env.prod", "forgejo/init/.env.prod", "deep/a/init/.env.prod"):
            path = src / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"SECRET={rel}\n", encoding="utf-8")
        return src, dst

    def test_recursive_pattern_copies_all_depths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            copied = copy_worktree_includes(src, dst, ["**/init/.env.prod"])
            self.assertEqual(
                copied,
                ["deep/a/init/.env.prod", "forgejo/init/.env.prod", "init/.env.prod"],
            )
            for rel in copied:
                self.assertEqual((dst / rel).read_text(encoding="utf-8"), (src / rel).read_text(encoding="utf-8"))

    def test_single_star_pattern_stays_non_recursive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            copied = copy_worktree_includes(src, dst, ["*/init/.env.prod"])
            self.assertEqual(copied, ["forgejo/init/.env.prod"])
            self.assertFalse((dst / "init" / ".env.prod").exists())
            self.assertFalse((dst / "deep" / "a" / "init" / ".env.prod").exists())

    def test_bare_double_star_copies_all_ignored_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            (src / ".env").write_text("ROOT=1\n", encoding="utf-8")
            copied = copy_worktree_includes(src, dst, ["**"])
            self.assertEqual(
                copied,
                [".env", "deep/a/init/.env.prod", "forgejo/init/.env.prod", "init/.env.prod"],
            )

    def test_recursive_skips_tracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            subprocess.run(
                ["git", "add", "-f", "forgejo/init/.env.prod"],
                cwd=str(src),
                check=True,
                capture_output=True,
            )
            copied = copy_worktree_includes(src, dst, ["**/init/.env.prod"])
            self.assertEqual(copied, ["deep/a/init/.env.prod", "init/.env.prod"])
            self.assertFalse((dst / "forgejo" / "init" / ".env.prod").exists())

    def test_recursive_skips_non_ignored_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            (src / "forgejo" / "init" / "notes.txt").write_text("not ignored\n", encoding="utf-8")
            copied = copy_worktree_includes(src, dst, ["**/init/*"])
            self.assertEqual(
                copied,
                ["deep/a/init/.env.prod", "forgejo/init/.env.prod", "init/.env.prod"],
            )
            self.assertFalse((dst / "forgejo" / "init" / "notes.txt").exists())

    def test_recursive_skips_symlinked_directory_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, dst = self._setup_src(base)
            outside = base / "outside"
            (outside / "init").mkdir(parents=True)
            (outside / "init" / ".env.prod").write_text("SECRET=outside\n", encoding="utf-8")
            (src / "link").symlink_to(outside, target_is_directory=True)
            copied = copy_worktree_includes(src, dst, ["**/init/.env.prod"])
            self.assertNotIn("link/init/.env.prod", copied)
            self.assertFalse((dst / "link" / "init" / ".env.prod").exists())

    def test_recursive_skips_symlinked_file_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, dst = self._setup_src(base)
            outside_file = base / "outside.env.prod"
            outside_file.write_text("SECRET=outside\n", encoding="utf-8")
            (src / "evil" / "init").mkdir(parents=True)
            (src / "evil" / "init" / ".env.prod").symlink_to(outside_file)
            copied = copy_worktree_includes(src, dst, ["**/init/.env.prod"])
            self.assertNotIn("evil/init/.env.prod", copied)
            self.assertFalse((dst / "evil").exists())

    def test_recursive_missing_directories_return_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            self.assertEqual(copy_worktree_includes(src, dst, ["**/nope/.env.prod"]), [])
            self.assertEqual(copy_worktree_includes(src, dst, ["absent/.env"]), [])

    def test_recursive_traversal_pattern_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, dst = self._setup_src(base)
            (base / "outside.txt").write_text("secret\n", encoding="utf-8")
            self.assertEqual(copy_worktree_includes(src, dst, ["**/../outside.txt"]), [])
            self.assertFalse((dst / "outside.txt").exists())

    def test_dst_symlinked_directory_escape_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src, dst = self._setup_src(base)
            outside = base / "outside-dst"
            outside.mkdir()
            (dst / "forgejo").symlink_to(outside, target_is_directory=True)
            copied = copy_worktree_includes(src, dst, ["**/init/.env.prod"])
            self.assertNotIn("forgejo/init/.env.prod", copied)
            self.assertFalse((outside / "init" / ".env.prod").exists())

    def test_plain_exact_pattern_still_works(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src, dst = self._setup_src(Path(td))
            (src / ".env").write_text("ROOT=1\n", encoding="utf-8")
            copied = copy_worktree_includes(src, dst, [".env"])
            self.assertEqual(copied, [".env"])
            self.assertTrue((dst / ".env").is_file())

    def test_dotfiles_validation_manifest_includes_validate_pytest_and_node(self) -> None:
        pol = resolve_repo_policy(DOTFILES_ROOT)
        self.assertIn("python3 validate.py", pol.validation_commands)
        self.assertTrue(any("tests/run_python_tests.py" in cmd for cmd in pol.validation_commands))
        self.assertTrue(any("node --test" in cmd for cmd in pol.validation_commands))


class TestWorkflowPushCiDetection(unittest.TestCase):
    def _make_repo_with_workflows(self, root: Path, files: dict[str, str]) -> Path:
        _git_init(root)
        wf_dir = root / ".forgejo" / "workflows"
        wf_dir.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            (wf_dir / name).write_text(content, encoding="utf-8")
        return root

    def test_pr_only_workflow_has_push_ci_false_even_with_job_push_option(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo_with_workflows(
                Path(td) / "pr-only",
                {
                    "validate.yml": (
                        "name: Validate\n"
                        "on:\n"
                        "  pull_request:\n"
                        "    branches: [master]\n"
                        "jobs:\n"
                        "  build:\n"
                        "    steps:\n"
                        "      - uses: docker/build-push-action@v5\n"
                        "        with:\n"
                        "          push: true\n"
                    )
                },
            )
            pol = resolve_repo_policy(repo)
            self.assertTrue(pol.has_ci)
            self.assertFalse(pol.has_push_ci)
            self.assertEqual(pol.delivery_style, "pr_ci")

    def test_push_and_pr_workflows_detected_across_yaml_trigger_styles(self) -> None:
        cases = (
            ("inline_scalar", "on: push\n"),
            ("inline_list", "on: [pull_request, push]\n"),
            ("block_mapping", "on:\n  push:\n    branches: [main]\n  pull_request:\n"),
            ("block_list", "on:\n  - pull_request\n  - push\n"),
            ("zero_indent_list", "on:\n- push\n- pull_request\njobs:\n  test:\n    runs-on: ubuntu\n"),
        )
        for label, wf_body in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                repo = self._make_repo_with_workflows(Path(td) / label, {"ci.yml": wf_body})
                pol = resolve_repo_policy(repo)
                self.assertTrue(pol.has_ci)
                self.assertTrue(pol.has_push_ci)

    def test_schedule_and_dispatch_only_workflow_has_push_ci_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo_with_workflows(
                Path(td) / "sched-only",
                {
                    "nightly.yml": (
                        "name: Nightly\n"
                        "on:\n"
                        "  schedule:\n"
                        "    - cron: '0 3 * * *'\n"
                        "  workflow_dispatch:\n"
                        "    inputs:\n"
                        "      push:\n"
                        "        type: boolean\n"
                        "        default: false\n"
                    )
                },
            )
            pol = resolve_repo_policy(repo)
            self.assertTrue(pol.has_ci)
            self.assertFalse(pol.has_push_ci)
            self.assertEqual(pol.delivery_style, "local_squash")

    def test_split_pr_and_push_workflows_sets_has_push_ci_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = self._make_repo_with_workflows(
                Path(td) / "split",
                {
                    "pr.yml": "name: PR\non: [pull_request]\n",
                    "release.yml": "name: Release\non:\n  push:\n    tags: ['v*']\n",
                },
            )
            pol = resolve_repo_policy(repo)
            self.assertTrue(pol.has_ci)
            self.assertTrue(pol.has_push_ci)
            self.assertEqual(pol.delivery_style, "pr_ci")

    def test_no_workflows_has_push_ci_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "empty"
            _git_init(repo)
            pol = resolve_repo_policy(repo)
            self.assertFalse(pol.has_ci)
            self.assertFalse(pol.has_push_ci)


if __name__ == "__main__":
    unittest.main()
