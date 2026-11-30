"""Python 3.10+ stdlib wrapper for the Herdr CLI and Unix event socket."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable


class HerdrError(RuntimeError):
    """Raised when a herdr CLI invocation fails or cannot be executed."""

    def __init__(self, message: str, returncode: int = 1, stderr: str = "") -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr


def _flag_value(args: list[str], flag: str) -> str | None:
    for idx, token in enumerate(args):
        if token == flag and idx + 1 < len(args):
            return args[idx + 1]
    return None


class HerdrClient:
    """Client wrapping the herdr CLI (JSON output) and Unix socket events."""

    def __init__(
        self,
        binary: str = "herdr",
        socket_path: str | None = None,
        dry_run: bool = False,
    ) -> None:
        self.binary = binary
        self.socket_path = socket_path
        self.dry_run = dry_run
        self._dry_seq = 0

    def _next_dry_seq(self) -> int:
        self._dry_seq += 1
        return self._dry_seq

    def _unwrap_result(self, payload: dict[str, Any]) -> dict[str, Any]:
        result = payload.get("result")
        if isinstance(result, dict):
            return result
        return payload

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
            ws_id = args[-1] if args else "w1"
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
        """Run a herdr CLI command and return parsed JSON output or raw stdout."""
        if self.dry_run:
            return self._dry_run_response(args)

        try:
            proc = subprocess.run(
                [self.binary, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise HerdrError(
                f"herdr binary not found: {self.binary}",
                returncode=127,
                stderr=str(exc),
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raw_stderr = exc.stderr
            if isinstance(raw_stderr, bytes):
                stderr_text = raw_stderr.decode("utf-8", errors="replace")
            else:
                stderr_text = raw_stderr or ""
            raise HerdrError(
                f"herdr {' '.join(args)} timed out after {timeout}s",
                returncode=124,
                stderr=stderr_text,
            ) from exc

        if proc.returncode != 0:
            stderr = proc.stderr or ""
            detail = stderr.strip() or (proc.stdout or "").strip() or f"exit status {proc.returncode}"
            raise HerdrError(
                f"herdr {' '.join(args)} failed ({proc.returncode}): {detail}",
                returncode=proc.returncode,
                stderr=stderr,
            )

        stdout = proc.stdout or ""
        stripped = stdout.strip()
        if not stripped:
            return {"raw": stdout}
        try:
            parsed = json.loads(stripped)
        except ValueError:
            return {"raw": stdout}
        if isinstance(parsed, dict):
            return parsed
        return {"raw": stdout}

    def is_inside_herdr(self) -> bool:
        """Return True when running inside a Herdr-managed pane."""
        return os.environ.get("HERDR_ENV") == "1"

    def workspace_list(self) -> list[dict[str, Any]]:
        """List active Herdr workspaces."""
        result = self._unwrap_result(self._run(["workspace", "list"]))
        workspaces = result.get("workspaces", [])
        return list(workspaces) if isinstance(workspaces, list) else []

    def workspace_create(
        self,
        name: str,
        cwd: str | None = None,
        focus: bool = False,
    ) -> dict[str, Any]:
        """Create a Herdr workspace with label `name`."""
        args = ["workspace", "create", "--label", name]
        if cwd is not None:
            args.extend(["--cwd", cwd])
        args.append("--focus" if focus else "--no-focus")
        return self._unwrap_result(self._run(args))

    def workspace_focus(self, workspace_id: str) -> dict[str, Any]:
        """Focus an existing Herdr workspace by ID."""
        return self._unwrap_result(self._run(["workspace", "focus", workspace_id]))

    def workspace_close(self, workspace_id: str) -> dict[str, Any]:
        """Close a Herdr workspace by ID."""
        return self._unwrap_result(self._run(["workspace", "close", workspace_id]))

    def _socket_request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        """Send one newline-delimited JSON request over Herdr's Unix socket."""
        sock_path = self.find_socket()
        if sock_path is None:
            return None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect(str(sock_path))
        except OSError:
            return None
        try:
            req = json.dumps({"id": f"factory:{method}", "method": method, "params": params}) + "\n"
            sock.sendall(req.encode("utf-8"))
            buf = b""
            while b"\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            line = buf.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
            if not line:
                return None
            parsed = json.loads(line)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, ValueError):
            return None
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def workspace_move(self, workspace_id: str, insert_index: int = 0) -> bool:
        """Move a workspace to `insert_index` (0 = top of list) via Herdr socket API."""
        if self.dry_run:
            return True
        resp = self._socket_request(
            "workspace.move",
            {"workspace_id": workspace_id, "insert_index": int(insert_index)},
        )
        return resp is not None and "error" not in resp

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
        args = ["workspace", "report-metadata", "--source", source]
        for key, value in (tokens or {}).items():
            args.extend(["--token", f"{key}={value}"])
        for key in clear_tokens or []:
            args.extend(["--clear-token", key])
        if ttl_ms is not None:
            args.extend(["--ttl-ms", str(int(ttl_ms))])
        args.append(workspace_id)
        return self._unwrap_result(self._run(args, timeout=5.0))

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
        args = ["worktree", "create", "--cwd", cwd, "--branch", branch]
        if base is not None:
            args.extend(["--base", base])
        if label is not None:
            args.extend(["--label", label])
        if path is not None:
            args.extend(["--path", path])
        args.append("--focus" if focus else "--no-focus")
        if trust_repository:
            args.append("--trust-repository")
        return self._unwrap_result(self._run(args))

    def worktree_open(
        self,
        cwd: str,
        path: str | None = None,
        branch: str | None = None,
        label: str | None = None,
        focus: bool = False,
        trust_repository: bool = True,
    ) -> dict[str, Any]:
        """Open an existing Git worktree workspace in Herdr (--path and --branch are mutually exclusive)."""
        args = ["worktree", "open", "--cwd", cwd]
        if path is not None:
            args.extend(["--path", path])
        elif branch is not None:
            args.extend(["--branch", branch])
        else:
            raise ValueError("worktree_open requires either path or branch")
        if label is not None:
            args.extend(["--label", label])
        args.append("--focus" if focus else "--no-focus")
        if trust_repository:
            args.append("--trust-repository")
        return self._unwrap_result(self._run(args))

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
        args = ["pane", "split", pane_id, "--direction", direction]
        if cwd is not None:
            args.extend(["--cwd", cwd])
        args.append("--focus" if focus else "--no-focus")
        return self._unwrap_result(self._run(args))

    def pane_run(self, pane_id: str, command: str) -> dict[str, Any]:
        """Run a shell command inside an existing Herdr pane."""
        return self._unwrap_result(self._run(["pane", "run", pane_id, command]))

    def pane_close(self, pane_id: str) -> dict[str, Any]:
        """Close an existing Herdr pane."""
        return self._unwrap_result(self._run(["pane", "close", pane_id]))

    def pane_list(self, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List Herdr panes, optionally filtered by workspace ID."""
        args = ["pane", "list"]
        if workspace_id:
            args.extend(["--workspace", workspace_id])
        result = self._unwrap_result(self._run(args))
        panes = result.get("panes", [])
        return list(panes) if isinstance(panes, list) else []

    def agent_list(self) -> list[dict[str, Any]]:
        """List recognized Herdr agents."""
        result = self._unwrap_result(self._run(["agent", "list"]))
        agents = result.get("agents", [])
        return list(agents) if isinstance(agents, list) else []

    def agent_get(self, target: str) -> dict[str, Any]:
        """Get metadata and status for a target agent or pane ID."""
        result = self._unwrap_result(self._run(["agent", "get", target]))
        agent = result.get("agent")
        if isinstance(agent, dict):
            return agent
        return result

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
        """Start an interactive agent inside an existing shell pane, retrying transient shell init races."""
        cmd = [
            "agent",
            "start",
            name,
            "--kind",
            kind,
            "--pane",
            pane_id,
            "--timeout",
            str(timeout_ms),
        ]
        if args:
            cmd.extend(["--", *args])
        subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0)
        attempts = max(1, int(busy_retries) + 1)
        for attempt in range(attempts):
            try:
                return self._unwrap_result(self._run(cmd, timeout=subprocess_timeout))
            except HerdrError as exc:
                err_text = f"{exc} {exc.stderr}".lower()
                is_busy = "agent_pane_busy" in err_text or "not an available shell" in err_text
                if is_busy and attempt + 1 < attempts:
                    if busy_delay_s > 0:
                        time.sleep(busy_delay_s)
                    continue
                raise
        raise HerdrError(f"herdr agent start {name} exhausted retries")

    def agent_prompt(
        self,
        target: str,
        text: str,
        wait: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Submit a prompt to a running agent."""
        cmd = ["agent", "prompt", target, text]
        if wait:
            cmd.append("--wait")
        if timeout_ms is not None:
            cmd.extend(["--timeout", str(timeout_ms)])
        if wait:
            subprocess_timeout = max(30.0, timeout_ms / 1000.0 + 5.0) if timeout_ms is not None else None
        else:
            subprocess_timeout = 30.0
        return self._unwrap_result(self._run(cmd, timeout=subprocess_timeout))

    def agent_read(
        self,
        target: str,
        source: str = "recent-unwrapped",
        lines: int = 40,
    ) -> str:
        """Read terminal output text from an agent pane."""
        data = self._run(
            ["agent", "read", target, "--source", source, "--lines", str(lines)]
        )
        if "raw" in data and len(data) == 1:
            return str(data["raw"])
        result = self._unwrap_result(data)
        read_obj = result.get("read")
        if isinstance(read_obj, dict) and isinstance(read_obj.get("text"), str):
            return read_obj["text"]
        if isinstance(result.get("text"), str):
            return result["text"]
        return ""

    def notification_show(
        self,
        title: str,
        body: str | None = None,
        sound: str | None = None,
    ) -> dict[str, Any]:
        """Show a Herdr notification toast."""
        cmd = ["notification", "show", title]
        if body is not None:
            cmd.extend(["--body", body])
        if sound is not None:
            cmd.extend(["--sound", sound])
        return self._unwrap_result(self._run(cmd))

    def find_socket(self) -> Path | None:
        """Locate an active Herdr Unix domain socket if present."""
        if self.socket_path is not None:
            candidate = Path(self.socket_path).expanduser()
            return candidate if candidate.exists() else None

        env_socket = os.environ.get("HERDR_SOCKET", "").strip()
        if env_socket:
            candidate = Path(env_socket).expanduser()
            return candidate if candidate.exists() else None

        config_dirs: list[Path] = [Path.home() / ".config" / "herdr"]
        xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_config:
            xdg_herdr = Path(xdg_config).expanduser() / "herdr"
            if xdg_herdr not in config_dirs:
                config_dirs.insert(0, xdg_herdr)

        for cfg_dir in config_dirs:
            if not cfg_dir.is_dir():
                continue
            default_sock = cfg_dir / "herdr.sock"
            if default_sock.exists():
                return default_sock
            matches = sorted(p for p in cfg_dir.glob("*.sock") if p.exists())
            if matches:
                return matches[0]
        return None

    def subscribe_events(
        self,
        pane_ids: list[str],
        on_event: Callable[[dict[str, Any]], None],
        stop_event: threading.Event,
    ) -> bool:
        """Subscribe to pane agent status and exit events over the Unix socket.

        Returns True when stopped cleanly via `stop_event`, or False on any
        unavailable socket, connection failure, or protocol error so callers can
        fall back to polling.
        """
        if self.dry_run:
            return False

        sock_path = self.find_socket()
        if sock_path is None:
            return False

        request = {
            "id": 1,
            "method": "events.subscribe",
            "params": {
                "subscriptions": [
                    {"type": "pane.agent_status_changed", "pane_id": pid}
                    for pid in pane_ids
                ]
                + [{"type": "pane.exited"}]
            },
        }
        payload = (json.dumps(request) + "\n").encode("utf-8")

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(0.5)
            sock.connect(str(sock_path))
            sock.sendall(payload)

            buffer = bytearray()
            while not stop_event.is_set():
                try:
                    chunk = sock.recv(4096)
                except (socket.timeout, TimeoutError):
                    continue
                if not chunk:
                    return stop_event.is_set()

                buffer.extend(chunk)
                while b"\n" in buffer:
                    raw_line, _, rest = buffer.partition(b"\n")
                    buffer = bytearray(rest)
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        message = json.loads(line)
                    except ValueError:
                        return False
                    if not isinstance(message, dict):
                        return False
                    if "error" in message:
                        return False
                    if message.get("id") == 1 and "result" in message:
                        continue
                    on_event(message)
            return True
        except OSError:
            return False
        finally:
            try:
                sock.close()
            except OSError:
                pass
