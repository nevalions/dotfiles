"""Factory orchestration wrapper for automated leak-proof portfolio sync."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Callable

from lib.artifacts import factory_dir, freeze_candidate, preflight_candidate, write_json
from lib.beads import collect_local_beads, create_bead, get_bead_detail
from lib.forgejo_pr import deliver_pr
from lib.jev_questions import FactoryJevRouter
from lib.ledger import FactoryLedger
from lib.repo_policy import resolve_repo_policy

DEFAULT_MANIFEST_PATH = Path.home() / ".config" / "factory" / "portfolio-manifest.yaml"
DEFAULT_PORTFOLIO_DIR = Path.home() / "code" / "portfolio"
DEFAULT_WIKI_DIR = Path.home() / "vault" / "linroot-wiki-code"
DEFAULT_STATE_SUBDIR = Path.home() / ".local" / "state" / "factory" / "portfolio-sync"
DEFAULT_FORGEJO_URL = "https://git.butakov.su"
DEFAULT_FORGEJO_TOKEN_FILE = Path.home() / ".config" / "forgejo" / "token"
PORTFOLIO_SYNC_LABEL = "portfolio-sync"
AUTO_FACTORY_LABEL = "auto-factory"
TIER_A_ALLOWED_PATHS = frozenset({"src/data/telemetry.generated.json", "CV.md"})


def get_fleet_role(home: Path | None = None) -> str:
    """Return configured local fleet role (`master`, `worker`, or empty string)."""
    base = Path(home) if home is not None else Path.home()
    fleet_path = base / ".config" / "factory" / "fleet.json"
    if not fleet_path.is_file():
        return ""
    try:
        raw = json.loads(fleet_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("role") or "").strip().lower()


def verify_private_manifest(manifest_path: Path, *, allow_insecure_perms: bool = False) -> None:
    """Fail closed when private manifest is absent, a symlink, or group/world readable."""
    if not manifest_path.exists():
        raise FileNotFoundError(f"Private portfolio manifest not found: {manifest_path}")
    if manifest_path.is_symlink():
        raise PermissionError(f"Refusing symlinked portfolio manifest: {manifest_path}")
    if not manifest_path.is_file():
        raise PermissionError(f"Portfolio manifest is not a regular file: {manifest_path}")
    if not allow_insecure_perms:
        mode = stat.S_IMODE(manifest_path.stat().st_mode)
        if mode & 0o077:
            raise PermissionError(
                f"Portfolio manifest {manifest_path} has insecure permissions {oct(mode)}; expected 0600"
            )


def _write_private_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return path


def _build_collector_command(
    *,
    portfolio_dir: Path,
    manifest_path: Path,
    wiki_dir: Path | None,
    forgejo_url: str,
    forgejo_token_file: Path | None,
    ansible_dir: Path | None,
    kube_dir: Path | None,
    dotfiles_dir: Path | None,
    output_path: Path,
    allow_insecure_manifest: bool = False,
) -> list[str]:
    collect_script = portfolio_dir / "scripts" / "portfolio_sync" / "collect.py"
    telemetry_path = portfolio_dir / "src" / "data" / "telemetry.generated.json"
    cmd = [
        sys.executable,
        "-B",
        str(collect_script),
        "--manifest",
        str(manifest_path),
        "--telemetry",
        str(telemetry_path),
        "--output",
        str(output_path),
    ]
    if wiki_dir is not None and (wiki_dir / "RW").is_dir():
        cmd.extend(["--wiki-dir", str(wiki_dir)])
    if forgejo_url and forgejo_token_file is not None and forgejo_token_file.is_file():
        cmd.extend(["--forgejo-url", forgejo_url, "--forgejo-token-file", str(forgejo_token_file)])
    if ansible_dir is not None and ansible_dir.is_dir():
        cmd.extend(["--ansible-dir", str(ansible_dir)])
    if kube_dir is not None and kube_dir.is_dir():
        cmd.extend(["--kube-dir", str(kube_dir)])
    if dotfiles_dir is not None and dotfiles_dir.is_dir():
        cmd.extend(["--dotfiles-dir", str(dotfiles_dir)])
    if allow_insecure_manifest:
        cmd.append("--allow-insecure-manifest")
    return cmd


def _find_open_sync_bead(portfolio_dir: Path) -> str | None:
    result = collect_local_beads([portfolio_dir], use_cache=False)
    issues = result.get("issues") or []
    errors = result.get("errors") or {}
    if errors and not issues:
        raise RuntimeError(f"Failed to list open beads in {portfolio_dir}: {errors}")
    for issue in issues:
        status = str(getattr(issue, "status", "") or "").strip().lower()
        if status in ("closed", "cancelled", "done", "tombstone"):
            continue
        issue_id = str(getattr(issue, "id", "") or "").strip()
        if not issue_id:
            continue
        if str(getattr(issue, "title", "") or "").strip().lower().startswith("portfolio-sync:"):
            return issue_id
        detail, _err = get_bead_detail(portfolio_dir, issue_id)
        if detail is not None:
            labels = {str(lbl).strip().lower() for lbl in (getattr(detail, "labels", None) or ())}
            if PORTFOLIO_SYNC_LABEL in labels:
                return str(getattr(detail, "id", "") or issue_id)
    return None


def _build_narrative_bead_description(digest: dict[str, Any], digest_path: Path) -> str:
    as_of = str(digest.get("asOfDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    entries = list(digest.get("narrativeEntries") or [])
    deltas = dict(digest.get("deltas") or {})
    entry_lines = [
        f"- [{str(e.get('date') or '')[:10]}] {str(e.get('title') or '')[:180]} (repos: {', '.join(e.get('repos') or [])})"
        for e in entries[:10]
        if isinstance(e, dict)
    ]
    entries_block = "\n".join(entry_lines) if entry_lines else "- (see scrubbed digest)"
    return (
        f"Automated end-of-day portfolio narrative sync for {as_of} (Option 1A Tier B: review PR).\n\n"
        f"## Air-Gapped Input Contract (Wall 1 & 2)\n"
        f"- Read ONLY the pre-scrubbed digest at `{digest_path}` and files inside `nevalions/portfolio`.\n"
        f"- Do NOT read `~/.config/factory/portfolio-manifest.yaml`, `~/ansible/vault*`, `.env`, or raw private repos.\n"
        f"- Allowed modified paths ONLY (Wall 4 CI enforced on `portfolio-sync/*`): `src/data/telemetry.generated.json`, `src/data/*.ts`, `CV.md`, `SKILLS_EVIDENCE_MATRIX.md`.\n\n"
        f"## Detected Material Changes\n"
        f"- Commit delta: `{int(deltas.get('commitDelta') or 0)}`\n"
        f"- Structural deltas: `{json.dumps(deltas.get('structuralDeltas') or {}, sort_keys=True)}`\n"
        f"{entries_block}\n\n"
        f"## Builder Instructions\n"
        f"1. Verify/use branch `portfolio-sync/{as_of}` (allocated automatically by `factory-ctl spawn` via `factory_branch`).\n"
        f"2. Apply verified numeric updates via `python3 -B scripts/portfolio_sync/apply_metrics.py --digest {digest_path} --telemetry src/data/telemetry.generated.json`.\n"
        f"3. Condense/replace older minor bullets where needed so `dist/index.html` stays `<= 1,950` static visible words and PDFs stay `<= 3p` (all) / `<= 2p` (role tracks).\n"
        f"4. Regenerate root `CV.md` via `python3 validate.py --sync-cv` and verify full `python3 validate.py` exits `0`.\n\n"
        f"## Wall 5 Independent Brain OpSec & Anti-Slop Rubric\n"
        f"- Zero secrets, tokens, `@butakov.su` emails, `mailto:`, Tailscale/RFC1918 IPs, `.svc.cluster.local` FQDNs, internal hostnames, private client/repo names, or excluded clones.\n"
        f"- Every claim must trace directly to `{digest_path}`; Swiss datasheet editorial standard preserved.\n\n"
        f"## Delivery Policy (Tier B — Option 1A)\n"
        f"- `factory_branch: portfolio-sync/{as_of}`\n"
        f"- `merge_mode: review_pr`: run `factory-ctl deliver-pr . --no-merge` (on legacy lanes without branch `portfolio-sync/{as_of}`, pass `--branch portfolio-sync/{as_of}`) to push branch `portfolio-sync/{as_of}`, open Forgejo PR against `main`, and wait for PR CI (`validate`, `gitleaks`, `sync-scope`, `container`); green CI records `pr_ci_passed` and automatically holds the lane in `NEEDS_USER` with an operator approval alert WITHOUT auto-merging.\n"
    )


def _execute_tier_a_metrics_pr(
    *,
    portfolio_dir: Path,
    digest_path: Path,
    as_of_date: str,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    deliver_pr_fn: Callable[..., Any] = deliver_pr,
) -> dict[str, Any]:
    branch = f"portfolio-sync/{as_of_date}"
    worktree_dir = Path(tempfile.mkdtemp(prefix="portfolio-sync-wt-"))
    git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        fetch = run_cmd(
            ["git", "-C", str(portfolio_dir), "fetch", "origin", "main"],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30.0,
            check=False,
        )
        if fetch.returncode != 0:
            raise RuntimeError(f"git fetch origin main failed: {fetch.stderr.strip()}")

        base_sha_proc = run_cmd(
            ["git", "-C", str(portfolio_dir), "rev-parse", "origin/main"],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15.0,
            check=False,
        )
        base_sha = base_sha_proc.stdout.strip() if base_sha_proc.returncode == 0 else ""
        if not base_sha:
            raise RuntimeError(f"git rev-parse origin/main failed: {base_sha_proc.stderr.strip()}")

        add_wt = run_cmd(
            [
                "git",
                "-C",
                str(portfolio_dir),
                "worktree",
                "add",
                "-B",
                branch,
                str(worktree_dir),
                "origin/main",
            ],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30.0,
            check=False,
        )
        if add_wt.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {add_wt.stderr.strip()}")

        apply_cmd = [
            sys.executable,
            "-B",
            str(worktree_dir / "scripts" / "portfolio_sync" / "apply_metrics.py"),
            "--digest",
            str(digest_path),
            "--telemetry",
            str(worktree_dir / "src" / "data" / "telemetry.generated.json"),
        ]
        apply_proc = run_cmd(
            apply_cmd,
            cwd=worktree_dir,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if apply_proc.returncode != 0:
            raise RuntimeError(f"apply_metrics.py failed: {apply_proc.stderr.strip()}")

        val_cmd = [sys.executable, "-B", str(worktree_dir / "validate.py"), "--sync-cv"]
        val_proc = run_cmd(
            val_cmd,
            cwd=worktree_dir,
            capture_output=True,
            text=True,
            timeout=120.0,
            check=False,
        )
        if val_proc.returncode != 0:
            raise RuntimeError(f"validate.py --sync-cv failed: {val_proc.stderr.strip() or val_proc.stdout[-500:]}")

        status_proc = run_cmd(
            ["git", "-C", str(worktree_dir), "status", "--porcelain", "-uall"],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=15.0,
            check=False,
        )
        if status_proc.returncode != 0:
            raise RuntimeError(f"git status failed: {status_proc.stderr.strip()}")

        changed_paths: set[str] = set()
        touched_paths: set[str] = set()
        for line in status_proc.stdout.splitlines():
            if len(line) < 4:
                continue
            rel = line[3:].strip()
            if " -> " in rel:
                old_rel, new_rel = (part.strip() for part in rel.split(" -> ", 1))
                for candidate in (old_rel, new_rel):
                    if candidate and candidate != ".factory" and not candidate.startswith(".factory/"):
                        touched_paths.add(candidate)
                        changed_paths.add(candidate)
            elif rel and rel != ".factory" and not rel.startswith(".factory/"):
                touched_paths.add(rel)
                changed_paths.add(rel)

        if not changed_paths:
            return {"outcome": "no_diff", "pr_url": "", "branch": branch}

        disallowed = sorted(path for path in touched_paths if path not in TIER_A_ALLOWED_PATHS)
        if disallowed:
            raise RuntimeError(f"Tier-A portfolio-sync modified disallowed paths: {disallowed}")

        sorted_changed = sorted(changed_paths)
        title = f"chore(telemetry): refresh verified metrics ({as_of_date})"
        for cmd in (
            ["git", "-C", str(worktree_dir), "add", "--", *sorted_changed],
            ["git", "-C", str(worktree_dir), "commit", "-m", title],
        ):
            proc = run_cmd(cmd, capture_output=True, text=True, env=git_env, timeout=30.0, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"{' '.join(cmd)} failed: {proc.stderr.strip()}")

        policy = resolve_repo_policy(portfolio_dir)
        fdir = factory_dir(worktree_dir)
        write_json(
            fdir / "task.json",
            {
                "lane_id": f"portfolio-sync-{as_of_date}",
                "issue_id": f"portfolio-sync-{as_of_date}",
                "title": title,
                "repo_root": str(portfolio_dir.resolve()),
                "repo_name": policy.repo_name,
                "worktree_path": str(worktree_dir.resolve()),
                "branch": branch,
                "base_branch": "main",
                "base_sha": base_sha,
                "delivery_mode": "deliver",
                "repo_policy": policy.to_dict(),
            },
        )
        checks = [
            {"command": " ".join(apply_cmd), "exit_code": apply_proc.returncode},
            {"command": " ".join(val_cmd), "exit_code": val_proc.returncode},
        ]
        frozen = freeze_candidate(worktree_dir, base_sha, checks=checks, summary=title)
        cand_sha = str(frozen["candidate_sha256"])
        pf = preflight_candidate(
            worktree_dir,
            expected_sha=cand_sha,
            base_branch="main",
            write_artifact=True,
        )
        if not pf.get("sha_consistent") or not pf.get("all_checks_passed") or pf.get("dirty_non_factory"):
            raise RuntimeError(
                f"Tier-A preflight failed: sha_consistent={pf.get('sha_consistent')}, "
                f"all_checks_passed={pf.get('all_checks_passed')}, "
                f"dirty_non_factory={pf.get('dirty_non_factory')}"
            )
        (fdir / "review.md").write_text(
            f"candidate_sha256: {cand_sha}\nVERDICT: PASS\n\n"
            "Automated Tier-A quantitative telemetry refresh verified against Wall 4 allowlist "
            "and passing apply_metrics.py + validate.py --sync-cv.\n",
            encoding="utf-8",
        )
        body_file = fdir / "pr_body.md"
        body_file.write_text(
            "Automated Tier-A quantitative telemetry refresh generated from verified repo counters.\n\n"
            f"- Date: `{as_of_date}`\n"
            f"- Changed paths: {', '.join(f'`{path}`' for path in sorted_changed)}\n",
            encoding="utf-8",
        )

        pr_result = deliver_pr_fn(
            worktree_dir,
            title=title,
            body_file=body_file,
        )
        pr_url = ""
        if isinstance(pr_result, dict):
            pr_url = str(pr_result.get("pr_url") or pr_result.get("html_url") or "")
        elif hasattr(pr_result, "pr_url"):
            pr_url = str(getattr(pr_result, "pr_url") or "")
        return {"outcome": "metrics_pr_merged", "pr_url": pr_url, "branch": branch}
    finally:
        run_cmd(
            ["git", "-C", str(portfolio_dir), "worktree", "remove", "--force", str(worktree_dir)],
            capture_output=True,
            text=True,
            env=git_env,
            timeout=30.0,
            check=False,
        )
        shutil.rmtree(worktree_dir, ignore_errors=True)


def run_portfolio_sync(
    *,
    ledger: FactoryLedger | None = None,
    jev_router: FactoryJevRouter | None = None,
    manifest_path: Path | None = None,
    portfolio_dir: Path | None = None,
    wiki_dir: Path | None = None,
    state_dir: Path | None = None,
    forgejo_url: str = DEFAULT_FORGEJO_URL,
    forgejo_token_file: Path | None = DEFAULT_FORGEJO_TOKEN_FILE,
    ansible_dir: Path | None = None,
    kube_dir: Path | None = None,
    dotfiles_dir: Path | None = None,
    if_master: bool = False,
    dry_run: bool = False,
    allow_insecure_manifest: bool = False,
    home: Path | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    create_bead_fn: Callable[..., Any] = create_bead,
    find_open_bead_fn: Callable[[Path], str | None] = _find_open_sync_bead,
    tier_a_executor: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute one leak-proof end-of-day portfolio sync tick."""
    started_at = time.time()
    run_id = f"psync-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    base_home = Path(home) if home is not None else Path.home()

    if if_master:
        role = get_fleet_role(base_home)
        if role != "master":
            return {
                "run_id": run_id,
                "status": "skipped_not_master",
                "role": role or "unconfigured",
                "dry_run": dry_run,
            }

    resolved_manifest = Path(manifest_path).expanduser() if manifest_path is not None else (base_home / ".config" / "factory" / "portfolio-manifest.yaml")
    resolved_portfolio = Path(portfolio_dir).expanduser() if portfolio_dir is not None else (base_home / "code" / "portfolio")
    resolved_wiki = Path(wiki_dir).expanduser() if wiki_dir is not None else (base_home / "vault" / "linroot-wiki-code")
    resolved_state = Path(state_dir).expanduser() if state_dir is not None else (base_home / ".local" / "state" / "factory" / "portfolio-sync")
    resolved_ansible = Path(ansible_dir).expanduser() if ansible_dir is not None else (base_home / "ansible")
    resolved_kube = Path(kube_dir).expanduser() if kube_dir is not None else (base_home / "code" / "kube-lvl47")
    resolved_dotfiles = Path(dotfiles_dir).expanduser() if dotfiles_dir is not None else (base_home / "dotfiles")
    resolved_token = Path(forgejo_token_file).expanduser() if forgejo_token_file is not None else None

    active_ledger = ledger if ledger is not None else FactoryLedger()
    active_router = jev_router if jev_router is not None else FactoryJevRouter()

    digest_file = resolved_state / f"{run_id}-digest.json"
    latest_digest_file = resolved_state / "latest-digest.json"

    try:
        verify_private_manifest(resolved_manifest, allow_insecure_perms=allow_insecure_manifest)
        resolved_state.mkdir(parents=True, exist_ok=True)
        cmd = _build_collector_command(
            portfolio_dir=resolved_portfolio,
            manifest_path=resolved_manifest,
            wiki_dir=resolved_wiki,
            forgejo_url=forgejo_url,
            forgejo_token_file=resolved_token,
            ansible_dir=resolved_ansible,
            kube_dir=resolved_kube,
            dotfiles_dir=resolved_dotfiles,
            output_path=digest_file,
            allow_insecure_manifest=allow_insecure_manifest,
        )
        proc = run_cmd(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"collect.py exited {proc.returncode}: {proc.stderr.strip() or proc.stdout.strip()}")

        digest = json.loads(digest_file.read_text(encoding="utf-8"))
        collector_verdict = str(digest.get("verdict") or "skip")
        gate_res = active_router.gate15_portfolio_materiality(digest)
        action = str(gate_res.decision.get("action") or "skip")

        outcome = "skipped"
        bead_id = ""
        pr_url = ""
        saved_digest_path = str(digest_file)

        if action == "skip":
            outcome = "skipped"
        elif action == "metrics_only":
            if dry_run:
                outcome = "dry_run_metrics_only"
            else:
                exec_fn = tier_a_executor or _execute_tier_a_metrics_pr
                tier_a = exec_fn(
                    portfolio_dir=resolved_portfolio,
                    digest_path=digest_file,
                    as_of_date=str(digest.get("asOfDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d")),
                )
                outcome = str(tier_a.get("outcome") or "metrics_pr_merged")
                pr_url = str(tier_a.get("pr_url") or "")
        elif action == "narrative_update":
            if dry_run:
                outcome = "dry_run_narrative_update"
            else:
                _write_private_json(latest_digest_file, digest)
                saved_digest_path = str(latest_digest_file)
                existing_bead = find_open_bead_fn(resolved_portfolio)
                if existing_bead:
                    outcome = "narrative_bead_deduped"
                    bead_id = existing_bead
                else:
                    as_of = str(digest.get("asOfDate") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
                    created = create_bead_fn(
                        resolved_portfolio,
                        f"portfolio-sync: narrative update ({as_of})",
                        description=_build_narrative_bead_description(digest, latest_digest_file),
                        priority=2,
                        issue_type="task",
                        labels=(AUTO_FACTORY_LABEL, PORTFOLIO_SYNC_LABEL),
                        actor="factory:portfolio-sync",
                    )
                    bead_id = str(getattr(created, "id", "") or getattr(created, "issue_id", "") or "")
                    outcome = "narrative_bead_created"

        record = active_ledger.record_portfolio_sync_run(
            run_id,
            started_at=started_at,
            dry_run=dry_run,
            collector_verdict=collector_verdict,
            gate_action=action,
            gate_active=bool(gate_res.active),
            outcome=outcome,
            bead_id=bead_id,
            pr_url=pr_url,
            digest_path=saved_digest_path,
            meta={
                "as_of_date": digest.get("asOfDate"),
                "deltas": digest.get("deltas"),
                "gate": gate_res.to_dict(),
            },
        )
        return {
            "status": "ok",
            "run": record.to_dict(),
            "gate": gate_res.to_dict(),
            "deltas": digest.get("deltas") or {},
        }
    except Exception as exc:
        err_text = str(exc)[:600]
        record = active_ledger.record_portfolio_sync_run(
            run_id,
            started_at=started_at,
            dry_run=dry_run,
            outcome="error",
            error=err_text,
        )
        return {
            "status": "error",
            "error": err_text,
            "run": record.to_dict(),
        }
