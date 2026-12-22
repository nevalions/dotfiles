#!/usr/bin/env python3
"""Unit tests for the shared factory-audit skill and pipeline template."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

SKILL_DIR = ROOT / "codex-skills/.agents/skills/factory-audit"
SKILL_MD = SKILL_DIR / "SKILL.md"
PIPELINE_TEMPLATE = SKILL_DIR / "references/pipeline-template.md"
IMPROVEMENT_RUBRIC = SKILL_DIR / "references/improvement-rubric.md"
CLAUDE_LINK = ROOT / "claude-skills/.claude/skills/factory-audit"


class FactoryAuditSkillTests(unittest.TestCase):
    def test_files_and_claude_symlink_exist(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), f"Missing {SKILL_MD}")
        self.assertTrue(PIPELINE_TEMPLATE.is_file(), f"Missing {PIPELINE_TEMPLATE}")
        self.assertTrue(IMPROVEMENT_RUBRIC.is_file(), f"Missing {IMPROVEMENT_RUBRIC}")
        self.assertTrue(CLAUDE_LINK.is_symlink(), f"Expected relative symlink at {CLAUDE_LINK}")
        self.assertEqual(
            CLAUDE_LINK.resolve(),
            SKILL_DIR.resolve(),
            "claude-skills symlink must resolve to codex-skills factory-audit directory",
        )

    def test_passes_tier1_static_with_zero_findings(self) -> None:
        from lib.skills_eval import run_tier1_static
        from lib.skills_inventory import _load_skill_entry

        for path in (SKILL_MD, CLAUDE_LINK / "SKILL.md"):
            entry = _load_skill_entry(path, tier="local", source_root=path.parent.parent)
            self.assertIsNotNone(entry, f"Failed to parse {path}")
            self.assertEqual(entry["skill_id"], "factory-audit")
            self.assertTrue(
                entry["description"].startswith("Use when "),
                f"Description should front-load trigger: {entry['description']!r}",
            )
            res = run_tier1_static(entry)
            self.assertEqual(res["verdict"], "pass", f"{path}: {res['findings']}")
            self.assertEqual(res["findings"], [], f"{path}: {res['findings']}")

    def test_template_and_rubric_cover_core_audit_contracts(self) -> None:
        skill_text = SKILL_MD.read_text(encoding="utf-8")
        template_text = PIPELINE_TEMPLATE.read_text(encoding="utf-8")
        rubric_text = IMPROVEMENT_RUBRIC.read_text(encoding="utf-8")

        for expected in (
            "references/pipeline-template.md",
            "references/improvement-rubric.md",
            "Read-only by default",
            "honcho_context",
            "Tier A",
            "Tier B",
            "Tier C",
        ):
            self.assertIn(expected, skill_text)

        for expected in (
            "Track 1",
            "Track 2",
            "Track 3",
            "Track 4",
            "Gemini Helium (Low)",
            "Gemini Helium (Medium)",
            "factory-ctl stats --no-sync-tokens",
            "jev-calibration.jsonl",
            "strictly READ-ONLY",
        ):
            self.assertIn(expected, template_text)

        for expected in (
            "VERDICT: FIX",
            "lanes.builder_model",
            "prerequisite_parked",
            "shadow_agree_rate",
            "Tier A",
            "Tier B",
            "Tier C",
        ):
            self.assertIn(expected, rubric_text)


if __name__ == "__main__":
    unittest.main()
