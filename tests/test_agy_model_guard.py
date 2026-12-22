#!/usr/bin/env python3
"""Unit tests for the global AGY no-hydrogen PreToolUse guard plugin."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / "agy" / ".gemini" / "config" / "plugins" / "workflow"
HOOKS_JSON = WORKFLOW_DIR / "hooks.json"
GUARD_SCRIPT = WORKFLOW_DIR / "model_guard.py"


def _load_guard():
    spec = importlib.util.spec_from_file_location("agy_workflow_model_guard", GUARD_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


class TestAgyModelGuardConfig(unittest.TestCase):
    def test_plugin_hooks_json_valid_and_matches_expected_tools(self) -> None:
        doc = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
        self.assertIn("no-hydrogen-guard", doc)
        pre_tool = doc["no-hydrogen-guard"]["PreToolUse"]
        self.assertEqual(len(pre_tool), 1)
        matcher = pre_tool[0]["matcher"]
        for tool in ("invoke_subagent", "swarm", "run_workflow"):
            self.assertIn(tool, matcher)
        handlers = pre_tool[0]["hooks"]
        self.assertEqual(len(handlers), 1)
        self.assertEqual(handlers[0]["type"], "command")
        self.assertIn("model_guard.py", handlers[0]["command"])
        self.assertTrue(GUARD_SCRIPT.is_file())


class TestAgyModelGuardLogic(unittest.TestCase):
    def test_invoke_subagent_rewrites_flash_and_hydrogen_to_helium(self) -> None:
        cases = (
            ("flash_lite", "Gemini Helium (Low)"),
            ("flash", "Gemini Helium (Medium)"),
            ("FLASH", "Gemini Helium (Medium)"),
            ("Gemini Hydrogen (Low)", "Gemini Helium (Low)"),
            ("Gemini Hydrogen (Medium)", "Gemini Helium (Medium)"),
            ("Gemini Hydrogen (High)", "Gemini Helium (High)"),
            ("Gemini Hydrogen (XHigh)", "Gemini Helium (XHigh)"),
            ("gemini-4-hydrogen-low", "Gemini Helium (Low)"),
            ("gemini-4-hydrogen-medium", "Gemini Helium (Medium)"),
            ("gemini-4-hydrogen-high", "Gemini Helium (High)"),
            ("gemini-4-hydrogen-xhigh", "Gemini Helium (XHigh)"),
            ("gemini-4-hydrogen-tiered-high", "Gemini Helium (High)"),
            ("hydrogen", "Gemini Helium (Medium)"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                res = guard.handle_hook(
                    {
                        "toolCall": {
                            "name": "invoke_subagent",
                            "args": {"TypeName": "research", "Role": "Scan", "Model": raw, "Prompt": "x"},
                        }
                    }
                )
                self.assertEqual(res, {"decision": "allow", "overwrite": {"Model": expected}})

    def test_invoke_subagent_allows_helium_neon_carbon_inherit_and_omitted(self) -> None:
        for raw in (
            None,
            "",
            "inherit",
            "pro",
            "Gemini Helium (Low)",
            "Gemini Helium (Medium)",
            "Gemini Helium (High)",
            "Gemini Helium (XHigh)",
            "Gemini Neon (High)",
            "Gemini Carbon (High)",
        ):
            with self.subTest(raw=raw):
                args = {"TypeName": "research", "Role": "Scan", "Prompt": "x"}
                if raw is not None:
                    args["Model"] = raw
                res = guard.handle_hook({"toolCall": {"name": "invoke_subagent", "args": args}})
                self.assertEqual(res, {"decision": "allow"})

    def test_swarm_rewrites_hydrogen_and_flash_preserving_format(self) -> None:
        cases = (
            ("gemini-4-hydrogen-low", "gemini-helium-low"),
            ("gemini-4-hydrogen-medium", "gemini-helium-medium"),
            ("gemini-4-hydrogen-high", "gemini-helium-high"),
            ("gemini-4-hydrogen-xhigh", "gemini-helium-xhigh"),
            ("Gemini Hydrogen (High)", "Gemini Helium (High)"),
            ("Gemini Hydrogen (Low)", "Gemini Helium (Low)"),
            ("flash_lite", "gemini-helium-low"),
            ("flash", "gemini-helium-medium"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                res = guard.handle_hook(
                    {"toolCall": {"name": "swarm", "args": {"action": "add", "name": "w", "model": raw}}}
                )
                self.assertEqual(res, {"decision": "allow", "overwrite": {"model": expected}})

        res_ok = guard.handle_hook(
            {"toolCall": {"name": "swarm", "args": {"action": "add", "name": "w", "model": "gemini-helium-high"}}}
        )
        self.assertEqual(res_ok, {"decision": "allow"})

    def test_run_workflow_rewrites_inline_script_models(self) -> None:
        script = (
            'a = await agent("one", schema={"type": "string"}, model="flash")\n'
            "b = await agent('two', schema={'type': 'string'}, model='flash_lite')\n"
            'c = await agent("three", schema={"type": "string"}, model="Gemini Hydrogen (High)")\n'
            'd = await agent("four", schema={"type": "string"}, model="inherit")\n'
            'my_model = "flash"\n'
        )
        res = guard.handle_hook(
            {"toolCall": {"name": "run_workflow", "args": {"Description": "test", "Script": script}}}
        )
        self.assertEqual(res["decision"], "allow")
        rewritten = res["overwrite"]["Script"]
        self.assertIn('model="Gemini Helium (Medium)"', rewritten)
        self.assertIn("model='Gemini Helium (Low)'", rewritten)
        self.assertIn('model="Gemini Helium (High)"', rewritten)
        self.assertIn('model="inherit"', rewritten)
        self.assertIn('my_model = "flash"', rewritten)

    def test_run_workflow_allows_clean_inline_script_without_overwrite(self) -> None:
        script = 'res = await agent("ok", schema={"type": "string"}, model="Gemini Helium (Low)")\n'
        res = guard.handle_hook(
            {"toolCall": {"name": "run_workflow", "args": {"Description": "test", "Script": script}}}
        )
        self.assertEqual(res, {"decision": "allow"})

    def test_run_workflow_script_path_denies_hydrogen_and_allows_helium(self) -> None:
        with tempfile.TemporaryDirectory(prefix="model-guard-wf-") as td:
            bad = Path(td) / "bad.py"
            bad.write_text('res = await agent("x", schema={"type": "string"}, model="flash")\n', encoding="utf-8")
            res_bad = guard.handle_hook(
                {"toolCall": {"name": "run_workflow", "args": {"Description": "t", "ScriptPath": str(bad)}}}
            )
            self.assertEqual(res_bad["decision"], "deny")
            self.assertIn("Gemini Helium", res_bad["reason"])

            good = Path(td) / "good.py"
            good.write_text(
                'res = await agent("x", schema={"type": "string"}, model="Gemini Helium (Medium)")\n',
                encoding="utf-8",
            )
            res_good = guard.handle_hook(
                {"toolCall": {"name": "run_workflow", "args": {"Description": "t", "ScriptPath": str(good)}}}
            )
            self.assertEqual(res_good, {"decision": "allow"})

    def test_cli_entrypoint_subprocess_and_fail_open(self) -> None:
        payload = json.dumps(
            {
                "hookEventName": "PreToolUse",
                "toolCall": {"name": "invoke_subagent", "args": {"TypeName": "research", "Model": "flash"}},
            }
        )
        proc = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input=payload,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout),
            {"decision": "allow", "overwrite": {"Model": "Gemini Helium (Medium)"}},
        )

        bad_proc = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input="not-json",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(bad_proc.returncode, 0)
        self.assertEqual(json.loads(bad_proc.stdout), {"decision": "allow"})


if __name__ == "__main__":
    unittest.main()
