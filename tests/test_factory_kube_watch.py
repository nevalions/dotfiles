"""Unit tests for FlashRouter fallbacks, Jev Gates 8-9, and KubeWatcher (Alertmanager/CVE/Renovate)."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import urllib.error

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL_PATH = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.alert_reader_kubeconfig import (  # noqa: E402
    render_alert_reader_kubeconfig,
    write_kubeconfig_atomic,
)
from lib.beads import BeadDetail, BeadIssue, list_closed_beads  # noqa: E402
from lib.jev_questions import DEFAULT_ACTIVE_GATES, FactoryJevRouter, load_jevgate  # noqa: E402
from lib.kube_watch import (  # noqa: E402
    DEFAULT_CVE_CLOSED_COOLDOWN_S,
    DEFAULT_FLAP_ACTION,
    DEFAULT_FLAP_COOLDOWN_S,
    DEFAULT_FLAP_THRESHOLD,
    DEFAULT_FLAP_WINDOW_S,
    AlertmanagerClusterAuth,
    KubeWatchConfig,
    KubeWatcher,
    RenovateRepoTarget,
    WatchSignal,
    _format_bead_description,
    _merge_recurrence_entries,
    classify_semver_delta,
    collapse_cve_levers,
    collect_alertmanager_signals,
    collect_cve_triage_signals,
    collect_renovate_pr_signals,
    cve_lever_condition_key,
    cve_version_minor_branch,
    cve_version_sort_key,
    evaluate_raw_statuses_strict,
    fetch_alertmanager_alerts,
    is_operator_skip_decision,
    load_kube_watch_config,
    parse_alert_fingerprint,
    record_kube_watch_operator_skip,
    save_kube_watch_config,
    verify_kube_alert,
)
from lib.ledger import FactoryLedger  # noqa: E402
from lib.llm_router import FlashRouter, LLMProviderSpec  # noqa: E402


def _load_factory_ctl_module():
    loader = importlib.machinery.SourceFileLoader("factory_ctl_kube_watch_test", str(FACTORY_CTL_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _StubJev:
    """Deterministic fake Jev client returning configured Noul probabilities."""

    def __init__(self, probs: dict[str, float]) -> None:
        self.jg = load_jevgate()
        self.probs = probs
        self.calls: list[dict] = []

    def ask(self, state: str, questions: dict, **kwargs):
        self.calls.append({"state": state, "questions": list(questions.keys()), **kwargs})
        return {k: self.jg.Noul(self.probs.get(k, 0.5)) for k in questions}


class TestFlashRouterFallbacks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def _providers(self) -> tuple[LLMProviderSpec, ...]:
        return (
            LLMProviderSpec(
                provider="opencode-go",
                model="deepseek-v4.1-flash",
                base_url="https://opencode.ai/zen/go/v1",
                api_key_env="OPENCODE_GO_API_KEY",
                runtime="opencode_go",
                usage_source="opencode_api",
                extra_headers=(("User-Agent", "opencode/1.0"),),
                requires_opencode_session=True,
                api_key_override="k-opencode",
            ),
            LLMProviderSpec(
                provider="deepseek",
                model="deepseek-flash",
                base_url="https://api.deepseek.com/v1",
                api_key_env="DEEPSEEK_API_KEY",
                runtime="deepseek",
                usage_source="deepseek_api",
                api_key_override="k-deepseek",
            ),
        )

    def test_primary_success_and_headers(self) -> None:
        seen_headers: list[dict[str, str]] = []

        def fake_transport(url, headers, payload, timeout):
            seen_headers.append(dict(headers))
            return {
                "model": "deepseek-v4.1-flash",
                "choices": [{"message": {"content": '{"summary": "all good"}'}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 30},
            }

        router = FlashRouter(providers=self._providers(), ledger=self.ledger, transport=fake_transport)
        res = router.chat_json(system_prompt="sys", user_prompt="usr", session_id="sid-1")
        self.assertTrue(res.ok)
        self.assertFalse(res.fallback_used)
        self.assertEqual(res.provider, "opencode-go")
        self.assertEqual(res.parsed, {"summary": "all good"})
        self.assertEqual(seen_headers[0]["x-opencode-session"], "sid-1")
        self.assertEqual(seen_headers[0]["User-Agent"], "opencode/1.0")
        self.assertIsNotNone(res.usage_row)
        self.assertEqual(res.usage_row["input_tokens"], 120)

    def test_failover_and_circuit_breaker(self) -> None:
        clock = [1000.0]
        calls: list[str] = []

        def fake_transport(url, headers, payload, timeout):
            calls.append(url)
            if "opencode.ai" in url:
                raise urllib.error.HTTPError(url, 429, "rate limited", hdrs=None, fp=None)
            return {
                "model": "deepseek-flash",
                "choices": [{"message": {"content": '```json\n{"summary": "fallback ok"}\n```'}}],
                "usage": {"prompt_tokens": 80, "completion_tokens": 20},
            }

        router = FlashRouter(
            providers=self._providers(),
            ledger=self.ledger,
            transport=fake_transport,
            failure_threshold=2,
            circuit_cooldown_s=300.0,
            now_fn=lambda: clock[0],
        )

        r1 = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertTrue(r1.ok)
        self.assertTrue(r1.fallback_used)
        self.assertEqual(r1.provider, "deepseek")

        r2 = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertTrue(r2.ok)
        self.assertEqual(r2.provider, "deepseek")

        health = self.ledger.get_provider_health("opencode-go/deepseek-v4.1-flash")
        self.assertIsNotNone(health)
        assert health is not None
        self.assertTrue(health.is_open(now=clock[0]))

        calls.clear()
        r3 = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertTrue(r3.ok)
        self.assertEqual(len(calls), 1)
        self.assertIn("api.deepseek.com", calls[0])
        self.assertEqual(r3.attempts[0]["reason"], "circuit_open")

        clock[0] += 301.0
        calls.clear()
        r4 = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertTrue(r4.ok)
        self.assertEqual(len(calls), 2)

    def test_all_providers_fail_closed(self) -> None:
        def always_fail(url, headers, payload, timeout):
            raise TimeoutError("timed out")

        router = FlashRouter(providers=self._providers(), ledger=self.ledger, transport=always_fail)
        res = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertFalse(res.ok)
        self.assertIsNone(res.parsed)
        self.assertIn("transport_TimeoutError", res.error)

    def test_default_opencode_reasoning_effort_none_and_400_retry(self) -> None:
        from lib.llm_router import default_flash_providers

        defaults = default_flash_providers()
        self.assertEqual(len(defaults), 2)
        self.assertEqual(defaults[0].provider, "opencode-go")
        self.assertEqual(defaults[0].reasoning_effort, "none")
        self.assertEqual(defaults[1].provider, "deepseek")
        self.assertEqual(defaults[1].reasoning_effort, "")

        payloads: list[dict[str, object]] = []

        def retry_on_400(url, headers, payload, timeout):
            payloads.append(dict(payload))
            if "reasoning_effort" in payload:
                raise urllib.error.HTTPError(url, 400, "unsupported param", hdrs=None, fp=None)
            return {
                "model": "deepseek-v4.1-flash",
                "choices": [{"message": {"content": '{"summary": "retried ok"}'}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

        spec = LLMProviderSpec(
            provider="opencode-go",
            model="deepseek-v4.1-flash",
            base_url="https://opencode.ai/zen/go/v1",
            api_key_env="OPENCODE_GO_API_KEY",
            runtime="opencode_go",
            usage_source="opencode_api",
            extra_headers=(("User-Agent", "opencode/1.0"),),
            requires_opencode_session=True,
            reasoning_effort="none",
            api_key_override="k-opencode",
        )
        router = FlashRouter(providers=(spec,), ledger=self.ledger, transport=retry_on_400)
        res = router.chat_json(system_prompt="s", user_prompt="u")
        self.assertTrue(res.ok)
        self.assertEqual(res.parsed, {"summary": "retried ok"})
        self.assertEqual(len(payloads), 2)
        self.assertEqual(payloads[0].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", payloads[1])
        health = self.ledger.get_provider_health("opencode-go/deepseek-v4.1-flash")
        self.assertIsNotNone(health)
        assert health is not None
        self.assertEqual(health.consecutive_failures, 0)


class TestJevGates8And9(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cal_log = Path(self._tmp.name) / "jev-cal.jsonl"

    def test_default_modes_are_active(self) -> None:
        self.assertTrue(DEFAULT_ACTIVE_GATES["kube_alert_triage"])
        self.assertTrue(DEFAULT_ACTIVE_GATES["renovate_pr_safety"])

    def test_gate8_kube_alert_triage_truth_table(self) -> None:
        safe_stub = _StubJev(
            {
                "is_routine_update_or_hygiene": 0.92,
                "is_safe_gitops_remediation": 0.91,
                "touches_critical_infra_or_data": 0.05,
                "needs_human_investigation": 0.08,
            }
        )
        router = FactoryJevRouter(
            jev_client=safe_stub,
            calibration_log=self.cal_log,
            active_gates={"kube_alert_triage": True},
        )
        res = router.gate8_kube_alert_triage(
            fingerprint="kube-alert:bay:AppVersionOutdated:default:foo",
            alert={"title": "AppVersionOutdated"},
            computed={"severity": "warning", "policy_allowlisted": True, "deterministic_action": "propose"},
        )
        self.assertEqual(res.decision["action"], "auto_spawn")

        crit = router.gate8_kube_alert_triage(
            fingerprint="kube-alert:bay:NodeDown:cluster:bay-worker1",
            alert={"title": "NodeDown"},
            computed={"severity": "critical", "policy_allowlisted": True, "deterministic_action": "escalate_human"},
        )
        self.assertEqual(crit.decision["action"], "escalate_human")

        unsure_router = FactoryJevRouter(
            jev_client=_StubJev({"is_routine_update_or_hygiene": 0.52}),
            calibration_log=self.cal_log,
            active_gates={"kube_alert_triage": True},
        )
        unsure = unsure_router.gate8_kube_alert_triage(
            fingerprint="kube-alert:bay:Something:ns:app",
            alert={"title": "Something"},
            computed={"severity": "warning", "policy_allowlisted": True, "deterministic_action": "propose"},
        )
        self.assertEqual(unsure.decision["action"], "propose")
        self.assertIn("is_routine_update_or_hygiene", unsure.unsure_keys)

    def test_gate9_renovate_pr_safety_truth_table(self) -> None:
        safe_stub = _StubJev(
            {
                "is_pure_dependency_pin_bump": 0.95,
                "mentions_breaking_or_migration": 0.04,
                "touches_stateful_or_auth_runtime": 0.06,
                "has_unexplained_scope_changes": 0.03,
            }
        )
        router = FactoryJevRouter(
            jev_client=safe_stub,
            calibration_log=self.cal_log,
            active_gates={"renovate_pr_safety": True},
        )
        ok_res = router.gate9_renovate_pr_safety(
            repo="nevalions/kube-lvl47",
            pr_number=712,
            head_sha="abc123",
            pr={"title": "Update cryptography 50.0.0 to 50.0.2", "body": "patch"},
            changed_paths=["llm/image/security-requirements.txt"],
            diff_text="-cryptography==50.0.0\n+cryptography==50.0.2",
            computed={"deterministic_eligible": True},
        )
        self.assertEqual(ok_res.decision["action"], "auto_spawn_renovate")

        blocked_pre = router.gate9_renovate_pr_safety(
            repo="nevalions/kube-lvl47",
            pr_number=713,
            head_sha="def456",
            pr={"title": "Major bump", "body": ""},
            changed_paths=["authelia/base/deployment.yaml"],
            diff_text="",
            computed={"deterministic_eligible": False},
        )
        self.assertEqual(blocked_pre.decision["action"], "propose")

        risky_router = FactoryJevRouter(
            jev_client=_StubJev(
                {
                    "is_pure_dependency_pin_bump": 0.95,
                    "mentions_breaking_or_migration": 0.88,
                    "touches_stateful_or_auth_runtime": 0.05,
                    "has_unexplained_scope_changes": 0.05,
                }
            ),
            calibration_log=self.cal_log,
            active_gates={"renovate_pr_safety": True},
        )
        risky_res = risky_router.gate9_renovate_pr_safety(
            repo="nevalions/kube-lvl47",
            pr_number=714,
            head_sha="ghi789",
            pr={"title": "Update foo", "body": "BREAKING CHANGE: migration required"},
            changed_paths=["_shared/versions"],
            diff_text="",
            computed={"deterministic_eligible": True},
        )
        self.assertEqual(risky_res.decision["action"], "propose")


class _FakeForgejoClient:
    def __init__(self, pulls, statuses_by_sha, files_by_pr, branch_sha="base000", req_contexts=None) -> None:
        self._pulls = pulls
        self._statuses = statuses_by_sha
        self._files = files_by_pr
        self._branch_sha = branch_sha
        self._req_contexts = req_contexts or ["security-pr / semgrep (pull_request)"]

    def list_pulls(self, repo: str, *, state: str = "open", limit: int = 50, page: int = 1, sort: str | None = None):
        return list(self._pulls)

    def get_branch(self, repo: str, branch: str):
        return {"commit": {"id": self._branch_sha}}

    def get_branch_protection(self, repo: str, branch: str):
        return {"enable_status_check": True, "status_check_contexts": list(self._req_contexts)}

    def list_commit_statuses(self, repo: str, sha: str, **kwargs):
        return list(self._statuses.get(sha, []))

    def list_pull_files(self, repo: str, number: int, **kwargs):
        return [{"filename": p} for p in self._files.get(number, [])]

    def get_pull_diff(self, repo: str, number: int, **kwargs):
        return "-old\n+new\n"


class TestKubeWatcher(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.kube_repo = self.tmp_dir / "kube-lvl47"
        (self.kube_repo / "scripts").mkdir(parents=True)
        (self.kube_repo / "scripts" / "cve-triage.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        self.ledger = FactoryLedger(db_path=self.tmp_dir / "state.db")

    def test_semver_and_strict_statuses(self) -> None:
        self.assertEqual(classify_semver_delta("Update cryptography from 50.0.0 to 50.0.2"), "patch")
        self.assertEqual(classify_semver_delta("Update nginx from 1.29.0 to 1.30.0"), "minor")
        self.assertEqual(classify_semver_delta("Update postgres from 17.2 to 18.0"), "major")
        self.assertEqual(classify_semver_delta("Update ci/postgres-backup digest to sha256:abcdef123456"), "digest")

        strict_ok = evaluate_raw_statuses_strict(
            [
                {"id": 10, "context": "ci/test", "status": "failure"},
                {"id": 11, "context": "ci/test", "status": "success"},
                {"id": 12, "context": "renovate/stability-days", "status": "success"},
            ],
            ["ci/test"],
        )
        self.assertTrue(strict_ok["all_required_success"])
        self.assertEqual(strict_ok["stability_days_status"], "success")

        strict_skipped = evaluate_raw_statuses_strict(
            [{"id": 15, "context": "ci/test", "status": "skipped"}],
            ["ci/test"],
        )
        self.assertFalse(strict_skipped["all_required_success"])
        self.assertEqual(strict_skipped["failed_or_blocked"], ["ci/test"])

    def test_collect_alertmanager_and_cve_signals(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",))

        def fake_kubectl(args):
            payload = [
                {"labels": {"alertname": "Watchdog", "severity": "none"}, "annotations": {}},
                {
                    "labels": {"alertname": "NodeDown", "severity": "critical", "node": "bay-worker1"},
                    "annotations": {"summary": "Node bay-worker1 unreachable"},
                },
                {
                    "labels": {"alertname": "AppVersionOutdated", "severity": "warning", "app": "renovate"},
                    "annotations": {"summary": "renovate 44.17.3 -> 44.17.5"},
                },
            ]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

        sigs, ok_clusters, errs = collect_alertmanager_signals(cfg, kubectl_runner=fake_kubectl)
        self.assertEqual(errs, [])
        self.assertEqual(ok_clusters, ["bay"])
        self.assertEqual(len(sigs), 2)
        by_type = {s.source_type: s for s in sigs}
        self.assertEqual(by_type["alertmanager"].deterministic_action, "escalate_human")
        self.assertEqual(by_type["version_freshness"].policy_allowlisted, True)

        def fake_cve(argv, cwd):
            sub = argv[2]
            if sub == "aggregate":
                out = {"levers": [{"package": "openssl", "fix_version": "3.0.19", "critical": 1, "high": 4, "images": ["a", "b"]}]}
            elif sub == "waivers":
                out = {"stale": [{"cve": "CVE-2026-1111"}]}
            else:
                out = {"at_risk": [{"ref": "news-backend:v1.1.4"}]}
            return subprocess.CompletedProcess(argv, 1, stdout=json.dumps(out), stderr="")

        cve_sigs, cve_ok, cve_errs = collect_cve_triage_signals(cfg, cmd_runner=fake_cve)
        self.assertTrue(cve_ok)
        self.assertEqual(cve_errs, [])
        self.assertEqual(len(cve_sigs), 3)
        pin_sig = [s for s in cve_sigs if s.fingerprint.startswith("kube-cve-pin-risk:")][0]
        self.assertEqual(pin_sig.deterministic_action, "escalate_human")

    def test_collect_alertmanager_cve_severity_handling(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",))

        def fake_kubectl(args):
            payload = [
                {
                    "labels": {"alertname": "HarborCurrentCriticalVulnerability", "severity": "critical", "app": "harbor"},
                    "annotations": {"summary": "Critical CVE in harbor"},
                },
                {
                    "labels": {"alertname": "HighVulnerabilityCount", "severity": "warning", "app": "nginx"},
                    "annotations": {"summary": "Warning CVE in nginx"},
                },
            ]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")

        sigs, ok_clusters, errs = collect_alertmanager_signals(cfg, kubectl_runner=fake_kubectl)
        self.assertEqual(errs, [])
        self.assertEqual(ok_clusters, ["bay"])
        self.assertEqual(len(sigs), 2)
        by_sev = {s.severity: s for s in sigs}
        crit = by_sev["critical"]
        self.assertEqual(crit.source_type, "cve_lever")
        self.assertEqual(crit.priority, 1)
        self.assertEqual(crit.deterministic_action, "escalate_human")
        self.assertTrue(crit.force_human)
        warn = by_sev["warning"]
        self.assertEqual(warn.source_type, "cve_lever")
        self.assertEqual(warn.priority, 2)
        self.assertEqual(warn.deterministic_action, "propose")
        self.assertFalse(warn.force_human)

    def test_renovate_policy_and_watcher_tick_dedupe_and_resolution(self) -> None:
        target = RenovateRepoTarget(repo="nevalions/kube-lvl47", local_path=str(self.kube_repo))
        cfg = KubeWatchConfig(
            enabled=True,
            mode="propose_and_renovate",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            renovate_repos=(target,),
            watch_cves=False,
            use_jev=True,
            use_flash=False,
            sync_dolt=False,
        )

        pulls = [
            {
                "number": 720,
                "title": "Update cryptography from 50.0.0 to 50.0.2",
                "body": "Patch update",
                "draft": False,
                "merge_base": "base000",
                "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/720",
                "head": {"ref": "renovate/cryptography-50.x", "sha": "sha-safe-1", "repo": {"full_name": "nevalions/kube-lvl47"}},
                "base": {"ref": "master", "repo": {"full_name": "nevalions/kube-lvl47"}},
            },
            {
                "number": 721,
                "title": "Update authelia from 4.39.20 to 4.39.21",
                "body": "Auth patch",
                "draft": False,
                "merge_base": "base000",
                "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/721",
                "head": {"ref": "renovate/authelia-4.x", "sha": "sha-blocked-1", "repo": {"full_name": "nevalions/kube-lvl47"}},
                "base": {"ref": "master", "repo": {"full_name": "nevalions/kube-lvl47"}},
            },
        ]
        statuses = {
            "sha-safe-1": [
                {"id": 1, "context": "security-pr / semgrep (pull_request)", "status": "success"},
                {"id": 2, "context": "renovate/stability-days", "status": "success"},
            ],
            "sha-blocked-1": [
                {"id": 3, "context": "security-pr / semgrep (pull_request)", "status": "success"},
                {"id": 4, "context": "renovate/stability-days", "status": "success"},
            ],
        }
        files = {
            720: ["llm/image/security-requirements.txt"],
            721: ["authelia/base/deployment.yaml"],
        }

        alerts_payload = [
            {
                "labels": {"alertname": "NodeDown", "severity": "critical", "node": "bay-worker2"},
                "annotations": {"summary": "bay-worker2 down"},
            }
        ]
        kubectl_fail = [False]

        def fake_kubectl(args):
            if kubectl_fail[0]:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="connection refused")
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(alerts_payload), stderr="")

        created_beads: dict[str, BeadIssue] = {}
        bead_seq = [0]
        notifications: list[tuple[str, str]] = []

        def fake_create_bead(repo_root, title, **kwargs):
            bead_seq[0] += 1
            bid = f"kube-w{bead_seq[0]}"
            issue = BeadIssue(
                id=bid,
                title=title,
                status="open",
                priority=kwargs.get("priority", 2),
                repo="kube-lvl47",
                repo_path=str(repo_root),
            )
            created_beads[bid] = issue
            return issue

        def fake_list_open(repo_root):
            return list(created_beads.values()), None

        jev_stub = _StubJev(
            {
                "is_pure_dependency_pin_bump": 0.96,
                "mentions_breaking_or_migration": 0.02,
                "touches_stateful_or_auth_runtime": 0.02,
                "has_unexplained_scope_changes": 0.02,
            }
        )
        jev_router = FactoryJevRouter(
            jev_client=jev_stub,
            calibration_log=self.tmp_dir / "cal.jsonl",
            active_gates={"kube_alert_triage": False, "renovate_pr_safety": True},
        )

        watcher = KubeWatcher(
            self.ledger,
            jev_router=jev_router,
            kubectl_runner=fake_kubectl,
            forgejo_client_factory=lambda _base: _FakeForgejoClient(pulls, statuses, files),
            create_bead_fn=fake_create_bead,
            list_open_beads_fn=fake_list_open,
            notify_human_fn=lambda t, b: notifications.append((t, b)),
        )

        res1 = watcher.tick(cfg_override=cfg, force=True)
        self.assertFalse(res1["skipped"])
        self.assertEqual(len(res1["created"]), 3)
        by_fp = {c["fingerprint"]: c for c in res1["created"]}
        self.assertTrue(by_fp["renovate:nevalions/kube-lvl47#720"]["auto_labeled"])
        self.assertIn("auto-factory", by_fp["renovate:nevalions/kube-lvl47#720"]["labels"])
        self.assertFalse(by_fp["renovate:nevalions/kube-lvl47#721"]["auto_labeled"])
        self.assertEqual(by_fp["kube-alert:bay:NodeDown:cluster:bay-worker2"]["triage_action"], "escalate_human")
        self.assertEqual(len(notifications), 1)

        res2 = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(len(res2["created"]), 0)
        self.assertEqual(len(res2["updated"]), 3)

        kubectl_fail[0] = True
        res3 = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(res3["resolved"], [])
        self.assertTrue(any("connection refused" in e for e in res3["errors"]))

        kubectl_fail[0] = False
        alerts_payload.clear()
        res4 = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(len(res4["resolved"]), 1)
        self.assertEqual(res4["resolved"][0]["fingerprint"], "kube-alert:bay:NodeDown:cluster:bay-worker2")

    def test_deferred_cap_short_circuits_jev_and_flash(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            mode="propose",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_renovate=False,
            watch_cves=False,
            use_jev=True,
            use_flash=True,
            max_beads_per_tick=1,
            sync_dolt=False,
        )
        alerts = [
            {"labels": {"alertname": f"Alert{i}", "severity": "warning", "app": f"app{i}"}, "annotations": {"summary": f"s{i}"}}
            for i in range(4)
        ]
        jev_stub = _StubJev({})
        jev_router = FactoryJevRouter(jev_client=jev_stub, calibration_log=self.tmp_dir / "cap-cal.jsonl")
        flash_calls = [0]

        def fake_transport(url, headers, payload, timeout):
            flash_calls[0] += 1
            return {"model": "deepseek-v4.1-flash", "choices": [{"message": {"content": '{"summary":"ok"}'}}]}

        flash = FlashRouter(
            providers=(
                LLMProviderSpec(
                    provider="opencode-go",
                    model="deepseek-v4.1-flash",
                    base_url="https://opencode.ai/zen/go/v1",
                    api_key_env="OPENCODE_GO_API_KEY",
                    api_key_override="k",
                ),
            ),
            ledger=self.ledger,
            transport=fake_transport,
        )
        watcher = KubeWatcher(
            self.ledger,
            jev_router=jev_router,
            flash_router=flash,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=json.dumps(alerts), stderr=""),
            list_open_beads_fn=lambda _: ([], None),
        )
        res = watcher.tick(cfg_override=cfg, force=True, dry_run=True)
        self.assertEqual(len(res["created"]), 1)
        self.assertEqual(len(res["updated"]), 3)
        self.assertEqual(flash_calls[0], 1)
        self.assertEqual(len(jev_stub.calls), 1)

    def test_cli_kube_watch_init_pause_resume_status(self) -> None:
        mod = _load_factory_ctl_module()
        cfg_path = self.tmp_dir / "kube-watch.json"
        db_path = self.tmp_dir / "cli.db"

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = mod.main(
                [
                    "--db",
                    str(db_path),
                    "kube-watch",
                    "init",
                    "--mode",
                    "propose_and_renovate",
                    "--kube-repo",
                    str(self.kube_repo),
                    "--cluster",
                    "bay",
                    "--config",
                    str(cfg_path),
                ]
            )
        self.assertEqual(rc, 0)
        loaded = load_kube_watch_config(config_path=cfg_path)
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.mode, "propose_and_renovate")
        self.assertEqual(loaded.clusters, ("bay",))

        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(mod.main(["--db", str(db_path), "kube-watch", "pause", "--config", str(cfg_path)]), 0)
        self.assertTrue(load_kube_watch_config(config_path=cfg_path).paused)

        with mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(mod.main(["--db", str(db_path), "kube-watch", "resume", "--config", str(cfg_path)]), 0)
        self.assertFalse(load_kube_watch_config(config_path=cfg_path).paused)

        st_buf = io.StringIO()
        with mock.patch("sys.stdout", st_buf):
            self.assertEqual(mod.main(["--db", str(db_path), "kube-watch", "status", "--config", str(cfg_path)]), 0)
        st = json.loads(st_buf.getvalue())
        self.assertIn("config", st)
        self.assertIn("tracked_items", st)
        self.assertIn("flash_providers_health", st)

    def test_classify_semver_delta_handles_renovate_markdown_backticks_and_links(self) -> None:
        from lib.kube_watch import classify_semver_delta

        self.assertEqual(
            classify_semver_delta(
                "chore(deps): update docker.butakov.su/library/news-writer-parser docker tag to v0.2.119",
                "| Package | Change |\n| --- | --- |\n| news-writer-parser | `v0.2.118` -> `v0.2.119` |",
            ),
            "patch",
        )
        self.assertEqual(
            classify_semver_delta(
                "chore(deps): update actions/checkout action to v4.4.0",
                "| actions/checkout | [`v4.3.0`](https://github.com/actions/checkout) -> [`v4.4.0`](https://github.com/actions/checkout) |",
            ),
            "minor",
        )

    def test_flapping_alert_dedupes_against_open_bead_after_resolved(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            paused=False,
            mode="propose_and_renovate",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
        )
        created_beads: list[BeadIssue] = []

        def fake_create(repo_root: str, title: str, **kwargs) -> BeadIssue:
            issue = BeadIssue(
                id=f"kube-flap-{len(created_beads) + 1}",
                title=title,
                status="open",
                priority=int(kwargs.get("priority", 1)),
                repo="kube-lvl47",
                repo_path=repo_root,
            )
            created_beads.append(issue)
            return issue

        alert_payload = json.dumps([
            {
                "status": {"state": "active"},
                "labels": {
                    "alertname": "EtcdWalFsyncVerySlow",
                    "severity": "critical",
                    "instance": "192.168.10.13:2381",
                },
                "annotations": {"summary": "etcd WAL fsync slow"},
            }
        ])
        state = {"active": True}

        def fake_kubectl(args: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=alert_payload if state["active"] else "[]", stderr="")

        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=fake_kubectl,
            list_open_beads_fn=lambda _r: (list(created_beads), ""),
            create_bead_fn=fake_create,
        )

        # 1st tick: fires -> creates 1 bead
        r1 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(len(r1["created"]), 1)
        self.assertEqual(len(created_beads), 1)

        # 2nd tick: transiently resolves -> marks kube_watch_item resolved, bead remains open
        state["active"] = False
        r2 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(len(r2["resolved"]), 1)

        # 3rd tick: fires again -> MUST dedupe against still-open bead, NOT create a duplicate!
        state["active"] = True
        r3 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(len(r3["created"]), 0)
        self.assertEqual(len(created_beads), 1)
        self.assertEqual(r3["updated"][0]["bead_id"], "kube-flap-1")

    def test_kube_watch_auto_resolves_alerts_when_alertmanager_clears_including_cve_alert(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            paused=False,
            mode="propose",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
        )
        created_beads: dict[str, BeadIssue] = {}
        seq = [0]

        def fake_create(repo_root: str, title: str, **kwargs) -> BeadIssue:
            seq[0] += 1
            bid = f"kube-clr-{seq[0]}"
            issue = BeadIssue(
                id=bid,
                title=title,
                status="open",
                priority=int(kwargs.get("priority", 1)),
                repo="kube-lvl47",
                repo_path=str(repo_root),
            )
            created_beads[bid] = issue
            return issue

        alerts_payload = [
            {
                "labels": {"alertname": "NodeDown", "severity": "critical", "node": "bay-w1"},
                "annotations": {"summary": "NodeDown bay-w1"},
            },
            {
                "labels": {
                    "alertname": "HarborCriticalVulnerabilities",
                    "severity": "critical",
                    "namespace": "harbor",
                    "app": "harbor",
                },
                "annotations": {"summary": "Harbor reports 62 critical CVEs"},
            },
        ]

        def fake_notify(title: str, body: str) -> None:
            self.ledger.open_alert(
                title,
                body=body,
                source="kube_watch",
                repo="kube-lvl47",
                repo_path=str(self.kube_repo),
            )

        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=json.dumps(alerts_payload), stderr=""),
            list_open_beads_fn=lambda _r: (list(created_beads.values()), None),
            create_bead_fn=fake_create,
            notify_human_fn=fake_notify,
        )

        r1 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(len(r1["created"]), 2)
        by_fp = {c["fingerprint"]: c for c in r1["created"]}
        harbor_fp = "kube-alert:bay:HarborCriticalVulnerabilities:harbor:harbor"
        self.assertIn(harbor_fp, by_fp)
        harbor_bead = by_fp[harbor_fp]["bead_id"]
        self.ledger.open_alert(
            f"[kube/bay] HarborCriticalVulnerabilities (harbor)",
            body=f"Bead: {harbor_bead} (kube-lvl47)\nHarbor reports 62 critical CVEs",
            source="kube_watch",
            issue_id=harbor_bead,
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )
        unrelated, _ = self.ledger.open_alert("Manual CEO alert", source="ceo_notify", body="keep open")
        self.assertEqual(len(self.ledger.list_alerts(open_only=True)), 3)

        alerts_payload.clear()
        r2 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        resolved_fps = {item["fingerprint"] for item in r2["resolved"]}
        self.assertIn("kube-alert:bay:NodeDown:cluster:bay-w1", resolved_fps)
        self.assertIn(harbor_fp, resolved_fps)
        self.assertEqual(len(r2["alerts_resolved"]), 2)
        self.assertTrue(all(a["resolved_by"] == "kube_watch_resolved" for a in r2["alerts_resolved"]))

        still_open = self.ledger.list_alerts(open_only=True)
        self.assertEqual([a.alert_id for a in still_open], [unrelated.alert_id])

    def test_kube_watch_resolves_preexisting_resolved_item_and_externally_closed_bead(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            paused=False,
            mode="propose",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:OldCleared:ns:pod",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] OldCleared (ns/pod)",
            severity="critical",
            bead_id="kube-old1",
            triage_action="escalate_human",
            status="open",
        )
        self.ledger.mark_kube_watch_resolved("kube-alert:bay:OldCleared:ns:pod")
        al_old, _ = self.ledger.open_alert(
            "[kube/bay] OldCleared (ns/pod)",
            body="Bead: kube-old1 (kube-lvl47)\nAlready cleared earlier",
            source="kube_watch",
            issue_id="kube-old1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )

        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:ClosedBead:ns:pod",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] ClosedBead (ns/pod)",
            severity="critical",
            bead_id="kube-ext1",
            triage_action="escalate_human",
            status="open",
        )
        al_ext, _ = self.ledger.open_alert(
            "[kube/bay] ClosedBead (ns/pod)",
            body="Bead: kube-ext1 (kube-lvl47)\nStill firing until closed",
            source="kube_watch",
            issue_id="kube-ext1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )

        still_firing = json.dumps([
            {
                "labels": {"alertname": "ClosedBead", "severity": "critical", "namespace": "ns", "pod": "pod"},
                "annotations": {"summary": "Still firing"},
            }
        ])

        beads_err = ["bd unavailable"]
        open_beads = [
            BeadIssue(
                id="kube-old1",
                title="[kube/bay] OldCleared (ns/pod)",
                status="open",
                priority=1,
                repo="kube-lvl47",
                repo_path=str(self.kube_repo),
            )
        ]

        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=still_firing, stderr=""),
            list_open_beads_fn=lambda _r: (list(open_beads), beads_err[0]),
            create_bead_fn=lambda repo_root, title, **kw: BeadIssue(
                id="kube-new",
                title=title,
                status="open",
                priority=1,
                repo="kube-lvl47",
                repo_path=str(repo_root),
            ),
        )

        # First tick: bd fails -> al_old resolves via preexisting resolved watch item, al_ext must NOT falsely resolve!
        r1 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        resolved_map1 = {a["alert_id"]: a["resolved_by"] for a in r1["alerts_resolved"]}
        self.assertEqual(resolved_map1.get(al_old.alert_id), "kube_watch_resolved")
        self.assertNotIn(al_ext.alert_id, resolved_map1)
        self.assertEqual([a.alert_id for a in self.ledger.list_alerts(open_only=True)], [al_ext.alert_id])

        # Second tick: bd succeeds and kube-ext1 is absent (closed externally) -> al_ext resolves via bead_closed!
        beads_err[0] = None
        r2 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        resolved_map2 = {a["alert_id"]: a["resolved_by"] for a in r2["alerts_resolved"]}
        self.assertEqual(resolved_map2.get(al_ext.alert_id), "bead_closed")
        self.assertEqual(self.ledger.list_alerts(open_only=True), [])

    def test_kube_watch_skips_bead_creation_when_list_open_beads_fails(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            paused=False,
            mode="propose",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
        )
        alerts_payload = json.dumps([
            {
                "labels": {"alertname": "StalwartOutboundTempFail", "severity": "warning", "namespace": "cluster"},
                "annotations": {"summary": "Stalwart temp fail"},
            }
        ])
        created_calls: list[str] = []
        beads_err: list[str | None] = ["Command '['bd', 'list']' timed out after 10 seconds"]
        existing_open: list[BeadIssue] = [
            BeadIssue(
                id="kube-jwvw",
                title="[kube/bay] StalwartOutboundTempFail (cluster/cluster)",
                status="open",
                priority=1,
                repo="kube-lvl47",
                repo_path=str(self.kube_repo),
            )
        ]

        def _create(repo_root, title, **kw):
            created_calls.append(title)
            return BeadIssue(
                id="kube-dup",
                title=title,
                status="open",
                priority=1,
                repo="kube-lvl47",
                repo_path=str(repo_root),
            )

        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout=alerts_payload, stderr=""),
            list_open_beads_fn=lambda _r: ([], beads_err[0]) if beads_err[0] else (list(existing_open), None),
            create_bead_fn=_create,
        )

        # First tick: bd timed out -> must NOT create a duplicate bead!
        r1 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(r1["created"], [])
        self.assertEqual(created_calls, [])
        self.assertTrue(any(u.get("action") == "skipped_bead_list_error" for u in r1["updated"]))

        # Second tick: bd succeeds and returns existing open bead -> title-dedupes to kube-jwvw, still zero creations.
        beads_err[0] = None
        r2 = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(r2["created"], [])
        self.assertEqual(created_calls, [])
        self.assertTrue(any(u.get("bead_id") == "kube-jwvw" and u.get("action") == "title_deduped" for u in r2["updated"]))

    def test_renovate_empty_diff_and_closed_bead_same_sha_dedupe(self) -> None:
        target = RenovateRepoTarget(repo="nevalions/kube-lvl47", local_path=str(self.kube_repo))
        cfg = KubeWatchConfig(
            enabled=True,
            mode="propose_and_renovate",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            renovate_repos=(target,),
            watch_alerts=False,
            watch_cves=False,
            use_jev=True,
            use_flash=False,
            sync_dolt=False,
        )

        pulls = [
            {
                "number": 682,
                "title": "chore(deps): update docker.butakov.su/library/scenario-writer-backend docker tag to v0.0.166",
                "body": "Patch update",
                "draft": False,
                "merge_base": "oldbase",
                "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/682",
                "head": {"ref": "renovate/scenario-writer-backend-0.x", "sha": "sha-stale-1", "repo": {"full_name": "nevalions/kube-lvl47"}},
                "base": {"ref": "master", "repo": {"full_name": "nevalions/kube-lvl47"}},
            }
        ]
        statuses = {
            "sha-stale-1": [{"id": 1, "context": "security-pr / semgrep (pull_request)", "status": "success"}],
            "sha-rebased-2": [{"id": 2, "context": "security-pr / semgrep (pull_request)", "status": "success"}],
        }
        files = {682: ["scenario-writer/overlays/prod/kustomization.yaml"]}

        class _EmptyDiffClient(_FakeForgejoClient):
            def get_pull_diff(self, repo: str, number: int, **kwargs):
                return ""

        created_beads: dict[str, BeadIssue] = {}
        seq = [0]

        def fake_create_bead(repo_root, title, **kwargs):
            seq[0] += 1
            bid = f"kube-r{seq[0]}"
            issue = BeadIssue(
                id=bid,
                title=title,
                status="open",
                priority=kwargs.get("priority", 2),
                repo="kube-lvl47",
                repo_path=str(repo_root),
            )
            created_beads[bid] = issue
            return issue

        jev_stub = _StubJev(
            {
                "is_pure_dependency_pin_bump": 0.96,
                "mentions_breaking_or_migration": 0.02,
                "touches_stateful_or_auth_runtime": 0.02,
                "has_unexplained_scope_changes": 0.02,
            }
        )
        jev_router = FactoryJevRouter(
            jev_client=jev_stub,
            calibration_log=self.tmp_dir / "cal-empty.jsonl",
            active_gates={"kube_alert_triage": False, "renovate_pr_safety": True},
        )
        watcher = KubeWatcher(
            self.ledger,
            jev_router=jev_router,
            forgejo_client_factory=lambda _base: _EmptyDiffClient(pulls, statuses, files),
            create_bead_fn=fake_create_bead,
            list_open_beads_fn=lambda _r: (list(created_beads.values()), None),
        )

        r1 = watcher.tick(cfg_override=cfg, force=True, sources=("renovate",))
        self.assertEqual(len(r1["created"]), 1)
        self.assertFalse(r1["created"][0]["auto_labeled"])
        self.assertNotIn("auto-factory", r1["created"][0]["labels"])

        # Simulate closing the bead as a zero-diff duplicate while PR #682 remains open at the same head_sha.
        created_beads.clear()
        r2 = watcher.tick(cfg_override=cfg, force=True, sources=("renovate",))
        self.assertEqual(r2["created"], [])
        self.assertEqual(len(r2["updated"]), 1)
        self.assertEqual(r2["updated"][0]["action"], "deduped")

        # Pushing a new head_sha re-evaluates cleanly.
        pulls[0]["head"]["sha"] = "sha-rebased-2"
        r3 = watcher.tick(cfg_override=cfg, force=True, sources=("renovate",))
        self.assertEqual(len(r3["created"]), 1)

    def test_verify_kube_alert_live_firing_and_workload_inspection(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            kube_repo=str(self.kube_repo),
            clusters=("bay", "vas"),
            sync_dolt=False,
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:NewsWriterSourcesSpoiled:news-writer:news-writer",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] NewsWriterSourcesSpoiled (news-writer/news-writer)",
            severity="warning",
            bead_id="kube-bwps",
            status="open",
        )
        kubectl_calls: list[list[str]] = []

        def fake_kubectl(args: list[str]) -> subprocess.CompletedProcess[str]:
            kubectl_calls.append(list(args))
            if "--raw" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=json.dumps([
                        {
                            "labels": {
                                "alertname": "NewsWriterSourcesSpoiled",
                                "namespace": "news-writer",
                                "app": "news-writer",
                                "severity": "warning",
                            },
                            "annotations": {"summary": "NewsWriter sources spoiled"},
                            "startsAt": "2026-12-12T10:00:00Z",
                        }
                    ]),
                    stderr="",
                )
            if "pods" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=json.dumps({
                        "items": [
                            {
                                "metadata": {"name": "news-writer-123", "labels": {"app": "news-writer"}},
                                "spec": {"nodeName": "bay-1", "containers": [{"name": "app", "env": [{"name": "SECRET_KEY", "value": "should_never_leak"}]}]},
                                "status": {
                                    "phase": "Running",
                                    "containerStatuses": [
                                        {
                                            "name": "app",
                                            "ready": False,
                                            "restartCount": 2,
                                            "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                                            "lastState": {"terminated": {"reason": "Error", "exitCode": 1}},
                                        }
                                    ],
                                },
                            }
                        ]
                    }),
                    stderr="",
                )
            if "jobs" in args:
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"items": []}), stderr="")
            if "cronjobs" in args:
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"items": []}), stderr="")
            if "events" in args:
                return subprocess.CompletedProcess(
                    args,
                    0,
                    stdout=json.dumps({
                        "items": [
                            {
                                "reason": "BackOff",
                                "message": "Back-off restarting failed container",
                                "involvedObject": {"kind": "Pod", "name": "news-writer-123"},
                                "count": 4,
                                "lastTimestamp": "2026-12-12T10:05:00Z",
                            }
                        ]
                    }),
                    stderr="",
                )
            if "logs" in args:
                return subprocess.CompletedProcess(args, 0, stdout="ERR: source feed timeout\n", stderr="")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="unexpected")

        closed_calls: list[str] = []
        res = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-bwps",
            tail_lines=999,
            auto_close=True,
            kubectl_runner=fake_kubectl,
            close_bead_fn=lambda _r, iid, **kw: closed_calls.append(iid) or {"ok": True},
            now_fn=lambda: 1700000000.0,
        )
        self.assertTrue(res["verified"])
        self.assertTrue(res["firing"])
        self.assertEqual(res["recommended_verdict"], "investigate")
        self.assertFalse(res["auto_closed"])
        self.assertEqual(res["auto_close_reason"], "alert_still_firing")
        self.assertEqual(closed_calls, [])
        self.assertIsNotNone(res["workload_inspection"])
        self.assertEqual(len(res["workload_inspection"]["pods"]), 1)
        self.assertEqual(res["workload_inspection"]["pods"][0]["restarts"], 2)
        self.assertNotIn("should_never_leak", json.dumps(res))
        # Verify --tail was clamped to 200 and --previous was fetched.
        log_cmds = [c for c in kubectl_calls if "logs" in c]
        self.assertEqual(len(log_cmds), 2)
        self.assertTrue(all("--tail=200" in c for c in log_cmds))
        self.assertTrue(any("--previous" in c for c in log_cmds))
        # Verify zero secrets/configmaps/mutating verbs were invoked.
        for cmd in kubectl_calls:
            for forbidden in ("secret", "secrets", "configmap", "exec", "apply", "delete", "patch"):
                self.assertNotIn(forbidden, cmd)

        # Ad-hoc invocation without issue_id also works.
        adhoc = verify_kube_alert(
            cfg_override=cfg,
            cluster="bay",
            alertname="NewsWriterSourcesSpoiled",
            namespace="news-writer",
            tail_lines=0,
            kubectl_runner=fake_kubectl,
            now_fn=lambda: 1700000000.0,
        )
        self.assertTrue(adhoc["verified"])
        self.assertTrue(adhoc["firing"])
        self.assertTrue(any("--tail=1" in c for c in kubectl_calls if "logs" in c))

    def test_verify_kube_alert_cleared_read_only_and_auto_close(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",), sync_dolt=False)
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:CronJobFailing:media:sync-job",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] CronJobFailing (media/sync-job)",
            severity="warning",
            bead_id="kube-cj1",
            status="open",
        )
        self.ledger.open_alert(
            "[kube/bay] CronJobFailing (media/sync-job)",
            body="Bead: kube-cj1 (kube-lvl47)",
            source="kube_watch",
            issue_id="kube-cj1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )
        self.ledger.upsert_proactive_proposal(
            dedupe_key="kube-lvl47:kube-cj1",
            issue_id="kube-cj1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
            machine="master",
            title="[kube/bay] CronJobFailing (media/sync-job)",
        )

        closed_calls: list[tuple[str, str, bool]] = []
        kubectl_empty = lambda args: subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        bead_open = BeadDetail(
            id="kube-cj1",
            title="[kube/bay] CronJobFailing (media/sync-job)",
            status="open",
            priority=2,
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )

        # Read-only check (auto_close=False): zero mutations.
        ro = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-cj1",
            auto_close=False,
            kubectl_runner=kubectl_empty,
            get_bead_detail_fn=lambda _r, _id: (bead_open, None),
            close_bead_fn=lambda _r, iid, **kw: closed_calls.append((iid, kw["reason"], kw["push_dolt"])) or {"ok": True},
            now_fn=lambda: 1700000100.0,
        )
        self.assertTrue(ro["verified"])
        self.assertFalse(ro["firing"])
        self.assertEqual(ro["recommended_verdict"], "stale")
        self.assertFalse(ro["auto_closed"])
        self.assertIsNone(ro["workload_inspection"])
        self.assertEqual(closed_calls, [])
        self.assertEqual(self.ledger.get_kube_watch_item("kube-alert:bay:CronJobFailing:media:sync-job").status, "open")
        self.assertEqual(len(self.ledger.list_alerts(open_only=True)), 1)

        # Auto-close check: resolves SQLite + closes bead with UTC timestamp & evidence.
        ac = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-cj1",
            auto_close=True,
            no_push=True,
            kubectl_runner=kubectl_empty,
            get_bead_detail_fn=lambda _r, _id: (bead_open, None),
            close_bead_fn=lambda _r, iid, **kw: closed_calls.append((iid, kw["reason"], kw["push_dolt"])) or {"ok": True},
            now_fn=lambda: 1700000100.0,
        )
        self.assertTrue(ac["verified"])
        self.assertFalse(ac["firing"])
        self.assertTrue(ac["auto_closed"])
        self.assertEqual(ac["auto_close_reason"], "verified_cleared")
        self.assertEqual(len(closed_calls), 1)
        self.assertEqual(closed_calls[0][0], "kube-cj1")
        self.assertIn(ac["checked_at"], closed_calls[0][1])
        self.assertFalse(closed_calls[0][2])
        item = self.ledger.get_kube_watch_item("kube-alert:bay:CronJobFailing:media:sync-job")
        self.assertEqual(item.status, "resolved")
        self.assertEqual(item.meta.get("verified_cleared_at"), ac["checked_at"])
        self.assertEqual(self.ledger.list_alerts(open_only=True), [])
        self.assertEqual(self.ledger.list_proactive_proposals(status="pending"), [])
        triage = self.ledger.get_proactive_triage("kube-lvl47:kube-cj1")
        self.assertIsNotNone(triage)
        self.assertEqual(triage.verdict, "stale")

    def test_verify_kube_alert_related_firing_and_lane_and_dry_run_guards(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",), sync_dolt=False)
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:StaleFailedPods:media:pod-a",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] StaleFailedPods (media/pod-a)",
            severity="warning",
            bead_id="kube-sfp1",
            status="open",
        )
        # Same alertname + namespace firing on pod-b.
        related_payload = json.dumps([
            {"labels": {"alertname": "StaleFailedPods", "namespace": "media", "pod": "pod-b", "severity": "warning"}}
        ])
        kubectl_rel = lambda args: subprocess.CompletedProcess(
            args,
            0,
            stdout=related_payload if "--raw" in args else json.dumps({"items": []}),
            stderr="",
        )
        res = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-sfp1",
            auto_close=True,
            kubectl_runner=kubectl_rel,
            close_bead_fn=lambda *_a, **_kw: self.fail("should not close"),
        )
        self.assertTrue(res["verified"])
        self.assertFalse(res["firing"])
        self.assertEqual(len(res["related_firing_alerts"]), 1)
        self.assertFalse(res["auto_closed"])
        self.assertEqual(res["auto_close_reason"], "related_alert_still_firing")
        self.assertEqual(res["recommended_verdict"], "investigate")
        self.assertIsNotNone(res["workload_inspection"])

        # Dry-run guard when cleared.
        kubectl_empty = lambda args: subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
        dr = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-sfp1",
            auto_close=True,
            dry_run=True,
            kubectl_runner=kubectl_empty,
            close_bead_fn=lambda *_a, **_kw: self.fail("should not close in dry_run"),
        )
        self.assertFalse(dr["auto_closed"])
        self.assertEqual(dr["auto_close_reason"], "dry_run")

        # Active lane guard when cleared.
        self.ledger.create_lane(
            lane_id="lane-sfp1",
            issue_id="kube-sfp1",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            worktree_path=str(self.tmp_dir / "wt"),
            branch="factory/kube-sfp1",
            base_branch="master",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=2,
            builder_model="gemini-helium-high",
        )
        al = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=cfg,
            issue_id="kube-sfp1",
            auto_close=True,
            kubectl_runner=kubectl_empty,
            close_bead_fn=lambda *_a, **_kw: self.fail("should not close with active lane"),
        )
        self.assertFalse(al["auto_closed"])
        self.assertEqual(al["auto_close_reason"], "active_lane_running")

    def test_verify_kube_alert_fail_closed_and_bead_fallback_colon_target(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay", "vas"), sync_dolt=False)
        # Fail-closed on Forbidden.
        err_res = verify_kube_alert(
            cfg_override=cfg,
            cluster="bay",
            alertname="NewsWriterSourcesSpoiled",
            auto_close=True,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 1, stdout="", stderr="Error from server (Forbidden)"),
        )
        self.assertFalse(err_res["verified"])
        self.assertIsNone(err_res["firing"])
        self.assertEqual(err_res["status"], "error")
        self.assertFalse(err_res["auto_closed"])

        # Unknown cluster rejected fail-closed.
        unk_res = verify_kube_alert(
            cfg_override=cfg,
            cluster="prod-unknown",
            alertname="NewsWriterSourcesSpoiled",
        )
        self.assertFalse(unk_res["verified"])
        self.assertIn("unknown_cluster", unk_res["error"])

        # Bead fallback with colons in target (instance=192.168.10.13:2381).
        parsed_fp = parse_alert_fingerprint("kube-alert:bay:EtcdHighCommitDurations:kube-system:192.168.10.13:2381")
        self.assertIsNotNone(parsed_fp)
        self.assertEqual(parsed_fp["target"], "192.168.10.13:2381")

        bead = BeadDetail(
            id="kube-etcd1",
            title="[kube/bay] EtcdHighCommitDurations (kube-system/192.168.10.13:2381)",
            description="Source: alertmanager\nCluster: bay\nFingerprint: kube-alert:bay:EtcdHighCommitDurations:kube-system:192.168.10.13:2381\n",
            status="open",
            priority=2,
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
        )
        fb = verify_kube_alert(
            cfg_override=cfg,
            issue_id="kube-etcd1",
            get_bead_detail_fn=lambda _r, _id: (bead, None),
            kubectl_runner=lambda args: subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps([
                    {"labels": {"alertname": "EtcdHighCommitDurations", "namespace": "kube-system", "instance": "192.168.10.13:2381"}}
                ]),
                stderr="",
            ),
        )
        self.assertTrue(fb["verified"])
        self.assertTrue(fb["firing"])
        self.assertEqual(fb["target"], "192.168.10.13:2381")

    def test_cli_kube_watch_verify_and_remote_sync(self) -> None:
        mod = _load_factory_ctl_module()
        db_path = self.tmp_dir / "cli.db"
        cfg_path = self.tmp_dir / "kw.json"
        save_kube_watch_config(
            KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",), sync_dolt=False),
            config_path=cfg_path,
        )
        ledger = FactoryLedger(db_path=db_path)
        ledger.open_alert("Alert", body="Bead: kube-cli1", source="kube_watch", issue_id="kube-cli1", repo="kube-lvl47")
        ledger.upsert_proactive_proposal(
            dedupe_key="kube-lvl47:kube-cli1",
            issue_id="kube-cli1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
            machine="master",
            title="Alert",
        )

        # CLI returns 0 when verified=True, 1 when verified=False.
        buf = io.StringIO()
        with mock.patch.object(mod, "verify_kube_alert", return_value={"verified": True, "firing": False}), mock.patch("sys.stdout", buf):
            rc_ok = mod.main(["--db", str(db_path), "kube-watch", "verify", "kube-cli1", "--config", str(cfg_path), "--json"])
        self.assertEqual(rc_ok, 0)
        self.assertTrue(json.loads(buf.getvalue())["verified"])

        buf_err = io.StringIO()
        with mock.patch.object(mod, "verify_kube_alert", return_value={"verified": False, "firing": None}), mock.patch("sys.stdout", buf_err):
            rc_err = mod.main(["--db", str(db_path), "kube-watch", "verify", "kube-cli1", "--config", str(cfg_path)])
        self.assertEqual(rc_err, 1)

        # Remote sync must NOT resolve local state when auto_closed is false.
        mod._sync_local_after_remote_bead_action(
            ["--db", str(db_path), "kube-watch", "verify", "kube-cli1", "--auto-close"],
            stdout=json.dumps({"verified": True, "firing": True, "auto_closed": False, "issue_id": "kube-cli1"}),
        )
        self.assertEqual(len(ledger.list_alerts(open_only=True)), 1)
        self.assertEqual(len(ledger.list_proactive_proposals(status="pending")), 1)

        # Remote sync resolves local state when auto_closed is true.
        mod._sync_local_after_remote_bead_action(
            ["--db", str(db_path), "kube-watch", "verify", "kube-cli1", "--auto-close"],
            stdout=json.dumps({"verified": True, "firing": False, "auto_closed": True, "issue_id": "kube-cli1"}),
        )
        self.assertEqual(ledger.list_alerts(open_only=True), [])
        self.assertEqual(ledger.list_proactive_proposals(status="pending"), [])

    def test_tick_verified_clear_metadata_and_opt_in_auto_close(self) -> None:
        cfg = KubeWatchConfig(
            enabled=True,
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
            auto_close_resolved_alerts=True,
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:WarnAlert:ns:app1",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] WarnAlert (ns/app1)",
            severity="warning",
            bead_id="kube-w1",
            status="open",
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:CritAlert:ns:app2",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] CritAlert (ns/app2)",
            severity="critical",
            bead_id="kube-c1",
            status="open",
        )
        open_beads = [
            BeadIssue(id="kube-w1", title="[kube/bay] WarnAlert (ns/app1)", status="open", priority=2, repo="kube-lvl47", repo_path=str(self.kube_repo)),
            BeadIssue(id="kube-c1", title="[kube/bay] CritAlert (ns/app2)", status="open", priority=1, repo="kube-lvl47", repo_path=str(self.kube_repo)),
        ]
        closed_beads: list[str] = []
        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout="[]", stderr=""),
            list_open_beads_fn=lambda _r: (list(open_beads), None),
            close_bead_fn=lambda _r, iid, **kw: closed_beads.append(iid) or {"ok": True},
            now_fn=lambda: 1700000200.0,
        )
        res = watcher.tick(cfg_override=cfg, force=True, sources=("alerts",))
        self.assertEqual(closed_beads, ["kube-w1"])
        self.assertEqual([b["bead_id"] for b in res["beads_auto_closed"]], ["kube-w1"])
        warn_item = self.ledger.get_kube_watch_item("kube-alert:bay:WarnAlert:ns:app1")
        self.assertIsNotNone(warn_item.meta.get("verified_cleared_at"))
        self.assertIn("Alertmanager on bay", warn_item.meta.get("verified_cleared_evidence", ""))
        crit_item = self.ledger.get_kube_watch_item("kube-alert:bay:CritAlert:ns:app2")
        self.assertIsNotNone(crit_item.meta.get("verified_cleared_at"))

    def test_verify_bead_description_backticks_close_failure_and_empty_stderr(self) -> None:
        cfg = KubeWatchConfig(enabled=True, kube_repo=str(self.kube_repo), clusters=("bay",), sync_dolt=False)
        sig = WatchSignal(
            fingerprint="kube-alert:bay:NewsWriterSourcesSpoiled:news-writer:news-writer",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] NewsWriterSourcesSpoiled (news-writer/news-writer)",
            summary="NewsWriter sources spoiled",
            severity="warning",
            priority=2,
            policy_allowlisted=False,
            force_human=False,
            deterministic_action="propose",
            reason="alertmanager:warning",
        )
        desc, _acc = _format_bead_description(
            sig,
            triage_action="propose",
            jev_meta=None,
            flash_text="",
            flash_model="",
        )
        bead = BeadDetail(
            id="kube-bt1",
            title=sig.title,
            description=desc,
            status="open",
            priority=2,
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
            labels=("kube-watch", "alertmanager", "cluster:bay"),
        )

        # Track item + alert + proposal locally, then simulate close_bead failure -> zero SQLite mutations.
        self.ledger.upsert_kube_watch_item(
            fingerprint=sig.fingerprint,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=sig.title,
            severity="warning",
            bead_id="kube-bt1",
            status="open",
        )
        self.ledger.open_alert(sig.title, body="Bead: kube-bt1", source="kube_watch", issue_id="kube-bt1", repo="kube-lvl47")
        self.ledger.upsert_proactive_proposal(
            dedupe_key="kube-lvl47:kube-bt1",
            issue_id="kube-bt1",
            repo="kube-lvl47",
            repo_path=str(self.kube_repo),
            machine="master",
            title=sig.title,
        )

        with self.assertRaises(RuntimeError):
            verify_kube_alert(
                ledger=self.ledger,
                cfg_override=cfg,
                issue_id="kube-bt1",
                auto_close=True,
                kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout="[]", stderr=""),
                get_bead_detail_fn=lambda _r, _id: (bead, None),
                close_bead_fn=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("dolt lock failed")),
            )

        self.assertEqual(self.ledger.get_kube_watch_item(sig.fingerprint).status, "open")
        self.assertEqual(len(self.ledger.list_alerts(open_only=True)), 1)
        self.assertEqual(len(self.ledger.list_proactive_proposals(status="pending")), 1)
        self.assertIsNone(self.ledger.get_proactive_triage("kube-lvl47:kube-bt1"))

        # Verify _format_bead_description backticked Fingerprint/Cluster parse cleanly even without ledger row.
        empty_ledger = FactoryLedger(db_path=self.tmp_dir / "empty-bt.db")
        res_bt = verify_kube_alert(
            ledger=empty_ledger,
            cfg_override=cfg,
            issue_id="kube-bt1",
            get_bead_detail_fn=lambda _r, _id: (bead, None),
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 0, stdout="[]", stderr=""),
        )
        self.assertTrue(res_bt["verified"])
        self.assertEqual(res_bt["fingerprint"], sig.fingerprint)
        self.assertEqual(res_bt["cluster"], "bay")

        # Verify whitespace-only stderr/stdout does not raise IndexError.
        res_ws = verify_kube_alert(
            cfg_override=cfg,
            cluster="bay",
            alertname="NewsWriterSourcesSpoiled",
            kubectl_runner=lambda args: subprocess.CompletedProcess(args, 1, stdout="   \n", stderr="\n"),
        )
        self.assertFalse(res_ws["verified"])
        self.assertIn("exit 1", res_ws["error"])


def _make_test_jwt(sub: str, exp: int, iat: int = 1_700_000_000) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": exp, "iat": iat}).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig"


class TestAlertmanagerClusterAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.tmp_dir / "factory.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_kc(self, cluster: str, context: str, token: str, *, name: str | None = None) -> Path:
        kc_path = self.tmp_dir / (name or f"{cluster}-alert-reader.kubeconfig")
        content = render_alert_reader_kubeconfig(
            cluster_name=cluster,
            context_name=context,
            user_name=f"{cluster}-factory-alert-reader",
            namespace="monitoring",
            server=f"https://{cluster}.example.invalid:6443",
            token=token,
        )
        return write_kubeconfig_atomic(kc_path, content)

    def test_config_roundtrip_and_malformed_fail_closed(self) -> None:
        cfg_path = self.tmp_dir / "kube-watch.json"
        cfg_path.write_text(json.dumps({"enabled": True, "clusters": ["bay", "vas"]}), encoding="utf-8")
        loaded_compat = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded_compat.alertmanager_clusters, {})

        cfg_rt = KubeWatchConfig(
            enabled=True,
            clusters=("bay", "vas"),
            alertmanager_clusters={
                "bay": AlertmanagerClusterAuth(kubeconfig="/tmp/bay.kubeconfig", context="bay-alert-reader"),
            },
        )
        save_kube_watch_config(cfg_rt, config_path=cfg_path)
        loaded_rt = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded_rt.alertmanager_clusters["bay"].kubeconfig, "/tmp/bay.kubeconfig")
        self.assertEqual(loaded_rt.alertmanager_clusters["bay"].context, "bay-alert-reader")
        self.assertEqual(loaded_rt.alertmanager_clusters["bay"].error, "")

        cfg_path.write_text(
            json.dumps({"clusters": ["bay", "vas"], "alertmanager_clusters": ["bad"]}),
            encoding="utf-8",
        )
        loaded_non_dict = load_kube_watch_config(config_path=cfg_path)
        self.assertTrue(loaded_non_dict.alertmanager_clusters["bay"].error)
        self.assertTrue(loaded_non_dict.alertmanager_clusters["vas"].error)

        cfg_path.write_text(
            json.dumps(
                {
                    "clusters": ["bay", "vas"],
                    "alertmanager_clusters": {
                        "bay": {},
                        "vas": {"kubeconfig": "/tmp/vas.kubeconfig", "context": "bad ctx!"},
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded_bad = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded_bad.alertmanager_clusters["bay"].error, "empty_override")
        self.assertEqual(loaded_bad.alertmanager_clusters["vas"].error, "invalid_context_name")

        cfg_path.write_text(
            json.dumps(
                {
                    "clusters": ["bay", "vas"],
                    "alertmanager_clusters": {
                        "bay": {"kubeconfig": "", "context": "bay"},
                        "vas": {"kubeconfig": "/tmp/vas.kubeconfig", "context": "   "},
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded_empty_fields = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded_empty_fields.alertmanager_clusters["bay"].error, "empty_kubeconfig")
        self.assertEqual(loaded_empty_fields.alertmanager_clusters["vas"].error, "empty_context")
        with mock.patch("lib.kube_watch.subprocess.run") as m_run:
            alerts_bay, err_bay = fetch_alertmanager_alerts(loaded_empty_fields, "bay")
            alerts_vas, err_vas = fetch_alertmanager_alerts(loaded_empty_fields, "vas")
        self.assertIsNone(alerts_bay)
        self.assertIn("empty_kubeconfig", err_bay or "")
        self.assertIsNone(alerts_vas)
        self.assertIn("empty_context", err_vas or "")
        m_run.assert_not_called()

    def test_fetch_alertmanager_alerts_uses_isolated_kubeconfig_and_env(self) -> None:
        now = 1_700_010_000.0
        kc = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa:monitoring:factory-alert-reader", int(now + 3600)))
        cfg = KubeWatchConfig(
            clusters=("bay",),
            alertmanager_clusters={
                "bay": AlertmanagerClusterAuth(kubeconfig=str(kc), context="bay-alert-reader"),
            },
        )
        seen_calls: list[tuple[list[str], dict[str, str] | None]] = []

        def fake_run(argv, **kwargs):
            seen_calls.append((list(argv), kwargs.get("env")))
            return subprocess.CompletedProcess(argv, 0, stdout="[]", stderr="")

        with mock.patch("lib.kube_watch.subprocess.run", side_effect=fake_run):
            alerts, err = fetch_alertmanager_alerts(cfg, "bay", now_fn=lambda: now)

        self.assertIsNone(err)
        self.assertEqual(alerts, [])
        self.assertEqual(len(seen_calls), 1)
        argv, env = seen_calls[0]
        self.assertEqual(argv[:5], ["kubectl", "--kubeconfig", str(kc), "--context", "bay-alert-reader"])
        self.assertIsNotNone(env)
        assert env is not None
        self.assertEqual(env.get("KUBECONFIG"), str(kc))

    def test_fail_closed_on_missing_empty_expired_and_403_no_fallback(self) -> None:
        now = 1_700_010_000.0
        missing_kc = self.tmp_dir / "missing.kubeconfig"
        empty_kc = self.tmp_dir / "empty.kubeconfig"
        empty_kc.write_text("", encoding="utf-8")
        expired_kc = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now - 60)), name="bay-expired.kubeconfig")
        valid_kc = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now + 3600)), name="bay-valid.kubeconfig")

        for bad_kc, expected_substr in (
            (missing_kc, "kubeconfig_missing"),
            (empty_kc, "kubeconfig_empty"),
            (expired_kc, "kubeconfig_token_expired"),
        ):
            cfg = KubeWatchConfig(
                clusters=("bay",),
                alertmanager_clusters={"bay": AlertmanagerClusterAuth(kubeconfig=str(bad_kc), context="bay-alert-reader")},
            )
            with mock.patch("lib.kube_watch.subprocess.run") as m_run:
                alerts, err = fetch_alertmanager_alerts(cfg, "bay", now_fn=lambda: now)
            self.assertIsNone(alerts)
            self.assertIsNotNone(err)
            self.assertIn(expected_substr, err or "")
            m_run.assert_not_called()

        cfg_ok = KubeWatchConfig(
            clusters=("bay",),
            alertmanager_clusters={"bay": AlertmanagerClusterAuth(kubeconfig=str(valid_kc), context="bay-alert-reader")},
        )
        calls = 0

        def fail_403(argv, **_kwargs):
            nonlocal calls
            calls += 1
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="Error from server (Forbidden): 403")

        with mock.patch("lib.kube_watch.subprocess.run", side_effect=fail_403):
            alerts, err = fetch_alertmanager_alerts(cfg_ok, "bay", now_fn=lambda: now)
        self.assertIsNone(alerts)
        self.assertIn("Forbidden", err or "")
        self.assertEqual(calls, 1)

        cfg_nul = KubeWatchConfig(
            clusters=("bay",),
            alertmanager_clusters={"bay": AlertmanagerClusterAuth(kubeconfig="bad\x00path", context="bay-alert-reader")},
        )
        with mock.patch("lib.kube_watch.subprocess.run") as m_run:
            alerts_nul, err_nul = fetch_alertmanager_alerts(cfg_nul, "bay", now_fn=lambda: now)
        self.assertIsNone(alerts_nul)
        self.assertIn("invalid_kubeconfig_path", err_nul or "")
        m_run.assert_not_called()

        locked_dir = self.tmp_dir / "locked_dir"
        locked_dir.mkdir()
        locked_kc = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now + 3600)), name="locked_dir/bay.kubeconfig")
        locked_dir.chmod(0o000)
        try:
            cfg_unreadable = KubeWatchConfig(
                clusters=("bay",),
                alertmanager_clusters={"bay": AlertmanagerClusterAuth(kubeconfig=str(locked_kc), context="bay-alert-reader")},
            )
            with mock.patch("lib.kube_watch.subprocess.run") as m_run:
                alerts_unr, err_unr = fetch_alertmanager_alerts(cfg_unreadable, "bay", now_fn=lambda: now)
        finally:
            locked_dir.chmod(0o700)
        self.assertIsNone(alerts_unr)
        self.assertTrue(
            "kubeconfig_unreadable" in (err_unr or "") or "kubeconfig_missing" in (err_unr or ""),
            msg=f"Unexpected error: {err_unr!r}",
        )
        m_run.assert_not_called()

    def test_tick_preserves_open_bay_alerts_on_expired_kubeconfig_while_vas_polls(self) -> None:
        now = 1_700_010_000.0
        bay_expired = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now - 10)))
        vas_valid = self._write_kc("vas", "vas-alert-reader", _make_test_jwt("sa", int(now + 3600)))

        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:KubePodCrashLooping:default:app",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            title="[kube/bay] CrashLoop",
            bead_id="kube-open-1",
            status="open",
        )
        closed_calls: list[str] = []

        def fake_kubectl(args):
            if "vas-alert-reader" in args:
                payload = [
                    {
                        "labels": {
                            "alertname": "KubeDeploymentReplicasMismatch",
                            "namespace": "apps",
                            "deployment": "web",
                            "severity": "warning",
                        },
                        "annotations": {"summary": "Replicas mismatch"},
                    }
                ]
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
            raise AssertionError(f"Unexpected kubectl call: {args}")

        cfg = KubeWatchConfig(
            enabled=True,
            clusters=("bay", "vas"),
            watch_alerts=True,
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            auto_close_resolved_alerts=True,
            alertmanager_clusters={
                "bay": AlertmanagerClusterAuth(kubeconfig=str(bay_expired), context="bay-alert-reader"),
                "vas": AlertmanagerClusterAuth(kubeconfig=str(vas_valid), context="vas-alert-reader"),
            },
        )
        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=fake_kubectl,
            create_bead_fn=lambda _r, title, **_kw: BeadIssue(id="kube-new-1", title=title, status="open", priority=2),
            list_open_beads_fn=lambda _r: ([], None),
            close_bead_fn=lambda _r, issue_id, **_kw: closed_calls.append(issue_id) or {"closed": True},
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(res["resolved"], [])
        self.assertEqual(closed_calls, [])
        self.assertEqual(self.ledger.get_kube_watch_item("kube-alert:bay:KubePodCrashLooping:default:app").status, "open")
        self.assertTrue(any("bay" in e and "kubeconfig_token_expired" in e for e in res["errors"]))
        vas_item = self.ledger.get_kube_watch_item("kube-alert:vas:KubeDeploymentReplicasMismatch:apps:web")
        self.assertIsNotNone(vas_item)
        assert vas_item is not None
        self.assertEqual(vas_item.cluster, "vas")
        self.assertTrue(vas_item.title.startswith("[kube/vas]"))

    def test_verify_kube_alert_uses_override_for_am_and_logical_context_for_workload(self) -> None:
        now = 1_700_010_000.0
        bay_kc = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now + 3600)), name="bay-verify-valid.kubeconfig")
        bay_expired = self._write_kc("bay", "bay-alert-reader", _make_test_jwt("sa", int(now - 5)), name="bay-verify-expired.kubeconfig")
        calls: list[list[str]] = []

        def fake_kubectl(args):
            calls.append(list(args))
            if "get" in args and "--raw" in args:
                payload = [
                    {
                        "labels": {
                            "alertname": "KubePodCrashLooping",
                            "namespace": "apps",
                            "pod": "api-0",
                            "severity": "warning",
                        },
                        "annotations": {"summary": "Pod crash looping"},
                    }
                ]
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"items": []}), stderr="")

        cfg = KubeWatchConfig(
            clusters=("bay",),
            alertmanager_clusters={
                "bay": AlertmanagerClusterAuth(kubeconfig=str(bay_kc), context="bay-alert-reader"),
            },
        )
        res = verify_kube_alert(
            cfg_override=cfg,
            cluster="bay",
            alertname="KubePodCrashLooping",
            namespace="apps",
            target="api-0",
            inspect=True,
            kubectl_runner=fake_kubectl,
            now_fn=lambda: now,
        )
        self.assertTrue(res["verified"])
        self.assertEqual(res["status"], "firing")
        self.assertTrue(res["firing"])
        self.assertEqual(calls[0][:4], ["--kubeconfig", str(bay_kc), "--context", "bay-alert-reader"])
        self.assertGreater(len(calls), 1)
        for workload_call in calls[1:]:
            self.assertNotIn("--kubeconfig", workload_call)
            self.assertEqual(workload_call[:2], ["--context", "bay"])

        cfg_exp = KubeWatchConfig(
            clusters=("bay",),
            alertmanager_clusters={
                "bay": AlertmanagerClusterAuth(kubeconfig=str(bay_expired), context="bay-alert-reader"),
            },
        )
        res_err = verify_kube_alert(
            cfg_override=cfg_exp,
            cluster="bay",
            alertname="KubePodCrashLooping",
            kubectl_runner=lambda _args: (_ for _ in ()).throw(AssertionError("should not invoke kubectl")),
            now_fn=lambda: now,
        )
        self.assertFalse(res_err["verified"])
        self.assertEqual(res_err["status"], "error")
        self.assertIsNone(res_err["firing"])
        self.assertFalse(res_err["auto_closed"])

    def test_factory_ctl_kube_watch_init_pause_resume_status_preserves_and_redacts(self) -> None:
        now = time.time()
        secret_tok = _make_test_jwt("system:serviceaccount:monitoring:factory-alert-reader", int(now + 7200))
        bay_kc = self._write_kc("bay", "bay-alert-reader", secret_tok)
        cfg_path = self.tmp_dir / "kube-watch.json"
        db_path = self.tmp_dir / "factory.db"
        mod = _load_factory_ctl_module()

        def _run_cli(argv: list[str]) -> dict:
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = mod.main(argv)
            self.assertEqual(rc, 0)
            out = buf.getvalue()
            self.assertNotIn(secret_tok, out)
            return json.loads(out)

        init_res = _run_cli(
            [
                "--db",
                str(db_path),
                "kube-watch",
                "init",
                "--config",
                str(cfg_path),
                "--cluster",
                "bay",
                "--cluster",
                "vas",
                "--alertmanager-kubeconfig",
                f"bay={bay_kc}",
                "--alertmanager-context",
                "bay=bay-alert-reader",
            ]
        )
        self.assertEqual(init_res["config"]["alertmanager_clusters"]["bay"]["kubeconfig"], str(bay_kc))
        self.assertEqual(init_res["config"]["alertmanager_clusters"]["bay"]["context"], "bay-alert-reader")

        pause_res = _run_cli(["--db", str(db_path), "kube-watch", "pause", "--config", str(cfg_path)])
        self.assertTrue(pause_res["paused"])
        self.assertEqual(pause_res["config"]["alertmanager_clusters"]["bay"]["kubeconfig"], str(bay_kc))

        resume_res = _run_cli(["--db", str(db_path), "kube-watch", "resume", "--config", str(cfg_path)])
        self.assertFalse(resume_res["paused"])
        self.assertEqual(resume_res["config"]["alertmanager_clusters"]["bay"]["context"], "bay-alert-reader")

        status_res = _run_cli(["--db", str(db_path), "kube-watch", "status", "--config", str(cfg_path)])
        self.assertIn("alertmanager_auth_status", status_res)
        self.assertTrue(status_res["alertmanager_auth_status"]["bay"]["ok"])
        self.assertTrue(status_res["alertmanager_auth_status"]["bay"]["token_status"]["has_token"])

        clear_res = _run_cli(
            [
                "--db",
                str(db_path),
                "kube-watch",
                "init",
                "--config",
                str(cfg_path),
                "--clear-alertmanager-auth",
                "bay",
            ]
        )
        self.assertNotIn("bay", clear_res["config"]["alertmanager_clusters"])


class TestCveLeverDedupeAndSuppression(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.kube_repo = self.tmp_dir / "kube-lvl47"
        (self.kube_repo / "scripts").mkdir(parents=True)
        (self.kube_repo / "scripts" / "cve-triage.py").write_text("# stub\n", encoding="utf-8")
        self.db_path = self.tmp_dir / "state.db"
        self.ledger = FactoryLedger(self.db_path)

    def _cfg(self, **overrides) -> KubeWatchConfig:
        base = dict(
            enabled=True,
            mode="propose",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_alerts=False,
            watch_renovate=False,
            watch_cves=True,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
            max_beads_per_tick=10,
            cve_closed_cooldown_s=DEFAULT_CVE_CLOSED_COOLDOWN_S,
        )
        base.update(overrides)
        return KubeWatchConfig(**base)

    def _cve_runner(self, levers: list[dict], *, waivers: list | None = None, pins: list | None = None):
        def _run(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            subcmd = argv[2]
            if subcmd == "aggregate":
                return subprocess.CompletedProcess(argv, 0, json.dumps({"levers": levers}), "")
            if subcmd == "waivers":
                return subprocess.CompletedProcess(argv, 0, json.dumps({"stale": waivers or []}), "")
            if subcmd == "pins":
                return subprocess.CompletedProcess(argv, 0, json.dumps({"at_risk": pins or []}), "")
            return subprocess.CompletedProcess(argv, 1, "", "unknown subcmd")

        return _run

    def test_version_minor_branch_and_sort_key(self) -> None:
        self.assertEqual(cve_version_minor_branch("1.37.0-r32"), "1.37")
        self.assertEqual(cve_version_minor_branch("1.37.0-r35"), "1.37")
        self.assertEqual(cve_version_minor_branch("1.38.0-r12"), "1.38")
        self.assertEqual(cve_version_minor_branch("3.5.9-r2"), "3.5")
        self.assertEqual(cve_version_minor_branch("3.5.10-r0"), "3.5")
        self.assertEqual(cve_version_minor_branch("v1.24.3"), "1.24")
        self.assertEqual(cve_version_minor_branch("1:2.4.1-r0"), "1:2.4")
        self.assertEqual(cve_version_minor_branch("rolling"), "rolling")

        self.assertGreater(cve_version_sort_key("1.37.0-r35"), cve_version_sort_key("1.37.0-r32"))
        self.assertGreater(cve_version_sort_key("1.37.0-r10"), cve_version_sort_key("1.37.0-r9"))
        self.assertGreater(cve_version_sort_key("3.5.10-r0"), cve_version_sort_key("3.5.9-r2"))
        self.assertGreater(cve_version_sort_key("1.1.1w-r0"), cve_version_sort_key("1.1.1t-r0"))
        self.assertGreater(cve_version_sort_key("3.5.10"), cve_version_sort_key("3.5.10-rc1"))
        self.assertGreater(cve_version_sort_key("3.5.10-r0"), cve_version_sort_key("3.5.10"))
        self.assertGreater(cve_version_sort_key("1:2.4.1-r0"), cve_version_sort_key("9.9.9-r0"))

        self.assertEqual(cve_lever_condition_key("SSL_Client", "1.37.0-r35"), "cve_lever:ssl_client:1.37")
        self.assertEqual(cve_lever_condition_key("ssl_client", "1.37"), "cve_lever:ssl_client:1.37")

    def test_collapse_cve_levers_same_branch_and_distinct_branches(self) -> None:
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r32",
                "critical": 0,
                "high": 2,
                "images": [{"ref": "harbor.butakov.su/lvl47/web:1.0"}],
                "cves": ["CVE-2026-0001"],
            },
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r32",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/web:1.0", "harbor.butakov.su/lvl47/api:1.0"],
                "cve_ids": ["CVE-2026-0001", "CVE-2026-0002"],
            },
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r35",
                "critical": 1,
                "high": 1,
                "images": ["harbor.butakov.su/lvl47/web:1.0", "harbor.butakov.su/lvl47/worker:2.0"],
                "cves": ["CVE-2026-0003"],
            },
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 0,
                "high": 1,
                "images": ["harbor.butakov.su/lvl47/edge:3.0"],
                "cves": ["CVE-2026-0004"],
            },
            {
                "package": "busybox",
                "fix_version": "1.37.0-r32",
                "critical": 0,
                "high": 1,
                "images": ["harbor.butakov.su/lvl47/bb:1.0"],
            },
            {
                "package": "busybox",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 3,
                "images": ["harbor.butakov.su/lvl47/bb:1.0"],
            },
            {
                "package": "libssl3",
                "fix_version": "3.5.9-r2",
                "critical": 1,
                "high": 0,
                "images": ["harbor.butakov.su/lvl47/tls:1.0"],
            },
            {
                "package": "libssl3",
                "fix_version": "3.5.10-r0",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/tls:1.0"],
            },
            {"package": "zero", "fix_version": "1.0.0", "critical": 0, "high": 0, "images": ["a:1"]},
            {"package": "", "fix_version": "1.0.0", "critical": 1, "high": 0},
        ]
        collapsed = collapse_cve_levers(levers)
        by_key = {(c["package"], c["minor_branch"]): c for c in collapsed}
        self.assertEqual(
            set(by_key.keys()),
            {
                ("ssl_client", "1.37"),
                ("ssl_client", "1.38"),
                ("busybox", "1.37"),
                ("libssl3", "3.5"),
            },
        )
        ssl137 = by_key[("ssl_client", "1.37")]
        self.assertEqual(ssl137["fix_version"], "1.37.0-r35")
        self.assertEqual(ssl137["superseded_fix_versions"], ["1.37.0-r32"])
        self.assertEqual(ssl137["critical"], 1)
        self.assertEqual(ssl137["high"], 3)
        self.assertEqual(
            ssl137["images"],
            [
                "harbor.butakov.su/lvl47/web:1.0",
                "harbor.butakov.su/lvl47/api:1.0",
                "harbor.butakov.su/lvl47/worker:2.0",
            ],
        )
        self.assertEqual(ssl137["cves"], ["CVE-2026-0001", "CVE-2026-0002", "CVE-2026-0003"])
        self.assertEqual(by_key[("ssl_client", "1.38")]["fix_version"], "1.38.0-r12")
        self.assertEqual(by_key[("busybox", "1.37")]["fix_version"], "1.37.0-r35")
        self.assertEqual(by_key[("busybox", "1.37")]["high"], 4)
        self.assertEqual(by_key[("libssl3", "3.5")]["fix_version"], "3.5.10-r0")
        self.assertEqual(by_key[("libssl3", "3.5")]["critical"], 1)
        self.assertEqual(by_key[("libssl3", "3.5")]["high"], 2)

    def test_collect_cve_signals_collapses_before_top_15_cap_and_formats_description(self) -> None:
        levers = []
        for idx in range(18):
            levers.append(
                {
                    "package": "ssl_client",
                    "fix_version": f"1.37.0-r{idx}",
                    "critical": 0,
                    "high": 1,
                    "images": [f"harbor.butakov.su/lvl47/img{idx}:1.0"],
                    "cves": [f"CVE-2026-10{idx:02d}"],
                }
            )
        levers.append(
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 1,
                "high": 0,
                "images": ["harbor.butakov.su/lvl47/edge:1.0"],
                "cves": ["CVE-2026-2001"],
            }
        )
        sigs, ok, errs = collect_cve_triage_signals(self._cfg(), cmd_runner=self._cve_runner(levers))
        self.assertTrue(ok)
        self.assertEqual(errs, [])
        by_fp = {s.fingerprint: s for s in sigs}
        self.assertEqual(set(by_fp.keys()), {"kube-cve-lever:ssl_client:1.37", "kube-cve-lever:ssl_client:1.38"})
        s137 = by_fp["kube-cve-lever:ssl_client:1.37"]
        self.assertIn("1.37.0-r17", s137.title)
        self.assertIn("Superseded lower fixes", s137.summary)
        self.assertEqual(s137.payload["lever"]["high"], 18)
        self.assertEqual(len(s137.payload["lever"]["superseded_fix_versions"]), 17)
        desc, _ = _format_bead_description(
            s137,
            triage_action="propose",
            jev_meta=None,
            flash_text="",
            flash_model="",
        )
        self.assertIn("Affected images:", desc)
        self.assertIn("CVEs:", desc)
        self.assertIn("Superseded fix versions:", desc)

    def test_config_cve_closed_cooldown_load_save_and_clamp(self) -> None:
        cfg_path = self.tmp_dir / "kube-watch.json"
        save_kube_watch_config(self._cfg(cve_closed_cooldown_s=3600.0), cfg_path)
        loaded = load_kube_watch_config(cfg_path)
        self.assertEqual(loaded.cve_closed_cooldown_s, 3600.0)

        cfg_path.write_text(json.dumps({"cve_closed_cooldown_s": -5}), encoding="utf-8")
        self.assertEqual(load_kube_watch_config(cfg_path).cve_closed_cooldown_s, 0.0)

        cfg_path.write_text(json.dumps({"cve_closed_cooldown_s": 0}), encoding="utf-8")
        self.assertEqual(load_kube_watch_config(cfg_path).cve_closed_cooldown_s, 0.0)

    def test_list_closed_beads_command_and_filtering(self) -> None:
        captured: dict = {}

        def _fake_run(cmd, cwd, capture_output, text, timeout, check, **_kwargs):
            captured["cmd"] = list(cmd)
            payload = [
                {
                    "id": "kube-cfq18",
                    "title": "[cve-lever] Bump ssl_client -> 1.38.0-r12",
                    "status": "closed",
                    "description": "Fingerprint: `kube-cve-lever:ssl_client:1.38.0-r12`",
                    "closed_at": "2026-12-23T14:10:04Z",
                    "close_reason": "Consolidated into canonical bead",
                },
                {
                    "id": "kube-open1",
                    "title": "Still open",
                    "status": "open",
                },
            ]
            return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

        with mock.patch("lib.beads.subprocess.run", side_effect=_fake_run):
            issues, err = list_closed_beads(self.kube_repo, closed_after="2026-12-16T14:10:04Z")

        self.assertIsNone(err)
        self.assertNotIn("--brief", captured["cmd"])
        self.assertIn("--status", captured["cmd"])
        self.assertIn("closed", captured["cmd"])
        self.assertIn("--closed-after", captured["cmd"])
        self.assertIn("2026-12-16T14:10:04Z", captured["cmd"])
        self.assertEqual([i.id for i in issues], ["kube-cfq18"])
        self.assertEqual(issues[0].closed_at, "2026-12-23T14:10:04Z")
        self.assertEqual(issues[0].close_reason, "Consolidated into canonical bead")

    def test_legacy_sqlite_item_and_open_bead_dedupe_collapsed_branch(self) -> None:
        now = 1_766_500_000.0
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-cve-lever:ssl_client:1.37.0-r32",
            source_type="cve_lever",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[cve-lever] Bump ssl_client -> 1.37.0-r32 (0C/2H across 1 imgs)",
            severity="warning",
            bead_id="kube-ssl32",
            status="open",
            now=now - 3600,
        )
        open_beads = [
            BeadIssue(
                id="kube-ssl32",
                title="[cve-lever] Bump ssl_client -> 1.37.0-r32 (0C/2H across 1 imgs)",
                status="open",
            ),
            BeadIssue(
                id="kube-bb32",
                title="[cve-lever] Bump busybox -> 1.37.0-r32 (0C/1H across 1 imgs)",
                status="open",
            ),
        ]
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/app:1.0"],
            },
            {
                "package": "busybox",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/app:1.0"],
            },
        ]
        created: list[str] = []
        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: (open_beads, None),
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=lambda _r, title, **_: (created.append(title) or BeadIssue(id="bad", title=title, status="open")),
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(created, [])
        self.assertEqual(res["created"], [])
        actions = {u["fingerprint"]: (u["action"], u["bead_id"]) for u in res["updated"]}
        self.assertEqual(actions["kube-cve-lever:ssl_client:1.37"], ("condition_deduped", "kube-ssl32"))
        self.assertEqual(actions["kube-cve-lever:busybox:1.37"], ("condition_deduped", "kube-bb32"))

    def test_closed_bead_refile_suppression_dry_run_and_expiry(self) -> None:
        closed_at_iso = "2026-12-23T14:10:04Z"
        closed_epoch = 1798035004.0
        now_22m = closed_epoch + 22 * 60.0
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/edge:1.0"],
            }
        ]
        closed_beads = [
            BeadIssue(
                id="kube-cfq18",
                title="[cve-lever] Bump ssl_client -> 1.38.0-r12 (0C/2H across 1 imgs)",
                status="closed",
                description="Fingerprint: `kube-cve-lever:ssl_client:1.38.0-r12`",
                closed_at=closed_at_iso,
                close_reason="Resolved",
            )
        ]
        created: list[str] = []
        notified: list[str] = []

        def _create(_r, title, **_kw):
            created.append(title)
            return BeadIssue(id="kube-new1", title=title, status="open")

        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: (closed_beads, None),
            create_bead_fn=_create,
            notify_human_fn=lambda title, _body: notified.append(title),
            now_fn=lambda: now_22m,
        )
        cfg = self._cfg(cve_closed_cooldown_s=3600.0)

        dry_res = watcher.tick(cfg_override=cfg, force=True, dry_run=True)
        self.assertEqual(dry_res["created"], [])
        self.assertEqual(dry_res["updated"][0]["action"], "closed_bead_suppressed")
        self.assertIsNone(self.ledger.get_kube_watch_item("kube-cve-lever:ssl_client:1.38"))

        live_res = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(created, [])
        self.assertEqual(notified, [])
        self.assertEqual(live_res["updated"][0]["action"], "closed_bead_suppressed")
        self.assertEqual(live_res["updated"][0]["bead_id"], "kube-cfq18")
        stored = self.ledger.get_kube_watch_item("kube-cve-lever:ssl_client:1.38")
        self.assertIsNotNone(stored)
        self.assertEqual(stored.status, "suppressed")
        self.assertEqual(stored.meta["closed_bead_id"], "kube-cfq18")

        after_cooldown = closed_epoch + 3601.0
        watcher_later = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: (closed_beads, None),
            create_bead_fn=_create,
            notify_human_fn=lambda title, _body: notified.append(title),
            now_fn=lambda: after_cooldown,
        )
        later_res = watcher_later.tick(cfg_override=cfg, force=True)
        self.assertEqual(len(later_res["created"]), 1)
        self.assertEqual(created[0], later_res["created"][0]["title"])

    def test_closed_prior_sqlite_bead_suppression_and_duplicate_link(self) -> None:
        now = 1_766_500_000.0
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-cve-lever:ssl_client:1.38.0-r12",
            source_type="cve_lever",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[cve-lever] Bump ssl_client -> 1.38.0-r12",
            severity="warning",
            bead_id="kube-cfq18",
            status="open",
            now=now - 600,
        )
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/edge:1.0"],
            }
        ]
        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: ([], None),
            get_bead_detail_fn=lambda _r, _id: (None, "not found"),
            create_bead_fn=lambda _r, title, **_: (_ for _ in ()).throw(AssertionError(f"unexpected create {title}")),
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(res["updated"][0]["action"], "closed_bead_suppressed")
        self.assertEqual(res["updated"][0]["bead_id"], "kube-cfq18")

        db2 = self.tmp_dir / "state_dup.db"
        ledger2 = FactoryLedger(db2)
        closed_dup = BeadIssue(
            id="kube-cfq18",
            title="[cve-lever] Bump ssl_client -> 1.38.0-r12",
            status="closed",
            description="Fingerprint: `kube-cve-lever:ssl_client:1.38.0-r12`",
            closed_at="2026-12-23T14:10:04Z",
            close_reason="duplicate_of:kube-aeeek",
        )
        open_canon = BeadIssue(
            id="kube-aeeek",
            title="[cve-lever] Consolidated base images",
            status="open",
            description="Images: other:1.0",
        )
        watcher_dup = KubeWatcher(
            ledger2,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([open_canon], None),
            list_closed_beads_fn=lambda _r, **_: ([closed_dup], None),
            create_bead_fn=lambda _r, title, **_: (_ for _ in ()).throw(AssertionError(f"unexpected create {title}")),
            now_fn=lambda: 1798035004.0 + 1200.0,
        )
        dup_res = watcher_dup.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(dup_res["updated"][0]["action"], "closed_duplicate_linked")
        self.assertEqual(dup_res["updated"][0]["bead_id"], "kube-aeeek")

    def test_non_lever_pin_risk_not_suppressed_by_cve_cooldown(self) -> None:
        now = 1_766_500_000.0
        pins = [{"ref": "harbor.butakov.su/lvl47/db:16.1"}]
        closed = [
            BeadIssue(
                id="kube-pin-old",
                title="[harbor-pin] Deployed tag at retention/missing risk: harbor.butakov.su/lvl47/db:16.1",
                status="closed",
                description="Fingerprint: `kube-cve-pin-risk:harbor.butakov.su/lvl47/db:16.1`",
                closed_at="2026-12-23T14:10:04Z",
            )
        ]
        created: list[str] = []
        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner([], pins=pins),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: (closed, None),
            create_bead_fn=lambda _r, title, **_: (created.append(title) or BeadIssue(id="kube-pin2", title=title, status="open")),
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(len(res["created"]), 1)
        self.assertIn("harbor-pin", created[0])

    def test_triaged_stale_suppression_with_legacy_condition_key(self) -> None:
        now = 1_766_500_000.0
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-cve-lever:ssl_client:1.38.0-r12",
            source_type="cve_lever",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[cve-lever] Bump ssl_client -> 1.38.0-r12",
            severity="warning",
            bead_id="kube-cfq18",
            status="resolved",
            now=now - 3600,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-cfq18",
            issue_id="kube-cfq18",
            repo="kube-lvl47",
            verdict="stale",
            reason="already_consolidated",
            evidence="handled elsewhere",
            now=now - 1800,
        )
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/edge:1.0"],
            }
        ]
        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=lambda _r, title, **_: (_ for _ in ()).throw(AssertionError(f"unexpected create {title}")),
            now_fn=lambda: now,
        )
        cfg = self._cfg(cve_closed_cooldown_s=3600.0)
        res = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(res["updated"][0]["action"], "triage_stale_suppressed")

        watcher_expired = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=lambda _r, title, **_: BeadIssue(id="kube-new", title=title, status="open"),
            now_fn=lambda: now + 3600.0,
        )
        res_exp = watcher_expired.tick(cfg_override=cfg, force=True)
        self.assertEqual(len(res_exp["created"]), 1)

    def test_fail_closed_when_list_open_beads_errors(self) -> None:
        now = 1_766_500_000.0
        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-cve-lever:ssl_client:1.38",
            source_type="cve_lever",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[cve-lever] Bump ssl_client -> 1.38.0-r12",
            severity="warning",
            bead_id="kube-cfq18",
            status="open",
            now=now - 600,
        )
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.38.0-r12",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/edge:1.0"],
            }
        ]
        closed_called = []
        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], "dolt lock timeout"),
            list_closed_beads_fn=lambda _r, **_: (closed_called.append(True) or ([], None)),
            create_bead_fn=lambda _r, title, **_: (_ for _ in ()).throw(AssertionError(f"unexpected create {title}")),
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(res["updated"][0]["action"], "skipped_bead_list_error")
        self.assertEqual(closed_called, [])
        self.assertEqual(self.ledger.get_kube_watch_item("kube-cve-lever:ssl_client:1.38").status, "open")

    def test_canonical_image_coverage_multi_bead_hydration_and_edges(self) -> None:
        now = 1_766_500_000.0
        open_beads = [
            BeadIssue(id="kube-aeeek", title="[cve-lever] Rebuild web & api base images", status="open", description=""),
            BeadIssue(id="kube-514zo", title="[cve-lever] Rebuild worker base image", status="open", description=""),
            BeadIssue(
                id="kube-vdcwh",
                title="[cve-lever] Rebuild edge image",
                status="open",
                description="Affected images: `lvl47/edge:3.0`\n- `harbor.butakov.su/lvl47/old:0.1` (0C/0H, already clean)",
            ),
            BeadIssue(
                id="kube-other",
                title="Docs note for Harbor retention",
                status="open",
                description="Affected images: `harbor.butakov.su/lvl47/uncovered:1.0`",
            ),
        ]
        details = {
            "kube-aeeek": BeadDetail(
                id="kube-aeeek",
                title="[cve-lever] Rebuild web & api base images",
                status="open",
                description="Affected images: `harbor.butakov.su/lvl47/web:1.0`, `harbor.butakov.su/lvl47/api:2.0`",
            ),
            "kube-514zo": BeadDetail(
                id="kube-514zo",
                title="[cve-lever] Rebuild worker base image",
                status="open",
                description="- `harbor.butakov.su/lvl47/worker:4.0@sha256:abcdef012345`\n- `harbor.butakov.su/lvl47/clean:1.0` (already clean)",
            ),
        }
        detail_calls: list[str] = []

        def _get_detail(_r, bid):
            detail_calls.append(bid)
            return details.get(bid), None

        covered_levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 3,
                "images": [
                    "harbor.butakov.su/lvl47/web:1.0",
                    "lvl47/api:2.0",
                    "harbor.butakov.su/lvl47/worker:4.0",
                    "harbor.butakov.su/lvl47/edge:3.0",
                ],
            }
        ]
        created: list[str] = []

        def _create(_r, title, **_kw):
            created.append(title)
            return BeadIssue(id=f"kube-new-{len(created)}", title=title, status="open")

        watcher = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(covered_levers),
            list_open_beads_fn=lambda _r: (open_beads, None),
            get_bead_detail_fn=_get_detail,
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=_create,
            now_fn=lambda: now,
        )
        res = watcher.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(created, [])
        self.assertEqual(res["updated"][0]["action"], "canonical_image_covered")
        self.assertEqual(set(res["updated"][0]["covering_bead_ids"]), {"kube-aeeek", "kube-514zo", "kube-vdcwh"})
        self.assertEqual(set(detail_calls), {"kube-aeeek", "kube-514zo"})

        watcher_new_img = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(
                [
                    {
                        "package": "ssl_client",
                        "fix_version": "1.37.0-r35",
                        "critical": 0,
                        "high": 4,
                        "images": [
                            "harbor.butakov.su/lvl47/web:1.0",
                            "harbor.butakov.su/lvl47/uncovered:1.0",
                        ],
                    }
                ]
            ),
            list_open_beads_fn=lambda _r: (open_beads, None),
            get_bead_detail_fn=_get_detail,
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=_create,
            now_fn=lambda: now + 60,
        )
        res_new = watcher_new_img.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(len(res_new["created"]), 1)

        db_edges = self.tmp_dir / "state_edges.db"
        ledger_edges = FactoryLedger(db_edges)
        edge_created: list[str] = []

        def _create_edge(_r, title, **_kw):
            edge_created.append(title)
            return BeadIssue(id=f"kube-e-{len(edge_created)}", title=title, status="open")

        edge_levers = [
            {
                "package": "busybox",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 1,
                "images": [],
            },
            {
                "package": "libssl3",
                "fix_version": "3.5.10-r0",
                "critical": 0,
                "high": 1,
                "images": ["harbor.butakov.su/lvl47/clean:1.0"],
            },
            {
                "package": "zlib",
                "fix_version": "1.3.1-r2",
                "critical": 0,
                "high": 1,
                "images": ["harbor.butakov.su/lvl47/web:2.0"],
            },
        ]
        watcher_edges = KubeWatcher(
            ledger_edges,
            cve_cmd_runner=self._cve_runner(edge_levers),
            list_open_beads_fn=lambda _r: (open_beads, None),
            get_bead_detail_fn=_get_detail,
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=_create_edge,
            now_fn=lambda: now,
        )
        res_edges = watcher_edges.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(len(res_edges["created"]), 3)

    def test_canonical_coverage_reevaluates_when_covering_bead_closes(self) -> None:
        now = 1_766_500_000.0
        levers = [
            {
                "package": "ssl_client",
                "fix_version": "1.37.0-r35",
                "critical": 0,
                "high": 2,
                "images": ["harbor.butakov.su/lvl47/web:1.0"],
            }
        ]
        canon = BeadIssue(
            id="kube-aeeek",
            title="[cve-lever] Rebuild web image",
            status="open",
            description="Affected images: `harbor.butakov.su/lvl47/web:1.0`",
        )
        created: list[str] = []
        watcher_open = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([canon], None),
            list_closed_beads_fn=lambda _r, **_: ([], None),
            create_bead_fn=lambda _r, title, **_: (created.append(title) or BeadIssue(id="kube-new", title=title, status="open")),
            now_fn=lambda: now,
        )
        res1 = watcher_open.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(res1["updated"][0]["action"], "canonical_image_covered")
        self.assertEqual(created, [])

        closed_canon = BeadIssue(
            id="kube-aeeek",
            title="[cve-lever] Rebuild web image",
            status="closed",
            description="Affected images: `harbor.butakov.su/lvl47/web:1.0`",
            closed_at="2026-12-23T14:10:04Z",
        )
        watcher_closed = KubeWatcher(
            self.ledger,
            cve_cmd_runner=self._cve_runner(levers),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, **_: ([closed_canon], None),
            create_bead_fn=lambda _r, title, **_: (created.append(title) or BeadIssue(id="kube-new", title=title, status="open")),
            now_fn=lambda: now + 60,
        )
        res2 = watcher_closed.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(len(res2["created"]), 1)
        self.assertEqual(len(created), 1)


class TestKubeWatchFlappingCooldown(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.kube_repo = self.tmp_dir / "kube-lvl47"
        self.kube_repo.mkdir(parents=True)
        self.db_path = self.tmp_dir / "state.db"
        self.ledger = FactoryLedger(self.db_path)

    def _cfg(self, **overrides) -> KubeWatchConfig:
        base = dict(
            enabled=True,
            mode="auto_safe",
            kube_repo=str(self.kube_repo),
            clusters=("bay",),
            watch_alerts=True,
            watch_renovate=False,
            watch_cves=False,
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
            max_beads_per_tick=10,
            auto_close_resolved_alerts=True,
            flap_window_s=7 * 86400.0,
            flap_cooldown_s=86400.0,
            flap_threshold=2,
            flap_action="suppress",
        )
        base.update(overrides)
        return KubeWatchConfig(**base)

    def _alert_runner(self, alerts: list[dict]):
        return lambda _args: subprocess.CompletedProcess(["kubectl"], 0, json.dumps(alerts), "")

    def _unbound_alert(self, *, severity: str = "warning") -> dict:
        return {
            "labels": {
                "alertname": "UnboundDNSProbeFlapping",
                "namespace": "monitoring",
                "instance": "100.64.0.16:53",
                "severity": severity,
            },
            "annotations": {"summary": "Unbound DNS probe flapping"},
        }

    def _auto_spawn_watcher(
        self,
        *,
        alerts: list[dict],
        open_beads: list[BeadIssue] | None = None,
        closed_beads: list[BeadIssue] | None = None,
        now_box: list[float],
        created_out: list[dict],
        closed_out: list[str] | None = None,
    ) -> KubeWatcher:
        open_list = list(open_beads or [])
        closed_list = list(closed_beads or [])

        def _create(_repo: str, title: str, **kwargs) -> BeadIssue:
            bid = f"kube-b{len(created_out) + 1}"
            created_out.append({"id": bid, "title": title, **kwargs})
            return BeadIssue(
                id=bid,
                title=title,
                status="open",
                description=kwargs.get("description", ""),
            )

        def _close(_repo: str, issue_id: str, **kwargs) -> dict:
            if closed_out is not None:
                closed_out.append(issue_id)
            return {"closed": issue_id, "reason": kwargs.get("reason", "")}

        def _auto_jev():
            router = mock.MagicMock()

            def _g8(**kwargs):
                res = mock.MagicMock()
                comp = kwargs.get("computed") or {}
                action = "escalate_human" if comp.get("force_human") else "auto_spawn"
                res.decision = {"action": action, "reason": "test_auto_spawn"}
                res.to_dict.return_value = {"gate": "kube_alert_triage", "active": True, "decision": res.decision}
                return res

            def _g11(**_kwargs):
                res = mock.MagicMock()
                res.decision = {"is_duplicate": False, "canonical_id": ""}
                return res

            router.gate8_kube_alert_triage.side_effect = _g8
            router.gate11_semantic_dedupe.side_effect = _g11
            return router

        return KubeWatcher(
            self.ledger,
            jev_router=_auto_jev(),
            kubectl_runner=self._alert_runner(alerts),
            list_open_beads_fn=lambda _r: (list(open_list), None),
            list_closed_beads_fn=lambda _r, **_: (list(closed_list), None),
            get_bead_detail_fn=lambda _r, _id: (None, "not_found"),
            create_bead_fn=_create,
            close_bead_fn=_close,
            now_fn=lambda: now_box[0],
        )

    def _seed_cancelled_lane(self, lane_id: str, issue_id: str, *, ts: float, failure_category: str | None = None) -> None:
        self.ledger.create_lane(
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=str(self.kube_repo),
            repo_name="kube-lvl47",
            worktree_path=str(self.tmp_dir / lane_id),
            branch=f"factory/{issue_id}",
            base_branch="main",
            base_sha="abc123",
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=1,
            builder_model="gemini-helium-high",
        )
        self.ledger.update_lane(
            lane_id,
            status="CANCELLED",
            stage="CANCELLED",
            completed_at=ts,
            failure_category=failure_category,
        )
        with self.ledger._connect() as conn:
            conn.execute(
                "UPDATE lanes SET updated_at = ?, completed_at = ? WHERE lane_id = ?",
                (ts, ts, lane_id),
            )

    def test_config_defaults_clamping_and_roundtrip(self) -> None:
        cfg_path = self.tmp_dir / "kube-watch.json"
        default_cfg = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(default_cfg.flap_window_s, DEFAULT_FLAP_WINDOW_S)
        self.assertEqual(default_cfg.flap_cooldown_s, DEFAULT_FLAP_COOLDOWN_S)
        self.assertEqual(default_cfg.flap_threshold, DEFAULT_FLAP_THRESHOLD)
        self.assertEqual(default_cfg.flap_action, DEFAULT_FLAP_ACTION)

        cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "flap_window_s": -10,
                    "flap_cooldown_s": -5,
                    "flap_threshold": 0,
                    "flap_action": "bogus_action",
                }
            ),
            encoding="utf-8",
        )
        clamped = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(clamped.flap_window_s, 0.0)
        self.assertEqual(clamped.flap_cooldown_s, 0.0)
        self.assertEqual(clamped.flap_threshold, 1)
        self.assertEqual(clamped.flap_action, "suppress")

        rt = KubeWatchConfig(
            enabled=True,
            flap_window_s=3 * 86400.0,
            flap_cooldown_s=43200.0,
            flap_threshold=3,
            flap_action="downgrade_propose",
        )
        save_kube_watch_config(rt, config_path=cfg_path)
        loaded = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded.flap_window_s, 3 * 86400.0)
        self.assertEqual(loaded.flap_cooldown_s, 43200.0)
        self.assertEqual(loaded.flap_threshold, 3)
        self.assertEqual(loaded.flap_action, "downgrade_propose")

    def test_is_operator_skip_decision(self) -> None:
        self.assertTrue(is_operator_skip_decision("skip", ""))
        self.assertTrue(is_operator_skip_decision("2", "Option 2: Skip"))
        self.assertTrue(is_operator_skip_decision("", "Dismiss and ignore alert"))
        self.assertTrue(is_operator_skip_decision("", "snooze 24h"))
        self.assertTrue(is_operator_skip_decision("", "suppress until fixed"))
        self.assertTrue(is_operator_skip_decision("", "wontfix"))
        self.assertTrue(is_operator_skip_decision("", "won't fix"))
        self.assertTrue(is_operator_skip_decision("", "do-not-spawn"))
        self.assertTrue(is_operator_skip_decision("", "do not fix"))
        self.assertTrue(is_operator_skip_decision("", "do-not-refile"))

        self.assertFalse(is_operator_skip_decision("", ""))
        self.assertFalse(is_operator_skip_decision("1", "Option 1: Approve and spawn"))
        self.assertFalse(is_operator_skip_decision("1", "Proceed with fix"))
        self.assertFalse(is_operator_skip_decision("1", "Deploy release"))
        self.assertFalse(is_operator_skip_decision("1", "Option 1: Approve (do not skip)"))

    def test_update_kube_watch_item_meta_preserves_status_and_timestamps(self) -> None:
        self.assertIsNone(self.ledger.update_kube_watch_item_meta("missing:fp", {"k": "v"}))
        item = self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:TestA:ns:pod",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="TestA",
            severity="warning",
            bead_id="kube-1",
            meta={"a": 1},
            now=1000.0,
        )
        resolved = self.ledger.mark_kube_watch_resolved(item.fingerprint, now=2000.0)
        assert resolved is not None
        updated = self.ledger.update_kube_watch_item_meta(item.fingerprint, {"b": 2})
        assert updated is not None
        self.assertEqual(updated.status, "resolved")
        self.assertEqual(updated.first_seen_at, resolved.first_seen_at)
        self.assertEqual(updated.last_seen_at, resolved.last_seen_at)
        self.assertEqual(updated.resolved_at, resolved.resolved_at)
        self.assertEqual(updated.meta, {"a": 1, "b": 2})

    def test_format_bead_description_includes_recurrence_line(self) -> None:
        sig = WatchSignal(
            fingerprint="kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            summary="flapping",
            severity="warning",
            priority=2,
        )
        desc, _ = _format_bead_description(
            sig,
            triage_action="propose",
            jev_meta=None,
            flash_text="",
            flash_model="",
            flap_info={
                "recurrence_count": 3,
                "window_s": 7 * 86400.0,
                "reason": "flapping_post_cooldown",
                "prior_bead_ids": ["k-1", "k-2", "k-3", "k-4", "k-5", "k-6"],
            },
        )
        self.assertIn("Recurrence: 3 prior occurrence(s) in 168h (reason=flapping_post_cooldown", desc)
        self.assertIn("`k-5`", desc)
        self.assertNotIn("`k-6`", desc)

    def test_first_fire_unchanged_and_auto_close_records_recurrence(self) -> None:
        now_box = [1_766_500_000.0]
        created: list[dict] = []
        closed: list[str] = []
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"

        watcher = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            now_box=now_box,
            created_out=created,
            closed_out=closed,
        )
        r1 = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r1["created"]), 1)
        self.assertTrue(r1["created"][0]["auto_labeled"])
        self.assertIn("auto-factory", r1["created"][0]["labels"])
        bid1 = r1["created"][0]["bead_id"]

        now_box[0] += 600.0
        open_b1 = BeadIssue(id=bid1, title=r1["created"][0]["title"], status="open")
        watcher_clear = self._auto_spawn_watcher(
            alerts=[],
            open_beads=[open_b1],
            now_box=now_box,
            created_out=created,
            closed_out=closed,
        )
        r2 = watcher_clear.tick(cfg_override=self._cfg(), force=True)
        self.assertEqual(closed, [bid1])
        self.assertEqual(len(r2["beads_auto_closed"]), 1)
        item = self.ledger.get_kube_watch_item(fp)
        assert item is not None
        hist = item.meta.get("recurrence_history") or []
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["bead_id"], bid1)
        self.assertEqual(hist[0]["outcome"], "auto_closed")
        self.assertEqual(hist[0]["detail"], "tick_auto_close")

        item_v = self.ledger.upsert_kube_watch_item(
            fingerprint="kube-alert:bay:VerifyAlert:ns:app",
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] VerifyAlert (ns/app)",
            severity="warning",
            bead_id="kube-v1",
            meta={
                "recurrence_history": [
                    {
                        "bead_id": "kube-v0",
                        "at": now_box[0] - 3600.0,
                        "outcome": "closed",
                        "fingerprint": "kube-alert:bay:VerifyAlert:ns:app",
                        "detail": "prev",
                    }
                ]
            },
            now=now_box[0],
        )
        vres = verify_kube_alert(
            ledger=self.ledger,
            cfg_override=self._cfg(),
            issue_id="kube-v1",
            auto_close=True,
            no_push=True,
            kubectl_runner=self._alert_runner([]),
            get_bead_detail_fn=lambda _r, _id: (BeadDetail(id="kube-v1", title="VerifyAlert", status="open"), None),
            close_bead_fn=lambda _r, _id, **_: {"closed": _id},
            now_fn=lambda: now_box[0] + 60.0,
        )
        self.assertTrue(vres["auto_closed"])
        after_v = self.ledger.get_kube_watch_item(item_v.fingerprint)
        assert after_v is not None
        v_hist = after_v.meta.get("recurrence_history") or []
        self.assertEqual(len(v_hist), 2)
        self.assertEqual(v_hist[0]["bead_id"], "kube-v1")
        self.assertEqual(v_hist[0]["outcome"], "auto_closed")
        self.assertEqual(v_hist[0]["detail"], "verify_auto_close")

    def test_flapping_suppression_non_sliding_and_deduped_per_bead(self) -> None:
        base_now = 1_766_500_000.0
        now_box = [base_now]
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        t_first = base_now - 7200.0
        t_second = base_now - 3600.0

        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="warning",
            bead_id="kube-old2",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-old1", "at": t_first, "outcome": "auto_closed", "fingerprint": fp, "detail": "auto"},
                    {"bead_id": "kube-old2", "at": t_second, "outcome": "closed", "fingerprint": fp, "detail": "manual"},
                ]
            },
            now=t_second,
        )
        self._seed_cancelled_lane("lane-old2", "kube-old2", ts=t_second - 120.0, failure_category="prerequisite_parked")

        created: list[dict] = []
        watcher = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            closed_beads=[
                BeadIssue(
                    id="kube-old2",
                    title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
                    status="closed",
                    description=f"Fingerprint: `{fp}`",
                    closed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t_second)),
                    close_reason="Verified cleared on bay",
                )
            ],
            now_box=now_box,
            created_out=created,
        )
        r1 = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(created, [])
        self.assertEqual(r1["updated"][0]["action"], "flapping_suppressed")
        self.assertEqual(r1["updated"][0]["recurrence_count"], 2)
        expected_until = t_second + 86400.0
        self.assertAlmostEqual(r1["updated"][0]["flap_cooldown_until"], expected_until, places=2)

        stored = self.ledger.get_kube_watch_item(fp)
        assert stored is not None
        by_bid = {e["bead_id"]: e for e in stored.meta["recurrence_history"]}
        self.assertEqual(by_bid["kube-old2"]["outcome"], "prerequisite_parked")

        now_box[0] = base_now + 1800.0
        r2 = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(created, [])
        self.assertEqual(r2["updated"][0]["action"], "flapping_suppressed")
        self.assertEqual(r2["updated"][0]["recurrence_count"], 2)
        self.assertAlmostEqual(r2["updated"][0]["flap_cooldown_until"], expected_until, places=2)

        now_box[0] = expected_until + 60.0
        r3 = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r3["created"]), 1)
        self.assertEqual(r3["created"][0]["triage_action"], "propose")
        self.assertFalse(r3["created"][0]["auto_labeled"])
        self.assertNotIn("auto-factory", r3["created"][0]["labels"])
        self.assertEqual(r3["created"][0]["flap_downgrade"]["reason"], "flapping_post_cooldown")
        self.assertIn("Recurrence: 2 prior occurrence(s)", created[0]["description"])

        now_box[0] = t_second + 7 * 86400.0 + 120.0
        created_after: list[dict] = []
        watcher_expired = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            closed_beads=[],
            now_box=now_box,
            created_out=created_after,
        )
        r4 = watcher_expired.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r4["created"]), 1)
        self.assertTrue(r4["created"][0]["auto_labeled"])
        self.assertIn("auto-factory", r4["created"][0]["labels"])

    def test_merge_recurrence_priority_operator_skip_over_parked_and_closed(self) -> None:
        now = 1_766_500_000.0
        merged = _merge_recurrence_entries(
            [
                {"bead_id": "kube-x", "at": now - 300, "outcome": "auto_closed", "fingerprint": "fp", "detail": "ac"},
                {"bead_id": "kube-x", "at": now - 200, "outcome": "prerequisite_parked", "fingerprint": "fp", "detail": "pp"},
                {"bead_id": "kube-x", "at": now - 400, "outcome": "operator_skipped", "fingerprint": "fp", "detail": "dec-99"},
            ],
            now=now,
            retention_s=7 * 86400.0,
        )
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["outcome"], "operator_skipped")
        self.assertEqual(merged[0]["at"], now - 200)
        self.assertEqual(merged[0]["skipped_at"], now - 400)
        self.assertEqual(merged[0]["detail"], "dec-99")

    def test_skip_does_not_slide_on_auto_close_or_forge_cooldown_on_new_bead(self) -> None:
        base_now = 1_766_500_000.0
        now_box = [base_now]
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        title = "[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=title,
            severity="warning",
            bead_id="kube-skip-orig",
            status="open",
            now=base_now - 3600.0,
        )
        t_skip = base_now
        record_kube_watch_operator_skip(
            self.ledger,
            issue_id="kube-skip-orig",
            title=title,
            decision_id="dec-orig",
            decided_at=t_skip,
            decision_text="Option 2: Skip",
            repo_name="kube-lvl47",
            cfg=self._cfg(flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0),
        )
        after_skip = self.ledger.get_kube_watch_item(fp)
        assert after_skip is not None
        self.assertEqual(after_skip.meta.get("operator_skip_bead_id"), "kube-skip-orig")
        self.assertEqual(after_skip.meta["recurrence_history"][0]["skipped_at"], t_skip)

        t_close_orig = t_skip + 80000.0
        now_box[0] = t_close_orig
        closed: list[str] = []
        created_unused: list[dict] = []
        watcher_close1 = self._auto_spawn_watcher(
            alerts=[],
            open_beads=[BeadIssue(id="kube-skip-orig", title=title, status="open")],
            now_box=now_box,
            created_out=created_unused,
            closed_out=closed,
        )
        watcher_close1.tick(cfg_override=self._cfg(flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0), force=True)
        self.assertEqual(closed, ["kube-skip-orig"])
        after_close1 = self.ledger.get_kube_watch_item(fp)
        assert after_close1 is not None
        orig_entry = next(e for e in after_close1.meta["recurrence_history"] if e["bead_id"] == "kube-skip-orig")
        self.assertEqual(orig_entry["outcome"], "operator_skipped")
        self.assertEqual(orig_entry["at"], t_close_orig)
        self.assertEqual(orig_entry["skipped_at"], t_skip)

        now_box[0] = t_skip + 86460.0
        created: list[dict] = []
        watcher_refile = self._auto_spawn_watcher(
            alerts=[self._unbound_alert(severity="warning")],
            now_box=now_box,
            created_out=created,
        )
        r_refile = watcher_refile.tick(
            cfg_override=self._cfg(use_jev=True, flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0, flap_threshold=2),
            force=True,
        )
        self.assertEqual(len(r_refile["created"]), 1)
        new_bid = r_refile["created"][0]["bead_id"]
        self.assertNotEqual(new_bid, "kube-skip-orig")

        t_close_new = now_box[0] + 600.0
        now_box[0] = t_close_new
        watcher_close2 = self._auto_spawn_watcher(
            alerts=[],
            open_beads=[BeadIssue(id=new_bid, title=title, status="open")],
            now_box=now_box,
            created_out=created_unused,
            closed_out=closed,
        )
        watcher_close2.tick(cfg_override=self._cfg(flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0), force=True)
        self.assertIn(new_bid, closed)
        after_close2 = self.ledger.get_kube_watch_item(fp)
        assert after_close2 is not None
        self.assertEqual(after_close2.meta.get("operator_skip_bead_id"), "kube-skip-orig")
        by_bid = {e["bead_id"]: e for e in after_close2.meta["recurrence_history"]}
        self.assertEqual(by_bid[new_bid]["outcome"], "auto_closed")
        self.assertEqual(by_bid["kube-skip-orig"]["outcome"], "operator_skipped")
        self.assertEqual(by_bid["kube-skip-orig"]["skipped_at"], t_skip)

        now_box[0] = t_close_new + 60.0
        created_crit: list[dict] = []
        watcher_crit = self._auto_spawn_watcher(
            alerts=[self._unbound_alert(severity="critical")],
            now_box=now_box,
            created_out=created_crit,
        )
        r_crit = watcher_crit.tick(
            cfg_override=self._cfg(use_jev=True, flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0, flap_threshold=2),
            force=True,
        )
        self.assertEqual(len(r_crit["created"]), 1)

        fp_legacy = "kube-alert:bay:LegacySkip:monitoring:svc"
        legacy_title = "[kube/bay] LegacySkip (monitoring/svc)"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_legacy,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=legacy_title,
            severity="warning",
            bead_id="kube-new-unskipped",
            status="resolved",
            meta={
                "operator_skipped_at": t_skip,
                "operator_skip_decision_id": "dec-old-bead",
                "operator_skip_bead_id": "kube-old-skipped",
                "recurrence_history": [],
                "closed_at_epoch": t_close_new,
            },
            now=t_close_new,
        )
        watcher_legacy = self._auto_spawn_watcher(
            alerts=[
                {
                    "labels": {"alertname": "LegacySkip", "namespace": "monitoring", "app": "svc", "severity": "critical"},
                    "annotations": {"summary": "Legacy skip check"},
                }
            ],
            now_box=now_box,
            created_out=[],
        )
        r_legacy = watcher_legacy.tick(
            cfg_override=self._cfg(use_jev=True, flap_cooldown_s=86400.0, flap_window_s=7 * 86400.0, flap_threshold=2),
            force=True,
        )
        self.assertEqual(len(r_legacy["created"]), 1)

    def test_operator_skip_does_not_cross_cluster_or_hit_non_alert_items(self) -> None:
        now = 1_766_500_000.0
        shared_title = "SharedAlertTitle (monitoring/svc)"
        fp_bay = "kube-alert:bay:SharedAlertTitle:monitoring:svc"
        fp_vas = "kube-alert:vas:SharedAlertTitle:monitoring:svc"
        fp_non_alert = "renovate:kube-lvl47#99"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_bay,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=shared_title,
            severity="warning",
            bead_id="kube-bay-1",
            now=now - 60.0,
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_vas,
            source_type="alertmanager",
            cluster="vas",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=shared_title,
            severity="warning",
            bead_id="kube-vas-1",
            now=now - 60.0,
        )
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_non_alert,
            source_type="renovate_pr",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title=shared_title,
            severity="warning",
            bead_id="kube-ren-1",
            now=now - 60.0,
        )
        res = record_kube_watch_operator_skip(
            self.ledger,
            issue_id="kube-bay-1",
            title=shared_title,
            decision_id="dec-bay",
            decided_at=now,
            decision_text="Option 2: Skip",
            repo_name="kube-lvl47",
            cfg=self._cfg(),
        )
        self.assertEqual(res["matched_fingerprints"], [fp_bay])
        bay_item = self.ledger.get_kube_watch_item(fp_bay)
        vas_item = self.ledger.get_kube_watch_item(fp_vas)
        ren_item = self.ledger.get_kube_watch_item(fp_non_alert)
        assert bay_item is not None and vas_item is not None and ren_item is not None
        self.assertEqual(bay_item.meta.get("operator_skip_decision_id"), "dec-bay")
        self.assertNotIn("operator_skipped_at", vas_item.meta)
        self.assertNotIn("operator_skipped_at", ren_item.meta)

        res_fallback = record_kube_watch_operator_skip(
            self.ledger,
            issue_id="kube-unmatched",
            title=shared_title,
            decision_id="dec-fb",
            decided_at=now + 10.0,
            decision_text="Option 2: Skip",
            repo_name="kube-lvl47",
            cfg=self._cfg(),
        )
        self.assertEqual(sorted(res_fallback["matched_fingerprints"]), sorted([fp_bay, fp_vas]))
        ren_after = self.ledger.get_kube_watch_item(fp_non_alert)
        assert ren_after is not None
        self.assertNotIn("operator_skipped_at", ren_after.meta)

    def test_manual_decision_snooze_cold_start_closed_bead_window_zero_and_retention(self) -> None:
        now_box = [1_766_500_000.0]
        fp_m = "kube-alert:bay:ManualSnoozeAlert:monitoring:svc"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_m,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] ManualSnoozeAlert (monitoring/svc)",
            severity="warning",
            bead_id="kube-ms1",
            status="resolved",
            now=now_box[0] - 600.0,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-ms1",
            issue_id="kube-ms1",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="manual_or_wrong_repo",
            snooze_until=now_box[0] + 7200.0,
            meta={"auto_admission": True, "admission_category": "manual_or_wrong_repo"},
            now=now_box[0] - 600.0,
        )
        created_m: list[dict] = []
        watcher_m = self._auto_spawn_watcher(
            alerts=[
                {
                    "labels": {"alertname": "ManualSnoozeAlert", "namespace": "monitoring", "app": "svc", "severity": "warning"},
                    "annotations": {"summary": "Manual snooze"},
                }
            ],
            now_box=now_box,
            created_out=created_m,
        )
        r_m = watcher_m.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(created_m, [])
        self.assertEqual(r_m["updated"][0]["action"], "triage_snoozed")
        self.assertEqual(r_m["updated"][0]["suppression_reason"], "manual_decision_snooze")

        fp_cold = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        t1_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_box[0] - 1200.0))
        t2_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_box[0] - 600.0))
        closed_cold = [
            BeadIssue(
                id="kube-cold1",
                title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
                status="closed",
                description=f"Fingerprint: `{fp_cold}`",
                close_reason="Verified cleared on bay",
                closed_at=t1_iso,
            ),
            BeadIssue(
                id="kube-cold2",
                title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
                status="closed",
                description=f"Fingerprint: `{fp_cold}`",
                close_reason="Verified cleared on bay",
                closed_at=t2_iso,
            ),
        ]
        created_cold: list[dict] = []
        watcher_cold = KubeWatcher(
            self.ledger,
            kubectl_runner=self._alert_runner([self._unbound_alert()]),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, closed_after="": (closed_cold, None),
            get_bead_detail_fn=lambda _r, _id: (None, "not_found"),
            create_bead_fn=lambda _r, title, **kw: (
                created_cold.append({"title": title, **kw}) or BeadIssue(id="kube-cold-new", title=title, status="open")
            ),
            now_fn=lambda: now_box[0],
        )
        r_cold = watcher_cold.tick(cfg_override=self._cfg(use_jev=False), force=True)
        self.assertEqual(created_cold, [])
        self.assertEqual(r_cold["updated"][0]["action"], "flapping_suppressed")
        self.assertEqual(r_cold["updated"][0]["recurrence_count"], 2)

        r_win0 = watcher_cold.tick(cfg_override=self._cfg(use_jev=False, flap_window_s=0.0), force=True)
        self.assertEqual(len(r_win0["created"]), 1)

        fp_ret = "kube-alert:bay:RetentionAlert:monitoring:svc"
        skip_ts = now_box[0] - 5000.0
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_ret,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] RetentionAlert (monitoring/svc)",
            severity="warning",
            bead_id="kube-ret1",
            status="resolved",
            meta={
                "operator_skipped_at": skip_ts,
                "operator_skip_decision_id": "dec-ret",
                "operator_skip_bead_id": "kube-ret1",
                "recurrence_history": [
                    {
                        "bead_id": "kube-ret1",
                        "at": skip_ts,
                        "skipped_at": skip_ts,
                        "outcome": "operator_skipped",
                        "fingerprint": fp_ret,
                        "detail": "dec-ret",
                    }
                ],
            },
            now=skip_ts,
        )
        watcher_ret = self._auto_spawn_watcher(
            alerts=[
                {
                    "labels": {"alertname": "RetentionAlert", "namespace": "monitoring", "app": "svc", "severity": "warning"},
                    "annotations": {"summary": "Retention alert"},
                }
            ],
            now_box=now_box,
            created_out=[],
        )
        r_ret = watcher_ret.tick(
            cfg_override=self._cfg(use_jev=False, flap_window_s=3600.0, flap_cooldown_s=86400.0),
            force=True,
        )
        self.assertEqual(r_ret["updated"][0]["action"], "operator_skip_suppressed")
        after_ret = self.ledger.get_kube_watch_item(fp_ret)
        assert after_ret is not None
        self.assertEqual(len(after_ret.meta.get("recurrence_history") or []), 1)
        self.assertEqual(after_ret.meta["recurrence_history"][0]["detail"], "dec-ret")

        fp_lbl = "kube-alert:bay:StripLabelAlert:monitoring:svc"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_lbl,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] StripLabelAlert (monitoring/svc)",
            severity="warning",
            bead_id="kube-lbl2",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-lbl1", "at": now_box[0] - 1200.0, "outcome": "auto_closed", "fingerprint": fp_lbl, "detail": "ac"},
                    {"bead_id": "kube-lbl2", "at": now_box[0] - 600.0, "outcome": "auto_closed", "fingerprint": fp_lbl, "detail": "ac"},
                ]
            },
            now=now_box[0] - 600.0,
        )
        sig_with_label = WatchSignal(
            fingerprint=fp_lbl,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] StripLabelAlert (monitoring/svc)",
            severity="warning",
            priority=2,
            summary="Strip label",
            deterministic_action="auto_spawn",
            labels=["auto-factory", "kube-watch"],
            reason="test",
        )
        created_lbl: list[dict] = []
        watcher_lbl = KubeWatcher(
            self.ledger,
            kubectl_runner=self._alert_runner([]),
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=lambda _r, closed_after="": ([], None),
            get_bead_detail_fn=lambda _r, _id: (None, "not_found"),
            create_bead_fn=lambda _r, title, **kw: (
                created_lbl.append({"title": title, **kw}) or BeadIssue(id="kube-lbl-new", title=title, status="open")
            ),
            now_fn=lambda: now_box[0],
        )
        with mock.patch("lib.kube_watch.collect_alertmanager_signals", return_value=([sig_with_label], ["bay"], [])):
            r_lbl = watcher_lbl.tick(
                cfg_override=self._cfg(use_jev=False, flap_action="downgrade_propose"),
                force=True,
            )
        self.assertEqual(len(r_lbl["created"]), 1)
        self.assertFalse(r_lbl["created"][0]["auto_labeled"])
        self.assertNotIn("auto-factory", r_lbl["created"][0]["labels"])

    def test_operator_skip_suppresses_single_and_critical_and_dismissed_proposal_does_not(self) -> None:
        now_box = [1_766_500_000.0]
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="critical",
            bead_id="kube-ap1",
            now=now_box[0] - 600.0,
        )
        self.ledger.upsert_proactive_proposal(
            dedupe_key="kube-lvl47:kube-ap1",
            issue_id="kube-ap1",
            repo="kube-lvl47",
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
        )
        self.ledger.resolve_proactive_proposals(issue_id="kube-ap1", status="dismissed")
        self.ledger.record_event(
            "human_decision",
            {
                "decision_id": "dec-approve",
                "issue_id": "kube-ap1",
                "title": "[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
                "option": "1",
                "decision": "Option 1: Approve and spawn",
            },
        )
        created: list[dict] = []
        watcher = self._auto_spawn_watcher(
            alerts=[self._unbound_alert(severity="critical")],
            now_box=now_box,
            created_out=created,
        )
        r_approve = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r_approve["created"]), 1)

        skip_ts = now_box[0] - 300.0
        self.ledger.record_event(
            "human_decision",
            {
                "decision_id": "dec-skip1",
                "issue_id": "kube-skip1",
                "title": "[kube-watch] [kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
                "option": "2",
                "decision": "Option 2: Skip",
            },
        )
        with self.ledger._connect() as conn:
            conn.execute("UPDATE events SET created_at = ? WHERE kind = 'human_decision'", (skip_ts,))
        record_kube_watch_operator_skip(
            self.ledger,
            issue_id="kube-skip1",
            title="[kube-watch] [kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            decision_id="dec-skip1",
            decided_at=skip_ts,
            decision_text="Option 2: Skip",
            repo_name="kube-lvl47",
            cfg=self._cfg(),
        )
        created2: list[dict] = []
        watcher2 = self._auto_spawn_watcher(
            alerts=[self._unbound_alert(severity="critical")],
            now_box=now_box,
            created_out=created2,
        )
        r_skip = watcher2.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(created2, [])
        self.assertEqual(r_skip["updated"][0]["action"], "operator_skip_suppressed")
        self.assertAlmostEqual(r_skip["updated"][0]["flap_cooldown_until"], skip_ts + 86400.0, places=2)

    def test_critical_bypasses_automatic_flap_threshold_and_temp_auto_admission_excluded(self) -> None:
        now_box = [1_766_500_000.0]
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="critical",
            bead_id="kube-c2",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-c1", "at": now_box[0] - 1200, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                    {"bead_id": "kube-c2", "at": now_box[0] - 600, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                ]
            },
            now=now_box[0] - 600,
        )
        created: list[dict] = []
        watcher = self._auto_spawn_watcher(
            alerts=[self._unbound_alert(severity="critical")],
            now_box=now_box,
            created_out=created,
        )
        r_crit = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r_crit["created"]), 1)

        fp2 = "kube-alert:bay:BlockedAlert:monitoring:svc"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp2,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] BlockedAlert (monitoring/svc)",
            severity="warning",
            bead_id="kube-adm1",
            status="resolved",
            now=now_box[0] - 600,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-adm1",
            issue_id="kube-adm1",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="blocked_by_dependency:dep-1",
            snooze_until=now_box[0] + 3600.0,
            meta={"auto_admission": True, "admission_category": "blocked_by_dependency"},
            now=now_box[0] - 600,
        )
        created_adm: list[dict] = []
        watcher_adm = self._auto_spawn_watcher(
            alerts=[
                {
                    "labels": {"alertname": "BlockedAlert", "namespace": "monitoring", "app": "svc", "severity": "warning"},
                    "annotations": {"summary": "Blocked alert"},
                }
            ],
            now_box=now_box,
            created_out=created_adm,
        )
        r_adm = watcher_adm.tick(cfg_override=self._cfg(use_jev=True), force=True)
        self.assertEqual(len(r_adm["created"]), 1)

    def test_downgrade_propose_kill_switch_and_dry_run_purity(self) -> None:
        now_box = [1_766_500_000.0]
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="warning",
            bead_id="kube-d2",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-d1", "at": now_box[0] - 1200, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                    {"bead_id": "kube-d2", "at": now_box[0] - 600, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                ]
            },
            now=now_box[0] - 600,
        )
        before_item = self.ledger.get_kube_watch_item(fp)
        assert before_item is not None
        created_dry: list[dict] = []
        watcher = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            now_box=now_box,
            created_out=created_dry,
        )
        r_dry = watcher.tick(cfg_override=self._cfg(use_jev=True), force=True, dry_run=True)
        self.assertEqual(created_dry, [])
        self.assertEqual(r_dry["updated"][0]["action"], "flapping_suppressed")
        after_dry = self.ledger.get_kube_watch_item(fp)
        assert after_dry is not None
        self.assertEqual(after_dry.status, "resolved")
        self.assertEqual(after_dry.last_seen_at, before_item.last_seen_at)

        created_dg: list[dict] = []
        watcher_dg = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            now_box=now_box,
            created_out=created_dg,
        )
        r_dg = watcher_dg.tick(
            cfg_override=self._cfg(use_jev=True, flap_action="downgrade_propose"),
            force=True,
        )
        self.assertEqual(len(r_dg["created"]), 1)
        self.assertEqual(r_dg["created"][0]["triage_action"], "propose")
        self.assertFalse(r_dg["created"][0]["auto_labeled"])
        self.assertNotIn("auto-factory", r_dg["created"][0]["labels"])
        self.assertEqual(r_dg["created"][0]["flap_downgrade"]["reason"], "flapping_downgrade")

        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="warning",
            bead_id="kube-d2",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-d1", "at": now_box[0] - 1200, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                    {"bead_id": "kube-d2", "at": now_box[0] - 600, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                ]
            },
            now=now_box[0] - 600,
        )
        created_ks: list[dict] = []
        watcher_ks = self._auto_spawn_watcher(
            alerts=[self._unbound_alert()],
            now_box=now_box,
            created_out=created_ks,
        )
        r_ks = watcher_ks.tick(cfg_override=self._cfg(use_jev=True, flap_cooldown_s=0.0), force=True)
        self.assertEqual(len(r_ks["created"]), 1)
        self.assertTrue(r_ks["created"][0]["auto_labeled"])

    def test_controller_record_operator_decision_skip_vs_approve(self) -> None:
        from lib.controller import FactoryController
        from lib.herdr_client import HerdrClient

        herdr = mock.MagicMock(spec=HerdrClient)
        herdr.hc_binary = "hc"
        herdr.agent_list.return_value = []
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=herdr,
            kube_watch_config=self._cfg(),
            dry_run=False,
        )
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="warning",
            bead_id="kube-dec1",
        )
        al_approve, _ = self.ledger.open_alert(
            "[kube-watch] [kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            body="1) Approve and spawn\n2) Skip",
            source="kube_watch",
            issue_id="kube-dec1",
            repo="kube-lvl47",
        )
        ctl.record_operator_decision(
            alert_id=al_approve.alert_id,
            option="1",
            notify_ceo=False,
        )
        after_approve = self.ledger.get_kube_watch_item(fp)
        assert after_approve is not None
        self.assertNotIn("operator_skipped_at", after_approve.meta)
        self.assertEqual(self.ledger.list_proactive_triage(), [])

        al_skip, _ = self.ledger.open_alert(
            "[kube-watch] [kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            body="1) Approve and spawn\n2) Skip",
            source="kube_watch",
            issue_id="kube-dec1",
            repo="kube-lvl47",
        )
        res_skip = ctl.record_operator_decision(
            alert_id=al_skip.alert_id,
            option="2",
            notify_ceo=False,
        )
        after_skip = self.ledger.get_kube_watch_item(fp)
        assert after_skip is not None
        self.assertEqual(after_skip.meta.get("operator_skip_decision_id"), res_skip["decision_id"])
        self.assertGreater(float(after_skip.meta.get("operator_skipped_at") or 0.0), 0.0)
        hist = after_skip.meta.get("recurrence_history") or []
        self.assertEqual(hist[0]["outcome"], "operator_skipped")
        triage = self.ledger.list_proactive_triage()
        self.assertEqual(len(triage), 1)
        self.assertEqual(triage[0].verdict, "manual_decision")
        self.assertTrue(triage[0].reason.startswith("operator_skipped:"))

    def test_cli_config_kube_watch_flap_flags_and_hq_snapshot(self) -> None:
        from lib.fleet import FleetConfig
        from lib.hq_snapshot import build_config_snapshot
        from lib.proactive import ProactiveConfig

        mod = _load_factory_ctl_module()
        cfg_path = self.tmp_dir / "kube-watch.json"
        save_kube_watch_config(self._cfg(), config_path=cfg_path)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = mod.main(
                [
                    "--db",
                    str(self.db_path),
                    "config",
                    "kube-watch",
                    "--kube-config",
                    str(cfg_path),
                    "--flap-window",
                    "172800",
                    "--flap-cooldown",
                    "43200",
                    "--flap-threshold",
                    "3",
                    "--flap-action",
                    "downgrade_propose",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        loaded = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(loaded.flap_window_s, 172800.0)
        self.assertEqual(loaded.flap_cooldown_s, 43200.0)
        self.assertEqual(loaded.flap_threshold, 3)
        self.assertEqual(loaded.flap_action, "downgrade_propose")

        snap = build_config_snapshot(
            proactive_cfg=ProactiveConfig(),
            fleet_cfg=FleetConfig(),
            kube_watch_cfg=loaded,
        )
        kw_snap = snap["kube_watch"]
        self.assertEqual(kw_snap["flap_window_s"], 172800.0)
        self.assertEqual(kw_snap["flap_cooldown_s"], 43200.0)
        self.assertEqual(kw_snap["flap_threshold"], 3)
        self.assertEqual(kw_snap["flap_action"], "downgrade_propose")

    def test_scope_isolation_and_closed_beads_window_no_starvation(self) -> None:
        now = 1_766_500_000.0
        (self.kube_repo / "scripts").mkdir(parents=True, exist_ok=True)
        (self.kube_repo / "scripts" / "cve-triage.py").write_text("# stub\n", encoding="utf-8")

        captured_closed_after: list[str] = []

        def _list_closed(_repo: str, closed_after: str = ""):
            captured_closed_after.append(closed_after)
            return ([], None)

        def _cve_runner(argv: list[str], _cwd: Path):
            subcmd = argv[2]
            if subcmd == "aggregate":
                payload = {
                    "levers": [
                        {
                            "package": "openssl",
                            "fix_version": "3.5.10-r0",
                            "critical": 1,
                            "high": 0,
                            "images": ["harbor.butakov.su/lvl47/app:1.0"],
                        }
                    ]
                }
                return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")
            return subprocess.CompletedProcess(argv, 0, json.dumps({}), "")

        self.ledger.upsert_kube_watch_item(
            fingerprint="kube-cve-lever:openssl:3.5",
            source_type="cve_lever",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[cve-lever] Bump openssl -> 3.5.10-r0",
            severity="critical",
            bead_id="kube-old-cve",
            status="resolved",
            meta={
                "operator_skipped_at": now - 60.0,
                "operator_skip_decision_id": "dec-old",
                "recurrence_history": [
                    {"bead_id": "kube-c1", "at": now - 120, "outcome": "auto_closed", "fingerprint": "kube-cve-lever:openssl:3.5", "detail": "ac"},
                    {"bead_id": "kube-c2", "at": now - 60, "outcome": "auto_closed", "fingerprint": "kube-cve-lever:openssl:3.5", "detail": "ac"},
                ],
            },
            now=now - 60.0,
        )
        created_cve: list[dict] = []
        watcher = KubeWatcher(
            self.ledger,
            kubectl_runner=self._alert_runner([self._unbound_alert()]),
            cve_cmd_runner=_cve_runner,
            list_open_beads_fn=lambda _r: ([], None),
            list_closed_beads_fn=_list_closed,
            get_bead_detail_fn=lambda _r, _id: (None, "not_found"),
            create_bead_fn=lambda _r, title, **kw: (
                created_cve.append({"title": title, **kw}) or BeadIssue(id=f"kube-n{len(created_cve)}", title=title, status="open")
            ),
            now_fn=lambda: now,
        )
        cfg = self._cfg(
            watch_alerts=True,
            watch_cves=True,
            cve_closed_cooldown_s=3600.0,
            flap_window_s=10 * 86400.0,
            flap_cooldown_s=86400.0,
        )
        res = watcher.tick(cfg_override=cfg, force=True)
        self.assertEqual(len(res["created"]), 2)
        self.assertEqual(len(captured_closed_after), 1)
        expected_floor = now - 10 * 86400.0
        self.assertEqual(
            captured_closed_after[0],
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expected_floor)),
        )

    def test_operator_skip_honors_extended_snooze_until(self) -> None:
        t_skip = 1_766_500_000.0
        ext_snooze = t_skip + 168 * 3600.0
        fp = "kube-alert:bay:UnboundDNSProbeFlapping:monitoring:100.64.0.16:53"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] UnboundDNSProbeFlapping (monitoring/100.64.0.16:53)",
            severity="warning",
            bead_id="kube-w1l3l",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-p1", "at": t_skip - 7200.0, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                    {"bead_id": "kube-p2", "at": t_skip - 3600.0, "outcome": "auto_closed", "fingerprint": fp, "detail": "ac"},
                ]
            },
            now=t_skip - 3600.0,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-w1l3l",
            issue_id="kube-w1l3l",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="operator_skipped:dec-ext",
            snooze_until=ext_snooze,
            now=t_skip,
        )

        def _make_watcher(now_box: list[float], alerts: list[dict], created_out: list[dict]) -> KubeWatcher:
            return KubeWatcher(
                self.ledger,
                kubectl_runner=self._alert_runner(alerts),
                list_open_beads_fn=lambda _r: ([], None),
                list_closed_beads_fn=lambda _r, closed_after="": ([], None),
                get_bead_detail_fn=lambda _r, _id: (None, "not_found"),
                create_bead_fn=lambda _r, title, **kw: (
                    created_out.append({"title": title, **kw})
                    or BeadIssue(id=f"kube-n{len(created_out)}", title=title, status="open")
                ),
                now_fn=lambda: now_box[0],
            )

        cfg_sup = self._cfg(use_jev=False, flap_window_s=7 * 86400.0, flap_cooldown_s=86400.0, flap_action="suppress")

        now_box = [t_skip + 3600.0]
        created_early: list[dict] = []
        r_early = _make_watcher(now_box, [self._unbound_alert()], created_early).tick(cfg_override=cfg_sup, force=True)
        self.assertEqual(created_early, [])
        self.assertEqual(r_early["updated"][0]["action"], "operator_skip_suppressed")
        self.assertEqual(r_early["updated"][0]["suppression_reason"], "operator_skip_cooldown")

        now_box[0] = t_skip + 48 * 3600.0
        created_48: list[dict] = []
        r_48 = _make_watcher(now_box, [self._unbound_alert()], created_48).tick(cfg_override=cfg_sup, force=True)
        self.assertEqual(created_48, [])
        self.assertEqual(r_48["updated"][0]["action"], "triage_snoozed")
        self.assertEqual(r_48["updated"][0]["suppression_reason"], "manual_decision_snooze")
        self.assertEqual(r_48["updated"][0]["bead_id"], "kube-w1l3l")
        self.assertAlmostEqual(r_48["updated"][0]["flap_cooldown_until"], ext_snooze, places=2)
        item_48 = self.ledger.get_kube_watch_item(fp)
        assert item_48 is not None
        hist_48 = list(item_48.meta.get("recurrence_history") or [])

        now_box[0] = t_skip + 72 * 3600.0
        created_72: list[dict] = []
        r_72 = _make_watcher(now_box, [self._unbound_alert()], created_72).tick(cfg_override=cfg_sup, force=True)
        self.assertEqual(created_72, [])
        self.assertEqual(r_72["updated"][0]["action"], "triage_snoozed")
        item_72 = self.ledger.get_kube_watch_item(fp)
        assert item_72 is not None
        self.assertEqual(len(list(item_72.meta.get("recurrence_history") or [])), len(hist_48))

        now_box[0] = t_skip + 48 * 3600.0
        created_crit: list[dict] = []
        r_crit = _make_watcher(now_box, [self._unbound_alert(severity="critical")], created_crit).tick(
            cfg_override=cfg_sup, force=True
        )
        self.assertEqual(created_crit, [])
        self.assertEqual(r_crit["updated"][0]["action"], "triage_snoozed")
        self.assertEqual(r_crit["updated"][0]["suppression_reason"], "manual_decision_snooze")
        self.assertEqual(r_crit["updated"][0]["bead_id"], "kube-w1l3l")

        now_box[0] = ext_snooze + 60.0
        created_exp: list[dict] = []
        r_exp = _make_watcher(now_box, [self._unbound_alert()], created_exp).tick(cfg_override=cfg_sup, force=True)
        self.assertEqual(len(r_exp["created"]), 1)
        self.assertEqual(len(created_exp), 1)

        fp_down = "kube-alert:bay:ExtSkipDowngrade:monitoring:svc-down"
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_down,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] ExtSkipDowngrade (monitoring/svc-down)",
            severity="warning",
            bead_id="kube-down1",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-d1", "at": t_skip - 7200.0, "outcome": "auto_closed", "fingerprint": fp_down, "detail": "ac"},
                    {"bead_id": "kube-d2", "at": t_skip - 3600.0, "outcome": "auto_closed", "fingerprint": fp_down, "detail": "ac"},
                ]
            },
            now=t_skip - 3600.0,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-down1",
            issue_id="kube-down1",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="operator_skipped:dec-down",
            snooze_until=ext_snooze,
            now=t_skip,
        )
        alert_down = {
            "labels": {"alertname": "ExtSkipDowngrade", "namespace": "monitoring", "app": "svc-down", "severity": "warning"},
            "annotations": {"summary": "Downgrade check"},
        }
        cfg_down = self._cfg(use_jev=False, flap_window_s=7 * 86400.0, flap_cooldown_s=86400.0, flap_action="downgrade_propose")
        now_box[0] = t_skip + 48 * 3600.0
        created_down: list[dict] = []
        r_down = _make_watcher(now_box, [alert_down], created_down).tick(cfg_override=cfg_down, force=True)
        self.assertEqual(len(r_down["created"]), 1)
        self.assertEqual(r_down["created"][0]["flap_downgrade"]["reason"], "manual_decision_downgrade")
        self.assertIn("reason=manual_decision_downgrade", created_down[0]["description"])

        for suffix, bid, snooze_val in (("Zero", "kube-z1", 0.0), ("Past", "kube-past1", t_skip + 3600.0)):
            fp_edge = f"kube-alert:bay:ExtSkip{suffix}:monitoring:svc-{suffix.lower()}"
            self.ledger.upsert_kube_watch_item(
                fingerprint=fp_edge,
                source_type="alertmanager",
                cluster="bay",
                repo_name="kube-lvl47",
                repo_root=str(self.kube_repo),
                title=f"[kube/bay] ExtSkip{suffix} (monitoring/svc-{suffix.lower()})",
                severity="warning",
                bead_id=bid,
                status="resolved",
                meta={
                    "recurrence_history": [
                        {"bead_id": f"{bid}-a", "at": t_skip - 7200.0, "outcome": "auto_closed", "fingerprint": fp_edge, "detail": "ac"},
                        {"bead_id": f"{bid}-b", "at": t_skip - 3600.0, "outcome": "auto_closed", "fingerprint": fp_edge, "detail": "ac"},
                    ]
                },
                now=t_skip - 3600.0,
            )
            self.ledger.upsert_proactive_triage(
                dedupe_key=f"kube-lvl47:{bid}",
                issue_id=bid,
                repo="kube-lvl47",
                verdict="manual_decision",
                reason=f"operator_skipped:dec-{suffix.lower()}",
                snooze_until=snooze_val,
                now=t_skip,
            )
            alert_edge = {
                "labels": {
                    "alertname": f"ExtSkip{suffix}",
                    "namespace": "monitoring",
                    "app": f"svc-{suffix.lower()}",
                    "severity": "warning",
                },
                "annotations": {"summary": f"Edge {suffix}"},
            }
            now_box[0] = t_skip + 48 * 3600.0
            created_edge: list[dict] = []
            r_edge = _make_watcher(now_box, [alert_edge], created_edge).tick(cfg_override=cfg_sup, force=True)
            self.assertEqual(len(r_edge["created"]), 1)
            self.assertEqual(r_edge["created"][0]["flap_downgrade"]["reason"], "flapping_post_cooldown")

        fp_multi = "kube-alert:bay:ExtSkipMulti:monitoring:svc-multi"
        longer_snooze = t_skip + 120 * 3600.0
        shorter_snooze = t_skip + 72 * 3600.0
        self.ledger.upsert_kube_watch_item(
            fingerprint=fp_multi,
            source_type="alertmanager",
            cluster="bay",
            repo_name="kube-lvl47",
            repo_root=str(self.kube_repo),
            title="[kube/bay] ExtSkipMulti (monitoring/svc-multi)",
            severity="warning",
            bead_id="kube-multi-skip",
            status="resolved",
            meta={
                "recurrence_history": [
                    {"bead_id": "kube-multi-skip", "at": t_skip - 7200.0, "outcome": "operator_skipped", "fingerprint": fp_multi, "detail": "dec-long"},
                    {"bead_id": "kube-multi-man", "at": t_skip - 3600.0, "outcome": "manual_decision_snoozed", "fingerprint": fp_multi, "detail": "human"},
                ]
            },
            now=t_skip - 3600.0,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-multi-skip",
            issue_id="kube-multi-skip",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="operator_skipped:dec-long",
            snooze_until=longer_snooze,
            now=t_skip,
        )
        self.ledger.upsert_proactive_triage(
            dedupe_key="kube-lvl47:kube-multi-man",
            issue_id="kube-multi-man",
            repo="kube-lvl47",
            verdict="manual_decision",
            reason="human_hold",
            snooze_until=shorter_snooze,
            now=t_skip,
        )
        alert_multi = {
            "labels": {"alertname": "ExtSkipMulti", "namespace": "monitoring", "app": "svc-multi", "severity": "warning"},
            "annotations": {"summary": "Multi linked"},
        }
        now_box[0] = t_skip + 48 * 3600.0
        created_multi: list[dict] = []
        r_multi = _make_watcher(now_box, [alert_multi], created_multi).tick(cfg_override=cfg_sup, force=True)
        self.assertEqual(created_multi, [])
        self.assertEqual(r_multi["updated"][0]["action"], "triage_snoozed")
        self.assertEqual(r_multi["updated"][0]["bead_id"], "kube-multi-skip")
        self.assertAlmostEqual(r_multi["updated"][0]["flap_cooldown_until"], longer_snooze, places=2)


if __name__ == "__main__":
    unittest.main()
