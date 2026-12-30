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

from lib.beads import add_bead_dependency  # noqa: E402
from lib.forgejo_pr import ForgejoAPIError  # noqa: E402
from lib.repo_init_onboard import (  # noqa: E402
    CI_GATED_LABEL,
    DEFAULT_CI_REQUIRED_SECRETS,
    DEFAULT_CI_REQUIRED_VARIABLES,
    DEFAULT_DOMAIN,
    DEFAULT_ONBOARD_LABELS,
    DEFAULT_ONBOARD_TARGETS,
    DEFAULT_SKIP_REPOS,
    RepoInitConfig,
    build_onboard_bead_specs,
    check_ci_readiness,
    default_repo_init_config_path,
    find_existing_onboard_bead,
    load_repo_init_config,
    normalize_domain,
    normalize_edge_target,
    onboard_correlation_key,
    onboard_marker,
    parse_ci_onboarding_prerequisites,
    parse_repo_slug,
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


class TestCIReadinessAndGating(unittest.TestCase):
    def test_ci_config_defaults_roundtrip_env_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "repo-init.json"
            defaults = load_repo_init_config(env={"HOME": td})
            self.assertEqual(defaults.ci_required_secrets, DEFAULT_CI_REQUIRED_SECRETS)
            self.assertEqual(defaults.ci_required_variables, DEFAULT_CI_REQUIRED_VARIABLES)
            self.assertTrue(defaults.new_repo_auto_factory)

            custom = RepoInitConfig(
                ci_required_secrets=("custom_secret", "HARBOR_PASSWORD"),
                ci_required_variables=("harbor_job_image", "CUSTOM_VAR"),
                new_repo_auto_factory=False,
            )
            save_repo_init_config(custom, cfg_path)
            loaded = load_repo_init_config(cfg_path, env={})
            self.assertEqual(loaded.ci_required_secrets, ("CUSTOM_SECRET", "HARBOR_PASSWORD"))
            self.assertEqual(loaded.ci_required_variables, ("HARBOR_JOB_IMAGE", "CUSTOM_VAR"))
            self.assertFalse(loaded.new_repo_auto_factory)

            overlaid = load_repo_init_config(
                cfg_path,
                env={"FACTORY_REPO_INIT_NEW_REPO_AUTO_FACTORY": "true"},
            )
            self.assertTrue(overlaid.new_repo_auto_factory)

            for bad in (
                {"ci_required_secrets": "HARBOR_USERNAME"},
                {"ci_required_secrets": ["1BAD"]},
                {"ci_required_variables": ["HAS-DASH"]},
                {"ci_required_variables": [123]},
                {"new_repo_auto_factory": "maybe"},
            ):
                with self.subTest(bad=bad):
                    cfg_path.write_text(json.dumps(bad), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_repo_init_config(cfg_path, env={})

    def test_parse_repo_slug_validation(self) -> None:
        self.assertEqual(parse_repo_slug("nevalions/wine-quota"), ("nevalions", "wine-quota"))
        self.assertEqual(parse_repo_slug("nevalions/wine-quota.git"), ("nevalions", "wine-quota"))
        self.assertEqual(parse_repo_slug("wine-quota", default_owner="myorg"), ("myorg", "wine-quota"))
        self.assertEqual(parse_repo_slug("wine-quota.git", default_owner="myorg"), ("myorg", "wine-quota"))
        for bad in ("", "a/b/c", "../secret", "nevalions/..", "nevalions/.git", "-bad/repo", "owner/bad space"):
            with self.subTest(slug=bad):
                with self.assertRaises(ValueError):
                    parse_repo_slug(bad)

    def test_check_ci_readiness_pagination_empty_data_and_zero_disclosure(self) -> None:
        secret_tok = "tok_super_secret_value_xyz"
        secret_val = "harbor_password_value_abc"
        var_val = "docker.butakov.su/ci/python-uv@sha256:deadbeef"
        calls: list[tuple[str, str, bool]] = []

        class FakeClient:
            def request(self, method: str, path: str, *, retry_404: bool = True, **_kw: object) -> object:
                calls.append((method, path, retry_404))
                if "/actions/secrets?page=1&limit=50" in path:
                    page = [{"name": f"DUMMY_{i}", "value": secret_val} for i in range(49)]
                    page.append({"name": "harbor_username", "value": secret_val})
                    return page
                if "/actions/secrets?page=2&limit=50" in path:
                    return [{"name": "HARBOR_PASSWORD", "value": secret_val}]
                if "/actions/variables?page=1&limit=50" in path:
                    return [
                        {"name": "HARBOR_JOB_IMAGE", "data": var_val},
                        {"name": "HARBOR_FALLBACK_IMAGE", "data": var_val},
                    ]
                raise AssertionError(f"unexpected path: {path}")

        res = check_ci_readiness("nevalions/wine-quota", cfg=RepoInitConfig(), token=secret_tok, client=FakeClient())
        self.assertTrue(res["ok"])
        self.assertTrue(res["ready"])
        self.assertEqual(res["missing"], [])
        self.assertEqual(res["present_secrets"], ["HARBOR_USERNAME", "HARBOR_PASSWORD"])
        self.assertEqual(res["present_variables"], ["HARBOR_JOB_IMAGE", "HARBOR_FALLBACK_IMAGE"])
        self.assertTrue(all(retry_404 is False for _m, _p, retry_404 in calls))
        serialized = json.dumps(res)
        self.assertNotIn(secret_tok, serialized)
        self.assertNotIn(secret_val, serialized)
        self.assertNotIn(var_val, serialized)

        res_missing = check_ci_readiness(
            "nevalions/wine-quota",
            cfg=RepoInitConfig(),
            token=secret_tok,
            list_secrets_fn=lambda _o, _n: [{"name": "HARBOR_USERNAME"}],
            list_variables_fn=lambda _o, _n: [
                {"name": "HARBOR_JOB_IMAGE", "data": var_val},
                {"name": "HARBOR_FALLBACK_IMAGE", "data": "   "},
            ],
        )
        self.assertTrue(res_missing["ok"])
        self.assertFalse(res_missing["ready"])
        self.assertEqual(res_missing["missing_secrets"], ["HARBOR_PASSWORD"])
        self.assertEqual(res_missing["missing_variables"], ["HARBOR_FALLBACK_IMAGE"])
        self.assertEqual(res_missing["missing"], ["secret:HARBOR_PASSWORD", "variable:HARBOR_FALLBACK_IMAGE"])
        self.assertNotIn(var_val, json.dumps(res_missing))

    def test_check_ci_readiness_fail_closed_errors(self) -> None:
        secret_tok = "tok_should_never_leak_987"
        for err_exc, expected_code in (
            (ForgejoAPIError("GET", "/repos/nevalions/demo/actions/secrets", 403, f"denied {secret_tok}"), "http_403"),
            (ForgejoAPIError("GET", "/repos/nevalions/demo/actions/secrets", 404, "not found"), "http_404"),
            (ForgejoAPIError("GET", "/repos/nevalions/demo/actions/secrets", 500, "boom"), "http_500"),
            (ForgejoAPIError("GET", "/repos/nevalions/demo/actions/secrets", None, f"timeout {secret_tok}"), "transport_error"),
        ):
            class FailingClient:
                def __init__(self, exc: Exception) -> None:
                    self._exc = exc

                def request(self, _m: str, path: str, *, retry_404: bool = True, **_kw: object) -> object:
                    assert retry_404 is False
                    if "secrets" in path:
                        raise self._exc
                    return [{"name": "HARBOR_JOB_IMAGE", "data": "img"}, {"name": "HARBOR_FALLBACK_IMAGE", "data": "img"}]

            with self.subTest(expected_code=expected_code):
                res = check_ci_readiness(
                    "nevalions/demo",
                    cfg=RepoInitConfig(),
                    token=secret_tok,
                    client=FailingClient(err_exc),
                )
                self.assertFalse(res["ok"])
                self.assertFalse(res["ready"])
                self.assertEqual(res["error_code"], expected_code)
                self.assertEqual(res["missing_secrets"], ["HARBOR_USERNAME", "HARBOR_PASSWORD"])
                self.assertNotIn(secret_tok, json.dumps(res))

        class BadPayloadClient:
            def request(self, _m: str, _p: str, **_kw: object) -> object:
                return {"not": "a list"}

        res_bad = check_ci_readiness("nevalions/demo", cfg=RepoInitConfig(), token=secret_tok, client=BadPayloadClient())
        self.assertFalse(res_bad["ok"])
        self.assertFalse(res_bad["ready"])
        self.assertEqual(res_bad["error_code"], "malformed_response")

        with tempfile.TemporaryDirectory() as td:
            clean_env = {"HOME": td, "XDG_CONFIG_HOME": td}
            with (
                mock.patch.dict(os.environ, clean_env, clear=True),
                mock.patch("lib.forgejo_pr.load_forgejo_token", side_effect=RuntimeError("no token")),
            ):
                res_tok = check_ci_readiness("nevalions/demo")
        self.assertFalse(res_tok["ok"])
        self.assertFalse(res_tok["ready"])
        self.assertEqual(res_tok["error_code"], "missing_token")

        res_slug = check_ci_readiness("../bad/slug", cfg=RepoInitConfig(), token=secret_tok)
        self.assertFalse(res_slug["ok"])
        self.assertFalse(res_slug["ready"])
        self.assertEqual(res_slug["error_code"], "invalid_repo_slug")

    def test_check_ci_readiness_loads_env_config_fails_closed_and_honors_forgejo_api(self) -> None:
        secret_tok = "tok_env_cfg_never_leak_42"
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "repo-init.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "ci_required_secrets": ["CUSTOM_SECRET"],
                        "ci_required_variables": ["CUSTOM_VAR"],
                    }
                ),
                encoding="utf-8",
            )
            env_with_cfg = {"HOME": td, "XDG_CONFIG_HOME": td, "FACTORY_REPO_INIT_CONFIG": str(cfg_path)}
            with mock.patch.dict(os.environ, env_with_cfg, clear=True):
                res_miss = check_ci_readiness(
                    "nevalions/demo",
                    token=secret_tok,
                    list_secrets_fn=lambda _o, _n: [{"name": "HARBOR_USERNAME"}, {"name": "HARBOR_PASSWORD"}],
                    list_variables_fn=lambda _o, _n: [
                        {"name": "HARBOR_JOB_IMAGE", "data": "img"},
                        {"name": "HARBOR_FALLBACK_IMAGE", "data": "img"},
                    ],
                )
                res_partial = check_ci_readiness(
                    "nevalions/demo",
                    token=secret_tok,
                    required_secrets=["HARBOR_USERNAME"],
                    list_secrets_fn=lambda _o, _n: [{"name": "HARBOR_USERNAME"}],
                    list_variables_fn=lambda _o, _n: [{"name": "HARBOR_JOB_IMAGE", "data": "img"}],
                )
                res_ok = check_ci_readiness(
                    "nevalions/demo",
                    token=secret_tok,
                    list_secrets_fn=lambda _o, _n: [{"name": "CUSTOM_SECRET"}],
                    list_variables_fn=lambda _o, _n: [{"name": "CUSTOM_VAR", "data": "img"}],
                )
            self.assertTrue(res_miss["ok"])
            self.assertFalse(res_miss["ready"])
            self.assertEqual(res_miss["missing_secrets"], ["CUSTOM_SECRET"])
            self.assertEqual(res_miss["missing_variables"], ["CUSTOM_VAR"])
            self.assertFalse(res_partial["ready"])
            self.assertEqual(res_partial["missing_secrets"], [])
            self.assertEqual(res_partial["missing_variables"], ["CUSTOM_VAR"])
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["ready"])

            cfg_path.write_text("{broken json", encoding="utf-8")
            with mock.patch.dict(os.environ, env_with_cfg, clear=True):
                res_bad_cfg = check_ci_readiness(
                    "nevalions/demo",
                    token=secret_tok,
                    list_secrets_fn=lambda _o, _n: [{"name": "HARBOR_USERNAME"}],
                    list_variables_fn=lambda _o, _n: [{"name": "HARBOR_JOB_IMAGE", "data": "img"}],
                )
            self.assertFalse(res_bad_cfg["ok"])
            self.assertFalse(res_bad_cfg["ready"])
            self.assertEqual(res_bad_cfg["error_code"], "invalid_config")
            self.assertNotIn(secret_tok, json.dumps(res_bad_cfg))

            seen_bases: list[str] = []

            class RecordingClient:
                def __init__(self, base: str, _tok: str, **_kw: object) -> None:
                    seen_bases.append(base)

                def request(self, _m: str, path: str, *, retry_404: bool = True, **_kw: object) -> object:
                    assert retry_404 is False
                    if "secrets" in path:
                        return [{"name": "HARBOR_USERNAME"}, {"name": "HARBOR_PASSWORD"}]
                    return [
                        {"name": "HARBOR_JOB_IMAGE", "data": "img"},
                        {"name": "HARBOR_FALLBACK_IMAGE", "data": "img"},
                    ]

            env_api = {
                "HOME": td,
                "XDG_CONFIG_HOME": td,
                "FORGEJO_API": "https://forgejo.internal.example/api/v1/",
            }
            with (
                mock.patch.dict(os.environ, env_api, clear=True),
                mock.patch("lib.forgejo_pr.ForgejoClient", side_effect=RecordingClient),
            ):
                res_env_api = check_ci_readiness("nevalions/demo", cfg=RepoInitConfig(), token=secret_tok)
                res_override_api = check_ci_readiness(
                    "nevalions/demo",
                    cfg=RepoInitConfig(),
                    api_base="https://override.example/api/v1/",
                    token=secret_tok,
                )
            self.assertTrue(res_env_api["ready"])
            self.assertTrue(res_override_api["ready"])
            self.assertEqual(
                seen_bases,
                ["https://forgejo.internal.example/api/v1", "https://override.example/api/v1"],
            )

    def test_parse_ci_onboarding_prerequisites(self) -> None:
        parsed_struct = parse_ci_onboarding_prerequisites(
            title="Onboard wine-quota: add Forgejo CI workflow and Wolfi Dockerfile",
            description=(
                "Marker: repo-onboard:nevalions/wine-quota:new-repo\n"
                "Blocked-By-Repos: ci-images:ci-1, kube-lvl47:k-2\n"
                "Requires-CI-Readiness: nevalions/wine-quota\n"
            ),
            labels=("auto-factory", "ci-gated"),
        )
        self.assertTrue(parsed_struct["is_ci_onboarding"])
        self.assertEqual(parsed_struct["target_repo"], "nevalions/wine-quota")
        self.assertEqual(parsed_struct["blocked_by_repos"], (("ci-images", "ci-1"), ("kube-lvl47", "k-2")))

        parsed_legacy = parse_ci_onboarding_prerequisites(
            title="Onboard demo: add Forgejo CI workflow",
            description="Upstream beads: ci-images=ci-9, ansible=an-5, kube-lvl47=k-8\n- Add .forgejo/workflows/ci.yml",
            labels=("onboarding",),
            repo="demo",
        )
        self.assertTrue(parsed_legacy["is_ci_onboarding"])
        self.assertEqual(parsed_legacy["target_repo"], "nevalions/demo")
        self.assertEqual(parsed_legacy["blocked_by_repos"], (("ci-images", "ci-9"), ("kube-lvl47", "k-8")))

        for upstream_target in ("ci-images", "ansible", "kube-lvl47"):
            upstream_parsed = parse_ci_onboarding_prerequisites(
                title=f"Onboard demo for {upstream_target}",
                description=(
                    f"Marker: repo-onboard:nevalions/demo:{upstream_target}\n"
                    "Requires-CI-Readiness: nevalions/demo\n"
                    "- Add .forgejo/workflows/ci.yml"
                ),
                labels=("onboarding", "ci-gated"),
            )
            self.assertFalse(upstream_parsed["is_ci_onboarding"])

    def test_onboarding_labels_metadata_and_intra_repo_blocks_wiring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shared_repo = tmp / "shared"
            paths = {
                "ci-images": shared_repo,
                "ansible": tmp / "ansible",
                "kube-lvl47": tmp / "kube-lvl47",
                "new-repo": shared_repo,
            }
            created_records: list[tuple[str, str, tuple[str, ...], str]] = []
            dep_calls: list[tuple[str, str, str, str]] = []
            seq = {"n": 0}
            cfg = RepoInitConfig(
                onboard_repos={
                    "ci-images": str(paths["ci-images"]),
                    "ansible": str(paths["ansible"]),
                    "kube-lvl47": str(paths["kube-lvl47"]),
                },
                new_repo_auto_factory=False,
            )

            def fake_create(repo_path: Path, title: str, **kwargs: object) -> types.SimpleNamespace:
                seq["n"] += 1
                bid = f"b-{seq['n']}"
                desc = str(kwargs.get("description") or "")
                lbls = tuple(str(x) for x in (kwargs.get("labels") or ()))
                created_records.append((repo_path.name, bid, lbls, desc))
                return _fake_issue(bid, title, description=desc)

            def fake_add_dep(repo_path: Path, issue_id: str, dep_id: str, *, dep_type: str = "blocks") -> dict[str, object]:
                dep_calls.append((repo_path.name, issue_id, dep_id, dep_type))
                return {"ok": True}

            res = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=shared_repo,
                cfg=cfg,
                subdomain="demo",
                list_open_fn=lambda _p: ([], None),
                create_bead_fn=fake_create,
                add_dep_fn=fake_add_dep,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(dep_calls, [("shared", "b-4", "b-1", "blocks")])
            by_target = {t["target"]: t for t in res["targets"]}
            self.assertIn("auto-factory", by_target["ci-images"]["labels"])
            self.assertNotIn("auto-factory", by_target["new-repo"]["labels"])
            self.assertIn(CI_GATED_LABEL, by_target["new-repo"]["labels"])
            self.assertEqual(by_target["new-repo"]["blocked_by_repos"], ["ci-images:b-1", "kube-lvl47:b-3"])
            self.assertEqual(by_target["new-repo"]["requires_ci_readiness"], "nevalions/demo-app")
            self.assertEqual(by_target["new-repo"]["wired_blocks"], ["b-1"])
            new_repo_desc = created_records[3][3]
            self.assertIn("Blocked-By-Repos: ci-images:b-1, kube-lvl47:b-3", new_repo_desc)
            self.assertIn("Requires-CI-Readiness: nevalions/demo-app", new_repo_desc)
            self.assertIn("NEVER commit or push .forgejo/workflows/ci.yml", new_repo_desc)
            self.assertIn("factory-ctl repo-init-check nevalions/demo-app --json", new_repo_desc)

            def failing_add_dep(_repo_path: Path, _issue_id: str, _dep_id: str, *, dep_type: str = "blocks") -> dict[str, object]:
                raise RuntimeError(f"bd dep add {dep_type} failed")

            res_fail = run_repo_init_onboarding(
                owner="nevalions",
                name="demo-app",
                repo_dir=shared_repo,
                cfg=cfg,
                subdomain="demo",
                list_open_fn=lambda _p: ([], None),
                create_bead_fn=fake_create,
                add_dep_fn=failing_add_dep,
            )
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["failed_targets"], ["new-repo"])

    def test_add_bead_dependency_idempotent_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            with self.assertRaises(ValueError):
                add_bead_dependency(repo, "a-1", "a-1")
            with self.assertRaises(ValueError):
                add_bead_dependency(repo, "", "a-2")
            with mock.patch("lib.beads._run_bd_mutation", return_value=(None, [], [])) as m_mut:
                res = add_bead_dependency(repo, "a-1", "a-2", dep_type="blocks", actor="factory")
            self.assertTrue(res["ok"])
            self.assertFalse(res["already_exists"])
            self.assertEqual(
                m_mut.call_args.args[1],
                ["bd", "dep", "add", "a-1", "a-2", "-t", "blocks", "--quiet", "--json", "--actor", "factory"],
            )
            with mock.patch("lib.beads._run_bd_mutation", side_effect=RuntimeError("dependency already exists")):
                res_dup = add_bead_dependency(repo, "a-1", "a-2")
            self.assertTrue(res_dup["ok"])
            self.assertTrue(res_dup["already_exists"])


if __name__ == "__main__":
    unittest.main()
