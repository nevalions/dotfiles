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
import time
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
from lib.controller import FactoryController, parse_decision_options
from lib.fleet import RemoteHostSnapshot
from lib.herdr_client import HerdrClient
from lib.hq_snapshot import build_pending_decisions
from lib.jev_questions import (
    DEFAULT_ACTIVE_GATES,
    FactoryJevRouter,
    MODEL_BRAIN,
    MODEL_BRAIN_FAST,
    MODEL_BRAIN_STANDARD,
    load_jevgate,
)
from lib.ledger import FactoryLedger, LaneRecord, ReleaseRecord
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
    VALID_BEAD_IMPL_STATUSES,
    _build_stage1_settings,
    _build_stage2_settings,
    _default_agy_runner,
    _format_utc_iso,
    _parse_utc_iso_ts,
    _prepare_isolated_agy_home,
    _resolve_bead_action_repo,
    _stage2_prompt,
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
        self.assertEqual(rec1["model"], self.jg.DEFAULT_MODEL)

        r2 = router.gate14_thinker_stage2(
            thought_id="t-unconf",
            title="Idea",
            clean_markdown="Some idea",
            stage2={"verdict_type": "needs_decision", "analysis_markdown": "analysis"},
        )
        rec2 = r2.decision["jev_record"]
        self.assertFalse(rec2["configured"])
        self.assertEqual(rec2["fallback_reason"], "not_configured")
        self.assertEqual(rec2["model"], self.jg.DEFAULT_MODEL)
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


class TestThinkerProgressSyncAndHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")
        self.home_dir = self.root / "home"
        (self.home_dir / "code").mkdir(parents=True)

    def _make_lane(
        self,
        *,
        lane_id: str = "lane-1",
        issue_id: str = "dotfiles-1",
        repo_name: str = "dotfiles",
        worktree_path: str = "",
        stage: str = "plan",
        status: str = "RUN",
        blocker_summary: str | None = None,
        last_candidate_sha: str | None = None,
        updated_at: float = 100.0,
        machine: str = "",
    ) -> LaneRecord:
        return LaneRecord(
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=str(self.home_dir / repo_name),
            repo_name=repo_name,
            worktree_path=worktree_path,
            branch=f"factory/{issue_id}",
            base_branch="main",
            base_sha="0" * 40,
            delivery_mode="deliver",
            delivery_style="local_squash_no_ci",
            lane_count=1,
            builder_model="gemini-helium-high",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage=stage,
            status=status,
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=last_candidate_sha,
            last_ceo_wake_key=None,
            blocker_summary=blocker_summary,
            created_at=50.0,
            updated_at=updated_at,
            completed_at=updated_at if status in ("DONE", "CLEANED", "CANCELLED") else None,
            machine=machine,
        )

    def _make_release(
        self,
        *,
        release_id: str = "rel-1",
        lane_id: str | None = "lane-1",
        issue_id: str | None = "dotfiles-1",
        repo_name: str = "dotfiles",
        commit_sha: str = "abc123def456",
        pr_url: str | None = "https://git.butakov.su/nevalions/dotfiles/pulls/42",
        status: str = "post_merge_ci",
        failed_checks: list[str] | None = None,
        risk_flags: list[str] | None = None,
        stages: list[dict] | None = None,
        current_stage_idx: int = 0,
        rollout_detail: str | None = None,
        error_summary: str | None = None,
        updated_at: float = 200.0,
        machine: str = "",
    ) -> ReleaseRecord:
        return ReleaseRecord(
            release_id=release_id,
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=str(self.home_dir / repo_name),
            repo_name=repo_name,
            repo_slug=f"nevalions/{repo_name}",
            base_branch="main",
            commit_sha=commit_sha,
            pr_number=42,
            pr_url=pr_url,
            tag=None,
            status=status,
            ci_state="pending",
            ci_checks={},
            failed_checks=list(failed_checks or []),
            risk_flags=list(risk_flags or []),
            stages=list(stages if stages is not None else [{"name": "prod"}]),
            current_stage_idx=current_stage_idx,
            deploy_mode="manual",
            deploy_pid=None,
            deploy_log_path=None,
            kube_pr_number=None,
            kube_pr_url=None,
            kube_merge_sha=None,
            previous_pins={},
            rollback_cmd=None,
            rollout_detail=rollout_detail,
            last_notified_key=None,
            error_summary=error_summary,
            created_at=150.0,
            updated_at=updated_at,
            completed_at=updated_at if status in ("deployed", "ci_green", "skipped") else None,
            machine=machine,
        )

    def _seed_tracked_action(self, action_id: str, bead_id: str, *, repo: str = "dotfiles") -> None:
        self.ledger.upsert_thinker_watch_item(
            f"bead_action:{action_id}",
            item_type="bead_action",
            thought_id=f"th-{action_id}",
            action_id=action_id,
            stage="completed",
            status="completed",
            outcome_status="promoted_bead",
            resolved_repo=repo,
            bead_id=bead_id,
            now=10.0,
        )

    def test_report_bead_action_progress_contract_validation_and_redaction(self) -> None:
        token = "secret-prog-tok-999"
        seen: list[tuple[str, str, dict[str, str], dict]] = []

        def transport(method, url, headers, body, timeout):
            seen.append((method, url, dict(headers), json.loads(body.decode("utf-8"))))
            return {"applied": True}

        client = ThinkerApiClient("https://thinker.butakov.su", token, transport=transport)
        self.assertEqual(len(VALID_BEAD_IMPL_STATUSES), 11)

        client.report_bead_action_progress(
            "act/1 x",
            worker_id="w" * 200,
            impl_status="implementing",
            observed_at=1700000000.123456,
        )
        m, u, h, p = seen[-1]
        self.assertEqual(m, "POST")
        self.assertEqual(u, "https://thinker.butakov.su/api/factory/bead-actions/act%2F1%20x/progress")
        self.assertEqual(h["Authorization"], f"Bearer {token}")
        self.assertFalse(any(k.lower().startswith("remote-") for k in h))
        self.assertEqual(len(p["worker_id"]), 128)
        self.assertEqual(p["impl_status"], "implementing")
        self.assertRegex(p["observed_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
        for opt_key in ("bead_id", "lane_id", "pr_url", "commit_sha", "blocker_reason", "notes", "detail"):
            self.assertNotIn(opt_key, p)

        client.report_bead_action_progress(
            "act-2",
            worker_id=f"w-{token}-" + ("w" * 200),
            impl_status="review",
            observed_at="2026-12-21T12:00:00Z",
            bead_id="b" * 200,
            lane_id="l" * 200,
            commit_sha="c" * 200,
            blocker_reason=None,
            notes=f"tok={token} " + ("n" * 10500),
            pr_url="https://git.butakov.su/nevalions/dotfiles/pulls/7",
            detail={
                "reason_code": "repo_not_cloned",
                "repo": "org/demo",
                "nested": {"msg": f"tok={token}"},
                "items": [f"i-{token}", 42, True, None],
            },
        )
        p2 = seen[-1][3]
        self.assertNotIn(token, p2["worker_id"])
        self.assertIn("[REDACTED]", p2["worker_id"])
        self.assertEqual(len(p2["worker_id"]), 128)
        self.assertEqual(p2["observed_at"], "2026-12-21T12:00:00.000000Z")
        self.assertEqual(len(p2["bead_id"]), 128)
        self.assertEqual(len(p2["lane_id"]), 128)
        self.assertEqual(len(p2["commit_sha"]), 128)
        self.assertIn("blocker_reason", p2)
        self.assertIsNone(p2["blocker_reason"])
        self.assertNotIn(token, p2["notes"])
        self.assertIn("[REDACTED]", p2["notes"])
        self.assertEqual(len(p2["notes"]), 10000)
        self.assertEqual(p2["pr_url"], "https://git.butakov.su/nevalions/dotfiles/pulls/7")
        self.assertEqual(
            p2["detail"],
            {
                "reason_code": "repo_not_cloned",
                "repo": "org/demo",
                "nested": {"msg": "tok=[REDACTED]"},
                "items": ["i-[REDACTED]", 42, True, None],
            },
        )

        with self.assertRaises(ValueError):
            client.report_bead_action_progress(
                "act-bad-detail",
                worker_id="w1",
                impl_status="failed",
                observed_at=1700000002.0,
                detail="not-a-dict",  # type: ignore[arg-type]
            )

        for bad_url in (
            "ftp://example.com/pr/1",
            "https:///no-netloc",
            "https://example.com/has space",
            "https://example.com/bad\nline",
            "https://example.com/" + ("a" * 2050),
            f"https://example.com/{token}",
        ):
            client.report_bead_action_progress(
                "act-url",
                worker_id="w1",
                impl_status="pr_ci",
                observed_at=1700000001.0,
                pr_url=bad_url,
                blocker_reason=f"err {token} " + ("x" * 2500),
            )
            p_bad = seen[-1][3]
            self.assertNotIn("pr_url", p_bad, bad_url)
            self.assertNotIn(token, p_bad["blocker_reason"])
            self.assertEqual(len(p_bad["blocker_reason"]), 2000)

        with self.assertRaises(ValueError):
            client.report_bead_action_progress(
                "act-bad",
                worker_id="w1",
                impl_status="not_a_real_status",
                observed_at=1700000002.0,
            )

    def test_full_lifecycle_transitions_dedupe_and_blocker_clearing(self) -> None:
        self._seed_tracked_action("act-life", "dotfiles-life")
        wt = self.root / "wt-life"
        fdir = wt / ".factory"
        fdir.mkdir(parents=True)

        progress_calls: list[dict] = []
        now_box = [1000.0]

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/progress"):
                progress_calls.append(payload)
                return {"applied": True, "action": {"last_synced_at": payload["observed_at"]}}
            return {"ok": True}

        api = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
        watcher = ThinkerWatcher(self.ledger, api_client=api, now_fn=lambda: now_box[0])
        cfg = ThinkerWatchConfig(enabled=True)

        def step(lane: LaneRecord | None = None, release: ReleaseRecord | None = None, *, dt: float = 10.0) -> dict:
            now_box[0] += dt
            with mock.patch.object(self.ledger, "list_lanes", return_value=[lane] if lane else []), mock.patch.object(
                self.ledger, "list_releases", return_value=[release] if release else []
            ):
                return watcher.tick(cfg_override=cfg, force=True)

        lane_plan = self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="plan", status="RUN", updated_at=100.0)
        res = step(lane_plan)
        self.assertTrue(res["ok"])
        self.assertEqual(progress_calls[-1]["impl_status"], "planned")
        self.assertNotIn("blocker_reason", progress_calls[-1])

        count_before = len(progress_calls)
        step(lane_plan)
        self.assertEqual(len(progress_calls), count_before)

        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="implement", status="RUN", updated_at=110.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "implementing")

        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="review", status="RUN", last_candidate_sha="a" * 64, updated_at=120.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "review")
        self.assertNotIn("commit_sha", progress_calls[-1])

        (fdir / "intake_questions.json").write_text(json.dumps({"questions": ["Which cluster?"]}), encoding="utf-8")
        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="plan", status="AWAIT_INTAKE", updated_at=130.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "blocked")
        self.assertIn("Which cluster?", progress_calls[-1]["blocker_reason"])

        (fdir / "intake_questions.json").unlink()
        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="implement", status="RUN", updated_at=140.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "implementing")
        self.assertIn("blocker_reason", progress_calls[-1])
        self.assertIsNone(progress_calls[-1]["blocker_reason"])

        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="review", status="RUN", updated_at=150.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "review")
        self.assertNotIn("blocker_reason", progress_calls[-1])

        (fdir / "delivery.json").write_text(
            json.dumps({"status": "pr_open", "pr_url": "https://git.butakov.su/nevalions/dotfiles/pulls/99", "commit_sha": "sha-pr-99"}),
            encoding="utf-8",
        )
        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="deliver", status="RUN", updated_at=160.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "pr_ci")
        self.assertEqual(progress_calls[-1]["pr_url"], "https://git.butakov.su/nevalions/dotfiles/pulls/99")
        self.assertEqual(progress_calls[-1]["commit_sha"], "sha-pr-99")

        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="deliver", status="DONE", updated_at=170.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "pr_ci")

        (fdir / "delivery.json").write_text(json.dumps({"status": "delivered", "commit_sha": "sha-merged"}), encoding="utf-8")
        done_lane = self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="done", status="DONE", updated_at=180.0)
        step(done_lane)
        self.assertEqual(progress_calls[-1]["impl_status"], "done")

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="post_merge_ci", commit_sha="sha-merged", updated_at=190.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "pr_ci")

        step(
            done_lane,
            self._make_release(
                issue_id="dotfiles-life",
                status="await_deploy_approval",
                stages=[{"name": "bay-prod"}],
                risk_flags=["schema_change"],
                updated_at=200.0,
            ),
        )
        self.assertEqual(progress_calls[-1]["impl_status"], "blocked")
        self.assertIn("bay-prod", progress_calls[-1]["blocker_reason"])
        self.assertIn("schema_change", progress_calls[-1]["blocker_reason"])

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="watching_autodeploy", updated_at=210.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "deploying")
        self.assertIsNone(progress_calls[-1]["blocker_reason"])

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="verifying_rollout", updated_at=220.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "deploying")

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="deployed", updated_at=230.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "done")

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="ci_failed", failed_checks=["pytest"], updated_at=240.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "failed")
        self.assertIn("pytest", progress_calls[-1]["blocker_reason"])

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="rollout_failed", rollout_detail="pod crashloop", updated_at=250.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "failed")
        self.assertIn("pod crashloop", progress_calls[-1]["blocker_reason"])

        step(done_lane, self._make_release(issue_id="dotfiles-life", status="skipped", updated_at=260.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "done")

        step(self._make_lane(issue_id="dotfiles-life", worktree_path=str(wt), stage="plan", status="CANCELLED", updated_at=270.0))
        self.assertEqual(progress_calls[-1]["impl_status"], "cancelled")

    def test_delivery_commit_sha_precedence_and_active_lane_over_terminal(self) -> None:
        self._seed_tracked_action("act-sha", "dotfiles-sha")
        wt = self.root / "wt-sha"
        fdir = wt / ".factory"
        fdir.mkdir(parents=True)
        progress_calls: list[dict] = []
        now_box = [2000.0]

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/progress"):
                progress_calls.append(json.loads(body.decode("utf-8")))
                return {"applied": True}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            now_fn=lambda: now_box[0],
        )
        cfg = ThinkerWatchConfig(enabled=True)

        cases = [
            ({"status": "delivered", "merge_commit_sha": "sha-merge", "commit_sha": "sha-commit", "remote_sha": "sha-remote", "source_sha": "sha-src"}, "sha-merge"),
            ({"status": "delivered", "commit_sha": "sha-commit", "remote_sha": "sha-remote", "source_sha": "sha-src"}, "sha-commit"),
            ({"status": "delivered", "remote_sha": "sha-remote", "source_sha": "sha-src"}, "sha-remote"),
            ({"status": "delivered", "source_sha": "sha-src"}, "sha-src"),
            ({"status": "delivered", "merged_sha": "sha-legacy-ignored"}, None),
        ]
        for idx, (delivery_doc, expected_sha) in enumerate(cases):
            now_box[0] += 10.0
            (fdir / "delivery.json").write_text(json.dumps(delivery_doc), encoding="utf-8")
            active_lane = self._make_lane(
                lane_id=f"lane-act-{idx}",
                issue_id="dotfiles-sha",
                worktree_path=str(wt),
                stage="deliver",
                status="RUN",
                last_candidate_sha="f" * 64,
                updated_at=100.0,
            )
            newer_cancelled = self._make_lane(
                lane_id=f"lane-old-{idx}",
                issue_id="dotfiles-sha",
                worktree_path=str(wt),
                stage="plan",
                status="CANCELLED",
                updated_at=999.0,
            )
            with mock.patch.object(self.ledger, "list_lanes", return_value=[active_lane, newer_cancelled]):
                watcher.tick(cfg_override=cfg, force=True)
            self.assertEqual(progress_calls[-1]["impl_status"], "pr_ci")
            self.assertEqual(progress_calls[-1]["lane_id"], f"lane-act-{idx}")
            self.assertEqual(progress_calls[-1].get("commit_sha"), expected_sha)

    def test_blocked_delivery_ci_failed_and_blocker_json(self) -> None:
        self._seed_tracked_action("act-blk", "dotfiles-blk")
        wt = self.root / "wt-blk"
        fdir = wt / ".factory"
        fdir.mkdir(parents=True)
        (fdir / "blocker.json").write_text(json.dumps({"summary": "Need approval"}), encoding="utf-8")
        progress_calls: list[dict] = []

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/progress"):
                progress_calls.append(json.loads(body.decode("utf-8")))
                return {"applied": True}
            return {"ok": True}

        watcher = ThinkerWatcher(self.ledger, api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport))
        with mock.patch.object(
            self.ledger,
            "list_lanes",
            return_value=[self._make_lane(issue_id="dotfiles-blk", worktree_path=str(wt), status="NEEDS_USER", stage="review", updated_at=100.0)],
        ):
            watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
        self.assertEqual(progress_calls[-1]["impl_status"], "blocked")
        self.assertEqual(progress_calls[-1]["blocker_reason"], "Need approval")

        (fdir / "blocker.json").unlink()
        (fdir / "delivery.json").write_text(json.dumps({"status": "ci_failed", "summary": "lint red"}), encoding="utf-8")
        with mock.patch.object(
            self.ledger,
            "list_lanes",
            return_value=[self._make_lane(issue_id="dotfiles-blk", worktree_path=str(wt), status="BLOCKED_LANE", stage="deliver", updated_at=110.0)],
        ):
            watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
        self.assertEqual(progress_calls[-1]["impl_status"], "failed")
        self.assertEqual(progress_calls[-1]["blocker_reason"], "lint red")

    def test_manual_override_and_stale_sync_monotonic_recovery(self) -> None:
        self._seed_tracked_action("act-mo", "dotfiles-mo")
        self._seed_tracked_action("act-stale", "dotfiles-stale")
        calls: list[tuple[str, dict]] = []
        stale_attempt = [0]
        server_future_iso = _format_utc_iso(5000.0)

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/act-mo/progress"):
                calls.append(("mo", payload))
                return {"applied": False, "ignored_reason": "manual_override_active", "action": {"manual_override": True}}
            if url.endswith("/act-stale/progress"):
                calls.append(("stale", payload))
                stale_attempt[0] += 1
                if stale_attempt[0] == 1:
                    return {"applied": False, "ignored_reason": "stale_sync", "action": {"last_synced_at": server_future_iso}}
                return {"applied": True, "action": {"last_synced_at": payload["observed_at"]}}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            now_fn=lambda: 1000.0,
        )
        lanes = [
            self._make_lane(lane_id="l-mo", issue_id="dotfiles-mo", stage="implement", updated_at=100.0),
            self._make_lane(lane_id="l-st", issue_id="dotfiles-stale", stage="implement", updated_at=100.0),
        ]
        with mock.patch.object(self.ledger, "list_lanes", return_value=lanes):
            res1 = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["errors"], [])

            res2 = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["errors"], [])

        mo_calls = [p for tag, p in calls if tag == "mo"]
        stale_calls = [p for tag, p in calls if tag == "stale"]
        self.assertEqual(len(mo_calls), 1)
        self.assertEqual(len(stale_calls), 2)
        first_ts = _parse_utc_iso_ts(stale_calls[0]["observed_at"])
        second_ts = _parse_utc_iso_ts(stale_calls[1]["observed_at"])
        assert first_ts is not None and second_ts is not None
        self.assertEqual(first_ts, 1000.0)
        self.assertGreater(second_ts, 5000.0)

        mo_item = self.ledger.get_thinker_watch_item("bead_action:act-mo")
        assert mo_item is not None
        self.assertTrue(json.loads(mo_item.meta_json)["progress_sync"]["manual_override"])
        self.assertTrue(json.loads(mo_item.meta_json)["progress_sync"]["stopped"])

    def test_pre_v016_404_405_fallback_vs_action_not_found_stop(self) -> None:
        self._seed_tracked_action("act-old", "dotfiles-old")
        code_box = [404, b'{"detail":"Not Found"}']
        attempts = [0]

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/progress"):
                attempts[0] += 1
                raise urllib.error.HTTPError(url, code_box[0], "Err", hdrs=None, fp=io.BytesIO(code_box[1]))
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
        )
        lane = self._make_lane(issue_id="dotfiles-old", stage="review")
        with mock.patch.object(self.ledger, "list_lanes", return_value=[lane]):
            for status_code, body in ((404, b'{"detail":"Not Found"}'), (405, b'{"detail":"Method Not Allowed"}')):
                code_box[0] = status_code
                code_box[1] = body
                res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
                self.assertTrue(res["ok"])
                self.assertEqual(res["errors"], [])

            item_mid = self.ledger.get_thinker_watch_item("bead_action:act-old")
            assert item_mid is not None
            self.assertFalse(json.loads(item_mid.meta_json).get("progress_sync", {}).get("stopped", False))

            code_box[0] = 404
            code_box[1] = b'{"detail":"Bead action not found"}'
            res_nf = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
            self.assertTrue(res_nf["ok"])
            self.assertEqual(attempts[0], 3)

            res_after = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
            self.assertTrue(res_after["ok"])
            self.assertEqual(attempts[0], 3)

        item_done = self.ledger.get_thinker_watch_item("bead_action:act-old")
        assert item_done is not None
        self.assertEqual(json.loads(item_done.meta_json)["progress_sync"]["stop_reason"], "action_not_found")

    def test_federated_fleet_snapshots_sync_and_controller_wiring(self) -> None:
        self._seed_tracked_action("act-rem", "thinker-9", repo="thinker")
        remote_lane = self._make_lane(
            lane_id="rem-lane-9",
            issue_id="thinker-9",
            repo_name="thinker",
            stage="implement",
            status="RUN",
            machine="worker-1",
            updated_at=300.0,
        )
        remote_rel = self._make_release(
            release_id="rem-rel-9",
            lane_id="rem-lane-9",
            issue_id="thinker-9",
            repo_name="thinker",
            status="deploying",
            machine="worker-1",
            updated_at=400.0,
        )
        offline_snap = RemoteHostSnapshot(
            machine="worker-off",
            state="offline",
            ok=False,
            lanes=[self._make_lane(lane_id="bad", issue_id="thinker-9", status="CANCELLED", updated_at=999.0)],
        )
        online_snap = RemoteHostSnapshot(
            machine="worker-1",
            state="online",
            ok=True,
            lanes=[remote_lane],
            releases=[remote_rel],
        )
        calls: list[dict] = []

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/progress"):
                calls.append(json.loads(body.decode("utf-8")))
                return {"applied": True}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            fleet_snapshots_fn=lambda: [offline_snap, online_snap],
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)
        self.assertTrue(res["ok"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["impl_status"], "deploying")
        self.assertEqual(calls[0]["lane_id"], "rem-lane-9")

        ctl = FactoryController(ledger=self.ledger, herdr=HerdrClient(dry_run=True), dry_run=True)
        ctl._fleet_snapshots = [online_snap]
        self.assertIsNotNone(ctl.thinker_watcher._fleet_snapshots_fn)
        assert ctl.thinker_watcher._fleet_snapshots_fn is not None
        self.assertEqual(ctl.thinker_watcher._fleet_snapshots_fn(), [online_snap])

    def test_forgejo_repo_hardening_reason_codes_and_error_isolation(self) -> None:
        code_dir = self.home_dir / "code"
        missing_beads = code_dir / "no-beads-repo"
        missing_beads.mkdir()
        (missing_beads / ".git").mkdir()

        redirect_repo = code_dir / "redirect-repo"
        (redirect_repo / ".beads").mkdir(parents=True)
        (redirect_repo / ".beads" / "redirect").write_text("../elsewhere/.beads\n", encoding="utf-8")

        wt_repo = code_dir / "wt-repo"
        wt_repo.mkdir()
        (wt_repo / ".git").write_text("gitdir: /some/other/repo/.git/worktrees/wt\n", encoding="utf-8")

        owner_ok = code_dir / "good-repo"
        (owner_ok / ".beads").mkdir(parents=True)
        (owner_ok / ".git").mkdir()

        actions = [
            {"id": "a-missing", "thought_id": "t1", "repo": "", "title": "Empty repo"},
            {"id": "a-trav", "thought_id": "t2", "repo": "../escape", "title": "Traversal"},
            {"id": "a-multi", "thought_id": "t3", "repo": "a/b/c", "title": "Too many slashes"},
            {"id": "a-abs", "thought_id": "t4", "repo": "/etc/passwd", "title": "Abs path"},
            {"id": "a-uncloned", "thought_id": "t5", "repo": "org/not-here", "title": "Not cloned"},
            {"id": "a-nobeards", "thought_id": "t6", "repo": "org/no-beads-repo", "title": "No beads"},
            {"id": "a-redir", "thought_id": "t7", "repo": "redirect-repo", "title": "Redirect"},
            {"id": "a-wt", "thought_id": "t8", "repo": "wt-repo", "title": "Worktree"},
            {"id": "a-apierr", "thought_id": "t9", "repo": "still-missing", "title": "Transient API err"},
            {"id": "a-ok", "thought_id": "t10", "repo": "nevalions/good-repo", "title": "Valid owner/name"},
        ]
        complete_calls: dict[str, dict] = {}
        progress_calls: dict[str, dict] = {}

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": actions}
            if "/a-apierr/" in url:
                raise urllib.error.HTTPError(url, 503, "Down", hdrs=None, fp=io.BytesIO(b"down"))
            if url.endswith("/complete"):
                aid = url.split("/")[-2]
                complete_calls[aid] = payload
                return {"ok": True}
            if url.endswith("/progress"):
                aid = url.split("/")[-2]
                progress_calls[aid] = payload
                return {"applied": True}
            return {"ok": True}

        filed: list[str] = []

        def fake_file_bead(repo_path, title, **kwargs):
            filed.append(repo_path.name)
            return {"ok": True, "issue_id": "good-1"}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [owner_ok],
            file_bead_fn=fake_file_bead,
            home_dir=self.home_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
        self.assertFalse(res["ok"])
        self.assertEqual(filed, ["good-repo"])
        by_id = {r["action_id"]: r for r in res["bead_actions"]}
        self.assertEqual(by_id["a-missing"]["reason_code"], "missing_repo_name")
        self.assertEqual(by_id["a-trav"]["reason_code"], "invalid_repo_name")
        self.assertEqual(by_id["a-multi"]["reason_code"], "invalid_repo_name")
        self.assertEqual(by_id["a-abs"]["reason_code"], "invalid_repo_name")
        self.assertEqual(by_id["a-uncloned"]["reason_code"], "repo_not_cloned")
        self.assertEqual(by_id["a-nobeards"]["reason_code"], "repo_missing_beads")
        self.assertEqual(by_id["a-redir"]["reason_code"], "repo_beads_redirect")
        self.assertEqual(by_id["a-wt"]["reason_code"], "repo_git_worktree")
        self.assertEqual(by_id["a-apierr"]["reason_code"], "repo_not_cloned")
        self.assertTrue(by_id["a-ok"]["ok"])
        self.assertEqual(by_id["a-ok"]["bead_id"], "good-1")

        self.assertFalse(complete_calls["a-uncloned"]["success"])
        self.assertIn("not cloned locally", complete_calls["a-uncloned"]["error"])
        self.assertEqual(progress_calls["a-uncloned"]["impl_status"], "failed")
        self.assertNotIn("notes", progress_calls["a-uncloned"])
        self.assertEqual(
            progress_calls["a-uncloned"]["detail"],
            {"reason_code": "repo_not_cloned", "repo": "org/not-here"},
        )
        self.assertIn("bd init", progress_calls["a-nobeards"]["blocker_reason"])
        self.assertIn(".beads/redirect", progress_calls["a-redir"]["blocker_reason"])
        self.assertIn("worktree", progress_calls["a-wt"]["blocker_reason"])
        self.assertTrue(complete_calls["a-ok"]["success"])
        self.assertEqual(complete_calls["a-ok"]["repo"], "good-repo")

    def test_complete_last_synced_at_advances_observed_at_on_fail_and_success(self) -> None:
        server_future_iso = _format_utc_iso(5000.0)
        ok_repo = self.home_dir / "code" / "skew-ok-repo"
        (ok_repo / ".beads").mkdir(parents=True)
        (ok_repo / ".git").mkdir()
        progress_calls: dict[str, dict] = {}
        stale_returned = [False]

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {"id": "a-skew-fail", "thought_id": "t1", "repo": "org/skew-missing", "title": "Missing"},
                        {"id": "a-skew-stale", "thought_id": "t2", "repo": "org/skew-stale", "title": "Stale"},
                        {"id": "a-skew-ok", "thought_id": "t3", "repo": "skew-ok-repo", "title": "OK"},
                    ],
                }
            if url.endswith("/complete"):
                return {"ok": True, "action": {"last_synced_at": server_future_iso}}
            if url.endswith("/progress"):
                aid = url.split("/")[-2]
                progress_calls[aid] = payload
                if aid == "a-skew-stale" and not stale_returned[0]:
                    stale_returned[0] = True
                    return {"applied": False, "ignored_reason": "stale_sync", "action": {"last_synced_at": server_future_iso}}
                return {"applied": True, "action": {"last_synced_at": payload["observed_at"]}}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [ok_repo],
            file_bead_fn=lambda repo_path, title, **kwargs: {"ok": True, "issue_id": "skew-1"},
            home_dir=self.home_dir,
            now_fn=lambda: 1000.0,
        )
        ok_lane = self._make_lane(lane_id="l-skew", issue_id="skew-1", repo_name="skew-ok-repo", stage="implement", updated_at=100.0)
        with mock.patch.object(self.ledger, "list_lanes", return_value=[ok_lane]):
            watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True), force=True)

        fail_obs = _parse_utc_iso_ts(progress_calls["a-skew-fail"]["observed_at"])
        assert fail_obs is not None
        self.assertGreater(fail_obs, 5000.0)
        self.assertNotIn("notes", progress_calls["a-skew-fail"])
        self.assertEqual(
            progress_calls["a-skew-fail"]["detail"],
            {"reason_code": "repo_not_cloned", "repo": "org/skew-missing"},
        )

        stale_item = self.ledger.get_thinker_watch_item("bead_action:a-skew-stale")
        assert stale_item is not None
        stale_sync = json.loads(stale_item.meta_json)["progress_sync"]
        self.assertEqual(stale_sync["last_ignored_reason"], "stale_sync")
        self.assertNotIn("last_impl_status", stale_sync)
        self.assertFalse(stale_sync.get("has_blocker", False))

        ok_obs = _parse_utc_iso_ts(progress_calls["a-skew-ok"]["observed_at"])
        assert ok_obs is not None
        self.assertGreater(ok_obs, 5000.0)
        ok_item = self.ledger.get_thinker_watch_item("bead_action:a-skew-ok")
        assert ok_item is not None
        self.assertEqual(json.loads(ok_item.meta_json)["progress_sync"]["server_last_synced_at"], progress_calls["a-skew-ok"]["observed_at"])

    def test_file_bead_failure_tolerates_complete_api_error(self) -> None:
        good_repo = self.home_dir / "code" / "fb-err-repo"
        good_repo.mkdir()
        (good_repo / ".git").mkdir()

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {"id": "a-exc", "thought_id": "t1", "repo": "fb-err-repo", "title": "Exc"},
                        {"id": "a-miss", "thought_id": "t2", "repo": "fb-err-repo", "title": "Miss"},
                    ],
                }
            if url.endswith("/complete"):
                raise urllib.error.HTTPError(url, 503, "Down", hdrs=None, fp=io.BytesIO(b"down"))
            return {"ok": True}

        def fake_file_bead(repo_path, title, **kwargs):
            if title == "Exc":
                raise RuntimeError("bd boom")
            return {"ok": False, "error": "missing id"}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [good_repo],
            file_bead_fn=fake_file_bead,
            home_dir=self.home_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
        self.assertFalse(res["ok"])
        by_id = {r["action_id"]: r for r in res["bead_actions"]}
        self.assertIn("bd boom", by_id["a-exc"]["error"])
        self.assertEqual(by_id["a-miss"]["error"], "missing id")
        self.assertEqual(self.ledger.get_thinker_watch_item("bead_action:a-exc").status, "failed")  # type: ignore[union-attr]
        self.assertEqual(self.ledger.get_thinker_watch_item("bead_action:a-miss").status, "failed")  # type: ignore[union-attr]

    def test_real_file_bead_enforces_onboarded_beads_and_complete_manual_override(self) -> None:
        raw_repo = self.home_dir / "code" / "raw-no-beads"
        raw_repo.mkdir()
        (raw_repo / ".git").mkdir()
        progress_hit = [False]

        def transport(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {"id": "a-real", "thought_id": "tr", "repo": "raw-no-beads", "title": "Should fail"}
                    ],
                }
            if url.endswith("/complete"):
                return {"ok": True, "action": {"manual_override": True}}
            if url.endswith("/progress"):
                progress_hit[0] = True
                return {"applied": True}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [raw_repo],
            home_dir=self.home_dir,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True))
        self.assertFalse(res["ok"])
        self.assertEqual(res["bead_actions"][0]["reason_code"], "repo_missing_beads")
        self.assertTrue(res["bead_actions"][0]["manual_override"])
        self.assertFalse(progress_hit[0])

    def test_resolve_nested_bead_action_repo_and_missing_beads_diagnostic(self) -> None:
        top_repo = self.home_dir / "code" / "alpha"
        (top_repo / ".beads").mkdir(parents=True)
        (top_repo / ".git").mkdir()

        nested_dup = self.home_dir / "code" / "group" / "alpha"
        (nested_dup / ".beads").mkdir(parents=True)
        (nested_dup / ".git").mkdir()

        nested_ok = self.home_dir / "code" / "statsboard" / "frontend-angular-signals"
        (nested_ok / ".beads").mkdir(parents=True)
        (nested_ok / ".git").mkdir()

        nested_no_beads = self.home_dir / "code" / "statsboard" / "statsboards-backend"
        (nested_no_beads / ".git").mkdir(parents=True)

        repos = [top_repo, nested_dup, nested_ok]
        resolved_top, code_top, _ = _resolve_bead_action_repo("alpha", repos, home_dir=self.home_dir)
        self.assertEqual(resolved_top, top_repo)
        self.assertIsNone(code_top)

        resolved_nested, code_nested, _ = _resolve_bead_action_repo(
            "nevalions/frontend-angular-signals",
            repos,
            home_dir=self.home_dir,
        )
        self.assertEqual(resolved_nested, nested_ok)
        self.assertIsNone(code_nested)

        missing_path, missing_code, missing_msg = _resolve_bead_action_repo(
            "statsboards-backend",
            repos,
            home_dir=self.home_dir,
        )
        self.assertIsNone(missing_path)
        self.assertEqual(missing_code, "repo_missing_beads")
        self.assertIn(str(nested_no_beads), missing_msg or "")


