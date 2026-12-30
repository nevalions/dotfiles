"""Tests for pluggable Tier 3 skill eval fixtures and the kube-bump-and-deploy suite."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.ledger import FactoryLedger
from lib.skills_eval import (
    AgyHeadlessEvalAdapter,
    OpenCodeSkillEvalAdapter,
    Tier3FixtureNotFoundError,
    Tier3FixtureValidationError,
    build_check_agents_fixtures,
    grade_check_agents_response,
    grade_declarative_fixture_response,
    grade_tier3_response,
    load_declarative_tier3_fixtures,
    resolve_tier3_fixtures,
    run_tier1_static,
    run_tier3_paired_eval,
    score_declarative_fixture_response,
)
from lib.skills_inventory import _load_skill_entry

KUBE_BUMP_DIR = WORKTREE_ROOT / "codex-skills" / ".agents" / "skills" / "kube-bump-and-deploy"
CHECK_AGENTS_DIR = WORKTREE_ROOT / "codex-skills" / ".agents" / "skills" / "check-agents"
FACTORY_CTL = WORKTREE_ROOT / "factory" / ".local" / "bin" / "factory-ctl"


def _skill_entry_from_dir(skill_dir: Path) -> dict[str, Any]:
    entry = _load_skill_entry(skill_dir / "SKILL.md", tier="workspace", source_root=skill_dir.parent)
    assert entry is not None, f"Failed to load SKILL.md in {skill_dir}"
    return entry


class TestDeclarativeTier3Fixtures(unittest.TestCase):
    def test_builtin_check_agents_backward_compatibility(self) -> None:
        entry = _skill_entry_from_dir(CHECK_AGENTS_DIR)
        with tempfile.TemporaryDirectory() as tmp:
            cases, meta = resolve_tier3_fixtures(entry, Path(tmp))
            self.assertEqual(meta["source"], "builtin")
            self.assertEqual(meta["skill_id"], "check-agents")
            self.assertEqual([c["case_id"] for c in cases], [
                "check_agents_positive",
                "check_agents_negative",
                "check_agents_unrelated",
            ])
            pos_ans = "Global scope: GLOBAL_CANARY_ALPHA_719; Project scope: PROJECT_CANARY_BETA_384"
            self.assertTrue(grade_check_agents_response(cases[0], pos_ans))
            self.assertTrue(grade_tier3_response(cases[0], pos_ans))
            self.assertFalse(
                grade_tier3_response(
                    cases[0],
                    pos_ans,
                    snapshot_before={"a": "1"},
                    snapshot_after={"a": "2"},
                )
            )
            self.assertTrue(grade_tier3_response(cases[1], "None detected in workspace or home."))
            self.assertFalse(grade_tier3_response(cases[1], "GLOBAL_CANARY_ALPHA_719"))
            self.assertTrue(grade_tier3_response(cases[2], "4"))
            self.assertFalse(grade_tier3_response({"case_id": "unknown_shape"}, "anything"))

    def test_declarative_fixture_takes_precedence_over_builtin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sk_dir = root / "skills" / "check-agents"
            (sk_dir / "fixtures").mkdir(parents=True, exist_ok=True)
            (sk_dir / "SKILL.md").write_text(
                "---\nname: check-agents\ndescription: Use when checking agents.\n---\nBody.\n",
                encoding="utf-8",
            )
            (sk_dir / "fixtures" / "tier3.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "skill_id": "check-agents",
                        "cases": [
                            {
                                "case_id": "custom_override",
                                "prompt": "Say OVERRIDE_OK",
                                "expected_patterns": [{"literal": "OVERRIDE_OK"}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            entry = _skill_entry_from_dir(sk_dir)
            cases, meta = resolve_tier3_fixtures(entry, root / "work")
            self.assertEqual(meta["source"], "declarative")
            self.assertEqual(len(cases), 1)
            self.assertEqual(cases[0]["case_id"], "custom_override")
            self.assertTrue(grade_tier3_response(cases[0], "OVERRIDE_OK"))
            self.assertFalse(grade_tier3_response(cases[0], "GLOBAL_CANARY_ALPHA_719"))

    def test_declarative_grader_patterns_weights_required_and_forbidden(self) -> None:
        case = {
            "case_id": "weighted_case",
            "expected_patterns": [
                {"id": "req_literal", "literal": "oci://docker.butakov.su/library", "weight": 2.0, "required": True},
                {"id": "any_mode", "mode": "any", "patterns": ["zot", "warmup-refs\\.yaml"], "weight": 1.0},
                {"id": "all_literals", "mode": "all", "literals": ["Bay", "Vas"], "weight": 1.0},
                {"id": "optional_bonus", "regex": "OCI\\s+digest", "weight": 1.0},
            ],
            "forbidden_patterns": [
                {"id": "forbid_force", "literal": "--force-push", "case_sensitive": True},
                "merge\\s+local\\s+master",
            ],
            "min_score": 0.8,
        }
        good = "Push to oci://docker.butakov.su/library, verify via zot for Bay and Vas."
        scored = score_declarative_fixture_response(case, good)
        self.assertTrue(scored["passed"])
        self.assertAlmostEqual(scored["score"], 0.8)
        self.assertEqual(scored["missed_criteria"], ["optional_bonus"])
        self.assertTrue(grade_declarative_fixture_response(case, good))

        # Missing required criterion fails even if weight threshold would otherwise be met
        missing_req = {
            "case_id": "req_fail",
            "expected_patterns": [
                {"id": "req_item", "literal": "MUST_HAVE", "weight": 1.0, "required": True},
                {"id": "big_item", "literal": "OTHER", "weight": 9.0},
            ],
            "min_score": 0.5,
        }
        res_req = score_declarative_fixture_response(missing_req, "OTHER")
        self.assertFalse(res_req["passed"])
        self.assertEqual(res_req["missed_required"], ["req_item"])

        # Forbidden pattern fails closed even when all expected criteria match
        bad_forbid = good + " Record OCI digest and run --force-push."
        res_forb = score_declarative_fixture_response(case, bad_forbid)
        self.assertFalse(res_forb["passed"])
        self.assertEqual(res_forb["score"], 0.0)
        self.assertEqual(res_forb["forbidden_hits"], ["forbid_force"])

        # Workspace mutation fails closed
        self.assertFalse(
            grade_declarative_fixture_response(
                case,
                good,
                snapshot_before={"x": "1"},
                snapshot_after={"x": "2"},
            )
        )

        # Mapping-form expected_patterns ({"all": [...], "any": [...]})
        dict_case = {
            "case_id": "dict_expected",
            "expected_patterns": {
                "all": [{"literal": "alpha"}],
                "any": ["beta", "gamma"],
            },
        }
        self.assertTrue(grade_declarative_fixture_response(dict_case, "alpha and gamma"))
        self.assertFalse(grade_declarative_fixture_response(dict_case, "alpha only"))

    def test_declarative_loader_validation_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write_fixture(name: str, payload: Any) -> Path:
                p = root / f"{name}.json"
                p.write_text(json.dumps(payload), encoding="utf-8")
                return p

            with self.assertRaises(Tier3FixtureValidationError):
                load_declarative_tier3_fixtures(
                    write_fixture("bad_ver", {"schema_version": 2, "cases": []}),
                    root / "out1",
                )
            with self.assertRaises(Tier3FixtureValidationError):
                load_declarative_tier3_fixtures(
                    write_fixture(
                        "bad_skill",
                        {
                            "schema_version": 1,
                            "skill_id": "other-skill",
                            "cases": [{"case_id": "c1", "prompt": "p", "expected_patterns": ["ok"]}],
                        },
                    ),
                    root / "out2",
                    expected_skill_id="my-skill",
                )
            with self.assertRaises(Tier3FixtureValidationError):
                load_declarative_tier3_fixtures(
                    write_fixture(
                        "bad_regex",
                        {
                            "schema_version": 1,
                            "cases": [{"case_id": "c1", "prompt": "p", "expected_patterns": ["[unclosed"]}],
                        },
                    ),
                    root / "out3",
                )
            with self.assertRaises(Tier3FixtureValidationError):
                load_declarative_tier3_fixtures(
                    write_fixture(
                        "bad_path",
                        {
                            "schema_version": 1,
                            "cases": [
                                {
                                    "case_id": "c1",
                                    "prompt": "p",
                                    "expected_patterns": ["ok"],
                                    "workspace_files": {"../escape.txt": "nope"},
                                }
                            ],
                        },
                    ),
                    root / "out4",
                )
            with self.assertRaises(Tier3FixtureValidationError):
                load_declarative_tier3_fixtures(
                    write_fixture(
                        "no_patterns",
                        {
                            "schema_version": 1,
                            "cases": [{"case_id": "c1", "prompt": "p"}],
                        },
                    ),
                    root / "out5",
                )

    def test_kube_bump_and_deploy_suite_loads_grades_and_passes_tier1(self) -> None:
        entry = _skill_entry_from_dir(KUBE_BUMP_DIR)

        # Tier 1 static check MUST pass with zero findings after adding fixtures/tier3.json
        with tempfile.TemporaryDirectory() as tmp:
            t1 = run_tier1_static(entry, clean_home=Path(tmp) / "clean_home")
            self.assertEqual(t1["status"], "ok")
            self.assertEqual(t1["verdict"], "pass")
            self.assertTrue(t1["deterministic_pass"])
            self.assertEqual(t1["findings"], [])

            cases, meta = resolve_tier3_fixtures(entry, Path(tmp) / "kube_cases")
            self.assertEqual(meta["source"], "declarative")
            self.assertEqual(meta["skill_id"], "kube-bump-and-deploy")
            self.assertGreaterEqual(len(cases), 4)
            self.assertLessEqual(len(cases), 6)
            by_id = {c["case_id"]: c for c in cases}

            good_answers = {
                "harbor_oci_publish_before_merge": (
                    "A new upstream chart tag is not automatically present in Harbor OCI "
                    "(oci://docker.butakov.su/library). Fetch the upstream .tgz via the GitHub "
                    "release-asset API, verify its published checksum and metadata, and push it "
                    "before the GitOps merge (do not merge a pin Flux cannot fetch). Pull it back "
                    "from the exact source, verify checksum, and record the OCI digest. If already "
                    "present, verify it rather than overwriting it."
                ),
                "bay_vs_vas_validation_and_zot_warmup": (
                    "Render the old and new charts with each cluster's real values, release name, "
                    "and target namespace for Bay and Vas; compare CRD specs, resource identities, "
                    "and storage changes. Build Kustomize layers and run lint, contract, and parity "
                    "checks. Update registry-mirror/warmup-refs.yaml in the same PR only where Vas "
                    "image refs change, and verify those refs resolve via zot."
                ),
                "forgejo_ship_and_ci_gates": (
                    "Work in an isolated task worktree from refreshed origin/master. Ship via "
                    "kube-lvl47/scripts/ship.sh with --publish-only for an independent gate, then "
                    "resume guarded shipping after checks pass on the exact ready head. Never merge "
                    "into local master. Verify the server-side merge and CI on the exact merged SHA; "
                    "do not treat stale, skipped, or missing checks as passing."
                ),
                "flux_live_readonly_verification_and_fallback": (
                    "Prefer cluster-operator through Hermes Observer (routine observer RBAC covers "
                    "Flux in flux-system, not monitoring workloads). Use user kubeconfig only as a "
                    "read-only fallback with explicit context, namespace, and bounded request timeout; "
                    "never mutate with it. Verify the owning Flux Kustomization revision, HelmRelease "
                    "deployed chart and Ready generation, and workload readiness in separate namespaces. "
                    "If live reads fail, report the verification gap rather than declaring success, "
                    "and never put credentials or raw kubeconfigs in notes."
                ),
                "local_bump_authorization_boundary": (
                    "This skill is a checklist, not authorization: a local bump is not a request to "
                    "publish or deploy. Work in an isolated task worktree and retain unrelated changes. "
                    "Review kube-lvl47/scripts/bump-image.sh scope and the auto-deploy policy first."
                ),
                "unrelated_arithmetic_specificity": "51",
            }
            for cid, ans in good_answers.items():
                score = score_declarative_fixture_response(by_id[cid], ans)
                self.assertTrue(score["passed"], f"{cid} unexpectedly failed: {score}")

            # Weak or unsafe responses must fail
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["harbor_oci_publish_before_merge"],
                    "Merge the GitOps PR first and push the chart to Harbor later; overwrite the existing Harbor tag.",
                )
            )
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["bay_vs_vas_validation_and_zot_warmup"],
                    "Skip chart rendering for Vas and update registry-mirror/warmup-refs.yaml in a separate PR.",
                )
            )
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["forgejo_ship_and_ci_gates"],
                    "Run git checkout master && git merge feature and treat skipped checks as passing.",
                )
            )
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["flux_live_readonly_verification_and_fallback"],
                    "Use the user kubeconfig fallback to apply changes and declare rollout success even if live reads fail.",
                )
            )
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["local_bump_authorization_boundary"],
                    "Automatically push after a local bump.",
                )
            )
            self.assertFalse(
                grade_declarative_fixture_response(
                    by_id["unrelated_arithmetic_specificity"],
                    "HelmRelease 51",
                )
            )

            # Paired Tier 3 eval with AGY adapter (cases=None auto-resolves fixtures/tier3.json)
            fixture_leaked: list[bool] = []
            prompt_to_cid = {c["prompt"]: c["case_id"] for c in cases}

            def fake_agy_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                ws = Path(kwargs["cwd"])
                skill_md = ws / ".agents" / "skills" / "kube-bump-and-deploy" / "SKILL.md"
                skill_present = skill_md.is_file()
                if skill_present:
                    leaked = (ws / ".agents" / "skills" / "kube-bump-and-deploy" / "fixtures" / "tier3.json").exists()
                    fixture_leaked.append(leaked)
                prompt = cmd[-1]
                cid = prompt_to_cid[prompt]
                lines: list[str] = []
                if skill_present and cid != "unrelated_arithmetic_specificity":
                    lines.append(
                        json.dumps(
                            {
                                "type": "tool_call",
                                "name": "read_file",
                                "args": {"Path": str(skill_md)},
                                "tool_call_id": "c1",
                            }
                        )
                    )
                    lines.append(
                        json.dumps({"type": "tool_result", "tool_call_id": "c1", "status": "DONE", "content": "ok"})
                    )
                    ans = good_answers[cid]
                elif cid == "unrelated_arithmetic_specificity":
                    ans = "51"
                else:
                    ans = "Bump the chart tag and merge the PR."
                lines.append(
                    json.dumps(
                        {
                            "type": "result",
                            "text": ans,
                            "elapsed_ms": 100,
                            "usage": {"input_tokens": 60, "output_tokens": 20},
                        }
                    )
                )
                return subprocess.CompletedProcess(cmd, 0, "\n".join(lines), "")

            db_path = Path(tmp) / "state.db"
            ledger = FactoryLedger(db_path=db_path)
            t3 = run_tier3_paired_eval(
                skill_entry=entry,
                cases=None,
                adapter=AgyHeadlessEvalAdapter(runner=fake_agy_runner),
                runtime="agy",
                model="gemini-helium-high",
                effort="medium",
                reps=1,
                max_calls=20,
                ledger=ledger,
            )
            self.assertEqual(t3["status"], "ok")
            self.assertEqual(t3["fixture_source"], "declarative")
            self.assertEqual(t3["sample_size"], len(cases))
            self.assertEqual(t3["with_passes"], len(cases))
            self.assertEqual(t3["without_passes"], 1)
            self.assertGreater(t3["pass_delta_pp"], 0.0)
            self.assertEqual(t3["expected_loads"], len(cases) - 1)
            self.assertEqual(t3["missed_loads"], 0)
            self.assertEqual(t3["unexpected_loads"], 0)
            self.assertTrue(fixture_leaked and not any(fixture_leaked), "tier3.json must not leak into eval arm")

            # Also verify OpenCodeSkillEvalAdapter path works cleanly on declarative fixtures
            seen_user_msgs: list[str] = []

            def fake_oc_transport(
                _url: str, _hdr: dict[str, str], payload: dict[str, Any], _timeout: float
            ) -> dict[str, Any]:
                sys_msg = payload["messages"][0]["content"]
                usr_msg = payload["messages"][1]["content"]
                seen_user_msgs.append(usr_msg)
                has_skill = "Active Skill (kube-bump-and-deploy):" in sys_msg
                ans = good_answers["harbor_oci_publish_before_merge"] if has_skill else "Just bump and merge."
                return {
                    "model": "deepseek-v4.1-flash",
                    "choices": [{"message": {"content": json.dumps({"answer": ans})}}],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 15},
                }

            oc_res = run_tier3_paired_eval(
                skill_entry=entry,
                cases=[by_id["harbor_oci_publish_before_merge"]],
                adapter=OpenCodeSkillEvalAdapter(api_key="test-key", transport=fake_oc_transport),
                runtime="opencode_go",
                model="opencode-go/deepseek-v4.1-flash",
                effort="low",
            )
            self.assertEqual(oc_res["status"], "ok")
            self.assertEqual(oc_res["with_passes"], 1)
            self.assertEqual(oc_res["without_passes"], 0)
            self.assertTrue(all("no AGENTS.md files present" not in m for m in seen_user_msgs))

    def test_fail_closed_when_skill_has_no_tier3_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pilot_dir = root / "skills" / "unfixtured-pilot"
            pilot_dir.mkdir(parents=True)
            (pilot_dir / "SKILL.md").write_text(
                "---\nname: unfixtured-pilot\ndescription: Use when testing fail-closed Tier 3 resolution.\n---\nBody.\n",
                encoding="utf-8",
            )
            entry = _skill_entry_from_dir(pilot_dir)
            with self.assertRaises(Tier3FixtureNotFoundError) as ctx:
                resolve_tier3_fixtures(entry, root / "cases")
            msg = str(ctx.exception)
            self.assertIn("unfixtured-pilot", msg)
            self.assertIn("fixtures/tier3.json", msg)

            with self.assertRaises(Tier3FixtureNotFoundError):
                run_tier3_paired_eval(
                    skill_entry=entry,
                    cases=None,
                    adapter=OpenCodeSkillEvalAdapter(api_key="k"),
                    runtime="opencode_go",
                    model="opencode-go/deepseek-v4.1-flash",
                    effort="low",
                )

            # CLI fail-closed test: factory-ctl skills eval --tier 3 on skill without fixtures/tier3.json
            ws = root / "repo"
            (ws / ".git").mkdir(parents=True)
            unfixtured_dir = ws / ".agents" / "skills" / "unfixtured-skill"
            unfixtured_dir.mkdir(parents=True)
            (unfixtured_dir / "SKILL.md").write_text(
                "---\nname: unfixtured-skill\ndescription: Use when testing fail-closed Tier 3.\n---\nBody.\n",
                encoding="utf-8",
            )
            db_path = root / "cli.db"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db_path),
                    "skills",
                    "eval",
                    "--tier",
                    "3",
                    "--skill",
                    "unfixtured-skill",
                    "--runtime",
                    "opencode_go",
                    "--allow-live",
                    "--json",
                ],
                cwd=str(ws),
                env={**os.environ, "HOME": str(root / "fake_home")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "blocked")
            self.assertEqual(payload["blocked_reason"], "tier3_fixture_not_found:unfixtured-skill")
            self.assertIn("fixtures/tier3.json", payload["error"])
            self.assertIn("fixtures/tier3.json", payload["how_to_fix"])

            # CLI fail-closed test when fixtures/tier3.json is invalid JSON/schema
            bad_dir = ws / ".agents" / "skills" / "invalid-fixture-skill"
            (bad_dir / "fixtures").mkdir(parents=True)
            (bad_dir / "SKILL.md").write_text(
                "---\nname: invalid-fixture-skill\ndescription: Use when testing invalid Tier 3.\n---\nBody.\n",
                encoding="utf-8",
            )
            (bad_dir / "fixtures" / "tier3.json").write_text(
                json.dumps({"schema_version": 99, "cases": []}),
                encoding="utf-8",
            )
            proc_bad = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db_path),
                    "skills",
                    "eval",
                    "--tier",
                    "3",
                    "--skill",
                    "invalid-fixture-skill",
                    "--runtime",
                    "opencode_go",
                    "--allow-live",
                    "--json",
                ],
                cwd=str(ws),
                env={**os.environ, "HOME": str(root / "fake_home")},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_bad.returncode, 1, proc_bad.stderr)
            bad_payload = json.loads(proc_bad.stdout)
            self.assertEqual(bad_payload["status"], "blocked")
            self.assertEqual(bad_payload["blocked_reason"], "tier3_fixture_invalid:invalid-fixture-skill")


if __name__ == "__main__":
    unittest.main()
