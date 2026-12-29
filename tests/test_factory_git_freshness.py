"""Offline unit tests for Option A git freshness policy across Factory components."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
PROMPTS_DIR = FACTORY_DIR / "prompts"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.capabilities import (
    HostCapabilities,
    check_repo_capability,
    evaluate_local_repo_capabilities,
    format_capabilities_text,
)
from lib.controller import FactoryController, LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES
from lib.dashboard import (
    _attention_detail_lines,
    attention_key,
    collect_attention,
    render_dashboard,
)
from lib.flash_bumps import try_flash_pin_bump_fast_path
from lib import git_freshness as gf_mod
from lib.git_freshness import (
    _extract_permission_denied_paths,
    _git_in_progress_op,
    _repair_permission_denied_subtrees,
    _resolve_confined_subtree,
    auto_pull_repo,
    discover_freshness_repos,
    ephemeral_origin_worktree,
    heal_repo,
    probe_local_repo_freshness,
    probe_repo_freshness,
    summarize_repo_freshness,
)
from lib.herdr_client import HerdrClient
from lib.hq_snapshot import build_hq_snapshot, build_pending_decisions, collect_hq_snapshot
from lib.jev_questions import FactoryJevRouter, load_jevgate
from lib.ledger import FactoryLedger
from lib.llm_router import FlashRouter, LLMProviderSpec
from lib.proactive import ProactiveCandidate, ProactiveConfig, evaluate_proactive_tick, execute_proactive_plan
from lib.thinker_watch import ThinkerApiClient, ThinkerWatchConfig, ThinkerWatcher


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(
    base: Path,
    *,
    name: str = "demo",
    branch: str = "main",
    with_beads: bool = False,
) -> tuple[Path, Path]:
    origin = base / f"{name}-origin.git"
    repo = base / name
    subprocess.run(["git", "init", "--bare", "-b", branch, str(origin)], check=True, capture_output=True)
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", branch)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("version = 1\n", encoding="utf-8")
    (repo / "requirements.txt").write_text("certifi==2026.10.1\n", encoding="utf-8")
    if with_beads:
        (repo / ".beads").mkdir(parents=True, exist_ok=True)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-u", "origin", branch)
    return origin, repo


def _advance_origin(
    base: Path,
    origin: Path,
    *,
    filename: str = "upstream.txt",
    content: str = "new\n",
    message: str = "upstream commit",
    branch: str = "main",
    peer_name: str = "peer",
) -> str:
    peer = base / peer_name
    if not peer.exists():
        subprocess.run(["git", "clone", str(origin), str(peer)], check=True, capture_output=True)
        _git(peer, "config", "user.email", "peer@example.com")
        _git(peer, "config", "user.name", "Peer")
    target = peer / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(peer, "add", ".")
    _git(peer, "commit", "-m", message)
    _git(peer, "push", "origin", branch)
    return _git(peer, "rev-parse", "HEAD")


class _StubJevClient:
    def __init__(self) -> None:
        self.jg = load_jevgate()
        self.model = "jev-stub"

    def ask(self, state: str, questions: dict, **kwargs):
        return self.jg.Verdict(
            answers={k: self.jg.Unsure("stub") for k in questions},
            meta={},
        )


class _FakeHerdr(HerdrClient):
    def __init__(self) -> None:
        super().__init__(dry_run=True)
        self.calls: list[list[str]] = []

    def worktree_create(self, **kwargs):
        self.calls.append(["worktree_create", str(kwargs.get("base") or "")])
        return {"workspace": {"id": "ws-1"}, "pane": {"id": "pane-1"}}

    def agent_prompt(self, target: str, text: str, wait: bool = False):
        self.calls.append(["agent_prompt", target, text])
        return {"ok": True}

    def run_json(self, args, **kwargs):
        self.calls.append(list(args))
        return {"ok": True}


class TestGitFreshnessCore(unittest.TestCase):
    def test_probe_fresh_behind_ahead_dirty_offline_no_remote_and_non_git(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-core-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="alpha")
            init_sha = _git(repo, "rev-parse", "HEAD")

            fresh = probe_repo_freshness(repo, fetch=True)
            self.assertEqual(fresh.status, "fresh")
            self.assertEqual(fresh.behind_count, 0)
            self.assertEqual(fresh.ahead_count, 0)
            self.assertFalse(fresh.dirty)
            self.assertFalse(fresh.needs_attention)
            self.assertEqual(fresh.summary_label(), "fresh")

            upstream_sha = _advance_origin(base, origin, filename="u1.txt", content="u1\n")
            behind = probe_repo_freshness(repo, fetch=True)
            self.assertEqual(behind.status, "behind")
            self.assertEqual(behind.behind_count, 1)
            self.assertEqual(behind.ahead_count, 0)
            self.assertEqual(behind.remote_sha, upstream_sha)
            self.assertTrue(behind.is_behind)
            self.assertTrue(behind.needs_attention)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), init_sha)

            (repo / "local.txt").write_text("local\n", encoding="utf-8")
            _git(repo, "add", "local.txt")
            _git(repo, "commit", "-m", "local commit")
            (repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
            diverged = probe_repo_freshness(repo, fetch=False)
            self.assertEqual(diverged.status, "behind")
            self.assertEqual(diverged.ahead_count, 1)
            self.assertEqual(diverged.behind_count, 1)
            self.assertTrue(diverged.dirty)
            self.assertEqual(diverged.summary_label(), "behind 1, ahead 1, dirty")
            self.assertTrue((repo / "untracked.txt").exists())

            _git(repo, "remote", "set-url", "origin", str(base / "does-not-exist.git"))
            offline = probe_repo_freshness(repo, fetch=True)
            self.assertEqual(offline.status, "offline")
            self.assertTrue(offline.is_offline)
            self.assertTrue(offline.fetch_attempted)
            self.assertFalse(offline.fetch_ok)
            self.assertTrue(bool(offline.fetch_error))
            self.assertEqual(offline.behind_count, 1)
            self.assertTrue(offline.dirty)

            no_remote = base / "local-only"
            no_remote.mkdir()
            _git(no_remote, "init", "-b", "main")
            _git(no_remote, "config", "user.email", "t@example.com")
            _git(no_remote, "config", "user.name", "T")
            (no_remote / "a.txt").write_text("a\n", encoding="utf-8")
            _git(no_remote, "add", "a.txt")
            _git(no_remote, "commit", "-m", "init")
            nr_res = probe_repo_freshness(no_remote, fetch=True)
            self.assertEqual(nr_res.status, "no_remote")
            self.assertFalse(nr_res.fetch_attempted)
            self.assertEqual(nr_res.summary_label(), "no-remote")

            non_git = base / "plain-dir"
            non_git.mkdir()
            err_res = probe_repo_freshness(non_git, fetch=True)
            self.assertEqual(err_res.status, "error")
            self.assertEqual(err_res.fetch_error, "not_a_git_repo")

    def test_discover_and_summarize_repos(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-disc-") as td:
            home = Path(td) / "home"
            home.mkdir()
            _init_repo_with_origin(home, name="dotfiles")
            _init_repo_with_origin(home, name="ansible")
            code_dir = home / "code"
            code_dir.mkdir()
            origin_app, repo_app = _init_repo_with_origin(code_dir, name="svc-a")
            _advance_origin(Path(td), origin_app, filename="x.txt", content="x\n")
            _advance_origin(Path(td), origin_app, filename="y.txt", content="y\n")
            vault_dir = home / "vault"
            vault_dir.mkdir()
            _init_repo_with_origin(vault_dir, name="linroot-wiki-code")
            (code_dir / "not-a-git").mkdir()

            discovered = discover_freshness_repos(home=home)
            names = [n for n, _ in discovered]
            self.assertEqual(names, ["dotfiles", "ansible", "svc-a", "wiki"])

            entries = probe_local_repo_freshness(home=home, fetch=True)
            summary = summarize_repo_freshness(entries)
            self.assertEqual(summary["total"], 4)
            self.assertEqual(summary["behind_count"], 1)
            self.assertEqual(summary["fresh_count"], 3)
            self.assertIsNotNone(summary["dotfiles"])
            self.assertIsNotNone(summary["wiki"])
            self.assertEqual(summary["stale_repos"][0]["repo_name"], "svc-a")
            self.assertEqual(summary["stale_repos"][0]["behind_count"], 2)
            self.assertTrue((repo_app / "app.py").exists())


class TestSpawnAndFreshnessAlerts(unittest.TestCase):
    def _make_controller(self, db_path: Path) -> tuple[FactoryController, FactoryLedger]:
        ledger = FactoryLedger(db_path=db_path)
        ctl = FactoryController(
            ledger=ledger,
            herdr=_FakeHerdr(),
            jev=FactoryJevRouter(jev_client=_StubJevClient(), sink=lambda _r: None),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        return ctl, ledger

    def test_spawn_uses_origin_on_behind_and_dirty_primary_without_mutating(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-spawn-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="dotfiles")
            local_sha = _git(repo, "rev-parse", "HEAD")
            upstream_sha = _advance_origin(base, origin, filename="fresh.txt", content="from origin\n")
            (repo / "app.py").write_text("dirty edit\n", encoding="utf-8")
            (repo / "scratch.tmp").write_text("untracked\n", encoding="utf-8")

            ctl, ledger = self._make_controller(base / "state.db")
            lane = ctl.spawn(repo, "df-1", title="Fresh spawn", worktree_base_dir=base / "wts")
            wt = Path(lane.worktree_path)
            task = json.loads((wt / ".factory" / "task.json").read_text(encoding="utf-8"))

            self.assertEqual(lane.base_sha, upstream_sha)
            self.assertEqual(task["base_ref"], "origin/main")
            self.assertEqual(task["git_freshness"]["source"], "origin_fresh")
            self.assertEqual(task["git_freshness"]["primary_behind_count"], 1)
            self.assertTrue(task["git_freshness"]["primary_dirty"])
            self.assertEqual((wt / "fresh.txt").read_text(encoding="utf-8"), "from origin\n")

            self.assertEqual(_git(repo, "rev-parse", "HEAD"), local_sha)
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "dirty edit\n")
            self.assertEqual((repo / "scratch.tmp").read_text(encoding="utf-8"), "untracked\n")
            self.assertFalse((repo / "fresh.txt").exists())

            events = ledger.list_events(lane_id=lane.lane_id)
            self.assertFalse(any(e.kind == "spawn_base_fallback" for e in events))
            self.assertFalse(any(a.source == "git_freshness_fallback" for a in ledger.list_alerts(open_only=True)))

    def test_spawn_offline_fallback_records_event_and_protected_alert_and_does_not_collide(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-offline-") as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base, name="svc")
            local_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "remote", "set-url", "origin", str(base / "missing-origin.git"))

            ctl, ledger = self._make_controller(base / "state.db")
            lane = ctl.spawn(repo, "svc-1", title="Offline spawn", worktree_base_dir=base / "wts")
            wt = Path(lane.worktree_path)
            task = json.loads((wt / ".factory" / "task.json").read_text(encoding="utf-8"))

            self.assertEqual(lane.base_sha, local_sha)
            self.assertEqual(task["base_ref"], "main")
            self.assertTrue(task["git_freshness"]["fallback_used"])
            self.assertTrue(task["git_freshness"]["fetch_attempted"])
            self.assertFalse(task["git_freshness"]["fetch_ok"])

            fallback_events = [e for e in ledger.list_events(lane_id=lane.lane_id) if e.kind == "spawn_base_fallback"]
            self.assertEqual(len(fallback_events), 1)
            self.assertEqual(fallback_events[0].payload["source"], "local_default")

            alerts = ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].source, "git_freshness_fallback")
            self.assertIn("git_freshness_fallback", LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES)
            self.assertIn("git_freshness", LANE_LIFECYCLE_PROTECTED_ALERT_SOURCES)

            ledger.open_alert(
                "Normal lane blocker",
                body="real issue",
                lane_id=lane.lane_id,
                source="blocked",
            )
            all_lane_alerts = ledger.list_alerts(open_only=True, lane_id=lane.lane_id)
            sources = {a.source for a in all_lane_alerts}
            self.assertEqual(sources, {"git_freshness_fallback", "blocked"})

    def test_sync_git_freshness_auto_pulls_clean_and_alerts_only_on_breaking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-alerts-") as td:
            base = Path(td)
            df_origin, df_repo = _init_repo_with_origin(base, name="dotfiles")
            wk_origin, wk_repo = _init_repo_with_origin(base, name="linroot-wiki-code")
            app_origin, app_repo = _init_repo_with_origin(base, name="app-one")
            df_up = _advance_origin(base, df_origin, filename="d.txt", peer_name="p-df")
            wk_up = _advance_origin(base, wk_origin, filename="w.txt", peer_name="p-wk")
            app_up = _advance_origin(base, app_origin, filename="a.txt", peer_name="p-app")

            # Non-overlapping dirty files (e.g. .beads metadata) must not block safe FF auto-pull.
            (app_repo / ".beads").mkdir(parents=True, exist_ok=True)
            (app_repo / ".beads" / "config.yaml").write_text("local-beads\n", encoding="utf-8")

            ctl, ledger = self._make_controller(base / "state.db")
            # Seed stale legacy alerts to verify auto-pull resolves them automatically.
            ledger.open_alert(
                "stale repos",
                body="legacy",
                source="git_freshness",
                dedupe_key="hq:git_freshness:repos",
            )
            stow_calls: list[Path] = []
            repos_arg = [("dotfiles", df_repo), ("wiki", wk_repo), ("app-one", app_repo)]
            res1 = ctl.sync_git_freshness_alerts(
                fetch=True,
                repos=repos_arg,
                dotfiles_sync_fn=lambda p: (stow_calls.append(p) or {"ok": True, "conflicts": []}),
            )
            self.assertTrue(res1["auto_pull_enabled"])
            self.assertEqual(res1["pulled_count"], 3)
            self.assertEqual(res1["breaking_count"], 0)
            self.assertEqual(res1["behind_count"], 0)
            self.assertEqual(res1["alerts_opened"], 0)
            self.assertEqual(res1["alerts_resolved"], 1)
            self.assertEqual(ledger.list_alerts(open_only=True), [])
            self.assertEqual(_git(df_repo, "rev-parse", "HEAD"), df_up)
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_up)
            self.assertEqual(_git(app_repo, "rev-parse", "HEAD"), app_up)
            self.assertEqual((app_repo / ".beads" / "config.yaml").read_text(encoding="utf-8"), "local-beads\n")
            self.assertEqual(len(stow_calls), 1)
            auto_events = [e for e in ledger.list_events() if e.kind == "git_freshness_auto_pulled"]
            self.assertEqual(len(auto_events), 1)
            self.assertEqual(auto_events[0].payload["count"], 3)

            # Now introduce breaking conditions on all 3 buckets:
            # 1) dotfiles: clean pull succeeds, but post-pull stow reports a conflict
            _advance_origin(base, df_origin, filename="d2.txt", peer_name="p-df")
            # 2) wiki: diverged local commit vs upstream
            (wk_repo / "local-wiki.md").write_text("local\n", encoding="utf-8")
            _git(wk_repo, "add", "local-wiki.md")
            _git(wk_repo, "commit", "-m", "local wiki diverge")
            _advance_origin(base, wk_origin, filename="w2.txt", peer_name="p-wk")
            # 3) app-one: dirty tracked file overlapping incoming commit
            (app_repo / "app.py").write_text("local conflict edit\n", encoding="utf-8")
            _advance_origin(base, app_origin, filename="app.py", content="upstream edit\n", peer_name="p-app")

            res2 = ctl.sync_git_freshness_alerts(
                fetch=True,
                repos=repos_arg,
                dotfiles_sync_fn=lambda _p: {
                    "ok": False,
                    "conflicts": [{"package": "agy", "error": "existing target ~/.gemini/x"}],
                },
            )
            self.assertEqual(res2["breaking_count"], 3)
            self.assertEqual(res2["alerts_opened"], 3)
            open_alerts = ledger.list_alerts(open_only=True)
            keys = {a.dedupe_key for a in open_alerts}
            self.assertEqual(keys, {"hq:git_freshness:dotfiles", "hq:git_freshness:wiki", "hq:git_freshness:repos"})
            df_alert = next(a for a in open_alerts if a.dedupe_key == "hq:git_freshness:dotfiles")
            wk_alert = next(a for a in open_alerts if a.dedupe_key == "hq:git_freshness:wiki")
            ap_alert = next(a for a in open_alerts if a.dedupe_key == "hq:git_freshness:repos")
            self.assertIn("stow_conflict", df_alert.title)
            self.assertIn("sync-dotfiles", df_alert.body or "")
            self.assertIn("diverged", wk_alert.title)
            self.assertIn("factory-ctl wiki sync", wk_alert.body or "")
            self.assertIn("dirty_conflict", ap_alert.body or "")
            self.assertEqual(ap_alert.repo, "app-one")
            self.assertEqual(ap_alert.repo_path, str(app_repo))
            self.assertEqual((app_repo / "app.py").read_text(encoding="utf-8"), "local conflict edit\n")

            # Re-running while stow conflict is STILL unresolved must keep dotfiles alert open
            # even though HEAD is already up-to-date, and must dedupe (0 newly opened).
            res_still_conflicted = ctl.sync_git_freshness_alerts(
                fetch=False,
                repos=repos_arg,
                dotfiles_sync_fn=lambda _p: {
                    "ok": False,
                    "conflicts": [{"package": "agy", "error": "still conflicting"}],
                },
            )
            self.assertEqual(res_still_conflicted["alerts_opened"], 0)
            self.assertEqual(res_still_conflicted["alerts_resolved"], 0)
            self.assertEqual(len(ledger.list_alerts(open_only=True)), 3)

            # Once the stow conflict is fixed, re-running resolves dotfiles alert via re-checked post_pull_fn.
            recheck_calls: list[Path] = []
            res_dedupe = ctl.sync_git_freshness_alerts(
                fetch=False,
                repos=repos_arg,
                dotfiles_sync_fn=lambda p: (recheck_calls.append(p) or {"ok": True, "conflicts": []}),
            )
            self.assertEqual(len(recheck_calls), 1)
            self.assertEqual(res_dedupe["alerts_opened"], 0)
            self.assertEqual(res_dedupe["alerts_resolved"], 1)
            self.assertEqual(len(ledger.list_alerts(open_only=True)), 2)

            # Dashboard attention: open alerts take precedence over synthesized item.
            att = collect_attention(
                lanes=[],
                releases=[],
                progress={},
                alerts=open_alerts,
                git_freshness=res2,
            )
            self.assertTrue(all(a.severity == "warn" for a in att))
            self.assertFalse(any(a.kind == "git_freshness" for a in att))

            # Without open alerts, breaking/diverged/offline freshness synthesizes a warn item,
            # while plain non-diverged behind-only freshness does NOT nag in Dash.
            plain_behind_summary = {
                "behind_count": 2,
                "diverged_count": 0,
                "error_count": 0,
                "offline_count": 0,
                "breaking_count": 0,
                "stale_repos": [{"repo_name": "clean-app", "behind_count": 2, "ahead_count": 0}],
                "diverged_repos": [],
                "error_repos": [],
                "offline_repos": [],
                "breaking_repos": [],
            }
            self.assertEqual(
                collect_attention(lanes=[], releases=[], progress={}, alerts=[], git_freshness=plain_behind_summary),
                [],
            )

            att_no_alert = collect_attention(
                lanes=[],
                releases=[],
                progress={},
                alerts=[],
                git_freshness=res2,
            )
            synth = [a for a in att_no_alert if a.kind == "git_freshness"]
            self.assertEqual(len(synth), 1)
            self.assertEqual(synth[0].severity, "warn")
            detail_lines = _attention_detail_lines(synth[0], 100, git_freshness=res2)
            self.assertTrue(any("dotfiles" in "".join(s for s, _ in ln) for ln in detail_lines))

            frame = render_dashboard(
                width=120,
                height=40,
                lanes=[],
                releases=[],
                progress={},
                beads_snapshot={},
                stats_report=None,
                events=[],
                alerts=[],
                git_freshness=res2,
                expanded_attention=frozenset({attention_key(synth[0])}),
            )
            rendered_dash = "\n".join("".join(seg for seg, _ in ln) for ln in frame.lines)
            self.assertIn("auto-pull blocked", rendered_dash)
            self.assertIn("factory-ctl wiki sync", rendered_dash)
            self.assertIn("app-one", rendered_dash)

            dedupe_summary = {
                "behind_count": 1,
                "diverged_count": 1,
                "offline_count": 1,
                "stale_repos": [{"repo_name": "dual-repo", "behind_count": 3, "ahead_count": 1}],
                "diverged_repos": [{"repo_name": "dual-repo", "behind_count": 3, "ahead_count": 1}],
                "offline_repos": [{"repo_name": "dual-repo", "fetch_error": "timeout", "behind_count": 3}],
            }
            dedupe_att = collect_attention(
                lanes=[],
                releases=[],
                progress={},
                alerts=[],
                git_freshness=dedupe_summary,
            )
            dual_item = next(a for a in dedupe_att if a.kind == "git_freshness")
            self.assertEqual(dual_item.detail.count("dual-repo"), 1)
            dual_lines = _attention_detail_lines(dual_item, 100, git_freshness=dedupe_summary)
            dual_text = "\n".join("".join(s for s, _ in ln) for ln in dual_lines)
            self.assertEqual(dual_text.count("dual-repo"), 1)

            snap = build_hq_snapshot(
                beads_snapshot={},
                lanes=[],
                releases=[],
                events=[],
                alerts=open_alerts,
                stats_report=None,
                git_freshness=res2,
            )
            self.assertEqual(snap["git_freshness"]["breaking_count"], 3)

            collected = collect_hq_snapshot(
                beads_fn=lambda: {},
                ledger=ledger,
                git_freshness_fn=lambda: res2,
            )
            self.assertEqual(collected["git_freshness"]["breaking_count"], 3)

            # Fix the conflicts and verify auto-pull clears the remaining alerts.
            _git(wk_repo, "reset", "--hard", "origin/main")
            _git(app_repo, "checkout", "--", "app.py")
            res3 = ctl.sync_git_freshness_alerts(fetch=True, repos=repos_arg)
            self.assertEqual(res3["breaking_count"], 0)
            self.assertEqual(res3["alerts_resolved"], 2)
            self.assertEqual(ledger.list_alerts(open_only=True), [])

    def test_auto_pull_edge_cases_staged_in_progress_feature_branch_wiki_lock_offline_streak_and_opt_out(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-edges-") as td:
            base = Path(td)
            ctl, ledger = self._make_controller(base / "state.db")

            # 1) Feature branch checked out: fast-forwards local main ref without touching working tree.
            fb_origin, fb_repo = _init_repo_with_origin(base, name="feat-app")
            _git(fb_repo, "checkout", "-b", "feat/work")
            (fb_repo / "wip.txt").write_text("wip\n", encoding="utf-8")
            fb_up = _advance_origin(base, fb_origin, filename="upstream.txt", content="v2\n", peer_name="p-fb")
            fb_entry = probe_repo_freshness(fb_repo, fetch=True, repo_name="feat-app")
            fb_res = auto_pull_repo(fb_entry)
            self.assertEqual(fb_res.action, "pulled")
            self.assertFalse(fb_res.breaking)
            self.assertEqual(_git(fb_repo, "rev-parse", "refs/heads/main"), fb_up)
            self.assertEqual(_git(fb_repo, "branch", "--show-current"), "feat/work")
            self.assertEqual((fb_repo / "wip.txt").read_text(encoding="utf-8"), "wip\n")

            # 2) Staged changes block auto-pull as breaking.
            st_origin, st_repo = _init_repo_with_origin(base, name="staged-app")
            _advance_origin(base, st_origin, filename="u.txt", content="u\n", peer_name="p-st")
            (st_repo / "staged.txt").write_text("staged\n", encoding="utf-8")
            _git(st_repo, "add", "staged.txt")
            st_entry = probe_repo_freshness(st_repo, fetch=True, repo_name="staged-app")
            st_res = auto_pull_repo(st_entry)
            self.assertEqual(st_res.action, "blocked")
            self.assertTrue(st_res.breaking)
            self.assertEqual(st_res.reason, "staged_changes")

            # 3) In-progress git operation (MERGE_HEAD) blocks auto-pull as breaking.
            op_origin, op_repo = _init_repo_with_origin(base, name="op-app")
            _advance_origin(base, op_origin, filename="u.txt", content="u\n", peer_name="p-op")
            (op_repo / ".git" / "MERGE_HEAD").write_text("deadbeef\n", encoding="utf-8")
            op_entry = probe_repo_freshness(op_repo, fetch=True, repo_name="op-app")
            op_res = auto_pull_repo(op_entry)
            self.assertEqual(op_res.action, "blocked")
            self.assertTrue(op_res.breaking)
            self.assertEqual(op_res.reason, "git_operation_in_progress")
            self.assertIn("merge", op_res.detail)

            # 4) Wiki lock skips auto-pull without opening a breaking alert.
            wk_origin, wk_repo = _init_repo_with_origin(base, name="linroot-wiki-code")
            wk_local_sha = _git(wk_repo, "rev-parse", "HEAD")
            wk_up = _advance_origin(base, wk_origin, filename="RW/new.md", content="# new\n", peer_name="p-wklock")
            ledger.acquire_lock("wiki", holder="lane-1")
            locked_res = ctl.sync_git_freshness_alerts(fetch=True, repos=[("wiki", wk_repo)])
            self.assertEqual(locked_res["pulled_count"], 0)
            self.assertEqual(locked_res["breaking_count"], 0)
            self.assertEqual(locked_res["alerts_opened"], 0)
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_local_sha)
            ledger.release_lock("wiki", holder="lane-1")
            unlocked_res = ctl.sync_git_freshness_alerts(fetch=True, repos=[("wiki", wk_repo)])
            self.assertEqual(unlocked_res["pulled_count"], 1)
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_up)

            # 5) Transient offline fetch failures do not spam alerts until streak threshold is hit.
            off_origin, off_repo = _init_repo_with_origin(base, name="off-app")
            _git(off_repo, "remote", "set-url", "origin", str(base / "missing-remote.git"))
            r_off1 = ctl.sync_git_freshness_alerts(fetch=True, repos=[("off-app", off_repo)], offline_alert_threshold=3)
            r_off2 = ctl.sync_git_freshness_alerts(fetch=True, repos=[("off-app", off_repo)], offline_alert_threshold=3)
            self.assertEqual(r_off1["alerts_opened"], 0)
            self.assertEqual(r_off2["alerts_opened"], 0)
            r_off3 = ctl.sync_git_freshness_alerts(fetch=True, repos=[("off-app", off_repo)], offline_alert_threshold=3)
            self.assertEqual(r_off3["alerts_opened"], 1)
            self.assertEqual(r_off3["breaking_count"], 1)
            self.assertIn("offline_persistent", ledger.list_alerts(open_only=True)[0].body or "")
            _git(off_repo, "remote", "set-url", "origin", str(off_origin))
            r_rec = ctl.sync_git_freshness_alerts(fetch=True, repos=[("off-app", off_repo)], offline_alert_threshold=3)
            self.assertEqual(r_rec["alerts_resolved"], 1)
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            # 6) Explicit opt-out (auto_pull=False) preserves read-only alert-only behavior.
            opt_origin, opt_repo = _init_repo_with_origin(base, name="opt-app")
            opt_local = _git(opt_repo, "rev-parse", "HEAD")
            _advance_origin(base, opt_origin, filename="x.txt", content="x\n", peer_name="p-opt")
            opt_res = ctl.sync_git_freshness_alerts(fetch=True, auto_pull=False, repos=[("opt-app", opt_repo)])
            self.assertFalse(opt_res["auto_pull_enabled"])
            self.assertEqual(_git(opt_repo, "rev-parse", "HEAD"), opt_local)
            self.assertEqual(opt_res["alerts_opened"], 1)

    def test_auto_pull_resolves_identical_dirty_stale_rebase_head_tag_pinned_and_excludes_decisions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-unblock-") as td:
            base = Path(td)
            ctl, ledger = self._make_controller(base / "state.db")

            # 1) Upstream-identical dirty tracked + untracked files fast-forward losslessly while keeping unrelated WIP.
            id_origin, id_repo = _init_repo_with_origin(base, name="identical-dirty")
            _advance_origin(base, id_origin, filename="app.py", content="version = 2\n", peer_name="p-id")
            id_up = _advance_origin(base, id_origin, filename="added.txt", content="from upstream\n", peer_name="p-id")
            (id_repo / "app.py").write_text("version = 2\n", encoding="utf-8")
            (id_repo / "added.txt").write_text("from upstream\n", encoding="utf-8")
            (id_repo / "unrelated_wip.txt").write_text("keep me\n", encoding="utf-8")
            id_entry = probe_repo_freshness(id_repo, fetch=True, repo_name="identical-dirty")
            id_res = auto_pull_repo(id_entry)
            self.assertEqual(id_res.action, "pulled", msg=id_res)
            self.assertFalse(id_res.breaking)
            self.assertIn("upstream-identical", id_res.detail)
            self.assertEqual(_git(id_repo, "rev-parse", "HEAD"), id_up)
            self.assertEqual((id_repo / "app.py").read_text(encoding="utf-8"), "version = 2\n")
            self.assertEqual((id_repo / "added.txt").read_text(encoding="utf-8"), "from upstream\n")
            self.assertEqual((id_repo / "unrelated_wip.txt").read_text(encoding="utf-8"), "keep me\n")

            # Real conflicting edit (even 1 byte different from origin/main) MUST still fail closed untouched.
            _advance_origin(base, id_origin, filename="app.py", content="version = 3\n", peer_name="p-id")
            (id_repo / "app.py").write_text("version = 3-local\n", encoding="utf-8")
            diff_res = auto_pull_repo(probe_repo_freshness(id_repo, fetch=True, repo_name="identical-dirty"))
            self.assertTrue(diff_res.breaking)
            self.assertEqual(diff_res.reason, "dirty_conflict")
            self.assertEqual((id_repo / "app.py").read_text(encoding="utf-8"), "version = 3-local\n")

            # Upstream-identical dirty conflict whose retry merge fails with Permission denied surfaces
            # `permission_denied` (not misleading `dirty_conflict`) and rolls back the file cleanly.
            (id_repo / "app.py").write_text("version = 3\n", encoding="utf-8")
            real_run_git = gf_mod._run_git
            merge_calls = 0

            def fake_perm_denied(rp, *args, **kwargs):
                nonlocal merge_calls
                if len(args) >= 2 and args[0] == "merge" and args[1] == "--ff-only":
                    merge_calls += 1
                    if merge_calls == 2:
                        return subprocess.CompletedProcess(
                            ["git", *args],
                            returncode=128,
                            stdout="",
                            stderr="warning: unable to unlink 'vendor/foo.go': Permission denied\n",
                        )
                return real_run_git(rp, *args, **kwargs)

            with mock.patch.object(gf_mod, "_run_git", side_effect=fake_perm_denied):
                perm_res = auto_pull_repo(probe_repo_freshness(id_repo, fetch=False, repo_name="identical-dirty"))
            self.assertTrue(perm_res.breaking)
            self.assertEqual(perm_res.reason, "permission_denied")
            self.assertIn("Permission denied", perm_res.detail)
            self.assertEqual((id_repo / "app.py").read_text(encoding="utf-8"), "version = 3\n")

            # 2) Stale .git/REBASE_HEAD without rebase-merge/rebase-apply does NOT block auto-pull,
            #    while real rebase-merge directory DOES block.
            rb_origin, rb_repo = _init_repo_with_origin(base, name="stale-rebase")
            rb_up1 = _advance_origin(base, rb_origin, filename="r1.txt", content="r1\n", peer_name="p-rb")
            (rb_repo / ".git" / "REBASE_HEAD").write_text("deadbeef\n", encoding="utf-8")
            rb_res = auto_pull_repo(probe_repo_freshness(rb_repo, fetch=True, repo_name="stale-rebase"))
            self.assertEqual(rb_res.action, "pulled", msg=rb_res)
            self.assertFalse(rb_res.breaking)
            self.assertEqual(_git(rb_repo, "rev-parse", "HEAD"), rb_up1)

            _advance_origin(base, rb_origin, filename="r2.txt", content="r2\n", peer_name="p-rb")
            (rb_repo / ".git" / "rebase-merge").mkdir()
            rb_active = auto_pull_repo(probe_repo_freshness(rb_repo, fetch=True, repo_name="stale-rebase"))
            self.assertTrue(rb_active.breaking)
            self.assertEqual(rb_active.reason, "git_operation_in_progress")
            self.assertIn("rebase", rb_active.detail)

            # 3) Tag-pinned clone (remote.origin.fetch only fetches tags) is classified as pinned (non-breaking),
            #    and detached HEAD without local default branch skips cleanly without raising a breaking alert.
            tag_origin, tag_seed = _init_repo_with_origin(base, name="tag-seed")
            _git(tag_seed, "tag", "v1.0.0")
            _git(tag_seed, "push", "origin", "v1.0.0")
            tag_clone = base / "tag-pinned"
            subprocess.run(
                ["git", "clone", "--branch", "v1.0.0", "--single-branch", str(tag_origin), str(tag_clone)],
                check=True,
                capture_output=True,
            )
            _advance_origin(base, tag_origin, filename="later.txt", content="later\n", peer_name="p-tag")
            tag_entry = probe_repo_freshness(tag_clone, fetch=True, repo_name="tag-pinned")
            self.assertEqual(tag_entry.status, "pinned")
            self.assertFalse(tag_entry.fetch_attempted)
            self.assertFalse(tag_entry.needs_attention)
            self.assertEqual(tag_entry.summary_label(), "pinned")
            tag_pull = auto_pull_repo(tag_entry)
            self.assertEqual(tag_pull.action, "skipped")
            self.assertFalse(tag_pull.breaking)
            self.assertEqual(tag_pull.reason, "tag_pinned")

            det_origin, det_repo = _init_repo_with_origin(base, name="detached-no-main")
            det_sha = _git(det_repo, "rev-parse", "HEAD")
            _git(det_repo, "checkout", "--detach", det_sha)
            _git(det_repo, "branch", "-D", "main")
            _advance_origin(base, det_origin, filename="d.txt", content="d\n", peer_name="p-det")
            det_pull = auto_pull_repo(probe_repo_freshness(det_repo, fetch=True, repo_name="detached-no-main"))
            self.assertEqual(det_pull.action, "skipped")
            self.assertFalse(det_pull.breaking)
            self.assertEqual(det_pull.reason, "detached_head")

            # 4) git_freshness / git_freshness_fallback alerts stay Dash warns and NEVER pollute PENDING HUMAN DECISIONS.
            ledger.open_alert(
                "1 local repo(s) auto-pull blocked",
                body="identical-dirty (dirty_conflict)",
                source="git_freshness",
                dedupe_key="hq:git_freshness:repos",
            )
            ledger.open_alert(
                "Spawn fallback",
                body="offline",
                source="git_freshness_fallback",
                dedupe_key="git_freshness:fallback:demo:lane-1",
            )
            open_alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(open_alerts), 2)
            self.assertEqual(build_pending_decisions(alerts=open_alerts, lanes=[]), [])
            att = collect_attention(lanes=[], releases=[], progress={}, alerts=open_alerts)
            self.assertEqual(len(att), 2)
            self.assertTrue(all(item.severity == "warn" for item in att))

            # 5) `factory-ctl fleet sync-repos --repo <path> --json` runs auto-pull on demand.
            cli_origin, cli_repo = _init_repo_with_origin(base, name="cli-sync")
            cli_up = _advance_origin(base, cli_origin, filename="c.txt", content="c\n", peer_name="p-cli")
            cli = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(base / "cli.db"),
                    "fleet",
                    "sync-repos",
                    "--repo",
                    str(cli_repo),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            cli_data = json.loads(cli.stdout)
            self.assertEqual(cli_data["pulled_count"], 1)
            self.assertEqual(cli_data["breaking_count"], 0)
            self.assertEqual(_git(cli_repo, "rev-parse", "HEAD"), cli_up)

    def test_auto_approve_done_allows_protected_freshness_alert(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-approve-") as td:
            base = Path(td)
            ctl, ledger = self._make_controller(base / "state.db")
            lane = ledger.create_lane(
                lane_id="dotfiles-99",
                issue_id="dotfiles-99",
                repo_root=str(base),
                repo_name="dotfiles",
                worktree_path=str(base),
                branch="factory/dotfiles-99",
                base_branch="main",
                base_sha="abc123",
                delivery_mode="deliver",
                delivery_style="local_squash_no_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
            )
            ledger.open_alert(
                "Spawn fallback",
                body="offline",
                lane_id=lane.lane_id,
                source="git_freshness_fallback",
                issue_id=lane.issue_id,
                repo="dotfiles",
                dedupe_key=f"git_freshness:fallback:dotfiles:{lane.lane_id}",
            )
            with mock.patch.object(ctl, "_auto_approve_done_enabled", return_value=True):
                allowed = ctl._is_clean_auto_approvable_done(
                    lane,
                    delivery={"status": "delivered", "remote_verified": True},
                    closeout={"status": "done"},
                    honcho_failed=False,
                    wiki_enqueue_info={},
                    release_gate={"state": "not_required"},
                )
            self.assertTrue(allowed)


class TestThinkerFlashProactiveCapabilities(unittest.TestCase):
    def test_ephemeral_origin_worktree_reads_fresh_and_cleans_up_and_non_git(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-eph-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="notes")
            _advance_origin(base, origin, filename="RW/topics/new.md", content="# fresh\n")
            (repo / "dirty.txt").write_text("keep\n", encoding="utf-8")

            with ephemeral_origin_worktree(repo, prefix="gf-test-") as (eff_path, res):
                self.assertIsNotNone(res)
                assert res is not None
                self.assertEqual(res.source, "origin_fresh")
                self.assertNotEqual(eff_path, repo.resolve())
                self.assertTrue((eff_path / "RW" / "topics" / "new.md").exists())
                self.assertFalse((eff_path / "dirty.txt").exists())
                temp_wt = eff_path
            self.assertFalse(temp_wt.exists())
            self.assertTrue((repo / "dirty.txt").exists())

            plain = base / "plain"
            plain.mkdir()
            with ephemeral_origin_worktree(plain) as (eff_plain, res_plain):
                self.assertEqual(eff_plain, plain)
                self.assertIsNone(res_plain)

    def test_ephemeral_origin_worktree_fallback_and_exception_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-eph-fb-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="notes")
            _advance_origin(base, origin, filename="u.md", content="# u\n")

            real_run_git = gf_mod._run_git

            def fail_wt_add(repo_path, *args, **kwargs):
                if len(args) >= 2 and args[0] == "worktree" and args[1] == "add":
                    return subprocess.CompletedProcess(
                        ["git", *args],
                        returncode=128,
                        stdout="",
                        stderr="fatal: worktree add denied\n",
                    )
                return real_run_git(repo_path, *args, **kwargs)

            with mock.patch.object(gf_mod, "_run_git", side_effect=fail_wt_add):
                with ephemeral_origin_worktree(repo, prefix="gf-wt-fail-") as (eff_path, res):
                    self.assertEqual(eff_path, repo.resolve())
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res.source, "primary_fallback")
                    self.assertTrue(res.fallback_used)
                    self.assertIn("ephemeral read worktree", res.warning)

            captured_wt: list[Path] = []
            with self.assertRaises(RuntimeError):
                with ephemeral_origin_worktree(repo, prefix="gf-wt-exc-") as (eff_path, res):
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res.source, "origin_fresh")
                    captured_wt.append(eff_path)
                    raise RuntimeError("boom")
            self.assertEqual(len(captured_wt), 1)
            self.assertFalse(captured_wt[0].exists())

            ledger = FactoryLedger(db_path=base / "state.db")
            seen_prompts: list[str] = []

            def fake_run_agy(prompt, *, model, settings_json, timeout_s, cwd=None):
                seen_prompts.append(prompt)
                payload = {
                    "verdict_type": "ready_for_action",
                    "summary": "ok",
                    "analysis_markdown": "ok",
                    "options": [],
                    "existing_matches": [],
                    "recommended_bead": None,
                    "decision_statement": None,
                }
                return (0, json.dumps(payload), "")

            def transport(method, url, headers, body, timeout):
                if url.endswith("/api/factory/claim"):
                    return {
                        "organize_batch": [],
                        "analyze_batch": [
                            {
                                "thought": {
                                    "id": "th-fb",
                                    "title": "Check worktree fallback",
                                    "summary": "fallback",
                                    "entry_kind": "task",
                                    "resolved_repo": "notes",
                                    "work_mode": "idea_and_solution",
                                },
                                "candidates": [],
                            }
                        ],
                        "bead_actions": [],
                    }
                return {"ok": True}

            watcher = ThinkerWatcher(
                ledger,
                api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
                agy_runner=fake_run_agy,
                discover_repos_fn=lambda: [repo],
                wiki_dir=base / "no-wiki",
            )
            cfg = ThinkerWatchConfig(enabled=True, paused=False, use_jev=False, catalog_sync_interval_s=0)
            with mock.patch.object(gf_mod, "_run_git", side_effect=fail_wt_add):
                watcher.tick(cfg_override=cfg, force=True)
            fb_events = [e for e in ledger.list_events() if e.kind == "thinker_freshness_fallback"]
            self.assertTrue(any(e.payload.get("source") == "primary_fallback" for e in fb_events))
            self.assertTrue(any("freshness_notes" in p and "ephemeral read worktree" in p for p in seen_prompts))
            item = ledger.get_thinker_watch_item("thought:th-fb")
            self.assertIsNotNone(item)
            assert item is not None
            item_meta = json.loads(item.meta_json)
            self.assertEqual(item_meta["freshness"]["repo"]["source"], "primary_fallback")
            self.assertTrue(item_meta["freshness"]["repo"]["fallback_used"])

    def test_thinker_watch_uses_ephemeral_worktree_and_logs_offline_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-thinker-") as td:
            base = Path(td)
            wiki_origin, wiki_repo = _init_repo_with_origin(base, name="wiki")
            (wiki_repo / "RW" / "topics").mkdir(parents=True)
            (wiki_repo / "RW" / "topics" / "base.md").write_text("# base\n", encoding="utf-8")
            _git(wiki_repo, "add", ".")
            _git(wiki_repo, "commit", "-m", "add wiki")
            _git(wiki_repo, "push", "origin", "main")
            _advance_origin(
                base,
                wiki_origin,
                filename="RW/topics/remote.md",
                content="# remote topic\n",
                peer_name="p-wiki",
            )

            app_origin, app_repo = _init_repo_with_origin(base, name="thinker-app")
            _advance_origin(
                base,
                app_origin,
                filename="remote_code.py",
                content="VALUE = 42\n",
                peer_name="p-app",
            )

            ledger = FactoryLedger(db_path=base / "state.db")
            seen_cwds: list[Path] = []
            seen_prompts: list[str] = []
            saw_remote_wiki_file = False
            saw_remote_repo_file = False

            def fake_run_agy(prompt, *, model, settings_json, timeout_s, cwd=None):
                nonlocal saw_remote_wiki_file, saw_remote_repo_file
                seen_prompts.append(prompt)
                if cwd is not None:
                    seen_cwds.append(Path(cwd))
                    saw_remote_repo_file = (Path(cwd) / "remote_code.py").exists()
                wiki_root_idx = prompt.find('"wiki_rw": "')
                if wiki_root_idx != -1:
                    rest = prompt[wiki_root_idx + 12:]
                    wpath = Path(rest.split('"', 1)[0])
                    saw_remote_wiki_file = (wpath / "topics" / "remote.md").exists()
                payload = {
                    "verdict_type": "ready_for_action",
                    "summary": "ok",
                    "analysis_markdown": "ok",
                    "options": [],
                    "existing_matches": [],
                    "recommended_bead": None,
                    "decision_statement": None,
                }
                stream = json.dumps(payload)
                return (0, stream, "")

            def transport(method, url, headers, body, timeout):
                if url.endswith("/api/factory/claim"):
                    return {
                        "organize_batch": [],
                        "analyze_batch": [
                            {
                                "thought": {
                                    "id": "th-1",
                                    "title": "Check remote",
                                    "summary": "remote topic",
                                    "entry_kind": "task",
                                    "resolved_repo": "thinker-app",
                                    "work_mode": "idea_and_solution",
                                },
                                "candidates": [],
                            }
                        ],
                        "bead_actions": [],
                    }
                return {"ok": True}

            client = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
            cfg = ThinkerWatchConfig(enabled=True, paused=False, use_jev=False, catalog_sync_interval_s=0)
            watcher = ThinkerWatcher(
                ledger,
                api_client=client,
                agy_runner=fake_run_agy,
                discover_repos_fn=lambda: [app_repo],
                wiki_dir=wiki_repo,
            )
            watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(saw_remote_wiki_file)
            self.assertTrue(saw_remote_repo_file)
            self.assertTrue(seen_cwds and seen_cwds[0] != app_repo.resolve())
            self.assertFalse(seen_cwds[0].exists())

            _git(app_repo, "remote", "set-url", "origin", str(base / "offline-app.git"))
            watcher.tick(cfg_override=cfg, force=True)
            fb_events = [e for e in ledger.list_events() if e.kind == "thinker_freshness_fallback"]
            self.assertTrue(any(e.payload.get("scope") == "repo" for e in fb_events))
            self.assertTrue(any("freshness_notes" in p for p in seen_prompts[1:]))

    def test_flash_pin_bump_fails_closed_when_origin_fetch_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-flash-") as td:
            base = Path(td)
            _origin, repo = _init_repo_with_origin(base, name="bump-repo")
            (repo / ".factory").mkdir(parents=True, exist_ok=True)
            (repo / ".factory" / "validation.json").write_text(
                json.dumps({"validation_commands": ["true"]}),
                encoding="utf-8",
            )
            _git(repo, "add", ".factory/validation.json")
            _git(repo, "commit", "-m", "add validation")
            _git(repo, "push", "origin", "main")
            _git(repo, "remote", "set-url", "origin", str(base / "dead-origin.git"))
            ledger = FactoryLedger(db_path=base / "state.db")

            def fake_post(_u, _h, payload, _t):
                return {
                    "model": "deepseek-v4.1-flash",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "can_apply": True,
                                        "reason": "bump",
                                        "commit_subject": "chore: bump certifi",
                                        "edits": [
                                            {
                                                "path": "requirements.txt",
                                                "old_text": "certifi==2026.10.1",
                                                "new_text": "certifi==2026.11.1",
                                            }
                                        ],
                                    }
                                )
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                }

            spec = LLMProviderSpec(
                provider="opencode-go",
                model="deepseek-v4.1-flash",
                base_url="https://opencode.ai/zen/go/v1",
                api_key_env="OPENCODE_GO_API_KEY",
                runtime="opencode_go",
                usage_source="opencode_api",
                extra_headers=(("User-Agent", "opencode/1.0"),),
                requires_opencode_session=True,
                api_key_override="test-key",
            )
            router = FlashRouter(providers=(spec,), ledger=ledger, transport=fake_post)
            res = try_flash_pin_bump_fast_path(
                repo,
                "bump-1",
                ledger=ledger,
                flash_router=router,
                title="Bump certifi 2026.10.1 -> 2026.11.1",
                description="Update `requirements.txt` certifi pin to 2026.11.1",
            )
            self.assertFalse(res.handled)
            self.assertTrue(res.reason.startswith("origin_fetch_failed:"), msg=res.reason)

    def test_capabilities_proactive_and_cli_are_non_blocking(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-cap-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="dotfiles", with_beads=True)
            _advance_origin(base, origin, filename="u.txt", content="u\n")
            _git(repo, "fetch", "--quiet", "origin", "main")
            (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")

            host_caps = HostCapabilities(
                host_name="bay-claw",
                capable=True,
                reasons=(),
                hc_reachable=True,
                tools={"agy": True, "git": True, "bd": True, "python3": True, "stow": True},
                free_ram_gb=16.0,
                free_disk_gb=100.0,
                cpu_count=8,
                forgejo_token_present=True,
                kube_contexts=(),
                kube_watch_ready={},
            )
            rc = check_repo_capability(
                repo,
                host_caps,
                git_auth_fn=lambda _p, _u, _f: (True, ""),
                probe_freshness=True,
                fetch_freshness=False,
            )
            self.assertTrue(rc.capable)
            self.assertIsNotNone(rc.freshness)
            assert rc.freshness is not None
            self.assertEqual(rc.freshness["behind_count"], 1)
            self.assertTrue(rc.freshness["dirty"])

            entries = probe_local_repo_freshness(repos=[("dotfiles", repo)], fetch=False)
            rendered = format_capabilities_text(host_caps, [rc], freshness=entries)
            self.assertIn("FRESHNESS", rendered)
            self.assertIn("behind 1, dirty", rendered)
            self.assertIn("sync-dotfiles", rendered)

            cfg = ProactiveConfig(
                enabled=True,
                paused=False,
                mode="auto_spawn",
                allow_repos=("dotfiles",),
                master_allow_repos=("dotfiles",),
                master_spawn_policy="always",
                preflight_admission=False,
            )
            cand = ProactiveCandidate(
                issue_id="df-10",
                title="Fix thing",
                status="open",
                priority=2,
                issue_type="task",
                repo="dotfiles",
                repo_path=str(repo),
                labels=("auto-factory",),
            )
            plan = evaluate_proactive_tick(
                cfg,
                candidates=[cand],
                lanes=[],
                releases=[],
                host_capabilities=host_caps,
                repo_capability_fn=lambda _c: rc,
                fleet_role="master",
            )
            self.assertEqual(len(plan.spawn_actions), 1)
            self.assertEqual(len(plan.freshness_warnings), 1)
            self.assertEqual(plan.freshness_warnings[0]["behind_count"], 1)

            ledger = FactoryLedger(db_path=base / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=_FakeHerdr(),
                jev=FactoryJevRouter(jev_client=_StubJevClient(), sink=lambda _r: None),
                prompts_dir=PROMPTS_DIR,
                dry_run=True,
            )
            spawn_res = ctl.spawn(
                repo,
                "df-10",
                title="Fix thing",
                worktree_base_dir=base / "wts",
            ).to_dict()
            self.assertIn("git_freshness", spawn_res["pipeline_meta"])
            self.assertEqual(spawn_res["pipeline_meta"]["git_freshness"]["primary_behind_count"], 1)
            execute_proactive_plan(
                plan,
                cfg=cfg,
                ledger=ledger,
                spawn_local_fn=lambda _rp, _iid: spawn_res,
                bead_status_fn=lambda _c: "open",
                preflight_admission=False,
            )
            ev = next(e for e in ledger.list_events() if e.kind == "proactive_spawn")
            self.assertEqual(ev.payload["git_freshness"]["primary_behind_count"], 1)

            seen_freshness_calls: list[Path] = []

            def fake_lookup(p: Path, _b: str):
                seen_freshness_calls.append(p.resolve())
                return probe_repo_freshness(p, fetch=False, repo_name=p.name)

            reused_caps = evaluate_local_repo_capabilities(
                host_caps,
                repos=[repo],
                git_auth_fn=lambda _p, _u, _f: (True, ""),
                fetch_freshness=True,
                freshness_fn=fake_lookup,
            )
            self.assertEqual(seen_freshness_calls, [repo.resolve()])
            self.assertEqual(reused_caps[0].freshness["behind_count"], 1)

            cli = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "fleet", "capabilities", "--repo", str(repo), "--fetch", "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(cli.stdout)
            self.assertIn("freshness", data)
            self.assertIn("freshness_summary", data)
            self.assertEqual(data["freshness_summary"]["behind_count"], 1)
            self.assertEqual(data["repos"][0]["freshness"], data["freshness"][0])
            self.assertTrue(data["repos"][0]["freshness"]["dirty"])
            self.assertFalse(
                any(
                    tok in str(r).lower()
                    for r in data["repos"][0]["reasons"]
                    for tok in ("fresh", "behind", "dirty", "offline")
                ),
                msg=data["repos"][0]["reasons"],
            )

            single_fetch_script = "\n".join(
                [
                    "import contextlib, importlib.machinery, importlib.util, io, json, sys",
                    f"sys.path.insert(0, {str(FACTORY_DIR)!r})",
                    "import lib.git_freshness as gf",
                    "orig = gf.probe_repo_freshness",
                    "calls = []",
                    "def wrapped(repo_path, **kw):",
                    "    calls.append(str(repo_path))",
                    "    return orig(repo_path, **kw)",
                    "gf.probe_repo_freshness = wrapped",
                    f"loader = importlib.machinery.SourceFileLoader('fc', {str(FACTORY_CTL)!r})",
                    "spec = importlib.util.spec_from_loader('fc', loader)",
                    "mod = importlib.util.module_from_spec(spec)",
                    "loader.exec_module(mod)",
                    "buf = io.StringIO()",
                    "with contextlib.redirect_stdout(buf):",
                    f"    rc = mod.main(['fleet', 'capabilities', '--repo', {str(repo)!r}, '--fetch', '--json'])",
                    "assert rc == 0, rc",
                    "payload = json.loads(buf.getvalue())",
                    "assert payload['repos'][0]['freshness'] == payload['freshness'][0]",
                    "print(json.dumps({'calls': calls}))",
                ]
            )
            sf = subprocess.run([sys.executable, "-c", single_fetch_script], capture_output=True, text=True, check=True)
            sf_data = json.loads(sf.stdout)
            self.assertEqual(len(sf_data["calls"]), 1, msg=sf_data)


class TestPinnedTagOrphanedRebaseAndHealRepos(unittest.TestCase):
    def _make_controller(self, db_path: Path) -> tuple[FactoryController, FactoryLedger]:
        ledger = FactoryLedger(db_path=db_path)
        ctl = FactoryController(
            ledger=ledger,
            herdr=_FakeHerdr(),
            jev=FactoryJevRouter(jev_client=_StubJevClient(), sink=lambda _r: None),
            prompts_dir=PROMPTS_DIR,
            dry_run=True,
        )
        return ctl, ledger

    def test_detached_single_tag_clone_is_pinned_and_negative_control(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-tag-") as td:
            base = Path(td)
            origin, seed = _init_repo_with_origin(base, name="shepherdr")
            _git(seed, "tag", "v1.2.3")
            _git(seed, "push", "origin", "v1.2.3")
            _advance_origin(base, origin, filename="after-tag.txt", content="newer\n")

            pinned = base / "shepherdr-pinned"
            subprocess.run(
                ["git", "clone", "--branch", "v1.2.3", "--single-branch", str(origin), str(pinned)],
                check=True,
                capture_output=True,
            )
            _git(pinned, "config", "remote.origin.fetch", "+refs/tags/v1.2.3:refs/tags/v1.2.3")
            for ref in _git(pinned, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").splitlines():
                if ref:
                    _git(pinned, "update-ref", "-d", ref)

            res = probe_repo_freshness(pinned, fetch=True, repo_name="shepherdr")
            self.assertEqual(res.status, "pinned")
            self.assertEqual(res.summary_label(), "pinned")
            self.assertFalse(res.fetch_attempted)
            self.assertFalse(res.needs_attention)
            self.assertFalse(res.is_behind)
            self.assertFalse(res.is_offline)

            summary = summarize_repo_freshness([res])
            self.assertEqual(summary["pinned_count"], 1)
            self.assertEqual(summary["behind_count"], 0)
            self.assertEqual(summary["error_count"], 0)
            self.assertEqual(summary["offline_count"], 0)

            pull_res = auto_pull_repo(res)
            self.assertEqual(pull_res.action, "skipped")
            self.assertFalse(pull_res.breaking)
            self.assertEqual(pull_res.reason, "tag_pinned")

            heal_res = heal_repo(res)
            self.assertEqual(heal_res.action, "skipped")
            self.assertEqual(heal_res.reason, "tag_pinned")

            ctl, ledger = self._make_controller(base / "state.db")
            alert_res = ctl.sync_git_freshness_alerts(fetch=True, repos=[("shepherdr", pinned)])
            self.assertEqual(alert_res["pinned_count"], 1)
            self.assertEqual(alert_res["breaking_count"], 0)
            self.assertEqual(alert_res["alerts_opened"], 0)
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            att = collect_attention(lanes=[], releases=[], progress={}, alerts=[], git_freshness=alert_res)
            self.assertEqual(att, [])
            snap = build_hq_snapshot(
                beads_snapshot={},
                lanes=[],
                releases=[],
                events=[],
                alerts=[],
                stats_report=None,
                git_freshness=alert_res,
            )
            self.assertEqual(snap["git_freshness"]["pinned_count"], 1)
            self.assertEqual(snap["git_freshness"]["breaking_count"], 0)

            normal = base / "shepherdr-normal"
            subprocess.run(["git", "clone", str(origin), str(normal)], check=True, capture_output=True)
            _git(normal, "checkout", "--detach", "v1.2.3")
            normal_res = probe_repo_freshness(normal, fetch=True, repo_name="shepherdr-normal")
            self.assertNotEqual(normal_res.status, "pinned")

            detached_with_heads = base / "shepherdr-heads"
            subprocess.run(["git", "clone", str(origin), str(detached_with_heads)], check=True, capture_output=True)
            _git(detached_with_heads, "checkout", "--detach", "v1.2.3")
            _git(detached_with_heads, "config", "--add", "remote.origin.fetch", "+refs/tags/v1.2.3:refs/tags/v1.2.3")
            dh_res = probe_repo_freshness(detached_with_heads, fetch=False, repo_name="shepherdr-heads")
            self.assertNotEqual(dh_res.status, "pinned")

    def test_orphaned_rebase_head_vs_active_rebase_and_heal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-rebase-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="yt-downloader")
            upstream_sha = _advance_origin(base, origin, filename="new.txt", content="u\n")
            rebase_head = repo / ".git" / "REBASE_HEAD"
            rebase_head.write_text(_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")

            self.assertEqual(_git_in_progress_op(repo), "")

            ctl, ledger = self._make_controller(base / "state.db")
            dry = ctl.heal_repos(repos=[("yt-downloader", repo)], dry_run=True)
            self.assertTrue(rebase_head.exists())
            self.assertEqual(dry["results"][0]["action"], "would_heal")
            self.assertIn("remove_orphaned_rebase_head", dry["results"][0]["actions_taken"])
            self.assertEqual(ledger.list_events(), [])

            healed = ctl.heal_repos(repos=[("yt-downloader", repo)], dry_run=False)
            self.assertTrue(healed["summary"]["ok"])
            self.assertEqual(healed["results"][0]["action"], "healed")
            self.assertTrue(healed["results"][0]["removed_rebase_head"])
            self.assertFalse(rebase_head.exists())
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), upstream_sha)

            for marker in ("rebase-merge", "rebase-apply"):
                mpath = repo / ".git" / marker
                mpath.mkdir(exist_ok=True)
                rebase_head.write_text(upstream_sha + "\n", encoding="utf-8")
                self.assertEqual(_git_in_progress_op(repo), "rebase")
                active_res = ctl.heal_repos(repos=[("yt-downloader", repo)], dry_run=False)
                self.assertEqual(active_res["results"][0]["action"], "skipped")
                self.assertEqual(active_res["results"][0]["reason"], "git_operation_in_progress")
                self.assertTrue(rebase_head.exists())
                mpath.rmdir()
                rebase_head.unlink()

            rebase_head.write_text(upstream_sha + "\n", encoding="utf-8")
            _git(repo, "checkout", "--detach", "HEAD")
            self.assertEqual(_git_in_progress_op(repo), "rebase")
            det_res = ctl.heal_repos(repos=[("yt-downloader", repo)], dry_run=False)
            self.assertEqual(det_res["results"][0]["action"], "skipped")
            self.assertTrue(rebase_head.exists())
            _git(repo, "checkout", "main")
            rebase_head.unlink()

            sym_target = base / "fake-head"
            sym_target.write_text(upstream_sha + "\n", encoding="utf-8")
            rebase_head.symlink_to(sym_target)
            self.assertEqual(_git_in_progress_op(repo), "rebase")
            sym_res = ctl.heal_repos(repos=[("yt-downloader", repo)], dry_run=False)
            self.assertEqual(sym_res["results"][0]["action"], "skipped")
            self.assertTrue(os.path.lexists(rebase_head))
            rebase_head.unlink()

            _advance_origin(base, origin, filename="app.py", content="version = 2\n", peer_name="p-rb-c1")
            _git(repo, "checkout", "-b", "side-conflict")
            (repo / "app.py").write_text("version = 999\n", encoding="utf-8")
            _git(repo, "add", "app.py")
            _git(repo, "commit", "-m", "side edit")
            _git(repo, "fetch", "origin", "main")
            subprocess.run(["git", "merge", "origin/main"], cwd=str(repo), capture_output=True)
            if (repo / ".git" / "MERGE_HEAD").exists():
                (repo / ".git" / "MERGE_HEAD").unlink()
            rebase_head.write_text(_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
            self.assertEqual(_git_in_progress_op(repo), "rebase")
            unmerged_res = heal_repo(probe_repo_freshness(repo, fetch=False, repo_name="yt-downloader"))
            self.assertEqual(unmerged_res.action, "skipped")
            self.assertTrue(rebase_head.exists())
            rebase_head.unlink()
            _git(repo, "reset", "--hard", "HEAD")

            rebase_head.write_text(_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
            self.assertEqual(_git_in_progress_op(repo), "")
            up_to_date_entry = probe_repo_freshness(repo, default_branch="side-conflict", fetch=False, repo_name="yt-downloader")
            up_heal = heal_repo(up_to_date_entry)
            self.assertEqual(up_heal.action, "healed")
            self.assertEqual(up_heal.reason, "orphaned_rebase_head")
            self.assertFalse(rebase_head.exists())

            _git(repo, "checkout", "main")
            ap_origin_up = _advance_origin(base, origin, filename="ap.txt", content="ap\n", peer_name="p-rb-ap")
            rebase_head.write_text(_git(repo, "rev-parse", "HEAD") + "\n", encoding="utf-8")
            ap_entry = probe_repo_freshness(repo, fetch=True, repo_name="yt-downloader")
            ap_res = auto_pull_repo(ap_entry)
            self.assertEqual(ap_res.action, "pulled")
            self.assertFalse(ap_res.breaking)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), ap_origin_up)
            self.assertFalse(rebase_head.exists())

    def test_permission_denied_vendor_chmod_dry_run_non_owner_and_confinement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-perm-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="stream-ui")
            vendor_sub = repo / "vendor" / "pkg"
            vendor_sub.mkdir(parents=True)
            vendor_file = vendor_sub / "lib.go"
            vendor_file.write_text("package pkg\n", encoding="utf-8")
            _git(repo, "add", "vendor")
            _git(repo, "commit", "-m", "add vendor")
            _git(repo, "push", "origin", "main")
            upstream_sha = _advance_origin(
                base,
                origin,
                filename="vendor/pkg/lib.go",
                content="package pkg // v2\n",
                peer_name="p-perm",
            )
            os.chmod(vendor_sub, 0o555)
            os.chmod(repo / "vendor", 0o555)
            try:
                ctl, ledger = self._make_controller(base / "state.db")
                outside = base / "outside"
                outside.mkdir()
                outside_link = base / "escape-link"
                outside_link.symlink_to(outside)
                self.assertIsNone(_resolve_confined_subtree(repo, "../outside/x.go"))
                self.assertIsNone(_resolve_confined_subtree(repo, ".git/index"))
                self.assertIsNone(_resolve_confined_subtree(repo, str(outside / "x.go")))

                os.chmod(repo / "vendor", 0o755)
                (repo / "vendor" / "sym").symlink_to(outside)
                self.assertIsNone(_resolve_confined_subtree(repo, "vendor/sym/x.go"))
                (repo / "vendor" / "sym").unlink()
                os.chmod(repo / "vendor", 0o555)

                dry = ctl.heal_repos(repos=[("stream-ui", repo)], dry_run=True)
                self.assertEqual(dry["results"][0]["action"], "would_heal")
                self.assertIn("chmod_u_w", dry["results"][0]["actions_taken"])
                self.assertEqual(os.stat(vendor_sub).st_mode & 0o777, 0o555)
                self.assertEqual(os.stat(repo / "vendor").st_mode & 0o777, 0o555)

                real_uid = os.geteuid()
                with mock.patch("lib.git_freshness.os.geteuid", return_value=real_uid + 12345):
                    non_owner_dirs = _repair_permission_denied_subtrees(
                        repo,
                        ["vendor/pkg/lib.go"],
                        dry_run=False,
                    )
                    self.assertEqual(len(non_owner_dirs[0]), 0)
                    self.assertTrue(len(non_owner_dirs[1]) >= 1)
                    self.assertEqual(non_owner_dirs[1][0]["owner_uid"], real_uid)
                    self.assertEqual(os.stat(vendor_sub).st_mode & 0o777, 0o555)

                with mock.patch("lib.git_freshness.os.geteuid", return_value=real_uid + 12345):
                    non_owner_res = ctl.heal_repos(repos=[("stream-ui", repo)], dry_run=False)
                self.assertFalse(non_owner_res["summary"]["ok"])
                self.assertEqual(non_owner_res["results"][0]["action"], "failed")
                self.assertEqual(non_owner_res["results"][0]["reason"], "permission_denied_non_owner")
                self.assertTrue(non_owner_res["results"][0]["non_owner_dirs"])
                self.assertEqual(os.stat(vendor_sub).st_mode & 0o777, 0o555)

                if real_uid != 0:
                    healed = ctl.heal_repos(repos=[("stream-ui", repo)], dry_run=False)
                    self.assertTrue(healed["summary"]["ok"])
                    self.assertEqual(healed["results"][0]["action"], "healed")
                    self.assertEqual(healed["results"][0]["reason"], "permission_denied_chmod")
                    self.assertIn("vendor/pkg", healed["results"][0]["chmod_dirs"])
                    self.assertEqual(_git(repo, "rev-parse", "HEAD"), upstream_sha)
                    self.assertEqual(ledger.list_alerts(open_only=True), [])
            finally:
                for d in (vendor_sub, repo / "vendor"):
                    if d.exists():
                        os.chmod(d, 0o755)

            self.assertEqual(
                _extract_permission_denied_paths(
                    "fatal: cannot create directory at 'vendor/pkg/newdir': Permission denied"
                ),
                ["vendor/pkg/newdir"],
            )
            self.assertEqual(
                _extract_permission_denied_paths(
                    "fatal: cannot create directory at vendor/pkg/unquoted: Permission denied"
                ),
                ["vendor/pkg/unquoted"],
            )
            self.assertEqual(
                _extract_permission_denied_paths(
                    "error: something went wrong on 'vendor/pkg/alt': Permission denied"
                ),
                ["vendor/pkg/alt"],
            )

            origin_mk, repo_mk = _init_repo_with_origin(base, name="stream-controller")
            mk_vendor_sub = repo_mk / "vendor" / "pkg"
            mk_vendor_sub.mkdir(parents=True)
            (mk_vendor_sub / "base.go").write_text("package pkg\n", encoding="utf-8")
            _git(repo_mk, "add", "vendor")
            _git(repo_mk, "commit", "-m", "add vendor base")
            _git(repo_mk, "push", "origin", "main")
            mk_up = _advance_origin(
                base,
                origin_mk,
                filename="vendor/pkg/newdir/added.go",
                content="package newdir\n",
                peer_name="p-perm-mkdir",
            )
            os.chmod(mk_vendor_sub, 0o555)
            os.chmod(repo_mk / "vendor", 0o555)
            try:
                if os.geteuid() != 0:
                    mk_ctl, mk_ledger = self._make_controller(base / "state-mk.db")
                    mk_healed = mk_ctl.heal_repos(repos=[("stream-controller", repo_mk)], dry_run=False)
                    self.assertTrue(mk_healed["summary"]["ok"], msg=mk_healed)
                    self.assertEqual(mk_healed["results"][0]["action"], "healed")
                    self.assertEqual(mk_healed["results"][0]["reason"], "permission_denied_chmod")
                    self.assertIn("vendor/pkg", mk_healed["results"][0]["chmod_dirs"])
                    self.assertEqual(_git(repo_mk, "rev-parse", "HEAD"), mk_up)
                    self.assertTrue((repo_mk / "vendor" / "pkg" / "newdir" / "added.go").exists())
                    self.assertEqual(mk_ledger.list_alerts(open_only=True), [])
            finally:
                for d in (
                    repo_mk / "vendor" / "pkg" / "newdir",
                    mk_vendor_sub,
                    repo_mk / "vendor",
                ):
                    if d.exists():
                        os.chmod(d, 0o755)

    def test_dirty_conflict_stash_tracked_and_untracked(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-stash-") as td:
            base = Path(td)
            ctl, ledger = self._make_controller(base / "state.db")

            origin1, repo1 = _init_repo_with_origin(base, name="cluster-agent")
            up1 = _advance_origin(base, origin1, filename="app.py", content="version = 2\n", peer_name="p-ca1")
            (repo1 / "app.py").write_text("local edit\n", encoding="utf-8")

            skip_res = ctl.heal_repos(repos=[("cluster-agent", repo1)], dry_run=False)
            self.assertEqual(skip_res["results"][0]["action"], "skipped")
            self.assertEqual(skip_res["results"][0]["reason"], "dirty_conflict")
            self.assertEqual((repo1 / "app.py").read_text(encoding="utf-8"), "local edit\n")

            dry_res = ctl.heal_repos(
                repos=[("cluster-agent", repo1)],
                stash_conflicts=True,
                dry_run=True,
            )
            self.assertEqual(dry_res["results"][0]["action"], "would_heal")
            self.assertIn("stash_conflicts", dry_res["results"][0]["actions_taken"])
            self.assertEqual(_git(repo1, "stash", "list"), "")

            live_res = ctl.heal_repos(
                repos=[("cluster-agent", repo1)],
                stash_conflicts=True,
                dry_run=False,
            )
            self.assertTrue(live_res["summary"]["ok"])
            self.assertEqual(live_res["results"][0]["action"], "healed")
            self.assertEqual(live_res["results"][0]["stash_ref"], "stash@{0}")
            self.assertIn("factory-auto-heal-", _git(repo1, "stash", "list"))
            self.assertEqual(_git(repo1, "rev-parse", "HEAD"), up1)
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            origin2, repo2 = _init_repo_with_origin(base, name="cluster-untracked")
            up2 = _advance_origin(base, origin2, filename="newfile.txt", content="from origin\n", peer_name="p-ca2")
            (repo2 / "newfile.txt").write_text("local untracked\n", encoding="utf-8")
            dry2 = ctl.heal_repos(repos=[("cluster-untracked", repo2)], stash_conflicts=True, dry_run=True)
            self.assertEqual(dry2["results"][0]["action"], "would_heal")
            self.assertIn("stash_conflicts_untracked", dry2["results"][0]["actions_taken"])
            self.assertTrue((repo2 / "newfile.txt").exists())

            live2 = ctl.heal_repos(repos=[("cluster-untracked", repo2)], stash_conflicts=True, dry_run=False)
            self.assertTrue(live2["summary"]["ok"])
            self.assertEqual(live2["results"][0]["action"], "healed")
            self.assertIn("factory-auto-heal-", _git(repo2, "stash", "list"))
            self.assertEqual(_git(repo2, "rev-parse", "HEAD"), up2)
            self.assertEqual((repo2 / "newfile.txt").read_text(encoding="utf-8"), "from origin\n")

            origin3, repo3 = _init_repo_with_origin(base, name="cluster-preexisting")
            (repo3 / "app.py").write_text("user wip\n", encoding="utf-8")
            _git(repo3, "stash", "push", "-m", "user-preexisting-stash")
            pre_sha = _git(repo3, "rev-parse", "stash@{0}")
            up3 = _advance_origin(base, origin3, filename="app.py", content="version = 3\n", peer_name="p-ca3")
            (repo3 / "app.py").write_text("conflicting edit\n", encoding="utf-8")

            entry3 = probe_repo_freshness(repo3, fetch=True, repo_name="cluster-preexisting")
            real_run_git = gf_mod._run_git

            def _fake_noop_stash(rp: Path, *args: str, **kwargs):
                if args and args[0] == "stash":
                    return subprocess.CompletedProcess(
                        ["git", *args],
                        returncode=0,
                        stdout="No local changes to save\n",
                        stderr="",
                    )
                return real_run_git(rp, *args, **kwargs)

            with mock.patch("lib.git_freshness._run_git", side_effect=_fake_noop_stash):
                noop_res = heal_repo(entry3, stash_conflicts=True, dry_run=False)
            self.assertEqual(noop_res.action, "failed")
            self.assertEqual(noop_res.reason, "stash_failed")
            self.assertEqual(noop_res.stash_ref, "")
            self.assertEqual(_git(repo3, "rev-parse", "stash@{0}"), pre_sha)

            live3 = ctl.heal_repos(
                repos=[("cluster-preexisting", repo3)],
                stash_conflicts=True,
                dry_run=False,
            )
            self.assertTrue(live3["summary"]["ok"], msg=live3)
            self.assertEqual(live3["results"][0]["action"], "healed")
            self.assertEqual(live3["results"][0]["stash_ref"], "stash@{0}")
            self.assertNotEqual(_git(repo3, "rev-parse", "stash@{0}"), pre_sha)
            self.assertEqual(_git(repo3, "rev-parse", "stash@{1}"), pre_sha)
            stash_log = _git(repo3, "stash", "list")
            self.assertIn("factory-auto-heal-", stash_log.splitlines()[0])
            self.assertIn("user-preexisting-stash", stash_log.splitlines()[1])
            self.assertEqual(_git(repo3, "rev-parse", "HEAD"), up3)

    def test_diverged_backup_branch_and_alert_refresh_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-div-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="uploader")
            (repo / "local.txt").write_text("local\n", encoding="utf-8")
            _git(repo, "add", "local.txt")
            _git(repo, "commit", "-m", "local diverged commit")
            local_head = _git(repo, "rev-parse", "HEAD")
            upstream_sha = _advance_origin(base, origin, filename="remote.txt", content="remote\n", peer_name="p-up")

            ctl, ledger = self._make_controller(base / "state.db")
            ledger.open_alert(
                "dotfiles auto-pull blocked",
                body="keep me",
                source="git_freshness",
                repo="dotfiles",
                dedupe_key="hq:git_freshness:dotfiles",
            )
            ledger.open_alert(
                "wiki auto-pull blocked",
                body="keep me",
                source="git_freshness",
                repo="wiki",
                dedupe_key="hq:git_freshness:wiki",
            )
            ledger.open_alert(
                "1 local repo(s) auto-pull blocked",
                body="uploader diverged",
                source="git_freshness",
                dedupe_key="hq:git_freshness:repos",
            )

            no_flag = ctl.heal_repos(repos=[("uploader", repo)], dry_run=False)
            self.assertEqual(no_flag["results"][0]["action"], "skipped")
            self.assertEqual(no_flag["results"][0]["reason"], "diverged")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), local_head)
            self.assertEqual(len(ledger.list_alerts(open_only=True)), 3)

            (repo / "dirty.tmp").write_text("dirty\n", encoding="utf-8")
            dirty_div = ctl.heal_repos(repos=[("uploader", repo)], backup_diverged=True, dry_run=False)
            self.assertEqual(dirty_div["results"][0]["action"], "skipped")
            self.assertEqual(dirty_div["results"][0]["reason"], "diverged_dirty")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), local_head)
            (repo / "dirty.tmp").unlink()

            dry_div = ctl.heal_repos(repos=[("uploader", repo)], backup_diverged=True, dry_run=True)
            self.assertEqual(dry_div["results"][0]["action"], "would_heal")
            expected_backup = f"backup/auto-heal-main-{local_head[:12]}"
            self.assertEqual(dry_div["results"][0]["backup_branch"], expected_backup)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), local_head)
            self.assertEqual(
                subprocess.run(
                    ["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{expected_backup}"],
                    cwd=str(repo),
                    capture_output=True,
                ).returncode,
                1,
            )

            healed = ctl.heal_repos(repos=[("uploader", repo)], backup_diverged=True, dry_run=False)
            self.assertTrue(healed["summary"]["ok"])
            self.assertEqual(healed["results"][0]["action"], "healed")
            self.assertEqual(healed["results"][0]["backup_branch"], expected_backup)
            self.assertEqual(_git(repo, "rev-parse", f"refs/heads/{expected_backup}"), local_head)
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), upstream_sha)
            remaining_keys = {a.dedupe_key for a in ledger.list_alerts(open_only=True)}
            self.assertEqual(remaining_keys, {"hq:git_freshness:dotfiles", "hq:git_freshness:wiki"})
            self.assertGreaterEqual(healed["alerts_resolved"], 1)

            df_origin, df_repo = _init_repo_with_origin(base, name="dotfiles")
            df_up = _advance_origin(base, df_origin, filename="df.txt", content="ok\n", peer_name="p-df-scope")
            ledger.open_alert(
                "1 local repo(s) auto-pull blocked",
                body="unrelated broken repo",
                source="git_freshness",
                dedupe_key="hq:git_freshness:repos",
            )
            df_heal = ctl.heal_repos(
                repos=[("dotfiles", df_repo)],
                dry_run=False,
                dotfiles_sync_fn=lambda _p: {"ok": True},
            )
            self.assertTrue(df_heal["summary"]["ok"], msg=df_heal)
            self.assertEqual(_git(df_repo, "rev-parse", "HEAD"), df_up)
            after_df_keys = {a.dedupe_key for a in ledger.list_alerts(open_only=True)}
            self.assertEqual(after_df_keys, {"hq:git_freshness:wiki", "hq:git_freshness:repos"})

            wk_origin, wk_repo = _init_repo_with_origin(base, name="linroot-wiki-code")
            wk_up = _advance_origin(base, wk_origin, filename="wk.md", content="# ok\n", peer_name="p-wk-scope")
            wk_heal = ctl.heal_repos(repos=[("wiki", wk_repo)], wiki_dir=wk_repo, dry_run=False)
            self.assertTrue(wk_heal["summary"]["ok"], msg=wk_heal)
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_up)
            after_wk_keys = {a.dedupe_key for a in ledger.list_alerts(open_only=True)}
            self.assertEqual(after_wk_keys, {"hq:git_freshness:repos"})

            sl_origin = base / "slashed.git"
            sl_repo = base / "slashed-repo"
            subprocess.run(["git", "init", "--bare", "-b", "release/1.0", str(sl_origin)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(sl_origin), str(sl_repo)], check=True, capture_output=True)
            _git(sl_repo, "config", "user.name", "Test")
            _git(sl_repo, "config", "user.email", "test@example.com")
            _git(sl_repo, "checkout", "-b", "release/1.0")
            (sl_repo / "app.py").write_text("v1\n", encoding="utf-8")
            _git(sl_repo, "add", "app.py")
            _git(sl_repo, "commit", "-m", "init")
            _git(sl_repo, "push", "-u", "origin", "release/1.0")
            sl_peer = base / "sl-peer"
            subprocess.run(["git", "clone", "-b", "release/1.0", str(sl_origin), str(sl_peer)], check=True, capture_output=True)
            _git(sl_peer, "config", "user.name", "Peer")
            _git(sl_peer, "config", "user.email", "peer@example.com")
            (sl_peer / "remote.txt").write_text("r\n", encoding="utf-8")
            _git(sl_peer, "add", "remote.txt")
            _git(sl_peer, "commit", "-m", "remote advance")
            _git(sl_peer, "push", "origin", "release/1.0")
            sl_up = _git(sl_peer, "rev-parse", "HEAD")
            (sl_repo / "local.txt").write_text("l\n", encoding="utf-8")
            _git(sl_repo, "add", "local.txt")
            _git(sl_repo, "commit", "-m", "local div")
            sl_local = _git(sl_repo, "rev-parse", "HEAD")
            sl_entry = probe_repo_freshness(sl_repo, default_branch="release/1.0", fetch=True, repo_name="slashed")
            sl_heal = heal_repo(sl_entry, backup_diverged=True, dry_run=False)
            self.assertEqual(sl_heal.action, "healed")
            expected_sl_backup = f"backup/auto-heal-release-1.0-{sl_local[:12]}"
            self.assertEqual(sl_heal.backup_branch, expected_sl_backup)
            self.assertEqual(_git(sl_repo, "rev-parse", f"refs/heads/{expected_sl_backup}"), sl_local)
            self.assertEqual(_git(sl_repo, "rev-parse", "HEAD"), sl_up)

    def test_wiki_hint_and_wiki_lock_skip_during_heal(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-wkhint-") as td:
            base = Path(td)
            home = base / "home"
            vault = home / "vault"
            vault.mkdir(parents=True)
            wk_origin, wk_repo = _init_repo_with_origin(vault, name="linroot-wiki-code")
            wk_local = _git(wk_repo, "rev-parse", "HEAD")
            wk_up = _advance_origin(base, wk_origin, filename="RW/a.md", content="# a\n", peer_name="p-wkh")

            probed = probe_local_repo_freshness(repos=["wiki"], home=home, fetch=True)
            self.assertEqual(len(probed), 1)
            self.assertEqual(probed[0].repo_name, "wiki")
            self.assertEqual(probed[0].repo_path, str(wk_repo.resolve()))

            ctl, ledger = self._make_controller(base / "state.db")
            ledger.acquire_lock("wiki", holder="lane-busy")
            locked = ctl.heal_repos(repos=["wiki"], home=home, refresh_alerts=False)
            self.assertEqual(locked["results"][0]["action"], "skipped")
            self.assertEqual(locked["results"][0]["reason"], "wiki_locked")
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_local)
            ledger.release_lock("wiki", holder="lane-busy")

            unlocked = ctl.heal_repos(repos=["wiki"], home=home, refresh_alerts=False)
            self.assertEqual(unlocked["results"][0]["action"], "pulled")
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_up)

    def test_cli_heal_repos_and_remote_on_forwarding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-cli-") as td:
            base = Path(td)
            origin, repo = _init_repo_with_origin(base, name="cli-repo")
            upstream_sha = _advance_origin(base, origin, filename="u.txt", content="ok\n", peer_name="p-cli")
            db_path = base / "state.db"

            dry_cli = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db_path),
                    "fleet",
                    "heal-repos",
                    "--repo",
                    str(repo),
                    "--dry-run",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(dry_cli.returncode, 0, msg=dry_cli.stderr)
            dry_payload = json.loads(dry_cli.stdout)
            self.assertTrue(dry_payload["summary"]["dry_run"])
            self.assertEqual(dry_payload["results"][0]["action"], "would_pull")

            live_cli = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db_path),
                    "fleet",
                    "heal-repos",
                    "--repo",
                    str(repo),
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(live_cli.returncode, 0, msg=live_cli.stderr)
            live_payload = json.loads(live_cli.stdout)
            self.assertTrue(live_payload["summary"]["ok"])
            self.assertEqual(live_payload["results"][0]["action"], "pulled")
            self.assertEqual(_git(repo, "rev-parse", "HEAD"), upstream_sha)

            forward_script = "\n".join(
                [
                    "import contextlib, importlib.machinery, importlib.util, io, json, subprocess, sys",
                    f"sys.path.insert(0, {str(FACTORY_DIR)!r})",
                    f"loader = importlib.machinery.SourceFileLoader('fc', {str(FACTORY_CTL)!r})",
                    "spec = importlib.util.spec_from_loader('fc', loader)",
                    "mod = importlib.util.module_from_spec(spec)",
                    "loader.exec_module(mod)",
                    "seen = {}",
                    "def fake_remote(machine, argv, timeout_s=60.0, capture_output=False):",
                    "    seen['machine'] = machine",
                    "    seen['argv'] = argv",
                    "    seen['timeout_s'] = timeout_s",
                    "    seen['capture_output'] = capture_output",
                    "    return subprocess.CompletedProcess(['ssh'], returncode=3, stdout='{\"summary\":{\"ok\":false}}', stderr='boom\\n')",
                    "mod.run_remote_factory_ctl = fake_remote",
                    "out = io.StringIO()",
                    "err = io.StringIO()",
                    "with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):",
                    "    rc = mod.main(['--on', 'vas-claw', 'fleet', 'heal-repos', '--dry-run', '--json'])",
                    "assert rc == 3, rc",
                    "assert seen['machine'] == 'vas-claw', seen",
                    "assert seen['argv'] == ['fleet', 'heal-repos', '--dry-run', '--json'], seen",
                    "assert seen['timeout_s'] == 180.0, seen",
                    "assert seen['capture_output'] is True, seen",
                    "assert 'boom' in err.getvalue()",
                    "print('OK:' + out.getvalue())",
                ]
            )
            fw = subprocess.run([sys.executable, "-c", forward_script], capture_output=True, text=True, check=True)
            self.assertIn('OK:{"summary":{"ok":false}}', fw.stdout)


class TestSshThrottlingMuxAndStagger(unittest.TestCase):
    def test_max_workers_default_and_env_clamp(self) -> None:
        self.assertEqual(gf_mod.DEFAULT_FRESHNESS_MAX_WORKERS, 1)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FACTORY_GIT_FRESHNESS_MAX_WORKERS", None)
            self.assertEqual(gf_mod._resolve_freshness_max_workers(None), 1)
        with mock.patch.dict(os.environ, {"FACTORY_GIT_FRESHNESS_MAX_WORKERS": "99"}, clear=False):
            self.assertEqual(gf_mod._resolve_freshness_max_workers(None), 4)
        with mock.patch.dict(os.environ, {"FACTORY_GIT_FRESHNESS_MAX_WORKERS": "0"}, clear=False):
            self.assertEqual(gf_mod._resolve_freshness_max_workers(None), 1)
        with mock.patch.dict(os.environ, {"FACTORY_GIT_FRESHNESS_MAX_WORKERS": "bad"}, clear=False):
            self.assertEqual(gf_mod._resolve_freshness_max_workers(None), 1)
        self.assertEqual(gf_mod._resolve_freshness_max_workers(2), 2)

    def test_probe_local_repo_freshness_mux_env_and_pacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            local_a, _ = _init_repo_with_origin(base, name="local_a")
            local_b, _ = _init_repo_with_origin(base, name="local_b")
            sleeps_local: list[float] = []
            local_res = probe_local_repo_freshness(
                repos=[local_a, local_b],
                fetch=True,
                sleep_fn=sleeps_local.append,
            )
            self.assertEqual(len(local_res), 2)
            self.assertEqual(sleeps_local, [])

            seen_envs: list[dict[str, str] | None] = []

            def fake_probe(path, *, fetch=False, fetch_timeout=15.0, repo_name="", extra_env=None):
                seen_envs.append(dict(extra_env) if extra_env else None)
                is_net = repo_name.startswith("net")
                return gf_mod.RepoFreshness(
                    repo_name=repo_name,
                    repo_path=str(path),
                    default_branch="main",
                    current_branch="main",
                    remote="origin",
                    remote_url="ssh://git@git.butakov.su:2222/o/r.git" if is_net else str(path),
                    head_sha="abc",
                    local_default_sha="abc",
                    remote_sha="abc",
                    behind_count=0,
                    ahead_count=0,
                    dirty=False,
                    fetch_attempted=fetch and is_net,
                    fetch_ok=True if (fetch and is_net) else None,
                    fetch_error="",
                    status="fresh",
                    checked_at=0.0,
                )

            targets = [
                ("net1", base / "missing-net1"),
                ("net2", base / "missing-net2"),
                ("local1", local_a),
                ("net3", base / "missing-net3"),
            ]
            sleeps_net: list[float] = []
            with mock.patch.object(gf_mod, "probe_repo_freshness", side_effect=fake_probe):
                res_no_fetch = probe_local_repo_freshness(
                    repos=targets,
                    fetch=False,
                    sleep_fn=sleeps_net.append,
                )
            self.assertEqual([r.repo_name for r in res_no_fetch], ["net1", "net2", "local1", "net3"])
            self.assertEqual(sleeps_net, [])
            self.assertTrue(all(e is None for e in seen_envs))

            seen_envs.clear()
            with (
                mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "1"}, clear=False),
                mock.patch.object(gf_mod, "probe_repo_freshness", side_effect=fake_probe),
            ):
                os.environ.pop("GIT_SSH_COMMAND", None)
                res_mux = probe_local_repo_freshness(
                    repos=targets,
                    fetch=True,
                    sleep_fn=sleeps_net.append,
                )
            self.assertEqual([r.repo_name for r in res_mux], ["net1", "net2", "local1", "net3"])
            self.assertEqual(sleeps_net, [0.5, 0.5])
            self.assertEqual(len(seen_envs), 4)
            for env_map in seen_envs:
                self.assertIsNotNone(env_map)
                self.assertIn("ControlMaster=auto", env_map["GIT_SSH_COMMAND"])
                self.assertIn("ConnectionAttempts=1", env_map["GIT_SSH_COMMAND"])

            seen_envs.clear()
            sleeps_unmuxed: list[float] = []
            with (
                mock.patch.dict(os.environ, {"FACTORY_SSH_MUX": "0"}, clear=False),
                mock.patch.object(gf_mod, "probe_repo_freshness", side_effect=fake_probe),
            ):
                probe_local_repo_freshness(
                    repos=[targets[0], targets[1]],
                    fetch=True,
                    sleep_fn=sleeps_unmuxed.append,
                )
            self.assertEqual(sleeps_unmuxed, [1.5])
            self.assertEqual(seen_envs, [None, None])

    def test_probe_local_repo_freshness_multi_worker_order_and_pacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            targets = [
                ("net1", base / "n1"),
                ("net2", base / "n2"),
                ("net3", base / "n3"),
            ]
            sleeps: list[float] = []

            def fake_probe(path, *, fetch=False, fetch_timeout=15.0, repo_name="", extra_env=None):
                return gf_mod.RepoFreshness(
                    repo_name=repo_name,
                    repo_path=str(path),
                    default_branch="main",
                    current_branch="main",
                    remote="origin",
                    remote_url="ssh://git@git.butakov.su:2222/o/r.git",
                    head_sha="abc",
                    local_default_sha="abc",
                    remote_sha="abc",
                    behind_count=0,
                    ahead_count=0,
                    dirty=False,
                    fetch_attempted=True,
                    fetch_ok=True,
                    fetch_error="",
                    status="fresh",
                    checked_at=0.0,
                )

            with mock.patch.object(gf_mod, "probe_repo_freshness", side_effect=fake_probe):
                results = probe_local_repo_freshness(
                    repos=targets,
                    fetch=True,
                    max_workers=2,
                    pace_s=0.5,
                    sleep_fn=sleeps.append,
                )
            self.assertEqual([r.repo_name for r in results], ["net1", "net2", "net3"])
            self.assertEqual(len(sleeps), 2)
            self.assertTrue(all(w > 0.0 for w in sleeps))

    def test_controller_git_freshness_role_intervals_stagger_and_beads_deferral(self) -> None:
        from lib.fleet import FleetConfig

        def _make_ctl(td: Path, *, role: str, host_name: str) -> FactoryController:
            return FactoryController(
                ledger=FactoryLedger(td / f"{role}-{host_name}.db"),
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                fleet_config=FleetConfig(role=role, host_name=host_name),
                dry_run=True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            master = _make_ctl(td, role="master", host_name="bay-claw")
            worker_a = _make_ctl(td, role="worker", host_name="archlinux")
            worker_b = _make_ctl(td, role="worker", host_name="asus-nix")
            standalone = _make_ctl(td, role="standalone", host_name="solo")

            clean_env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith("FACTORY_GIT_FRESHNESS_")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(master._resolve_git_freshness_interval_s(), 900.0)
                self.assertEqual(standalone._resolve_git_freshness_interval_s(), 900.0)
                self.assertEqual(worker_a._resolve_git_freshness_interval_s(), 1800.0)

                master_off = master._git_freshness_startup_offset_s(900.0)
                self.assertEqual(master_off, 180.0)
                self.assertEqual(standalone._git_freshness_startup_offset_s(900.0), 0.0)

                wa_off_1 = worker_a._git_freshness_startup_offset_s(1800.0)
                wa_off_2 = worker_a._git_freshness_startup_offset_s(1800.0)
                wb_off = worker_b._git_freshness_startup_offset_s(1800.0)
                self.assertEqual(wa_off_1, wa_off_2)
                self.assertGreaterEqual(wa_off_1, 300.0)
                self.assertLess(wa_off_1, 900.0)
                self.assertGreaterEqual(wb_off, 300.0)
                self.assertLess(wb_off, 900.0)
                self.assertLess(worker_a._git_freshness_startup_offset_s(400.0), 400.0)

                with mock.patch.object(master, "sync_git_freshness_alerts") as sync_mock:
                    self.assertFalse(master._maybe_kick_git_freshness_async())
                    sync_mock.assert_not_called()

                    master._git_freshness_init_monotonic -= 181.0
                    state_path = master.ledger.db_path.parent / "proactive-beads-sync.json"
                    import time as _time

                    state_path.write_text(
                        json.dumps({"last_sync_at": _time.time(), "ok": True}),
                        encoding="utf-8",
                    )
                    self.assertFalse(master._maybe_kick_git_freshness_async())
                    sync_mock.assert_not_called()

                    state_path.write_text(
                        json.dumps({"last_sync_at": _time.time() - 125.0, "ok": True}),
                        encoding="utf-8",
                    )
                    master._proactive_beads_sync_lock.acquire()
                    try:
                        self.assertFalse(master._maybe_kick_git_freshness_async())
                    finally:
                        master._proactive_beads_sync_lock.release()
                    sync_mock.assert_not_called()

                    self.assertTrue(master._maybe_kick_git_freshness_async())
                    if master._git_freshness_thread is not None:
                        master._git_freshness_thread.join(timeout=2.0)
                    sync_mock.assert_called_once_with(fetch=True)

    def test_discover_freshness_repos_skips_linked_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            code_dir = home / "code"
            code_dir.mkdir()
            _origin, primary = _init_repo_with_origin(code_dir, name="vidarh")
            linked_wt = code_dir / "vidarh-wt1"
            _git(primary, "worktree", "add", "-b", "fix/wt1", str(linked_wt), "HEAD")
            self.assertTrue((linked_wt / ".git").is_file())

            discovered = discover_freshness_repos(home=home)
            names = [name for name, _p in discovered]
            self.assertIn("vidarh", names)
            self.assertNotIn("vidarh-wt1", names)

    def test_discover_freshness_repos_includes_nested_container_repos_and_skips_nested_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            code_dir = home / "code"
            statsboard = code_dir / "statsboard"
            statsboard.mkdir(parents=True)
            _origin, nested_primary = _init_repo_with_origin(statsboard, name="frontend-angular-signals")
            worktrees_dir = code_dir / "worktrees"
            worktrees_dir.mkdir(parents=True)
            nested_wt = worktrees_dir / "fas-wt1"
            _git(nested_primary, "worktree", "add", "-b", "fix/wt2", str(nested_wt), "HEAD")

            discovered = discover_freshness_repos(home=home)
            names = [name for name, _p in discovered]
            self.assertIn("frontend-angular-signals", names)
            self.assertNotIn("fas-wt1", names)

    def test_auto_pull_cleans_orphaned_rebase_head_and_repairs_user_owned_perm_denied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, local = _init_repo_with_origin(root, name="local")
            vendor_dir = local / "vendor"
            vendor_dir.mkdir()
            (vendor_dir / "a.txt").write_text("v1\n", encoding="utf-8")
            _git(local, "add", "vendor")
            _git(local, "commit", "-m", "add vendor")
            _git(local, "push", "origin", "main")

            rebase_head = local / ".git" / "REBASE_HEAD"
            rebase_head.write_text(_git(local, "rev-parse", "HEAD") + "\n", encoding="utf-8")

            up_entry = probe_repo_freshness(local, fetch=False)
            res_clean = auto_pull_repo(up_entry)
            self.assertEqual(res_clean.action, "up_to_date")
            self.assertFalse(res_clean.breaking)
            self.assertFalse(rebase_head.exists())

            _advance_origin(root, origin, filename="vendor/b.txt", content="v2\n", message="add vendor/b")
            os.chmod(vendor_dir, 0o555)
            try:
                behind_entry = probe_repo_freshness(local, fetch=True)
                self.assertTrue(behind_entry.is_behind)
                res_pull = auto_pull_repo(behind_entry)
                self.assertEqual(res_pull.action, "pulled")
                self.assertFalse(res_pull.breaking)
                if os.geteuid() != 0:
                    self.assertIn("auto-repaired user-owned permissions", res_pull.detail)
                self.assertEqual((local / "vendor" / "b.txt").read_text(encoding="utf-8"), "v2\n")
            finally:
                if vendor_dir.exists():
                    os.chmod(vendor_dir, 0o755)

    def test_auto_pull_skips_cleanly_when_repo_git_lock_held(self) -> None:
        import fcntl
        from lib.git_freshness import _repo_git_lock_path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, local = _init_repo_with_origin(root, name="local")
            _advance_origin(root, origin, filename="f.txt", content="v2\n", message="update")

            with mock.patch.dict(os.environ, {"FACTORY_GIT_LOCK_DIR": str(root / "locks")}, clear=False):
                entry = probe_repo_freshness(local, fetch=True)
                lock_path = _repo_git_lock_path(local)
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    res = auto_pull_repo(entry)
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    os.close(fd)
                self.assertEqual(res.action, "skipped")
                self.assertFalse(res.breaking)
                self.assertEqual(res.reason, "repo_locked")

    def test_wiki_auto_pull_respects_wiki_writer_lock(self) -> None:
        from lib.controller import FactoryController
        from lib.fleet import FleetConfig
        from lib.herdr_client import HerdrClient
        from lib.jev_questions import FactoryJevRouter
        from lib.ledger import FactoryLedger

        class _StubJevClient:
            def ask_choice(self, *args: object, **kwargs: object) -> object:
                raise RuntimeError("unused")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, local_wiki = _init_repo_with_origin(root, name="linroot-wiki-code")
            _advance_origin(root, origin, filename="RW/index.md", content="v2\n", message="update")
            _git(local_wiki, "fetch", "origin", "main")

            ledger = FactoryLedger(root / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
                dry_run=True,
            )
            ok, _holder = ledger.acquire_lock("wiki_writer", holder="writer:9999")
            self.assertTrue(ok)
            try:
                rep = ctl.sync_git_freshness_alerts(
                    fetch=False,
                    repos=[("wiki", local_wiki)],
                    wiki_dir=local_wiki,
                )
            finally:
                ledger.release_lock("wiki_writer", holder="writer:9999")
            self.assertEqual(rep["pulled_count"], 0)
            self.assertEqual(rep["breaking_count"], 0)
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            rep2 = ctl.sync_git_freshness_alerts(
                fetch=False,
                repos=[("wiki", local_wiki)],
                wiki_dir=local_wiki,
            )
            self.assertEqual(rep2["pulled_count"], 1)
            self.assertEqual(rep2["breaking_count"], 0)

    def test_dotfiles_auto_pull_reloads_services_only_when_systemd_units_change(self) -> None:
        from lib.controller import FactoryController
        from lib.fleet import FleetConfig
        from lib.herdr_client import HerdrClient
        from lib.jev_questions import FactoryJevRouter
        from lib.ledger import FactoryLedger

        class _StubJevClient:
            def ask_choice(self, *args: object, **kwargs: object) -> object:
                raise RuntimeError("unused")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, local_df = _init_repo_with_origin(root, name="dotfiles")

            ledger = FactoryLedger(root / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                fleet_config=FleetConfig(role="master", host_name="bay-claw"),
                dry_run=True,
            )

            seen_ensure: list[bool] = []

            def fake_sync_local_dotfiles(**kwargs: object) -> dict[str, object]:
                seen_ensure.append(bool(kwargs.get("ensure_services")))
                return {"ok": True}

            _advance_origin(root, origin, filename="README.md", content="v2\n", message="docs change", peer_name="p1")
            _git(local_df, "fetch", "origin", "main")
            with (
                mock.patch("pathlib.Path.home", return_value=root),
                mock.patch("lib.fleet.sync_local_dotfiles", side_effect=fake_sync_local_dotfiles),
            ):
                rep1 = ctl.sync_git_freshness_alerts(fetch=False, repos=[("dotfiles", local_df)])
            self.assertEqual(rep1["pulled_count"], 1)
            self.assertEqual(seen_ensure, [False])

            _advance_origin(
                root,
                origin,
                filename="factory/.config/systemd/user/factory-watch.service",
                content="[Unit]\nDescription=Updated\n",
                message="systemd unit update",
                peer_name="p1",
            )
            _git(local_df, "fetch", "origin", "main")
            with (
                mock.patch("pathlib.Path.home", return_value=root),
                mock.patch("lib.fleet.sync_local_dotfiles", side_effect=fake_sync_local_dotfiles),
            ):
                rep2 = ctl.sync_git_freshness_alerts(fetch=False, repos=[("dotfiles", local_df)])
            self.assertEqual(rep2["pulled_count"], 1)
            self.assertEqual(seen_ensure, [False, True])

    def test_multi_repo_freshness_alert_omits_repo_fields(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-multi-") as td:
            root = Path(td)
            origin_a, repo_a = _init_repo_with_origin(root, name="app-a")
            origin_b, repo_b = _init_repo_with_origin(root, name="app-b")
            (repo_a / "app.py").write_text("local a\n", encoding="utf-8")
            (repo_b / "app.py").write_text("local b\n", encoding="utf-8")
            _advance_origin(root, origin_a, filename="app.py", content="remote a\n", peer_name="pa")
            _advance_origin(root, origin_b, filename="app.py", content="remote b\n", peer_name="pb")

            ledger = FactoryLedger(root / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                dry_run=True,
            )
            res = ctl.sync_git_freshness_alerts(
                fetch=True,
                repos=[("app-a", repo_a), ("app-b", repo_b)],
            )
            self.assertEqual(res["alerts_opened"], 1)
            alerts = ledger.list_alerts(open_only=True)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].dedupe_key, "hq:git_freshness:repos")
            self.assertEqual(alerts[0].repo, "")
            self.assertEqual(alerts[0].repo_path, "")

    def test_git_freshness_alerts_publish_warn_not_attn_badge(self) -> None:
        from lib.fleet import RemoteHostSnapshot
        from lib.ledger import AlertRecord

        with tempfile.TemporaryDirectory(prefix="gf-badge-") as td:
            root = Path(td)
            ledger = FactoryLedger(root / "state.db")
            captured: list[tuple[str, dict[str, str]]] = []

            class _BadgeHerdr(HerdrClient):
                def __init__(self) -> None:
                    super().__init__(dry_run=True)

                def is_inside_herdr(self) -> bool:
                    return True

                def workspace_report_metadata(self, ws_id, *, source, tokens, clear_tokens=None, ttl_ms=None):
                    captured.append((ws_id, dict(tokens)))
                    return {"ok": True}

            herdr = _BadgeHerdr()
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                dry_run=True,
            )
            ledger.open_alert(
                "wiki auto-pull blocked (dirty_conflict)",
                body="conflict",
                source="git_freshness",
                dedupe_key="hq:git_freshness:wiki",
            )
            ledger.open_alert(
                "fallback used",
                body="offline",
                source="git_freshness_fallback",
                dedupe_key="git_freshness:fallback:demo:l1",
            )
            remote_alert = AlertRecord(
                alert_id="alert-remote-gf",
                lane_id=None,
                source="git_freshness",
                title="remote repo stale",
                body="diverged",
                sound=None,
                status="open",
                created_at=1.0,
                updated_at=1.0,
                resolved_at=None,
                resolved_by=None,
                dedupe_key="hq:git_freshness:repos",
            )
            ctl._fleet_snapshots = [
                RemoteHostSnapshot(
                    machine="archlinux",
                    state="connected",
                    ok=True,
                    role="worker",
                    open_alerts=[remote_alert],
                )
            ]
            with mock.patch.object(ctl, "_find_existing_hq", return_value=("ws-hq", None)):
                ctl._publish_sidebar_stats()

            self.assertEqual(len(captured), 1)
            ws_id, tokens = captured[0]
            self.assertEqual(ws_id, "ws-hq")
            self.assertIn("factory_warn", tokens)
            self.assertNotIn("factory_alert", tokens)
            self.assertIn("▲3 WARN", tokens["factory_warn"])

    def test_sync_git_freshness_auto_heals_only_stale_clean_diverged_ordinary_repos(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gf-autoheal-") as td:
            root = Path(td)
            old_origin, old_repo = _init_repo_with_origin(root, name="stale-div")
            fresh_origin, fresh_repo = _init_repo_with_origin(root, name="fresh-div")
            dirty_origin, dirty_repo = _init_repo_with_origin(root, name="dirty-div")
            wk_origin, wk_repo = _init_repo_with_origin(root, name="linroot-wiki-code")

            old_env = {**os.environ, "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z"}
            (old_repo / "local-old.txt").write_text("old local\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(old_repo), "add", "local-old.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(old_repo), "commit", "-m", "old local"], check=True, capture_output=True, env=old_env)
            old_local_sha = _git(old_repo, "rev-parse", "HEAD")
            old_up_sha = _advance_origin(root, old_origin, filename="up.txt", content="up\n", peer_name="p-old")

            (fresh_repo / "local-fresh.txt").write_text("fresh local\n", encoding="utf-8")
            _git(fresh_repo, "add", "local-fresh.txt")
            _git(fresh_repo, "commit", "-m", "fresh local")
            fresh_local_sha = _git(fresh_repo, "rev-parse", "HEAD")
            _advance_origin(root, fresh_origin, filename="up.txt", content="up\n", peer_name="p-fresh")

            (dirty_repo / "local-dirty.txt").write_text("dirty local\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(dirty_repo), "add", "local-dirty.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(dirty_repo), "commit", "-m", "old dirty local"], check=True, capture_output=True, env=old_env)
            (dirty_repo / "app.py").write_text("uncommitted\n", encoding="utf-8")
            dirty_local_sha = _git(dirty_repo, "rev-parse", "HEAD")
            _advance_origin(root, dirty_origin, filename="up.txt", content="up\n", peer_name="p-dirty")

            (wk_repo / "local-wiki.md").write_text("old wiki local\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(wk_repo), "add", "local-wiki.md"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(wk_repo), "commit", "-m", "old wiki local"], check=True, capture_output=True, env=old_env)
            wk_local_sha = _git(wk_repo, "rev-parse", "HEAD")
            _advance_origin(root, wk_origin, filename="w.txt", content="w\n", peer_name="p-wk")

            ledger = FactoryLedger(root / "state.db")
            ctl = FactoryController(
                ledger=ledger,
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, jev_client=_StubJevClient(), sink=lambda _r: None),
                dry_run=True,
            )
            repos_arg = [
                ("stale-div", old_repo),
                ("fresh-div", fresh_repo),
                ("dirty-div", dirty_repo),
                ("wiki", wk_repo),
            ]
            res = ctl.sync_git_freshness_alerts(fetch=True, repos=repos_arg)
            self.assertEqual(res["auto_heal_mode"], "backup_diverged_stale")
            self.assertEqual(res["healed_count"], 1)
            self.assertEqual(_git(old_repo, "rev-parse", "HEAD"), old_up_sha)
            backup_name = f"backup/auto-heal-main-{old_local_sha[:12]}"
            self.assertEqual(_git(old_repo, "rev-parse", f"refs/heads/{backup_name}"), old_local_sha)
            self.assertEqual(_git(fresh_repo, "rev-parse", "HEAD"), fresh_local_sha)
            self.assertEqual(_git(dirty_repo, "rev-parse", "HEAD"), dirty_local_sha)
            self.assertEqual(_git(wk_repo, "rev-parse", "HEAD"), wk_local_sha)
            healed_events = [e for e in ledger.list_events() if e.kind == "git_freshness_healed"]
            self.assertEqual(len(healed_events), 1)
            self.assertEqual(healed_events[0].payload["repos"][0]["backup_branch"], backup_name)

            # Kill switch auto_heal="0" leaves even stale clean diverged repos untouched.
            kill_origin, kill_repo = _init_repo_with_origin(root, name="kill-div")
            (kill_repo / "old.txt").write_text("old\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(kill_repo), "add", "old.txt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(kill_repo), "commit", "-m", "old"], check=True, capture_output=True, env=old_env)
            kill_local_sha = _git(kill_repo, "rev-parse", "HEAD")
            _advance_origin(root, kill_origin, filename="up.txt", content="up\n", peer_name="p-kill")
            res_off = ctl.sync_git_freshness_alerts(
                fetch=True,
                auto_heal="0",
                repos=[("kill-div", kill_repo)],
            )
            self.assertEqual(res_off["auto_heal_mode"], "off")
            self.assertEqual(res_off["healed_count"], 0)
            self.assertEqual(_git(kill_repo, "rev-parse", "HEAD"), kill_local_sha)


if __name__ == "__main__":
    unittest.main()
