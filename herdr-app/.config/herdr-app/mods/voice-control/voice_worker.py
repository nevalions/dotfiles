#!/usr/bin/env python3
"""Background voice worker, CLI controller, and audio/STT/TTS pipeline for Herdr Voice Control."""

from __future__ import annotations

import argparse
import array
import collections
import copy
import ctypes
import fcntl
import importlib.util
import io
import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

_MOD_DIR = Path(__file__).resolve().parent
if str(_MOD_DIR) not in sys.path:
    sys.path.insert(0, str(_MOD_DIR))

import voice_router  # noqa: E402
import voice_workflow  # noqa: E402

SAMPLE_RATE = 16000
CHANNELS = 1
BYTES_PER_SAMPLE = 2
CHUNK_SAMPLES = 800  # 50 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * BYTES_PER_SAMPLE
LOG_CAP = 40
BEAT_INTERVAL_SEC = 1.0
CONFIRM_TTL_SEC = 30.0
ECHO_CANCEL_NODE = "herdr_echo_cancel_source"

CONFIG_DIR = Path("~/.config/herdr-voice-control").expanduser()
CONFIG_PATH = CONFIG_DIR / "config.json"

STATE_DIR = Path("~/.local/state/herdr-voice-control").expanduser()
STATE_PATH = STATE_DIR / "state.json"
COMMANDS_PATH = STATE_DIR / "commands.jsonl"
SKIP_PATH = STATE_DIR / "skip"
LOCK_PATH = STATE_DIR / "worker.lock"

DATA_DIR = Path("~/.local/share/herdr-voice-control").expanduser()
VENV_DIR = DATA_DIR / "venv"
KOKORO_DIR = DATA_DIR / "kokoro"
KOKORO_MODEL_PATH = KOKORO_DIR / "kokoro-v1.0.onnx"
KOKORO_VOICES_PATH = KOKORO_DIR / "voices-v1.0.bin"

HERDR_MODS_DIR = Path("~/.config/herdr-app/mods").expanduser()

VALID_PHASES: frozenset[str] = frozenset(
    {
        "off",
        "loading",
        "listening",
        "hearing",
        "transcribing",
        "routing",
        "planning",
        "confirming",
        "awaiting_answer",
        "executing",
        "speaking",
        "error",
    }
)

DEFAULT_CONFIG: dict[str, Any] = {
    "backend": "local",
    "capture_mode": "ptt",
    "route_mode": "auto",
    "tts_enabled": False,
    "auto_listen_on_open": False,
    "target_terminal": "",
    "whisper_model": "small.en",
    "gemini_model": "gemini-3.5-flash-lite",
    "kokoro_voice": "af_heart",
    "kokoro_speed": 1.0,
    "vad_pause_sec": 1.8,
    "ptt_auto_stop_sec": 2.2,
    "jev_enabled": True,
    "jev_model": voice_router.DEFAULT_JEV_MODEL,
    "jev_intent_gate": 0.70,
    "jev_destructive_gate": 0.85,
    "confirm_destructive": True,
    "workflow_enabled": True,
    "workflow_max_steps": voice_workflow.DEFAULT_MAX_STEPS,
    "workflow_step_timeout_sec": voice_workflow.DEFAULT_STEP_TIMEOUT_SEC,
}


