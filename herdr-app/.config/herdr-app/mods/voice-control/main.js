import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import {
  agents,
  appHome,
  checking,
  closeOverlay,
  exec,
  focused,
  hc,
  home,
  nextCommand,
  props,
  readTextFile,
  spaces,
  terminals,
  theme,
  window,
} from "herdr";

const POLL_MS = 350;
const BEAT_STALE_MS = 5000;
const FLASH_MS = 8000;
const LOG_LIMIT = 120;

const PHASES = new Set([
  "OFF",
  "LISTENING",
  "HEARING",
  "TRANSCRIBING",
  "ROUTING",
  "PLANNING",
  "CONFIRMING",
  "AWAITING_ANSWER",
  "EXECUTING",
  "SPEAKING",
  "ERROR",
]);
const ACTIVE_PHASES = new Set([
  "LISTENING",
  "HEARING",
  "TRANSCRIBING",
  "ROUTING",
  "PLANNING",
  "CONFIRMING",
  "AWAITING_ANSWER",
  "EXECUTING",
  "SPEAKING",
]);

const KEY_HINTS = [
  ["Space", "Start/Stop"],
  ["M", "Backend"],
  ["V", "PTT/VAD"],
  ["T", "TTS"],
  ["J", "Jev"],
  ["S", "Skip"],
  ["Esc", "Close"],
];

export function defaultConfig() {
  return {
    backend: "local",
    capture_mode: "ptt",
    route_mode: "auto",
    tts_enabled: true,
    auto_listen_on_open: false,
    jev_enabled: true,
    confirm_destructive: true,
  };
}

function palette(t) {
  return {
    alert: t.ansi1 || t.blocked || "#f38ba8",
    warn: t.ansi3 || "#f9e2af",
    ok: t.ansi2 || t.done || "#a6e3a1",
    info: t.ansi4 || t.accent || "#89b4fa",
    violet: t.ansi5 || "#cba6f7",
    teal: t.ansi6 || "#94e2d5",
    perm: "#fab387",
    idle: t.idle || t.dim || "#6c7086",
  };
}

function alpha(color, a) {
  if (typeof color !== "string" || !color.startsWith("#")) return color;
  const base =
    color.length === 9
      ? color.slice(0, 7)
      : color.length === 4
        ? `#${color[1]}${color[1]}${color[2]}${color[2]}${color[3]}${color[3]}`
        : color;
  const v = Math.max(0, Math.min(255, Math.round(a * 255)));
  return `${base}${v.toString(16).padStart(2, "0")}`;
}

export function clip(s, n) {
  const str = String(s ?? "").replace(/\s+/g, " ").trim();
  return str.length > n ? `${str.slice(0, n - 1)}…` : str;
}

