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


if __name__ == "__main__":
    unittest.main()
