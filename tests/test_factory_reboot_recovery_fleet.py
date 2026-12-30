#!/usr/bin/env python3
"""Tests for Reboot Recovery Slice B: Master HQ systemd unit & fleet wiring."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib import fleet  # noqa: E402


class TestFactoryHqSpaceUnitAndFleetWiring(unittest.TestCase):
    def test_factory_hq_space_service_unit_contents(self) -> None:
        unit_path = REPO_ROOT / "factory" / ".config" / "systemd" / "user" / "factory-hq-space.service"
        self.assertTrue(unit_path.is_file(), f"Missing unit file: {unit_path}")
        text = unit_path.read_text(encoding="utf-8")
        self.assertIn("Description=Workday Agent Factory Master HQ Workspace", text)
        self.assertIn("After=default.target factory-watch.service", text)
        self.assertIn("Wants=factory-watch.service", text)
        self.assertIn("ConditionPathExists=%h/.config/factory/fleet.json", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("RemainAfterExit=yes", text)
        self.assertIn("ExecStart=%h/.local/bin/factory-ctl up --if-master --no-focus", text)
        self.assertIn("WantedBy=default.target", text)

    def test_ensure_factory_systemd_units_master_vs_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            cfg_dir = home / ".config" / "factory"
            unit_dir = home / ".config" / "systemd" / "user"
            cfg_dir.mkdir(parents=True)
            unit_dir.mkdir(parents=True)
            (unit_dir / "factory-watch.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-hq-space.service").write_text("[Unit]\n", encoding="utf-8")
            (unit_dir / "factory-worker-space.service").write_text("[Unit]\n", encoding="utf-8")

            calls: list[list[str]] = []

            def fake_run(argv, **_kwargs):
                calls.append(list(argv))
                if argv[:3] == ["systemctl", "--user", "daemon-reload"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-enabled"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="disabled\n", stderr="")
                if argv[:3] == ["systemctl", "--user", "is-active"]:
                    return subprocess.CompletedProcess(argv, 3, stdout="inactive\n", stderr="")
                if argv[:4] == ["systemctl", "--user", "enable", "--now"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
                if argv[0] == "loginctl":
                    return subprocess.CompletedProcess(argv, 0, stdout="yes\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "master"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                master_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                master_res["services"],
                {
                    "factory-watch.service": "enabled_started",
                    "factory-hq-space.service": "enabled_started",
                },
            )
            self.assertIn(["systemctl", "--user", "enable", "--now", "factory-hq-space.service"], calls)
            self.assertNotIn("factory-worker-space.service", master_res["services"])

            calls.clear()
            (cfg_dir / "fleet.json").write_text(json.dumps({"role": "worker"}), encoding="utf-8")
            with mock.patch("lib.fleet.shutil.which", return_value="/usr/bin/fake"), mock.patch(
                "lib.fleet.subprocess.run", side_effect=fake_run
            ):
                worker_res = fleet._ensure_factory_systemd_units(home)
            self.assertEqual(
                worker_res["services"],
                {
                    "factory-watch.service": "enabled_started",
                    "factory-worker-space.service": "enabled_started",
                },
            )
            self.assertNotIn("factory-hq-space.service", worker_res["services"])
            self.assertNotIn(["systemctl", "--user", "enable", "--now", "factory-hq-space.service"], calls)


if __name__ == "__main__":
    unittest.main()
