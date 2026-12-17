import importlib.machinery
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parents[1] / "cache-maintenance/.local/bin/docker-host-prune"


def load_module():
    loader = importlib.machinery.SourceFileLoader("docker_host_prune", str(SCRIPT))
    spec = importlib.util.spec_from_loader("docker_host_prune", loader)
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


if __name__ == "__main__":
    unittest.main()
