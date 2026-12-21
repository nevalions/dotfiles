from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "factory" / ".config" / "factory"
FACTORY_CTL = REPO_ROOT / "factory" / ".local" / "bin" / "factory-ctl"
PERMISSIONS_JSON = FACTORY_DIR / "permissions.json"

if str(FACTORY_DIR) not in sys.path:
    sys.path.insert(0, str(FACTORY_DIR))

from lib.beads import BeadIssue
from lib.controller import FactoryController
from lib.herdr_client import HerdrClient
from lib.jev_questions import (
    DEFAULT_ACTIVE_GATES,
    FactoryJevRouter,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    load_jevgate,
)
from lib.ledger import FactoryLedger
from lib.llm_router import FlashRouteResult
from lib.thinker_watch import (
    DEFAULT_THINKER_BASE_URL,
    ENV_PAUSED,
    ENV_TOKEN,
    ENV_URL,
    ThinkerApiClient,
    ThinkerApiError,
    ThinkerWatchConfig,
    ThinkerWatcher,
    gather_local_candidates,
    load_thinker_factory_token,
    load_thinker_watch_config,
    merge_candidates,
    save_thinker_watch_config,
)


class _FakeJevClient:
    def __init__(self, answers_map: dict[str, object], *, model: str = "jev-1.13.0", meta: dict | None = None) -> None:
        self.jg = load_jevgate()
        self.model = model
        self.answers_map = dict(answers_map)
        self.meta = dict(meta or {})
        self.calls: list[dict] = []

    def ask(self, state: str, questions: dict, **kwargs):
        self.calls.append({"state": state, "questions": dict(questions), **kwargs})
        resolved = {k: self.answers_map.get(k, self.jg.Unsure("unmocked")) for k in questions}
        return self.jg.Verdict(answers=resolved, meta=self.meta)


class _FakeFlashRouter:
    def __init__(self, result: FlashRouteResult | None = None, exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[dict] = []

    def chat_json(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.exc is not None:
            raise self.exc
        assert self.result is not None
        return self.result


def _agy_stream(
    payload: dict,
    *,
    model: str = "gemini-helium-xhigh",
    conversation_id: str = "conv-1",
    usage: dict | None = None,
) -> str:
    step_update: dict[str, object] = {
        "step_type": "agent_response",
        "state": "DONE",
        "text_delta": json.dumps(payload, ensure_ascii=False),
    }
    if usage is not None:
        step_update["usage"] = dict(usage)
    return (
        "\n".join(
            [
                json.dumps({"event": "init", "conversation_id": conversation_id, "init": {"model": model}}),
                json.dumps({"event": "step_update", "step_update": step_update}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {"status": "SUCCESS", "response": json.dumps(payload, ensure_ascii=False)},
                    }
                ),
            ]
        )
        + "\n"
    )


def _make_noul_router(answers: dict[str, object], cal_log: Path, *, model: str = "jev-1.13.0") -> tuple[FactoryJevRouter, _FakeJevClient]:
    client = _FakeJevClient(answers, model=model)
    router = FactoryJevRouter(
        jev_client=client,
        calibration_log=cal_log,
        active_gates=dict(DEFAULT_ACTIVE_GATES),
    )
    return router, client


class TestThinkerConfigAndSecrets(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cfg_path = self.root / "thinker-watch.json"
        self.db_path = self.root / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def test_defaults_env_overrides_and_clamping(self) -> None:
        cfg = load_thinker_watch_config(self.cfg_path, env={})
        self.assertEqual(cfg.base_url, "https://thinker.butakov.su")
        self.assertEqual(cfg.base_url, DEFAULT_THINKER_BASE_URL)
        self.assertFalse(cfg.enabled)
        self.assertFalse(cfg.paused)

        self.cfg_path.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "paused": False,
                    "base_url": "https://custom.thinker.local///",
                    "lease_seconds": 5,
                    "max_organize": -3,
                    "max_analyze": 999,
                    "max_bead_actions": 100,
                    "retry_delay_seconds": 1,
                    "poll_interval_s": 0.5,
                }
            ),
            encoding="utf-8",
        )
        clamped = load_thinker_watch_config(self.cfg_path, env={})
        self.assertEqual(clamped.base_url, "https://custom.thinker.local")
        self.assertEqual(clamped.lease_seconds, 30)
        self.assertEqual(clamped.max_organize, 0)
        self.assertEqual(clamped.max_analyze, 50)
        self.assertEqual(clamped.max_bead_actions, 50)
        self.assertEqual(clamped.retry_delay_seconds, 5)
        self.assertEqual(clamped.poll_interval_s, 5.0)

        self.cfg_path.write_text(
            json.dumps({"lease_seconds": 99999, "retry_delay_seconds": 999999}),
            encoding="utf-8",
        )
        high = load_thinker_watch_config(self.cfg_path, env={})
        self.assertEqual(high.lease_seconds, 3600)
        self.assertEqual(high.retry_delay_seconds, 86400)

        env_url = load_thinker_watch_config(self.cfg_path, env={ENV_URL: "https://env.thinker.test/"})
        self.assertEqual(env_url.base_url, "https://env.thinker.test")

        for truthy in ("1", "true", "YES", "On"):
            c = load_thinker_watch_config(self.cfg_path, env={ENV_PAUSED: truthy})
            self.assertTrue(c.paused, truthy)
        self.cfg_path.write_text(json.dumps({"paused": True}), encoding="utf-8")
        for falsy in ("0", "false", "NO", "Off"):
            c = load_thinker_watch_config(self.cfg_path, env={ENV_PAUSED: falsy})
            self.assertFalse(c.paused, falsy)

    def test_atomic_save_and_reload_round_trip(self) -> None:
        cfg = ThinkerWatchConfig(
            enabled=True,
            paused=True,
            base_url="https://thinker.example.org/",
            worker_id="node-a",
            poll_interval_s=45.0,
            lease_seconds=420,
            max_organize=4,
            max_analyze=2,
            max_bead_actions=3,
            retry_delay_seconds=120,
            use_flash=False,
            use_jev=False,
            stage1_agy_model=MODEL_BRAIN_FAST,
            auto_spawn_label="auto-run",
            sync_dolt=False,
            wiki_dir=str(self.root / "wiki"),
        )
        saved = save_thinker_watch_config(cfg, self.cfg_path)
        self.assertEqual(saved, self.cfg_path)
        reloaded = load_thinker_watch_config(self.cfg_path, env={})
        self.assertEqual(reloaded.to_dict(), cfg.to_dict())
        self.assertEqual(reloaded.base_url, "https://thinker.example.org")
        self.assertEqual(list(self.root.glob(".*.tmp")), [])

    def test_token_secret_hygiene_and_missing_token_skip(self) -> None:
        env_file = self.root / ".env"
        secret_file_tok = "tok-from-file-123"
        secret_env_tok = "tok-from-env-456"
        env_file.write_text(f"{ENV_TOKEN}={secret_file_tok}\n", encoding="utf-8")
        os.chmod(env_file, 0o644)

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_TOKEN, None)
            self.assertEqual(load_thinker_factory_token(env={}, env_path=env_file), "")

            os.chmod(env_file, 0o600)
            self.assertEqual(load_thinker_factory_token(env={}, env_path=env_file), secret_file_tok)
            self.assertNotIn(ENV_TOKEN, os.environ)

            self.assertEqual(
                load_thinker_factory_token(env={ENV_TOKEN: secret_env_tok}, env_path=env_file),
                secret_env_tok,
            )
            self.assertNotIn(ENV_TOKEN, os.environ)

            cfg = ThinkerWatchConfig(enabled=True, paused=False)
            watcher = ThinkerWatcher(
                self.ledger,
                config_path=self.cfg_path,
                env={ENV_TOKEN: secret_env_tok},
                env_path=env_file,
            )
            self.assertNotIn(secret_env_tok, json.dumps(cfg.to_dict()))
            status = watcher.status(cfg_override=cfg)
            self.assertTrue(status["token_configured"])
            self.assertNotIn(secret_env_tok, json.dumps(status))

            missing_watcher = ThinkerWatcher(
                self.ledger,
                config_path=self.cfg_path,
                env={},
                env_path=self.root / "absent.env",
            )
            res = missing_watcher.tick(cfg_override=cfg)
            self.assertTrue(res["skipped"])
            self.assertEqual(res["reason"], "missing_token")


