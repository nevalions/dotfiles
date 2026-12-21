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

from lib.controller import FactoryController  # noqa: E402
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
