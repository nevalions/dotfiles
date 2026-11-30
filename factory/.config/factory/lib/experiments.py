"""Deterministic A/B experiment assignment, prompt variant resolution, and cohort analytics."""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
from pathlib import Path
from typing import Any, Mapping, Sequence

from .jev_questions import DEFAULT_CONFIG_DIR
from .ledger import LaneRecord, TokenUsageRecord

DEFAULT_EXPERIMENTS_PATH = DEFAULT_CONFIG_DIR / "experiments.json"
SUPPORTED_DIMENSIONS = ("builder_model", "lanes", "prompt_variant", "jev_gate")
_SAFE_VARIANT_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


def _is_safe_name(value: str) -> bool:
    return bool(value and value not in (".", "..") and _SAFE_VARIANT_RE.match(value))


def load_experiments_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load and validate experiments.json; returns an empty v1 config when absent."""
    env_path = os.environ.get("FACTORY_EXPERIMENTS_CONFIG", "").strip()
    path = config_path or (Path(env_path) if env_path else DEFAULT_EXPERIMENTS_PATH)
    if not path.is_file():
        return {"schema_version": 1, "experiments": []}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("experiments.json must be a JSON object")
    if raw.get("schema_version") != 1:
        raise ValueError(f"Unsupported experiments.json schema_version: {raw.get('schema_version')!r}")
    exps = raw.get("experiments")
    if exps is None:
        exps = []
    if not isinstance(exps, list):
        raise ValueError("experiments.json 'experiments' must be a list")

    validated: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in exps:
        if not isinstance(item, dict):
            raise ValueError("Each experiment entry must be an object")
        exp_id = str(item.get("id") or "").strip()
        if not _is_safe_name(exp_id) or exp_id in seen_ids:
            raise ValueError(f"Invalid or duplicate experiment id: {exp_id!r}")
        seen_ids.add(exp_id)
        dim = str(item.get("dimension") or "").strip()
        if dim not in SUPPORTED_DIMENSIONS:
            raise ValueError(f"Unsupported experiment dimension {dim!r} in {exp_id}")
        variants = item.get("variants")
        if not isinstance(variants, list) or not variants:
            raise ValueError(f"Experiment {exp_id} must define a non-empty 'variants' list")
        clean_variants: list[dict[str, Any]] = []
        seen_vnames: set[str] = set()
        for var in variants:
            if not isinstance(var, dict):
                raise ValueError(f"Variant in {exp_id} must be an object")
            vname = str(var.get("name") or "").strip()
            if not _is_safe_name(vname) or vname in seen_vnames:
                raise ValueError(f"Invalid or duplicate variant name {vname!r} in {exp_id}")
            seen_vnames.add(vname)
            weight = var.get("weight", 1)
            if not isinstance(weight, int) or isinstance(weight, bool) or weight <= 0:
                raise ValueError(f"Variant {vname!r} in {exp_id} must have positive integer weight")
            if "value" not in var:
                raise ValueError(f"Variant {vname!r} in {exp_id} is missing 'value'")
            val = var["value"]
            if dim == "prompt_variant" and val is not None and not _is_safe_name(str(val)):
                raise ValueError(f"Unsafe prompt_variant value {val!r} in {exp_id}/{vname}")
            clean_variants.append({"name": vname, "weight": weight, "value": val})
        repos = item.get("repos")
        clean_repos = [str(r) for r in repos if str(r).strip()] if isinstance(repos, list) else None
        if clean_repos == []:
            clean_repos = None
        validated.append(
            {
                "id": exp_id,
                "dimension": dim,
                "enabled": bool(item.get("enabled", True)),
                "description": str(item.get("description") or ""),
                "repos": clean_repos,
                "gate": str(item.get("gate") or "") if dim == "jev_gate" else item.get("gate"),
                "variants": clean_variants,
            }
        )
    return {"schema_version": 1, "experiments": validated}


def assign_experiments(
    *,
    issue_id: str,
    repo_name: str,
    config: Mapping[str, Any],
    overrides: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministically assign enabled, repo-matching experiments by weighted SHA-256."""
    assignments: dict[str, str] = {}
    details: list[dict[str, Any]] = []
    effects: dict[str, Any] = {
        "builder_model": None,
        "lanes": None,
        "prompt_variant": None,
        "jev_gates": {},
    }
    override_map = dict(overrides or {})

    for exp in config.get("experiments") or []:
        if not isinstance(exp, Mapping) or not exp.get("enabled", True):
            continue
        repos = exp.get("repos")
        if repos and repo_name not in repos:
            continue
        exp_id = str(exp["id"])
        dim = str(exp["dimension"])
        variants = list(exp.get("variants") or [])
        if not variants:
            continue

        chosen: Mapping[str, Any] | None = None
        overridden = False
        if exp_id in override_map:
            req_name = override_map[exp_id]
            for v in variants:
                if v["name"] == req_name:
                    chosen = v
                    overridden = True
                    break
            if chosen is None:
                valid = ", ".join(str(v["name"]) for v in variants)
                raise ValueError(f"Unknown variant {req_name!r} for experiment {exp_id!r} (valid: {valid})")
        else:
            total_weight = sum(int(v["weight"]) for v in variants)
            digest = hashlib.sha256(f"{exp_id}:{repo_name}:{issue_id}".encode("utf-8")).digest()
            bucket = int.from_bytes(digest[:8], "big") % total_weight
            acc = 0
            for v in variants:
                acc += int(v["weight"])
                if bucket < acc:
                    chosen = v
                    break
            if chosen is None:
                chosen = variants[-1]

        vname = str(chosen["name"])
        val = chosen["value"]
        assignments[exp_id] = vname
        details.append(
            {
                "id": exp_id,
                "dimension": dim,
                "variant": vname,
                "value": val,
                "overridden": overridden,
            }
        )
        if dim == "builder_model" and val:
            effects["builder_model"] = str(val)
        elif dim == "lanes" and val is not None:
            effects["lanes"] = int(val)
        elif dim == "prompt_variant":
            effects["prompt_variant"] = str(val) if val else None
        elif dim == "jev_gate":
            if isinstance(val, Mapping):
                for g_name, g_mode in val.items():
                    effects["jev_gates"][str(g_name)] = bool(g_mode)
            else:
                gate_name = str(exp.get("gate") or "").strip()
                if gate_name and val is not None:
                    effects["jev_gates"][gate_name] = bool(val)

    return {
        "assignments": assignments,
        "details": details,
        "effects": effects,
    }


