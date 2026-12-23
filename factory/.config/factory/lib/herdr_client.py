"""Python 3.10+ stdlib facade over Herdr TUI and Herdr App backends."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Callable

from .herdr_backends import (
    HerdrAppBackend,
    HerdrBackend,
    HerdrError,
    HerdrTuiBackend,
    detect_herdr_backend,
    find_tui_socket,
    run_cli,
    unwrap_result,
)

__all__ = [
    "HerdrAppBackend",
    "HerdrBackend",
    "HerdrClient",
    "HerdrError",
    "HerdrTuiBackend",
    "detect_herdr_backend",
]


def _flag_value(args: list[str], flag: str) -> str | None:
    for idx, token in enumerate(args):
        if token == flag and idx + 1 < len(args):
            return args[idx + 1]
    return None


class HerdrClient:
    """Facade wrapping a Herdr backend (`tui` or `app`) with unified dry-run support."""

    def __init__(
        self,
        binary: str = "herdr",
        socket_path: str | None = None,
        dry_run: bool = False,
        *,
        backend: str | None = None,
        app_binary: str = "herdr-app",
        hc_binary: str = "hc",
        machine: str | None = None,
    ) -> None:
        self.binary = binary
        self.socket_path = socket_path
        self.dry_run = dry_run
        self.app_binary = app_binary
        self.hc_binary = hc_binary
        self.machine = machine.strip() if isinstance(machine, str) and machine.strip() else None
        self._dry_seq = 0

        if backend is None and type(self)._run is not HerdrClient._run:
            resolved_backend = "tui"
        else:
            resolved_backend = detect_herdr_backend(
                backend=backend,
                socket_path=socket_path,
                app_binary=app_binary,
                hc_binary=hc_binary,
            )

        if resolved_backend == "app":
            self._backend: HerdrBackend = HerdrAppBackend(
                app_binary=app_binary,
                hc_binary=hc_binary,
                machine=self.machine,
            )
        else:
            self._backend = HerdrTuiBackend(
                binary=binary,
                socket_path=socket_path,
                run_fn=self._run,
            )
        self.backend_name: str = self._backend.name

    @property
    def backend(self) -> HerdrBackend:
        return self._backend

    def _next_dry_seq(self) -> int:
        self._dry_seq += 1
        return self._dry_seq

    def _unwrap_result(self, payload: dict[str, Any]) -> dict[str, Any]:
        return unwrap_result(payload)

    def _dry_run_response(self, args: list[str]) -> dict[str, Any]:
        cmd = tuple(args[:2])
        if cmd == ("workspace", "list"):
            return {
                "id": "dry:workspace:list",
                "result": {
                    "type": "workspace_list",
                    "workspaces": [
                        {
                            "workspace_id": "w1",
                            "number": 1,
                            "label": "factory-dry-run",
                            "focused": True,
                            "pane_count": 1,
                            "tab_count": 1,
                            "active_tab_id": "w1:t1",
                            "agent_status": "idle",
                        }
                    ],
                },
            }
        if cmd == ("workspace", "create"):
            seq = self._next_dry_seq()
            ws_id = f"w{seq}"
            tab_id = f"{ws_id}:t1"
            pane_id = f"{ws_id}:p1"
            label = _flag_value(args, "--label") or f"workspace-{seq}"
            cwd = _flag_value(args, "--cwd")
            focus = "--focus" in args
            return {
                "id": "dry:workspace:create",
                "result": {
                    "type": "workspace_created",
                    "workspace": {
                        "workspace_id": ws_id,
                        "number": seq,
                        "label": label,
                        "focused": focus,
                        "pane_count": 1,
                        "tab_count": 1,
                        "active_tab_id": tab_id,
                        "agent_status": "idle",
                    },
                    "tab": {
                        "tab_id": tab_id,
                        "workspace_id": ws_id,
                        "number": 1,
                        "label": label,
                        "focused": focus,
                        "pane_count": 1,
                        "agent_status": "idle",
                    },
                    "root_pane": {
                        "pane_id": pane_id,
                        "terminal_id": f"term-{seq}",
                        "workspace_id": ws_id,
                        "tab_id": tab_id,
                        "focused": focus,
                        "agent_status": "idle",
                        "cwd": cwd,
                        "revision": 1,
                    },
                },
            }
        if cmd == ("workspace", "focus"):
            ws_id = args[2] if len(args) > 2 else "w1"
            return {
                "id": "dry:workspace:focus",
                "result": {
                    "type": "workspace_focused",
                    "workspace_id": ws_id,
                },
            }
        if cmd == ("workspace", "close"):
            workspace_id = args[2] if len(args) > 2 else "w1"
            return {
                "id": "dry:workspace:close",
                "result": {
                    "type": "empty",
                    "workspace_id": workspace_id,
                },
            }
        if cmd in (("worktree", "create"), ("worktree", "open")):
            seq = self._next_dry_seq()
            ws_id = f"w{seq}"
            tab_id = f"{ws_id}:t1"
            pane_id = f"{ws_id}:p1"
            branch = _flag_value(args, "--branch") or f"branch-{seq}"
            cwd = _flag_value(args, "--cwd")
            label = _flag_value(args, "--label") or branch
            path = _flag_value(args, "--path") or (
                f"{cwd.rstrip('/')}-worktrees/{branch}" if cwd else f"/tmp/worktrees/{branch}"
            )
            focus = "--focus" in args
            return {
                "id": f"dry:worktree:{cmd[1]}",
                "result": {
                    "type": "worktree_opened" if cmd[1] == "open" else "worktree_created",
                    "workspace": {
                        "workspace_id": ws_id,
                        "number": seq,
                        "label": label,
                        "focused": focus,
                        "pane_count": 1,
                        "tab_count": 1,
                        "active_tab_id": tab_id,
                        "agent_status": "idle",
                    },
                    "tab": {
                        "tab_id": tab_id,
                        "workspace_id": ws_id,
                        "number": 1,
                        "label": label,
                        "focused": focus,
                        "pane_count": 1,
                        "agent_status": "idle",
                    },
                    "root_pane": {
                        "pane_id": pane_id,
                        "terminal_id": f"term-{seq}",
                        "workspace_id": ws_id,
                        "tab_id": tab_id,
                        "focused": focus,
                        "agent_status": "idle",
                        "cwd": path,
                        "revision": 1,
                    },
                    "worktree": {
                        "path": path,
                        "branch": branch,
                        "label": label,
                        "is_bare": False,
                        "is_detached": False,
                        "is_prunable": False,
                        "is_linked_worktree": True,
                        "open_workspace_id": ws_id,
                    },
                },
            }
        if cmd == ("workspace", "report-metadata"):
            ws_id = args[2] if len(args) > 2 else "w1"
            return {
                "id": "dry:workspace:report-metadata",
                "result": {"type": "workspace_metadata_reported", "workspace_id": ws_id},
            }
        if cmd == ("pane", "split"):
            seq = self._next_dry_seq()
            source_pane = args[2] if len(args) > 2 and not args[2].startswith("-") else "w1:p1"
            ws_id = source_pane.split(":", 1)[0] if ":" in source_pane else "w1"
            pane_id = f"{ws_id}:p{seq + 1}"
            cwd = _flag_value(args, "--cwd")
            focus = "--focus" in args
            return {
                "id": "dry:pane:split",
                "result": {
                    "type": "pane_info",
                    "pane": {
                        "pane_id": pane_id,
                        "terminal_id": f"term-{seq + 1}",
                        "workspace_id": ws_id,
                        "tab_id": f"{ws_id}:t1",
                        "focused": focus,
                        "agent_status": "idle",
                        "cwd": cwd,
                        "revision": 1,
                    },
                },
            }
        if cmd == ("pane", "run"):
            pane_id = args[2] if len(args) > 2 else "w1:p2"
            command = " ".join(args[3:]) if len(args) > 3 else ""
            return {
                "id": "dry:pane:run",
                "result": {
                    "type": "pane_ran",
                    "pane_id": pane_id,
                    "command": command,
                },
            }
        if cmd == ("pane", "close"):
            pane_id = args[2] if len(args) > 2 else "w1:p2"
            return {
                "id": "dry:pane:close",
                "result": {
                    "type": "pane_closed",
                    "pane_id": pane_id,
                },
            }
        if cmd == ("pane", "list"):
            return {
                "id": "dry:pane:list",
                "result": {
                    "type": "pane_list",
                    "panes": [],
                },
            }
        if cmd == ("agent", "list"):
            return {
                "id": "dry:agent:list",
                "result": {
                    "type": "agent_list",
                    "agents": [],
                },
            }
        if cmd == ("agent", "get"):
            target = args[2] if len(args) > 2 else "w1:p1"
            ws_id = target.split(":", 1)[0] if ":" in target else "w1"
            pane_id = target if ":" in target else "w1:p1"
            return {
                "id": "dry:agent:get",
                "result": {
                    "type": "agent_info",
                    "agent": {
                        "name": target,
                        "pane_id": pane_id,
                        "workspace_id": ws_id,
                        "tab_id": f"{ws_id}:t1",
                        "terminal_id": "term-1",
                        "agent": "pi",
                        "agent_status": "idle",
                        "focused": False,
                        "interactive_ready": True,
                        "launch_pending": False,
                        "revision": 1,
                    },
                },
            }
        if cmd == ("agent", "start"):
            name = args[2] if len(args) > 2 else "agent"
            kind = _flag_value(args, "--kind") or "pi"
            pane_id = _flag_value(args, "--pane") or "w1:p1"
            ws_id = pane_id.split(":", 1)[0] if ":" in pane_id else "w1"
            extra_args: list[str] = []
            if "--" in args:
                extra_args = args[args.index("--") + 1 :]
            return {
                "id": "dry:agent:start",
                "result": {
                    "type": "agent_started",
                    "agent": {
                        "name": name,
                        "pane_id": pane_id,
                        "workspace_id": ws_id,
                        "tab_id": f"{ws_id}:t1",
                        "terminal_id": "term-1",
                        "agent": kind,
                        "agent_status": "idle",
                        "focused": False,
                        "interactive_ready": True,
                        "launch_pending": False,
                        "revision": 1,
                    },
                    "argv": [kind, *extra_args],
                },
            }
        if cmd == ("agent", "prompt"):
            target = args[2] if len(args) > 2 else "w1:p1"
            ws_id = target.split(":", 1)[0] if ":" in target else "w1"
            pane_id = target if ":" in target else "w1:p1"
            wait = "--wait" in args
            return {
                "id": "dry:agent:prompt",
                "result": {
                    "type": "agent_prompted",
                    "agent": {
                        "name": target,
                        "pane_id": pane_id,
                        "workspace_id": ws_id,
                        "tab_id": f"{ws_id}:t1",
                        "terminal_id": "term-1",
                        "agent": "pi",
                        "agent_status": "idle" if wait else "working",
                        "focused": False,
                        "interactive_ready": True,
                        "launch_pending": False,
                        "revision": 1,
                    },
                },
            }
        if cmd == ("agent", "read"):
            target = args[2] if len(args) > 2 else "w1:p1"
            source = (_flag_value(args, "--source") or "recent-unwrapped").replace("-", "_")
            ws_id = target.split(":", 1)[0] if ":" in target else "w1"
            pane_id = target if ":" in target else "w1:p1"
            return {
                "id": "dry:agent:read",
                "result": {
                    "type": "pane_read",
                    "read": {
                        "pane_id": pane_id,
                        "workspace_id": ws_id,
                        "tab_id": f"{ws_id}:t1",
                        "source": source,
                        "format": "text",
                        "text": f"[dry-run] {target} output",
                        "revision": 1,
                        "truncated": False,
                    },
                },
            }
        if cmd == ("notification", "show"):
            return {
                "id": "dry:notification:show",
                "result": {
                    "type": "notification_show",
                    "shown": True,
                    "reason": None,
                },
            }
        return {
            "id": "dry:generic",
            "result": {
                "type": "empty",
                "args": list(args),
            },
        }

    def _run(self, args: list[str], timeout: float | None = 30.0) -> dict[str, Any]:
        """Run a herdr TUI CLI command and return parsed JSON output or raw stdout."""
        if self.dry_run:
            return self._dry_run_response(args)
        parsed = run_cli([self.binary, *args], timeout=timeout, parse_json=True)
        if isinstance(parsed, dict):
            return parsed
        return {"raw": json.dumps(parsed)}

    def is_inside_herdr(self) -> bool:
        """Return True when running inside a Herdr-managed pane or terminal."""
        return self._backend.is_inside_herdr()

    def can_read_agents(self) -> bool:
        """Return True if this client can reach a local Herdr server to list agents."""
        if self.dry_run:
            return True
        fn = getattr(self._backend, "can_read_agents", None)
        if callable(fn):
            return bool(fn())
        return self.is_inside_herdr()

    def workspace_list(self) -> list[dict[str, Any]]:
        """List active Herdr workspaces."""
        if self.dry_run:
            result = unwrap_result(self._dry_run_response(["workspace", "list"]))
            workspaces = result.get("workspaces", [])
            return list(workspaces) if isinstance(workspaces, list) else []
        return self._backend.workspace_list()

    def workspace_create(
        self,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        """Create a Herdr workspace with label `name`."""
        if self.dry_run:
            args = ["workspace", "create", "--label", name]
            if cwd is not None:
                args.extend(["--cwd", cwd])
            args.append("--focus" if focus else "--no-focus")
            return unwrap_result(self._dry_run_response(args))
        return self._backend.workspace_create(name, cwd=cwd, focus=focus)

    def workspace_focus(self, workspace_id: str) -> dict[str, Any]:
        """Focus an existing Herdr workspace by ID."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["workspace", "focus", workspace_id]))
        return self._backend.workspace_focus(workspace_id)

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        """Close a Herdr workspace by ID."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["workspace", "close", workspace_id]))
        return self._backend.workspace_close(workspace_id)

    def _socket_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        """Send one newline-delimited JSON request over Herdr's Unix socket (TUI backend)."""
        if isinstance(self._backend, HerdrTuiBackend):
            return self._backend._socket_request(method, params, timeout=timeout)
        return None

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        """Move a workspace to `insert_index` (0 = top of list)."""
        if self.dry_run:
            return True
        return self._backend.workspace_move(workspace_id, insert_index=insert_index)

    def workspace_report_metadata(
        self,
        workspace_id: str,
        *,
        source: str = "factory-ctl",
        tokens: dict[str, str] | None = None,
        clear_tokens: list[str] | None = None,
        ttl_ms: int | None = None,
    ) -> dict[str, Any]:
        """Report display-only sidebar metadata tokens for a Herdr workspace."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["workspace", "report-metadata", workspace_id]))
        return self._backend.workspace_report_metadata(
            workspace_id,
            source=source,
            tokens=tokens,
            clear_tokens=clear_tokens,
            ttl_ms=ttl_ms,
        )

    def worktree_create(
        self,
        cwd: str,
        branch: str,
        base: str | None = None,
        label: str | None = None,
        path: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        """Create and open a Git worktree workspace in Herdr."""
        if self.dry_run:
            args = ["worktree", "create", "--cwd", cwd, "--branch", branch]
            if base is not None:
                args.extend(["--base", base])
            if label is not None:
                args.extend(["--label", label])
            if path is not None:
                args.extend(["--path", path])
            args.append("--focus" if focus else "--no-focus")
            return unwrap_result(self._dry_run_response(args))
        return self._backend.worktree_create(
            cwd=cwd,
            branch=branch,
            base=base,
            label=label,
            path=path,
            focus=focus,
            trust_repository=trust_repository,
        )

    def worktree_open(
        self,
        cwd: str,
        path: str | None = None,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        """Open an existing Git worktree workspace in Herdr."""
        if path is None and branch is None:
            raise ValueError("worktree_open requires either path or branch")
        if self.dry_run:
            args = ["worktree", "open", "--cwd", cwd]
            if path is not None:
                args.extend(["--path", path])
            elif branch is not None:
                args.extend(["--branch", branch])
            if label is not None:
                args.extend(["--label", label])
            args.append("--focus" if focus else "--no-focus")
            return unwrap_result(self._dry_run_response(args))
        return self._backend.worktree_open(
            cwd=cwd,
            path=path,
            branch=branch,
            label=label,
            focus=focus,
            trust_repository=trust_repository,
        )

    def pane_split(
        self,
        pane_id: str,
        direction: str = "right",
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        """Split an existing Herdr pane (`right` or `down`)."""
        if direction not in ("right", "down"):
            raise ValueError(f"Unsupported split direction: {direction!r}")
        if self.dry_run:
            args = ["pane", "split", pane_id, "--direction", direction]
            if cwd is not None:
                args.extend(["--cwd", cwd])
            args.append("--focus" if focus else "--no-focus")
            return unwrap_result(self._dry_run_response(args))
        return self._backend.pane_split(pane_id, direction=direction, cwd=cwd, focus=focus)

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        """Run a shell command inside an existing Herdr pane."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["pane", "run", pane_id, command]))
        return self._backend.pane_run(pane_id, command)

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        """Close an existing Herdr pane."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["pane", "close", pane_id]))
        return self._backend.pane_close(pane_id)

    def pane_is_shell(self, pane_id: str) -> bool:
        """Return True if the pane currently hosts an interactive shell."""
        if self.dry_run:
            return False
        return self._backend.pane_is_shell(pane_id)

    def pane_set_label(self, pane_id: str, key: str, value: str) -> bool:
        """Set a metadata label on a pane's underlying terminal."""
        if self.dry_run:
            return False
        return self._backend.pane_set_label(pane_id, key, value)

    def stop_pane_agent(self, pane_id: str, timeout_s: float = 5.0) -> bool:
        """Stop an active foreground agent inside a pane without closing its shell."""
        if self.dry_run:
            return True
        return self._backend.stop_pane_agent(pane_id, timeout_s=timeout_s)

    def agy_bootstrap_status(
        self,
        target: str,
        *,
        require_model: bool = True,
        require_auto_mode: bool | None = None,
        expected_model: str | None = None,
    ) -> dict[str, Any]:
        """Return AGY cli-*.log bootstrap markers from the active backend."""
        default_ready = {
            "ready": True,
            "experiments_refreshed": True,
            "model_propagated": True,
            "propagated_model_label": None,
            "model_mismatch": False,
            "auto_mode": "not_requested",
            "ccpa_fallback": False,
            "model_resolution_errors": 0,
            "model_flag_failed": 0,
            "experiments_failed": False,
            "model_permanently_failed": False,
            "network_timeouts": 0,
            "log_readable": False,
            "shared_log": False,
        }
        if self.dry_run:
            return default_ready
        fn = getattr(self._backend, "agy_bootstrap_status", None)
        if not callable(fn):
            ready = self.is_agy_bootstrap_ready(
                target,
                require_model=require_model,
                expected_model=expected_model,
            )
            return {**default_ready, "ready": ready}
        if expected_model is not None:
            try:
                res = fn(
                    target,
                    require_model=require_model,
                    require_auto_mode=require_auto_mode,
                    expected_model=expected_model,
                )
            except TypeError:
                res = fn(target, require_model=require_model, require_auto_mode=require_auto_mode)
        else:
            res = fn(target, require_model=require_model, require_auto_mode=require_auto_mode)
        return dict(res) if isinstance(res, dict) else default_ready

    def is_agy_bootstrap_ready(
        self,
        target: str,
        *,
        require_model: bool = True,
        expected_model: str | None = None,
    ) -> bool:
        """Return True if an AGY pane's startup model and experiment bootstrap is complete."""
        if self.dry_run:
            return True
        fn = getattr(self._backend, "is_agy_bootstrap_ready", None)
        if not callable(fn):
            return True
        if expected_model is not None:
            try:
                return bool(fn(target, require_model=require_model, expected_model=expected_model))
            except TypeError:
                return bool(fn(target, require_model=require_model))
        return bool(fn(target, require_model=require_model))

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List Herdr panes, optionally filtered by workspace ID."""
        if self.dry_run:
            result = unwrap_result(self._dry_run_response(["pane", "list"]))
            panes = result.get("panes", [])
            return list(panes) if isinstance(panes, list) else []
        return self._backend.pane_list(workspace_id=workspace_id)

    def agent_list(self) -> list[dict[str, Any]]:
        """List recognized Herdr agents."""
        if self.dry_run:
            result = unwrap_result(self._dry_run_response(["agent", "list"]))
            agents = result.get("agents", [])
            return list(agents) if isinstance(agents, list) else []
        return self._backend.agent_list()

    def agent_get(self, target: str) -> dict[str, Any]:
        """Get metadata and status for a target agent or pane ID."""
        if self.dry_run:
            result = unwrap_result(self._dry_run_response(["agent", "get", target]))
            agent = result.get("agent")
            return agent if isinstance(agent, dict) else result
        return self._backend.agent_get(target)

    def agent_start(
        self,
        name: str,
        kind: str,
        pane_id: str,
        args: list[str] | None = None,
        timeout_ms: int = 30000,
        busy_retries: int = 10,
        busy_delay_s: float = 0.4,
    ) -> dict[str, Any]:
        """Start an interactive agent inside an existing shell pane."""
        if self.dry_run:
            cmd = ["agent", "start", name, "--kind", kind, "--pane", pane_id]
            if args:
                cmd.extend(["--", *args])
            return unwrap_result(self._dry_run_response(cmd))
        return self._backend.agent_start(
            name=name,
            kind=kind,
            pane_id=pane_id,
            args=args,
            timeout_ms=timeout_ms,
            busy_retries=busy_retries,
            busy_delay_s=busy_delay_s,
        )

    def agent_prompt(
        self,
        target: str,
        text: str,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Submit a prompt to a running agent."""
        if self.dry_run:
            cmd = ["agent", "prompt", target, text]
            if wait:
                cmd.append("--wait")
            return unwrap_result(self._dry_run_response(cmd))
        return self._backend.agent_prompt(target, text, wait=wait, timeout_ms=timeout_ms)

    def agent_read(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> str:
        """Read terminal output text from an agent pane."""
        if self.dry_run:
            result = unwrap_result(
                self._dry_run_response(["agent", "read", target, "--source", source, "--lines", str(lines)])
            )
            read_obj = result.get("read")
            if isinstance(read_obj, dict) and isinstance(read_obj.get("text"), str):
                return read_obj["text"]
            return ""
        return self._backend.agent_read(target, source=source, lines=lines)

    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
        *,
        space_name: str | None = None,
        pane_id: str | None = None,
    ) -> dict[str, Any]:
        """Show a notification toast."""
        if self.dry_run:
            return unwrap_result(self._dry_run_response(["notification", "show", title]))
        if space_name is not None or pane_id is not None:
            try:
                return self._backend.notification_show(
                    title,
                    body=body,
                    sound=sound,
                    space_name=space_name,
                    pane_id=pane_id,
                )
            except TypeError:
                pass
        return self._backend.notification_show(title, body=body, sound=sound)

    def find_socket(self) -> Path | None:
        """Locate an active Herdr TUI Unix domain socket if present."""
        if isinstance(self._backend, HerdrTuiBackend):
            return self._backend.find_socket()
        return find_tui_socket(socket_path=self.socket_path)

    def subscribe_events(
        self,
        pane_ids: list[str] | Callable[[], list[str]],
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> bool:
        """Subscribe to pane/terminal events using the active backend; a callable pane_ids refreshes targets dynamically."""
        if self.dry_run:
            return False
        return self._backend.subscribe_events(pane_ids, on_event, stop_event)
