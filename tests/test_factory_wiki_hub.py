"""Tests for the Managed Wiki Hub, delta receipts, and serialized Master HQ writer queue."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import factory_dir, write_json  # noqa: E402
from lib.controller import FactoryController  # noqa: E402
from lib.fleet import (  # noqa: E402
    FleetConfig,
    FleetMachine,
    RemoteHostSnapshot,
    build_local_snapshot,
    deserialize_remote_snapshot,
    relay_wiki_delta_to_master,
)
from lib.herdr_client import HerdrClient  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.wiki_hub import (  # noqa: E402
    WIKI_HUB_LINT_DEDUPE_KEY,
    WikiHubConfig,
    WikiValidationError,
    apply_delta_to_worktree,
    decode_delta_b64,
    drain_wiki_queue,
    drop_wiki_queue_item,
    encode_delta_b64,
    enqueue_wiki_delta_receipt,
    ensure_wiki_hub_synced,
    find_markdownlint,
    init_wiki_hub,
    inspect_wiki_hub,
    preflight_wiki_delta_markdown,
    process_next_wiki_delta,
    sanitize_markdown_text,
    validate_wiki_delta,
)

_TEST_ENV_TMPDIR: tempfile.TemporaryDirectory[str] | None = None
_TEST_ENV_PATCH: mock._patch_dict | None = None


def setUpModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    _TEST_ENV_TMPDIR = tempfile.TemporaryDirectory(prefix="factory-wiki-env-")
    base = Path(_TEST_ENV_TMPDIR.name)
    overrides = {
        "FACTORY_FLEET_CONFIG": str(base / "fleet.json"),
        "FACTORY_PROACTIVE_CONFIG": str(base / "proactive.json"),
        "FACTORY_KUBE_WATCH_CONFIG": str(base / "kube-watch.json"),
        "FACTORY_WIKI_CONFIG": str(base / "wiki.json"),
        "FACTORY_EXPERIMENTS_CONFIG": str(base / "experiments.json"),
    }
    _TEST_ENV_PATCH = mock.patch.dict(os.environ, overrides)
    _TEST_ENV_PATCH.start()
    for key in (
        "FACTORY_FLEET_ROLE",
        "FACTORY_MASTER",
        "FACTORY_PROACTIVE_ENABLED",
        "FACTORY_KUBE_WATCH_ENABLED",
    ):
        os.environ.pop(key, None)


def tearDownModule() -> None:
    global _TEST_ENV_TMPDIR, _TEST_ENV_PATCH
    if _TEST_ENV_PATCH is not None:
        _TEST_ENV_PATCH.stop()
        _TEST_ENV_PATCH = None
    if _TEST_ENV_TMPDIR is not None:
        _TEST_ENV_TMPDIR.cleanup()
        _TEST_ENV_TMPDIR = None


def _git(args: list[str], cwd: Path | None = None) -> str:
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _create_wiki_origin(base: Path) -> tuple[Path, Path]:
    bare = base / "origin.git"
    _git(["init", "--bare", "--initial-branch=main", str(bare)])

    seed = base / "seed"
    _git(["clone", str(bare), str(seed)])
    _git(["config", "user.email", "wiki@example.com"], cwd=seed)
    _git(["config", "user.name", "Wiki Bot"], cwd=seed)

    (seed / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    (seed / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (seed / ".markdownlint-cli2.jsonc").write_text(
        '{\n'
        '  "ignores": ["RW/raw-evidence/**"],\n'
        '  "config": {\n'
        '    "MD013": false,\n'
        '    "MD060": false,\n'
        '    "MD025": false\n'
        '  }\n'
        '}\n',
        encoding="utf-8",
    )
    (seed / "RO").mkdir()
    (seed / "RO" / "note.md").write_text("# Read only\n", encoding="utf-8")
    for sub in ("sources", "topics", "entities", "synthesis", "raw-evidence"):
        (seed / "RW" / sub).mkdir(parents=True, exist_ok=True)

    (seed / "RW" / "topics" / "factory-topic.md").write_text(
        "---\n"
        "type: topic\n"
        "title: Factory Topic\n"
        "created: 2026-12-01\n"
        "updated: 2026-12-01\n"
        "status: growing\n"
        "sources: [initial-source]\n"
        "tags: [factory]\n"
        "---\n\n"
        "# Factory Topic\n\n"
        "## Overview\n\n"
        "- Prior fact that must be preserved.\n\n"
        "## Related\n\n"
        "- [[initial-source]]\n",
        encoding="utf-8",
    )
    (seed / "RW" / "sources" / "initial-source.md").write_text(
        "---\n"
        "type: source\n"
        "title: Initial Source\n"
        "created: 2026-12-01\n"
        "updated: 2026-12-01\n"
        "status: stable\n"
        "sources: []\n"
        "tags: [factory]\n"
        "---\n\n"
        "# Initial Source\n\n"
        "## Summary\n\n"
        "- Initial summary.\n",
        encoding="utf-8",
    )
    (seed / "RW" / "index.md").write_text(
        "# Wiki index\n\n"
        "**Status: 1 sources ingested.**\n\n"
        "## Sources (1)\n\n"
        "- [[initial-source]] — initial baseline\n\n"
        "## Topics (1)\n\n"
        "- [[factory-topic]] — existing rich topic summary\n\n"
        "## Entities (0)\n\n"
        "## Synthesis (0)\n",
        encoding="utf-8",
    )
    (seed / "RW" / "log.md").write_text("# Wiki log\n", encoding="utf-8")

    _git(["add", "."], cwd=seed)
    _git(["commit", "-m", "init wiki"], cwd=seed)
    _git(["push", "origin", "main"], cwd=seed)
    return bare, seed


def _sample_delta(idx: int = 1, *, lane_id: str = "", commit_sha: str = "") -> dict[str, object]:
    slug = f"lane-{idx}-delivery"
    return {
        "schema_version": 1,
        "lane_id": lane_id or f"lane-{idx}",
        "commit_sha": commit_sha or f"{idx:012x}",
        "title": f"Lane {idx} delivery",
        "summary": f"Delivered verified change {idx}.",
        "raw_evidence": {
            "slug": f"{slug}-ev",
            "content": f"# Raw Evidence {idx}\n\n- Commit: {idx:012x}\n",
        },
        "source_page": {
            "slug": slug,
            "tags": ["factory", f"tag-{idx}"],
            "key_claims": [f"Claim {idx} verified."],
            "related": ["factory-topic"],
        },
        "topic_updates": [
            {
                "category": "topics",
                "slug": "factory-topic",
                "section": "Updates",
                "bullets": [f"Change {idx} recorded (see [[{slug}]])."],
                "tags": [f"tag-{idx}"],
            }
        ],
    }


class TestFactoryWikiHub(unittest.TestCase):
    def test_hub_init_and_non_destructive_sync(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-hub-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            hub = base / "hub"
            cfg_path = base / "wiki.json"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")

            res1 = init_wiki_hub(cfg, clone=True, config_path=cfg_path)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["sync"]["action"], "cloned")
            self.assertTrue(res1["hub"]["rw_index_exists"])
            self.assertTrue(res1["hub"]["schema_exists"])

            res2 = init_wiki_hub(cfg, clone=True, config_path=cfg_path)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["sync"]["action"], "up_to_date")

            _git(["config", "user.email", "hub@example.com"], cwd=hub)
            _git(["config", "user.name", "Hub"], cwd=hub)
            (seed / "RW" / "log.md").write_text("# Wiki log\n\n## [2026-12-08 00:00] lint | test\n", encoding="utf-8")
            _git(["add", "RW/log.md"], cwd=seed)
            _git(["commit", "-m", "upstream update"], cwd=seed)
            _git(["push", "origin", "main"], cwd=seed)

            sync_ok = ensure_wiki_hub_synced(cfg)
            self.assertTrue(sync_ok["ok"])
            self.assertEqual(sync_ok["action"], "synced")

            (hub / "RW" / "dirty.md").write_text("uncommitted local edit\n", encoding="utf-8")
            dirty_sync = ensure_wiki_hub_synced(cfg)
            self.assertTrue(dirty_sync["ok"])
            self.assertEqual(dirty_sync["action"], "dirty_skipped")
            self.assertTrue((hub / "RW" / "dirty.md").exists())
            self.assertTrue(inspect_wiki_hub(cfg)["dirty"])

    def test_delta_validation_and_b64_roundtrip(self) -> None:
        valid = validate_wiki_delta(_sample_delta(1, lane_id="dotfiles-pkk", commit_sha="abcdef1234567890"))
        self.assertEqual(valid["receipt_id"], "dotfiles-pkk:abcdef123456")

        b64 = encode_delta_b64(valid)
        self.assertEqual(decode_delta_b64(b64), valid)

        with self.assertRaises(WikiValidationError):
            validate_wiki_delta({"title": "Missing summary"})
        with self.assertRaises(WikiValidationError):
            validate_wiki_delta({"title": "Empty", "summary": "No pages"})
        with self.assertRaises(WikiValidationError):
            bad_slug = _sample_delta(1)
            bad_slug["source_page"]["slug"] = "../RO/evil"  # type: ignore[index]
            validate_wiki_delta(bad_slug)
        with self.assertRaises(WikiValidationError):
            bad_cat = _sample_delta(1)
            bad_cat["topic_updates"][0]["category"] = "RO"  # type: ignore[index]
            validate_wiki_delta(bad_cat)
        with self.assertRaises(WikiValidationError):
            secret_delta = _sample_delta(1)
            secret_delta["summary"] = "leaked ghp_1234567890abcdef token"
            validate_wiki_delta(secret_delta)
        with self.assertRaises(WikiValidationError):
            ro_src = _sample_delta(1)
            ro_src["source_page"]["source_path"] = "RO/secret.md"  # type: ignore[index]
            validate_wiki_delta(ro_src)

    def test_apply_lint_commit_push_and_concurrent_obsidian_retry(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-apply-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "writer@example.com"], cwd=hub)
            _git(["config", "user.name", "Writer"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(1))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-1", title=delta["title"])

            lint_calls: list[list[str]] = []

            def _fake_lint_ok(wt: Path, files: list[str]) -> tuple[bool, str]:
                lint_calls.append(list(files))
                self.assertFalse(any(f.startswith("RW/raw-evidence/") for f in files))
                return True, ""

            obsidian_pushed = {"done": False}
            orig_run_git = __import__("lib.wiki_hub", fromlist=["_run_git"])._run_git

            def _interleaving_run_git(args, *, cwd=None, timeout_s=30.0):
                if args and args[0] == "push" and not obsidian_pushed["done"]:
                    obsidian_pushed["done"] = True
                    (seed / "RW" / "entities").mkdir(exist_ok=True)
                    (seed / "RW" / "entities" / "obsidian-note.md").write_text(
                        "---\n"
                        "type: entity\n"
                        "title: Obsidian Note\n"
                        "created: 2026-12-08\n"
                        "updated: 2026-12-08\n"
                        "status: stub\n"
                        "sources: []\n"
                        "tags: []\n"
                        "---\n\n"
                        "# Obsidian Note\n",
                        encoding="utf-8",
                    )
                    _git(["add", "RW/entities/obsidian-note.md"], cwd=seed)
                    _git(["commit", "-m", "obsidian concurrent push"], cwd=seed)
                    _git(["push", "origin", "main"], cwd=seed)
                return orig_run_git(args, cwd=cwd, timeout_s=timeout_s)

            with mock.patch("lib.wiki_hub._run_git", side_effect=_interleaving_run_git):
                res = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=_fake_lint_ok)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "applied")
            self.assertTrue(obsidian_pushed["done"])
            self.assertTrue(lint_calls)

            remote_sha = _git(["ls-remote", str(bare), "refs/heads/main"]).split()[0]
            self.assertEqual(res["applied_sha"], remote_sha)
            self.assertEqual(_git(["rev-parse", "HEAD"], cwd=hub), remote_sha)

            topic_text = (hub / "RW" / "topics" / "factory-topic.md").read_text(encoding="utf-8")
            self.assertIn("Prior fact that must be preserved.", topic_text)
            self.assertIn("Change 1 recorded (see [[lane-1-delivery]]).", topic_text)
            self.assertIn("sources: [initial-source, lane-1-delivery]", topic_text)

            index_text = (hub / "RW" / "index.md").read_text(encoding="utf-8")
            self.assertIn("**Status: 2 sources ingested.**", index_text)
            self.assertIn("## Sources (2)", index_text)
            self.assertIn("- [[factory-topic]] — existing rich topic summary", index_text)

            log_text = (hub / "RW" / "log.md").read_text(encoding="utf-8")
            self.assertIn("ingest | Lane 1 delivery", log_text)
            self.assertIn("cleanup | commit ", log_text)

    def test_lint_fail_closed_and_retry_recovery(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-fail-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "writer@example.com"], cwd=hub)
            _git(["config", "user.name", "Writer"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(9))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-9", title=delta["title"])

            res = process_next_wiki_delta(
                ledger,
                cfg,
                push=True,
                run_markdownlint=lambda _wt, _files: (False, "MD022 heading blank line"),
            )
            self.assertFalse(res["ok"])
            self.assertFalse(res["retryable"])
            item = ledger.get_wiki_queue_item(delta["receipt_id"])
            self.assertIsNotNone(item)
            self.assertEqual(item.status, "failed")
            alerts = ledger.list_alerts(open_only=True)
            self.assertTrue(any(a.source == "wiki_queue_failed" for a in alerts))

            retried = ledger.retry_wiki_queue_item(delta["receipt_id"])
            self.assertIsNotNone(retried)
            self.assertEqual(retried.status, "pending")
            ok_res = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(ok_res["ok"])

    def test_drain_three_concurrent_deltas_sequentially(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-drain-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "writer@example.com"], cwd=hub)
            _git(["config", "user.name", "Writer"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            for idx in (1, 2, 3):
                d = validate_wiki_delta(_sample_delta(idx))
                _, created = ledger.enqueue_wiki_delta(d["receipt_id"], d, lane_id=f"lane-{idx}", title=d["title"])
                self.assertTrue(created)
                _, dup = ledger.enqueue_wiki_delta(d["receipt_id"], d, lane_id=f"lane-{idx}", title=d["title"])
                self.assertFalse(dup)

            drained = drain_wiki_queue(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(drained["ok"])
            self.assertEqual(drained["processed_count"], 3)
            self.assertEqual(drained["summary"]["applied"], 3)
            self.assertEqual(drained["summary"]["pending"], 0)

            index_text = (hub / "RW" / "index.md").read_text(encoding="utf-8")
            self.assertIn("**Status: 4 sources ingested.**", index_text)
            self.assertIn("## Sources (4)", index_text)

    def test_controller_queue_closeout_and_worker_relay(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-ctl-") as td:
            base = Path(td)
            repo = base / "demo-repo"
            repo.mkdir()
            _git(["init", "-b", "main"], cwd=repo)
            _git(["config", "user.email", "t@example.com"], cwd=repo)
            _git(["config", "user.name", "T"], cwd=repo)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            _git(["add", "README.md"], cwd=repo)
            _git(["commit", "-m", "init"], cwd=repo)

            worker_ledger = FactoryLedger(db_path=base / "worker.db")
            worker_cfg = FleetConfig(
                role="worker",
                host_name="archlinux",
                master="bay-claw",
                machines=("bay-claw",),
            )
            ctl = FactoryController(
                ledger=worker_ledger,
                herdr=HerdrClient(dry_run=True),
                fleet_config=worker_cfg,
                dry_run=True,
            )
            lane1 = ctl.spawn(repo, "w-1", title="W1", worktree_base_dir=base / "wt1")
            lane2 = ctl.spawn(repo, "w-2", title="W2", worktree_base_dir=base / "wt2")
            worker_ledger.acquire_lock("wiki", "legacy-holder")

            for ln in (lane1, lane2):
                worker_ledger.update_lane(ln.lane_id, stage="deliver", status="RUN", last_candidate_sha="sha-1")
                write_json(factory_dir(ln.worktree_path) / "delivery.json", {"status": "delivered", "candidate_sha256": "sha-1"})
            ctl.process_all()
            self.assertEqual(worker_ledger.get_lane(lane1.lane_id).stage, "closeout")
            self.assertEqual(worker_ledger.get_lane(lane2.lane_id).stage, "closeout")
            self.assertNotEqual(worker_ledger.get_lane(lane1.lane_id).status, "WAIT_WIKI_LOCK")
            self.assertNotEqual(worker_ledger.get_lane(lane2.lane_id).status, "WAIT_WIKI_LOCK")

            write_json(factory_dir(lane1.worktree_path) / "wiki_delta.json", _sample_delta(1, lane_id=lane1.lane_id))
            write_json(factory_dir(lane1.worktree_path) / "closeout.json", {"status": "done", "honcho": "ok", "wiki": "delta"})
            with mock.patch("lib.controller.relay_wiki_delta_to_master", return_value=(False, "offline")) as dry_relay_mock:
                ctl.process_all()
            dry_relay_mock.assert_not_called()

            self.assertEqual(worker_ledger.get_lane(lane1.lane_id).status, "DONE")
            snap_dict = build_local_snapshot(worker_ledger, cfg=worker_cfg, include_beads=False)
            self.assertEqual(len(snap_dict["pending_wiki_deltas"]), 1)

            ctl.dry_run = False
            ctl.herdr.dry_run = False
            with mock.patch("lib.controller.relay_wiki_delta_to_master", return_value=(False, "offline")) as live_relay_mock:
                tick_res = ctl.tick_wiki_hub(force=True)
            live_relay_mock.assert_called_once()
            self.assertEqual(tick_res["relayed"], 0)
            self.assertEqual(tick_res["pending"], 1)

            master_ledger = FactoryLedger(db_path=base / "master.db")
            master_cfg = FleetConfig(
                role="master",
                host_name="bay-claw",
                machines=("archlinux",),
            )
            master_ctl = FactoryController(
                ledger=master_ledger,
                herdr=HerdrClient(dry_run=True),
                fleet_config=master_cfg,
                dry_run=False,
            )
            remote_snap: RemoteHostSnapshot = deserialize_remote_snapshot("archlinux", snap_dict)
            with mock.patch("lib.controller.collect_fleet_snapshots", return_value=[remote_snap]):
                master_ctl._poll_fleet_master(force=True)
            self.assertEqual(master_ledger.wiki_queue_summary()["pending"], 1)

    def test_cli_wiki_subcommands(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-cli-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            db = base / "state.db"
            cfg_path = base / "wiki.json"
            delta_file = base / "delta.json"
            delta_file.write_text(json.dumps(_sample_delta(4)), encoding="utf-8")

            env = dict(os.environ)
            env["FACTORY_WIKI_CONFIG"] = str(cfg_path)
            env["FACTORY_WIKI_DIR"] = str(hub)
            env["FACTORY_WIKI_REMOTE_URL"] = str(bare)
            env["FACTORY_FLEET_CONFIG"] = str(base / "no-fleet.json")

            def _run(*argv: str) -> dict:
                proc = subprocess.run(
                    [sys.executable, str(FACTORY_CTL), "--db", str(db), *argv],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                return json.loads(proc.stdout)

            init_res = _run("wiki", "init", "--json")
            self.assertTrue(init_res["ok"])
            _git(["config", "user.email", "cli@example.com"], cwd=hub)
            _git(["config", "user.name", "CLI"], cwd=hub)

            val_res = _run("wiki", "validate", str(delta_file), "--json")
            self.assertTrue(val_res["ok"])

            enq_res = _run("wiki", "enqueue", str(delta_file), "--no-relay", "--json")
            self.assertTrue(enq_res["ok"])
            self.assertEqual(enq_res["status"], "pending")

            q_res = _run("wiki", "queue", "--json")
            self.assertEqual(q_res["summary"]["pending"], 1)

            tick_res = _run("wiki", "tick", "--json")
            self.assertTrue(tick_res["ok"])
            self.assertEqual(tick_res["action"], "applied")

            status_res = _run("wiki", "status", "--json")
            self.assertEqual(status_res["queue"]["applied"], 1)

    def test_cli_enqueue_and_controller_closeout_dedup_by_receipt_id(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-dedup-") as td:
            base = Path(td)
            repo = base / "demo-repo"
            repo.mkdir()
            _git(["init", "-b", "main"], cwd=repo)
            _git(["config", "user.email", "t@example.com"], cwd=repo)
            _git(["config", "user.name", "T"], cwd=repo)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            _git(["add", "README.md"], cwd=repo)
            _git(["commit", "-m", "init"], cwd=repo)

            db = base / "state.db"
            ledger = FactoryLedger(db_path=db)
            ctl = FactoryController(ledger=ledger, herdr=HerdrClient(dry_run=True), dry_run=True)
            lane = ctl.spawn(repo, "dedup-1", title="Dedup", worktree_base_dir=base / "wt")
            fdir = factory_dir(lane.worktree_path)
            ledger.update_lane(lane.lane_id, stage="closeout", status="RUN", last_candidate_sha="sha-d")
            write_json(fdir / "delivery.json", {"status": "delivered", "commit_sha": "deadbeef12345678"})
            delta_no_meta = {
                "schema_version": 1,
                "title": "Dedup feature",
                "summary": "Delivered dedup feature.",
                "source_page": {"slug": "dedup-feature", "tags": ["factory"]},
            }
            write_json(fdir / "wiki_delta.json", delta_no_meta)

            env = dict(os.environ)
            env["FACTORY_FLEET_CONFIG"] = str(base / "no-fleet.json")
            proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "wiki", "enqueue", str(fdir / "wiki_delta.json"), "--no-relay", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            cli_res = json.loads(proc.stdout)
            self.assertEqual(cli_res["receipt_id"], f"{lane.lane_id}:deadbeef1234")

            write_json(fdir / "closeout.json", {"status": "done", "honcho": "ok", "wiki": "delta"})
            ctl.process_all()
            items = ledger.list_wiki_queue()
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].receipt_id, f"{lane.lane_id}:deadbeef1234")

    def test_invalid_wiki_delta_keeps_alert_open_and_annotates_done_packet(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-invalid-") as td:
            base = Path(td)
            repo = base / "demo-repo"
            repo.mkdir()
            _git(["init", "-b", "main"], cwd=repo)
            _git(["config", "user.email", "t@example.com"], cwd=repo)
            _git(["config", "user.name", "T"], cwd=repo)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            _git(["add", "README.md"], cwd=repo)
            _git(["commit", "-m", "init"], cwd=repo)

            ledger = FactoryLedger(db_path=base / "state.db")
            herdr = HerdrClient(dry_run=True)
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                fleet_config=FleetConfig(role="standalone"),
                dry_run=True,
            )
            lane = ctl.spawn(repo, "inv-1", title="Invalid", worktree_base_dir=base / "wt")
            fdir = factory_dir(lane.worktree_path)
            ledger.update_lane(lane.lane_id, stage="closeout", status="RUN", last_candidate_sha="sha-inv")
            write_json(fdir / "delivery.json", {"status": "delivered", "commit_sha": "abc123def456"})
            write_json(fdir / "wiki_delta.json", {"schema_version": 1, "title": "Bad", "summary": "ghp_1234567890abcdef", "source_page": {"slug": "bad-slug"}})
            write_json(fdir / "closeout.json", {"status": "done", "honcho": "ok", "wiki": "bad"})
            with mock.patch.object(herdr, "agent_prompt") as spy_prompt:
                ctl.process_all()

            self.assertEqual(ledger.get_lane(lane.lane_id).status, "DONE")
            open_alerts = ledger.list_alerts(open_only=True)
            self.assertTrue(any(a.source == "wiki_delta_invalid" and a.lane_id == lane.lane_id for a in open_alerts))
            ceo_calls = [c for c in spy_prompt.call_args_list if c.args and c.args[0] == "ceo"]
            self.assertTrue(ceo_calls)
            self.assertIn("wiki_delta_error", ceo_calls[-1].args[1])

    def test_markdownlint_compliance_on_none_related_prose_and_empty_index(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-md32-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            (seed / "RW" / "topics" / "prose-topic.md").write_text(
                "---\n"
                "type: topic\n"
                "title: Prose Topic\n"
                "created: 2026-12-01\n"
                "updated: 2026-12-01\n"
                "status: growing\n"
                "sources: [initial-source]\n"
                "tags: [factory]\n"
                "---\n\n"
                "# Prose Topic\n\n"
                "## Notes\n\n"
                "This section ends with prose.\n",
                encoding="utf-8",
            )
            (seed / "RW" / "index.md").write_text(
                "# Wiki index\n\n"
                "**Status: 1 sources ingested.**\n\n"
                "## Sources (1)\n\n"
                "- [[initial-source]] — initial baseline\n\n"
                "## Topics (2)\n\n"
                "- [[factory-topic]] — existing rich topic summary\n"
                "- [[prose-topic]] — prose topic\n\n"
                "## Entities (0)\n\n"
                "People, organisations, products, projects, machines, in `entities/`.\n\n"
                "## Synthesis (0)\n",
                encoding="utf-8",
            )
            _git(["add", "RW/topics/prose-topic.md", "RW/index.md"], cwd=seed)
            _git(["commit", "-m", "add prose topic and index desc"], cwd=seed)
            _git(["push", "origin", "main"], cwd=seed)

            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            d1 = validate_wiki_delta({
                "title": "Create topic with None related",
                "summary": "Creates fresh topic and entity.",
                "topic_updates": [
                    {"category": "topics", "slug": "fresh-topic", "section": "Overview", "bullets": ["Initial fact."]},
                    {"category": "entities", "slug": "fresh-entity", "section": "Overview", "bullets": ["Entity fact."]},
                ],
            })
            d2 = validate_wiki_delta({
                "title": "Update fresh topic related and prose section",
                "summary": "Updates fresh-topic and prose-topic.",
                "topic_updates": [
                    {"category": "topics", "slug": "fresh-topic", "section": "Overview", "bullets": ["Second fact."], "related": ["initial-source"]},
                    {"category": "topics", "slug": "prose-topic", "section": "Notes", "bullets": ["Appended bullet after prose."]},
                ],
            })
            ledger.enqueue_wiki_delta(d1["receipt_id"], d1, title=d1["title"])
            ledger.enqueue_wiki_delta(d2["receipt_id"], d2, title=d2["title"])

            res = drain_wiki_queue(ledger, cfg, push=True)
            self.assertTrue(res["ok"], res)
            fresh_text = (hub / "RW" / "topics" / "fresh-topic.md").read_text(encoding="utf-8")
            self.assertNotIn("None.\n- [[initial-source]]", fresh_text)
            self.assertIn("## Related\n\n- [[initial-source]]", fresh_text)
            prose_text = (hub / "RW" / "topics" / "prose-topic.md").read_text(encoding="utf-8")
            self.assertIn("This section ends with prose.\n\n- Appended bullet after prose.", prose_text)
            idx_text = (hub / "RW" / "index.md").read_text(encoding="utf-8")
            self.assertIn("in `entities/`.\n\n- [[fresh-entity]]", idx_text)

    def test_stale_writer_lock_reclaims_processing_item(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-reclaim-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", writer_lock_stale_s=0.001, max_attempts=3)
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(7))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-7", title=delta["title"])
            claimed = ledger.claim_next_wiki_queue_item()
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed.status, "processing")
            ledger.acquire_lock("wiki_writer", "writer:999999")
            time.sleep(0.01)

            res = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "applied")
            self.assertEqual(res["receipt_id"], delta["receipt_id"])

    def test_wiki_delta_apply_and_idle_reconcile_resolve_failed_alerts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-alert-auto-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", max_attempts=1)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(9))
            ledger.enqueue_wiki_delta(
                delta["receipt_id"],
                delta,
                lane_id="lane-9",
                repo_name="dotfiles",
                title=delta["title"],
            )

            # First tick fails because hub dir does not exist -> opens wiki_queue_failed alert with dedupe_key.
            res_fail = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertFalse(res_fail["ok"])
            self.assertEqual(res_fail["action"], "failed")

            # Also add an unrelated open alert that must NOT be cleared.
            keep_alert, _ = ledger.open_alert(
                "Unrelated HQ escalation",
                source="ceo_notify",
                lane_id="lane-other",
                dedupe_key="lane:lane-other:manual",
                body="keep me",
            )
            open_before = ledger.list_alerts(open_only=True)
            wiki_alerts = [a for a in open_before if a.source == "wiki_queue_failed"]
            self.assertEqual(len(wiki_alerts), 1)
            self.assertEqual(wiki_alerts[0].dedupe_key, f"wiki_queue:{delta['receipt_id']}")

            # Fix the wiki checkout, retry the receipt, and process -> wiki_queue_failed alert auto-resolves!
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)
            ledger.retry_wiki_queue_item(delta["receipt_id"])

            res_ok = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual(res_ok["action"], "applied")
            self.assertEqual(res_ok["alerts_resolved"], 1)
            self.assertEqual([a.alert_id for a in ledger.list_alerts(open_only=True)], [keep_alert.alert_id])

            # Legacy alert (no dedupe_key) for an already-applied receipt auto-resolves on an idle tick.
            ledger.open_alert(
                f"Wiki delta failed: {delta['title']}",
                source="wiki_queue_failed",
                lane_id=None,
                dedupe_key="",
                body="wiki_dir missing",
            )
            self.assertEqual(len(ledger.list_alerts(open_only=True)), 2)
            res_idle = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res_idle["ok"])
            self.assertEqual(res_idle["action"], "idle")
            self.assertEqual(res_idle["alerts_resolved"], 1)
            self.assertEqual([a.alert_id for a in ledger.list_alerts(open_only=True)], [keep_alert.alert_id])

    @unittest.skipUnless(find_markdownlint() is not None, "markdownlint-cli2 required")
    def test_preflight_and_cli_reject_markdownlint_violations_and_accept_escaped(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-preflight-cli-") as td:
            base = Path(td)
            db = base / "state.db"
            cfg_path = base / "wiki.json"
            cfg_path.write_text(json.dumps({"wiki_dir": str(base / "missing-hub")}), encoding="utf-8")
            env = {**os.environ, "FACTORY_WIKI_CONFIG": str(cfg_path)}

            bad_cases = [
                ("md033-html-attr", 'Raw <div class="raw">html</div> tag.'),
                ("md033-self-closing", "Break <br/> tag."),
                ("md034-svc", "Restarted postfix@-.service cleanly."),
                ("md034-pkg", "Upgraded tar@8.x package."),
                ("md037", "Avoid _ spaced _ emphasis."),
                ("md038", "Avoid ` bad` inline code."),
            ]
            for idx, (label, bad_text) in enumerate(bad_cases):
                delta = _sample_delta(100 + idx, lane_id=f"lane-pf-{idx}")
                delta["summary"] = bad_text
                delta["source_page"]["key_claims"] = [bad_text]
                normalized = validate_wiki_delta(delta)
                with self.assertRaises(WikiValidationError, msg=label):
                    preflight_wiki_delta_markdown(normalized)

                delta_file = base / f"bad-{idx}.json"
                delta_file.write_text(json.dumps(delta), encoding="utf-8")

                val_proc = subprocess.run(
                    [sys.executable, str(FACTORY_CTL), "wiki", "validate", str(delta_file)],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(val_proc.returncode, 1, f"{label}: {val_proc.stdout}")
                self.assertFalse(json.loads(val_proc.stdout)["ok"])

                enq_proc = subprocess.run(
                    [
                        sys.executable,
                        str(FACTORY_CTL),
                        "--db",
                        str(db),
                        "wiki",
                        "enqueue",
                        str(delta_file),
                        "--no-relay",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    check=False,
                )
                self.assertEqual(enq_proc.returncode, 1, f"{label}: {enq_proc.stdout}")
                self.assertFalse(json.loads(enq_proc.stdout)["ok"])

            ledger = FactoryLedger(db_path=db)
            self.assertEqual(ledger.wiki_queue_summary()["pending"], 0)

            clean_delta = _sample_delta(200, lane_id="lane-pf-clean")
            clean_text = (
                "Replaced `<node>` placeholder, restarted `postfix@-.service`, upgraded `tar@8.x`, "
                "and linked `https://example.com/runbook` with `_tight_` and `clean` code."
            )
            clean_delta["summary"] = clean_text
            clean_delta["source_page"]["key_claims"] = [clean_text]
            clean_file = base / "clean.json"
            clean_file.write_text(json.dumps(clean_delta), encoding="utf-8")

            pf = preflight_wiki_delta_markdown(validate_wiki_delta(clean_delta))
            self.assertTrue(pf["ok"])
            self.assertTrue(pf["markdownlint_checked"])

            val_ok = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "wiki", "validate", str(clean_file)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(val_ok.returncode, 0, val_ok.stdout)
            val_payload = json.loads(val_ok.stdout)
            self.assertTrue(val_payload["ok"])
            self.assertTrue(val_payload["preflight"]["markdownlint_checked"])

            enq_ok = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db),
                    "wiki",
                    "enqueue",
                    str(clean_file),
                    "--no-relay",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(enq_ok.returncode, 0, enq_ok.stdout)
            self.assertEqual(ledger.wiki_queue_summary()["pending"], 1)

            auto_san_delta = _sample_delta(201, lane_id="lane-pf-sanitized")
            auto_san_text = "Replaced <node> placeholder and see https://example.com/runbook for details."
            auto_san_delta["summary"] = auto_san_text
            auto_san_delta["source_page"]["key_claims"] = [auto_san_text]
            auto_san_file = base / "auto-san.json"
            auto_san_file.write_text(json.dumps(auto_san_delta), encoding="utf-8")

            val_san = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "wiki", "validate", str(auto_san_file)],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(val_san.returncode, 0, val_san.stdout)
            val_san_payload = json.loads(val_san.stdout)
            self.assertTrue(val_san_payload["ok"])
            self.assertTrue(val_san_payload["preflight"]["sanitized"])

            enq_san = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db),
                    "wiki",
                    "enqueue",
                    str(auto_san_file),
                    "--no-relay",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(enq_san.returncode, 0, enq_san.stdout)
            self.assertEqual(ledger.wiki_queue_summary()["pending"], 2)

    @unittest.skipUnless(find_markdownlint() is not None, "markdownlint-cli2 required")
    def test_closeout_enqueue_rejects_markdownlint_delta_and_opens_alert(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-closeout-lint-") as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            _git(["init", "-b", "main"], cwd=repo)
            _git(["config", "user.email", "t@example.com"], cwd=repo)
            _git(["config", "user.name", "T"], cwd=repo)
            (repo / "README.md").write_text("# Test\n", encoding="utf-8")
            _git(["add", "README.md"], cwd=repo)
            _git(["commit", "-m", "init"], cwd=repo)

            ledger = FactoryLedger(db_path=base / "state.db")
            herdr = HerdrClient(dry_run=True)
            ctl = FactoryController(
                ledger=ledger,
                herdr=herdr,
                fleet_config=FleetConfig(role="standalone", host_name="bay-claw"),
                dry_run=True,
            )
            lane = ctl.spawn(repo, "lint-1", title="Lint Reject", worktree_base_dir=base / "wt")
            fdir = factory_dir(lane.worktree_path)
            ledger.update_lane(lane.lane_id, stage="closeout", status="RUN", last_candidate_sha="sha-lint")
            write_json(fdir / "delivery.json", {"status": "delivered", "commit_sha": "abc123def456"})
            bad_delta = _sample_delta(201, lane_id=lane.lane_id)
            bad_delta["source_page"]["key_claims"] = ['Raw <div class="bad">html</div> in prose.']
            write_json(fdir / "wiki_delta.json", bad_delta)
            write_json(fdir / "closeout.json", {"status": "done", "honcho": "ok", "wiki": "bad"})
            with mock.patch.object(herdr, "agent_prompt") as spy_prompt:
                ctl.process_all()

            self.assertEqual(ledger.get_lane(lane.lane_id).status, "DONE")
            self.assertEqual(ledger.wiki_queue_summary()["pending"], 0)
            open_alerts = ledger.list_alerts(open_only=True)
            self.assertTrue(any(a.source == "wiki_delta_invalid" and a.lane_id == lane.lane_id for a in open_alerts))
            ceo_calls = [c for c in spy_prompt.call_args_list if c.args and c.args[0] == "ceo"]
            self.assertTrue(ceo_calls)
            self.assertIn("wiki_delta_error", ceo_calls[-1].args[1])

    @unittest.skipUnless(find_markdownlint() is not None, "markdownlint-cli2 required")
    def test_scoped_lint_isolates_preexisting_errors_and_still_blocks_new_defects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-scoped-lint-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)

            # Seed >800 bytes of pre-existing markdownlint errors across log.md, index.md, and topic page.
            legacy_log_lines = ["# Wiki log", ""]
            for i in range(18):
                legacy_log_lines.extend(
                    [
                        f"## [2026-12-01 00:{i:02d}] ingest | Legacy entry {i}   ",
                        "",
                        f"- notes: Legacy <node-{i}> entry with bare https://legacy.example.com/{i} URL.",
                        "",
                    ]
                )
            (seed / "RW" / "log.md").write_text("\n".join(legacy_log_lines), encoding="utf-8")
            (seed / "RW" / "index.md").write_text(
                "# Wiki index\n\n"
                "**Status: 1 sources ingested.**\n\n"
                "## Sources (1)\n\n"
                "- [[initial-source]] — initial baseline https://legacy.example.com/index\n\n"
                "## Topics (1)\n\n"
                "- [[factory-topic]] — existing rich topic summary\n\n"
                "## Entities (0)\n\n"
                "## Synthesis (0)\n",
                encoding="utf-8",
            )
            (seed / "RW" / "topics" / "factory-topic.md").write_text(
                "---\n"
                "type: topic\n"
                "title: Factory Topic\n"
                "created: 2026-12-01\n"
                "updated: 2026-12-01\n"
                "status: growing\n"
                "sources: [initial-source]\n"
                "tags: [factory]\n"
                "---\n\n"
                "# Factory Topic\n\n"
                "## Overview\n\n"
                "Pre-existing <old-tag> issue.\n",
                encoding="utf-8",
            )
            _git(["add", "RW"], cwd=seed)
            _git(["commit", "-m", "seed preexisting lint errors"], cwd=seed)
            _git(["push", "origin", "main"], cwd=seed)

            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", max_attempts=1)
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")

            # 1) Clean delta succeeds despite >800 bytes of pre-existing lint errors in touched files.
            d1 = validate_wiki_delta(_sample_delta(301, lane_id="lane-clean-1"))
            ledger.enqueue_wiki_delta(d1["receipt_id"], d1, lane_id="lane-clean-1", repo_name="dotfiles", title=d1["title"])
            res1 = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertTrue(res1["ok"], res1)
            self.assertEqual(res1["action"], "applied")
            self.assertTrue(res1["preexisting_lint_warnings"])

            hub_lint_alerts = [
                a for a in ledger.list_alerts(open_only=True) if a.source == "wiki_hub_lint"
            ]
            self.assertEqual(len(hub_lint_alerts), 1)
            self.assertEqual(hub_lint_alerts[0].dedupe_key, WIKI_HUB_LINT_DEDUPE_KEY)

            # 2) Second clean delta does not duplicate the wiki_hub_lint alert.
            d2 = validate_wiki_delta(_sample_delta(302, lane_id="lane-clean-2"))
            ledger.enqueue_wiki_delta(d2["receipt_id"], d2, lane_id="lane-clean-2", repo_name="dotfiles", title=d2["title"])
            res2 = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertTrue(res2["ok"], res2)
            hub_lint_alerts_2 = [
                a for a in ledger.list_alerts(open_only=True) if a.source == "wiki_hub_lint"
            ]
            self.assertEqual(len(hub_lint_alerts_2), 1)

            # 3) Delta introducing a NEW MD037 error in RW/log.md (trailing past >800 bytes of pre-existing errors) FAILS CLOSED.
            d3_raw = _sample_delta(303, lane_id="lane-bad-log")
            d3_raw["summary"] = "Avoid _ spaced _ emphasis in log."
            d3 = validate_wiki_delta(d3_raw)
            ledger.enqueue_wiki_delta(d3["receipt_id"], d3, lane_id="lane-bad-log", repo_name="dotfiles", title=d3["title"])
            res3 = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertFalse(res3["ok"])
            self.assertEqual(res3["action"], "failed")
            self.assertIn("RW/log.md", res3["error"])
            self.assertEqual(ledger.get_wiki_queue_item(d3["receipt_id"]).status, "failed")
            self.assertTrue(
                any(
                    a.source == "wiki_queue_failed" and a.dedupe_key == f"wiki_queue:{d3['receipt_id']}"
                    for a in ledger.list_alerts(open_only=True)
                )
            )

            # 4) Delta introducing a NEW MD034 error in a newly created RW/sources/*.md page FAILS CLOSED.
            d4_raw = _sample_delta(304, lane_id="lane-bad-src")
            d4_raw["source_page"]["key_claims"] = ["Bare tar@8.x in new source page."]
            d4 = validate_wiki_delta(d4_raw)
            ledger.enqueue_wiki_delta(d4["receipt_id"], d4, lane_id="lane-bad-src", repo_name="dotfiles", title=d4["title"])
            res4 = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertFalse(res4["ok"])
            self.assertEqual(res4["action"], "failed")
            self.assertIn("RW/sources/", res4["error"])
            self.assertEqual(ledger.get_wiki_queue_item(d4["receipt_id"]).status, "failed")

    def test_sanitize_markdown_text_edge_cases_and_idempotence(self) -> None:
        cases = [
            (
                "Visit https://cv.butakov.su and http://captcha.butakov.su.",
                "Visit `https://cv.butakov.su` and `http://captcha.butakov.su`.",
            ),
            (
                "Punct: https://a.example, https://b.example; https://c.example: https://d.example! https://e.example?",
                "Punct: `https://a.example`, `https://b.example`; `https://c.example`: `https://d.example`! `https://e.example`?",
            ),
            (
                'Quoted "https://q.example" and \'https://s.example\'.',
                'Quoted "`https://q.example`" and \'`https://s.example`\'.',
            ),
            (
                "Parens (https://example.com/a) and https://en.wikipedia.org/wiki/Foo_(bar). and https://example.com/a(b))",
                "Parens (`https://example.com/a`) and `https://en.wikipedia.org/wiki/Foo_(bar)`. and `https://example.com/a(b)`)",
            ),
            (
                "Delims [https://example.com/x] and {https://example.com/y}.",
                "Delims [`https://example.com/x`] and {`https://example.com/y`}.",
            ),
            (
                "KEY=https://cv.butakov.su/path",
                "KEY=`https://cv.butakov.su/path`",
            ),
            (
                "URL+placeholder https://captcha.butakov.su/<siteKey>/ and https://captcha.butakov.su/server/keys/<siteKey>.",
                "URL+placeholder `https://captcha.butakov.su/<siteKey>/` and `https://captcha.butakov.su/server/keys/<siteKey>`.",
            ),
            (
                "Placeholders <siteKey>, /<siteKey>/, /server/keys/<siteKey>, <lane_id>, <v1.2>, <foo><bar>",
                "Placeholders `<siteKey>`, /`<siteKey>`/, /server/keys/`<siteKey>`, `<lane_id>`, `<v1.2>`, `<foo><bar>`",
            ),
            (
                "Keep a < b and 0 < n < 10 and arrows -> <- untouched.",
                "Keep a < b and 0 < n < 10 and arrows -> <- untouched.",
            ),
            (
                'Keep <div class="x">hi</div> and <br/> and </span> untouched.',
                'Keep <div class="x">hi</div> and <br/> and </span> untouched.',
            ),
            (
                "Inline `https://keep.example` and `` `https://multi.example` <tag> `` and `<siteKey>`",
                "Inline `https://keep.example` and `` `https://multi.example` <tag> `` and `<siteKey>`",
            ),
            (
                "Links [text](https://example.com) and ![alt](https://example.com/a(1).png \"T\") and [https://same.example](https://same.example)",
                "Links [text](https://example.com) and ![alt](https://example.com/a(1).png \"T\") and [https://same.example](https://same.example)",
            ),
            (
                "[ref]: https://ref.example/path\n\nBody https://body.example",
                "[ref]: https://ref.example/path\n\nBody `https://body.example`",
            ),
            (
                "Autolinks <https://auto.example> <http://plain.example> <mailto:a@b.su> <user@example.com>",
                "Autolinks <https://auto.example> <http://plain.example> <mailto:a@b.su> <user@example.com>",
            ),
            (
                "Wikilinks [[slug]] and [[slug|label]] and [[slug|see https://example.com <x>]]",
                "Wikilinks [[slug]] and [[slug|label]] and [[slug|see https://example.com <x>]]",
            ),
            (
                "<!-- https://comment.example <tag>\nline2 https://c2.example -->\nAfter https://after.example",
                "<!-- https://comment.example <tag>\nline2 https://c2.example -->\nAfter `https://after.example`",
            ),
            (
                "```sh\ncurl https://fenced.example/<siteKey>\n```\n~~~md\n<inside>\n~~~~\nOutside <outside>",
                "```sh\ncurl https://fenced.example/<siteKey>\n```\n~~~md\n<inside>\n~~~~\nOutside `<outside>`",
            ),
            (
                "   ```txt\nhttps://indented-fence.example <x>\n   ```\nAfter <y>",
                "   ```txt\nhttps://indented-fence.example <x>\n   ```\nAfter `<y>`",
            ),
            (
                "```txt\nhttps://unclosed.example <x>\n",
                "```txt\nhttps://unclosed.example <x>\n",
            ),
            (
                "Mixed https://example.com/<div class=\"x\">",
                "Mixed `https://example.com/`<div class=\"x\">",
            ),
        ]
        for raw, expected in cases:
            once = sanitize_markdown_text(raw)
            self.assertEqual(once, expected, f"input={raw!r}")
            twice = sanitize_markdown_text(once)
            self.assertEqual(twice, once, f"not idempotent for {raw!r}")

    @unittest.skipUnless(find_markdownlint() is not None, "markdownlint-cli2 required")
    def test_kube_x22nc_shaped_delta_applies_and_lints_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-kube-x22nc-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            # Add pre-existing lines that must NOT be rewritten.
            (seed / "RW" / "log.md").write_text(
                "# Wiki log\n\n## [2026-12-01 00:00] ingest | Old\n\n- notes: Legacy https://old.example <old>\n",
                encoding="utf-8",
            )
            (seed / "RW" / "index.md").write_text(
                "# Wiki index\n\n"
                "**Status: 1 sources ingested.**\n\n"
                "## Sources (1)\n\n"
                "- [[initial-source]] — legacy https://old-index.example\n\n"
                "## Topics (1)\n\n"
                "- [[factory-topic]] — existing rich topic summary\n\n"
                "## Entities (0)\n\n"
                "## Synthesis (0)\n",
                encoding="utf-8",
            )
            (seed / "RW" / "topics" / "factory-topic.md").write_text(
                "---\n"
                "type: topic\n"
                "title: Factory Topic\n"
                "created: 2026-12-01\n"
                "updated: 2026-12-01\n"
                "status: growing\n"
                "sources: [initial-source]\n"
                "tags: [factory]\n"
                "---\n\n"
                "# Factory Topic\n\n"
                "## Overview\n\n"
                "- Existing line with https://old-topic.example and <oldTag>.\n",
                encoding="utf-8",
            )
            _git(["add", "RW"], cwd=seed)
            _git(["commit", "-m", "seed legacy"], cwd=seed)
            _git(["push", "origin", "main"], cwd=seed)

            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", max_attempts=1)
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            delta_raw = {
                "schema_version": 1,
                "receipt_id": "kube-x22nc:ea51228293ef",
                "lane_id": "kube-x22nc",
                "repo_name": "kube-lvl47",
                "commit_sha": "ea51228293ef133eefe870eb5e6bf26d3efc7a9b",
                "title": "Rollout https://cv.butakov.su with <siteKey>",
                "summary": "Rolled out https://cv.butakov.su wired to https://captcha.butakov.su.",
                "raw_evidence": {
                    "slug": "kube-lvl47-cv-butakov-su-rollout-2026-12-19",
                    "content": "# Evidence\n\n- Already wrapped `https://cv.butakov.su`, `/<siteKey>/`, and `ops@example.com`.\n",
                },
                "source_page": {
                    "slug": "kube-lvl47-cv-butakov-su-rollout-2026-12-19",
                    "title": "Rollout https://cv.butakov.su with <siteKey>",
                    "tags": ["kube-lvl47", "cap"],
                    "summary_bullets": [
                        "Public app at https://cv.butakov.su validates via https://captcha.butakov.su.",
                    ],
                    "key_claims": [
                        "Endpoint /server/keys/<siteKey> and /<siteKey>/ verify tokens.",
                        "Contact `ops@example.com` via <https://captcha.butakov.su>.",
                    ],
                    "related": ["factory-topic"],
                },
                "topic_updates": [
                    {
                        "category": "topics",
                        "slug": "factory-topic",
                        "section": "Updates",
                        "bullets": [
                            "Verified `https://cv.butakov.su` and `/<siteKey>/` for `ops@example.com`.",
                        ],
                        "tags": ["kube-lvl47"],
                    }
                ],
            }
            delta = validate_wiki_delta(delta_raw)
            pf = preflight_wiki_delta_markdown(delta, cfg=cfg)
            self.assertTrue(pf["ok"])
            self.assertTrue(pf["sanitized"])

            ledger = FactoryLedger(db_path=base / "state.db")
            ledger.enqueue_wiki_delta(
                delta["receipt_id"],
                delta,
                lane_id=delta["lane_id"],
                repo_name=delta["repo_name"],
                commit_sha=delta["commit_sha"],
                title=delta["title"],
            )
            res = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "applied")

            src_text = (hub / "RW" / "sources" / "kube-lvl47-cv-butakov-su-rollout-2026-12-19.md").read_text(encoding="utf-8")
            self.assertIn("title: Rollout https://cv.butakov.su with <siteKey>", src_text)
            self.assertIn("# Rollout `https://cv.butakov.su` with `<siteKey>`", src_text)
            self.assertIn("/server/keys/`<siteKey>`", src_text)
            self.assertIn("/`<siteKey>`/", src_text)
            self.assertNotIn("``", src_text)

            topic_text = (hub / "RW" / "topics" / "factory-topic.md").read_text(encoding="utf-8")
            self.assertIn("- Existing line with https://old-topic.example and <oldTag>.", topic_text)
            self.assertIn("Verified `https://cv.butakov.su` and `/<siteKey>/` for `ops@example.com`.", topic_text)
            self.assertNotIn("``", topic_text)

            ev_text = (hub / "RW" / "raw-evidence" / "kube-lvl47-cv-butakov-su-rollout-2026-12-19.md").read_text(encoding="utf-8")
            self.assertIn("Already wrapped `https://cv.butakov.su`, `/<siteKey>/`, and `ops@example.com`.", ev_text)
            self.assertNotIn("``", ev_text)

            log_text = (hub / "RW" / "log.md").read_text(encoding="utf-8")
            self.assertIn("- notes: Legacy https://old.example <old>", log_text)
            self.assertIn("`https://cv.butakov.su`", log_text)

            index_text = (hub / "RW" / "index.md").read_text(encoding="utf-8")
            self.assertIn("- [[initial-source]] — legacy https://old-index.example", index_text)
            self.assertIn("`https://captcha.butakov.su`", index_text)

    def test_wiki_enqueue_replace_and_worker_relay(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-replace-") as td:
            base = Path(td)
            db = base / "state.db"
            cfg_path = base / "wiki.json"
            cfg_path.write_text(json.dumps({"wiki_dir": str(base / "missing-hub")}), encoding="utf-8")
            env = {**os.environ, "FACTORY_WIKI_CONFIG": str(cfg_path)}
            ledger = FactoryLedger(db_path=db)

            d1 = validate_wiki_delta(_sample_delta(401, lane_id="lane-rep", commit_sha="1111111111112222"))
            rec1, created1, replaced1 = enqueue_wiki_delta_receipt(ledger, d1)
            self.assertTrue(created1)
            self.assertFalse(replaced1)
            orig_created_at = rec1.created_at

            # Simulate failed receipt with open alert.
            ledger.claim_next_wiki_queue_item()
            ledger.fail_wiki_queue_item(rec1.receipt_id, "boom", retryable=False, max_attempts=1)
            alert, _ = ledger.open_alert(
                f"Wiki delta failed: {rec1.title}",
                source="wiki_queue_failed",
                lane_id=rec1.lane_id,
                dedupe_key=f"wiki_queue:{rec1.receipt_id}",
                body="boom",
            )

            d2 = _sample_delta(402, lane_id="lane-rep", commit_sha="1111111111112222")
            d2["receipt_id"] = rec1.receipt_id
            d2["title"] = "Replaced title"
            d2["summary"] = "Replaced summary"
            d2_file = base / "d2.json"
            d2_file.write_text(json.dumps(d2), encoding="utf-8")

            # Without --replace, existing row is unchanged.
            no_rep = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "wiki", "enqueue", str(d2_file), "--no-relay"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(no_rep.returncode, 0, no_rep.stdout)
            no_rep_out = json.loads(no_rep.stdout)
            self.assertFalse(no_rep_out["created"])
            self.assertFalse(no_rep_out["replaced"])
            self.assertEqual(ledger.get_wiki_queue_item(rec1.receipt_id).status, "failed")

            # With --replace, failed row is overwritten and reset while preserving created_at and open alert.
            rep = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db),
                    "wiki",
                    "enqueue",
                    str(d2_file),
                    "--no-relay",
                    "--replace",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(rep.returncode, 0, rep.stdout)
            rep_out = json.loads(rep.stdout)
            self.assertTrue(rep_out["ok"])
            self.assertFalse(rep_out["created"])
            self.assertTrue(rep_out["replaced"])
            updated = ledger.get_wiki_queue_item(rec1.receipt_id)
            self.assertEqual(updated.status, "pending")
            self.assertEqual(updated.attempts, 0)
            self.assertEqual(updated.last_error, "")
            self.assertEqual(updated.title, "Replaced title")
            self.assertEqual(updated.created_at, orig_created_at)
            self.assertEqual([a.alert_id for a in ledger.list_alerts(open_only=True)], [alert.alert_id])

            # Replace pending row succeeds.
            d3 = validate_wiki_delta({**d2, "title": "Replaced pending"})
            rec3, created3, replaced3 = enqueue_wiki_delta_receipt(ledger, d3, replace=True)
            self.assertFalse(created3)
            self.assertTrue(replaced3)
            self.assertEqual(rec3.title, "Replaced pending")

            # Reject replacing processing, applied, and relayed rows.
            ledger.claim_next_wiki_queue_item()
            with self.assertRaises(WikiValidationError):
                enqueue_wiki_delta_receipt(ledger, d3, replace=True)

            bad_cli = subprocess.run(
                [
                    sys.executable,
                    str(FACTORY_CTL),
                    "--db",
                    str(db),
                    "wiki",
                    "enqueue",
                    str(d2_file),
                    "--no-relay",
                    "--replace",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(bad_cli.returncode, 1)
            self.assertFalse(json.loads(bad_cli.stdout)["ok"])

            ledger.complete_wiki_queue_item(rec1.receipt_id, applied_sha="deadbeef")
            with self.assertRaises(ValueError):
                ledger.enqueue_wiki_delta(rec1.receipt_id, d3, title="Nope", replace=True)

            d_rel = validate_wiki_delta(_sample_delta(403, lane_id="lane-rel", commit_sha="3333333333334444"))
            ledger.enqueue_wiki_delta(d_rel["receipt_id"], d_rel, status="pending_relay", title=d_rel["title"])
            ledger.mark_wiki_queue_relayed(d_rel["receipt_id"])
            with self.assertRaises(WikiValidationError):
                enqueue_wiki_delta_receipt(ledger, d_rel, replace=True)

            # Worker relay forwards --replace only when requested.
            seen_argv: list[list[str]] = []

            def _fake_run(_machine: str, argv: list[str], _timeout: float) -> dict[str, object]:
                seen_argv.append(list(argv))
                return {"ok": True}

            ok1, _ = relay_wiki_delta_to_master("bay-claw", d_rel, run_fn=_fake_run)
            ok2, _ = relay_wiki_delta_to_master("bay-claw", d_rel, replace=True, run_fn=_fake_run)
            self.assertTrue(ok1 and ok2)
            self.assertNotIn("--replace", seen_argv[0])
            self.assertIn("--replace", seen_argv[1])

    def test_wiki_drop_removes_item_and_reconciles_alerts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-drop-") as td:
            base = Path(td)
            db = base / "state.db"
            cfg_path = base / "wiki.json"
            cfg_path.write_text(json.dumps({"wiki_dir": str(base / "missing-hub")}), encoding="utf-8")
            env = {**os.environ, "FACTORY_WIKI_CONFIG": str(cfg_path)}
            ledger = FactoryLedger(db_path=db)

            # Two failed receipts sharing a lane: dropping one must only close its own keyed alert.
            d1 = validate_wiki_delta(_sample_delta(501, lane_id="lane-shared", commit_sha="aaaa11111111"))
            d2 = validate_wiki_delta(_sample_delta(502, lane_id="lane-shared", commit_sha="bbbb22222222"))
            ledger.enqueue_wiki_delta(d1["receipt_id"], d1, lane_id="lane-shared", title=d1["title"])
            ledger.enqueue_wiki_delta(d2["receipt_id"], d2, lane_id="lane-shared", title=d2["title"])
            ledger.claim_next_wiki_queue_item()
            ledger.fail_wiki_queue_item(d1["receipt_id"], "err1", retryable=False, max_attempts=1)
            ledger.claim_next_wiki_queue_item()
            ledger.fail_wiki_queue_item(d2["receipt_id"], "err2", retryable=False, max_attempts=1)
            ledger.open_alert(
                f"Wiki delta failed: {d1['title']}",
                source="wiki_queue_failed",
                lane_id="lane-shared",
                dedupe_key=f"wiki_queue:{d1['receipt_id']}",
                body="err1",
            )
            a2, _ = ledger.open_alert(
                f"Wiki delta failed: {d2['title']}",
                source="wiki_queue_failed",
                lane_id="lane-shared",
                dedupe_key=f"wiki_queue:{d2['receipt_id']}",
                body="err2",
            )

            drop_proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "wiki", "drop", d1["receipt_id"], "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(drop_proc.returncode, 0, drop_proc.stdout)
            drop_out = json.loads(drop_proc.stdout)
            self.assertTrue(drop_out["ok"])
            self.assertTrue(drop_out["dropped"])
            self.assertEqual(drop_out["previous_status"], "failed")
            self.assertEqual(drop_out["alerts_resolved"], 1)
            self.assertIsNone(ledger.get_wiki_queue_item(d1["receipt_id"]))
            self.assertEqual([a.alert_id for a in ledger.list_alerts(open_only=True)], [a2.alert_id])

            # Legacy unkeyed alert: shared title stays open until last matching failed item drops.
            d3_raw = _sample_delta(503, lane_id="lane-leg", commit_sha="cccc33333333")
            d4_raw = _sample_delta(504, lane_id="lane-leg", commit_sha="dddd44444444")
            d3_raw["title"] = "Shared Failed Title"
            d4_raw["title"] = "Shared Failed Title"
            d3 = validate_wiki_delta(d3_raw)
            d4 = validate_wiki_delta(d4_raw)
            ledger.enqueue_wiki_delta(d3["receipt_id"], d3, lane_id="lane-leg", title=d3["title"])
            ledger.enqueue_wiki_delta(d4["receipt_id"], d4, lane_id="lane-leg", title=d4["title"])
            ledger.claim_next_wiki_queue_item()
            ledger.fail_wiki_queue_item(d3["receipt_id"], "e3", retryable=False, max_attempts=1)
            ledger.claim_next_wiki_queue_item()
            ledger.fail_wiki_queue_item(d4["receipt_id"], "e4", retryable=False, max_attempts=1)
            leg_alert, _ = ledger.open_alert(
                "Wiki delta failed: Shared Failed Title",
                source="wiki_queue_failed",
                lane_id=None,
                dedupe_key="",
                body="legacy",
            )
            r3 = drop_wiki_queue_item(ledger, d3["receipt_id"])
            self.assertEqual(r3["alerts_resolved"], 0)
            self.assertIn(leg_alert.alert_id, [a.alert_id for a in ledger.list_alerts(open_only=True)])
            r4 = drop_wiki_queue_item(ledger, d4["receipt_id"])
            self.assertEqual(r4["alerts_resolved"], 1)
            self.assertNotIn(leg_alert.alert_id, [a.alert_id for a in ledger.list_alerts(open_only=True)])

            # Dropping pending, pending_relay, and relayed succeeds.
            d_p = validate_wiki_delta(_sample_delta(505, lane_id="lane-p"))
            ledger.enqueue_wiki_delta(d_p["receipt_id"], d_p, status="pending", title=d_p["title"])
            self.assertEqual(drop_wiki_queue_item(ledger, d_p["receipt_id"])["previous_status"], "pending")

            d_pr = validate_wiki_delta(_sample_delta(506, lane_id="lane-pr"))
            ledger.enqueue_wiki_delta(d_pr["receipt_id"], d_pr, status="pending_relay", title=d_pr["title"])
            self.assertEqual(drop_wiki_queue_item(ledger, d_pr["receipt_id"])["previous_status"], "pending_relay")

            d_rl = validate_wiki_delta(_sample_delta(507, lane_id="lane-rl"))
            ledger.enqueue_wiki_delta(d_rl["receipt_id"], d_rl, status="pending_relay", title=d_rl["title"])
            ledger.mark_wiki_queue_relayed(d_rl["receipt_id"])
            self.assertEqual(drop_wiki_queue_item(ledger, d_rl["receipt_id"])["previous_status"], "relayed")

            # Reject dropping processing, applied, and unknown receipt IDs.
            d_busy = validate_wiki_delta(_sample_delta(508, lane_id="lane-busy"))
            ledger.enqueue_wiki_delta(d_busy["receipt_id"], d_busy, status="pending", title=d_busy["title"])
            ledger.claim_next_wiki_queue_item()
            with self.assertRaises(WikiValidationError):
                drop_wiki_queue_item(ledger, d_busy["receipt_id"])

            ledger.complete_wiki_queue_item(d_busy["receipt_id"], applied_sha="cafebabe")
            bad_drop = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "wiki", "drop", d_busy["receipt_id"], "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(bad_drop.returncode, 1)
            self.assertFalse(json.loads(bad_drop.stdout)["ok"])

            unk_drop = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(db), "wiki", "drop", "missing:0000", "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(unk_drop.returncode, 1)
            self.assertFalse(json.loads(unk_drop.stdout)["ok"])

            # Verify wiki_delta_dropped event recorded.
            events = ledger.list_events(kind="wiki_delta_dropped")
            dropped_ids = {e.payload["receipt_id"] for e in events}
            self.assertIn(d1["receipt_id"], dropped_ids)
            self.assertIn(d_rl["receipt_id"], dropped_ids)

    def test_timeout_is_retryable_with_backoff_and_self_heals_after_cooldown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-timeout-heal-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(
                wiki_dir=hub,
                remote_url=str(bare),
                branch="main",
                max_attempts=2,
                retry_backoff_base_s=30.0,
                retry_backoff_max_s=120.0,
                failed_transient_cooldown_s=600.0,
            )
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(601, lane_id="lane-timeout"))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-timeout", title=delta["title"])

            # Attempt 1: raw subprocess.TimeoutExpired on fetch -> must stay pending (retryable=True) with backoff.
            with mock.patch(
                "lib.wiki_hub._run_git",
                side_effect=subprocess.TimeoutExpired(["git", "fetch", "origin", "main"], 60.0),
            ):
                res1 = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertFalse(res1["ok"])
            self.assertTrue(res1["retryable"])
            self.assertEqual(res1["error_kind"], "transient")
            rec1 = ledger.get_wiki_queue_item(delta["receipt_id"])
            self.assertIsNotNone(rec1)
            self.assertEqual(rec1.status, "pending")
            self.assertEqual(rec1.attempts, 1)
            self.assertEqual(rec1.error_kind, "transient")
            self.assertIsNotNone(rec1.next_retry_at)
            self.assertGreater(rec1.next_retry_at, time.time())
            self.assertEqual(ledger.list_alerts(open_only=True), [])

            # During backoff window: daemon tick skips it and has_due_wiki_queue_work() is False.
            self.assertFalse(ledger.has_due_wiki_queue_work(include_transient_heal=True))
            res_idle = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res_idle["ok"])
            self.assertEqual(res_idle["action"], "idle")

            # Attempt 2 (manual ignore_backoff=True): still timing out -> hits max_attempts=2, marks failed + opens alert, sets cooldown.
            with mock.patch(
                "lib.wiki_hub._run_git",
                side_effect=subprocess.TimeoutExpired(["git", "fetch", "origin", "main"], 60.0),
            ):
                res2 = process_next_wiki_delta(
                    ledger,
                    cfg,
                    push=True,
                    ignore_backoff=True,
                    run_markdownlint=lambda _w, _f: (True, ""),
                )
            self.assertFalse(res2["ok"])
            self.assertTrue(res2["retryable"])
            rec2 = ledger.get_wiki_queue_item(delta["receipt_id"])
            self.assertIsNotNone(rec2)
            self.assertEqual(rec2.status, "failed")
            self.assertEqual(rec2.error_kind, "transient")
            self.assertIsNotNone(rec2.next_retry_at)
            alerts = [a for a in ledger.list_alerts(open_only=True) if a.source == "wiki_queue_failed"]
            self.assertEqual(len(alerts), 1)
            self.assertIn("auto-retrying every 600s", alerts[0].body)

            # While cooldown is active, daemon does not spin.
            self.assertFalse(ledger.has_due_wiki_queue_work(include_transient_heal=True))
            self.assertEqual(
                process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))["action"],
                "idle",
            )

            # Also add a validation-failed item to verify it NEVER auto-retries even when transient heals.
            val_delta = validate_wiki_delta(_sample_delta(602, lane_id="lane-val"))
            ledger.enqueue_wiki_delta(val_delta["receipt_id"], val_delta, lane_id="lane-val", title=val_delta["title"])
            res_val = process_next_wiki_delta(
                ledger,
                cfg,
                push=True,
                run_markdownlint=lambda _w, _f: (False, "MD034 bare url"),
            )
            self.assertFalse(res_val["ok"])
            self.assertFalse(res_val["retryable"])
            self.assertEqual(ledger.get_wiki_queue_item(val_delta["receipt_id"]).error_kind, "validation")

            # Expire transient cooldown -> daemon wakes, applies delta, and auto-resolves wiki_queue_failed alert!
            with ledger._connect() as conn:
                conn.execute(
                    "UPDATE wiki_queue SET next_retry_at = ? WHERE receipt_id = ?",
                    (time.time() - 5.0, delta["receipt_id"]),
                )
            self.assertTrue(ledger.has_due_wiki_queue_work(include_transient_heal=True))
            res_heal = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res_heal["ok"], res_heal)
            self.assertEqual(res_heal["action"], "applied")
            self.assertEqual(res_heal["receipt_id"], delta["receipt_id"])
            self.assertEqual(res_heal["alerts_resolved"], 1)

            # Validation-failed item remains untouched and not due for auto-retry.
            self.assertFalse(ledger.has_due_wiki_queue_work(include_transient_heal=True))
            self.assertEqual(ledger.get_wiki_queue_item(val_delta["receipt_id"]).status, "failed")

    def test_push_timeout_idempotency_via_receipt_trailer_avoids_duplicate_commits(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-push-idemp-") as td:
            base = Path(td)
            bare, _ = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", max_attempts=3)
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(603, lane_id="lane-push-to"))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-push-to", title=delta["title"])

            orig_run_git = __import__("lib.wiki_hub", fromlist=["_run_git"])._run_git
            simulated = {"timed_out": False}

            def _push_lands_then_timeouts(args, *, cwd=None, timeout_s=30.0):
                if args and args[0] == "push" and not simulated["timed_out"]:
                    simulated["timed_out"] = True
                    # Actually land the push on origin/main, then report a client-side timeout and hide ls-remote once.
                    real = orig_run_git(args, cwd=cwd, timeout_s=timeout_s)
                    assert real.returncode == 0, real.stderr
                    return subprocess.CompletedProcess(["git", *args], 124, stdout="", stderr="timed out after 60.0s")
                if args and args[0] == "ls-remote" and simulated["timed_out"]:
                    simulated["timed_out"] = False
                    return subprocess.CompletedProcess(["git", *args], 124, stdout="", stderr="ls-remote timed out")
                return orig_run_git(args, cwd=cwd, timeout_s=timeout_s)

            with mock.patch("lib.wiki_hub._run_git", side_effect=_push_lands_then_timeouts):
                res_fail = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertFalse(res_fail["ok"])
            self.assertTrue(res_fail["retryable"])
            commits_after_first = _git(["rev-list", "--count", "refs/heads/main"], cwd=bare)

            # Retry immediately with ignore_backoff=True: detects Factory-Wiki-Receipt trailer on origin/main and does NOT duplicate!
            res_retry = process_next_wiki_delta(
                ledger,
                cfg,
                push=True,
                ignore_backoff=True,
                run_markdownlint=lambda _w, _f: (True, ""),
            )
            self.assertTrue(res_retry["ok"], res_retry)
            self.assertEqual(res_retry["action"], "applied")
            self.assertTrue(res_retry["already_on_remote"])
            self.assertEqual(_git(["rev-list", "--count", "refs/heads/main"], cwd=bare), commits_after_first)
            log_text = (hub / "RW" / "log.md").read_text(encoding="utf-8")
            self.assertEqual(log_text.count("ingest | Lane 603 delivery"), 1)

            # Prefix of an existing receipt_id must NOT falsely match _find_existing_receipt_commit.
            from lib.wiki_hub import _find_existing_receipt_commit

            self.assertIsNotNone(_find_existing_receipt_commit(hub, "origin/main", delta["receipt_id"]))
            self.assertIsNone(_find_existing_receipt_commit(hub, "origin/main", delta["receipt_id"][:-1]))

    def test_multi_nff_conflicts_and_legacy_transient_heal_and_sync_timeout(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-nff-legacy-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main", nff_push_retries=3)
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            # ensure_wiki_hub_synced catches TimeoutExpired cleanly instead of raising.
            orig_run_git = __import__("lib.wiki_hub", fromlist=["_run_git"])._run_git

            def _fetch_timeout(args, *, cwd=None, timeout_s=30.0):
                if args and args[0] == "fetch":
                    raise subprocess.TimeoutExpired(["git", "fetch", "origin", "main"], 60.0)
                return orig_run_git(args, cwd=cwd, timeout_s=timeout_s)

            with mock.patch("lib.wiki_hub._run_git", side_effect=_fetch_timeout):
                sync_res = ensure_wiki_hub_synced(cfg)
            self.assertFalse(sync_res["ok"])
            self.assertEqual(sync_res["action"], "fetch_failed")

            ledger = FactoryLedger(db_path=base / "state.db")
            delta = validate_wiki_delta(_sample_delta(604, lane_id="lane-nff2"))
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="lane-nff2", title=delta["title"])

            # Simulate 2 consecutive non-fast-forward rejections (previously failed after 1 retry).
            nff_count = {"n": 0}

            def _two_nff_pushes(args, *, cwd=None, timeout_s=30.0):
                if args and args[0] == "push" and nff_count["n"] < 2:
                    nff_count["n"] += 1
                    idx = nff_count["n"]
                    (seed / "RW" / "entities").mkdir(exist_ok=True)
                    (seed / "RW" / "entities" / f"obs-{idx}.md").write_text(
                        f"---\ntype: entity\ntitle: Obs {idx}\ncreated: 2026-12-23\nupdated: 2026-12-23\n"
                        f"status: stub\nsources: []\ntags: []\n---\n\n# Obs {idx}\n",
                        encoding="utf-8",
                    )
                    _git(["add", f"RW/entities/obs-{idx}.md"], cwd=seed)
                    _git(["commit", "-m", f"concurrent push {idx}"], cwd=seed)
                    _git(["push", "origin", "main"], cwd=seed)
                return orig_run_git(args, cwd=cwd, timeout_s=timeout_s)

            with mock.patch("lib.wiki_hub._run_git", side_effect=_two_nff_pushes):
                res = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "applied")
            self.assertEqual(nff_count["n"], 2)

            # Simulate legacy failed row (error_kind='', next_retry_at=NULL, timeout error older than 60s) -> auto-heals!
            legacy = validate_wiki_delta(_sample_delta(605, lane_id="lane-legacy-to"))
            ledger.enqueue_wiki_delta(legacy["receipt_id"], legacy, lane_id="lane-legacy-to", title=legacy["title"])
            with ledger._connect() as conn:
                conn.execute(
                    """
                    UPDATE wiki_queue
                    SET status = 'failed', attempts = 1, error_kind = '', next_retry_at = NULL,
                        last_error = ?, updated_at = ?
                    WHERE receipt_id = ?
                    """,
                    (
                        "Command '['git', '-C', '/tmp/x', 'fetch', 'origin', 'main']' timed out after 30.0 seconds",
                        time.time() - 120.0,
                        legacy["receipt_id"],
                    ),
                )
            ledger.open_alert(
                f"Wiki delta failed: {legacy['title']}",
                source="wiki_queue_failed",
                lane_id="lane-legacy-to",
                dedupe_key=f"wiki_queue:{legacy['receipt_id']}",
                body="timed out after 30.0 seconds",
            )
            self.assertTrue(ledger.has_due_wiki_queue_work(include_transient_heal=True))
            res_leg = process_next_wiki_delta(ledger, cfg, push=True, run_markdownlint=lambda _w, _f: (True, ""))
            self.assertTrue(res_leg["ok"], res_leg)
            self.assertEqual(res_leg["action"], "applied")
            self.assertEqual(res_leg["alerts_resolved"], 1)

            # drain_wiki_queue breaks cleanly on retryable failure instead of tight-looping.
            d_fail = validate_wiki_delta(_sample_delta(606, lane_id="lane-drain-stop"))
            ledger.enqueue_wiki_delta(d_fail["receipt_id"], d_fail, lane_id="lane-drain-stop", title=d_fail["title"])
            with mock.patch(
                "lib.wiki_hub._run_git",
                side_effect=subprocess.TimeoutExpired(["git", "fetch", "origin", "main"], 60.0),
            ):
                drained = drain_wiki_queue(
                    ledger,
                    cfg,
                    max_items=10,
                    push=True,
                    ignore_backoff=True,
                    run_markdownlint=lambda _w, _f: (True, ""),
                )
            self.assertFalse(drained["ok"])
            self.assertEqual(drained["processed_count"], 1)
            self.assertEqual(ledger.get_wiki_queue_item(d_fail["receipt_id"]).attempts, 1)

    @unittest.skipUnless(find_markdownlint() is not None, "markdownlint-cli2 required")
    def test_topic_update_reuses_h3_subsection_and_avoids_md024_duplicate_heading(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wiki-md024-") as td:
            base = Path(td)
            bare, seed = _create_wiki_origin(base)
            # Create a topic page matching ansible-kuber-upgrade.md with an H3 subsection
            # and a fenced code block containing a decoy heading.
            topic_file = seed / "RW" / "topics" / "ansible-kuber-upgrade.md"
            topic_file.write_text(
                "---\n"
                "type: topic\n"
                "title: Ansible Kubernetes Upgrade\n"
                "created: 2026-12-16\n"
                "updated: 2026-12-16\n"
                "status: stable\n"
                "sources: [initial-source]\n"
                "tags: [ansible]\n"
                "---\n\n"
                "# Ansible Kubernetes Upgrade\n\n"
                "## Operational contract\n\n"
                "```markdown\n"
                "## Addon pin alignment and cross-repo compatibility\n"
                "```\n\n"
                "### Addon pin alignment and cross-repo compatibility\n\n"
                "- Existing pin sync note.\n\n"
                "## Live fleet baseline\n\n"
                "- Existing baseline note.\n\n"
                "## Related\n\n"
                "- [[initial-source]]\n",
                encoding="utf-8",
            )
            _git(["add", "RW/topics/ansible-kuber-upgrade.md"], cwd=seed)
            _git(["commit", "-m", "add ansible-kuber-upgrade topic"], cwd=seed)
            _git(["push", "origin", "main"], cwd=seed)

            hub = base / "hub"
            cfg = WikiHubConfig(wiki_dir=hub, remote_url=str(bare), branch="main")
            init_wiki_hub(cfg, clone=True, config_path=base / "wiki.json")
            _git(["config", "user.email", "w@example.com"], cwd=hub)
            _git(["config", "user.name", "W"], cwd=hub)

            ledger = FactoryLedger(db_path=base / "state.db")
            delta_raw = _sample_delta(701, lane_id="ansible-lxix")
            delta_raw["topic_updates"] = [
                {
                    "category": "topics",
                    "slug": "ansible-kuber-upgrade",
                    "title": "Ansible Kubernetes Upgrade",
                    "section": "Addon pin alignment and cross-repo compatibility",
                    "bullets": ["2026-12-23 cert-manager v1.22.0 pin sync verified."],
                    "tags": ["ansible", "cert-manager"],
                    "related": ["lane-701-delivery"],
                },
                {
                    "category": "topics",
                    "slug": "ansible-kuber-upgrade",
                    "title": "Ansible Kubernetes Upgrade",
                    "section": "Ansible Kubernetes Upgrade",
                    "bullets": ["H1-colliding section falls back cleanly to Updates."],
                    "tags": ["ansible"],
                    "related": [],
                },
            ]
            delta = validate_wiki_delta(delta_raw)
            ledger.enqueue_wiki_delta(delta["receipt_id"], delta, lane_id="ansible-lxix", title=delta["title"])

            res = process_next_wiki_delta(ledger, cfg, push=True)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["action"], "applied")

            updated = (hub / "RW" / "topics" / "ansible-kuber-upgrade.md").read_text(encoding="utf-8")
            self.assertEqual(updated.count("Addon pin alignment and cross-repo compatibility"), 2)  # 1 in fence + 1 H3
            self.assertIn(
                "### Addon pin alignment and cross-repo compatibility\n\n"
                "- Existing pin sync note.\n"
                "- 2026-12-23 cert-manager v1.22.0 pin sync verified.\n\n"
                "## Live fleet baseline",
                updated,
            )
            self.assertIn("## Updates\n\n- H1-colliding section falls back cleanly to Updates.", updated)

            # Double-H1 fallback must terminate cleanly without recursion when both Updates and Additional updates are H1s.
            from lib.wiki_hub import _ensure_section_bullets

            double_h1 = "# Updates\n\n# Additional updates\n"
            rendered_h1 = _ensure_section_bullets(double_h1, "Updates", ["Safe fallback bullet."])
            self.assertIn("## Updates 2\n\n- Safe fallback bullet.", rendered_h1)


if __name__ == "__main__":
    unittest.main()
