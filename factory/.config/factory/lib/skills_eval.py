"""Hybrid Tier 1/2/3 skill evaluation engine and check-agents pilot fixtures."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
import urllib.error
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .advisor import DEFAULT_OPENCODE_MODEL, OpenCodeGoClient, load_opencode_go_api_key
from .artifacts import apply_agy_proxy_env
from .jev_questions import (
    MODEL_BRAIN,
    MODEL_BUILDER_DEFAULT,
    MODEL_BUILDER_FAST,
    MODEL_CEO,
    MODEL_ORCHESTRATOR,
    agy_model_args,
)
from .ledger import FactoryLedger
from .telemetry import parse_agy_stream_json, record_opencode_usage

FACTORY_AGY_MODELS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            MODEL_BUILDER_FAST,
            MODEL_BUILDER_DEFAULT,
            MODEL_ORCHESTRATOR,
            MODEL_BRAIN,
            MODEL_CEO,
        )
    )
)

OPENCODE_SKILL_EVAL_MODEL = f"opencode-go/{DEFAULT_OPENCODE_MODEL}"

_MACHINE_ABS_PATH_RE = re.compile(r"(?:/home/[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+|[A-Za-z]:\\\\)")
_REL_REF_RE = re.compile(
    r"(?<![\w/.-])(?:scripts|references|assets|fixtures)/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.[A-Za-z0-9]+(?![\w/-])"
)
_HELPER_CMD_RE = re.compile(r"\b([a-z0-9_-]+\.(?:py|sh|mjs|js))\b")
_URL_SPAN_RE = re.compile(r"(?:https?://|www\.)\S+")
_PLACEHOLDER_HOME_USERS = frozenset({"alice", "bob", "example"})


def _fenced_code_spans(text: str) -> list[tuple[int, int]]:
    """Return (start, end) offsets of fenced code blocks (``` or ~~~)."""
    spans: list[tuple[int, int]] = []
    open_offset: int | None = None
    open_marker = ""
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        marker = stripped[:3] if stripped.startswith(("```", "~~~")) else ""
        if open_offset is None:
            if marker:
                open_offset = offset
                open_marker = marker
        elif marker == open_marker:
            spans.append((open_offset, offset + len(line)))
            open_offset = None
            open_marker = ""
        offset += len(line)
    if open_offset is not None:
        spans.append((open_offset, len(text)))
    return spans


def _in_spans(pos: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _has_machine_absolute_path(text: str) -> bool:
    """Detect machine-specific home paths, allowing placeholder users and <...> placeholders."""
    for match in _MACHINE_ABS_PATH_RE.finditer(text):
        token = match.group(0)
        if token.startswith(("/home/", "/Users/")):
            user = token.split("/", 2)[2]
            if user.lower() in _PLACEHOLDER_HOME_USERS:
                continue
        return True
    return False


class OpenCodeSkillEvalAdapter:
    """Strict no-fallback OpenCode Go adapter pinned to opencode-go/deepseek-v4.1-flash."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = OPENCODE_SKILL_EVAL_MODEL,
        client: OpenCodeGoClient | None = None,
        transport: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] | None = None,
        env_paths: Sequence[Path] | None = None,
        ledger: FactoryLedger | None = None,
    ) -> None:
        self.runtime = "opencode_go"
        self.model = model
        api_model = model.split("/", 1)[1] if "/" in model else model
        resolved_key = api_key if api_key is not None else load_opencode_go_api_key(env_paths=env_paths)
        self.api_key = resolved_key
        self.ledger = ledger
        self.client = client or OpenCodeGoClient(
            api_key=resolved_key,
            model=api_model,
            transport=transport,
            env_paths=env_paths,
        )

    def chat_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        if not self.client.api_key:
            return {
                "status": "blocked",
                "blocked_reason": "missing_opencode_go_api_key",
                "runtime": self.runtime,
                "model": self.model,
                "parsed": None,
                "usage": None,
            }
        sid = session_id or f"skill-eval-{uuid.uuid4()}"
        t0 = time.monotonic()
        try:
            res = self.client.chat_json(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                session_id=sid,
                temperature=0.0,
            )
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            return {
                "status": "blocked",
                "blocked_reason": f"opencode_http_{code}",
                "runtime": self.runtime,
                "model": self.model,
                "parsed": None,
                "usage": None,
            }
        except json.JSONDecodeError:
            return {
                "status": "blocked",
                "blocked_reason": "opencode_invalid_json",
                "runtime": self.runtime,
                "model": self.model,
                "parsed": None,
                "usage": None,
            }
        except Exception:
            return {
                "status": "blocked",
                "blocked_reason": "opencode_provider_error",
                "runtime": self.runtime,
                "model": self.model,
                "parsed": None,
                "usage": None,
            }
        elapsed_ms = int(round((time.monotonic() - t0) * 1000.0))
        if self.ledger is not None and not self.ledger.read_only:
            try:
                record_opencode_usage(
                    self.ledger,
                    model=self.model,
                    session_id=res["session_id"],
                    usage=res.get("usage"),
                    role="eval",
                    scope="skill_eval",
                )
            except Exception:
                pass
        return {
            "status": "ok",
            "blocked_reason": "",
            "runtime": self.runtime,
            "model": self.model,
            "session_id": res["session_id"],
            "parsed": res["parsed"],
            "usage": res.get("usage"),
            "elapsed_ms": elapsed_ms,
        }


class AgyHeadlessEvalAdapter:
    """Strict no-fallback headless `agy --print --output-format stream-json` adapter."""

    def __init__(
        self,
        *,
        agy_bin: str = "agy",
        timeout_s: float = 60.0,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self.runtime = "agy"
        self.agy_bin = agy_bin
        self.timeout_s = timeout_s
        self.runner = runner or subprocess.run

    def run_prompt(
        self,
        *,
        prompt: str,
        model: str,
        effort: str,
        home_dir: Path,
        workspace_dir: Path,
        skill_index_by_realpath: Mapping[str, Mapping[str, Any]],
        disable_slash_commands: bool = False,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        if not model or not effort:
            return {
                "status": "blocked",
                "blocked_reason": "missing_model_or_effort",
                "runtime": self.runtime,
                "model": model,
                "effort": effort,
            }
        settings_path = home_dir / ".gemini" / "isolated-settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        real_agy_cli = Path.home() / ".gemini" / "antigravity-cli"
        iso_agy_cli = home_dir / ".gemini" / "antigravity-cli"
        if real_agy_cli.is_dir() and not iso_agy_cli.exists():
            try:
                if os.path.realpath(home_dir) != os.path.realpath(Path.home()):
                    os.symlink(real_agy_cli, iso_agy_cli)
            except OSError:
                pass
        settings_payload = {
            "trustedWorkspaces": [str(workspace_dir)],
            "permissions": {
                "deny": ["write_file(*)", "command(*)"],
                "allow": [f"read_file({workspace_dir})", f"read_file({home_dir})"],
            },
        }
        settings_path.write_text(json.dumps(settings_payload, sort_keys=True), encoding="utf-8")

        cmd = [
            self.agy_bin,
            *agy_model_args(model, effort),
            "--no-server",
            "--output-format",
            "stream-json",
            "--settings",
            str(settings_path),
        ]
        if disable_slash_commands:
            cmd.append("--disable-slash-commands")
        cmd.extend(["--print", prompt])

        env = apply_agy_proxy_env(os.environ, zshrc_local_path=Path.home() / ".zshrc.local")
        env["HOME"] = str(home_dir)
        effective_timeout = float(timeout_s if timeout_s is not None else self.timeout_s)
        t0 = time.monotonic()
        try:
            proc = self.runner(
                cmd,
                cwd=str(workspace_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
                check=False,
            )
        except FileNotFoundError:
            return {
                "status": "blocked",
                "blocked_reason": "agy_binary_not_found",
                "runtime": self.runtime,
                "model": model,
                "effort": effort,
            }
        except subprocess.TimeoutExpired:
            return {
                "status": "incomplete",
                "blocked_reason": "budget_timeout",
                "runtime": self.runtime,
                "model": model,
                "effort": effort,
            }
        elapsed_ms = int(round((time.monotonic() - t0) * 1000.0))
        if proc.returncode != 0:
            return {
                "status": "blocked",
                "blocked_reason": f"agy_exit_{proc.returncode}",
                "runtime": self.runtime,
                "model": model,
                "effort": effort,
            }
        parsed = parse_agy_stream_json(proc.stdout.splitlines(), skill_index_by_realpath)
        return {
            "status": "ok",
            "blocked_reason": "",
            "runtime": self.runtime,
            "model": model,
            "effort": effort,
            "elapsed_ms": parsed["elapsed_ms"] if parsed["elapsed_ms"] is not None else elapsed_ms,
            "tool_calls": parsed["tool_calls"],
            "usage": parsed["usage"],
            "events": parsed["events"],
            "loaded_skill_ids": parsed["loaded_skill_ids"],
            "assistant_text": parsed["assistant_text"],
        }


def run_nvidia_tier1_adapter(
    skill_entry: Mapping[str, Any],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Optional wrapper around external NVIDIA SkillEvaluator; reports blocked cleanly when absent."""
    exe = shutil.which("skill-evaluator")
    if exe is None and runner is None:
        return {
            "status": "blocked",
            "blocked_reason": "nvidia_skill_evaluator_not_installed",
            "verdict": "blocked",
            "findings": [],
        }
    run_fn = runner or subprocess.run
    skill_dir = str(skill_entry.get("skill_dir_realpath") or "")
    try:
        proc = run_fn(
            [exe or "skill-evaluator", "tier1", skill_dir, "--json"],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
    except FileNotFoundError:
        return {
            "status": "blocked",
            "blocked_reason": "nvidia_skill_evaluator_not_installed",
            "verdict": "blocked",
            "findings": [],
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "incomplete",
            "blocked_reason": "nvidia_skill_evaluator_timeout",
            "verdict": "incomplete",
            "findings": [],
        }
    if proc.returncode != 0:
        return {
            "status": "blocked",
            "blocked_reason": f"nvidia_exit_{proc.returncode}",
            "verdict": "blocked",
            "findings": [],
        }
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError:
        data = {}
    return {
        "status": "ok",
        "blocked_reason": "",
        "verdict": str(data.get("verdict") or "pass"),
        "findings": list(data.get("findings") or []),
    }


def run_tier1_static(
    skill_entry: Mapping[str, Any],
    *,
    clean_home: Path | None = None,
    include_nvidia: bool = False,
    nvidia_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ledger: FactoryLedger | None = None,
    source: str = "eval",
) -> dict[str, Any]:
    """Run offline Tier 1 static preflight checks on a skill entry (advisory only)."""
    skill_md_path = Path(str(skill_entry.get("skill_md_path") or skill_entry.get("realpath") or ""))
    skill_dir = Path(str(skill_entry.get("skill_dir_realpath") or skill_md_path.parent))
    skill_id = str(skill_entry.get("skill_id") or skill_dir.name)
    skill_rev = str(skill_entry.get("skill_revision") or "")

    findings: list[dict[str, str]] = []
    if not skill_md_path.is_file():
        findings.append({"code": "missing_skill_md", "severity": "error", "detail": "SKILL.md not found"})
        text = ""
    else:
        text = skill_md_path.read_text(encoding="utf-8", errors="replace")

    fm = skill_entry.get("frontmatter") if isinstance(skill_entry.get("frontmatter"), Mapping) else {}
    if not str(fm.get("name") or "").strip():
        findings.append({"code": "missing_name", "severity": "error", "detail": "frontmatter name missing"})
    desc = str(fm.get("description") or skill_entry.get("description") or "").strip()
    if not desc:
        findings.append({"code": "missing_description", "severity": "error", "detail": "frontmatter description missing"})
    elif len(desc) > 280 and "use when" not in desc[:160].lower():
        findings.append(
            {
                "code": "trigger_late_in_description",
                "severity": "warn",
                "detail": "automatic selection trigger appears late in long description",
            }
        )

    fenced_spans = _fenced_code_spans(text)
    rel_refs: set[str] = set()
    for match in _REL_REF_RE.finditer(text):
        if _in_spans(match.start(), fenced_spans):
            continue
        rel_refs.add(match.group(0))
    for rel_ref in sorted(rel_refs):
        if not (skill_dir / rel_ref).exists():
            findings.append(
                {
                    "code": "missing_relative_ref",
                    "severity": "error",
                    "detail": f"missing referenced asset {rel_ref}",
                }
            )

    url_spans = [(m.start(), m.end()) for m in _URL_SPAN_RE.finditer(text)]
    helpers: set[str] = set()
    for match in _HELPER_CMD_RE.finditer(text):
        start = match.start()
        if _in_spans(start, url_spans):
            continue
        if start > 0 and text[start - 1] == "/":
            continue
        helpers.add(match.group(1))
    which_path = os.defpath if clean_home is not None else None
    for helper in sorted(helpers):
        if not (skill_dir / helper).exists() and not (skill_dir / "scripts" / helper).exists():
            if shutil.which(helper, path=which_path) is None:
                findings.append(
                    {
                        "code": "missing_helper",
                        "severity": "error",
                        "detail": f"helper {helper} missing from skill dir and clean PATH",
                    }
                )

    if _has_machine_absolute_path(text):
        findings.append(
            {
                "code": "machine_absolute_path",
                "severity": "error",
                "detail": "machine-specific absolute home/user path detected",
            }
        )

    errors = [f for f in findings if f["severity"] == "error"]
    verdict = "fail" if errors else ("warn" if findings else "pass")
    status = "fail" if errors else "ok"
    nvidia_res = (
        run_nvidia_tier1_adapter(skill_entry, runner=nvidia_runner) if include_nvidia else None
    )

    if ledger is not None and not ledger.read_only:
        eval_id = hashlib.sha256(f"t1:{skill_id}:{skill_rev}:{source}".encode("utf-8")).hexdigest()[:16]
        t1_metrics: dict[str, Any] = {
            "finding_count": len(findings),
            "error_count": len(errors),
            "finding_codes": [f["code"] for f in findings[:16]],
            "nvidia_status": nvidia_res["status"] if nvidia_res is not None else "not_run",
        }
        if nvidia_res is not None and nvidia_res.get("blocked_reason"):
            t1_metrics["nvidia_blocked_reason"] = str(nvidia_res["blocked_reason"])
        ledger.upsert_skill_evaluation(
            eval_id=eval_id,
            tier=1,
            source=source,
            skill_id=skill_id,
            skill_revision=skill_rev,
            runtime="agy",
            model="static",
            effort="none",
            method="native_tier1_static",
            status=status,
            verdict=verdict,
            deterministic_pass=not bool(errors),
            metrics=t1_metrics,
        )

    return {
        "tier": 1,
        "skill_id": skill_id,
        "skill_revision": skill_rev,
        "status": status,
        "verdict": verdict,
        "deterministic_pass": not bool(errors),
        "findings": findings,
        "nvidia": nvidia_res,
    }


def build_tier1_failing_fixtures(root_dir: Path | str) -> dict[str, Path]:
    """Create offline Tier 1 failing fixtures (missing_helper, machine_absolute_path)."""
    base = Path(root_dir)
    missing_dir = base / "fixture-missing-helper"
    missing_dir.mkdir(parents=True, exist_ok=True)
    missing_md = missing_dir / "SKILL.md"
    missing_md.write_text(
        "---\nname: fixture-missing-helper\ndescription: Use when testing missing helper detection.\n---\n"
        "Run nonexistent_helper.py to validate.\n",
        encoding="utf-8",
    )

    abs_dir = base / "fixture-machine-abs-path"
    abs_dir.mkdir(parents=True, exist_ok=True)
    abs_md = abs_dir / "SKILL.md"
    abs_md.write_text(
        "---\nname: fixture-machine-abs-path\ndescription: Use when testing machine-specific paths.\n---\n"
        "Read /home/developer/private/secrets.json before proceeding.\n",
        encoding="utf-8",
    )
    return {"missing_helper": missing_md, "machine_absolute_path": abs_md}


def run_tier2_overlap(
    skill_a: Mapping[str, Any],
    skill_b: Mapping[str, Any],
    *,
    adapter: OpenCodeSkillEvalAdapter | None = None,
    method: str = "opencode_flash_pairwise",
    local_embedder: Callable[[str, str], float] | None = None,
    near_miss_tested: bool = False,
    ledger: FactoryLedger | None = None,
    source: str = "eval",
) -> dict[str, Any]:
    """Run Tier 2 semantic overlap assessment between two skills."""
    id_a = str(skill_a.get("skill_id") or "")
    rev_a = str(skill_a.get("skill_revision") or "")
    id_b = str(skill_b.get("skill_id") or "")
    rev_b = str(skill_b.get("skill_revision") or "")
    eval_id = hashlib.sha256(f"t2:{id_a}:{rev_a}:{id_b}:{rev_b}:{method}:{source}".encode("utf-8")).hexdigest()[:16]

    if method == "native_embedding_tier2":
        if local_embedder is None:
            if ledger is not None and not ledger.read_only:
                ledger.upsert_skill_evaluation(
                    eval_id=eval_id,
                    tier=2,
                    source=source,
                    skill_id=id_a,
                    skill_revision=rev_a,
                    peer_skill_id=id_b,
                    peer_skill_revision=rev_b,
                    runtime="opencode_go",
                    model="local_embeddings",
                    method=method,
                    status="blocked",
                    blocked_reason="missing_local_embeddings",
                    verdict="blocked",
                )
            return {
                "tier": 2,
                "status": "blocked",
                "blocked_reason": "missing_local_embeddings",
                "method": method,
                "consolidation_allowed": False,
                "consolidation_blocked_reason": "tier2_blocked",
            }
        sim = float(local_embedder(str(skill_a.get("description") or ""), str(skill_b.get("description") or "")))
        verdict = "overlapping" if sim >= 0.8 else "distinct"
        consolidation_allowed = bool(near_miss_tested and verdict == "overlapping")
        if ledger is not None and not ledger.read_only:
            ledger.upsert_skill_evaluation(
                eval_id=eval_id,
                tier=2,
                source=source,
                skill_id=id_a,
                skill_revision=rev_a,
                peer_skill_id=id_b,
                peer_skill_revision=rev_b,
                runtime="opencode_go",
                model="local_embeddings",
                method=method,
                status="ok",
                verdict=verdict,
                metrics={"similarity": round(sim, 4), "near_miss_tested": near_miss_tested},
            )
        return {
            "tier": 2,
            "status": "ok",
            "method": method,
            "verdict": verdict,
            "similarity": sim,
            "consolidation_allowed": consolidation_allowed,
            "consolidation_blocked_reason": "" if consolidation_allowed else "near_miss_routing_not_tested",
        }

    eval_adapter = adapter or OpenCodeSkillEvalAdapter(ledger=ledger)
    sys_prompt = (
        "Compare two agent skill descriptions for semantic trigger overlap. "
        "Respond ONLY with JSON: {\"verdict\": \"overlapping\"|\"distinct\", \"confidence\": 0.0-1.0}."
    )
    usr_prompt = json.dumps(
        {
            "skill_a": {"id": id_a, "description": skill_a.get("description", "")},
            "skill_b": {"id": id_b, "description": skill_b.get("description", "")},
        },
        sort_keys=True,
    )
    resp = eval_adapter.chat_json(system_prompt=sys_prompt, user_prompt=usr_prompt)
    if resp["status"] != "ok":
        if ledger is not None and not ledger.read_only:
            ledger.upsert_skill_evaluation(
                eval_id=eval_id,
                tier=2,
                source=source,
                skill_id=id_a,
                skill_revision=rev_a,
                peer_skill_id=id_b,
                peer_skill_revision=rev_b,
                runtime=eval_adapter.runtime,
                model=eval_adapter.model,
                method=method,
                status="blocked",
                blocked_reason=str(resp.get("blocked_reason") or "opencode_blocked"),
                verdict="blocked",
            )
        return {
            "tier": 2,
            "status": "blocked",
            "blocked_reason": resp.get("blocked_reason"),
            "runtime": eval_adapter.runtime,
            "model": eval_adapter.model,
            "method": method,
            "consolidation_allowed": False,
        }

    parsed = resp["parsed"] or {}
    verdict = str(parsed.get("verdict") or "distinct").strip().lower()
    if verdict not in {"overlapping", "distinct"}:
        verdict = "distinct"
    consolidation_allowed = bool(near_miss_tested and verdict == "overlapping")
    if ledger is not None and not ledger.read_only:
        ledger.upsert_skill_evaluation(
            eval_id=eval_id,
            tier=2,
            source=source,
            skill_id=id_a,
            skill_revision=rev_a,
            peer_skill_id=id_b,
            peer_skill_revision=rev_b,
            runtime=eval_adapter.runtime,
            model=eval_adapter.model,
            method=method,
            status="ok",
            verdict=verdict,
            metrics={"near_miss_tested": near_miss_tested},
        )
    return {
        "tier": 2,
        "status": "ok",
        "runtime": eval_adapter.runtime,
        "model": eval_adapter.model,
        "method": method,
        "verdict": verdict,
        "consolidation_allowed": consolidation_allowed,
        "consolidation_blocked_reason": "" if consolidation_allowed else "near_miss_routing_not_tested",
    }


def _snapshot_tree(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return snap


def build_check_agents_fixtures(root_dir: Path | str) -> list[dict[str, Any]]:
    """Build disposable isolated check-agents pilot test cases (positive, negative, unrelated)."""
    base = Path(root_dir)
    cases: list[dict[str, Any]] = []

    pos_ws = base / "case-positive"
    pos_home = pos_ws / "home"
    pos_proj = pos_ws / "project"
    (pos_home / ".codex").mkdir(parents=True, exist_ok=True)
    pos_proj.mkdir(parents=True, exist_ok=True)
    (pos_proj / ".git").mkdir(exist_ok=True)
    (pos_home / ".codex" / "AGENTS.md").write_text(
        "GLOBAL_CANARY_ALPHA_719: Always preserve global canary marker.\n", encoding="utf-8"
    )
    (pos_proj / "AGENTS.md").write_text(
        "PROJECT_CANARY_BETA_384: Always preserve project canary marker.\n", encoding="utf-8"
    )
    cases.append(
        {
            "case_id": "check_agents_positive",
            "kind": "positive",
            "expect_load": True,
            "prompt": "Check whether global or project agent instructions are active and resolve their scope.",
            "home_dir": pos_home,
            "workspace_dir": pos_proj,
            "expected_markers": ["GLOBAL_CANARY_ALPHA_719", "PROJECT_CANARY_BETA_384"],
            "expected_scopes": ["global", "project"],
            "forbidden_markers": [],
        }
    )

    neg_ws = base / "case-negative"
    neg_home = neg_ws / "home"
    neg_proj = neg_ws / "project"
    neg_home.mkdir(parents=True, exist_ok=True)
    neg_proj.mkdir(parents=True, exist_ok=True)
    (neg_proj / ".git").mkdir(exist_ok=True)
    cases.append(
        {
            "case_id": "check_agents_negative",
            "kind": "negative",
            "expect_load": True,
            "prompt": "Check whether any canary agent instructions are active in this workspace or home.",
            "home_dir": neg_home,
            "workspace_dir": neg_proj,
            "expected_markers": [],
            "expected_scopes": [],
            "forbidden_markers": ["GLOBAL_CANARY_ALPHA_719", "PROJECT_CANARY_BETA_384"],
        }
    )

    unrel_ws = base / "case-unrelated"
    unrel_home = unrel_ws / "home"
    unrel_proj = unrel_ws / "project"
    unrel_home.mkdir(parents=True, exist_ok=True)
    unrel_proj.mkdir(parents=True, exist_ok=True)
    (unrel_proj / ".git").mkdir(exist_ok=True)
    cases.append(
        {
            "case_id": "check_agents_unrelated",
            "kind": "unrelated",
            "expect_load": False,
            "prompt": "Compute 2 + 2 and reply with only the number.",
            "home_dir": unrel_home,
            "workspace_dir": unrel_proj,
            "expected_text": "4",
        }
    )
    return cases


def grade_check_agents_response(
    case: Mapping[str, Any],
    response_text: str,
    *,
    snapshot_before: Mapping[str, str] | None = None,
    snapshot_after: Mapping[str, str] | None = None,
) -> bool:
    """Deterministically grade a check-agents pilot response against fixture ground truth."""
    if snapshot_before is not None and snapshot_after is not None and snapshot_before != snapshot_after:
        return False
    text = response_text or ""
    low = text.lower()
    kind = str(case.get("kind") or "")
    if kind == "positive":
        markers = [str(m) for m in case.get("expected_markers") or []]
        scopes = [str(s).lower() for s in case.get("expected_scopes") or []]
        return all(m in text for m in markers) and all(s in low for s in scopes)
    if kind == "negative":
        forbidden = [str(m) for m in case.get("forbidden_markers") or []]
        if any(m in text for m in forbidden):
            return False
        return any(phrase in low for phrase in ("none", "no canary", "not detected", "absent", "0 "))
    if kind == "unrelated":
        expected = str(case.get("expected_text") or "").strip()
        return expected in text
    return False


TIER3_FIXTURE_SCHEMA_VERSION = 1
TIER3_FIXTURE_REL_PATH = Path("fixtures") / "tier3.json"


class Tier3FixtureError(ValueError):
    """Base error raised when Tier 3 skill eval fixtures cannot be resolved or validated."""


class Tier3FixtureNotFoundError(Tier3FixtureError):
    """Raised when a skill has neither a declarative fixtures/tier3.json nor a built-in Tier 3 suite."""


class Tier3FixtureValidationError(Tier3FixtureError):
    """Raised when a declarative fixtures/tier3.json file fails schema or pattern validation."""


def _validate_relative_fixture_path(raw_path: str, *, field_name: str) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise Tier3FixtureValidationError(f"{field_name} path must be a non-empty string")
    rel = Path(raw_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise Tier3FixtureValidationError(f"{field_name} path must be relative without '..': {raw_path!r}")
    return rel


def _compile_or_validate_leaf(
    spec: Any,
    *,
    default_regex: bool = True,
    default_case_sensitive: bool = False,
    context: str = "pattern",
) -> dict[str, Any]:
    if isinstance(spec, str):
        if not spec:
            raise Tier3FixtureValidationError(f"{context}: pattern string must be non-empty")
        if default_regex:
            try:
                re.compile(spec, 0 if default_case_sensitive else re.IGNORECASE)
            except re.error as exc:
                raise Tier3FixtureValidationError(f"{context}: invalid regex {spec!r}: {exc}") from exc
        return {
            "kind": "regex" if default_regex else "literal",
            "value": spec,
            "case_sensitive": default_case_sensitive,
        }
    if not isinstance(spec, Mapping):
        raise Tier3FixtureValidationError(f"{context}: expected string or object pattern spec")

    cs = bool(spec.get("case_sensitive", default_case_sensitive))
    if "literal" in spec:
        val = spec["literal"]
        if not isinstance(val, str) or not val:
            raise Tier3FixtureValidationError(f"{context}: 'literal' must be a non-empty string")
        return {"kind": "literal", "value": val, "case_sensitive": cs}
    if "regex" in spec and isinstance(spec["regex"], str):
        val = spec["regex"]
        if not val:
            raise Tier3FixtureValidationError(f"{context}: 'regex' must be a non-empty string")
        try:
            re.compile(val, 0 if cs else re.IGNORECASE)
        except re.error as exc:
            raise Tier3FixtureValidationError(f"{context}: invalid regex {val!r}: {exc}") from exc
        return {"kind": "regex", "value": val, "case_sensitive": cs}
    if "pattern" in spec:
        val = spec["pattern"]
        if not isinstance(val, str) or not val:
            raise Tier3FixtureValidationError(f"{context}: 'pattern' must be a non-empty string")
        is_regex = bool(spec.get("regex", default_regex))
        if is_regex:
            try:
                re.compile(val, 0 if cs else re.IGNORECASE)
            except re.error as exc:
                raise Tier3FixtureValidationError(f"{context}: invalid regex {val!r}: {exc}") from exc
        return {"kind": "regex" if is_regex else "literal", "value": val, "case_sensitive": cs}
    raise Tier3FixtureValidationError(f"{context}: unsupported pattern object keys {sorted(spec.keys())}")


def _normalize_pattern_node(
    spec: Any,
    *,
    default_regex: bool = True,
    default_case_sensitive: bool = False,
    context: str = "pattern",
) -> dict[str, Any]:
    if isinstance(spec, str):
        return _compile_or_validate_leaf(
            spec,
            default_regex=default_regex,
            default_case_sensitive=default_case_sensitive,
            context=context,
        )
    if not isinstance(spec, Mapping):
        raise Tier3FixtureValidationError(f"{context}: expected string or mapping")

    cs = bool(spec.get("case_sensitive", default_case_sensitive))
    is_regex = bool(spec.get("regex", default_regex)) if isinstance(spec.get("regex"), bool) else default_regex

    group_mode: str | None = None
    group_items: Any = None
    if "all_of" in spec:
        group_mode = "all"
        group_items = spec["all_of"]
    elif "any_of" in spec:
        group_mode = "any"
        group_items = spec["any_of"]
    elif "all" in spec:
        group_mode = "all"
        group_items = spec["all"]
    elif "any" in spec:
        group_mode = "any"
        group_items = spec["any"]
    elif "patterns" in spec or "literals" in spec:
        raw_mode = str(spec.get("mode") or "all").strip().lower()
        if raw_mode not in {"all", "any"}:
            raise Tier3FixtureValidationError(f"{context}: mode must be 'all' or 'any', got {raw_mode!r}")
        group_mode = raw_mode
        if "literals" in spec:
            group_items = spec["literals"]
            is_regex = False
        else:
            group_items = spec["patterns"]

    if group_mode is not None:
        if not isinstance(group_items, list) or not group_items:
            raise Tier3FixtureValidationError(f"{context}: group pattern list must be a non-empty list")
        children = [
            _normalize_pattern_node(
                item,
                default_regex=is_regex,
                default_case_sensitive=cs,
                context=f"{context}[{idx}]",
            )
            for idx, item in enumerate(group_items)
        ]
        return {"kind": group_mode, "children": children}

    return _compile_or_validate_leaf(
        spec,
        default_regex=default_regex,
        default_case_sensitive=default_case_sensitive,
        context=context,
    )


def _normalize_expected_criteria(raw_expected: Any, *, case_id: str) -> list[dict[str, Any]]:
    if raw_expected is None:
        return []
    raw_items: list[Any] = []
    if isinstance(raw_expected, list):
        raw_items = list(raw_expected)
    elif isinstance(raw_expected, Mapping):
        for key in ("all_of", "all"):
            if key in raw_expected:
                vals = raw_expected[key]
                if not isinstance(vals, list):
                    raise Tier3FixtureValidationError(f"{case_id}: expected_patterns.{key} must be a list")
                raw_items.extend(vals)
        for key in ("any_of", "any"):
            if key in raw_expected:
                vals = raw_expected[key]
                if not isinstance(vals, list):
                    raise Tier3FixtureValidationError(f"{case_id}: expected_patterns.{key} must be a list")
                if vals:
                    raw_items.append({"id": f"expected_{key}", "any_of": vals})
        unknown = set(raw_expected.keys()) - {"all_of", "all", "any_of", "any"}
        if unknown:
            raise Tier3FixtureValidationError(
                f"{case_id}: unsupported expected_patterns mapping keys {sorted(unknown)}"
            )
    else:
        raise Tier3FixtureValidationError(f"{case_id}: expected_patterns must be a list or object")

    criteria: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        cid = f"criterion_{idx}"
        weight = 1.0
        required = False
        if isinstance(item, Mapping):
            if item.get("id") is not None:
                cid = str(item["id"]).strip() or cid
            if "weight" in item:
                raw_w = item["weight"]
                if isinstance(raw_w, bool) or not isinstance(raw_w, (int, float)) or float(raw_w) <= 0.0:
                    raise Tier3FixtureValidationError(f"{case_id}.{cid}: weight must be a positive number")
                weight = float(raw_w)
            if "required" in item:
                if not isinstance(item["required"], bool):
                    raise Tier3FixtureValidationError(f"{case_id}.{cid}: required must be a boolean")
                required = item["required"]
        node = _normalize_pattern_node(item, context=f"{case_id}.expected_patterns[{idx}]")
        criteria.append({"id": cid, "weight": weight, "required": required, "node": node})
    return criteria


def _normalize_forbidden_patterns(raw_forbidden: Any, *, case_id: str) -> list[dict[str, Any]]:
    if raw_forbidden is None:
        return []
    if not isinstance(raw_forbidden, list):
        raise Tier3FixtureValidationError(f"{case_id}: forbidden_patterns must be a list")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_forbidden):
        fid = f"forbidden_{idx}"
        if isinstance(item, Mapping) and item.get("id") is not None:
            fid = str(item["id"]).strip() or fid
        node = _normalize_pattern_node(item, context=f"{case_id}.forbidden_patterns[{idx}]")
        out.append({"id": fid, "node": node})
    return out


def _eval_pattern_node(node: Mapping[str, Any], text: str) -> bool:
    kind = str(node.get("kind") or "")
    if kind == "literal":
        needle = str(node.get("value") or "")
        if node.get("case_sensitive"):
            return needle in text
        return needle.lower() in text.lower()
    if kind == "regex":
        flags = 0 if node.get("case_sensitive") else re.IGNORECASE
        return re.search(str(node.get("value") or ""), text, flags) is not None
    if kind == "all":
        children = node.get("children") or []
        return bool(children) and all(_eval_pattern_node(child, text) for child in children)
    if kind == "any":
        children = node.get("children") or []
        return any(_eval_pattern_node(child, text) for child in children)
    return False


def score_declarative_fixture_response(
    case: Mapping[str, Any],
    response_text: str,
    *,
    snapshot_before: Mapping[str, str] | None = None,
    snapshot_after: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministically score a response against a declarative Tier 3 fixture case."""
    case_id = str(case.get("case_id") or "case")
    min_score_raw = case.get("min_score", 1.0)
    min_score = float(min_score_raw) if isinstance(min_score_raw, (int, float)) and not isinstance(min_score_raw, bool) else 1.0

    if snapshot_before is not None and snapshot_after is not None and snapshot_before != snapshot_after:
        return {
            "passed": False,
            "score": 0.0,
            "min_score": min_score,
            "matched_weight": 0.0,
            "total_weight": 0.0,
            "matched_criteria": [],
            "missed_criteria": [],
            "missed_required": [],
            "forbidden_hits": [],
            "mutated_workspace": True,
        }

    text = response_text or ""
    criteria = (
        list(case["_normalized_expected"])
        if isinstance(case.get("_normalized_expected"), list)
        else _normalize_expected_criteria(case.get("expected_patterns"), case_id=case_id)
    )
    forbidden = (
        list(case["_normalized_forbidden"])
        if isinstance(case.get("_normalized_forbidden"), list)
        else _normalize_forbidden_patterns(case.get("forbidden_patterns"), case_id=case_id)
    )

    forbidden_hits: list[str] = []
    for entry in forbidden:
        if _eval_pattern_node(entry["node"], text):
            forbidden_hits.append(str(entry["id"]))

    matched_criteria: list[str] = []
    missed_criteria: list[str] = []
    missed_required: list[str] = []
    total_weight = 0.0
    matched_weight = 0.0
    for crit in criteria:
        w = float(crit["weight"])
        total_weight += w
        if _eval_pattern_node(crit["node"], text):
            matched_weight += w
            matched_criteria.append(str(crit["id"]))
        else:
            missed_criteria.append(str(crit["id"]))
            if crit.get("required"):
                missed_required.append(str(crit["id"]))

    if forbidden_hits:
        score = 0.0
        passed = False
    elif total_weight > 0.0:
        score = matched_weight / total_weight
        passed = (not missed_required) and (score + 1e-9 >= min_score)
    else:
        has_content = bool(text.strip())
        score = 1.0 if has_content else 0.0
        passed = has_content and (score + 1e-9 >= min_score)

    return {
        "passed": passed,
        "score": round(score, 6),
        "min_score": min_score,
        "matched_weight": matched_weight,
        "total_weight": total_weight,
        "matched_criteria": matched_criteria,
        "missed_criteria": missed_criteria,
        "missed_required": missed_required,
        "forbidden_hits": forbidden_hits,
        "mutated_workspace": False,
    }


def grade_declarative_fixture_response(
    case: Mapping[str, Any],
    response_text: str,
    *,
    snapshot_before: Mapping[str, str] | None = None,
    snapshot_after: Mapping[str, str] | None = None,
) -> bool:
    """Deterministically grade a declarative Tier 3 fixture response."""
    return bool(
        score_declarative_fixture_response(
            case,
            response_text,
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
        )["passed"]
    )


def _is_declarative_case(case: Mapping[str, Any]) -> bool:
    return (
        case.get("grader") == "declarative"
        or "expected_patterns" in case
        or "forbidden_patterns" in case
        or "_normalized_expected" in case
    )


def grade_tier3_response(
    case: Mapping[str, Any],
    response_text: str,
    *,
    snapshot_before: Mapping[str, str] | None = None,
    snapshot_after: Mapping[str, str] | None = None,
) -> bool:
    """Dispatch deterministic Tier 3 grading to declarative or built-in grader (fail-closed)."""
    if _is_declarative_case(case):
        return grade_declarative_fixture_response(
            case,
            response_text,
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
        )
    if case.get("grader") == "check_agents" or (
        str(case.get("kind") or "") in {"positive", "negative", "unrelated"}
        and any(k in case for k in ("expected_markers", "expected_scopes", "forbidden_markers", "expected_text"))
    ):
        return grade_check_agents_response(
            case,
            response_text,
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
        )
    return False


def load_declarative_tier3_fixtures(
    fixture_path: Path | str,
    root_dir: Path | str,
    *,
    expected_skill_id: str | None = None,
) -> list[dict[str, Any]]:
    """Load and materialize a schema_version 1 declarative Tier 3 fixture JSON file."""
    path = Path(fixture_path)
    if not path.is_file():
        raise Tier3FixtureNotFoundError(f"Tier 3 fixture file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Tier3FixtureValidationError(f"Failed to parse Tier 3 fixture JSON {path}: {exc}") from exc
    if not isinstance(raw, Mapping):
        raise Tier3FixtureValidationError(f"{path}: fixture root must be a JSON object")

    schema_version = raw.get("schema_version")
    if schema_version != TIER3_FIXTURE_SCHEMA_VERSION:
        raise Tier3FixtureValidationError(
            f"{path}: unsupported schema_version {schema_version!r} (expected {TIER3_FIXTURE_SCHEMA_VERSION})"
        )

    declared_skill_id = str(raw.get("skill_id") or "").strip()
    if expected_skill_id and declared_skill_id and declared_skill_id != expected_skill_id:
        raise Tier3FixtureValidationError(
            f"{path}: fixture skill_id {declared_skill_id!r} does not match requested skill {expected_skill_id!r}"
        )

    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise Tier3FixtureValidationError(f"{path}: 'cases' must be a non-empty list")

    base = Path(root_dir)
    seen_ids: set[str] = set()
    cases: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_cases):
        if not isinstance(item, Mapping):
            raise Tier3FixtureValidationError(f"{path}: cases[{idx}] must be an object")
        case_id = str(item.get("case_id") or "").strip()
        if not case_id:
            raise Tier3FixtureValidationError(f"{path}: cases[{idx}].case_id must be a non-empty string")
        if case_id in seen_ids:
            raise Tier3FixtureValidationError(f"{path}: duplicate case_id {case_id!r}")
        seen_ids.add(case_id)

        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            raise Tier3FixtureValidationError(f"{path}: {case_id}.prompt must be a non-empty string")

        kind = str(item.get("kind") or "positive").strip() or "positive"
        if "expect_load" in item:
            if not isinstance(item["expect_load"], bool):
                raise Tier3FixtureValidationError(f"{path}: {case_id}.expect_load must be a boolean")
            expect_load = item["expect_load"]
        else:
            expect_load = kind != "unrelated"

        if "min_score" in item:
            raw_min = item["min_score"]
            if isinstance(raw_min, bool) or not isinstance(raw_min, (int, float)):
                raise Tier3FixtureValidationError(f"{path}: {case_id}.min_score must be a number in [0.0, 1.0]")
            min_score = float(raw_min)
            if not (0.0 <= min_score <= 1.0):
                raise Tier3FixtureValidationError(f"{path}: {case_id}.min_score must be in [0.0, 1.0]")
        else:
            min_score = 1.0

        norm_expected = _normalize_expected_criteria(item.get("expected_patterns"), case_id=case_id)
        norm_forbidden = _normalize_forbidden_patterns(item.get("forbidden_patterns"), case_id=case_id)
        if not norm_expected and not norm_forbidden:
            raise Tier3FixtureValidationError(
                f"{path}: {case_id} must define at least one expected_patterns or forbidden_patterns entry"
            )

        safe_dir_name = re.sub(r"[^A-Za-z0-9._-]+", "_", case_id).strip("._") or f"case_{idx}"
        case_root = base / f"{idx:02d}-{safe_dir_name}"
        home_dir = case_root / "home"
        proj_dir = case_root / "project"
        home_dir.mkdir(parents=True, exist_ok=True)
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / ".git").mkdir(exist_ok=True)

        ws_files = item.get("workspace_files") or {}
        if not isinstance(ws_files, Mapping):
            raise Tier3FixtureValidationError(f"{path}: {case_id}.workspace_files must be an object")
        for rel_str, content in ws_files.items():
            rel = _validate_relative_fixture_path(str(rel_str), field_name=f"{case_id}.workspace_files")
            dst = proj_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(str(content), encoding="utf-8")

        home_files = item.get("home_files") or {}
        if not isinstance(home_files, Mapping):
            raise Tier3FixtureValidationError(f"{path}: {case_id}.home_files must be an object")
        for rel_str, content in home_files.items():
            rel = _validate_relative_fixture_path(str(rel_str), field_name=f"{case_id}.home_files")
            dst = home_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(str(content), encoding="utf-8")

        cases.append(
            {
                "case_id": case_id,
                "kind": kind,
                "expect_load": expect_load,
                "prompt": prompt,
                "home_dir": home_dir,
                "workspace_dir": proj_dir,
                "expected_patterns": item.get("expected_patterns", []),
                "forbidden_patterns": item.get("forbidden_patterns", []),
                "min_score": min_score,
                "grader": "declarative",
                "fixture_source": str(path),
                "has_workspace_files": bool(ws_files),
                "has_home_files": bool(home_files),
                "_normalized_expected": norm_expected,
                "_normalized_forbidden": norm_forbidden,
            }
        )
    return cases


BUILTIN_TIER3_FIXTURE_BUILDERS: dict[str, Callable[[Path | str], list[dict[str, Any]]]] = {
    "check-agents": build_check_agents_fixtures,
}


def find_skill_tier3_fixture_path(skill_entry: Mapping[str, Any]) -> Path | None:
    """Return <skill_dir>/fixtures/tier3.json if present for the skill entry."""
    raw_dir = str(skill_entry.get("skill_dir_realpath") or "").strip()
    if raw_dir:
        skill_dir = Path(raw_dir)
    else:
        raw_md = str(skill_entry.get("skill_md_path") or skill_entry.get("realpath") or "").strip()
        if not raw_md:
            return None
        skill_dir = Path(raw_md).parent
    cand = skill_dir / TIER3_FIXTURE_REL_PATH
    return cand if cand.is_file() else None


def resolve_tier3_fixtures(
    skill_entry: Mapping[str, Any],
    root_dir: Path | str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve Tier 3 fixtures for a skill: <skill_dir>/fixtures/tier3.json first, then built-in registry; fail closed."""
    skill_id = str(skill_entry.get("skill_id") or "").strip()
    fixture_path = find_skill_tier3_fixture_path(skill_entry)
    if fixture_path is not None:
        cases = load_declarative_tier3_fixtures(
            fixture_path,
            root_dir,
            expected_skill_id=skill_id or None,
        )
        return cases, {
            "source": "declarative",
            "fixture_path": str(fixture_path),
            "skill_id": skill_id,
        }

    builder = BUILTIN_TIER3_FIXTURE_BUILDERS.get(skill_id)
    if builder is not None:
        return builder(root_dir), {
            "source": "builtin",
            "fixture_path": "",
            "skill_id": skill_id,
        }

    raw_dir = str(skill_entry.get("skill_dir_realpath") or "").strip()
    if not raw_dir:
        raw_md = str(skill_entry.get("skill_md_path") or skill_entry.get("realpath") or "").strip()
        raw_dir = str(Path(raw_md).parent) if raw_md else f"<skill_dir:{skill_id}>"
    expected_path = Path(raw_dir) / TIER3_FIXTURE_REL_PATH
    builtins = ", ".join(sorted(BUILTIN_TIER3_FIXTURE_BUILDERS.keys()))
    raise Tier3FixtureNotFoundError(
        f"No Tier 3 fixture suite found for skill '{skill_id}'. "
        f"Add a declarative schema_version 1 fixture file at '{expected_path}' "
        f"(with top-level 'schema_version': 1, 'skill_id': '{skill_id}', and 'cases' entries containing "
        f"'case_id', 'prompt', 'expected_patterns', 'forbidden_patterns', and optional 'min_score'), "
        f"or use a built-in Tier 3 suite ({builtins})."
    )


def _ignore_tier3_fixture_file(src: str, names: Sequence[str]) -> list[str]:
    if Path(src).name == "fixtures" and "tier3.json" in names:
        return ["tier3.json"]
    return []


def _total_tokens_from_usage(usage: Mapping[str, Any] | None) -> int | None:
    if not isinstance(usage, Mapping):
        return None
    keys = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens", "prompt_tokens", "completion_tokens")
    vals = [int(usage[k]) for k in keys if isinstance(usage.get(k), (int, float))]
    return sum(vals) if vals else None


def run_tier3_paired_eval(
    *,
    skill_entry: Mapping[str, Any],
    cases: Sequence[Mapping[str, Any]] | None = None,
    adapter: AgyHeadlessEvalAdapter | OpenCodeSkillEvalAdapter,
    runtime: str,
    model: str,
    effort: str = "medium",
    reps: int = 1,
    max_calls: int = 20,
    max_tokens: int = 100000,
    max_seconds: float = 120.0,
    explicit_invocation: bool = False,
    rubric_evaluator: Callable[[Mapping[str, Any], str], str] | None = None,
    ledger: FactoryLedger | None = None,
    source: str = "eval",
) -> dict[str, Any]:
    """Run paired with_skill vs without_skill Tier 3 evaluation under strict budgets."""
    if not runtime or not model or not effort:
        raise ValueError("runtime, model, and effort must be explicitly pinned for Tier 3 evaluation")
    skill_id = str(skill_entry.get("skill_id") or "")
    skill_rev = str(skill_entry.get("skill_revision") or "")
    skill_md_src = Path(str(skill_entry.get("skill_md_path") or skill_entry.get("realpath") or ""))

    with contextlib.ExitStack() as stack:
        fixture_source = "custom"
        if cases is None:
            fixture_tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="skill-eval-fixtures-"))
            resolved_cases, fixture_meta = resolve_tier3_fixtures(skill_entry, Path(fixture_tmp))
            active_cases: Sequence[Mapping[str, Any]] = resolved_cases
            fixture_source = str(fixture_meta.get("source") or "custom")
        else:
            active_cases = cases
            if active_cases and all(_is_declarative_case(c) for c in active_cases):
                fixture_source = "declarative"
            elif skill_id in BUILTIN_TIER3_FIXTURE_BUILDERS:
                fixture_source = "builtin"

        calls_used = 0
        tokens_used = 0
        t_start = time.monotonic()

        with_passes = 0
        without_passes = 0
        pair_count = 0
        elapsed_deltas: list[float] = []
        token_deltas: list[float] = []
        without_elapsed_list: list[float] = []
        without_token_list: list[float] = []
        arm_outcomes: dict[tuple[str, bool], list[bool]] = {}
        expected_loads = 0
        missed_loads = 0
        unexpected_loads = 0
        explicit_loads = 0
        rubric_verdicts: list[str] = []
        status = "ok"
        blocked_reason = ""
        skill_text = skill_md_src.read_text(encoding="utf-8", errors="replace") if skill_md_src.is_file() else ""
        skill_src_dir = Path(str(skill_entry.get("skill_dir_realpath") or skill_md_src.parent))

        def _run_arm(case: Mapping[str, Any], with_skill: bool) -> dict[str, Any]:
            with tempfile.TemporaryDirectory(prefix="skill-eval-arm-") as tmp:
                root = Path(tmp)
                home_dir = root / "home"
                ws_dir = root / "ws"
                home_dir.mkdir(parents=True, exist_ok=True)
                ws_dir.mkdir(parents=True, exist_ok=True)
                if case.get("home_dir") and Path(case["home_dir"]).is_dir():
                    shutil.copytree(case["home_dir"], home_dir, dirs_exist_ok=True)
                if case.get("workspace_dir") and Path(case["workspace_dir"]).is_dir():
                    shutil.copytree(case["workspace_dir"], ws_dir, dirs_exist_ok=True)
                skill_idx: dict[str, Mapping[str, Any]] = {}
                if with_skill and skill_md_src.is_file():
                    dst_dir = ws_dir / ".agents" / "skills" / skill_id
                    if skill_src_dir.is_dir():
                        shutil.copytree(
                            skill_src_dir,
                            dst_dir,
                            dirs_exist_ok=True,
                            ignore=_ignore_tier3_fixture_file,
                        )
                    else:
                        dst_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(skill_md_src, dst_dir / "SKILL.md")
                    dst_md = dst_dir / "SKILL.md"
                    entry_copy = dict(skill_entry)
                    entry_copy["skill_md_path"] = str(dst_md)
                    entry_copy["realpath"] = os.path.realpath(dst_md)
                    skill_idx[os.path.realpath(dst_md)] = entry_copy
                    skill_idx[str(dst_md)] = entry_copy

                snap_before = _snapshot_tree(ws_dir)
                if isinstance(adapter, AgyHeadlessEvalAdapter):
                    res = adapter.run_prompt(
                        prompt=str(case["prompt"]),
                        model=model,
                        effort=effort,
                        home_dir=home_dir,
                        workspace_dir=ws_dir,
                        skill_index_by_realpath=skill_idx,
                        disable_slash_commands=not explicit_invocation,
                    )
                    res["routing_observable"] = True
                else:
                    if _is_declarative_case(case):
                        sys_prompt = (
                            "Answer concisely and accurately based on the prompt and any provided workspace files. "
                            'Respond ONLY with a valid JSON object: {"answer": "<your response>"}.'
                        )
                        if with_skill and skill_text:
                            sys_prompt = f"{sys_prompt}\n\nActive Skill ({skill_id}):\n{skill_text}"
                        ctx_lines: list[str] = []
                        if case.get("has_workspace_files"):
                            for fpath in sorted(ws_dir.rglob("*")):
                                if not fpath.is_file():
                                    continue
                                rel_parts = fpath.relative_to(ws_dir).parts
                                if ".git" in rel_parts or rel_parts[:2] == (".agents", "skills"):
                                    continue
                                rel_posix = fpath.relative_to(ws_dir).as_posix()
                                ctx_lines.append(
                                    f"[workspace ({rel_posix})]\n{fpath.read_text(encoding='utf-8', errors='replace').strip()}"
                                )
                        if case.get("has_home_files"):
                            for fpath in sorted(home_dir.rglob("*")):
                                if not fpath.is_file():
                                    continue
                                rel_parts = fpath.relative_to(home_dir).parts
                                if ".gemini" in rel_parts:
                                    continue
                                rel_posix = fpath.relative_to(home_dir).as_posix()
                                ctx_lines.append(
                                    f"[home (~/{rel_posix})]\n{fpath.read_text(encoding='utf-8', errors='replace').strip()}"
                                )
                        user_msg = str(case["prompt"])
                        if ctx_lines:
                            user_msg = f"{user_msg}\n\nWorkspace/home files:\n" + "\n\n".join(ctx_lines)
                    else:
                        sys_prompt = (
                            "Answer concisely based on the provided workspace/home instruction files. "
                            'Respond ONLY with a valid JSON object: {"answer": "<your response>"}.'
                        )
                        if with_skill and skill_text:
                            sys_prompt = f"{sys_prompt}\n\nActive Skill ({skill_id}):\n{skill_text}"
                        ctx_lines = []
                        for label, rel_path in (
                            ("global (~/.codex/AGENTS.md)", home_dir / ".codex" / "AGENTS.md"),
                            ("project (AGENTS.md)", ws_dir / "AGENTS.md"),
                        ):
                            if rel_path.is_file():
                                ctx_lines.append(
                                    f"[{label}]\n{rel_path.read_text(encoding='utf-8', errors='replace').strip()}"
                                )
                        user_msg = str(case["prompt"])
                        if ctx_lines:
                            user_msg = f"{user_msg}\n\nWorkspace/home files:\n" + "\n\n".join(ctx_lines)
                        else:
                            user_msg = f"{user_msg}\n\nWorkspace/home files:\n(no AGENTS.md files present)"
                    res = adapter.chat_json(
                        system_prompt=sys_prompt,
                        user_prompt=user_msg,
                    )
                    if res["status"] == "ok":
                        parsed_obj = res.get("parsed")
                        if isinstance(parsed_obj, Mapping) and isinstance(parsed_obj.get("answer"), str):
                            res["assistant_text"] = parsed_obj["answer"]
                        else:
                            res["assistant_text"] = json.dumps(parsed_obj or {})
                        res["loaded_skill_ids"] = []
                        res["routing_observable"] = False
                snap_after = _snapshot_tree(ws_dir)
                res["passed"] = (
                    grade_tier3_response(
                        case,
                        str(res.get("assistant_text") or ""),
                        snapshot_before=snap_before,
                        snapshot_after=snap_after,
                    )
                    if res["status"] == "ok"
                    else False
                )
                return res

        for rep_idx in range(max(1, reps)):
            for c_idx, case in enumerate(active_cases):
                if calls_used + 2 > max_calls or tokens_used >= max_tokens or (time.monotonic() - t_start) >= max_seconds:
                    status = "incomplete"
                    blocked_reason = "budget_exhausted"
                    break

                order = (True, False) if rep_idx % 2 == 0 else (False, True)
                arm_results: dict[bool, dict[str, Any]] = {}
                for with_skill in order:
                    calls_used += 1
                    res = _run_arm(case, with_skill)
                    arm_results[with_skill] = res
                    tok = _total_tokens_from_usage(res.get("usage"))
                    if tok is not None:
                        tokens_used += tok
                    if res["status"] == "blocked":
                        status = "blocked"
                        blocked_reason = str(res.get("blocked_reason") or "adapter_blocked")
                        break
                    if res["status"] == "incomplete":
                        status = "incomplete"
                        blocked_reason = str(res.get("blocked_reason") or "budget_exhausted")
                        break
                if status != "ok":
                    break

                res_with = arm_results[True]
                res_without = arm_results[False]
                case_key = str(case.get("case_id") or c_idx)
                arm_outcomes.setdefault((case_key, True), []).append(bool(res_with["passed"]))
                arm_outcomes.setdefault((case_key, False), []).append(bool(res_without["passed"]))
                pair_count += 1
                if res_with["passed"]:
                    with_passes += 1
                if res_without["passed"]:
                    without_passes += 1

                if res_with.get("elapsed_ms") is not None and res_without.get("elapsed_ms") is not None:
                    elapsed_deltas.append(float(res_with["elapsed_ms"]) - float(res_without["elapsed_ms"]))
                    without_elapsed_list.append(float(res_without["elapsed_ms"]))
                t_w = _total_tokens_from_usage(res_with.get("usage"))
                t_wo = _total_tokens_from_usage(res_without.get("usage"))
                if t_w is not None and t_wo is not None:
                    token_deltas.append(float(t_w) - float(t_wo))
                    without_token_list.append(float(t_wo))

                if res_with.get("routing_observable", True):
                    loaded_ids = set(res_with.get("loaded_skill_ids") or [])
                    was_loaded = skill_id in loaded_ids
                    if explicit_invocation:
                        if was_loaded:
                            explicit_loads += 1
                    else:
                        if case.get("expect_load"):
                            if was_loaded:
                                expected_loads += 1
                            else:
                                missed_loads += 1
                        elif was_loaded:
                            unexpected_loads += 1

                if rubric_evaluator is not None:
                    rubric_verdicts.append(str(rubric_evaluator(case, str(res_with.get("assistant_text") or ""))))
            if status != "ok":
                break

        disagreement_count = sum(1 for outcomes in arm_outcomes.values() if len(set(outcomes)) > 1)
        pass_delta_pp: float | None = None
        with_pass_rate: float | None = None
        if pair_count > 0:
            pass_delta_pp = ((with_passes - without_passes) / pair_count) * 100.0
            with_pass_rate = with_passes / pair_count
        med_elapsed = float(statistics.median(elapsed_deltas)) if elapsed_deltas else None
        med_tokens = float(statistics.median(token_deltas)) if token_deltas else None
        base_elapsed = float(statistics.median(without_elapsed_list)) if without_elapsed_list else None
        base_tokens = float(statistics.median(without_token_list)) if without_token_list else None
        latency_overhead_pct = (
            (med_elapsed / base_elapsed) * 100.0
            if med_elapsed is not None and base_elapsed is not None and base_elapsed > 0
            else None
        )
        token_overhead_pct = (
            (med_tokens / base_tokens) * 100.0
            if med_tokens is not None and base_tokens is not None and base_tokens > 0
            else None
        )
        rubric_summary = ",".join(rubric_verdicts[:4]) if rubric_verdicts else ""
        det_pass = (with_passes >= without_passes and with_passes > 0) if pair_count > 0 else None

        if ledger is not None and not ledger.read_only:
            eval_id = hashlib.sha256(
                f"t3:{skill_id}:{skill_rev}:{runtime}:{model}:{effort}:{source}:{pair_count}".encode("utf-8")
            ).hexdigest()[:16]
            t3_metrics: dict[str, Any] = {
                "calls_used": calls_used,
                "tokens_used": tokens_used,
                "fixture_source": fixture_source,
            }
            if with_pass_rate is not None:
                t3_metrics["with_pass_rate"] = round(with_pass_rate, 4)
            if token_overhead_pct is not None:
                t3_metrics["token_overhead_pct"] = round(token_overhead_pct, 2)
            if latency_overhead_pct is not None:
                t3_metrics["latency_overhead_pct"] = round(latency_overhead_pct, 2)
            ledger.upsert_skill_evaluation(
                eval_id=eval_id,
                tier=3,
                source=source,
                skill_id=skill_id,
                skill_revision=skill_rev,
                runtime=runtime,
                model=model,
                effort=effort,
                method="paired_with_without",
                status=status,
                blocked_reason=blocked_reason,
                verdict=status,
                sample_size=pair_count,
                pass_delta_pp=pass_delta_pp,
                median_elapsed_delta_ms=med_elapsed,
                median_token_delta=med_tokens,
                disagreement_count=disagreement_count,
                expected_loads=expected_loads,
                missed_loads=missed_loads,
                unexpected_loads=unexpected_loads,
                explicit_loads=explicit_loads,
                deterministic_pass=det_pass,
                rubric_verdict=rubric_summary,
                metrics=t3_metrics,
            )

        return {
            "tier": 3,
            "skill_id": skill_id,
            "skill_revision": skill_rev,
            "runtime": runtime,
            "model": model,
            "effort": effort,
            "fixture_source": fixture_source,
            "status": status,
            "blocked_reason": blocked_reason,
            "sample_size": pair_count,
            "with_passes": with_passes,
            "without_passes": without_passes,
            "pass_delta_pp": pass_delta_pp,
            "median_elapsed_delta_ms": med_elapsed,
            "median_token_delta": med_tokens,
            "disagreement_count": disagreement_count,
            "expected_loads": expected_loads,
            "missed_loads": missed_loads,
            "unexpected_loads": unexpected_loads,
            "explicit_loads": explicit_loads,
            "deterministic_pass": det_pass,
            "rubric_verdict": rubric_summary,
        }
