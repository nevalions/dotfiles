"""Offline fixture validator and pinned-model smoke/comparison evaluator for Factory Jev gates."""

from __future__ import annotations

import inspect
import json
import math
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .jev_questions import (
    DEFAULT_CONFIG_DIR,
    FactoryJevRouter,
    SHADOW_COMPARE_FIELDS,
    load_jevgate,
    load_typesafe_api_key,
    shadow_decisions_agree,
    validate_pinned_jev_model,
)

DEFAULT_FIXTURES_PATH = DEFAULT_CONFIG_DIR / "jev_fixtures.json"
BUNDLED_FIXTURES_PATH = Path(__file__).resolve().parent.parent / "jev_fixtures.json"
DEFAULT_MODELS_URL = "https://api.typesafe.ai/v1/models"
THRESHOLD_GRID: tuple[float, ...] = (0.3, 0.7, 0.75)

GATE_DISPATCH: dict[str, str] = {
    "intake": "gate1_intake",
    "watchdog": "gate2_watchdog",
    "escalation": "gate3_escalation",
    "diff_risk": "gate4_diff_risk",
    "ci_failure": "gate5_ci_failure",
    "cleanup_ready": "gate6_cleanup_ready",
    "pipeline_advisor": "gate7_pipeline_advisor",
    "kube_alert_triage": "gate8_kube_alert_triage",
    "renovate_pr_safety": "gate9_renovate_pr_safety",
    "subagent_tier": "gate10_subagent_tier",
    "semantic_dedupe": "gate11_semantic_dedupe",
    "decision_readiness": "gate12_decision_readiness",
    "thinker_stage1": "gate13_thinker_stage1",
    "thinker_stage2": "gate14_thinker_stage2",
    "portfolio_materiality": "gate15_portfolio_materiality",
    "bead_auto_label": "gate16_bead_auto_label",
}


def _resolve_fixtures_path(fixtures_path: Path | None = None) -> Path:
    if fixtures_path is not None:
        return Path(fixtures_path).expanduser()
    if DEFAULT_FIXTURES_PATH.exists():
        return DEFAULT_FIXTURES_PATH
    return BUNDLED_FIXTURES_PATH


def _normalize_gate_filter(gates: Iterable[str] | None) -> list[str] | None:
    if gates is None:
        return None
    selected: list[str] = []
    seen: set[str] = set()
    for raw in gates:
        name = str(raw or "").strip()
        if not name:
            continue
        if name not in GATE_DISPATCH:
            raise ValueError(f"Unknown Jev gate name: {name!r}")
        if name not in seen:
            selected.append(name)
            seen.add(name)
    return selected


