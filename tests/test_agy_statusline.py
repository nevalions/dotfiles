from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "agy/.gemini/antigravity-cli/statusline.py"

spec = importlib.util.spec_from_file_location("agy_statusline", SCRIPT)
assert spec is not None and spec.loader is not None
statusline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(statusline)


class AgyStatuslineTests(unittest.TestCase):
    def test_single_line_full_payload(self):
        now = datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc)
        payload = {
            "workspace": {"current_dir": "/home/user/dotfiles"},
            "vcs": {"type": "git", "branch": "main", "dirty": True},
            "model": {"id": "gemini-4-hydrogen", "display_name": "Gemini 4 Hydrogen", "effort": "high"},
            "context_window": {
                "total_input_tokens": 150_000,
                "total_output_tokens": 60_000,
                "context_window_size": 1_000_000,
                "used_percentage": 55.0,
            },
            "cost": {"total_usd": 0.4213},
            "quota": {
                "gemini-weekly": {
                    "remaining_fraction": 0.88,
                    "reset_time": "2026-07-04T13:00:00Z",
                },
                "gemini-5h": {
                    "remaining_fraction": 0.57,
                    "reset_in_seconds": 7800,
                },
            },
            "terminal_width": 160,
        }
        out = statusline.format_statusline(payload, now=now, color=False, home=Path("/home/user"))
        self.assertEqual(
            out,
            "dotfiles (main*) | Gemini 4 Hydrogen (high) | [▓▓▓▓▓░░░░░] 550k/1000k | Σ 210k $0.42 | 5h [▓▓░░░] 43% ↻2h10m | 7d [░░░░░] 12% ↻3d3h",
        )

    def test_wraps_to_two_lines_when_narrow(self):
        payload = {
            "cwd": "/home/user/dotfiles",
            "vcs": {"branch": "feat/status"},
            "model": {"display_name": "Gemini 4 Argon (Medium)", "effort": "medium"},
            "context_window": {"context_window_size": 1_048_576, "used_percentage": 14.24},
            "quota": {"gemini-weekly": {"remaining_fraction": 0.9378, "reset_in_seconds": 560_580}},
            "terminal_width": 80,
        }
        out = statusline.format_statusline(payload, color=False, home=Path("/home/user"))
        lines = out.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0], "dotfiles (feat/status) | Gemini 4 Argon (Medium)")
        self.assertEqual(lines[1], "[▓░░░░░░░░░] 149k/1048k | 7d [░░░░░] 6% ↻6d11h")

    def test_filters_multiple_families_by_active_model(self):
        payload = {
            "cwd": "/tmp/proj",
            "model": {"display_name": "Claude Sonnet"},
            "quota": {
                "gemini-5h": {"remaining_fraction": 0.9, "reset_in_seconds": 3600},
                "claude-5h": {"remaining_fraction": 0.25, "reset_in_seconds": 1800},
                "claude-weekly": {"remaining_fraction": 0.5, "reset_in_seconds": 86400},
                "g1-credits": {"remaining_amount": 42},
                "disabled-bucket": {"remaining_fraction": 0.0, "disabled": True},
            },
            "terminal_width": 200,
        }
        out = statusline.format_statusline(payload, color=False)
        self.assertIn("5h [▓▓▓░░] 75% ↻30m", out)
        self.assertIn("7d [▓▓░░░] 50% ↻1d0h", out)
        self.assertIn("credits 42", out)
        self.assertNotIn("gemini", out)
        self.assertNotIn("disabled", out)

    def test_colors_thresholds_and_badges(self):
        payload = {
            "cwd": "/home/user",
            "model": {"display_name": "Gemini 4"},
            "cycle_mode": "plan",
            "vim": {"mode": "NORMAL"},
            "subagents": [{"name": "a", "status": "running"}, {"name": "b", "status": "completed"}],
            "task_count": 2,
            "context_window": {"context_window_size": 200_000, "used_percentage": 80},
            "quota": {"gemini-5h": {"remaining_fraction": 0.05}},
            "terminal_width": 200,
        }
        out = statusline.format_statusline(payload, color=True, home=Path("/home/user"))
        self.assertIn("~\033[2m | \033[0mGemini 4", out)
        self.assertIn("[plan] [NORMAL] sub:1 tasks:2", out)
        self.assertIn("\033[31m[▓▓▓▓▓▓▓▓░░] 160k/200k\033[0m", out)
        self.assertIn("\033[31m5h [▓▓▓▓░] 95%\033[0m", out)

    def test_cli_handles_empty_or_invalid_stdin_without_failing(self):
        for raw in ("", "not-json"):
            res = subprocess.run(
                [sys.executable, str(SCRIPT)],
                input=raw,
                text=True,
                capture_output=True,
                env={**os.environ, "NO_COLOR": "1"},
                check=False,
            )
            self.assertEqual(res.returncode, 0)
            self.assertEqual(res.stdout, "")

    def test_cli_renders_json_from_stdin(self):
        payload = {
            "cwd": "/tmp/demo",
            "model": {"display_name": "Gemini 4"},
            "context_window": {"context_window_size": 100_000, "used_percentage": 20},
            "quota": {"gemini-5h": {"remaining_fraction": 0.8, "reset_in_seconds": 600}},
        }
        res = subprocess.run(
            [sys.executable, str(SCRIPT)],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env={**os.environ, "NO_COLOR": "1"},
            check=False,
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "demo | Gemini 4 | [▓▓░░░░░░░░] 20k/100k | 5h [▓░░░░] 20% ↻10m")


if __name__ == "__main__":
    unittest.main()
