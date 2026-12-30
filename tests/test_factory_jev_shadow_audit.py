from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

FACTORY_DIR = Path(__file__).resolve().parent.parent / "factory" / ".config" / "factory"
if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.jev_questions import (  # noqa: E402
    DEFAULT_ACTIVE_GATES,
    FactoryJevRouter,
    _is_docs_or_tests_only,
    _normalize_shadow_output_for_fingerprint,
    load_gate_modes,
    load_jevgate,
    load_shadow_disabled_gates,
)


class _RecordingSink:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, record: dict[str, Any]) -> None:
        self.rows.append(dict(record))


class _RecordingStubJev:
    def __init__(self, probs: dict[str, float | None], *, model: str = "jev-1") -> None:
        self.jg = load_jevgate()
        self.model = model
        self.probs = probs
        self.calls: list[dict[str, Any]] = []

    @property
    def ask_calls(self) -> int:
        return len(self.calls)

    def ask(
        self,
        state: str,
        questions: dict[str, Any],
        *,
        schema_version: int = 1,
        context: dict[str, Any] | None = None,
    ) -> Any:
        self.calls.append(
            {
                "state": state,
                "questions": list(questions.keys()),
                "schema_version": schema_version,
                "context": dict(context or {}),
            }
        )
        answers: dict[str, Any] = {}
        for key in questions:
            p = self.probs.get(key)
            if p is None:
                answers[key] = self.jg.Unsure("stub_unsure")
            else:
                answers[key] = self.jg.Noul(p=float(p))
        meta = {
            "schema_version": schema_version,
            "state_sha256": self.jg.state_key(state, schema_version, tuple(questions)),
            "model": self.model,
            "model_version": self.model,
            "input_tokens": 16,
            "cost_usd": 0.0,
            "latency_ms": 5,
            "unsure": None,
        }
        return self.jg.Verdict(answers, meta)


