from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib import jev_watch as jw_mod
from lib.beads import BeadIssue
from lib.jevgate_single import DEFAULT_MODEL
from lib.ledger import FactoryLedger


class _FakeHttpResponse:
    def __init__(self, payload: object) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> "_FakeHttpResponse":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class JevWatchConfigAndParserTests(unittest.TestCase):
    def test_config_save_load_clamping_and_env_pause(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-cfg-") as td:
            cfg_path = Path(td) / "jev-watch.json"
            cfg = jw_mod.JevWatchConfig(
                enabled=True,
                paused=False,
                mode="propose",
                auto_close_resolved=False,
                dotfiles_repo="/tmp/fake-dotfiles",
                models_url="https://example.test/v1/models",
                poll_interval_s=3600.0,
                timeout_s=20.0,
                sync_dolt=False,
            )
            saved = jw_mod.save_jev_watch_config(cfg, cfg_path)
            self.assertEqual(saved, cfg_path)
            loaded = jw_mod.load_jev_watch_config(cfg_path)
            self.assertEqual(loaded, cfg)
            self.assertFalse(loaded.effective_paused)

            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "true"}):
                self.assertTrue(loaded.effective_paused)
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "1"}):
                self.assertTrue(loaded.effective_paused)
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "yes"}):
                self.assertTrue(loaded.effective_paused)
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "on"}):
                self.assertTrue(loaded.effective_paused)

            paused_cfg = jw_mod.JevWatchConfig(enabled=True, paused=True)
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_PAUSED": "0"}):
                self.assertFalse(paused_cfg.effective_paused)

            cfg_path.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "mode": "auto_fix",
                        "poll_interval_s": 5,
                        "timeout_s": 999,
                        "models_url": "file:///etc/passwd",
                    }
                ),
                encoding="utf-8",
            )
            clamped = jw_mod.load_jev_watch_config(cfg_path)
            self.assertEqual(clamped.mode, "propose")
            self.assertEqual(clamped.poll_interval_s, 60.0)
            self.assertEqual(clamped.timeout_s, 120.0)
            self.assertEqual(clamped.models_url, jw_mod.DEFAULT_MODELS_URL)

            cfg_path.write_text(json.dumps({"timeout_s": 0.1, "poll_interval_s": -10}), encoding="utf-8")
            low_clamped = jw_mod.load_jev_watch_config(cfg_path)
            self.assertEqual(low_clamped.timeout_s, 1.0)
            self.assertEqual(low_clamped.poll_interval_s, 60.0)

    def test_resolve_config_path_and_get_configured_pinned_model(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-paths-") as td:
            root = Path(td)
            env_cfg = root / "env-jev-watch.json"
            with mock.patch.dict(os.environ, {"FACTORY_JEV_WATCH_CONFIG": str(env_cfg)}):
                self.assertEqual(jw_mod.resolve_jev_watch_config_path(), env_cfg)
                explicit = root / "explicit.json"
                self.assertEqual(jw_mod.resolve_jev_watch_config_path(explicit), explicit)

            jev_json = root / "jev.json"
            self.assertEqual(jw_mod.get_configured_pinned_model(jev_json), DEFAULT_MODEL)
            jev_json.write_text(json.dumps({"model": "jev-1.14.0"}), encoding="utf-8")
            self.assertEqual(jw_mod.get_configured_pinned_model(jev_json), "jev-1.14.0")

    def test_semver_and_is_newer_jev_version(self) -> None:
        self.assertEqual(jw_mod.parse_jev_semver("jev-1.13.0"), (1, 13, 0))
        self.assertEqual(jw_mod.parse_jev_semver("jev-1.14"), (1, 14, 0))
        self.assertEqual(jw_mod.parse_jev_semver("jev-1.16.0"), (1, 16, 0))
        self.assertIsNone(jw_mod.parse_jev_semver("jev-latest"))
        self.assertIsNone(jw_mod.parse_jev_semver("jev-preview"))
        self.assertIsNone(jw_mod.parse_jev_semver("jev-1.14.0-preview"))
        self.assertIsNone(jw_mod.parse_jev_semver("jev-1.14-rc1"))

        self.assertTrue(jw_mod.is_newer_jev_version("jev-1.14", "jev-1.13.0"))
        self.assertTrue(jw_mod.is_newer_jev_version("jev-1.16.0", "jev-1.14"))
        self.assertFalse(jw_mod.is_newer_jev_version("jev-1.14.0", "jev-1.14"))
        self.assertFalse(jw_mod.is_newer_jev_version("jev-1.13.0", "jev-1.14.0"))
        self.assertFalse(jw_mod.is_newer_jev_version("jev-latest", "jev-1.13.0"))
        self.assertFalse(jw_mod.is_newer_jev_version("jev-1.16.0", "jev-preview"))

    def test_parse_typesafe_models_payload_shapes(self) -> None:
        openapi_payload = {
            "data": [
                {"id": "jev-1.13.0", "lts": True, "aliases": ["jev-latest"]},
                {"id": "jev-1.14", "tier": "lts", "deprecated": True, "deprecation_date": "2027-01-15"},
                {"id": "jev-1.16.0", "status": "active"},
                {"id": "jev-preview", "points_to": "jev-1.16.0"},
            ]
        }
        parsed = jw_mod.parse_typesafe_models_payload(openapi_payload)
        self.assertEqual(parsed["raw_count"], 4)
        self.assertEqual(parsed["pinned_ids"], ["jev-1.13.0", "jev-1.14", "jev-1.16.0"])
        self.assertEqual(parsed["aliases"]["jev-latest"], "jev-1.13.0")
        self.assertEqual(parsed["aliases"]["jev-preview"], "jev-1.16.0")
        self.assertEqual(parsed["deprecated_ids"], ["jev-1.14"])
        self.assertEqual(parsed["lts_ids"], ["jev-1.13.0", "jev-1.14"])

        models_key_payload = {
            "models": [
                {"name": "jev-1.13.0", "status": "retiring", "retirement_date": "2027-03-01"},
                {"name": "jev-1.15.0", "ltsafe": True},
                {"name": "jev-latest", "resolved_model": "jev-1.15.0"},
            ]
        }
        parsed_models = jw_mod.parse_typesafe_models_payload(models_key_payload)
        self.assertEqual(parsed_models["pinned_ids"], ["jev-1.13.0", "jev-1.15.0"])
        self.assertEqual(parsed_models["deprecated_ids"], ["jev-1.13.0"])
        self.assertEqual(parsed_models["lts_ids"], ["jev-1.15.0"])
        self.assertEqual(parsed_models["aliases"]["jev-latest"], "jev-1.15.0")

        list_payload = ["jev-1.16.0", "jev-1.13.0", "jev-latest", "jev-1.14"]
        parsed_list = jw_mod.parse_typesafe_models_payload(list_payload)
        self.assertEqual(parsed_list["raw_count"], 4)
        self.assertEqual(parsed_list["pinned_ids"], ["jev-1.13.0", "jev-1.14", "jev-1.16.0"])
        self.assertEqual(parsed_list["aliases"], {"jev-latest": ""})
        self.assertEqual(parsed_list["deprecated_ids"], [])

    def test_fetch_typesafe_models_missing_key_and_mock_opener(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-fetch-") as td:
            missing_env = Path(td) / ".env"
            with mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "TYPESAFE_API_KEY not configured"):
                    jw_mod.fetch_typesafe_models(env_path=missing_env)

            seen: dict[str, object] = {}

            def fake_opener(req: object, timeout: float = 0.0) -> _FakeHttpResponse:
                seen["url"] = getattr(req, "full_url", "")
                seen["auth"] = req.get_header("Authorization")  # type: ignore[attr-defined]
                seen["accept"] = req.get_header("Accept")  # type: ignore[attr-defined]
                seen["timeout"] = timeout
                return _FakeHttpResponse({"data": [{"id": "jev-1.13.0"}, {"id": "jev-1.14.0"}]})

            parsed = jw_mod.fetch_typesafe_models(
                models_url="https://api.typesafe.ai/v1/models",
                api_key="ts-secret-test",
                timeout_s=12.0,
                opener=fake_opener,
            )
            self.assertEqual(seen["url"], "https://api.typesafe.ai/v1/models")
            self.assertEqual(seen["auth"], "Bearer ts-secret-test")
            self.assertEqual(seen["accept"], "application/json")
            self.assertEqual(seen["timeout"], 12.0)
            self.assertEqual(parsed["pinned_ids"], ["jev-1.13.0", "jev-1.14.0"])

    def test_analyze_jev_models_scenarios(self) -> None:
        up_to_date = jw_mod.parse_typesafe_models_payload(
            {"data": [{"id": "jev-1.13.0", "aliases": ["jev-latest"]}]}
        )
        res_ok = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=up_to_date)
        self.assertEqual(res_ok["status"], "ok")
        self.assertTrue(res_ok["pinned_present"])
        self.assertFalse(res_ok["pinned_deprecated"])
        self.assertFalse(res_ok["newer_available"])
        self.assertEqual(res_ok["findings"], [])

        newer_non_lts = jw_mod.parse_typesafe_models_payload(
            {"data": [{"id": "jev-1.13.0"}, {"id": "jev-1.16.0"}]}
        )
        res_new = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=newer_non_lts)
        self.assertEqual(res_new["status"], "warn")
        self.assertTrue(res_new["newer_available"])
        self.assertFalse(res_new["newer_lts_available"])
        self.assertEqual([f["fingerprint"] for f in res_new["findings"]], ["jev-upgrade:jev-1.16.0"])
        self.assertEqual(res_new["findings"][0]["priority"], 2)

        newer_with_lts = jw_mod.parse_typesafe_models_payload(
            {"data": [{"id": "jev-1.13.0"}, {"id": "jev-1.14.0", "lts": True}, {"id": "jev-1.16.0"}]}
        )
        res_lts = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=newer_with_lts)
        self.assertEqual(res_lts["status"], "warn")
        self.assertTrue(res_lts["newer_lts_available"])
        self.assertEqual(res_lts["latest_lts_pin"], "jev-1.14.0")
        self.assertEqual(res_lts["latest_available_pin"], "jev-1.16.0")
        self.assertEqual([f["fingerprint"] for f in res_lts["findings"]], ["jev-upgrade:jev-1.14.0"])
        self.assertTrue(res_lts["findings"][0]["meta"]["is_lts"])

        deprecated = jw_mod.parse_typesafe_models_payload(
            {"data": [{"id": "jev-1.13.0", "deprecated": True, "retirement_date": "2027-02-01"}]}
        )
        res_dep = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=deprecated)
        self.assertEqual(res_dep["status"], "fail")
        self.assertTrue(res_dep["pinned_deprecated"])
        self.assertEqual([f["fingerprint"] for f in res_dep["findings"]], ["jev-deprecated:jev-1.13.0"])
        self.assertEqual(res_dep["findings"][0]["priority"], 1)

        missing = jw_mod.parse_typesafe_models_payload({"data": [{"id": "jev-1.14.0"}]})
        res_miss = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=missing)
        self.assertEqual(res_miss["status"], "fail")
        self.assertFalse(res_miss["pinned_present"])
        self.assertEqual(
            [f["fingerprint"] for f in res_miss["findings"]],
            ["jev-missing:jev-1.13.0", "jev-upgrade:jev-1.14.0"],
        )

        empty = jw_mod.parse_typesafe_models_payload({"data": []})
        res_empty = jw_mod.analyze_jev_models(pinned_model="jev-1.13.0", payload=empty)
        self.assertEqual(res_empty["status"], "ok")
        self.assertIsNone(res_empty["pinned_present"])
        self.assertEqual(res_empty["findings"], [])