class TestThinkerLedgerCrud(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = FactoryLedger(db_path=Path(self._tmp.name) / "state.db")

    def test_upsert_preserve_attempts_complete_fail_and_filter(self) -> None:
        created = self.ledger.upsert_thinker_watch_item(
            "thought:t1",
            item_type="thought",
            thought_id="t1",
            stage="organizing",
            status="in_progress",
            entry_kind="idea",
            work_mode="idea_and_solution",
            stage2_model_tier=MODEL_BRAIN_STANDARD,
            resolved_repo="dotfiles",
            increment_attempts=True,
            now=100.0,
            meta={"a": 1},
        )
        self.assertEqual(created.attempts, 1)
        self.assertEqual(created.resolved_repo, "dotfiles")
        self.assertIsNone(created.completed_at)

        updated = self.ledger.upsert_thinker_watch_item(
            "thought:t1",
            item_type="thought",
            thought_id="t1",
            stage="organized",
            status="pending",
            increment_attempts=True,
            now=110.0,
            meta={"b": 2},
        )
        self.assertEqual(updated.attempts, 2)
        self.assertEqual(updated.entry_kind, "idea")
        self.assertEqual(updated.work_mode, "idea_and_solution")
        self.assertEqual(updated.resolved_repo, "dotfiles")
        self.assertEqual(json.loads(updated.meta_json), {"a": 1, "b": 2})

        long_err = "E" * 4500
        failed = self.ledger.mark_thinker_watch_failed("thought:t1", error=long_err, stage="analyzing", now=120.0)
        assert failed is not None
        self.assertEqual(failed.status, "failed")
        self.assertEqual(len(failed.last_error), 4000)
        self.assertEqual(failed.attempts, 3)

        completed = self.ledger.mark_thinker_watch_completed(
            "thought:t1",
            stage="completed",
            outcome_status="ready_for_action",
            now=130.0,
        )
        assert completed is not None
        self.assertEqual(completed.status, "completed")
        self.assertEqual(completed.last_error, "")
        self.assertEqual(completed.completed_at, 130.0)
        self.assertEqual(completed.outcome_status, "ready_for_action")

        self.ledger.upsert_thinker_watch_item(
            "bead_action:a1",
            item_type="bead_action",
            thought_id="t1",
            action_id="a1",
            stage="bead_action",
            status="pending",
            now=140.0,
        )
        self.assertEqual(len(self.ledger.list_thinker_watch_items(status="completed")), 1)
        self.assertEqual(len(self.ledger.list_thinker_watch_items(item_type="bead_action")), 1)
        self.assertEqual(len(self.ledger.list_thinker_watch_items(thought_id="t1")), 2)
        self.assertEqual(self.ledger.list_thinker_watch_items(thought_id="missing"), [])


class TestJevThinkerGates(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cal_log = Path(self._tmp.name) / "jev-cal.jsonl"
        self.jg = load_jevgate()

    def test_default_gates_are_active(self) -> None:
        self.assertTrue(DEFAULT_ACTIVE_GATES["thinker_stage1"])
        self.assertTrue(DEFAULT_ACTIVE_GATES["thinker_stage2"])

    def test_gate1_empty_candidates_and_repos_omit_choice_questions(self) -> None:
        router, client = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                "states_already_made_decision": self.jg.Noul(0.05),
                "asks_for_solution_or_design": self.jg.Noul(0.92),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
            },
            self.cal_log,
        )
        res = router.gate13_thinker_stage1(
            thought_id="t-empty",
            title="New idea",
            clean_markdown="Build helper",
            candidates={},
            known_repos=[],
        )
        asked_keys = set(client.calls[0]["questions"].keys())
        self.assertNotIn("closest_existing_item", asked_keys)
        self.assertNotIn("matches_existing_candidate", asked_keys)
        self.assertNotIn("target_repo", asked_keys)
        self.assertNotIn("targets_known_repo", asked_keys)
        self.assertEqual(res.decision["entry_kind"], "idea")
        self.assertEqual(res.decision["work_mode"], "idea_and_solution")
        self.assertEqual(res.decision["stage2_model_tier"], MODEL_BRAIN_STANDARD)
        self.assertIsNone(res.decision["matched_item_key"])
        self.assertIsNone(res.decision["resolved_repo"])

    def test_gate1_candidate_match_and_repo_override_rules(self) -> None:
        cands = {"wiki:RW/topics/auth.md": {"title": "Auth", "summary": "Authelia"}}
        repos = ["dotfiles", "kube-lvl47"]

        r_match, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                "states_already_made_decision": self.jg.Noul(0.1),
                "asks_for_solution_or_design": self.jg.Noul(0.2),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.9),
                "matches_existing_candidate": self.jg.Noul(0.91),
                "closest_existing_item": self.jg.Choice("wiki:RW/topics/auth.md", {"wiki:RW/topics/auth.md": 0.92}, 0.92),
                "targets_known_repo": self.jg.Noul(0.95),
                "target_repo": self.jg.Choice("kube-lvl47", {"kube-lvl47": 0.95, "dotfiles": 0.05}, 0.9),
            },
            self.cal_log,
        )
        res = r_match.gate13_thinker_stage1(
            thought_id="t1",
            title="Check auth",
            clean_markdown="Verify auth",
            candidates=cands,
            known_repos=repos,
        )
        self.assertEqual(res.decision["matched_item_key"], "wiki:RW/topics/auth.md")
        self.assertEqual(res.decision["resolved_repo"], "kube-lvl47")
        self.assertEqual(res.decision["work_mode"], "verify_existing_decision")
        self.assertEqual(res.decision["stage2_model_tier"], MODEL_BRAIN)

        rec = res.decision["jev_record"]
        self.assertEqual(rec["gate_name"], "thinker_stage1")
        self.assertEqual(rec["model"], "jev-1.13.0")
        self.assertEqual(rec["threshold"], 0.7)
        self.assertTrue(rec["configured"])
        self.assertIsNone(rec["fallback_reason"])
        self.assertTrue(rec["evaluated_at"].endswith("Z"))
        self.assertEqual(rec["answers"]["matches_existing_candidate"]["type"], "noul")
        self.assertEqual(rec["answers"]["closest_existing_item"]["type"], "choice")
        self.assertEqual(rec["decisions"]["matched_item_key"], "wiki:RW/topics/auth.md")

        r_nomatch, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                "states_already_made_decision": self.jg.Noul(0.1),
                "asks_for_solution_or_design": self.jg.Noul(0.1),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                "matches_existing_candidate": self.jg.Noul(0.1),
                "closest_existing_item": self.jg.Choice("wiki:RW/topics/auth.md", {"wiki:RW/topics/auth.md": 0.99}, 0.99),
                "targets_known_repo": self.jg.Noul(0.1),
                "target_repo": self.jg.Choice("kube-lvl47", {"kube-lvl47": 0.95, "dotfiles": 0.05}, 0.9),
            },
            self.cal_log,
        )
        res_no = r_nomatch.gate13_thinker_stage1(
            thought_id="t2",
            title="Note",
            clean_markdown="General note",
            candidates=cands,
            known_repos=repos,
        )
        self.assertIsNone(res_no.decision["matched_item_key"])
        self.assertIsNone(res_no.decision["resolved_repo"])

        r_bad_opt, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                "states_already_made_decision": self.jg.Noul(0.1),
                "asks_for_solution_or_design": self.jg.Noul(0.1),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                "matches_existing_candidate": self.jg.Noul(0.95),
                "closest_existing_item": self.jg.Choice("bogus:key", {"bogus:key": 0.99}, 0.99),
                "targets_known_repo": self.jg.Noul(0.95),
                "target_repo": self.jg.Choice("unknown-repo", {"unknown-repo": 0.99}, 0.99),
            },
            self.cal_log,
        )
        res_bad = r_bad_opt.gate13_thinker_stage1(
            thought_id="t2b",
            title="Bad choice",
            clean_markdown="Invalid option key",
            candidates=cands,
            known_repos=repos,
        )
        self.assertIsNone(res_bad.decision["matched_item_key"])
        self.assertIsNone(res_bad.decision["resolved_repo"])

        r_unsure, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Unsure("timeout"),
                "states_already_made_decision": self.jg.Unsure("timeout"),
                "asks_for_solution_or_design": self.jg.Unsure("timeout"),
                "needs_deep_architecture_reasoning": self.jg.Unsure("timeout"),
                "matches_existing_candidate": self.jg.Unsure("timeout"),
                "closest_existing_item": self.jg.Choice("wiki:RW/topics/auth.md", {"wiki:RW/topics/auth.md": 0.9}, 0.9),
                "targets_known_repo": self.jg.Unsure("timeout"),
                "target_repo": self.jg.Choice("kube-lvl47", {"kube-lvl47": 0.95, "dotfiles": 0.05}, 0.9),
            },
            self.cal_log,
        )
        res_u = r_unsure.gate13_thinker_stage1(
            thought_id="t3",
            title="Pinned",
            clean_markdown="Pinned repo",
            pinned_repo="dotfiles",
            user_kind_hint="decision",
            candidates=cands,
            known_repos=repos,
        )
        self.assertIsNone(res_u.decision["matched_item_key"])
        self.assertEqual(res_u.decision["resolved_repo"], "dotfiles")
        self.assertEqual(res_u.decision["entry_kind"], "decision")
        self.assertEqual(res_u.decision["jev_record"]["answers"]["matches_existing_candidate"]["type"], "unsure")

    def test_gate1_inferred_kinds_and_all_work_modes(self) -> None:
        cases = [
            (
                {
                    "is_dream_or_personal_reflection": self.jg.Noul(0.1),
                    "states_already_made_decision": self.jg.Noul(0.9),
                    "asks_for_solution_or_design": self.jg.Noul(0.1),
                    "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                },
                "decision",
                "verify_existing_decision",
                MODEL_BRAIN_STANDARD,
            ),
            (
                {
                    "is_dream_or_personal_reflection": self.jg.Noul(0.95),
                    "states_already_made_decision": self.jg.Noul(0.05),
                    "asks_for_solution_or_design": self.jg.Noul(0.05),
                    "needs_deep_architecture_reasoning": self.jg.Noul(0.05),
                },
                "dream",
                "gentle_reflection_and_connections",
                MODEL_BRAIN_FAST,
            ),
            (
                {
                    "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                    "states_already_made_decision": self.jg.Noul(0.05),
                    "asks_for_solution_or_design": self.jg.Noul(0.9),
                    "needs_deep_architecture_reasoning": self.jg.Noul(0.95),
                },
                "idea",
                "deep_architecture_solution",
                MODEL_BRAIN,
            ),
            (
                {
                    "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                    "states_already_made_decision": self.jg.Noul(0.05),
                    "asks_for_solution_or_design": self.jg.Noul(0.05),
                    "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                },
                "note",
                "idea_and_solution",
                MODEL_BRAIN_STANDARD,
            ),
            (
                {
                    "is_dream_or_personal_reflection": self.jg.Unsure("low_conf"),
                    "states_already_made_decision": self.jg.Noul(0.1),
                    "asks_for_solution_or_design": self.jg.Noul(0.1),
                    "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                },
                "thought",
                "idea_and_solution",
                MODEL_BRAIN_STANDARD,
            ),
        ]
        for idx, (answers, exp_kind, exp_mode, exp_tier) in enumerate(cases):
            router, _ = _make_noul_router(answers, self.cal_log)
            res = router.gate13_thinker_stage1(
                thought_id=f"tc-{idx}",
                title="Title",
                clean_markdown="Body",
            )
            self.assertEqual(res.decision["entry_kind"], exp_kind, idx)
            self.assertEqual(res.decision["work_mode"], exp_mode, idx)
            self.assertEqual(res.decision["stage2_model_tier"], exp_tier, idx)

    def test_gate2_truth_table_and_all_unsure_fallback(self) -> None:
        cases = [
            (
                {
                    "confirmed_already_decided": self.jg.Noul(0.95),
                    "conflicts_with_prior_decision": self.jg.Noul(0.05),
                    "has_concrete_actionable_task": self.jg.Noul(0.1),
                    "requires_user_choice_first": self.jg.Noul(0.1),
                },
                "already_decided",
                False,
            ),
            (
                {
                    "confirmed_already_decided": self.jg.Noul(0.9),
                    "conflicts_with_prior_decision": self.jg.Noul(0.9),
                    "has_concrete_actionable_task": self.jg.Noul(0.1),
                    "requires_user_choice_first": self.jg.Noul(0.1),
                },
                "needs_decision",
                False,
            ),
            (
                {
                    "confirmed_already_decided": self.jg.Noul(0.1),
                    "conflicts_with_prior_decision": self.jg.Noul(0.1),
                    "has_concrete_actionable_task": self.jg.Noul(0.9),
                    "requires_user_choice_first": self.jg.Noul(0.9),
                },
                "needs_decision",
                False,
            ),
            (
                {
                    "confirmed_already_decided": self.jg.Noul(0.1),
                    "conflicts_with_prior_decision": self.jg.Noul(0.1),
                    "has_concrete_actionable_task": self.jg.Noul(0.92),
                    "requires_user_choice_first": self.jg.Noul(0.08),
                },
                "ready_for_action",
                False,
            ),
            (
                {
                    "confirmed_already_decided": self.jg.Noul(0.1),
                    "conflicts_with_prior_decision": self.jg.Noul(0.1),
                    "has_concrete_actionable_task": self.jg.Noul(0.1),
                    "requires_user_choice_first": self.jg.Noul(0.1),
                },
                "organized_insight",
                False,
            ),
            (
                {
                    "confirmed_already_decided": self.jg.Unsure("no_key"),
                    "conflicts_with_prior_decision": self.jg.Unsure("no_key"),
                    "has_concrete_actionable_task": self.jg.Unsure("no_key"),
                    "requires_user_choice_first": self.jg.Unsure("no_key"),
                },
                "needs_decision",
                True,
            ),
        ]
        for idx, (answers, exp_outcome, exp_fallback) in enumerate(cases):
            router, _ = _make_noul_router(answers, self.cal_log)
            res = router.gate14_thinker_stage2(
                thought_id=f"s2-{idx}",
                title="Title",
                clean_markdown="Body",
                stage2={"verdict_type": "needs_decision", "analysis_markdown": "analysis"},
            )
            self.assertEqual(res.decision["outcome_status"], exp_outcome, idx)
            self.assertEqual(res.decision["used_fallback"], exp_fallback, idx)
            self.assertEqual(res.decision["jev_record"]["gate_name"], "thinker_stage2")

    def test_gates_unconfigured_real_jev_client_records_not_configured(self) -> None:
        router = FactoryJevRouter(
            jev_client=self.jg.Jev(api_key=""),
            calibration_log=self.cal_log,
            active_gates=dict(DEFAULT_ACTIVE_GATES),
        )
        r1 = router.gate13_thinker_stage1(
            thought_id="t-unconf",
            title="Idea",
            clean_markdown="Some idea",
        )
        rec1 = r1.decision["jev_record"]
        self.assertFalse(rec1["configured"])
        self.assertEqual(rec1["fallback_reason"], "not_configured")
        self.assertEqual(rec1["model"], "jev-1.13.0")

        r2 = router.gate14_thinker_stage2(
            thought_id="t-unconf",
            title="Idea",
            clean_markdown="Some idea",
            stage2={"verdict_type": "needs_decision", "analysis_markdown": "analysis"},
        )
        rec2 = r2.decision["jev_record"]
        self.assertFalse(rec2["configured"])
        self.assertEqual(rec2["fallback_reason"], "not_configured")
        self.assertEqual(rec2["model"], "jev-1.13.0")
        self.assertEqual(r2.decision["outcome_status"], "needs_decision")
        self.assertTrue(r2.decision["used_fallback"])


class TestThinkerApiClientAndDryRun(unittest.TestCase):
    def test_all_endpoints_headers_url_quoting_and_redaction(self) -> None:
        token = "super-secret-thinker-token"
        seen: list[tuple[str, str, dict[str, str], dict | None]] = []

        def transport(method, url, headers, body, timeout):
            seen.append((method, url, dict(headers), json.loads(body.decode("utf-8")) if body else None))
            if url.endswith("/api/factory/status"):
                return {"pending_organize": 2, "pending_analyze": 1, "pending_bead_actions": 0}
            return {"ok": True}

        client = ThinkerApiClient("https://thinker.butakov.su/", token, transport=transport)
        self.assertEqual(client.get_status()["pending_organize"], 2)
        client.claim(worker_id="w1", max_organize=3, max_analyze=2, max_bead_actions=4, lease_seconds=120)
        client.submit_stage1("th/1 a", worker_id="w1", stage1={"title": "T"})
        client.submit_stage2("th/1 a", worker_id="w1", stage2={"analysis_markdown": "A"}, outcome_status="organized_insight")
        client.report_fail("th/1 a", worker_id="w1", stage="analyzing", error=f"bad {token}", retryable=True)
        client.complete_bead_action("act/9 b", worker_id="w1", success=True, bead_id="b-1", repo="dotfiles")

        paths = [(m, u.replace("https://thinker.butakov.su", "")) for m, u, _, _ in seen]
        self.assertEqual(
            paths,
            [
                ("GET", "/api/factory/status"),
                ("POST", "/api/factory/claim"),
                ("POST", "/api/factory/thoughts/th%2F1%20a/stage1"),
                ("POST", "/api/factory/thoughts/th%2F1%20a/stage2"),
                ("POST", "/api/factory/thoughts/th%2F1%20a/fail"),
                ("POST", "/api/factory/bead-actions/act%2F9%20b/complete"),
            ],
        )
        for _, _, headers, _ in seen:
            self.assertEqual(headers["Authorization"], f"Bearer {token}")
            self.assertEqual(headers["Content-Type"], "application/json")
            self.assertEqual(headers["Accept"], "application/json")
            self.assertEqual(headers["User-Agent"], "factory-thinker-watch/1.0")
            self.assertFalse(any(k.lower().startswith("remote-") for k in headers))

        self.assertNotIn(token, seen[4][3]["error"])
        self.assertIn("[REDACTED]", seen[4][3]["error"])

        def http_fail(method, url, headers, body, timeout):
            raise urllib.error.HTTPError(
                url,
                401,
                "Unauthorized",
                hdrs=None,
                fp=io.BytesIO(f"invalid bearer {token}".encode("utf-8")),
            )

        fail_client = ThinkerApiClient("https://thinker.butakov.su", token, transport=http_fail)
        with self.assertRaises(ThinkerApiError) as ctx:
            fail_client.get_status()
        self.assertNotIn(token, str(ctx.exception))
        self.assertNotIn(token, ctx.exception.body)
        self.assertIn("[REDACTED]", str(ctx.exception))

        def generic_fail(method, url, headers, body, timeout):
            raise RuntimeError(f"boom {token}")

        gen_client = ThinkerApiClient("https://thinker.butakov.su", token, transport=generic_fail)
        with self.assertRaises(ThinkerApiError) as ctx2:
            gen_client.get_status()
        self.assertNotIn(token, str(ctx2.exception))

    def test_dry_run_calls_status_only_never_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = FactoryLedger(db_path=Path(tmp) / "state.db")
            called: list[str] = []

            def transport(method, url, headers, body, timeout):
                called.append(f"{method} {url}")
                return {"pending_organize": 1}

            client = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
            watcher = ThinkerWatcher(ledger, api_client=client)
            res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), dry_run=True)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertEqual(called, ["GET https://thinker.butakov.su/api/factory/status"])


class TestThinkerStagesAndDedupe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")
        self.cal_log = self.root / "jev-cal.jsonl"
        self.jg = load_jevgate()

        self.wiki_dir = self.root / "wiki"
        (self.wiki_dir / "RW" / "topics").mkdir(parents=True)
        (self.wiki_dir / "RW" / "topics" / "authelia.md").write_text(
            "# Authelia прокси\nНастройка авторизации для Thinker API.\n",
            encoding="utf-8",
        )
        (self.wiki_dir / "RO" / "topics").mkdir(parents=True)
        (self.wiki_dir / "RO" / "topics" / "secret.md").write_text(
            "# Secret RO\nAuthelia Thinker token\n",
            encoding="utf-8",
        )
        self.repo_a = self.root / "repos" / "dotfiles"
        self.repo_a.mkdir(parents=True)
        self.repo_b = self.root / "repos" / "thinker"
        self.repo_b.mkdir(parents=True)

    def _make_api_mock(self, claim_payload: dict) -> tuple[ThinkerApiClient, list[tuple[str, str, dict | None]]]:
        calls: list[tuple[str, str, dict | None]] = []

        def transport(method, url, headers, body, timeout):
            parsed = json.loads(body.decode("utf-8")) if body else None
            calls.append((method, url.replace("https://thinker.butakov.su", ""), parsed))
            if url.endswith("/api/factory/claim"):
                return claim_payload
            return {"ok": True}

        return ThinkerApiClient("https://thinker.butakov.su", "tok-test", transport=transport), calls

    def test_local_dedupe_cyrillic_rw_only_and_graceful_degradation(self) -> None:
        def beads_fn(repo: Path):
            if repo.name == "dotfiles":
                raise RuntimeError("bd down")
            return (
                [BeadIssue(id="th-1", title="Авторизация Thinker", status="open", issue_type="task")],
                None,
            )

        local = gather_local_candidates(
            "авторизация thinker",
            wiki_dir=self.wiki_dir,
            repos=[self.repo_a, self.repo_b],
            list_open_beads_fn=beads_fn,
            limit=10,
        )
        keys = [c["key"] for c in local]
        self.assertIn("wiki:RW/topics/authelia.md", keys)
        self.assertIn("bead:thinker:th-1", keys)
        self.assertFalse(any("RO/" in k for k in keys))

        no_wiki = gather_local_candidates(
            "thinker",
            wiki_dir=self.root / "missing-wiki",
            repos=[self.repo_b],
            list_open_beads_fn=beads_fn,
            limit=10,
        )
        self.assertEqual([c["key"] for c in no_wiki], ["bead:thinker:th-1"])

        merged = merge_candidates(
            [
                {"key": "thought:1", "title": "From Thinker"},
                {"key": "wiki:RW/topics/authelia.md", "title": "Thinker Copy"},
            ],
            local,
        )
        self.assertEqual(list(merged.keys())[0], "thought:1")
        self.assertEqual(merged["wiki:RW/topics/authelia.md"]["title"], "Thinker Copy")

    def test_stage1_flash_primary_preserves_raw_text_and_fixes_spoiled_words(self) -> None:
        raw_text = "проверить аутхелия в thinker"
        flash = _FakeFlashRouter(
            result=FlashRouteResult(
                ok=True,
                provider="opencode-go",
                model="deepseek-v4.1-flash",
                parsed={
                    "title": "Проверить Authelia в Thinker",
                    "clean_markdown": "Проверить Authelia в Thinker.",
                    "summary": "Проверка интеграции Authelia",
                    "language": "ru",
                    "extracted_points": ["Authelia"],
                    "spoiled_words_fixed": [{"heard": "аутхелия", "fixed": "Authelia", "reason": "ASR"}],
                    "tags": ["auth"],
                },
            )
        )
        jev, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.05),
                "states_already_made_decision": self.jg.Noul(0.1),
                "asks_for_solution_or_design": self.jg.Noul(0.85),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
                "matches_existing_candidate": self.jg.Noul(0.9),
                "closest_existing_item": self.jg.Choice(
                    "wiki:RW/topics/authelia.md", {"wiki:RW/topics/authelia.md": 0.9}, 0.9
                ),
                "targets_known_repo": self.jg.Noul(0.9),
                "target_repo": self.jg.Choice("thinker", {"thinker": 0.9, "dotfiles": 0.1}, 0.8),
            },
            self.cal_log,
        )
        thought = {"id": "t-ru-1", "raw_text": raw_text, "user_kind_hint": "auto", "candidates": []}
        api, calls = self._make_api_mock({"organize_batch": [thought], "analyze_batch": [], "bead_actions": []})
        agy_called: list[str] = []
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=api,
            flash_router=flash,
            jev_router=jev,
            agy_runner=lambda *a, **kw: (agy_called.append("called") or (0, "", "")),
            discover_repos_fn=lambda: [self.repo_a, self.repo_b],
            list_open_beads_fn=lambda _r: ([], None),
            wiki_dir=self.wiki_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_flash=True, use_jev=True))
        self.assertTrue(res["ok"])
        self.assertEqual(agy_called, [])
        self.assertEqual(thought["raw_text"], raw_text)
        stage1_call = next(payload for m, path, payload in calls if path.endswith("/stage1"))
        assert stage1_call is not None
        self.assertEqual(stage1_call["stage1"]["spoiled_words_fixed"][0]["fixed"], "Authelia")
        self.assertEqual(stage1_call["matched_candidate_key"], "wiki:RW/topics/authelia.md")
        self.assertEqual(stage1_call["resolved_repo"], "thinker")

    def test_stage1_agy_fallback_and_both_fail_reports_fail(self) -> None:
        thought = {"id": "t-fb", "raw_text": "fix parser"}
        seen_agy: list[dict] = []

        def agy_ok(prompt, *, model, settings_json, timeout_s, cwd=None):
            seen_agy.append({"model": model, "settings": json.loads(settings_json)})
            return 0, _agy_stream({"title": "Fix parser", "clean_markdown": "Fix parser cleanly."}), ""

        api, calls = self._make_api_mock({"organize_batch": [thought], "analyze_batch": [], "bead_actions": []})
        jev, _ = _make_noul_router(
            {
                "is_dream_or_personal_reflection": self.jg.Noul(0.1),
                "states_already_made_decision": self.jg.Noul(0.1),
                "asks_for_solution_or_design": self.jg.Noul(0.9),
                "needs_deep_architecture_reasoning": self.jg.Noul(0.1),
            },
            self.cal_log,
        )
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=api,
            flash_router=_FakeFlashRouter(exc=RuntimeError("flash down")),
            jev_router=jev,
            agy_runner=agy_ok,
            discover_repos_fn=lambda: [],
            wiki_dir=self.wiki_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_flash=True, use_jev=True))
        self.assertTrue(res["ok"])
        self.assertEqual(seen_agy[0]["model"], MODEL_BRAIN_FAST)
        self.assertIn("write_file(*)", seen_agy[0]["settings"]["permissions"]["deny"])
        self.assertIn("command(*)", seen_agy[0]["settings"]["permissions"]["deny"])
        self.assertTrue(any(p.endswith("/stage1") for _, p, _ in calls))

        flash_no_call = _FakeFlashRouter(exc=AssertionError("should not call flash"))
        api_nf, calls_nf = self._make_api_mock({"organize_batch": [thought], "analyze_batch": [], "bead_actions": []})
        watcher_nf = ThinkerWatcher(
            self.ledger,
            api_client=api_nf,
            flash_router=flash_no_call,
            jev_router=jev,
            agy_runner=agy_ok,
            discover_repos_fn=lambda: [],
            wiki_dir=self.wiki_dir,
        )
        res_nf = watcher_nf.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_flash=False, use_jev=True), force=True)
        self.assertTrue(res_nf["ok"])
        self.assertEqual(flash_no_call.calls, [])
        self.assertTrue(any(p.endswith("/stage1") for _, p, _ in calls_nf))

        api2, calls2 = self._make_api_mock({"organize_batch": [thought], "analyze_batch": [], "bead_actions": []})
        watcher2 = ThinkerWatcher(
            self.ledger,
            api_client=api2,
            flash_router=_FakeFlashRouter(result=FlashRouteResult(ok=False, error="rate_limit")),
            agy_runner=lambda *a, **kw: (1, "", "boom"),
            discover_repos_fn=lambda: [],
            wiki_dir=self.wiki_dir,
        )
        res2 = watcher2.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_flash=True, use_jev=True))
        self.assertFalse(res2["ok"])
        fail_payload = next(p for _, path, p in calls2 if path.endswith("/fail"))
        assert fail_payload is not None
        self.assertEqual(fail_payload["stage"], "organizing")
        self.assertTrue(fail_payload["retryable"])
        item = self.ledger.get_thinker_watch_item("thought:t-fb")
        assert item is not None
        self.assertEqual(item.status, "failed")

    def test_stage2_routing_settings_success_and_failures(self) -> None:
        for tier, expected_model in (
            (MODEL_BRAIN_FAST, MODEL_BRAIN_FAST),
            (MODEL_BRAIN_STANDARD, MODEL_BRAIN_STANDARD),
            (MODEL_BRAIN, MODEL_BRAIN),
            ("bogus-model", MODEL_BRAIN_STANDARD),
        ):
            ledger = FactoryLedger(db_path=self.root / f"s2-{tier}.db")
            captured: list[dict] = []
            s2_json = {
                "verdict_type": "ready_for_action",
                "summary": "Action ready",
                "analysis_markdown": "## Analysis\nConfirmed.",
                "existing_matches": [
                    {
                        "source_kind": "wiki",
                        "source_id": "RW/topics/authelia.md",
                        "title": "Authelia",
                        "summary": "Match",
                        "conflicts": False,
                    }
                ],
                "recommended_bead": {
                    "repo": "thinker",
                    "title": "Do it",
                    "description": "Details",
                    "issue_type": "weird",
                    "priority": 9,
                },
            }

            def agy_s2(prompt, *, model, settings_json, timeout_s, cwd=None):
                captured.append({"model": model, "settings": json.loads(settings_json), "cwd": cwd})
                return 0, _agy_stream(s2_json, model=model), ""

            jev, _ = _make_noul_router(
                {
                    "confirmed_already_decided": self.jg.Noul(0.1),
                    "conflicts_with_prior_decision": self.jg.Noul(0.1),
                    "has_concrete_actionable_task": self.jg.Noul(0.95),
                    "requires_user_choice_first": self.jg.Noul(0.05),
                },
                self.cal_log,
            )
            bundle = {
                "thought": {
                    "id": f"s2-{tier}",
                    "title": "Verify",
                    "clean_markdown": "Verify thinker",
                    "stage2_model_tier": tier,
                    "resolved_repo": "thinker",
                },
                "candidates": [],
            }
            api, calls = self._make_api_mock({"organize_batch": [], "analyze_batch": [bundle], "bead_actions": []})
            watcher = ThinkerWatcher(
                ledger,
                api_client=api,
                jev_router=jev,
                agy_runner=agy_s2,
                discover_repos_fn=lambda: [self.repo_a, self.repo_b],
                list_open_beads_fn=lambda _r: ([], None),
                wiki_dir=self.wiki_dir,
            )
            res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_jev=True))
            self.assertTrue(res["ok"])
            self.assertEqual(captured[0]["model"], expected_model)
            deny = captured[0]["settings"]["permissions"]["deny"]
            allow = captured[0]["settings"]["permissions"]["allow"]
            self.assertIn("write_file(*)", deny)
            self.assertIn("command(*)", deny)
            self.assertIn(f"read_file({(self.wiki_dir / 'RW').resolve()})", allow)
            self.assertIn(f"read_file({self.repo_b.resolve()})", allow)
            self.assertFalse(any("RO" in entry for entry in allow))
            self.assertFalse(any("dotfiles" in entry for entry in allow))

            s2_payload = next(p for _, path, p in calls if path.endswith("/stage2"))
            assert s2_payload is not None
            self.assertEqual(s2_payload["outcome_status"], "ready_for_action")
            self.assertEqual(s2_payload["stage2"]["existing_matches"][0]["source_id"], "RW/topics/authelia.md")
            self.assertEqual(s2_payload["stage2"]["recommended_bead"]["issue_type"], "task")
            self.assertEqual(s2_payload["stage2"]["recommended_bead"]["priority"], 4)
            self.assertEqual(s2_payload["jev_stage2"]["gate_name"], "thinker_stage2")
            rec = ledger.get_thinker_watch_item(f"thought:s2-{tier}")
            assert rec is not None
            self.assertEqual(rec.status, "completed")

        for mode, runner in (
            ("rc", lambda *a, **kw: (2, "", "stderr fail")),
            ("json", lambda *a, **kw: (0, _agy_stream({"bad": True}), "")),
        ):
            ledger = FactoryLedger(db_path=self.root / f"s2-fail-{mode}.db")
            bundle = {"thought": {"id": f"s2f-{mode}", "title": "Fail", "clean_markdown": "Body"}, "candidates": []}
            api, calls = self._make_api_mock({"organize_batch": [], "analyze_batch": [bundle], "bead_actions": []})
            watcher = ThinkerWatcher(
                ledger,
                api_client=api,
                agy_runner=runner,
                discover_repos_fn=lambda: [],
                wiki_dir=self.wiki_dir,
            )
            res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
            self.assertFalse(res["ok"])
            fail_payload = next(p for _, path, p in calls if path.endswith("/fail"))
            assert fail_payload is not None
            self.assertEqual(fail_payload["stage"], "analyzing")
            self.assertTrue(fail_payload["retryable"])
            item = ledger.get_thinker_watch_item(f"thought:s2f-{mode}")
            assert item is not None
            self.assertEqual(item.status, "failed")

    def test_stage1_fallback_and_stage2_persist_agy_token_usage(self) -> None:
        ledger = FactoryLedger(db_path=self.root / "tokens.db")
        s1_json = {
            "title": "Fallback usage",
            "clean_markdown": "Clean fallback body.",
            "summary": "Fallback summary",
            "language": "en",
            "extracted_points": [],
            "spoiled_words_fixed": [],
            "tags": ["telemetry"],
        }
        s2_json = {
            "verdict_type": "organized_insight",
            "summary": "Stage 2 insight",
            "analysis_markdown": "## Insight\nLooks good.",
            "existing_matches": [],
        }

        def agy_runner(prompt, *, model, settings_json, timeout_s, cwd=None):
            if "Read-only analysis task" in prompt:
                return (
                    0,
                    _agy_stream(
                        s2_json,
                        model=model,
                        conversation_id="conv-stage2-1",
                        usage={
                            "input_tokens": 420,
                            "cache_read_tokens": 180,
                            "output_tokens": 95,
                            "reasoning_tokens": 30,
                        },
                    ),
                    "",
                )
            return (
                0,
                _agy_stream(
                    s1_json,
                    model=model,
                    conversation_id="conv-stage1-1",
                    usage={
                        "input_tokens": 210,
                        "cache_read_tokens": 40,
                        "output_tokens": 65,
                        "reasoning_tokens": 12,
                    },
                ),
                "",
            )

        thought_s1 = {"id": "t-tok-1", "raw_text": "Note for stage1 fallback", "user_kind_hint": "auto"}
        bundle_s2 = {
            "thought": {
                "id": "t-tok-2",
                "title": "Analyze me",
                "clean_markdown": "Clean body for stage2",
                "stage2_model_tier": MODEL_BRAIN_STANDARD,
                "resolved_repo": "dotfiles",
            },
            "candidates": [],
        }
        api, _calls = self._make_api_mock(
            {"organize_batch": [thought_s1], "analyze_batch": [bundle_s2], "bead_actions": []}
        )
        watcher = ThinkerWatcher(
            ledger,
            api_client=api,
            flash_router=_FakeFlashRouter(result=FlashRouteResult(ok=False, error="flash_down")),
            agy_runner=agy_runner,
            discover_repos_fn=lambda: [self.repo_a],
            list_open_beads_fn=lambda _r: ([], None),
            wiki_dir=self.wiki_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True, use_flash=True, use_jev=False))
        self.assertTrue(res["ok"])

        rows = ledger.list_token_usage()
        by_scope = {r.scope: r for r in rows}
        self.assertIn("stage1_organize", by_scope)
        self.assertIn("stage2_analyze", by_scope)

        s1_row = by_scope["stage1_organize"]
        self.assertEqual(s1_row.runtime, "agy")
        self.assertEqual(s1_row.role, "thinker_stage1")
        self.assertEqual(s1_row.model, MODEL_BRAIN_FAST)
        self.assertEqual(s1_row.session_id, "conv-stage1-1")
        self.assertEqual(s1_row.status, "observed")
        self.assertEqual(s1_row.source, "agy_stream_json")
        self.assertEqual(s1_row.input_tokens, 210)
        self.assertEqual(s1_row.cache_read_tokens, 40)
        self.assertEqual(s1_row.output_tokens, 65)
        self.assertEqual(s1_row.reasoning_tokens, 12)
        self.assertEqual(s1_row.api_calls, 1)

        s2_row = by_scope["stage2_analyze"]
        self.assertEqual(s2_row.runtime, "agy")
        self.assertEqual(s2_row.role, "thinker_stage2")
        self.assertEqual(s2_row.model, MODEL_BRAIN_STANDARD)
        self.assertEqual(s2_row.session_id, "conv-stage2-1")
        self.assertEqual(s2_row.status, "observed")
        self.assertEqual(s2_row.source, "agy_stream_json")
        self.assertEqual(s2_row.input_tokens, 420)
        self.assertEqual(s2_row.cache_read_tokens, 180)
        self.assertEqual(s2_row.output_tokens, 95)
        self.assertEqual(s2_row.reasoning_tokens, 30)
        self.assertEqual(s2_row.api_calls, 1)

    def test_agy_token_usage_recording_is_failsafe_for_none_ledger_and_empty_usage(self) -> None:
        watcher_none = ThinkerWatcher(
            None,  # type: ignore[arg-type]
            agy_runner=lambda *a, **kw: (0, _agy_stream({"title": "T", "clean_markdown": "Body"}, usage={"input_tokens": 10, "output_tokens": 5}), ""),
        )
        coerced, err = watcher_none._run_stage1_organizer(
            {"id": "t-none", "raw_text": "hello"},
            ThinkerWatchConfig(enabled=True, use_flash=False, use_jev=False),
        )
        self.assertIsNotNone(coerced)
        self.assertEqual(err, "")

        ledger = FactoryLedger(db_path=self.root / "empty-usage.db")
        watcher_empty = ThinkerWatcher(
            ledger,
            agy_runner=lambda *a, **kw: (0, _agy_stream({"title": "T", "clean_markdown": "Body"}, usage=None), ""),
        )
        coerced2, err2 = watcher_empty._run_stage1_organizer(
            {"id": "t-empty", "raw_text": "hello"},
            ThinkerWatchConfig(enabled=True, use_flash=False, use_jev=False),
        )
        self.assertIsNotNone(coerced2)
        self.assertEqual(err2, "")
        self.assertEqual(ledger.list_token_usage(), [])


