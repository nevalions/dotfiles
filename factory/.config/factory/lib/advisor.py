"""Propose-only pipeline self-enhancement advisor combining Jev Gate 7 and OpenCode Go Flash."""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .beads import create_bead, list_open_beads
from .jev_questions import DEFAULT_CONFIG_DIR, FactoryJevRouter, read_secure_env_key
from .ledger import DEFAULT_STATE_DIR, FactoryLedger
from .llm_router import FlashRouter, post_json_with_socks_fallback
from .skills_report import compute_skills_report
from .stats import compute_stats, parse_since
from .telemetry import record_opencode_usage

DEFAULT_OPENCODE_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_OPENCODE_MODEL = "deepseek-v4.1-flash"
DEFAULT_ADVISOR_LATEST_PATH = DEFAULT_STATE_DIR / "advisor-latest.json"
DEFAULT_OPENCODE_ENV_PATHS = (
    DEFAULT_CONFIG_DIR / ".env",
    Path.home() / ".hermes" / ".env",
)

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)


def load_opencode_go_api_key(*, env_paths: Sequence[Path] | None = None) -> str:
    """Read OPENCODE_GO_API_KEY from os.environ or 0600-only .env files without mutating os.environ."""
    from_env = os.environ.get("OPENCODE_GO_API_KEY", "").strip()
    if from_env:
        return from_env
    paths = tuple(env_paths) if env_paths is not None else DEFAULT_OPENCODE_ENV_PATHS
    for path in paths:
        val = read_secure_env_key("OPENCODE_GO_API_KEY", env_path=path)
        if val:
            return val
    return ""


def _strip_code_fences(text: str) -> str:
    stripped = text.strip()
    m = _CODE_FENCE_RE.match(stripped)
    if m:
        return m.group(1).strip()
    return stripped


