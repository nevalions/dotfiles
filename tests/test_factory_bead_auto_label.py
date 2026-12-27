from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib import beads as beads_mod
from lib import jev_eval as jev_eval_mod
from lib import jev_questions as jq_mod
from lib import stats as stats_mod


def _load_factory_ctl_module():
    name = "factory_ctl_bead_auto_label_test"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(FACTORY_CTL))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class _NullSink:
    def record(self, row: dict[str, Any]) -> None:
        return None


class _StubJevClient:
    def __init__(
        self,
        *,
        pick: str = "auto_factory",
        confidence: float = 0.92,
        concrete: float = 0.91,
        high_risk: float = 0.05,
        unsure_reason: str | None = None,
        raise_exc: Exception | None = None,
        model: str = "jev-1.15.0",
    ) -> None:
        self.jg = jq_mod.load_jevgate()
        self.pick = pick
        self.confidence = confidence
        self.concrete = concrete
        self.high_risk = high_risk
        self.unsure_reason = unsure_reason
        self.raise_exc = raise_exc
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def ask(
        self,
        state: dict[str, Any],
        questions: dict[str, Any],
        *,
        schema_version: str = "1",
        context: dict[str, Any] | None = None,
    ) -> Any:
        self.calls.append({"state": state, "questions": tuple(questions.keys()), "context": dict(context or {})})
        if self.raise_exc is not None:
            raise self.raise_exc
        answers: dict[str, Any] = {}
        if self.unsure_reason:
            for name in questions:
                answers[name] = self.jg.Unsure(self.unsure_reason)
        else:
            for name, q in questions.items():
                if isinstance(q, self.jg.ChoiceQ):
                    keys = list(q.criteria.keys())
                    rem = round((1.0 - self.confidence) / max(1, len(keys) - 1), 6)
                    probs = {k: (self.confidence if k == self.pick else rem) for k in keys}
                    answers[name] = self.jg.Choice(self.pick, probs, self.confidence)
                elif name == "has_concrete_scope_and_acceptance":
                    answers[name] = self.jg.Noul(self.concrete)
                else:
                    answers[name] = self.jg.Noul(self.high_risk)
        meta = {
            "schema_version": schema_version,
            "state_sha256": self.jg.state_key(state, schema_version, tuple(questions)),
            "model": self.model,
            "model_version": self.model,
            "unsure": self.unsure_reason,
        }
        return self.jg.Verdict(answers, meta)


def _make_router(client: _StubJevClient, *, active: bool = True) -> jq_mod.FactoryJevRouter:
    return jq_mod.FactoryJevRouter(
        jev_client=client,
        sink=_NullSink(),
        active_gates={"bead_auto_label": active},
    )


def _make_create_args(
    repo_path: Path,
    *,
    title: str = "Fix timeout parsing in beads.py",
    body: str = "Handle invalid env values in factory/.config/factory/lib/beads.py.",
    acceptance: str = "Unit tests pass and python3 validate.py exits 0.",
    priority: int = 2,
    issue_type: str = "bug",
    labels: list[str] | None = None,
    auto_label_jev: bool = False,
    no_auto_label: bool = False,
    record_only: bool = False,
    proactive_config: Path | None = None,
    gates_config: Path | None = None,
    plain: bool = False,
    emit_json: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        bead_cmd="create",
        repo=str(repo_path),
        title=title,
        body=body,
        acceptance=acceptance,
        priority=priority,
        type=issue_type,
        label=labels,
        auto_label_jev=auto_label_jev,
        no_auto_label=no_auto_label,
        record_only=record_only,
        proactive_config=str(proactive_config) if proactive_config is not None else None,
        gates_config=str(gates_config) if gates_config is not None else None,
        plain=plain,
        json=emit_json,
        no_push=True,
        timeout=30.0,
        conflict_strategy=None,
    )