def ensure_runtime_dirs() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_file(path: Path) -> Optional[dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def normalize_config(raw: Optional[dict[str, Any]]) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for k, default_val in DEFAULT_CONFIG.items():
            if k not in raw or raw[k] is None:
                continue
            val = raw[k]
            if isinstance(default_val, bool):
                cfg[k] = bool(val)
            elif isinstance(default_val, int):
                try:
                    cfg[k] = int(val)
                except (TypeError, ValueError):
                    pass
            elif isinstance(default_val, float):
                try:
                    cfg[k] = float(val)
                except (TypeError, ValueError):
                    pass
            else:
                cfg[k] = str(val)
    if cfg["backend"] not in {"local", "gemini"}:
        cfg["backend"] = "local"
    if cfg["capture_mode"] not in {"ptt", "vad"}:
        cfg["capture_mode"] = "ptt"
    if cfg["route_mode"] not in {"auto", "commands", "dictate", "workflow"}:
        cfg["route_mode"] = "auto"
    cfg["vad_pause_sec"] = max(0.4, min(10.0, float(cfg["vad_pause_sec"])))
    cfg["ptt_auto_stop_sec"] = max(0.0, min(15.0, float(cfg["ptt_auto_stop_sec"])))
    cfg["kokoro_speed"] = max(0.5, min(2.0, float(cfg["kokoro_speed"])))
    cfg["jev_intent_gate"] = max(0.5, min(0.99, float(cfg["jev_intent_gate"])))
    cfg["jev_destructive_gate"] = max(0.5, min(0.99, float(cfg["jev_destructive_gate"])))
    cfg["workflow_max_steps"] = max(
        voice_workflow.MIN_MAX_STEPS,
        min(voice_workflow.MAX_MAX_STEPS, int(cfg["workflow_max_steps"])),
    )
    cfg["workflow_step_timeout_sec"] = max(5.0, min(120.0, float(cfg["workflow_step_timeout_sec"])))
    cfg["jev_model"] = voice_router.resolve_jev_model(cfg.get("jev_model"))
    return cfg


def load_config() -> dict[str, Any]:
    return normalize_config(_read_json_file(CONFIG_PATH))


def save_config(cfg: dict[str, Any]) -> dict[str, Any]:
    ensure_runtime_dirs()
    clean = normalize_config(cfg)
    _atomic_write_json(CONFIG_PATH, clean)
    return clean


def _venv_has_package(pkg_name: str) -> bool:
    if importlib.util.find_spec(pkg_name) is not None:
        return True
    for candidate in VENV_DIR.glob(f"lib/python*/site-packages/{pkg_name}"):
        if candidate.exists():
            return True
    return False


def detect_echo_cancel_active() -> Optional[str]:
    """Return active PipeWire echo-cancel source node name if present, else None."""
    if shutil.which("pactl"):
        try:
            proc = subprocess.run(
                ["pactl", "list", "short", "sources"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2 and ("echo_cancel" in parts[1] or "echo-cancel" in parts[1]):
                        return parts[1].strip()
        except (OSError, subprocess.SubprocessError):
            pass
    if shutil.which("pw-cli"):
        try:
            proc = subprocess.run(
                ["pw-cli", "ls", "Node"],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    if ECHO_CANCEL_NODE in line:
                        return ECHO_CANCEL_NODE
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def detect_capabilities() -> dict[str, Any]:
    ec_source = detect_echo_cancel_active()
    fw_pkg = _venv_has_package("faster_whisper")
    kokoro_pkg = _venv_has_package("kokoro_onnx")
    kokoro_files = KOKORO_MODEL_PATH.is_file() and KOKORO_VOICES_PATH.is_file()
    return {
        "echo_cancel": bool(ec_source),
        "echo_cancel_source": ec_source or "",
        "gemini_key_present": bool(voice_router.resolve_gemini_api_key()),
        "typesafe_key_present": bool(voice_router.resolve_typesafe_api_key()),
        "flash_key_present": bool(voice_workflow.has_flash_provider_key()),
        "faster_whisper_installed": bool(fw_pkg),
        "whisper_cli_installed": bool(shutil.which("whisper-cli")),
        "kokoro_installed": bool(kokoro_pkg and kokoro_files),
        "kokoro_package_installed": bool(kokoro_pkg),
        "kokoro_models_present": bool(kokoro_files),
        "venv_python": str(VENV_DIR / "bin" / "python"),
        "venv_exists": (VENV_DIR / "bin" / "python").is_file(),
    }


def make_log_entry(who: str, text: str, meta: str = "", at: Optional[float] = None) -> dict[str, Any]:
    ts = float(at if at is not None else time.time())
    who_clean = who.upper()
    if who_clean not in {"YOU", "CMD", "DICTATE", "WORKFLOW", "TTS", "ERR", "INFO", "CONFIRM"}:
        who_clean = "INFO"
    return {
        "who": who_clean,
        "kind": who_clean,
        "text": str(text),
        "at": ts,
        "ts": ts,
        "meta": str(meta or ""),
        "target_label": str(meta or ""),
    }


def _sync_cfg_caps_to_state(state: dict[str, Any], cfg: dict[str, Any], caps: dict[str, Any]) -> None:
    state["backend"] = cfg["backend"]
    state["capture_mode"] = cfg["capture_mode"]
    state["route_mode"] = cfg["route_mode"]
    state["tts_enabled"] = cfg["tts_enabled"]
    state["jev_enabled"] = bool(cfg.get("jev_enabled", True))
    state["echo_cancel"] = bool(caps["echo_cancel"])
    state["gemini_key_present"] = bool(caps["gemini_key_present"])
    state["typesafe_key_present"] = bool(caps.get("typesafe_key_present", False))
    state["flash_key_present"] = bool(caps.get("flash_key_present", False))
    state["faster_whisper_installed"] = bool(caps["faster_whisper_installed"])
    state["kokoro_installed"] = bool(caps["kokoro_installed"])


def default_state(cfg: Optional[dict[str, Any]] = None, caps: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    c = cfg or load_config()
    cap = caps or detect_capabilities()
    return {
        "phase": "off",
        "backend": c["backend"],
        "capture_mode": c["capture_mode"],
        "route_mode": c["route_mode"],
        "tts_enabled": c["tts_enabled"],
        "jev_enabled": bool(c.get("jev_enabled", True)),
        "level": 0,
        "partial": "",
        "last_transcript": "",
        "error": "",
        "echo_cancel": bool(cap["echo_cancel"]),
        "gemini_key_present": bool(cap["gemini_key_present"]),
        "typesafe_key_present": bool(cap.get("typesafe_key_present", False)),
        "flash_key_present": bool(cap.get("flash_key_present", False)),
        "faster_whisper_installed": bool(cap["faster_whisper_installed"]),
        "kokoro_installed": bool(cap["kokoro_installed"]),
        "target": {"space": "", "terminal": "", "label": ""},
        "pending_confirm": None,
        "workflow": None,
        "log": [],
        "pid": os.getpid(),
        "beat": 0.0,
    }


def is_worker_lock_held() -> bool:
    if not LOCK_PATH.is_file():
        return False
    try:
        with open(LOCK_PATH, "r+", encoding="utf-8") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def _run_json_cmd(argv: list[str], timeout: float = 3.0) -> Optional[dict[str, Any]]:
    if not shutil.which(argv[0]):
        return None
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parsed = json.loads(proc.stdout)
        return parsed if isinstance(parsed, dict) else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None


def collect_context() -> dict[str, Any]:
    """Gather live Herdr spaces, tabs, agents, focused target, and installed mods."""
    ls_data = _run_json_cmd(["herdr-app", "ls"], timeout=3.0) or {}
    status_data = _run_json_cmd(["herdr-app", "status"], timeout=3.0) or {}
    hc_data = _run_json_cmd(["hc", "ls", "--json"], timeout=3.0) or {}

    hc_by_addr: dict[str, dict[str, Any]] = {}
    for term in hc_data.get("terminals") or []:
        if isinstance(term, dict) and term.get("address"):
            hc_by_addr[str(term["address"])] = term

    focused_space_id = status_data.get("space")
    focused_tab_id = status_data.get("tab")
    focused_pane_id = status_data.get("focused_pane")
    focused_agent = status_data.get("agent")
    focused_terminal = focused_agent or ""

    spaces_out: list[dict[str, Any]] = []
    tabs_out: list[dict[str, Any]] = []
    agents_out: list[dict[str, Any]] = []
    agent_idx = 0

    for sp_idx, sp in enumerate(ls_data.get("spaces") or [], start=1):
        if not isinstance(sp, dict):
            continue
        sp_id = str(sp.get("id") or "")
        sp_name = str(sp.get("name") or "")
        sp_focused = bool(sp.get("active")) or (bool(focused_space_id) and sp_id == focused_space_id)
        spaces_out.append(
            {
                "id": sp_id,
                "name": sp_name,
                "focused": sp_focused,
                "index": sp_idx,
            }
        )
        for tb_idx, tb in enumerate(sp.get("tabs") or [], start=1):
            if not isinstance(tb, dict):
                continue
            tb_id = str(tb.get("id") or "")
            tb_name = str(tb.get("name") or "")
            tb_focused = sp_focused and (bool(tb.get("active")) or (bool(focused_tab_id) and tb_id == focused_tab_id))
            if sp_focused:
                tabs_out.append(
                    {
                        "id": tb_id,
                        "name": tb_name,
                        "focused": tb_focused,
                        "index": tb_idx,
                    }
                )
            for term in tb.get("terminals") or []:
                if not isinstance(term, dict):
                    continue
                term_addr = str(term.get("terminal") or "")
                pane_id = str(term.get("pane") or "")
                if pane_id and focused_pane_id and pane_id == focused_pane_id and term_addr:
                    focused_terminal = term_addr
                hc_info = hc_by_addr.get(term_addr, {})
                app_name = term.get("app") or hc_info.get("agent")
                status_val = term.get("status") or hc_info.get("status")
                if app_name or status_val:
                    agent_idx += 1
                    agents_out.append(
                        {
                            "terminal": term_addr,
                            "name": term.get("name") or app_name or term_addr,
                            "space": sp_name,
                            "focused": bool(term_addr and (term_addr == focused_terminal or term_addr == focused_agent)),
                            "index": agent_idx,
                        }
                    )

    if not agents_out:
        for term in hc_data.get("terminals") or []:
            if not isinstance(term, dict):
                continue
            addr = str(term.get("address") or "")
            if not addr:
                continue
            agent_name = str(term.get("agent") or "")
            if agent_name and agent_name not in {"zsh", "bash", "sh", "fish"}:
                agent_idx += 1
                agents_out.append(
                    {
                        "terminal": addr,
                        "name": agent_name,
                        "space": str(term.get("where") or "").split("/")[0].strip(),
                        "focused": addr == focused_terminal,
                        "index": agent_idx,
                    }
                )

    mods: list[str] = ["picker"]
    if HERDR_MODS_DIR.is_dir():
        for entry in sorted(HERDR_MODS_DIR.iterdir()):
            if entry.is_dir() and (entry / "mod.json").is_file() and entry.name not in mods:
                mods.append(entry.name)

    return {
        "spaces": spaces_out,
        "tabs": tabs_out,
        "agents": agents_out,
        "focused": {
            "space": focused_space_id or "",
            "tab": focused_tab_id or "",
            "pane": focused_pane_id or "",
            "terminal": focused_terminal or "",
        },
        "mods": mods,
    }


def resolve_target_info(
    explicit_target: Any,
    cfg: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, str]:
    """Normalize target info to {space, terminal, label}."""
    if isinstance(explicit_target, dict):
        term = str(explicit_target.get("terminal") or "").strip()
        space = str(explicit_target.get("space") or "").strip()
        label = str(explicit_target.get("label") or "").strip()
        if term:
            return {"space": space, "terminal": term, "label": label or term}
    elif isinstance(explicit_target, str) and explicit_target.strip() and explicit_target.strip().lower() != "auto":
        term = explicit_target.strip()
        return {"space": "", "terminal": term, "label": term}

    cfg_term = str(cfg.get("target_terminal") or "").strip()
    if cfg_term:
        return {"space": "", "terminal": cfg_term, "label": cfg_term}

    focused = context.get("focused") if isinstance(context, dict) else {}
    focused_term = str((focused or {}).get("terminal") or "").strip()
    active_space = ""
    for sp in context.get("spaces") or []:
        if isinstance(sp, dict) and sp.get("focused"):
            active_space = str(sp.get("name") or "")
            break
    label = f"{active_space} · {focused_term}".strip(" ·") if focused_term else active_space
    return {"space": active_space, "terminal": focused_term, "label": label}


def pcm_rms_and_level(pcm_bytes: bytes) -> tuple[float, int]:
    """Compute RMS amplitude and normalized 0..100 meter level from s16le mono PCM."""
    if not pcm_bytes:
        return 0.0, 0
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return 0.0, 0
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:usable])
    if sys.byteorder != "little":
        samples.byteswap()
    n = len(samples)
    if n == 0:
        return 0.0, 0
    total = 0
    for s in samples:
        total += s * s
    rms = math.sqrt(total / n)
    if rms <= 25.0:
        return rms, 0
    db = 20.0 * math.log10(max(rms, 1.0) / 32768.0)
    # Map -52 dBFS .. -8 dBFS -> 0 .. 100
    level = int(round(max(0.0, min(100.0, (db + 52.0) * (100.0 / 44.0)))))
    return rms, level


def pcm_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = SAMPLE_RATE, channels: int = CHANNELS) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(BYTES_PER_SAMPLE)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class AudioCapturer:
    """Streams 16 kHz mono s16le PCM chunks from PipeWire (pw-record) or ALSA (arecord)."""

    def __init__(self, target_source: Optional[str] = None) -> None:
        self.target_source = target_source
        self.proc: Optional[subprocess.Popen[bytes]] = None
        self.queue: queue.Queue[bytes] = queue.Queue(maxsize=400)
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.error: str = ""

    def start(self) -> None:
        cmd: list[str]
        if shutil.which("pw-record"):
            cmd = [
                "pw-record",
                "--raw",
                "--rate",
                str(SAMPLE_RATE),
                "--channels",
                str(CHANNELS),
                "--format",
                "s16",
            ]
            if self.target_source:
                cmd.extend(["--target", self.target_source])
            cmd.append("-")
        elif shutil.which("arecord"):
            cmd = [
                "arecord",
                "-q",
                "-t",
                "raw",
                "-f",
                "S16_LE",
                "-r",
                str(SAMPLE_RATE),
                "-c",
                str(CHANNELS),
                "-",
            ]
        else:
            raise RuntimeError("Neither pw-record nor arecord is installed for microphone capture")

        self._stop_evt.clear()
        self.error = ""
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._thread.start()

    def _reader_loop(self) -> None:
        assert self.proc is not None
        stdout = self.proc.stdout
        if stdout is None:
            return
        buf = bytearray()
        try:
            while not self._stop_evt.is_set():
                chunk = stdout.read(CHUNK_BYTES)
                if not chunk:
                    break
                buf.extend(chunk)
                while len(buf) >= CHUNK_BYTES:
                    frame = bytes(buf[:CHUNK_BYTES])
                    del buf[:CHUNK_BYTES]
                    try:
                        self.queue.put_nowait(frame)
                    except queue.Full:
                        try:
                            self.queue.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            self.queue.put_nowait(frame)
                        except queue.Full:
                            pass
        except OSError as exc:
            self.error = str(exc)
        finally:
            if not self._stop_evt.is_set() and self.proc.poll() not in (None, 0):
                stderr_data = b""
                try:
                    if self.proc.stderr:
                        stderr_data = self.proc.stderr.read()
                except OSError:
                    pass
                msg = stderr_data.decode("utf-8", errors="replace").strip()
                if msg:
                    self.error = msg

    def read_chunk(self, timeout: float = 0.05) -> Optional[bytes]:
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def stop(self) -> None:
        self._stop_evt.set()
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=1.0)
            except (OSError, subprocess.SubprocessError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
            self.proc = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
        self._thread = None


class LocalWhisperEngine:
    """Lazy-loading faster-whisper engine with CUDA auto-detection and CPU int8 fallback."""

    def __init__(self) -> None:
        self._model_name: Optional[str] = None
        self._model: Any = None
        self._device: str = "cpu"
        self._nvidia_preloaded: bool = False

    def _preload_nvidia_libs(self) -> None:
        """Preload pip-installed CUDA 12 / cuDNN 9 libs from the active venv into RTLD_GLOBAL."""
        if self._nvidia_preloaded:
            return
        self._nvidia_preloaded = True
        site_roots = [
            Path(sys.prefix),
            Path(voice_router.__file__).resolve().parent,
        ]
        seen: set[Path] = set()
        # Load cuBLAS before cuDNN because cuDNN libs depend on cuBLAS symbols.
        for root in site_roots:
            for pkg in ("cublas", "cudnn"):
                for so_path in sorted(root.glob(f"lib/python*/site-packages/nvidia/{pkg}/lib/*.so*")):
                    if so_path in seen:
                        continue
                    if so_path.is_symlink() and not so_path.name.endswith((".so.12", ".so.9")):
                        continue
                    seen.add(so_path)
                    try:
                        ctypes.CDLL(str(so_path), mode=ctypes.RTLD_GLOBAL)
                    except OSError:
                        pass

    def _pick_device(self) -> tuple[str, str]:
        try:
            import ctranslate2  # type: ignore

            if ctranslate2.get_cuda_device_count() > 0:
                return "cuda", "float16"
        except Exception:
            pass
        return "cpu", "int8"

    def _ensure_model(self, model_name: str, *, force_cpu: bool = False) -> Any:
        if not force_cpu and self._model is not None and self._model_name == model_name:
            return self._model
        self._preload_nvidia_libs()
        from faster_whisper import WhisperModel  # type: ignore

        device, compute_type = ("cpu", "int8") if force_cpu else self._pick_device()
        try:
            self._model = WhisperModel(model_name, device=device, compute_type=compute_type)
            self._device = device
        except Exception:
            if device == "cuda":
                self._model = WhisperModel(model_name, device="cpu", compute_type="int8")
                self._device = "cpu"
            else:
                raise
        self._model_name = model_name
        return self._model

    def transcribe(self, pcm_bytes: bytes, model_name: str) -> str:
        if not pcm_bytes:
            return ""
        if importlib.util.find_spec("faster_whisper") is not None:
            import numpy as np  # type: ignore

            model = self._ensure_model(model_name)
            usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
            audio = np.frombuffer(pcm_bytes[:usable], dtype="<i2").astype(np.float32) / 32768.0
            try:
                segments, _info = model.transcribe(audio, language="en", vad_filter=True)
                return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
            except RuntimeError as exc:
                msg = str(exc).lower()
                if self._device == "cuda" and any(k in msg for k in ("cublas", "cudnn", "cuda")):
                    model = self._ensure_model(model_name, force_cpu=True)
                    segments, _info = model.transcribe(audio, language="en", vad_filter=True)
                    return " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
                raise

        if shutil.which("whisper-cli"):
            return self._transcribe_whisper_cli(pcm_bytes, model_name)

        raise RuntimeError(
            "Local Whisper not installed. Run: ~/.config/herdr-app/mods/voice-control/setup.sh"
        )

    def _transcribe_whisper_cli(self, pcm_bytes: bytes, model_name: str) -> str:
        candidates = [
            DATA_DIR / "whisper" / f"ggml-{model_name}.bin",
            Path(f"~/.local/share/whisper/ggml-{model_name}.bin").expanduser(),
            Path(f"/usr/share/whisper/ggml-{model_name}.bin"),
        ]
        model_path = next((p for p in candidates if p.is_file()), None)
        if model_path is None:
            raise RuntimeError(
                "Local Whisper not installed (faster-whisper missing and no whisper-cli ggml model found). "
                "Run: ~/.config/herdr-app/mods/voice-control/setup.sh"
            )
        wav_bytes = pcm_to_wav_bytes(pcm_bytes)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(wav_bytes)
            wav_path = tf.name
        try:
            proc = subprocess.run(
                ["whisper-cli", "-m", str(model_path), "-f", wav_path, "-nt"],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(proc.stderr.strip() or f"whisper-cli exited {proc.returncode}")
            return " ".join(line.strip() for line in proc.stdout.splitlines() if line.strip()).strip()
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass


class KokoroTtsEngine:
    """Lazy-loading Kokoro ONNX TTS synthesizer."""

    def __init__(self) -> None:
        self._kokoro: Any = None

    def available(self) -> bool:
        return (
            importlib.util.find_spec("kokoro_onnx") is not None
            and KOKORO_MODEL_PATH.is_file()
            and KOKORO_VOICES_PATH.is_file()
        )

    def _ensure_engine(self) -> Any:
        if self._kokoro is not None:
            return self._kokoro
        from kokoro_onnx import Kokoro  # type: ignore

        self._kokoro = Kokoro(str(KOKORO_MODEL_PATH), str(KOKORO_VOICES_PATH))
        return self._kokoro

    def synthesize_wav(self, text: str, voice: str = "af_heart", speed: float = 1.0) -> Optional[str]:
        if not text.strip() or not self.available():
            return None
        engine = self._ensure_engine()
        samples, sample_rate = engine.create(text.strip(), voice=voice, speed=speed, lang="en-us")
        fd, wav_path = tempfile.mkstemp(prefix="herdr-tts-", suffix=".wav")
        os.close(fd)
        try:
            import numpy as np  # type: ignore

            arr = np.asarray(samples, dtype=np.float32)
            clipped = np.clip(arr, -1.0, 1.0)
            pcm16 = (clipped * 32767.0).astype("<i2")
            with wave.open(wav_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(int(sample_rate))
                wf.writeframes(pcm16.tobytes())
            return wav_path
        except Exception:
            try:
                os.unlink(wav_path)
            except OSError:
                pass
            raise


def execute_decision(
    decision: dict[str, Any],
    context: dict[str, Any],
    target_info: dict[str, str],
) -> tuple[bool, str, str]:
    """Execute routed decision via herdr-app / hc. Returns (ok, summary_msg, tts_phrase)."""
    intent = decision.get("intent", "noop")
    if intent == "noop":
        return True, "No matching command", ""

    if intent == "command":
        cmd = decision.get("command")
        args = decision.get("args") or {}
        if not cmd or cmd not in voice_router.ALLOWED_HERDR_COMMANDS:
            return False, f"Blocked command: {cmd}", "Command blocked"
        if not shutil.which("herdr-app"):
            return False, "herdr-app CLI not found in PATH", "Herdr app missing"
        proc = subprocess.run(
            ["herdr-app", "do", cmd, json.dumps(args)],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"herdr-app do exited {proc.returncode}"
            return False, err, "Command failed"
        reason = decision.get("reason") or cmd
        return True, f"{cmd} {json.dumps(args)}".strip(), str(reason)

    if intent == "interrupt":
        term = str(decision.get("terminal") or target_info.get("terminal") or "").strip()
        if not shutil.which("hc"):
            return False, "hc CLI not found in PATH", "hc missing"
        argv = ["hc", "interrupt"] + ([term] if term else [])
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=12.0, check=False)
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"hc interrupt exited {proc.returncode}"
            return False, err, "Interrupt failed"
        label = term or "focused"
        return True, f"Interrupted {label}", "Interrupted"

    if intent == "dictate":
        text = str(decision.get("text") or "").strip()
        if not text:
            return True, "Empty dictation skipped", ""
        term = str(decision.get("terminal") or target_info.get("terminal") or "").strip()
        if not term:
            return False, "No target terminal available for dictation", "No target terminal"
        if not shutil.which("hc"):
            return False, "hc CLI not found in PATH", "hc missing"
        proc = subprocess.run(
            ["hc", "send", term, text],
            capture_output=True,
            text=True,
            timeout=8.0,
            check=False,
        )
        if proc.returncode != 0:
            err = proc.stderr.strip() or proc.stdout.strip() or f"hc send exited {proc.returncode}"
            return False, err, "Send failed"
        return True, f"Sent to {term}: {text}", "Sent"

    return False, f"Unknown intent: {intent}", ""


def _is_destructive_decision(decision: dict[str, Any]) -> bool:
    return (
        decision.get("intent") == "interrupt"
        or decision.get("command") in voice_router.DESTRUCTIVE_HERDR_COMMANDS
    )


def _should_confirm_decision(decision: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return _is_destructive_decision(decision) and (
        bool(decision.get("needs_confirm")) or bool(cfg.get("confirm_destructive", True))
    )


def _format_confirm_summary(decision: dict[str, Any], target_info: dict[str, str]) -> str:
    if decision.get("intent") == "interrupt":
        term = str(decision.get("terminal") or target_info.get("terminal") or "").strip()
        return f"interrupt {term}" if term else "interrupt agent"
    cmd = str(decision.get("command") or "").strip()
    if cmd == "space.close":
        return "close space"
    if cmd == "tab.close":
        return "close tab"
    if cmd == "pane.close":
        return "close pane"
    return cmd or str(decision.get("reason") or "action")


def _build_pending_confirm(
    decision: dict[str, Any],
    target_info: dict[str, str],
    *,
    transcript: str = "",
    ttl_sec: float = CONFIRM_TTL_SEC,
) -> dict[str, Any]:
    now = time.time()
    term = decision.get("terminal")
    if term is None and decision.get("intent") == "interrupt":
        t = str(target_info.get("terminal") or "").strip()
        term = t or None
    return {
        "id": uuid.uuid4().hex[:12],
        "intent": decision.get("intent"),
        "command": decision.get("command"),
        "args": dict(decision.get("args") or {}),
        "terminal": term,
        "transcript": str(transcript or decision.get("transcript") or ""),
        "summary": _format_confirm_summary(decision, target_info),
        "reason": str(decision.get("reason") or ""),
        "created_at": now,
        "expires_at": now + float(ttl_sec),
    }


def _build_workflow_pending_confirm(
    wf: dict[str, Any],
    *,
    ttl_sec: float = voice_workflow.WORKFLOW_CONFIRM_TTL_SEC,
) -> dict[str, Any]:
    now = time.time()
    step = wf.get("pending_step") if isinstance(wf.get("pending_step"), dict) else {}
    summary = voice_workflow.format_step_summary(step)
    steps = wf.get("steps") or []
    jev_info = steps[-1].get("jev") if steps and isinstance(steps[-1], dict) else {}
    return {
        "id": uuid.uuid4().hex[:12],
        "intent": "workflow_step",
        "workflow_id": str(wf.get("id") or ""),
        "step_index": int(wf.get("step_index") or len(steps)),
        "action": str(step.get("action") or ""),
        "command": str(step.get("action") or ""),
        "args": dict(step.get("args") or {}),
        "terminal": None,
        "transcript": str(wf.get("goal") or ""),
        "summary": summary,
        "reason": str(step.get("reason") or (jev_info or {}).get("reason") or ""),
        "jev": dict(jev_info) if isinstance(jev_info, dict) else {},
        "created_at": now,
        "expires_at": now + float(ttl_sec),
    }


def _is_pending_confirm_active(pending: Any, now: Optional[float] = None) -> bool:
    if not isinstance(pending, dict):
        return False
    if pending.get("intent") not in {"command", "interrupt", "workflow_step"}:
        return False
    try:
        expires_at = float(pending.get("expires_at") or 0.0)
    except (TypeError, ValueError):
        return False
    return expires_at > (time.time() if now is None else now)


def _decision_from_pending(pending: dict[str, Any]) -> dict[str, Any]:
    return {
        "intent": pending.get("intent", "noop"),
        "command": pending.get("command"),
        "args": dict(pending.get("args") or {}),
        "terminal": pending.get("terminal"),
        "text": "",
        "reason": pending.get("reason") or f"confirmed {pending.get('summary') or ''}".strip(),
        "transcript": pending.get("transcript") or "",
    }


def _speak_oneshot(text: str, cfg: dict[str, Any]) -> None:
    if not text or not cfg.get("tts_enabled"):
        return
    tts = KokoroTtsEngine()
    if not tts.available():
        return
    wav_path = tts.synthesize_wav(text, voice=cfg["kokoro_voice"], speed=cfg["kokoro_speed"])
    if wav_path and shutil.which("pw-play"):
        try:
            subprocess.run(["pw-play", wav_path], timeout=15.0, check=False)
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass


def route_transcript(
    transcript: str,
    context: dict[str, Any],
    route_mode: str,
    cfg: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Route transcript deterministically, then Jev, then OpenCode Go Flash fallback."""
    c = cfg if cfg is not None else load_config()
    wf_enabled = bool(c.get("workflow_enabled", True))
    decision = voice_router.parse_deterministic_command(transcript, context, route_mode=route_mode)
    unmatched = (
        decision.get("intent") == "dictate"
        and decision.get("reason") == "fallback dictate in auto mode"
    ) or (
        decision.get("intent") == "noop"
        and decision.get("reason") == "unmatched in commands mode"
    )
    if unmatched and c.get("jev_enabled", True) and voice_router.resolve_typesafe_api_key():
        jev_decision = voice_router.route_text_with_jev(
            transcript,
            context,
            route_mode=route_mode,
            model=voice_router.resolve_jev_model(c.get("jev_model")),
            intent_gate=float(c.get("jev_intent_gate", 0.70)),
            destructive_gate=float(c.get("jev_destructive_gate", 0.85)),
        )
        if jev_decision is not None and jev_decision.get("intent") in {"command", "interrupt", "dictate", "workflow"}:
            decision = jev_decision
            unmatched = False
    if (
        unmatched
        and route_mode == "auto"
        and decision.get("intent") == "dictate"
        and decision.get("reason") == "fallback dictate in auto mode"
    ):
        flash_decision = voice_router.route_text_with_flash(transcript, context, route_mode=route_mode)
        if flash_decision is not None and flash_decision.get("intent") in {"command", "interrupt", "dictate", "workflow"}:
            decision = flash_decision
    if decision.get("intent") == "workflow" and not wf_enabled and route_mode != "workflow":
        if route_mode == "commands":
            return voice_router._decision("noop", reason="workflow disabled")
        return voice_router._decision("dictate", text=str(transcript or "").strip(), reason="workflow disabled fallback")
    return decision


class VoiceWorker:
    """Main background worker coordinating capture, STT, routing, execution, and TTS."""

    def __init__(self) -> None:
        ensure_runtime_dirs()
        self.cfg = load_config()
        if not CONFIG_PATH.is_file():
            save_config(self.cfg)
        self.caps = detect_capabilities()
        prev = _read_json_file(STATE_PATH)
        self.state = default_state(self.cfg, self.caps)
        if prev:
            self.state["last_transcript"] = str(prev.get("last_transcript") or "")
            if isinstance(prev.get("log"), list):
                self.state["log"] = prev["log"][-LOG_CAP:]
            if isinstance(prev.get("target"), dict):
                self.state["target"] = prev["target"]
            if _is_pending_confirm_active(prev.get("pending_confirm")):
                self.state["pending_confirm"] = prev["pending_confirm"]
            if isinstance(prev.get("workflow"), dict):
                prev_wf = copy.deepcopy(prev["workflow"])
                if prev_wf.get("status") in {"planning", "running"}:
                    prev_wf["status"] = "failed"
                    prev_wf["error"] = "Interrupted by worker restart"
                elif prev_wf.get("status") == "confirming" and self.state.get("pending_confirm") is None:
                    prev_wf["status"] = "cancelled"
                    prev_wf["pending_step"] = None
                    prev_wf["summary"] = "Confirmation expired"
                elif prev_wf.get("status") == "awaiting_answer":
                    age = time.time() - float(prev_wf.get("updated_at") or 0.0)
                    if age > 300.0:
                        prev_wf["status"] = "cancelled"
                        prev_wf["question"] = ""
                        prev_wf["question_options"] = []
                        prev_wf["summary"] = "Question timed out"
                self.state["workflow"] = prev_wf

        self._state_lock = threading.RLock()
        self._workflow_thread: Optional[threading.Thread] = None
        self._workflow_cancel = threading.Event()
        self._workflow_gen = 0
        self._tts_queue: queue.Queue[str] = queue.Queue()
        self.whisper = LocalWhisperEngine()
        self.tts = KokoroTtsEngine()
        self.capturer: Optional[AudioCapturer] = None
        self.pinned_target: Any = None
        self.running = True
        self.cmd_offset = 0
        self._last_beat_write = 0.0
        self._last_level_write = 0.0
        self._last_caps_check = time.time()
        self._noise_floor = 120.0
        self._pcm_buffer = bytearray()
        self._preroll: collections.deque[bytes] = collections.deque(maxlen=7)
        self._speech_started = False
        self._silence_sec = 0.0
        self._recording_sec = 0.0

        if COMMANDS_PATH.is_file():
            try:
                self.cmd_offset = COMMANDS_PATH.stat().st_size
            except OSError:
                self.cmd_offset = 0

    def _append_log(self, who: str, text: str, meta: str = "") -> None:
        with self._state_lock:
            entry = make_log_entry(who, text, meta=meta)
            log = list(self.state.get("log") or [])
            log.append(entry)
            self.state["log"] = log[-LOG_CAP:]

    def _sync_state_fields(self) -> None:
        _sync_cfg_caps_to_state(self.state, self.cfg, self.caps)
        self.state["pid"] = os.getpid()

    def _expire_pending_confirm_if_needed(self) -> None:
        with self._state_lock:
            pending = self.state.get("pending_confirm")
            if pending is not None and not _is_pending_confirm_active(pending):
                was_wf = pending.get("intent") == "workflow_step"
                self.state["pending_confirm"] = None
                if was_wf and isinstance(self.state.get("workflow"), dict):
                    wf = self.state["workflow"]
                    if wf.get("status") == "confirming":
                        wf["status"] = "cancelled"
                        wf["pending_step"] = None
                        wf["summary"] = "Confirmation timed out"
                self._append_log("INFO", "Confirmation timed out")
                if self.state.get("phase") == "confirming":
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
                else:
                    self.write_state(force=True)

    def write_state(self, force: bool = True) -> None:
        with self._state_lock:
            now = time.time()
            if not force and (now - self._last_beat_write) < BEAT_INTERVAL_SEC:
                return
            self._sync_state_fields()
            self.state["beat"] = now
            _atomic_write_json(STATE_PATH, self.state)
            self._last_beat_write = now

    def set_phase(self, phase: str, *, level: Optional[int] = None, error: Optional[str] = None) -> None:
        with self._state_lock:
            self.state["phase"] = phase if phase in VALID_PHASES else "off"
            if level is not None:
                self.state["level"] = max(0, min(100, int(level)))
            if error is not None:
                self.state["error"] = error
            elif phase != "error":
                self.state["error"] = ""
            self.write_state(force=True)

    def _refresh_caps_if_due(self) -> None:
        now = time.time()
        if now - self._last_caps_check >= 10.0:
            self.caps = detect_capabilities()
            self._last_caps_check = now

    def _reset_utterance_buffers(self) -> None:
        self._pcm_buffer.clear()
        self._preroll.clear()
        self._speech_started = False
        self._silence_sec = 0.0
        self._recording_sec = 0.0

    def _start_capture(self, mode_override: Optional[str] = None) -> None:
        if mode_override in {"ptt", "vad"}:
            self.cfg["capture_mode"] = mode_override
        self._refresh_caps_if_due()
        if self.cfg["backend"] == "gemini" and not self.caps["gemini_key_present"]:
            msg = "Gemini API key missing. Add GEMINI_API_KEY=... to ~/.config/herdr-voice-control/.env"
            self._append_log("ERR", msg)
            self.set_phase("error", level=0, error=msg)
            return
        if (
            self.cfg["backend"] == "local"
            and not self.caps["faster_whisper_installed"]
            and not self.caps["whisper_cli_installed"]
        ):
            msg = "Local Whisper not installed. Run: ~/.config/herdr-app/mods/voice-control/setup.sh"
            self._append_log("ERR", msg)
            self.set_phase("error", level=0, error=msg)
            return

        ctx = collect_context()
        self.state["target"] = resolve_target_info(self.pinned_target, self.cfg, ctx)
        self._reset_utterance_buffers()
        if self.capturer is not None:
            self.capturer.stop()
            self.capturer = None

        target_src = self.caps["echo_cancel_source"] or None
        if self.cfg["capture_mode"] == "vad" and target_src:
            capturer = AudioCapturer(target_source=target_src)
        else:
            capturer = AudioCapturer(target_source=None)

        try:
            capturer.start()
        except Exception as exc:
            msg = f"Audio capture failed: {exc}"
            self._append_log("ERR", msg)
            self.set_phase("error", level=0, error=msg)
            return

        self.capturer = capturer
        self.state["partial"] = ""
        self.set_phase("listening", level=0)

    def _stop_capture(self, *, process_pending: bool = True) -> None:
        if self.capturer is not None:
            self.capturer.stop()
            self.capturer = None
        pcm = bytes(self._pcm_buffer)
        had_speech = self._speech_started
        self._reset_utterance_buffers()
        if process_pending and len(pcm) >= SAMPLE_RATE * BYTES_PER_SAMPLE * 0.2 and (had_speech or len(pcm) >= SAMPLE_RATE):
            self._process_audio_utterance(pcm)
        if self.state["phase"] not in {"error", "confirming", "planning", "executing", "awaiting_answer"}:
            self.set_phase("off", level=0)

    def _process_audio_utterance(self, pcm_bytes: bytes) -> None:
        self.set_phase("transcribing", level=0)
        ctx = collect_context()
        target_info = resolve_target_info(self.pinned_target, self.cfg, ctx)
        self.state["target"] = target_info

        try:
            if self.cfg["backend"] == "gemini":
                api_key = voice_router.resolve_gemini_api_key()
                if not api_key:
                    raise RuntimeError(
                        "Gemini API key missing. Add GEMINI_API_KEY=... to ~/.config/herdr-voice-control/.env"
                    )
                wav_bytes = pcm_to_wav_bytes(pcm_bytes)
                decision = voice_router.transcribe_and_route_gemini(
                    wav_bytes,
                    ctx,
                    api_key,
                    model=self.cfg["gemini_model"],
                    route_mode=self.cfg["route_mode"],
                )
                transcript = str(decision.get("transcript") or decision.get("text") or "").strip()
            else:
                transcript = self.whisper.transcribe(pcm_bytes, self.cfg["whisper_model"])
                if not transcript:
                    self._append_log("INFO", "No speech transcribed")
                    self.write_state(force=True)
                    return
                self.state["last_transcript"] = transcript
                self._append_log("YOU", transcript, meta=target_info.get("label", ""))
                if self._handle_pending_confirm_utterance(transcript, ctx, target_info):
                    return
                if self._handle_awaiting_workflow_answer(transcript, ctx, target_info):
                    return
                self.set_phase("routing", level=0)
                decision = route_transcript(transcript, ctx, self.cfg["route_mode"], cfg=self.cfg)
                self._finish_decision(decision, ctx, target_info)
                return

            if not transcript:
                self._append_log("INFO", "No speech transcribed")
                self.write_state(force=True)
                return

            self.state["last_transcript"] = transcript
            self._append_log("YOU", transcript, meta=target_info.get("label", ""))
            if self._handle_pending_confirm_utterance(transcript, ctx, target_info):
                return
            if self._handle_awaiting_workflow_answer(transcript, ctx, target_info):
                return
            if (
                self.cfg["route_mode"] == "auto"
                and decision.get("intent") == "dictate"
                and voice_router._match_explicit_dictation(transcript, ctx) is None
                and self.cfg.get("jev_enabled", True)
                and voice_router.resolve_typesafe_api_key()
            ):
                self.set_phase("routing", level=0)
                jev_dec = voice_router.route_text_with_jev(
                    transcript,
                    ctx,
                    route_mode=self.cfg["route_mode"],
                    model=voice_router.resolve_jev_model(self.cfg.get("jev_model")),
                    intent_gate=float(self.cfg.get("jev_intent_gate", 0.70)),
                    destructive_gate=float(self.cfg.get("jev_destructive_gate", 0.85)),
                )
                if jev_dec is not None and jev_dec.get("intent") in {"command", "interrupt", "dictate", "workflow"}:
                    decision = jev_dec
            if (
                decision.get("intent") == "workflow"
                and not self.cfg.get("workflow_enabled", True)
                and self.cfg["route_mode"] != "workflow"
            ):
                decision = voice_router._decision(
                    "dictate",
                    text=transcript,
                    reason="workflow disabled fallback",
                    transcript=transcript,
                )
            self._finish_decision(decision, ctx, target_info)
        except Exception as exc:
            msg = str(exc)
            self._append_log("ERR", msg)
            self.set_phase("error", level=0, error=msg)

    def _execute_decision_now(
        self,
        decision: dict[str, Any],
        ctx: dict[str, Any],
        target_info: dict[str, str],
    ) -> bool:
        self.set_phase("executing", level=0)
        ok, summary, tts_phrase = execute_decision(decision, ctx, target_info)
        intent = decision.get("intent", "noop")
        meta = str(decision.get("terminal") or target_info.get("label") or "")
        if not ok:
            self._append_log("ERR", summary, meta=meta)
            self.set_phase("error", level=0, error=summary)
            return False
        if intent == "dictate":
            self._append_log("DICTATE", summary, meta=meta)
        elif intent in {"command", "interrupt"}:
            self._append_log("CMD", summary, meta=meta)
        else:
            self._append_log("INFO", summary, meta=meta)
        self.write_state(force=True)

        if self.cfg["tts_enabled"] and tts_phrase and self.tts.available():
            self._speak(tts_phrase)
        return True

    def _handle_pending_confirm_utterance(
        self,
        transcript: str,
        ctx: dict[str, Any],
        target_info: dict[str, str],
    ) -> bool:
        self._expire_pending_confirm_if_needed()
        pending = self.state.get("pending_confirm")
        if not _is_pending_confirm_active(pending):
            return False
        api_key_arg: Optional[str] = None if self.cfg.get("jev_enabled", True) else ""
        reply = voice_router.classify_confirm_reply(
            transcript,
            api_key=api_key_arg,
            model=voice_router.resolve_jev_model(self.cfg.get("jev_model")),
        )
        if reply == "confirm":
            self.state["pending_confirm"] = None
            if pending.get("intent") == "workflow_step":
                wf = self.state.get("workflow")
                if isinstance(wf, dict) and wf.get("status") == "confirming":
                    self._start_workflow_thread(wf, ctx, target_info, approved_pending_step=True)
                else:
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
                return True
            ok = self._execute_decision_now(_decision_from_pending(pending), ctx, target_info)
            if ok and self.state["phase"] != "error":
                self.set_phase("listening" if self.capturer is not None else "off", level=0)
            return True
        if reply == "cancel":
            self.state["pending_confirm"] = None
            if pending.get("intent") == "workflow_step" and isinstance(self.state.get("workflow"), dict):
                wf = self.state["workflow"]
                wf["status"] = "cancelled"
                wf["pending_step"] = None
                wf["summary"] = f"Cancelled {pending.get('summary') or 'workflow step'}"
            self._append_log("INFO", "Cancelled", meta=str(pending.get("summary") or ""))
            self.set_phase("listening" if self.capturer is not None else "off", level=0)
            if self.cfg["tts_enabled"] and self.tts.available():
                self._speak("Cancelled")
                if self.state["phase"] != "error":
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
            return True
        self._append_log("INFO", "Confirmation unclear; say yes to confirm or no to cancel")
        self.set_phase("confirming", level=0)
        return True

    def _abort_workflow(self, reason: str = "Workflow cancelled") -> None:
        self._workflow_cancel.set()
        with self._state_lock:
            self._workflow_gen += 1
            wf = self.state.get("workflow")
            if isinstance(wf, dict) and voice_workflow.is_workflow_active(wf):
                wf = copy.deepcopy(wf)
                wf["status"] = "cancelled"
                wf["pending_step"] = None
                wf["question"] = ""
                wf["question_options"] = []
                wf["summary"] = reason
                wf["updated_at"] = time.time()
                self.state["workflow"] = wf
            pending = self.state.get("pending_confirm")
            if isinstance(pending, dict) and pending.get("intent") == "workflow_step":
                self.state["pending_confirm"] = None
            self._append_log("INFO", reason)
            if self.state.get("phase") in {"planning", "executing", "confirming", "awaiting_answer"}:
                self.set_phase("listening" if self.capturer is not None else "off", level=0)
            else:
                self.write_state(force=True)

    def _drain_tts_queue(self) -> None:
        while True:
            try:
                phrase = self._tts_queue.get_nowait()
            except queue.Empty:
                break
            if not phrase or not self.cfg.get("tts_enabled") or not self.tts.available():
                continue
            self._speak(phrase)
            with self._state_lock:
                cur_wf = self.state.get("workflow")
                cur_st = str(cur_wf.get("status") or "") if isinstance(cur_wf, dict) else ""
                if cur_st == "confirming" and _is_pending_confirm_active(self.state.get("pending_confirm")):
                    self.set_phase("confirming", level=0)
                elif cur_st == "awaiting_answer":
                    self.set_phase("awaiting_answer", level=0)
                elif self.state.get("phase") == "speaking":
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)

    def _handle_awaiting_workflow_answer(
        self,
        transcript: str,
        ctx: dict[str, Any],
        target_info: dict[str, str],
    ) -> bool:
        wf = self.state.get("workflow")
        if not isinstance(wf, dict) or wf.get("status") != "awaiting_answer":
            return False
        norm = voice_router._normalize_text(transcript)
        if norm in {"cancel", "abort", "stop", "cancel workflow", "abort workflow", "stop workflow", "never mind"}:
            self._abort_workflow("Workflow cancelled")
            return True
        wf_copy = copy.deepcopy(wf)
        answers = list(wf_copy.get("user_answers") or [])
        answers.append({"question": str(wf_copy.get("question") or ""), "answer": transcript.strip()})
        wf_copy["user_answers"] = answers
        wf_copy["question"] = ""
        wf_copy["question_options"] = []
        self._start_workflow_thread(wf_copy, ctx, target_info, approved_pending_step=False)
        return True

    def _on_workflow_update(self, gen: int, wf_state: dict[str, Any]) -> None:
        with self._state_lock:
            if gen != self._workflow_gen:
                return
            self.state["workflow"] = copy.deepcopy(wf_state)
            st = str(wf_state.get("status") or "")
            if st == "planning":
                self.state["phase"] = "planning"
                self.state["error"] = ""
            elif st == "running":
                self.state["phase"] = "executing"
                self.state["error"] = ""
            elif st == "confirming":
                self.state["phase"] = "confirming"
                self.state["error"] = ""
            elif st == "awaiting_answer":
                self.state["phase"] = "awaiting_answer"
                self.state["error"] = ""
            self.write_state(force=True)

    def _start_workflow_thread(
        self,
        wf: dict[str, Any],
        ctx: dict[str, Any],
        target_info: dict[str, str],
        *,
        approved_pending_step: bool = False,
    ) -> None:
        if self._workflow_thread is not None and self._workflow_thread.is_alive():
            self._workflow_cancel.set()
            if threading.current_thread() is not self._workflow_thread:
                self._workflow_thread.join(timeout=1.5)
        cancel_ev = threading.Event()
        self._workflow_cancel = cancel_ev
        cfg_snapshot = dict(self.cfg)
        wf_local = copy.deepcopy(wf)
        with self._state_lock:
            self._workflow_gen += 1
            gen = self._workflow_gen
            self.state["pending_confirm"] = None
            self.state["workflow"] = copy.deepcopy(wf_local)
            self.state["phase"] = "executing" if approved_pending_step else "planning"
            self.state["error"] = ""
            self.write_state(force=True)

        def _worker() -> None:
            try:
                result_wf = voice_workflow.run_workflow_loop(
                    wf_local,
                    cfg=cfg_snapshot,
                    initial_context=ctx,
                    target_info=target_info,
                    collect_context_fn=collect_context,
                    on_update=lambda cur: self._on_workflow_update(gen, cur),
                    cancel_event=cancel_ev,
                    approved_pending_step=approved_pending_step,
                )
            except Exception as exc:
                wf_local["status"] = "failed"
                wf_local["error"] = str(exc)
                wf_local["summary"] = str(exc)
                result_wf = wf_local

            if cancel_ev.is_set() and result_wf.get("status") != "cancelled":
                result_wf["status"] = "cancelled"
                result_wf["summary"] = "Workflow cancelled"

            tts_to_speak = ""
            with self._state_lock:
                if gen != self._workflow_gen:
                    return
                snap = copy.deepcopy(result_wf)
                self.state["workflow"] = snap
                st = str(snap.get("status") or "")
                meta = str(snap.get("provider") or target_info.get("label") or "")
                if st == "confirming":
                    pending = _build_workflow_pending_confirm(snap)
                    self.state["pending_confirm"] = pending
                    prompt = f"Confirm {pending['summary']}?"
                    self._append_log("CONFIRM", prompt, meta=meta)
                    self.set_phase("confirming", level=0)
                    tts_to_speak = prompt
                elif st == "awaiting_answer":
                    q = str(snap.get("question") or "Clarification needed")
                    self._append_log("WORKFLOW", f"Question: {q}", meta=meta)
                    self.set_phase("awaiting_answer", level=0)
                    tts_to_speak = str(snap.get("tts") or q)
                elif st == "completed":
                    if isinstance(self.state.get("pending_confirm"), dict) and self.state["pending_confirm"].get("intent") == "workflow_step":
                        self.state["pending_confirm"] = None
                    summary = str(snap.get("summary") or "Workflow completed")
                    self._append_log("WORKFLOW", summary, meta=meta)
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
                    tts_to_speak = str(snap.get("tts") or summary)
                elif st == "cancelled":
                    if isinstance(self.state.get("pending_confirm"), dict) and self.state["pending_confirm"].get("intent") == "workflow_step":
                        self.state["pending_confirm"] = None
                    self._append_log("INFO", str(snap.get("summary") or "Workflow cancelled"), meta=meta)
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
                else:
                    if isinstance(self.state.get("pending_confirm"), dict) and self.state["pending_confirm"].get("intent") == "workflow_step":
                        self.state["pending_confirm"] = None
                    err = str(snap.get("error") or snap.get("summary") or "Workflow failed")
                    self._append_log("ERR", err, meta=meta)
                    self.set_phase("error", level=0, error=err)

            if tts_to_speak:
                self._tts_queue.put(tts_to_speak)

        t = threading.Thread(target=_worker, name="herdr-voice-workflow", daemon=True)
        self._workflow_thread = t
        t.start()

    def _finish_decision(
        self,
        decision: dict[str, Any],
        ctx: dict[str, Any],
        target_info: dict[str, str],
    ) -> bool:
        if decision.get("intent") == "workflow":
            goal = str(decision.get("text") or self.state.get("last_transcript") or "").strip()
            if not goal:
                self._append_log("INFO", "Empty workflow goal skipped")
                return True
            wf = voice_workflow.create_workflow_state(
                goal,
                target_info=target_info,
                max_steps=int(self.cfg.get("workflow_max_steps", voice_workflow.DEFAULT_MAX_STEPS)),
            )
            self._append_log("WORKFLOW", f"Starting workflow: {goal}", meta=target_info.get("label", ""))
            self._start_workflow_thread(wf, ctx, target_info, approved_pending_step=False)
            return True
        if _should_confirm_decision(decision, self.cfg):
            pending = _build_pending_confirm(
                decision,
                target_info,
                transcript=str(self.state.get("last_transcript") or ""),
            )
            self.state["pending_confirm"] = pending
            prompt = f"Confirm {pending['summary']}?"
            self._append_log("CONFIRM", prompt, meta=target_info.get("label", ""))
            self.set_phase("confirming", level=0)
            if self.cfg["tts_enabled"] and self.tts.available():
                self._speak(prompt)
                if _is_pending_confirm_active(self.state.get("pending_confirm")):
                    self.set_phase("confirming", level=0)
            return True
        return self._execute_decision_now(decision, ctx, target_info)

    def _clear_skip_file(self) -> None:
        try:
            SKIP_PATH.unlink(missing_ok=True)
        except OSError:
            pass

    def _speak(self, text: str) -> None:
        self._clear_skip_file()
        wav_path: Optional[str] = None
        play_proc: Optional[subprocess.Popen[bytes]] = None
        try:
            self.set_phase("speaking", level=0)
            self._append_log("TTS", text)
            self.write_state(force=True)
            wav_path = self.tts.synthesize_wav(
                text,
                voice=self.cfg["kokoro_voice"],
                speed=self.cfg["kokoro_speed"],
            )
            if not wav_path or not shutil.which("pw-play"):
                return
            play_proc = subprocess.Popen(["pw-play", wav_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            barge_hits = 0
            while play_proc.poll() is None and self.running:
                if SKIP_PATH.exists():
                    self._clear_skip_file()
                    play_proc.terminate()
                    break
                for cmd_obj in self._drain_commands():
                    action = cmd_obj.get("action")
                    if action in {"skip", "skip_tts", "stop", "ptt_stop", "quit"}:
                        play_proc.terminate()
                        if action in {"stop", "ptt_stop", "quit"}:
                            self._handle_command(cmd_obj)
                        return
                    self._handle_command(cmd_obj)
                if self.capturer is not None:
                    chunk = self.capturer.read_chunk(timeout=0.04)
                    if chunk and self.cfg["capture_mode"] == "vad" and self.caps["echo_cancel"]:
                        rms, level = pcm_rms_and_level(chunk)
                        self.state["level"] = level
                        if rms > max(self._noise_floor * 3.5, 950.0):
                            barge_hits += 1
                            if barge_hits >= 3:
                                play_proc.terminate()
                                self._pcm_buffer.extend(chunk)
                                self._speech_started = True
                                self._silence_sec = 0.0
                                self.set_phase("hearing", level=level)
                                return
                        else:
                            barge_hits = 0
                else:
                    time.sleep(0.05)
        except Exception as exc:
            self._append_log("ERR", f"TTS error: {exc}")
        finally:
            if play_proc is not None and play_proc.poll() is None:
                try:
                    play_proc.terminate()
                    play_proc.wait(timeout=0.5)
                except (OSError, subprocess.SubprocessError):
                    pass
            if wav_path:
                try:
                    os.unlink(wav_path)
                except OSError:
                    pass

    def _drain_commands(self) -> list[dict[str, Any]]:
        if not COMMANDS_PATH.is_file():
            return []
        try:
            size = COMMANDS_PATH.stat().st_size
            if size < self.cmd_offset:
                self.cmd_offset = 0
            if size == self.cmd_offset:
                return []
            with open(COMMANDS_PATH, "r", encoding="utf-8", errors="replace") as fh:
                fh.seek(self.cmd_offset)
                data = fh.read()
                self.cmd_offset = fh.tell()
        except OSError:
            return []

        out: list[dict[str, Any]] = []
        for line in data.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except json.JSONDecodeError:
                continue
        return out

    def _handle_command(self, cmd_obj: dict[str, Any]) -> None:
        action = str(cmd_obj.get("action") or "").strip().lower()
        payload = cmd_obj.get("payload") if isinstance(cmd_obj.get("payload"), dict) else {}

        if action in {"start", "ptt_start"}:
            if "target" in payload:
                self.pinned_target = payload.get("target")
            mode_override = "ptt" if action == "ptt_start" else payload.get("capture_mode")
            self._start_capture(mode_override=mode_override)
        elif action in {"stop", "ptt_stop"}:
            self._stop_capture(process_pending=True)
        elif action == "toggle":
            if self.state["phase"] in {"listening", "hearing", "speaking"}:
                self._stop_capture(process_pending=True)
            else:
                if "target" in payload:
                    self.pinned_target = payload.get("target")
                self._start_capture()
        elif action in {"skip", "skip_tts"}:
            SKIP_PATH.touch()
        elif action == "set_config":
            merged = dict(self.cfg)
            merged.update(payload)
            self.cfg = save_config(merged)
            self.caps = detect_capabilities()
            self.write_state(force=True)
        elif action == "run_text":
            phrase = str(payload.get("text") or "").strip()
            if not phrase:
                return
            route_mode = str(payload.get("route_mode") or self.cfg["route_mode"])
            target = payload.get("target", self.pinned_target)
            ctx = collect_context()
            target_info = resolve_target_info(target, self.cfg, ctx)
            self.state["target"] = target_info
            self.state["last_transcript"] = phrase
            self._append_log("YOU", phrase, meta=target_info.get("label", ""))
            if self._handle_awaiting_workflow_answer(phrase, ctx, target_info):
                return
            with self._state_lock:
                if self.state.get("pending_confirm") is not None:
                    self.state["pending_confirm"] = None
            self.set_phase("routing", level=0)
            decision = route_transcript(phrase, ctx, route_mode, cfg=self.cfg)
            prev_phase = "listening" if self.capturer is not None else "off"
            self._finish_decision(decision, ctx, target_info)
            if self.state["phase"] not in {"error", "confirming", "planning", "executing", "awaiting_answer"}:
                self.set_phase(prev_phase, level=0)
        elif action == "answer_workflow":
            ans = str(payload.get("answer") or payload.get("text") or "").strip()
            if not ans:
                return
            ctx = collect_context()
            target_info = resolve_target_info(self.pinned_target, self.cfg, ctx)
            self.state["target"] = target_info
            self.state["last_transcript"] = ans
            self._append_log("YOU", ans, meta="workflow answer")
            self._handle_awaiting_workflow_answer(ans, ctx, target_info)
        elif action == "abort_workflow":
            self._abort_workflow("Workflow cancelled")
        elif action == "clear_workflow":
            with self._state_lock:
                wf = self.state.get("workflow")
                if isinstance(wf, dict) and not voice_workflow.is_workflow_active(wf):
                    self._workflow_gen += 1
                    self.state["workflow"] = None
                    self.write_state(force=True)
        elif action == "confirm":
            self._expire_pending_confirm_if_needed()
            pending = self.state.get("pending_confirm")
            req_id = payload.get("id")
            if not isinstance(pending, dict):
                self._append_log("INFO", "No pending action to confirm")
                self.set_phase("listening" if self.capturer is not None else "off", level=0)
                return
            if req_id and pending.get("id") != req_id:
                return
            self.state["pending_confirm"] = None
            ctx = collect_context()
            target_info = resolve_target_info(self.pinned_target, self.cfg, ctx)
            if pending.get("intent") == "workflow_step":
                wf = self.state.get("workflow")
                if isinstance(wf, dict) and wf.get("status") == "confirming":
                    self._start_workflow_thread(wf, ctx, target_info, approved_pending_step=True)
                else:
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
                return
            ok = self._execute_decision_now(_decision_from_pending(pending), ctx, target_info)
            if ok and self.state["phase"] != "error":
                self.set_phase("listening" if self.capturer is not None else "off", level=0)
        elif action == "cancel":
            pending = self.state.get("pending_confirm")
            req_id = payload.get("id")
            if req_id and isinstance(pending, dict) and pending.get("id") != req_id:
                return
            summary = pending.get("summary", "") if isinstance(pending, dict) else ""
            was_wf = isinstance(pending, dict) and pending.get("intent") == "workflow_step"
            self.state["pending_confirm"] = None
            if was_wf and isinstance(self.state.get("workflow"), dict):
                wf = self.state["workflow"]
                wf["status"] = "cancelled"
                wf["pending_step"] = None
                wf["summary"] = f"Cancelled {summary or 'workflow step'}"
                wf["updated_at"] = time.time()
            self._append_log("INFO", "Cancelled", meta=str(summary))
            self.set_phase("listening" if self.capturer is not None else "off", level=0)
            if self.cfg["tts_enabled"] and self.tts.available():
                self._speak("Cancelled")
                if self.state["phase"] != "error":
                    self.set_phase("listening" if self.capturer is not None else "off", level=0)
        elif action == "quit":
            self._workflow_cancel.set()
            self._stop_capture(process_pending=False)
            self.running = False

    def _step_audio(self) -> None:
        if self.capturer is None:
            time.sleep(0.05)
            return

        if self.capturer.error:
            err = self.capturer.error
            self._stop_capture(process_pending=False)
            self._append_log("ERR", err)
            self.set_phase("error", level=0, error=err)
            return

        chunk = self.capturer.read_chunk(timeout=0.05)
        if chunk is None:
            return

        rms, level = pcm_rms_and_level(chunk)
        now = time.time()
        self.state["level"] = level
        if now - self._last_level_write >= 0.12:
            self.write_state(force=True)
            self._last_level_write = now

        dt = CHUNK_SAMPLES / float(SAMPLE_RATE)
        self._recording_sec += dt
        speech_threshold = max(self._noise_floor * 2.4, 420.0)
        is_speech = rms >= speech_threshold
        mode = self.cfg["capture_mode"]

        if mode == "ptt":
            self._pcm_buffer.extend(chunk)
            if is_speech:
                if not self._speech_started:
                    self._speech_started = True
                    self.set_phase("hearing", level=level)
                self._silence_sec = 0.0
            else:
                if self._speech_started:
                    self._silence_sec += dt
                    auto_stop = float(self.cfg["ptt_auto_stop_sec"])
                    if auto_stop > 0.0 and self._silence_sec >= auto_stop:
                        self._stop_capture(process_pending=True)
                        return
                else:
                    self._noise_floor = 0.92 * self._noise_floor + 0.08 * min(rms, 600.0)
            if self._recording_sec >= 45.0:
                self._stop_capture(process_pending=True)
            return

        # VAD open-mic mode
        if not self._speech_started:
            self._preroll.append(chunk)
            if is_speech:
                self._speech_started = True
                self._silence_sec = 0.0
                for pre in self._preroll:
                    self._pcm_buffer.extend(pre)
                self._preroll.clear()
                self.set_phase("hearing", level=level)
            else:
                self._noise_floor = 0.95 * self._noise_floor + 0.05 * min(rms, 600.0)
        else:
            self._pcm_buffer.extend(chunk)
            if is_speech:
                self._silence_sec = 0.0
            else:
                self._silence_sec += dt
                if self._silence_sec >= float(self.cfg["vad_pause_sec"]) or self._recording_sec >= 30.0:
                    pcm = bytes(self._pcm_buffer)
                    self._reset_utterance_buffers()
                    self._process_audio_utterance(pcm)
                    if (
                        self.running
                        and self.capturer is not None
                        and self.cfg["capture_mode"] == "vad"
                        and self.state["phase"] not in {"error", "confirming", "planning", "executing", "awaiting_answer"}
                    ):
                        self.set_phase("listening", level=0)

    def run_forever(self) -> int:
        lock_fh = open(LOCK_PATH, "a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("voice_worker already running", file=sys.stderr)
                return 0

            def _handle_sig(_signum: int, _frame: Any) -> None:
                self.running = False

            signal.signal(signal.SIGINT, _handle_sig)
            signal.signal(signal.SIGTERM, _handle_sig)

            init_wf = self.state.get("workflow")
            init_phase = "awaiting_answer" if isinstance(init_wf, dict) and init_wf.get("status") == "awaiting_answer" else "off"
            self.set_phase(init_phase, level=0)
            while self.running:
                self._refresh_caps_if_due()
                self._expire_pending_confirm_if_needed()
                for cmd_obj in self._drain_commands():
                    self._handle_command(cmd_obj)
                    if not self.running:
                        break
                if not self.running:
                    break
                self._drain_tts_queue()
                self._step_audio()
                self.write_state(force=False)
            return 0
        finally:
            self._stop_capture(process_pending=False)
            self.set_phase("off", level=0)
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_fh.close()


def handle_status() -> int:
    ensure_runtime_dirs()
    cfg = load_config()
    caps = detect_capabilities()
    st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
    _sync_cfg_caps_to_state(st, cfg, caps)
    if not STATE_PATH.is_file():
        _atomic_write_json(STATE_PATH, st)
    out = {
        "worker_alive": is_worker_lock_held(),
        "config": cfg,
        "state": st,
        "capabilities": caps,
    }
    print(json.dumps(out, indent=2))
    return 0


def _run_workflow_oneshot(
    wf: dict[str, Any],
    *,
    st: dict[str, Any],
    cfg: dict[str, Any],
    ctx: dict[str, Any],
    target_info: dict[str, str],
    approved_pending_step: bool = False,
) -> dict[str, Any]:
    log = list(st.get("log") or [])

    def _persist(cur_wf: dict[str, Any]) -> None:
        st["workflow"] = cur_wf
        wf_st = str(cur_wf.get("status") or "")
        if wf_st == "planning":
            st["phase"] = "planning"
        elif wf_st == "running":
            st["phase"] = "executing"
        elif wf_st == "confirming":
            st["phase"] = "confirming"
        elif wf_st == "awaiting_answer":
            st["phase"] = "awaiting_answer"
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)

    result_wf = voice_workflow.run_workflow_loop(
        wf,
        cfg=cfg,
        initial_context=ctx,
        target_info=target_info,
        collect_context_fn=collect_context,
        on_update=_persist,
        approved_pending_step=approved_pending_step,
    )
    st["workflow"] = result_wf
    wf_st = str(result_wf.get("status") or "")
    meta = str(result_wf.get("provider") or target_info.get("label") or "")

    if wf_st == "confirming":
        pending = _build_workflow_pending_confirm(result_wf)
        prompt = f"Confirm {pending['summary']}?"
        st["pending_confirm"] = pending
        st["phase"] = "confirming"
        st["error"] = ""
        log.append(make_log_entry("CONFIRM", prompt, meta=meta))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        _speak_oneshot(prompt, cfg)
        return {
            "ok": True,
            "needs_confirm": True,
            "pending_confirm": pending,
            "workflow": result_wf,
            "summary": prompt,
            "target": target_info,
        }

    if wf_st == "awaiting_answer":
        question = str(result_wf.get("question") or "Clarification needed")
        st["pending_confirm"] = None
        st["phase"] = "awaiting_answer"
        st["error"] = ""
        log.append(make_log_entry("WORKFLOW", f"Question: {question}", meta=meta))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        _speak_oneshot(str(result_wf.get("tts") or question), cfg)
        return {
            "ok": True,
            "awaiting_answer": True,
            "question": question,
            "workflow": result_wf,
            "summary": question,
            "target": target_info,
        }

    if wf_st == "completed":
        summary = str(result_wf.get("summary") or "Workflow completed")
        st["pending_confirm"] = None
        st["phase"] = "off"
        st["error"] = ""
        log.append(make_log_entry("WORKFLOW", summary, meta=meta))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        _speak_oneshot(str(result_wf.get("tts") or summary), cfg)
        return {
            "ok": True,
            "workflow": result_wf,
            "summary": summary,
            "target": target_info,
        }

    err = str(result_wf.get("error") or result_wf.get("summary") or "Workflow failed")
    st["pending_confirm"] = None
    st["phase"] = "error" if wf_st == "failed" else "off"
    st["error"] = err if wf_st == "failed" else ""
    log.append(make_log_entry("ERR" if wf_st == "failed" else "INFO", err, meta=meta))
    st["log"] = log[-LOG_CAP:]
    _atomic_write_json(STATE_PATH, st)
    return {
        "ok": wf_st != "failed",
        "workflow": result_wf,
        "summary": err,
        "target": target_info,
    }


def run_text_oneshot(
    phrase: str,
    *,
    target: Any = None,
    route_mode: Optional[str] = None,
) -> dict[str, Any]:
    ensure_runtime_dirs()
    cfg = load_config()
    caps = detect_capabilities()
    ctx = collect_context()
    mode = str(route_mode or cfg["route_mode"])
    target_info = resolve_target_info(target, cfg, ctx)

    st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
    _sync_cfg_caps_to_state(st, cfg, caps)
    st["last_transcript"] = phrase
    st["target"] = target_info
    if not _is_pending_confirm_active(st.get("pending_confirm")):
        st["pending_confirm"] = None
    log = list(st.get("log") or [])
    log.append(make_log_entry("YOU", phrase, meta=target_info.get("label", "")))
    st["log"] = log[-LOG_CAP:]

    existing_wf = st.get("workflow")
    if isinstance(existing_wf, dict) and existing_wf.get("status") == "awaiting_answer":
        norm = voice_router._normalize_text(phrase)
        if norm in {"cancel", "abort", "stop", "cancel workflow", "abort workflow", "stop workflow", "never mind"}:
            existing_wf["status"] = "cancelled"
            existing_wf["question"] = ""
            existing_wf["question_options"] = []
            existing_wf["summary"] = "Workflow cancelled"
            st["phase"] = "off"
            st["error"] = ""
            log.append(make_log_entry("INFO", "Workflow cancelled"))
            st["log"] = log[-LOG_CAP:]
            _atomic_write_json(STATE_PATH, st)
            return {"ok": True, "workflow": existing_wf, "summary": "Workflow cancelled", "target": target_info}
        answers = list(existing_wf.get("user_answers") or [])
        answers.append({"question": str(existing_wf.get("question") or ""), "answer": phrase.strip()})
        existing_wf["user_answers"] = answers
        existing_wf["question"] = ""
        existing_wf["question_options"] = []
        return _run_workflow_oneshot(existing_wf, st=st, cfg=cfg, ctx=ctx, target_info=target_info)

    decision = route_transcript(phrase, ctx, mode, cfg=cfg)
    st["pending_confirm"] = None

    if decision.get("intent") == "workflow":
        goal = str(decision.get("text") or phrase).strip()
        wf = voice_workflow.create_workflow_state(
            goal,
            target_info=target_info,
            max_steps=int(cfg.get("workflow_max_steps", voice_workflow.DEFAULT_MAX_STEPS)),
        )
        log.append(make_log_entry("WORKFLOW", f"Starting workflow: {goal}", meta=target_info.get("label", "")))
        st["log"] = log[-LOG_CAP:]
        res = _run_workflow_oneshot(wf, st=st, cfg=cfg, ctx=ctx, target_info=target_info)
        res["decision"] = decision
        return res

    if _should_confirm_decision(decision, cfg):
        pending = _build_pending_confirm(decision, target_info, transcript=phrase)
        prompt = f"Confirm {pending['summary']}?"
        st["pending_confirm"] = pending
        st["phase"] = "confirming"
        st["error"] = ""
        log.append(make_log_entry("CONFIRM", prompt, meta=target_info.get("label", "")))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        _speak_oneshot(prompt, cfg)
        return {
            "ok": True,
            "needs_confirm": True,
            "pending_confirm": pending,
            "summary": prompt,
            "decision": decision,
            "target": target_info,
        }

    ok, summary, tts_phrase = execute_decision(decision, ctx, target_info)
    if not ok:
        st["phase"] = "error"
        st["error"] = summary
        log.append(make_log_entry("ERR", summary, meta=target_info.get("label", "")))
    else:
        st["phase"] = "off"
        st["error"] = ""
        intent = decision.get("intent", "noop")
        who = "DICTATE" if intent == "dictate" else ("CMD" if intent in {"command", "interrupt"} else "INFO")
        log.append(make_log_entry(who, summary, meta=str(decision.get("terminal") or target_info.get("label") or "")))
    st["log"] = log[-LOG_CAP:]
    _atomic_write_json(STATE_PATH, st)

    if ok and tts_phrase:
        _speak_oneshot(tts_phrase, cfg)

    return {"ok": ok, "summary": summary, "decision": decision, "target": target_info}


def handle_ctl(action: str, payload_raw: Optional[str]) -> int:
    ensure_runtime_dirs()
    act = action.strip().lower()
    payload: dict[str, Any] = {}
    if payload_raw:
        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict):
                payload = parsed
        except json.JSONDecodeError as exc:
            print(f"Invalid --payload JSON: {exc}", file=sys.stderr)
            return 2

    if act == "set_config":
        cfg = load_config()
        cfg.update(payload)
        saved = save_config(cfg)
        caps = detect_capabilities()
        st = _read_json_file(STATE_PATH) or default_state(saved, caps)
        _sync_cfg_caps_to_state(st, saved, caps)
        _atomic_write_json(STATE_PATH, st)

    if act in {"skip", "skip_tts"}:
        SKIP_PATH.touch()

    if act == "run_text" and not is_worker_lock_held():
        phrase = str(payload.get("text") or "").strip()
        if not phrase:
            print("Missing text in run_text payload", file=sys.stderr)
            return 2
        res = run_text_oneshot(
            phrase,
            target=payload.get("target"),
            route_mode=payload.get("route_mode"),
        )
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1

    if act == "confirm" and not is_worker_lock_held():
        cfg = load_config()
        caps = detect_capabilities()
        st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
        _sync_cfg_caps_to_state(st, cfg, caps)
        pending = st.get("pending_confirm")
        req_id = payload.get("id")
        log = list(st.get("log") or [])
        if not isinstance(pending, dict) or (req_id and pending.get("id") != req_id):
            st["pending_confirm"] = None
            st["phase"] = "off"
            log.append(make_log_entry("INFO", "No pending action to confirm"))
            st["log"] = log[-LOG_CAP:]
            _atomic_write_json(STATE_PATH, st)
            print(json.dumps({"ok": False, "summary": "No pending action to confirm"}, indent=2))
            return 1
        if not _is_pending_confirm_active(pending):
            st["pending_confirm"] = None
            st["phase"] = "off"
            st["error"] = "Confirmation timed out"
            log.append(make_log_entry("INFO", "Confirmation timed out"))
            st["log"] = log[-LOG_CAP:]
            _atomic_write_json(STATE_PATH, st)
            print(json.dumps({"ok": False, "summary": "Confirmation timed out"}, indent=2))
            return 1

        st["pending_confirm"] = None
        ctx = collect_context()
        target_info = resolve_target_info(None, cfg, ctx)
        if pending.get("intent") == "workflow_step":
            wf = st.get("workflow")
            if not isinstance(wf, dict) or wf.get("status") != "confirming":
                st["phase"] = "off"
                _atomic_write_json(STATE_PATH, st)
                print(json.dumps({"ok": False, "summary": "No paused workflow step"}, indent=2))
                return 1
            res = _run_workflow_oneshot(
                wf,
                st=st,
                cfg=cfg,
                ctx=ctx,
                target_info=target_info,
                approved_pending_step=True,
            )
            print(json.dumps(res, indent=2))
            return 0 if res.get("ok") else 1
        decision = _decision_from_pending(pending)
        ok, summary, tts_phrase = execute_decision(decision, ctx, target_info)
        if not ok:
            st["phase"] = "error"
            st["error"] = summary
            log.append(make_log_entry("ERR", summary, meta=target_info.get("label", "")))
        else:
            st["phase"] = "off"
            st["error"] = ""
            log.append(make_log_entry("CMD", summary, meta=str(decision.get("terminal") or target_info.get("label") or "")))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        if ok and tts_phrase:
            _speak_oneshot(tts_phrase, cfg)
        print(json.dumps({"ok": ok, "summary": summary, "decision": decision}, indent=2))
        return 0 if ok else 1

    if act == "cancel" and not is_worker_lock_held():
        cfg = load_config()
        caps = detect_capabilities()
        st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
        _sync_cfg_caps_to_state(st, cfg, caps)
        pending = st.get("pending_confirm")
        req_id = payload.get("id")
        if req_id and isinstance(pending, dict) and pending.get("id") != req_id:
            print(json.dumps({"ok": False, "summary": "Confirmation ID mismatch"}, indent=2))
            return 1
        summary = pending.get("summary", "") if isinstance(pending, dict) else ""
        was_wf = isinstance(pending, dict) and pending.get("intent") == "workflow_step"
        st["pending_confirm"] = None
        if was_wf and isinstance(st.get("workflow"), dict):
            wf = st["workflow"]
            wf["status"] = "cancelled"
            wf["pending_step"] = None
            wf["summary"] = f"Cancelled {summary or 'workflow step'}"
            wf["updated_at"] = time.time()
        st["phase"] = "off"
        st["error"] = ""
        log = list(st.get("log") or [])
        log.append(make_log_entry("INFO", "Cancelled", meta=str(summary)))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        _speak_oneshot("Cancelled", cfg)
        print(json.dumps({"ok": True, "summary": "Cancelled"}, indent=2))
        return 0

    if act == "answer_workflow" and not is_worker_lock_held():
        ans = str(payload.get("answer") or payload.get("text") or "").strip()
        if not ans:
            print("Missing answer in answer_workflow payload", file=sys.stderr)
            return 2
        st = _read_json_file(STATE_PATH) or {}
        existing_wf = st.get("workflow")
        if not isinstance(existing_wf, dict) or existing_wf.get("status") != "awaiting_answer":
            print(json.dumps({"ok": False, "summary": "No workflow awaiting answer"}, indent=2))
            return 1
        res = run_text_oneshot(ans)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if act == "abort_workflow" and not is_worker_lock_held():
        cfg = load_config()
        caps = detect_capabilities()
        st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
        _sync_cfg_caps_to_state(st, cfg, caps)
        wf = st.get("workflow")
        if isinstance(wf, dict) and voice_workflow.is_workflow_active(wf):
            wf["status"] = "cancelled"
            wf["pending_step"] = None
            wf["question"] = ""
            wf["question_options"] = []
            wf["summary"] = "Workflow cancelled"
            wf["updated_at"] = time.time()
        if isinstance(st.get("pending_confirm"), dict) and st["pending_confirm"].get("intent") == "workflow_step":
            st["pending_confirm"] = None
        st["phase"] = "off"
        st["error"] = ""
        log = list(st.get("log") or [])
        log.append(make_log_entry("INFO", "Workflow cancelled"))
        st["log"] = log[-LOG_CAP:]
        _atomic_write_json(STATE_PATH, st)
        print(json.dumps({"ok": True, "summary": "Workflow cancelled"}, indent=2))
        return 0

    if act == "clear_workflow" and not is_worker_lock_held():
        cfg = load_config()
        caps = detect_capabilities()
        st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
        _sync_cfg_caps_to_state(st, cfg, caps)
        wf = st.get("workflow")
        if isinstance(wf, dict) and not voice_workflow.is_workflow_active(wf):
            st["workflow"] = None
            _atomic_write_json(STATE_PATH, st)
        print(json.dumps({"ok": True, "summary": "Cleared"}, indent=2))
        return 0

    with open(COMMANDS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"action": act, "payload": payload, "at": time.time()}) + "\n")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Herdr Voice Control background worker & CLI")
    parser.add_argument("--status", action="store_true", help="Print current state.json and capabilities JSON")
    parser.add_argument(
        "--ctl",
        metavar="ACTION",
        help="Send control command (start/ptt_start/stop/ptt_stop/toggle/skip/run_text/set_config/confirm/cancel/answer_workflow/abort_workflow/clear_workflow/quit)",
    )
    parser.add_argument("--payload", metavar="JSON", help="Optional JSON payload for --ctl")
    parser.add_argument("--run-text", metavar="PHRASE", help="One-shot route and execute a typed phrase")
    parser.add_argument("--target", metavar="TERMINAL", help="Optional target terminal override for --run-text")
    parser.add_argument("--route-mode", metavar="MODE", choices=["auto", "commands", "dictate", "workflow"], help="Optional route mode override for --run-text")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if args.status:
        return handle_status()
    if args.ctl:
        return handle_ctl(args.ctl, args.payload)
    if args.run_text is not None:
        res = run_text_oneshot(args.run_text, target=args.target, route_mode=args.route_mode)
        print(json.dumps(res, indent=2))
        return 0 if res["ok"] else 1
    return VoiceWorker().run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
