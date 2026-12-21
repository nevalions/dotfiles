"""Tests for pinned Jev model config, candidate shadowing, fixtures, and offline/mock eval."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Mapping
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CONFIG_DIR = WORKTREE_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CONFIG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CONFIG_DIR))

from lib.jev_eval import (  # noqa: E402
    BUNDLED_FIXTURES_PATH,
    GATE_DISPATCH,
    estimate_eval_cost,
    load_jev_fixtures,
    render_jev_eval_report,
    run_jev_eval,
    run_jev_smoke,
    validate_fixtures,
)
from lib.jev_questions import (  # noqa: E402
    DEFAULT_ACTIVE_GATES,
    FactoryJevRouter,
    load_gate_modes,
    load_jev_config,
    load_jevgate,
    resolve_jev_config_path,
    save_gate_modes,
    save_jev_config,
    validate_pinned_jev_model,
)


class _ListSink:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def write(self, row: Mapping[str, Any]) -> None:
        with self._lock:
            self.rows.append(dict(row))


class _StubJev:
    def __init__(
        self,
        model: str,
        *,
        noul_probs: Mapping[str, float] | None = None,
        default_noul: float = 0.1,
        choice_pick: Mapping[str, str] | None = None,
        choice_confidence: float = 0.9,
        unsure_reason: str | None = None,
        raise_exc: Exception | None = None,
        sink: Any | None = None,
        input_tokens: int = 100,
        cost_usd: float = 0.0000042,
        latency_ms: int = 12,
        delay_s: float = 0.0,
        on_ask: Any | None = None,
    ) -> None:
        self.jg = load_jevgate()
        self.model = model
        self.noul_probs = dict(noul_probs or {})
        self.default_noul = float(default_noul)
        self.choice_pick = dict(choice_pick or {})
        self.choice_confidence = float(choice_confidence)
        self.unsure_reason = unsure_reason
        self.raise_exc = raise_exc
        self.sink = sink
        self.input_tokens = input_tokens
        self.cost_usd = cost_usd
        self.latency_ms = latency_ms
        self.delay_s = delay_s
        self.on_ask = on_ask
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def ask(
        self,
        state: str,
        questions: Mapping[str, Any],
        *,
        schema_version: int,
        context: Mapping[str, Any] | None = None,
    ) -> Any:
        if self.on_ask is not None:
            self.on_ask(self.model, threading.get_ident(), dict(context or {}))
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        with self._lock:
            self.calls.append(
                {
                    "thread": threading.get_ident(),
                    "questions": tuple(questions.keys()),
                    "context": dict(context or {}),
                }
            )
        if self.raise_exc is not None:
            raise self.raise_exc
        answers: dict[str, Any] = {}
        raw_answers: dict[str, Any] = {}
        if self.unsure_reason:
            for name in questions:
                answers[name] = self.jg.Unsure(self.unsure_reason)
        else:
            for name, q in questions.items():
                if isinstance(q, self.jg.ChoiceQ):
                    keys = list(q.criteria.keys())
                    pick = self.choice_pick.get(name, keys[0])
                    if pick not in q.criteria:
                        pick = keys[0]
                    probs = {k: (self.choice_confidence if k == pick else round((1.0 - self.choice_confidence) / max(1, len(keys) - 1), 6)) for k in keys}
                    answers[name] = self.jg.Choice(pick, probs, self.choice_confidence)
                    raw_answers[name] = {"choice": pick, "probabilities": probs, "confidence": self.choice_confidence}
                else:
                    p = float(self.noul_probs.get(name, self.default_noul))
                    answers[name] = self.jg.Noul(p)
                    raw_answers[name] = {"noul": p}
        meta = {
            "schema_version": schema_version,
            "state_sha256": self.jg.state_key(state, schema_version, tuple(questions)),
            "model": self.model,
            "model_version": self.model,
            "input_tokens": self.input_tokens,
            "cost_usd": self.cost_usd,
            "latency_ms": self.latency_ms,
            "unsure": self.unsure_reason,
        }
        verdict = self.jg.Verdict(answers, meta)
        if self.sink is not None:
            row = dict(context or {})
            row.update(meta)
            row["ts"] = time.time()
            row["answers"] = {
                n: (
                    {"type": "noul", "p": a.p, "margin": a.margin}
                    if isinstance(a, self.jg.Noul)
                    else (
                        {"type": "choice", "option": a.option, "p": a.p, "margin": a.margin}
                        if isinstance(a, self.jg.Choice)
                        else {"type": "unsure", "reason": a.reason, "margin": 0.0}
                    )
                )
                for n, a in answers.items()
            }
            row["raw_answers"] = raw_answers
            self.sink.write(row)
        return verdict


class TestJevPinnedConfig(unittest.TestCase):
    def test_validate_pinned_jev_model(self) -> None:
        self.assertEqual(validate_pinned_jev_model("jev-1.13.0"), "jev-1.13.0")
        self.assertEqual(validate_pinned_jev_model("  jev-1.16.0  "), "jev-1.16.0")
        self.assertEqual(validate_pinned_jev_model("", allow_empty=True), "")
        self.assertEqual(validate_pinned_jev_model("   ", allow_empty=True), "")

        for bad in ("jev-latest", "JEV-LATEST", "foo-latest", "jev 1.13.0", "jev-1.13.0\nnext", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_pinned_jev_model(bad)

        with self.assertRaises(ValueError):
            validate_pinned_jev_model("jev-latest", allow_empty=True)

    def test_load_save_jev_config_roundtrip_and_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "jev.json"
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("FACTORY_JEV_CONFIG", "FACTORY_JEV_MODEL", "FACTORY_JEV_CANDIDATE_MODEL", "FACTORY_JEV_SHADOW_ON_ACTIVE")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(
                    load_jev_config(cfg_path),
                    {"model": "", "candidate_model": "", "shadow_candidate_on_active": False},
                )
                saved = save_jev_config(
                    {
                        "model": "jev-1.13.0",
                        "candidate_model": "jev-1.16.0",
                        "shadow_candidate_on_active": True,
                    },
                    cfg_path,
                )
                self.assertEqual(saved, cfg_path)
                self.assertEqual(list(Path(td).glob("*.tmp")), [])
                self.assertEqual(
                    load_jev_config(cfg_path),
                    {
                        "model": "jev-1.13.0",
                        "candidate_model": "jev-1.16.0",
                        "shadow_candidate_on_active": True,
                    },
                )

                with self.assertRaises(ValueError):
                    save_jev_config({"model": "jev-latest"}, cfg_path)
                with self.assertRaises(ValueError):
                    save_jev_config({"candidate_model": "JEV-LATEST"}, cfg_path)

            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "FACTORY_JEV_CONFIG": str(cfg_path),
                    "FACTORY_JEV_MODEL": "jev-1.14.0",
                    "FACTORY_JEV_CANDIDATE_MODEL": "jev-1.17.0",
                    "FACTORY_JEV_SHADOW_ON_ACTIVE": "off",
                },
                clear=True,
            ):
                self.assertEqual(resolve_jev_config_path(), cfg_path)
                self.assertEqual(
                    load_jev_config(),
                    {
                        "model": "jev-1.14.0",
                        "candidate_model": "jev-1.17.0",
                        "shadow_candidate_on_active": False,
                    },
                )

            with mock.patch.dict(
                os.environ,
                {
                    **clean_env,
                    "FACTORY_JEV_CANDIDATE_MODEL": "",
                    "FACTORY_JEV_SHADOW_ON_ACTIVE": "yes",
                },
                clear=True,
            ):
                loaded = load_jev_config(cfg_path)
                self.assertEqual(loaded["candidate_model"], "")
                self.assertTrue(loaded["shadow_candidate_on_active"])

            with mock.patch.dict(
                os.environ,
                {**clean_env, "FACTORY_JEV_MODEL": "foo-latest"},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    load_jev_config(cfg_path)

            cfg_path.write_text(json.dumps({"model": "jev-latest"}), encoding="utf-8")
            with mock.patch.dict(os.environ, clean_env, clear=True):
                with self.assertRaises(ValueError):
                    load_jev_config(cfg_path)

    def test_router_model_precedence_and_gates_json_remains_gates_only(self) -> None:
        jg = load_jevgate()
        with tempfile.TemporaryDirectory() as td:
            jev_cfg_path = Path(td) / "jev.json"
            gates_path = Path(td) / "gates.json"
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("FACTORY_JEV_CONFIG", "FACTORY_JEV_MODEL", "FACTORY_JEV_CANDIDATE_MODEL", "FACTORY_JEV_SHADOW_ON_ACTIVE")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                r_default = FactoryJevRouter(sink=_ListSink(), jev_config_path=jev_cfg_path, env_path=Path(td) / "missing.env")
                self.assertEqual(r_default.model, jg.DEFAULT_MODEL)
                self.assertIsNone(r_default.candidate_jev)
                self.assertEqual(r_default.candidate_model, "")

                save_jev_config(
                    {"model": "jev-1.14.0", "candidate_model": "jev-1.16.0", "shadow_candidate_on_active": False},
                    jev_cfg_path,
                )
                r_cfg = FactoryJevRouter(sink=_ListSink(), jev_config_path=jev_cfg_path, env_path=Path(td) / "missing.env")
                self.assertEqual(r_cfg.model, "jev-1.14.0")
                self.assertEqual(r_cfg.candidate_model, "jev-1.16.0")
                self.assertIsNotNone(r_cfg.candidate_jev)
                self.assertIsNot(r_cfg.candidate_jev._breaker, r_cfg.jev._breaker)

                r_arg = FactoryJevRouter(
                    sink=_ListSink(),
                    jev_config_path=jev_cfg_path,
                    model="jev-1.15.0",
                    candidate_model="",
                    env_path=Path(td) / "missing.env",
                )
                self.assertEqual(r_arg.model, "jev-1.15.0")
                self.assertIsNone(r_arg.candidate_jev)
                self.assertEqual(r_arg.candidate_model, "")

                save_gate_modes({**DEFAULT_ACTIVE_GATES, "intake": True}, config_path=gates_path)
                raw_gates = json.loads(gates_path.read_text(encoding="utf-8"))
                self.assertEqual(set(raw_gates.keys()), set(DEFAULT_ACTIVE_GATES.keys()))
                self.assertNotIn("model", raw_gates)
                self.assertNotIn("candidate_model", raw_gates)
                self.assertTrue(load_gate_modes(config_path=gates_path)["intake"])


class TestCandidateShadowAndThreadSafety(unittest.TestCase):
    def test_shadow_mode_uses_candidate_jev_model_cache_and_thinker_record(self) -> None:
        sink = _ListSink()
        prod = _StubJev("jev-1.13.0", default_noul=0.1, sink=sink)
        cand = _StubJev(
            "jev-1.16.0",
            noul_probs={
                "is_mechanical_edit": 0.95,
                "needs_deep_architecture_reasoning": 0.05,
                "needs_multi_slice_orchestration": 0.05,
                "touches_high_risk_area": 0.05,
                "is_dream_or_personal_reflection": 0.05,
                "states_already_made_decision": 0.05,
                "asks_for_solution_or_design": 0.95,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=prod,
            candidate_jev_client=cand,
            sink=sink,
            active_gates={"intake": False, "thinker_stage1": False},
            shadow_cooldown_seconds=300.0,
        )
        r1 = router.gate1_intake(issue_id="i-1", title="Bump tag", body="", repo_name="demo", computed={})
        self.assertFalse(r1.active)
        self.assertFalse(r1.cached)
        self.assertEqual(len(prod.calls), 0)
        self.assertEqual(len(cand.calls), 1)
        shadow_rows = [r for r in sink.rows if r.get("kind") == "shadow"]
        self.assertEqual(len(shadow_rows), 1)
        self.assertEqual(shadow_rows[0]["key"], "factory.intake")
        self.assertEqual(shadow_rows[0]["model"], "jev-1.16.0")

        r2 = router.gate1_intake(issue_id="i-1", title="Bump tag", body="", repo_name="demo", computed={})
        self.assertTrue(r2.cached)
        self.assertEqual(len(cand.calls), 1)
        self.assertIn(("intake", shadow_rows[0]["input_fingerprint"], "jev-1.16.0"), router._shadow_cache)

        t1 = router.gate13_thinker_stage1(thought_id="th-1", title="Idea", clean_markdown="Design a cache")
        self.assertEqual(t1.candidate["jev_record"]["model"], "jev-1.16.0")

        cand2 = _StubJev(
            "jev-1.17.0",
            noul_probs={"is_mechanical_edit": 0.95},
            sink=sink,
        )
        router.candidate_jev = cand2
        router.candidate_model = "jev-1.17.0"
        r3 = router.gate1_intake(issue_id="i-1", title="Bump tag", body="", repo_name="demo", computed={})
        self.assertFalse(r3.cached)
        self.assertEqual(len(cand2.calls), 1)

    def test_active_gate_model_shadow_and_error_isolation(self) -> None:
        sink = _ListSink()
        prod = _StubJev(
            "jev-1.13.0",
            noul_probs={
                "is_mechanical_edit": 0.95,
                "needs_deep_architecture_reasoning": 0.05,
                "needs_multi_slice_orchestration": 0.05,
                "touches_high_risk_area": 0.05,
            },
            sink=sink,
        )
        cand = _StubJev(
            "jev-1.16.0",
            noul_probs={
                "is_mechanical_edit": 0.1,
                "needs_deep_architecture_reasoning": 0.9,
                "needs_multi_slice_orchestration": 0.9,
                "touches_high_risk_area": 0.9,
            },
            sink=sink,
        )
        router = FactoryJevRouter(
            jev_client=prod,
            candidate_jev_client=cand,
            sink=sink,
            active_gates={"intake": True},
            shadow_candidate_on_active=True,
            shadow_cooldown_seconds=300.0,
        )
        res = router.gate1_intake(issue_id="i-act", title="Bump tag", body="", repo_name="demo", computed={})
        self.assertTrue(res.active)
        self.assertEqual(res.decision["lanes"], 2)
        self.assertEqual(len(prod.calls), 1)
        self.assertEqual(len(cand.calls), 1)
        mrows = [r for r in sink.rows if r.get("key") == "factory.intake.model_shadow"]
        self.assertEqual(len(mrows), 1)
        self.assertEqual(mrows[0]["model"], "jev-1.16.0")
        self.assertEqual(mrows[0]["baseline_model"], "jev-1.13.0")
        self.assertFalse(mrows[0]["agree"])

        router.gate1_intake(issue_id="i-act", title="Bump tag", body="", repo_name="demo", computed={})
        self.assertEqual(len(prod.calls), 2)
        self.assertEqual(len(cand.calls), 1)

        router.gate1_intake(
            issue_id="i-ov",
            title="Override skips candidate",
            body="",
            repo_name="demo",
            computed={},
            active_override=True,
        )
        self.assertEqual(len(prod.calls), 3)
        self.assertEqual(len(cand.calls), 1)

        sink_err = _ListSink()
        prod_ok = _StubJev(
            "jev-1.13.0",
            noul_probs={
                "is_mechanical_edit": 0.95,
                "needs_deep_architecture_reasoning": 0.05,
                "needs_multi_slice_orchestration": 0.05,
                "touches_high_risk_area": 0.05,
            },
            sink=sink_err,
        )
        cand_boom = _StubJev("jev-1.16.0", raise_exc=RuntimeError("candidate exploded"), sink=sink_err)
        router_err = FactoryJevRouter(
            jev_client=prod_ok,
            candidate_jev_client=cand_boom,
            sink=sink_err,
            active_gates={"intake": True},
            shadow_candidate_on_active=True,
            shadow_cooldown_seconds=300.0,
        )
        res_ok = router_err.gate1_intake(issue_id="i-err", title="Safe", body="", repo_name="demo", computed={})
        self.assertEqual(res_ok.decision["lanes"], 2)
        err_rows = [r for r in sink_err.rows if r.get("key") == "factory.intake.model_shadow"]
        self.assertEqual(len(err_rows), 1)
        self.assertIn("RuntimeError: candidate exploded", str(err_rows[0]["error"]))

    def test_concurrent_threads_do_not_leak_jev_override(self) -> None:
        barrier = threading.Barrier(2)
        observed: dict[str, list[str]] = {"shadow": [], "active": []}
        obs_lock = threading.Lock()

        def _record(label: str) -> Any:
            def _cb(model: str, tid: int, ctx: dict[str, Any]) -> None:
                if ctx.get("issue_id") == "sync-shadow" and label == "prod":
                    with obs_lock:
                        observed["shadow"].append(f"WRONG:{model}")
                elif ctx.get("issue_id") == "sync-shadow":
                    with obs_lock:
                        observed["shadow"].append(model)
                elif ctx.get("issue_id") == "sync-active":
                    with obs_lock:
                        observed["active"].append(model)

            return _cb

        sink = _ListSink()
        prod = _StubJev("jev-prod", default_noul=0.2, delay_s=0.05, sink=sink, on_ask=_record("prod"))
        cand = _StubJev("jev-cand", default_noul=0.8, delay_s=0.05, sink=sink, on_ask=_record("cand"))
        router = FactoryJevRouter(
            jev_client=prod,
            candidate_jev_client=cand,
            sink=sink,
            active_gates={"intake": True},
            shadow_candidate_on_active=False,
            shadow_cooldown_seconds=0.0,
        )
        errors: list[BaseException] = []

        def _run_shadow() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(5):
                    router.gate1_intake(
                        issue_id="sync-shadow",
                        title="shadow",
                        body="",
                        repo_name="demo",
                        computed={},
                        active_override=False,
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        def _run_active() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(5):
                    router.gate1_intake(
                        issue_id="sync-active",
                        title="active",
                        body="",
                        repo_name="demo",
                        computed={},
                        active_override=True,
                    )
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        t1 = threading.Thread(target=_run_shadow)
        t2 = threading.Thread(target=_run_active)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(observed["shadow"], ["jev-cand"] * 5)
        self.assertEqual(observed["active"], ["jev-prod"] * 5)
        self.assertIsNone(getattr(router._thread_local, "jev_override", None))


class TestJevFixturesAndEval(unittest.TestCase):
    def test_bundled_fixtures_valid_cover_all_15_gates_and_call_jev(self) -> None:
        report = validate_fixtures(BUNDLED_FIXTURES_PATH)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(set(report["gates_covered"]), set(GATE_DISPATCH.keys()))
        self.assertEqual(len(report["gates_covered"]), 15)
        self.assertEqual(report["missing_gates"], [])

        fixtures = load_jev_fixtures(BUNDLED_FIXTURES_PATH)
        by_gate: dict[str, int] = {}
        for item in fixtures:
            by_gate[item["gate"]] = by_gate.get(item["gate"], 0) + 1
        for gate in GATE_DISPATCH:
            self.assertGreaterEqual(by_gate.get(gate, 0), 2, f"Gate {gate} needs >= 2 fixtures")

        est = estimate_eval_cost(fixtures, models_count=2)
        self.assertEqual(est["fixture_count"], len(fixtures))
        self.assertEqual(est["models_count"], 2)
        self.assertGreater(est["estimated_input_tokens"], 0)
        self.assertGreater(est["estimated_cost_usd"], 0.0)

        def _factory(model: str, sink: Any) -> _StubJev:
            return _StubJev(model, default_noul=0.2, sink=sink)

        res = run_jev_smoke(
            model="jev-1.13.0",
            fixtures_path=BUNDLED_FIXTURES_PATH,
            client_factory=_factory,
            check_models=False,
        )
        self.assertEqual(res["status"], "ok", res["errors"])
        for row in res["results"]["jev-1.13.0"]:
            self.assertTrue(row["called_jev"], f"Fixture {row['id']} short-circuited without calling Jev")

    def test_validate_fixtures_catches_schema_and_signature_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad_path = Path(td) / "bad.json"
            bad_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "fixtures": [
                            {
                                "id": "dup-1",
                                "gate": "intake",
                                "inputs": {"issue_id": "i-1", "unknown_kw": 1, "active_override": True},
                            },
                            {
                                "id": "dup-1",
                                "gate": "intake",
                                "inputs": {},
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res = validate_fixtures(bad_path)
            self.assertFalse(res["ok"])
            self.assertTrue(any("Duplicate fixture id" in err for err in res["errors"]))

            bad_sig = Path(td) / "bad_sig.json"
            bad_sig.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "fixtures": [
                            {
                                "id": "sig-1",
                                "gate": "intake",
                                "inputs": {"issue_id": "i-1", "bogus": 1, "active_override": True},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            res_sig = validate_fixtures(bad_sig, gates=["intake"])
            self.assertFalse(res_sig["ok"])
            joined = " | ".join(res_sig["errors"])
            self.assertIn("active_override", joined)
            self.assertIn("bogus", joined)
            self.assertIn("missing required kwargs", joined)

    def test_run_jev_eval_offline_mode_never_calls_network(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("network must not be called")):
            res = run_jev_eval(
                baseline_model="jev-1.13.0",
                candidate_model="jev-1.16.0",
                fixtures_path=BUNDLED_FIXTURES_PATH,
                live=False,
            )
        self.assertEqual(res["mode"], "offline")
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["estimate"]["models_count"], 2)
        rendered = render_jev_eval_report(res)
        self.assertIn("[offline]", rendered)
        self.assertIn("status=OK", rendered)
        self.assertIn("estimate:", rendered)

    def test_run_jev_eval_rejects_latest_aliases(self) -> None:
        with self.assertRaises(ValueError):
            run_jev_eval(baseline_model="jev-latest", fixtures_path=BUNDLED_FIXTURES_PATH)
        with self.assertRaises(ValueError):
            run_jev_eval(
                baseline_model="jev-1.13.0",
                candidate_model="JEV-LATEST",
                fixtures_path=BUNDLED_FIXTURES_PATH,
            )

    def test_run_jev_eval_compare_detects_flips_option_flips_thresholds_unsure_and_missing_model(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx_path = Path(td) / "mini.json"
            fx_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "fixtures": [
                            {
                                "id": "intake_1",
                                "gate": "intake",
                                "inputs": {
                                    "issue_id": "i-1",
                                    "title": "Bump tag",
                                    "body": "",
                                    "repo_name": "demo",
                                    "computed": {"validation_commands": ["pytest"]},
                                },
                            },
                            {
                                "id": "dedupe_1",
                                "gate": "semantic_dedupe",
                                "inputs": {
                                    "incoming": {"id": "in-1", "title": "Cert expiring"},
                                    "candidates": {
                                        "cand-a": {"title": "Renew cert"},
                                        "cand-b": {"title": "Resize cache"},
                                    },
                                    "repo": "demo",
                                },
                            },
                            {
                                "id": "wd_unsure",
                                "gate": "watchdog",
                                "inputs": {
                                    "lane_id": "l-1",
                                    "window_ms": 300000,
                                    "output_events": 1,
                                    "file_changes": 1,
                                    "repeat_error_count": 0,
                                    "last_progress_ms_ago": 5000,
                                    "extensions_used": 0,
                                },
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            def _factory(model: str, sink: Any) -> _StubJev:
                if model == "jev-1.13.0":
                    return _StubJev(
                        model,
                        noul_probs={
                            "is_mechanical_edit": 0.25,
                            "needs_deep_architecture_reasoning": 0.05,
                            "needs_multi_slice_orchestration": 0.05,
                            "touches_high_risk_area": 0.05,
                            "is_same_underlying_issue": 0.9,
                            "is_making_progress": 0.85,
                            "is_repeating_same_failure": 0.05,
                        },
                        choice_pick={"canonical_match": "cand-a"},
                        choice_confidence=0.92,
                        input_tokens=100,
                        cost_usd=0.00001,
                        latency_ms=10,
                        sink=sink,
                    )
                return _StubJev(
                    model,
                    noul_probs={
                        "is_mechanical_edit": 0.9,
                        "needs_deep_architecture_reasoning": 0.05,
                        "needs_multi_slice_orchestration": 0.05,
                        "touches_high_risk_area": 0.05,
                        "is_same_underlying_issue": 0.9,
                    },
                    choice_pick={"canonical_match": "cand-b"},
                    choice_confidence=0.92,
                    input_tokens=120,
                    cost_usd=0.00002,
                    latency_ms=30,
                    sink=sink,
                )

            class _UnsureOnWatchdog(_StubJev):
                def ask(self, state: str, questions: Mapping[str, Any], *, schema_version: int, context: Mapping[str, Any] | None = None) -> Any:
                    if context and context.get("gate") == "watchdog":
                        self.unsure_reason = "status_503"
                    else:
                        self.unsure_reason = None
                    return super().ask(state, questions, schema_version=schema_version, context=context)

            def _factory_with_unsure(model: str, sink: Any) -> _StubJev:
                base = _factory(model, sink)
                if model == "jev-1.16.0":
                    return _UnsureOnWatchdog(
                        model,
                        noul_probs=base.noul_probs,
                        choice_pick=base.choice_pick,
                        choice_confidence=base.choice_confidence,
                        input_tokens=base.input_tokens,
                        cost_usd=base.cost_usd,
                        latency_ms=base.latency_ms,
                        sink=sink,
                    )
                return base

            def _models_fetcher(**kwargs: Any) -> dict[str, Any]:
                return {
                    "ok": True,
                    "data": [
                        {"id": "jev-1.13.0"},
                        {"id": "jev-1.16.0"},
                        {"id": "jev-latest", "target": "jev-1.16.0"},
                    ],
                }

            report = run_jev_eval(
                baseline_model="jev-1.13.0",
                candidate_model="jev-1.16.0",
                fixtures_path=fx_path,
                gates=["intake", "semantic_dedupe", "watchdog"],
                client_factory=_factory_with_unsure,
                models_fetcher=_models_fetcher,
            )
            self.assertEqual(report["mode"], "compare")
            self.assertEqual(report["status"], "warn")
            self.assertEqual(report["model_check"]["latest_alias"], "jev-1.16.0")
            self.assertTrue(report["model_check"]["baseline_present"])
            self.assertTrue(report["model_check"]["candidate_present"])
            self.assertEqual(report["unsure_count"], 1)
            self.assertEqual(report["total_input_tokens"], 660)
            self.assertAlmostEqual(report["total_cost_usd"], 0.00009, places=8)
            self.assertEqual(report["latency_ms_p50"], 20.0)
            self.assertEqual(report["latency_ms_max"], 30.0)
            self.assertEqual(set(report["flipped_fixtures"]), {"intake_1", "dedupe_1"})
            self.assertAlmostEqual(report["agreement_rate"], round(1 / 3, 4), places=4)
            crossed_thrs = {
                c["threshold"]
                for c in report["threshold_crossings"]
                if c["fixture_id"] == "intake_1" and c["question"] == "is_mechanical_edit"
            }
            self.assertEqual(crossed_thrs, {0.3, 0.7, 0.75})
            self.assertEqual(len(report["option_flips"]), 1)
            self.assertEqual(report["option_flips"][0]["baseline_option"], "cand-a")
            self.assertEqual(report["option_flips"][0]["candidate_option"], "cand-b")

            text = render_jev_eval_report(report)
            self.assertIn("status=WARN", text)
            self.assertIn("jev-latest=jev-1.16.0", text)
            self.assertIn("option_flip dedupe_1.canonical_match", text)
            self.assertIn("cross@0.75 intake_1.is_mechanical_edit", text)

            missing_report = run_jev_smoke(
                model="jev-1.99.0",
                fixtures_path=fx_path,
                gates=["intake"],
                client_factory=_factory,
                models_fetcher=_models_fetcher,
            )
            self.assertEqual(missing_report["status"], "fail")
            self.assertFalse(missing_report["model_check"]["baseline_present"])
            self.assertIn("not found", render_jev_eval_report(missing_report))

            alias_only_payload = {
                "ok": True,
                "models": [
                    {
                        "name": "jev-latest",
                        "description": "The latest iteration of TypeSafe's System One Model: Jev",
                        "release_date": "2026-10-22T02:00:00+00:00",
                    },
                    {
                        "name": "jev-preview",
                        "description": "Preview the next version of Jev",
                        "release_date": "2026-10-14T20:14:00+00:00",
                    },
                ],
            }
            alias_report = run_jev_eval(
                baseline_model="jev-1.14.0",
                candidate_model="jev-1.16.0",
                fixtures_path=fx_path,
                gates=["intake"],
                client_factory=lambda model, sink: _StubJev(
                    model,
                    noul_probs={"is_mechanical_edit": 0.9},
                    input_tokens=100,
                    cost_usd=0.00001,
                    latency_ms=10,
                    sink=sink,
                ),
                models_fetcher=lambda **_kw: alias_only_payload,
            )
            self.assertEqual(alias_report["status"], "ok", alias_report["errors"])
            self.assertTrue(alias_report["model_check"]["ok"])
            self.assertTrue(alias_report["model_check"]["alias_only"])
            self.assertIsNone(alias_report["model_check"]["baseline_present"])
            self.assertIsNone(alias_report["model_check"]["candidate_present"])
            self.assertEqual(alias_report["errors"], [])
            self.assertIn("alias_only=True", render_jev_eval_report(alias_report))


if __name__ == "__main__":
    unittest.main()
