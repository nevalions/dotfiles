#!/usr/bin/env python3
"""Unit tests for repo-init and kube-onboard-app skills and repo-init.py CLI."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import ModuleType
import unittest
from unittest import mock
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]

EXPECTED_BEADS_SYNC_SHA256 = (
    "15e7a3ffd5555f9d3d115c2ba078626671155a2e7cfe23a70aec288112e2d7b1"
)
SYNC_REMOTE_DEMO = "ssh://git@git.butakov.su:2222/nevalions/demo.git"
EXPECTED_CONFIG_REMOTE = "git+" + SYNC_REMOTE_DEMO

REPO_INIT_SKILL_DIR = ROOT / "codex-skills/.agents/skills/repo-init"
REPO_INIT_SKILL_MD = REPO_INIT_SKILL_DIR / "SKILL.md"
REPO_INIT_BEADS_SYNC = REPO_INIT_SKILL_DIR / "assets/beads-sync.sh"
REPO_INIT_SCRIPT = REPO_INIT_SKILL_DIR / "scripts/repo-init.py"
REPO_INIT_CLAUDE_LINK = ROOT / "claude-skills/.claude/skills/repo-init"

KUBE_ONBOARD_SKILL_DIR = ROOT / "codex-skills/.agents/skills/kube-onboard-app"
KUBE_ONBOARD_SKILL_MD = KUBE_ONBOARD_SKILL_DIR / "SKILL.md"
KUBE_ONBOARD_TEMPLATES = KUBE_ONBOARD_SKILL_DIR / "references/templates.md"
KUBE_ONBOARD_CLAUDE_LINK = ROOT / "claude-skills/.claude/skills/kube-onboard-app"

_REPO_INIT_MODULE: ModuleType | None = None


def _load_repo_init() -> ModuleType:
    """Dynamically load repo-init.py once via spec_from_file_location."""
    global _REPO_INIT_MODULE
    if _REPO_INIT_MODULE is not None:
        return _REPO_INIT_MODULE
    if not REPO_INIT_SCRIPT.is_file():
        raise FileNotFoundError(f"Missing repo-init.py: {REPO_INIT_SCRIPT}")
    mod_name = "repo_init_cli_under_test"
    spec = importlib.util.spec_from_file_location(mod_name, REPO_INIT_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    _REPO_INIT_MODULE = module
    return module


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _is_executable(path: Path) -> bool:
    return path.is_file() and bool(path.stat().st_mode & stat.S_IXUSR)


def _parse_frontmatter(path: Path) -> dict[str, str]:
    """Parse minimal top-level YAML frontmatter without third-party packages."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise AssertionError(f"{path} does not start with YAML frontmatter delimiter '---'")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise AssertionError(f"{path} is missing closing YAML frontmatter delimiter '---'")

    result: dict[str, str] = {}
    block_key: str | None = None
    block_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal block_key, block_lines
        if block_key is not None:
            result[block_key] = " ".join(s.strip() for s in block_lines if s.strip())
            block_key = None
            block_lines = []

    for line in lines[1:end_idx]:
        if block_key is not None:
            if line.startswith((" ", "\t")) or not line.strip():
                block_lines.append(line)
                continue
            _flush_block()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if val in {">", "|", ">-", "|-", ">+", "|+"}:
            block_key = key
            block_lines = []
        else:
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
                val = val[1:-1]
            result[key] = val

    _flush_block()
    return result


def _git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _write_fake_bd(bin_dir: Path) -> Path:
    """Create a fake bd executable that simulates `bd init` output."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    bd_path = bin_dir / "bd"
    bd_path.write_text(
        """#!/usr/bin/env python3
from pathlib import Path
import sys

