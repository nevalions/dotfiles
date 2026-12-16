#!/usr/bin/env bash
set -euo pipefail

MOD_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/herdr-voice-control"
STATE_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/herdr-voice-control"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/herdr-voice-control"
VENV_DIR="${DATA_DIR}/venv"
KOKORO_DIR="${DATA_DIR}/kokoro"

KOKORO_BASE_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
KOKORO_MODEL="${KOKORO_DIR}/kokoro-v1.0.onnx"
KOKORO_VOICES="${KOKORO_DIR}/voices-v1.0.bin"

if ! command -v uv >/dev/null 2>&1; then
  echo "error: uv is required (https://docs.astral.sh/uv/)" >&2
  exit 1
fi

mkdir -p "${CONFIG_DIR}" "${STATE_DIR}" "${KOKORO_DIR}"

pick_python() {
  for candidate in python3.12 python3.13 python3; do
    if command -v "${candidate}" >/dev/null 2>&1; then
      echo "${candidate}"
      return 0
    fi
  done
  echo "python3"
}

PYTHON_BIN="$(pick_python)"
echo "==> Setting up venv at ${VENV_DIR} (${PYTHON_BIN})"
if [ ! -x "${VENV_DIR}/bin/python" ]; then
  uv venv --python "${PYTHON_BIN}" "${VENV_DIR}"
fi

echo "==> Installing Python packages (faster-whisper, kokoro-onnx, soundfile, numpy, socksio)"
uv pip install --python "${VENV_DIR}/bin/python" \
  faster-whisper \
  kokoro-onnx \
  soundfile \
  numpy \
  socksio

if command -v nvidia-smi >/dev/null 2>&1 && nvidia-smi >/dev/null 2>&1; then
  echo "==> NVIDIA GPU detected; installing optional CUDA runtime wheels for CTranslate2"
  uv pip install --python "${VENV_DIR}/bin/python" \
    nvidia-cublas-cu12 \
    nvidia-cudnn-cu12 || echo "warn: CUDA runtime wheel install skipped; worker will fall back to CPU int8 if needed" >&2
fi

download_if_missing() {
  local url="$1"
  local dest="$2"
  if [ -s "${dest}" ]; then
    echo "==> Present: ${dest}"
    return 0
  fi
  echo "==> Downloading ${url} -> ${dest}"
  local tmp="${dest}.tmp.$$"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 -o "${tmp}" "${url}"
  elif command -v wget >/dev/null 2>&1; then
    wget -q -O "${tmp}" "${url}"
  else
    echo "error: curl or wget is required to download Kokoro model files" >&2
    rm -f "${tmp}"
    return 1
  fi
  mv -f "${tmp}" "${dest}"
}

download_if_missing "${KOKORO_BASE_URL}/kokoro-v1.0.onnx" "${KOKORO_MODEL}"
download_if_missing "${KOKORO_BASE_URL}/voices-v1.0.bin" "${KOKORO_VOICES}"

PIPEWIRE_DROPIN_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/pipewire/pipewire.conf.d"
if command -v pipewire >/dev/null 2>&1 && [ -f "${MOD_DIR}/echo-cancel.conf" ]; then
  mkdir -p "${PIPEWIRE_DROPIN_DIR}"
  ln -sfn "${MOD_DIR}/echo-cancel.conf" "${PIPEWIRE_DROPIN_DIR}/herdr-voice-echo-cancel.conf"
  echo "==> Linked PipeWire echo-cancel config at ${PIPEWIRE_DROPIN_DIR}/herdr-voice-echo-cancel.conf"
fi

echo "==> Verifying worker status"
"${VENV_DIR}/bin/python" "${MOD_DIR}/voice_worker.py" --status
