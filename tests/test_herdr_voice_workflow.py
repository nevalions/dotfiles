#!/usr/bin/env python3
"""Unit tests for the Herdr Voice Control multi-stage Flash + Jev computer-use workflow engine."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

MOD_DIR = Path(__file__).resolve().parent.parent / "herdr-app" / ".config" / "herdr-app" / "mods" / "voice-control"
if str(MOD_DIR) not in sys.path:
    sys.path.insert(0, str(MOD_DIR))

import jevgate_single as jg  # noqa: E402
import voice_router  # noqa: E402
import voice_worker  # noqa: E402
import voice_workflow  # noqa: E402


SAMPLE_CONTEXT = {
    "spaces": [
        {"id": "sp-1", "index": 1, "name": "dotfiles", "active": True, "folder": ""},
        {"id": "sp-2", "index": 2, "name": "factory-hq", "active": False, "folder": ""},
    ],
    "tabs": [
        {"id": "tb-1", "index": 1, "name": "shell", "active": True},
    ],
    "agents": [
        {"terminal": "term-build", "name": "build-1", "title": "agy", "space": "dotfiles", "status": "idle"},
    ],
    "focused": {"space": "sp-1", "tab": "tb-1", "pane": "pn-1", "terminal": "term-build"},
    "mods": ["factory-hq", "factory-decisions", "factory-deployments", "voice-control"],
}


class _FakeVerdict:
    def __init__(self, answers: dict[str, object], *, ok: bool = True) -> None:
        self.answers = answers
        self.ok = ok
        self.latency_ms = 18.0
        self.model = "jev-1.13.0"
        self.meta = {"model": "jev-1.13.0", "latency_ms": 18.0}
        self.error = None if ok else "err"

    def __getitem__(self, key: str) -> object:
        return self.answers[key]


class _FakeJevClient:
    def __init__(self, answers_fn) -> None:
        self._answers_fn = answers_fn
        self.calls: list[tuple[str, dict]] = []

    def ask(self, state: str, questions: dict, schema_version: int = 1):
        self.calls.append((state, dict(questions)))
        ans = self._answers_fn(state, questions)
        return _FakeVerdict(ans)


def _flash_reply(obj: dict) -> dict:
    return {"choices": [{"message": {"content": json.dumps(obj)}}]}


class TestWorkflowRouting(unittest.TestCase):
    def test_deterministic_workflow_route_mode_and_prefixes(self) -> None:
        dec = voice_router.parse_deterministic_command("check what is failing", SAMPLE_CONTEXT, route_mode="workflow")
        self.assertEqual(dec["intent"], "workflow")
        self.assertEqual(dec["text"], "check what is failing")

        dec2 = voice_router.parse_deterministic_command("workflow: fix the broken release", SAMPLE_CONTEXT, route_mode="auto")
        self.assertEqual(dec2["intent"], "workflow")
        self.assertEqual(dec2["text"], "fix the broken release")

        dec3 = voice_router.parse_deterministic_command(
            "spawn a new factory in dotfiles to add dark mode",
            SAMPLE_CONTEXT,
            route_mode="auto",
        )
        self.assertEqual(dec3["intent"], "workflow")

        dec4 = voice_router.parse_deterministic_command(
            "switch to space 2 and then open lazygit",
            SAMPLE_CONTEXT,
            route_mode="auto",
        )
        self.assertEqual(dec4["intent"], "workflow")

    def test_preserves_single_step_ui_and_plain_dictation(self) -> None:
        cmd = voice_router.parse_deterministic_command("next tab", SAMPLE_CONTEXT, route_mode="auto")
        self.assertEqual(cmd["intent"], "command")
        self.assertEqual(cmd["command"], "tab.next")

        dict_dec = voice_router.parse_deterministic_command("run the unit tests please", SAMPLE_CONTEXT, route_mode="auto")
        self.assertEqual(dict_dec["intent"], "dictate")
        self.assertEqual(dict_dec["reason"], "fallback dictate in auto mode")

        explicit = voice_router.parse_deterministic_command("dictate spawn a new factory", SAMPLE_CONTEXT, route_mode="auto")
        self.assertEqual(explicit["intent"], "dictate")
        self.assertEqual(explicit["text"], "spawn a new factory")

        # Plain coding prompt without Factory/Herdr triggers stays fallback dictate in Auto mode (for Jev to decide)
        coding = voice_router.parse_deterministic_command(
            "fix the failing unit test in auth.py and then run pytest",
            SAMPLE_CONTEXT,
            route_mode="auto",
        )
        self.assertEqual(coding["intent"], "dictate")
        self.assertEqual(coding["reason"], "fallback dictate in auto mode")

    def test_jev_routes_multi_step_workflow_intent(self) -> None:
        def _ans(_state, _qs):
            return {
                "is_ui_command": jg.Noul(0.05),
                "is_agent_interrupt": jg.Noul(0.02),
                "is_dictation_to_agent": jg.Noul(0.08),
                "is_multi_step_workflow": jg.Noul(0.94),
                "is_explicit_destructive_intent": jg.Noul(0.05),
                "ui_command": jg.Choice("space.next", {"space.next": 0.5}, 0.5),
                "direction": jg.Choice("left", {"left": 0.5}, 0.5),
                "split_direction": jg.Choice("right", {"right": 0.5}, 0.5),
                "terminal_tool": jg.Choice("lazygit", {"lazygit": 0.5}, 0.5),
                "scroll_action": jg.Choice("down", {"down": 0.5}, 0.5),
                "names_specific_agent": jg.Noul(0.1),
                "target_agent": jg.Choice("term-build", {"term-build": 0.5}, 0.5),
            }

        client = _FakeJevClient(_ans)
        dec = voice_router.route_text_with_jev(
            "check why the build failed and handle it",
            SAMPLE_CONTEXT,
            route_mode="auto",
            jev_client=client,
        )
        self.assertIsNotNone(dec)
        self.assertEqual(dec["intent"], "workflow")
        self.assertEqual(dec["router"], "jev")

    def test_gemini_transcribe_supports_workflow_intent_and_mode(self) -> None:
        seen_prompts: list[str] = []

        def _fake_post(_url, payload, _headers):
            seen_prompts.append(payload["contents"][0]["parts"][0]["text"])
            return {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "transcript": "spawn a new factory in dotfiles for dark mode",
                                            "intent": "workflow",
                                            "command": None,
                                            "args": {},
                                            "terminal": None,
                                            "text": "spawn a new factory in dotfiles for dark mode",
                                            "reason": "multi-stage factory spawn",
                                        }
                                    )
                                }
                            ]
                        }
                    }
                ]
            }

        dec = voice_router.transcribe_and_route_gemini(
            b"RIFF\x00\x00\x00\x00WAVE",
            SAMPLE_CONTEXT,
            api_key="test-gem-key",
            route_mode="auto",
            http_post=_fake_post,
        )
        self.assertEqual(dec["intent"], "workflow")
        self.assertIn('"workflow"', seen_prompts[0])
        self.assertIn("route_mode=='workflow'", seen_prompts[0])


class TestWorkflowValidationAndJevGating(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.tmpdir.name) / "my-app"
        (self.repo_dir / ".git").mkdir(parents=True)
        self.ctx = {
            **SAMPLE_CONTEXT,
            "spaces": [{"id": "sp-1", "index": 1, "name": "my-app", "active": True, "folder": str(self.repo_dir)}],
        }

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_validate_blocks_unallowlisted_and_injection(self) -> None:
        ok, _, err = voice_workflow.validate_workflow_action({"action": "bash.exec", "args": {"cmd": "rm -rf /"}}, self.ctx)
        self.assertFalse(ok)
        self.assertIn("Unsupported", err)

        ok, _, _ = voice_workflow.validate_workflow_action(
            {"action": "herdr.do", "args": {"command": "terminal.open", "args": {"argv": ["rm", "-rf", "/"]}}},
            self.ctx,
        )
        self.assertFalse(ok)

        ok, _, _ = voice_workflow.validate_workflow_action(
            {"action": "factory.spawn", "args": {"repo": "--evil", "new_title": "test"}},
            self.ctx,
        )
        self.assertFalse(ok)

        ok, _, _ = voice_workflow.validate_workflow_action(
            {"action": "factory.decide", "args": {"target": "alert;rm", "option": "1"}},
            self.ctx,
        )
        self.assertFalse(ok)

        # Leading-dash flag injection rejected across token/terminal/option/remote-repo fields
        for bad_step in (
            {"action": "factory.decide", "args": {"target": "--list", "option": "1"}},
            {"action": "factory.decide", "args": {"target": "alert-1", "option": "--force"}},
            {"action": "factory.release", "args": {"subcommand": "deploy", "release": "--help"}},
            {"action": "factory.spawn", "args": {"repo": "my-app", "issue": "--worktree-dir=/tmp"}},
            {"action": "factory.spawn", "args": {"repo": "/tmp/a;rm -rf /", "new_title": "x", "on": "bay-claw"}},
            {"action": "factory.spawn", "args": {"repo": "../etc/passwd", "new_title": "x", "on": "bay-claw"}},
            {"action": "observe.terminal", "args": {"terminal": "--json"}},
            {"action": "terminal.send", "args": {"terminal": "-f", "text": "hello"}},
            {"action": "herdr.do", "args": {"command": "terminal.open", "args": {"argv": ["lazygit", "--use-config-file=/tmp/x"]}}},
        ):
            ok, _, _ = voice_workflow.validate_workflow_action(bad_step, self.ctx)
            self.assertFalse(ok, f"Expected rejection for {bad_step}")

    def test_validate_resolves_local_repo_for_factory_spawn(self) -> None:
        ok, step, err = voice_workflow.validate_workflow_action(
            {
                "action": "factory.spawn",
                "args": {
                    "repo": "my-app",
                    "new_title": "Add health check endpoint",
                    "note": "Include unit tests",
                    "priority": 1,
                    "mode": "pr",
                    "lanes": "2",
                },
                "reason": "Spawn factory for feature",
            },
            self.ctx,
        )
        self.assertTrue(ok, err)
        self.assertIsNotNone(step)
        self.assertEqual(step["args"]["repo"], str(self.repo_dir.resolve()))
        self.assertEqual(step["args"]["new_title"], "Add health check endpoint")
        self.assertEqual(step["args"]["priority"], 1)
        self.assertEqual(step["args"]["mode"], "pr")

    def test_smart_jev_gating_rules(self) -> None:
        # 1. Read-only observe -> auto_safe without calling Jev
        called = False

        def _fail_jev(_s, _q):
            nonlocal called
            called = True
            return {}

        res_obs = voice_workflow.evaluate_step_with_jev(
            "check factory",
            {"action": "observe.factory", "args": {}},
            jev_client=_FakeJevClient(_fail_jev),
        )
        self.assertFalse(res_obs["needs_confirm"])
        self.assertEqual(res_obs["gate"], "auto_safe")
        self.assertFalse(called)

        # 2. Always-confirm high-impact (factory.decide, release deploy) when confirm_destructive=True
        res_dec = voice_workflow.evaluate_step_with_jev(
            "approve alert-1",
            {"action": "factory.decide", "args": {"target": "alert-1", "option": "1"}},
            confirm_destructive=True,
            jev_client=_FakeJevClient(_fail_jev),
        )
        self.assertTrue(res_dec["needs_confirm"])
        self.assertEqual(res_dec["gate"], "always_confirm")

        res_dep = voice_workflow.evaluate_step_with_jev(
            "deploy release rel-9",
            {"action": "factory.release", "args": {"subcommand": "deploy", "release": "rel-9"}},
            confirm_destructive=True,
            jev_client=_FakeJevClient(_fail_jev),
        )
        self.assertTrue(res_dep["needs_confirm"])
        self.assertEqual(res_dep["gate"], "always_confirm")

        # 3. factory.spawn with Jev explicit=True, risk=False -> auto_allow
        jev_allow = _FakeJevClient(
            lambda _s, _q: {
                "is_explicitly_requested": jg.Noul(0.95),
                "is_ambiguous_or_risky": jg.Noul(0.06),
            }
        )
        res_spawn_ok = voice_workflow.evaluate_step_with_jev(
            "spawn factory in my-app to add health check",
            {"action": "factory.spawn", "args": {"repo": str(self.repo_dir), "new_title": "Add health check"}},
            confirm_destructive=True,
            jev_client=jev_allow,
        )
        self.assertFalse(res_spawn_ok["needs_confirm"])
        self.assertEqual(res_spawn_ok["gate"], "jev_auto_allow")

        # 4. factory.spawn with Jev risk=True -> jev_risk_confirm
        jev_risk = _FakeJevClient(
            lambda _s, _q: {
                "is_explicitly_requested": jg.Noul(0.60),
                "is_ambiguous_or_risky": jg.Noul(0.88),
            }
        )
        res_spawn_risk = voice_workflow.evaluate_step_with_jev(
            "fix the thing",
            {"action": "factory.spawn", "args": {"repo": str(self.repo_dir), "new_title": "Fix thing"}},
            confirm_destructive=True,
            jev_client=jev_risk,
        )
        self.assertTrue(res_spawn_risk["needs_confirm"])
        self.assertEqual(res_spawn_risk["gate"], "jev_risk_confirm")


class TestFlashPlannerAndLoop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repo_dir = Path(self.tmpdir.name) / "my-app"
        (self.repo_dir / ".git").mkdir(parents=True)
        self.ctx = {
            **SAMPLE_CONTEXT,
            "spaces": [{"id": "sp-1", "index": 1, "name": "my-app", "active": True, "folder": str(self.repo_dir)}],
        }
        self.cfg = dict(voice_worker.DEFAULT_CONFIG)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_flash_headers_and_400_reasoning_effort_retry(self) -> None:
        seen: list[tuple[str, dict, dict]] = []

        def _post(url: str, body: dict, headers: dict) -> dict:
            seen.append((url, dict(body), dict(headers)))
            if len(seen) == 1:
                raise RuntimeError("HTTP 400: unsupported field reasoning_effort")
            return _flash_reply({"action": "done", "args": {"summary": "All good"}})

        parsed, provider = voice_workflow.call_flash_workflow_step(
            run_id="wf_test1",
            goal="check status",
            context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            steps_history=[],
            user_answers=[],
            known_repos={"my app": str(self.repo_dir)},
            remaining_steps=8,
            http_post=_post,
        )
        self.assertEqual(parsed["action"], "done")
        self.assertEqual(provider, "opencode-go/deepseek-v4.1-flash")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][2]["User-Agent"], "opencode/1.0")
        self.assertEqual(seen[0][2]["x-opencode-session"], "voice-wf-wf_test1")
        self.assertEqual(seen[0][1].get("reasoning_effort"), "none")
        self.assertNotIn("reasoning_effort", seen[1][1])

    def test_multi_stage_observe_spawn_done_loop(self) -> None:
        responses = iter(
            [
                _flash_reply(
                    {
                        "action": "observe.factory",
                        "args": {"include_beads": False},
                        "reason": "Inspect active lanes and repos",
                        "plan_hint": ["Inspect Factory", "Spawn fix lane"],
                    }
                ),
                _flash_reply(
                    {
                        "action": "factory.spawn",
                        "args": {
                            "repo": "my-app",
                            "new_title": "Fix login bug",
                            "note": "Investigate token refresh",
                        },
                        "reason": "Spawn a factory lane for login bug",
                    }
                ),
                _flash_reply(
                    {
                        "action": "done",
                        "args": {"summary": "Spawned factory lane for Fix login bug", "tts": "Factory spawned"},
                    }
                ),
            ]
        )
        executed: list[dict] = []

        def _exec(step: dict):
            executed.append(step)
            if step["action"] == "observe.factory":
                return True, '{"lanes": [], "releases": []}', {"factory_snapshot": {"lanes": []}}
            return True, "Spawned lane my-app-123", {}

        jev_allow = _FakeJevClient(
            lambda _s, _q: {
                "is_explicitly_requested": jg.Noul(0.96),
                "is_ambiguous_or_risky": jg.Noul(0.04),
            }
        )
        wf = voice_workflow.create_workflow_state("fix login bug in my-app")
        out = voice_workflow.run_workflow_loop(
            wf,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            http_post=lambda _u, _b, _h: next(responses),
            jev_client=jev_allow,
            executor_fn=_exec,
        )
        self.assertEqual(out["status"], "completed")
        self.assertEqual(len(out["steps"]), 2)
        self.assertEqual([s["action"] for s in executed], ["observe.factory", "factory.spawn"])
        self.assertEqual(out["steps"][1]["jev"]["gate"], "jev_auto_allow")
        self.assertEqual(out["plan_hint"], ["Inspect Factory", "Spawn fix lane"])

    def test_pause_on_confirm_and_resume(self) -> None:
        responses = iter(
            [
                _flash_reply(
                    {
                        "action": "factory.decide",
                        "args": {"target": "alert-7", "option": "1"},
                        "reason": "Approve deployment alert-7",
                    }
                ),
                _flash_reply({"action": "done", "args": {"summary": "Approved alert-7"}}),
            ]
        )
        executed: list[dict] = []

        def _exec(step: dict):
            executed.append(step)
            return True, '{"ok": true}', {}

        wf = voice_workflow.create_workflow_state("approve alert-7")
        paused = voice_workflow.run_workflow_loop(
            wf,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            http_post=lambda _u, _b, _h: next(responses),
            executor_fn=_exec,
        )
        self.assertEqual(paused["status"], "confirming")
        self.assertEqual(len(executed), 0)
        self.assertIsNotNone(paused["pending_step"])

        resumed = voice_workflow.run_workflow_loop(
            paused,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            http_post=lambda _u, _b, _h: next(responses),
            executor_fn=_exec,
            approved_pending_step=True,
        )
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(len(executed), 1)
        self.assertEqual(executed[0]["action"], "factory.decide")

    def test_ask_user_and_resume_with_answer(self) -> None:
        seen_answers: list[list[dict]] = []
        step_num = 0

        def _post(_u, body, _h):
            nonlocal step_num
            step_num += 1
            payload = json.loads(body["messages"][1]["content"])
            seen_answers.append(payload["user_answers"])
            if step_num == 1:
                return _flash_reply(
                    {
                        "action": "ask_user",
                        "args": {"question": "Which repository should I spawn the factory in?", "options": ["my-app", "dotfiles"]},
                    }
                )
            return _flash_reply({"action": "done", "args": {"summary": "Got repo answer my-app"}})

        wf = voice_workflow.create_workflow_state("build a new feature")
        paused = voice_workflow.run_workflow_loop(
            wf,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            http_post=_post,
        )
        self.assertEqual(paused["status"], "awaiting_answer")
        self.assertEqual(paused["question_options"], ["my-app", "dotfiles"])

        paused["user_answers"].append({"question": paused["question"], "answer": "my-app"})
        resumed = voice_workflow.run_workflow_loop(
            paused,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            http_post=_post,
        )
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(seen_answers[1][0]["answer"], "my-app")

    def test_cancel_event_stops_workflow(self) -> None:
        ev = threading.Event()
        ev.set()
        wf = voice_workflow.create_workflow_state("spawn factory in my-app")
        out = voice_workflow.run_workflow_loop(
            wf,
            cfg=self.cfg,
            initial_context=self.ctx,
            target_info={"terminal": "term-build", "label": "my-app"},
            collect_context_fn=lambda: self.ctx,
            cancel_event=ev,
        )
        self.assertEqual(out["status"], "cancelled")


class TestWorkerWorkflowIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.patchers = [
            mock.patch.object(voice_worker, "CONFIG_DIR", root / "cfg"),
            mock.patch.object(voice_worker, "CONFIG_PATH", root / "cfg" / "config.json"),
            mock.patch.object(voice_worker, "STATE_DIR", root / "state"),
            mock.patch.object(voice_worker, "STATE_PATH", root / "state" / "state.json"),
            mock.patch.object(voice_worker, "COMMANDS_PATH", root / "state" / "commands.jsonl"),
            mock.patch.object(voice_worker, "SKIP_PATH", root / "state" / "skip"),
            mock.patch.object(voice_worker, "LOCK_PATH", root / "state" / "worker.lock"),
            mock.patch.object(voice_worker, "DATA_DIR", root / "data"),
            mock.patch.object(voice_worker, "collect_context", return_value=SAMPLE_CONTEXT),
            mock.patch.object(voice_worker, "is_worker_lock_held", return_value=False),
            mock.patch.object(voice_worker, "_speak_oneshot"),
        ]
        for p in self.patchers:
            p.start()

    def tearDown(self) -> None:
        for p in reversed(self.patchers):
            p.stop()
        self.tmpdir.cleanup()

    def test_oneshot_workflow_confirm_and_clear(self) -> None:
        def _fake_loop(wf, *, approved_pending_step=False, on_update=None, **_kwargs):
            if not approved_pending_step:
                step = {"action": "factory.decide", "args": {"target": "alert-5", "option": "1"}, "reason": "approve"}
                wf["steps"] = [
                    {
                        "index": 1,
                        "action": "factory.decide",
                        "args": step["args"],
                        "summary": "decide alert-5 option 1",
                        "status": "confirming",
                        "jev": {"gate": "always_confirm"},
                        "output": "",
                    }
                ]
                wf["step_index"] = 1
                wf["status"] = "confirming"
                wf["pending_step"] = step
                wf["provider"] = "opencode-go/deepseek-v4.1-flash"
                if on_update:
                    on_update(wf)
                return wf
            wf["status"] = "completed"
            wf["pending_step"] = None
            wf["steps"][0]["status"] = "done"
            wf["steps"][0]["output"] = "approved"
            wf["summary"] = "Approved alert-5"
            if on_update:
                on_update(wf)
            return wf

        with mock.patch.object(voice_workflow, "run_workflow_loop", side_effect=_fake_loop):
            res = voice_worker.run_text_oneshot("approve the alert alert-5")
            self.assertTrue(res["ok"])
            self.assertTrue(res["needs_confirm"])
            self.assertEqual(res["pending_confirm"]["intent"], "workflow_step")

            rc = voice_worker.handle_ctl("confirm", "{}")
            self.assertEqual(rc, 0)
            st = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(st["workflow"]["status"], "completed")
            self.assertIsNone(st["pending_confirm"])

            rc2 = voice_worker.handle_ctl("clear_workflow", "{}")
            self.assertEqual(rc2, 0)
            st2 = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertIsNone(st2["workflow"])

    def test_oneshot_workflow_ask_user_answer_and_abort(self) -> None:
        def _fake_loop(wf, *, on_update=None, **_kwargs):
            if not wf.get("user_answers"):
                wf["status"] = "awaiting_answer"
                wf["question"] = "Which repo?"
                wf["question_options"] = ["dotfiles", "kube-lvl47"]
                if on_update:
                    on_update(wf)
                return wf
            wf["status"] = "completed"
            wf["summary"] = f"Used {wf['user_answers'][0]['answer']}"
            if on_update:
                on_update(wf)
            return wf

        with mock.patch.object(voice_workflow, "run_workflow_loop", side_effect=_fake_loop):
            res = voice_worker.run_text_oneshot("workflow: build feature X")
            self.assertTrue(res["awaiting_answer"])
            self.assertEqual(res["question"], "Which repo?")

            rc = voice_worker.handle_ctl("answer_workflow", json.dumps({"answer": "dotfiles"}))
            self.assertEqual(rc, 0)
            st = json.loads(voice_worker.STATE_PATH.read_text(encoding="utf-8"))
            self.assertEqual(st["workflow"]["status"], "completed")
            self.assertEqual(st["workflow"]["summary"], "Used dotfiles")

            # Calling answer_workflow again when not awaiting_answer fails cleanly instead of dictating
            rc_extra = voice_worker.handle_ctl("answer_workflow", json.dumps({"answer": "stray"}))
            self.assertEqual(rc_extra, 1)

    def test_worker_thread_runs_workflow_and_handles_voice_answer(self) -> None:
        done_ev = threading.Event()

        def _fake_loop(wf, *, on_update=None, **_kwargs):
            if not wf.get("user_answers"):
                wf["status"] = "awaiting_answer"
                wf["question"] = "Target repo?"
                wf["question_options"] = ["dotfiles"]
                if on_update:
                    on_update(wf)
                done_ev.set()
                return wf
            wf["status"] = "completed"
            wf["summary"] = f"Spawned in {wf['user_answers'][0]['answer']}"
            if on_update:
                on_update(wf)
            done_ev.set()
            return wf

        with mock.patch.object(voice_workflow, "run_workflow_loop", side_effect=_fake_loop):
            worker = voice_worker.VoiceWorker()
            worker._handle_command({"action": "run_text", "payload": {"text": "workflow: fix bug"}})
            self.assertTrue(done_ev.wait(timeout=3.0))
            if worker._workflow_thread:
                worker._workflow_thread.join(timeout=2.0)
            self.assertEqual(worker.state["phase"], "awaiting_answer")

            done_ev.clear()
            worker._handle_command({"action": "run_text", "payload": {"text": "dotfiles"}})
            self.assertTrue(done_ev.wait(timeout=3.0))
            if worker._workflow_thread:
                worker._workflow_thread.join(timeout=2.0)
            self.assertEqual(worker.state["workflow"]["status"], "completed")
            self.assertEqual(worker.state["workflow"]["summary"], "Spawned in dotfiles")


if __name__ == "__main__":
    unittest.main()
