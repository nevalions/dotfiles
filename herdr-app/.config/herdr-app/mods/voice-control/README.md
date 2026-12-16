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
| `J` | Toggle Jev Decision API routing (`jev_enabled`) |
| `S` | Skip / interrupt active TTS playback |
| `Y` / `Enter` | Confirm pending destructive action (when confirmation banner is active) |
| `N` / `Esc` | Cancel pending destructive action (when confirmation banner is active) |
| `Esc` | Close the Voice Control overlay (when no confirmation is pending) |

When the text command input is focused, `Enter` submits the phrase through the voice router and `Esc` blurs the input back to the HUD.

## Modes & Controls

- **STT Backend:**
  - `Local (Whisper)`: offline `faster-whisper` transcription via the local venv.
  - `Gemini`: cloud transcription/routing using `GEMINI_API_KEY`.
- **Capture Mode:**
  - `PTT / Toggle`: manual start/stop capture.
  - `Open-Mic VAD`: continuous voice-activity-detected capture.
- **Route Mode:** `Auto` | `Commands` | `Dictate`.
- **Jev Decision API (`Jev: On` / `Jev: Off`):** routes ambiguous transcripts (`command` vs `dictate` vs `interrupt` / `noop`) and checks for destructive actions using TypeSafe (`TYPESAFE_API_KEY`). Shows a `no key` badge if `TYPESAFE_API_KEY` is missing and falls back to deterministic local routing.
- **Destructive-Action Gating (`Safe: Confirm` / `Safe: Direct`):** when `confirm_destructive` is enabled, destructive commands pause in the `CONFIRMING` phase and show a confirmation banner with **`Confirm (Y)`** and **`Cancel (N)`** buttons (`Y`/`Enter` to confirm, `N`/`Esc` to cancel). Switching to `Safe: Direct` executes directly without prompting.
- **Quick Toggles:** `TTS: On/Off` (Kokoro) and `Auto-listen: On/Off` (automatically starts listening when the HUD opens).
- **Target Selector:** defaults to `Focused (auto)` or cycles across live `agents()` / `terminals()`.

## Configuration Keys (`config.json`)

- `jev_enabled` (default `true`): enable Jev Decision API routing (`J` shortcut).
- `jev_model`: TypeSafe Jev model override used for intent and safety gates.
- `jev_intent_gate`: enable/configure the intent classification gate.
- `jev_destructive_gate`: enable/configure the destructive-action detection gate.
- `confirm_destructive` (default `true`): require explicit `Confirm (Y)` / `Cancel (N)` approval before executing destructive commands.

## Setup & Runtime Paths

- Installer: `~/.config/herdr-app/mods/voice-control/setup.sh`
- API key env file: `~/.config/herdr-voice-control/.env` (`TYPESAFE_API_KEY`, `GEMINI_API_KEY`)
- User config: `~/.config/herdr-voice-control/config.json`
- Worker live state: `~/.local/state/herdr-voice-control/state.json`
- Python venv: `~/.local/share/herdr-voice-control/venv/bin/python` (falls back to `python3`)
