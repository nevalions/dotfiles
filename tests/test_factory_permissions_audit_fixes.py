"""Tests for Factory Audit Slice 2 permissions hardening (A2, A4, B2)."""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory/.config/factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.controller import _expand_rules  # noqa: E402
from lib.ledger import FactoryLedger  # noqa: E402
from lib.permissions_stats import _is_safe_suggested_rule, compute_permission_stats  # noqa: E402


class PermissionCandidateFilteringTests(unittest.TestCase):
    def test_bogus_prose_and_numeric_rules_rejected(self) -> None:
        for rule in (
            "command(Approve)",
            "command(from)",
            "command(that)",
            "command(this)",
            "command(the)",
            "command(1)",
            "command(commands)",
            "command(command)",
            "command(mutates)",
            "command(outside)",
            "command(sandbox)",
            "command(bypass)",
            "command(tool)",
            "command(action)",
            "command(running)",
            "command(run)",
            "command(start)",
            "command(starts)",
            "command(with)",
        ):
            self.assertFalse(_is_safe_suggested_rule(rule), f"expected rejected: {rule}")

    def test_valid_rules_still_accepted(self) -> None:
        for rule in (
            "command(docker stop)",
            "command(./init/env-setup.sh)",
            "command(python3 -m unittest)",
        ):
            self.assertTrue(_is_safe_suggested_rule(rule), f"expected accepted: {rule}")

    def test_compute_permission_stats_excludes_bogus_persisted_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = FactoryLedger(Path(td) / "state.db")
            t0 = 1_700_000_000.0
            bogus_patterns = [
                ("Approve", "command(Approve)"),
                ("from", "command(from)"),
                ("that", "command(that)"),
                ("1", "command(1)"),
                ("commands", "command(commands)"),
                ("mutates", "command(mutates)"),
            ]
            for idx, (action, pattern) in enumerate(bogus_patterns):
                for dup in range(2):
                    rec, _ = ledger.open_permission_request(
                        pane_id=f"pane-{idx}-{dup}",
                        lane_id=f"lane-{idx}-{dup}",
                        role="build",
                        repo_name="dotfiles",
                        stage="implement",
                        tool_kind="command",
                        requested_action=action,
                        normalized_pattern=pattern,
                        suggested_rule=pattern,
                        now=t0 + idx * 10.0 + dup,
                    )
                    ledger.resolve_permission_requests(
                        request_id=rec.request_id,
                        outcome="approved",
                        now=t0 + idx * 10.0 + dup + 2.0,
                    )

            for dup in range(2):
                rec, _ = ledger.open_permission_request(
                    pane_id=f"pane-valid-{dup}",
                    lane_id=f"lane-valid-{dup}",
                    role="build",
                    repo_name="ci-images",
                    stage="implement",
                    tool_kind="command",
                    requested_action="./init/env-setup.sh repo-variables --verify",
                    normalized_pattern="command(./init/env-setup.sh)",
                    suggested_rule="command(./init/env-setup.sh)",
                    now=t0 + 200.0 + dup,
                )
                ledger.resolve_permission_requests(
                    request_id=rec.request_id,
                    outcome="approved",
                    now=t0 + 200.0 + dup + 2.0,
                )

            perms_cfg = {
                "ceo": {"allow": [], "deny": []},
                "lane": {"allow": [], "deny": []},
                "repos": {"ci-images": {"allow": []}},
            }
            stats = compute_permission_stats(ledger, existing_permissions=perms_cfg)
            suggested = [item["rule"] for item in stats["candidate_rules"]]
            self.assertEqual(suggested, ["command(./init/env-setup.sh)"])


class PermissionsJsonAuditFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.perms = json.loads((FACTORY_DIR / "permissions.json").read_text(encoding="utf-8"))

    def test_ceo_factory_ctl_on_regex_invariant_and_readonly_subcommands(self) -> None:
        ceo_allow = self.perms["ceo"]["allow"]
        for expected in (
            "command(factory-ctl repo-init)",
            "command(factory-ctl dispatcher status)",
            "command(factory-ctl dispatcher list)",
            "command(factory-ctl deployments --list)",
            "command(factory-ctl graphs)",
            "command(factory-ctl agents)",
            "command(factory-ctl jev status)",
        ):
            self.assertIn(expected, ceo_allow)

        for forbidden in (
            "command(factory-ctl dispatcher)",
            "command(factory-ctl deployments)",
            "command(factory-ctl jev)",
        ):
            self.assertNotIn(forbidden, ceo_allow)

        on_regex_rules = [r for r in ceo_allow if r.startswith("command(regex:^factory-ctl(")]
        self.assertEqual(len(on_regex_rules), 1)
        pattern = on_regex_rules[0][len("command(regex:") : -1]

        for good in (
            "factory-ctl --on bay-claw dispatcher status",
            "factory-ctl --on archlinux dispatcher list --json",
            "factory-ctl --on bay-claw deployments --list",
            "factory-ctl --on bay-claw graphs",
            "factory-ctl --on bay-claw agents",
            "factory-ctl --on bay-claw jev status",
            "factory-ctl --db /tmp/state.db jev status --json",
        ):
            self.assertIsNotNone(re.fullmatch(pattern, good), f"should match: {good}")

        for bad in (
            "factory-ctl --on bay-claw dispatcher enqueue --repo dotfiles",
            "factory-ctl --on bay-claw deployments --up",
            "factory-ctl --on bay-claw jev reload",
            "factory-ctl --on bay-claw graphs; id",
            "factory-ctl --on bay-claw agents && rm -rf /",
        ):
            self.assertIsNone(re.fullmatch(pattern, bad), f"should NOT match: {bad}")

    def test_repo_scoped_narrow_allow_rules(self) -> None:
        repos = self.perms["repos"]

        sb_rules = repos["statsboards-backend"]["allow"]
        self.assertEqual(len(sb_rules), 1)
        sb_pat = sb_rules[0][len("command(regex:") : -1]
        self.assertIsNotNone(
            re.fullmatch(sb_pat, "docker stop statsboards-backend-pr-42-postgres_test-1")
        )
        self.assertIsNotNone(
            re.fullmatch(sb_pat, "docker stop statsboards-backend-feat.login-postgres_test-12")
        )
        for bad in (
            "docker stop nginx",
            "docker stop statsboards-backend-prod-postgres-1",
            "docker stop statsboards-backend-pr-42-postgres_test-1; id",
        ):
            self.assertIsNone(re.fullmatch(sb_pat, bad), f"should NOT match: {bad}")

        ci_rules = repos["ci-images"]["allow"]
        env_rules = [r for r in ci_rules if "env-setup" in r]
        self.assertEqual(len(env_rules), 1)
        ci_pat = env_rules[0][len("command(regex:") : -1]
        for good in (
            "./init/env-setup.sh repo-variables",
            "./init/env-setup.sh repo-variables --dry-run",
            "bash ./init/env-setup.sh repo-variables --verify",
            "bash init/env-setup.sh repo-variables",
            "init/env-setup.sh repo-variables --verify",
        ):
            self.assertIsNotNone(re.fullmatch(ci_pat, good), f"should match: {good}")
        for bad in (
            "./init/env-setup.sh dispatch-watch",
            "./init/env-setup.sh repo-variables --apply",
            "./init/env-setup.sh repo-variables --verify; id",
        ):
            self.assertIsNone(re.fullmatch(ci_pat, bad), f"should NOT match: {bad}")

        pf_rules = repos["portfolio"]["allow"]
        self.assertEqual(len(pf_rules), 1)
        expanded = _expand_rules(pf_rules, {"home": "/home/linroot"})
        pf_pat = expanded[0][len("command(regex:") : -1]
        self.assertIsNotNone(
            re.fullmatch(pf_pat, "ln -s /home/linroot/code/portfolio/node_modules node_modules")
        )
        self.assertIsNotNone(
            re.fullmatch(pf_pat, "ln -s $HOME/code/portfolio/node_modules node_modules")
        )
        for bad in (
            "ln -s /etc/passwd foo",
            "ln -s /home/linroot/code/portfolio/node_modules /tmp/node_modules",
            "ln -sf /home/linroot/code/portfolio/node_modules node_modules",
        ):
            self.assertIsNone(re.fullmatch(pf_pat, bad), f"should NOT match: {bad}")


if __name__ == "__main__":
    unittest.main()
