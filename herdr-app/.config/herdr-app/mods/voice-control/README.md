# Herdr Voice Control Mod

Voice command, agent routing, and dictation HUD overlay for `herdr-app`.

## Opening & Bindings

- **Keybinding:** `Ctrl+A v` opens the Voice Control dialog overlay (`mod.open:voice-control`).
- **Command Palette:**
  - `Voice Control: Open HUD` (`mod.open:voice-control`)
  - `Voice Control: Toggle Listening` (`voice-control.toggle`)
  - `Voice Control: Switch Local / Gemini` (`voice-control.switch_backend`)
  - `Voice Control: Toggle TTS` (`voice-control.toggle_tts`)

## HUD Shortcuts

When the text command input is not focused:

| Key | Action |
| --- | --- |
| `Space` | Start / stop listening |
| `M` | Switch STT backend (`local` Whisper vs `gemini`) |
| `V` | Switch capture mode (`ptt` vs `vad` open-mic) |
| `T` | Toggle Kokoro TTS playback |
| `S` | Skip / interrupt active TTS playback |
| `Esc` | Close the Voice Control overlay |

When the text command input is focused, `Enter` submits the phrase through the voice router and `Esc` blurs the input back to the HUD.

## Modes & Controls

- **STT Backend:**
  - `Local (Whisper)`: offline `faster-whisper` transcription via the local venv.
  - `Gemini`: cloud transcription/routing using `GEMINI_API_KEY`.
- **Capture Mode:**
  - `PTT / Toggle`: manual start/stop capture.
  - `Open-Mic VAD`: continuous voice-activity-detected capture.
- **Route Mode:** `Auto` | `Commands` | `Dictate`.
- **Quick Toggles:** `TTS: On/Off` (Kokoro) and `Auto-listen: On/Off` (automatically starts listening when the HUD opens).
- **Target Selector:** defaults to `Focused (auto)` or cycles across live `agents()` / `terminals()`.

## Setup & Runtime Paths

- Installer: `~/.config/herdr-app/mods/voice-control/setup.sh`
- Gemini API key env file: `~/.config/herdr-voice-control/.env`
- User config: `~/.config/herdr-voice-control/config.json`
- Worker live state: `~/.local/state/herdr-voice-control/state.json`
- Python venv: `~/.local/share/herdr-voice-control/venv/bin/python` (falls back to `python3`)