def resolve_prompt_path(prompts_dir: Path, role_filename: str, *, prompt_variant: str | None = None) -> Path:
    """Resolve a role prompt path, safely falling back to the base prompt if variant is missing or invalid."""
    base_path = prompts_dir / role_filename
    if not prompt_variant:
        return base_path
    if not _is_safe_name(prompt_variant):
        return base_path
    variants_root = (prompts_dir.parent / "prompt-variants").resolve()
    candidate = (variants_root / prompt_variant / role_filename).resolve()
    if variants_root not in candidate.parents:
        return base_path
    if candidate.is_file():
        return candidate
    return base_path


def _is_completed_lane(lane: LaneRecord) -> bool:
    return lane.status == "DONE" or (
        lane.status == "CLEANED" and (lane.completed_at is not None or lane.stage == "done")
    )


def _is_failed_lane(lane: LaneRecord) -> bool:
    if lane.status in ("CANCELLED", "NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE"):
        return True
    if lane.status == "CLEANED" and lane.stage != "done" and lane.completed_at is None:
        return True
    return False


def _is_blocked_lane(lane: LaneRecord) -> bool:
    return lane.status in ("NEEDS_CEO", "NEEDS_USER", "BLOCKED_LANE", "WAIT_WIKI_LOCK", "AWAIT_INTAKE")


