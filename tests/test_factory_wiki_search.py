"""Tests for read-only local RW/ wiki search CLI and updated agent prompt/rule docs."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

WORKTREE_ROOT = Path(__file__).resolve().parents[1]
FACTORY_CFG = WORKTREE_ROOT / "factory/.config/factory"
FACTORY_CTL = WORKTREE_ROOT / "factory/.local/bin/factory-ctl"
if str(FACTORY_CFG) not in sys.path:
    sys.path.insert(0, str(FACTORY_CFG))

from lib.wiki_search import (  # noqa: E402
    format_search_results,
    parse_wiki_page,
    search_wiki,
)

PROMPT_AND_DOC_FILES = (
    "factory/.config/factory/prompts/brain.md",
    "factory/.config/factory/prompts/proactive.md",
    "agy/.gemini/config/plugins/workflow/rules/AGENTS.md",
    "AGENTS.md",
    "codex/.codex/AGENTS.md",
    "pi/.pi/agent/AGENTS.md",
    "docs/factory-wiki-workflow.md",
)
BUMP_DOC_FILES = (
    "factory/.config/factory/prompts/brain.md",
    "agy/.gemini/config/plugins/workflow/rules/AGENTS.md",
    "AGENTS.md",
    "codex/.codex/AGENTS.md",
    "pi/.pi/agent/AGENTS.md",
    "docs/factory-wiki-workflow.md",
)


def _write_page(base: Path, rel_path: str, content: str) -> Path:
    target = base / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content.encode("utf-8"))
    return target


class TestWikiSearchParsing(unittest.TestCase):
    def test_frontmatter_inline_block_quoted_crlf_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            rw = Path(tmp) / "RW"
            p_inline = _write_page(
                Path(tmp),
                "RW/topics/inline-tags.md",
                (
                    "---\r\n"
                    'title: "Quoted: Title"\r\n'
                    'tags: [factory, "wiki-search", empty-check]\r\n'
                    "updated: 2026-12-20\r\n"
                    "status: stable\r\n"
                    "type: topic\r\n"
                    "---\r\n"
                    "# Ignored Heading As Title\r\n"
                    "## Real Section\r\n"
                    "```markdown\r\n"
                    "# Fake Heading Inside Backticks\r\n"
                    "```\r\n"
                    "~~~yaml\r\n"
                    "## Fake Heading Inside Tildes\r\n"
                    "~~~\r\n"
                    "### Deep Section ###\r\n"
                ),
            )
            parsed = parse_wiki_page(p_inline, rw, "topics")
            self.assertEqual(parsed["path"], "RW/topics/inline-tags.md")
            self.assertEqual(parsed["slug"], "inline-tags")
            self.assertEqual(parsed["title"], "Quoted: Title")
            self.assertEqual(parsed["tags"], ["factory", "wiki-search", "empty-check"])
            self.assertEqual(parsed["updated"], "2026-12-20")
            self.assertEqual(parsed["status"], "stable")
            self.assertEqual(parsed["type"], "topic")
            self.assertEqual(
                parsed["headings"],
                ["Ignored Heading As Title", "Real Section", "Deep Section"],
            )

            p_block = _write_page(
                Path(tmp),
                "RW/sources/block-tags.md",
                (
                    "---\n"
                    "title: 'Single Quoted'\n"
                    "tags:\n"
                    "  - Alpha\n"
                    "  - \"Beta\"\n"
                    "created: 2026-11-11\n"
                    "---\n"
                    "Body without headings.\n"
                ),
            )
            parsed_block = parse_wiki_page(p_block, rw, "sources")
            self.assertEqual(parsed_block["title"], "Single Quoted")
            self.assertEqual(parsed_block["tags"], ["Alpha", "Beta"])
            self.assertEqual(parsed_block["updated"], "2026-11-11")

            p_empty_tags = _write_page(
                Path(tmp),
                "RW/entities/empty-tags.md",
                "---\ntags: []\n---\n# Heading Fallback\nText.\n",
            )
            parsed_empty = parse_wiki_page(p_empty_tags, rw, "entities")
            self.assertEqual(parsed_empty["tags"], [])
            self.assertEqual(parsed_empty["title"], "Heading Fallback")

            p_raw = _write_page(
                Path(tmp),
                "RW/raw-evidence/no-frontmatter.md",
                "Plain raw evidence log without headings or frontmatter.\n",
            )
            parsed_raw = parse_wiki_page(p_raw, rw, "raw-evidence")
            self.assertEqual(parsed_raw["title"], "no-frontmatter")
            self.assertEqual(parsed_raw["tags"], [])
            self.assertEqual(parsed_raw["updated"], "")
            self.assertEqual(parsed_raw["status"], "")

    def test_frontmatter_single_scalar_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            rw = Path(tmp) / "RW"
            p = _write_page(
                Path(tmp),
                "RW/topics/single-tag.md",
                "---\ntitle: Single Tag\ntags: solo\n---\nBody.\n",
            )
            parsed = parse_wiki_page(p, rw, "topics")
            self.assertEqual(parsed["tags"], ["solo"])


class TestWikiSearchRankingAndFiltering(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

        _write_page(
            self.root,
            "RW/topics/flux.md",
            "---\ntitle: General GitOps\ntags: [k8s]\nupdated: 2026-12-01\n---\nOverview.\n",
        )
        _write_page(
            self.root,
            "RW/topics/gitops-notes.md",
            "---\ntitle: flux\ntags: [k8s]\nupdated: 2026-12-02\n---\nOverview.\n",
        )
        _write_page(
            self.root,
            "RW/topics/tag-match.md",
            "---\ntitle: Unrelated Title\ntags: [flux]\nupdated: 2026-12-03\n---\nNothing else.\n",
        )
        _write_page(
            self.root,
            "RW/topics/heading-match.md",
            "---\ntitle: Another Doc\ntags: [misc]\nupdated: 2026-12-04\n---\n## Flux Rollout\nNotes.\n",
        )
        repeated = " ".join(["flux"] * 80)
        _write_page(
            self.root,
            "RW/topics/body-spam.md",
            f"---\ntitle: Spam Page\ntags: [misc]\nupdated: 2026-12-25\n---\n{repeated}\n",
        )
        _write_page(
            self.root,
            "RW/entities/alpha-beta.md",
            "---\ntitle: Alpha and Beta\ntags: [pair]\nupdated: 2026-12-10\n---\nBoth alpha and beta appear here.\n",
        )
        _write_page(
            self.root,
            "RW/synthesis/only-alpha.md",
            "---\ntitle: Only Alpha\ntags: [solo]\nupdated: 2026-12-10\n---\nOnly alpha appears here.\n",
        )
        _write_page(
            self.root,
            "RW/sources/src-item.md",
            "---\ntitle: Source Item\ntags: [Factory, Docs]\nupdated: 2026-12-05\n---\nDetails for nebula token.\n",
        )
        _write_page(
            self.root,
            "RW/raw-evidence/raw-item.md",
            "# Raw Log\nCaptured nebula raw receipt.\n",
        )
        _write_page(self.root, "RO/secret-mirror.md", "---\ntitle: flux\n---\nflux\n")
        _write_page(self.root, "RW/index.md", "# Index\nflux nebula\n")
        _write_page(self.root, "RW/sources-index.md", "# Sources Index\nflux nebula\n")
        _write_page(self.root, "RW/log.md", "2026-12-01 flux nebula\n")
        _write_page(self.root, "RW/logs/old.md", "flux nebula\n")
        _write_page(self.root, "RW/topics/.hidden.md", "---\ntitle: flux\n---\nflux\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_ranking_order_and_capped_body_score(self):
        res = search_wiki("flux", wiki_dir=self.root)
        self.assertTrue(res["ok"])
        slugs = [r["slug"] for r in res["results"]]
        self.assertEqual(
            slugs,
            ["flux", "gitops-notes", "tag-match", "heading-match", "body-spam"],
        )
        by_slug = {r["slug"]: r for r in res["results"]}
        self.assertGreater(by_slug["flux"]["score"], by_slug["gitops-notes"]["score"])
        self.assertGreater(by_slug["gitops-notes"]["score"], by_slug["tag-match"]["score"])
        self.assertGreater(by_slug["tag-match"]["score"], by_slug["heading-match"]["score"])
        self.assertGreater(by_slug["heading-match"]["score"], by_slug["body-spam"]["score"])
        self.assertEqual(by_slug["body-spam"]["score"], 22)
        self.assertIn("body", by_slug["body-spam"]["matched_in"])
        self.assertIn("slug", by_slug["flux"]["matched_in"])
        self.assertIn("title", by_slug["gitops-notes"]["matched_in"])
        self.assertIn("tags", by_slug["tag-match"]["matched_in"])
        self.assertIn("headings", by_slug["heading-match"]["matched_in"])

    def test_multi_term_bonus_and_tie_breaking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_page(
                root,
                "RW/sources/b-item.md",
                "---\ntitle: Same Score\ntags: [tie]\nupdated: 2026-12-01\n---\nBody.\n",
            )
            _write_page(
                root,
                "RW/topics/z-item.md",
                "---\ntitle: Same Score\ntags: [tie]\nupdated: 2026-12-01\n---\nBody.\n",
            )
            _write_page(
                root,
                "RW/topics/a-item.md",
                "---\ntitle: Same Score\ntags: [tie]\nupdated: 2026-12-01\n---\nBody.\n",
            )
            _write_page(
                root,
                "RW/entities/newer.md",
                "---\ntitle: Same Score\ntags: [tie]\nupdated: 2026-12-15\n---\nBody.\n",
            )
            _write_page(
                root,
                "RW/topics/no-date.md",
                "---\ntitle: Same Score\ntags: [tie]\n---\nBody.\n",
            )
            res = search_wiki("", tag="tie", wiki_dir=root)
            self.assertEqual(
                [r["path"] for r in res["results"]],
                [
                    "RW/entities/newer.md",
                    "RW/topics/a-item.md",
                    "RW/topics/z-item.md",
                    "RW/sources/b-item.md",
                    "RW/topics/no-date.md",
                ],
            )

        multi = search_wiki("alpha beta", wiki_dir=self.root)
        self.assertEqual(multi["results"][0]["slug"], "alpha-beta")
        self.assertGreater(multi["results"][0]["score"], multi["results"][1]["score"])

    def test_category_tag_limit_and_raw_evidence_boundaries(self):
        res_default = search_wiki("nebula", wiki_dir=self.root)
        self.assertEqual([r["path"] for r in res_default["results"]], ["RW/sources/src-item.md"])
        self.assertFalse(res_default["include_raw"])

        res_with_raw = search_wiki("nebula", include_raw=True, wiki_dir=self.root)
        self.assertEqual(
            sorted(r["path"] for r in res_with_raw["results"]),
            ["RW/raw-evidence/raw-item.md", "RW/sources/src-item.md"],
        )

        res_topics_raw = search_wiki("nebula", category="topics", include_raw=True, wiki_dir=self.root)
        self.assertEqual(res_topics_raw["total_matches"], 0)
        self.assertEqual(res_topics_raw["results"], [])

        res_tag_only = search_wiki("", tag="factory", wiki_dir=self.root)
        self.assertEqual([r["path"] for r in res_tag_only["results"]], ["RW/sources/src-item.md"])
        self.assertEqual(res_tag_only["results"][0]["matched_in"], ["tags"])

        res_tag_and_query = search_wiki("nebula", tag="DOCS", wiki_dir=self.root)
        self.assertEqual(res_tag_and_query["total_matches"], 1)

        res_limited = search_wiki("flux", limit=2, wiki_dir=self.root)
        self.assertEqual(res_limited["total_matches"], 5)
        self.assertEqual(len(res_limited["results"]), 2)
        self.assertEqual(res_limited["limit"], 2)

        for r in res_with_raw["results"]:
            self.assertNotIn("RO/", r["path"])
            self.assertNotIn("RW/index.md", r["path"])
            self.assertNotIn("RW/sources-index.md", r["path"])
            self.assertNotIn("RW/log.md", r["path"])
            self.assertNotIn("RW/logs/", r["path"])
            self.assertNotIn(".hidden.md", r["path"])

    def test_validation_errors(self):
        with self.assertRaises(ValueError):
            search_wiki("", wiki_dir=self.root)
        with self.assertRaises(ValueError):
            search_wiki("   ", tag="   ", wiki_dir=self.root)
        with self.assertRaises(ValueError):
            search_wiki("flux", category="raw-evidence", wiki_dir=self.root)
        with self.assertRaises(ValueError):
            search_wiki("flux", limit=0, wiki_dir=self.root)
        with self.assertRaises(ValueError):
            search_wiki("flux", limit=True, wiki_dir=self.root)
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(FileNotFoundError):
                search_wiki("flux", wiki_dir=Path(empty))

    def test_format_search_results(self):
        res = search_wiki("flux", limit=2, wiki_dir=self.root)
        text = format_search_results(res)
        self.assertIn("Found 5 matches in RW/ (showing 2):", text)
        self.assertIn("RW/topics/flux.md", text)

        empty = search_wiki("nonexistent-xyz", wiki_dir=self.root)
        self.assertIn("No matches in RW/", format_search_results(empty))


class TestWikiSearchCLI(unittest.TestCase):
    def _run_cli(self, *cli_args: str, wiki_dir: Path, db_path: Path) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["FACTORY_WIKI_DIR"] = str(wiki_dir)
        return subprocess.run(
            [sys.executable, str(FACTORY_CTL), "--db", str(db_path), "wiki", "search", *cli_args],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_cli_json_text_multiterm_and_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wiki"
            db_path = Path(tmp) / "state.db"
            _write_page(
                root,
                "RW/topics/herdr-factory.md",
                "---\ntitle: Herdr Agent Factory\ntags: [factory, herdr]\nupdated: 2026-12-21\nstatus: stable\n---\nMulti word lookup works cleanly.\n",
            )
            _write_page(
                root,
                "RW/raw-evidence/receipt.md",
                "Multi word raw receipt.\n",
            )

            proc_json = self._run_cli("multi", "word", "--json", wiki_dir=root, db_path=db_path)
            self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
            payload = json.loads(proc_json.stdout)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["query"], "multi word")
            self.assertEqual(payload["total_matches"], 1)
            self.assertEqual(payload["results"][0]["path"], "RW/topics/herdr-factory.md")
            self.assertFalse(db_path.exists())

            proc_raw = self._run_cli("multi word", "--include-raw", "--json", wiki_dir=root, db_path=db_path)
            self.assertEqual(proc_raw.returncode, 0, proc_raw.stderr)
            self.assertEqual(json.loads(proc_raw.stdout)["total_matches"], 2)

            proc_text = self._run_cli("--tag", "HERDR", wiki_dir=root, db_path=db_path)
            self.assertEqual(proc_text.returncode, 0, proc_text.stderr)
            self.assertIn("RW/topics/herdr-factory.md", proc_text.stdout)
            self.assertFalse(db_path.exists())

            proc_zero = self._run_cli("zzz-no-such-term", "--json", wiki_dir=root, db_path=db_path)
            self.assertEqual(proc_zero.returncode, 0, proc_zero.stderr)
            self.assertEqual(json.loads(proc_zero.stdout)["total_matches"], 0)
            self.assertEqual(json.loads(proc_zero.stdout)["results"], [])

    def test_cli_error_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wiki"
            db_path = Path(tmp) / "state.db"

            missing = self._run_cli("flux", "--json", wiki_dir=root, db_path=db_path)
            self.assertEqual(missing.returncode, 1)
            self.assertFalse(json.loads(missing.stdout)["ok"])

            (root / "RW").mkdir(parents=True)
            empty_q = self._run_cli("--json", wiki_dir=root, db_path=db_path)
            self.assertEqual(empty_q.returncode, 1)
            self.assertFalse(json.loads(empty_q.stdout)["ok"])


class TestWikiPromptAndDocUpdates(unittest.TestCase):
    def test_prompts_and_docs_use_search_and_drop_commit_1_plus_2(self):
        cleanup_re = re.compile(r"cleanup\s*\|\s*commit", re.IGNORECASE)
        for rel in PROMPT_AND_DOC_FILES:
            text = (WORKTREE_ROOT / rel).read_text(encoding="utf-8")
            self.assertNotIn("Commit 1+2", text, f"Stale Commit 1+2 in {rel}")
            self.assertIsNone(cleanup_re.search(text), f"Stale cleanup|commit in {rel}")
            self.assertIn("factory-ctl wiki search", text, f"Missing wiki search in {rel}")
        for rel in BUMP_DOC_FILES:
            text = (WORKTREE_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("bump", text, f"Missing bump guidance in {rel}")
            self.assertTrue(
                'kind="bump"' in text or '"kind": "bump"' in text,
                f"Missing kind=bump guidance in {rel}",
            )


if __name__ == "__main__":
    unittest.main()
