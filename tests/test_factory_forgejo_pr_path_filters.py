"""Unit and integration tests for path-filtered PR workflow evaluation in deliver-pr."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib import forgejo_pr  # noqa: E402
from lib.artifacts import factory_dir, freeze_candidate, read_json, write_json  # noqa: E402
from lib.forgejo_pr import (  # noqa: E402
    _compile_filter_rules,
    _compile_workflow_glob,
    _expand_braces,
    _matches_path_filter,
    deliver_pr,
    evaluate_workflow_path_filters,
)

PORTALS_ENCODER_WORKFLOW = """name: encoder-image
on:
  push:
    branches:
      - main
    paths:
      - 'scripts/**'
      - '.forgejo/workflows/encoder-image.yml'
  pull_request:
    paths:
      - 'scripts/**'
      - '.forgejo/workflows/encoder-image.yml'
  workflow_dispatch:
"""


class _StubForgejoClient:
    def __init__(self, *, origin_git_dir: Path, base_repo: Path) -> None:
        self.origin_git_dir = origin_git_dir
        self.base_repo = base_repo
        self.pulls: dict[int, dict[str, Any]] = {}
        self.next_pr = 7
        self.status_queue: list[dict[str, Any]] = []
        self.branch_protection: dict[str, Any] | None = None
        self.merge_calls: list[dict[str, Any]] = []
        self.create_calls: list[dict[str, Any]] = []

    def list_pulls(
        self,
        repo: str,
        *,
        state: str = "open",
        limit: int = 50,
        page: int = 1,
        sort: str | None = None,
    ) -> list[dict[str, Any]]:
        return [dict(p) for p in self.pulls.values() if p.get("state") == state]

    def get_pull(self, repo: str, number: int) -> dict[str, Any]:
        pr = dict(self.pulls[number])
        if pr.get("state") == "open":
            head = dict(pr.get("head") or {})
            ref = str(head.get("ref") or "")
            if ref:
                proc = subprocess.run(
                    ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{ref}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    head["sha"] = proc.stdout.strip()
                    pr["head"] = head
        return pr

    def create_pull(self, repo: str, *, head: str, base: str, title: str, body: str) -> dict[str, Any]:
        self.create_calls.append({"repo": repo, "head": head, "base": base, "title": title, "body": body})
        head_sha = subprocess.check_output(
            ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{head}"],
            text=True,
        ).strip()
        num = self.next_pr
        self.next_pr += 1
        pr = {
            "number": num,
            "state": "open",
            "draft": False,
            "merged": False,
            "mergeable": True,
            "title": title,
            "body": body,
            "html_url": f"https://git.butakov.su/{repo}/pulls/{num}",
            "head": {"ref": head, "sha": head_sha},
            "base": {"ref": base},
            "merge_commit_sha": "",
        }
        self.pulls[num] = pr
        return dict(pr)

    def merge_pull(
        self,
        repo: str,
        number: int,
        *,
        title: str,
        message: str,
        head_commit_id: str,
        delete_branch_after_merge: bool = True,
    ) -> dict[str, Any]:
        self.merge_calls.append(
            {
                "repo": repo,
                "number": number,
                "title": title,
                "head_commit_id": head_commit_id,
                "delete_branch_after_merge": delete_branch_after_merge,
            }
        )
        pr = self.pulls[number]
        base_branch = pr["base"]["ref"]
        head_branch = pr["head"]["ref"]
        subprocess.run(["git", "fetch", "origin"], cwd=str(self.base_repo), check=True, capture_output=True)
        subprocess.run(["git", "checkout", base_branch], cwd=str(self.base_repo), check=True, capture_output=True)
        subprocess.run(
            ["git", "merge", "--squash", f"origin/{head_branch}"],
            cwd=str(self.base_repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "commit", "-m", title],
            cwd=str(self.base_repo),
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "push", "origin", base_branch],
            cwd=str(self.base_repo),
            check=True,
            capture_output=True,
        )
        merge_sha = subprocess.check_output(
            ["git", "--git-dir", str(self.origin_git_dir), "rev-parse", f"refs/heads/{base_branch}"],
            text=True,
        ).strip()
        if delete_branch_after_merge:
            subprocess.run(
                ["git", "--git-dir", str(self.origin_git_dir), "update-ref", "-d", f"refs/heads/{head_branch}"],
                check=True,
                capture_output=True,
            )
        pr["merged"] = True
        pr["state"] = "closed"
        pr["merge_commit_sha"] = merge_sha
        return {"merged": True, "sha": merge_sha}

    def get_branch_protection(self, repo: str, branch: str) -> dict[str, Any] | None:
        return dict(self.branch_protection) if self.branch_protection else None

    def get_commit_status(self, repo: str, sha: str) -> dict[str, Any]:
        if len(self.status_queue) > 1:
            return self.status_queue.pop(0)
        return self.status_queue[0] if self.status_queue else {"state": "", "statuses": []}


def _write_workflow(root: Path, rel_path: str, content: str) -> Path:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestWorkflowGlobHelpers(unittest.TestCase):
    def test_glob_boundaries_and_constructs(self) -> None:
        rx_root_md = _compile_workflow_glob("*.md")
        self.assertIsNotNone(rx_root_md.match("README.md"))
        self.assertIsNone(rx_root_md.match("docs/README.md"))

        rx_any_md = _compile_workflow_glob("**/*.md")
        self.assertIsNotNone(rx_any_md.match("README.md"))
        self.assertIsNotNone(rx_any_md.match("docs/README.md"))
        self.assertIsNotNone(rx_any_md.match("docs/a/b.md"))

        rx_foo = _compile_workflow_glob("**/foo.py")
        self.assertIsNotNone(rx_foo.match("foo.py"))
        self.assertIsNotNone(rx_foo.match("a/foo.py"))
        self.assertIsNotNone(rx_foo.match("a/b/foo.py"))
        self.assertIsNone(rx_foo.match("barfoo.py"))

        rx_mid = _compile_workflow_glob("a/**/b.py")
        self.assertIsNotNone(rx_mid.match("a/b.py"))
        self.assertIsNotNone(rx_mid.match("a/x/b.py"))
        self.assertIsNotNone(rx_mid.match("a/x/y/b.py"))
        self.assertIsNone(rx_mid.match("ab.py"))
        self.assertIsNone(rx_mid.match("ax/b.py"))

        rx_q = _compile_workflow_glob("dir/?.txt")
        self.assertIsNotNone(rx_q.match("dir/a.txt"))
        self.assertIsNone(rx_q.match("dir//.txt"))
        self.assertIsNone(rx_q.match("dir/ab.txt"))

        rx_cls = _compile_workflow_glob("dir/[a-z].txt")
        self.assertIsNotNone(rx_cls.match("dir/m.txt"))
        self.assertIsNone(rx_cls.match("dir/1.txt"))
        self.assertIsNone(rx_cls.match("dir//.txt"))

        rx_neg_cls = _compile_workflow_glob("dir/[!a]b")
        self.assertIsNotNone(rx_neg_cls.match("dir/xb"))
        self.assertIsNone(rx_neg_cls.match("dir/ab"))
        self.assertIsNone(rx_neg_cls.match("dir//b"))

        rx_leading_bracket = _compile_workflow_glob("dir/[]a].txt")
        self.assertIsNotNone(rx_leading_bracket.match("dir/].txt"))
        self.assertIsNotNone(rx_leading_bracket.match("dir/a.txt"))

        rx_brace = _compile_workflow_glob("src/**/*.{js,ts}")
        self.assertIsNotNone(rx_brace.match("src/index.js"))
        self.assertIsNotNone(rx_brace.match("src/a/b/app.ts"))
        self.assertIsNone(rx_brace.match("src/a/b/app.py"))

        rx_plus = _compile_workflow_glob("dir/a+b.txt")
        self.assertIsNotNone(rx_plus.match("dir/a+b.txt"))
        self.assertIsNone(rx_plus.match("dir/aaab.txt"))

        rx_dot_slash = _compile_workflow_glob("./scripts/**")
        self.assertIsNotNone(rx_dot_slash.match("scripts/a.sh"))
        self.assertIsNotNone(rx_dot_slash.match("scripts/sub/b.sh"))
        self.assertIsNone(rx_dot_slash.match("scripts"))

        rx_trailing = _compile_workflow_glob("scripts/**")
        self.assertIsNotNone(rx_trailing.match("scripts/a.sh"))
        self.assertIsNone(rx_trailing.match("scripts"))
        self.assertIsNone(rx_trailing.match("scripts2/a.sh"))

        rx_brace_in_cls = _compile_workflow_glob("scripts/[{a,b}]")
        self.assertIsNotNone(rx_brace_in_cls.match("scripts/{"))
        self.assertIsNotNone(rx_brace_in_cls.match("scripts/a"))
        self.assertIsNotNone(rx_brace_in_cls.match("scripts/}"))
        self.assertIsNone(rx_brace_in_cls.match("scripts/x"))
        self.assertIsNone(rx_brace_in_cls.match("scripts//"))

    def test_unsupported_glob_syntax_raises(self) -> None:
        bad_patterns = [
            "",
            "   ",
            "a\x00b",
            "a\nb",
            "a\rb",
            "scripts\\build.sh",
            "/scripts/**",
            "scripts/",
            "scripts/../docs/a.md",
            "../a.md",
            "scripts/***",
            "@(a|b).js",
            "+(a|b).js",
            "*(a|b).js",
            "?(a|b).js",
            "!(a|b).js",
            "scripts/!(a|b).sh",
            "{a,b",
            "a,b}",
            "{a,{b,c}}",
            "{}",
            "{a,}",
            "{,b}",
            "scripts/[abc",
            "scripts/[]",
            "scripts/[!]",
            "scripts/[[:alpha:]]",
            "scripts/{[a-z],foo}",
            "scripts/a//b",
            "scripts/./b",
        ]
        for pat in bad_patterns:
            with self.subTest(pattern=pat):
                with self.assertRaises(ValueError):
                    _compile_workflow_glob(pat)

    def test_brace_expansion_cap(self) -> None:
        with self.assertRaises(ValueError):
            _expand_braces("{a,b,c}{d,e,f}{g,h,i}{j,k,l}", max_expansions=64)

    def test_filter_rule_validation_and_negation_precedence(self) -> None:
        for bad in (None, [], {}, True, 42, "", "   ", ["!docs/**"], ["docs/**", "!!docs/a"], ["docs/**", True], ["!(a|b)"], ["!   "]):
            with self.subTest(raw=bad):
                with self.assertRaises(ValueError):
                    _compile_filter_rules(bad)

        single_rules = _compile_filter_rules("scripts/**")
        self.assertTrue(_matches_path_filter(["scripts/a.sh"], mode="paths", rules=single_rules))
        self.assertFalse(_matches_path_filter(["docs/a.md"], mode="paths", rules=single_rules))

        paths_rules = _compile_filter_rules(["sub/**", "!sub/docs/**", "sub/docs/keep.md"])
        self.assertTrue(_matches_path_filter(["sub/app.py"], mode="paths", rules=paths_rules))
        self.assertFalse(_matches_path_filter(["sub/docs/readme.md"], mode="paths", rules=paths_rules))
        self.assertTrue(_matches_path_filter(["sub/docs/keep.md"], mode="paths", rules=paths_rules))

        ignore_rules = _compile_filter_rules(["docs/**", "!docs/important.md"])
        self.assertFalse(_matches_path_filter(["docs/readme.md"], mode="paths-ignore", rules=ignore_rules))
        self.assertTrue(_matches_path_filter(["docs/important.md"], mode="paths-ignore", rules=ignore_rules))
        self.assertTrue(_matches_path_filter(["docs/readme.md", "src/app.py"], mode="paths-ignore", rules=ignore_rules))


class TestEvaluateWorkflowPathFilters(unittest.TestCase):
    def test_portals_encoder_workflow_skip_and_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/encoder-image.yml", PORTALS_ENCODER_WORKFLOW)

            res_docs = evaluate_workflow_path_filters(wt, ["README.md", "docs/notes.md"])
            self.assertTrue(res_docs["skip"])
            self.assertEqual(res_docs["reason"], "no_pr_workflow_matched")
            self.assertEqual(res_docs["pr_workflows"], [".forgejo/workflows/encoder-image.yml"])
            self.assertEqual(res_docs["matched_workflows"], [])
            self.assertEqual(res_docs["changed_files_count"], 2)

            res_script = evaluate_workflow_path_filters(wt, ["scripts/sub/a.sh"])
            self.assertFalse(res_script["skip"])
            self.assertEqual(res_script["reason"], "workflow_matched")
            self.assertEqual(res_script["matched_workflows"], [".forgejo/workflows/encoder-image.yml"])

            res_wf = evaluate_workflow_path_filters(wt, [".forgejo/workflows/encoder-image.yml"])
            self.assertFalse(res_wf["skip"])
            self.assertEqual(res_wf["reason"], "workflow_matched")

    def test_paths_ignore_star_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(
                wt,
                ".forgejo/workflows/ci.yml",
                "name: CI\non:\n  pull_request:\n    paths-ignore:\n      - '*.md'\n",
            )
            res_root = evaluate_workflow_path_filters(wt, ["README.md"])
            self.assertTrue(res_root["skip"])

            res_nested = evaluate_workflow_path_filters(wt, ["docs/README.md"])
            self.assertFalse(res_nested["skip"])
            self.assertEqual(res_nested["reason"], "workflow_matched")

            _write_workflow(
                wt,
                ".forgejo/workflows/ci.yml",
                "name: CI\non:\n  pull_request:\n    paths-ignore:\n      - '**/*.md'\n",
            )
            res_both = evaluate_workflow_path_filters(wt, ["README.md", "docs/a/b.md"])
            self.assertTrue(res_both["skip"])

            res_mixed = evaluate_workflow_path_filters(wt, ["docs/a/b.md", "src/app.py"])
            self.assertFalse(res_mixed["skip"])
            self.assertEqual(res_mixed["reason"], "workflow_matched")

    def test_yaml_on_key_variants_and_parse_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(
                wt,
                ".forgejo/workflows/quoted.yml",
                "name: Quoted\n'on':\n  pull_request:\n    paths: ['scripts/**']\n",
            )
            self.assertTrue(evaluate_workflow_path_filters(wt, ["docs/a.md"])["skip"])

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(
                wt,
                ".forgejo/workflows/ambiguous.yml",
                "on:\n  pull_request:\n    paths: ['scripts/**']\n'on':\n  push:\n",
            )
            res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
            self.assertFalse(res["skip"])
            self.assertEqual(res["reason"], "ambiguous_on_key")

        fail_cases = [
            ("missing_on.yml", "name: MissingOn\njobs: {}\n", "missing_on_key"),
            ("bad_yaml.yml", "on: [unclosed\n", "yaml_parse_error"),
            ("scalar.yml", "just a string\n", "yaml_parse_error"),
            ("str_pr.yml", "on: pull_request\n", "unfiltered_pr_workflow"),
            ("list_pr.yml", "on: [push, pull_request]\n", "unfiltered_pr_workflow"),
            ("list_bad.yml", "on: [push, 123]\n", "invalid_on_value"),
            ("bad_on_type.yml", "on: 42\n", "invalid_on_value"),
            ("null_pr.yml", "on:\n  pull_request:\n", "missing_path_filter"),
            ("non_dict_pr.yml", "on:\n  pull_request: [opened]\n", "invalid_on_value"),
            ("branches_only.yml", "on:\n  pull_request:\n    branches: [main]\n", "missing_path_filter"),
            (
                "both_filters.yml",
                "on:\n  pull_request:\n    paths: ['a/**']\n    paths-ignore: ['b/**']\n",
                "both_paths_and_paths_ignore",
            ),
            ("empty_paths.yml", "on:\n  pull_request:\n    paths: []\n", "invalid_path_pattern"),
            ("bool_item.yml", "on:\n  pull_request:\n    paths: [on, off]\n", "invalid_path_pattern"),
            ("unknown_key.yml", "on:\n  pull_request:\n    paths: ['a/**']\n    weird: true\n", "unsupported_pr_trigger_key"),
            ("neg_only.yml", "on:\n  pull_request:\n    paths: ['!docs/**']\n", "invalid_path_pattern"),
        ]
        for fname, content, expected_reason in fail_cases:
            with self.subTest(case=fname):
                with tempfile.TemporaryDirectory() as td:
                    wt = Path(td)
                    _write_workflow(wt, f".forgejo/workflows/{fname}", content)
                    res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
                    self.assertFalse(res["skip"])
                    self.assertEqual(res["reason"], expected_reason)

    def test_multi_workflow_and_lifecycle_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/pr.yml", PORTALS_ENCODER_WORKFLOW)
            _write_workflow(wt, ".forgejo/workflows/push.yml", "on:\n  push:\n    branches: [main]\n")
            _write_workflow(wt, ".github/workflows/dispatch.yaml", "on: workflow_dispatch\n")
            self.assertTrue(evaluate_workflow_path_filters(wt, ["docs/a.md"])["skip"])

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/a.yml", PORTALS_ENCODER_WORKFLOW)
            _write_workflow(wt, ".github/workflows/b.yml", "on:\n  pull_request:\n    branches: [main]\n")
            res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
            self.assertFalse(res["skip"])
            self.assertEqual(res["reason"], "missing_path_filter")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/a.yml", PORTALS_ENCODER_WORKFLOW)
            _write_workflow(wt, ".gitea/workflows/broken.yml", "on: [broken\n")
            res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
            self.assertFalse(res["skip"])
            self.assertEqual(res["reason"], "yaml_parse_error")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/push.yml", "on: push\n")
            res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
            self.assertFalse(res["skip"])
            self.assertEqual(res["reason"], "no_pr_workflows_found")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(
                wt,
                ".forgejo/workflows/prt.yml",
                "on:\n  pull_request_target:\n    paths: ['scripts/**']\n",
            )
            self.assertTrue(evaluate_workflow_path_filters(wt, ["docs/a.md"])["skip"])
            res_mod = evaluate_workflow_path_filters(wt, [".forgejo/workflows/prt.yml"])
            self.assertFalse(res_mod["skip"])
            self.assertEqual(res_mod["reason"], "pull_request_target_modified_in_pr")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/a.yml", PORTALS_ENCODER_WORKFLOW)
            res_del = evaluate_workflow_path_filters(wt, [".forgejo/workflows/deleted.yml"])
            self.assertFalse(res_del["skip"])
            self.assertEqual(res_del["reason"], "workflow_deleted_in_pr")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/a.yml", PORTALS_ENCODER_WORKFLOW)
            self.assertEqual(evaluate_workflow_path_filters(wt, [])["reason"], "no_changed_files")
            for bad_file in ("", "/etc/passwd", "../a.md", "docs/\x00a.md", "docs/a\nb.md"):
                self.assertEqual(evaluate_workflow_path_filters(wt, [bad_file])["reason"], "invalid_changed_file")

        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_workflow(wt, ".forgejo/workflows/a.yml", PORTALS_ENCODER_WORKFLOW)
            with mock.patch.object(forgejo_pr, "yaml", None):
                res = evaluate_workflow_path_filters(wt, ["docs/a.md"])
            self.assertFalse(res["skip"])
            self.assertEqual(res["reason"], "pyyaml_unavailable")


class TestDeliverPRPathFilters(unittest.TestCase):
    def _setup_repo_and_lane(
        self,
        base: Path,
        workflows: dict[str, str],
        initial_files: dict[str, str] | None = None,
        delivery_mode: str = "deliver",
    ) -> tuple[Path, Path, Path, str]:
        origin = base / "origin.git"
        repo = base / "portals"
        wt = base / "wt-lane"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)

        for rel, content in workflows.items():
            _write_workflow(repo, rel, content)
        for rel, content in (initial_files or {"README.md": "hello\n", "scripts/build.sh": "#!/bin/sh\necho ok\n"}).items():
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "remote", "add", "origin", str(origin)], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(repo), check=True, capture_output=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo), text=True).strip()

        branch = "factory/portals-docs"
        subprocess.run(["git", "worktree", "add", "-b", branch, str(wt), base_sha], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(wt), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(wt), check=True, capture_output=True)

        write_json(
            factory_dir(wt) / "task.json",
            {
                "issue_id": "portals-1",
                "title": "Docs update",
                "base_branch": "main",
                "base_sha": base_sha,
                "branch": branch,
                "delivery_mode": delivery_mode,
                "repo_name": "portals",
                "repo_root": str(repo),
                "repo_policy": {
                    "delivery_style": "pr_ci",
                    "default_branch": "main",
                },
            },
        )
        return origin, repo, wt, base_sha

    def _freeze_and_pass(self, wt: Path, base_sha: str) -> str:
        frozen = freeze_candidate(wt, base_sha, checks=[{"command": "true", "exit_code": 0}])
        cand_sha = frozen["candidate_sha256"]
        (factory_dir(wt) / "review.md").write_text(
            f"candidate_sha256: {cand_sha}\nVERDICT: PASS\n",
            encoding="utf-8",
        )
        return cand_sha

    def _clock(self) -> tuple[Any, Any]:
        box = [0.0]

        def clock() -> float:
            return box[0]

        def sleep_fn(sec: float) -> None:
            box[0] += sec

        return clock, sleep_fn

    def test_docs_only_pr_skips_missing_ci_and_merges(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pf-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(
                Path(td),
                {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
            )
            (wt / "README.md").write_text("updated docs\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "docs: update README"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "", "statuses": []}]
            clock, sleep_fn = self._clock()

            res = deliver_pr(
                wt,
                client=client,
                repo_slug="nevalions/portals",
                appear_timeout=10.0,
                poll_interval=5.0,
                clock=clock,
                sleep_fn=sleep_fn,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["ci_state"], "skipped_path_filter")
            self.assertEqual(
                res["ci_path_filter_skip"],
                {
                    "reason": "no_pr_workflow_matched",
                    "pr_workflows": [".forgejo/workflows/encoder-image.yml"],
                    "changed_files_count": 1,
                },
            )
            self.assertEqual(len(client.merge_calls), 1)
            delivery_doc = read_json(factory_dir(wt) / "delivery.json")
            self.assertEqual(delivery_doc["ci_state"], "skipped_path_filter")
            self.assertEqual(delivery_doc["status"], "delivered")

            origin_readme = subprocess.check_output(
                ["git", "--git-dir", str(origin), "show", "main:README.md"],
                text=True,
            )
            self.assertEqual(origin_readme, "updated docs\n")

    def test_matching_file_and_rename_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pf-match-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(
                Path(td),
                {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
            )
            (wt / "scripts" / "build.sh").write_text("#!/bin/sh\necho changed\n", encoding="utf-8")
            subprocess.run(["git", "add", "scripts/build.sh"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "fix: script"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "", "statuses": []}]
            clock, sleep_fn = self._clock()
            with self.assertRaisesRegex(RuntimeError, r"No CI statuses appeared.*workflow_matched"):
                deliver_pr(
                    wt,
                    client=client,
                    repo_slug="nevalions/portals",
                    appear_timeout=10.0,
                    poll_interval=5.0,
                    clock=clock,
                    sleep_fn=sleep_fn,
                    log_fn=lambda _m: None,
                )
            self.assertEqual(len(client.merge_calls), 0)
            doc = read_json(factory_dir(wt) / "delivery.json")
            self.assertEqual(doc["status"], "ci_timeout")
            self.assertEqual(doc["ci_state"], "missing")
            self.assertEqual(doc["ci_path_filter_reason"], "workflow_matched")

        with tempfile.TemporaryDirectory(prefix="factory-pf-rename-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(
                Path(td),
                {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
            )
            (wt / "docs").mkdir()
            subprocess.run(["git", "mv", "scripts/build.sh", "docs/moved.md"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "refactor: move script"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "", "statuses": []}]
            clock, sleep_fn = self._clock()
            with self.assertRaisesRegex(RuntimeError, r"No CI statuses appeared.*workflow_matched"):
                deliver_pr(
                    wt,
                    client=client,
                    repo_slug="nevalions/portals",
                    appear_timeout=10.0,
                    poll_interval=5.0,
                    clock=clock,
                    sleep_fn=sleep_fn,
                    log_fn=lambda _m: None,
                )
            self.assertEqual(len(client.merge_calls), 0)
            self.assertEqual(read_json(factory_dir(wt) / "delivery.json")["ci_path_filter_reason"], "workflow_matched")

    def test_paths_ignore_delivery_and_fail_closed(self) -> None:
        wf = "name: CI\non:\n  pull_request:\n    paths-ignore:\n      - 'docs/**'\n      - '*.md'\n"
        with tempfile.TemporaryDirectory(prefix="factory-pf-ign-ok-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(Path(td), {".forgejo/workflows/ci.yml": wf})
            (wt / "docs").mkdir()
            (wt / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "docs: add guide"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "", "statuses": []}]
            clock, sleep_fn = self._clock()
            res = deliver_pr(
                wt,
                client=client,
                repo_slug="nevalions/portals",
                appear_timeout=10.0,
                poll_interval=5.0,
                clock=clock,
                sleep_fn=sleep_fn,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res["ci_state"], "skipped_path_filter")
            self.assertEqual(len(client.merge_calls), 1)

        with tempfile.TemporaryDirectory(prefix="factory-pf-ign-fail-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(Path(td), {".forgejo/workflows/ci.yml": wf})
            (wt / "docs").mkdir()
            (wt / "docs" / "guide.md").write_text("guide\n", encoding="utf-8")
            (wt / "app.py").write_text("print(1)\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: code and docs"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [{"state": "", "statuses": []}]
            clock, sleep_fn = self._clock()
            with self.assertRaisesRegex(RuntimeError, r"workflow_matched"):
                deliver_pr(
                    wt,
                    client=client,
                    repo_slug="nevalions/portals",
                    appear_timeout=10.0,
                    poll_interval=5.0,
                    clock=clock,
                    sleep_fn=sleep_fn,
                    log_fn=lambda _m: None,
                )
            self.assertEqual(len(client.merge_calls), 0)

    def test_unfiltered_and_broken_yaml_fail_closed(self) -> None:
        for label, wf_text, expected_reason in (
            ("unfiltered", "name: CI\non:\n  pull_request:\n    branches: [main]\n", "missing_path_filter"),
            ("broken", "on: [unclosed\n", "yaml_parse_error"),
        ):
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory(prefix=f"factory-pf-{label}-") as td:
                    origin, repo, wt, base_sha = self._setup_repo_and_lane(
                        Path(td),
                        {".forgejo/workflows/ci.yml": wf_text},
                    )
                    (wt / "README.md").write_text("doc edit\n", encoding="utf-8")
                    subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "docs: edit"], cwd=str(wt), check=True, capture_output=True)
                    self._freeze_and_pass(wt, base_sha)

                    client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
                    client.status_queue = [{"state": "", "statuses": []}]
                    clock, sleep_fn = self._clock()
                    with self.assertRaisesRegex(RuntimeError, rf"No CI statuses appeared.*{expected_reason}"):
                        deliver_pr(
                            wt,
                            client=client,
                            repo_slug="nevalions/portals",
                            appear_timeout=10.0,
                            poll_interval=5.0,
                            clock=clock,
                            sleep_fn=sleep_fn,
                            log_fn=lambda _m: None,
                        )
                    doc = read_json(factory_dir(wt) / "delivery.json")
                    self.assertEqual(doc["status"], "ci_timeout")
                    self.assertEqual(doc["ci_state"], "missing")
                    self.assertEqual(doc["ci_path_filter_reason"], expected_reason)

    def test_required_checks_never_skip(self) -> None:
        for source in ("explicit", "branch_protection"):
            with self.subTest(source=source):
                with tempfile.TemporaryDirectory(prefix="factory-pf-req-") as td:
                    origin, repo, wt, base_sha = self._setup_repo_and_lane(
                        Path(td),
                        {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
                    )
                    (wt / "README.md").write_text("doc edit\n", encoding="utf-8")
                    subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "docs: edit"], cwd=str(wt), check=True, capture_output=True)
                    self._freeze_and_pass(wt, base_sha)

                    client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
                    client.status_queue = [{"state": "", "statuses": []}]
                    if source == "branch_protection":
                        client.branch_protection = {"status_check_contexts": ["ci/check"]}
                    clock, sleep_fn = self._clock()
                    with self.assertRaisesRegex(RuntimeError, r"CI timed out.*ci/check"):
                        deliver_pr(
                            wt,
                            client=client,
                            repo_slug="nevalions/portals",
                            required_checks=["ci/check"] if source == "explicit" else None,
                            appear_timeout=10.0,
                            checks_timeout=20.0,
                            poll_interval=5.0,
                            clock=clock,
                            sleep_fn=sleep_fn,
                            log_fn=lambda _m: None,
                        )
                    self.assertEqual(len(client.merge_calls), 0)
                    doc = read_json(factory_dir(wt) / "delivery.json")
                    self.assertEqual(doc["status"], "ci_timeout")
                    self.assertEqual(doc["ci_state"], "timeout")

    def test_no_merge_and_pr_mode_preserve_skip_state(self) -> None:
        for delivery_mode, no_merge, expected_status in (
            ("deliver", True, "pr_ci_passed"),
            ("pr", False, "delivered"),
        ):
            with self.subTest(mode=delivery_mode, no_merge=no_merge):
                with tempfile.TemporaryDirectory(prefix="factory-pf-nomerge-") as td:
                    origin, repo, wt, base_sha = self._setup_repo_and_lane(
                        Path(td),
                        {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
                        delivery_mode=delivery_mode,
                    )
                    (wt / "README.md").write_text("doc edit\n", encoding="utf-8")
                    subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True, capture_output=True)
                    subprocess.run(["git", "commit", "-m", "docs: edit"], cwd=str(wt), check=True, capture_output=True)
                    self._freeze_and_pass(wt, base_sha)

                    client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
                    client.status_queue = [{"state": "", "statuses": []}]
                    clock, sleep_fn = self._clock()
                    res = deliver_pr(
                        wt,
                        client=client,
                        repo_slug="nevalions/portals",
                        no_merge=no_merge,
                        appear_timeout=10.0,
                        poll_interval=5.0,
                        clock=clock,
                        sleep_fn=sleep_fn,
                        log_fn=lambda _m: None,
                    )
                    self.assertEqual(res["status"], expected_status)
                    self.assertEqual(res["ci_state"], "skipped_path_filter")
                    self.assertIn("ci_path_filter_skip", res)
                    self.assertEqual(len(client.merge_calls), 0)

    def test_real_ci_status_before_appear_timeout_takes_precedence(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-pf-realci-") as td:
            origin, repo, wt, base_sha = self._setup_repo_and_lane(
                Path(td),
                {".forgejo/workflows/encoder-image.yml": PORTALS_ENCODER_WORKFLOW},
            )
            (wt / "README.md").write_text("doc edit\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(wt), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "docs: edit"], cwd=str(wt), check=True, capture_output=True)
            self._freeze_and_pass(wt, base_sha)

            client = _StubForgejoClient(origin_git_dir=origin, base_repo=repo)
            client.status_queue = [
                {"state": "", "statuses": []},
                {
                    "state": "success",
                    "statuses": [{"context": "encoder-image / check (pull_request)", "status": "success"}],
                },
            ]
            clock, sleep_fn = self._clock()
            res = deliver_pr(
                wt,
                client=client,
                repo_slug="nevalions/portals",
                appear_timeout=30.0,
                poll_interval=5.0,
                settle_seconds=5.0,
                clock=clock,
                sleep_fn=sleep_fn,
                log_fn=lambda _m: None,
            )
            self.assertEqual(res["status"], "delivered")
            self.assertEqual(res["ci_state"], "success")
            self.assertNotIn("ci_path_filter_skip", res)
            self.assertEqual(len(client.merge_calls), 1)


if __name__ == "__main__":
    unittest.main()
