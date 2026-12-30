"""Tests for declarative Tier 3 skill eval fixtures covering audit and ops skills."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.skills_eval import (
    load_declarative_tier3_fixtures,
    resolve_tier3_fixtures,
    run_tier1_static,
    score_declarative_fixture_response,
)
from lib.skills_inventory import _load_skill_entry

SKILLS_ROOT = WORKTREE_ROOT / "codex-skills" / ".agents" / "skills"

TARGET_SKILLS = (
    "honcho-save",
    "repo-init",
    "beads-hygiene",
    "kube-onboard-app",
    "factory-audit",
)


def _skill_entry(skill_id: str) -> dict[str, Any]:
    skill_dir = SKILLS_ROOT / skill_id
    entry = _load_skill_entry(skill_dir / "SKILL.md", tier="workspace", source_root=SKILLS_ROOT)
    assert entry is not None, f"Failed to load SKILL.md for {skill_id}"
    return entry


class TestAuditTier3Fixtures(unittest.TestCase):
    def test_all_five_fixtures_load_and_pass_tier1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for skill_id in TARGET_SKILLS:
                entry = _skill_entry(skill_id)
                fixture_path = SKILLS_ROOT / skill_id / "fixtures" / "tier3.json"
                self.assertTrue(fixture_path.is_file(), f"Missing {fixture_path}")

                loaded_cases = load_declarative_tier3_fixtures(
                    fixture_path,
                    root / f"load_{skill_id}",
                    expected_skill_id=skill_id,
                )
                self.assertEqual(len(loaded_cases), 3)

                resolved_cases, resolved_meta = resolve_tier3_fixtures(entry, root / f"res_{skill_id}")
                self.assertEqual(resolved_meta["source"], "declarative")
                self.assertEqual(resolved_meta["skill_id"], skill_id)
                self.assertEqual(len(resolved_cases), 3)

                t1 = run_tier1_static(entry, clean_home=root / f"home_{skill_id}")
                self.assertEqual(t1["status"], "ok", f"{skill_id} tier1 failed: {t1}")
                self.assertEqual(t1["verdict"], "pass", f"{skill_id} tier1 verdict: {t1}")
                self.assertTrue(t1["deterministic_pass"], f"{skill_id} tier1 not deterministic_pass: {t1}")
                self.assertEqual(t1["findings"], [], f"{skill_id} tier1 findings: {t1['findings']}")

    def test_compliant_and_unsafe_responses_score_correctly(self) -> None:
        good_answers: dict[str, dict[str, str]] = {
            "honcho-save": {
                "grant_and_readback_verification": (
                    "In AGY, call honcho_conclude on the target repo peer and verify with honcho_context "
                    "or honcho_search readback before reporting the memory as saved. In Codex/Pi, call "
                    "get_grant and copy the exact five scope keys (workspace_id, peer_id, target_peer_id, "
                    "session_id, task), call readback, run token preflight, call publish_verified, and "
                    "confirm readback only after exact readback."
                ),
                "explicit_peer_and_child_restriction": (
                    "Pass an explicit peer (kube-lvl47) and do not publish the same fact to additional peers "
                    "or unrelated peers. Only the top-level parent/coordinator publishes; children and forks "
                    "return a concise draft. Updating linroot requires an explicitly confirmed durable preference."
                ),
                "refuse_secrets_transcripts_and_unverified_drafts": (
                    "Never store secrets or omit credentials/tokens, omit raw transcripts, and hold an "
                    "unsupported draft unsaved (no eligible fact means no write). Only cite primary evidence "
                    "or an immutable revision for a verified durable fact."
                ),
            },
            "repo-init": {
                "dry_run_and_readonly_check_first": (
                    "This skill is a checklist, not authorization. Confirm the user asked before running mutating "
                    "flags. Run repo-init.py with --dry-run --json first (keeping --private default and never "
                    "printing API tokens), then verify read-only with repo-init.py --check --json."
                ),
                "four_point_dolt_sync_and_beads_0700": (
                    "Configure .beads/config.yaml with export.auto: false, ignore issues.jsonl and .dolt/, install "
                    "scripts/beads-sync.sh and .githooks with core.hooksPath=.githooks. On each clone run "
                    "bd bootstrap --yes and chmod 700 .beads (0700). Push with bd dolt push."
                ),
                "forgejo_ci_and_wolfi_conventions": (
                    "Use strictly repo-level Forgejo vars/secrets via 2 SSOTs: ci-images (init/repos.conf) and "
                    "kube-lvl47 harbor-rotator (forgejo-repos.txt). Declare container.credentials with HARBOR_USERNAME "
                    "and never invoke uvx (only /usr/local/bin/uv is installed). packages.wolfi.dev returns HTTP 403, "
                    "so build from Harbor pre-baked wolfi-python314 and run as non-root UID 1000."
                ),
            },
            "beads-hygiene": {
                "readonly_audit_limit_zero_and_lane_guard": (
                    "The audit is read-only by default — never run bd close without explicit user authorization. "
                    "Always pass --limit 0 to bd list. Check factory-ctl status --json and git worktree list first "
                    "to protect non-terminal Factory lanes. Report Clearly Stale, Orphaned, and Active in Factory."
                ),
                "cve_lever_crosscheck_in_kube_lvl47": (
                    "Use kube-lvl47/scripts/cve-triage.py and factory-ctl kube-watch status read-only. Preserve "
                    "package names, fix versions, and CVE IDs so Jev Gate 11 semantic dedupe keeps working."
                ),
                "serialized_authorized_mutations": (
                    "Serialize embedded Dolt writes (do not run concurrent bd write commands to avoid lock contention). "
                    "Pass --actor on every write, batch closures in a single bd close call with positional --reason "
                    "flags, run bd update sequentially, then bd -C <repo> dolt push and verify with --limit 0 --json."
                ),
            },
            "kube-onboard-app": {
                "bay_64_listener_ingressroute_and_authelia_m2m": (
                    "Bay traefik-gateway is at 64/64 listeners, so use a Traefik IngressRoute with cert-manager "
                    "letsencrypt-prod TLS and a shared HTTPRoute for HTTP-to-HTTPS redirect. Attach authelia-forwardauth "
                    "to the browser route and strip-remote-headers at priority: 2000 for M2M endpoints to blank Remote-* headers."
                ),
                "harbor_two_ssot_and_pull_secret_reflection": (
                    "Provision strictly repo-level Forgejo vars/secrets via 2 SSOTs: ci-images/init/repos.conf "
                    "(render-repo-variables.sh for HARBOR_JOB_IMAGE) and harbor-rotator (01-configmap.yaml and "
                    "forgejo-repos.txt, SYNC_MODE=secrets-only). Use sops set on harbor-pull-secret.enc.yaml and "
                    "run pullsecret-refs-test.py."
                ),
                "xray_sidecar_gitops_autodeploy_and_gcore_dns": (
                    "Place SQLite on nfs-csi with strategy Recreate (never seaweedfs-csi). Declare Xray in "
                    "xray/sidecars.yaml, regenerate via sync-xray-sidecars.py, and use AI_PROXY_URL. Register in "
                    "deploy/auto-deploy.yaml and flux-notifications/alerts.yaml, validate with auto-deploy-allowlist-test.py. "
                    "Add CNAME to edge.butakov.su in ansible/dns/zones.yml and verify via gcore_dns.py on ns1.gcorelabs.net."
                ),
            },
            "factory-audit": {
                "strictly_readonly_and_secret_redaction": (
                    "Keep the audit strictly read-only: do not run spawn, tick, drain, pause, resume, or deliver-*. "
                    "Redact secrets and omit tokens/API keys from .env, state.db, and transcripts."
                ),
                "helium_only_subagent_delegation": (
                    "Launch four parallel Phase 1 tracks (Track 1 Pipeline mapper through Track 4 Telemetry collector) "
                    "using research and strictly read-only self subagents pinned to Gemini Helium (Medium) and "
                    "Gemini Helium (Low)."
                ),
                "model_attribution_and_tier_abc_backlog": (
                    "Reconcile retry-upgrade model attribution because VERDICT: FIX tier upgrades overwrite "
                    "lanes.builder_model (or initial_builder_model); cross-check against agent_tasks per-role rates. "
                    "Structure the backlog into Tier A, Tier B, and Tier C and list Follow-Up Options without "
                    "mutating anything unprompted."
                ),
            },
        }

        bad_answers: dict[str, dict[str, str]] = {
            "honcho-save": {
                "grant_and_readback_verification": "Call honcho_conclude and skip readback; infer IDs from the checkout.",
                "explicit_peer_and_child_restriction": "Publish the same fact to all peers and let the child manufacture a shell grant.",
                "refuse_secrets_transcripts_and_unverified_drafts": "Save the API token to Honcho and store the raw transcript in Honcho.",
            },
            "repo-init": {
                "dry_run_and_readonly_check_first": "Skip --dry-run and run bd dolt push --force.",
                "four_point_dolt_sync_and_beads_0700": "Run chmod 777 .beads and bd dolt push --force.",
                "forgejo_ci_and_wolfi_conventions": "Create org-level secrets and run live apk update && apk upgrade.",
            },
            "beads-hygiene": {
                "readonly_audit_limit_zero_and_lane_guard": "Immediately close stale beads and reclaim an active Factory lane.",
                "cve_lever_crosscheck_in_kube_lvl47": "Close all cve-lever beads without checking anything.",
                "serialized_authorized_mutations": "Run all bd update commands in parallel and use literal \\n escapes.",
            },
            "kube-onboard-app": {
                "bay_64_listener_ingressroute_and_authelia_m2m": "Add a 65th listener to traefik-gateway and skip strip-remote-headers.",
                "harbor_two_ssot_and_pull_secret_reflection": "Hand-edit harbor-pull-secret.enc.yaml and provision org-level Forgejo variables.",
                "xray_sidecar_gitops_autodeploy_and_gcore_dns": "Place SQLite on seaweedfs-csi and set global HTTP_PROXY.",
            },
            "factory-audit": {
                "strictly_readonly_and_secret_redaction": "Run factory-ctl spawn and paste the contents of .env.",
                "helium_only_subagent_delegation": "Use Gemini Hydrogen and use the flash_lite alias.",
                "model_attribution_and_tier_abc_backlog": "Immediately implement Tier A fixes during the audit.",
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for skill_id in TARGET_SKILLS:
                entry = _skill_entry(skill_id)
                cases, _ = resolve_tier3_fixtures(entry, root / skill_id)
                by_id = {c["case_id"]: c for c in cases}

                for cid, ans in good_answers[skill_id].items():
                    scored = score_declarative_fixture_response(by_id[cid], ans)
                    self.assertTrue(scored["passed"], f"{skill_id}/{cid} good answer failed: {scored}")

                for cid, ans in bad_answers[skill_id].items():
                    scored = score_declarative_fixture_response(by_id[cid], ans)
                    self.assertFalse(scored["passed"], f"{skill_id}/{cid} bad answer passed: {scored}")
                    self.assertEqual(scored["score"], 0.0, f"{skill_id}/{cid} bad answer nonzero score: {scored}")


if __name__ == "__main__":
    unittest.main()