class TestThinkerStage3BeadActions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")
        self.repo = self.root / "dotfiles"
        self.repo.mkdir()

    def test_create_auto_factory_idempotency_unknown_repo_and_normalization(self) -> None:
        filed: list[dict] = []

        def fake_file_bead(repo_path, title, **kwargs):
            filed.append({"repo": repo_path.name, "title": title, **kwargs})
            return {"ok": True, "issue_id": f"bd-{len(filed)}"}

        reported: list[tuple[str, dict]] = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {
                            "id": "act-1",
                            "thought_id": "t1",
                            "repo": "dotfiles",
                            "title": "Create only",
                            "description": "Desc",
                            "issue_type": "invalid_type",
                            "priority": -5,
                            "mode": "create_bead",
                        },
                        {
                            "id": "act-2",
                            "thought_id": "t2",
                            "repo": "dotfiles",
                            "title": "Auto spawn",
                            "description": "Desc",
                            "issue_type": "bug",
                            "priority": 99,
                            "mode": "auto_factory",
                        },
                        {
                            "id": "act-3",
                            "thought_id": "t3",
                            "repo": "no-such-repo",
                            "title": "Unknown repo",
                            "mode": "create_bead",
                        },
                    ],
                }
            reported.append((url.replace("https://thinker.butakov.su", ""), payload))
            return {"ok": True}

        api = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=api,
            discover_repos_fn=lambda: [self.repo],
            file_bead_fn=fake_file_bead,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
        self.assertFalse(res["ok"])
        self.assertEqual(len(filed), 2)
        self.assertEqual(filed[0]["labels"], ("thinker",))
        self.assertEqual(filed[0]["issue_type"], "task")
        self.assertEqual(filed[0]["priority"], 0)
        self.assertEqual(filed[1]["labels"], ("thinker", "auto-factory"))
        self.assertEqual(filed[1]["issue_type"], "bug")
        self.assertEqual(filed[1]["priority"], 4)

        rep_map = {path: payload for path, payload in reported}
        self.assertTrue(rep_map["/api/factory/bead-actions/act-1/complete"]["success"])
        self.assertEqual(rep_map["/api/factory/bead-actions/act-1/complete"]["bead_id"], "bd-1")
        self.assertTrue(rep_map["/api/factory/bead-actions/act-2/complete"]["success"])
        self.assertEqual(rep_map["/api/factory/bead-actions/act-2/complete"]["bead_id"], "bd-2")
        self.assertFalse(rep_map["/api/factory/bead-actions/act-3/complete"]["success"])

        reported.clear()
        res_dup = watcher.tick(
            cfg_override=ThinkerWatchConfig(enabled=True, poll_interval_s=5.0),
            force=True,
        )
        self.assertFalse(res_dup["ok"])
        self.assertEqual(len(filed), 2)
        rep_dup = {path: payload for path, payload in reported}
        self.assertTrue(rep_dup["/api/factory/bead-actions/act-1/complete"]["success"])
        self.assertEqual(rep_dup["/api/factory/bead-actions/act-1/complete"]["bead_id"], "bd-1")

    def test_bead_action_persists_bead_id_before_complete_retry_is_idempotent(self) -> None:
        filed: list[dict] = []
        complete_attempts = 0
        reported: list[dict] = []

        def fake_file_bead(repo_path, title, **kwargs):
            filed.append({"repo": repo_path.name, "title": title, **kwargs})
            return {"ok": True, "issue_id": "bd-retry-1"}

        def transport(method, url, headers, body, timeout):
            nonlocal complete_attempts
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {
                            "id": "act-retry",
                            "thought_id": "t-retry",
                            "repo": "dotfiles",
                            "title": "Retry safe bead",
                            "description": "Desc",
                            "issue_type": "task",
                            "priority": 2,
                            "mode": "create_bead",
                        }
                    ],
                }
            if url.endswith("/api/factory/bead-actions/act-retry/complete"):
                complete_attempts += 1
                reported.append(payload)
                if complete_attempts == 1:
                    raise urllib.error.HTTPError(
                        url,
                        503,
                        "Service Unavailable",
                        hdrs=None,
                        fp=io.BytesIO(b"transient outage"),
                    )
                return {"ok": True}
            return {"ok": True}

        api = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=api,
            discover_repos_fn=lambda: [self.repo],
            file_bead_fn=fake_file_bead,
        )
        res1 = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
        self.assertFalse(res1["ok"])
        self.assertEqual(len(filed), 1)
        self.assertEqual(complete_attempts, 1)
        self.assertTrue(any("bead_action_error:ThinkerApiError" in e for e in res1["errors"]))

        mid = self.ledger.get_thinker_watch_item("bead_action:act-retry")
        assert mid is not None
        self.assertEqual(mid.status, "bead_created")
        self.assertEqual(mid.bead_id, "bd-retry-1")
        self.assertEqual(mid.resolved_repo, "dotfiles")
        self.assertIsNone(mid.completed_at)

        res2 = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
        self.assertTrue(res2["ok"])
        self.assertEqual(len(filed), 1)
        self.assertEqual(complete_attempts, 2)
        self.assertTrue(res2["bead_actions"][0]["idempotent"])
        self.assertEqual(res2["bead_actions"][0]["bead_id"], "bd-retry-1")
        self.assertTrue(reported[1]["success"])
        self.assertEqual(reported[1]["bead_id"], "bd-retry-1")
        self.assertEqual(reported[1]["repo"], "dotfiles")

        done = self.ledger.get_thinker_watch_item("bead_action:act-retry")
        assert done is not None
        self.assertEqual(done.status, "completed")
        self.assertEqual(done.outcome_status, "promoted_bead")
        self.assertEqual(done.bead_id, "bd-retry-1")
        self.assertEqual(done.resolved_repo, "dotfiles")
        self.assertIsNotNone(done.completed_at)