def load_jev_fixtures(
    fixtures_path: Path | None = None,
    *,
    gates: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Load and validate schema of Jev evaluation fixtures."""
    path = _resolve_fixtures_path(fixtures_path)
    gate_filter = _normalize_gate_filter(gates)
    gate_filter_set = set(gate_filter) if gate_filter is not None else None

    if not path.exists():
        raise FileNotFoundError(f"Jev fixtures file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Jev fixtures top-level JSON must be an object")
    if data.get("schema_version") != 1:
        raise ValueError(f"Unsupported Jev fixtures schema_version: {data.get('schema_version')!r}")
    raw_fixtures = data.get("fixtures")
    if not isinstance(raw_fixtures, list):
        raise ValueError("Jev fixtures 'fixtures' field must be a list")

    fixtures: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_fixtures):
        if not isinstance(item, dict):
            raise ValueError(f"Fixture #{idx} must be an object")
        fid = str(item.get("id") or "").strip()
        if not fid:
            raise ValueError(f"Fixture #{idx} is missing a non-empty 'id'")
        if fid in seen_ids:
            raise ValueError(f"Duplicate fixture id: {fid!r}")
        seen_ids.add(fid)

        gate = str(item.get("gate") or "").strip()
        if gate not in GATE_DISPATCH:
            raise ValueError(f"Fixture {fid!r} references unknown gate: {gate!r}")

        inputs = item.get("inputs")
        if not isinstance(inputs, dict):
            raise ValueError(f"Fixture {fid!r} 'inputs' must be an object")

        note = item.get("note", "")
        if not isinstance(note, str):
            raise ValueError(f"Fixture {fid!r} 'note' must be a string")

        expected_hint = item.get("expected_hint")
        if expected_hint is not None and not isinstance(expected_hint, dict):
            raise ValueError(f"Fixture {fid!r} 'expected_hint' must be an object when present")

        if gate_filter_set is not None and gate not in gate_filter_set:
            continue

        entry: dict[str, Any] = {
            "id": fid,
            "gate": gate,
            "note": note,
            "inputs": dict(inputs),
        }
        if expected_hint is not None:
            entry["expected_hint"] = dict(expected_hint)
        fixtures.append(entry)
    return fixtures


def validate_fixtures(
    fixtures_path: Path | None = None,
    *,
    gates: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Offline structural check matching every fixture's kwargs against FactoryJevRouter signatures."""
    path = _resolve_fixtures_path(fixtures_path)
    errors: list[str] = []
    try:
        gate_filter = _normalize_gate_filter(gates)
    except ValueError as exc:
        return {
            "ok": False,
            "path": str(path),
            "fixture_count": 0,
            "gates_covered": [],
            "missing_gates": [],
            "errors": [str(exc)],
        }

    try:
        fixtures = load_jev_fixtures(fixtures_path=path, gates=gate_filter)
    except (OSError, ValueError) as exc:
        expected = gate_filter if gate_filter is not None else list(GATE_DISPATCH.keys())
        return {
            "ok": False,
            "path": str(path),
            "fixture_count": 0,
            "gates_covered": [],
            "missing_gates": expected,
            "errors": [str(exc)],
        }

    sig_cache: dict[str, inspect.Signature] = {}
    covered_set: set[str] = set()
    for fixture in fixtures:
        fid = fixture["id"]
        gate = fixture["gate"]
        inputs = fixture["inputs"]
        covered_set.add(gate)

        method_name = GATE_DISPATCH[gate]
        sig = sig_cache.get(method_name)
        if sig is None:
            method = getattr(FactoryJevRouter, method_name, None)
            if method is None:
                errors.append(f"Fixture {fid!r}: FactoryJevRouter.{method_name} does not exist")
                continue
            sig = inspect.signature(method)
            sig_cache[method_name] = sig

        params = sig.parameters
        allowed_kwargs: set[str] = set()
        required_kwargs: set[str] = set()
        for pname, param in params.items():
            if pname in ("self", "active_override"):
                continue
            if param.kind in (
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            ):
                allowed_kwargs.add(pname)
                if param.default is inspect.Parameter.empty:
                    required_kwargs.add(pname)

        if "active_override" in inputs:
            errors.append(f"Fixture {fid!r} ({gate}): must not specify 'active_override' in inputs")
        unknown = sorted(k for k in inputs if k not in allowed_kwargs and k != "active_override")
        if unknown:
            errors.append(f"Fixture {fid!r} ({gate}): unknown input kwargs {unknown} for {method_name}")
        missing = sorted(k for k in required_kwargs if k not in inputs)
        if missing:
            errors.append(f"Fixture {fid!r} ({gate}): missing required kwargs {missing} for {method_name}")

    expected_gates = gate_filter if gate_filter is not None else list(GATE_DISPATCH.keys())
    gates_covered = [g for g in GATE_DISPATCH if g in covered_set]
    missing_gates = [g for g in expected_gates if g not in covered_set]
    if not fixtures:
        errors.append("No fixtures selected")

    return {
        "ok": len(errors) == 0 and len(missing_gates) == 0 and len(fixtures) > 0,
        "path": str(path),
        "fixture_count": len(fixtures),
        "gates_covered": gates_covered,
        "missing_gates": missing_gates,
        "errors": errors,
    }


def estimate_eval_cost(
    fixtures: list[dict[str, Any]],
    *,
    models_count: int = 1,
    usd_per_million_input_tokens: float = 0.042,
) -> dict[str, Any]:
    """Heuristic input-token and USD cost estimate for dry-run eval planning."""
    count = max(0, int(models_count))
    per_model_tokens = 0
    for fixture in fixtures:
        payload = json.dumps(fixture.get("inputs", {}), ensure_ascii=False, sort_keys=True, default=str)
        per_model_tokens += max(1, int(math.ceil(len(payload) / 4.0))) + 400
    total_tokens = per_model_tokens * count
    estimated_cost_usd = round(total_tokens * float(usd_per_million_input_tokens) / 1_000_000.0, 8)
    return {
        "fixture_count": len(fixtures),
        "models_count": count,
        "estimated_input_tokens": total_tokens,
        "usd_per_million_input_tokens": float(usd_per_million_input_tokens),
        "estimated_cost_usd": estimated_cost_usd,
    }


def _fetch_models_catalog_default(
    *,
    models_url: str = DEFAULT_MODELS_URL,
    timeout_s: float = 15.0,
    env_path: Path | None = None,
) -> dict[str, Any]:
    try:
        from . import jev_watch as _jev_watch  # type: ignore[attr-defined]
    except Exception:
        _jev_watch = None
    if _jev_watch is not None and hasattr(_jev_watch, "fetch_typesafe_models"):
        try:
            return _jev_watch.fetch_typesafe_models(
                models_url=models_url,
                env_path=env_path,
                timeout_s=timeout_s,
            )
        except TypeError:
            return _jev_watch.fetch_typesafe_models()

    headers = {"Accept": "application/json"}
    api_key = load_typesafe_api_key(env_path=env_path)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(models_url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected,python.lang.security.audit.dynamic-urllib-use-detected
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"status_{exc.code}", "models": []}
    except (TimeoutError, urllib.error.URLError, OSError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "models": []}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"ok": False, "error": "models reply is not JSON", "models": []}
    if isinstance(parsed, dict):
        return {"ok": True, **parsed}
    return {"ok": True, "models": parsed if isinstance(parsed, list) else []}