args = sys.argv[1:]
if "init" in args:
    beads = Path(".beads")
    beads.mkdir(parents=True, exist_ok=True)
    config = beads / "config.yaml"
    if not config.exists():
        config.write_text(
            "# Beads configuration\\n"
            "# export.auto: true\\n"
            "# sync.remote: \\"\\"\\n"
            "# issue-prefix: \\"demo\\"\\n",
            encoding="utf-8",
        )
    gitignore = beads / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("dolt/\\n*.lock\\n", encoding="utf-8")
    claude_md = Path("CLAUDE.md")
    if not claude_md.exists():
        claude_md.write_text(
            "# Demo Repo\\n\\n"
            "<!-- BEGIN BEADS INTEGRATION -->\\n"
            "Use bd for issue tracking.\\n"
            "<!-- END BEADS INTEGRATION -->\\n",
            encoding="utf-8",
        )
sys.exit(0)
""",
        encoding="utf-8",
    )
    bd_path.chmod(0o755)
    return bd_path


def _extract_hook_commands(entries: list[object]) -> list[str]:
    """Extract command strings from flat or matcher-grouped Claude hook entries."""
    commands: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("command")
        if isinstance(cmd, str):
            commands.append(cmd)
        nested = entry.get("hooks")
        if isinstance(nested, list):
            commands.extend(_extract_hook_commands(nested))
    return commands


class _FakeHTTPResponse:
    def __init__(
        self,
        status: int,
        payload: dict[str, object],
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.code = status
        self._body = json.dumps(payload).encode("utf-8")
        self.headers: dict[str, str] = {"Content-Type": "application/json"}
        if headers:
            self.headers.update(headers)

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


def _make_http_error(
    url: str,
    status: int,
    body: str,
    headers: dict[str, str] | None = None,
) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url=url,
        code=status,
        msg=f"HTTP {status}",
        hdrs=headers,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestOnboardingSkillPackaging(unittest.TestCase):
    """Verify SKILL.md frontmatter, symlink parity, asset hash, and template coverage."""

    def test_skill_frontmatter_valid(self) -> None:
        for expected_name, skill_md in (
            ("repo-init", REPO_INIT_SKILL_MD),
            ("kube-onboard-app", KUBE_ONBOARD_SKILL_MD),
        ):
            with self.subTest(skill=expected_name):
                self.assertTrue(skill_md.is_file(), f"Missing {skill_md}")
                fm = _parse_frontmatter(skill_md)
                self.assertEqual(fm.get("name"), expected_name)
                self.assertTrue(fm.get("description", "").strip())

    def test_claude_skill_symlinks_relative_and_resolved(self) -> None:
        for name, link, canonical in (
            ("repo-init", REPO_INIT_CLAUDE_LINK, REPO_INIT_SKILL_DIR),
            ("kube-onboard-app", KUBE_ONBOARD_CLAUDE_LINK, KUBE_ONBOARD_SKILL_DIR),
        ):
            with self.subTest(skill=name):
                expected_target = f"../../../codex-skills/.agents/skills/{name}"
                self.assertTrue(link.is_symlink(), f"{link} must be a symlink")
                self.assertEqual(os.readlink(link), expected_target)
                self.assertEqual(link.resolve(), canonical.resolve())
                self.assertTrue((link / "SKILL.md").is_file())

    def test_beads_sync_asset_executable_and_sha256(self) -> None:
        self.assertTrue(REPO_INIT_BEADS_SYNC.is_file())
        self.assertTrue(_is_executable(REPO_INIT_BEADS_SYNC))
        self.assertEqual(_sha256(REPO_INIT_BEADS_SYNC), EXPECTED_BEADS_SYNC_SHA256)
        repo_init = _load_repo_init()
        self.assertEqual(repo_init.BEADS_SYNC_SHA256, EXPECTED_BEADS_SYNC_SHA256)

    def test_kube_onboard_app_covers_seven_critical_contracts(self) -> None:
        self.assertTrue(KUBE_ONBOARD_SKILL_MD.is_file())
        self.assertTrue(KUBE_ONBOARD_TEMPLATES.is_file())
        combined = (
            KUBE_ONBOARD_SKILL_MD.read_text(encoding="utf-8")
            + "\n"
            + KUBE_ONBOARD_TEMPLATES.read_text(encoding="utf-8")
        )
        required_tokens = (
            "ci-images",
            "sops set",
            "harbor-pull-secret",
            "64",
            "IngressRoute",
            "authelia-forwardauth",
            "strip-remote-headers",
            "nfs-csi",
            "xray/sidecars.yaml",
            "auto-deploy.yaml",
            "flux-notifications/alerts.yaml",
            "gcore_dns.py",
            "container.credentials",
            "uv tool install",
            "ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496",
            "--jobs 1",
            "tcp://host.docker.internal:2376",
            "cancel-in-progress: false",
            "contents: write",
            "--redact --verbose",
            "curl-auth-header",
            "packages.wolfi.dev",
            "wolfi-python314",
            "SYNC_MODE=secrets-only",
            "HARBOR_TRIVY_IMAGE",
            "env-setup.sh repo-variables",
        )
        for token in required_tokens:
            with self.subTest(contract_token=token):
                self.assertIn(token, combined)

        templates_text = KUBE_ONBOARD_TEMPLATES.read_text(encoding="utf-8")
        self.assertNotIn("COPY --from=ghcr.io/astral-sh/uv:latest", templates_text)
        self.assertNotIn("apk upgrade --no-cache", templates_text)

    def test_repo_init_covers_forgejo_ci_and_wolfi_invariants(self) -> None:
        self.assertTrue(REPO_INIT_SKILL_MD.is_file())
        text = REPO_INIT_SKILL_MD.read_text(encoding="utf-8")
        required_tokens = (
            "strictly repo-level (zero org-level)",
            "init/repos.conf",
            "render-repo-variables.sh",
            "env-setup.sh repo-variables",
            "harbor-rotator-repos",
            "harbor/init/forgejo-repos.txt",
            "pullsecret-refs-test.py",
            "SYNC_MODE=secrets-only",
            "HARBOR_TRIVY_IMAGE",
            "container.credentials",
            "uv tool install",
            "ubuntu-ci@sha256:7bed1c708c896ef0706b1bb517fb98c04ab72cbf9f68b8a5b80427a0ea7bd496",
            "--jobs 1",
            "tcp://host.docker.internal:2376",
            "cancel-in-progress: false",
            "contents: write",
            "--redact --verbose",
            "curl-auth-header",
            "packages.wolfi.dev",
            "wolfi-python314",
        )
        for token in required_tokens:
            with self.subTest(repo_init_token=token):
                self.assertIn(token, text)


class TestRepoInitBeadsWiring(unittest.TestCase):
    """Verify git init, 4-point Dolt Beads wiring, idempotency, dry-run, and drift detection."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.tmp_path = Path(self.tmp.name)
        self.fake_bd = _write_fake_bd(self.tmp_path / "bin")
        self.repo_init = _load_repo_init()

    def _init_repo(self, name: str = "demo") -> Path:
        repo_dir = self.tmp_path / name
        self.repo_init.ensure_git_repo(
            repo_dir,
            default_branch="main",
            remote_url=SYNC_REMOTE_DEMO,
        )
        return repo_dir

    def test_fresh_repo_wiring_and_idempotency(self) -> None:
        repo_dir = self._init_repo()
        _git(repo_dir, "config", "merge.beads.driver", "bd merge")

        claude_dir = repo_dir / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "echo existing-pretool",
                                    }
                                ],
                            }
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
        )

        config_text = (repo_dir / ".beads/config.yaml").read_text(encoding="utf-8")
        self.assertIn("export.auto: false", config_text)
        self.assertIn(EXPECTED_CONFIG_REMOTE, config_text)

        gitignore_text = (repo_dir / ".beads/.gitignore").read_text(encoding="utf-8")
        self.assertIn("issues.jsonl", gitignore_text)

        beads_sync = repo_dir / "scripts/beads-sync.sh"
        self.assertTrue(_is_executable(beads_sync))
        self.assertEqual(_sha256(beads_sync), self.repo_init.BEADS_SYNC_SHA256)

        for hook_name in ("pre-push", "post-merge", "post-rewrite"):
            hook_path = repo_dir / ".githooks" / hook_name
            self.assertTrue(_is_executable(hook_path), f"Hook not executable: {hook_path}")
        post_rewrite = (repo_dir / ".githooks/post-rewrite").read_text(encoding="utf-8")
        self.assertIn("cat > /dev/null", post_rewrite)

        settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        hooks = settings["hooks"]
        pre_tool_cmds = _extract_hook_commands(hooks["PreToolUse"])
        self.assertIn("echo existing-pretool", pre_tool_cmds)

        session_start_cmds = _extract_hook_commands(hooks["SessionStart"])
        matching_session_cmds = [
            cmd for cmd in session_start_cmds if "scripts/beads-sync.sh" in cmd and "pull --quiet" in cmd
        ]
        self.assertEqual(len(matching_session_cmds), 1)

        claude_md = (repo_dir / "CLAUDE.md").read_text(encoding="utf-8")
        end_marker = "<!-- END BEADS INTEGRATION -->"
        self.assertIn(end_marker, claude_md)
        self.assertIn("## Beads sync", claude_md)
        self.assertGreater(claude_md.index("## Beads sync"), claude_md.index(end_marker))

        self.assertEqual(_git(repo_dir, "config", "--get", "core.hooksPath").stdout.strip(), ".githooks")
        self.assertEqual(_git(repo_dir, "config", "--get", "beads.role").stdout.strip(), "maintainer")
        merge_driver = _git(repo_dir, "config", "--get", "merge.beads.driver", check=False)
        self.assertNotEqual(merge_driver.returncode, 0)

        self.assertTrue(self.repo_init.check_repo_beads_wiring(repo_dir)["ok"])

        # Second invocation must be idempotent.
        self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
        )

        settings_after = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        pre_tool_after = _extract_hook_commands(settings_after["hooks"]["PreToolUse"])
        self.assertIn("echo existing-pretool", pre_tool_after)
        session_start_after = _extract_hook_commands(settings_after["hooks"]["SessionStart"])
        matching_after = [
            cmd for cmd in session_start_after if "scripts/beads-sync.sh" in cmd and "pull --quiet" in cmd
        ]
        self.assertEqual(len(matching_after), 1)

        claude_md_after = (repo_dir / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertEqual(claude_md_after.count("## Beads sync"), 1)
        self.assertTrue(self.repo_init.check_repo_beads_wiring(repo_dir)["ok"])

    def test_dry_run_makes_zero_filesystem_mutations(self) -> None:
        dry_dir = self.tmp_path / "dry"
        dry_dir.mkdir()

        self.repo_init.ensure_git_repo(
            dry_dir,
            default_branch="main",
            remote_url=SYNC_REMOTE_DEMO,
            dry_run=True,
        )
        self.repo_init.wire_beads_dolt_sync(
            dry_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
            dry_run=True,
        )

        self.assertEqual(list(dry_dir.iterdir()), [])

    def test_custom_pre_push_preserved_verbatim(self) -> None:
        repo_dir = self._init_repo("custom-hook")
        hooks_dir = repo_dir / ".githooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)
        pre_push = hooks_dir / "pre-push"
        custom_content = (
            "#!/bin/sh\n"
            "set -eu\n"
            "# Custom security scan before push\n"
            "gitleaks protect --staged\n"
            "if [ -x ./scripts/beads-sync.sh ]; then\n"
            "  ./scripts/beads-sync.sh push \"$@\" || true\n"
            "fi\n"
        )
        pre_push.write_text(custom_content, encoding="utf-8")
        pre_push.chmod(0o755)

        self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
        )

        self.assertEqual(pre_push.read_text(encoding="utf-8"), custom_content)
        self.assertTrue(_is_executable(pre_push))
        self.assertTrue(self.repo_init.check_repo_beads_wiring(repo_dir)["ok"])

    def test_drift_detection_and_check_cli(self) -> None:
        repo_dir = self._init_repo("drift")
        self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
        )
        self.assertTrue(self.repo_init.check_repo_beads_wiring(repo_dir)["ok"])
        self.assertEqual(self.repo_init.main([str(repo_dir), "--check"]), 0)

        _git(repo_dir, "config", "core.hooksPath", ".git/hooks")
        self.assertFalse(self.repo_init.check_repo_beads_wiring(repo_dir)["ok"])
        self.assertEqual(self.repo_init.main([str(repo_dir), "--check"]), 1)

    def test_beads_dir_permissions_check_and_tightening(self) -> None:
        repo_dir = self._init_repo("perms")
        (repo_dir / ".beads").mkdir(mode=0o755)
        (repo_dir / ".beads").chmod(0o755)

        dry = self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
            dry_run=True,
        )
        self.assertTrue(any("chmod 0700" in item for item in dry["planned"]))
        self.assertEqual((repo_dir / ".beads").stat().st_mode & 0o777, 0o755)

        live = self.repo_init.wire_beads_dolt_sync(
            repo_dir,
            sync_remote=SYNC_REMOTE_DEMO,
            bd_bin=str(self.fake_bd),
        )
        self.assertTrue(any("chmod 0700" in item for item in live["actions"]))
        self.assertEqual((repo_dir / ".beads").stat().st_mode & 0o777, 0o700)
        checked_ok = self.repo_init.check_repo_beads_wiring(repo_dir)
        self.assertTrue(checked_ok["ok"])
        self.assertFalse(any("permissions" in w for w in checked_ok["warnings"]))

        (repo_dir / ".beads").chmod(0o755)
        checked_warn = self.repo_init.check_repo_beads_wiring(repo_dir)
        self.assertTrue(checked_warn["ok"])
        self.assertTrue(any("0o755" in w for w in checked_warn["warnings"]))