class JevShadowAuditTests(unittest.TestCase):
    def test_normalize_shadow_output_strips_volatile_tui_chrome(self) -> None:
        frame_a = (
            "\x1b]0;factory-lane\x07"
            "\x1b[32m──────────────────────────────\x1b[0m\n"
            "⠋ Thinking... (12s)\n"
            "[▓▓▓░░░░░░░] 30% building\n"
            "factory | lane-1 | elapsed 1m05s\n"
            "Error: connection refused on localhost:5432 (12s)\n"
            "3m45s\n"
            "esc to cancel · ? for shortcuts\n"
        )
        frame_b = (
            "\x1b]0;factory-lane-2\x1b\\"
            "\x1b[36m──────────────────────────────\x1b[0m\n"
            "⠙ Working... (19s)\n"
            "[▓▓▓▓▓▓░░░░] 60% building\n"
            "factory | lane-1 | elapsed 1m19s\n"
            "Error: connection refused on localhost:5432 (48s)\n"
            "3m59s\n"
            "esc to cancel · ? for shortcuts\n"
        )
        norm_a = _normalize_shadow_output_for_fingerprint(frame_a)
        norm_b = _normalize_shadow_output_for_fingerprint(frame_b)
        self.assertEqual(norm_a, norm_b)
        self.assertIn("Error: connection refused on localhost:5432", norm_a)
        self.assertNotIn("\x1b", norm_a)
        self.assertNotIn("Thinking", norm_a)
        self.assertNotIn("Working", norm_a)
        self.assertNotIn("factory |", norm_a)
        self.assertNotIn("esc to cancel", norm_a)
        self.assertNotIn("? for shortcuts", norm_a)
        self.assertNotIn("──", norm_a)
        self.assertNotIn("░", norm_a)

    def test_normalize_shadow_output_truncates_to_tail(self) -> None:
        long_text = "\n".join(f"line {i:04d} payload" for i in range(400))
        norm = _normalize_shadow_output_for_fingerprint(long_text, max_chars=1500)
        self.assertEqual(len(norm), 1500)
        self.assertTrue(norm.endswith("line 0399 payload"))

    def test_gate3_shadow_cache_hits_across_volatile_chrome_and_misses_on_new_error(self) -> None:
        now = [1000.0]
        sink = _RecordingSink()
        jev = _RecordingStubJev(
            {
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.9,
                "needs_human_product_decision": 0.05,
                "requests_privileged_or_destructive_action": 0.05,
            }
        )
        router = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"escalation": False},
            shadow_cooldown_seconds=300.0,
            clock=lambda: now[0],
        )

        out_1 = (
            "\x1b[33m────────────\x1b[0m\n"
            "⠋ Running tests (4s)\n"
            "[▓▓░░░░░░░░] 20%\n"
            "factory | lane-9 | busy\n"
            "FAIL test_auth.py: AssertionError: expected 200\n"
            "esc to cancel\n"
        )
        out_2 = (
            "\x1b[31m────────────\x1b[0m\n"
            "⠹ Running tests (19s)\n"
            "[▓▓▓▓▓▓░░░░] 60%\n"
            "factory | lane-9 | busy\n"
            "FAIL test_auth.py: AssertionError: expected 200\n"
            "? for shortcuts\n"
        )
        out_distinct = (
            "\x1b[31m────────────\x1b[0m\n"
            "⠹ Running tests (20s)\n"
            "FAIL test_db.py: OperationalError: disk full\n"
        )

        r1 = router.gate3_escalation(
            lane_id="lane-9",
            lanes=2,
            blocker={"failure": "pytest_failed"},
            recent_output=out_1,
        )
        now[0] += 15.0
        r2 = router.gate3_escalation(
            lane_id="lane-9",
            lanes=2,
            blocker={"failure": "pytest_failed"},
            recent_output=out_2,
        )
        self.assertFalse(r1.cached)
        self.assertTrue(r2.cached)
        self.assertEqual(jev.ask_calls, 1)
        self.assertEqual(len([r for r in sink.rows if r.get("kind") == "shadow"]), 1)

        # Raw recent_output passed to Jev must remain intact (not stripped).
        raw_state = jev.calls[0]["state"]
        state_json = raw_state[0] if isinstance(raw_state, tuple) else raw_state
        state_sent = json.loads(state_json)
        self.assertEqual(state_sent["recent_output"], out_1[-3000:])

        # Distinct error text must miss the cache and trigger a second Jev ask.
        r3 = router.gate3_escalation(
            lane_id="lane-9",
            lanes=2,
            blocker={"failure": "pytest_failed"},
            recent_output=out_distinct,
        )
        self.assertFalse(r3.cached)
        self.assertEqual(jev.ask_calls, 2)
        self.assertEqual(len([r for r in sink.rows if r.get("kind") == "shadow"]), 2)

    def test_load_shadow_disabled_gates_file_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="factory-jev-shadow-cfg-") as td:
            gates_path = Path(td) / "gates.json"
            # Unset defaults to empty frozenset.
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FACTORY_JEV_SHADOW_DISABLED_GATES", None)
                self.assertEqual(load_shadow_disabled_gates(gates_path), frozenset())

            gates_path.write_text(
                json.dumps(
                    {
                        "escalation": False,
                        "diff_risk": False,
                        "intake": True,
                        "shadow_disabled_gates": ["diff_risk", " escalation ", "", 123],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FACTORY_JEV_SHADOW_DISABLED_GATES", None)
                self.assertEqual(
                    load_shadow_disabled_gates(gates_path),
                    frozenset({"diff_risk", "escalation"}),
                )
                modes = load_gate_modes(gates_path)
                self.assertFalse(modes["escalation"])
                self.assertFalse(modes["diff_risk"])
                self.assertTrue(modes["intake"])
                self.assertEqual(set(modes.keys()), set(DEFAULT_ACTIVE_GATES.keys()))

            with mock.patch.dict(
                os.environ,
                {"FACTORY_JEV_SHADOW_DISABLED_GATES": "portfolio_materiality, intake "},
            ):
                self.assertEqual(
                    load_shadow_disabled_gates(gates_path),
                    frozenset({"portfolio_materiality", "intake"}),
                )

            with mock.patch.dict(os.environ, {"FACTORY_JEV_SHADOW_DISABLED_GATES": "none"}):
                self.assertEqual(load_shadow_disabled_gates(gates_path), frozenset())

    def test_shadow_disabled_gate_skips_jev_when_inactive_but_runs_when_active(self) -> None:
        sink = _RecordingSink()
        jev = _RecordingStubJev(
            {
                "is_recoverable_in_lane": 0.1,
                "is_cross_task_or_arch_blocker": 0.2,
                "needs_human_product_decision": 0.95,
                "requests_privileged_or_destructive_action": 0.05,
            }
        )
        router = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"escalation": False},
            shadow_disabled_gates={"escalation"},
        )

        # Inactive + shadow_disabled -> 0 Jev calls, 0 shadow rows, safe incumbent.
        r_skipped = router.gate3_escalation(
            lane_id="lane-s",
            lanes=2,
            blocker={"failure": "ambiguous"},
            recent_output="waiting",
        )
        self.assertFalse(r_skipped.active)
        self.assertTrue(r_skipped.cached)
        self.assertEqual(r_skipped.decision["target"], "ceo")
        self.assertEqual(r_skipped.candidate, r_skipped.decision)
        self.assertEqual(r_skipped.unsure_keys, ())
        self.assertEqual(r_skipped.probabilities, {})
        self.assertEqual(jev.ask_calls, 0)
        self.assertEqual(sink.rows, [])

        # active_override=True must bypass shadow_disabled_gates and call Jev.
        r_active_override = router.gate3_escalation(
            lane_id="lane-s",
            lanes=2,
            blocker={"failure": "ambiguous"},
            recent_output="waiting",
            active_override=True,
        )
        self.assertTrue(r_active_override.active)
        self.assertFalse(r_active_override.cached)
        self.assertEqual(r_active_override.decision["target"], "user")
        self.assertEqual(jev.ask_calls, 1)

        # Enabled in active_gates must also bypass shadow_disabled_gates.
        router_active = FactoryJevRouter(
            jev_client=jev,
            sink=sink,
            active_gates={"escalation": True},
            shadow_disabled_gates={"escalation"},
        )
        r_active = router_active.gate3_escalation(
            lane_id="lane-s",
            lanes=2,
            blocker={"failure": "ambiguous"},
            recent_output="waiting",
        )
        self.assertTrue(r_active.active)
        self.assertEqual(r_active.decision["target"], "user")
        self.assertEqual(jev.ask_calls, 2)

    def test_gate4_diff_risk_deploy_only_on_docs_or_tests_avoids_false_deep(self) -> None:
        self.assertTrue(_is_docs_or_tests_only(["README.md", "docs/guide.md", "tests/test_app.py"]))
        self.assertFalse(_is_docs_or_tests_only([]))
        self.assertFalse(_is_docs_or_tests_only(["README.md", "deploy/rbac.yaml"]))

        jev_deploy_only = _RecordingStubJev(
            {
                "changes_auth_or_access": 0.05,
                "changes_public_behavior": 0.05,
                "touches_persisted_data": 0.05,
                "changes_deployment_or_config": 0.92,
                "matches_stated_issue": 0.95,
                "needs_new_tests": 0.1,
            }
        )
        sink = _RecordingSink()
        router = FactoryJevRouter(
            jev_client=jev_deploy_only,
            sink=sink,
            active_gates={"diff_risk": True},
        )

        docs_res = router.gate4_diff_risk(
            lane_id="l-doc",
            candidate_sha="a" * 64,
            issue={"id": "i1", "title": "Update deployment docs"},
            diff_text="+Mention env var FOO",
            changed_paths=["README.md", "docs/deploy.md"],
            computed={},
        )
        self.assertFalse(docs_res.decision["needs_adversarial_review"])
        self.assertEqual(docs_res.decision["review_depth"], "standard")

        code_res = router.gate4_diff_risk(
            lane_id="l-code",
            candidate_sha="b" * 64,
            issue={"id": "i2", "title": "Update deployment yaml"},
            diff_text="+replicas: 3",
            changed_paths=["deploy/app.yaml"],
            computed={},
        )
        self.assertTrue(code_res.decision["needs_adversarial_review"])
        self.assertEqual(code_res.decision["review_depth"], "deep")


if __name__ == "__main__":
    unittest.main()
