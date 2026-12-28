import fcntl
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "cache-maintenance/.local/bin/docker-host-prune"
DIND_SCRIPT = Path(__file__).resolve().parents[1] / "cache-maintenance/.local/bin/forgejo-dind-image-prune"


def load_module():
    loader = importlib.machinery.SourceFileLoader("docker_host_prune", str(SCRIPT))
    spec = importlib.util.spec_from_loader("docker_host_prune", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def load_dind_module():
    loader = importlib.machinery.SourceFileLoader("forgejo_dind_image_prune", str(DIND_SCRIPT))
    spec = importlib.util.spec_from_loader("forgejo_dind_image_prune", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def cp(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class DockerHostPruneTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_skips_when_socket_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(self.mod, "SOCK", str(Path(tmp) / "missing.sock")):
                self.assertFalse(self.mod.daemon_ready())

    def test_skips_when_runner_active(self):
        def fake_run(args, timeout=60):
            if "inspect" in args:
                return cp(0, stdout=json.dumps({"Running": True, "Paused": False}))
            if "top" in args:
                return cp(0, stdout="PID PPID STAT COMMAND\n1 0 Ss forgejo-runner\n2 1 Sl docker\n")
            raise AssertionError(args)

        with mock.patch.object(self.mod, "run", side_effect=fake_run):
            self.assertFalse(self.mod.runner_idle())

    def test_idle_when_runner_absent_or_idle(self):
        with mock.patch.object(self.mod, "run", return_value=cp(1, stderr="No such object")):
            self.assertTrue(self.mod.runner_idle())

        def idle_run(args, timeout=60):
            if "inspect" in args:
                return cp(0, stdout=json.dumps({"Running": True, "Paused": False}))
            return cp(0, stdout="PID PPID STAT COMMAND\n1 0 Ss forgejo-runner\n2 1 S docker-init\n")

        with mock.patch.object(self.mod, "run", side_effect=idle_run):
            self.assertTrue(self.mod.runner_idle())

    def test_skips_when_buildkit_container_running(self):
        row = json.dumps({"Names": "buildx_buildkit_default0", "Image": "moby/buildkit:v0.17"})
        with mock.patch.object(self.mod, "run", return_value=cp(0, stdout=row + "\n")):
            self.assertFalse(self.mod.host_builds_idle())

    def test_apply_prunes_images_and_builder_without_volumes(self):
        calls = []

        def fake_run(args, timeout=60):
            calls.append(args)
            return cp(0, stdout="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "daemon_ready", return_value=True), \
             mock.patch.object(self.mod, "runner_idle", return_value=True), \
             mock.patch.object(self.mod, "host_builds_idle", return_value=True), \
             mock.patch.object(self.mod, "run", side_effect=fake_run), \
             mock.patch("sys.argv", ["docker-host-prune", "--apply"]):
            self.assertEqual(self.mod.main(), 0)

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][-5:], ["image", "prune", "--all", "--force", "--filter", "until=168h"][-5:])
        self.assertIn("image", calls[0])
        self.assertIn("builder", calls[1])
        self.assertFalse(any("volume" in c for c in calls))

    def test_check_mode_performs_no_prune(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "daemon_ready", return_value=True), \
             mock.patch.object(self.mod, "runner_idle", return_value=True), \
             mock.patch.object(self.mod, "host_builds_idle", return_value=True), \
             mock.patch.object(self.mod, "run") as mock_run, \
             mock.patch("sys.argv", ["docker-host-prune", "--check"]):
            self.assertEqual(self.mod.main(), 0)
        mock_run.assert_not_called()

    def test_disk_under_pressure_skips_unreadable_paths(self):
        def fake_free_gb(path):
            if str(path) == "/var/lib/docker":
                raise PermissionError("denied")
            return 12.5

        fake_paths = (Path("/var/lib/docker"), Path("/"))
        devs = {"/var/lib/docker": 1, "/": 2}
        with mock.patch.object(Path, "stat", lambda p: mock.Mock(st_dev=devs[str(p)])), \
             mock.patch.object(self.mod, "free_gb", side_effect=fake_free_gb):
            under, lowest = self.mod.disk_under_pressure(20.0, paths=fake_paths)
        self.assertTrue(under)
        self.assertEqual(lowest, 12.5)

    def test_apply_keeps_default_window_when_disk_is_healthy(self):
        calls = []

        def fake_run(args, timeout=60):
            calls.append(args)
            return cp(0, stdout="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "disk_under_pressure", return_value=(False, 45.0)), \
             mock.patch.object(self.mod, "daemon_ready", return_value=True), \
             mock.patch.object(self.mod, "runner_idle", return_value=True), \
             mock.patch.object(self.mod, "host_builds_idle", return_value=True), \
             mock.patch.object(self.mod, "run", side_effect=fake_run), \
             mock.patch("sys.argv", ["docker-host-prune", "--apply", "--min-free-gb", "20", "--prune-caches-on-pressure"]):
            self.assertEqual(self.mod.main(), 0)

        self.assertEqual(len(calls), 2)
        self.assertIn("until=168h", calls[0])
        self.assertIn("until=168h", calls[1])

    def test_apply_tightens_window_and_prunes_user_caches_under_pressure(self):
        calls = []

        def fake_run(args, timeout=60):
            calls.append(args)
            return cp(0, stdout="")

        def fake_which(name):
            return f"/usr/bin/{name}" if name in ("uv", "npm") else None

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "disk_under_pressure", return_value=(True, 8.2)), \
             mock.patch.object(self.mod, "daemon_ready", return_value=True), \
             mock.patch.object(self.mod, "runner_idle", return_value=True), \
             mock.patch.object(self.mod, "host_builds_idle", return_value=True), \
             mock.patch.object(self.mod.shutil, "which", side_effect=fake_which), \
             mock.patch.object(self.mod, "run", side_effect=fake_run), \
             mock.patch("sys.argv", ["docker-host-prune", "--apply", "--min-free-gb", "20", "--pressure-until", "24h", "--prune-caches-on-pressure"]):
            self.assertEqual(self.mod.main(), 0)

        self.assertEqual(len(calls), 4)
        self.assertIn("until=24h", calls[0])
        self.assertIn("until=24h", calls[1])
        self.assertEqual(calls[2], ["/usr/bin/uv", "cache", "prune"])
        self.assertEqual(calls[3], ["/usr/bin/npm", "cache", "clean", "--force"])

    def test_pressure_caches_still_run_when_docker_unavailable(self):
        calls = []

        def fake_run(args, timeout=60):
            calls.append(args)
            return cp(0, stdout="")

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "disk_under_pressure", return_value=(True, 7.5)), \
             mock.patch.object(self.mod, "daemon_ready", return_value=False), \
             mock.patch.object(self.mod.shutil, "which", side_effect=lambda n: "/usr/bin/uv" if n == "uv" else None), \
             mock.patch.object(self.mod, "run", side_effect=fake_run), \
             mock.patch("sys.argv", ["docker-host-prune", "--apply", "--min-free-gb", "20", "--prune-caches-on-pressure"]):
            self.assertEqual(self.mod.main(), 0)

        self.assertEqual(calls, [["/usr/bin/uv", "cache", "prune"]])

    def test_check_mode_under_pressure_performs_no_prune(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(self.mod, "disk_under_pressure", return_value=(True, 7.5)), \
             mock.patch.object(self.mod, "daemon_ready", return_value=True), \
             mock.patch.object(self.mod, "runner_idle", return_value=True), \
             mock.patch.object(self.mod, "host_builds_idle", return_value=True), \
             mock.patch.object(self.mod.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}" if name in ("uv", "npm") else None), \
             mock.patch.object(self.mod, "run") as mock_run, \
             mock.patch("sys.argv", ["docker-host-prune", "--check", "--min-free-gb", "20", "--prune-caches-on-pressure"]):
            self.assertEqual(self.mod.main(), 0)
        mock_run.assert_not_called()


class ForgejoDindImagePruneTests(unittest.TestCase):
    def load_with_env(self, env_updates):
        env = dict(os.environ)
        env.pop("FORGEJO_DIND_CONTAINER", None)
        env.update(env_updates)
        with mock.patch.dict("os.environ", env, clear=True):
            return load_dind_module()

    def test_default_container_name(self):
        mod = self.load_with_env({})
        self.assertEqual(mod.DIND, "forgejo-local-ci-dind")
        self.assertEqual(mod.INNER[:4], mod.HOST + ["exec", "forgejo-local-ci-dind"])
        self.assertIn("forgejo-local-ci-dind", mod.INNER)

    def test_env_override_updates_dind_and_inner(self):
        mod = self.load_with_env({"FORGEJO_DIND_CONTAINER": "custom-ci-dind"})
        self.assertEqual(mod.DIND, "custom-ci-dind")
        self.assertEqual(mod.INNER[:4], mod.HOST + ["exec", "custom-ci-dind"])
        self.assertNotIn("forgejo-local-ci-dind", mod.INNER)

    def test_idle_returns_true_when_dind_healthy_and_buildkit_idle(self):
        mod = self.load_with_env({})
        calls = []
        buildkit_row = json.dumps({"Names": "buildx_buildkit_ci0", "Image": "moby/buildkit:v0.17"})
        history_row = json.dumps({"record": {"CompletedAt": "2026-12-28T00:00:00Z"}})

        def fake_run(args, timeout=30):
            calls.append(args)
            if args == mod.HOST + ["inspect", "--format", "{{json .State}}", mod.DIND]:
                return json.dumps({"Running": True, "Paused": False, "Restarting": False})
            if args == mod.INNER + ["ps", "--format", "{{json .}}"]:
                return buildkit_row
            if args == mod.INNER + ["exec", "buildx_buildkit_ci0", "buildctl", "debug", "histories", "--format", "{{json .}}"]:
                return history_row
            if args == mod.INNER + ["buildx", "history", "ls", "--builder", "default", "--filter", "status=running", "--format", "{{json .}}"]:
                return ""
            raise AssertionError(args)

        with mock.patch.object(mod, "run", side_effect=fake_run):
            self.assertTrue(mod.idle())
        self.assertEqual(len(calls), 4)

    def test_idle_raises_when_dind_unavailable(self):
        mod = self.load_with_env({})
        bad_states = [
            {"Running": False, "Paused": False, "Restarting": False},
            {"Running": True, "Paused": True, "Restarting": False},
            {"Running": True, "Paused": False, "Restarting": True},
        ]
        for state in bad_states:
            with self.subTest(state=state):
                with mock.patch.object(mod, "run", return_value=json.dumps(state)):
                    with self.assertRaisesRegex(RuntimeError, "DinD is unavailable"):
                        mod.idle()

    def test_idle_returns_false_for_non_buildkit_container(self):
        mod = self.load_with_env({})
        ci_row = json.dumps({"Names": "job-runner-1", "Image": "ghcr.io/example/ci:latest"})

        def fake_run(args, timeout=30):
            if "inspect" in args:
                return json.dumps({"Running": True, "Paused": False, "Restarting": False})
            if "ps" in args:
                return ci_row
            raise AssertionError(args)

        with mock.patch.object(mod, "run", side_effect=fake_run):
            self.assertFalse(mod.idle())

    def test_idle_returns_false_for_incomplete_buildkit_record(self):
        mod = self.load_with_env({})
        buildkit_row = json.dumps({"Names": "buildx_buildkit_ci0", "Image": "moby/buildkit:v0.17"})
        incomplete_row = json.dumps({"record": {"StartedAt": "2026-12-28T00:00:00Z"}})

        def fake_run(args, timeout=30):
            if "inspect" in args:
                return json.dumps({"Running": True, "Paused": False, "Restarting": False})
            if "ps" in args:
                return buildkit_row
            if "buildctl" in args:
                return incomplete_row
            raise AssertionError(args)

        with mock.patch.object(mod, "run", side_effect=fake_run):
            self.assertFalse(mod.idle())

    def test_idle_returns_false_for_active_default_builder_build(self):
        mod = self.load_with_env({})

        def fake_run(args, timeout=30):
            if "inspect" in args:
                return json.dumps({"Running": True, "Paused": False, "Restarting": False})
            if "ps" in args:
                return ""
            if "buildx" in args:
                return json.dumps({"Ref": "abc123", "Status": "running"})
            raise AssertionError(args)

        with mock.patch.object(mod, "run", side_effect=fake_run):
            self.assertFalse(mod.idle())

    def test_main_check_mode_skips_prune(self):
        mod = self.load_with_env({})
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(mod, "idle", return_value=True) as mock_idle, \
             mock.patch.object(mod, "run") as mock_run, \
             mock.patch("sys.argv", ["forgejo-dind-image-prune", "--check"]):
            self.assertEqual(mod.main(), 0)
        mock_idle.assert_called_once_with()
        mock_run.assert_not_called()

    def test_main_apply_mode_prunes_images_with_filter(self):
        mod = self.load_with_env({"FORGEJO_DIND_CONTAINER": "custom-ci-dind"})
        calls = []

        def fake_run(args, timeout=30):
            calls.append((args, timeout))
            return ""

        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
             mock.patch.object(mod, "idle", return_value=True) as mock_idle, \
             mock.patch.object(mod, "run", side_effect=fake_run), \
             mock.patch("sys.argv", ["forgejo-dind-image-prune", "--apply"]):
            self.assertEqual(mod.main(), 0)
        mock_idle.assert_called_once_with()
        self.assertEqual(
            calls,
            [(mod.INNER + ["image", "prune", "--all", "--force", "--filter", "until=168h"], 600)],
        )

    def test_main_skips_when_lock_already_held(self):
        mod = self.load_with_env({})
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "forgejo-runner-space.lock"
            with lock_path.open("a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with mock.patch.dict("os.environ", {"XDG_RUNTIME_DIR": tmp}), \
                     mock.patch.object(mod, "idle") as mock_idle, \
                     mock.patch.object(mod, "run") as mock_run, \
                     mock.patch("sys.argv", ["forgejo-dind-image-prune", "--apply"]):
                    self.assertEqual(mod.main(), 0)
        mock_idle.assert_not_called()
        mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