def _fake_file_bead_factory(captured: list[dict[str, Any]]):
    def _fake_file_bead(repo_path: str | Path, title: str, **kwargs: Any) -> dict[str, Any]:
        captured.append({"repo_path": str(repo_path), "title": title, **kwargs})
        cleaned_labels = list(dict.fromkeys(str(lbl or "").strip() for lbl in kwargs.get("labels", ()) if str(lbl or "").strip()))
        return {
            "ok": True,
            "repo": Path(repo_path).name,
            "repo_path": str(repo_path),
            "issue_id": "dotfiles-abc",
            "title": title,
            "status": "open",
            "priority": kwargs.get("priority", 2),
            "issue_type": kwargs.get("issue_type", "bug"),
            "labels": cleaned_labels,
            "dolt_pushed": False,
            "warnings": [],
            "recovery_actions": [],
        }

    return _fake_file_bead


class TestGate16RegistryAndTruthTable(unittest.TestCase):
    def test_registry_defaults_and_16_gate_parity(self) -> None:
        self.assertIs(jq_mod.DEFAULT_ACTIVE_GATES["bead_auto_label"], False)
        self.assertEqual(jq_mod.SHADOW_COMPARE_FIELDS["bead_auto_label"], ("action",))
        self.assertEqual(jq_mod.BEAD_AUTO_LABEL_THRESHOLD, 0.75)
        self.assertEqual(jq_mod.BEAD_AUTO_LABEL_CHOICES, ("auto_factory", "propose", "human_only"))
        self.assertIn("bead_auto_label", stats_mod.JEV_GATES)
        self.assertEqual(len(stats_mod.JEV_GATES), 16)
        self.assertEqual(jev_eval_mod.GATE_DISPATCH["bead_auto_label"], "gate16_bead_auto_label")
        for q_name in ("auto_label_decision", "has_concrete_scope_and_acceptance", "has_high_risk_or_human_gate"):
            self.assertIn(q_name, stats_mod._JEV_075_QUESTIONS)

    def test_auto_factory_verdict_allows_label(self) -> None:
        client = _StubJevClient(pick="auto_factory", confidence=0.92, concrete=0.91, high_risk=0.05)
        res = _make_router(client, active=True).gate16_bead_auto_label(
            repo="dotfiles",
            title="Fix timeout parsing",
            body="Concrete change in factory/.config/factory/lib/beads.py",
            acceptance="tests pass",
            computed={"single_repo_scope": True},
        )
        self.assertTrue(res.active)
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(res.decision["action"], "auto_factory")
        self.assertTrue(res.decision["allow_auto_label"])
        self.assertEqual(res.decision["reason"], "jev_safe_single_repo_auto_factory")

    def test_propose_verdict_and_missing_concrete_fail_closed(self) -> None:
        c_propose = _StubJevClient(pick="propose", confidence=0.88, concrete=0.20, high_risk=0.08)
        r_propose = _make_router(c_propose).gate16_bead_auto_label(repo="dotfiles", title="Improve UX")
        self.assertEqual(r_propose.decision["action"], "propose")
        self.assertFalse(r_propose.decision["allow_auto_label"])
        self.assertEqual(r_propose.decision["reason"], "jev_propose")

        c_non_concrete = _StubJevClient(pick="auto_factory", confidence=0.91, concrete=0.15, high_risk=0.05)
        r_non_concrete = _make_router(c_non_concrete).gate16_bead_auto_label(repo="dotfiles", title="Tweak colors")
        self.assertEqual(r_non_concrete.decision["action"], "propose")
        self.assertFalse(r_non_concrete.decision["allow_auto_label"])
        self.assertEqual(r_non_concrete.decision["reason"], "jev_propose_or_unsure")

        c_unsure_concrete = _StubJevClient(pick="auto_factory", confidence=0.91, concrete=0.55, high_risk=0.05)
        r_unsure_concrete = _make_router(c_unsure_concrete).gate16_bead_auto_label(repo="dotfiles", title="Tweak colors")
        self.assertEqual(r_unsure_concrete.decision["action"], "propose")
        self.assertFalse(r_unsure_concrete.decision["allow_auto_label"])

    def test_human_only_via_choice_or_high_risk_flag(self) -> None:
        c_choice = _StubJevClient(pick="human_only", confidence=0.90, concrete=0.85, high_risk=0.10)
        r_choice = _make_router(c_choice).gate16_bead_auto_label(repo="kube-lvl47", title="Rotate SOPS keys")
        self.assertEqual(r_choice.decision["action"], "human_only")
        self.assertFalse(r_choice.decision["allow_auto_label"])
        self.assertEqual(r_choice.decision["reason"], "jev_human_only_or_high_risk")

        c_risk = _StubJevClient(pick="auto_factory", confidence=0.93, concrete=0.92, high_risk=0.89)
        r_risk = _make_router(c_risk).gate16_bead_auto_label(repo="kube-lvl47", title="Drop prod table")
        self.assertEqual(r_risk.decision["action"], "human_only")
        self.assertFalse(r_risk.decision["allow_auto_label"])
        self.assertEqual(r_risk.decision["reason"], "jev_human_only_or_high_risk")

    def test_unsure_and_low_confidence_fail_closed(self) -> None:
        for reason in ("timeout", "not_configured", "circuit_open"):
            client = _StubJevClient(unsure_reason=reason)
            res = _make_router(client).gate16_bead_auto_label(repo="dotfiles", title="Fix bug")
            self.assertEqual(res.decision["action"], "propose")
            self.assertFalse(res.decision["allow_auto_label"])
            self.assertEqual(res.decision["reason"], f"jev_unsure:{reason}")

        c_low = _StubJevClient(pick="auto_factory", confidence=0.65, concrete=0.91, high_risk=0.05)
        r_low = _make_router(c_low).gate16_bead_auto_label(repo="dotfiles", title="Fix bug")
        self.assertEqual(r_low.decision["action"], "propose")
        self.assertFalse(r_low.decision["allow_auto_label"])
        self.assertEqual(r_low.decision["reason"], "jev_propose_or_unsure")

    def test_inactive_shadow_mode_returns_incumbent_no_label(self) -> None:
        client = _StubJevClient(pick="auto_factory", confidence=0.95, concrete=0.95, high_risk=0.02)
        res = _make_router(client, active=False).gate16_bead_auto_label(
            repo="dotfiles",
            title="Fix bug",
            active_override=None,
        )
        self.assertFalse(res.active)
        self.assertEqual(res.decision["action"], "propose")
        self.assertFalse(res.decision["allow_auto_label"])
        self.assertEqual(res.decision["reason"], "incumbent_no_auto_label")

    def test_deterministic_computed_prechecks_skip_jev_call(self) -> None:
        cases = (
            ({"explicit_no_auto_label": True}, "explicit_no_auto_label"),
            ({"record_only": True}, "record_only_semantics"),
            ({"repo_disabled": True}, "repo_disabled_in_proactive"),
            ({"single_repo_scope": False}, "multi_repo_scope_blocked"),
        )
        for computed, expected_reason in cases:
            client = _StubJevClient(pick="auto_factory")
            res = _make_router(client, active=True).gate16_bead_auto_label(
                repo="dotfiles",
                title="Fix bug",
                computed=computed,
            )
            self.assertEqual(len(client.calls), 0)
            self.assertEqual(res.decision["action"], "propose")
            self.assertFalse(res.decision["allow_auto_label"])
            self.assertEqual(res.decision["reason"], expected_reason)


class TestBeadCreateAutoLabelCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.ctl = _load_factory_ctl_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "dotfiles"
        self.repo.mkdir()
        self.proactive_cfg = self.root / "proactive.json"
        self.gates_cfg = self.root / "gates.json"
        self.proactive_cfg.write_text(json.dumps({"disabled_repos": []}), encoding="utf-8")
        self.gates_cfg.write_text(json.dumps({"bead_auto_label": False}), encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cmd_bead(
        self,
        args: argparse.Namespace,
        *,
        router: jq_mod.FactoryJevRouter | None = None,
        captured: list[dict[str, Any]] | None = None,
    ) -> tuple[int, str, list[dict[str, Any]]]:
        calls = captured if captured is not None else []
        buf = io.StringIO()
        factory_router_patch = mock.patch.object(
            self.ctl,
            "FactoryJevRouter",
            return_value=router if router is not None else _make_router(_StubJevClient()),
        )
        with (
            mock.patch.object(self.ctl, "file_bead", side_effect=_fake_file_bead_factory(calls)),
            factory_router_patch,
            redirect_stdout(buf),
        ):
            rc = self.ctl.cmd_bead(args)
        return rc, buf.getvalue(), calls

    def test_default_off_never_calls_jev_or_adds_label(self) -> None:
        client = _StubJevClient(pick="auto_factory")
        router = _make_router(client, active=False)
        args = _make_create_args(
            self.repo,
            proactive_config=self.proactive_cfg,
            gates_config=self.gates_cfg,
            acceptance="Verify tests pass",
        )
        rc, out, calls = self._run_cmd_bead(args, router=router)
        self.assertEqual(rc, 0)
        self.assertEqual(len(client.calls), 0)
        payload = json.loads(out)
        self.assertFalse(payload["auto_labeled"])
        self.assertEqual(payload["auto_label_decision"], "skipped")
        self.assertEqual(payload["auto_label_reason"], "gate_disabled")
        self.assertIsNone(payload["auto_label_jev"])
        self.assertNotIn("auto-factory", payload["labels"])
        self.assertEqual(calls[0]["acceptance"], "Verify tests pass")

    def test_auto_label_jev_flag_allows_auto_factory_and_deduplicates_label(self) -> None:
        client = _StubJevClient(pick="auto_factory", confidence=0.93, concrete=0.92, high_risk=0.04)
        router = _make_router(client, active=False)
        args = _make_create_args(
            self.repo,
            labels=["bugfix", "auto-factory"],
            auto_label_jev=True,
            proactive_config=self.proactive_cfg,
            gates_config=self.gates_cfg,
        )
        rc, out, calls = self._run_cmd_bead(args, router=router)
        self.assertEqual(rc, 0)
        self.assertEqual(len(client.calls), 1)
        payload = json.loads(out)
        self.assertTrue(payload["auto_labeled"])
        self.assertEqual(payload["auto_label_decision"], "auto_factory")
        self.assertEqual(payload["auto_label_reason"], "jev_safe_single_repo_auto_factory")
        self.assertIsInstance(payload["auto_label_jev"], dict)
        self.assertEqual(payload["labels"].count("auto-factory"), 1)
        self.assertEqual(calls[0]["labels"], ["bugfix", "auto-factory"])

    def test_config_enabled_runs_gate_and_respects_propose_and_human_only(self) -> None:
        self.gates_cfg.write_text(json.dumps({"bead_auto_label": True}), encoding="utf-8")
        for pick, expected_decision, expected_reason in (
            ("propose", "propose", "jev_propose"),
            ("human_only", "human_only", "jev_human_only_or_high_risk"),
        ):
            client = _StubJevClient(pick=pick, confidence=0.90, concrete=0.20, high_risk=0.05)
            router = _make_router(client, active=True)
            args = _make_create_args(
                self.repo,
                auto_label_jev=False,
                proactive_config=self.proactive_cfg,
                gates_config=self.gates_cfg,
            )
            rc, out, _ = self._run_cmd_bead(args, router=router)
            self.assertEqual(rc, 0)
            self.assertEqual(len(client.calls), 1)
            payload = json.loads(out)
            self.assertFalse(payload["auto_labeled"])
            self.assertEqual(payload["auto_label_decision"], expected_decision)
            self.assertEqual(payload["auto_label_reason"], expected_reason)
            self.assertNotIn("auto-factory", payload["labels"])

    def test_disabled_repos_blocks_by_name_and_path_without_calling_jev(self) -> None:
        for disabled_entry in (self.repo.name, str(self.repo)):
            self.proactive_cfg.write_text(json.dumps({"disabled_repos": [disabled_entry]}), encoding="utf-8")
            client = _StubJevClient(pick="auto_factory", confidence=0.95, concrete=0.95, high_risk=0.02)
            router = _make_router(client, active=True)
            args = _make_create_args(
                self.repo,
                auto_label_jev=True,
                proactive_config=self.proactive_cfg,
                gates_config=self.gates_cfg,
            )
            rc, out, _ = self._run_cmd_bead(args, router=router)
            self.assertEqual(rc, 0)
            self.assertEqual(len(client.calls), 0)
            payload = json.loads(out)
            self.assertFalse(payload["auto_labeled"])
            self.assertEqual(payload["auto_label_decision"], "propose")
            self.assertEqual(payload["auto_label_reason"], "repo_disabled_in_proactive")
            self.assertEqual(payload["auto_label_jev"]["decision"]["action"], "propose")
            self.assertNotIn("auto-factory", payload["labels"])

    def test_jev_exception_and_unsure_timeout_fail_closed(self) -> None:
        for exc, expected_reason in (
            (TimeoutError("deadline exceeded"), "jev_error:TimeoutError"),
            (RuntimeError("boom"), "jev_error:RuntimeError"),
        ):
            client = _StubJevClient(raise_exc=exc)
            router = _make_router(client, active=True)
            args = _make_create_args(
                self.repo,
                auto_label_jev=True,
                proactive_config=self.proactive_cfg,
                gates_config=self.gates_cfg,
            )
            rc, out, _ = self._run_cmd_bead(args, router=router)
            self.assertEqual(rc, 0)
            payload = json.loads(out)
            self.assertFalse(payload["auto_labeled"])
            self.assertEqual(payload["auto_label_decision"], "propose")
            self.assertEqual(payload["auto_label_reason"], expected_reason)
            self.assertNotIn("auto-factory", payload["labels"])

        c_unsure = _StubJevClient(unsure_reason="timeout")
        args_unsure = _make_create_args(
            self.repo,
            auto_label_jev=True,
            proactive_config=self.proactive_cfg,
            gates_config=self.gates_cfg,
        )
        rc, out, _ = self._run_cmd_bead(args_unsure, router=_make_router(c_unsure, active=True))
        self.assertEqual(rc, 0)
        payload = json.loads(out)
        self.assertFalse(payload["auto_labeled"])
        self.assertEqual(payload["auto_label_decision"], "propose")
        self.assertEqual(payload["auto_label_reason"], "jev_unsure:timeout")

    def test_corrupt_config_fails_closed(self) -> None:
        self.gates_cfg.write_text("{not-json", encoding="utf-8")
        client = _StubJevClient(pick="auto_factory")
        with mock.patch.object(self.ctl, "load_gate_modes", side_effect=ValueError("bad json")):
            res = self.ctl._evaluate_bead_auto_label(
                repo_path=self.repo,
                title="Fix bug",
                auto_label_jev=True,
                proactive_config_path=self.proactive_cfg,
                gates_config_path=self.gates_cfg,
                jev_router=_make_router(client),
            )
        self.assertEqual(len(client.calls), 0)
        self.assertFalse(res["auto_labeled"])
        self.assertEqual(res["action"], "propose")
        self.assertEqual(res["reason"], "config_error:ValueError")

    def test_no_auto_label_and_record_only_override_everything(self) -> None:
        self.gates_cfg.write_text(json.dumps({"bead_auto_label": True}), encoding="utf-8")
        cases = (
            ({"no_auto_label": True, "auto_label_jev": False}, "explicit_no_auto_label"),
            ({"no_auto_label": True, "auto_label_jev": True}, "explicit_no_auto_label"),
            ({"record_only": True, "auto_label_jev": False}, "record_only_semantics"),
            ({"record_only": True, "auto_label_jev": True}, "record_only_semantics"),
        )
        for flags, expected_reason in cases:
            client = _StubJevClient(pick="auto_factory", confidence=0.95, concrete=0.95, high_risk=0.02)
            router = _make_router(client, active=True)
            args = _make_create_args(
                self.repo,
                labels=["triage", "auto-factory"],
                proactive_config=self.proactive_cfg,
                gates_config=self.gates_cfg,
                **flags,
            )
            rc, out, _ = self._run_cmd_bead(args, router=router)
            self.assertEqual(rc, 0)
            self.assertEqual(len(client.calls), 0)
            payload = json.loads(out)
            self.assertFalse(payload["auto_labeled"])
            self.assertEqual(payload["auto_label_decision"], "skipped")
            self.assertEqual(payload["auto_label_reason"], expected_reason)
            self.assertNotIn("auto-factory", payload["labels"])
            self.assertIn("triage", payload["labels"])

    def test_plain_vs_json_output_format(self) -> None:
        client = _StubJevClient(pick="auto_factory", confidence=0.94, concrete=0.92, high_risk=0.04)
        router = _make_router(client, active=False)
        args_plain = _make_create_args(
            self.repo,
            auto_label_jev=True,
            plain=True,
            emit_json=False,
            proactive_config=self.proactive_cfg,
            gates_config=self.gates_cfg,
        )
        rc, plain_out, _ = self._run_cmd_bead(args_plain, router=router)
        self.assertEqual(rc, 0)
        lines = [line for line in plain_out.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertIn("dotfiles-abc", lines[0])
        self.assertIn("auto-label=auto_factory", lines[0])
        self.assertIn("jev_safe_single_repo_auto_factory", lines[0])

        args_both = _make_create_args(
            self.repo,
            auto_label_jev=True,
            plain=True,
            emit_json=True,
            proactive_config=self.proactive_cfg,
            gates_config=self.gates_cfg,
        )
        rc, json_out, _ = self._run_cmd_bead(args_both, router=_make_router(_StubJevClient()))
        self.assertEqual(rc, 0)
        payload = json.loads(json_out)
        self.assertEqual(payload["issue_id"], "dotfiles-abc")
        self.assertIn("auto_label_decision", payload)
        self.assertIn("auto_label_reason", payload)

    def test_file_bead_forwards_acceptance_and_deduplicates_labels(self) -> None:
        fake_issue = beads_mod.BeadIssue(id="dotfiles-xyz", title="Test", status="open", priority=2, issue_type="task")
        with (
            mock.patch.object(beads_mod, "_create_bead_with_meta", return_value=(fake_issue, [], [])) as create_mock,
            mock.patch.object(beads_mod, "_best_effort_bd_dolt_push", return_value=False),
        ):
            res = beads_mod.file_bead(
                self.repo,
                "Test",
                description="Body",
                acceptance="Passes unit tests",
                issue_type="task",
                labels=["auto-factory", "bug", "auto-factory", " "],
                push_dolt=False,
            )
        self.assertEqual(res["labels"], ["auto-factory", "bug"])
        self.assertEqual(create_mock.call_args.kwargs["acceptance"], "Passes unit tests")
        self.assertEqual(create_mock.call_args.kwargs["labels"], ["auto-factory", "bug"])

    def test_create_skills_remain_record_only_by_default(self) -> None:
        for rel in (
            "codex-skills/.agents/skills/create/SKILL.md",
            "claude-skills/.claude/skills/create/SKILL.md",
        ):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("--auto-label-jev", text, rel)
            self.assertNotIn("auto-factory", text, rel)


if __name__ == "__main__":
    unittest.main()
