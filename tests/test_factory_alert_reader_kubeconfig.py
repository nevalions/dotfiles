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

    def test_provision_ci_reader_kubeconfig_preserves_tls_server_name_and_requires_embedded_ca(self) -> None:
        from lib.alert_reader_kubeconfig import (
            DEFAULT_CI_BRIDGE_SERVICE,
            provision_ci_reader_kubeconfig,
            status_ci_reader,
            verify_ci_reader_kubeconfig,
        )

        now = 1_700_000_000.0
        tok = _make_jwt("system:serviceaccount:forgejo:factory-ci-reader", exp=int(now + 86400), iat=int(now))
        ca_b64 = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nFAKECA\n-----END CERTIFICATE-----\n").decode("ascii")
        out_dir = self.tmp_dir / "kubeconfigs"
        out_path = out_dir / "bay-ci-reader.kubeconfig"

        # Rejects missing CA.
        def fake_no_ca(argv, env=None):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://127.0.0.1:16443"}}]}), stderr=""
                )
            raise AssertionError(f"Unexpected cmd: {argv}")

        with self.assertRaisesRegex(RuntimeError, "certificate-authority-data"):
            provision_ci_reader_kubeconfig(
                "bay",
                output_dir=out_dir,
                cmd_runner=fake_no_ca,
                now_fn=lambda: now,
            )
        self.assertFalse(out_path.exists())

        # Rejects insecure-skip-tls-verify even when CA is present.
        def fake_insecure(argv, env=None):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "clusters": [
                                {
                                    "cluster": {
                                        "server": "https://127.0.0.1:16443",
                                        "certificate-authority-data": ca_b64,
                                        "insecure-skip-tls-verify": True,
                                    }
                                }
                            ]
                        }
                    ),
                    stderr="",
                )
            raise AssertionError(f"Unexpected cmd: {argv}")

        with self.assertRaisesRegex(RuntimeError, "insecure-skip-tls-verify"):
            provision_ci_reader_kubeconfig(
                "bay",
                output_dir=out_dir,
                cmd_runner=fake_insecure,
                now_fn=lambda: now,
            )

        # Rejects >24h TokenRequest duration.
        with self.assertRaisesRegex(ValueError, "out of bounds"):
            provision_ci_reader_kubeconfig("bay", duration="25h", output_dir=out_dir, cmd_runner=fake_no_ca)

        # Preserves tls-server-name, embeds CA, strips admin creds, writes 0600 in 0700 dir.
        seen_cmds: list[list[str]] = []

        def fake_ok(argv, env=None):
            seen_cmds.append(list(argv))
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "clusters": [
                                {
                                    "cluster": {
                                        "server": "https://127.0.0.1:16443",
                                        "certificate-authority-data": ca_b64,
                                        "tls-server-name": "bay-plane1",
                                    }
                                }
                            ],
                            "users": [
                                {
                                    "name": "bay-admin",
                                    "user": {"client-certificate-data": "SECRET_CERT", "client-key-data": "SECRET_KEY"},
                                }
                            ],
                        }
                    ),
                    stderr="",
                )
            if "create" in argv and "token" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=tok + "\n", stderr="")
            if "get" in argv and "--raw" in argv:
                self.assertEqual(env["KUBECONFIG"], str(out_path))
                self.assertIn(f"/api/v1/namespaces/forgejo/services/{DEFAULT_CI_BRIDGE_SERVICE}/proxy/healthz", argv)
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps({"status": "ok", "actions_log_readable": True, "webhook_configured": True}),
                    stderr="",
                )
            if "auth" in argv and "can-i" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="no\n", stderr="")
            raise AssertionError(f"Unexpected cmd: {argv}")

        res = provision_ci_reader_kubeconfig(
            "bay",
            output_dir=out_dir,
            verify=True,
            cmd_runner=fake_ok,
            now_fn=lambda: now,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["action"], "renewed")
        self.assertEqual(res["tls_server_name"], "bay-plane1")
        self.assertTrue(res["verification"]["ci_bridge_ok"])
        self.assertTrue(res["verification"]["secrets_denied"])
        self.assertTrue(res["verification"]["proxy_create_denied"])
        self.assertEqual(stat.S_IMODE(out_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(out_path.stat().st_mode), 0o600)
        rendered = out_path.read_text(encoding="utf-8")
        self.assertIn('tls-server-name: "bay-plane1"', rendered)
        self.assertIn(f'certificate-authority-data: "{ca_b64}"', rendered)
        self.assertNotIn("SECRET_CERT", rendered)
        self.assertNotIn("SECRET_KEY", rendered)
        self.assertNotIn("insecure-skip-tls-verify", rendered)
        self.assertNotIn(tok, json.dumps(res))

        # Preserves existing file when subsequent renewal fails.
        def fake_token_fail(argv, env=None):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "clusters": [
                                {
                                    "cluster": {
                                        "server": "https://127.0.0.1:16443",
                                        "certificate-authority-data": ca_b64,
                                        "tls-server-name": "bay-plane1",
                                    }
                                }
                            ]
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="token request denied")

        with self.assertRaisesRegex(RuntimeError, "token request denied"):
            provision_ci_reader_kubeconfig("bay", output_dir=out_dir, cmd_runner=fake_token_fail, now_fn=lambda: now)
        self.assertEqual(out_path.read_text(encoding="utf-8"), rendered)

        # Negative RBAC check catches proxy create allowed.
        def fake_proxy_create_yes(argv, env=None):
            if "--raw" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"status": "ok", "actions_log_readable": True}), stderr=""
                )
            if "create" in argv and "--subresource=proxy" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="yes\n", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="no\n", stderr="")

        with self.assertRaisesRegex(RuntimeError, "subresource=proxy"):
            verify_ci_reader_kubeconfig(out_path, context_name="bay-ci-reader", cmd_runner=fake_proxy_create_yes)

        # Reads certificate-authority file into embedded certificate-authority-data.
        ca_file = self.tmp_dir / "bay-ca.crt"
        ca_file.write_bytes(b"FILE_CA_BYTES")
        out_dir2 = self.tmp_dir / "kubeconfigs-file-ca"

        def fake_file_ca(argv, env=None):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "clusters": [
                                {"cluster": {"server": "https://bay:6443", "certificate-authority": str(ca_file)}}
                            ]
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(argv, 0, stdout=tok, stderr="")

        res2 = provision_ci_reader_kubeconfig("bay", output_dir=out_dir2, cmd_runner=fake_file_ca, now_fn=lambda: now)
        self.assertTrue(res2["ok"])
        rendered2 = (out_dir2 / "bay-ci-reader.kubeconfig").read_text(encoding="utf-8")
        self.assertIn(base64.b64encode(b"FILE_CA_BYTES").decode("ascii"), rendered2)
        self.assertNotIn("certificate-authority:", rendered2)

        st_ci = status_ci_reader("bay", output_dir=out_dir, now=now + 60)
        self.assertTrue(st_ci["healthy"])
        self.assertEqual(st_ci["context"], "bay-ci-reader")

    def test_cli_renew_ci_status_ci_with_ci_reader_and_systemd_units(self) -> None:
        from lib.alert_reader_kubeconfig import main as cli_main

        now = 1_700_000_000.0
        tok = _make_jwt("system:serviceaccount:forgejo:factory-ci-reader", exp=int(now + 86400), iat=int(now))
        ca_b64 = base64.b64encode(b"FAKECA").decode("ascii")
        out_dir = self.tmp_dir / "kc"

        def fake_run(argv, **_kwargs):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    stdout=json.dumps(
                        {
                            "clusters": [
                                {
                                    "cluster": {
                                        "server": "https://127.0.0.1:16443",
                                        "certificate-authority-data": ca_b64,
                                        "tls-server-name": "bay-plane1",
                                    }
                                }
                            ]
                        }
                    ),
                    stderr="",
                )
            if "create" in argv and "token" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=tok, stderr="")
            raise AssertionError(f"Unexpected cmd: {argv}")

        buf = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.subprocess.run", side_effect=fake_run), mock.patch(
            "lib.alert_reader_kubeconfig.time.time", return_value=now
        ), mock.patch("sys.stdout", buf):
            rc = cli_main(["renew-ci", "--cluster", "bay", "--output-dir", str(out_dir), "--duration", "24h"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["tls_server_name"], "bay-plane1")

        buf_st = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.time.time", return_value=now + 10), mock.patch("sys.stdout", buf_st):
            rc_st = cli_main(["status-ci", "--cluster", "bay", "--output-dir", str(out_dir)])
        self.assertEqual(rc_st, 0)
        self.assertTrue(json.loads(buf_st.getvalue())["healthy"])

        # renew --with-ci-reader runs both and returns 1 if ci-reader fails.
        def fake_ci_fail(argv, **_kwargs):
            if "view" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, stdout=json.dumps({"clusters": [{"cluster": {"server": "https://bay:6443"}}]}), stderr=""
                )
            if "create" in argv:
                return subprocess.CompletedProcess(argv, 0, stdout=tok, stderr="")
            raise AssertionError(f"Unexpected cmd: {argv}")

        buf_both = io.StringIO()
        with mock.patch("lib.alert_reader_kubeconfig.subprocess.run", side_effect=fake_ci_fail), mock.patch(
            "lib.alert_reader_kubeconfig.time.time", return_value=now
        ), mock.patch("sys.stdout", buf_both):
            rc_both = cli_main(
                ["renew", "--cluster", "bay", "--output-dir", str(out_dir), "--duration", "24h", "--with-ci-reader"]
            )
        self.assertEqual(rc_both, 1)
        both_payload = json.loads(buf_both.getvalue())
        self.assertFalse(both_payload["ok"])
        self.assertEqual(len(both_payload["results"]), 1)
        self.assertFalse(both_payload["ci_reader"]["ok"])

        # Systemd units exist and match expected commands.
        systemd_dir = DOTFILES_ROOT / "factory" / ".config" / "systemd" / "user"
        alert_svc = (systemd_dir / "factory-alert-reader-renew.service").read_text(encoding="utf-8")
        ci_svc = (systemd_dir / "factory-ci-reader-renew.service").read_text(encoding="utf-8")
        ci_timer = (systemd_dir / "factory-ci-reader-renew.timer").read_text(encoding="utf-8")
        self.assertIn("--with-ci-reader", alert_svc)
        self.assertIn("renew-ci --cluster bay --duration 24h", ci_svc)
        self.assertIn("OnCalendar=*-*-* 00,12:00:00", ci_timer)


if __name__ == "__main__":
    unittest.main()