class TestThinkerStage2TimeoutHardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")

    def test_defaults_settings_mcp_deny_and_bounded_prompt(self) -> None:
        cfg = load_thinker_watch_config(self.root / "missing.json", env={})
        self.assertEqual(cfg.stage2_timeout_s, 300.0)
        self.assertEqual(cfg.lease_seconds, 480)
        self.assertEqual(cfg.max_stage2_retries, 5)

        s1 = json.loads(_build_stage1_settings())
        self.assertIn("mcp(*)", s1["permissions"]["deny"])
        s2 = json.loads(_build_stage2_settings(wiki_dir=None, resolved_repo_path=None))
        self.assertIn("mcp(*)", s2["permissions"]["deny"])

        prompt = _stage2_prompt(
            {"id": "th_1", "title": "UI audit", "clean_markdown": "Improve UI"},
            {},
            wiki_dir=None,
            resolved_repo_path=None,
        )
        self.assertIn("spawn subagents", prompt)
        self.assertIn("MCP tools", prompt)
        self.assertIn("RW/index.md", prompt)

    def test_isolated_agy_home_links_auth_and_omits_global_config(self) -> None:
        fake_real = self.root / "real-home"
        (fake_real / ".gemini" / "antigravity-cli").mkdir(parents=True)
        (fake_real / ".gemini" / "antigravity-cli" / "auth.json").write_text("{}", encoding="utf-8")
        (fake_real / ".gemini" / "antigravity-unified-session").write_text("", encoding="utf-8")
        (fake_real / ".config" / "antigravity").mkdir(parents=True)
        (fake_real / ".config" / "antigravity" / "credential-user-scope").write_text("scope", encoding="utf-8")
        (fake_real / ".gemini" / "config" / "plugins" / "workflow").mkdir(parents=True)
        (fake_real / ".gemini" / "config" / "plugins" / "workflow" / "AGENTS.md").write_text("rules", encoding="utf-8")

        iso_home = self.root / "iso-home"
        iso_home.mkdir()
        _prepare_isolated_agy_home(iso_home, real_home=fake_real)

        self.assertTrue((iso_home / ".gemini" / "antigravity-cli").is_symlink())
        self.assertTrue((iso_home / ".gemini" / "antigravity-cli" / "auth.json").is_file())
        self.assertTrue((iso_home / ".gemini" / "antigravity-unified-session").is_symlink())
        self.assertTrue((iso_home / ".config" / "antigravity").is_dir())
        self.assertFalse((iso_home / ".config" / "antigravity").is_symlink())
        self.assertTrue((iso_home / ".config" / "antigravity" / "credential-user-scope").is_symlink())
        self.assertEqual(
            (iso_home / ".config" / "antigravity" / "credential-user-scope").read_text(encoding="utf-8"),
            "scope",
        )
        self.assertFalse((iso_home / ".gemini" / "config").exists())

    def test_default_agy_runner_uses_isolated_home_and_kills_process_group_on_timeout(self) -> None:
        seen_kwargs: dict[str, object] = {}
        killed_pgs: list[tuple[int, int]] = []

        class _FakeProc:
            pid = 424242
            returncode = -15

            def __init__(self, *args, **kwargs) -> None:
                seen_kwargs.update(kwargs)
                self._calls = 0

            def communicate(self, timeout=None):
                self._calls += 1
                if self._calls == 1:
                    raise subprocess.TimeoutExpired(cmd=["agy"], timeout=timeout or 1.0)
                return ("", "")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "DISPLAY": ":0",
                    "WAYLAND_DISPLAY": "wayland-0",
                    "XDG_CURRENT_DESKTOP": "COSMIC",
                    "ANTIGRAVITY_PARENT_PID": "1234",
                },
            ),
            mock.patch("lib.thinker_watch.subprocess.Popen", side_effect=_FakeProc),
            mock.patch("lib.thinker_watch.os.killpg", side_effect=lambda pgid, sig: killed_pgs.append((pgid, sig))),
        ):
            rc, out, err = _default_agy_runner(
                "prompt",
                model=MODEL_BRAIN_STANDARD,
                settings_json="{}",
                timeout_s=12.5,
            )

        self.assertEqual(rc, 124)
        self.assertEqual(out, "")
        self.assertIn("agy timed out after 12.5s", err)
        self.assertTrue(seen_kwargs.get("start_new_session"))
        child_env = seen_kwargs.get("env")
        assert isinstance(child_env, dict)
        self.assertNotEqual(child_env.get("HOME"), str(Path.home()))
        self.assertEqual(child_env.get("BROWSER"), "/bin/false")
        for gui_key in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_CURRENT_DESKTOP", "ANTIGRAVITY_PARENT_PID"):
            self.assertNotIn(gui_key, child_env)
        self.assertTrue(any(pgid == 424242 for pgid, _ in killed_pgs))

    def test_stage2_timeout_stepdown_exponential_backoff_and_retry_cap(self) -> None:
        seen_models: list[str] = []
        fail_payloads: list[dict] = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [
                        {
                            "thought": {
                                "id": "th_slow",
                                "title": "Broad UX",
                                "clean_markdown": "Big analysis",
                                "stage2_model_tier": MODEL_BRAIN_STANDARD,
                                "retry_count": 2,
                                "last_error": "agy_rc_124:agy timed out after 180.0s",
                            },
                            "candidates": [],
                        }
                    ],
                    "bead_actions": [],
                }
            if url.endswith("/fail"):
                assert isinstance(payload, dict)
                fail_payloads.append(payload)
                return {"ok": True}
            return {"ok": True}

        def agy_timeout(prompt, *, model, settings_json, timeout_s, cwd=None):
            seen_models.append(model)
            return 124, "", f"agy timed out after {timeout_s}s"

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            agy_runner=agy_timeout,
            discover_repos_fn=lambda: [],
        )
        cfg = ThinkerWatchConfig(enabled=True, retry_delay_seconds=60, max_stage2_retries=3)
        res = watcher.tick(cfg_override=cfg)
        self.assertFalse(res["ok"])
        # Stepped down from gemini-helium-xhigh -> gemini-helium-high after prior agy_rc_124 timeout
        self.assertEqual(seen_models, [MODEL_BRAIN_FAST])
        # retry_count=2 -> next attempt is 3 == max_stage2_retries => retryable=False, backoff 60 * 2**2 = 240
        self.assertEqual(len(fail_payloads), 1)
        self.assertFalse(fail_payloads[0]["retryable"])
        self.assertEqual(fail_payloads[0]["retry_delay_seconds"], 240)