def _round_opt(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(value, digits)


def compute_experiment_stats(
    lanes: Sequence[LaneRecord],
    *,
    token_rows: Sequence[TokenUsageRecord] | None = None,
    experiments_config: Mapping[str, Any] | None = None,
    min_samples: int = 5,
) -> list[dict[str, Any]]:
    """Aggregate cohort metrics and control-vs-treatment deltas per experiment."""
    exp_meta: dict[str, dict[str, Any]] = {}
    for exp in (experiments_config or {}).get("experiments") or []:
        if isinstance(exp, Mapping) and exp.get("id"):
            exp_meta[str(exp["id"])] = dict(exp)

    tokens_by_lane: dict[str, dict[str, int]] = {}
    for row in token_rows or ():
        if row.status != "observed" or not row.lane_id:
            continue
        bucket = tokens_by_lane.setdefault(row.lane_id, {})
        bucket[row.scope] = bucket.get(row.scope, 0) + row.input_tokens + row.output_tokens

    cohorts: dict[str, dict[str, list[LaneRecord]]] = {}
    for ln in lanes:
        for exp_id, variant in (ln.experiments or {}).items():
            cohorts.setdefault(exp_id, {}).setdefault(variant, []).append(ln)

    for exp_id, meta in exp_meta.items():
        if exp_id not in cohorts:
            cohorts[exp_id] = {}
        for var in meta.get("variants") or []:
            vname = str(var.get("name") or "")
            if vname:
                cohorts[exp_id].setdefault(vname, [])

    results: list[dict[str, Any]] = []
    for exp_id in sorted(cohorts.keys()):
        variant_map = cohorts[exp_id]
        variant_rows: dict[str, dict[str, Any]] = {}
        for vname, vlanes in sorted(variant_map.items()):
            total = len(vlanes)
            completed = sum(1 for ln in vlanes if _is_completed_lane(ln))
            failed = sum(1 for ln in vlanes if _is_failed_lane(ln))
            blocked = sum(1 for ln in vlanes if _is_blocked_lane(ln))
            fp_eligible = [ln for ln in vlanes if ln.first_pass_accept is not None]
            fp_rate = (
                round(sum(1 for ln in fp_eligible if ln.first_pass_accept == 1) / len(fp_eligible), 4)
                if fp_eligible
                else None
            )
            avg_rep = round(sum(ln.repair_rounds for ln in vlanes) / total, 4) if total > 0 else None
            lead_times = [
                max(0.0, ln.completed_at - ln.created_at)
                for ln in vlanes
                if _is_completed_lane(ln) and ln.completed_at is not None
            ]
            med_lead = round(statistics.median(lead_times), 3) if lead_times else None
            obs_tokens: dict[str, int] = {}
            for ln in vlanes:
                for sc, cnt in tokens_by_lane.get(ln.lane_id, {}).items():
                    obs_tokens[sc] = obs_tokens.get(sc, 0) + cnt
            variant_rows[vname] = {
                "variant": vname,
                "lanes": total,
                "completed": completed,
                "failed": failed,
                "blocked": blocked,
                "completion_rate": round(completed / total, 4) if total > 0 else None,
                "failure_rate": round(failed / total, 4) if total > 0 else None,
                "first_pass_rate": fp_rate,
                "avg_repair_rounds": avg_rep,
                "median_lead_time_seconds": med_lead,
                "ceo_wakes": sum(ln.ceo_wakes for ln in vlanes),
                "human_escalations": sum(ln.human_escalations for ln in vlanes),
                "observed_tokens_by_scope": obs_tokens,
            }

        control_name = "control" if "control" in variant_rows else None
        if control_name is None and exp_id in exp_meta:
            raw_vars = exp_meta[exp_id].get("variants") or []
            if raw_vars:
                control_name = str(raw_vars[0]["name"])
        control = variant_rows.get(control_name) if control_name else None

        comparisons: list[dict[str, Any]] = []
        for vname, row in variant_rows.items():
            if control is None or vname == control_name:
                continue
            fp_delta = (
                _round_opt(row["first_pass_rate"] - control["first_pass_rate"])
                if row["first_pass_rate"] is not None and control["first_pass_rate"] is not None
                else None
            )
            rep_delta = (
                _round_opt(row["avg_repair_rounds"] - control["avg_repair_rounds"])
                if row["avg_repair_rounds"] is not None and control["avg_repair_rounds"] is not None
                else None
            )
            fail_delta = (
                _round_opt(row["failure_rate"] - control["failure_rate"])
                if row["failure_rate"] is not None and control["failure_rate"] is not None
                else None
            )
            lead_pct: float | None = None
            if (
                row["median_lead_time_seconds"] is not None
                and control["median_lead_time_seconds"] is not None
                and control["median_lead_time_seconds"] > 0
            ):
                lead_pct = round(
                    ((row["median_lead_time_seconds"] - control["median_lead_time_seconds"])
                    / control["median_lead_time_seconds"]) * 100.0,
                    2,
                )
            readiness = (
                "ready"
                if control["lanes"] >= min_samples and row["lanes"] >= min_samples
                else "insufficient_sample"
            )
            comparisons.append(
                {
                    "control": control_name,
                    "treatment": vname,
                    "readiness": readiness,
                    "min_samples": min_samples,
                    "first_pass_delta": fp_delta,
                    "repair_rounds_delta": rep_delta,
                    "failure_rate_delta": fail_delta,
                    "lead_time_delta_pct": lead_pct,
                }
            )

        results.append(
            {
                "experiment_id": exp_id,
                "dimension": exp_meta.get(exp_id, {}).get("dimension"),
                "variants": list(variant_rows.values()),
                "comparisons": comparisons,
            }
        )
    return results