def _default_transport(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    return post_json_with_socks_fallback(url, headers, payload, timeout, response_label="OpenCode Go")


class OpenCodeGoClient:
    """Stdlib HTTP client for OpenCode Go Chat Completions with mandatory x-opencode-session header."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_OPENCODE_BASE_URL,
        model: str = DEFAULT_OPENCODE_MODEL,
        timeout: float = 30.0,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] | None = None,
        env_paths: Sequence[Path] | None = None,
    ) -> None:
        self.api_key = api_key if api_key is not None else load_opencode_go_api_key(env_paths=env_paths)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.transport = transport or _default_transport

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        session_id: str | None = None,
        temperature: float = 0.0,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise RuntimeError("OPENCODE_GO_API_KEY is not configured")
        sid = session_id or f"factory-advisor-{uuid.uuid4()}"
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "opencode/1.0",
            "x-opencode-session": sid,
        }
        req_payload = {
            "model": self.model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        raw_resp = self.transport(url, headers, req_payload, self.timeout)
        choices = raw_resp.get("choices") or []
        if not choices or not isinstance(choices[0], Mapping):
            raise ValueError("OpenCode Go response missing choices[0]")
        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "")
        cleaned = _strip_code_fences(content)
        parsed = json.loads(cleaned)
        if not isinstance(parsed, dict):
            raise ValueError("OpenCode Go assistant content must parse to a JSON object")
        return {
            "session_id": sid,
            "model": str(raw_resp.get("model") or self.model),
            "parsed": parsed,
            "usage": raw_resp.get("usage") if isinstance(raw_resp.get("usage"), Mapping) else None,
        }

    def summarize(
        self,
        *,
        compact_stats: Mapping[str, Any],
        jev_decision: Mapping[str, Any],
        baseline_recommendations: Sequence[Mapping[str, Any]],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        system_prompt = (
            "You are the Agent Factory Pipeline Advisor (propose-only). "
            "Analyze the bounded pipeline metrics and Jev Gate 7 verdict. "
            "Respond ONLY with valid JSON containing keys: "
            "'digest' (2-4 sentence summary) and 'recommendations' (array of objects with "
            "'priority' 0-3, 'category', 'title', 'rationale', 'proposed_action'). "
            "Never suggest bypassing safety gates or auto-mutating production configs."
        )
        user_payload = {
            "stats": compact_stats,
            "jev_gate7": jev_decision,
            "baseline_recommendations": list(baseline_recommendations),
        }
        res = self.chat_json(
            system_prompt=system_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False, sort_keys=True),
            session_id=session_id,
            temperature=0.2,
        )
        parsed = res["parsed"]
        recs = parsed.get("recommendations")
        if not isinstance(recs, list):
            recs = []
        clean_recs: list[dict[str, Any]] = []
        for item in recs:
            if not isinstance(item, Mapping):
                continue
            raw_prio = item.get("priority", 2)
            try:
                prio = max(0, min(3, int(raw_prio))) if raw_prio is not None else 2
            except (TypeError, ValueError):
                prio = 2
            clean_recs.append(
                {
                    "priority": prio,
                    "category": str(item.get("category") or "workflow"),
                    "title": str(item.get("title") or "").strip(),
                    "rationale": str(item.get("rationale") or "").strip(),
                    "proposed_action": str(item.get("proposed_action") or "").strip(),
                    "source": "opencode_go",
                }
            )
        clean_recs = [r for r in clean_recs if r["title"]]
        return {
            "session_id": res["session_id"],
            "model": res["model"],
            "digest": str(parsed.get("digest") or "").strip(),
            "recommendations": clean_recs,
            "usage": res["usage"],
        }


def _append_skill_recommendations(
    recs: list[dict[str, Any]],
    skills_report: Mapping[str, Any] | None,
) -> None:
    if not isinstance(skills_report, Mapping):
        return
    skills = skills_report.get("skills")
    if not isinstance(skills, Sequence):
        return

    seen_overlaps: set[tuple[str, str]] = set()
    eval_candidates: list[tuple[int, str, str, str]] = []
    for row in skills:
        if not isinstance(row, Mapping):
            continue
        skill_id = str(row.get("skill_id") or "").strip()
        if not skill_id:
            continue
        loads = int(row.get("observed_loads") or 0)
        tier1 = row.get("tier1") if isinstance(row.get("tier1"), Mapping) else {}
        tier2 = row.get("tier2") if isinstance(row.get("tier2"), Mapping) else {}
        tier3 = row.get("tier3") if isinstance(row.get("tier3"), Mapping) else {}
        rec = row.get("recommendation") if isinstance(row.get("recommendation"), Mapping) else {}
        action = str(rec.get("action") or "")
        reason = str(rec.get("reason") or "")

        if str(tier1.get("status") or "") == "fail":
            codes = ", ".join(str(c) for c in (tier1.get("finding_codes") or [])[:4]) or "tier1_error"
            recs.append(
                {
                    "priority": 1,
                    "category": "skill_maintenance",
                    "title": f"Fix Tier 1 static errors in skill '{skill_id}'",
                    "rationale": f"Tier 1 static preflight failed ({codes}); observed_loads={loads}.",
                    "proposed_action": f"Inspect '{skill_id}' SKILL.md references/paths and verify with factory-ctl skills eval --tier 1 --skill {skill_id}.",
                    "source": "skills_report",
                }
            )
        elif action in {"revise_description", "revise_instructions"}:
            action_label = "revise description" if action == "revise_description" else "revise instructions"
            delta_pp = tier3.get("pass_delta_pp")
            missed = int(tier3.get("missed_loads") or 0)
            recs.append(
                {
                    "priority": 2,
                    "category": "skill_maintenance",
                    "title": f"Skill '{skill_id}': {action_label}",
                    "rationale": f"Skill recommendation={action} ({reason}); observed_loads={loads}, pass_delta_pp={delta_pp}, missed_loads={missed}.",
                    "proposed_action": f"Review '{skill_id}' SKILL.md and re-run factory-ctl skills eval --skill {skill_id} after human review.",
                    "source": "skills_report",
                }
            )
        elif loads >= 5 and action in {"not_evaluated", "collect_more_evidence"}:
            eval_candidates.append((loads, skill_id, action, reason))

        for cand in tier2.get("candidates") or []:
            if not isinstance(cand, Mapping) or str(cand.get("verdict") or "") != "overlapping":
                continue
            peer_id = str(cand.get("peer_skill_id") or "").strip()
            if not peer_id or peer_id == skill_id:
                continue
            pair = (min(skill_id, peer_id), max(skill_id, peer_id))
            if pair in seen_overlaps:
                continue
            seen_overlaps.add(pair)
            recs.append(
                {
                    "priority": 3,
                    "category": "skill_overlap",
                    "title": f"Review semantic overlap: '{pair[0]}' vs '{pair[1]}'",
                    "rationale": "Tier 2 semantic overlap flagged both skills as overlapping.",
                    "proposed_action": "Run a near-miss routing test before any manual consolidation decision.",
                    "source": "skills_report",
                }
            )

    eval_candidates.sort(key=lambda item: (-item[0], item[1]))
    for loads, skill_id, action, reason in eval_candidates[:3]:
        recs.append(
            {
                "priority": 3,
                "category": "skill_evaluation",
                "title": f"Evaluate high-use skill '{skill_id}' ({loads} live loads)",
                "rationale": f"Skill '{skill_id}' has {loads} observed loads with status {action} ({reason}).",
                "proposed_action": f"Run factory-ctl skills eval --tier 1 --skill {skill_id} and paired Tier 3 trials.",
                "source": "skills_report",
            }
        )


def build_deterministic_recommendations(
    report: Mapping[str, Any],
    jev_decisions: Mapping[str, Any],
    *,
    skills_report: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Synthesize ranked, propose-only recommendations from pipeline metrics and Jev Gate 7."""
    recs: list[dict[str, Any]] = []
    failures = report.get("failures") or {}
    by_cat = failures.get("by_category") or {}
    summary = report.get("summary") or {}
    repairs = summary.get("repairs") or {}
    verdicts = report.get("verdicts") or {}

    for cat, count in sorted(by_cat.items(), key=lambda kv: (-int(kv[1]), str(kv[0]))):
        if int(count) >= 2 and cat != "cancelled":
            recs.append(
                {
                    "priority": 1,
                    "category": "failure_hotspot",
                    "title": f"Investigate recurring {cat} failures ({count} lanes)",
                    "rationale": f"{count} lanes failed or blocked under category '{cat}'.",
                    "proposed_action": f"Review recent blocker artifacts for '{cat}' and tighten preflight/prompt guidance.",
                    "source": "deterministic",
                }
            )

    cap_exceeded = int(verdicts.get("cap_exceeded_count") or 0)
    top_findings = repairs.get("top_findings") or []
    if cap_exceeded > 0 or (top_findings and int(top_findings[0].get("count", 0)) >= 3):
        top_key = str(top_findings[0]["key"]) if top_findings else "repair_cap_exceeded"
        recs.append(
            {
                "priority": 1,
                "category": "review_findings",
                "title": f"Address repeated review finding '{top_key}'",
                "rationale": f"cap_exceeded={cap_exceeded}; top finding '{top_key}' triggered repeatedly.",
                "proposed_action": "Add an explicit builder checklist item or prompt variant targeting this finding.",
                "source": "deterministic",
            }
        )

    for pv in report.get("pipeline_versions") or []:
        delta = pv.get("delta_vs_prev") or {}
        fail_delta = delta.get("failure_rate_delta")
        fp_delta = delta.get("first_pass_delta")
        if (fail_delta is not None and fail_delta >= 0.15) or (fp_delta is not None and fp_delta <= -0.15):
            recs.append(
                {
                    "priority": 0,
                    "category": "pipeline_regression",
                    "title": f"Inspect pipeline version {pv.get('version')} regression",
                    "rationale": f"Delta vs previous version: failure_rate_delta={fail_delta}, first_pass_delta={fp_delta}.",
                    "proposed_action": f"Compare {pv.get('summary')} against parent version {pv.get('parent_version')}.",
                    "source": "deterministic",
                }
            )

    for exp in report.get("experiments") or []:
        exp_id = str(exp.get("experiment_id") or "")
        for comp in exp.get("comparisons") or []:
            if comp.get("readiness") != "ready":
                continue
            fp_delta = comp.get("first_pass_delta")
            fail_delta = comp.get("failure_rate_delta")
            if (fp_delta is not None and fp_delta > 0.05) or (fail_delta is not None and fail_delta < -0.05):
                recs.append(
                    {
                        "priority": 2,
                        "category": "experiment_promotion",
                        "title": f"Consider promoting {exp_id} variant '{comp.get('treatment')}'",
                        "rationale": f"Ready cohort vs {comp.get('control')}: first_pass_delta={fp_delta}, failure_rate_delta={fail_delta}.",
                        "proposed_action": f"Review experiment {exp_id} metrics and update defaults if confirmed.",
                        "source": "deterministic",
                    }
                )

    tokens = report.get("tokens") or {}
    unobserved = int(tokens.get("unobserved_total") or 0)
    if unobserved > 0:
        recs.append(
            {
                "priority": 3,
                "category": "telemetry_coverage",
                "title": f"Improve token telemetry coverage ({unobserved} unobserved sessions)",
                "rationale": "Some agent sessions lacked AGY transcript linkage or runtime usage counters.",
                "proposed_action": "Verify Herdr pane.report_agent_session integration or pass --agy-brain-dir.",
                "source": "deterministic",
            }
        )

    _append_skill_recommendations(recs, skills_report)

    perms = report.get("permissions")
    if isinstance(perms, Mapping):
        for cand in list(perms.get("candidate_rules") or [])[:5]:
            if not isinstance(cand, Mapping):
                continue
            rule = str(cand.get("rule") or "").strip()
            target_sec = str(cand.get("target_section") or "lane.allow").strip()
            if not rule:
                continue
            recs.append(
                {
                    "priority": 2,
                    "category": "permissions",
                    "title": f"Allowlist candidate [{target_sec}]: {rule}",
                    "rationale": str(cand.get("rationale") or f"Repeatedly approved permission prompt for {rule}."),
                    "proposed_action": (
                        f"Review sample action ({cand.get('sample_action') or rule}) and, if safe, "
                        f"add \"{rule}\" to {target_sec} in factory/.config/factory/permissions.json."
                    ),
                    "source": "deterministic",
                }
            )

    action = str((jev_decisions.get("decision") or {}).get("action") or "")
    if action in ("investigate_regression", "fix_prompt_or_workflow", "adjust_model_tier") and not recs:
        recs.append(
            {
                "priority": 1,
                "category": "jev_gate7",
                "title": f"Jev Gate 7 flagged {action}",
                "rationale": str((jev_decisions.get("decision") or {}).get("reason") or "jev_signal"),
                "proposed_action": "Inspect recent pipeline stats and experiment cohorts before adjusting config.",
                "source": "jev_gate7",
            }
        )

    recs.sort(key=lambda r: (int(r.get("priority", 2)), str(r.get("title", ""))))
    return recs


def _compact_stats_for_llm(
    report: Mapping[str, Any],
    *,
    skills_report: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    summary = report.get("summary") or {}
    failures = report.get("failures") or {}
    out: dict[str, Any] = {
        "total_lanes": summary.get("total_lanes"),
        "completed_lanes": summary.get("completed_lanes"),
        "completion_rate": summary.get("completion_rate"),
        "first_pass": summary.get("first_pass"),
        "repairs": summary.get("repairs"),
        "failures": {
            "terminal_failed_lanes": failures.get("terminal_failed_lanes"),
            "currently_blocked_lanes": failures.get("currently_blocked_lanes"),
            "failure_rate": failures.get("failure_rate"),
            "by_category": failures.get("by_category"),
        },
        "pipeline_versions": (report.get("pipeline_versions") or [])[-5:],
        "experiments": report.get("experiments") or [],
        "tokens": report.get("tokens") or {},
    }
    perms = report.get("permissions")
    if isinstance(perms, Mapping):
        out["permissions"] = {
            "total_requests": perms.get("total_requests"),
            "open_count": perms.get("open_count"),
            "by_outcome": perms.get("by_outcome") or {},
            "wait_seconds": perms.get("wait_seconds") or {},
            "top_patterns": list(perms.get("top_patterns") or [])[:8],
            "candidate_rules": list(perms.get("candidate_rules") or [])[:5],
        }
    if isinstance(skills_report, Mapping):
        raw_skills = skills_report.get("skills") if isinstance(skills_report.get("skills"), Sequence) else []
        top_skills = [
            {
                "skill_id": s.get("skill_id"),
                "observed_loads": s.get("observed_loads"),
                "tier1_status": (s.get("tier1") or {}).get("status"),
                "tier3_status": (s.get("tier3") or {}).get("status"),
                "pass_delta_pp": (s.get("tier3") or {}).get("pass_delta_pp"),
                "recommendation": (s.get("recommendation") or {}).get("action"),
            }
            for s in raw_skills[:10]
            if isinstance(s, Mapping)
        ]
        out["skills"] = {
            "totals": skills_report.get("totals") or {},
            "top_skills": top_skills,
        }
    return out


def _normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", title.strip().lower())


def _fallback_digest(report: Mapping[str, Any], jev_decision: Mapping[str, Any], recs: Sequence[Mapping[str, Any]]) -> str:
    summary = report.get("summary") or {}
    failures = report.get("failures") or {}
    action = str((jev_decision.get("decision") or {}).get("action") or "hold")
    return (
        f"Lanes: {summary.get('completed_lanes', 0)}/{summary.get('total_lanes', 0)} completed, "
        f"failed={failures.get('terminal_failed_lanes', 0)}, "
        f"blocked={failures.get('currently_blocked_lanes', 0)}. "
        f"Jev Gate 7 action={action}. "
        f"Generated {len(recs)} propose-only recommendation(s)."
    )


def run_advisor(
    ledger: FactoryLedger,
    *,
    since: float | None = None,
    since_spec: str = "all",
    repo: str | None = None,
    calibration_log: Path | None = None,
    experiments_config: Mapping[str, Any] | None = None,
    agy_brain_dir: Path | None = None,
    sync_tokens: bool = True,
    use_jev: bool = True,
    use_llm: bool = True,
    include_skills: bool = True,
    jev_router: FactoryJevRouter | None = None,
    llm_client: OpenCodeGoClient | None = None,
    file_beads: bool = False,
    max_beads: int = 3,
    target_repo: Path | None = None,
    latest_path: Path | None = None,
) -> dict[str, Any]:
    """Run propose-only pipeline advisor (Jev Gate 7 + optional OpenCode Go Flash + optional opt-in Beads)."""
    eff_since = since if since is not None else parse_since(since_spec)
    report = compute_stats(
        ledger,
        since=eff_since,
        repo=repo,
        calibration_log=calibration_log,
        experiments_config=experiments_config,
        agy_brain_dir=agy_brain_dir,
        sync_tokens=sync_tokens,
        include_jev=True,
    )

    jev_result_dict: dict[str, Any] = {
        "gate": "pipeline_advisor",
        "active": False,
        "decision": {"action": "skipped", "reason": "use_jev_false"},
        "candidate": {},
        "unsure_keys": [],
        "probabilities": {},
    }
    if use_jev:
        router = jev_router or FactoryJevRouter(calibration_log=calibration_log)
        try:
            g7 = router.gate7_pipeline_advisor(
                summary=report["summary"],
                failures=report.get("failures") or {},
                pipeline_versions=report.get("pipeline_versions") or [],
                experiments=report.get("experiments") or [],
                repo_name=repo,
            )
            jev_result_dict = g7.to_dict()
        except Exception as exc:
            jev_result_dict = {
                "gate": "pipeline_advisor",
                "active": False,
                "decision": {"action": "hold", "reason": f"jev_error:{type(exc).__name__}"},
                "candidate": {},
                "unsure_keys": [],
                "probabilities": {},
            }

    skills_report: dict[str, Any] | None = None
    if include_skills:
        try:
            skills_report = compute_skills_report(ledger, since=eff_since)
        except Exception:
            skills_report = None

    baseline_recs = build_deterministic_recommendations(
        report,
        jev_result_dict,
        skills_report=skills_report,
    )
    recommendations = list(baseline_recs)
    status = "ok"
    llm_model: str | None = None
    llm_session_id: str | None = None
    llm_usage_row: dict[str, Any] | None = None
    digest = ""

    if not use_llm:
        status = "degraded_no_llm"
        digest = _fallback_digest(report, jev_result_dict, recommendations) + " (LLM fallback: disabled)"
    elif llm_client is not None:
        if not llm_client.api_key:
            status = "degraded_no_llm"
            digest = _fallback_digest(report, jev_result_dict, recommendations) + " (LLM fallback: missing_api_key)"
        else:
            try:
                llm_out = llm_client.summarize(
                    compact_stats=_compact_stats_for_llm(report, skills_report=skills_report),
                    jev_decision=jev_result_dict,
                    baseline_recommendations=baseline_recs,
                )
                llm_model = str(llm_out["model"])
                llm_session_id = str(llm_out["session_id"])
                digest = str(llm_out.get("digest") or "") or _fallback_digest(report, jev_result_dict, recommendations)
                llm_recs = llm_out.get("recommendations") or []
                seen_titles = {_normalize_title(r["title"]) for r in recommendations}
                for item in llm_recs:
                    norm = _normalize_title(str(item.get("title") or ""))
                    if norm and norm not in seen_titles:
                        seen_titles.add(norm)
                        recommendations.append(dict(item))
                recommendations.sort(key=lambda r: (int(r.get("priority", 2)), str(r.get("title", ""))))
                llm_usage_row = record_opencode_usage(
                    ledger,
                    model=llm_model,
                    session_id=llm_session_id,
                    usage=llm_out.get("usage"),
                    lane_id="",
                    role="advisor",
                    scope="advisor_llm",
                )
            except (RuntimeError, ValueError, TypeError, urllib.error.URLError, TimeoutError, OSError) as exc:
                status = "degraded_no_llm"
                digest = _fallback_digest(report, jev_result_dict, recommendations) + f" (LLM fallback: {type(exc).__name__})"
    else:
        flash = FlashRouter(ledger=ledger)
        system_prompt = (
            "You are the Agent Factory Pipeline Advisor (propose-only). "
            "Analyze the bounded pipeline metrics and Jev Gate 7 verdict. "
            "Respond ONLY with valid JSON containing keys: "
            "'digest' (2-4 sentence summary) and 'recommendations' (array of objects with "
            "'priority' 0-3, 'category', 'title', 'rationale', 'proposed_action'). "
            "Never suggest bypassing safety gates or auto-mutating production configs."
        )
        user_payload = {
            "stats": _compact_stats_for_llm(report, skills_report=skills_report),
            "jev_gate7": jev_result_dict,
            "baseline_recommendations": list(baseline_recs),
        }
        routed = flash.chat_json(
            system_prompt=system_prompt,
            user_prompt=json.dumps(user_payload, ensure_ascii=False, sort_keys=True),
            session_prefix="factory-advisor",
            temperature=0.2,
            role="advisor",
            scope="advisor_llm",
        )
        if not routed.ok or not isinstance(routed.parsed, dict):
            status = "degraded_no_llm"
            reason = routed.error or "invalid_json_response"
            digest = _fallback_digest(report, jev_result_dict, recommendations) + f" (LLM fallback: {reason})"
        else:
            parsed = routed.parsed
            llm_model = f"{routed.provider}/{routed.model}" if routed.provider and "/" not in routed.model else routed.model
            llm_session_id = routed.session_id
            llm_usage_row = routed.usage_row
            digest = str(parsed.get("digest") or "").strip() or _fallback_digest(report, jev_result_dict, recommendations)
            recs_raw = parsed.get("recommendations")
            if isinstance(recs_raw, list):
                seen_titles = {_normalize_title(r["title"]) for r in recommendations}
                for item in recs_raw:
                    if not isinstance(item, Mapping):
                        continue
                    title = str(item.get("title") or "").strip()
                    norm = _normalize_title(title)
                    if not norm or norm in seen_titles:
                        continue
                    seen_titles.add(norm)
                    raw_prio = item.get("priority", 2)
                    try:
                        prio = max(0, min(3, int(raw_prio))) if raw_prio is not None else 2
                    except (TypeError, ValueError):
                        prio = 2
                    recommendations.append(
                        {
                            "priority": prio,
                            "category": str(item.get("category") or "workflow"),
                            "title": title,
                            "rationale": str(item.get("rationale") or "").strip(),
                            "proposed_action": str(item.get("proposed_action") or "").strip(),
                            "source": routed.runtime or "opencode_go",
                        }
                    )
                recommendations.sort(key=lambda r: (int(r.get("priority", 2)), str(r.get("title", ""))))

    pv_list = report.get("pipeline_versions") or []
    latest_pv = str(pv_list[-1]["version"]) if pv_list else None

    run_rec = ledger.record_advisor_run(
        since_spec=since_spec,
        repo_filter=repo,
        pipeline_version=latest_pv,
        jev_decision=jev_result_dict,
        llm_model=llm_model,
        llm_session_id=llm_session_id,
        status=status,
        digest=digest,
        recommendations=recommendations,
        filed_beads=[],
    )

    filed_beads: list[dict[str, Any]] = []
    if file_beads and recommendations and max_beads > 0:
        repo_dir = (target_repo if target_repo is not None else (Path(repo) if repo else Path.cwd())).resolve()
        open_beads, _beads_err = list_open_beads(repo_dir)
        existing_titles = {_normalize_title(b.title) for b in open_beads}
        for rec in recommendations:
            if len(filed_beads) >= max_beads:
                break
            title = str(rec.get("title") or "").strip()
            norm = _normalize_title(title)
            if not norm or norm in existing_titles:
                continue
            existing_titles.add(norm)
            desc = f"{rec.get('rationale', '')}\n\nProposed action: {rec.get('proposed_action', '')}".strip()
            created = create_bead(
                repo_dir,
                title,
                description=desc,
                priority=max(0, min(4, int(rec.get("priority", 2)))),
                actor="factory-advisor",
            )
            filed_beads.append({"id": created.id, "title": created.title, "priority": created.priority})
        if filed_beads:
            run_rec = ledger.update_advisor_filed_beads(run_rec.id, filed_beads)
            ledger.record_event(
                "advisor_beads_filed",
                {"run_id": run_rec.id, "filed_beads": filed_beads},
            )

    result = {
        "run_id": run_rec.id,
        "created_at": run_rec.created_at,
        "since_spec": since_spec,
        "repo": repo,
        "pipeline_version": latest_pv,
        "status": status,
        "jev_gate7": jev_result_dict,
        "llm": {
            "model": llm_model,
            "session_id": llm_session_id,
            "usage": llm_usage_row,
        },
        "digest": digest,
        "recommendations": recommendations,
        "filed_beads": filed_beads,
    }

    out_path = latest_path or (ledger.db_path.parent / "advisor-latest.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def render_advisor_report(result: Mapping[str, Any]) -> str:
    """Render a concise human-readable advisor digest."""
    lines = [
        "=== FACTORY PIPELINE ADVISOR (PROPOSE-ONLY) ===",
        f"Run: #{result.get('run_id')} | Status: {result.get('status')} | Window: {result.get('since_spec')} | Repo: {result.get('repo') or 'all'}",
    ]
    jev = result.get("jev_gate7") or {}
    jev_dec = jev.get("decision") or {}
    lines.append(
        f"Jev Gate 7: active={jev.get('active')} action={jev_dec.get('action')} reason={jev_dec.get('reason')}"
    )
    llm = result.get("llm") or {}
    if llm.get("model"):
        usage = llm.get("usage") or {}
        tok_str = (
            f"in={usage.get('input_tokens', 0)} cache_read={usage.get('cache_read_tokens', 0)} "
            f"out={usage.get('output_tokens', 0)} (reasoning={usage.get('reasoning_tokens', 0)})"
            if usage
            else "unobserved"
        )
        lines.append(f"LLM: {llm.get('model')} | session={llm.get('session_id')} | tokens={tok_str}")
    lines.append("")
    lines.append(f"Digest: {result.get('digest')}")
    lines.append("")
    lines.append("Ranked Recommendations:")
    recs = result.get("recommendations") or []
    if not recs:
        lines.append("  (none)")
    else:
        for idx, rec in enumerate(recs, 1):
            lines.append(
                f"  {idx}. [P{rec.get('priority', 2)}/{rec.get('category', 'general')}] {rec.get('title')}"
            )
            if rec.get("rationale"):
                lines.append(f"     Why: {rec['rationale']}")
            if rec.get("proposed_action"):
                lines.append(f"     Action: {rec['proposed_action']}")
    filed = result.get("filed_beads") or []
    if filed:
        lines.append("")
        lines.append("Filed Beads:")
        for b in filed:
            lines.append(f"  - {b.get('id')}: {b.get('title')} (P{b.get('priority')})")
    return "\n".join(lines)
