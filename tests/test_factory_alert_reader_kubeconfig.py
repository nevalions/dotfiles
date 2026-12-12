"""Offline unit tests for `factory-alert-reader` TokenRequest kubeconfig provisioning and inspection."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"
PERMISSIONS_JSON = FACTORY_CFG_DIR / "permissions.json"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.alert_reader_kubeconfig import (  # noqa: E402
    inspect_kubeconfig_token_expiry,
    main as cli_main,
    provision_alert_reader_kubeconfig,
    render_alert_reader_kubeconfig,
    write_kubeconfig_atomic,
)
from lib.kube_watch import KubeWatchConfig, load_kube_watch_config, save_kube_watch_config  # noqa: E402


def _make_jwt(sub: str, exp: int, iat: int = 1_700_000_000) -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps({"sub": sub, "exp": exp, "iat": iat}).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.fakesig"


class TestAlertReaderKubeconfig(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_inspect_kubeconfig_token_expiry_yaml_json_and_permissions(self) -> None:
        now = 1_700_010_000.0
        valid_tok = _make_jwt("system:serviceaccount:monitoring:factory-alert-reader", int(now + 3600))
        expired_tok = _make_jwt("system:serviceaccount:monitoring:factory-alert-reader", int(now - 60))

        miss = inspect_kubeconfig_token_expiry(self.tmp_dir / "missing.kubeconfig", now=now)
        self.assertFalse(miss["exists"])
        self.assertEqual(miss["error"], "kubeconfig_missing")

        yaml_path = write_kubeconfig_atomic(
            self.tmp_dir / "bay.kubeconfig",
            render_alert_reader_kubeconfig(
                cluster_name="bay",
                context_name="bay-alert-reader",
                user_name="bay-factory-alert-reader",
                namespace="monitoring",
                server="https://bay.example.invalid:6443",
                token=valid_tok,
                ca_data="Q0FEQVRB",
            ),
        )
        info_valid = inspect_kubeconfig_token_expiry(yaml_path, context="bay-alert-reader", now=now)
        self.assertTrue(info_valid["exists"])
        self.assertTrue(info_valid["permissions_ok"])
        self.assertEqual(info_valid["mode"], "0600")
        self.assertTrue(info_valid["has_token"])
        self.assertEqual(info_valid["token_format"], "jwt")
        self.assertFalse(info_valid["expired"])
        self.assertEqual(info_valid["seconds_remaining"], 3600.0)
        self.assertNotIn(valid_tok, json.dumps(info_valid))

        os.chmod(yaml_path, 0o644)
        info_bad_mode = inspect_kubeconfig_token_expiry(yaml_path, context="bay-alert-reader", now=now)
        self.assertFalse(info_bad_mode["permissions_ok"])
        self.assertEqual(info_bad_mode["mode"], "0644")

        json_path = write_kubeconfig_atomic(
            self.tmp_dir / "vas.json",
            json.dumps(
                {
                    "apiVersion": "v1",
                    "kind": "Config",
                    "current-context": "vas-alert-reader",
                    "contexts": [{"name": "vas-alert-reader", "context": {"cluster": "vas", "user": "vas-u"}}],
                    "users": [{"name": "vas-u", "user": {"token": expired_tok}}],
                }
            ),
        )
        info_exp = inspect_kubeconfig_token_expiry(json_path, context="vas-alert-reader", now=now)
        self.assertTrue(info_exp["expired"])
        self.assertLess(info_exp["seconds_remaining"], 0)
        self.assertNotIn(expired_tok, json.dumps(info_exp))

        opaque_tok = "opaque-bearer-secret-value"
        opaque_path = write_kubeconfig_atomic(
            self.tmp_dir / "opaque.kubeconfig",
            render_alert_reader_kubeconfig(
                cluster_name="bay",
                context_name="bay-alert-reader",
                user_name="bay-u",
                namespace="monitoring",
                server="https://bay.example.invalid:6443",
                token=opaque_tok,
            ),
        )
        info_opaque = inspect_kubeconfig_token_expiry(opaque_path, context="bay-alert-reader", now=now)
        self.assertTrue(info_opaque["has_token"])
        self.assertEqual(info_opaque["token_format"], "opaque")
        self.assertIsNone(info_opaque["expired"])
        self.assertNotIn(opaque_tok, json.dumps(info_opaque))

    def test_provision_strips_admin_users_writes_0600_and_preserves_on_failure(self) -> None:
        now = 1_700_010_000.0
        minted_tok = _make_jwt("system:serviceaccount:monitoring:factory-alert-reader", int(now + 86400))
        src_kc = self.tmp_dir / "admin.kubeconfig"
        src_kc.write_text("admin-placeholder", encoding="utf-8")
        out_dir = self.tmp_dir / "kubeconfigs"
        calls: list[list[str]] = []

        def fake_runner(args, **_kwargs):
            calls.append(list(args))
            if "view" in args:
                payload = {
                    "clusters": [
                        {
                            "name": "bay",
                            "cluster": {
                                "server": "https://bay.example.invalid:6443",
                                "certificate-authority-data": "QkFZRE9U",
                            },
                        }
                    ],
                    "users": [
                        {
                            "name": "admin",
                            "user": {
                                "client-certificate-data": "ADMINCERT",
                                "client-key-data": "ADMINKEY",
                                "token": "SUPERADMINTOKEN",
                            },
                        }
                    ],
                }
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload), stderr="")
            if "create" in args and "token" in args:
                return subprocess.CompletedProcess(args, 0, stdout=minted_tok + "\n", stderr="")
            raise AssertionError(f"Unexpected args: {args}")

        res = provision_alert_reader_kubeconfig(
            "bay",
            source_context="bay-admin",
            source_kubeconfig=src_kc,
            output_dir=out_dir,
            duration="24h",
            cmd_runner=fake_runner,
            now_fn=lambda: now,
        )
        self.assertEqual(res["action"], "renewed")
        self.assertNotIn(minted_tok, json.dumps(res))
        dest = Path(res["output_path"])
        self.assertTrue(dest.exists())
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        text = dest.read_text(encoding="utf-8")
        self.assertNotIn("ADMINCERT", text)
        self.assertNotIn("ADMINKEY", text)
        self.assertNotIn("SUPERADMINTOKEN", text)
        self.assertIn("bay-alert-reader", text)
        self.assertIn("--kubeconfig", calls[0])
        self.assertIn("bay-admin", calls[0])
        self.assertIn("--duration=24h", calls[1])

        def failing_runner(args, **_kwargs):
            if "view" in args:
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://bay"}}]}), stderr="")
            return subprocess.CompletedProcess(args, 1, stdout="", stderr="rbac denied")

        with self.assertRaises(RuntimeError):
            provision_alert_reader_kubeconfig(
                "bay",
                output_dir=out_dir,
                cmd_runner=failing_runner,
                now_fn=lambda: now,
            )
        self.assertEqual(dest.read_text(encoding="utf-8"), text)
        stray = [p for p in out_dir.iterdir() if ".tmp." in p.name]
        self.assertEqual(stray, [])

    def test_if_expiring_within_force_dry_run_and_verify(self) -> None:
        now = 1_700_010_000.0
        out_dir = self.tmp_dir / "kc"
        tok_4h = _make_jwt("sa", int(now + 4 * 3600))
        tok_24h = _make_jwt("sa", int(now + 24 * 3600))
        dest = write_kubeconfig_atomic(
            out_dir / "bay-alert-reader.kubeconfig",
            render_alert_reader_kubeconfig(
                cluster_name="bay",
                context_name="bay-alert-reader",
                user_name="bay-u",
                namespace="monitoring",
                server="https://bay.example.invalid:6443",
                token=tok_4h,
            ),
        )

        res_skip = provision_alert_reader_kubeconfig(
            "bay",
            output_dir=out_dir,
            if_expiring_within="2h",
            cmd_runner=lambda _a: (_ for _ in ()).throw(AssertionError("should not run kubectl")),
            now_fn=lambda: now,
        )
        self.assertEqual(res_skip["action"], "skipped")

        os.chmod(dest, 0o644)

        def ok_runner(args, **_kwargs):
            if "view" in args:
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://bay"}}]}), stderr="")
            if "create" in args:
                return subprocess.CompletedProcess(args, 0, stdout=tok_24h, stderr="")
            if "get" in args and "--raw" in args:
                return subprocess.CompletedProcess(args, 0, stdout="[]", stderr="")
            if "auth" in args and "can-i" in args:
                return subprocess.CompletedProcess(args, 1, stdout="no\n", stderr="")
            raise AssertionError(f"Unexpected args: {args}")

        res_fix_perms = provision_alert_reader_kubeconfig(
            "bay",
            output_dir=out_dir,
            if_expiring_within="2h",
            verify=True,
            cmd_runner=ok_runner,
            now_fn=lambda: now,
        )
        self.assertEqual(res_fix_perms["action"], "renewed")
        self.assertTrue(res_fix_perms["verification"]["alertmanager_ok"])
        self.assertTrue(res_fix_perms["verification"]["secrets_denied"])
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)

        def bad_rbac_runner(args, **_kwargs):
            if "auth" in args and "can-i" in args:
                return subprocess.CompletedProcess(args, 0, stdout="yes\n", stderr="")
            return ok_runner(args)

        with self.assertRaises(RuntimeError):
            provision_alert_reader_kubeconfig(
                "bay",
                output_dir=out_dir,
                force=True,
                verify=True,
                cmd_runner=bad_rbac_runner,
                now_fn=lambda: now,
            )

        res_dry = provision_alert_reader_kubeconfig(
            "vas",
            output_dir=out_dir,
            dry_run=True,
            cmd_runner=lambda _a: (_ for _ in ()).throw(AssertionError("should not run kubectl")),
        )
        self.assertEqual(res_dry["action"], "dry_run")
        self.assertFalse((out_dir / "vas-alert-reader.kubeconfig").exists())

        tok_1h = _make_jwt("sa", int(now + 3600))
        write_kubeconfig_atomic(
            out_dir / "bay-alert-reader.kubeconfig",
            render_alert_reader_kubeconfig(
                cluster_name="bay",
                context_name="bay-alert-reader",
                user_name="bay-u",
                namespace="monitoring",
                server="https://bay.example.invalid:6443",
                token=tok_1h,
            ),
        )
        res_expiring = provision_alert_reader_kubeconfig(
            "bay",
            output_dir=out_dir,
            if_expiring_within="2h",
            cmd_runner=ok_runner,
            now_fn=lambda: now,
        )
        self.assertEqual(res_expiring["action"], "renewed")

    def test_cli_renew_update_config_and_status_exit_codes(self) -> None:
        now = 1_700_010_000.0
        tok = _make_jwt("sa", int(now + 86400))
        cfg_path = self.tmp_dir / "kube-watch.json"
        save_kube_watch_config(
            KubeWatchConfig(enabled=True, mode="propose_and_renovate", clusters=("bay",)),
            config_path=cfg_path,
        )
        out_dir = self.tmp_dir / "kc"

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc_before = cli_main(["status", "--from-config", "--config", str(cfg_path), "--output-dir", str(out_dir)])
        self.assertEqual(rc_before, 1)

        buf_dry = io.StringIO()
        with mock.patch("sys.stdout", buf_dry):
            rc_dry = cli_main(
                [
                    "renew",
                    "--from-config",
                    "--config",
                    str(cfg_path),
                    "--output-dir",
                    str(out_dir),
                    "--update-config",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc_dry, 0)
        self.assertEqual(load_kube_watch_config(config_path=cfg_path).alertmanager_clusters, {})

        def fake_subprocess_run(argv, **_kwargs):
            if "view" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://bay"}}]}), stderr="")
            if "create" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=tok, stderr="")
            raise AssertionError(f"Unexpected cmd: {argv}")

        buf_renew = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.subprocess.run", side_effect=fake_subprocess_run), mock.patch(
            "lib.alert_reader_kubeconfig.time.time", return_value=now
        ), mock.patch("sys.stdout", buf_renew):
            rc_renew = cli_main(
                [
                    "renew",
                    "--from-config",
                    "--config",
                    str(cfg_path),
                    "--output-dir",
                    str(out_dir),
                    "--update-config",
                ]
            )
        self.assertEqual(rc_renew, 0)
        self.assertNotIn(tok, buf_renew.getvalue())

        updated_cfg = load_kube_watch_config(config_path=cfg_path)
        self.assertEqual(updated_cfg.mode, "propose_and_renovate")
        self.assertIn("bay", updated_cfg.alertmanager_clusters)
        self.assertEqual(updated_cfg.alertmanager_clusters["bay"].context, "bay-alert-reader")

        buf_after = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.time.time", return_value=now), mock.patch("sys.stdout", buf_after):
            rc_after = cli_main(["status", "--from-config", "--config", str(cfg_path), "--output-dir", str(out_dir)])
        self.assertEqual(rc_after, 0)
        self.assertNotIn(tok, buf_after.getvalue())

        bay_kc_path = Path(updated_cfg.alertmanager_clusters["bay"].kubeconfig)
        os.chmod(bay_kc_path, 0o644)
        buf_bad_perm = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.time.time", return_value=now), mock.patch("sys.stdout", buf_bad_perm):
            rc_bad_perm = cli_main(["status", "--from-config", "--config", str(cfg_path)])
        self.assertEqual(rc_bad_perm, 1)

        os.chmod(bay_kc_path, 0o600)
        buf_expired = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.time.time", return_value=now + 90000), mock.patch("sys.stdout", buf_expired):
            rc_expired = cli_main(["status", "--from-config", "--config", str(cfg_path)])
        self.assertEqual(rc_expired, 1)

    def test_cli_renew_from_config_honors_custom_path_and_context(self) -> None:
        from lib.kube_watch import AlertmanagerClusterAuth

        now = 1_700_010_000.0
        tok = _make_jwt("sa", int(now + 86400))
        cfg_path = self.tmp_dir / "kube-watch-custom.json"
        custom_kc = self.tmp_dir / "custom-dir" / "bay-custom.kubeconfig"
        save_kube_watch_config(
            KubeWatchConfig(
                enabled=True,
                clusters=("bay",),
                alertmanager_clusters={
                    "bay": AlertmanagerClusterAuth(kubeconfig=str(custom_kc), context="bay-custom-reader"),
                },
            ),
            config_path=cfg_path,
        )

        def fake_subprocess_run(argv, **_kwargs):
            if "view" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://bay"}}]}), stderr="")
            if "create" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=tok, stderr="")
            raise AssertionError(f"Unexpected cmd: {argv}")

        buf = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.subprocess.run", side_effect=fake_subprocess_run), mock.patch(
            "lib.alert_reader_kubeconfig.time.time", return_value=now
        ), mock.patch("sys.stdout", buf):
            rc = cli_main(["renew", "--from-config", "--config", str(cfg_path), "--duration", "24h"])
        self.assertEqual(rc, 0)
        self.assertTrue(custom_kc.exists())
        self.assertIn("bay-custom-reader", custom_kc.read_text(encoding="utf-8"))

        buf_st = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.time.time", return_value=now), mock.patch("sys.stdout", buf_st):
            rc_st = cli_main(["status", "--from-config", "--config", str(cfg_path)])
        self.assertEqual(rc_st, 0)
        st_payload = json.loads(buf_st.getvalue())
        self.assertEqual(st_payload["clusters"]["bay"]["path"], str(custom_kc))
        self.assertEqual(st_payload["clusters"]["bay"]["context"], "bay-custom-reader")

    def test_permissions_json_does_not_allowlist_token_helper(self) -> None:
        raw = PERMISSIONS_JSON.read_text(encoding="utf-8")
        self.assertNotIn("factory-alert-reader-kubeconfig", raw)
        self.assertNotIn("create token", raw)


if __name__ == "__main__":
    unittest.main()
