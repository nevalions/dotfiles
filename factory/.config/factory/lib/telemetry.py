"""Telemetry, token accounting, failure classification, and pipeline versioning for factory-ctl."""

from __future__ import annotations

from datetime import datetime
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
from .skills_inventory import (
    discover_agy_skills,
    is_skill_telemetry_enabled,
    load_skills_config,
)

DEFAULT_AGY_BRAIN_DIR = Path.home() / ".gemini/antigravity-cli/brain"
CORE_PROMPT_FILES = ("ceo.md", "orchestrator.md", "brain.md", "builder.md")
_FALLBACK_MAX_LINES = 64
_FALLBACK_MAX_BYTES = 256 * 1024
_SKILL_READ_TOOLS = frozenset(("read_file", "view_file"))
_ROLE_NAME_MAP = {"orchestrator": "orch", "brain": "brain", "builder": "build"}
_ROLE_DIRECTIVE_RE = re.compile(r"\bLoad\s+\S*?(orchestrator|brain|builder)\.md\b", re.IGNORECASE)
_ROLE_PATH_RE = re.compile(r"(?:prompts|prompt-variants/[^/\s]+)/(orchestrator|brain|builder)\.md\b")
_ROLE_BARE_RE = re.compile(r"\b(orchestrator|brain|builder)\.md\b")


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
    if "agy_eligibility_error" in text or "eligibility check failed" in text or "loadcodeassist" in text:
        return "agy_eligibility_error"
    if "agy_model_error" in text or "plan model not specified" in text:
        return "agy_model_error"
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
        or usage.get("thinking_tokens")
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
    for pattern in (_ROLE_DIRECTIVE_RE, _ROLE_PATH_RE, _ROLE_BARE_RE):
        match = pattern.search(text)
        if match is not None:
            return _ROLE_NAME_MAP[match.group(1).lower()]
    return None