export function parseJsonSafe(text) {
  if (!text || typeof text !== "string") return null;
  try {
    const parsed = JSON.parse(text);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function normalizeKey(e) {
  const s = String(e?.key ?? "");
  if (s === " ") return "space";
  const raw = s.trim();
  if (!raw) return "";
  const low = raw.toLowerCase();
  if (low === "spacebar") return "space";
  if (low === "esc") return "escape";
  if (low === "return") return "enter";
  return low;
}

export function normalizePhase(raw) {
  const up = String(raw ?? "OFF").trim().toUpperCase();
  return PHASES.has(up) ? up : "OFF";
}

export function isWorkerAlive(state, nowMs = Date.now()) {
  if (!state || typeof state !== "object") return false;
  const beat = Number(state.beat);
  if (!Number.isFinite(beat) || beat <= 0) return false;
  const beatMs = beat > 1e12 ? beat : beat * 1000;
  const age = nowMs - beatMs;
  return age >= -60000 && age < BEAT_STALE_MS;
}

export function clampLevel(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(100, Math.round(n)));
}

export function phaseTone(phase, c, t) {
  switch (normalizePhase(phase)) {
    case "LISTENING":
      return c.info;
    case "HEARING":
      return c.ok;
    case "TRANSCRIBING":
      return c.warn;
    case "ROUTING":
    case "PLANNING":
      return c.violet;
    case "CONFIRMING":
    case "AWAITING_ANSWER":
      return c.warn;
    case "EXECUTING":
      return c.perm;
    case "SPEAKING":
      return c.teal;
    case "ERROR":
      return c.alert;
    default:
      return t.dim || c.idle;
  }
}

export function logKindTone(kind, c, t) {
  const k = String(kind ?? "INFO").trim().toUpperCase();
  if (k === "YOU") return c.info;
  if (k === "CMD") return c.ok;
  if (k === "DICTATE") return c.violet;
  if (k === "WORKFLOW") return c.perm;
  if (k === "TTS") return c.teal;
  if (k === "JEV") return c.teal;
  if (k === "CONFIRM") return c.warn;
  if (k === "ERR" || k === "ERROR") return c.alert;
  return t.muted || c.warn;
}

export function pendingConfirmSummary(pc) {
  if (!pc || typeof pc !== "object") return "";
  if (pc.summary) return String(pc.summary);
  if (pc.action_summary) return String(pc.action_summary);
  if (pc.label) return String(pc.label);
  if (pc.description) return String(pc.description);
  if (pc.action) return String(pc.action);
  if (pc.command) {
    const argStr =
      pc.args && typeof pc.args === "object" && Object.keys(pc.args).length > 0
        ? ` ${JSON.stringify(pc.args)}`
        : "";
    return `${pc.command}${argStr}`;
  }
  return "Destructive action pending";
}

export function formatTimestamp(ts) {
  if (ts == null || ts === "") return "";
  if (typeof ts === "string" && /^\d{2}:\d{2}/.test(ts)) return ts;
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return String(ts);
  const d = new Date(n > 1e12 ? n : n * 1000);
  if (Number.isNaN(d.getTime())) return "";
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

export function buildTargetOptions(focusedInfo, spaceList, agentList, terminalList) {
  const f = focusedInfo ?? null;
  const sList = Array.isArray(spaceList) ? spaceList : [];
  const aList = Array.isArray(agentList) ? agentList : [];
  const tList = Array.isArray(terminalList) ? terminalList : [];

  const activeSpace = sList.find((s) => (f?.space ? s.id === f.space : s.active)) ?? null;
  const focusedTerm = f?.shown || f?.terminal || f?.agent || null;
  const out = [
    {
      id: "auto",
      mode: "auto",
      label: activeSpace?.name ? `Focused (auto · ${activeSpace.name})` : "Focused (auto)",
      space: activeSpace?.name ?? null,
      space_id: f?.space ?? activeSpace?.id ?? null,
      terminal: focusedTerm,
      pane: f?.pane ?? null,
      kind: "auto",
    },
  ];

  const seen = new Set();
  for (const a of aList) {
    if (!a?.address || seen.has(a.address)) continue;
    seen.add(a.address);
    const name = a.pane_name || a.app || a.program?.name || clip(a.title, 26) || a.address;
    const sp = a.space_name || "space";
    out.push({
      id: a.address,
      mode: "pinned",
      label: `${sp} · ${name}`,
      space: a.space_name ?? null,
      space_id: a.space ?? null,
      terminal: a.address,
      pane: a.pane ?? null,
      kind: "agent",
      status: a.status ?? null,
    });
  }

  for (const term of tList) {
    if (!term?.address || seen.has(term.address)) continue;
    const st = String(term.state ?? "").toLowerCase();
    if (st === "exited" || st === "dead" || st === "closed") continue;
    seen.add(term.address);
    const name = term.name || term.program?.name || clip(term.title, 28) || term.address;
    out.push({
      id: term.address,
      mode: "pinned",
      label: name,
      space: null,
      space_id: null,
      terminal: term.address,
      pane: null,
      kind: "terminal",
      status: term.status ?? null,
    });
  }

  return out;
}

function pill(text, color, { size = 11 } = {}) {
  return div()
    .flex_none()
    .px(8)
    .py(2)
    .rounded(999)
    .bg(alpha(color, 0.16))
    .border_1()
    .border_color(alpha(color, 0.4))
    .text_size(size)
    .font_medium()
    .text_color(color)
    .whitespace_nowrap()
    .child(text);
}

function segmentPill(t, id, label, { active = false, tone, badge = null, badgeTone, onClick } = {}) {
  const accent = tone ?? t.accent;
  return h_flex()
    .id(id)
    .flex_none()
    .h(26)
    .px(9)
    .gap(6)
    .items_center()
    .rounded(6)
    .cursor_pointer()
    .bg(active ? alpha(accent, 0.22) : t.raised)
    .border_1()
    .border_color(active ? alpha(accent, 0.75) : t.border)
    .text_size(11)
    .font_medium()
    .text_color(active ? accent : t.muted)
    .hover((s) => s.bg(alpha(accent, active ? 0.28 : 0.12)))
    .on_click(onClick)
    .child(label)
    .when(Boolean(badge), (el) =>
      el.child(
        div()
          .px(5)
          .py(1)
          .rounded(4)
          .bg(alpha(badgeTone ?? "#f38ba8", 0.2))
          .text_size(9)
          .font_semibold()
          .text_color(badgeTone ?? "#f38ba8")
          .child(badge),
      ),
    );
}

export default class VoiceControl extends View {
  init(_p, cx) {
    this.config = null;
    this.state = null;
    this.error = null;
    this.flash = null;
    this.busy = false;
    this.startingWorker = false;
    this.pythonBin = null;
    this.selectedTargetId = "auto";
    this.inputText = "";
    this.inputFocused = false;
    this.inputState = null;
    this.localLog = [];
    this.didAutoListen = false;
    this.optimistic = {};
    this.polling = false;
    this.focus = cx.focus_handle?.() ?? null;

    if (checking()) return;

    this.initInput();
    this.focus?.focus();

    cx.timer.every(POLL_MS, (cx) => {
      if (window()?.visible === false) return;
      this.pollState(cx);
    });

    this.pollState(cx, { initial: true });

    cx.spawn(async (cx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") this.focus?.focus();
        else if (cmd === "toggle") this.toggleListening(cx);
        else if (cmd === "ptt") this.triggerPtt(cx);
        else if (cmd === "switch_backend") this.switchBackend(cx);
        else if (cmd === "toggle_tts") this.toggleTts(cx);
        cx.notify();
      }
    });
  }

  initInput() {
    if (typeof InputState?.new !== "function") return;
    this.inputState = InputState.new({ placeholder: "Type or test a voice command..." });
    this.inputState.on("change", (_e, cx) => {
      this.inputText = this.inputState.value();
      cx.notify();
    });
    this.inputState.on("focus", (_e, cx) => {
      this.inputFocused = true;
      cx.notify();
    });
    this.inputState.on("blur", (_e, cx) => {
      this.inputFocused = false;
      cx.notify();
    });
    this.inputState.on("submit", (_e, cx) => {
      this.submitTypedCommand(cx);
    });
  }

  configPath() {
    return `${home()}/.config/herdr-voice-control/config.json`;
  }

  statePath() {
    return `${home()}/.local/state/herdr-voice-control/state.json`;
  }

  modDir() {
    return `${appHome()}/mods/voice-control`;
  }

  workerPath() {
    return `${this.modDir()}/voice_worker.py`;
  }

  venvPythonPath() {
    return `${home()}/.local/share/herdr-voice-control/venv/bin/python`;
  }

  async resolvePython() {
    const venvPy = this.venvPythonPath();
    if (this.pythonBin === venvPy) return venvPy;
    try {
      const r = await exec("test", ["-x", venvPy], { timeout: 3000 });
      if (r.code === 0) {
        this.pythonBin = venvPy;
        return venvPy;
      }
    } catch {}
    return "python3";
  }

  pushLocalLog(kind, text, target = null) {
    this.localLog.push({
      kind,
      text: String(text ?? ""),
      ts: Date.now() / 1000,
      target,
    });
    if (this.localLog.length > LOG_LIMIT) {
      this.localLog = this.localLog.slice(-LOG_LIMIT);
    }
  }

  setFlash(ok, text) {
    this.flash = { ok, text, at: Date.now() };
  }

  effectiveSetting(key, fallback) {
    const opt = this.optimistic[key];
    if (opt && Date.now() - opt.at < 2000) return opt.value;
    if (this.config && key in this.config && this.config[key] !== undefined) return this.config[key];
    if (this.state && key in this.state && this.state[key] !== undefined) return this.state[key];
    return fallback;
  }

  backend() {
    const v = String(this.effectiveSetting("backend", "local")).toLowerCase();
    return v === "gemini" ? "gemini" : "local";
  }

  captureMode() {
    const v = String(this.effectiveSetting("capture_mode", this.effectiveSetting("mode", "ptt"))).toLowerCase();
    return v === "vad" ? "vad" : "ptt";
  }

  routeMode() {
    const v = String(this.effectiveSetting("route_mode", "auto")).toLowerCase();
    if (v === "commands" || v === "dictate" || v === "workflow") return v;
    return "auto";
  }

  ttsEnabled() {
    return Boolean(this.effectiveSetting("tts_enabled", defaultConfig().tts_enabled));
  }

  autoListenOnOpen() {
    return Boolean(this.effectiveSetting("auto_listen_on_open", defaultConfig().auto_listen_on_open));
  }

  jevEnabled() {
    return Boolean(this.effectiveSetting("jev_enabled", defaultConfig().jev_enabled));
  }

  confirmDestructive() {
    return Boolean(this.effectiveSetting("confirm_destructive", defaultConfig().confirm_destructive));
  }

  typesafeKeyPresent() {
    if (this.state && typeof this.state.typesafe_key_present === "boolean") return this.state.typesafe_key_present;
    if (this.config && typeof this.config.typesafe_key_present === "boolean") return this.config.typesafe_key_present;
    return null;
  }

  flashKeyPresent() {
    if (this.state && typeof this.state.flash_key_present === "boolean") return this.state.flash_key_present;
    if (this.config && typeof this.config.flash_key_present === "boolean") return this.config.flash_key_present;
    return null;
  }

  workflow() {
    const wf = this.state?.workflow;
    return wf && typeof wf === "object" && !Array.isArray(wf) ? wf : null;
  }

  workflowActive() {
    const st = String(this.workflow()?.status ?? "").toLowerCase();
    return st === "planning" || st === "running" || st === "confirming" || st === "awaiting_answer";
  }

  pendingConfirm() {
    const pc = this.state?.pending_confirm;
    return pc && typeof pc === "object" && !Array.isArray(pc) ? pc : null;
  }

  phase() {
    return normalizePhase(this.state?.phase);
  }

  workerAlive() {
    return isWorkerAlive(this.state);
  }

  fasterWhisperInstalled() {
    if (this.state && typeof this.state.faster_whisper_installed === "boolean") return this.state.faster_whisper_installed;
    if (this.config && typeof this.config.faster_whisper_installed === "boolean") return this.config.faster_whisper_installed;
    return null;
  }

  geminiKeyPresent() {
    if (this.state && typeof this.state.gemini_key_present === "boolean") return this.state.gemini_key_present;
    if (this.config && typeof this.config.gemini_key_present === "boolean") return this.config.gemini_key_present;
    return null;
  }

  targetOptions() {
    return buildTargetOptions(focused(), spaces(), agents(), terminals());
  }

  activeTarget() {
    const opts = this.targetOptions();
    return opts.find((o) => o.id === this.selectedTargetId) ?? opts[0];
  }

  targetPayload() {
    const t = this.activeTarget();
    if (!t || t.id === "auto") return null;
    return {
      mode: "pinned",
      space: t.space,
      space_id: t.space_id,
      terminal: t.terminal,
      pane: t.pane,
      label: t.label,
    };
  }

  cycleTarget(cx) {
    const opts = this.targetOptions();
    if (opts.length <= 1) return;
    const idx = opts.findIndex((o) => o.id === this.selectedTargetId);
    const next = opts[(idx + 1) % opts.length];
    this.selectedTargetId = next.id;
    this.focus?.focus();
    cx.notify();
  }

  resetTarget(cx) {
    this.selectedTargetId = "auto";
    this.focus?.focus();
    cx.notify();
  }

  pollState(cx, { initial = false } = {}) {
    if (this.polling) return;
    this.polling = true;
    cx.spawn(async (cx) => {
      try {
        const [cfgText, stText] = await Promise.all([
          readTextFile(this.configPath()).catch(() => null),
          readTextFile(this.statePath()).catch(() => null),
        ]);
        const cfg = parseJsonSafe(cfgText);
        const st = parseJsonSafe(stText);
        if (cfg) this.config = cfg;
        if (st) {
          this.state = st;
          if (st.error) this.error = String(st.error);
          else if (normalizePhase(st.phase) !== "ERROR") this.error = null;
        }
        if (initial && !this.didAutoListen && !checking() && this.config?.auto_listen_on_open === true) {
          this.didAutoListen = true;
          if (!ACTIVE_PHASES.has(this.phase())) {
            this.startListening(cx);
          }
        }
      } finally {
        this.polling = false;
        cx.notify();
      }
    });
  }

  async ensureWorkerRunning(cx) {
    if (isWorkerAlive(this.state)) return true;
    this.startingWorker = true;
    this.error = null;
    cx.notify();
    try {
      const r = await hc([
        "run",
        "--bg",
        "--rm",
        "--no-parent",
        "--name",
        "voice-control",
        "--cwd",
        home(),
        "--",
        "sh",
        "-c",
        'if [ -x "$1" ]; then exec "$1" "$2"; else exec python3 "$2"; fi',
        "sh",
        this.venvPythonPath(),
        this.workerPath(),
      ]);
      if (r.code !== 0) {
        const latest = parseJsonSafe(await readTextFile(this.statePath()).catch(() => null));
        if (isWorkerAlive(latest)) {
          this.state = latest;
          return true;
        }
        const msg = String(r.stderr || r.stdout || `hc run exited ${r.code}`).trim();
        this.error = msg;
        this.pushLocalLog("ERR", msg);
        return false;
      }
      for (let i = 0; i < 16; i++) {
        await cx.sleep(150);
        const st = parseJsonSafe(await readTextFile(this.statePath()).catch(() => null));
        if (st) this.state = st;
        if (isWorkerAlive(st)) return true;
      }
      return true;
    } catch (e) {
      const msg = String(e?.message ?? e);
      this.error = msg;
      this.pushLocalLog("ERR", msg);
      return false;
    } finally {
      this.startingWorker = false;
      cx.notify();
    }
  }

  async runCtl(action, payload, cx) {
    const py = await this.resolvePython();
    const r = await exec(
      py,
      [this.workerPath(), "--ctl", action, "--payload", JSON.stringify(payload ?? {})],
      { cwd: home(), timeout: 20000 },
    );
    if (r.code !== 0) {
      const msg = String(r.stderr || r.stdout || `${action} exited ${r.code}`).trim();
      this.error = msg;
      this.pushLocalLog("ERR", msg);
      return { ok: false, error: msg, r };
    }
    this.error = null;
    return { ok: true, r };
  }

  startListening(cx, extra = {}) {
    if (this.busy || this.startingWorker) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const alive = await this.ensureWorkerRunning(cx);
        if (!alive) return;
        const res = await this.runCtl("start", { target: this.targetPayload(), ...extra }, cx);
        if (res.ok) this.setFlash(true, "Listening started");
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  stopListening(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("stop", {}, cx);
        if (res.ok) this.setFlash(true, "Listening stopped");
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  toggleListening(cx) {
    if (ACTIVE_PHASES.has(this.phase())) this.stopListening(cx);
    else this.startListening(cx);
  }

  triggerPtt(cx) {
    if (ACTIVE_PHASES.has(this.phase())) this.stopListening(cx);
    else this.startListening(cx, { capture_mode: "ptt" });
  }

  skipTts(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("skip_tts", {}, cx);
        if (res.ok) this.setFlash(true, "Skipped TTS");
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  setConfig(patch, cx) {
    const now = Date.now();
    for (const [k, v] of Object.entries(patch)) {
      this.optimistic[k] = { value: v, at: now };
    }
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        await this.runCtl("set_config", patch, cx);
      } finally {
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  switchBackend(cx, next = null) {
    const target = next ?? (this.backend() === "local" ? "gemini" : "local");
    this.setConfig({ backend: target }, cx);
  }

  toggleCaptureMode(cx, next = null) {
    const target = next ?? (this.captureMode() === "ptt" ? "vad" : "ptt");
    this.setConfig({ capture_mode: target }, cx);
  }

  setRouteMode(mode, cx) {
    this.setConfig({ route_mode: mode }, cx);
  }

  toggleTts(cx) {
    this.setConfig({ tts_enabled: !this.ttsEnabled() }, cx);
  }

  toggleAutoListen(cx) {
    this.setConfig({ auto_listen_on_open: !this.autoListenOnOpen() }, cx);
  }

  toggleJev(cx) {
    this.setConfig({ jev_enabled: !this.jevEnabled() }, cx);
  }

  toggleConfirmMode(cx) {
    this.setConfig({ confirm_destructive: !this.confirmDestructive() }, cx);
  }

  confirmPending(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("confirm", {}, cx);
        if (res.ok) {
          if (this.state && typeof this.state === "object") {
            this.state = { ...this.state, pending_confirm: null };
          }
          this.setFlash(true, "Confirmed action");
        }
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  cancelPending(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("cancel", {}, cx);
        if (res.ok) {
          if (this.state && typeof this.state === "object") {
            this.state = { ...this.state, pending_confirm: null };
          }
          this.setFlash(true, "Cancelled action");
        }
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  abortWorkflow(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("abort_workflow", {}, cx);
        if (res.ok) {
          this.setFlash(true, "Aborted workflow");
        }
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  clearWorkflow(cx) {
    if (this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("clear_workflow", {}, cx);
        if (res.ok && this.state && typeof this.state === "object") {
          this.state = { ...this.state, workflow: null };
        }
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  answerWorkflow(answer, cx) {
    const text = String(answer ?? "").trim();
    if (!text || this.busy) return;
    this.busy = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.runCtl("answer_workflow", { answer: text }, cx);
        if (res.ok) {
          this.setFlash(true, `Answered: ${clip(text, 48)}`);
        }
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  submitTypedCommand(cx) {
    const raw = this.inputState ? this.inputState.value() : this.inputText;
    const text = String(raw ?? "").trim();
    if (!text || this.busy) return;
    this.inputText = "";
    this.inputState?.set_value("");
    if (String(this.workflow()?.status ?? "").toLowerCase() === "awaiting_answer") {
      this.answerWorkflow(text, cx);
      return;
    }
    this.busy = true;
    cx.notify();

    cx.spawn(async (cx) => {
      try {
        const py = await this.resolvePython();
        const st = parseJsonSafe(await readTextFile(this.statePath()).catch(() => null)) ?? this.state;
        const alive = isWorkerAlive(st);
        const route = this.routeMode();
        const tgt = this.targetPayload();
        let args;
        if (alive) {
          args = [
            this.workerPath(),
            "--ctl",
            "run_text",
            "--payload",
            JSON.stringify({ text, target: tgt, route_mode: route }),
          ];
        } else {
          args = [this.workerPath(), "--run-text", text];
          if (route && route !== "auto") args.push("--route-mode", route);
          if (tgt && tgt.terminal) args.push("--target", String(tgt.terminal));
        }
        const r = await exec(py, args, { cwd: home(), timeout: 45000 });
        if (r.code !== 0) {
          const msg = String(r.stderr || r.stdout || `run_text exited ${r.code}`).trim();
          this.error = msg;
          this.pushLocalLog("ERR", msg);
        } else {
          this.error = null;
          const out = String(r.stdout ?? "").trim();
          if (!alive && out && !(Array.isArray(st?.log) && st.log.length > 0)) {
            this.pushLocalLog("CMD", out);
          }
          this.setFlash(true, `Executed: ${clip(text, 48)}`);
        }
      } catch (e) {
        const msg = String(e?.message ?? e);
        this.error = msg;
        this.pushLocalLog("ERR", msg);
      } finally {
        this.busy = false;
        this.pollState(cx);
        cx.notify();
      }
    });
  }

  closeSelf() {
    const overlayId = props()?.overlay;
    if (overlayId) closeOverlay(overlayId);
  }

  onKey(e, cx) {
    const key = normalizeKey(e);
    if (!key) return;
    if (this.inputFocused) {
      if (key === "escape") {
        this.inputState?.blur();
        this.inputFocused = false;
        this.focus?.focus();
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }

    const m = e?.modifiers;
    if (m?.control || m?.alt || m?.platform) return;

    if (this.pendingConfirm()) {
      if (key === "y" || key === "enter") {
        this.confirmPending(cx);
        cx.stop_propagation();
        cx.notify();
        return;
      }
      if (key === "n" || key === "escape") {
        this.cancelPending(cx);
        cx.stop_propagation();
        cx.notify();
        return;
      }
    }

    if (key === "space") this.toggleListening(cx);
    else if (key === "m") this.switchBackend(cx);
    else if (key === "v") this.toggleCaptureMode(cx);
    else if (key === "t") this.toggleTts(cx);
    else if (key === "j") this.toggleJev(cx);
    else if (key === "w") this.setRouteMode(this.routeMode() === "workflow" ? "auto" : "workflow", cx);
    else if (key === "a" && this.workflowActive()) this.abortWorkflow(cx);
    else if (key === "s") this.skipTts(cx);
    else if (key === "escape") this.closeSelf();
    else return;

    cx.stop_propagation();
    cx.notify();
  }

  activityEntries() {
    const fromState = Array.isArray(this.state?.log)
      ? this.state.log
      : Array.isArray(this.state?.events)
        ? this.state.events
        : Array.isArray(this.state?.history)
          ? this.state.history
          : [];
    if (fromState.length > 0) {
      return [...fromState, ...this.localLog.filter((item) => item.kind === "ERR")].slice(-LOG_LIMIT);
    }
    return this.localLog;
  }

  renderHeader(t, c) {
    const phase = this.phase();
    const pTone = phaseTone(phase, c, t);
    const alive = this.workerAlive();
    const workerLabel = this.startingWorker ? "Starting…" : alive ? "Worker: Live" : "Worker: Off";
    const workerTone = this.startingWorker ? c.warn : alive ? c.ok : t.dim;
    const overlayId = props()?.overlay;

    return h_flex()
      .id("vc-header")
      .flex_none()
      .h(52)
      .px(16)
      .gap(10)
      .items_center()
      .bg(t.chrome ?? t.surface)
      .border_b(1)
      .border_color(t.border)
      .child(
        div()
          .w(30)
          .h(30)
          .rounded(8)
          .bg(alpha(pTone, 0.16))
          .border_1()
          .border_color(alpha(pTone, 0.45))
          .flex()
          .items_center()
          .justify_center()
          .child(svg("mods/voice-control/voice.svg").size(16).text_color(pTone)),
      )
      .child(
        v_flex()
          .child(div().text_size(14).font_semibold().text_color(t.foreground).child("Voice Control"))
          .child(
            div()
              .text_size(10)
              .text_color(t.dim)
              .child(
                `${this.backend() === "gemini" ? "Gemini" : "Local Whisper"} · ${this.captureMode().toUpperCase()} · ${this.routeMode()}${this.jevEnabled() ? " · Jev" : ""}`,
              ),
          ),
      )
      .child(pill(phase, pTone))
      .child(pill(workerLabel, workerTone, { size: 10 }))
      .child(div().flex_1())
      .when(Boolean(overlayId), (el) =>
        el.child(
          h_flex()
            .id("vc-close")
            .w(26)
            .h(26)
            .items_center()
            .justify_center()
            .rounded(6)
            .bg(t.raised)
            .border_1()
            .border_color(t.border)
            .text_size(13)
            .text_color(t.muted)
            .cursor_pointer()
            .hover((s) => s.bg(alpha(c.alert, 0.16)).text_color(c.alert))
            .on_click(() => closeOverlay(overlayId))
            .child("×"),
        ),
      );
  }

  renderModeBar(t, c) {
    const backend = this.backend();
    const capture = this.captureMode();
    const route = this.routeMode();
    const ttsOn = this.ttsEnabled();
    const autoListen = this.autoListenOnOpen();
    const jevEnabled = this.jevEnabled();
    const confirmDestructive = this.confirmDestructive();
    const fwMissing = this.fasterWhisperInstalled() === false;
    const gemMissing = this.geminiKeyPresent() === false;
    const typesafeMissing = this.typesafeKeyPresent() === false;

    return v_flex()
      .id("vc-mode-bar")
      .flex_none()
      .px(16)
      .py(10)
      .gap(8)
      .bg(t.surface)
      .border_b(1)
      .border_color(t.border)
      .child(
        h_flex()
          .flex_wrap()
          .gap(12)
          .items_center()
          .child(
            h_flex()
              .gap(5)
              .items_center()
              .child(div().text_size(10).font_semibold().text_color(t.dim).child("STT"))
              .child(
                segmentPill(t, "vc-stt-local", "Local (Whisper)", {
                  active: backend === "local",
                  tone: c.info,
                  badge: fwMissing ? "setup" : null,
                  badgeTone: c.warn,
                  onClick: (_e, cx2) => this.switchBackend(cx2, "local"),
                }),
              )
              .child(
                segmentPill(t, "vc-stt-gemini", "Gemini", {
                  active: backend === "gemini",
                  tone: c.violet,
                  badge: gemMissing ? "no key" : null,
                  badgeTone: c.alert,
                  onClick: (_e, cx2) => this.switchBackend(cx2, "gemini"),
                }),
              ),
          )
          .child(
            h_flex()
              .gap(5)
              .items_center()
              .child(div().text_size(10).font_semibold().text_color(t.dim).child("MIC"))
              .child(
                segmentPill(t, "vc-cap-ptt", "PTT / Toggle", {
                  active: capture === "ptt",
                  tone: c.teal,
                  onClick: (_e, cx2) => this.toggleCaptureMode(cx2, "ptt"),
                }),
              )
              .child(
                segmentPill(t, "vc-cap-vad", "Open-Mic VAD", {
                  active: capture === "vad",
                  tone: c.ok,
                  onClick: (_e, cx2) => this.toggleCaptureMode(cx2, "vad"),
                }),
              ),
          ),
      )
      .child(
        h_flex()
          .flex_wrap()
          .gap(12)
          .items_center()
          .child(
            h_flex()
              .gap(5)
              .items_center()
              .child(div().text_size(10).font_semibold().text_color(t.dim).child("ROUTE"))
              .child(
                segmentPill(t, "vc-route-auto", "Auto", {
                  active: route === "auto",
                  tone: c.accent || c.info,
                  onClick: (_e, cx2) => this.setRouteMode("auto", cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-route-cmd", "Commands", {
                  active: route === "commands",
                  tone: c.ok,
                  onClick: (_e, cx2) => this.setRouteMode("commands", cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-route-dict", "Dictate", {
                  active: route === "dictate",
                  tone: c.violet,
                  onClick: (_e, cx2) => this.setRouteMode("dictate", cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-route-workflow", "Workflow", {
                  active: route === "workflow",
                  tone: c.perm,
                  badge: this.flashKeyPresent() === false ? "no key" : null,
                  badgeTone: c.warn,
                  onClick: (_e, cx2) => this.setRouteMode("workflow", cx2),
                }),
              ),
          )
          .child(div().flex_1())
          .child(
            h_flex()
              .flex_wrap()
              .gap(6)
              .items_center()
              .child(
                segmentPill(t, "vc-tts-toggle", ttsOn ? "TTS: On" : "TTS: Off", {
                  active: ttsOn,
                  tone: c.teal,
                  onClick: (_e, cx2) => this.toggleTts(cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-autolisten-toggle", autoListen ? "Auto-listen: On" : "Auto-listen: Off", {
                  active: autoListen,
                  tone: c.perm,
                  onClick: (_e, cx2) => this.toggleAutoListen(cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-jev-toggle", jevEnabled ? "Jev: On" : "Jev: Off", {
                  active: jevEnabled,
                  tone: c.teal,
                  badge: typesafeMissing ? "no key" : null,
                  badgeTone: c.warn,
                  onClick: (_e, cx2) => this.setConfig({ jev_enabled: !jevEnabled }, cx2),
                }),
              )
              .child(
                segmentPill(t, "vc-confirm-mode-toggle", confirmDestructive ? "Safe: Confirm" : "Safe: Direct", {
                  active: confirmDestructive,
                  tone: confirmDestructive ? c.warn : c.perm,
                  onClick: (_e, cx2) => this.setConfig({ confirm_destructive: !confirmDestructive }, cx2),
                }),
              ),
          ),
      );
  }

  renderTargetAndMic(t, c) {
    const phase = this.phase();
    const active = ACTIVE_PHASES.has(phase);
    const speaking = phase === "SPEAKING";
    const level = clampLevel(this.state?.level);
    const levelTone = level > 88 ? c.alert : level > 65 ? c.warn : c.ok;
    const target = this.activeTarget();
    const backend = this.backend();
    const fwMissing = backend === "local" && this.fasterWhisperInstalled() === false;
    const gemMissing = backend === "gemini" && this.geminiKeyPresent() === false;

    return v_flex()
      .id("vc-mic-strip")
      .flex_none()
      .mx(16)
      .mt(12)
      .p(12)
      .gap(10)
      .rounded(10)
      .bg(t.surface)
      .border_1()
      .border_color(active ? alpha(phaseTone(phase, c, t), 0.5) : t.border)
      .child(
        h_flex()
          .gap(10)
          .items_center()
          .child(
            h_flex()
              .id("vc-target-cycle")
              .flex_1()
              .min_w(0)
              .h(30)
              .px(10)
              .gap(8)
              .items_center()
              .rounded(7)
              .bg(t.raised)
              .border_1()
              .border_color(target.id === "auto" ? t.border : alpha(c.info, 0.55))
              .cursor_pointer()
              .hover((s) => s.bg(alpha(c.info, 0.1)))
              .on_click((_e, cx2) => this.cycleTarget(cx2))
              .child(div().flex_none().text_size(10).font_semibold().text_color(t.dim).child("TARGET"))
              .child(div().flex_1().min_w(0).text_size(12).font_medium().text_color(t.foreground).truncate().child(target.label))
              .child(div().flex_none().text_size(10).text_color(t.dim).child("cycle ↻")),
          )
          .when(target.id !== "auto", (el) =>
            el.child(
              h_flex()
                .id("vc-target-reset")
                .flex_none()
                .h(30)
                .px(8)
                .items_center()
                .rounded(7)
                .bg(t.raised)
                .border_1()
                .border_color(t.border)
                .text_size(11)
                .text_color(t.muted)
                .cursor_pointer()
                .hover((s) => s.bg(alpha(c.info, 0.12)))
                .on_click((_e, cx2) => this.resetTarget(cx2))
                .child("Auto"),
            ),
          )
          .when(speaking, (el) =>
            el.child(
              h_flex()
                .id("vc-skip-tts")
                .flex_none()
                .h(30)
                .px(12)
                .items_center()
                .rounded(7)
                .bg(alpha(c.warn, 0.18))
                .border_1()
                .border_color(alpha(c.warn, 0.6))
                .text_size(11)
                .font_semibold()
                .text_color(c.warn)
                .cursor_pointer()
                .hover((s) => s.bg(alpha(c.warn, 0.28)))
                .on_click((_e, cx2) => this.skipTts(cx2))
                .child("Skip TTS"),
            ),
          )
          .child(
            h_flex()
              .id("vc-start-stop")
              .flex_none()
              .h(30)
              .px(14)
              .gap(6)
              .items_center()
              .rounded(7)
              .bg(alpha(active ? c.alert : c.ok, 0.2))
              .border_1()
              .border_color(alpha(active ? c.alert : c.ok, 0.65))
              .text_size(12)
              .font_semibold()
              .text_color(active ? c.alert : c.ok)
              .when(!this.busy && !this.startingWorker, (el) =>
                el.cursor_pointer().hover((s) => s.bg(alpha(active ? c.alert : c.ok, 0.3))).on_click((_e, cx2) => this.toggleListening(cx2)),
              )
              .when(this.busy || this.startingWorker, (el) => el.opacity(0.6))
              .child(this.startingWorker ? "Starting…" : active ? "Stop" : "Start"),
          ),
      )
      .child(
        h_flex()
          .gap(10)
          .items_center()
          .child(div().w(34).flex_none().text_size(10).font_semibold().text_color(t.dim).child("LEVEL"))
          .child(
            div()
              .flex_1()
              .h(8)
              .rounded(999)
              .bg(t.background)
              .border_1()
              .border_color(t.border)
              .overflow_hidden()
              .child(div().h_full().w(`${level}%`).rounded(999).bg(levelTone)),
          )
          .child(div().w(34).flex_none().text_right().text_size(10).text_color(t.muted).child(`${level}%`)),
      )
      .when(fwMissing || gemMissing, (el) => {
        const msg = fwMissing
          ? "Local Whisper not installed. Run: ~/.config/herdr-app/mods/voice-control/setup.sh"
          : "Gemini API key missing. Add GEMINI_API_KEY=... to ~/.config/herdr-voice-control/.env";
        const warnTone = fwMissing ? c.warn : c.alert;
        return el.child(
          h_flex()
            .id("vc-setup-hint")
            .px(10)
            .py(7)
            .gap(8)
            .items_center()
            .rounded(7)
            .bg(alpha(warnTone, 0.12))
            .border_1()
            .border_color(alpha(warnTone, 0.45))
            .child(div().w(7).h(7).rounded(999).bg(warnTone).flex_none())
            .child(div().flex_1().min_w(0).text_size(11).text_color(warnTone).child(msg)),
        );
      });
  }

  renderCommandInput(t, c) {
    const canRun = Boolean(String(this.inputState ? this.inputState.value() : this.inputText).trim()) && !this.busy;
    return h_flex()
      .id("vc-input-bar")
      .flex_none()
      .mx(16)
      .mt(10)
      .gap(8)
      .items_center()
      .child(
        this.inputState
          ? Input.new(this.inputState)
              .flex_1()
              .min_w(0)
              .h(34)
              .px(10)
              .rounded(8)
              .border_1()
              .border_color(this.inputFocused ? t.accent || c.info : t.border)
              .bg(t.background)
              .text_size(12)
              .text_color(t.foreground)
          : div()
              .flex_1()
              .min_w(0)
              .h(34)
              .px(10)
              .rounded(8)
              .border_1()
              .border_color(t.border)
              .bg(t.background)
              .flex()
              .items_center()
              .text_size(12)
              .text_color(t.dim)
              .child("Type or test a voice command..."),
      )
      .child(
        h_flex()
          .id("vc-run-btn")
          .flex_none()
          .h(34)
          .px(14)
          .items_center()
          .rounded(8)
          .bg(alpha(c.info, canRun ? 0.22 : 0.1))
          .border_1()
          .border_color(alpha(c.info, canRun ? 0.65 : 0.25))
          .text_size(12)
          .font_semibold()
          .text_color(c.info)
          .when(canRun, (el) => el.cursor_pointer().hover((s) => s.bg(alpha(c.info, 0.32))).on_click((_e, cx2) => this.submitTypedCommand(cx2)))
          .when(!canRun, (el) => el.opacity(0.5))
          .child("Run"),
      );
  }

  renderWorkflowPanel(t, c) {
    const wf = this.workflow();
    if (!wf) return null;
    const status = String(wf.status ?? "planning").toLowerCase();
    const active = this.workflowActive();
    const statusTone =
      status === "completed"
        ? c.ok
        : status === "failed"
          ? c.alert
          : status === "confirming" || status === "awaiting_answer"
            ? c.warn
            : status === "cancelled"
              ? t.dim
              : c.perm;
    const steps = Array.isArray(wf.steps) ? wf.steps : [];
    const maxSteps = Number(wf.max_steps) || 8;
    const stepBadge =
      status === "running" || status === "planning"
        ? `${status.toUpperCase()} ${Math.max(1, Number(wf.step_index) || steps.length || 1)}/${maxSteps}`
        : status.toUpperCase();
    const visibleSteps = steps.slice(-6);
    const question = String(wf.question ?? "").trim();
    const options = Array.isArray(wf.question_options) ? wf.question_options : [];

    return v_flex()
      .id("vc-workflow-panel")
      .flex_none()
      .mx(16)
      .mt(10)
      .px(12)
      .py(10)
      .gap(8)
      .rounded(9)
      .bg(alpha(statusTone, 0.08))
      .border_1()
      .border_color(alpha(statusTone, 0.45))
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .child(pill(stepBadge, statusTone, { size: 10 }))
          .child(
            div()
              .flex_1()
              .min_w(0)
              .text_size(12)
              .font_semibold()
              .text_color(t.foreground)
              .truncate()
              .child(clip(wf.goal || "Herdr Workflow", 88)),
          )
          .when(Boolean(wf.provider), (el) =>
            el.child(pill(clip(wf.provider, 36), c.info, { size: 9 })),
          )
          .when(active, (el) =>
            el.child(
              h_flex()
                .id("vc-workflow-abort")
                .h(24)
                .px(8)
                .items_center()
                .rounded(5)
                .bg(alpha(c.alert, 0.16))
                .border_1()
                .border_color(alpha(c.alert, 0.5))
                .text_size(10)
                .font_semibold()
                .text_color(c.alert)
                .cursor_pointer()
                .hover((s) => s.bg(alpha(c.alert, 0.28)))
                .on_click((_e, cx2) => this.abortWorkflow(cx2))
                .child("Abort (A)"),
            ),
          )
          .when(!active, (el) =>
            el.child(
              h_flex()
                .id("vc-workflow-clear")
                .h(24)
                .px(8)
                .items_center()
                .rounded(5)
                .bg(t.raised)
                .border_1()
                .border_color(t.border)
                .text_size(10)
                .text_color(t.muted)
                .cursor_pointer()
                .hover((s) => s.text_color(t.foreground))
                .on_click((_e, cx2) => this.clearWorkflow(cx2))
                .child("Dismiss"),
            ),
          ),
      )
      .when(visibleSteps.length > 0, (el) =>
        el.child(
          v_flex()
            .gap(4)
            .children(
              visibleSteps.map((st, idx) => {
                const stStatus = String(st?.status ?? "pending").toLowerCase();
                const glyph =
                  stStatus === "done"
                    ? "✓"
                    : stStatus === "running"
                      ? "▶"
                      : stStatus === "confirming"
                        ? "⏸"
                        : stStatus === "error"
                          ? "✗"
                          : "•";
                const tone =
                  stStatus === "done"
                    ? c.ok
                    : stStatus === "running"
                      ? c.perm
                      : stStatus === "confirming"
                        ? c.warn
                        : stStatus === "error"
                          ? c.alert
                          : t.dim;
                const gateLabel = st?.jev?.gate ? String(st.jev.gate) : "";
                const outPreview = st?.output ? clip(st.output, 96) : "";
                return v_flex()
                  .id(`vc-workflow-step-${st?.index ?? idx}`)
                  .px(8)
                  .py(5)
                  .gap(2)
                  .rounded(6)
                  .bg(t.raised)
                  .child(
                    h_flex()
                      .gap(6)
                      .items_center()
                      .child(div().w(14).flex_none().text_size(11).font_semibold().text_color(tone).child(glyph))
                      .child(
                        div()
                          .flex_1()
                          .min_w(0)
                          .text_size(11)
                          .text_color(t.foreground)
                          .truncate()
                          .child(`${st?.index ?? idx + 1}. ${clip(st?.summary || st?.action || "step", 80)}`),
                      )
                      .when(Boolean(gateLabel) && gateLabel !== "auto_safe", (el2) =>
                        el2.child(pill(gateLabel, gateLabel.includes("confirm") ? c.warn : c.teal, { size: 9 })),
                      ),
                  )
                  .when(Boolean(outPreview), (el2) =>
                    el2.child(div().pl(20).text_size(10).text_color(t.dim).truncate().child(outPreview)),
                  );
              }),
            ),
        ),
      )
      .when(status === "awaiting_answer" && Boolean(question), (el) =>
        el.child(
          v_flex()
            .id("vc-workflow-question")
            .px(10)
            .py(8)
            .gap(6)
            .rounded(7)
            .bg(alpha(c.warn, 0.14))
            .border_1()
            .border_color(alpha(c.warn, 0.55))
            .child(div().text_size(11).font_semibold().text_color(c.warn).child(`Question: ${question}`))
            .when(options.length > 0, (el2) =>
              el2.child(
                h_flex()
                  .flex_wrap()
                  .gap(6)
                  .children(
                    options.map((opt, idx) =>
                      h_flex()
                        .id(`vc-workflow-opt-${idx}`)
                        .h(24)
                        .px(9)
                        .items_center()
                        .rounded(5)
                        .bg(alpha(c.info, 0.18))
                        .border_1()
                        .border_color(alpha(c.info, 0.55))
                        .text_size(10)
                        .font_semibold()
                        .text_color(c.info)
                        .cursor_pointer()
                        .hover((s) => s.bg(alpha(c.info, 0.3)))
                        .on_click((_e, cx2) => this.answerWorkflow(opt, cx2))
                        .child(clip(opt, 40)),
                    ),
                  ),
              ),
            )
            .child(div().text_size(10).text_color(t.muted).child("Speak or type your answer in the box above to resume.")),
        ),
      )
      .when(!active && Boolean(wf.summary || wf.error), (el) =>
        el.child(
          div()
            .text_size(11)
            .text_color(status === "failed" ? c.alert : t.muted)
            .child(clip(wf.summary || wf.error, 160)),
        ),
      );
  }

  renderBanners(t, c) {
    const out = [];
    const wfPanel = this.renderWorkflowPanel(t, c);
    if (wfPanel) out.push(wfPanel);
    const pc = this.pendingConfirm();
    if (pc) {
      const summary = clip(pendingConfirmSummary(pc), 96);
      const transcript = clip(pc.transcript ?? pc.text ?? "", 96);
      const reason = clip(pc.reason ?? "", 80);
      const isWfStep = String(pc.intent ?? "") === "workflow_step";
      const confirmTitle = isWfStep ? `Confirm workflow step: ${summary}` : `Confirm destructive action: ${summary}`;
      out.push(
        v_flex()
          .id("vc-confirm-banner")
          .flex_none()
          .mx(16)
          .mt(10)
          .px(12)
          .py(10)
          .gap(8)
          .rounded(8)
          .bg(alpha(c.warn, 0.14))
          .border_1()
          .border_color(alpha(c.warn, 0.65))
          .child(
            h_flex()
              .gap(8)
              .items_center()
              .child(div().w(8).h(8).rounded(999).bg(c.warn).flex_none())
              .child(
                v_flex()
                  .flex_1()
                  .min_w(0)
                  .gap(2)
                  .child(
                    div()
                      .text_size(12)
                      .font_semibold()
                      .text_color(c.warn)
                      .truncate()
                      .child(confirmTitle),
                  )
                  .when(Boolean(transcript), (el) =>
                    el.child(div().text_size(11).text_color(t.foreground).truncate().child(`"${transcript}"`)),
                  )
                  .when(Boolean(reason), (el) =>
                    el.child(div().text_size(10).text_color(t.muted).truncate().child(reason)),
                  ),
              )
              .child(
                h_flex()
                  .flex_none()
                  .gap(6)
                  .items_center()
                  .child(
                    h_flex()
                      .id("vc-confirm-yes")
                      .h(28)
                      .px(10)
                      .items_center()
                      .rounded(6)
                      .bg(alpha(c.warn, 0.22))
                      .border_1()
                      .border_color(alpha(c.warn, 0.7))
                      .text_size(11)
                      .font_semibold()
                      .text_color(c.warn)
                      .when(!this.busy, (el) =>
                        el.cursor_pointer().hover((s) => s.bg(alpha(c.warn, 0.34))).on_click((_e, cx2) => this.confirmPending(cx2)),
                      )
                      .when(this.busy, (el) => el.opacity(0.6))
                      .child("Confirm (Y)"),
                  )
                  .child(
                    h_flex()
                      .id("vc-confirm-no")
                      .h(28)
                      .px(10)
                      .items_center()
                      .rounded(6)
                      .bg(t.raised)
                      .border_1()
                      .border_color(t.border)
                      .text_size(11)
                      .font_semibold()
                      .text_color(t.muted)
                      .when(!this.busy, (el) =>
                        el.cursor_pointer().hover((s) => s.bg(alpha(c.alert, 0.16)).text_color(c.alert)).on_click((_e, cx2) => this.cancelPending(cx2)),
                      )
                      .when(this.busy, (el) => el.opacity(0.6))
                      .child("Cancel (N)"),
                  ),
              ),
          ),
      );
    }
    if (this.error) {
      out.push(
        h_flex()
          .id("vc-error")
          .flex_none()
          .mx(16)
          .mt(10)
          .px(10)
          .py(7)
          .gap(8)
          .items_center()
          .rounded(8)
          .bg(alpha(c.alert, 0.12))
          .border_1()
          .border_color(alpha(c.alert, 0.45))
          .child(div().w(7).h(7).rounded(999).bg(c.alert).flex_none())
          .child(div().flex_1().min_w(0).text_size(11).text_color(c.alert).truncate().child(this.error)),
      );
    }
    if (this.flash && Date.now() - this.flash.at < FLASH_MS) {
      const tone = this.flash.ok ? c.ok : c.alert;
      out.push(
        h_flex()
          .id("vc-flash")
          .flex_none()
          .mx(16)
          .mt(8)
          .px(10)
          .py(6)
          .gap(8)
          .items_center()
          .rounded(8)
          .bg(alpha(tone, 0.12))
          .cursor_pointer()
          .on_click((_e, cx2) => {
            this.flash = null;
            cx2.notify();
          })
          .child(div().w(7).h(7).rounded(999).bg(tone).flex_none())
          .child(div().flex_1().min_w(0).text_size(11).text_color(tone).truncate().child(this.flash.text)),
      );
    }
    return out;
  }

  renderActivityLog(t, c) {
    const entries = this.activityEntries();
    return v_flex()
      .id("vc-log-card")
      .flex_1()
      .min_h(0)
      .mx(16)
      .my(12)
      .rounded(10)
      .bg(t.surface)
      .border_1()
      .border_color(t.border)
      .child(
        h_flex()
          .flex_none()
          .px(12)
          .py(8)
          .items_center()
          .border_b(1)
          .border_color(t.border)
          .child(div().text_size(11).font_semibold().text_color(t.muted).child(`Activity Log (${entries.length})`))
          .child(div().flex_1())
          .when(this.localLog.length > 0, (el) =>
            el.child(
              div()
                .id("vc-clear-local")
                .text_size(10)
                .text_color(t.dim)
                .cursor_pointer()
                .hover((s) => s.text_color(t.foreground))
                .on_click((_e, cx2) => {
                  this.localLog = [];
                  cx2.notify();
                })
                .child("Clear errors"),
            ),
          ),
      )
      .child(
        v_flex()
          .id("vc-log-scroll")
          .flex_1()
          .min_h(0)
          .overflow_y_scrollbar()
          .p(10)
          .gap(6)
          .when(entries.length === 0, (el) =>
            el.child(
              div()
                .py(12)
                .px(6)
                .text_size(12)
                .text_color(t.dim)
                .child("No voice activity yet. Press Space or Start to listen, or type a command above."),
            ),
          )
          .children(
            entries.map((item, idx) => {
              const kind = String(item?.kind ?? item?.type ?? "INFO").toUpperCase();
              const tone = logKindTone(kind, c, t);
              const ts = formatTimestamp(item?.ts ?? item?.time ?? item?.created_at);
              const msg = String(item?.text ?? item?.message ?? "");
              const meta = item?.target?.label || item?.target_label || (typeof item?.target === "string" ? item.target : "");
              return h_flex()
                .id(`vc-log-${idx}`)
                .gap(8)
                .px(8)
                .py(6)
                .items_start()
                .rounded(7)
                .bg(t.raised)
                .child(div().w(54).flex_none().text_size(10).text_color(t.dim).child(ts || "—"))
                .child(pill(kind, tone, { size: 10 }))
                .child(
                  v_flex()
                    .flex_1()
                    .min_w(0)
                    .gap(2)
                    .child(div().text_size(12).text_color(t.foreground).child(msg))
                    .when(Boolean(meta), (el2) => el2.child(div().text_size(10).text_color(t.dim).truncate().child(`→ ${meta}`))),
                );
            }),
          ),
      );
  }

  renderFooter(t) {
    const hints = this.pendingConfirm()
      ? [["Y/N", "Confirm"], ...KEY_HINTS]
      : this.workflowActive()
        ? [["A", "Abort"], ...KEY_HINTS]
        : KEY_HINTS;
    return h_flex()
      .id("vc-footer")
      .flex_none()
      .h(28)
      .px(16)
      .gap(14)
      .items_center()
      .overflow_hidden()
      .bg(t.chrome ?? t.surface)
      .border_t(1)
      .border_color(t.border)
      .children(
        hints.map(([k, label]) =>
          h_flex()
            .flex_none()
            .gap(5)
            .items_center()
            .child(div().px(5).rounded(4).bg(alpha(t.dim, 0.18)).text_size(10).font_semibold().text_color(t.foreground).child(k))
            .child(div().text_size(10).text_color(t.dim).whitespace_nowrap().child(label)),
        ),
      );
  }

  render(_cx) {
    const t = theme();
    const c = palette(t);
    return v_flex()
      .id("voice-control")
      .when(Boolean(this.focus), (el) => el.track_focus(this.focus))
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas ?? t.background)
      .text_color(t.foreground)
      .text_size(12)
      .child(this.renderHeader(t, c))
      .child(this.renderModeBar(t, c))
      .child(this.renderTargetAndMic(t, c))
      .child(this.renderCommandInput(t, c))
      .children(this.renderBanners(t, c))
      .child(this.renderActivityLog(t, c))
      .child(this.renderFooter(t));
  }
}
