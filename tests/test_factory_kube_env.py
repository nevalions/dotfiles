from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DOTFILES_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG_DIR = DOTFILES_ROOT / "factory" / ".config" / "factory"

if str(FACTORY_CFG_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG_DIR))

from lib.capabilities import list_kube_contexts  # noqa: E402
from lib.ci_bridge import CIBridgeClient  # noqa: E402
from lib.kube_env import build_kubectl_env, resolve_effective_kubeconfig  # noqa: E402
from lib.kube_watch import (  # noqa: E402
    KubeWatchConfig,
    fetch_alertmanager_alerts,
    inspect_kube_workload,
)
from lib.releases import verify_stage_rollout  # noqa: E402


def _make_kube_home(tmp_root: Path, *, config: bool = True, vas_tunnel: bool = True) -> tuple[Path, Path, Path]:
    kube_dir = tmp_root / ".kube"
    kube_dir.mkdir(parents=True, exist_ok=True)
    cfg = kube_dir / "config"
    vas = kube_dir / "vas-tunnel.conf"
    if config:
        cfg.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
    if vas_tunnel:
        vas.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
    return tmp_root, cfg, vas


def _completed(argv: list[str], stdout: str = "{}", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=argv, returncode=returncode, stdout=stdout, stderr="")


class TestKubeEnvHelper(unittest.TestCase):
    def test_unset_and_empty_kubeconfig_joins_both_defaults_in_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            expected = os.pathsep.join([str(cfg), str(vas)])
            self.assertEqual(resolve_effective_kubeconfig({}, home=home), expected)
            self.assertEqual(resolve_effective_kubeconfig({"KUBECONFIG": ""}, home=home), expected)
            built = build_kubectl_env({"HOME": str(home)})
            self.assertEqual(built["KUBECONFIG"], expected)

    def test_missing_vas_tunnel_returns_only_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, _vas = _make_kube_home(Path(tmp), config=True, vas_tunnel=False)
            self.assertEqual(resolve_effective_kubeconfig({}, home=home), str(cfg))

    def test_unreadable_and_directory_vas_tunnel_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cfg, vas = _make_kube_home(root, config=True, vas_tunnel=True)

            orig_access = os.access

            def fake_access(path: object, mode: int, *args: object, **kwargs: object) -> bool:
                if Path(os.fspath(path)) == vas and mode == os.R_OK:
                    return False
                return orig_access(path, mode, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch("lib.kube_env.os.access", side_effect=fake_access):
                self.assertEqual(resolve_effective_kubeconfig({}, home=home), str(cfg))

            if os.geteuid() != 0:
                vas.chmod(0o000)
                try:
                    self.assertEqual(resolve_effective_kubeconfig({}, home=home), str(cfg))
                finally:
                    vas.chmod(0o644)

            vas.unlink()
            vas.mkdir()
            self.assertEqual(resolve_effective_kubeconfig({}, home=home), str(cfg))

    def test_neither_default_present_returns_none_and_does_not_inject_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(resolve_effective_kubeconfig({}, home=home))
            built = build_kubectl_env({"HOME": str(home), "PATH": "/usr/bin"})
            self.assertNotIn("KUBECONFIG", built)

    def test_preset_kubeconfig_preserves_order_skips_empties_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cfg, vas = _make_kube_home(root, config=True, vas_tunnel=True)
            custom = root / "custom.conf"
            custom.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            non_norm_vas = str(root / ".kube" / "." / "vas-tunnel.conf")
            preset = os.pathsep.join(["", "  ", non_norm_vas, str(custom), non_norm_vas, str(vas), ""])
            resolved = resolve_effective_kubeconfig({"KUBECONFIG": preset}, home=home)
            self.assertEqual(
                resolved,
                os.pathsep.join([non_norm_vas, str(custom), str(cfg)]),
            )

    def test_explicit_env_home_resolution_and_non_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            source_env = {"HOME": str(home), "PATH": "/usr/bin"}
            built = build_kubectl_env(source_env)
            self.assertNotIn("KUBECONFIG", source_env)
            self.assertEqual(built["KUBECONFIG"], os.pathsep.join([str(cfg), str(vas)]))
            self.assertEqual(built["PATH"], "/usr/bin")

    def test_os_environ_default_resolution_uses_live_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                built = build_kubectl_env()
                self.assertEqual(built["KUBECONFIG"], os.pathsep.join([str(cfg), str(vas)]))
                self.assertNotIn("KUBECONFIG", os.environ)


class TestKubeEnvWiring(unittest.TestCase):
    def test_verify_stage_rollout_passes_merged_kubeconfig_for_primary_and_also_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cfg, vas = _make_kube_home(root)
            expected = os.pathsep.join([str(cfg), str(vas)])
            seen_kubectl_envs: list[str | None] = []
            seen_non_kubectl_envs: list[str | None] = []
            seen_contexts: list[str] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                kc_val = env.get("KUBECONFIG") if isinstance(env, dict) else None
                if argv and argv[0] == "kubectl":
                    seen_kubectl_envs.append(kc_val)
                    if "--context" in argv:
                        seen_contexts.append(argv[argv.index("--context") + 1])
                    if "kustomization" in argv:
                        return _completed(argv, '{"status":{"conditions":[{"type":"Ready","status":"True"}],"lastAppliedRevision":"main@sha1:abc"}}')
                    return _completed(argv, '{"items":[]}')
                seen_non_kubectl_envs.append(kc_val)
                return _completed(argv, "")

            stage = {
                "cluster": "bay",
                "kustomization": "stats",
                "namespace": "stats",
                "also_verify": [{"cluster": "vas", "kustomization": "stats", "namespace": "stats"}],
            }
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch("lib.releases.subprocess.run", side_effect=fake_subproc):
                    verify_stage_rollout(stage, kube_merge_sha="abc", kube_repo=root)

            self.assertIn("bay", seen_contexts)
            self.assertIn("vas", seen_contexts)
            self.assertTrue(seen_kubectl_envs)
            self.assertTrue(all(val == expected for val in seen_kubectl_envs), seen_kubectl_envs)
            self.assertTrue(all(val is None for val in seen_non_kubectl_envs), seen_non_kubectl_envs)

    def test_fetch_alertmanager_alerts_default_uses_merged_kubeconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            expected = os.pathsep.join([str(cfg), str(vas)])
            captured: list[dict[str, str] | None] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                captured.append(env if isinstance(env, dict) else None)
                return _completed(argv, "[]")

            kw_cfg = KubeWatchConfig()
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch("lib.kube_watch.resolve_alertmanager_kubectl_auth", return_value=(["--context", "vas"], None, None)):
                    with mock.patch("lib.kube_watch.subprocess.run", side_effect=fake_subproc):
                        alerts, err = fetch_alertmanager_alerts(kw_cfg, "vas")

            self.assertIsNone(err)
            self.assertEqual(alerts, [])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["KUBECONFIG"], expected)  # type: ignore[index]

    def test_fetch_alertmanager_alerts_override_preserves_strict_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _cfg, _vas = _make_kube_home(root)
            isolated_kc = root / "alert-reader.kubeconfig"
            isolated_kc.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            captured: list[dict[str, str] | None] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                captured.append(env if isinstance(env, dict) else None)
                return _completed(argv, "[]")

            kw_cfg = KubeWatchConfig()
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch(
                    "lib.kube_watch.resolve_alertmanager_kubectl_auth",
                    return_value=(["--kubeconfig", str(isolated_kc), "--context", "vas"], isolated_kc, None),
                ):
                    with mock.patch("lib.kube_watch.subprocess.run", side_effect=fake_subproc):
                        alerts, err = fetch_alertmanager_alerts(kw_cfg, "vas")

            self.assertIsNone(err)
            self.assertEqual(alerts, [])
            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0]["KUBECONFIG"], str(isolated_kc))  # type: ignore[index]

    def test_inspect_kube_workload_uses_merged_kubeconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            expected = os.pathsep.join([str(cfg), str(vas)])
            seen_envs: list[str | None] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                seen_envs.append(env.get("KUBECONFIG") if isinstance(env, dict) else None)
                return _completed(argv, '{"items":[]}')

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch("lib.kube_watch.subprocess.run", side_effect=fake_subproc):
                    inspect_kube_workload("vas", "stats")

            self.assertTrue(seen_envs)
            self.assertTrue(all(val == expected for val in seen_envs), seen_envs)

    def test_list_kube_contexts_uses_merged_kubeconfig(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home, cfg, vas = _make_kube_home(Path(tmp))
            expected = os.pathsep.join([str(cfg), str(vas)])
            seen_envs: list[str | None] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                seen_envs.append(env.get("KUBECONFIG") if isinstance(env, dict) else None)
                return _completed(argv, "bay\nvas\n")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch("lib.capabilities.subprocess.run", side_effect=fake_subproc):
                    contexts = list_kube_contexts(which_fn=lambda _bin: "/usr/bin/kubectl")

            self.assertEqual(contexts, ("bay", "vas"))
            self.assertEqual(seen_envs, [expected])

    def test_ci_bridge_client_preserves_strict_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _cfg, _vas = _make_kube_home(root)
            isolated_kc = root / "bay-ci-reader.kubeconfig"
            isolated_kc.write_text("apiVersion: v1\nkind: Config\n", encoding="utf-8")
            seen_envs: list[str | None] = []

            def fake_subproc(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                env = kwargs.get("env")
                seen_envs.append(env.get("KUBECONFIG") if isinstance(env, dict) else None)
                return _completed(argv, '{"ok": true}')

            auth = {
                "kubeconfig_path": isolated_kc,
                "context_name": "bay",
                "namespace": "forgejo",
                "service": "http:ci-event-bridge:8080",
            }
            client = CIBridgeClient(kubeconfig_path=isolated_kc)
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=True):
                with mock.patch("lib.ci_bridge.resolve_ci_reader_auth", return_value=auth):
                    with mock.patch("lib.ci_bridge.subprocess.run", side_effect=fake_subproc):
                        result = client._proxy_get_json("/healthz")

            self.assertEqual(result, {"ok": True})
            self.assertEqual(seen_envs, [str(isolated_kc)])


if __name__ == "__main__":
    unittest.main()
