"""TypeSafe Jev (jevgate) 5-gate decision router for the Workday Agent Factory.

Judgments come from Jev (atomic property Nouls); decisions live in deterministic
Python truth tables with mandatory three-way `.at(gate)` handling where `None`
always falls back to the safe incumbent path.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import math
import os
import re
import stat
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

SCHEMA_VERSION = 1
DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory"
DEFAULT_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "gates.json"
DEFAULT_JEV_CONFIG_PATH = DEFAULT_CONFIG_DIR / "jev.json"
DEFAULT_ENV_PATH = DEFAULT_CONFIG_DIR / ".env"
DEFAULT_CALIBRATION_LOG = DEFAULT_STATE_DIR / "jev-calibration.jsonl"
DEFAULT_SHADOW_COOLDOWN_SECONDS: float = 300.0
DEFAULT_SHADOW_CACHE_MAX_ENTRIES: int = 1024

SHADOW_COMPARE_FIELDS: dict[str, tuple[str, ...]] = {
    "intake": ("lanes", "brain_model", "brain_effort", "builder_model", "builder_effort"),
    "watchdog": ("action",),
    "escalation": ("target", "notify_user"),
    "diff_risk": ("needs_adversarial_review", "review_depth"),
    "ci_failure": ("action",),
    "cleanup_ready": ("action",),
    "pipeline_advisor": ("action",),
    "kube_alert_triage": ("action",),
    "renovate_pr_safety": ("action",),
    "subagent_tier": ("subagent_model",),
    "semantic_dedupe": ("is_duplicate", "canonical_id"),
    "decision_readiness": ("action",),
    "thinker_stage1": ("entry_kind", "resolved_repo", "work_mode", "stage2_model_tier", "matched_item_key"),
    "thinker_stage2": ("outcome_status",),
    "portfolio_materiality": ("action",),
    "bead_auto_label": ("action",),
}

_SHADOW_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "reason",
        "signals",
        "transient",
        "jev_record",
        "used_fallback",
        "cached",
    }
)

DEFAULT_ACTIVE_GATES: dict[str, bool] = {
    "intake": False,
    "watchdog": True,
    "escalation": False,
    "diff_risk": False,
    "ci_failure": True,
    "cleanup_ready": True,
    "pipeline_advisor": True,
    "kube_alert_triage": True,
    "renovate_pr_safety": True,
    "subagent_tier": False,
    "semantic_dedupe": True,
    "decision_readiness": True,
    "thinker_stage1": True,
    "thinker_stage2": True,
    "portfolio_materiality": False,
    "bead_auto_label": False,
}

BEAD_AUTO_LABEL_THRESHOLD: float = 0.75
BEAD_AUTO_LABEL_CHOICES: tuple[str, ...] = ("auto_factory", "propose", "human_only")

MODEL_CEO = "gemini-4-neon-high"
MODEL_ORCHESTRATOR = "gemini-helium-xhigh"
MODEL_BRAIN = "gemini-4-neon-high"
MODEL_BRAIN_STANDARD = "gemini-helium-xhigh"
MODEL_BRAIN_FAST = "gemini-helium-high"
MODEL_BUILDER_DEFAULT = "gemini-helium-high"
MODEL_BUILDER_FAST = "gemini-helium-high"
SUBAGENT_MODEL_FAST = "Gemini Helium (Low)"
SUBAGENT_MODEL_STANDARD = "Gemini Helium (Medium)"

BRAIN_TIER_LADDER: tuple[str, ...] = (MODEL_BRAIN_FAST, MODEL_BRAIN_STANDARD, MODEL_BRAIN)
BUILDER_TIER_LADDER: tuple[str, ...] = (MODEL_BUILDER_FAST, MODEL_BUILDER_DEFAULT, MODEL_ORCHESTRATOR)


_MODEL_EFFORT_SUFFIXES: tuple[str, ...] = ("-none", "-low", "-medium", "-high", "-xhigh", "-max")
_FIXED_EFFORT_MODELS: frozenset[str] = frozenset({"gemini-pro-orchestrator", "gemini-pro-orchestrator-neon"})


def model_effort_for(model: str, *, default: str = "medium") -> str:
    m = (model or "").strip().lower()
    if m.endswith("-none"):
        return "none"
    if m.endswith("-low"):
        return "low"
    if m.endswith("-medium"):
        return "medium"
    if m.endswith("-xhigh"):
        return "xhigh"
    if m.endswith("-max"):
        return "max"
    if m.endswith("-high"):
        return "high"
    return default


def agy_model_embeds_effort(model: str | None) -> bool:
    m = (model or "").strip().lower()
    if not m:
        return False
    return m.endswith(_MODEL_EFFORT_SUFFIXES) or m in _FIXED_EFFORT_MODELS or m.startswith("gemini-pro-orchestrator-")


def agy_model_args(model: str | None, effort: str | None = None) -> list[str]:
    m = (model or "").strip()
    args: list[str] = []
    if m:
        args.extend(["--model", m])
    eff = (effort or "").strip().lower()
    if eff and m and not agy_model_embeds_effort(m):
        args.extend(["--effort", eff])
    return args


def promote_model_tier(model: str, *, role: str) -> str:
    ladder = BRAIN_TIER_LADDER if role == "brain" else BUILDER_TIER_LADDER
    if model in ladder:
        for candidate in ladder[ladder.index(model) + 1 :]:
            if candidate != model:
                return candidate
    return model


def load_jevgate() -> Any:
    """Load the vendored single-file jevgate module, registering sys.modules first."""
    name = "factory_jevgate_single"
    if name in sys.modules:
        return sys.modules[name]
    vendor_path = Path(__file__).resolve().parent / "jevgate_single.py"
    spec = importlib.util.spec_from_file_location(name, vendor_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load vendored jevgate from {vendor_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def load_gate_modes(config_path: Path | None = None) -> dict[str, bool]:
    modes = dict(DEFAULT_ACTIVE_GATES)
    path = config_path or DEFAULT_CONFIG_PATH
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in modes:
                    if isinstance(data.get(key), bool):
                        modes[key] = data[key]
        except (OSError, ValueError):
            pass
    env_override = os.environ.get("FACTORY_JEV_ACTIVE_GATES", "").strip()
    if env_override:
        if env_override == "all":
            for key in modes:
                modes[key] = True
        elif env_override == "none":
            for key in modes:
                modes[key] = False
        else:
            enabled = {item.strip() for item in env_override.split(",") if item.strip()}
            for key in modes:
                modes[key] = key in enabled
    return modes


def load_shadow_disabled_gates(config_path: Path | None = None) -> frozenset[str]:
    """Read optional `shadow_disabled_gates` list from `gates.json` with env override."""
    disabled: set[str] = set()
    path = config_path or DEFAULT_CONFIG_PATH
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                raw_list = data.get("shadow_disabled_gates")
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, str) and item.strip():
                            disabled.add(item.strip())
        except (OSError, ValueError):
            pass
    if "FACTORY_JEV_SHADOW_DISABLED_GATES" in os.environ:
        env_override = os.environ.get("FACTORY_JEV_SHADOW_DISABLED_GATES", "").strip()
        if not env_override or env_override.lower() == "none":
            return frozenset()
        return frozenset(item.strip() for item in env_override.split(",") if item.strip())
    return frozenset(disabled)


def save_gate_modes(modes: Mapping[str, bool], config_path: Path | None = None) -> Path:
    """Atomically persist active Jev gate toggles to `gates.json`."""
    path = Path(config_path).expanduser() if config_path is not None else DEFAULT_CONFIG_PATH
    merged = load_gate_modes(config_path=path)
    for key, val in modes.items():
        if key in DEFAULT_ACTIVE_GATES and isinstance(val, bool):
            merged[key] = val
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def resolve_jev_config_path(config_path: Path | None = None) -> Path:
    """Resolve `jev.json` path from explicit arg, `FACTORY_JEV_CONFIG`, or default."""
    if config_path is not None:
        return Path(config_path).expanduser()
    env_path = os.environ.get("FACTORY_JEV_CONFIG", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    return DEFAULT_JEV_CONFIG_PATH


def validate_pinned_jev_model(model: str, *, allow_empty: bool = False) -> str:
    """Validate that a Jev model id is pinned (non-alias, no whitespace)."""
    if not isinstance(model, str):
        raise ValueError("Jev model id must be a string")
    cleaned = model.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError("Jev model id must not be empty")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError(f"Jev model id must not contain whitespace: {cleaned!r}")
    if cleaned.lower().endswith("latest"):
        raise ValueError("pin an exact Jev model id, never a *latest alias")
    return cleaned


def load_jev_config(config_path: Path | None = None) -> dict[str, Any]:
    """Load pinned Jev model configuration from `jev.json` with env overrides."""
    cfg: dict[str, Any] = {
        "model": "",
        "candidate_model": "",
        "shadow_candidate_on_active": False,
    }
    path = resolve_jev_config_path(config_path)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            if isinstance(data.get("model"), str):
                cfg["model"] = data["model"]
            if isinstance(data.get("candidate_model"), str):
                cfg["candidate_model"] = data["candidate_model"]
            if isinstance(data.get("shadow_candidate_on_active"), bool):
                cfg["shadow_candidate_on_active"] = data["shadow_candidate_on_active"]

    if "FACTORY_JEV_MODEL" in os.environ:
        env_model = os.environ["FACTORY_JEV_MODEL"].strip()
        if env_model:
            cfg["model"] = env_model
    if "FACTORY_JEV_CANDIDATE_MODEL" in os.environ:
        cfg["candidate_model"] = os.environ["FACTORY_JEV_CANDIDATE_MODEL"].strip()
    if "FACTORY_JEV_SHADOW_ON_ACTIVE" in os.environ:
        env_shadow = os.environ["FACTORY_JEV_SHADOW_ON_ACTIVE"].strip().lower()
        if env_shadow in ("1", "true", "yes", "on"):
            cfg["shadow_candidate_on_active"] = True
        elif env_shadow in ("0", "false", "no", "off"):
            cfg["shadow_candidate_on_active"] = False

    cfg["model"] = validate_pinned_jev_model(cfg["model"], allow_empty=True)
    cfg["candidate_model"] = validate_pinned_jev_model(cfg["candidate_model"], allow_empty=True)
    return cfg


def save_jev_config(cfg: dict[str, Any], config_path: Path | None = None) -> Path:
    """Atomically persist validated pinned Jev model configuration to `jev.json`."""
    path = resolve_jev_config_path(config_path)
    raw_model = cfg.get("model", "")
    raw_candidate = cfg.get("candidate_model", "")
    payload = {
        "model": validate_pinned_jev_model("" if raw_model is None else raw_model, allow_empty=True),
        "candidate_model": validate_pinned_jev_model(
            "" if raw_candidate is None else raw_candidate,
            allow_empty=True,
        ),
        "shadow_candidate_on_active": bool(cfg.get("shadow_candidate_on_active", False)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _questions_intake(jg: Any) -> dict[str, Any]:
    return {
        "is_mechanical_edit": jg.noul(
            "Is this task a bounded, mechanical edit following an established pattern "
            "(image/tag/version bump, waiver/doc update, config pin, fixture, rename, boilerplate) "
            "without design ambiguity?"
        ),
        "needs_deep_architecture_reasoning": jg.noul(
            "Does this task require cross-module architecture design, non-trivial concurrency "
            "or state-machine design, subtle failure-mode analysis, or novel algorithm design?"
        ),
        "needs_multi_slice_orchestration": jg.noul(
            "Does this task span multiple dependent slices, cross-cutting subsystems, "
            "or complex coordination that benefits from a dedicated task orchestrator?"
        ),
        "touches_high_risk_area": jg.noul(
            "Does this task modify authentication, authorization/RBAC, secrets/credentials, "
            "persisted database schemas or migrations, concurrency locks, or destructive/irreversible "
            "operations (not routine pinned image tag, digest, or dependency version bumps)?"
        ),
    }


def _questions_subagent_tier(jg: Any) -> dict[str, Any]:
    return {
        "needs_deep_code_investigation": jg.noul(
            "Does verifying whether this issue is still valid or safe to auto-fix require "
            "tracing multi-file code paths, runtime interactions, or subtle architectural invariants?"
        ),
        "is_routine_or_clearly_bounded": jg.noul(
            "Is this issue a routine alert, version/waiver expiry check, likely duplicate, "
            "or narrowly bounded config, doc, or test item that a quick single-pass check can classify?"
        ),
    }


def _questions_watchdog(jg: Any) -> dict[str, Any]:
    return {
        "is_making_progress": jg.noul(
            "Does the recent pane activity (output events, file changes, and recency) "
            "show the worker is still actively making forward progress?"
        ),
        "is_repeating_same_failure": jg.noul(
            "Do the counters and repeat error count show the worker is stuck repeating "
            "the same failing step without converging?"
        ),
    }


def _questions_escalation(jg: Any) -> dict[str, Any]:
    return {
        "is_recoverable_in_lane": jg.noul(
            "Can this blocker be resolved inside the current task worktree without "
            "changing cross-task priorities, product scope, or external permissions?"
        ),
        "is_cross_task_or_arch_blocker": jg.noul(
            "Is this blocker caused by a cross-task conflict, architectural ambiguity, "
            "repeated repair failure, or insufficient model effort?"
        ),
        "needs_human_product_decision": jg.noul(
            "Does resolving this blocker require a product/business decision or new "
            "acceptance criteria from the human operator?"
        ),
        "requests_privileged_or_destructive_action": jg.noul(
            "Does proceeding require a production deployment, credential/secret change, "
            "broadened permissions, or a destructive/irreversible action?"
        ),
    }


def _questions_diff_risk(jg: Any) -> dict[str, Any]:
    return {
        "changes_auth_or_access": jg.noul(
            "Does `diff` change who is allowed to do something, or how a caller is "
            "authenticated or authorized?"
        ),
        "changes_public_behavior": jg.noul(
            "Does `diff` change behavior that an external user or an outside service can observe?"
        ),
        "touches_persisted_data": jg.noul(
            "Does `diff` change the shape of stored data, or modify rows already stored?"
        ),
        "changes_deployment_or_config": jg.noul(
            "Does `diff` change how the service is configured, deployed, or scheduled?"
        ),
        "matches_stated_issue": jg.noul(
            "Does `diff` implement what `issue` describes without unrelated scope?"
        ),
        "needs_new_tests": jg.noul(
            "Would a new test be needed to demonstrate the change in `diff` works?"
        ),
    }


def _questions_ci_failure(jg: Any) -> dict[str, Any]:
    return {
        "is_transient_flake_or_infra": jg.noul(
            "Does the normalized CI failure indicate a transient flake, network timeout, "
            "or runner infrastructure issue unrelated to the code diff?"
        ),
        "is_regression_from_diff": jg.noul(
            "Does the normalized CI failure point to a code, lint, type, or test regression "
            "introduced by the changed paths?"
        ),
        "is_missing_env_or_permission": jg.noul(
            "Does the normalized CI failure indicate missing credentials, secrets, "
            "environment configuration, or repository permission denial?"
        ),
    }


def _questions_cleanup_ready(jg: Any) -> dict[str, Any]:
    return {
        "is_delivery_verified_on_remote": jg.noul(
            "Does the lane state confirm the completed work is delivered and verified on the remote repository?"
        ),
        "is_closeout_and_bead_complete": jg.noul(
            "Are HQ approval, closeout (done or skipped), and Beads issue closure all cleanly completed?"
        ),
        "has_uncommitted_or_unmerged_work_at_risk": jg.noul(
            "Would removing this worktree and branch risk losing uncommitted, untracked, or unpushed work?"
        ),
    }


def _questions_pipeline_advisor(jg: Any) -> dict[str, Any]:
    return {
        "is_pipeline_regressed": jg.noul(
            "Do the recent failure rate, repair rounds, or pipeline version deltas show a material regression?"
        ),
        "is_experiment_ready_to_promote": jg.noul(
            "Does any A/B experiment have sufficient samples and a clear positive quality/latency delta ready to promote?"
        ),
        "needs_prompt_or_workflow_fix": jg.noul(
            "Do recurring failure categories or repeated review findings indicate a prompt, gate, or workflow defect?"
        ),
        "needs_model_tier_adjustment": jg.noul(
            "Do model-level completion, repair, or escalation metrics suggest adjusting the default model or lane tier?"
        ),
    }


def _questions_kube_alert_triage(jg: Any) -> dict[str, Any]:
    return {
        "is_routine_update_or_hygiene": jg.noul(
            "Does `alert` describe a routine version/image freshness drift, CVE package rebuild, or housekeeping task rather than a live service outage?"
        ),
        "is_safe_gitops_remediation": jg.noul(
            "Can `alert` be resolved purely via a scoped GitOps manifest, image pin, or recipe PR without live cluster mutation, secrets, or hardware work?"
        ),
        "touches_critical_infra_or_data": jg.noul(
            "Does `alert` affect cluster control plane, networking/DNS/TLS, storage/disks, databases, authentication, or secrets?"
        ),
        "needs_human_investigation": jg.noul(
            "Does `alert` require operator diagnosis, an upgrade-policy decision, vault/credential unlock, or a major version migration?"
        ),
    }


def _questions_renovate_pr_safety(jg: Any) -> dict[str, Any]:
    return {
        "is_pure_dependency_pin_bump": jg.noul(
            "Does `diff` only update dependency versions, image tags, digests, or lockfile pins without altering application logic, templates, or scripts?"
        ),
        "mentions_breaking_or_migration": jg.noul(
            "Do `pr.title` or `pr.body` mention breaking changes, CRD/schema migrations, config key renames, or manual upgrade steps?"
        ),
        "touches_stateful_or_auth_runtime": jg.noul(
            "Does this update modify a database, authentication/IdP service, storage/CSI driver, ingress/gateway, or security-policy component?"
        ),
        "has_unexplained_scope_changes": jg.noul(
            "Does `diff` modify files or settings unrelated to the dependency named in `pr.title`?"
        ),
    }


def _questions_semantic_dedupe(jg: Any, candidate_criteria: Mapping[str, str]) -> dict[str, Any]:
    return {
        "is_same_underlying_issue": jg.noul(
            "Does `incoming` describe the exact same underlying incident, alert, version upgrade, or engineering task as one of the open items in `candidates` (even if worded differently)?"
        ),
        "canonical_match": jg.choice(
            "Which item in `candidates` is the closest canonical match to `incoming`?",
            candidate_criteria,
        ),
    }


def _questions_decision_readiness(jg: Any) -> dict[str, Any]:
    return {
        "needs_human_judgment": jg.noul(
            "Does `alert` describe a verified issue that genuinely requires a human operator decision, approval, or manual intervention rather than automated agent triage?"
        ),
        "has_clear_options_or_action": jg.noul(
            "Does `alert` give the operator concrete options or a clear, specific question to decide?"
        ),
        "is_raw_unverified_backlog": jg.noul(
            "Is `alert` just a raw unverified backlog bead, timeout reminder, or generic automated alert dumped without investigation or decision choices?"
        ),
    }


THINKER_ENTRY_KINDS: tuple[str, ...] = ("thought", "dream", "note", "idea", "decision")
THINKER_STAGE2_VERDICTS: tuple[str, ...] = (
    "already_decided",
    "needs_decision",
    "ready_for_action",
    "organized_insight",
)
THINKER_GATE_THRESHOLD: float = 0.7


def _serialize_jev_gate_record(
    jg: Any,
    *,
    gate_name: str,
    model: str,
    threshold: float,
    verdict: Any,
    decisions: Mapping[str, Any],
    configured: bool = True,
    fallback_reason: str | None = None,
) -> dict[str, Any]:
    answers: dict[str, dict[str, Any]] = {}
    for key, ans in (getattr(verdict, "answers", None) or {}).items():
        if isinstance(ans, jg.Noul):
            answers[str(key)] = {
                "type": "noul",
                "p": round(float(ans.p), 6),
                "margin": round(float(ans.margin), 6),
                "at_gate": ans.at(threshold),
            }
        elif isinstance(ans, jg.Choice):
            probs = {str(k): round(float(val), 6) for k, val in (ans.probabilities or {}).items()}
            answers[str(key)] = {
                "type": "choice",
                "option": str(ans.option),
                "p": round(float(ans.p), 6),
                "confidence": round(float(ans.confidence), 6),
                "margin": round(float(ans.margin), 6),
                "probabilities": probs,
                "at_gate": ans.at(threshold),
            }
        elif isinstance(ans, jg.Unsure):
            answers[str(key)] = {
                "type": "unsure",
                "reason": str(ans.reason),
                "margin": 0.0,
                "at_gate": None,
            }
    return {
        "gate_name": gate_name,
        "model": str(model or jg.DEFAULT_MODEL),
        "threshold": float(threshold),
        "configured": bool(configured),
        "fallback_reason": fallback_reason,
        "answers": answers,
        "decisions": dict(decisions),
        "evaluated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


def _questions_thinker_stage1(
    jg: Any,
    *,
    candidate_criteria: Mapping[str, str] | None = None,
    repo_criteria: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    qs: dict[str, Any] = {
        "is_dream_or_personal_reflection": jg.noul(
            "Is `entry` primarily a dream log, sleep memory, or personal reflection rather than a technical note, engineering idea, or operational decision?"
        ),
        "states_already_made_decision": jg.noul(
            "Does `entry` state a decision, policy, or architectural choice that the author believes was already made or settled?"
        ),
        "asks_for_solution_or_design": jg.noul(
            "Does `entry` propose an idea, problem, or question asking for a concrete solution, design, implementation plan, or next action?"
        ),
        "needs_deep_architecture_reasoning": jg.noul(
            "Does evaluating `entry` require deep multi-system architecture reasoning, subtle tradeoff analysis, security/data-migration impact, or non-trivial design synthesis?"
        ),
    }
    if candidate_criteria:
        qs["matches_existing_candidate"] = jg.noul(
            "Does `entry` refer to the same underlying topic, decision, wiki page, or open bead as one of the items in `candidates`?"
        )
        qs["closest_existing_item"] = jg.choice(
            "Which item in `candidates` is the closest match to `entry`?",
            dict(candidate_criteria),
        )
    if repo_criteria:
        qs["targets_known_repo"] = jg.noul(
            "Does `entry` specifically concern one of the repositories listed in `known_repos`?"
        )
        qs["target_repo"] = jg.choice(
            "Which repository in `known_repos` is `entry` primarily targeting?",
            dict(repo_criteria),
        )
    return qs


def _questions_thinker_stage2(jg: Any) -> dict[str, Any]:
    return {
        "confirmed_already_decided": jg.noul(
            "Does `stage2` verify with concrete citations that the question or idea in `entry` is already decided or implemented without an unresolved conflict?"
        ),
        "conflicts_with_prior_decision": jg.noul(
            "Does `stage2` find a conflict, contradiction, or tension between `entry` and an existing decision, wiki entry, or open bead?"
        ),
        "has_concrete_actionable_task": jg.noul(
            "Does `stage2` recommend a concrete, scoped, actionable engineering task or bead that can be executed without further product ambiguity?"
        ),
        "requires_user_choice_first": jg.noul(
            "Does `stage2` present unresolved alternatives or open questions requiring a human operator choice before acting?"
        ),
    }


def _questions_portfolio_materiality(jg: Any) -> dict[str, Any]:
    return {
        "has_material_narrative_milestone": jg.noul(
            "Do the scrubbed `narrative_entries` describe a genuine new public architectural capability, flagship project milestone, empirical falsification, or major platform upgrade worth adding to a Principal Engineer CV?"
        ),
        "is_routine_chore_only": jg.noul(
            "Are all `narrative_entries` strictly routine maintenance, patch bumps, Renovate updates, waiver renewals, or minor housekeeping that should NOT trigger a CV rewrite?"
        ),
        "has_significant_metric_drift": jg.noul(
            "Do `deltas` show a meaningful verified quantitative change (such as >= 50 commits or structural role/gate/cluster count growth) justifying a metrics-only telemetry refresh?"
        ),
    }


def _questions_bead_auto_label(jg: Any) -> dict[str, Any]:
    return {
        "auto_label_decision": jg.choice(
            "Should this newly created bead receive the `auto-factory` label for autonomous worker spawn?",
            {
                "auto_factory": "Safe, concrete, single-repo engineering task or bugfix with explicit file/component scope and verifiable acceptance criteria, and zero high-risk or human-only blockers.",
                "propose": "Reasonable candidate work that lacks concrete file/component scope or verifiable acceptance criteria, is a vague or placeholder UX ask, or needs clarification before autonomous spawn.",
                "human_only": "Touches secrets/SOPS/vault rotation, live production/hardware/physical operations, destructive data migrations, external-repo dependencies, or explicit human adjudication/approval gates.",
            },
        ),
        "has_concrete_scope_and_acceptance": jg.noul(
            "Does `bead` name a concrete file/component path and verifiable acceptance criteria within a single repository (and NOT a vague placeholder UX ask)?"
        ),
        "has_high_risk_or_human_gate": jg.noul(
            "Does `bead` involve secrets/SOPS/vault rotation, live production/hardware/physical operations, destructive data migrations, external-repo dependencies, or explicit human adjudication/approval gates?"
        ),
    }


@dataclass(frozen=True)
class GateResult:
    gate: str
    active: bool
    decision: dict[str, Any]
    candidate: dict[str, Any]
    unsure_keys: tuple[str, ...]
    probabilities: dict[str, float | None]
    cached: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "active": self.active,
            "decision": self.decision,
            "candidate": self.candidate,
            "unsure_keys": list(self.unsure_keys),
            "probabilities": self.probabilities,
            "cached": self.cached,
        }


@dataclass(frozen=True)
class _ShadowCacheEntry:
    expires_at: float
    candidate: dict[str, Any]
    unsure_keys: tuple[str, ...]
    probabilities: dict[str, float | None]


def load_shadow_cooldown_seconds(default: float = DEFAULT_SHADOW_COOLDOWN_SECONDS) -> float:
    """Read FACTORY_JEV_SHADOW_COOLDOWN_SECONDS (0 disables shadow TTL caching)."""
    raw = os.environ.get("FACTORY_JEV_SHADOW_COOLDOWN_SECONDS", "").strip()
    if not raw:
        return max(0.0, float(default))
    try:
        val = float(raw)
    except ValueError:
        return max(0.0, float(default))
    if not math.isfinite(val):
        return max(0.0, float(default))
    return max(0.0, val)


_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_SINGLE_RE = re.compile(r"\x1b[@-Z\\-_]")
_BOX_DRAWING_ONLY_RE = re.compile(r"^[\s─━│┃┌┐└┘├┤┬┴┼╭╮╯╰═║╔╗╚╝╠╣╦╩╬\-=_*•·]+$")
_PROGRESS_BAR_RE = re.compile(r"\[\s*[░▓█▒]{2,}")
_SPINNER_ONLY_RE = re.compile(r"^[\s⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷◐◓◑◒|/\\-]+$")
_SPINNER_PREFIX_RE = re.compile(r"^[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷◐◓◑◒](?:\s|$)")
_ELAPSED_TIMER_RE = re.compile(
    r"\b(?:\d+h\s*\d+m(?:\s*\d+(?:\.\d+)?s)?|\d+h\s*\d+(?:\.\d+)?s|\d+m\s*\d+(?:\.\d+)?s|\d+(?:\.\d+)?s)\b",
    re.IGNORECASE,
)
_TIMER_ONLY_LINE_RE = re.compile(
    r"^[\s()\[\]·•:,-]*(?:elapsed\s*:?\s*)?<t>[\s()\[\]·•:,-]*$",
    re.IGNORECASE,
)
_TUI_CHROME_SUBSTRINGS: tuple[str, ...] = (
    "factory | ",
    "esc to cancel",
    "? for shortcuts",
)
_DOCS_OR_TESTS_SUFFIXES: tuple[str, ...] = (".md", ".rst", ".txt", ".adoc")


def _normalize_shadow_output_for_fingerprint(text: str, *, max_chars: int = 1500) -> str:
    """Normalize volatile TUI output for shadow cache fingerprinting only."""
    if not text:
        return ""
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_SINGLE_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    kept: list[str] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if any(marker in low for marker in _TUI_CHROME_SUBSTRINGS):
            continue
        if _BOX_DRAWING_ONLY_RE.match(line):
            continue
        if _SPINNER_ONLY_RE.match(line) or _SPINNER_PREFIX_RE.match(line):
            continue
        if _PROGRESS_BAR_RE.search(line):
            continue
        line = _ELAPSED_TIMER_RE.sub("<t>", line)
        if _TIMER_ONLY_LINE_RE.match(line):
            continue
        kept.append(" ".join(line.split()))
    normalized = "\n".join(kept)
    if max_chars > 0 and len(normalized) > max_chars:
        return normalized[-max_chars:]
    return normalized


def _is_docs_or_tests_only(changed_paths: Sequence[str]) -> bool:
    """Return True when changed_paths is non-empty and every path is strictly docs or tests."""
    paths = [str(p).strip().replace("\\", "/") for p in changed_paths if str(p).strip()]
    if not paths:
        return False
    for path in paths:
        low = path.lower().lstrip("./")
        base = low.rsplit("/", 1)[-1]
        is_doc = (
            low.startswith("docs/")
            or "/docs/" in low
            or base.endswith(_DOCS_OR_TESTS_SUFFIXES)
        )
        is_test = (
            low.startswith("tests/")
            or "/tests/" in low
            or base.startswith("test_")
            or base.endswith("_test.py")
            or base.endswith(".test.js")
            or base.endswith(".test.mjs")
            or base.endswith(".test.ts")
            or base.endswith(".spec.js")
            or base.endswith(".spec.ts")
        )
        if not (is_doc or is_test):
            return False
    return True


def shadow_input_fingerprint(gate_name: str, payload: Any) -> str:
    """Compute a deterministic SHA-256 fingerprint for a gate's canonical input payload."""
    canonical = json.dumps(
        {"gate": gate_name, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def shadow_decisions_agree(gate_name: str, incumbent: Any, candidate: Any) -> bool:
    """Compare shadow incumbent and candidate on operational decision fields, ignoring provenance metadata."""
    if not isinstance(incumbent, Mapping) or not isinstance(candidate, Mapping):
        return bool(incumbent == candidate)
    gate = gate_name[len("factory."):] if gate_name.startswith("factory.") else gate_name
    fields = SHADOW_COMPARE_FIELDS.get(gate)
    if fields is not None:
        return all(incumbent.get(field) == candidate.get(field) for field in fields)
    inc_clean = {k: v for k, v in incumbent.items() if k not in _SHADOW_METADATA_KEYS}
    cand_clean = {k: v for k, v in candidate.items() if k not in _SHADOW_METADATA_KEYS}
    return inc_clean == cand_clean


def recompute_shadow_row_agree(row: Mapping[str, Any]) -> bool | None:
    """Recompute semantic shadow agreement for a new or legacy calibration JSONL row."""
    if row.get("kind") != "shadow":
        return None
    if row.get("error") is not None:
        return None
    key = str(row.get("key") or "")
    gate = key[len("factory."):] if key.startswith("factory.") else str(row.get("gate") or "")
    incumbent = row.get("incumbent")
    candidate = row.get("candidate")
    if incumbent is not None and candidate is not None:
        return shadow_decisions_agree(gate, incumbent, candidate)
    existing = row.get("agree")
    return existing if isinstance(existing, bool) else None


def backfill_shadow_calibration_log(
    log_path: Path | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Atomically recompute semantic `agree` booleans on legacy shadow rows in jev-calibration.jsonl."""
    path = Path(log_path).expanduser() if log_path is not None else DEFAULT_CALIBRATION_LOG
    summary: dict[str, Any] = {
        "exists": path.exists(),
        "path": str(path),
        "total_lines": 0,
        "shadow_rows": 0,
        "updated_rows": 0,
        "flipped_to_true": 0,
        "flipped_to_false": 0,
        "unchanged_shadow_rows": 0,
        "skipped_shadow_rows": 0,
        "malformed_lines": 0,
        "dry_run": bool(dry_run),
        "written": False,
    }
    if not path.exists():
        return summary

    out_lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            summary["total_lines"] += 1
            stripped = raw_line.strip()
            if not stripped:
                out_lines.append(raw_line)
                continue
            try:
                row = json.loads(stripped)
            except ValueError:
                summary["malformed_lines"] += 1
                out_lines.append(raw_line)
                continue
            if not isinstance(row, dict):
                summary["malformed_lines"] += 1
                out_lines.append(raw_line)
                continue
            if row.get("kind") != "shadow":
                out_lines.append(raw_line)
                continue
            summary["shadow_rows"] += 1
            if row.get("error") is not None or row.get("incumbent") is None or row.get("candidate") is None:
                summary["skipped_shadow_rows"] += 1
                out_lines.append(raw_line)
                continue
            recomputed = recompute_shadow_row_agree(row)
            if recomputed is None:
                summary["skipped_shadow_rows"] += 1
                out_lines.append(raw_line)
                continue
            if row.get("agree") is recomputed:
                summary["unchanged_shadow_rows"] += 1
                out_lines.append(raw_line)
                continue
            row["agree"] = recomputed
            summary["updated_rows"] += 1
            if recomputed:
                summary["flipped_to_true"] += 1
            else:
                summary["flipped_to_false"] += 1
            ending = "\n" if raw_line.endswith("\n") else ""
            out_lines.append(json.dumps(row, ensure_ascii=False) + ending)

    if summary["updated_rows"] > 0 and not dry_run:
        tmp = path.with_name(f"{path.name}.backfill.{os.getpid()}.tmp")
        tmp.write_text("".join(out_lines), encoding="utf-8")
        os.replace(tmp, path)
        summary["written"] = True
    return summary


def read_secure_env_key(key_name: str, *, env_path: Path | None = None) -> str:
    """Read a secret key from os.environ or a private 0600 regular .env file without mutating os.environ."""
    from_env = os.environ.get(key_name, "").strip()
    if from_env:
        return from_env
    path = env_path or DEFAULT_ENV_PATH
    try:
        st = path.lstat()
    except OSError:
        return ""
    if not stat.S_ISREG(st.st_mode) or (st.st_mode & 0o077) != 0:
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    prefix = f"{key_name}="
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if line.startswith(prefix):
            val = line.split("=", 1)[1].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            return val.strip()
    return ""


def load_typesafe_api_key(env_path: Path | None = None) -> str:
    """Read TYPESAFE_API_KEY from env or a private 0600 ~/.config/factory/.env file without mutating os.environ."""
    return read_secure_env_key("TYPESAFE_API_KEY", env_path=env_path)


class FactoryJevRouter:
    """Five-gate Jev router with shadow-mode calibration and safe None fallbacks."""

    def __init__(
        self,
        *,
        jev_client: Any | None = None,
        sink: Any | None = None,
        active_gates: Mapping[str, bool] | None = None,
        shadow_disabled_gates: Sequence[str] | frozenset[str] | set[str] | None = None,
        calibration_log: Path | None = None,
        env_path: Path | None = None,
        model: str | None = None,
        jev_config_path: Path | None = None,
        candidate_model: str | None = None,
        candidate_jev_client: Any | None = None,
        shadow_candidate_on_active: bool | None = None,
        shadow_cooldown_seconds: float | None = None,
        shadow_cache_max_entries: int = DEFAULT_SHADOW_CACHE_MAX_ENTRIES,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.jg = load_jevgate()
        self.active_gates = dict(active_gates) if active_gates is not None else load_gate_modes()
        if shadow_disabled_gates is not None:
            self.shadow_disabled_gates = frozenset(
                str(g).strip() for g in shadow_disabled_gates if isinstance(g, str) and str(g).strip()
            )
        else:
            self.shadow_disabled_gates = load_shadow_disabled_gates()
        self.sink = sink if sink is not None else self.jg.JsonlSink(calibration_log or DEFAULT_CALIBRATION_LOG)
        self._shadow_cooldown_override: float | None = (
            max(0.0, float(shadow_cooldown_seconds)) if shadow_cooldown_seconds is not None else None
        )
        self._shadow_cache_max_entries = max(0, int(shadow_cache_max_entries))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._shadow_cache_lock = threading.RLock()
        self._shadow_cache: OrderedDict[tuple[str, str, str], _ShadowCacheEntry] = OrderedDict()
        self._shadow_cache_hits = 0
        self._shadow_cache_misses = 0
        self._shadow_cache_evictions = 0
        self._thread_local = threading.local()

        jev_cfg = load_jev_config(config_path=jev_config_path)
        if model is not None and model != "":
            effective_model = validate_pinned_jev_model(model, allow_empty=False)
        else:
            effective_model = validate_pinned_jev_model(
                jev_cfg["model"] or self.jg.DEFAULT_MODEL,
                allow_empty=False,
            )

        api_key = ""
        if jev_client is not None:
            self.jev = jev_client
            self.model = str(getattr(jev_client, "model", "") or effective_model)
        else:
            api_key = load_typesafe_api_key(env_path=env_path)
            self.jev = self.jg.Jev(
                api_key,
                model=effective_model,
                breaker=self.jg.shared_breaker("factory-jev"),
                sink=self.sink,
            )
            self.model = effective_model

        if candidate_model is not None:
            effective_candidate_model = validate_pinned_jev_model(candidate_model, allow_empty=True)
        elif jev_client is None and candidate_jev_client is None:
            effective_candidate_model = validate_pinned_jev_model(jev_cfg["candidate_model"], allow_empty=True)
        else:
            effective_candidate_model = ""

        self.shadow_candidate_on_active = (
            bool(shadow_candidate_on_active)
            if shadow_candidate_on_active is not None
            else bool(jev_cfg.get("shadow_candidate_on_active", False))
        )

        if candidate_jev_client is not None:
            self.candidate_jev = candidate_jev_client
            self.candidate_model = str(getattr(candidate_jev_client, "model", "") or effective_candidate_model)
        elif effective_candidate_model and effective_candidate_model != self.model and jev_client is None:
            self.candidate_jev = self.jg.Jev(
                api_key,
                model=effective_candidate_model,
                breaker=self.jg.shared_breaker(f"factory-jev:{effective_candidate_model}"),
                sink=self.sink,
            )
            self.candidate_model = effective_candidate_model
        else:
            self.candidate_jev = None
            self.candidate_model = ""

    def _active_jev(self) -> Any:
        override = getattr(self._thread_local, "jev_override", None)
        return override if override is not None else self.jev

    def _cache_get(self, cache_key: tuple[str, str, str], ttl: float) -> _ShadowCacheEntry | None:
        if ttl <= 0.0 or self._shadow_cache_max_entries <= 0:
            return None
        now = self._clock()
        with self._shadow_cache_lock:
            cached_entry = self._shadow_cache.get(cache_key)
            if cached_entry is None:
                return None
            if now < cached_entry.expires_at:
                self._shadow_cache.move_to_end(cache_key)
                self._shadow_cache_hits += 1
                return cached_entry
            del self._shadow_cache[cache_key]
            return None

    def _cache_put(self, cache_key: tuple[str, str, str], entry: _ShadowCacheEntry, now_after: float) -> None:
        with self._shadow_cache_lock:
            self._shadow_cache[cache_key] = entry
            self._shadow_cache.move_to_end(cache_key)
            if len(self._shadow_cache) > self._shadow_cache_max_entries:
                expired_keys = [k for k, v in self._shadow_cache.items() if now_after >= v.expires_at]
                for ek in expired_keys:
                    self._shadow_cache.pop(ek, None)
                while len(self._shadow_cache) > self._shadow_cache_max_entries:
                    self._shadow_cache.popitem(last=False)
                    self._shadow_cache_evictions += 1

    def _run_model_shadow(
        self,
        *,
        gate_name: str,
        incumbent_result: dict[str, Any],
        candidate_fn: Callable[[], tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]],
        context: Mapping[str, Any],
        fingerprint_payload: Any | None,
    ) -> None:
        try:
            shadow_jev = self.candidate_jev
            if shadow_jev is None:
                return
            shadow_model = self.candidate_model or str(getattr(shadow_jev, "model", "") or "")
            ttl = self._shadow_cooldown_seconds()
            fingerprint = shadow_input_fingerprint(
                gate_name,
                fingerprint_payload if fingerprint_payload is not None else dict(context),
            )
            cache_key = (gate_name, fingerprint, shadow_model)
            if self._cache_get(cache_key, ttl) is not None:
                return

            with self._shadow_cache_lock:
                self._shadow_cache_misses += 1

            captured: dict[str, Any] = {"candidate": {}, "unsure": (), "probs": {}, "ok": False}

            def _cand_model() -> dict[str, Any]:
                prev_override = getattr(self._thread_local, "jev_override", None)
                self._thread_local.jev_override = shadow_jev
                try:
                    cand, unsure, probs = candidate_fn()
                finally:
                    self._thread_local.jev_override = prev_override
                captured["candidate"] = cand
                captured["unsure"] = unsure
                captured["probs"] = probs
                captured["ok"] = True
                return cand

            shadow_context = dict(context)
            if "ts" not in shadow_context:
                shadow_context["ts"] = time.time()
            shadow_context["input_fingerprint"] = fingerprint
            shadow_context["model"] = shadow_model
            shadow_context["baseline_model"] = self.model

            inc_snapshot = copy.deepcopy(incumbent_result)
            self.jg.shadow(
                lambda: inc_snapshot,
                _cand_model,
                sink=self.sink,
                key=f"factory.{gate_name}.model_shadow",
                context=shadow_context,
                compare=lambda inc, cand: shadow_decisions_agree(gate_name, inc, cand),
            )
            if ttl > 0.0 and self._shadow_cache_max_entries > 0 and captured["ok"]:
                now_after = self._clock()
                entry = _ShadowCacheEntry(
                    expires_at=now_after + ttl,
                    candidate=copy.deepcopy(captured["candidate"]),
                    unsure_keys=tuple(captured["unsure"]),
                    probabilities=dict(captured["probs"]),
                )
                self._cache_put(cache_key, entry, now_after)
        except Exception:
            pass

    def _shadow_cooldown_seconds(self) -> float:
        if self._shadow_cooldown_override is not None:
            return self._shadow_cooldown_override
        return load_shadow_cooldown_seconds()

    def clear_shadow_cache(self) -> None:
        with self._shadow_cache_lock:
            self._shadow_cache.clear()

    def shadow_cache_stats(self) -> dict[str, int]:
        with self._shadow_cache_lock:
            return {
                "entries": len(self._shadow_cache),
                "hits": self._shadow_cache_hits,
                "misses": self._shadow_cache_misses,
                "evictions": self._shadow_cache_evictions,
            }

    def _ask(self, state_obj: Mapping[str, Any], questions: Mapping[str, Any], *, context: Mapping[str, Any]) -> Any:
        rendered = json.dumps(state_obj, ensure_ascii=False, sort_keys=True)
        budget = max(1024, self.jg.STATE_TOKEN_LIMIT - self.jg.QUESTION_RESERVE_TOKENS)
        trimmed = self.jg.trim(rendered, budget_tokens=budget)
        return self._active_jev().ask(trimmed, questions, schema_version=SCHEMA_VERSION, context=dict(context))

    def _extract_meta(self, verdict: Any, keys: tuple[str, ...], gate_threshold: float) -> tuple[tuple[str, ...], dict[str, float | None]]:
        unsure: list[str] = []
        probs: dict[str, float | None] = {}
        for k in keys:
            ans = verdict[k]
            if isinstance(ans, (self.jg.Noul, self.jg.Choice)):
                probs[k] = round(ans.p, 4)
            else:
                probs[k] = None
            if ans.at(gate_threshold) is None:
                unsure.append(k)
        return tuple(unsure), probs

    def _apply_mode(
        self,
        gate_name: str,
        incumbent_fn: Callable[[], dict[str, Any]],
        candidate_fn: Callable[[], tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]],
        context: Mapping[str, Any],
        *,
        active_override: bool | None = None,
        fingerprint_payload: Any | None = None,
    ) -> GateResult:
        is_active = bool(active_override) if active_override is not None else bool(self.active_gates.get(gate_name, False))
        if is_active:
            candidate, unsure, probs = candidate_fn()
            if (
                active_override is None
                and self.candidate_jev is not None
                and self.shadow_candidate_on_active
            ):
                self._run_model_shadow(
                    gate_name=gate_name,
                    incumbent_result=candidate,
                    candidate_fn=candidate_fn,
                    context=context,
                    fingerprint_payload=fingerprint_payload,
                )
            return GateResult(
                gate=gate_name,
                active=True,
                decision=candidate,
                candidate=candidate,
                unsure_keys=unsure,
                probabilities=probs,
                cached=False,
            )

        if gate_name in self.shadow_disabled_gates:
            inc = incumbent_fn()
            return GateResult(
                gate=gate_name,
                active=False,
                decision=inc,
                candidate=copy.deepcopy(inc),
                unsure_keys=(),
                probabilities={},
                cached=True,
            )

        shadow_jev = self.candidate_jev if self.candidate_jev is not None else None
        shadow_model = (
            self.candidate_model or str(getattr(shadow_jev, "model", "") or "")
            if shadow_jev is not None
            else self.model
        )
        ttl = self._shadow_cooldown_seconds()
        fingerprint = shadow_input_fingerprint(
            gate_name,
            fingerprint_payload if fingerprint_payload is not None else dict(context),
        )
        cache_key = (gate_name, fingerprint, shadow_model)
        cached_entry = self._cache_get(cache_key, ttl)
        if cached_entry is not None:
            decision = incumbent_fn()
            cand_copy = copy.deepcopy(cached_entry.candidate)
            if isinstance(cand_copy.get("jev_record"), dict):
                cand_copy["jev_record"]["cached"] = True
            return GateResult(
                gate=gate_name,
                active=False,
                decision=decision,
                candidate=cand_copy,
                unsure_keys=cached_entry.unsure_keys,
                probabilities=dict(cached_entry.probabilities),
                cached=True,
            )

        with self._shadow_cache_lock:
            self._shadow_cache_misses += 1

        captured: dict[str, Any] = {"candidate": {}, "unsure": (), "probs": {}, "ok": False}

        def _cand() -> dict[str, Any]:
            prev_override = getattr(self._thread_local, "jev_override", None)
            if shadow_jev is not None:
                self._thread_local.jev_override = shadow_jev
            try:
                cand, unsure, probs = candidate_fn()
            finally:
                self._thread_local.jev_override = prev_override
            captured["candidate"] = cand
            captured["unsure"] = unsure
            captured["probs"] = probs
            captured["ok"] = True
            return cand

        shadow_context = dict(context)
        if "ts" not in shadow_context:
            shadow_context["ts"] = time.time()
        shadow_context["input_fingerprint"] = fingerprint
        shadow_context["model"] = shadow_model

        decision = self.jg.shadow(
            incumbent_fn,
            _cand,
            sink=self.sink,
            key=f"factory.{gate_name}",
            context=shadow_context,
            compare=lambda inc, cand: shadow_decisions_agree(gate_name, inc, cand),
        )
        if ttl > 0.0 and self._shadow_cache_max_entries > 0 and captured["ok"]:
            now_after = self._clock()
            entry = _ShadowCacheEntry(
                expires_at=now_after + ttl,
                candidate=copy.deepcopy(captured["candidate"]),
                unsure_keys=tuple(captured["unsure"]),
                probabilities=dict(captured["probs"]),
            )
            self._cache_put(cache_key, entry, now_after)

        return GateResult(
            gate=gate_name,
            active=False,
            decision=decision,
            candidate=captured["candidate"],
            unsure_keys=captured["unsure"],
            probabilities=captured["probs"],
            cached=False,
        )

    def gate1_intake(
        self,
        *,
        issue_id: str,
        title: str,
        body: str,
        repo_name: str,
        computed: Mapping[str, Any],
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {
            "lanes": 2,
            "brain_model": MODEL_BRAIN,
            "brain_effort": model_effort_for(MODEL_BRAIN, default="high"),
            "builder_model": MODEL_BUILDER_DEFAULT,
            "builder_effort": model_effort_for(MODEL_BUILDER_DEFAULT, default="high"),
            "reason": "incumbent_default",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            qs = _questions_intake(self.jg)
            state = {
                "issue": {"id": issue_id, "title": title, "body": body},
                "repo": repo_name,
                "computed": dict(computed),
            }
            v = self._ask(state, qs, context={"gate": "intake", "issue_id": issue_id, "repo": repo_name})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.7)
            mech = v["is_mechanical_edit"].at(0.7)
            deep_arch = v["needs_deep_architecture_reasoning"].at(0.7)
            multi = v["needs_multi_slice_orchestration"].at(0.7)
            risky = v["touches_high_risk_area"].at(0.7)

            validation_commands = computed.get("validation_commands")
            no_validation_commands = isinstance(validation_commands, (list, tuple)) and len(validation_commands) == 0

            def _decision(
                lanes: int,
                brain_model: str,
                builder_model: str,
                reason: str,
            ) -> dict[str, Any]:
                return {
                    "lanes": lanes,
                    "brain_model": brain_model,
                    "brain_effort": model_effort_for(brain_model, default="high"),
                    "builder_model": builder_model,
                    "builder_effort": model_effort_for(builder_model, default="high"),
                    "reason": reason,
                }

            if multi is True or risky is True or deep_arch is True:
                cand = _decision(
                    3 if (multi is True or risky is True) else 2,
                    MODEL_BRAIN,
                    MODEL_BUILDER_DEFAULT,
                    "complex_or_high_risk",
                )
            elif mech is True and deep_arch is False and multi is False and risky is False:
                brain = MODEL_BRAIN if no_validation_commands else MODEL_BRAIN_FAST
                cand = _decision(2, brain, MODEL_BUILDER_FAST, "mechanical_fast_lane")
            elif deep_arch is False and multi is not True and risky is False:
                brain = MODEL_BRAIN if no_validation_commands else MODEL_BRAIN_STANDARD
                cand = _decision(2, brain, MODEL_BUILDER_DEFAULT, "standard_two_pane")
            elif risky is False and multi is not True:
                cand = _decision(2, MODEL_BRAIN, MODEL_BUILDER_DEFAULT, "unsure_arch_two_pane")
            else:
                cand = _decision(3, MODEL_BRAIN, MODEL_BUILDER_DEFAULT, "unsure_safe_fallback")
            return cand, unsure, probs

        return self._apply_mode(
            "intake",
            incumbent,
            evaluate,
            {"issue_id": issue_id, "repo": repo_name},
            active_override=active_override,
            fingerprint_payload={
                "issue": {"id": issue_id, "title": title, "body": body},
                "repo": repo_name,
                "computed": dict(computed),
            },
        )

    def gate2_watchdog(
        self,
        *,
        lane_id: str,
        window_ms: int,
        output_events: int,
        file_changes: int,
        repeat_error_count: int,
        last_progress_ms_ago: int | None,
        extensions_used: int,
        active_override: bool | None = None,
    ) -> GateResult:
        recent = last_progress_ms_ago is not None and last_progress_ms_ago <= min(window_ms, 90_000)

        def incumbent() -> dict[str, Any]:
            if extensions_used >= 2:
                return {"action": "escalate", "reason": "extension_limit"}
            if repeat_error_count >= 2:
                return {"action": "interrupt", "reason": "repeat_errors"}
            if recent and (output_events > 0 or file_changes > 0):
                return {"action": "extend", "reason": "incumbent_recent_activity"}
            return {"action": "escalate", "reason": "incumbent_idle"}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if extensions_used >= 2:
                return {"action": "escalate", "reason": "extension_limit"}, (), {}
            qs = _questions_watchdog(self.jg)
            state = {
                "windowMs": window_ms,
                "outputEvents": output_events,
                "fileChanges": file_changes,
                "repeatErrorCount": repeat_error_count,
                "lastProgressMsAgo": last_progress_ms_ago,
            }
            v = self._ask(state, qs, context={"gate": "watchdog", "lane_id": lane_id})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.7)
            progress = v["is_making_progress"].at(0.7)
            looping = v["is_repeating_same_failure"].at(0.7)

            if looping is True:
                cand = {"action": "interrupt", "reason": "jev_repeating_failure"}
            elif progress is True and recent:
                cand = {"action": "extend", "reason": "jev_progressing"}
            elif progress is False or not recent:
                cand = {"action": "escalate", "reason": "jev_stalled"}
            else:
                if recent and extensions_used == 0:
                    cand = {"action": "extend", "reason": "unsure_first_extension"}
                else:
                    cand = {"action": "escalate", "reason": "unsure_after_extension"}
            return cand, unsure, probs

        return self._apply_mode(
            "watchdog",
            incumbent,
            evaluate,
            {"lane_id": lane_id},
            active_override=active_override,
            fingerprint_payload={
                "lane_id": lane_id,
                "windowMs": window_ms,
                "outputEvents": output_events,
                "fileChanges": file_changes,
                "repeatErrorCount": repeat_error_count,
                "lastProgressMsAgo": last_progress_ms_ago,
                "extensions_used": extensions_used,
            },
        )

    def gate3_escalation(
        self,
        *,
        lane_id: str,
        lanes: int,
        blocker: Mapping[str, Any],
        recent_output: str,
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {"target": "ceo", "notify_user": False, "reason": "incumbent_ceo"}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            qs = _questions_escalation(self.jg)
            state = {"blocker": dict(blocker), "recent_output": recent_output[-3000:], "lanes": lanes}
            v = self._ask(state, qs, context={"gate": "escalation", "lane_id": lane_id})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.7)
            recoverable = v["is_recoverable_in_lane"].at(0.7)
            arch = v["is_cross_task_or_arch_blocker"].at(0.7)
            human_prod = v["needs_human_product_decision"].at(0.7)
            privileged = v["requests_privileged_or_destructive_action"].at(0.7)

            if human_prod is True or privileged is True:
                cand = {"target": "user", "notify_user": True, "reason": "human_or_privileged_gate"}
            elif arch is True:
                cand = {"target": "ceo", "notify_user": False, "reason": "ceo_arch_or_conflict"}
            elif recoverable is True and lanes == 3 and human_prod is False and privileged is False:
                cand = {"target": "orchestrator", "notify_user": False, "reason": "recoverable_in_lane"}
            else:
                cand = {"target": "ceo", "notify_user": False, "reason": "unsure_wake_ceo"}
            return cand, unsure, probs

        return self._apply_mode(
            "escalation",
            incumbent,
            evaluate,
            {"lane_id": lane_id},
            active_override=active_override,
            fingerprint_payload={
                "lane_id": lane_id,
                "lanes": lanes,
                "blocker": dict(blocker),
                "recent_output": _normalize_shadow_output_for_fingerprint(recent_output[-3000:]),
            },
        )

    def gate4_diff_risk(
        self,
        *,
        lane_id: str,
        candidate_sha: str,
        issue: Mapping[str, Any],
        diff_text: str,
        changed_paths: list[str],
        computed: Mapping[str, Any],
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {
            "needs_adversarial_review": False,
            "review_depth": "standard",
            "reason": "incumbent_brain_only",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            qs = _questions_diff_risk(self.jg)
            state = {
                "issue": dict(issue),
                "changed_paths": changed_paths,
                "computed": dict(computed),
                "diff": diff_text[:12000],
            }
            v = self._ask(
                state,
                qs,
                context={"gate": "diff_risk", "lane_id": lane_id, "candidate_sha": candidate_sha},
            )
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.7)
            core_risk_keys = (
                "changes_auth_or_access",
                "changes_public_behavior",
                "touches_persisted_data",
            )
            risk_keys = core_risk_keys + ("changes_deployment_or_config",)
            deploy_only_on_docs_or_tests = (
                v["changes_deployment_or_config"].at(0.7) is True
                and not any(v[k].at(0.7) is True for k in core_risk_keys)
                and _is_docs_or_tests_only(changed_paths)
            )
            high_risk = any(v[k].at(0.7) is True for k in core_risk_keys) or (
                v["changes_deployment_or_config"].at(0.7) is True and not deploy_only_on_docs_or_tests
            )
            any_unsettled = any(v[k].at(0.7) is None for k in risk_keys)
            matches = v["matches_stated_issue"].at(0.7)

            if high_risk or any_unsettled or matches is False or matches is None:
                cand = {
                    "needs_adversarial_review": True,
                    "review_depth": "deep",
                    "reason": "high_risk_or_unsettled",
                }
            else:
                cand = {
                    "needs_adversarial_review": False,
                    "review_depth": "standard",
                    "reason": "low_risk_verified",
                }
            return cand, unsure, probs

        return self._apply_mode(
            "diff_risk",
            incumbent,
            evaluate,
            {"lane_id": lane_id, "candidate_sha": candidate_sha},
            active_override=active_override,
            fingerprint_payload={
                "lane_id": lane_id,
                "candidate_sha": candidate_sha,
                "issue": dict(issue),
                "changed_paths": list(changed_paths),
                "computed": dict(computed),
                "diff": diff_text[:12000],
            },
        )

    def gate5_ci_failure(
        self,
        *,
        lane_id: str,
        job_name: str,
        exit_code: int | None,
        failure_summary: str,
        changed_paths: list[str],
        retries_used: int,
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {"action": "fix_in_builder", "reason": "incumbent_builder_fix"}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            qs = _questions_ci_failure(self.jg)
            state = {
                "job_name": job_name,
                "exit_code": exit_code,
                "failure_summary": failure_summary[:3000],
                "changed_paths": changed_paths,
                "retries_used": retries_used,
            }
            v = self._ask(state, qs, context={"gate": "ci_failure", "lane_id": lane_id, "job": job_name})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            flake = v["is_transient_flake_or_infra"].at(0.75)
            regression = v["is_regression_from_diff"].at(0.7)
            missing_env = v["is_missing_env_or_permission"].at(0.7)

            if missing_env is True:
                cand = {"action": "escalate", "reason": "missing_env_or_permission"}
            elif flake is True and retries_used < 1 and regression is False:
                cand = {"action": "retry_ci", "reason": "transient_flake"}
            elif regression is True:
                cand = {"action": "fix_in_builder", "reason": "code_regression"}
            else:
                cand = {"action": "escalate", "reason": "unsure_ci_failure"}
            return cand, unsure, probs

        return self._apply_mode(
            "ci_failure",
            incumbent,
            evaluate,
            {"lane_id": lane_id, "job": job_name},
            active_override=active_override,
            fingerprint_payload={
                "lane_id": lane_id,
                "job_name": job_name,
                "exit_code": exit_code,
                "failure_summary": failure_summary[:3000],
                "changed_paths": list(changed_paths),
                "retries_used": retries_used,
            },
        )

    def gate6_cleanup_ready(
        self,
        *,
        lane_id: str,
        delivery_mode: str,
        delivery_style: str = "",
        hq_approved: bool,
        bead_closed: bool,
        delivery: Mapping[str, Any],
        closeout: Mapping[str, Any],
        dirty_files: list[str],
        wiki_lock_held_by_lane: bool,
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {"action": "hold", "reason": "incumbent_manual_cleanup"}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if delivery_mode == "local-only" or not hq_approved or not bead_closed or dirty_files or wiki_lock_held_by_lane:
                return {"action": "hold", "reason": "deterministic_precheck_failed"}, (), {}
            qs = _questions_cleanup_ready(self.jg)
            delivery_dict = dict(delivery)
            if delivery_style and not delivery_dict.get("delivery_style"):
                delivery_dict["delivery_style"] = delivery_style
            state = {
                "lane_id": lane_id,
                "delivery_mode": delivery_mode,
                "delivery_style": delivery_style or str(delivery_dict.get("delivery_style") or ""),
                "hq_approved": hq_approved,
                "bead_closed": bead_closed,
                "delivery": delivery_dict,
                "closeout": dict(closeout),
                "dirty_files": list(dirty_files),
                "wiki_lock_held_by_lane": wiki_lock_held_by_lane,
            }
            v = self._ask(state, qs, context={"gate": "cleanup_ready", "lane_id": lane_id})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            delivered = v["is_delivery_verified_on_remote"].at(0.75)
            closed = v["is_closeout_and_bead_complete"].at(0.75)
            at_risk = v["has_uncommitted_or_unmerged_work_at_risk"].at(0.75)

            if delivered is True and closed is True and at_risk is False:
                cand: dict[str, Any] = {"action": "approve", "reason": "jev_cleanup_verified"}
            else:
                unsure_reason = str(v.meta.get("unsure") or "")
                any_contract = any(
                    isinstance(v[k], self.jg.Unsure) and v[k].is_contract
                    for k in keys
                )
                if unsure_reason and not any_contract:
                    cand = {
                        "action": "hold",
                        "reason": f"jev_unavailable:{unsure_reason}",
                        "transient": True,
                    }
                else:
                    cand = {"action": "hold", "reason": "jev_hold_or_unsure"}
            return cand, unsure, probs

        return self._apply_mode(
            "cleanup_ready",
            incumbent,
            evaluate,
            {"lane_id": lane_id},
            active_override=active_override,
            fingerprint_payload={
                "lane_id": lane_id,
                "delivery_mode": delivery_mode,
                "delivery_style": delivery_style,
                "hq_approved": hq_approved,
                "bead_closed": bead_closed,
                "delivery": dict(delivery),
                "closeout": dict(closeout),
                "dirty_files": list(dirty_files),
                "wiki_lock_held_by_lane": wiki_lock_held_by_lane,
            },
        )

    def gate7_pipeline_advisor(
        self,
        *,
        summary: Mapping[str, Any],
        failures: Mapping[str, Any],
        pipeline_versions: list[Mapping[str, Any]],
        experiments: list[Mapping[str, Any]],
        repo_name: str | None = None,
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {
            "action": "hold",
            "reason": "incumbent_manual_advisor",
            "signals": {
                "is_pipeline_regressed": False,
                "is_experiment_ready_to_promote": False,
                "needs_prompt_or_workflow_fix": False,
                "needs_model_tier_adjustment": False,
            },
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            qs = _questions_pipeline_advisor(self.jg)
            state = {
                "repo": repo_name,
                "summary": dict(summary),
                "failures": dict(failures),
                "pipeline_versions": list(pipeline_versions),
                "experiments": list(experiments),
            }
            v = self._ask(state, qs, context={"gate": "pipeline_advisor", "repo": repo_name or "all"})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            regressed = v["is_pipeline_regressed"].at(0.75)
            promote = v["is_experiment_ready_to_promote"].at(0.75)
            workflow_fix = v["needs_prompt_or_workflow_fix"].at(0.75)
            model_tier = v["needs_model_tier_adjustment"].at(0.75)
            signals = {
                "is_pipeline_regressed": regressed,
                "is_experiment_ready_to_promote": promote,
                "needs_prompt_or_workflow_fix": workflow_fix,
                "needs_model_tier_adjustment": model_tier,
            }
            if regressed is True:
                cand = {"action": "investigate_regression", "reason": "jev_pipeline_regressed", "signals": signals}
            elif promote is True:
                cand = {"action": "promote_experiment", "reason": "jev_experiment_ready", "signals": signals}
            elif workflow_fix is True:
                cand = {"action": "fix_prompt_or_workflow", "reason": "jev_workflow_fix_needed", "signals": signals}
            elif model_tier is True:
                cand = {"action": "adjust_model_tier", "reason": "jev_model_tier_adjustment", "signals": signals}
            elif regressed is False and promote is False and workflow_fix is False and model_tier is False:
                cand = {"action": "healthy", "reason": "jev_pipeline_healthy", "signals": signals}
            else:
                cand = {"action": "hold", "reason": "jev_unsure_hold", "signals": signals}
            return cand, unsure, probs

        return self._apply_mode(
            "pipeline_advisor",
            incumbent,
            evaluate,
            {"repo": repo_name or "all"},
            active_override=active_override,
            fingerprint_payload={
                "repo": repo_name,
                "summary": dict(summary),
                "failures": dict(failures),
                "pipeline_versions": list(pipeline_versions),
                "experiments": list(experiments),
            },
        )

    def gate8_kube_alert_triage(
        self,
        *,
        fingerprint: str,
        alert: Mapping[str, Any],
        computed: Mapping[str, Any],
        active_override: bool | None = None,
    ) -> GateResult:
        policy_allowlisted = bool(computed.get("policy_allowlisted", False))
        deterministic_action = str(computed.get("deterministic_action") or "propose")
        if deterministic_action not in ("auto_spawn", "propose", "escalate_human"):
            deterministic_action = "propose"

        incumbent = lambda: {
            "action": deterministic_action,
            "reason": "incumbent_deterministic_policy",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if str(computed.get("severity") or "").lower() == "critical" or bool(computed.get("force_human", False)):
                return {"action": "escalate_human", "reason": "deterministic_critical_or_forced_human"}, (), {}
            qs = _questions_kube_alert_triage(self.jg)
            state = {
                "alert": dict(alert),
                "computed": dict(computed),
            }
            v = self._ask(state, qs, context={"gate": "kube_alert_triage", "fingerprint": fingerprint})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            routine = v["is_routine_update_or_hygiene"].at(0.75)
            gitops = v["is_safe_gitops_remediation"].at(0.75)
            critical_infra = v["touches_critical_infra_or_data"].at(0.75)
            human_needed = v["needs_human_investigation"].at(0.75)

            if critical_infra is True or human_needed is True:
                cand = {"action": "escalate_human", "reason": "jev_critical_or_human_required"}
            elif (
                policy_allowlisted
                and routine is True
                and gitops is True
                and critical_infra is False
                and human_needed is False
            ):
                cand = {"action": "auto_spawn", "reason": "jev_safe_routine_gitops"}
            else:
                cand = {"action": "propose", "reason": "jev_propose_or_unsure"}
            return cand, unsure, probs

        return self._apply_mode(
            "kube_alert_triage",
            incumbent,
            evaluate,
            {"fingerprint": fingerprint},
            active_override=active_override,
            fingerprint_payload={
                "fingerprint": fingerprint,
                "alert": dict(alert),
                "computed": dict(computed),
            },
        )

    def gate9_renovate_pr_safety(
        self,
        *,
        repo: str,
        pr_number: int,
        head_sha: str,
        pr: Mapping[str, Any],
        changed_paths: list[str],
        diff_text: str,
        computed: Mapping[str, Any],
        active_override: bool | None = None,
    ) -> GateResult:
        deterministic_eligible = bool(computed.get("deterministic_eligible", False))
        incumbent = lambda: {
            "action": "auto_spawn_renovate" if deterministic_eligible else "propose",
            "reason": "incumbent_deterministic_policy",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if not deterministic_eligible:
                return {"action": "propose", "reason": "deterministic_precheck_not_eligible"}, (), {}
            qs = _questions_renovate_pr_safety(self.jg)
            state = {
                "repo": repo,
                "pr": dict(pr),
                "changed_paths": list(changed_paths),
                "computed": dict(computed),
                "diff": diff_text[:10000],
            }
            v = self._ask(
                state,
                qs,
                context={"gate": "renovate_pr_safety", "repo": repo, "pr_number": pr_number, "head_sha": head_sha},
            )
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            pure_pin = v["is_pure_dependency_pin_bump"].at(0.75)
            breaking = v["mentions_breaking_or_migration"].at(0.75)
            stateful_auth = v["touches_stateful_or_auth_runtime"].at(0.75)
            unexplained = v["has_unexplained_scope_changes"].at(0.75)

            if pure_pin is True and breaking is False and stateful_auth is False and unexplained is False:
                cand = {"action": "auto_spawn_renovate", "reason": "jev_verified_safe_pin_bump"}
            else:
                cand = {"action": "propose", "reason": "jev_risk_or_unsure_hold"}
            return cand, unsure, probs

        return self._apply_mode(
            "renovate_pr_safety",
            incumbent,
            evaluate,
            {"repo": repo, "pr_number": pr_number, "head_sha": head_sha},
            active_override=active_override,
            fingerprint_payload={
                "repo": repo,
                "pr_number": pr_number,
                "head_sha": head_sha,
                "pr": dict(pr),
                "changed_paths": list(changed_paths),
                "computed": dict(computed),
                "diff": diff_text[:10000],
            },
        )

    def gate10_subagent_tier(
        self,
        *,
        issue_id: str,
        title: str,
        repo: str,
        priority: int = 2,
        issue_type: str = "task",
        labels: list[str] | tuple[str, ...] = (),
        computed: Mapping[str, Any] | None = None,
        active_override: bool | None = None,
    ) -> GateResult:
        comp = dict(computed or {})
        incumbent = lambda: {
            "subagent_model": SUBAGENT_MODEL_FAST,
            "reason": "incumbent_helium_low",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if comp.get("has_exact_title_duplicate") or comp.get("mentions_future_date"):
                return {"subagent_model": SUBAGENT_MODEL_FAST, "reason": "deterministic_fast_check"}, (), {}
            qs = _questions_subagent_tier(self.jg)
            state = {
                "issue": {
                    "id": issue_id,
                    "title": title,
                    "repo": repo,
                    "priority": priority,
                    "issue_type": issue_type,
                    "labels": list(labels),
                },
                "computed": comp,
            }
            v = self._ask(state, qs, context={"gate": "subagent_tier", "issue_id": issue_id, "repo": repo})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.7)
            deep = v["needs_deep_code_investigation"].at(0.7)
            routine = v["is_routine_or_clearly_bounded"].at(0.7)

            if deep is True:
                cand = {"subagent_model": SUBAGENT_MODEL_STANDARD, "reason": "jev_deep_investigation_helium_medium"}
            elif deep is False and routine is True:
                cand = {"subagent_model": SUBAGENT_MODEL_FAST, "reason": "jev_routine_helium_low"}
            elif deep is False:
                cand = {"subagent_model": SUBAGENT_MODEL_FAST, "reason": "jev_non_deep_helium_low"}
            else:
                cand = {"subagent_model": SUBAGENT_MODEL_STANDARD, "reason": "jev_unsure_safe_helium_medium"}
            return cand, unsure, probs

        return self._apply_mode(
            "subagent_tier",
            incumbent,
            evaluate,
            {"issue_id": issue_id, "repo": repo},
            active_override=active_override,
            fingerprint_payload={
                "issue": {
                    "id": issue_id,
                    "title": title,
                    "repo": repo,
                    "priority": priority,
                    "issue_type": issue_type,
                    "labels": list(labels),
                },
                "computed": comp,
            },
        )

    def gate11_semantic_dedupe(
        self,
        *,
        incoming: Mapping[str, Any],
        candidates: Mapping[str, Mapping[str, Any]],
        repo: str = "",
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {
            "is_duplicate": False,
            "canonical_id": "",
            "reason": "incumbent_no_semantic_match",
        }
        cand_map = {str(k): dict(v) for k, v in candidates.items() if str(k).strip()}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if not cand_map:
                return {"is_duplicate": False, "canonical_id": "", "reason": "no_candidates"}, (), {}
            criteria = {
                cid: (
                    f"{str(info.get('title') or cid)[:140]}"
                    + (f" — {str(info.get('summary') or '')[:160]}" if info.get("summary") else "")
                )
                for cid, info in cand_map.items()
            }
            qs = _questions_semantic_dedupe(self.jg, criteria)
            state = {
                "repo": repo,
                "incoming": dict(incoming),
                "candidates": cand_map,
            }
            v = self._ask(
                state,
                qs,
                context={
                    "gate": "semantic_dedupe",
                    "repo": repo,
                    "incoming_id": str(incoming.get("id") or incoming.get("alert_id") or incoming.get("fingerprint") or ""),
                },
            )
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.70)
            same = v["is_same_underlying_issue"].at(0.75)
            same_high_choice = v["is_same_underlying_issue"].at(0.70)
            match_ans = v["canonical_match"]
            picked = match_ans.at(0.70)
            picked_p = float(getattr(match_ans, "p", 0.0) or 0.0)

            is_match = (
                isinstance(picked, str)
                and picked in cand_map
                and (
                    (same is True and picked_p >= 0.65)
                    or (same_high_choice is True and picked_p >= 0.90)
                )
            )
            if is_match:
                cand = {
                    "is_duplicate": True,
                    "canonical_id": picked,
                    "reason": "jev_semantic_duplicate",
                }
            else:
                cand = {
                    "is_duplicate": False,
                    "canonical_id": "",
                    "reason": "jev_distinct_or_unsure",
                }
            return cand, unsure, probs

        return self._apply_mode(
            "semantic_dedupe",
            incumbent,
            evaluate,
            {
                "repo": repo,
                "incoming_id": str(incoming.get("id") or incoming.get("alert_id") or incoming.get("fingerprint") or ""),
            },
            active_override=active_override,
            fingerprint_payload={
                "repo": repo,
                "incoming": dict(incoming),
                "candidates": cand_map,
            },
        )

    def gate12_decision_readiness(
        self,
        *,
        alert_id: str,
        title: str,
        body: str,
        source: str = "",
        repo: str = "",
        issue_id: str = "",
        has_parsed_options: bool = False,
        active_override: bool | None = None,
    ) -> GateResult:
        incumbent = lambda: {
            "action": "show_human",
            "reason": "incumbent_show_human",
        }
        src = (source or "").strip().lower()

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if src in ("ceo_notify", "blocker", "await_deploy_approval", "proactive_stalled"):
                return {"action": "show_human", "reason": "deterministic_lane_or_deploy"}, (), {}
            if src == "proactive_notify" and has_parsed_options:
                return {"action": "show_human", "reason": "deterministic_structured_proactive"}, (), {}
            if src in ("proactive_timeout", "proactive_fallback", "proactive_undelivered"):
                return {"action": "route_to_proactive", "reason": "deterministic_raw_proactive_timeout"}, (), {}

            qs = _questions_decision_readiness(self.jg)
            state = {
                "alert": {
                    "alert_id": alert_id,
                    "source": src,
                    "repo": repo,
                    "issue_id": issue_id,
                    "title": title[:200],
                    "body": body[:1600],
                    "has_parsed_options": bool(has_parsed_options),
                }
            }
            v = self._ask(
                state,
                qs,
                context={"gate": "decision_readiness", "alert_id": alert_id, "source": src, "repo": repo},
            )
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, 0.75)
            raw_backlog = v["is_raw_unverified_backlog"].at(0.75)
            needs_human = v["needs_human_judgment"].at(0.75)
            has_clear = v["has_clear_options_or_action"].at(0.75)

            if raw_backlog is True or (needs_human is False and has_clear is False):
                cand = {"action": "route_to_proactive", "reason": "jev_unverified_or_non_human_alert"}
            else:
                cand = {"action": "show_human", "reason": "jev_human_decision_ready"}
            return cand, unsure, probs

        return self._apply_mode(
            "decision_readiness",
            incumbent,
            evaluate,
            {"alert_id": alert_id, "source": src, "repo": repo},
            active_override=active_override,
            fingerprint_payload={
                "alert": {
                    "alert_id": alert_id,
                    "source": src,
                    "repo": repo,
                    "issue_id": issue_id,
                    "title": title[:200],
                    "body": body[:1600],
                    "has_parsed_options": bool(has_parsed_options),
                }
            },
        )

    def gate13_thinker_stage1(
        self,
        *,
        thought_id: str,
        title: str,
        clean_markdown: str,
        raw_text: str = "",
        summary: str = "",
        tags: list[str] | tuple[str, ...] = (),
        user_kind_hint: str = "auto",
        pinned_repo: str | None = None,
        candidates: Mapping[str, Mapping[str, Any]] | None = None,
        known_repos: list[str] | tuple[str, ...] = (),
        active_override: bool | None = None,
    ) -> GateResult:
        hint = str(user_kind_hint or "auto").strip().lower()
        pinned = str(pinned_repo or "").strip() or None
        cand_map = {str(k): dict(v) for k, v in (candidates or {}).items() if str(k).strip()}
        repo_list = [str(r).strip() for r in known_repos if str(r).strip()]
        repo_set = set(repo_list)
        threshold = THINKER_GATE_THRESHOLD

        def _fallback_entry_kind() -> str:
            return hint if hint in THINKER_ENTRY_KINDS else "thought"

        def _incumbent() -> dict[str, Any]:
            decisions = {
                "entry_kind": _fallback_entry_kind(),
                "resolved_repo": pinned,
                "work_mode": "idea_and_solution",
                "stage2_model_tier": MODEL_BRAIN_STANDARD,
                "matched_item_key": None,
            }
            return {**decisions, "jev_record": None}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            model_name = str(getattr(self._active_jev(), "model", None) or self.jg.DEFAULT_MODEL)
            cand_criteria = {
                cid: (
                    f"{str(info.get('title') or cid)[:140]}"
                    + (f" — {str(info.get('summary') or '')[:160]}" if info.get("summary") else "")
                )
                for cid, info in cand_map.items()
            }
            repo_criteria = {r: f"Repository `{r}`" for r in repo_list}
            qs = _questions_thinker_stage1(
                self.jg,
                candidate_criteria=cand_criteria or None,
                repo_criteria=repo_criteria or None,
            )
            state: dict[str, Any] = {
                "entry": {
                    "id": thought_id,
                    "title": title[:240],
                    "summary": summary[:600],
                    "clean_markdown": clean_markdown[:5000],
                    "raw_text": raw_text[:2000],
                    "tags": list(tags),
                    "user_kind_hint": hint,
                    "pinned_repo": pinned,
                },
            }
            if cand_map:
                state["candidates"] = cand_map
            if repo_list:
                state["known_repos"] = repo_list
            v = self._ask(state, qs, context={"gate": "thinker_stage1", "thought_id": thought_id})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, threshold)

            is_dream = v["is_dream_or_personal_reflection"].at(threshold)
            states_decision = v["states_already_made_decision"].at(threshold)
            asks_solution = v["asks_for_solution_or_design"].at(threshold)
            needs_deep = v["needs_deep_architecture_reasoning"].at(threshold)

            matches_candidate: bool | None = None
            matched_item_key: str | None = None
            if cand_criteria:
                matches_candidate = v["matches_existing_candidate"].at(threshold)
                picked_item = v["closest_existing_item"].at(threshold)
                if matches_candidate is True and isinstance(picked_item, str) and picked_item in cand_map:
                    matched_item_key = picked_item

            resolved_repo: str | None = pinned
            if resolved_repo is None and repo_criteria:
                targets_repo = v["targets_known_repo"].at(threshold)
                picked_repo = v["target_repo"].at(threshold)
                if targets_repo is True and isinstance(picked_repo, str) and picked_repo in repo_set:
                    resolved_repo = picked_repo

            if hint in THINKER_ENTRY_KINDS:
                entry_kind = hint
            elif states_decision is True:
                entry_kind = "decision"
            elif is_dream is True and asks_solution is False:
                entry_kind = "dream"
            elif asks_solution is True or needs_deep is True:
                entry_kind = "idea"
            elif is_dream is False and states_decision is False and asks_solution is False:
                entry_kind = "note"
            else:
                entry_kind = "thought"

            if matches_candidate is True or states_decision is True:
                work_mode = "verify_existing_decision"
                stage2_model_tier = MODEL_BRAIN if needs_deep is True else MODEL_BRAIN_STANDARD
            elif needs_deep is True:
                work_mode = "deep_architecture_solution"
                stage2_model_tier = MODEL_BRAIN
            elif is_dream is True and asks_solution is False:
                work_mode = "gentle_reflection_and_connections"
                stage2_model_tier = MODEL_BRAIN_FAST
            else:
                work_mode = "idea_and_solution"
                stage2_model_tier = MODEL_BRAIN_STANDARD

            decisions = {
                "entry_kind": entry_kind,
                "resolved_repo": resolved_repo,
                "work_mode": work_mode,
                "stage2_model_tier": stage2_model_tier,
                "matched_item_key": matched_item_key,
            }
            all_unsure = bool(keys) and all(isinstance(v[k], self.jg.Unsure) for k in keys)
            unsure_reasons = [str(v[k].reason) for k in keys if isinstance(v[k], self.jg.Unsure) and v[k].reason]
            fallback_reason = unsure_reasons[0] if unsure_reasons else (str(v.meta.get("unsure") or "") or None)
            configured = not (
                all_unsure and fallback_reason in ("no_key", "missing_key", "unconfigured", "not_configured")
            )
            jev_record = _serialize_jev_gate_record(
                self.jg,
                gate_name="thinker_stage1",
                model=model_name,
                threshold=threshold,
                verdict=v,
                decisions=decisions,
                configured=configured,
                fallback_reason=fallback_reason if not v.ok else None,
            )
            return {**decisions, "jev_record": jev_record}, unsure, probs

        return self._apply_mode(
            "thinker_stage1",
            _incumbent,
            evaluate,
            {"thought_id": thought_id},
            active_override=active_override,
            fingerprint_payload={
                "entry": {
                    "id": thought_id,
                    "title": title[:240],
                    "summary": summary[:600],
                    "clean_markdown": clean_markdown[:5000],
                    "raw_text": raw_text[:2000],
                    "tags": list(tags),
                    "user_kind_hint": hint,
                    "pinned_repo": pinned,
                },
                "candidates": cand_map,
                "known_repos": repo_list,
            },
        )

    def gate14_thinker_stage2(
        self,
        *,
        thought_id: str,
        title: str,
        clean_markdown: str,
        stage2: Mapping[str, Any],
        active_override: bool | None = None,
    ) -> GateResult:
        raw_verdict = str(stage2.get("verdict_type") or "").strip()
        fallback_outcome = raw_verdict if raw_verdict in THINKER_STAGE2_VERDICTS else "organized_insight"
        threshold = THINKER_GATE_THRESHOLD

        def _incumbent() -> dict[str, Any]:
            decisions = {"outcome_status": fallback_outcome, "used_fallback": True}
            return {**decisions, "jev_record": None}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            model_name = str(getattr(self._active_jev(), "model", None) or self.jg.DEFAULT_MODEL)
            qs = _questions_thinker_stage2(self.jg)
            state = {
                "entry": {
                    "id": thought_id,
                    "title": title[:240],
                    "clean_markdown": clean_markdown[:3000],
                },
                "stage2": {
                    "verdict_type": fallback_outcome,
                    "summary": str(stage2.get("summary") or "")[:800],
                    "analysis_markdown": str(stage2.get("analysis_markdown") or "")[:5000],
                    "options": list(stage2.get("options") or [])[:6],
                    "existing_matches": list(stage2.get("existing_matches") or [])[:8],
                    "recommended_bead": stage2.get("recommended_bead"),
                    "decision_statement": stage2.get("decision_statement"),
                },
            }
            v = self._ask(state, qs, context={"gate": "thinker_stage2", "thought_id": thought_id})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, threshold)

            all_unsure = (not keys) or all(isinstance(v[k], self.jg.Unsure) for k in keys)
            if all_unsure:
                outcome_status = fallback_outcome
                used_fallback = True
            else:
                used_fallback = False
                confirmed = v["confirmed_already_decided"].at(threshold)
                conflicts = v["conflicts_with_prior_decision"].at(threshold)
                actionable = v["has_concrete_actionable_task"].at(threshold)
                needs_choice = v["requires_user_choice_first"].at(threshold)

                if confirmed is True and conflicts is False:
                    outcome_status = "already_decided"
                elif conflicts is True or needs_choice is True:
                    outcome_status = "needs_decision"
                elif actionable is True and needs_choice is False:
                    outcome_status = "ready_for_action"
                else:
                    outcome_status = "organized_insight"

            decisions = {"outcome_status": outcome_status, "used_fallback": used_fallback}
            unsure_reasons = [str(v[k].reason) for k in keys if isinstance(v[k], self.jg.Unsure) and v[k].reason]
            fallback_reason = unsure_reasons[0] if unsure_reasons else (str(v.meta.get("unsure") or "") or None)
            configured = not (
                all_unsure and fallback_reason in ("no_key", "missing_key", "unconfigured", "not_configured")
            )
            jev_record = _serialize_jev_gate_record(
                self.jg,
                gate_name="thinker_stage2",
                model=model_name,
                threshold=threshold,
                verdict=v,
                decisions=decisions,
                configured=configured,
                fallback_reason=fallback_reason if not v.ok else None,
            )
            return {**decisions, "jev_record": jev_record}, unsure, probs

        return self._apply_mode(
            "thinker_stage2",
            _incumbent,
            evaluate,
            {"thought_id": thought_id},
            active_override=active_override,
            fingerprint_payload={
                "entry": {
                    "id": thought_id,
                    "title": title[:240],
                    "clean_markdown": clean_markdown[:3000],
                },
                "stage2": {
                    "verdict_type": fallback_outcome,
                    "summary": str(stage2.get("summary") or "")[:800],
                    "analysis_markdown": str(stage2.get("analysis_markdown") or "")[:5000],
                    "options": list(stage2.get("options") or [])[:6],
                    "existing_matches": list(stage2.get("existing_matches") or [])[:8],
                    "recommended_bead": stage2.get("recommended_bead"),
                    "decision_statement": stage2.get("decision_statement"),
                },
            },
        )

    def gate15_portfolio_materiality(
        self,
        digest_summary: dict[str, Any],
        *,
        threshold: float = 0.75,
        active_override: bool | None = None,
    ) -> GateResult:
        """Gate 15: Classify a scrubbed portfolio digest into skip, metrics_only, or narrative_update."""
        raw_verdict = str(digest_summary.get("verdict") or "skip").strip().lower()
        verdict_map = {
            "skip": "skip",
            "metrics_only": "metrics_only",
            "candidate_narrative": "narrative_update",
            "narrative_update": "narrative_update",
        }
        incumbent_action = verdict_map.get(raw_verdict, "skip")
        deltas = dict(digest_summary.get("deltas") or {})
        entries = list(digest_summary.get("narrativeEntries") or [])[:12]
        compact_entries = [
            {
                "date": str(item.get("date") or "")[:32],
                "title": str(item.get("title") or "")[:200],
                "summary": str(item.get("summary") or "")[:320],
                "repos": list(item.get("repos") or [])[:6],
                "flagships": list(item.get("flagships") or [])[:4],
            }
            for item in entries
            if isinstance(item, dict)
        ]
        state = {
            "as_of_date": str(digest_summary.get("asOfDate") or ""),
            "collector_verdict": raw_verdict,
            "deltas": {
                "commit_delta": int(deltas.get("commitDelta") or 0),
                "structural_deltas": dict(deltas.get("structuralDeltas") or {}),
                "narrative_entries": len(compact_entries),
            },
            "narrative_entries": compact_entries,
        }

        def _incumbent() -> dict[str, Any]:
            return {"action": incumbent_action, "used_fallback": True}

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if not compact_entries and incumbent_action == "skip":
                return {"action": "skip", "used_fallback": False}, (), {}
            if not compact_entries and incumbent_action == "metrics_only":
                return {"action": "metrics_only", "used_fallback": False}, (), {}

            qs = _questions_portfolio_materiality(self.jg)
            v = self._ask(state, qs, context={"gate": "portfolio_materiality"})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, threshold)

            all_unsure = (not keys) or all(isinstance(v[k], self.jg.Unsure) for k in keys)
            if all_unsure:
                action = "skip"
                used_fallback = True
            else:
                used_fallback = False
                is_material = v["has_material_narrative_milestone"].at(threshold)
                is_chore = v["is_routine_chore_only"].at(threshold)
                has_drift = v["has_significant_metric_drift"].at(threshold)

                if is_material is True and is_chore is False:
                    action = "narrative_update"
                elif has_drift is True or (
                    incumbent_action == "metrics_only" and has_drift is not False
                ):
                    action = "metrics_only"
                else:
                    action = "skip"

            return {"action": action, "used_fallback": used_fallback}, unsure, probs

        return self._apply_mode(
            "portfolio_materiality",
            _incumbent,
            evaluate,
            {"as_of_date": state["as_of_date"]},
            active_override=active_override,
            fingerprint_payload=state,
        )

    def gate16_bead_auto_label(
        self,
        *,
        repo: str,
        title: str,
        body: str = "",
        acceptance: str = "",
        priority: int = 2,
        issue_type: str = "task",
        labels: Sequence[str] = (),
        computed: Mapping[str, Any] | None = None,
        active_override: bool | None = None,
    ) -> GateResult:
        """Gate 16: Fail-closed classification of a new bead into auto_factory, propose, or human_only."""
        repo_name = (repo or "").strip()
        comp = dict(computed) if computed is not None else {}
        state = {
            "bead": {
                "repo": repo_name,
                "title": (title or "").strip()[:240],
                "body": (body or "").strip()[:4000],
                "acceptance": (acceptance or "").strip()[:1500],
                "priority": int(priority),
                "issue_type": (issue_type or "task").strip() or "task",
                "labels": [str(lbl).strip() for lbl in labels if str(lbl).strip()][:20],
            },
            "computed": comp,
        }

        def incumbent() -> dict[str, Any]:
            return {
                "action": "propose",
                "allow_auto_label": False,
                "reason": "incumbent_no_auto_label",
            }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if comp.get("explicit_no_auto_label"):
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": "explicit_no_auto_label",
                }, (), {}
            if comp.get("record_only"):
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": "record_only_semantics",
                }, (), {}
            if comp.get("repo_disabled"):
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": "repo_disabled_in_proactive",
                }, (), {}
            if comp.get("single_repo_scope") is False:
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": "multi_repo_scope_blocked",
                }, (), {}

            qs = _questions_bead_auto_label(self.jg)
            v = self._ask(state, qs, context={"gate": "bead_auto_label", "repo": repo_name})
            keys = tuple(qs.keys())
            unsure, probs = self._extract_meta(v, keys, BEAD_AUTO_LABEL_THRESHOLD)
            all_unsure = (not keys) or all(isinstance(v[k], self.jg.Unsure) for k in keys)
            if all_unsure:
                unsure_reasons = [
                    str(v[k].reason) for k in keys if isinstance(v[k], self.jg.Unsure) and v[k].reason
                ]
                meta = getattr(v, "meta", None) or {}
                fallback_reason = unsure_reasons[0] if unsure_reasons else (str(meta.get("unsure") or "") or "")
                reason = f"jev_unsure:{fallback_reason}" if fallback_reason else "jev_unsure_or_unavailable"
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": reason,
                }, unsure, probs

            picked = v["auto_label_decision"].at(BEAD_AUTO_LABEL_THRESHOLD)
            concrete = v["has_concrete_scope_and_acceptance"].at(BEAD_AUTO_LABEL_THRESHOLD)
            high_risk = v["has_high_risk_or_human_gate"].at(BEAD_AUTO_LABEL_THRESHOLD)
            if high_risk is True or picked == "human_only":
                return {
                    "action": "human_only",
                    "allow_auto_label": False,
                    "reason": "jev_human_only_or_high_risk",
                }, unsure, probs
            if picked == "auto_factory" and concrete is True and high_risk is False:
                return {
                    "action": "auto_factory",
                    "allow_auto_label": True,
                    "reason": "jev_safe_single_repo_auto_factory",
                }, unsure, probs
            if picked == "propose" and not unsure:
                return {
                    "action": "propose",
                    "allow_auto_label": False,
                    "reason": "jev_propose",
                }, unsure, probs
            return {
                "action": "propose",
                "allow_auto_label": False,
                "reason": "jev_propose_or_unsure",
            }, unsure, probs

        return self._apply_mode(
            "bead_auto_label",
            incumbent,
            evaluate,
            {"repo": repo_name},
            active_override=active_override,
            fingerprint_payload=state,
        )
