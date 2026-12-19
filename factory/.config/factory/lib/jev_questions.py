"""TypeSafe Jev (jevgate) 5-gate decision router for the Workday Agent Factory.

Judgments come from Jev (atomic property Nouls); decisions live in deterministic
Python truth tables with mandatory three-way `.at(gate)` handling where `None`
always falls back to the safe incumbent path.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

SCHEMA_VERSION = 1
DEFAULT_STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "factory"
DEFAULT_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "factory"
DEFAULT_CONFIG_PATH = DEFAULT_CONFIG_DIR / "gates.json"
DEFAULT_ENV_PATH = DEFAULT_CONFIG_DIR / ".env"
DEFAULT_CALIBRATION_LOG = DEFAULT_STATE_DIR / "jev-calibration.jsonl"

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
}

MODEL_CEO = "gemini-4-neon-high"
MODEL_ORCHESTRATOR = "gemini-helium-xhigh"
MODEL_BRAIN = "gemini-4-neon-high"
MODEL_BRAIN_STANDARD = "gemini-helium-xhigh"
MODEL_BRAIN_FAST = "gemini-helium-high"
MODEL_BUILDER_DEFAULT = "gemini-helium-high"
MODEL_BUILDER_FAST = "gemini-helium-high"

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


@dataclass(frozen=True)
class GateResult:
    gate: str
    active: bool
    decision: dict[str, Any]
    candidate: dict[str, Any]
    unsure_keys: tuple[str, ...]
    probabilities: dict[str, float | None]

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate": self.gate,
            "active": self.active,
            "decision": self.decision,
            "candidate": self.candidate,
            "unsure_keys": list(self.unsure_keys),
            "probabilities": self.probabilities,
        }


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
        calibration_log: Path | None = None,
        env_path: Path | None = None,
        model: str | None = None,
    ) -> None:
        self.jg = load_jevgate()
        self.active_gates = dict(active_gates) if active_gates is not None else load_gate_modes()
        self.sink = sink if sink is not None else self.jg.JsonlSink(calibration_log or DEFAULT_CALIBRATION_LOG)
        if jev_client is not None:
            self.jev = jev_client
        else:
            api_key = load_typesafe_api_key(env_path=env_path)
            self.jev = self.jg.Jev(
                api_key,
                model=model or self.jg.DEFAULT_MODEL,
                breaker=self.jg.shared_breaker("factory-jev"),
                sink=self.sink,
            )

    def _ask(self, state_obj: Mapping[str, Any], questions: Mapping[str, Any], *, context: Mapping[str, Any]) -> Any:
        rendered = json.dumps(state_obj, ensure_ascii=False, sort_keys=True)
        budget = max(1024, self.jg.STATE_TOKEN_LIMIT - self.jg.QUESTION_RESERVE_TOKENS)
        trimmed = self.jg.trim(rendered, budget_tokens=budget)
        return self.jev.ask(trimmed, questions, schema_version=SCHEMA_VERSION, context=dict(context))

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
    ) -> GateResult:
        is_active = bool(active_override) if active_override is not None else bool(self.active_gates.get(gate_name, False))
        if is_active:
            candidate, unsure, probs = candidate_fn()
            return GateResult(
                gate=gate_name,
                active=True,
                decision=candidate,
                candidate=candidate,
                unsure_keys=unsure,
                probabilities=probs,
            )
        captured: dict[str, Any] = {"candidate": {}, "unsure": (), "probs": {}}

        def _cand() -> dict[str, Any]:
            cand, unsure, probs = candidate_fn()
            captured["candidate"] = cand
            captured["unsure"] = unsure
            captured["probs"] = probs
            return cand

        decision = self.jg.shadow(
            incumbent_fn,
            _cand,
            sink=self.sink,
            key=f"factory.{gate_name}",
            context=context,
        )
        return GateResult(
            gate=gate_name,
            active=False,
            decision=decision,
            candidate=captured["candidate"],
            unsure_keys=captured["unsure"],
            probabilities=captured["probs"],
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
            risk_keys = (
                "changes_auth_or_access",
                "changes_public_behavior",
                "touches_persisted_data",
                "changes_deployment_or_config",
            )
            high_risk = any(v[k].at(0.7) is True for k in risk_keys)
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
        )

    def gate5_ci_failure(
        self,
        *,
        lane_id: str,
        job_name: str,
        exit_code: int,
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
            "subagent_model": "flash_lite",
            "reason": "incumbent_flash_lite",
        }

        def evaluate() -> tuple[dict[str, Any], tuple[str, ...], dict[str, float | None]]:
            if comp.get("has_exact_title_duplicate") or comp.get("mentions_future_date"):
                return {"subagent_model": "flash_lite", "reason": "deterministic_fast_check"}, (), {}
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
                cand = {"subagent_model": "flash", "reason": "jev_deep_investigation_flash"}
            elif deep is False and routine is True:
                cand = {"subagent_model": "flash_lite", "reason": "jev_routine_flash_lite"}
            elif deep is False:
                cand = {"subagent_model": "flash_lite", "reason": "jev_non_deep_flash_lite"}
            else:
                cand = {"subagent_model": "flash", "reason": "jev_unsure_safe_flash"}
            return cand, unsure, probs

        return self._apply_mode(
            "subagent_tier",
            incumbent,
            evaluate,
            {"issue_id": issue_id, "repo": repo},
            active_override=active_override,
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
        )
