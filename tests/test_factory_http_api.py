from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = ROOT / "factory/.config/factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.http_api import (  # noqa: E402
    build_niche_headroom_payload,
    create_factory_api_server,
)
from unittest import mock  # noqa: E402
from lib import fleet  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402


def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class FactoryHttpApiTests(unittest.TestCase):
    def test_headroom_payload_reflects_proactive_and_lane_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            proactive_cfg = root / "proactive.json"
            proactive_cfg.write_text(
                json.dumps(
                    {
                        "enabled": True,
                        "paused": False,
                        "max_auto_lanes": 4,
                        "min_free_ram_gb": 3.0,
                        "min_free_disk_gb": 10.0,
                    }
                ),
                encoding="utf-8",
            )
            ledger.create_lane(
                lane_id="l1",
                issue_id="nf-1",
                repo_root="/tmp/repo",
                repo_name="repo",
                worktree_path="/tmp/wt1",
                branch="feat/nf-1",
                base_branch="main",
                base_sha="deadbeef",
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws1",
            )
            ledger.create_lane(
                lane_id="l2",
                issue_id="nf-2",
                repo_root="/tmp/repo",
                repo_name="repo",
                worktree_path="/tmp/wt2",
                branch="feat/nf-2",
                base_branch="main",
                base_sha="deadbeef",
                delivery_mode="deliver",
                delivery_style="pr_ci",
                lane_count=2,
                builder_model="gemini-helium-high",
                workspace_id="ws2",
            )
            ledger.update_lane("l2", status="DONE")
            payload = build_niche_headroom_payload(
                ledger,
                proactive_config_path=proactive_cfg,
                now=datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc),
                ram_gb_fn=lambda: 12.5,
                disk_gb_fn=lambda _p: 45.0,
            )
            self.assertEqual(payload["updated_at"], "2026-12-28T03:00:00Z")
            self.assertTrue(payload["enabled"])
            self.assertFalse(payload["paused"])
            self.assertEqual(payload["active_lanes"], 1)
            self.assertEqual(payload["max_auto_lanes"], 4)
            self.assertEqual(payload["available_slots"], 3)
            self.assertEqual(payload["free_ram_gb"], 12.5)
            self.assertEqual(payload["free_disk_gb"], 45.0)
            self.assertTrue(payload["idle_night_slot"])

    def test_http_server_auth_headroom_and_idempotent_promote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            proactive_cfg = root / "proactive.json"
            proactive_cfg.write_text(
                json.dumps({"enabled": True, "paused": False, "max_auto_lanes": 2}),
                encoding="utf-8",
            )
            repo_dir = root / "niche-finder"
            repo_dir.mkdir()
            calls: list[dict] = []

            def fake_file_bead(repo_path, title, **kwargs):
                calls.append({"repo_path": str(repo_path), "title": title, **kwargs})
                return {"issue_id": "nf-999", "repo": Path(repo_path).name, "dolt_pushed": True}

            env_map = {
                "NICHE_FINDER_FACTORY_HEADROOM_TOKEN": "hr-secret-token",
                "NICHE_FINDER_FACTORY_TOKEN": "promote-secret-token",
            }
            server = create_factory_api_server(
                host="127.0.0.1",
                port=0,
                ledger=ledger,
                proactive_config_path=proactive_cfg,
                default_repo_path=repo_dir,
                env=env_map,
                ram_gb_fn=lambda: 9.0,
                disk_gb_fn=lambda _p: 30.0,
                file_bead_fn=fake_file_bead,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, body = _http_call(f"{base_url}/healthz")
                self.assertEqual(status, 200)
                self.assertEqual(body, {"ok": True})

                status, _ = _http_call(f"{base_url}/api/niche/headroom")
                self.assertEqual(status, 401)
                status, _ = _http_call(
                    f"{base_url}/api/niche/headroom",
                    headers={"Authorization": "Bearer promote-secret-token"},
                )
                self.assertEqual(status, 401)

                status, hr = _http_call(
                    f"{base_url}/api/niche/headroom",
                    headers={"Authorization": "Bearer hr-secret-token"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(hr["available_slots"], 2)

                promo_payload = {
                    "source": "niche-finder",
                    "kind": "niche_promotion",
                    "idempotency_key": "7:factory",
                    "cluster": {
                        "id": 7,
                        "slug": "invoice-ocr-es",
                        "title": "Invoice OCR SaaS",
                        "category": "micro_saas",
                        "trend_stage": "accelerating",
                        "overall_score": 84.5,
                        "velocity_score": 72.0,
                        "us_count": 3,
                        "es_count": 0,
                        "ru_count": 1,
                    },
                    "arbitrage": {"score": 80.0, "targets": ["ES"], "rationale": "Strong US signal"},
                    "feasibility": {"tier": "S", "total": 88.0},
                    "evidence_urls": ["https://example.com/launch"],
                    "requested_by": "linroot",
                    "note": "Check Spanish SMB accounting pain",
                }
                status, p1 = _http_call(
                    f"{base_url}/api/niche/promote",
                    method="POST",
                    headers={
                        "Authorization": "Bearer promote-secret-token",
                        "Idempotency-Key": "7:factory",
                    },
                    json_body=promo_payload,
                )
                self.assertEqual(status, 201)
                self.assertEqual(p1["issue_id"], "nf-999")
                self.assertFalse(p1["idempotent_replay"])
                self.assertEqual(len(calls), 1)
                self.assertIn("manual-only", calls[0]["labels"])
                self.assertIn("niche-opportunity", calls[0]["labels"])

                # Replay with identical Idempotency-Key returns 200 without duplicating Bead
                status, p2 = _http_call(
                    f"{base_url}/api/niche/promote",
                    method="POST",
                    headers={
                        "Authorization": "Bearer promote-secret-token",
                        "Idempotency-Key": "7:factory",
                    },
                    json_body=promo_payload,
                )
                self.assertEqual(status, 200)
                self.assertEqual(p2["issue_id"], "nf-999")
                self.assertTrue(p2["idempotent_replay"])
                self.assertEqual(len(calls), 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_fail_closed_503_when_token_unset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            server = create_factory_api_server(
                host="127.0.0.1",
                port=0,
                ledger=ledger,
                env={},
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            try:
                status, _ = _http_call(
                    f"{base_url}/api/niche/headroom",
                    headers={"Authorization": "Bearer anything"},
                )
                self.assertEqual(status, 503)
            finally:
                server.shutdown()
                server.server_close()


    def test_ensure_factory_systemd_units_includes_api_only_when_token_present(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "factory"
            unit_dir = home / ".config" / "systemd" / "user"
            cfg_dir.mkdir(parents=True)
            unit_dir.mkdir(parents=True)
            (unit_dir / "factory-watch.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-api.service").write_text("[Unit]\n", encoding="utf-8")
            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "master"}), encoding="utf-8")
            (cfg_dir / ".env").write_text("NICHE_FINDER_FACTORY_HEADROOM_TOKEN=tok\n", encoding="utf-8")

            def fake_run(argv, **_kwargs):
                if argv[:3] == ["systemctl", "--user", "is-enabled"]:
                    return mock.MagicMock(returncode=0, stdout="enabled\n", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-active"]:
                    return mock.MagicMock(returncode=0, stdout="active\n", stderr="")
                if argv[0] == "loginctl":
                    return mock.MagicMock(returncode=0, stdout="yes\n", stderr="")
                return mock.MagicMock(returncode=0, stdout="", stderr="")

            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                res["services"],
                {"factory-watch.service": "already_active", "factory-api.service": "already_active"},
            )

    def test_post_niche_research_wake_auth_and_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = FactoryLedger(db_path=root / "state.db")
            wake_path = root / "niche-research-wake.json"
            env_map = {"NICHE_FINDER_FACTORY_TOKEN": "wake-secret-token"}
            server = create_factory_api_server(
                host="127.0.0.1",
                port=0,
                ledger=ledger,
                env=env_map,
                wake_path=wake_path,
            )
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"
            payload = {
                "job_id": "job-wake-99",
                "region_code": "ru",
                "focus_topic": "b2b compliance",
                "requested_by": "linroot",
            }
            try:
                status, _ = _http_call(
                    f"{base_url}/api/niche/research",
                    method="POST",
                    json_body=payload,
                )
                self.assertEqual(status, 401)
                self.assertFalse(wake_path.exists())

                status, _ = _http_call(
                    f"{base_url}/api/niche/research",
                    method="POST",
                    headers={"Authorization": "Bearer wrong-token"},
                    json_body=payload,
                )
                self.assertEqual(status, 401)
                self.assertFalse(wake_path.exists())

                status, body = _http_call(
                    f"{base_url}/api/niche/research",
                    method="POST",
                    headers={"Authorization": "Bearer wake-secret-token"},
                    json_body=payload,
                )
                self.assertEqual(status, 202)
                self.assertTrue(body["ok"])
                self.assertTrue(body["queued_wake"])
                self.assertEqual(body["job_id"], "job-wake-99")
                self.assertEqual(body["region_code"], "RU")
                self.assertEqual(body["wake_file"], str(wake_path))
                self.assertTrue(wake_path.is_file())

                marker = json.loads(wake_path.read_text(encoding="utf-8"))
                self.assertEqual(marker["job_id"], "job-wake-99")
                self.assertEqual(marker["region_code"], "RU")
                self.assertEqual(marker["focus_topic"], "b2b compliance")
                self.assertEqual(marker["requested_by"], "linroot")
                self.assertIn("requested_at", marker)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