def _inspect_models_catalog(
    catalog: Mapping[str, Any],
    *,
    baseline_model: str,
    candidate_model: str,
) -> dict[str, Any]:
    try:
        from .jev_watch import parse_jev_semver
    except Exception:
        parse_jev_semver = None

    ids: set[str] = set()
    pinned_ids: set[str] = set()
    latest_alias = ""

    def _is_pinned(model_id: str) -> bool:
        if parse_jev_semver is not None:
            return parse_jev_semver(model_id) is not None
        return False

    raw_pinned = catalog.get("pinned_ids")
    if isinstance(raw_pinned, list):
        for item in raw_pinned:
            if isinstance(item, str) and item.strip():
                cleaned = item.strip()
                if _is_pinned(cleaned):
                    pinned_ids.add(cleaned)

    raw_ids = catalog.get("model_ids")
    if isinstance(raw_ids, list):
        for item in raw_ids:
            if isinstance(item, str) and item.strip():
                cleaned = item.strip()
                ids.add(cleaned)
                if _is_pinned(cleaned):
                    pinned_ids.add(cleaned)

    for key in ("latest_alias", "jev_latest", "latest"):
        val = catalog.get(key)
        if isinstance(val, str) and val.strip() and not latest_alias:
            latest_alias = val.strip()

    aliases = catalog.get("aliases")
    if isinstance(aliases, Mapping):
        val = aliases.get("jev-latest")
        if isinstance(val, str) and val.strip():
            latest_alias = val.strip()

    for list_key in ("data", "models"):
        entries = catalog.get(list_key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                cleaned = entry.strip()
                ids.add(cleaned)
                if _is_pinned(cleaned):
                    pinned_ids.add(cleaned)
                continue
            if not isinstance(entry, Mapping):
                continue
            eid = str(entry.get("id") or entry.get("name") or "").strip()
            target = str(entry.get("target") or entry.get("alias_of") or entry.get("canonical") or "").strip()
            if eid == "jev-latest" and target:
                latest_alias = target
            if eid:
                ids.add(eid)
                if _is_pinned(eid):
                    pinned_ids.add(eid)
            entry_aliases = entry.get("aliases")
            if isinstance(entry_aliases, list) and "jev-latest" in entry_aliases and eid:
                latest_alias = eid

    all_ids = ids | pinned_ids
    alias_only = bool(ids) and not pinned_ids
    ok = bool(catalog.get("ok", True)) and not bool(catalog.get("error"))
    if alias_only:
        baseline_present = True if baseline_model in ids else None
        candidate_present = (True if candidate_model in ids else None) if candidate_model else None
    else:
        baseline_present = (baseline_model in all_ids) if all_ids else None
        candidate_present = (candidate_model in all_ids) if (candidate_model and all_ids) else None
    return {
        "checked": True,
        "ok": ok,
        "error": str(catalog.get("error")) if catalog.get("error") else None,
        "latest_alias": latest_alias,
        "baseline_present": baseline_present,
        "candidate_present": candidate_present,
        "alias_only": alias_only,
        "model_ids": sorted(all_ids),
    }


def _normalize_answers(jg: Any, verdict: Any) -> dict[str, dict[str, Any]]:
    normalized: dict[str, dict[str, Any]] = {}
    raw = getattr(verdict, "answers", None) or {}
    for name, ans in raw.items():
        if isinstance(ans, jg.Noul):
            normalized[str(name)] = {
                "type": "noul",
                "p": round(float(ans.p), 6),
                "margin": round(float(ans.margin), 6),
            }
        elif isinstance(ans, jg.Choice):
            probs = {str(k): round(float(v), 6) for k, v in (ans.probabilities or {}).items()}
            normalized[str(name)] = {
                "type": "choice",
                "option": str(ans.option),
                "p": round(float(ans.p), 6),
                "margin": round(float(ans.margin), 6),
                "probabilities": probs,
            }
        elif isinstance(ans, jg.Score):
            normalized[str(name)] = {
                "type": "score",
                "value": float(ans.value),
                "margin": round(float(ans.margin), 6),
            }
        elif isinstance(ans, jg.Unsure):
            normalized[str(name)] = {
                "type": "unsure",
                "reason": str(ans.reason),
                "margin": 0.0,
            }
    return normalized


class _RecordingClient:
    """Transparent wrapper capturing verdict metadata even when stub clients skip sink writes."""

    def __init__(self, inner: Any, default_model: str) -> None:
        self._inner = inner
        self.model = str(getattr(inner, "model", "") or default_model)
        self.last_verdict: Any = None
        self.asked: bool = False

    def reset_call(self) -> None:
        self.last_verdict = None
        self.asked = False

    def ask(
        self,
        state: str,
        questions: Mapping[str, Any],
        *,
        schema_version: int,
        context: Mapping[str, Any] | None = None,
    ) -> Any:
        self.asked = True
        verdict = self._inner.ask(state, questions, schema_version=schema_version, context=context)
        self.last_verdict = verdict
        return verdict

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _run_model_on_fixtures(
    *,
    jg: Any,
    model: str,
    fixtures: list[dict[str, Any]],
    client_factory: Callable[[str, Any], Any] | None,
    env_path: Path | None,
    timeout_s: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    sink = jg.ListSink()
    if client_factory is not None:
        raw_client = client_factory(model, sink)
    else:
        api_key = load_typesafe_api_key(env_path=env_path)
        raw_client = jg.Jev(
            api_key,
            model=model,
            timeout_s=timeout_s,
            breaker=jg.Breaker(),
            sink=sink,
        )
    recorder = _RecordingClient(raw_client, model)
    router = FactoryJevRouter(
        jev_client=recorder,
        sink=sink,
        active_gates={g: True for g in GATE_DISPATCH},
        shadow_candidate_on_active=False,
        shadow_cooldown_seconds=0.0,
    )

    rows: list[dict[str, Any]] = []
    latencies: list[float] = []
    errors: list[str] = []
    total_tokens = 0
    total_cost = 0.0
    unsure_count = 0

    for fixture in fixtures:
        fid = fixture["id"]
        gate = fixture["gate"]
        method_name = GATE_DISPATCH[gate]
        inputs = dict(fixture["inputs"])
        sink_before = len(sink.rows)
        recorder.reset_call()
        t0 = time.monotonic()
        try:
            result = getattr(router, method_name)(**inputs, active_override=True)
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            err_msg = f"{model} {fid}: {type(exc).__name__}: {exc}"
            errors.append(err_msg)
            rows.append(
                {
                    "id": fid,
                    "gate": gate,
                    "model": model,
                    "model_version": None,
                    "decision": {},
                    "answers": {},
                    "input_tokens": None,
                    "cost_usd": None,
                    "latency_ms": elapsed_ms,
                    "unsure": False,
                    "called_jev": recorder.asked,
                    "error": err_msg,
                }
            )
            continue

        new_rows = sink.rows[sink_before:]
        sink_row = new_rows[-1] if new_rows else {}
        verdict = recorder.last_verdict
        meta = dict(getattr(verdict, "meta", None) or {}) if verdict is not None else {}

        answers = _normalize_answers(jg, verdict) if verdict is not None else {}
        if not answers and isinstance(sink_row.get("answers"), Mapping):
            answers = {str(k): dict(v) for k, v in sink_row["answers"].items() if isinstance(v, Mapping)}

        model_version = meta.get("model_version") or sink_row.get("model_version")
        input_tokens = meta.get("input_tokens")
        if input_tokens is None:
            input_tokens = sink_row.get("input_tokens")
        cost_usd = meta.get("cost_usd")
        if cost_usd is None:
            cost_usd = sink_row.get("cost_usd")
        latency_raw = meta.get("latency_ms")
        if latency_raw is None:
            latency_raw = sink_row.get("latency_ms")
        latency_ms = float(latency_raw) if isinstance(latency_raw, (int, float)) and not isinstance(latency_raw, bool) else elapsed_ms

        unsure_reason = meta.get("unsure") or sink_row.get("unsure")
        is_unsure = bool(unsure_reason) or any(a.get("type") == "unsure" for a in answers.values())
        if is_unsure:
            unsure_count += 1
        if isinstance(input_tokens, (int, float)) and not isinstance(input_tokens, bool):
            total_tokens += int(input_tokens)
        if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool):
            total_cost += float(cost_usd)
        if recorder.asked or new_rows:
            latencies.append(latency_ms)

        compare_fields = SHADOW_COMPARE_FIELDS.get(gate, ())
        decision = {field: result.decision.get(field) for field in compare_fields}
        rows.append(
            {
                "id": fid,
                "gate": gate,
                "model": model,
                "model_version": model_version,
                "decision": decision,
                "answers": answers,
                "input_tokens": int(input_tokens) if isinstance(input_tokens, (int, float)) and not isinstance(input_tokens, bool) else None,
                "cost_usd": round(float(cost_usd), 8) if isinstance(cost_usd, (int, float)) and not isinstance(cost_usd, bool) else None,
                "latency_ms": round(latency_ms, 2),
                "unsure": is_unsure,
                "called_jev": bool(recorder.asked or new_rows),
                "error": None,
            }
        )

    summary = {
        "model": model,
        "fixture_count": len(rows),
        "error_count": len(errors),
        "errors": errors,
        "unsure_count": unsure_count,
        "total_input_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 8),
        "latencies_ms": latencies,
        "latency_ms_p50": round(float(statistics.median(latencies)), 2) if latencies else None,
        "latency_ms_max": round(float(max(latencies)), 2) if latencies else None,
    }
    return summary, rows


def _compare_runs(
    base_rows: list[dict[str, Any]],
    cand_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    cand_by_id = {row["id"]: row for row in cand_rows}
    comparisons: list[dict[str, Any]] = []
    flipped_fixtures: list[str] = []
    threshold_crossings: list[dict[str, Any]] = []
    option_flips: list[dict[str, Any]] = []

    for base_row in base_rows:
        fid = base_row["id"]
        gate = base_row["gate"]
        cand_row = cand_by_id.get(fid)
        if cand_row is None:
            continue
        row_error = base_row.get("error") or cand_row.get("error")
        decision_agree: bool | None
        if row_error:
            decision_agree = False
        else:
            decision_agree = shadow_decisions_agree(gate, base_row["decision"], cand_row["decision"])
        if decision_agree is False and row_error is None:
            flipped_fixtures.append(fid)

        base_ans = base_row.get("answers") or {}
        cand_ans = cand_row.get("answers") or {}
        question_deltas: dict[str, dict[str, Any]] = {}
        for qname in sorted(set(base_ans) | set(cand_ans)):
            ba = base_ans.get(qname) or {}
            ca = cand_ans.get(qname) or {}
            bp = ba.get("p")
            cp = ca.get("p")
            bp_num = float(bp) if isinstance(bp, (int, float)) and not isinstance(bp, bool) else None
            cp_num = float(cp) if isinstance(cp, (int, float)) and not isinstance(cp, bool) else None
            abs_delta = round(abs(cp_num - bp_num), 6) if (bp_num is not None and cp_num is not None) else None

            crossed: list[float] = []
            if bp_num is not None and cp_num is not None:
                for thr in THRESHOLD_GRID:
                    if (bp_num >= thr) != (cp_num >= thr):
                        crossed.append(thr)
                        threshold_crossings.append(
                            {
                                "fixture_id": fid,
                                "gate": gate,
                                "question": qname,
                                "threshold": thr,
                                "baseline_p": bp_num,
                                "candidate_p": cp_num,
                            }
                        )

            option_flip = False
            bopt = ba.get("option") if ba.get("type") == "choice" else None
            copt = ca.get("option") if ca.get("type") == "choice" else None
            if ba.get("type") == "choice" and ca.get("type") == "choice" and bopt != copt:
                option_flip = True
                option_flips.append(
                    {
                        "fixture_id": fid,
                        "gate": gate,
                        "question": qname,
                        "baseline_option": bopt,
                        "candidate_option": copt,
                    }
                )

            delta_entry: dict[str, Any] = {
                "baseline_type": ba.get("type"),
                "candidate_type": ca.get("type"),
                "baseline_p": bp_num,
                "candidate_p": cp_num,
                "abs_delta": abs_delta,
                "threshold_crossings": crossed,
            }
            if ba.get("type") == "choice" or ca.get("type") == "choice":
                delta_entry["baseline_option"] = bopt
                delta_entry["candidate_option"] = copt
                delta_entry["option_flip"] = option_flip
            question_deltas[qname] = delta_entry

        comparisons.append(
            {
                "id": fid,
                "gate": gate,
                "decision_agree": decision_agree,
                "baseline_decision": base_row["decision"],
                "candidate_decision": cand_row["decision"],
                "question_deltas": question_deltas,
                "error": row_error,
            }
        )

    comparable = [item for item in comparisons if item["error"] is None]
    agreement_rate = (
        round(sum(1 for item in comparable if item["decision_agree"]) / len(comparable), 4)
        if comparable
        else None
    )
    return {
        "agreement_rate": agreement_rate,
        "compared_count": len(comparable),
        "flipped_fixtures": flipped_fixtures,
        "threshold_crossings": threshold_crossings,
        "option_flips": option_flips,
        "fixtures": comparisons,
    }


def run_jev_eval(
    *,
    baseline_model: str = "",
    candidate_model: str = "",
    fixtures_path: Path | None = None,
    gates: Iterable[str] | None = None,
    env_path: Path | None = None,
    models_url: str = DEFAULT_MODELS_URL,
    live: bool = False,
    check_models: bool = True,
    client_factory: Callable[[str, Any], Any] | None = None,
    models_fetcher: Callable[..., dict[str, Any]] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Validate fixtures offline, run single-model smoke, or compare baseline vs candidate pinned models."""
    jg = load_jevgate()
    base_model = validate_pinned_jev_model(baseline_model or jg.DEFAULT_MODEL, allow_empty=False)
    cand_model = validate_pinned_jev_model(candidate_model, allow_empty=True)

    validation = validate_fixtures(fixtures_path=fixtures_path, gates=gates)
    fixtures: list[dict[str, Any]] = []
    if validation["ok"]:
        fixtures = load_jev_fixtures(fixtures_path=fixtures_path, gates=gates)
    estimate = estimate_eval_cost(fixtures, models_count=2 if cand_model else 1)

    empty_model_check: dict[str, Any] = {
        "checked": False,
        "ok": None,
        "error": None,
        "latest_alias": "",
        "baseline_present": None,
        "candidate_present": None,
        "alias_only": False,
        "model_ids": [],
    }

    if not live and client_factory is None:
        return {
            "mode": "offline",
            "status": "ok" if validation["ok"] else "fail",
            "baseline_model": base_model,
            "candidate_model": cand_model,
            "fixtures_path": validation["path"],
            "fixture_count": validation["fixture_count"],
            "gates_covered": validation["gates_covered"],
            "missing_gates": validation["missing_gates"],
            "errors": list(validation["errors"]),
            "estimate": estimate,
            "model_check": empty_model_check,
            "models": {},
            "results": {},
            "comparison": None,
            "unsure_count": 0,
            "total_input_tokens": 0,
            "total_cost_usd": 0.0,
            "latency_ms_p50": None,
            "latency_ms_max": None,
            "agreement_rate": None,
            "flipped_fixtures": [],
            "threshold_crossings": [],
            "option_flips": [],
        }

    errors: list[str] = list(validation["errors"])
    if not validation["ok"]:
        return {
            "mode": "compare" if cand_model else "smoke",
            "status": "fail",
            "baseline_model": base_model,
            "candidate_model": cand_model,
            "fixtures_path": validation["path"],
            "fixture_count": validation["fixture_count"],
            "gates_covered": validation["gates_covered"],
            "missing_gates": validation["missing_gates"],
            "errors": errors,
            "estimate": estimate,
            "model_check": empty_model_check,
            "models": {},
            "results": {},
            "comparison": None,
            "unsure_count": 0,
            "total_input_tokens": 0,
            "total_cost_usd": 0.0,
            "latency_ms_p50": None,
            "latency_ms_max": None,
            "agreement_rate": None,
            "flipped_fixtures": [],
            "threshold_crossings": [],
            "option_flips": [],
        }

    model_check = dict(empty_model_check)
    if check_models and (models_fetcher is not None or live):
        try:
            if models_fetcher is not None:
                catalog = models_fetcher(models_url=models_url, timeout_s=timeout_s)
            else:
                catalog = _fetch_models_catalog_default(
                    models_url=models_url,
                    timeout_s=timeout_s,
                    env_path=env_path,
                )
            model_check = _inspect_models_catalog(
                catalog if isinstance(catalog, Mapping) else {"ok": False, "error": "invalid catalog"},
                baseline_model=base_model,
                candidate_model=cand_model,
            )
        except Exception as exc:
            model_check = {
                "checked": True,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "latest_alias": "",
                "baseline_present": None,
                "candidate_present": None,
                "alias_only": False,
                "model_ids": [],
            }
        if model_check.get("baseline_present") is False:
            errors.append(f"Baseline model {base_model!r} not found in /v1/models")
        if cand_model and model_check.get("candidate_present") is False:
            errors.append(f"Candidate model {cand_model!r} not found in /v1/models")

    models_summary: dict[str, dict[str, Any]] = {}
    results_by_model: dict[str, list[dict[str, Any]]] = {}
    all_latencies: list[float] = []

    base_summary, base_rows = _run_model_on_fixtures(
        jg=jg,
        model=base_model,
        fixtures=fixtures,
        client_factory=client_factory,
        env_path=env_path,
        timeout_s=timeout_s,
    )
    all_latencies.extend(base_summary.pop("latencies_ms"))
    models_summary[base_model] = base_summary
    results_by_model[base_model] = base_rows
    errors.extend(base_summary["errors"])

    comparison: dict[str, Any] | None = None
    agreement_rate: float | None = None
    flipped_fixtures: list[str] = []
    threshold_crossings: list[dict[str, Any]] = []
    option_flips: list[dict[str, Any]] = []

    if cand_model:
        cand_summary, cand_rows = _run_model_on_fixtures(
            jg=jg,
            model=cand_model,
            fixtures=fixtures,
            client_factory=client_factory,
            env_path=env_path,
            timeout_s=timeout_s,
        )
        all_latencies.extend(cand_summary.pop("latencies_ms"))
        models_summary[cand_model] = cand_summary
        results_by_model[cand_model] = cand_rows
        errors.extend(cand_summary["errors"])

        comparison = _compare_runs(base_rows, cand_rows)
        agreement_rate = comparison["agreement_rate"]
        flipped_fixtures = comparison["flipped_fixtures"]
        threshold_crossings = comparison["threshold_crossings"]
        option_flips = comparison["option_flips"]

    total_unsure = sum(m["unsure_count"] for m in models_summary.values())
    total_tokens = sum(m["total_input_tokens"] for m in models_summary.values())
    total_cost = round(sum(m["total_cost_usd"] for m in models_summary.values()), 8)
    latency_p50 = round(float(statistics.median(all_latencies)), 2) if all_latencies else None
    latency_max = round(float(max(all_latencies)), 2) if all_latencies else None

    if errors:
        status = "fail"
    elif (
        total_unsure > 0
        or flipped_fixtures
        or threshold_crossings
        or option_flips
        or (model_check.get("checked") and model_check.get("ok") is False)
    ):
        status = "warn"
    else:
        status = "ok"

    return {
        "mode": "compare" if cand_model else "smoke",
        "status": status,
        "baseline_model": base_model,
        "candidate_model": cand_model,
        "fixtures_path": validation["path"],
        "fixture_count": len(fixtures),
        "gates_covered": validation["gates_covered"],
        "missing_gates": validation["missing_gates"],
        "errors": errors,
        "estimate": estimate,
        "model_check": model_check,
        "models": models_summary,
        "results": results_by_model,
        "comparison": comparison,
        "unsure_count": total_unsure,
        "total_input_tokens": total_tokens,
        "total_cost_usd": total_cost,
        "latency_ms_p50": latency_p50,
        "latency_ms_max": latency_max,
        "agreement_rate": agreement_rate,
        "flipped_fixtures": flipped_fixtures,
        "threshold_crossings": threshold_crossings,
        "option_flips": option_flips,
    }


def run_jev_smoke(
    *,
    model: str = "",
    fixtures_path: Path | None = None,
    gates: Iterable[str] | None = None,
    env_path: Path | None = None,
    models_url: str = DEFAULT_MODELS_URL,
    live: bool = False,
    check_models: bool = True,
    client_factory: Callable[[str, Any], Any] | None = None,
    models_fetcher: Callable[..., dict[str, Any]] | None = None,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Convenience single-model smoke evaluation wrapper around `run_jev_eval`."""
    return run_jev_eval(
        baseline_model=model,
        candidate_model="",
        fixtures_path=fixtures_path,
        gates=gates,
        env_path=env_path,
        models_url=models_url,
        live=live,
        check_models=check_models,
        client_factory=client_factory,
        models_fetcher=models_fetcher,
        timeout_s=timeout_s,
    )


def render_jev_eval_report(report: dict[str, Any]) -> str:
    """Render a concise human-readable terminal report for `run_jev_eval` output."""
    mode = str(report.get("mode") or "offline")
    status = str(report.get("status") or "unknown").upper()
    base = str(report.get("baseline_model") or "")
    cand = str(report.get("candidate_model") or "")
    model_label = f"{base} vs {cand}" if cand else base
    gates = list(report.get("gates_covered") or [])
    fixture_count = int(report.get("fixture_count") or 0)

    lines: list[str] = [
        f"Jev Eval [{mode}] status={status} model={model_label} fixtures={fixture_count} gates={len(gates)}"
    ]

    model_check = report.get("model_check") or {}
    if model_check.get("checked"):
        lines.append(
            "models: "
            f"ok={model_check.get('ok')} "
            f"jev-latest={model_check.get('latest_alias') or '?'} "
            f"baseline_present={model_check.get('baseline_present')} "
            f"candidate_present={model_check.get('candidate_present')}"
            + (" alias_only=True" if model_check.get("alias_only") else "")
            + (f" error={model_check.get('error')}" if model_check.get("error") else "")
        )

    if mode == "offline":
        est = report.get("estimate") or {}
        lines.append(
            "estimate: "
            f"tokens~{est.get('estimated_input_tokens', 0)} "
            f"cost~${est.get('estimated_cost_usd', 0.0):.6f} "
            f"(models={est.get('models_count', 1)})"
        )
    else:
        p50 = report.get("latency_ms_p50")
        pmax = report.get("latency_ms_max")
        lat_str = f"{p50:.1f}ms/{pmax:.1f}ms" if (p50 is not None and pmax is not None) else "n/a"
        lines.append(
            "metrics: "
            f"unsure={report.get('unsure_count', 0)} "
            f"tokens={report.get('total_input_tokens', 0)} "
            f"cost=${float(report.get('total_cost_usd') or 0.0):.6f} "
            f"latency_p50/max={lat_str}"
        )

    comparison = report.get("comparison")
    if isinstance(comparison, dict):
        rate = comparison.get("agreement_rate")
        rate_str = f"{rate * 100:.1f}%" if isinstance(rate, (int, float)) else "n/a"
        flips = list(comparison.get("flipped_fixtures") or [])
        crossings = list(comparison.get("threshold_crossings") or [])
        opt_flips = list(comparison.get("option_flips") or [])
        lines.append(
            f"compare: agree={rate_str} flips={len(flips)} "
            f"threshold_crossings={len(crossings)} option_flips={len(opt_flips)}"
        )
        if flips:
            lines.append(f"flipped: {', '.join(flips)}")
        for item in opt_flips[:10]:
            lines.append(
                f"  option_flip {item['fixture_id']}.{item['question']}: "
                f"{item['baseline_option']} -> {item['candidate_option']}"
            )
        for item in crossings[:10]:
            lines.append(
                f"  cross@{item['threshold']} {item['fixture_id']}.{item['question']}: "
                f"{item['baseline_p']:.3f} -> {item['candidate_p']:.3f}"
            )

    errors = list(report.get("errors") or [])
    if errors:
        lines.append(f"errors ({len(errors)}):")
        for err in errors[:10]:
            lines.append(f"  - {err}")

    missing = list(report.get("missing_gates") or [])
    if missing:
        lines.append(f"missing_gates: {', '.join(missing)}")

    return "\n".join(lines)
