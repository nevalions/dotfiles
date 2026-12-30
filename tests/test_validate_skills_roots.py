from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import validate


class ValidateSkillsRootsTest(unittest.TestCase):
    def test_validate_skills_passes(self):
        self.assertTrue(validate._validate_skills())

    def test_expected_skill_roots_present(self):
        expected_roots = (
            ROOT / "codex-skills/.agents/skills",
            ROOT / "claude-skills/.claude/skills",
            ROOT / "pi/.pi/agent/skills",
            ROOT / "kimi/.kimi-code/skills",
            ROOT / "hermes/.hermes/skills",
        )
        for root in expected_roots:
            self.assertTrue(root.is_dir(), f"missing skill root: {root}")
        profile_skill_roots = sorted((ROOT / "hermes/profiles").glob("*/skills"))
        self.assertTrue(profile_skill_roots, "expected at least one hermes profile skills root")
        for root in profile_skill_roots:
            self.assertTrue(list(root.rglob("SKILL.md")), f"no SKILL.md under {root}")

    def test_skill_creator_copies_match_canonical(self):
        pairs = (
            (
                ROOT / "hermes/.hermes/skills/autonomous-ai-agents/bot-delegation/SKILL.md",
                ROOT / "hermes/profiles/skill-creator/skills/autonomous-ai-agents/bot-delegation/SKILL.md",
            ),
            (
                ROOT / "hermes/.hermes/skills/memory/repo-memory-to-honcho/SKILL.md",
                ROOT / "hermes/profiles/skill-creator/skills/memory/repo-memory-to-honcho/SKILL.md",
            ),
        )
        for canonical, profile_copy in pairs:
            self.assertEqual(canonical.read_text(encoding="utf-8"), profile_copy.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
