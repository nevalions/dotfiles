"""Offline unit tests for Forgejo client resilience, Renovate PR caching, and git transport retries."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import io
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import urllib.parse

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib import artifacts, controller, forgejo_pr, kube_watch, proactive, releases, ssh_mux  # noqa: E402
from lib.git_freshness import SpawnBaseResolution  # noqa: E402
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.jev_questions import FactoryJevRouter  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402


def _make_http_error(url: str, code: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url,
        code,
        f"HTTP {code}",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(body.encode("utf-8")),
    )


class TestForgejoClientPaginationAndRetry(unittest.TestCase):
    def test_list_pulls_always_includes_page_and_optional_sort(self) -> None:
        recorded_urls: list[str] = []

        def fake_req(method, url, headers, body_bytes, timeout, **kwargs):
            recorded_urls.append(url)
            return []

        client = forgejo_pr.ForgejoClient("https://git.example/api/v1", "tok", attempts=1)
        with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_req):
            client.list_pulls("owner/repo")
            client.list_pulls("owner/repo", state="closed", limit=25, page=0, sort="recentupdate")
            client.list_pulls("owner/repo", state="open", limit=10, page=3)

        qs0 = urllib.parse.parse_qs(urllib.parse.urlparse(recorded_urls[0]).query)
        self.assertEqual(qs0["state"], ["open"])
        self.assertEqual(qs0["limit"], ["50"])
        self.assertEqual(qs0["page"], ["1"])
        self.assertNotIn("sort", qs0)

        qs1 = urllib.parse.parse_qs(urllib.parse.urlparse(recorded_urls[1]).query)
        self.assertEqual(qs1["state"], ["closed"])
        self.assertEqual(qs1["limit"], ["25"])
        self.assertEqual(qs1["page"], ["1"])
        self.assertEqual(qs1["sort"], ["recentupdate"])

        qs2 = urllib.parse.parse_qs(urllib.parse.urlparse(recorded_urls[2]).query)
        self.assertEqual(qs2["page"], ["3"])
        self.assertNotIn("sort", qs2)

    def test_find_merged_pr_passes_recentupdate_sort(self) -> None:
        calls: list[dict[str, object]] = []

        class _SpyClient:
            def list_pulls(
                self,
                repo: str,
                *,
                state: str = "open",
                limit: int = 50,
                page: int = 1,
                sort: str | None = None,
            ):
                calls.append({"repo": repo, "state": state, "limit": limit, "page": page, "sort": sort})
                return [
                    {
                        "number": 42,
                        "merged": True,
                        "head": {"ref": "factory/task-1", "sha": "abc123"},
                        "base": {"ref": "main"},
                    }
                ]

        found = forgejo_pr._find_merged_pr(
            _SpyClient(),  # type: ignore[arg-type]
            "owner/repo",
            head_branch="factory/task-1",
            base_branch="main",
            head_sha="abc123",
        )
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found["number"], 42)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["state"], "closed")
        self.assertEqual(calls[0]["sort"], "recentupdate")

    def test_request_retries_get_on_http_500_but_never_retries_post_put_delete_on_500(self) -> None:
        sleeps: list[float] = []
        get_calls = 0

        def fake_get_then_ok(method, url, headers, body_bytes, timeout, **kwargs):
            nonlocal get_calls
            get_calls += 1
            if get_calls == 1:
                raise _make_http_error(url, 500, "context canceled: GetRefsFiltered: signal: terminated")
            return [{"number": 9}]

        client = forgejo_pr.ForgejoClient(
            "https://git.example/api/v1",
            "tok",
            attempts=3,
            retry_delay=1.5,
            sleep_fn=sleeps.append,
        )
        with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_get_then_ok):
            data = client.request("GET", "repos/owner/repo/pulls?state=open&limit=50&page=1")

        self.assertEqual(data, [{"number": 9}])
        self.assertEqual(get_calls, 2)
        self.assertEqual(sleeps, [1.5])

        for mutating_method in ("POST", "PUT", "DELETE"):
            mut_calls = 0
            mut_sleeps: list[float] = []

            def fake_mut_500(method, url, headers, body_bytes, timeout, **kwargs):
                nonlocal mut_calls
                mut_calls += 1
                raise _make_http_error(url, 500, "internal server error")

            mut_client = forgejo_pr.ForgejoClient(
                "https://git.example/api/v1",
                "tok",
                attempts=3,
                retry_delay=1.5,
                sleep_fn=mut_sleeps.append,
            )
            with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_mut_500):
                with self.assertRaises(forgejo_pr.ForgejoAPIError) as ctx:
                    mut_client.request(mutating_method, "repos/owner/repo/pulls", {"title": "t"})
            self.assertEqual(ctx.exception.status, 500)
            self.assertEqual(mut_calls, 1, f"{mutating_method} must not retry on HTTP 500")
            self.assertEqual(mut_sleeps, [])


class _CountingRenovateClient:
    def __init__(self, pulls, statuses_by_sha, files_by_pr, *, branch_sha="base000", req_contexts=None) -> None:
        self.pulls = pulls
        self.statuses_by_sha = statuses_by_sha
        self.files_by_pr = files_by_pr
        self.branch_sha = branch_sha
        self.req_contexts = req_contexts or ["ci/test"]
        self.files_calls: list[tuple[str, int]] = []
        self.status_calls: list[tuple[str, str]] = []

    def list_pulls(self, repo: str, *, state: str = "open", limit: int = 50, page: int = 1, sort: str | None = None):
        return list(self.pulls)

    def get_branch(self, repo: str, branch: str):
        return {"commit": {"id": self.branch_sha}}

    def get_branch_protection(self, repo: str, branch: str):
        return {"enable_status_check": True, "status_check_contexts": list(self.req_contexts)}

    def list_commit_statuses(self, repo: str, sha: str, **kwargs):
        self.status_calls.append((repo, sha))
        return list(self.statuses_by_sha.get(sha, []))

    def list_pull_files(self, repo: str, number: int, **kwargs):
        self.files_calls.append((repo, number))
        return [{"filename": p} for p in self.files_by_pr.get(number, [])]

    def get_pull_diff(self, repo: str, number: int, **kwargs):
        return "-old\n+new\n"


class TestKubeWatchRenovateCache(unittest.TestCase):
    def _make_cfg(self, repo_path: Path) -> kube_watch.KubeWatchConfig:
        return kube_watch.KubeWatchConfig(
            enabled=True,
            mode="propose",
            kube_repo=str(repo_path),
            watch_alerts=False,
            watch_renovate=True,
            watch_cves=False,
            renovate_poll_interval_s=60.0,
            renovate_repos=(
                kube_watch.RenovateRepoTarget(
                    repo="nevalions/kube-lvl47",
                    local_path=str(repo_path),
                ),
            ),
            use_jev=False,
            use_flash=False,
            sync_dolt=False,
        )

    def _make_pr(self, head_sha: str, base_sha: str = "base000") -> dict[str, object]:
        return {
            "number": 720,
            "title": "Update cryptography from 50.0.0 to 50.0.2",
            "body": "Patch update",
            "draft": False,
            "merge_base": base_sha,
            "html_url": "https://git.butakov.su/nevalions/kube-lvl47/pulls/720",
            "head": {"ref": "renovate/cryptography-50.x", "sha": head_sha, "repo": {"full_name": "nevalions/kube-lvl47"}},
            "base": {"ref": "master", "sha": base_sha, "repo": {"full_name": "nevalions/kube-lvl47"}},
        }

    def test_files_and_terminal_statuses_cached_and_invalidated_on_head_sha_or_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cfg = self._make_cfg(td / "kube-lvl47")
            (td / "kube-lvl47").mkdir()
            now_box = [1000.0]

            client = _CountingRenovateClient(
                pulls=[self._make_pr("sha-1")],
                statuses_by_sha={
                    "sha-1": [
                        {"id": 1, "context": "ci/test", "status": "success"},
                        {"id": 2, "context": "renovate/stability-days", "status": "success"},
                    ],
                    "sha-2": [
                        {"id": 3, "context": "ci/test", "status": "success"},
                        {"id": 4, "context": "renovate/stability-days", "status": "success"},
                    ],
                },
                files_by_pr={720: ["llm/image/security-requirements.txt"]},
            )
            watcher = kube_watch.KubeWatcher(
                FactoryLedger(db_path=td / "state.db"),
                forgejo_client_factory=lambda _base: client,
                create_bead_fn=lambda *a, **kw: None,
                list_open_beads_fn=lambda _root: ([], None),
                now_fn=lambda: now_box[0],
            )

            # First poll populates both caches
            watcher.tick(cfg_override=cfg, force=False, dry_run=True)
            self.assertEqual(len(client.files_calls), 1)
            self.assertEqual(len(client.status_calls), 1)

            # Second poll after poll interval (within 900s terminal TTL) hits both caches
            now_box[0] = 1300.0
            watcher.tick(cfg_override=cfg, force=False, dry_run=True)
            self.assertEqual(len(client.files_calls), 1)
            self.assertEqual(len(client.status_calls), 1)

            # Past 900s terminal TTL: statuses refetch, files remain cached (immutable for head+base SHA)
            now_box[0] = 1950.0
            watcher.tick(cfg_override=cfg, force=False, dry_run=True)
            self.assertEqual(len(client.files_calls), 1)
            self.assertEqual(len(client.status_calls), 2)

            # Head SHA change invalidates both files and statuses caches
            client.pulls = [self._make_pr("sha-2")]
            now_box[0] = 2050.0
            watcher.tick(cfg_override=cfg, force=False, dry_run=True)
            self.assertEqual(len(client.files_calls), 2)
            self.assertEqual(len(client.status_calls), 3)

            # force=True bypasses both caches even on unchanged SHA
            now_box[0] = 2060.0
            watcher.tick(cfg_override=cfg, force=True, dry_run=True)
            self.assertEqual(len(client.files_calls), 3)
            self.assertEqual(len(client.status_calls), 4)

    def test_pending_and_empty_statuses_use_short_ttl_and_lru_bounds_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cfg = self._make_cfg(td / "kube-lvl47")
            (td / "kube-lvl47").mkdir()
            now_box = [1000.0]

            client = _CountingRenovateClient(
                pulls=[self._make_pr("sha-pending")],
                statuses_by_sha={
                    "sha-pending": [{"id": 1, "context": "ci/test", "status": "pending"}],
                },
                files_by_pr={720: ["llm/image/security-requirements.txt"]},
            )
            cache = kube_watch.RenovatePRCache(max_entries=2, pending_ttl_s=120.0, terminal_ttl_s=900.0)

            # First poll caches pending status for 120s
            kube_watch.collect_renovate_pr_signals(
                cfg,
                client_factory=lambda _base: client,
                cache=cache,
                now_fn=lambda: now_box[0],
            )
            self.assertEqual(len(client.status_calls), 1)
            self.assertEqual(len(client.files_calls), 1)

            # At +60s still cached
            now_box[0] = 1060.0
            kube_watch.collect_renovate_pr_signals(
                cfg,
                client_factory=lambda _base: client,
                cache=cache,
                now_fn=lambda: now_box[0],
            )
            self.assertEqual(len(client.status_calls), 1)
            self.assertEqual(len(client.files_calls), 1)

            # At +121s pending TTL expired -> refetches statuses, keeps files cached
            now_box[0] = 1121.0
            kube_watch.collect_renovate_pr_signals(
                cfg,
                client_factory=lambda _base: client,
                cache=cache,
                now_fn=lambda: now_box[0],
            )
            self.assertEqual(len(client.status_calls), 2)
            self.assertEqual(len(client.files_calls), 1)

            # Bounded LRU eviction check
            cache.set_files("r", 1, "h1", "b1", ["a.txt"])
            cache.set_files("r", 2, "h2", "b1", ["b.txt"])
            cache.set_files("r", 3, "h3", "b1", ["c.txt"])
            self.assertIsNone(cache.get_files("r", 1, "h1", "b1"))
            self.assertEqual(cache.get_files("r", 2, "h2", "b1"), ["b.txt"])
            self.assertEqual(cache.get_files("r", 3, "h3", "b1"), ["c.txt"])


class TestGitTransportRetryAndTimeouts(unittest.TestCase):
    def test_transient_classifier_matches_expected_errors_and_excludes_permanent(self) -> None:
        for msg in (
            "ssh: connect to host git.butakov.su port 2222: Connection timed out",
            "Connection reset by peer",
            "kex_exchange_identification: read: Connection reset by peer",
            "fatal: Could not read from remote repository.",
            "client_loop: send disconnect: Broken pipe",
            "fatal: early EOF",
        ):
            self.assertTrue(ssh_mux.is_transient_git_transport_error(msg), msg)

        for perm in (
            "fatal: '/tmp/missing.git' does not appear to be a git repository\nfatal: Could not read from remote repository.",
            "Permission denied (publickey).\nfatal: Could not read from remote repository.",
            "ERROR: Repository not found.\nfatal: Could not read from remote repository.",
            "! [rejected] factory/x -> factory/x (non-fast-forward)",
        ):
            self.assertFalse(ssh_mux.is_transient_git_transport_error(perm), perm)

    def test_push_feature_branch_retries_transient_error_without_escalating_to_force_with_lease(self) -> None:
        calls: list[tuple[str, ...]] = []
        sleeps: list[float] = []

        def fake_git(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if len(calls) == 1:
                return subprocess.CompletedProcess(["git", *args], 128, "", "kex_exchange_identification: Connection reset by peer")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        with mock.patch.object(artifacts, "_git", side_effect=fake_git):
            used_lease = artifacts.push_feature_branch(
                Path("/tmp/wt"),
                remote="origin",
                lane_branch="factory/demo-1",
                base_branch="main",
                allow_force_with_lease=True,
                sleep_fn=sleeps.append,
            )

        self.assertFalse(used_lease)
        self.assertEqual(calls, [("push", "-u", "origin", "factory/demo-1"), ("push", "-u", "origin", "factory/demo-1")])
        self.assertEqual(sleeps, [ssh_mux.DEFAULT_GIT_RETRY_BACKOFF_S])

    def test_push_feature_branch_preserves_nff_force_with_lease_and_retries_transient_lease_push(self) -> None:
        calls: list[tuple[str, ...]] = []
        sleeps: list[float] = []

        def fake_git(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    ["git", *args], 1, "", "! [rejected] factory/demo-1 -> factory/demo-1 (non-fast-forward)"
                )
            if len(calls) == 2:
                return subprocess.CompletedProcess(["git", *args], 128, "", "fatal: early EOF")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        with mock.patch.object(artifacts, "_git", side_effect=fake_git):
            used_lease = artifacts.push_feature_branch(
                Path("/tmp/wt"),
                remote="origin",
                lane_branch="factory/demo-1",
                base_branch="main",
                allow_force_with_lease=True,
                sleep_fn=sleeps.append,
            )

        self.assertTrue(used_lease)
        self.assertEqual(
            calls,
            [
                ("push", "-u", "origin", "factory/demo-1"),
                ("push", "--force-with-lease", "-u", "origin", "factory/demo-1"),
                ("push", "--force-with-lease", "-u", "origin", "factory/demo-1"),
            ],
        )
        self.assertEqual(sleeps, [ssh_mux.DEFAULT_GIT_RETRY_BACKOFF_S])

    def test_push_feature_branch_blocks_force_with_lease_on_main_even_with_retries(self) -> None:
        calls: list[tuple[str, ...]] = []

        def fake_git(wt: Path, *args: str) -> subprocess.CompletedProcess[str]:
            calls.append(args)
            return subprocess.CompletedProcess(["git", *args], 1, "", "! [rejected] main -> main (non-fast-forward)")

        with mock.patch.object(artifacts, "_git", side_effect=fake_git):
            with self.assertRaises(RuntimeError):
                artifacts.push_feature_branch(
                    Path("/tmp/wt"),
                    remote="origin",
                    lane_branch="main",
                    base_branch="main",
                    allow_force_with_lease=True,
                    sleep_fn=lambda _s: None,
                )
        self.assertEqual(calls, [("push", "-u", "origin", "main")])

    def test_releases_git_fetch_uses_45s_timeout_and_retries_transient_error(self) -> None:
        timeouts: list[float] = []
        sleeps: list[float] = []

        def fake_git(repo_dir: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
            timeouts.append(timeout)
            if len(timeouts) == 1:
                raise subprocess.TimeoutExpired(["git", *args], timeout)
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        with mock.patch.object(releases, "_git", side_effect=fake_git):
            proc = releases._git_fetch(Path("/tmp/repo"), "--quiet", "origin", "master", sleep_fn=sleeps.append)

        self.assertEqual(proc.returncode, 0)
        self.assertEqual(timeouts, [45.0, 45.0])
        self.assertEqual(sleeps, [ssh_mux.DEFAULT_GIT_RETRY_BACKOFF_S])

        # Verify _is_commit_on_origin_branch passes timeout=45.0 through _git_fetch
        seen_fetch_timeouts: list[float] = []

        def fake_release_git(repo_dir: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
            if args and args[0] == "fetch":
                seen_fetch_timeouts.append(timeout)
                return subprocess.CompletedProcess(["git", *args], 0, "", "")
            if args and args[0] == "rev-parse":
                return subprocess.CompletedProcess(["git", *args], 0, "abc123\n", "")
            return subprocess.CompletedProcess(["git", *args], 0, "", "")

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = Path(tmp)
            with mock.patch.object(releases, "_git", side_effect=fake_release_git):
                ok = releases._is_commit_on_origin_branch(repo_dir, "main", "abc123")
            self.assertTrue(ok)
            self.assertEqual(seen_fetch_timeouts, [45.0])

    def test_controller_resolve_spawn_base_uses_45s_timeout_and_retries_transient_failure(self) -> None:
        recorded_timeouts: list[float] = []
        sleeps: list[float] = []

        failed_res = SpawnBaseResolution(
            base_ref="main",
            base_sha="local111",
            default_branch="main",
            remote="origin",
            source="local_default",
            fetch_attempted=True,
            fetch_ok=False,
            fetch_error="fetch timed out after 45s",
            fallback_used=True,
            primary_branch="main",
            primary_behind_count=None,
            primary_ahead_count=None,
            primary_dirty=False,
            warning="timed out",
        )
        ok_res = SpawnBaseResolution(
            base_ref="origin/main",
            base_sha="remote222",
            default_branch="main",
            remote="origin",
            source="origin_fresh",
            fetch_attempted=True,
            fetch_ok=True,
            fetch_error="",
            fallback_used=False,
            primary_branch="main",
            primary_behind_count=0,
            primary_ahead_count=0,
            primary_dirty=False,
            warning="",
        )

        def fake_resolve(repo_root, default_branch, *, remote="origin", fetch_timeout=20.0):
            recorded_timeouts.append(fetch_timeout)
            return failed_res if len(recorded_timeouts) == 1 else ok_res

        with mock.patch.object(controller, "resolve_origin_base", side_effect=fake_resolve):
            base_ref, base_sha = controller._resolve_spawn_base(
                Path("/tmp/repo"),
                "main",
                sleep_fn=sleeps.append,
            )

        self.assertEqual((base_ref, base_sha), ("origin/main", "remote222"))
        self.assertEqual(recorded_timeouts, [45.0, 45.0])
        self.assertEqual(sleeps, [ssh_mux.DEFAULT_GIT_RETRY_BACKOFF_S])

    def test_controller_freshness_helpers_pass_45s_fetch_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            ctl = controller.FactoryController(
                ledger=FactoryLedger(db_path=td / "state.db"),
                herdr=HerdrClient(dry_run=True),
                jev=FactoryJevRouter(active_gates={}, calibration_log=td / "jev.jsonl"),
                dry_run=True,
            )
            seen_timeouts: list[float] = []

            def fake_probe(**kwargs):
                seen_timeouts.append(float(kwargs.get("fetch_timeout", -1.0)))
                return []

            with mock.patch.object(controller, "probe_local_repo_freshness", side_effect=fake_probe):
                ctl.sync_git_freshness_alerts(repos=[], fetch=True, auto_pull=False)
                ctl.heal_repos(repos=[], fetch=True, dry_run=True, refresh_alerts=False)

            self.assertEqual(seen_timeouts, [45.0, 45.0])

    def test_proactive_default_beads_sync_interval_is_900s(self) -> None:
        self.assertEqual(proactive.DEFAULT_BEADS_SYNC_INTERVAL_S, 900.0)
        self.assertEqual(proactive.ProactiveConfig().beads_sync_interval_s, 900.0)


def _git_cmd(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_reviewed_pr_worktree(base: Path, *, branch: str = "factory/v7o-1") -> tuple[Path, Path, str, str]:
    origin = base / "origin.git"
    seed = base / "seed"
    wt = base / "wt"

    _git_cmd(base, "init", "--bare", "-b", "main", str(origin))
    _git_cmd(base, "clone", str(origin), str(seed))
    _git_cmd(seed, "config", "user.email", "test@example.com")
    _git_cmd(seed, "config", "user.name", "Test")
    (seed / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git_cmd(seed, "add", "app.py")
    _git_cmd(seed, "commit", "-m", "initial")
    _git_cmd(seed, "push", "-u", "origin", "main")
    base_sha = _git_cmd(seed, "rev-parse", "HEAD")

    _git_cmd(base, "clone", str(origin), str(wt))
    _git_cmd(wt, "config", "user.email", "test@example.com")
    _git_cmd(wt, "config", "user.name", "Test")
    _git_cmd(wt, "checkout", "-b", branch)
    (wt / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git_cmd(wt, "add", "app.py")
    _git_cmd(wt, "commit", "-m", "feat: raise merge timeout")
    head_sha = _git_cmd(wt, "rev-parse", "HEAD")

    fdir = wt / ".factory"
    fdir.mkdir(parents=True, exist_ok=True)
    artifacts.write_json(
        fdir / "task.json",
        {
            "issue_id": "v7o-1",
            "title": "Raise merge timeout",
            "base_branch": "main",
            "branch": branch,
            "delivery_mode": "deliver",
            "repo_policy": {"delivery_style": "pr_ci"},
        },
    )
    artifacts.freeze_candidate(
        wt,
        base_sha=base_sha,
        checks=[{"command": "true", "exit_code": 0}],
        summary="ready",
    )
    cand = artifacts.read_json(fdir / "candidate.json")
    assert cand is not None
    (fdir / "review.md").write_text(
        f"VERDICT: PASS\nCANDIDATE_SHA256: {cand['candidate_sha256']}\n",
        encoding="utf-8",
    )
    return origin, wt, base_sha, head_sha


def _land_squash_commit_on_origin(base: Path, origin: Path, *, content: str, message: str) -> str:
    pusher = base / "pusher"
    if not pusher.exists():
        _git_cmd(base, "clone", str(origin), str(pusher))
        _git_cmd(pusher, "config", "user.email", "merge@example.com")
        _git_cmd(pusher, "config", "user.name", "Merge Bot")
    else:
        _git_cmd(pusher, "pull", "--ff-only", "origin", "main")
    (pusher / "app.py").write_text(content, encoding="utf-8")
    _git_cmd(pusher, "add", "app.py")
    _git_cmd(pusher, "commit", "-m", message)
    _git_cmd(pusher, "push", "origin", "main")
    return _git_cmd(pusher, "rev-parse", "HEAD")


class _MergeRecoveryClient:
    def __init__(
        self,
        *,
        head_sha: str,
        branch: str,
        merge_exc: BaseException,
        get_pull_after_merge: list[dict[str, object] | BaseException],
        closed_pulls_after_merge: list[list[dict[str, object]] | BaseException] | None = None,
        on_merge: object | None = None,
    ) -> None:
        self.head_sha = head_sha
        self.branch = branch
        self.merge_exc = merge_exc
        self.get_pull_after_merge = list(get_pull_after_merge)
        self.closed_pulls_after_merge = list(closed_pulls_after_merge or [])
        self.on_merge = on_merge
        self.merge_called = False
        self.merge_calls: list[dict[str, object]] = []
        self.get_pull_after_merge_calls = 0
        self.list_closed_after_merge_calls = 0
        self.pr_open: dict[str, object] | None = None

    def list_pulls(self, repo: str, *, state: str = "open", limit: int = 50, page: int = 1, sort: str | None = None):
        if state == "open":
            return [self.pr_open] if self.pr_open is not None else []
        if not self.merge_called:
            return []
        self.list_closed_after_merge_calls += 1
        if not self.closed_pulls_after_merge:
            return []
        idx = min(self.list_closed_after_merge_calls - 1, len(self.closed_pulls_after_merge) - 1)
        item = self.closed_pulls_after_merge[idx]
        if isinstance(item, BaseException):
            raise item
        return item

    def create_pull(self, repo: str, *, head: str, base: str, title: str, body: str):
        self.pr_open = {
            "number": 59,
            "html_url": "https://git.example/owner/repo/pulls/59",
            "title": title,
            "draft": False,
            "state": "open",
            "merged": False,
            "mergeable": True,
            "head": {"ref": head, "sha": self.head_sha},
            "base": {"ref": base},
        }
        return dict(self.pr_open)

    def get_branch_protection(self, repo: str, branch: str):
        return {"status_check_contexts": ["ci/test"]}

    def get_pull(self, repo: str, number: int):
        if not self.merge_called:
            assert self.pr_open is not None
            return dict(self.pr_open)
        self.get_pull_after_merge_calls += 1
        if not self.get_pull_after_merge:
            assert self.pr_open is not None
            return dict(self.pr_open)
        idx = min(self.get_pull_after_merge_calls - 1, len(self.get_pull_after_merge) - 1)
        item = self.get_pull_after_merge[idx]
        if isinstance(item, BaseException):
            raise item
        return item

    def get_commit_status(self, repo: str, sha: str):
        return {"state": "success", "statuses": [{"context": "ci/test", "status": "success"}]}

    def merge_pull(self, repo: str, number: int, **kwargs):
        self.merge_called = True
        self.merge_calls.append({"repo": repo, "number": number, **kwargs})
        if callable(self.on_merge):
            self.on_merge()
        raise self.merge_exc


class TestForgejoMergeTimeoutAndRecovery(unittest.TestCase):
    def test_request_timeout_default_override_and_invalid_values(self) -> None:
        seen_timeouts: list[float] = []

        def fake_req(method, url, headers, body_bytes, timeout, **kwargs):
            seen_timeouts.append(timeout)
            return {}

        client = forgejo_pr.ForgejoClient("https://git.example/api/v1", "tok", attempts=1)
        with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_req):
            client.request("GET", "repos/owner/repo/pulls?state=open")
            client.request("POST", "repos/owner/repo/pulls/1/merge", {}, timeout=123.5)

        self.assertEqual(seen_timeouts, [60.0, 123.5])

        for bad in (0.0, -5.0, math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                client.request("GET", "repos/owner/repo/pulls", timeout=bad)
            with self.assertRaises(ValueError):
                forgejo_pr.resolve_merge_timeout(bad)

    def test_merge_pull_timeout_precedence_and_non_merge_stays_60s(self) -> None:
        seen: list[tuple[str, str, float]] = []

        def fake_req(method, url, headers, body_bytes, timeout, **kwargs):
            seen.append((method, url, timeout))
            return {}

        env_clean = {k: v for k, v in os.environ.items() if k != "FACTORY_FORGEJO_MERGE_TIMEOUT"}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            client = forgejo_pr.ForgejoClient("https://git.example/api/v1", "tok", attempts=1)
            self.assertEqual(client.timeout, 60.0)
            self.assertEqual(client.merge_timeout, 180.0)
            with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_req):
                client.get_pull("owner/repo", 5)
                client.create_pull("owner/repo", head="f/a", base="main", title="t", body="b")
                client.merge_pull("owner/repo", 5, title="t", message="m", head_commit_id="abc")
                client.merge_pull("owner/repo", 5, title="t", message="m", head_commit_id="abc", timeout=300.0)

        self.assertEqual(seen[0][2], 60.0)
        self.assertEqual(seen[1][2], 60.0)
        self.assertEqual(seen[2][2], 180.0)
        self.assertEqual(seen[3][2], 300.0)

        with mock.patch.dict(os.environ, {"FACTORY_FORGEJO_MERGE_TIMEOUT": "210"}, clear=False):
            env_client = forgejo_pr.ForgejoClient("https://git.example/api/v1", "tok", attempts=1)
            self.assertEqual(env_client.merge_timeout, 210.0)
            explicit_client = forgejo_pr.ForgejoClient(
                "https://git.example/api/v1", "tok", merge_timeout=275.0, attempts=1
            )
            self.assertEqual(explicit_client.merge_timeout, 275.0)
            seen_env: list[float] = []

            def fake_req_env(method, url, headers, body_bytes, timeout, **kwargs):
                seen_env.append(timeout)
                return {}

            with mock.patch.object(forgejo_pr, "request_json_with_socks_fallback", side_effect=fake_req_env):
                env_client.merge_pull("owner/repo", 5, title="t", message="m", head_commit_id="abc")
                explicit_client.merge_pull("owner/repo", 5, title="t", message="m", head_commit_id="abc")
            self.assertEqual(seen_env, [210.0, 275.0])

        with mock.patch.dict(os.environ, {"FACTORY_FORGEJO_MERGE_TIMEOUT": "invalid"}, clear=False):
            self.assertEqual(forgejo_pr.resolve_merge_timeout(), forgejo_pr.DEFAULT_MERGE_TIMEOUT)

    def test_deliver_pr_recovers_timeout_after_land_via_delayed_get_pull(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin, wt, _, head_sha = _init_reviewed_pr_worktree(base)
            landed_holder: list[str] = []
            sleeps: list[float] = []

            def land() -> None:
                landed_holder.append(
                    _land_squash_commit_on_origin(base, origin, content="VALUE = 2\n", message="squash PR #59")
                )

            merged_pr = {
                "number": 59,
                "merged": True,
                "merge_commit_sha": "",
                "html_url": "https://git.example/owner/repo/pulls/59",
            }

            class _DelayedClient(_MergeRecoveryClient):
                def get_pull(self, repo: str, number: int):
                    if self.merge_called and self.get_pull_after_merge_calls == 1:
                        merged_pr["merge_commit_sha"] = landed_holder[0]
                    return super().get_pull(repo, number)

                def list_pulls(self, repo: str, *, state: str = "open", limit: int = 50, page: int = 1, sort: str | None = None):
                    if state == "closed" and self.merge_called:
                        return []
                    return super().list_pulls(repo, state=state, limit=limit, page=page, sort=sort)

            client = _DelayedClient(
                head_sha=head_sha,
                branch="factory/v7o-1",
                merge_exc=forgejo_pr.ForgejoAPIError("POST", "repos/owner/repo/pulls/59/merge", None, "timed out"),
                get_pull_after_merge=[
                    {"number": 59, "merged": False, "head": {"sha": head_sha}},
                    merged_pr,
                ],
                on_merge=land,
            )

            with mock.patch.object(
                forgejo_pr,
                "_find_landed_commit_on_remote",
                return_value=None,
            ):
                res = forgejo_pr.deliver_pr(
                    wt,
                    client=client,  # type: ignore[arg-type]
                    repo_slug="owner/repo",
                    merge_timeout=240.0,
                    poll_interval=15.0,
                    settle_seconds=0.0,
                    sleep_fn=sleeps.append,
                    use_ci_bridge=False,
                    log_fn=lambda _m: None,
                )

            self.assertEqual(res["status"], "delivered")
            self.assertTrue(res["remote_verified"])
            self.assertEqual(res["merge_commit_sha"], landed_holder[0])
            self.assertEqual(client.merge_calls[0]["timeout"], 240.0)
            self.assertEqual(sleeps, [forgejo_pr.DEFAULT_MERGE_RECOVERY_DELAY])

    def test_deliver_pr_recovers_timeout_after_land_via_find_merged_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin, wt, _, head_sha = _init_reviewed_pr_worktree(base)
            landed_holder: list[str] = []

            def land() -> None:
                landed_holder.append(
                    _land_squash_commit_on_origin(base, origin, content="VALUE = 2\n", message="squash PR #59")
                )

            closed_doc = {
                "number": 59,
                "merged": True,
                "merge_commit_sha": "",
                "html_url": "https://git.example/owner/repo/pulls/59",
                "head": {"ref": "factory/v7o-1", "sha": head_sha},
                "base": {"ref": "main"},
            }

            def land_and_populate() -> None:
                land()
                closed_doc["merge_commit_sha"] = landed_holder[0]

            client = _MergeRecoveryClient(
                head_sha=head_sha,
                branch="factory/v7o-1",
                merge_exc=TimeoutError("read timed out"),
                get_pull_after_merge=[
                    forgejo_pr.ForgejoAPIError("GET", "repos/owner/repo/pulls/59", 503, "busy"),
                ],
                closed_pulls_after_merge=[[closed_doc]],
                on_merge=land_and_populate,
            )

            res = forgejo_pr.deliver_pr(
                wt,
                client=client,  # type: ignore[arg-type]
                repo_slug="owner/repo",
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                use_ci_bridge=False,
                log_fn=lambda _m: None,
            )

            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["merge_commit_sha"], landed_holder[0])
            self.assertNotIn("timeout", client.merge_calls[0])

    def test_deliver_pr_recovers_timeout_after_land_via_git_fetch_tree_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            origin, wt, _, head_sha = _init_reviewed_pr_worktree(base)
            landed_holder: list[str] = []

            def land() -> None:
                landed_holder.append(
                    _land_squash_commit_on_origin(base, origin, content="VALUE = 2\n", message="squash PR #59")
                )

            client = _MergeRecoveryClient(
                head_sha=head_sha,
                branch="factory/v7o-1",
                merge_exc=forgejo_pr.ForgejoAPIError("POST", "repos/owner/repo/pulls/59/merge", 504, "gateway timeout"),
                get_pull_after_merge=[
                    forgejo_pr.ForgejoAPIError("GET", "repos/owner/repo/pulls/59", 504, "gateway timeout"),
                ],
                closed_pulls_after_merge=[
                    forgejo_pr.ForgejoAPIError("GET", "repos/owner/repo/pulls", 504, "gateway timeout"),
                ],
                on_merge=land,
            )

            res = forgejo_pr.deliver_pr(
                wt,
                client=client,  # type: ignore[arg-type]
                repo_slug="owner/repo",
                settle_seconds=0.0,
                sleep_fn=lambda _s: None,
                use_ci_bridge=False,
                log_fn=lambda _m: None,
            )

            self.assertEqual(res["status"], "delivered")
            self.assertTrue(res["remote_verified"])
            self.assertEqual(res["commit_sha"], landed_holder[0])
            self.assertEqual(res["merge_commit_sha"], landed_holder[0])

    def test_deliver_pr_timeout_does_not_false_recover_on_unrelated_commit_or_no_land(self) -> None:
        for land_unrelated in (False, True):
            with self.subTest(land_unrelated=land_unrelated):
                with tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    origin, wt, _, head_sha = _init_reviewed_pr_worktree(base)

                    def maybe_land_unrelated() -> None:
                        if land_unrelated:
                            _land_squash_commit_on_origin(
                                base,
                                origin,
                                content="VALUE = 999\n",
                                message="unrelated concurrent commit",
                            )

                    sleeps: list[float] = []
                    client = _MergeRecoveryClient(
                        head_sha=head_sha,
                        branch="factory/v7o-1",
                        merge_exc=forgejo_pr.ForgejoAPIError(
                            "POST",
                            "repos/owner/repo/pulls/59/merge",
                            None,
                            "timed out",
                        ),
                        get_pull_after_merge=[
                            {"number": 59, "merged": False, "head": {"sha": head_sha}},
                        ],
                        closed_pulls_after_merge=[[]],
                        on_merge=maybe_land_unrelated,
                    )

                    with self.assertRaises(forgejo_pr.ForgejoAPIError) as ctx:
                        forgejo_pr.deliver_pr(
                            wt,
                            client=client,  # type: ignore[arg-type]
                            repo_slug="owner/repo",
                            settle_seconds=0.0,
                            sleep_fn=sleeps.append,
                            use_ci_bridge=False,
                            log_fn=lambda _m: None,
                        )

                    self.assertIn("timed out", str(ctx.exception))
                    self.assertEqual(
                        len(sleeps),
                        forgejo_pr.DEFAULT_MERGE_RECOVERY_ATTEMPTS - 1,
                    )
                    delivery = artifacts.read_json(wt / ".factory" / "delivery.json")
                    self.assertIsNotNone(delivery)
                    assert delivery is not None
                    self.assertNotEqual(delivery.get("status"), "delivered")

    def test_deliver_pr_non_transport_409_checks_get_pull_once_and_reraises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _, wt, _, head_sha = _init_reviewed_pr_worktree(base)
            sleeps: list[float] = []
            client = _MergeRecoveryClient(
                head_sha=head_sha,
                branch="factory/v7o-1",
                merge_exc=forgejo_pr.ForgejoAPIError("POST", "repos/owner/repo/pulls/59/merge", 409, "conflict"),
                get_pull_after_merge=[
                    {"number": 59, "merged": False, "head": {"sha": head_sha}},
                ],
            )

            with self.assertRaises(forgejo_pr.ForgejoAPIError) as ctx:
                forgejo_pr.deliver_pr(
                    wt,
                    client=client,  # type: ignore[arg-type]
                    repo_slug="owner/repo",
                    settle_seconds=0.0,
                    sleep_fn=sleeps.append,
                    use_ci_bridge=False,
                    log_fn=lambda _m: None,
                )

            self.assertEqual(ctx.exception.status, 409)
            self.assertEqual(client.get_pull_after_merge_calls, 1)
            self.assertEqual(client.list_closed_after_merge_calls, 0)
            self.assertEqual(sleeps, [])

    def test_factory_ctl_deliver_pr_merge_timeout_flag(self) -> None:
        ctl_path = DOTFILES_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
        spec = spec_from_loader(
            "factory_ctl_dpr_timeout_mod",
            SourceFileLoader("factory_ctl_dpr_timeout_mod", str(ctl_path)),
        )
        assert spec is not None and spec.loader is not None
        ctl_mod = module_from_spec(spec)
        spec.loader.exec_module(ctl_mod)

        seen_kwargs: list[dict[str, object]] = []

        def fake_deliver_pr(worktree, **kwargs):
            seen_kwargs.append(dict(kwargs))
            return {"status": "delivered"}

        with mock.patch.object(ctl_mod, "deliver_pr", side_effect=fake_deliver_pr):
            with mock.patch("sys.stdout", new=io.StringIO()):
                rc1 = ctl_mod.main(["--dry-run", "deliver-pr", "."])
                rc2 = ctl_mod.main(["--dry-run", "deliver-pr", ".", "--merge-timeout", "240"])

        self.assertEqual((rc1, rc2), (0, 0))
        self.assertIsNone(seen_kwargs[0]["merge_timeout"])
        self.assertEqual(seen_kwargs[1]["merge_timeout"], 240.0)


if __name__ == "__main__":
    unittest.main()
