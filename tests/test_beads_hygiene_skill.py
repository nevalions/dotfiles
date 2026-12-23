#!/usr/bin/env python3
"""Unit tests for the shared beads-hygiene skill and reference docs."""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = ROOT / "factory" / ".config" / "factory"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

SKILL_DIR = ROOT / "codex-skills/.agents/skills/beads-hygiene"
SKILL_MD = SKILL_DIR / "SKILL.md"
AUDIT_RUBRIC = SKILL_DIR / "references/audit-rubric.md"
CVE_LEVERS_REF = SKILL_DIR / "references/kube-watch-cve-levers.md"
CLAUDE_LINK = ROOT / "claude-skills/.claude/skills/beads-hygiene"


class BeadsHygieneSkillTests(unittest.TestCase):
    def test_files_and_claude_symlink_exist(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), f"Missing {SKILL_MD}")
        self.assertTrue(AUDIT_RUBRIC.is_file(), f"Missing {AUDIT_RUBRIC}")
        self.assertTrue(CVE_LEVERS_REF.is_file(), f"Missing {CVE_LEVERS_REF}")
        self.assertTrue(CLAUDE_LINK.is_symlink(), f"Expected relative symlink at {CLAUDE_LINK}")
        self.assertEqual(
            CLAUDE_LINK.resolve(),
            SKILL_DIR.resolve(),
            "claude-skills symlink must resolve to codex-skills beads-hygiene directory",
        )

    def test_passes_tier1_static_with_zero_findings(self) -> None:
        from lib.skills_eval import run_tier1_static
        from lib.skills_inventory import _load_skill_entry

        for path in (SKILL_MD, CLAUDE_LINK / "SKILL.md"):
            entry = _load_skill_entry(path, tier="local", source_root=path.parent.parent)
            self.assertIsNotNone(entry, f"Failed to parse {path}")
            self.assertEqual(entry["skill_id"], "beads-hygiene")
            self.assertTrue(
                entry["description"].startswith("Use when "),
                f"Description should front-load trigger: {entry['description']!r}",
            )
            res = run_tier1_static(entry)
            self.assertEqual(res["verdict"], "pass", f"{path}: {res['findings']}")
            self.assertEqual(res["findings"], [], f"{path}: {res['findings']}")

    def test_skill_and_references_cover_core_hygiene_contracts(self) -> None:
        skill_text = SKILL_MD.read_text(encoding="utf-8")
        rubric_text = AUDIT_RUBRIC.read_text(encoding="utf-8")
        cve_text = CVE_LEVERS_REF.read_text(encoding="utf-8")

        for expected in (
            "references/audit-rubric.md",
            "references/kube-watch-cve-levers.md",
            "Read-only by default",
            "--limit 0",
            "factory-ctl status --json",
            "bd -C <repo> dolt pull",
            "bd -C <repo> dolt push",
            "reclaim --any-replica",
            "embeddeddolt",
            "auto-factory",
        ):
            self.assertIn(expected, skill_text)

        for expected in (
            "Gemini Helium (Medium)",
            "Orphaned `in_progress` claim",
            "Wrong repository ownership",
            "--parent",
            "--status deferred",
        ):
            self.assertIn(expected, rubric_text)

        for expected in (
            "kube-lvl47/scripts/cve-triage.py",
            "factory-ctl kube-watch status",
            "not_applied",
            "semantic_dedupe",
            "auto-factory",
        ):
            self.assertIn(expected, cve_text)


if __name__ == "__main__":
    unittest.main()
