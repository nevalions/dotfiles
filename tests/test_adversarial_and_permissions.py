"""Unit tests for adversarial review env/resilience and AGY 1.5 permission prompt detection."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.artifacts import run_adversarial_review  # noqa: E402
from lib.controller import _looks_like_permission_prompt  # noqa: E402
from lib.dashboard import summarize_blocked_pane_output  # noqa: E402


def _stream(*, conversation_id: str = "adv-conv-1", model: str = "gemini-4-neon-high", response: str | None = None) -> str:
    lines = [
        json.dumps({"event": "init", "conversation_id": conversation_id, "init": {"model": model}}),
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "step_type": "agent_response",
                    "state": "DONE",
                    "usage": {"input_tokens": 120, "output_tokens": 30},
                },
            }
        ),
    ]
    if response is not None:
        lines.append(json.dumps({"event": "result", "result": {"response": response}}))
    return "\n".join(lines)


class TestAdversarialReviewEnv(unittest.TestCase):
    def test_cleanup_audit_env_is_passed_to_subprocess_run(self) -> None:
        sentinel_env = {"PATH": "/usr/bin", "HTTPS_PROXY": "http://proxy.internal:8443"}
        with tempfile.TemporaryDirectory(prefix="adv-env-") as td:
            wt = Path(td)
            (wt / ".factory").mkdir()
            with (
                mock.patch("lib.artifacts._cleanup_audit_env", return_value=sentinel_env) as mock_env,
                mock.patch("lib.artifacts.subprocess.run") as mock_run,
            ):
                mock_run.return_value = subprocess.CompletedProcess(["agy"], 0, stdout=_stream(response="NO BLOCKING DEFECTS FOUND"), stderr="")
                out_path = run_adversarial_review(wt, dry_run=False)
            mock_env.assert_called_once_with()
            self.assertIs(mock_run.call_args.kwargs["env"], sentinel_env)
            self.assertEqual(mock_run.call_args.kwargs["timeout"], 300)
            self.assertIn("NO BLOCKING DEFECTS FOUND", out_path.read_text(encoding="utf-8"))
            usage_doc = json.loads((wt / ".factory" / "adversarial.usage.json").read_text(encoding="utf-8"))
            self.assertEqual(usage_doc["returncode"], 0)
            self.assertFalse(usage_doc["timed_out"])

    def test_env_backfills_proxy_and_ca_keys_without_mutating_os_environ(self) -> None:
        backfill = {
            "HTTPS_PROXY": "http://proxy.internal:8443",
            "NODE_EXTRA_CA_CERTS": "/etc/ssl/internal-ca.pem",
        }

        def fake_read(key: str, *, env_path: Path | None = None) -> str:
            return backfill.get(key, "")

        with tempfile.TemporaryDirectory(prefix="adv-env-backfill-") as td:
            wt = Path(td)
            (wt / ".factory").mkdir()
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "PATH": "/usr/bin",
                        "HTTP_PROXY": "http://existing:3128",
                        "DISPLAY": ":0",
                        "WAYLAND_DISPLAY": "wayland-0",
                        "XDG_CURRENT_DESKTOP": "COSMIC",
                        "DESKTOP_SESSION": "cosmic",
                        "BROWSER": "firefox",
                        "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:42424",
                    },
                    clear=True,
                ),
                mock.patch("lib.artifacts.read_secure_env_key", side_effect=fake_read),
                mock.patch("lib.artifacts.subprocess.run") as mock_run,
            ):
                mock_run.return_value = subprocess.CompletedProcess(["agy"], 0, stdout=_stream(response="NO BLOCKING DEFECTS FOUND"), stderr="")
                run_adversarial_review(wt, dry_run=False)
                env = mock_run.call_args.kwargs["env"]
                self.assertEqual(env["HTTP_PROXY"], "http://existing:3128")
                self.assertEqual(env["HTTPS_PROXY"], "http://proxy.internal:8443")
                self.assertEqual(env["NODE_EXTRA_CA_CERTS"], "/etc/ssl/internal-ca.pem")
                self.assertEqual(env["BROWSER"], "/bin/false")
                for key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "ANTIGRAVITY_LS_ADDRESS"):
                    self.assertNotIn(key, env)
                self.assertNotIn("HTTPS_PROXY", os.environ)
                self.assertNotIn("NODE_EXTRA_CA_CERTS", os.environ)


class TestAdversarialReviewFailureHandling(unittest.TestCase):
    def _wt(self, td: str) -> Path:
        wt = Path(td)
        (wt / ".factory").mkdir()
        return wt

    def _usage(self, wt: Path) -> dict:
        return json.loads((wt / ".factory" / "adversarial.usage.json").read_text(encoding="utf-8"))

    def test_timeout_with_partial_stdout_writes_usage_and_markdown(self) -> None:
        partial = _stream(conversation_id="adv-partial-1") + '\n{"event": "result", "result": {"resp'
        with tempfile.TemporaryDirectory(prefix="adv-timeout-") as td:
            wt = self._wt(td)
            with mock.patch(
                "lib.artifacts.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=300, output=partial, stderr="slow upstream"),
            ):
                out_path = run_adversarial_review(wt, model="gemini-4-neon-high", dry_run=False)
            self.assertEqual(out_path, wt / ".factory" / "adversarial.md")
            usage_doc = self._usage(wt)
            self.assertEqual(usage_doc["returncode"], 124)
            self.assertTrue(usage_doc["timed_out"])
            self.assertEqual(usage_doc["conversation_id"], "adv-partial-1")
            self.assertEqual(usage_doc["model"], "gemini-4-neon-high")
            self.assertEqual(usage_doc["usage"]["input_tokens"], 120)
            self.assertIsInstance(usage_doc["elapsed_ms"], int)
            body = out_path.read_text(encoding="utf-8")
            self.assertIn("timed out", body)
            self.assertIn("124", body)

    def test_timeout_with_bytes_partial_output_is_decoded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adv-timeout-bytes-") as td:
            wt = self._wt(td)
            with mock.patch(
                "lib.artifacts.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=300, output=b"partial review text", stderr=b"warn"),
            ):
                out_path = run_adversarial_review(wt, dry_run=False)
            usage_doc = self._usage(wt)
            self.assertEqual(usage_doc["returncode"], 124)
            self.assertTrue(usage_doc["timed_out"])
            body = out_path.read_text(encoding="utf-8")
            self.assertIn("timed out", body)
            self.assertIn("partial review text", body)

    def test_timeout_without_output_writes_default_metadata(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adv-timeout-empty-") as td:
            wt = self._wt(td)
            with mock.patch(
                "lib.artifacts.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=300),
            ):
                out_path = run_adversarial_review(wt, model="gemini-4-neon-high", effort="high", dry_run=False)
            usage_doc = self._usage(wt)
            self.assertEqual(usage_doc["returncode"], 124)
            self.assertTrue(usage_doc["timed_out"])
            self.assertEqual(usage_doc["model"], "gemini-4-neon-high")
            self.assertEqual(usage_doc["requested_model"], "gemini-4-neon-high")
            self.assertEqual(usage_doc["conversation_id"], "")
            self.assertEqual(usage_doc["api_calls"], 0)
            self.assertIsNone(usage_doc["usage"])
            self.assertIsInstance(usage_doc["elapsed_ms"], int)
            self.assertIn("timed out", out_path.read_text(encoding="utf-8"))

    def test_file_not_found_writes_usage_and_error_markdown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adv-missing-") as td:
            wt = self._wt(td)
            with mock.patch("lib.artifacts.subprocess.run", side_effect=FileNotFoundError("agy missing")):
                out_path = run_adversarial_review(wt, dry_run=False)
            usage_doc = self._usage(wt)
            self.assertEqual(usage_doc["returncode"], 127)
            self.assertFalse(usage_doc["timed_out"])
            self.assertIn("not found", usage_doc["error"])
            body = out_path.read_text(encoding="utf-8")
            self.assertIn("not found", body)
            self.assertIn("agy", body)

    def test_oserror_maps_to_126_without_raising(self) -> None:
        for exc in (PermissionError("exec denied"), OSError("spawn failed")):
            with tempfile.TemporaryDirectory(prefix="adv-oserror-") as td:
                wt = self._wt(td)
                with mock.patch("lib.artifacts.subprocess.run", side_effect=exc):
                    out_path = run_adversarial_review(wt, dry_run=False)
                usage_doc = self._usage(wt)
                self.assertEqual(usage_doc["returncode"], 126)
                self.assertFalse(usage_doc["timed_out"])
                self.assertIn("could not run agy", usage_doc["error"])
                self.assertIn("could not run agy", out_path.read_text(encoding="utf-8"))

    def test_nonzero_exit_keeps_existing_error_body(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adv-nonzero-") as td:
            wt = self._wt(td)
            with mock.patch("lib.artifacts.subprocess.run") as mock_run:
                mock_run.return_value = subprocess.CompletedProcess(["agy"], 2, stdout="", stderr="boom")
                out_path = run_adversarial_review(wt, dry_run=False)
            usage_doc = self._usage(wt)
            self.assertEqual(usage_doc["returncode"], 2)
            self.assertFalse(usage_doc["timed_out"])
            self.assertNotIn("error", usage_doc)
            self.assertIn("exited 2: boom", out_path.read_text(encoding="utf-8"))

    def test_stale_usage_file_is_removed_before_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="adv-stale-") as td:
            wt = self._wt(td)
            usage_path = wt / ".factory" / "adversarial.usage.json"
            usage_path.write_text('{"stale": true}', encoding="utf-8")
            with mock.patch(
                "lib.artifacts.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd="agy", timeout=300),
            ):
                run_adversarial_review(wt, dry_run=False)
            usage_doc = json.loads(usage_path.read_text(encoding="utf-8"))
            self.assertNotIn("stale", usage_doc)
            self.assertTrue(usage_doc["timed_out"])


class TestLooksLikePermissionPrompt(unittest.TestCase):
    def test_agy15_permission_dialog(self) -> None:
        text = (
            "Do you want to make this edit to controller.py?\n"
            "❯ 1. Yes\n"
            "  2. Yes, and don't ask again\n"
            "  3. No\n"
            "↑/↓ navigate · tab amend · enter confirm"
        )
        self.assertTrue(_looks_like_permission_prompt(text))
        self.assertTrue(_looks_like_permission_prompt("navigate  tab amend"))

    def test_agy15_question_dialog(self) -> None:
        text = "Which approach should I take?\n❯ Option A\n  Option B\n↑/↓ navigate · esc skip"
        self.assertTrue(_looks_like_permission_prompt(text))
        self.assertTrue(_looks_like_permission_prompt("NAVIGATE · ESC SKIP"))

    def test_agy15_trust_dialog(self) -> None:
        self.assertTrue(_looks_like_permission_prompt("Do you trust the contents of this project?"))
        self.assertTrue(_looks_like_permission_prompt("❯ Yes, I trust this folder\n  No, exit"))
        self.assertTrue(_looks_like_permission_prompt("DO YOU TRUST THE CONTENTS OF THIS PROJECT?"))
        self.assertTrue(_looks_like_permission_prompt("navigate · enter confirm"))

    def test_agy15_edit_command_and_proceed_markers(self) -> None:
        self.assertTrue(_looks_like_permission_prompt("tab amend · edit command"))
        self.assertTrue(_looks_like_permission_prompt("Do you want to proceed?"))

    def test_legacy_markers_still_match(self) -> None:
        for marker in (
            "Requesting permission for: command(git push)",
            "Run this command?",
            "Approve bash: ls -la",
            "Always allow in this conversation",
            "Persist to settings.json",
            "No, cancel",
        ):
            self.assertTrue(_looks_like_permission_prompt(marker), marker)

    def test_normal_output_is_not_a_prompt(self) -> None:
        for text in (
            "",
            "def add(a, b):\n    return a + b\n",
            "⠋ Thinking… (esc to cancel)",
            "────────── esc to cancel",
            "● Agent(reviewer) sub:2 working",
            "tasks:1 running",
            "All checks passed: 237 tests OK",
            "git status\nOn branch main\nnothing to commit, working tree clean",
            "Navigate to the settings page to configure proxies.",
            "VERDICT: PASS\nNO BLOCKING DEFECTS FOUND",
        ):
            self.assertFalse(_looks_like_permission_prompt(text), repr(text))


class TestSpinnerOnlyFooterExclusion(unittest.TestCase):
    def test_herdr_menu_footer_with_spinner_stays_status_only(self) -> None:
        raw = "⠋ Working...\n↑/↓ Navigate · tab Amend\n"
        self.assertTrue(_looks_like_permission_prompt(raw))
        self.assertEqual(summarize_blocked_pane_output(raw, fallback=""), "")

    def test_real_agy15_dialog_keeps_substantive_lines(self) -> None:
        raw = (
            "Do you trust the contents of this project?\n"
            "❯ Yes, I trust this folder\n"
            "↑/↓ navigate · enter confirm"
        )
        self.assertTrue(_looks_like_permission_prompt(raw))
        self.assertTrue(summarize_blocked_pane_output(raw, fallback=""))

    def test_agy_auto_mode_banner_and_idle_footer_excluded(self) -> None:
        raw = (
            "Auto is now the default agent mode\n"
            "esc to dismiss\n"
            "> Auto mode: edits & safe commands auto-approved\n"
            "shift+tab to cycle\n"
            "0/1048k\n"
        )
        self.assertEqual(summarize_blocked_pane_output(raw, fallback=""), "")

    def test_agy_auto_mode_banner_with_real_trust_prompt_keeps_prompt(self) -> None:
        raw = (
            "Auto is now the default agent mode\n"
            "esc to dismiss\n"
            "Do you trust the contents of this project?\n"
            "❯ Yes, I trust this folder\n"
            "↑/↓ navigate · enter confirm\n"
            "0/1048k\n"
        )
        summary = summarize_blocked_pane_output(raw, fallback="")
        self.assertIn("Do you trust the contents of this project?", summary)
        self.assertIn("Yes, I trust this folder", summary)

    def test_agy16_chrome_lines_excluded_and_prompts_preserved(self) -> None:
        chrome = "\n".join(
            [
                "╭────────────────────────────╮",
                "┃ Promo banner text          ┃",
                "╰────────────────────────────╯",
                "━━━━━━━━━━━━━━━━━━━━",
                "❯",
                "›",
                "factory | Gemini Helium (High) | [auto]",
                "dev | [insert] | 0k/1048k",
                "dev | [normal] | 12.5k/1048k | Σ 12k | ↻ 4h",
                "5h [██░░] 10%",
                "7d [████] 50%",
                "? for shortcuts",
                "esc to cancel",
                "accept edits on",
                "bypass permissions",
                "[hc] incomplete: older output may be missing",
            ]
        )
        self.assertEqual(summarize_blocked_pane_output(chrome, fallback=""), "")
        self.assertEqual(summarize_blocked_pane_output("──\n>\n[hc] foo", fallback="fallback"), "fallback")

        trust = "Do you trust the contents of this project?\n❯ Yes, I trust this folder\n"
        self.assertIn("Yes, I trust this folder", summarize_blocked_pane_output(trust, fallback=""))
        perm = "Requesting permission for:\nRun this command?\n"
        self.assertIn("Requesting permission for:", summarize_blocked_pane_output(perm, fallback=""))
        self.assertIn("Run this command?", summarize_blocked_pane_output(perm, fallback=""))


if __name__ == "__main__":
    unittest.main()