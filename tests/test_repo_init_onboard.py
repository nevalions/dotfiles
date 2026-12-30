#!/usr/bin/env python3
"""Offline unit tests for lib/repo_init_onboard.py."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
FACTORY_DIR = ROOT / "factory/.config/factory"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.repo_init_onboard import (  # noqa: E402
    DEFAULT_DOMAIN,
    DEFAULT_ONBOARD_LABELS,
    DEFAULT_ONBOARD_TARGETS,
    DEFAULT_SKIP_REPOS,
    RepoInitConfig,
    build_onboard_bead_specs,
    default_repo_init_config_path,
    find_existing_onboard_bead,
    load_repo_init_config,
    normalize_domain,
    normalize_edge_target,
    onboard_correlation_key,
    onboard_marker,
    register_repo_in_proactive,
    resolve_onboard_repo_path,
    resolve_subdomain,
    run_repo_init_onboarding,
    save_repo_init_config,
    should_auto_fleet_sync,
    should_auto_onboard,
    should_auto_register_proactive,
)


def _fake_issue(issue_id: str, title: str, *, status: str = "open", description: str = "") -> types.SimpleNamespace:
    return types.SimpleNamespace(id=issue_id, title=title, status=status, description=description)


class TestRepoInitConfig(unittest.TestCase):
    def test_defaults_when_file_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(fake_home), "XDG_CONFIG_HOME": ""}, clear=False):
                env = {"HOME": str(fake_home)}
                cfg = load_repo_init_config(env=env)
                self.assertTrue(cfg.auto_onboard)
                self.assertTrue(cfg.auto_fleet_sync)
                self.assertTrue(cfg.auto_register_proactive)
                self.assertEqual(cfg.default_domain, DEFAULT_DOMAIN)
                self.assertEqual(cfg.effective_edge_target, f"edge.{DEFAULT_DOMAIN}.")
                self.assertEqual(cfg.onboard_targets, DEFAULT_ONBOARD_TARGETS)
                self.assertEqual(cfg.skip_repos, DEFAULT_SKIP_REPOS)
                self.assertEqual(cfg.labels, DEFAULT_ONBOARD_LABELS)
                self.assertEqual(cfg.priority, 2)
                self.assertEqual(
                    default_repo_init_config_path(),
                    fake_home / ".config" / "factory" / "repo-init.json",
                )

    def test_save_load_roundtrip_and_env_overlays(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "factory" / "repo-init.json"
            original = RepoInitConfig(
                auto_onboard=True,
                default_domain="example.org",
                edge_target="proxy.example.org",
                onboard_targets=("ci-images", "kube-lvl47", "new-repo"),
                onboard_repos={"ci-images": "/tmp/custom-ci", "ansible": False},
                subdomain_overrides={"nevalions/wine-quota": "wine"},
                subdomain_strip_prefixes=("app-",),
                subdomain_strip_suffixes=("-web",),
                skip_repos=("dotfiles", "sandbox"),
                skip_name_patterns=(r"^tmp-",),
                labels=("auto-factory", "onboard"),
                priority=1,
            )
            saved = save_repo_init_config(original, cfg_path)
            self.assertEqual(saved, cfg_path)
            loaded = load_repo_init_config(cfg_path, env={})
            self.assertTrue(loaded.auto_onboard)
            self.assertEqual(loaded.default_domain, "example.org")
            self.assertEqual(loaded.effective_edge_target, "proxy.example.org.")
            self.assertEqual(loaded.onboard_targets, ("ci-images", "kube-lvl47", "new-repo"))
            self.assertEqual(loaded.onboard_repos["ci-images"], "/tmp/custom-ci")
            self.assertIs(loaded.onboard_repos["ansible"], False)
            self.assertEqual(loaded.subdomain_overrides, {"nevalions/wine-quota": "wine"})
            self.assertEqual(loaded.subdomain_strip_prefixes, ("app-",))
            self.assertEqual(loaded.subdomain_strip_suffixes, ("-web",))
            self.assertEqual(loaded.skip_repos, ("dotfiles", "sandbox"))
            self.assertEqual(loaded.skip_name_patterns, (r"^tmp-",))
            self.assertEqual(loaded.labels, ("auto-factory", "onboard"))
            self.assertEqual(loaded.priority, 1)

            overlaid = load_repo_init_config(
                cfg_path,
                env={
                    "FACTORY_REPO_INIT_AUTO_ONBOARD": "false",
                    "FACTORY_REPO_INIT_AUTO_FLEET_SYNC": "0",
                    "FACTORY_REPO_INIT_AUTO_REGISTER_PROACTIVE": "no",
                    "FACTORY_REPO_INIT_DEFAULT_DOMAIN": "alt.example.net.",
                    "FACTORY_REPO_INIT_EDGE_TARGET": "gw.alt.example.net",
                },
            )
            self.assertFalse(overlaid.auto_onboard)
            self.assertFalse(overlaid.auto_fleet_sync)
            self.assertFalse(overlaid.auto_register_proactive)
            self.assertEqual(overlaid.default_domain, "alt.example.net")
            self.assertEqual(overlaid.effective_edge_target, "gw.alt.example.net.")

    def test_onboard_repos_list_shorthand_and_flat_subdomain_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "repo-init.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "onboard_repos": ["kube-lvl47", "ci-images"],
                        "subdomain_overrides": {"my-app": "app"},
                        "subdomain_strip_prefixes": ["svc-"],
                        "subdomain_strip_suffixes": ["-api"],
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_repo_init_config(cfg_path, env={})
            self.assertEqual(cfg.onboard_targets, ("ci-images", "kube-lvl47"))
            self.assertEqual(resolve_subdomain("my-app", cfg), "app")
            self.assertEqual(resolve_subdomain("svc-billing-api", cfg), "billing")

    def test_invalid_configs_rejected(self) -> None:
        bad_payloads = (
            "not json",
            "[]",
            json.dumps({"auto_onboard": "maybe"}),
            json.dumps({"auto_fleet_sync": "maybe"}),
            json.dumps({"auto_register_proactive": 2}),
            json.dumps({"default_domain": "localhost"}),
            json.dumps({"default_domain": "bad domain.su"}),
            json.dumps({"edge_target": "-bad.butakov.su"}),
            json.dumps({"onboard_targets": ["unknown-target"]}),
            json.dumps({"onboard_repos": {"unknown": "/tmp/x"}}),
            json.dumps({"onboard_repos": {"ci-images": ""}}),
            json.dumps({"subdomain_policy": {"overrides": {"demo": "Bad_Label"}}}),
            json.dumps({"skip_name_patterns": ["[unclosed"]}),
            json.dumps({"priority": 9}),
            json.dumps({"priority": True}),
        )
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "bad.json"
            for raw in bad_payloads:
                with self.subTest(payload=raw):
                    cfg_path.write_text(raw, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_repo_init_config(cfg_path, env={})
            with self.assertRaises(ValueError):
                load_repo_init_config(Path(td) / "missing.json", env={})


class TestRepoInitPolicyHelpers(unittest.TestCase):
    def test_domain_and_edge_normalization(self) -> None:
        self.assertEqual(normalize_domain("Butakov.SU."), "butakov.su")
        self.assertEqual(normalize_edge_target("", "butakov.su"), "edge.butakov.su.")
        self.assertEqual(normalize_edge_target("EDGE.BUTAKOV.SU", "butakov.su"), "edge.butakov.su.")
        with self.assertRaises(ValueError):
            normalize_domain("singlelabel")
        with self.assertRaises(ValueError):
            normalize_edge_target("bad host.su", "butakov.su")

    def test_subdomain_resolution_and_validation(self) -> None:
        cfg = RepoInitConfig(
            subdomain_overrides={"nevalions/special-app": "special", "plain": "custom"},
            subdomain_strip_prefixes=("app-",),
            subdomain_strip_suffixes=("-service",),
        )
        self.assertEqual(resolve_subdomain("special-app", cfg, owner="nevalions"), "special")
        self.assertEqual(resolve_subdomain("plain", cfg), "custom")
        self.assertEqual(resolve_subdomain("app-billing-service", cfg), "billing")
        self.assertEqual(resolve_subdomain("My_Cool.App", cfg), "my-cool-app")
        self.assertEqual(resolve_subdomain("app-billing", cfg, explicit_subdomain="Billing2"), "billing2")
        for bad in ("", "has_underscore", "-leading", "trailing-", "a.b", "a" * 64):
            with self.subTest(subdomain=bad):
                with self.assertRaises(ValueError):
                    resolve_subdomain("demo", cfg, explicit_subdomain=bad)

    def test_should_auto_onboard_precedence(self) -> None:
        cfg = RepoInitConfig(auto_onboard=True, skip_repos=("dotfiles", "infra"), skip_name_patterns=(r"^exp-",))
        self.assertEqual(should_auto_onboard("my-app", cfg), (True, "config_auto_onboard"))
        self.assertEqual(should_auto_onboard("dotfiles", cfg), (False, "skip_repo:dotfiles"))
        self.assertEqual(should_auto_onboard("exp-thing", cfg), (False, "skip_pattern:^exp-"))
        self.assertEqual(should_auto_onboard("dotfiles", cfg, cli_override=True), (True, "cli_onboard"))
        self.assertEqual(should_auto_onboard("my-app", cfg, cli_override=False), (False, "cli_no_onboard"))

        cfg_off = RepoInitConfig(auto_onboard=False)
        self.assertEqual(should_auto_onboard("my-app", cfg_off), (False, "config_disabled"))
        self.assertEqual(should_auto_onboard("my-app", cfg_off, cli_override=True), (True, "cli_onboard"))

    def test_resolve_onboard_repo_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_home = Path(td) / "home"
            new_repo = Path(td) / "new-app"
            cfg = RepoInitConfig(onboard_repos={"ansible": "/tmp/alt-ansible", "ci-images": False})
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}, clear=False):
                self.assertIsNone(resolve_onboard_repo_path("ci-images", new_repo, cfg))
                self.assertEqual(resolve_onboard_repo_path("ansible", new_repo, cfg), Path("/tmp/alt-ansible").resolve())
                self.assertEqual(
                    resolve_onboard_repo_path("kube-lvl47", new_repo, cfg),
                    (fake_home / "code" / "kube-lvl47").resolve(),
                )
                self.assertEqual(resolve_onboard_repo_path("new-repo", new_repo, cfg), new_repo.resolve())


class TestOnboardingDedupeAndRunner(unittest.TestCase):
    def test_duplicate_detection_rules(self) -> None:
        title = "Onboard wine: add Gcore DNS CNAME wine.butakov.su -> edge.butakov.su."
        marker = onboard_marker("nevalions", "wine", "ansible")

        self.assertIsNotNone(
            find_existing_onboard_bead(
                [_fake_issue("a-1", "Different title", description=f"Marker: {marker}")],
                owner="nevalions",
                name="wine",
                target="ansible",
                title=title,
            )
        )
        self.assertIsNotNone(
            find_existing_onboard_bead(
                [_fake_issue("a-2", title.upper())],
                owner="nevalions",
                name="wine",
                target="ansible",
                title=title,
            )
        )
        self.assertIsNotNone(
            find_existing_onboard_bead(
                [_fake_issue("a-3", "Add Gcore DNS record for wine")],
                owner="nevalions",
                name="wine",
                target="ansible",
                title=title,
            )
        )
        self.assertIsNone(
            find_existing_onboard_bead(
                [_fake_issue("a-4", title, status="closed")],
                owner="nevalions",
                name="wine",
                target="ansible",
                title=title,
            )
        )
        self.assertIsNone(
            find_existing_onboard_bead(
                [_fake_issue("a-5", "Onboard wine-quota: add Gcore DNS CNAME wine-quota.butakov.su")],
                owner="nevalions",
                name="wine",
                target="ansible",
                title=title,
            )
        )

    def test_dry_run_specs_contain_invariants_and_skip_callbacks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_dir = Path(td) / "demo-app"
            cfg = RepoInitConfig()
            res = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=repo_dir,
                cfg=cfg,
                subdomain="demo",
                issue_id="nf-123",
                dry_run=True,
                list_open_fn=lambda _p: (_ for _ in ()).throw(AssertionError("must not list in dry-run")),
                create_bead_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not create in dry-run")),
            )
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["fqdn"], "demo.butakov.su")
            self.assertEqual(res["correlation_key"], onboard_correlation_key("nevalions", "demo-app"))
            self.assertEqual([t["target"] for t in res["targets"]], list(DEFAULT_ONBOARD_TARGETS))
            by_target = {t["target"]: t["description"] for t in res["targets"]}
            self.assertIn("init/repos.conf", by_target["ci-images"])
            self.assertIn("HARBOR_JOB_IMAGE", by_target["ci-images"])
            self.assertIn("zero org-level vars", by_target["ci-images"])
            self.assertIn("dns/zones.yml", by_target["ansible"])
            self.assertIn("demo.butakov.su -> edge.butakov.su.", by_target["ansible"])
            self.assertIn("harbor-rotator-repos", by_target["kube-lvl47"])
            self.assertIn("harbor/init/forgejo-repos.txt", by_target["kube-lvl47"])
            self.assertIn("64/64", by_target["kube-lvl47"])
            self.assertIn("strip-remote-headers", by_target["kube-lvl47"])
            self.assertIn("container.credentials", by_target["new-repo"])
            self.assertIn("semgrep --jobs 1", by_target["new-repo"])
            self.assertIn("packages.wolfi.dev", by_target["new-repo"])
            self.assertIn("UID 1000", by_target["new-repo"])
            self.assertIn("nf-123", by_target["ci-images"])

    def test_cross_repo_creation_order_linking_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            paths = {
                "ci-images": tmp / "ci-images",
                "ansible": tmp / "ansible",
                "kube-lvl47": tmp / "kube-lvl47",
                "new-repo": tmp / "demo-app",
            }
            store: dict[str, list[types.SimpleNamespace]] = {str(p.resolve()): [] for p in paths.values()}
            created_calls: list[tuple[str, str, str]] = []
            seq = {"n": 0}
            cfg = RepoInitConfig(
                onboard_repos={
                    "ci-images": str(paths["ci-images"]),
                    "ansible": str(paths["ansible"]),
                    "kube-lvl47": str(paths["kube-lvl47"]),
                }
            )

            def fake_list(repo_path: Path) -> tuple[list[types.SimpleNamespace], str | None]:
                return (list(store[str(repo_path.resolve())]), None)

            def fake_create(repo_path: Path, title: str, **kwargs: object) -> types.SimpleNamespace:
                seq["n"] += 1
                bid = f"b-{seq['n']}"
                desc = str(kwargs.get("description") or "")
                issue = _fake_issue(bid, title, description=desc)
                store[str(repo_path.resolve())].append(issue)
                created_calls.append((repo_path.name, bid, desc))
                return issue

            res1 = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=paths["new-repo"],
                cfg=cfg,
                subdomain="demo",
                issue_id="nf-1",
                list_open_fn=fake_list,
                create_bead_fn=fake_create,
            )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["created_count"], 4)
            self.assertEqual(res1["existing_count"], 0)
            self.assertTrue(res1["new_repo_bead_created"])
            self.assertEqual([c[0] for c in created_calls], ["ci-images", "ansible", "kube-lvl47", "demo-app"])
            self.assertIn("ci-images=b-1", created_calls[1][2])
            self.assertIn("ansible=b-2", created_calls[2][2])
            self.assertIn("kube-lvl47=b-3", created_calls[3][2])

            res2 = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=paths["new-repo"],
                cfg=cfg,
                subdomain="demo",
                issue_id="nf-1",
                list_open_fn=fake_list,
                create_bead_fn=fake_create,
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["created_count"], 0)
            self.assertEqual(res2["existing_count"], 4)
            self.assertFalse(res2["new_repo_bead_created"])
            self.assertEqual(len(created_calls), 4)

    def test_fail_closed_on_list_error_and_partial_failure_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = RepoInitConfig(
                onboard_repos={
                    "ci-images": str(tmp / "ci-images"),
                    "ansible": str(tmp / "ansible"),
                    "kube-lvl47": str(tmp / "kube-lvl47"),
                }
            )
            created_repos: list[str] = []

            def fake_list(repo_path: Path) -> tuple[list[types.SimpleNamespace], str | None]:
                if repo_path.name == "ansible":
                    return ([], "dolt database locked")
                return ([], None)

            def fake_create(repo_path: Path, title: str, **kwargs: object) -> types.SimpleNamespace:
                if repo_path.name == "kube-lvl47":
                    raise RuntimeError("permission denied")
                created_repos.append(repo_path.name)
                return _fake_issue(f"id-{repo_path.name}", title, description=str(kwargs.get("description") or ""))

            res = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=tmp / "demo-app",
                cfg=cfg,
                subdomain="demo",
                list_open_fn=fake_list,
                create_bead_fn=fake_create,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["failed_targets"], ["ansible", "kube-lvl47"])
            self.assertEqual(res["created_count"], 2)
            self.assertEqual(created_repos, ["ci-images", "demo-app"])
            self.assertTrue(res["new_repo_bead_created"])

    def test_build_onboard_bead_specs_honors_disabled_target(self) -> None:
        cfg = RepoInitConfig(onboard_repos={"ansible": False})
        specs = build_onboard_bead_specs(
            owner="nevalions",
            name="demo-app",
            repo_dir=Path("/tmp/demo-app"),
            cfg=cfg,
            subdomain="demo",
        )
        self.assertEqual([s["target"] for s in specs], ["ci-images", "kube-lvl47", "new-repo"])


class TestFleetAndProactiveRegistration(unittest.TestCase):
    def test_should_auto_helpers_precedence(self) -> None:
        cfg_on = RepoInitConfig(auto_fleet_sync=True, auto_register_proactive=True)
        self.assertEqual(should_auto_fleet_sync(cfg_on), (True, "config_auto_fleet_sync"))
        self.assertEqual(should_auto_fleet_sync(cfg_on, cli_override=False), (False, "cli_no_fleet_sync"))
        self.assertEqual(should_auto_register_proactive(cfg_on), (True, "config_auto_register_proactive"))
        self.assertEqual(
            should_auto_register_proactive(cfg_on, cli_override=False),
            (False, "cli_no_proactive_register"),
        )

        cfg_off = RepoInitConfig(auto_fleet_sync=False, auto_register_proactive=False)
        self.assertEqual(should_auto_fleet_sync(cfg_off), (False, "config_disabled"))
        self.assertEqual(should_auto_fleet_sync(cfg_off, cli_override=True), (True, "cli_fleet_sync"))
        self.assertEqual(should_auto_register_proactive(cfg_off), (False, "config_disabled"))
        self.assertEqual(
            should_auto_register_proactive(cfg_off, cli_override=True),
            (True, "cli_proactive_register"),
        )

    def test_register_repo_in_proactive_behaviors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            missing = tmp / "missing-proactive.json"
            res_missing = register_repo_in_proactive("wine-quota", config_path=missing)
            self.assertTrue(res_missing["ok"])
            self.assertEqual(res_missing["status"], "skipped_missing_config")
            self.assertFalse(missing.exists())

            cfg_allow = tmp / "proactive-allow.json"
            cfg_allow.write_text(
                json.dumps(
                    {
                        "mode": "propose_and_labeled",
                        "allow_repos": ["dotfiles"],
                        "master_allow_repos": ["kube-lvl47"],
                        "worker_auto_lanes": {"bay-claw": 3},
                        "custom_unknown_key": {"keep": True},
                    }
                ),
                encoding="utf-8",
            )
            res_dry = register_repo_in_proactive("wine-quota", config_path=cfg_allow, dry_run=True)
            self.assertTrue(res_dry["ok"])
            self.assertEqual(res_dry["status"], "would_register")
            self.assertEqual(json.loads(cfg_allow.read_text(encoding="utf-8"))["allow_repos"], ["dotfiles"])

            res_reg = register_repo_in_proactive("nevalions/wine-quota", config_path=cfg_allow)
            self.assertTrue(res_reg["ok"])
            self.assertEqual(res_reg["status"], "registered")
            self.assertTrue(res_reg["registered"])
            saved = json.loads(cfg_allow.read_text(encoding="utf-8"))
            self.assertEqual(saved["allow_repos"], ["dotfiles", "wine-quota"])
            self.assertEqual(saved["master_allow_repos"], ["kube-lvl47"])
            self.assertEqual(saved["worker_auto_lanes"], {"bay-claw": 3})
            self.assertEqual(saved["custom_unknown_key"], {"keep": True})

            before_mtime = cfg_allow.stat().st_mtime_ns
            res_dup = register_repo_in_proactive("wine-quota", config_path=cfg_allow)
            self.assertTrue(res_dup["ok"])
            self.assertEqual(res_dup["status"], "already_present")
            self.assertTrue(res_dup["already_present"])
            self.assertEqual(cfg_allow.stat().st_mtime_ns, before_mtime)

            cfg_auto_empty = tmp / "proactive-auto-empty.json"
            cfg_auto_empty.write_text(json.dumps({"mode": "auto_spawn", "allow_repos": []}), encoding="utf-8")
            res_auto = register_repo_in_proactive("new-app", config_path=cfg_auto_empty)
            self.assertTrue(res_auto["ok"])
            self.assertEqual(res_auto["status"], "registered")
            self.assertEqual(json.loads(cfg_auto_empty.read_text(encoding="utf-8"))["allow_repos"], ["new-app"])

            cfg_unrestricted = tmp / "proactive-unrestricted.json"
            cfg_unrestricted.write_text(
                json.dumps({"mode": "propose_and_labeled", "allow_repos": []}),
                encoding="utf-8",
            )
            res_unrest = register_repo_in_proactive("new-app", config_path=cfg_unrestricted)
            self.assertTrue(res_unrest["ok"])
            self.assertEqual(res_unrest["status"], "skipped_unrestricted")
            self.assertEqual(json.loads(cfg_unrestricted.read_text(encoding="utf-8"))["allow_repos"], [])

            cfg_disabled = tmp / "proactive-disabled.json"
            cfg_disabled.write_text(
                json.dumps({"mode": "auto_spawn", "allow_repos": ["dotfiles"], "disabled_repos": ["blocked-app"]}),
                encoding="utf-8",
            )
            res_dis = register_repo_in_proactive("blocked-app", config_path=cfg_disabled)
            self.assertTrue(res_dis["ok"])
            self.assertEqual(res_dis["status"], "skipped_disabled")
            self.assertEqual(json.loads(cfg_disabled.read_text(encoding="utf-8"))["allow_repos"], ["dotfiles"])

            cfg_bad = tmp / "proactive-bad.json"
            cfg_bad.write_text("{broken json", encoding="utf-8")
            res_bad = register_repo_in_proactive("wine-quota", config_path=cfg_bad)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["status"], "failed")
            self.assertEqual(cfg_bad.read_text(encoding="utf-8"), "{broken json")


if __name__ == "__main__":
    unittest.main()