class TestCreateForgejoRepo(unittest.TestCase):
    """Verify create_forgejo_repo with mocked HTTP openers."""

    def setUp(self) -> None:
        self.repo_init = _load_repo_init()

    def test_existing_repo_returns_not_created(self) -> None:
        calls: list[tuple[str, str]] = []

        def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
            calls.append((req.get_method(), req.full_url))
            return _FakeHTTPResponse(200, {"full_name": "nevalions/demo"})

        result = self.repo_init.create_forgejo_repo(
            "demo",
            owner="nevalions",
            token="tok-existing",
            opener=opener,
        )

        self.assertFalse(result["created"])
        self.assertTrue(result["exists"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0], ("GET", "https://git.butakov.su/api/v1/repos/nevalions/demo"))

    def test_missing_personal_repo_posts_to_user_repos(self) -> None:
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET" and req.full_url.endswith("/repos/nevalions/demo"):
                raise _make_http_error(req.full_url, 404, '{"message":"not found"}')
            if req.get_method() == "GET" and req.full_url.endswith("/user"):
                return _FakeHTTPResponse(200, {"login": "nevalions"})
            if req.get_method() == "POST" and req.full_url.endswith("/user/repos"):
                return _FakeHTTPResponse(201, {"full_name": "nevalions/demo"})
            raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

        result = self.repo_init.create_forgejo_repo(
            "demo",
            owner="nevalions",
            token="tok-personal",
            private=True,
            default_branch="main",
            opener=opener,
        )

        self.assertTrue(result["created"])
        self.assertEqual(calls[-1][0], "POST")
        self.assertEqual(calls[-1][1], "https://git.butakov.su/api/v1/user/repos")
        assert calls[-1][2] is not None
        self.assertEqual(calls[-1][2].get("name"), "demo")
        self.assertTrue(calls[-1][2].get("private"))
        self.assertEqual(calls[-1][2].get("default_branch"), "main")

    def test_missing_org_repo_posts_to_org_repos(self) -> None:
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET" and req.full_url.endswith("/repos/myorg/demo"):
                raise _make_http_error(req.full_url, 404, '{"message":"not found"}')
            if req.get_method() == "GET" and req.full_url.endswith("/user"):
                return _FakeHTTPResponse(200, {"login": "nevalions"})
            if req.get_method() == "POST" and req.full_url.endswith("/orgs/myorg/repos"):
                return _FakeHTTPResponse(201, {"full_name": "myorg/demo"})
            raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

        result = self.repo_init.create_forgejo_repo(
            "demo",
            owner="myorg",
            token="tok-org",
            opener=opener,
        )

        self.assertTrue(result["created"])
        self.assertEqual(calls[-1][0], "POST")
        self.assertEqual(calls[-1][1], "https://git.butakov.su/api/v1/orgs/myorg/repos")

    def test_http_403_error_never_leaks_token(self) -> None:
        secret_token = "super-secret-forgejo-tok-987654"

        def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
            raise _make_http_error(
                req.full_url,
                403,
                f'{{"message":"forbidden for token {secret_token}"}}',
            )

        with self.assertRaises(Exception) as ctx:
            self.repo_init.create_forgejo_repo(
                "demo",
                owner="nevalions",
                token=secret_token,
                opener=opener,
            )

        self.assertNotIn(secret_token, str(ctx.exception))

    def test_preflight_scope_check_rejects_personal_and_org_repos_before_post(self) -> None:
        cases = [
            ("nevalions", "read:user, read:repository", "write:user"),
            ("myorg", "read:user, write:user, read:organization", "write:organization"),
        ]
        for owner, granted_header, expected_scope in cases:
            with self.subTest(owner=owner):
                methods_seen: list[tuple[str, str]] = []
                secret = f"tok-preflight-{owner}-xyz"

                def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
                    methods_seen.append((req.get_method(), req.full_url))
                    if req.get_method() == "GET" and f"/repos/{owner}/demo" in req.full_url:
                        raise _make_http_error(req.full_url, 404, '{"message":"not found"}')
                    if req.get_method() == "GET" and req.full_url.endswith("/user"):
                        return _FakeHTTPResponse(
                            200,
                            {"login": "nevalions"},
                            headers={"X-OAuth-Scopes": granted_header},
                        )
                    raise AssertionError(f"POST should not execute: {req.get_method()} {req.full_url}")

                with self.assertRaises(self.repo_init.ForgejoScopeError) as ctx:
                    self.repo_init.create_forgejo_repo(
                        "demo",
                        owner=owner,
                        token=secret,
                        token_source="/tmp/mock-token",
                        opener=opener,
                    )

                msg = str(ctx.exception)
                self.assertIn(expected_scope, msg)
                self.assertIn("~/.config/forgejo/token-repo-admin", msg)
                self.assertIn("--token-file", msg)
                self.assertIn("/tmp/mock-token", msg)
                self.assertNotIn(secret, msg)
                self.assertFalse(any(m == "POST" for m, _ in methods_seen))

    def test_preflight_scope_check_allows_required_scope_and_all(self) -> None:
        cases = [
            ("nevalions", "read:user, write:user", "/user/repos"),
            ("myorg", "all", "/orgs/myorg/repos"),
        ]
        for owner, granted_header, expected_suffix in cases:
            with self.subTest(owner=owner, scope=granted_header):
                calls: list[tuple[str, str]] = []

                def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
                    calls.append((req.get_method(), req.full_url))
                    if req.get_method() == "GET" and f"/repos/{owner}/demo" in req.full_url:
                        raise _make_http_error(req.full_url, 404, '{"message":"not found"}')
                    if req.get_method() == "GET" and req.full_url.endswith("/user"):
                        return _FakeHTTPResponse(
                            200,
                            {"login": "nevalions"},
                            headers={"X-OAuth-Scopes": granted_header},
                        )
                    if req.get_method() == "POST" and req.full_url.endswith(expected_suffix):
                        return _FakeHTTPResponse(201, {"full_name": f"{owner}/demo"})
                    raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

                result = self.repo_init.create_forgejo_repo(
                    "demo",
                    owner=owner,
                    token="tok-allowed",
                    token_source="/tmp/admin-token",
                    opener=opener,
                )
                self.assertTrue(result["created"])
                self.assertEqual(result["token_source"], "/tmp/admin-token")
                self.assertEqual(calls[-1][0], "POST")
                self.assertTrue(calls[-1][1].endswith(expected_suffix))

    def test_post_403_emits_actionable_scope_error_without_leaking_token(self) -> None:
        cases = [
            (
                "nevalions",
                "token does not have at least one of required scope(s): [write:user]",
                "write:user",
                {"X-Accepted-OAuth-Scopes": "write:user"},
            ),
            (
                "myorg",
                "token does not have at least one of required scope(s): [write:organization]",
                "write:organization",
                {"X-Accepted-OAuth-Scopes": "write:organization"},
            ),
        ]
        for owner, err_text, expected_scope, hdrs in cases:
            with self.subTest(owner=owner):
                secret = f"secret-403-{owner}-token-123"

                def opener(req: urllib.request.Request, timeout: float | None = None) -> _FakeHTTPResponse:
                    if req.get_method() == "GET" and f"/repos/{owner}/demo" in req.full_url:
                        raise _make_http_error(req.full_url, 404, '{"message":"not found"}')
                    if req.get_method() == "GET" and req.full_url.endswith("/user"):
                        return _FakeHTTPResponse(200, {"login": "nevalions"})
                    if req.get_method() == "POST":
                        raise _make_http_error(
                            req.full_url,
                            403,
                            json.dumps({"message": f"{err_text} ({secret})"}),
                            headers=hdrs,
                        )
                    raise AssertionError(f"Unexpected request: {req.get_method()} {req.full_url}")

                with self.assertRaises(self.repo_init.ForgejoScopeError) as ctx:
                    self.repo_init.create_forgejo_repo(
                        "demo",
                        owner=owner,
                        token=secret,
                        token_source="/tmp/token-narrow",
                        opener=opener,
                    )

                msg = str(ctx.exception)
                self.assertIn("403", msg)
                self.assertIn(expected_scope, msg)
                self.assertIn("~/.config/forgejo/token-repo-admin", msg)
                self.assertIn("--token-file", msg)
                self.assertIn("/tmp/token-narrow", msg)
                self.assertNotIn(secret, msg)

    def test_token_candidate_resolution_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            admin = tmp / "token-repo-admin"
            default = tmp / "token"
            explicit = tmp / "explicit-token"

            with self.assertRaises(FileNotFoundError) as missing_ctx:
                self.repo_init.resolve_forgejo_token_candidates(
                    None,
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                )
            self.assertIn(str(admin), str(missing_ctx.exception))
            self.assertIn(str(default), str(missing_ctx.exception))

            default.write_text("narrow-tok\n", encoding="utf-8")
            self.assertEqual(
                self.repo_init.resolve_forgejo_token_candidates(
                    None,
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                ),
                [default],
            )

            admin.write_text("admin-tok\n", encoding="utf-8")
            self.assertEqual(
                self.repo_init.resolve_forgejo_token_candidates(
                    None,
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                ),
                [admin, default],
            )

            missing_explicit = tmp / "does-not-exist"
            with self.assertRaises(FileNotFoundError):
                self.repo_init.resolve_forgejo_token_candidates(
                    str(missing_explicit),
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                )

            explicit.write_text("   \n", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.repo_init.resolve_forgejo_token_candidates(
                    str(explicit),
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                )

            explicit.write_text("explicit-tok\n", encoding="utf-8")
            self.assertEqual(
                self.repo_init.resolve_forgejo_token_candidates(
                    str(explicit),
                    default_token_file=str(default),
                    admin_token_file=str(admin),
                ),
                [explicit],
            )

    def test_main_retries_next_candidate_on_scope_error_and_scrubs_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            forgejo_dir = fake_home / ".config" / "forgejo"
            forgejo_dir.mkdir(parents=True)
            admin_tok = forgejo_dir / "token-repo-admin"
            default_tok = forgejo_dir / "token"
            admin_tok.write_text("tok-admin-narrow-111\n", encoding="utf-8")
            default_tok.write_text("tok-default-good-222\n", encoding="utf-8")
            repo_dir = tmp / "demo-repo"
            seen_tokens: list[str] = []

            def fake_create(name: str, **kwargs: object) -> dict[str, object]:
                tok = str(kwargs["token"])
                seen_tokens.append(tok)
                if tok == "tok-admin-narrow-111":
                    raise self.repo_init.ForgejoScopeError(
                        f"scope error containing {tok}"
                    )
                return {
                    "created": True,
                    "exists": True,
                    "full_name": f"nevalions/{name}",
                    "token_source": kwargs.get("token_source", ""),
                }

            stdout_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.repo_init, "create_forgejo_repo", side_effect=fake_create),
                mock.patch.object(
                    self.repo_init,
                    "ensure_git_repo",
                    return_value={"dry_run": False, "repo_dir": str(repo_dir)},
                ),
                contextlib.redirect_stdout(stdout_buf),
            ):
                rc = self.repo_init.main(
                    [str(repo_dir), "--name", "demo-repo", "--create-remote", "--json"]
                )

            self.assertEqual(rc, 0)
            self.assertEqual(seen_tokens, ["tok-admin-narrow-111", "tok-default-good-222"])
            out = stdout_buf.getvalue()
            self.assertNotIn("tok-admin-narrow-111", out)
            self.assertNotIn("tok-default-good-222", out)
            payload = json.loads(out)
            self.assertTrue(payload["forgejo"]["created"])

            def fake_create_fail(name: str, **kwargs: object) -> dict[str, object]:
                tok = str(kwargs["token"])
                raise self.repo_init.ForgejoScopeError(f"missing write:user for {tok}")

            err_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.repo_init, "create_forgejo_repo", side_effect=fake_create_fail),
                contextlib.redirect_stdout(err_buf),
            ):
                rc_fail = self.repo_init.main(
                    [str(repo_dir), "--name", "demo-repo", "--create-remote", "--json"]
                )

            self.assertEqual(rc_fail, 1)
            fail_out = err_buf.getvalue()
            self.assertNotIn("tok-admin-narrow-111", fail_out)
            self.assertNotIn("tok-default-good-222", fail_out)
            self.assertIn("[REDACTED]", fail_out)
            fail_payload = json.loads(fail_out)
            self.assertEqual(fail_payload["error_code"], "forgejo_scope_error")
            self.assertIn("http_status", fail_payload)
            self.assertIn("required_scopes", fail_payload)

    def test_main_json_emits_structured_scope_and_missing_token_error_codes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fake_home = tmp / "home"
            forgejo_dir = fake_home / ".config" / "forgejo"
            forgejo_dir.mkdir(parents=True)
            repo_dir = tmp / "demo-repo"

            missing_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                contextlib.redirect_stdout(missing_buf),
            ):
                rc_missing = self.repo_init.main(
                    [str(repo_dir), "--name", "demo-repo", "--create-remote", "--json"]
                )
            self.assertEqual(rc_missing, 1)
            missing_payload = json.loads(missing_buf.getvalue())
            self.assertFalse(missing_payload["ok"])
            self.assertEqual(missing_payload["error_code"], "forgejo_token_missing")

            tok_file = forgejo_dir / "token-repo-admin"
            secret = "tok-scope-structured-777"
            tok_file.write_text(secret + "\n", encoding="utf-8")

            def fake_create_403(name: str, **kwargs: object) -> dict[str, object]:
                raise self.repo_init.ForgejoScopeError(
                    f"HTTP 403 missing write:organization for {secret}",
                    status=403,
                    required_scopes=["write:organization"],
                )

            scope_buf = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}),
                mock.patch.object(self.repo_init, "create_forgejo_repo", side_effect=fake_create_403),
                contextlib.redirect_stdout(scope_buf),
            ):
                rc_scope = self.repo_init.main(
                    [str(repo_dir), "--name", "demo-repo", "--create-remote", "--json"]
                )
            self.assertEqual(rc_scope, 1)
            scope_out = scope_buf.getvalue()
            self.assertNotIn(secret, scope_out)
            scope_payload = json.loads(scope_out)
            self.assertEqual(scope_payload["error_code"], "forgejo_scope_error")
            self.assertEqual(scope_payload["http_status"], 403)
            self.assertEqual(scope_payload["required_scopes"], ["write:organization"])
            self.assertIn("[REDACTED]", scope_payload["error"])


if __name__ == "__main__":
    unittest.main()
