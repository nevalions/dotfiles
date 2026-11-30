"""Telemetry, token accounting, failure classification, and pipeline versioning for factory-ctl."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from .jev_questions import (
    DEFAULT_CALIBRATION_LOG,
    DEFAULT_CONFIG_DIR,
    MODEL_BRAIN,
    MODEL_ORCHESTRATOR,
    load_gate_modes,
)
from .ledger import FactoryLedger, LaneRecord, PipelineChangeRecord

DEFAULT_AGY_BRAIN_DIR = Path.home() / ".gemini/antigravity-cli/brain"
CORE_PROMPT_FILES = ("ceo.md", "orchestrator.md", "brain.md", "builder.md")
_FALLBACK_MAX_LINES = 16
_FALLBACK_MAX_BYTES = 32 * 1024


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_json(obj: Any) -> str:
    return _sha256_text(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def _factory_git_short_sha(repo_root: Path | None) -> str | None:
    if repo_root is None or not repo_root.exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            return sha or None
    except OSError:
        pass
    return None


def compute_pipeline_version(
    prompts_dir: Path,
    *,
    config_dir: Path | None = None,
    active_gates: Mapping[str, bool] | None = None,
    experiments_config: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Compute deterministic hashes of prompts, gates, experiments, and optional factory git SHA."""
    cfg_dir = config_dir or prompts_dir.parent
    prompt_hashes: dict[str, str] = {}
    for fname in CORE_PROMPT_FILES:
        fpath = prompts_dir / fname
        if fpath.is_file():
            try:
                prompt_hashes[f"prompts/{fname}"] = _sha256_text(fpath.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass
    variants_dir = cfg_dir / "prompt-variants"
    if variants_dir.is_dir():
        for vpath in sorted(variants_dir.glob("*/*.md")):
            if vpath.is_file():
                rel = vpath.relative_to(cfg_dir).as_posix()
                try:
                    prompt_hashes[rel] = _sha256_text(vpath.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    pass

    prompts_hash = _sha256_json(prompt_hashes)[:12]
    gates = dict(active_gates) if active_gates is not None else load_gate_modes(cfg_dir / "gates.json")
    gates_norm = {str(k): bool(v) for k, v in sorted(gates.items())}
    gates_hash = _sha256_json(gates_norm)[:12]

    if experiments_config is not None:
        exp_norm: Any = experiments_config
    else:
        exp_path = Path(os.environ.get("FACTORY_EXPERIMENTS_CONFIG", str(cfg_dir / "experiments.json")))
        if exp_path.is_file():
            try:
                exp_norm = json.loads(exp_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                exp_norm = {"schema_version": 1, "experiments": []}
        else:
            exp_norm = {"schema_version": 1, "experiments": []}
    experiments_hash = _sha256_json(exp_norm)[:12]

    factory_git_sha = _factory_git_short_sha(repo_root)
    version = _sha256_json(
        {
            "prompts_hash": prompts_hash,
            "gates_hash": gates_hash,
            "experiments_hash": experiments_hash,
        }
    )[:12]

    return {
        "version": version,
        "factory_git_sha": factory_git_sha,
        "prompts_hash": prompts_hash,
        "gates_hash": gates_hash,
        "experiments_hash": experiments_hash,
        "meta": {
            "prompts": sorted(prompt_hashes.keys()),
            "active_gates": gates_norm,
        },
    }


def record_pipeline_version(ledger: FactoryLedger, meta: Mapping[str, Any]) -> PipelineChangeRecord:
    """Persist pipeline version into `pipeline_changes` with a concise diff summary vs previous version."""
    version = str(meta["version"])
    existing = [row for row in ledger.list_pipeline_changes() if row.version == version]
    if existing:
        return existing[0]

    previous_list = ledger.list_pipeline_changes()
    prev = previous_list[-1] if previous_list else None
    parent_version = prev.version if prev is not None else None
    if prev is None:
        summary = "initial"
    else:
        changed: list[str] = []
        if prev.prompts_hash != str(meta["prompts_hash"]):
            changed.append("prompts")
        if prev.gates_hash != str(meta["gates_hash"]):
            changed.append("gates")
        if prev.experiments_hash != str(meta["experiments_hash"]):
            changed.append("experiments")
        summary = f"changed: {', '.join(changed)}" if changed else "unchanged"

    return ledger.upsert_pipeline_change(
        version=version,
        parent_version=parent_version,
        factory_git_sha=meta.get("factory_git_sha"),
        prompts_hash=str(meta["prompts_hash"]),
        gates_hash=str(meta["gates_hash"]),
        experiments_hash=str(meta["experiments_hash"]),
        summary=summary,
        meta=dict(meta.get("meta") or {}),
    )


def classify_failure_category(
    failure_text: str | None,
    *,
    stage: str | None = None,
    status: str | None = None,
) -> str:
    """Classify a raw blocker, verdict, or cancellation reason into a canonical failure category."""
    text = (failure_text or "").lower()
    st = (status or "").upper()
    stg = (stage or "").lower()

    if st == "CANCELLED" or "cancelled" in text or "canceled" in text:
        return "cancelled"
    if "repair_cap_exceeded" in text or "repair loop" in text or "cap_exceeded" in text:
        return "repair_cap_exceeded"
    if "brain_review_blocked" in text or "review blocked" in text or (stg == "review" and "blocked" in text):
        return "review_blocked"
    if "startup prompt" in text or "workspace trust" in text or "agent_not_ready" in text or "blocked during startup" in text:
        return "startup_blocked"
    if "wiki lock" in text or "wait_wiki_lock" in text or st == "WAIT_WIKI_LOCK":
        return "wiki_lock_timeout"
    if "herdr_pane_blocked" in text or "pane_blocked" in text or "pane blocked" in text:
        return "pane_blocked"
    if "stale" in text or "watchdog" in text:
        return "stale_idle"
    if "deliver" in text or "push" in text or "merge" in text or stg == "deliver":
        return "delivery_blocked"
    if st == "CLEANED" and stg != "done":
        return "aborted_cleanup"
    return "other"


def _extract_agy_usage(row: Mapping[str, Any]) -> dict[str, int]:
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    usage = (
        row.get("usage")
        or row.get("usageMetadata")
        or payload.get("usage")
        or payload.get("usageMetadata")
        or {}
    )
    if not isinstance(usage, Mapping):
        usage = {}

    prompt_details = usage.get("prompt_tokens_details")
    if not isinstance(prompt_details, Mapping):
        prompt_details = {}
    completion_details = usage.get("completion_tokens_details")
    if not isinstance(completion_details, Mapping):
        completion_details = {}

    cache_read = int(
        usage.get("cache_read_tokens")
        or usage.get("cachedContentTokenCount")
        or prompt_details.get("cached_tokens")
        or row.get("cache_read_tokens")
        or 0
    )
    cache_write = int(
        usage.get("cache_write_tokens")
        or usage.get("cache_creation_input_tokens")
        or row.get("cache_write_tokens")
        or 0
    )
    if "input_tokens" in usage:
        input_tokens = max(0, int(usage.get("input_tokens") or 0))
    elif "input_tokens" in row:
        input_tokens = max(0, int(row.get("input_tokens") or 0))
    else:
        prompt_tokens = int(
            usage.get("prompt_tokens")
            or usage.get("promptTokenCount")
            or row.get("prompt_tokens")
            or 0
        )
        input_tokens = max(0, prompt_tokens - cache_read)

    output_tokens = int(
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("candidatesTokenCount")
        or row.get("output_tokens")
        or 0
    )
    reasoning_tokens = int(
        usage.get("reasoning_tokens")
        or usage.get("thoughtsTokenCount")
        or completion_details.get("reasoning_tokens")
        or row.get("reasoning_tokens")
        or 0
    )
    return {
        "input_tokens": input_tokens,
        "cache_read_tokens": max(0, cache_read),
        "cache_write_tokens": max(0, cache_write),
        "output_tokens": max(0, output_tokens),
        "reasoning_tokens": max(0, reasoning_tokens),
    }


def parse_agy_transcript(path: Path) -> list[dict[str, Any]]:
    """Stream AGY transcript.jsonl and aggregate PLANNER_RESPONSE token usage by model."""
    if not path.is_file():
        return []
    by_model: dict[str, dict[str, Any]] = {}
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
                continue
            payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
            model = str(row.get("model") or row.get("modelVersion") or payload.get("model") or "unknown")
            counts = _extract_agy_usage(row)
            bucket = by_model.setdefault(
                model,
                {
                    "model": model,
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "api_calls": 0,
                    "cost_usd": None,
                },
            )
            bucket["input_tokens"] += counts["input_tokens"]
            bucket["cache_read_tokens"] += counts["cache_read_tokens"]
            bucket["cache_write_tokens"] += counts["cache_write_tokens"]
            bucket["output_tokens"] += counts["output_tokens"]
            bucket["reasoning_tokens"] += counts["reasoning_tokens"]
            bucket["api_calls"] += 1
    return list(by_model.values())


def _detect_role_from_text(text: str) -> str | None:
    if "orchestrator.md" in text:
        return "orch"
    if "brain.md" in text:
        return "brain"
    if "builder.md" in text:
        return "build"
    return None


def _lane_roles(lane: LaneRecord) -> tuple[str, ...]:
    if lane.lane_count == 3 or lane.orch_pane:
        return ("orch", "brain", "build")
    return ("brain", "build")


def discover_agy_sessions_for_lane(
    lane: LaneRecord,
    *,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
    agy_brain_dir: Path | None = None,
) -> dict[str, list[tuple[str, Path]]]:
    """Match AGY session transcripts to lane roles via Herdr metadata or bounded worktree fallback."""
    brain_dir = agy_brain_dir or DEFAULT_AGY_BRAIN_DIR
    roles = _lane_roles(lane)
    result: dict[str, list[tuple[str, Path]]] = {r: [] for r in roles}
    seen_sessions: set[tuple[str, str]] = set()

    pane_to_role: dict[str, str] = {}
    if lane.orch_pane:
        pane_to_role[lane.orch_pane] = "orch"
    if lane.brain_pane:
        pane_to_role[lane.brain_pane] = "brain"
    if lane.build_pane:
        pane_to_role[lane.build_pane] = "build"
    name_to_role = {f"{r}-{lane.lane_id}": r for r in roles}

    for agent in herdr_agents or ():
        if not isinstance(agent, Mapping):
            continue
        role = pane_to_role.get(str(agent.get("pane_id") or "")) or name_to_role.get(str(agent.get("name") or ""))
        if role not in result:
            continue
        sess = agent.get("agent_session")
        if isinstance(sess, Mapping) and sess.get("kind") == "id":
            raw_sid = sess.get("value") or sess.get("id")
            if raw_sid:
                sid = str(raw_sid)
                tpath = brain_dir / sid / ".system_generated/logs/transcript.jsonl"
                if tpath.is_file() and (role, sid) not in seen_sessions:
                    seen_sessions.add((role, sid))
                    result[role].append((sid, tpath))

    if not brain_dir.is_dir():
        return result

    min_mtime = float(lane.created_at) - 60.0
    wt_marker = str(lane.worktree_path).rstrip("/")
    wt_pattern = re.compile(re.escape(wt_marker) + r"(?=$|[^A-Za-z0-9_.-])")
    for tpath in sorted(brain_dir.glob("*/.system_generated/logs/transcript.jsonl")):
        try:
            if tpath.stat().st_mtime < min_mtime:
                continue
        except OSError:
            continue
        sid = tpath.parents[2].name
        chunks: list[str] = []
        bytes_read = 0
        try:
            with tpath.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, line in enumerate(fh):
                    if idx >= _FALLBACK_MAX_LINES or bytes_read >= _FALLBACK_MAX_BYTES:
                        break
                    chunks.append(line)
                    bytes_read += len(line.encode("utf-8", errors="replace"))
        except OSError:
            continue
        head = "".join(chunks)
        if not wt_pattern.search(head):
            continue
        role = _detect_role_from_text(head)
        if role in result and (role, sid) not in seen_sessions:
            seen_sessions.add((role, sid))
            result[role].append((sid, tpath))

    return result


def collect_lane_token_usage(
    ledger: FactoryLedger,
    lane: LaneRecord,
    *,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
    agy_brain_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Collect AGY transcript token usage for a lane, recording explicit unobserved rows when missing."""
    sessions = discover_agy_sessions_for_lane(lane, herdr_agents=herdr_agents, agy_brain_dir=agy_brain_dir)
    recorded: list[dict[str, Any]] = []
    for role in _lane_roles(lane):
        role_observed = False
        for sid, tpath in sessions.get(role, []):
            rows = parse_agy_transcript(tpath)
            for item in rows:
                role_observed = True
                rec = ledger.upsert_token_usage(
                    lane_id=lane.lane_id,
                    scope="lane_agent",
                    runtime="agy",
                    role=role,
                    model=str(item["model"]),
                    session_id=sid,
                    status="observed",
                    input_tokens=int(item["input_tokens"]),
                    cache_read_tokens=int(item["cache_read_tokens"]),
                    cache_write_tokens=int(item["cache_write_tokens"]),
                    output_tokens=int(item["output_tokens"]),
                    reasoning_tokens=int(item["reasoning_tokens"]),
                    api_calls=int(item["api_calls"]),
                    cost_usd=None,
                    source="agy_transcript",
                )
                recorded.append(rec.to_dict())
        if role_observed:
            ledger.delete_unobserved_token_usage(lane.lane_id, role, scope="lane_agent")
        else:
            default_model = {
                "orch": MODEL_ORCHESTRATOR,
                "brain": MODEL_BRAIN,
                "build": lane.builder_model,
            }.get(role, "unknown")
            rec = ledger.upsert_token_usage(
                lane_id=lane.lane_id,
                scope="lane_agent",
                runtime="agy",
                role=role,
                model=default_model,
                session_id="",
                status="unobserved",
                input_tokens=0,
                cache_read_tokens=0,
                cache_write_tokens=0,
                output_tokens=0,
                reasoning_tokens=0,
                api_calls=0,
                cost_usd=None,
                source="none",
            )
            recorded.append(rec.to_dict())
    return recorded


def sync_jev_token_usage(ledger: FactoryLedger, calibration_log: Path | None = None) -> int:
    """Sync Jev ask rows from jev-calibration.jsonl into token_usage idempotently."""
    log_path = calibration_log or DEFAULT_CALIBRATION_LOG
    if not log_path.is_file():
        return 0
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    with log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("kind") == "shadow":
                continue
            gate = str(row.get("gate") or "").strip()
            if not gate:
                continue
            lane_id = str(row.get("lane_id") or "")
            model = str(row.get("model") or "jev")
            key = (lane_id, gate, model)
            bucket = grouped.setdefault(
                key,
                {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "api_calls": 0,
                    "cost_usd": 0.0,
                    "has_cost": False,
                },
            )
            tok = row.get("input_tokens")
            if isinstance(tok, (int, float)) and not isinstance(tok, bool):
                bucket["input_tokens"] += int(tok)
            out_tok = row.get("output_tokens")
            if isinstance(out_tok, (int, float)) and not isinstance(out_tok, bool):
                bucket["output_tokens"] += int(out_tok)
            cost = row.get("cost_usd")
            if isinstance(cost, (int, float)) and not isinstance(cost, bool):
                bucket["cost_usd"] += float(cost)
                bucket["has_cost"] = True
            bucket["api_calls"] += 1

    count = 0
    for (lane_id, gate, model), agg in grouped.items():
        ledger.upsert_token_usage(
            lane_id=lane_id,
            scope="jev_gate",
            runtime="jev",
            role=f"jev:{gate}",
            model=model,
            session_id="",
            status="observed",
            input_tokens=agg["input_tokens"],
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=agg["output_tokens"],
            reasoning_tokens=0,
            api_calls=agg["api_calls"],
            cost_usd=round(agg["cost_usd"], 8) if agg["has_cost"] else None,
            source="jev_jsonl",
        )
        count += 1
    return count


def record_opencode_usage(
    ledger: FactoryLedger,
    *,
    model: str,
    session_id: str,
    usage: Mapping[str, Any] | None,
    lane_id: str = "",
    role: str = "advisor",
    scope: str = "advisor_llm",
) -> dict[str, Any]:
    """Normalize OpenAI-compatible Chat Completions usage honoring Wiki accounting invariants."""
    if not usage:
        rec = ledger.upsert_token_usage(
            lane_id=lane_id,
            scope=scope,
            runtime="opencode_go",
            role=role,
            model=model,
            session_id=session_id,
            status="unobserved",
            input_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=0,
            reasoning_tokens=0,
            api_calls=1,
            cost_usd=None,
            source="none",
        )
        return rec.to_dict()

    prompt_details = usage.get("prompt_tokens_details")
    if not isinstance(prompt_details, Mapping):
        prompt_details = {}
    completion_details = usage.get("completion_tokens_details")
    if not isinstance(completion_details, Mapping):
        completion_details = {}

    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    cache_read = int(prompt_details.get("cached_tokens") or usage.get("cache_read_tokens") or 0)
    uncached_input = max(0, prompt_tokens - cache_read)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    reasoning_tokens = int(completion_details.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)

    rec = ledger.upsert_token_usage(
        lane_id=lane_id,
        scope=scope,
        runtime="opencode_go",
        role=role,
        model=model,
        session_id=session_id,
        status="observed",
        input_tokens=uncached_input,
        cache_read_tokens=max(0, cache_read),
        cache_write_tokens=0,
        output_tokens=max(0, completion_tokens),
        reasoning_tokens=max(0, reasoning_tokens),
        api_calls=1,
        cost_usd=None,
        source="opencode_api",
    )
    return rec.to_dict()
