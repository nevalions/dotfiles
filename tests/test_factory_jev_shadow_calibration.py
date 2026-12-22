"""Tests for shadow-mode Jev gate TTL cooldown/dedupe and semantic shadow_agree_rate."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CONFIG_DIR = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CONFIG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CONFIG_DIR))

from lib.jev_questions import (  # noqa: E402
    DEFAULT_SHADOW_COOLDOWN_SECONDS,
    FactoryJevRouter,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    MODEL_BUILDER_DEFAULT,
    backfill_shadow_calibration_log,
    load_jevgate,
    load_shadow_cooldown_seconds,
    recompute_shadow_row_agree,
    shadow_decisions_agree,
)
from lib.ledger import FactoryLedger  # noqa: E402
from lib.stats import compute_stats  # noqa: E402


class _CountingSink:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, row: Mapping[str, Any]) -> None:
        self.rows.append(dict(row))


class _CountingStubJev:
    def __init__(
        self,
        probs: Mapping[str, float],
        *,
        sink: Any | None = None,
        raise_exc: Exception | None = None,
    ) -> None:
        self.jg = load_jevgate()
        self.probs = dict(probs)
        self.sink = sink
        self.raise_exc = raise_exc
        self.model = "jev-stub"
        self.ask_calls = 0

    def ask(
        self,
        state: str,
        questions: Mapping[str, Any],
        *,
        schema_version: int,
        context: Mapping[str, Any] | None = None,
    ) -> Any:
        self.ask_calls += 1
        if self.raise_exc is not None:
            raise self.raise_exc
        answers: dict[str, Any] = {}
        raw_answers: dict[str, Any] = {}
        for name, q in questions.items():
            if name in self.probs:
                p = float(self.probs[name])
                answers[name] = self.jg.Noul(p=p)
                raw_answers[name] = p
            elif hasattr(q, "options"):
                first = next(iter(q.options))
                answers[name] = self.jg.Choice(option=first, p=0.9, probabilities={first: 0.9})
                raw_answers[name] = {first: 0.9}
            else:
                answers[name] = self.jg.Unsure("stub_missing")
        meta = {
            "schema_version": schema_version,
            "state_sha256": self.jg.state_key(state, schema_version, tuple(questions)),
            "model": self.model,
            "model_version": self.model,
            "input_tokens": 120,
            "cost_usd": 0.0001,
            "latency_ms": 15,
            "unsure": None if self.probs else "stub_missing",
        }
        verdict = self.jg.Verdict(answers, meta)
        if self.sink is not None:
            row = dict(context or {})
            row.update(meta)
            row["ts"] = 1_700_000_000.0 + self.ask_calls
            row["answers"] = {
                n: (
                    {"type": "noul", "p": a.p, "margin": a.margin}
                    if isinstance(a, self.jg.Noul)
                    else {"type": "unsure", "reason": getattr(a, "reason", "unsure"), "margin": 0.0}
                )
                for n, a in answers.items()
            }
            row["raw_answers"] = raw_answers
            self.sink.write(row)
        return verdict


class TestShadowCooldownAndDedupe(unittest.TestCase):
    def test_load_shadow_cooldown_seconds_env_parsing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FACTORY_JEV_SHADOW_COOLDOWN_SECONDS", None)
            self.assertEqual(load_shadow_cooldown_seconds(), DEFAULT_SHADOW_COOLDOWN_SECONDS)
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "0"}):
            self.assertEqual(load_shadow_cooldown_seconds(), 0.0)
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "45.5"}):
            self.assertEqual(load_shadow_cooldown_seconds(), 45.5)
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "-10"}):
            self.assertEqual(load_shadow_cooldown_seconds(), 0.0)
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "not-a-number"}):
            self.assertEqual(load_shadow_cooldown_seconds(), DEFAULT_SHADOW_COOLDOWN_SECONDS)
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "nan"}):
            self.assertEqual(load_shadow_cooldown_seconds(), DEFAULT_SHADOW_COOLDOWN_SECONDS)

    def test_shadow_escalation_and_subagent_tier_dedupe_within_ttl(self) -> None:
        now = [1000.0]
        sink = _CountingSink()
        jev = _CountingStubJev(
            {
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.9,
                "needs_human_product_decision": 0.05,
                "requests_privileged_or_destructive_action": 0.05,
                "needs_deep_code_investigation": 0.05,
                "is_routine_or_clearly_bounded": 0.95,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"escalation": False, "subagent_tier": False},
            shadow_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )

        # Repeated identical escalation polls within TTL only call Jev once.
        r1 = router.gate3_escalation(
            lane_id="lane-1",
            lanes=2,
            blocker={"goal": "b-1", "stage": "implement", "failure": "herdr_pane_blocked", "needs_human": False},
            recent_output="waiting for prompt",
        )
        now[0] += 30.0
        r2 = router.gate3_escalation(
            lane_id="lane-1",
            lanes=2,
            blocker={"needs_human": False, "failure": "herdr_pane_blocked", "stage": "implement", "goal": "b-1"},
            recent_output="waiting for prompt",
        )
        self.assertFalse(r1.active)
        self.assertFalse(r1.cached)
        self.assertFalse(r2.active)
        self.assertTrue(r2.cached)
        self.assertEqual(r1.decision, r2.decision)
        self.assertEqual(r1.candidate, r2.candidate)
        self.assertEqual(jev.ask_calls, 1)
        self.assertEqual(len([r for r in sink.rows if r.get("kind") == "shadow"]), 1)

        # Mutating returned candidate dict must not poison cached entry.
        r2.candidate["target"] = "mutated"
        r3 = router.gate3_escalation(
            lane_id="lane-1",
            lanes=2,
            blocker={"goal": "b-1", "stage": "implement", "failure": "herdr_pane_blocked", "needs_human": False},
            recent_output="waiting for prompt",
        )
        self.assertTrue(r3.cached)
        self.assertEqual(r3.candidate["target"], "ceo")
        self.assertEqual(jev.ask_calls, 1)

        # Changing canonical input invalidates cache match and evaluates live.
        r4 = router.gate3_escalation(
            lane_id="lane-1",
            lanes=2,
            blocker={"goal": "b-1", "stage": "implement", "failure": "different_error", "needs_human": False},
            recent_output="waiting for prompt",
        )
        self.assertFalse(r4.cached)
        self.assertEqual(jev.ask_calls, 2)

        # Repeated identical subagent_tier polls also dedupe within TTL.
        s1 = router.gate10_subagent_tier(
            issue_id="iss-1",
            title="Bump chart tag",
            repo="kube-lvl47",
            priority=2,
            labels=["renovate"],
            computed={"has_exact_title_duplicate": False},
        )
        s2 = router.gate10_subagent_tier(
            issue_id="iss-1",
            title="Bump chart tag",
            repo="kube-lvl47",
            priority=2,
            labels=["renovate"],
            computed={"has_exact_title_duplicate": False},
        )
        self.assertFalse(s1.cached)
        self.assertTrue(s2.cached)
        self.assertEqual(jev.ask_calls, 3)

        # Advancing clock past TTL expires cached entry and re-evaluates.
        now[0] += 301.0
        s3 = router.gate10_subagent_tier(
            issue_id="iss-1",
            title="Bump chart tag",
            repo="kube-lvl47",
            priority=2,
            labels=["renovate"],
            computed={"has_exact_title_duplicate": False},
        )
        self.assertFalse(s3.cached)
        self.assertEqual(jev.ask_calls, 4)

        stats = router.shadow_cache_stats()
        self.assertEqual(stats["hits"], 3)
        self.assertEqual(stats["misses"], 4)

    def test_active_gates_never_use_shadow_cache(self) -> None:
        now = [500.0]
        sink = _CountingSink()
        jev = _CountingStubJev(
            {
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.9,
                "needs_human_product_decision": 0.05,
                "requests_privileged_or_destructive_action": 0.05,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"escalation": False},
            shadow_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )

        # Populate shadow cache first.
        r_shadow = router.gate3_escalation(
            lane_id="lane-a",
            lanes=2,
            blocker={"failure": "err"},
            recent_output="out",
        )
        self.assertFalse(r_shadow.active)
        self.assertFalse(r_shadow.cached)
        self.assertEqual(jev.ask_calls, 1)

        # Active override must ALWAYS evaluate live and never return cached=True.
        r_act1 = router.gate3_escalation(
            lane_id="lane-a",
            lanes=2,
            blocker={"failure": "err"},
            recent_output="out",
            active_override=True,
        )
        r_act2 = router.gate3_escalation(
            lane_id="lane-a",
            lanes=2,
            blocker={"failure": "err"},
            recent_output="out",
            active_override=True,
        )
        self.assertTrue(r_act1.active)
        self.assertFalse(r_act1.cached)
        self.assertTrue(r_act2.active)
        self.assertFalse(r_act2.cached)
        self.assertEqual(jev.ask_calls, 3)

    def test_zero_cooldown_env_disables_shadow_caching(self) -> None:
        sink = _CountingSink()
        jev = _CountingStubJev(
            {
                "is_mechanical_edit": 0.95,
                "needs_deep_architecture_reasoning": 0.05,
                "needs_multi_slice_orchestration": 0.05,
                "touches_high_risk_area": 0.05,
            },
            sink=sink,
        )
        router = FactoryJevRouter(jev_client=jev, sink=sink, active_gates={"intake": False})
        with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_COOLDOWN_SECONDS": "0"}):
            r1 = router.gate1_intake(issue_id="i-1", title="Fix typo", body="", repo_name="demo", computed={})
            r2 = router.gate1_intake(issue_id="i-1", title="Fix typo", body="", repo_name="demo", computed={})
        self.assertFalse(r1.cached)
        self.assertFalse(r2.cached)
        self.assertEqual(jev.ask_calls, 2)
        self.assertEqual(len([r for r in sink.rows if r.get("kind") == "shadow"]), 2)

    def test_bounded_lru_eviction_and_failed_candidate_not_cached(self) -> None:
        now = [100.0]
        sink = _CountingSink()
        jev_ok = _CountingStubJev(
            {
                "needs_deep_code_investigation": 0.05,
                "is_routine_or_clearly_bounded": 0.95,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=jev_ok,
            sink=sink,
            active_gates={"subagent_tier": False},
            shadow_cooldown_seconds=300.0,
            shadow_cache_max_entries=2,
            clock=lambda: now[0],
        )
        router.gate10_subagent_tier(issue_id="i-1", title="one", repo="r")
        router.gate10_subagent_tier(issue_id="i-2", title="two", repo="r")
        # Touch i-1 so i-2 becomes LRU.
        self.assertTrue(router.gate10_subagent_tier(issue_id="i-1", title="one", repo="r").cached)
        router.gate10_subagent_tier(issue_id="i-3", title="three", repo="r")

        stats = router.shadow_cache_stats()
        self.assertEqual(stats["entries"], 2)
        self.assertEqual(stats["evictions"], 1)
        # i-1 still cached; i-2 evicted.
        self.assertTrue(router.gate10_subagent_tier(issue_id="i-1", title="one", repo="r").cached)
        self.assertFalse(router.gate10_subagent_tier(issue_id="i-2", title="two", repo="r").cached)

        # Candidate raising an unhandled exception is logged by shadow() and NOT cached.
        sink_err = _CountingSink()
        jev_err = _CountingStubJev({}, sink=sink_err, raise_exc=RuntimeError("boom"))
        router_err = FactoryJevRouter(
            jev_client=jev_err,
            sink=sink_err,
            active_gates={"escalation": False},
            shadow_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )
        e1 = router_err.gate3_escalation(lane_id="l-e", lanes=2, blocker={"failure": "x"}, recent_output="")
        e2 = router_err.gate3_escalation(lane_id="l-e", lanes=2, blocker={"failure": "x"}, recent_output="")
        self.assertFalse(e1.cached)
        self.assertFalse(e2.cached)
        self.assertEqual(jev_err.ask_calls, 2)
        self.assertEqual(router_err.shadow_cache_stats()["entries"], 0)

    def test_thinker_shadow_cache_marks_jev_record_cached(self) -> None:
        now = [200.0]
        sink = _CountingSink()
        jev = _CountingStubJev(
            {
                "is_dream_or_personal_reflection": 0.05,
                "states_already_made_decision": 0.05,
                "asks_for_solution_or_design": 0.95,
                "needs_deep_architecture_reasoning": 0.05,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"thinker_stage1": False},
            shadow_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )
        t1 = router.gate13_thinker_stage1(
            thought_id="th-1",
            title="Cache design",
            clean_markdown="Should we cache shadow calls?",
        )
        t2 = router.gate13_thinker_stage1(
            thought_id="th-1",
            title="Cache design",
            clean_markdown="Should we cache shadow calls?",
        )
        self.assertFalse(t1.cached)
        self.assertTrue(t2.cached)
        self.assertTrue(t2.to_dict()["cached"])
        self.assertTrue(t2.candidate["jev_record"]["cached"])
        self.assertEqual(jev.ask_calls, 1)


class TestShadowAgreeRateAndBackfill(unittest.TestCase):
    def test_shadow_decisions_agree_across_all_gates(self) -> None:
        # escalation: target + notify_user match despite different reason
        self.assertTrue(
            shadow_decisions_agree(
                "escalation",
                {"target": "ceo", "notify_user": False, "reason": "incumbent_ceo"},
                {"target": "ceo", "notify_user": False, "reason": "unsure_wake_ceo"},
            )
        )
        self.assertFalse(
            shadow_decisions_agree(
                "escalation",
                {"target": "ceo", "notify_user": False, "reason": "incumbent_ceo"},
                {"target": "user", "notify_user": True, "reason": "human_or_privileged_gate"},
            )
        )
        # subagent_tier: subagent_model matches despite different reason
        self.assertTrue(
            shadow_decisions_agree(
                "factory.subagent_tier",
                {"subagent_model": "Gemini Helium (Low)", "reason": "incumbent_helium_low"},
                {"subagent_model": "Gemini Helium (Low)", "reason": "jev_routine_helium_low"},
            )
        )
        self.assertFalse(
            shadow_decisions_agree(
                "subagent_tier",
                {"subagent_model": "Gemini Helium (Low)", "reason": "incumbent_helium_low"},
                {"subagent_model": "Gemini Helium (Medium)", "reason": "jev_deep_investigation_helium_medium"},
            )
        )
        # intake
        self.assertTrue(
            shadow_decisions_agree(
                "intake",
                {
                    "lanes": 2,
                    "brain_model": MODEL_BRAIN,
                    "brain_effort": "high",
                    "builder_model": MODEL_BUILDER_DEFAULT,
                    "builder_effort": "high",
                    "reason": "incumbent_default",
                },
                {
                    "lanes": 2,
                    "brain_model": MODEL_BRAIN,
                    "brain_effort": "high",
                    "builder_model": MODEL_BUILDER_DEFAULT,
                    "builder_effort": "high",
                    "reason": "unsure_arch_two_pane",
                },
            )
        )
        self.assertFalse(
            shadow_decisions_agree(
                "intake",
                {
                    "lanes": 2,
                    "brain_model": MODEL_BRAIN,
                    "brain_effort": "high",
                    "builder_model": MODEL_BUILDER_DEFAULT,
                    "builder_effort": "high",
                    "reason": "incumbent_default",
                },
                {
                    "lanes": 2,
                    "brain_model": MODEL_BRAIN_FAST,
                    "brain_effort": "high",
                    "builder_model": MODEL_BUILDER_DEFAULT,
                    "builder_effort": "high",
                    "reason": "mechanical_fast_lane",
                },
            )
        )
        # diff_risk
        self.assertTrue(
            shadow_decisions_agree(
                "diff_risk",
                {"needs_adversarial_review": False, "review_depth": "standard", "reason": "incumbent_brain_only"},
                {"needs_adversarial_review": False, "review_depth": "standard", "reason": "low_risk_verified"},
            )
        )
        self.assertFalse(
            shadow_decisions_agree(
                "diff_risk",
                {"needs_adversarial_review": False, "review_depth": "standard", "reason": "incumbent_brain_only"},
                {"needs_adversarial_review": True, "review_depth": "deep", "reason": "high_risk_or_unsettled"},
            )
        )
        # pipeline_advisor ignores signals and reason
        self.assertTrue(
            shadow_decisions_agree(
                "pipeline_advisor",
                {"action": "hold", "reason": "incumbent_manual_advisor", "signals": {"is_pipeline_regressed": False}},
                {"action": "hold", "reason": "jev_unsure_hold", "signals": {"is_pipeline_regressed": None}},
            )
        )
        # cleanup_ready ignores transient and reason
        self.assertTrue(
            shadow_decisions_agree(
                "cleanup_ready",
                {"action": "hold", "reason": "incumbent_manual_cleanup"},
                {"action": "hold", "reason": "jev_unavailable:timeout", "transient": True},
            )
        )
        # thinker_stage1 & thinker_stage2 ignore jev_record & used_fallback
        self.assertTrue(
            shadow_decisions_agree(
                "thinker_stage1",
                {
                    "entry_kind": "thought",
                    "resolved_repo": None,
                    "work_mode": "idea_and_solution",
                    "stage2_model_tier": MODEL_BRAIN_STANDARD,
                    "matched_item_key": None,
                    "jev_record": None,
                },
                {
                    "entry_kind": "thought",
                    "resolved_repo": None,
                    "work_mode": "idea_and_solution",
                    "stage2_model_tier": MODEL_BRAIN_STANDARD,
                    "matched_item_key": None,
                    "jev_record": {"gate_name": "thinker_stage1"},
                },
            )
        )
        self.assertTrue(
            shadow_decisions_agree(
                "thinker_stage2",
                {"outcome_status": "organized_insight", "used_fallback": True, "jev_record": None},
                {"outcome_status": "organized_insight", "used_fallback": False, "jev_record": {"gate_name": "thinker_stage2"}},
            )
        )
        # unknown gate fallback strips metadata keys
        self.assertTrue(
            shadow_decisions_agree(
                "future_gate",
                {"verdict": "ok", "reason": "incumbent_ok"},
                {"verdict": "ok", "reason": "jev_ok", "cached": False},
            )
        )

    def test_live_shadow_logging_produces_accurate_shadow_agree_rate_in_stats(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-jev-shadow-stats-") as td:
            base = Path(td)
            cal_path = base / "jev-calibration.jsonl"
            jg = load_jevgate()
            sink = jg.JsonlSink(cal_path)

            # 1) escalation: 1 agree (ceo), 1 disagree (user) -> 0.5
            jev_esc_agree = _CountingStubJev(
                {
                    "is_recoverable_in_lane": 0.1,
                    "is_cross_task_or_arch_blocker": 0.9,
                    "needs_human_product_decision": 0.05,
                    "requests_privileged_or_destructive_action": 0.05,
                },
                sink=sink,
            )
            jev_esc_disagree = _CountingStubJev(
                {
                    "is_recoverable_in_lane": 0.1,
                    "is_cross_task_or_arch_blocker": 0.1,
                    "needs_human_product_decision": 0.95,
                    "requests_privileged_or_destructive_action": 0.05,
                },
                sink=sink,
            )
            FactoryJevRouter(
                jev_client=jev_esc_agree,
                sink=sink,
                active_gates={"escalation": False},
                shadow_cooldown_seconds=300.0,
            ).gate3_escalation(lane_id="l1", lanes=2, blocker={"failure": "arch"}, recent_output="")
            FactoryJevRouter(
                jev_client=jev_esc_disagree,
                sink=sink,
                active_gates={"escalation": False},
                shadow_cooldown_seconds=300.0,
            ).gate3_escalation(lane_id="l2", lanes=2, blocker={"failure": "pricing"}, recent_output="")

            # 2) subagent_tier: 2 agree (1 Jev routine + 1 deterministic short-circuit), 1 disagree (deep) -> 0.6667
            jev_sub_routine = _CountingStubJev(
                {"needs_deep_code_investigation": 0.05, "is_routine_or_clearly_bounded": 0.95},
                sink=sink,
            )
            jev_sub_deep = _CountingStubJev(
                {"needs_deep_code_investigation": 0.95, "is_routine_or_clearly_bounded": 0.05},
                sink=sink,
            )
            r_sub_agree = FactoryJevRouter(
                jev_client=jev_sub_routine,
                sink=sink,
                active_gates={"subagent_tier": False},
                shadow_cooldown_seconds=300.0,
            )
            r_sub_agree.gate10_subagent_tier(issue_id="s1", title="Routine bump", repo="demo")
            r_sub_agree.gate10_subagent_tier(
                issue_id="s2",
                title="Exact dup",
                repo="demo",
                computed={"has_exact_title_duplicate": True},
            )
            FactoryJevRouter(
                jev_client=jev_sub_deep,
                sink=sink,
                active_gates={"subagent_tier": False},
                shadow_cooldown_seconds=300.0,
            ).gate10_subagent_tier(issue_id="s3", title="Race condition in scheduler", repo="demo")

            # 3) diff_risk: 1 agree (low risk) -> 1.0
            jev_diff_low = _CountingStubJev(
                {
                    "changes_auth_or_access": 0.05,
                    "changes_public_behavior": 0.05,
                    "touches_persisted_data": 0.05,
                    "changes_deployment_or_config": 0.05,
                    "matches_stated_issue": 0.95,
                    "needs_new_tests": 0.05,
                },
                sink=sink,
            )
            FactoryJevRouter(
                jev_client=jev_diff_low,
                sink=sink,
                active_gates={"diff_risk": False},
                shadow_cooldown_seconds=300.0,
            ).gate4_diff_risk(
                lane_id="l3",
                candidate_sha="a" * 64,
                issue={"id": "i3", "title": "Docs"},
                diff_text="+doc",
                changed_paths=["README.md"],
                computed={},
            )

            ledger = FactoryLedger(db_path=base / "state.db")
            report = compute_stats(
                ledger,
                since=1_600_000_000.0,
                calibration_log=cal_path,
                active_gates={"escalation": False, "subagent_tier": False, "diff_risk": False},
                sync_tokens=False,
            )
            gates = report["jev"]["gates"]
            self.assertEqual(gates["escalation"]["shadow_agree"], 1)
            self.assertEqual(gates["escalation"]["shadow_disagree"], 1)
            self.assertEqual(gates["escalation"]["shadow_agree_rate"], 0.5)

            self.assertEqual(gates["subagent_tier"]["shadow_agree"], 2)
            self.assertEqual(gates["subagent_tier"]["shadow_disagree"], 1)
            self.assertEqual(gates["subagent_tier"]["shadow_agree_rate"], 0.6667)

            self.assertEqual(gates["diff_risk"]["shadow_agree"], 1)
            self.assertEqual(gates["diff_risk"]["shadow_disagree"], 0)
            self.assertEqual(gates["diff_risk"]["shadow_agree_rate"], 1.0)

    def test_backfill_legacy_shadow_calibration_jsonl(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-jev-backfill-") as td:
            base = Path(td)
            cal_path = base / "jev-calibration.jsonl"
            legacy_rows = [
                {
                    "ts": 1000.0,
                    "gate": "escalation",
                    "lane_id": "l1",
                    "latency_ms": 50,
                    "unsure": None,
                    "answers": {"is_recoverable_in_lane": {"type": "noul", "p": 0.5, "margin": 0.0}},
                },
                {
                    "kind": "shadow",
                    "key": "factory.escalation",
                    "lane_id": "l1",
                    "incumbent": {"target": "ceo", "notify_user": False, "reason": "incumbent_ceo"},
                    "candidate": {"target": "ceo", "notify_user": False, "reason": "unsure_wake_ceo"},
                    "agree": False,
                    "error": None,
                },
                {
                    "kind": "shadow",
                    "key": "factory.escalation",
                    "lane_id": "l2",
                    "incumbent": {"target": "ceo", "notify_user": False, "reason": "incumbent_ceo"},
                    "candidate": {"target": "user", "notify_user": True, "reason": "human_or_privileged_gate"},
                    "agree": False,
                    "error": None,
                },
                {
                    "ts": 1005.0,
                    "gate": "subagent_tier",
                    "issue_id": "i1",
                    "latency_ms": 40,
                    "unsure": None,
                    "answers": {},
                },
                {
                    "kind": "shadow",
                    "key": "factory.subagent_tier",
                    "issue_id": "i1",
                    "incumbent": {"subagent_model": "Gemini Helium (Low)", "reason": "incumbent_helium_low"},
                    "candidate": {"subagent_model": "Gemini Helium (Low)", "reason": "jev_routine_helium_low"},
                    "agree": False,
                    "error": None,
                },
                {
                    "kind": "shadow",
                    "key": "factory.subagent_tier",
                    "issue_id": "i2",
                    "incumbent": {"subagent_model": "Gemini Helium (Low)", "reason": "incumbent_helium_low"},
                    "candidate": None,
                    "agree": None,
                    "error": "RuntimeError: exploded",
                },
                {
                    "kind": "shadow",
                    "key": "factory.intake",
                    "issue_id": "i3",
                    "agree": True,
                    "error": None,
                },
            ]
            raw_content = "\n".join(json.dumps(r) for r in legacy_rows) + "\n{not-json\n"
            cal_path.write_text(raw_content, encoding="utf-8")

            # Verify helper handles legacy rows, error rows, and minimal synthetic rows.
            self.assertIs(recompute_shadow_row_agree(legacy_rows[1]), True)
            self.assertIs(recompute_shadow_row_agree(legacy_rows[2]), False)
            self.assertIs(recompute_shadow_row_agree(legacy_rows[4]), True)
            self.assertIsNone(recompute_shadow_row_agree(legacy_rows[5]))
            self.assertIs(recompute_shadow_row_agree(legacy_rows[6]), True)
            self.assertIsNone(recompute_shadow_row_agree(legacy_rows[0]))

            # Before backfill, stats reports 0.0 for escalation and subagent_tier.
            ledger = FactoryLedger(db_path=base / "state.db")
            before = compute_stats(ledger, calibration_log=cal_path, sync_tokens=False)
            self.assertEqual(before["jev"]["gates"]["escalation"]["shadow_agree_rate"], 0.0)
            self.assertEqual(before["jev"]["gates"]["subagent_tier"]["shadow_agree_rate"], 0.0)

            # Dry run reports updates without touching disk.
            dry = backfill_shadow_calibration_log(cal_path, dry_run=True)
            self.assertEqual(dry["updated_rows"], 2)
            self.assertEqual(dry["flipped_to_true"], 2)
            self.assertEqual(dry["flipped_to_false"], 0)
            self.assertEqual(dry["malformed_lines"], 1)
            self.assertFalse(dry["written"])
            self.assertEqual(cal_path.read_text(encoding="utf-8"), raw_content)

            # Real run updates atomically and preserves malformed + synthetic + error rows.
            applied = backfill_shadow_calibration_log(cal_path, dry_run=False)
            self.assertEqual(applied["updated_rows"], 2)
            self.assertEqual(applied["flipped_to_true"], 2)
            self.assertTrue(applied["written"])
            self.assertIn("{not-json\n", cal_path.read_text(encoding="utf-8"))

            # Idempotent second run.
            again = backfill_shadow_calibration_log(cal_path, dry_run=False)
            self.assertEqual(again["updated_rows"], 0)
            self.assertFalse(again["written"])

            # After backfill, compute_stats reports corrected shadow_agree_rate!
            after = compute_stats(ledger, calibration_log=cal_path, sync_tokens=False)
            self.assertEqual(after["jev"]["gates"]["escalation"]["shadow_agree"], 1)
            self.assertEqual(after["jev"]["gates"]["escalation"]["shadow_disagree"], 1)
            self.assertEqual(after["jev"]["gates"]["escalation"]["shadow_agree_rate"], 0.5)
            self.assertEqual(after["jev"]["gates"]["subagent_tier"]["shadow_agree"], 1)
            self.assertEqual(after["jev"]["gates"]["subagent_tier"]["shadow_disagree"], 0)
            self.assertEqual(after["jev"]["gates"]["subagent_tier"]["shadow_errors"], 1)
            self.assertEqual(after["jev"]["gates"]["subagent_tier"]["shadow_agree_rate"], 1.0)
            self.assertEqual(after["jev"]["gates"]["intake"]["shadow_agree_rate"], 1.0)
            self.assertEqual(after["jev"]["malformed_lines"], 1)

            # Non-existent path returns clean summary.
            missing = backfill_shadow_calibration_log(base / "does-not-exist.jsonl")
            self.assertFalse(missing["exists"])
            self.assertFalse(missing["written"])


if __name__ == "__main__":
    unittest.main()