class JevWatchLedgerAndWatcherTests(unittest.TestCase):
    def test_ledger_crud_and_filtering(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-ledger-") as td:
            ledger = FactoryLedger(db_path=Path(td) / "state.db")

            self.assertIsNone(ledger.get_jev_watch_item("jev-upgrade:jev-1.14.0"))
            item = ledger.upsert_jev_watch_item(
                fingerprint="jev-upgrade:jev-1.14.0",
                source_type="upstream_release",
                model_id="jev-1.14.0",
                status="open",
                bead_id="dotfiles-10",
                repo_root="/tmp/dotfiles",
                title="Upgrade Jev",
                summary="New release",
                meta={"is_lts": True},
                now=100.0,
            )
            self.assertEqual(item["bead_id"], "dotfiles-10")
            self.assertEqual(item["meta"], {"is_lts": True})
            self.assertIsNone(item["resolved_at"])

            updated = ledger.upsert_jev_watch_item(
                fingerprint="jev-upgrade:jev-1.14.0",
                source_type="upstream_release",
                model_id="jev-1.14.0",
                status="open",
                summary="Still open",
                meta={"is_lts": True, "seen": 2},
                now=200.0,
            )
            self.assertEqual(updated["bead_id"], "dotfiles-10")
            self.assertEqual(updated["first_seen_at"], 100.0)
            self.assertEqual(updated["last_seen_at"], 200.0)
            self.assertEqual(updated["meta"]["seen"], 2)

            ledger.upsert_jev_watch_item(
                fingerprint="jev-watch-state:last_poll",
                source_type="state",
                model_id="jev-1.13.0",
                status="warn",
                now=250.0,
            )
            self.assertEqual(len(ledger.list_jev_watch_items()), 2)
            self.assertEqual(
                [r["fingerprint"] for r in ledger.list_jev_watch_items(status="open", source_type="upstream_release")],
                ["jev-upgrade:jev-1.14.0"],
            )

            self.assertTrue(
                ledger.mark_jev_watch_resolved(
                    "jev-upgrade:jev-1.14.0",
                    summary="Pin updated",
                    meta={"resolved_by": "jev-1.14.0"},
                    now=300.0,
                )
            )
            self.assertFalse(ledger.mark_jev_watch_resolved("jev-upgrade:jev-1.14.0", now=310.0))

            resolved = ledger.get_jev_watch_item("jev-upgrade:jev-1.14.0")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["status"], "resolved")
            self.assertEqual(resolved["summary"], "Pin updated")
            self.assertEqual(resolved["resolved_at"], 300.0)
            self.assertEqual(resolved["meta"]["resolved_by"], "jev-1.14.0")
            self.assertTrue(resolved["meta"]["is_lts"])

    def test_watcher_tick_lifecycle_dedupe_resolve_error_and_dolt_push(self) -> None:
        with tempfile.TemporaryDirectory(prefix="jev-watch-tick-") as td:
            root = Path(td)
            dotfiles_dir = root / "dotfiles"
            dotfiles_dir.mkdir()
            ledger = FactoryLedger(db_path=root / "state.db")

            clock = [1000.0]
            pinned = ["jev-1.13.0"]
            payload_box: list[object] = [
                jw_mod.parse_typesafe_models_payload({"data": [{"id": "jev-1.13.0"}, {"id": "jev-1.14.0"}]})
            ]
            created_calls: list[dict[str, object]] = []
            closed_calls: list[str] = []
            pushed: list[Path] = []
            fetch_calls = [0]

            def fake_fetch(**_kw: object) -> dict[str, object]:
                fetch_calls[0] += 1
                item = payload_box[0]
                if isinstance(item, BaseException):
                    raise item
                return item  # type: ignore[return-value]

            def fake_create(repo_root: Path, title: str, **kwargs: object) -> BeadIssue:
                bid = f"dotfiles-{len(created_calls) + 1}"
                created_calls.append(
                    {"id": bid, "title": title, "labels": list(kwargs.get("labels") or ()), "priority": kwargs.get("priority")}
                )
                return BeadIssue(id=bid, title=title, status="open", repo="dotfiles", repo_path=str(repo_root))

            def fake_close(_repo_root: Path, issue_id: str, **_kwargs: object) -> dict[str, object]:
                closed_calls.append(issue_id)
                return {"closed": True, "id": issue_id}

            disabled_watcher = jw_mod.JevWatcher(
                ledger,
                config=jw_mod.JevWatchConfig(enabled=False, dotfiles_repo=str(dotfiles_dir)),
                pinned_model_fn=lambda: pinned[0],
                models_fetch_fn=fake_fetch,
                bead_create_fn=fake_create,
                bead_close_fn=fake_close,
                dolt_push_fn=lambda repo: (pushed.append(repo) or True),
                clock=lambda: clock[0],
            )
            self.assertFalse(disabled_watcher.is_poll_due())
            res_disabled = disabled_watcher.tick()
            self.assertTrue(res_disabled["skipped"])
            self.assertEqual(res_disabled["reason"], "disabled")
            self.assertEqual(fetch_calls[0], 0)

            paused_watcher = jw_mod.JevWatcher(
                ledger,
                config=jw_mod.JevWatchConfig(enabled=True, paused=True, dotfiles_repo=str(dotfiles_dir)),
                pinned_model_fn=lambda: pinned[0],
                models_fetch_fn=fake_fetch,
                bead_create_fn=fake_create,
                bead_close_fn=fake_close,
                dolt_push_fn=lambda repo: (pushed.append(repo) or True),
                clock=lambda: clock[0],
            )
            self.assertFalse(paused_watcher.is_poll_due())
            res_paused = paused_watcher.tick()
            self.assertTrue(res_paused["skipped"])
            self.assertEqual(res_paused["reason"], "paused")

            watcher = jw_mod.JevWatcher(
                ledger,
                config=jw_mod.JevWatchConfig(
                    enabled=True,
                    paused=False,
                    dotfiles_repo=str(dotfiles_dir),
                    poll_interval_s=300.0,
                    sync_dolt=True,
                ),
                pinned_model_fn=lambda: pinned[0],
                models_fetch_fn=fake_fetch,
                bead_create_fn=fake_create,
                bead_close_fn=fake_close,
                dolt_push_fn=lambda repo: (pushed.append(repo) or True),
                clock=lambda: clock[0],
            )
            self.assertTrue(watcher.is_poll_due())
            res1 = watcher.tick()
            self.assertTrue(res1["ok"])
            self.assertFalse(res1["skipped"])
            self.assertEqual(res1["analysis"]["status"], "warn")
            self.assertEqual(len(res1["created_beads"]), 1)
            self.assertEqual(created_calls[0]["id"], "dotfiles-1")
            self.assertNotIn("auto-factory", created_calls[0]["labels"])
            self.assertIn("jev-watch", created_calls[0]["labels"])
            self.assertEqual(pushed, [dotfiles_dir])
            self.assertEqual(ledger.get_jev_watch_item("jev_watch_state:last_poll")["status"], "warn")
            events = ledger.list_events(kind="jev_watch_signal")
            self.assertEqual(len(events), 1)

            clock[0] += 60.0
            self.assertFalse(watcher.is_poll_due())
            res_cool = watcher.tick()
            self.assertTrue(res_cool["skipped"])
            self.assertEqual(res_cool["reason"], "poll_cooldown")
            self.assertEqual(fetch_calls[0], 1)

            res_forced = watcher.tick(force=True)
            self.assertTrue(res_forced["ok"])
            self.assertEqual(fetch_calls[0], 2)
            self.assertEqual(len(created_calls), 1)
            self.assertEqual(res_forced["created_beads"], [])
            self.assertEqual(len(pushed), 1)

            clock[0] += 400.0
            self.assertTrue(watcher.is_poll_due())
            pinned[0] = "jev-1.14.0"
            res_resolved = watcher.tick()
            self.assertTrue(res_resolved["ok"])
            self.assertEqual(res_resolved["analysis"]["status"], "ok")
            self.assertEqual(closed_calls, ["dotfiles-1"])
            self.assertEqual(len(res_resolved["resolved_items"]), 1)
            self.assertEqual(len(pushed), 2)
            item = ledger.get_jev_watch_item("jev-upgrade:jev-1.14.0")
            self.assertIsNotNone(item)
            self.assertEqual(item["status"], "resolved")

            payload_box[0] = RuntimeError("TYPESAFE_API_KEY not configured")
            res_err = watcher.tick(force=True)
            self.assertFalse(res_err["ok"])
            self.assertIn("TYPESAFE_API_KEY", res_err["error"])
            err_state = ledger.get_jev_watch_item("jev_watch_state:error")
            self.assertIsNotNone(err_state)
            self.assertEqual(err_state["status"], "error")
            self.assertEqual(ledger.get_jev_watch_item("jev_watch_state:last_poll")["status"], "ok")


if __name__ == "__main__":
    unittest.main()