class TestThinkerDtcCatalogSyncAndClosedBeads(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.ledger = FactoryLedger(db_path=self.root / "state.db")
        self.repo_portfolio = self.root / "portfolio"
        self.repo_portfolio.mkdir()
        (self.repo_portfolio / ".git").mkdir()
        (self.repo_portfolio / ".beads").mkdir()
        self.repo_thinker = self.root / "thinker"
        self.repo_thinker.mkdir()
        (self.repo_thinker / ".git").mkdir()
        (self.repo_thinker / ".beads").mkdir()

    def _make_lane(
        self,
        *,
        lane_id: str,
        repo_path: Path,
        repo_name: str,
        issue_id: str,
        stage: str,
        status: str = "RUN",
        updated_at: float = 995.0,
    ) -> LaneRecord:
        return LaneRecord(
            lane_id=lane_id,
            issue_id=issue_id,
            repo_root=str(repo_path),
            repo_name=repo_name,
            worktree_path=str(self.root / f"wt-{lane_id}"),
            branch=f"factory/{issue_id}",
            base_branch="main",
            base_sha="0" * 40,
            delivery_mode="deliver",
            delivery_style="pr_ci",
            lane_count=1,
            builder_model="gemini-helium-high",
            workspace_id=None,
            orch_pane=None,
            brain_pane=None,
            build_pane=None,
            pi_run_id=None,
            stage=stage,
            status=status,
            repair_rounds=0,
            finding_counts={},
            ceo_wakes=0,
            human_escalations=0,
            jev_overrides=0,
            first_pass_accept=None,
            last_candidate_sha=None,
            last_ceo_wake_key=None,
            blocker_summary=None,
            created_at=50.0,
            updated_at=updated_at,
            completed_at=None,
            machine="",
        )

    def test_catalog_push_hash_gating_and_pre_uoj_404_degradation(self) -> None:
        catalog_calls: list[dict] = []
        now_box = [1000.0]

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": [], "sync_requested_actions": []}
            if url.endswith("/api/factory/catalog"):
                assert isinstance(payload, dict)
                catalog_calls.append(payload)
                return {"stored_count": len(payload["items"]), "beads_count": 1, "lanes_count": 1}
            return {"ok": True}

        open_bead = BeadIssue(
            id="thinker-1",
            title="Open bead",
            status="open",
            priority=2,
            issue_type="task",
            repo="thinker",
            repo_path=str(self.repo_thinker),
            updated_at="2026-12-21T18:00:00Z",
        )
        lane = self._make_lane(
            lane_id="thinker-1",
            repo_path=self.repo_thinker,
            repo_name="thinker",
            issue_id="thinker-1",
            stage="implement",
            updated_at=995.0,
        )
        api = ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport)
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=api,
            discover_repos_fn=lambda: [self.repo_thinker],
            list_open_beads_fn=lambda _r: ([open_bead], None),
            now_fn=lambda: now_box[0],
        )
        cfg = ThinkerWatchConfig(enabled=True, catalog_sync_interval_s=900.0)
        with mock.patch.object(self.ledger, "list_lanes", return_value=[lane]):
            res1 = watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(res1["ok"])
            self.assertEqual(len(catalog_calls), 1)
            kinds = {(i["kind"], i["external_id"]) for i in catalog_calls[0]["items"]}
            self.assertEqual(kinds, {("bead", "thinker-1"), ("lane", "thinker-1")})

            # Unchanged catalog within interval -> skipped
            now_box[0] += 60.0
            res2 = watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(res2["ok"])
            self.assertIsNone(res2["catalog_synced"])
            self.assertEqual(len(catalog_calls), 1)

            # After interval -> re-pushed
            now_box[0] += 900.0
            res3 = watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(res3["ok"])
            self.assertEqual(len(catalog_calls), 2)

        # Pre-v0.1.8 404 degrades cleanly without error
        def transport_404(method, url, headers, body, timeout):
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            if url.endswith("/api/factory/catalog"):
                raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b"Not Found"))
            return {"ok": True}

        watcher_old = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport_404),
            discover_repos_fn=lambda: [self.repo_thinker],
            list_open_beads_fn=lambda _r: ([open_bead], None),
            now_fn=lambda: 2000.0,
        )
        res_old = watcher_old.tick(cfg_override=cfg, force=True)
        self.assertTrue(res_old["ok"])
        self.assertTrue(watcher_old._catalog_unsupported)

    def test_closed_beads_sync_done_or_cancelled_and_open_bead_heartbeat(self) -> None:
        progress_calls: list[tuple[str, dict]] = []
        now_box = [2000.0]

        # Seed 3 bead_created actions with no Factory lanes/releases
        for aid, bid, repo in (
            ("ba-dup", "portfolio-wu4", "portfolio"),
            ("ba-shipped", "thinker-3jz", "thinker"),
            ("ba-open", "thinker-open", "thinker"),
        ):
            self.ledger.upsert_thinker_watch_item(
                f"bead_action:{aid}",
                item_type="bead_action",
                thought_id="th-1",
                action_id=aid,
                stage="completed",
                status="completed",
                resolved_repo=repo,
                bead_id=bid,
                now=1000.0,
                meta={"progress_sync": {"server_last_synced_at": _format_utc_iso(1000.0)}},
            )

        def bead_state(repo_path: Path, issue_id: str) -> tuple[str | None, str]:
            if issue_id == "portfolio-wu4":
                return ("closed", "Exact duplicate of open bead portfolio-cpb")
            if issue_id == "thinker-3jz":
                return ("closed", "Already shipped on origin/main (thinker-d5p)")
            if issue_id == "thinker-open":
                return ("open", "")
            return (None, "")

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": [], "sync_requested_actions": []}
            if url.endswith("/progress"):
                aid = url.split("/bead-actions/")[1].split("/progress")[0]
                assert isinstance(payload, dict)
                progress_calls.append((aid, payload))
                return {"applied": True, "action": {"last_synced_at": payload["observed_at"]}}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [self.repo_portfolio, self.repo_thinker],
            list_open_beads_fn=lambda _r: ([], None),
            bead_state_fn=bead_state,
            now_fn=lambda: now_box[0],
        )
        cfg = ThinkerWatchConfig(enabled=True, progress_heartbeat_s=900.0, catalog_sync_interval_s=0.0)
        res = watcher.tick(cfg_override=cfg, force=True)
        self.assertTrue(res["ok"])

        by_aid = {aid: p for aid, p in progress_calls}
        self.assertEqual(by_aid["ba-dup"]["impl_status"], "cancelled")
        self.assertIn("duplicate", by_aid["ba-dup"]["notes"].lower())
        self.assertEqual(by_aid["ba-shipped"]["impl_status"], "done")
        self.assertIn("Already shipped", by_aid["ba-shipped"]["notes"])
        # Open bead past 900s heartbeat refreshes last_synced_at as bead_created
        self.assertEqual(by_aid["ba-open"]["impl_status"], "bead_created")

        # Next tick 60s later: none of the 3 re-push (closed are terminal; open is within heartbeat)
        progress_calls.clear()
        now_box[0] += 60.0
        res2 = watcher.tick(cfg_override=cfg, force=True)
        self.assertTrue(res2["ok"])
        self.assertEqual(progress_calls, [])

    def test_sync_requested_actions_adopts_links_clears_stopped_and_reconciles_terminal(self) -> None:
        progress_calls: list[tuple[str, dict]] = []
        ack_calls: list[tuple[str, dict]] = []
        closed_beads: list[tuple[str, str, str]] = []
        now = 5000.0

        # Previously stopped item that user un-overrode / clicked Sync now on
        self.ledger.upsert_thinker_watch_item(
            "bead_action:ba-resumed",
            item_type="bead_action",
            thought_id="th-r",
            action_id="ba-resumed",
            stage="completed",
            status="completed",
            resolved_repo="thinker",
            bead_id="thinker-res",
            now=4000.0,
            meta={"progress_sync": {"stopped": True, "manual_override": True, "stop_reason": "manual_override_active"}},
        )

        sync_reqs = [
            # 1. Previously stopped action resumed via Sync now
            {
                "id": "ba-resumed",
                "thought_id": "th-r",
                "repo": "thinker",
                "bead_id": "thinker-res",
                "execution_mode": "auto_factory",
                "manual_override": False,
                "impl_status": "bead_created",
                "sync_requested_at": _format_utc_iso(4999.0),
                "last_synced_at": _format_utc_iso(4000.0),
            },
            # 2. User-linked action never created by this watcher
            {
                "id": "ba-linked",
                "thought_id": "th-l",
                "repo": "portfolio",
                "bead_id": "portfolio-ext",
                "execution_mode": "auto_factory",
                "manual_override": False,
                "impl_status": "bead_created",
                "sync_requested_at": _format_utc_iso(4999.5),
            },
            # 3. User clicked Cancel on an open bead -> closes bead + sync-ack
            {
                "id": "ba-cancel",
                "thought_id": "th-c",
                "repo": "thinker",
                "bead_id": "thinker-cancel",
                "execution_mode": "auto_factory",
                "manual_override": True,
                "impl_status": "cancelled",
                "sync_requested_at": _format_utc_iso(4999.0),
            },
            # 4. Unlinked queued task with Sync now -> falls back to sync-ack
            {
                "id": "ba-unlinked",
                "thought_id": "th-u",
                "repo": "thinker",
                "bead_id": None,
                "execution_mode": "auto_factory",
                "manual_override": False,
                "impl_status": "queued",
                "sync_requested_at": _format_utc_iso(4999.0),
            },
        ]

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [],
                    "sync_requested_actions": sync_reqs,
                }
            if url.endswith("/progress"):
                aid = url.split("/bead-actions/")[1].split("/progress")[0]
                assert isinstance(payload, dict)
                progress_calls.append((aid, payload))
                return {"applied": True, "action": {"last_synced_at": payload["observed_at"]}}
            if url.endswith("/sync-ack"):
                aid = url.split("/bead-actions/")[1].split("/sync-ack")[0]
                assert isinstance(payload, dict)
                ack_calls.append((aid, payload))
                return {"id": aid, "sync_requested_at": None}
            return {"ok": True}

        def bead_state(_repo: Path, issue_id: str) -> tuple[str | None, str]:
            if issue_id == "thinker-cancel":
                return ("open", "")
            return ("open", "")

        def fake_close(repo_path: Path, issue_id: str, *, reason: str, push_dolt: bool = True):
            closed_beads.append((repo_path.name, issue_id, reason))
            return {"ok": True}

        lane_ext = self._make_lane(
            lane_id="portfolio-ext",
            repo_path=self.repo_portfolio,
            repo_name="portfolio",
            issue_id="portfolio-ext",
            stage="review",
            updated_at=4990.0,
        )
        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [self.repo_portfolio, self.repo_thinker],
            list_open_beads_fn=lambda _r: ([], None),
            bead_state_fn=bead_state,
            close_bead_fn=fake_close,
            now_fn=lambda: now,
        )
        cfg = ThinkerWatchConfig(enabled=True, catalog_sync_interval_s=0.0)
        with mock.patch.object(self.ledger, "list_lanes", return_value=[lane_ext]):
            res = watcher.tick(cfg_override=cfg, force=True)
        self.assertTrue(res["ok"])

        prog_by_aid = {aid: p for aid, p in progress_calls}
        self.assertIn("ba-resumed", prog_by_aid)
        self.assertEqual(prog_by_aid["ba-resumed"]["impl_status"], "bead_created")
        self.assertIn("ba-linked", prog_by_aid)
        self.assertEqual(prog_by_aid["ba-linked"]["impl_status"], "review")
        self.assertEqual(prog_by_aid["ba-linked"]["lane_id"], "portfolio-ext")

        self.assertEqual(len(closed_beads), 1)
        self.assertEqual(closed_beads[0][:2], ("thinker", "thinker-cancel"))
        acked_ids = {aid for aid, _ in ack_calls}
        self.assertEqual(acked_ids, {"ba-cancel", "ba-unlinked"})

    def test_changed_repo_requeue_creates_new_bead_instead_of_stale_idempotent_shortcut(self) -> None:
        self.ledger.upsert_thinker_watch_item(
            "bead_action:ba-move",
            item_type="bead_action",
            thought_id="th-m",
            action_id="ba-move",
            stage="completed",
            status="completed",
            resolved_repo="portfolio",
            bead_id="portfolio-old",
            now=1000.0,
        )
        filed: list[tuple[str, str]] = []
        completed: list[dict] = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else None
            if url.endswith("/api/factory/claim"):
                return {
                    "organize_batch": [],
                    "analyze_batch": [],
                    "bead_actions": [
                        {
                            "id": "ba-move",
                            "thought_id": "th-m",
                            "repo": "thinker",
                            "previous_repo": "portfolio",
                            "bead_id": None,
                            "title": "Moved task",
                            "description": "Now targets thinker",
                            "mode": "auto_factory",
                        }
                    ],
                }
            if url.endswith("/complete"):
                assert isinstance(payload, dict)
                completed.append(payload)
                return {"ok": True}
            return {"ok": True}

        def fake_file_bead(repo_path: Path, title: str, **kwargs):
            filed.append((repo_path.name, title))
            return {"ok": True, "issue_id": "thinker-new"}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
            discover_repos_fn=lambda: [self.repo_portfolio, self.repo_thinker],
            list_open_beads_fn=lambda _r: ([], None),
            file_bead_fn=fake_file_bead,
        )
        res = watcher.tick(cfg_override=ThinkerWatchConfig(enabled=True, catalog_sync_interval_s=0.0), force=True)
        self.assertTrue(res["ok"])
        self.assertEqual(filed, [("thinker", "Moved task")])
        self.assertEqual(completed[0]["bead_id"], "thinker-new")
        self.assertEqual(completed[0]["repo"], "thinker")


