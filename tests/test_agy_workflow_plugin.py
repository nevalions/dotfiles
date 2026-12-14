#!/usr/bin/env python3
import json
from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = REPO_ROOT / "agy" / ".gemini" / "config" / "plugins" / "workflow"
HONCHO_DIR = REPO_ROOT / "agy" / ".gemini" / "config" / "plugins" / "honcho"


class TestAgyWorkflowPlugin(unittest.TestCase):
    """Verify AGY global workflow and Honcho plugins satisfy AGY discovery and size bounds."""

    def test_workflow_plugin_manifest_and_rules_valid(self):
        manifest = json.loads((WORKFLOW_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest.get("name"), "workflow")
        self.assertFalse(manifest.get("disabled", False))

        rules_path = WORKFLOW_DIR / "rules" / "AGENTS.md"
        raw = rules_path.read_bytes()
        self.assertLess(len(raw), 24000)
        text = raw.decode("utf-8")
        self.assertIn("invoke_subagent", text)
        self.assertIn("factory-ctl fleet sync-dotfiles", text)
        self.assertIn("linroot-wiki-code/RW", text)
        self.assertIn("honcho_conclude", text)
        self.assertIn("Recursion guard", text)

    def test_honcho_plugin_rules_include_auto_recall_and_readback(self):
        rules_path = HONCHO_DIR / "rules" / "AGENTS.md"
        text = rules_path.read_text(encoding="utf-8")
        self.assertIn("honcho_conclude", text)
        self.assertIn("honcho_context", text)
        self.assertIn("readback", text)


if __name__ == "__main__":
    unittest.main()