def format_agent_name(prefix: str, lane_id: str) -> str:
    base = re.sub(r"[^a-z0-9_-]+", "-", lane_id.lower()).strip("-")
    max_len = 32 - len(prefix) - 1
    if len(base) <= max_len:
        return f"{prefix}-{base}"

    digest = hashlib.sha256(lane_id.strip().lower().encode("utf-8")).hexdigest()[:4]
    if max_len <= len(digest) + 2:
        return f"{prefix}-{digest[:max(1, max_len)]}"

    tail_cap = min(10, max(4, (max_len - len(digest) - 2) // 2))
    parts = [p for p in base.split("-") if p]
    tail = ""
    if len(parts) > 1:
        acc: list[str] = []
        for part in reversed(parts[1:]):
            candidate = "-".join([part, *acc])
            if len(candidate) <= tail_cap:
                acc.insert(0, part)
            else:
                break
        tail = "-".join(acc)
    if not tail:
        tail = base[-tail_cap:].lstrip("-_")

    if tail:
        head_budget = max_len - len(digest) - len(tail) - 2
        if head_budget >= 1:
            head = base[:head_budget].rstrip("-_")
            if head:
                return f"{prefix}-{head}-{digest}-{tail}"

    if not tail:
        head_only = base[: max_len - len(digest) - 1].rstrip("-_")
        if head_only:
            return f"{prefix}-{head_only}-{digest}"
    if tail:
        rem = max_len - len(digest) - 1
        tail_trimmed = tail[-rem:].lstrip("-_") if rem > 0 else ""
        if tail_trimmed:
            return f"{prefix}-{digest}-{tail_trimmed}"
    return f"{prefix}-{digest[:max_len]}"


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
    name_to_role: dict[str, str] = {}
    for r in roles:
        name_to_role[format_agent_name(r, lane.lane_id)] = r
        name_to_role[f"{r}-{lane.lane_id}"] = r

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


def _is_safe_conversation_id(conv_id: str | None, brain_root: Path) -> bool:
    if not conv_id:
        return False
    if "/" in conv_id or "\\" in conv_id or ".." in conv_id:
        return False
    try:
        return (brain_root / conv_id).resolve().parent == brain_root.resolve()
    except OSError:
        return False


def discover_subagent_transcripts(
    transcript_path: Path,
    *,
    agy_brain_dir: Path | None = None,
    _visited: set[str] | None = None,
) -> list[tuple[str, Path | None]]:
    """Discover child subagent transcripts invoked from an AGY transcript."""
    visited = _visited if _visited is not None else set()
    real_transcript = os.path.realpath(transcript_path)
    if real_transcript in visited or not transcript_path.is_file():
        return []
    visited.add(real_transcript)

    brain_root = agy_brain_dir or DEFAULT_AGY_BRAIN_DIR
    pending_calls: list[dict[str, Any]] = []
    pending_by_id: dict[str, dict[str, Any]] = {}
    results: list[tuple[str, Path | None]] = []
    seen_ids: set[str] = set()

    def _add_result(conv_id: str, child_path: Path | None) -> None:
        if conv_id in seen_ids:
            return
        seen_ids.add(conv_id)
        results.append((conv_id, child_path))

    try:
        handle = transcript_path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return []

    with handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, Mapping):
                continue

            rtype = str(row.get("type") or "").strip().upper()
            payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}

            if rtype == "PLANNER_RESPONSE":
                raw_calls = row.get("tool_calls")
                if not isinstance(raw_calls, list):
                    raw_calls = payload.get("tool_calls") if isinstance(payload.get("tool_calls"), list) else []
                for tc in raw_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    tc_id = str(tc.get("id") or tc.get("tool_call_id") or tc.get("call_id") or "").strip()
                    call_obj = {"name": str(tc.get("name") or "").strip(), "id": tc_id}
                    pending_calls.append(call_obj)
                    if tc_id:
                        pending_by_id[tc_id] = call_obj
                continue

            if rtype in {"GENERIC", "TOOL_RESULT"}:
                call_id = str(row.get("tool_call_id") or row.get("call_id") or payload.get("tool_call_id") or "").strip()
                paired: dict[str, Any] | None = None
                if call_id and call_id in pending_by_id:
                    paired = pending_by_id.pop(call_id)
                    if paired in pending_calls:
                        pending_calls.remove(paired)
                elif pending_calls:
                    paired = pending_calls.pop(0)
                    if paired.get("id"):
                        pending_by_id.pop(paired["id"], None)
                if paired is None or paired["name"] != "invoke_subagent":
                    continue

                conv_id = _extract_conversation_id(row)
                if _is_safe_conversation_id(conv_id, brain_root):
                    assert conv_id is not None
                    child_path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
                    if child_path.is_file():
                        if os.path.realpath(child_path) not in visited:
                            _add_result(conv_id, child_path)
                            for sub_id, sub_path in discover_subagent_transcripts(
                                child_path,
                                agy_brain_dir=brain_root,
                                _visited=visited,
                            ):
                                _add_result(sub_id, sub_path)
                    else:
                        _add_result(conv_id, None)
                else:
                    _add_result("", None)

    return results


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
    subagent_entries: list[tuple[str, Path | None]] = []
    seen_subagents: set[str] = set()

    for role in _lane_roles(lane):
        role_observed = False
        for sid, tpath in sessions.get(role, []):
            for sub_id, sub_path in discover_subagent_transcripts(tpath, agy_brain_dir=agy_brain_dir):
                if sub_id not in seen_subagents:
                    seen_subagents.add(sub_id)
                    subagent_entries.append((sub_id, sub_path))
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
            brain_model = str((lane.pipeline_meta or {}).get("brain_model") or "").strip() or MODEL_BRAIN
            default_model = {
                "orch": MODEL_ORCHESTRATOR,
                "brain": brain_model,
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

    if subagent_entries:
        ledger.delete_unobserved_token_usage(lane.lane_id, "subagent", scope="lane_agent")
        unobserved_subagents: list[str] = []
        seen_unobserved: set[str] = set()
        for sub_id, sub_path in subagent_entries:
            if sub_path is None:
                if sub_id not in seen_unobserved:
                    seen_unobserved.add(sub_id)
                    unobserved_subagents.append(sub_id)
                continue
            rows = parse_agy_transcript(sub_path)
            if not rows:
                if sub_id not in seen_unobserved:
                    seen_unobserved.add(sub_id)
                    unobserved_subagents.append(sub_id)
                continue
            for item in rows:
                rec = ledger.upsert_token_usage(
                    lane_id=lane.lane_id,
                    scope="lane_agent",
                    runtime="agy",
                    role="subagent",
                    model=str(item["model"]),
                    session_id=sub_id,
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
        for sub_id in unobserved_subagents:
            rec = ledger.upsert_token_usage(
                lane_id=lane.lane_id,
                scope="lane_agent",
                runtime="agy",
                role="subagent",
                model="unknown",
                session_id=sub_id,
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


def _extract_hq_session_ids(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [value]
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            out.append(item.strip())
        elif isinstance(item, Mapping):
            raw = item.get("session_id") or item.get("id") or item.get("value")
            if isinstance(raw, str) and raw.strip():
                out.append(raw.strip())
    return out


def sync_hq_singleton_tokens(
    ledger: FactoryLedger,
    *,
    hq_sessions_path: Path | None = None,
    agy_brain_dir: Path | None = None,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
) -> int:
    """Sync AGY transcript token usage for HQ singleton agents (`ceo`, `proactive`)."""
    brain_root = agy_brain_dir or DEFAULT_AGY_BRAIN_DIR
    sessions_file = hq_sessions_path or (ledger.db_path.parent / "hq-sessions.json")
    candidates: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add_candidate(role: str, raw_sid: str) -> None:
        sid = raw_sid.strip()
        if not _is_safe_conversation_id(sid, brain_root):
            return
        key = (role, sid)
        if key not in seen:
            seen.add(key)
            candidates.append(key)

    if sessions_file.is_file():
        try:
            doc = json.loads(sessions_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            doc = None
        if isinstance(doc, Mapping):
            for role in ("ceo", "proactive"):
                for sid in _extract_hq_session_ids(doc.get(role)):
                    _add_candidate(role, sid)

    for agent in herdr_agents or ():
        if not isinstance(agent, Mapping):
            continue
        role = str(agent.get("name") or "").strip()
        if role not in ("ceo", "proactive"):
            continue
        sess = agent.get("agent_session")
        if isinstance(sess, Mapping) and sess.get("kind") == "id":
            raw_sid = sess.get("value") or sess.get("id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                _add_candidate(role, raw_sid)

    if not candidates or not brain_root.is_dir():
        return 0

    upserted = 0
    for role, sid in candidates:
        tpath = brain_root / sid / ".system_generated" / "logs" / "transcript.jsonl"
        if not tpath.is_file():
            continue
        for item in parse_agy_transcript(tpath):
            ledger.upsert_token_usage(
                lane_id="",
                scope="hq_singleton",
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
            upserted += 1
    return upserted


def sync_incremental_tokens(
    ledger: FactoryLedger,
    *,
    lanes: Sequence[LaneRecord] | None = None,
    calibration_log: Path | None = None,
    agy_brain_dir: Path | None = None,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
    recent_unobserved_window_s: float = 86400.0,
) -> None:
    """Best-effort incremental token sync for Jev logs plus active or unsynced local lanes."""
    if calibration_log is not None:
        try:
            sync_jev_token_usage(ledger, calibration_log)
        except Exception:
            pass
    try:
        sync_hq_singleton_tokens(ledger, agy_brain_dir=agy_brain_dir, herdr_agents=herdr_agents)
    except Exception:
        pass
    if agy_brain_dir is None or not Path(agy_brain_dir).is_dir():
        return
    try:
        all_lanes = list(lanes) if lanes is not None else ledger.list_lanes(active_only=False)
        existing_rows = ledger.list_token_usage(scope="lane_agent")
    except Exception:
        return
    recorded_lanes = {r.lane_id for r in existing_rows if r.lane_id}
    observed_lanes = {r.lane_id for r in existing_rows if r.lane_id and r.status == "observed"}
    now = time.time()
    for ln in all_lanes:
        if getattr(ln, "machine", None):
            continue
        is_active = ln.status not in ("DONE", "CLEANED", "CANCELLED")
        recently_updated = (now - float(ln.updated_at or 0.0)) <= recent_unobserved_window_s
        if is_active or (ln.lane_id not in recorded_lanes) or (ln.lane_id not in observed_lanes and recently_updated):
            try:
                collect_lane_token_usage(
                    ledger,
                    ln,
                    herdr_agents=herdr_agents,
                    agy_brain_dir=agy_brain_dir,
                )
            except Exception:
                pass


def record_llm_usage(
    ledger: FactoryLedger,
    *,
    model: str,
    session_id: str,
    usage: Mapping[str, Any] | None,
    runtime: str = "opencode_go",
    source: str = "opencode_api",
    lane_id: str = "",
    role: str = "advisor",
    scope: str = "advisor_llm",
) -> dict[str, Any]:
    """Normalize OpenAI-compatible Chat Completions usage honoring Wiki accounting invariants."""
    if not usage:
        rec = ledger.upsert_token_usage(
            lane_id=lane_id,
            scope=scope,
            runtime=runtime,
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
        runtime=runtime,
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
        source=source,
    )
    return rec.to_dict()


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
    """Record OpenCode Go usage via the shared OpenAI-compatible usage normalizer."""
    return record_llm_usage(
        ledger,
        model=model,
        session_id=session_id,
        usage=usage,
        runtime="opencode_go",
        source="opencode_api",
        lane_id=lane_id,
        role=role,
        scope=scope,
    )


_CONVERSATION_ID_RE = re.compile(r'"?conversationId"?\s*[:=]\s*"?([A-Za-z0-9_-]{6,})"?')
_DENIED_MARKERS = ("permission denied", "denied by", "matches user-configured deny rule", "access denied")


def _extract_skill_target(args: Mapping[str, Any]) -> str:
    for key in ("Path", "path", "file_path", "target_file", "filename"):
        val = args.get(key)
        if isinstance(val, str):
            s = val.strip()
            while len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
                s = s[1:-1].strip()
            if s:
                return s
    return ""


def _resolve_skill_from_target(
    target_path: str,
    skill_index_by_realpath: Mapping[str, Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    if not target_path:
        return None
    if target_path in skill_index_by_realpath:
        return skill_index_by_realpath[target_path]
    real = os.path.realpath(target_path)
    return skill_index_by_realpath.get(real)


def _is_denied_generic(status: str, content_text: str) -> bool:
    if status == "DENIED":
        return True
    low = content_text.lower()
    return any(marker in low for marker in _DENIED_MARKERS)


def _extract_conversation_id(row: Mapping[str, Any]) -> str | None:
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    for container in (row, payload):
        for key in ("content", "result", "output", "text"):
            val = container.get(key)
            if isinstance(val, Mapping) and val.get("conversationId"):
                return str(val["conversationId"]).strip()
            if isinstance(val, str) and val:
                m = _CONVERSATION_ID_RE.search(val)
                if m:
                    return m.group(1)
    return None


_TOP_LEVEL_TOKEN_KEYS: tuple[str, ...] = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "reasoning_tokens",
    "prompt_tokens",
    "completion_tokens",
)


def _extract_row_timestamp(row: Mapping[str, Any]) -> float | None:
    for key in ("timestamp", "created_at", "ts"):
        val = row.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return float(val)
        if isinstance(val, str):
            text = val.strip()
            if not text:
                continue
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                return datetime.fromisoformat(text).timestamp()
            except ValueError:
                continue
    return None


def _has_usage_dict(row: Mapping[str, Any]) -> bool:
    payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
    if any(
        isinstance(container.get(key), Mapping)
        for container in (row, payload)
        for key in ("usage", "usageMetadata")
    ):
        return True
    return any(
        isinstance(container.get(key), (int, float)) and not isinstance(container.get(key), bool)
        for container in (row, payload)
        for key in _TOP_LEVEL_TOKEN_KEYS
    )


def extract_agy_skill_events(
    transcript_path: Path,
    skill_index_by_realpath: Mapping[str, Mapping[str, Any]],
    *,
    agy_brain_dir: Path | None = None,
    role: str = "build",
    parent_session_hash: str = "",
    _visited: set[str] | None = None,
) -> dict[str, Any]:
    """Stream an AGY transcript.jsonl and extract verified skill load, denied/failed, and subagent events."""
    visited = _visited if _visited is not None else set()
    real_transcript = os.path.realpath(transcript_path)
    session_id = transcript_path.parent.parent.parent.name or transcript_path.stem
    session_hash = _sha256_text(session_id)[:16]
    if real_transcript in visited or not transcript_path.is_file():
        return {
            "session_hash": session_hash,
            "parent_session_hash": parent_session_hash,
            "role": role,
            "model": "unknown",
            "elapsed_ms": None,
            "tool_calls": None,
            "usage": None,
            "events": [],
            "children": [],
        }
    visited.add(real_transcript)

    pending_calls: list[dict[str, Any]] = []
    pending_by_id: dict[str, dict[str, Any]] = {}
    model = "unknown"
    planner_count = 0
    tool_call_count = 0
    has_usage = False
    usage_totals = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
    }
    first_ts: float | None = None
    last_ts: float | None = None
    explicit_elapsed_ms = 0
    has_explicit_elapsed = False

    skill_stats: dict[tuple[str, str, str], dict[str, Any]] = {}
    unobserved_events: list[dict[str, Any]] = []
    children: list[dict[str, Any]] = []

    known_by_id: dict[str, Mapping[str, Any]] = {}
    for entry in skill_index_by_realpath.values():
        sid = str(entry.get("skill_id") or "")
        if sid and sid not in known_by_id:
            known_by_id[sid] = entry

    def _bump_skill(entry: Mapping[str, Any], evidence_kind: str, *, inc_read: int = 1) -> None:
        sid = str(entry.get("skill_id") or "")
        rev = str(entry.get("skill_revision") or "")
        tier = str(entry.get("tier") or "")
        key = (sid, rev, evidence_kind)
        if key not in skill_stats:
            skill_stats[key] = {
                "skill_id": sid,
                "skill_revision": rev,
                "skill_tier": tier,
                "evidence_kind": evidence_kind,
                "measurement_status": "observed",
                "read_count": 0,
                "role": role,
                "session_hash": session_hash,
                "parent_session_hash": parent_session_hash,
            }
        skill_stats[key]["read_count"] += inc_read

    with transcript_path.open("r", encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, Mapping):
                continue

            ts = _extract_row_timestamp(row)
            if ts is not None:
                if first_ts is None:
                    first_ts = ts
                last_ts = ts
            for dur_key in ("elapsed_ms", "duration_ms"):
                dur_val = row.get(dur_key)
                if isinstance(dur_val, (int, float)) and not isinstance(dur_val, bool):
                    explicit_elapsed_ms += max(0, int(dur_val))
                    has_explicit_elapsed = True

            rtype = str(row.get("type") or "").strip().upper()
            payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}

            if rtype == "USER_INPUT":
                text = str(row.get("content") or payload.get("content") or row.get("text") or "")
                for sid, entry in known_by_id.items():
                    if re.search(rf"(?:^|[\s$/`'\"]){re.escape(sid)}(?:$|[\s/`'\",.:;])", f" {text} "):
                        _bump_skill(entry, "requested", inc_read=0)
                continue

            if rtype == "PLANNER_RESPONSE":
                planner_count += 1
                row_model = str(row.get("model") or row.get("modelVersion") or payload.get("model") or "").strip()
                if row_model:
                    model = row_model
                if _has_usage_dict(row):
                    has_usage = True
                    u = _extract_agy_usage(row)
                    for k in usage_totals:
                        usage_totals[k] += u[k]
                raw_calls = row.get("tool_calls")
                if not isinstance(raw_calls, list):
                    raw_calls = payload.get("tool_calls") if isinstance(payload.get("tool_calls"), list) else []
                for tc in raw_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    tool_call_count += 1
                    tc_id = str(tc.get("id") or tc.get("tool_call_id") or tc.get("call_id") or "").strip()
                    tc_args = tc.get("args") if isinstance(tc.get("args"), Mapping) else tc.get("arguments")
                    if not isinstance(tc_args, Mapping):
                        tc_args = {}
                    call_obj = {
                        "name": str(tc.get("name") or "").strip(),
                        "args": tc_args,
                        "id": tc_id,
                    }
                    pending_calls.append(call_obj)
                    if tc_id:
                        pending_by_id[tc_id] = call_obj
                continue

            if rtype in {"GENERIC", "TOOL_RESULT"}:
                call_id = str(row.get("tool_call_id") or row.get("call_id") or payload.get("tool_call_id") or "").strip()
                paired: dict[str, Any] | None = None
                if call_id and call_id in pending_by_id:
                    paired = pending_by_id.pop(call_id)
                    if paired in pending_calls:
                        pending_calls.remove(paired)
                elif pending_calls:
                    paired = pending_calls.pop(0)
                    if paired.get("id"):
                        pending_by_id.pop(paired["id"], None)
                if paired is None:
                    continue

                status = str(row.get("status") or payload.get("status") or "").strip().upper()
                raw_content = row.get("content") if "content" in row else payload.get("content")
                content_text = (
                    raw_content
                    if isinstance(raw_content, str)
                    else json.dumps(raw_content, ensure_ascii=False)
                    if raw_content is not None
                    else ""
                )
                err_text = str(row.get("error") or payload.get("error") or "")
                combined_err = f"{content_text} {err_text}".strip()

                cname = paired["name"]
                if cname in _SKILL_READ_TOOLS:
                    target = _extract_skill_target(paired["args"])
                    entry = _resolve_skill_from_target(target, skill_index_by_realpath)
                    if entry is not None:
                        if _is_denied_generic(status, combined_err):
                            _bump_skill(entry, "denied_read", inc_read=1)
                        elif status == "DONE" and not err_text:
                            _bump_skill(entry, "loaded", inc_read=1)
                        else:
                            _bump_skill(entry, "failed_read", inc_read=1)
                elif cname == "invoke_subagent":
                    conv_id = _extract_conversation_id(row)
                    brain_root = agy_brain_dir or DEFAULT_AGY_BRAIN_DIR
                    child_path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl" if conv_id else None
                    if child_path is not None and child_path.is_file():
                        child_res = extract_agy_skill_events(
                            child_path,
                            skill_index_by_realpath,
                            agy_brain_dir=brain_root,
                            role="subagent",
                            parent_session_hash=session_hash,
                            _visited=visited,
                        )
                        children.append(child_res)
                    else:
                        unobserved_events.append(
                            {
                                "skill_id": "__subagent__",
                                "skill_revision": "",
                                "skill_tier": "",
                                "evidence_kind": "unobserved",
                                "measurement_status": "unobserved",
                                "read_count": 0,
                                "role": "subagent",
                                "session_hash": _sha256_text(conv_id or f"{session_id}:unlinked")[:16],
                                "parent_session_hash": session_hash,
                            }
                        )

    for leftover in pending_calls:
        if leftover["name"] in _SKILL_READ_TOOLS:
            target = _extract_skill_target(leftover["args"])
            entry = _resolve_skill_from_target(target, skill_index_by_realpath)
            if entry is not None:
                _bump_skill(entry, "failed_read", inc_read=1)

    elapsed_ms: int | None = None
    if has_explicit_elapsed:
        elapsed_ms = explicit_elapsed_ms
    elif first_ts is not None and last_ts is not None and last_ts >= first_ts:
        elapsed_ms = int(round((last_ts - first_ts) * 1000.0))

    return {
        "session_hash": session_hash,
        "parent_session_hash": parent_session_hash,
        "role": role,
        "model": model,
        "elapsed_ms": elapsed_ms,
        "tool_calls": tool_call_count if planner_count > 0 else None,
        "usage": dict(usage_totals) if has_usage else None,
        "events": list(skill_stats.values()) + unobserved_events,
        "children": children,
    }


def parse_agy_stream_json(
    lines: Sequence[str],
    skill_index_by_realpath: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Parse headless `agy --print --output-format stream-json` output lines."""
    pending_calls: list[dict[str, Any]] = []
    pending_by_id: dict[str, dict[str, Any]] = {}
    skill_events: dict[tuple[str, str, str], dict[str, Any]] = {}
    tool_calls = 0
    api_calls = 0
    has_usage = False
    conversation_id = ""
    usage_totals = {
        "input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "output_tokens": 0,
        "reasoning_tokens": 0,
    }
    elapsed_ms: int | None = None
    elapsed_accum_ms = 0
    has_step_duration = False
    model = "unknown"
    text_parts: list[str] = []
    delta_parts: list[str] = []
    final_result_text: str | None = None

    def _record_ev(entry: Mapping[str, Any], evidence_kind: str) -> None:
        sid = str(entry.get("skill_id") or "")
        rev = str(entry.get("skill_revision") or "")
        tier = str(entry.get("tier") or "")
        key = (sid, rev, evidence_kind)
        if key not in skill_events:
            skill_events[key] = {
                "skill_id": sid,
                "skill_revision": rev,
                "skill_tier": tier,
                "evidence_kind": evidence_kind,
                "read_count": 0,
            }
        skill_events[key]["read_count"] += 1

    for raw in lines:
        line = str(raw).strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, Mapping):
            continue

        ev_name = str(row.get("event") or "").strip().lower()
        if ev_name == "init":
            init_obj = row.get("init") if isinstance(row.get("init"), Mapping) else {}
            if init_obj.get("model"):
                model = str(init_obj["model"]).strip()
            conv_val = row.get("conversation_id") or init_obj.get("conversation_id") or init_obj.get("session_id")
            if isinstance(conv_val, str) and conv_val.strip():
                conversation_id = conv_val.strip()
            continue
        if ev_name == "step_update":
            su = row.get("step_update") if isinstance(row.get("step_update"), Mapping) else {}
            st_type = str(su.get("step_type") or "").strip().lower()
            st_state = str(su.get("state") or "").strip().upper()
            if st_type == "agent_response":
                td = su.get("text_delta")
                if isinstance(td, str) and td:
                    delta_parts.append(td)
                if st_state == "DONE":
                    dur_s = su.get("duration_seconds")
                    if isinstance(dur_s, (int, float)) and not isinstance(dur_s, bool):
                        elapsed_accum_ms += int(round(float(dur_s) * 1000.0))
                        has_step_duration = True
                    if _has_usage_dict(su):
                        has_usage = True
                        api_calls += 1
                        u = _extract_agy_usage(su)
                        for k in usage_totals:
                            usage_totals[k] += u[k]
            elif st_type == "tool" and st_state in {"DONE", "OK", "SUCCESS", "ERROR", "DENIED", "FAILED", "CANCELLED"}:
                tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), Mapping) else {}
                tname = str(su.get("tool_name") or tinfo.get("name") or "").strip()
                if tname:
                    tool_calls += 1
                    params = tinfo.get("parameters") if isinstance(tinfo.get("parameters"), Mapping) else {}
                    if tname in _SKILL_READ_TOOLS:
                        entry = _resolve_skill_from_target(_extract_skill_target(params), skill_index_by_realpath)
                        if entry is not None:
                            out_text = str(tinfo.get("output") or tinfo.get("error") or su.get("error") or "")
                            if _is_denied_generic(st_state, out_text):
                                _record_ev(entry, "denied_read")
                            elif st_state in {"DONE", "OK", "SUCCESS"} and not tinfo.get("error"):
                                _record_ev(entry, "loaded")
                            else:
                                _record_ev(entry, "failed_read")
            continue
        if ev_name == "result":
            res_obj = row.get("result") if isinstance(row.get("result"), Mapping) else {}
            resp_text = res_obj.get("response") or res_obj.get("text")
            if isinstance(resp_text, str) and resp_text:
                final_result_text = resp_text
            for dur_key in ("elapsed_ms", "duration_ms"):
                if isinstance(res_obj.get(dur_key), (int, float)) and not isinstance(res_obj.get(dur_key), bool):
                    elapsed_ms = int(res_obj[dur_key])
            if _has_usage_dict(res_obj) and not has_usage:
                has_usage = True
                api_calls += 1
                u = _extract_agy_usage(res_obj)
                for k in usage_totals:
                    usage_totals[k] += u[k]
            continue

        if row.get("model"):
            model = str(row["model"]).strip()
        for dur_key in ("elapsed_ms", "duration_ms"):
            if isinstance(row.get(dur_key), (int, float)) and not isinstance(row.get(dur_key), bool):
                elapsed_ms = int(row[dur_key])
        if _has_usage_dict(row):
            has_usage = True
            api_calls += 1
            u = _extract_agy_usage(row)
            for k in usage_totals:
                usage_totals[k] += u[k]

        rtype = str(row.get("type") or "").strip().lower()
        if rtype in {"text", "assistant", "message", "result"}:
            msg_text = row.get("text") or row.get("content") or row.get("result")
            if isinstance(msg_text, str) and msg_text:
                text_parts.append(msg_text)

        if rtype in {"tool_call", "planner_response"}:
            calls = row.get("tool_calls") if isinstance(row.get("tool_calls"), list) else [row]
            for tc in calls:
                if not isinstance(tc, Mapping):
                    continue
                name = str(tc.get("name") or tc.get("tool") or "").strip()
                if not name:
                    continue
                tool_calls += 1
                args = tc.get("args") if isinstance(tc.get("args"), Mapping) else tc.get("arguments")
                if not isinstance(args, Mapping):
                    args = {}
                tc_id = str(tc.get("id") or tc.get("tool_call_id") or "").strip()
                obj = {"name": name, "args": args, "id": tc_id}
                pending_calls.append(obj)
                if tc_id:
                    pending_by_id[tc_id] = obj
        elif rtype in {"tool_result", "generic"}:
            cid = str(row.get("tool_call_id") or row.get("call_id") or "").strip()
            paired: dict[str, Any] | None = None
            if cid and cid in pending_by_id:
                paired = pending_by_id.pop(cid)
                if paired in pending_calls:
                    pending_calls.remove(paired)
            elif pending_calls:
                paired = pending_calls.pop(0)
                if paired.get("id"):
                    pending_by_id.pop(paired["id"], None)
            if paired is None:
                continue
            status = str(row.get("status") or ("ERROR" if row.get("is_error") else "DONE")).strip().upper()
            content = str(row.get("content") or row.get("error") or "")
            if paired["name"] in _SKILL_READ_TOOLS:
                entry = _resolve_skill_from_target(_extract_skill_target(paired["args"]), skill_index_by_realpath)
                if entry is not None:
                    if _is_denied_generic(status, content):
                        _record_ev(entry, "denied_read")
                    elif status in {"DONE", "OK", "SUCCESS"} and not row.get("is_error"):
                        _record_ev(entry, "loaded")
                    else:
                        _record_ev(entry, "failed_read")

    for leftover in pending_calls:
        if leftover["name"] in _SKILL_READ_TOOLS:
            entry = _resolve_skill_from_target(_extract_skill_target(leftover["args"]), skill_index_by_realpath)
            if entry is not None:
                _record_ev(entry, "failed_read")

    loaded_ids = sorted({ev["skill_id"] for ev in skill_events.values() if ev["evidence_kind"] == "loaded"})
    if elapsed_ms is None and has_step_duration:
        elapsed_ms = elapsed_accum_ms
    assistant_text = (
        final_result_text.strip()
        if final_result_text is not None
        else ("\n".join(text_parts).strip() or "".join(delta_parts).strip())
    )
    return {
        "model": model,
        "elapsed_ms": elapsed_ms,
        "tool_calls": tool_calls,
        "api_calls": max(1, api_calls) if has_usage else 0,
        "conversation_id": conversation_id,
        "usage": dict(usage_totals) if has_usage else None,
        "events": list(skill_events.values()),
        "loaded_skill_ids": loaded_ids,
        "assistant_text": assistant_text,
    }


def _lane_skill_outcome(lane: LaneRecord) -> str:
    status = (lane.status or "").strip().upper()
    if status in {"DONE", "CLEANED", "DELIVERED", "COMPLETED", "MERGED"}:
        return "pass"
    if status in {"BLOCKED_LANE", "FAILED", "BLOCKED", "CANCELLED"}:
        return "fail"
    return "unknown"


def _flatten_extracted_sessions(node: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    out = [node]
    for child in node.get("children") or []:
        out.extend(_flatten_extracted_sessions(child))
    return out


def collect_lane_skill_usage(
    ledger: FactoryLedger,
    lane: LaneRecord,
    *,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
    agy_brain_dir: Path | None = None,
    skills_config_path: Path | str | None = None,
    force: bool = False,
    home_dir: Path | str | None = None,
    skill_index_by_realpath: Mapping[str, Mapping[str, Any]] | None = None,
    source: str = "live",
) -> int:
    """Opt-in collection of AGY skill observations and attempt totals for one lane."""
    if not force and not is_skill_telemetry_enabled(skills_config_path):
        return 0
    if ledger.read_only:
        return 0

    cfg = load_skills_config(skills_config_path)
    retention_days = int(cfg.get("retention_days") or 30)
    try:
        ledger.purge_skill_data(older_than_ts=time.time() - retention_days * 86400.0)
    except Exception:
        pass

    try:
        if skill_index_by_realpath is not None:
            by_realpath = dict(skill_index_by_realpath)
            active_skills = list(by_realpath.values())
        else:
            ws_dir = Path(lane.worktree_path) if lane.worktree_path and Path(lane.worktree_path).exists() else Path(lane.repo_root)
            inv = discover_agy_skills(ws_dir, home_dir=home_dir, repo_root=lane.repo_root)
            by_realpath = inv["by_realpath"]
            active_skills = inv["active_skills"]

        sessions = discover_agy_sessions_for_lane(
            lane,
            herdr_agents=herdr_agents,
            agy_brain_dir=agy_brain_dir,
        )
    except Exception:
        return 0

    task_hash = _sha256_text(lane.issue_id or lane.lane_id)[:16]
    run_id = _sha256_text(lane.lane_id)[:16]
    retry_round = max(0, int(lane.repair_rounds or 0))
    attempt_id = _sha256_text(f"{lane.lane_id}:{retry_round}")[:16]
    outcome = _lane_skill_outcome(lane)
    written = 0

    total_elapsed: int | None = None
    total_tools: int | None = None
    total_usage: dict[str, int] | None = None
    primary_role = "build"
    for cand_role in ("build", "brain", "orch"):
        if sessions.get(cand_role):
            primary_role = cand_role
            break
    else:
        for cand_role in sorted(sessions):
            if sessions.get(cand_role):
                primary_role = cand_role
                break
    brain_model = str((lane.pipeline_meta or {}).get("brain_model") or "").strip() or MODEL_BRAIN
    primary_model = {
        "build": lane.builder_model or "unknown",
        "brain": brain_model,
        "orch": MODEL_ORCHESTRATOR,
    }.get(primary_role, lane.builder_model or "unknown")
    any_session = False

    try:
        for role, items in sorted(sessions.items()):
            for _sid, transcript_path in items:
                any_session = True
                extracted = extract_agy_skill_events(
                    transcript_path,
                    by_realpath,
                    agy_brain_dir=agy_brain_dir,
                    role=role,
                )
                if role == primary_role and extracted["model"] and extracted["model"] != "unknown":
                    primary_model = extracted["model"]

                for sess_node in _flatten_extracted_sessions(extracted):
                    u = sess_node.get("usage")
                    if isinstance(u, Mapping):
                        if total_usage is None:
                            total_usage = {k: 0 for k in ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens")}
                        for k in total_usage:
                            total_usage[k] += int(u.get(k) or 0)
                    if isinstance(sess_node.get("elapsed_ms"), int):
                        total_elapsed = (total_elapsed or 0) + int(sess_node["elapsed_ms"])
                    if isinstance(sess_node.get("tool_calls"), int):
                        total_tools = (total_tools or 0) + int(sess_node["tool_calls"])

                    sess_u = sess_node.get("usage") if isinstance(sess_node.get("usage"), Mapping) else None
                    for ev in sess_node.get("events") or []:
                        ledger.upsert_skill_observation(
                            task_hash=task_hash,
                            run_id=run_id,
                            attempt_id=attempt_id,
                            retry_round=retry_round,
                            source=source,
                            runtime="agy",
                            role=str(ev.get("role") or sess_node.get("role") or role),
                            model=str(sess_node.get("model") or primary_model),
                            session_hash=str(ev.get("session_hash") or sess_node.get("session_hash")),
                            parent_session_hash=str(ev.get("parent_session_hash") or sess_node.get("parent_session_hash") or ""),
                            skill_id=str(ev["skill_id"]),
                            skill_revision=str(ev.get("skill_revision") or ""),
                            skill_tier=str(ev.get("skill_tier") or ""),
                            evidence_kind=str(ev["evidence_kind"]),
                            measurement_status=str(ev.get("measurement_status") or "observed"),
                            read_count=int(ev.get("read_count") or 0),
                            outcome=outcome,
                            elapsed_ms=sess_node.get("elapsed_ms"),
                            tool_calls=sess_node.get("tool_calls"),
                            input_tokens=sess_u.get("input_tokens") if sess_u else None,
                            cache_read_tokens=sess_u.get("cache_read_tokens") if sess_u else None,
                            cache_write_tokens=sess_u.get("cache_write_tokens") if sess_u else None,
                            output_tokens=sess_u.get("output_tokens") if sess_u else None,
                            reasoning_tokens=sess_u.get("reasoning_tokens") if sess_u else None,
                        )
                        written += 1

        if any_session:
            for entry in active_skills:
                ledger.upsert_skill_observation(
                    task_hash=task_hash,
                    run_id=run_id,
                    attempt_id=attempt_id,
                    retry_round=retry_round,
                    source=source,
                    runtime="agy",
                    role=primary_role,
                    model=primary_model,
                    session_hash=attempt_id,
                    skill_id=str(entry.get("skill_id") or ""),
                    skill_revision=str(entry.get("skill_revision") or ""),
                    skill_tier=str(entry.get("tier") or ""),
                    evidence_kind="advertised",
                    measurement_status="observed",
                    read_count=0,
                    outcome=outcome,
                )
                written += 1

        ledger.upsert_skill_attempt_total(
            attempt_id=attempt_id,
            task_hash=task_hash,
            run_id=run_id,
            retry_round=retry_round,
            source=source,
            runtime="agy",
            role=primary_role,
            model=primary_model,
            measurement_status="observed" if any_session else "unobserved",
            outcome=outcome,
            elapsed_ms=total_elapsed,
            tool_calls=total_tools,
            input_tokens=total_usage.get("input_tokens") if total_usage else None,
            cache_read_tokens=total_usage.get("cache_read_tokens") if total_usage else None,
            cache_write_tokens=total_usage.get("cache_write_tokens") if total_usage else None,
            output_tokens=total_usage.get("output_tokens") if total_usage else None,
            reasoning_tokens=total_usage.get("reasoning_tokens") if total_usage else None,
        )
    except Exception:
        return written
    return written


def sync_incremental_skills(
    ledger: FactoryLedger,
    *,
    lanes: Sequence[LaneRecord] | None = None,
    agy_brain_dir: Path | None = None,
    herdr_agents: Sequence[Mapping[str, Any]] | None = None,
    skills_config_path: Path | str | None = None,
    home_dir: Path | str | None = None,
    force: bool = False,
    recent_unobserved_window_s: float = 86400.0,
) -> int:
    """Best-effort incremental skill sync for active, unsynced, or changed local lanes."""
    if not force and not is_skill_telemetry_enabled(skills_config_path):
        return 0
    if ledger.read_only:
        return 0
    if agy_brain_dir is None or not Path(agy_brain_dir).is_dir():
        return 0
    try:
        all_lanes = list(lanes) if lanes is not None else ledger.list_lanes(active_only=False)
        existing_rows = ledger.list_skill_attempt_totals(source="live")
    except Exception:
        return 0

    existing_by_attempt = {r.attempt_id: r for r in existing_rows if r.attempt_id}
    skill_index_cache: dict[tuple[str, str], dict[str, Mapping[str, Any]]] = {}
    now = time.time()
    written = 0

    for ln in all_lanes:
        if getattr(ln, "machine", None):
            continue
        retry_round = max(0, int(ln.repair_rounds or 0))
        attempt_id = _sha256_text(f"{ln.lane_id}:{retry_round}")[:16]
        existing = existing_by_attempt.get(attempt_id)
        is_active = ln.status not in ("DONE", "CLEANED", "CANCELLED")
        recently_updated = (now - float(ln.updated_at or 0.0)) <= recent_unobserved_window_s
        needs_sync = (
            force
            or is_active
            or existing is None
            or existing.outcome != _lane_skill_outcome(ln)
            or (existing.measurement_status == "unobserved" and recently_updated)
        )
        if not needs_sync:
            continue
        try:
            ws_dir = Path(ln.worktree_path) if ln.worktree_path and Path(ln.worktree_path).exists() else Path(ln.repo_root)
            cache_key = (str(ws_dir), str(ln.repo_root or ""))
            by_realpath = skill_index_cache.get(cache_key)
            if by_realpath is None:
                inv = discover_agy_skills(ws_dir, home_dir=home_dir, repo_root=ln.repo_root)
                by_realpath = dict(inv["by_realpath"])
                skill_index_cache[cache_key] = by_realpath
            written += collect_lane_skill_usage(
                ledger,
                ln,
                herdr_agents=herdr_agents,
                agy_brain_dir=agy_brain_dir,
                skills_config_path=skills_config_path,
                force=force,
                home_dir=home_dir,
                skill_index_by_realpath=by_realpath,
            )
        except Exception:
            pass
    return written