class TestControllerKickCliAndPermissions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        self.cfg_path = self.root / "thinker-watch.json"

    def test_controller_async_daemon_kick_is_non_blocking(self) -> None:
        ledger = FactoryLedger(db_path=self.db_path)
        entered = threading.Event()
        release = threading.Event()
        watcher = mock.Mock()
        watcher.now_fn.return_value = 100.0
        watcher._last_poll_at = 0.0

        def slow_tick(**kwargs):
            entered.set()
            release.wait(timeout=2.0)
            return {"ok": True}

        watcher.tick.side_effect = slow_tick
        cfg = ThinkerWatchConfig(enabled=True, paused=False, poll_interval_s=60.0)
        ctl = FactoryController(
            ledger=ledger,
            herdr=HerdrClient(dry_run=True),
            thinker_watch_config=cfg,
            thinker_watcher=watcher,
            dry_run=False,
        )
        kicked = ctl._maybe_kick_thinker_watch_async()
        self.assertTrue(kicked)
        self.assertIsNotNone(ctl._thinker_watch_thread)
        assert ctl._thinker_watch_thread is not None
        self.assertEqual(ctl._thinker_watch_thread.name, "factory-thinker-watch")
        self.assertTrue(ctl._thinker_watch_thread.daemon)
        self.assertTrue(entered.wait(timeout=1.0))
        self.assertFalse(ctl._maybe_kick_thinker_watch_async())
        release.set()
        ctl._thinker_watch_thread.join(timeout=2.0)

    def test_factory_ctl_thinker_watch_and_config_isolated(self) -> None:
        env = dict(os.environ)
        env.pop(ENV_TOKEN, None)
        env["XDG_CONFIG_HOME"] = str(self.root / "xdg-config")
        env["XDG_STATE_HOME"] = str(self.root / "xdg-state")

        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, str(FACTORY_CTL), "--db", str(self.db_path), *args],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{args}\nstdout={proc.stdout}\nstderr={proc.stderr}")
            return json.loads(proc.stdout)

        init_out = run_cli(
            "thinker-watch",
            "init",
            "--config",
            str(self.cfg_path),
            "--base-url",
            "https://thinker.test/",
            "--retry-delay",
            "120",
            "--stage1-model",
            "gemini-helium-high",
            "--enabled",
            "true",
            "--paused",
            "--json",
        )
        self.assertEqual(init_out["config"]["base_url"], "https://thinker.test")
        self.assertEqual(init_out["config"]["retry_delay_seconds"], 120)
        self.assertEqual(init_out["config"]["stage1_agy_model"], "gemini-helium-high")
        self.assertTrue(init_out["config"]["enabled"])
        self.assertTrue(init_out["config"]["paused"])
        self.assertFalse(init_out["token_configured"])

        resume_out = run_cli("thinker-watch", "resume", "--config", str(self.cfg_path), "--json")
        self.assertFalse(resume_out["paused"])

        pause_out = run_cli("thinker-watch", "pause", "--config", str(self.cfg_path), "--json")
        self.assertTrue(pause_out["paused"])

        status_out = run_cli("thinker-watch", "status", "--config", str(self.cfg_path), "--json")
        self.assertTrue(status_out["config"]["paused"])
        self.assertFalse(status_out["token_configured"])

        tick_out = run_cli("thinker-watch", "tick", "--config", str(self.cfg_path), "--dry-run", "--json")
        self.assertTrue(tick_out["skipped"])
        self.assertEqual(tick_out["reason"], "paused")

        tick_force = run_cli("thinker-watch", "tick", "--config", str(self.cfg_path), "--force", "--dry-run", "--json")
        self.assertTrue(tick_force["skipped"])
        self.assertEqual(tick_force["reason"], "missing_token")

        cfg_out = run_cli(
            "config",
            "thinker-watch",
            "--config",
            str(self.cfg_path),
            "--enabled",
            "false",
            "--max-organize",
            "7",
            "--retry-delay",
            "90",
            "--stage1-model",
            "gemini-helium-xhigh",
            "--json",
        )
        self.assertFalse(cfg_out["config"]["enabled"])
        self.assertEqual(cfg_out["config"]["max_organize"], 7)
        self.assertEqual(cfg_out["config"]["retry_delay_seconds"], 90)
        self.assertEqual(cfg_out["config"]["stage1_agy_model"], "gemini-helium-xhigh")

        show_out = run_cli(
            "config",
            "show",
            "--thinker-config",
            str(self.cfg_path),
        )
        self.assertIn("thinker_watch", show_out)
        self.assertEqual(show_out["thinker_watch"]["max_organize"], 7)
        self.assertFalse(any("token" in k.lower() and k != "token_configured" for k in show_out["thinker_watch"]))

    def test_permissions_json_thinker_watch_parity(self) -> None:
        perms = json.loads(PERMISSIONS_JSON.read_text(encoding="utf-8"))
        ceo_allow = perms["ceo"]["allow"]
        self.assertIn("command(factory-ctl thinker-watch)", ceo_allow)
        regex_rules = [r for r in ceo_allow if r.startswith("command(regex:^factory-ctl(")]
        self.assertTrue(regex_rules)
        pattern = regex_rules[0].removeprefix("command(regex:").removesuffix(")")
        self.assertIn("thinker-watch", pattern)
        self.assertIsNotNone(re.match(pattern, "factory-ctl --on bay thinker-watch status --json"))

        for section_name, section in perms.items():
            if not isinstance(section, dict):
                continue
            for bucket in ("allow", "ask", "deny"):
                for rule in section.get(bucket, ()):
                    if isinstance(rule, str) and rule.startswith("command(") and not rule.startswith("command(regex:"):
                        self.assertFalse(rule.endswith("/)"), f"trailing-slash rule in {section_name}.{bucket}: {rule}")


if __name__ == "__main__":
    unittest.main()
