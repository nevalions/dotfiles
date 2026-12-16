#!/usr/bin/env python3
"""Background voice worker, CLI controller, and audio/STT/TTS pipeline for Herdr Voice Control."""

from __future__ import annotations

import argparse
import array
import collections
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
import wave
from pathlib import Path
from typing import Any, Optional

os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

_MOD_DIR = Path(__file__).resolve().parent
if str(_MOD_DIR) not in sys.path:
    sys.path.insert(0, str(_MOD_DIR))

import voice_router  # noqa: E402

SAMPLE_RATE = 16000
CHANNELS = 1
BYTES_PER_SAMPLE = 2
CHUNK_SAMPLES = 800  # 50 ms at 16 kHz
CHUNK_BYTES = CHUNK_SAMPLES * BYTES_PER_SAMPLE
LOG_CAP = 40
BEAT_INTERVAL_SEC = 1.0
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
    if cfg["route_mode"] not in {"auto", "commands", "dictate"}:
        cfg["route_mode"] = "auto"
    cfg["vad_pause_sec"] = max(0.4, min(10.0, float(cfg["vad_pause_sec"])))
    cfg["ptt_auto_stop_sec"] = max(0.0, min(15.0, float(cfg["ptt_auto_stop_sec"])))
    cfg["kokoro_speed"] = max(0.5, min(2.0, float(cfg["kokoro_speed"])))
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
    if who_clean not in {"YOU", "CMD", "DICTATE", "TTS", "ERR", "INFO"}:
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


