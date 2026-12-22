"""OpenCode DeepSeek Flash (`FlashRouter`) fast-paths for Renovate PRs and simple pin bumps."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any, Callable, Mapping, Sequence

from .artifacts import (
    FACTORY_DIR_NAME,
    _git,
    deliver_push,
    factory_dir,
    freeze_candidate,
    preflight_candidate,
    write_json,
)
from .beads import close_bead, get_bead_detail
from .forgejo_pr import (
    ForgejoClient,
    deliver_pr,
    load_forgejo_token,
    parse_forgejo_remote,
)
from .git_freshness import resolve_origin_base
from .kube_watch import (
    DEFAULT_RENOVATE_BLOCKED_PATHS,
    DEFAULT_RENOVATE_SAFE_PATHS,
    KubeWatchConfig,
    _match_any_glob,
    classify_semver_delta,
    evaluate_raw_statuses_strict,
    load_kube_watch_config,
)
from .ledger import FactoryLedger, KubeWatchItem
from .llm_router import FlashRouter
from .repo_policy import resolve_repo_policy

_EXTRA_SAFE_PIN_PATHS: tuple[str, ...] = (
    *DEFAULT_RENOVATE_SAFE_PATHS,
    "*/main/kustomization.yaml",
    "versions.env",
    "init/consumer-pins.conf",
)

_PIN_BUMP_HINT_RE = re.compile(
    r"(?:"
    r"\b(?:outdated|bump|upgrade|update|pin|newtag|digest|renovate)\b"
    r"|\bv?\d+\.\d+(?:\.\d+)?\s*(?:->|→|to)\s*v?\d+\.\d+"
    r")",
    re.IGNORECASE,
)

_DISALLOWED_PIN_BUMP_RE = re.compile(
    r"(?:"
    r"\bhelmchart\b"
    r"|\bhelm\b"
    r"|\bchart\b"
    r"|\bcve[-_ ]?waiver\b"
    r"|\btrivyignore\b"
    r"|\b(?:rbac|clusterrole|secret|sops|migration|schema|crd)\b"
    r"|\b\.tgz\b"
    r")",
    re.IGNORECASE,
)

_REL_PATH_TOKEN_RE = re.compile(r"\b([A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)+)\b")
_CURRENT_PIN_RE = re.compile(r"Current pin:\s*`?([A-Za-z0-9._:/-]+)`?", re.IGNORECASE)
_PR_LINE_RE = re.compile(r"(?mi)^\s*PR:\s*#(\d+)")

MAX_PIN_CANDIDATE_FILES = 3
MAX_PIN_FILES_BYTES = 24_576
DEFAULT_PIN_CHECK_TIMEOUT_S = 90.0


@dataclass(frozen=True)
class FlashBumpResult:
    """Structured outcome of a DeepSeek Flash version-bump fast-path attempt."""

    handled: bool
    kind: str
    issue_id: str
    repo_root: str
    reason: str
    pr_number: int | None = None
    merge_sha: str = ""
    model: str = ""
    fallback_to_agy: bool = True
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_forgejo_client(repo_root: Path) -> tuple[ForgejoClient, str]:
    remote_url = _git(repo_root, "remote", "get-url", "origin")
    if remote_url.returncode != 0 or not remote_url.stdout.strip():
        raise RuntimeError(f"Missing origin remote in {repo_root}")
    api_base, repo_slug = parse_forgejo_remote(remote_url.stdout.strip())
    return ForgejoClient(api_base, load_forgejo_token()), repo_slug


def _verify_merge_ancestor(repo_root: Path, *, base_branch: str, merge_sha: str) -> bool:
    if not merge_sha:
        return False
    fetch = _git(repo_root, "fetch", "--quiet", "origin", base_branch)
    if fetch.returncode != 0:
        return False
    anc = _git(repo_root, "merge-base", "--is-ancestor", merge_sha, f"origin/{base_branch}")
    return anc.returncode == 0


def _resolve_kube_item_for_issue(
    ledger: FactoryLedger,
    issue_id: str,
) -> KubeWatchItem | None:
    try:
        items = ledger.get_kube_watch_items_by_bead(issue_id)
    except Exception:
        return None
    if not items:
        return None
    return next((it for it in items if it.status == "open"), items[0])


def _resolve_renovate_pr_number(
    repo_root: Path,
    issue_id: str,
    kw_item: KubeWatchItem | None,
) -> int | None:
    if kw_item is not None and kw_item.source_type == "renovate_pr" and kw_item.pr_number:
        return int(kw_item.pr_number)
    if kw_item is not None and kw_item.fingerprint.startswith("renovate:") and "#" in kw_item.fingerprint:
        tail = kw_item.fingerprint.rsplit("#", 1)[-1]
        if tail.isdigit():
            return int(tail)
    detail, _err = get_bead_detail(repo_root, issue_id)
    if detail is not None and detail.description:
        m = _PR_LINE_RE.search(detail.description)
        if m:
            return int(m.group(1))
    return None


def _mark_kube_item_resolved(
    ledger: FactoryLedger,
    kw_item: KubeWatchItem | None,
    *,
    now: float | None = None,
) -> None:
    if kw_item is None:
        return
    ts = time.time() if now is None else float(now)
    try:
        ledger.upsert_kube_watch_item(
            fingerprint=kw_item.fingerprint,
            source_type=kw_item.source_type,
            cluster=kw_item.cluster,
            repo_name=kw_item.repo_name,
            repo_root=kw_item.repo_root,
            title=kw_item.title,
            severity=kw_item.severity,
            bead_id=kw_item.bead_id,
            pr_number=kw_item.pr_number,
            head_sha=kw_item.head_sha,
            triage_action=kw_item.triage_action,
            status="resolved",
            meta={**(kw_item.meta or {}), "resolved_by": "flash_fast_path"},
            now=ts,
        )
    except Exception:
        pass


def try_flash_renovate_fast_path(
    repo_root: str | Path,
    issue_id: str,
    *,
    ledger: FactoryLedger,
    flash_router: FlashRouter | None = None,
    kube_watch_item: KubeWatchItem | None = None,
    cfg: KubeWatchConfig | None = None,
    forgejo_client_factory: Callable[[Path], tuple[ForgejoClient, str]] | None = None,
    close_bead_fn: Callable[..., dict[str, Any]] | None = None,
    track_release_fn: Callable[..., Any] | None = None,
    verify_merge_fn: Callable[[Path, str, str], bool] | None = None,
) -> FlashBumpResult:
    """Verify and squash-merge a CI-green safe Renovate PR using DeepSeek Flash without spawning AGY."""
    root = Path(repo_root).expanduser().resolve()
    kw_item = kube_watch_item or _resolve_kube_item_for_issue(ledger, issue_id)
    if kw_item is None or kw_item.source_type != "renovate_pr":
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            reason="not_renovate_pr",
        )

    pr_number = _resolve_renovate_pr_number(root, issue_id, kw_item)
    if not pr_number or pr_number <= 0:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            reason="missing_pr_number",
        )

    router = flash_router or FlashRouter(ledger=ledger)
    watch_cfg = cfg or load_kube_watch_config()
    safe_globs = watch_cfg.renovate_safe_paths or DEFAULT_RENOVATE_SAFE_PATHS
    blocked_globs = watch_cfg.renovate_blocked_paths or DEFAULT_RENOVATE_BLOCKED_PATHS

    try:
        make_client = forgejo_client_factory or _default_forgejo_client
        client, repo_slug = make_client(root)
        if "#" in kw_item.fingerprint and kw_item.fingerprint.startswith("renovate:"):
            fp_slug = kw_item.fingerprint[len("renovate:") :].rsplit("#", 1)[0].strip()
            if "/" in fp_slug:
                repo_slug = fp_slug
        pr = client.get_pull(repo_slug, pr_number)
    except Exception as exc:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason=f"forgejo_fetch_error:{type(exc).__name__}",
        )

    if str(pr.get("state") or "").lower() != "open" or bool(pr.get("merged")) or bool(pr.get("draft")):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="pr_not_open_ready",
        )
    if pr.get("mergeable") is False:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="pr_not_mergeable",
        )

    head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    base = pr.get("base") if isinstance(pr.get("base"), Mapping) else {}
    head_ref = str(head.get("ref") or "")
    head_sha = str(head.get("sha") or "")
    base_ref = str(base.get("ref") or "main")
    merge_base = str(pr.get("merge_base") or "")
    title = str(pr.get("title") or kw_item.title).strip()
    body = str(pr.get("body") or "")
    pr_url = str(pr.get("html_url") or "")

    if not head_ref.startswith("renovate/") or not head_sha:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="invalid_renovate_head",
        )

    head_repo = head.get("repo") if isinstance(head.get("repo"), Mapping) else {}
    base_repo = base.get("repo") if isinstance(base.get("repo"), Mapping) else {}
    if head_repo and base_repo:
        if str(head_repo.get("full_name") or repo_slug) != str(base_repo.get("full_name") or repo_slug):
            return FlashBumpResult(
                handled=False,
                kind="renovate_pr",
                issue_id=issue_id,
                repo_root=str(root),
                pr_number=pr_number,
                reason="fork_pr_rejected",
            )

    try:
        br = client.get_branch(repo_slug, base_ref)
        live_base_sha = str(((br or {}).get("commit") or {}).get("id") or "") if isinstance(br, Mapping) else ""
    except Exception:
        live_base_sha = ""
    if live_base_sha and merge_base and merge_base != live_base_sha:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="behind_base",
        )

    try:
        files = client.list_pull_files(repo_slug, pr_number)
        changed_paths = [str(f.get("filename") or "").strip() for f in files if f.get("filename")]
    except Exception:
        changed_paths = []
    if not changed_paths:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="empty_changed_paths",
        )
    if any(_match_any_glob(p, blocked_globs) for p in changed_paths):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="blocked_path",
        )
    if any(not _match_any_glob(p, safe_globs) for p in changed_paths):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="unlisted_path",
        )

    semver_delta = classify_semver_delta(title, body)
    if semver_delta not in ("patch", "digest"):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason=f"semver_not_fast:{semver_delta}",
        )

    try:
        bp = client.get_branch_protection(repo_slug, base_ref)
        required_contexts = (
            [str(c).strip() for c in (bp.get("status_check_contexts") or []) if str(c).strip()]
            if isinstance(bp, Mapping) and bp.get("enable_status_check")
            else []
        )
        raw_statuses = client.list_commit_statuses(repo_slug, head_sha)
    except Exception as exc:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason=f"ci_status_error:{type(exc).__name__}",
        )

    strict = evaluate_raw_statuses_strict(raw_statuses, required_contexts)
    first_party_exempt = "docker.butakov.su/" in title or "docker.butakov.su/" in body[:1000]
    stab = strict["stability_days_status"]
    stability_ok = stab == "success" or semver_delta == "digest" or first_party_exempt or stab == "absent"
    if stab in ("pending", "failure", "error"):
        stability_ok = False

    has_any_success = any(st == "success" for st in strict["status_map"].values())
    checks_ok = bool(strict["all_required_success"]) or (
        not required_contexts
        and has_any_success
        and not strict["failed_or_blocked"]
        and not strict["missing_or_pending"]
    )
    if strict["wildcard_contexts"] or not checks_ok or not stability_ok:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="ci_or_stability_not_green",
        )

    diff_text = client.get_pull_diff(repo_slug, pr_number, max_bytes=24576)
    if not diff_text.strip():
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            reason="empty_diff",
        )

    system_prompt = (
        "You are reviewing a Renovate dependency/tag/digest PR for the Agent Factory fast-path. "
        "Approve ONLY if the diff strictly matches a safe patch/digest pin update with no unexpected code, "
        "secrets, RBAC, CRD/migration, or breaking changes. "
        "Respond ONLY with JSON: {\"approve\": true|false, \"reason\": \"<1-line>\", \"commit_subject\": \"<short title>\"}."
    )
    user_payload = {
        "repo": repo_slug,
        "pr_number": pr_number,
        "title": title,
        "body": body[:1500],
        "semver_delta": semver_delta,
        "changed_paths": changed_paths,
        "strict_checks": strict,
        "diff": diff_text[:12000],
    }
    routed = router.chat_json(
        system_prompt=system_prompt,
        user_prompt=json.dumps(user_payload, ensure_ascii=False, sort_keys=True),
        session_prefix=f"factory-flash-renovate-{pr_number}",
        temperature=0.0,
        role="renovate_fast_path",
        scope="flash_bump",
    )
    full_model = (
        f"{routed.provider}/{routed.model}"
        if routed.provider and "/" not in routed.model
        else routed.model
    )
    if not routed.ok or not isinstance(routed.parsed, Mapping):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            model=full_model,
            reason=f"flash_error:{routed.error}",
        )
    if routed.parsed.get("approve") is not True:
        decline_reason = str(routed.parsed.get("reason") or "flash_rejected").strip()[:160]
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            model=full_model,
            reason=f"flash_declined:{decline_reason}",
        )

    commit_subject = str(routed.parsed.get("commit_subject") or "").strip() or f"{title} (#{pr_number})"
    try:
        merge_resp = client.merge_pull(
            repo_slug,
            pr_number,
            title=commit_subject[:120],
            message=f"Merged via Factory DeepSeek Flash fast-path ({full_model}).\nPR: {pr_url}".strip(),
            head_commit_id=head_sha,
            delete_branch_after_merge=True,
        )
        merge_sha = ""
        if isinstance(merge_resp, Mapping):
            merge_sha = str(merge_resp.get("sha") or merge_resp.get("merge_commit_sha") or "").strip()
        if not merge_sha:
            refreshed = client.get_pull(repo_slug, pr_number)
            merge_sha = str(refreshed.get("merge_commit_sha") or "").strip()
    except Exception as exc:
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            model=full_model,
            reason=f"merge_failed:{type(exc).__name__}",
        )

    verifier = verify_merge_fn or (
        lambda r, b, s: _verify_merge_ancestor(r, base_branch=b, merge_sha=s)
    )
    if not merge_sha or not verifier(root, base_ref, merge_sha):
        return FlashBumpResult(
            handled=False,
            kind="renovate_pr",
            issue_id=issue_id,
            repo_root=str(root),
            pr_number=pr_number,
            merge_sha=merge_sha,
            model=full_model,
            reason="remote_merge_unverified",
        )

    if track_release_fn is not None:
        try:
            track_release_fn(
                root,
                merge_sha,
                issue_id=issue_id,
                pr_number=pr_number,
                pr_url=pr_url or None,
            )
        except Exception:
            pass

    close_fn = close_bead_fn or close_bead
    try:
        close_fn(
            root,
            issue_id,
            reason=f"Flash fast-path merged Renovate PR #{pr_number} ({merge_sha[:12]})",
        )
    except Exception:
        pass

    _mark_kube_item_resolved(ledger, kw_item)
    ledger.record_event(
        "flash_renovate_merged",
        {
            "issue_id": issue_id,
            "repo": repo_slug,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "merge_sha": merge_sha,
            "model": full_model,
            "changed_paths": changed_paths,
        },
    )
    return FlashBumpResult(
        handled=True,
        kind="renovate_pr",
        issue_id=issue_id,
        repo_root=str(root),
        pr_number=pr_number,
        merge_sha=merge_sha,
        model=full_model,
        fallback_to_agy=False,
        reason="renovate_pr_merged",
        details={"changed_paths": changed_paths, "pr_url": pr_url},
    )


def _select_pin_bump_files(
    repo_root: Path,
    *,
    title: str,
    description: str,
) -> list[str]:
    ls_proc = _git(repo_root, "ls-files")
    if ls_proc.returncode != 0:
        return []
    tracked = {line.strip() for line in ls_proc.stdout.splitlines() if line.strip()}
    combined = f"{title}\n{description}"

    candidates: list[str] = []
    for match in _REL_PATH_TOKEN_RE.finditer(combined):
        rel = match.group(1).strip("./")
        if rel in tracked and rel not in candidates:
            candidates.append(rel)
    for rel in sorted(tracked):
        if "/" not in rel and rel not in candidates:
            if re.search(rf"(?<![A-Za-z0-9._/-]){re.escape(rel)}(?![A-Za-z0-9._/-])", combined):
                candidates.append(rel)

    def _filter_safe(paths: Sequence[str]) -> list[str]:
        return [
            p
            for p in paths
            if not _match_any_glob(p, DEFAULT_RENOVATE_BLOCKED_PATHS)
            and _match_any_glob(p, _EXTRA_SAFE_PIN_PATHS)
            and (repo_root / p).is_file()
        ]

    filtered = _filter_safe(candidates)
    if not filtered:
        pin_m = _CURRENT_PIN_RE.search(combined)
        search_terms: list[str] = []
        if pin_m:
            raw_pin = pin_m.group(1)
            image_part = raw_pin.split(":", 1)[0].rsplit("/", 1)[-1].strip()
            if len(image_part) >= 3:
                search_terms.append(image_part)
        grep_candidates: list[str] = []
        for term in search_terms:
            gp = _git(repo_root, "grep", "-l", "-F", term)
            if gp.returncode == 0:
                for line in gp.stdout.splitlines():
                    rel = line.strip()
                    if rel in tracked and rel not in grep_candidates:
                        grep_candidates.append(rel)
        filtered = _filter_safe(grep_candidates)
    if not (1 <= len(filtered) <= MAX_PIN_CANDIDATE_FILES):
        return []
    total_bytes = sum((repo_root / p).stat().st_size for p in filtered)
    if total_bytes > MAX_PIN_FILES_BYTES:
        return []
    return filtered


def _apply_exact_edits(
    wt: Path,
    *,
    allowed_paths: set[str],
    edits: Sequence[Mapping[str, Any]],
) -> tuple[bool, str]:
    if not edits:
        return False, "empty_edits"
    applied = 0
    for item in edits:
        if not isinstance(item, Mapping):
            return False, "invalid_edit_item"
        rel = str(item.get("path") or "").strip().lstrip("./")
        old_text = str(item.get("old_text") or "")
        new_text = str(item.get("new_text") or "")
        if not rel or rel not in allowed_paths or ".." in Path(rel).parts:
            return False, f"disallowed_edit_path:{rel}"
        if not old_text or old_text == new_text:
            return False, f"noop_or_empty_edit:{rel}"
        target = (wt / rel).resolve()
        try:
            target.relative_to(wt.resolve())
        except ValueError:
            return False, f"path_escape:{rel}"
        if not target.is_file():
            return False, f"missing_target:{rel}"
        content = target.read_text(encoding="utf-8")
        count = content.count(old_text)
        if count != 1:
            return False, f"non_unique_old_text:{rel}:{count}"
        target.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
        applied += 1
    return (applied > 0), ("ok" if applied > 0 else "no_edits_applied")


def try_flash_pin_bump_fast_path(
    repo_root: str | Path,
    issue_id: str,
    *,
    ledger: FactoryLedger,
    flash_router: FlashRouter | None = None,
    title: str = "",
    description: str = "",
    allow_blocking_ci: bool = False,
    close_bead_fn: Callable[..., dict[str, Any]] | None = None,
    track_release_fn: Callable[..., Any] | None = None,
    deliver_pr_fn: Callable[..., dict[str, Any]] | None = None,
    deliver_push_fn: Callable[..., dict[str, Any]] | None = None,
    check_timeout_s: float = DEFAULT_PIN_CHECK_TIMEOUT_S,
) -> FlashBumpResult:
    """Execute a bounded pure pin/version bump in an isolated temp worktree via DeepSeek Flash."""
    root = Path(repo_root).expanduser().resolve()
    kw_item = _resolve_kube_item_for_issue(ledger, issue_id)
    if kw_item is not None and kw_item.source_type == "renovate_pr":
        return try_flash_renovate_fast_path(
            root,
            issue_id,
            ledger=ledger,
            flash_router=flash_router,
            kube_watch_item=kw_item,
            close_bead_fn=close_bead_fn,
            track_release_fn=track_release_fn,
        )

    eff_title = title.strip()
    eff_desc = description.strip()
    if not eff_title or not eff_desc:
        detail, _err = get_bead_detail(root, issue_id)
        if detail is not None:
            eff_title = eff_title or detail.title.strip()
            eff_desc = eff_desc or detail.description.strip()

    combined = f"{eff_title}\n{eff_desc}"
    if not _PIN_BUMP_HINT_RE.search(combined) or _DISALLOWED_PIN_BUMP_RE.search(combined):
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            reason="ineligible_for_pin_fast_path",
        )

    policy = resolve_repo_policy(root)
    if not policy.validation_commands:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            reason="no_validation_commands",
        )
    if policy.delivery_style not in ("local_squash", "local_squash_no_ci", "pr_ci"):
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            reason=f"unsupported_delivery_style:{policy.delivery_style}",
        )
    if policy.delivery_style == "pr_ci" and not allow_blocking_ci:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            reason="pr_ci_requires_blocking_ci",
        )

    target_files = _select_pin_bump_files(root, title=eff_title, description=eff_desc)
    if not target_files:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            reason="ambiguous_or_unsafe_target_files",
        )

    file_contents = {p: (root / p).read_text(encoding="utf-8", errors="replace") for p in target_files}
    router = flash_router or FlashRouter(ledger=ledger)
    edit_prompt = (
        "You perform ONLY minimal, surgical version/pin/tag/digest bump edits in the provided files. "
        "Set can_apply=false if the task requires code/logic changes, Harbor OCI uploads, Helm chart rendering, "
        "or extra files not provided. Respond ONLY with JSON: "
        "{\"can_apply\": true|false, \"reason\": \"<1-line>\", \"commit_subject\": \"<short commit>\", "
        "\"edits\": [{\"path\": \"<rel_path>\", \"old_text\": \"<exact unique substring>\", \"new_text\": \"<replacement>\"}]}."
    )
    routed = router.chat_json(
        system_prompt=edit_prompt,
        user_prompt=json.dumps(
            {
                "issue_id": issue_id,
                "title": eff_title,
                "description": eff_desc[:3000],
                "validation_commands": list(policy.validation_commands),
                "files": file_contents,
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        session_prefix=f"factory-flash-pin-{issue_id}",
        temperature=0.0,
        role="pin_bump_edit",
        scope="flash_bump",
    )
    full_model = (
        f"{routed.provider}/{routed.model}"
        if routed.provider and "/" not in routed.model
        else routed.model
    )
    if not routed.ok or not isinstance(routed.parsed, Mapping):
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason=f"flash_edit_error:{routed.error}",
        )
    if routed.parsed.get("can_apply") is not True:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason=f"flash_declined:{str(routed.parsed.get('reason') or 'cannot_apply')[:120]}",
        )

    edits = routed.parsed.get("edits")
    if not isinstance(edits, list) or not edits:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason="flash_empty_edits",
        )

    base_res = resolve_origin_base(root, policy.default_branch)
    if base_res.fetch_attempted and base_res.fetch_ok is False:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason=f"origin_fetch_failed:{base_res.fetch_error[:100]}",
        )
    base_ref = base_res.base_ref
    base_sha = base_res.base_sha
    if not base_sha:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason="missing_base_sha",
        )

    branch = f"factory/flash-{re.sub(r'[^a-zA-Z0-9_-]+', '-', issue_id).strip('-').lower()[:24]}-{int(time.time())}"
    tmp_dir = Path(tempfile.mkdtemp(prefix="factory-flash-bump-"))
    wt = tmp_dir / "wt"
    wt_added = False
    try:
        add_proc = _git(root, "worktree", "add", str(wt), "-b", branch, base_sha)
        if add_proc.returncode != 0:
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason=f"worktree_add_failed:{add_proc.stderr.strip()[:120]}",
            )
        wt_added = True

        ok_apply, apply_reason = _apply_exact_edits(wt, allowed_paths=set(target_files), edits=edits)
        if not ok_apply:
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason=apply_reason,
            )

        checks: list[dict[str, Any]] = []
        for raw_cmd in policy.validation_commands:
            argv = shlex.split(raw_cmd)
            if not argv:
                continue
            try:
                cproc = subprocess.run(
                    argv,
                    cwd=str(wt),
                    capture_output=True,
                    text=True,
                    timeout=check_timeout_s,
                    check=False,
                )
                checks.append({"command": raw_cmd, "exit_code": int(cproc.returncode)})
                if cproc.returncode != 0:
                    return FlashBumpResult(
                        handled=False,
                        kind="pin_bump",
                        issue_id=issue_id,
                        repo_root=str(root),
                        model=full_model,
                        reason=f"check_failed:{raw_cmd}",
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return FlashBumpResult(
                    handled=False,
                    kind="pin_bump",
                    issue_id=issue_id,
                    repo_root=str(root),
                    model=full_model,
                    reason=f"check_error:{type(exc).__name__}",
                )

        if not checks:
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason="no_checks_executed",
            )

        commit_subject = str(routed.parsed.get("commit_subject") or "").strip() or f"chore: {eff_title[:72]}"
        fdir = factory_dir(wt)
        write_json(
            fdir / "task.json",
            {
                "lane_id": f"flash-{issue_id}",
                "issue_id": issue_id,
                "title": eff_title,
                "repo_root": str(root),
                "repo_name": policy.repo_name,
                "worktree_path": str(wt),
                "branch": branch,
                "base_branch": policy.default_branch,
                "base_sha": base_sha,
                "delivery_mode": "deliver",
                "repo_policy": policy.to_dict(),
            },
        )
        _git(wt, "add", *target_files)
        commit_proc = _git(wt, "commit", "-m", commit_subject[:120])
        if commit_proc.returncode != 0:
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason=f"commit_failed:{commit_proc.stderr.strip()[:120]}",
            )

        frozen = freeze_candidate(wt, base_sha, checks=checks, summary=commit_subject)
        cand_sha = str(frozen["candidate_sha256"])
        preflight_candidate(wt, expected_sha=cand_sha, base_branch=policy.default_branch, write_artifact=True)
        diff_patch = (fdir / "diff.patch").read_text(encoding="utf-8", errors="replace")

        rev_prompt = (
            "Review this minimal pin bump candidate diff and checks. "
            "Respond ONLY with JSON: {\"verdict\": \"PASS\"|\"FIX\", \"reason\": \"<1-line>\"}."
        )
        rev = router.chat_json(
            system_prompt=rev_prompt,
            user_prompt=json.dumps(
                {
                    "issue_id": issue_id,
                    "title": eff_title,
                    "candidate_sha256": cand_sha,
                    "checks": checks,
                    "diff_patch": diff_patch[:12000],
                },
                ensure_ascii=False,
                sort_keys=True,
            ),
            session_prefix=f"factory-flash-pin-rev-{issue_id}",
            temperature=0.0,
            role="pin_bump_review",
            scope="flash_bump",
        )
        rev_verdict = str((rev.parsed or {}).get("verdict") or "FIX").strip().upper() if rev.ok else "FIX"
        if rev_verdict != "PASS":
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason="flash_review_rejected",
            )

        (fdir / "review.md").write_text(
            f"candidate_sha256: {cand_sha}\nVERDICT: PASS\n\nReviewed via Flash fast-path ({full_model}).\n",
            encoding="utf-8",
        )
        if policy.delivery_style == "pr_ci":
            fn_pr = deliver_pr_fn or deliver_pr
            delivery = fn_pr(wt, title=commit_subject[:120])
        else:
            fn_push = deliver_push_fn or deliver_push
            delivery = fn_push(
                wt,
                squash=True,
                commit_message=commit_subject[:120],
                base_branch=policy.default_branch,
            )
        merge_sha = str(delivery.get("merge_commit_sha") or delivery.get("commit_sha") or "").strip()
        if not delivery.get("remote_verified") or not merge_sha:
            return FlashBumpResult(
                handled=False,
                kind="pin_bump",
                issue_id=issue_id,
                repo_root=str(root),
                model=full_model,
                reason="delivery_not_verified",
            )

        if track_release_fn is not None:
            try:
                track_release_fn(root, merge_sha, issue_id=issue_id)
            except Exception:
                pass
        close_fn = close_bead_fn or close_bead
        try:
            close_fn(root, issue_id, reason=f"Flash fast-path shipped {merge_sha[:12]}")
        except Exception:
            pass
        _mark_kube_item_resolved(ledger, kw_item)
        ledger.record_event(
            "flash_pin_bump_delivered",
            {
                "issue_id": issue_id,
                "repo": policy.repo_name,
                "merge_sha": merge_sha,
                "model": full_model,
                "files": target_files,
            },
        )
        return FlashBumpResult(
            handled=True,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            merge_sha=merge_sha,
            model=full_model,
            fallback_to_agy=False,
            reason="pin_bump_delivered",
            details={"files": target_files, "checks": checks},
        )
    except Exception as exc:
        return FlashBumpResult(
            handled=False,
            kind="pin_bump",
            issue_id=issue_id,
            repo_root=str(root),
            model=full_model,
            reason=f"pin_bump_error:{type(exc).__name__}:{exc}",
        )
    finally:
        if wt_added:
            _git(root, "worktree", "remove", "--force", str(wt))
            _git(root, "branch", "-D", branch)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def try_flash_version_bump_fast_path(
    repo_root: str | Path,
    issue_id: str,
    *,
    ledger: FactoryLedger,
    flash_router: FlashRouter | None = None,
    title: str = "",
    description: str = "",
    allow_blocking_ci: bool = False,
    forgejo_client_factory: Callable[[Path], tuple[ForgejoClient, str]] | None = None,
    close_bead_fn: Callable[..., dict[str, Any]] | None = None,
    track_release_fn: Callable[..., Any] | None = None,
    verify_merge_fn: Callable[[Path, str, str], bool] | None = None,
    deliver_pr_fn: Callable[..., dict[str, Any]] | None = None,
    deliver_push_fn: Callable[..., dict[str, Any]] | None = None,
) -> FlashBumpResult:
    """Dispatch eligible Renovate PRs or bounded pin bumps via FlashRouter before spawning AGY."""
    root = Path(repo_root).expanduser().resolve()
    kw_item = _resolve_kube_item_for_issue(ledger, issue_id)
    if kw_item is not None and kw_item.source_type == "renovate_pr":
        return try_flash_renovate_fast_path(
            root,
            issue_id,
            ledger=ledger,
            flash_router=flash_router,
            kube_watch_item=kw_item,
            forgejo_client_factory=forgejo_client_factory,
            close_bead_fn=close_bead_fn,
            track_release_fn=track_release_fn,
            verify_merge_fn=verify_merge_fn,
        )
    return try_flash_pin_bump_fast_path(
        root,
        issue_id,
        ledger=ledger,
        flash_router=flash_router,
        title=title,
        description=description,
        allow_blocking_ci=allow_blocking_ci,
        close_bead_fn=close_bead_fn,
        track_release_fn=track_release_fn,
        deliver_pr_fn=deliver_pr_fn,
        deliver_push_fn=deliver_push_fn,
    )