class TestAsyncSlowWatchersAndObservability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "state.db"
        self.ledger = FactoryLedger(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_async_slow_watchers_do_not_starve_thinker_watch_in_process_all(self) -> None:
        from lib.kube_watch import KubeWatchConfig, KubeWatcher
        from lib.proactive import ProactiveConfig

        proactive_entered = threading.Event()
        kube_entered = threading.Event()
        wiki_entered = threading.Event()
        thinker_entered = threading.Event()
        release_slow = threading.Event()

        thinker_watcher = mock.MagicMock()
        thinker_watcher.now_fn = lambda: 2000.0
        thinker_watcher._last_poll_at = 0.0

        def fast_thinker_tick(**_kwargs):
            thinker_entered.set()
            return {
                "ok": True,
                "skipped": False,
                "worker_id": "factory-test",
                "organized": [{"thought_id": "th-1"}],
                "analyzed": [],
                "bead_actions": [],
                "progress_synced": [],
                "sync_reconciled": [],
                "errors": [],
            }

        thinker_watcher.tick.side_effect = fast_thinker_tick

        kube_watcher = KubeWatcher(self.ledger, now_fn=lambda: 2000.0)
        kube_cfg = KubeWatchConfig(enabled=True, paused=False)
        proactive_cfg = ProactiveConfig(enabled=True, paused=False, poll_interval_s=300.0)
        thinker_cfg = ThinkerWatchConfig(enabled=True, paused=False, poll_interval_s=60.0)

        ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            thinker_watch_config=thinker_cfg,
            thinker_watcher=thinker_watcher,
            kube_watch_config=kube_cfg,
            kube_watcher=kube_watcher,
            proactive_config=proactive_cfg,
            dry_run=False,
            async_slow_watchers=True,
        )

        def slow_proactive(**_kwargs):
            proactive_entered.set()
            release_slow.wait(timeout=5.0)
            return {"skipped": False}

        def slow_kube(**_kwargs):
            kube_entered.set()
            release_slow.wait(timeout=5.0)
            return {"ok": True, "errors": []}

        def slow_wiki(**_kwargs):
            wiki_entered.set()
            release_slow.wait(timeout=5.0)
            return {"ok": True}

        with (
            mock.patch.object(ctl, "tick_proactive", side_effect=slow_proactive),
            mock.patch.object(ctl, "tick_kube_watch", side_effect=slow_kube),
            mock.patch.object(ctl, "tick_wiki_hub", side_effect=slow_wiki),
            mock.patch.object(ctl, "_collect_herdr_agent_state", return_value=(None, False, None)),
            mock.patch.object(ctl, "_publish_sidebar_stats"),
            mock.patch.object(ctl.releases, "tick_all"),
        ):
            t0 = time.monotonic()
            ctl.process_all()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 1.5, f"process_all blocked for {elapsed:.2f}s")
            self.assertTrue(thinker_entered.wait(timeout=1.5))
            self.assertTrue(proactive_entered.wait(timeout=1.5))
            self.assertTrue(kube_entered.wait(timeout=1.5))
            self.assertTrue(wiki_entered.wait(timeout=1.5))
            self.assertFalse(ctl._maybe_kick_proactive_async())
            self.assertFalse(ctl._maybe_kick_kube_watch_async())
            self.assertFalse(ctl._maybe_kick_wiki_hub_async())
            release_slow.set()
            for th in (
                ctl._thinker_watch_thread,
                ctl._proactive_thread,
                ctl._kube_watch_thread,
                ctl._wiki_hub_thread,
            ):
                if th is not None:
                    th.join(timeout=2.0)

        events = self.ledger.list_events(kind="thinker_watch_tick")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].payload.get("organized"), 1)

    def test_thinker_watch_async_logs_errors_and_exceptions_instead_of_swallowing(self) -> None:
        watcher = mock.MagicMock()
        watcher.now_fn = lambda: 3000.0
        watcher._last_poll_at = 0.0
        watcher.tick.return_value = {
            "ok": False,
            "skipped": False,
            "worker_id": "factory-test",
            "error": "http_502",
            "errors": ["claim failed"],
        }
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            thinker_watch_config=ThinkerWatchConfig(enabled=True, paused=False, poll_interval_s=60.0),
            thinker_watcher=watcher,
            dry_run=False,
        )
        self.assertTrue(ctl._maybe_kick_thinker_watch_async())
        assert ctl._thinker_watch_thread is not None
        ctl._thinker_watch_thread.join(timeout=2.0)

        watcher.tick.side_effect = RuntimeError("boom")
        self.assertTrue(ctl._maybe_kick_thinker_watch_async())
        assert ctl._thinker_watch_thread is not None
        ctl._thinker_watch_thread.join(timeout=2.0)

        err_events = self.ledger.list_events(kind="thinker_watch_error")
        self.assertEqual(len(err_events), 2)
        self.assertIn("http_502", err_events[0].payload.get("error", ""))
        self.assertIn("RuntimeError: boom", err_events[1].payload.get("error", ""))

    def test_thinker_watch_idle_tick_does_not_spam_events(self) -> None:
        watcher = mock.MagicMock()
        watcher.now_fn = lambda: 3000.0
        watcher._last_poll_at = 0.0
        watcher.tick.return_value = {
            "ok": True,
            "skipped": False,
            "worker_id": "factory-test",
            "organized": [],
            "analyzed": [],
            "bead_actions": [],
            "progress_synced": [],
            "sync_reconciled": [],
            "errors": [],
        }
        ctl = FactoryController(
            ledger=self.ledger,
            herdr=HerdrClient(dry_run=True),
            thinker_watch_config=ThinkerWatchConfig(enabled=True, paused=False, poll_interval_s=60.0),
            thinker_watcher=watcher,
            dry_run=False,
        )
        self.assertTrue(ctl._maybe_kick_thinker_watch_async())
        assert ctl._thinker_watch_thread is not None
        ctl._thinker_watch_thread.join(timeout=2.0)
        self.assertEqual(self.ledger.list_events(kind="thinker_watch_tick"), [])
        self.assertEqual(self.ledger.list_events(kind="thinker_watch_error"), [])

    def test_kube_watcher_is_poll_due_respects_intervals_and_pause(self) -> None:
        from lib.kube_watch import KubeWatchConfig, KubeWatcher

        now = [1000.0]
        kw = KubeWatcher(self.ledger, now_fn=lambda: now[0])
        cfg = KubeWatchConfig(
            enabled=True,
            paused=False,
            watch_alerts=True,
            watch_renovate=True,
            watch_cves=False,
            alert_poll_interval_s=60.0,
            renovate_poll_interval_s=300.0,
        )
        self.assertTrue(kw.is_poll_due(cfg))
        kw._last_alert_poll = 1000.0
        kw._last_renovate_poll = 1000.0
        self.assertFalse(kw.is_poll_due(cfg))
        now[0] = 1061.0
        self.assertTrue(kw.is_poll_due(cfg))
        self.assertFalse(kw.is_poll_due(KubeWatchConfig(enabled=True, paused=True)))

    def test_claim_scales_effective_lease_for_multi_item_stage2_batches(self) -> None:
        captured_payloads: list[dict] = []

        def transport(method, url, headers, body, timeout):
            payload = json.loads(body.decode("utf-8")) if body else {}
            if url.endswith("/api/factory/claim"):
                captured_payloads.append(payload)
                return {"organize_batch": [], "analyze_batch": [], "bead_actions": []}
            return {"ok": True}

        watcher = ThinkerWatcher(
            self.ledger,
            api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
        )
        cfg = ThinkerWatchConfig(
            enabled=True,
            lease_seconds=480,
            max_analyze=3,
            stage2_timeout_s=300.0,
            catalog_sync_interval_s=0.0,
        )
        res = watcher.tick(cfg_override=cfg, force=True)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_payloads), 1)
        self.assertEqual(captured_payloads[0]["lease_seconds"], 1080)

    def test_bead_action_opens_deduped_repo_init_blocked_alert_and_auto_resolves(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home_dir = Path(td)
            code_dir = home_dir / "code"
            no_beads = code_dir / "missing-beads-app"
            (no_beads / ".git").mkdir(parents=True)
            redir_repo = code_dir / "redir-app"
            (redir_repo / ".beads").mkdir(parents=True)
            (redir_repo / ".beads" / "redirect").write_text("/elsewhere\n", encoding="utf-8")
            wt_repo = code_dir / "wt-app"
            wt_repo.mkdir(parents=True)
            (wt_repo / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
            (wt_repo / ".beads").mkdir(parents=True)

            progress_calls: dict[str, dict] = {}
            manual_override_actions = {"a-manual"}
            batches: list[list[dict]] = [
                [
                    {"id": "a-uncloned", "thought_id": "t1", "repo": "nevalions/wine-quota", "title": "Build wine quota"},
                    {"id": "a-nobeards", "thought_id": "t2", "repo": "org/missing-beads-app", "title": "Init beads"},
                    {"id": "a-missing", "thought_id": "t3", "repo": "", "title": "No repo"},
                    {"id": "a-trav", "thought_id": "t4", "repo": "../escape", "title": "Bad traversal"},
                    {"id": "a-redir", "thought_id": "t5", "repo": "nevalions/redir-app", "title": "Redirected"},
                    {"id": "a-wt", "thought_id": "t6", "repo": "nevalions/wt-app", "title": "Worktree"},
                    {"id": "a-manual", "thought_id": "t7", "repo": "nevalions/manual-only", "title": "Manual"},
                ],
                [
                    {"id": "a-uncloned-2", "thought_id": "t1", "repo": "nevalions/wine-quota", "title": "Retry wine quota"},
                ],
                [
                    {"id": "a-ready", "thought_id": "t1", "repo": "nevalions/wine-quota", "title": "Now ready"},
                ],
            ]
            batch_idx = [0]

            def transport(method, url, headers, body, timeout):
                payload = json.loads(body.decode("utf-8")) if body else {}
                if url.endswith("/api/factory/claim"):
                    idx = batch_idx[0]
                    batch_idx[0] += 1
                    return {"organize_batch": [], "analyze_batch": [], "bead_actions": batches[idx]}
                if url.endswith("/complete"):
                    for aid in manual_override_actions:
                        if f"/{aid}/" in url:
                            return {"ok": True, "manual_override": True}
                    return {"ok": True}
                if url.endswith("/progress"):
                    aid = url.split("/")[-2]
                    progress_calls[aid] = payload
                    return {"ok": True}
                return {"ok": True}

            def fake_discover():
                ready = code_dir / "wine-quota"
                if (ready / ".beads").is_dir():
                    return [ready]
                return []

            watcher = ThinkerWatcher(
                self.ledger,
                api_client=ThinkerApiClient("https://thinker.butakov.su", "tok", transport=transport),
                discover_repos_fn=fake_discover,
                file_bead_fn=lambda repo_path, *_a, **_kw: {"ok": True, "issue_id": "wq-1"},
                home_dir=home_dir,
            )
            cfg = ThinkerWatchConfig(enabled=True, catalog_sync_interval_s=0.0)

            res1 = watcher.tick(cfg_override=cfg, force=True)
            by_id1 = {r["action_id"]: r for r in res1["bead_actions"]}
            self.assertIn("alert_id", by_id1["a-uncloned"])
            self.assertIn("alert_id", by_id1["a-nobeards"])
            self.assertNotIn("alert_id", by_id1["a-missing"])
            self.assertNotIn("alert_id", by_id1["a-trav"])
            self.assertNotIn("alert_id", by_id1["a-redir"])
            self.assertNotIn("alert_id", by_id1["a-wt"])
            self.assertNotIn("alert_id", by_id1["a-manual"])
            self.assertEqual(
                progress_calls["a-uncloned"]["detail"],
                {"reason_code": "repo_not_cloned", "repo": "nevalions/wine-quota"},
            )

            open_alerts = self.ledger.list_alerts(open_only=True)
            self.assertEqual(len(open_alerts), 2)
            by_dedupe = {a.dedupe_key: a for a in open_alerts}
            self.assertIn("repo-init:nevalions/wine-quota", by_dedupe)
            self.assertIn("repo-init:org/missing-beads-app", by_dedupe)
            wq_alert = by_dedupe["repo-init:nevalions/wine-quota"]
            self.assertEqual(wq_alert.source, "repo_init_blocked")
            self.assertIn("https://git.butakov.su/nevalions/wine-quota", wq_alert.body or "")
            self.assertIn("https://git.butakov.su/repo/create", wq_alert.body or "")
            self.assertGreaterEqual(len(parse_decision_options(wq_alert.body)), 2)

            decisions = build_pending_decisions(alerts=open_alerts, lanes=[])
            self.assertEqual(len(decisions), 2)
            self.assertTrue(all(d["source"] == "repo_init_blocked" for d in decisions))
            self.assertTrue(all(d["target_agent"] == "ceo" for d in decisions))
            self.assertTrue(all(d["recommended_key"] == "1" for d in decisions))

            res2 = watcher.tick(cfg_override=cfg, force=True)
            by_id2 = {r["action_id"]: r for r in res2["bead_actions"]}
            self.assertEqual(by_id2["a-uncloned-2"]["alert_id"], wq_alert.alert_id)
            self.assertEqual(len(self.ledger.list_alerts(open_only=True)), 2)

            ready_repo = code_dir / "wine-quota"
            (ready_repo / ".beads").mkdir(parents=True)
            (ready_repo / ".git").mkdir(parents=True)
            res3 = watcher.tick(cfg_override=cfg, force=True)
            self.assertTrue(res3["bead_actions"][0]["ok"])

            remaining = {a.dedupe_key for a in self.ledger.list_alerts(open_only=True)}
            self.assertEqual(remaining, {"repo-init:org/missing-beads-app"})
            all_alerts = {a.alert_id: a for a in self.ledger.list_alerts(open_only=False)}
            self.assertEqual(all_alerts[wq_alert.alert_id].status, "resolved")
            self.assertEqual(all_alerts[wq_alert.alert_id].resolved_by, "thinker_repo_ready")


if __name__ == "__main__":
    unittest.main()