def default_state(cfg: Optional[dict[str, Any]] = None, caps: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    c = cfg or load_config()
    cap = caps or detect_capabilities()
    return {
        "phase": "off",
        "backend": c["backend"],
        "capture_mode": c["capture_mode"],
        "route_mode": c["route_mode"],
        "tts_enabled": c["tts_enabled"],
        "level": 0,
        "partial": "",
        "last_transcript": "",
        "error": "",
        "echo_cancel": bool(cap["echo_cancel"]),
        "gemini_key_present": bool(cap["gemini_key_present"]),
        "faster_whisper_installed": bool(cap["faster_whisper_installed"]),
        "kokoro_installed": bool(cap["kokoro_installed"]),
        "target": {"space": "", "terminal": "", "label": ""},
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


def route_transcript(
    transcript: str,
    context: dict[str, Any],
    route_mode: str,
) -> dict[str, Any]:
    """Route transcript deterministically, optionally falling back to OpenCode Go Flash in auto mode."""
    decision = voice_router.parse_deterministic_command(transcript, context, route_mode=route_mode)
    if (
        route_mode == "auto"
        and decision.get("intent") == "dictate"
        and decision.get("reason") == "fallback dictate in auto mode"
    ):
        flash_decision = voice_router.route_text_with_flash(transcript, context, route_mode=route_mode)
        if flash_decision is not None and flash_decision.get("intent") in {"command", "interrupt", "dictate"}:
            return flash_decision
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
        entry = make_log_entry(who, text, meta=meta)
        log = list(self.state.get("log") or [])
        log.append(entry)
        self.state["log"] = log[-LOG_CAP:]

    def _sync_state_fields(self) -> None:
        self.state["backend"] = self.cfg["backend"]
        self.state["capture_mode"] = self.cfg["capture_mode"]
        self.state["route_mode"] = self.cfg["route_mode"]
        self.state["tts_enabled"] = self.cfg["tts_enabled"]
        self.state["echo_cancel"] = bool(self.caps["echo_cancel"])
        self.state["gemini_key_present"] = bool(self.caps["gemini_key_present"])
        self.state["faster_whisper_installed"] = bool(self.caps["faster_whisper_installed"])
        self.state["kokoro_installed"] = bool(self.caps["kokoro_installed"])
        self.state["pid"] = os.getpid()

    def write_state(self, force: bool = True) -> None:
        now = time.time()
        if not force and (now - self._last_beat_write) < BEAT_INTERVAL_SEC:
            return
        self._sync_state_fields()
        self.state["beat"] = now
        _atomic_write_json(STATE_PATH, self.state)
        self._last_beat_write = now

    def set_phase(self, phase: str, *, level: Optional[int] = None, error: Optional[str] = None) -> None:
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
        if self.state["phase"] != "error":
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
                self.set_phase("routing", level=0)
                decision = route_transcript(transcript, ctx, self.cfg["route_mode"])
                self._finish_decision(decision, ctx, target_info)
                return

            if not transcript:
                self._append_log("INFO", "No speech transcribed")
                self.write_state(force=True)
                return

            self.state["last_transcript"] = transcript
            self._append_log("YOU", transcript, meta=target_info.get("label", ""))
            self._finish_decision(decision, ctx, target_info)
        except Exception as exc:
            msg = str(exc)
            self._append_log("ERR", msg)
            self.set_phase("error", level=0, error=msg)

    def _finish_decision(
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
            self.set_phase("routing", level=0)
            decision = route_transcript(phrase, ctx, route_mode)
            prev_phase = "listening" if self.capturer is not None else "off"
            self._finish_decision(decision, ctx, target_info)
            if self.state["phase"] != "error":
                self.set_phase(prev_phase, level=0)
        elif action == "quit":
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
                    if self.running and self.capturer is not None and self.cfg["capture_mode"] == "vad":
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

            self.set_phase("off", level=0)
            while self.running:
                self._refresh_caps_if_due()
                for cmd_obj in self._drain_commands():
                    self._handle_command(cmd_obj)
                    if not self.running:
                        break
                if not self.running:
                    break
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
    st.update(
        {
            "backend": cfg["backend"],
            "capture_mode": cfg["capture_mode"],
            "route_mode": cfg["route_mode"],
            "tts_enabled": cfg["tts_enabled"],
            "echo_cancel": bool(caps["echo_cancel"]),
            "gemini_key_present": bool(caps["gemini_key_present"]),
            "faster_whisper_installed": bool(caps["faster_whisper_installed"]),
            "kokoro_installed": bool(caps["kokoro_installed"]),
        }
    )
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
    decision = route_transcript(phrase, ctx, mode)
    ok, summary, tts_phrase = execute_decision(decision, ctx, target_info)

    st = _read_json_file(STATE_PATH) or default_state(cfg, caps)
    st.update(
        {
            "backend": cfg["backend"],
            "capture_mode": cfg["capture_mode"],
            "route_mode": cfg["route_mode"],
            "tts_enabled": cfg["tts_enabled"],
            "echo_cancel": bool(caps["echo_cancel"]),
            "gemini_key_present": bool(caps["gemini_key_present"]),
            "faster_whisper_installed": bool(caps["faster_whisper_installed"]),
            "kokoro_installed": bool(caps["kokoro_installed"]),
            "last_transcript": phrase,
            "target": target_info,
        }
    )
    log = list(st.get("log") or [])
    log.append(make_log_entry("YOU", phrase, meta=target_info.get("label", "")))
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

    if ok and cfg["tts_enabled"] and tts_phrase:
        tts = KokoroTtsEngine()
        if tts.available():
            wav_path = tts.synthesize_wav(tts_phrase, voice=cfg["kokoro_voice"], speed=cfg["kokoro_speed"])
            if wav_path and shutil.which("pw-play"):
                try:
                    subprocess.run(["pw-play", wav_path], timeout=15.0, check=False)
                finally:
                    try:
                        os.unlink(wav_path)
                    except OSError:
                        pass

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
        st.update(
            {
                "backend": saved["backend"],
                "capture_mode": saved["capture_mode"],
                "route_mode": saved["route_mode"],
                "tts_enabled": saved["tts_enabled"],
                "echo_cancel": bool(caps["echo_cancel"]),
                "gemini_key_present": bool(caps["gemini_key_present"]),
                "faster_whisper_installed": bool(caps["faster_whisper_installed"]),
                "kokoro_installed": bool(caps["kokoro_installed"]),
            }
        )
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

    with open(COMMANDS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"action": act, "payload": payload, "at": time.time()}) + "\n")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Herdr Voice Control background worker & CLI")
    parser.add_argument("--status", action="store_true", help="Print current state.json and capabilities JSON")
    parser.add_argument("--ctl", metavar="ACTION", help="Send control command (start/ptt_start/stop/ptt_stop/toggle/skip/run_text/set_config/quit)")
    parser.add_argument("--payload", metavar="JSON", help="Optional JSON payload for --ctl")
    parser.add_argument("--run-text", metavar="PHRASE", help="One-shot route and execute a typed phrase")
    parser.add_argument("--target", metavar="TERMINAL", help="Optional target terminal override for --run-text")
    parser.add_argument("--route-mode", metavar="MODE", choices=["auto", "commands", "dictate"], help="Optional route mode override for --run-text")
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
