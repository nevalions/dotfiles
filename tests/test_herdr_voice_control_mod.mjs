import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";

const STUBS = {
  "gpui-kit": "export const div = () => globalThis.__vc.el('div'); export const svg = () => globalThis.__vc.el('svg'); export class View {}",
  "gpui-base": [
    "export const v_flex = () => globalThis.__vc.el('v_flex');",
    "export const h_flex = () => globalThis.__vc.el('h_flex');",
    "export const ScrollHandle = { new: () => ({}) };",
    "export const InputState = { new: (opts = {}) => globalThis.__vc.createInputState(opts) };",
    "export const Input = { new: (state) => globalThis.__vc.el('input', { inputState: state }) };",
  ].join("\n"),
  herdr: [
    "agents", "appHome", "checking", "closeOverlay", "exec", "focused", "hc", "home",
    "nextCommand", "notify", "playSound", "props", "readTextFile", "run", "settings",
    "spaces", "terminals", "theme", "window",
  ].map((n) => `export const ${n} = (...a) => globalThis.__vc.herdr.${n}(...a);`).join("\n"),
};

registerHooks({
  resolve(specifier, context, next) {
    if (Object.hasOwn(STUBS, specifier)) {
      return { url: `data:text/javascript,${encodeURIComponent(STUBS[specifier])}`, shortCircuit: true };
    }
    return next(specifier, context);
  },
});

const ELEMENT = Symbol("element");

function addChild(parent, ch) {
  if (typeof ch === "string" || typeof ch === "number" || typeof ch === "boolean") {
    parent.children.push(String(ch));
    return;
  }
  const inner = ch?.[ELEMENT];
  if (!inner) throw new Error(`invalid child ${ch === null ? "null" : typeof ch}: ${JSON.stringify(ch)}`);
  if (inner.consumed) throw new Error("element reused as a child");
  inner.consumed = true;
  parent.children.push(inner);
}

function makeEl(kind, sink, extra = {}) {
  const node = { kind, id: null, children: [], handlers: {}, consumed: false, calls: [], ...extra };
  const proxy = new Proxy(node, {
    get(target, prop) {
      if (prop === ELEMENT) return target;
      if (typeof prop === "symbol") return undefined;
      return (...args) => {
        target.calls.push(prop);
        if (prop === "id") {
          target.id = args[0] ?? null;
          return proxy;
        }
        if (prop === "child") {
          addChild(target, args[0]);
          return proxy;
        }
        if (prop === "children") {
          for (const ch of args[0]) addChild(target, ch);
          return proxy;
        }
        if (prop === "when") return args[0] ? args[1](proxy) ?? proxy : proxy;
        if (prop === "map") return args[0](proxy);
        if (prop === "hover" || prop === "active") {
          args[0](makeEl("style", sink));
          return proxy;
        }
        if (prop.startsWith("on_")) {
          const fn = args.find((a) => typeof a === "function");
          target.handlers[prop] = fn;
          sink.handlers.push({ kind: prop, fn, node: target });
          return proxy;
        }
        return proxy;
      };
    },
  });
  return proxy;
}

function text(node) {
  if (typeof node === "string") return node;
  return node.children.map(text).join(" ");
}

function findById(node, id) {
  if (!node || typeof node === "string") return null;
  if (node.id === id) return node;
  for (const ch of node.children) {
    const found = findById(ch, id);
    if (found) return found;
  }
  return null;
}

const THEME = Object.fromEntries(
  ["background", "surface", "canvas", "chrome", "raised", "hover", "selected", "border", "foreground", "muted", "dim", "accent", "solid", "solid_foreground", "working", "blocked", "done", "idle"]
    .map((k, i) => [k, `#${(0x101010 + i * 0x070707).toString(16).slice(0, 6)}`]),
);
for (let i = 0; i < 16; i++) THEME[`ansi${i}`] = `#${(0x202020 + i * 0x0a0a0a).toString(16).slice(0, 6)}`;

const CONFIG_PATH = "/home/test/.config/herdr-voice-control/config.json";
const STATE_PATH = "/home/test/.local/state/herdr-voice-control/state.json";

function harness(overrides = {}) {
  const sink = {
    handlers: [],
    execs: [],
    hcs: [],
    runs: [],
    notifies: [],
    closeOverlays: [],
    playSounds: [],
    timers: [],
    focusCalls: 0,
    inputStates: [],
  };
  const files = { ...(overrides.files ?? {}) };
  if (overrides.config !== undefined) files[CONFIG_PATH] = JSON.stringify(overrides.config);
  if (overrides.state !== undefined) files[STATE_PATH] = JSON.stringify(overrides.state);
  const cmdQueue = [...(overrides.commands ?? [])];

  globalThis.__vc = {
    el: (kind, extra) => makeEl(kind, sink, extra),
    createInputState: (opts = {}) => {
      let val = opts.value ?? "";
      const ls = new Map();
      const st = {
        opts,
        blurred: false,
        focused: false,
        value: () => val,
        set_value: (v) => { val = String(v ?? ""); },
        on: (ev, fn) => { ls.set(ev, fn); return true; },
        emit: (ev, e, cx) => ls.get(ev)?.(e, cx),
        focus: () => { st.focused = true; st.blurred = false; },
        blur: () => { st.blurred = true; st.focused = false; },
      };
      sink.inputStates.push(st);
      return st;
    },
    herdr: {
      readTextFile: async (path) => {
        if (Object.hasOwn(files, path)) return files[path];
        throw new Error(`ENOENT: ${path}`);
      },
      playSound: (...args) => sink.playSounds.push(args),
      settings: () => overrides.settings ?? {},
      focused: () => overrides.focused ?? null,
      terminals: () => overrides.terminals ?? [],
      spaces: () => overrides.spaces ?? [],
      agents: () => overrides.agents ?? [],
      home: () => "/home/test",
      appHome: () => "/home/test/.config/herdr-app",
      props: () => overrides.props ?? { overlay: "ov-voice" },
      theme: () => THEME,
      checking: () => Boolean(overrides.checking),
      window: () => ({ visible: overrides.windowVisible ?? true }),
      closeOverlay: (id) => sink.closeOverlays.push(id),
      nextCommand: () => {
        if (cmdQueue.length > 0) return Promise.resolve(cmdQueue.shift());
        return Promise.reject(new Error("harness: no commands"));
      },
      hc: async (args, opts) => {
        sink.hcs.push({ args, opts });
        if (overrides.onHc) return overrides.onHc(args, opts, files);
        return { code: 0, stdout: "", stderr: "" };
      },
      exec: async (cmd, args, opts) => {
        sink.execs.push({ cmd, args, opts });
        if (overrides.onExec) return overrides.onExec(cmd, args, opts, files);
        return { code: 0, stdout: "ok", stderr: "" };
      },
      run: (name, args) => sink.runs.push({ name, args }),
      notify: (n) => sink.notifies.push(n),
    },
  };

  const tasks = [];
  const cx = {
    focus_handle: () => ({ focus() { sink.focusCalls += 1; } }),
    timer: { every: (ms, fn) => sink.timers.push({ ms, fn }) },
    spawn: (fn) => tasks.push(fn(cx)),
    sleep: async () => {},
    notify() {},
    stop_propagation() { sink.stoppedPropagation = (sink.stoppedPropagation ?? 0) + 1; },
  };
  return {
    sink,
    cx,
    files,
    tasks,
    settle: async () => {
      while (tasks.length) {
        await tasks.shift().catch((e) => {
          if (!/harness: no commands/.test(String(e))) throw e;
        });
      }
    },
  };
}

const mod = await import("../herdr-app/.config/herdr-app/mods/voice-control/main.js");
const VoiceControl = mod.default;

async function boot(overrides = {}) {
  const h = harness(overrides);
  const view = new VoiceControl();
  view.init(overrides.props ?? { overlay: "ov-voice" }, h.cx);
  await h.settle();
  return { view, ...h };
}

test("exported pure helpers behave correctly", () => {
  assert.equal(mod.clip("  hello   world  ", 20), "hello world");
  assert.equal(mod.clip("abcdefghij", 5), "abcd…");

  assert.deepEqual(mod.parseJsonSafe('{"a":1}'), { a: 1 });
  assert.equal(mod.parseJsonSafe("null"), null);
  assert.equal(mod.parseJsonSafe("123"), null);
  assert.equal(mod.parseJsonSafe("{bad"), null);

  assert.equal(mod.normalizeKey({ key: "space" }), "space");
  assert.equal(mod.normalizeKey({ key: "Spacebar" }), "space");
  assert.equal(mod.normalizeKey({ key: " " }), "space");
  assert.equal(mod.normalizeKey({ key: "Esc" }), "escape");
  assert.equal(mod.normalizeKey({ key: "Return" }), "enter");
  assert.equal(mod.normalizeKey({ key: "M" }), "m");
  assert.equal(mod.normalizeKey({}), "");

  assert.equal(mod.normalizePhase("listening"), "LISTENING");
  assert.equal(mod.normalizePhase("Speaking"), "SPEAKING");
  assert.equal(mod.normalizePhase("bogus"), "OFF");
  assert.equal(mod.normalizePhase(null), "OFF");

  const now = 1_700_000_000_000;
  assert.equal(mod.isWorkerAlive(null, now), false);
  assert.equal(mod.isWorkerAlive({ beat: 0 }, now), false);
  assert.equal(mod.isWorkerAlive({ beat: now - 1000 }, now), true);
  assert.equal(mod.isWorkerAlive({ beat: (now - 1000) / 1000 }, now), true);
  assert.equal(mod.isWorkerAlive({ beat: now - 6000 }, now), false);

  assert.equal(mod.clampLevel(-10), 0);
  assert.equal(mod.clampLevel(142.4), 100);
  assert.equal(mod.clampLevel(47.6), 48);
  assert.equal(mod.clampLevel("not-a-number"), 0);

  const opts = mod.buildTargetOptions(
    { space: "sp-1", terminal: "term-focus" },
    [{ id: "sp-1", name: "work", active: true }],
    [
      { address: "term-a1", pane_name: "claude", space_name: "work", space: "sp-1", pane: "p1", status: "working" },
      { address: "term-a1", pane_name: "dup" },
    ],
    [
      { address: "term-a1", name: "claude", state: "running" },
      { address: "term-t2", name: "shell", state: "running" },
      { address: "term-dead", name: "old", state: "exited" },
    ],
  );
  assert.equal(opts.length, 3);
  assert.equal(opts[0].id, "auto");
  assert.equal(opts[0].label, "Focused (auto · work)");
  assert.equal(opts[1].id, "term-a1");
  assert.equal(opts[1].label, "work · claude");
  assert.equal(opts[2].id, "term-t2");
  assert.equal(opts[2].label, "shell");
});

test("checking() === true skips timers, exec, hc, and renders cleanly", async () => {
  const { view, cx, sink } = await boot({ checking: true });
  assert.equal(sink.timers.length, 0);
  assert.equal(sink.execs.length, 0);
  assert.equal(sink.hcs.length, 0);
  assert.equal(sink.inputStates.length, 0);
  const root = view.render(cx)[ELEMENT];
  const out = text(root);
  assert.ok(out.includes("Voice Control"));
  assert.ok(out.includes("Worker: Off"));
});

test("renders active state, config modes, RMS meter, warnings, targets, and activity log", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx } = await boot({
    config: {
      backend: "local",
      capture_mode: "vad",
      route_mode: "commands",
      tts_enabled: true,
    },
    state: {
      phase: "LISTENING",
      beat: nowSec,
      level: 72,
      faster_whisper_installed: true,
      gemini_key_present: true,
      log: [
        { kind: "YOU", ts: nowSec - 5, text: "next space", target_label: "work · claude" },
        { kind: "CMD", ts: nowSec - 4, text: "space.next {}", target: "work" },
      ],
    },
    focused: { space: "sp-1", terminal: "term-a1" },
    spaces: [{ id: "sp-1", name: "work", active: true }],
    agents: [{ address: "term-a1", pane_name: "claude", space_name: "work", space: "sp-1", pane: "p1" }],
  });

  let root = view.render(cx)[ELEMENT];
  let out = text(root);
  assert.ok(out.includes("Local Whisper · VAD · commands"));
  assert.ok(out.includes("LISTENING"));
  assert.ok(out.includes("Worker: Live"));
  assert.ok(out.includes("TTS: On"));
  assert.ok(out.includes("72%"));
  assert.ok(out.includes("Focused (auto · work)"));
  assert.ok(out.includes("Activity Log (2)"));
  assert.ok(out.includes("next space"));
  assert.ok(out.includes("→ work · claude"));

  // Switch to Gemini + PTT + Auto + TTS Off + SPEAKING + pinned target
  view.config = { backend: "gemini", capture_mode: "ptt", route_mode: "auto", tts_enabled: false };
  view.state = {
    phase: "SPEAKING",
    beat: nowSec,
    level: 15,
    faster_whisper_installed: true,
    gemini_key_present: true,
    log: [{ kind: "TTS", ts: nowSec - 1, text: "Sent" }],
  };
  view.cycleTarget(cx);
  root = view.render(cx)[ELEMENT];
  out = text(root);
  assert.ok(out.includes("Gemini · PTT · auto"));
  assert.ok(out.includes("TTS: Off"));
  assert.ok(out.includes("Skip TTS"));
  assert.ok(out.includes("work · claude"));
  assert.ok(findById(root, "vc-target-reset"));

  // Missing setup / API key warning banners render alongside mic controls
  view.config = { backend: "local", capture_mode: "ptt", route_mode: "auto", tts_enabled: false };
  view.state = { ...view.state, faster_whisper_installed: false };
  root = view.render(cx)[ELEMENT];
  out = text(root);
  assert.ok(out.includes("Local Whisper not installed"));
  assert.ok(findById(root, "vc-start-stop"));
  assert.ok(findById(root, "vc-target-cycle"));
  assert.ok(findById(root, "vc-setup-hint"));

  view.config = { backend: "gemini", capture_mode: "ptt", route_mode: "auto", tts_enabled: false };
  view.state = { ...view.state, gemini_key_present: false };
  out = text(view.render(cx)[ELEMENT]);
  assert.ok(out.includes("Gemini API key missing"));
});

test("interactive clicks dispatch set_config, hc worker spawn, start/stop, skip_tts, and run_text", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx, sink, files, settle } = await boot({
    config: { backend: "local", capture_mode: "ptt", route_mode: "auto", tts_enabled: false },
    state: { phase: "OFF", beat: 0, level: 0, faster_whisper_installed: true, gemini_key_present: true, log: [] },
    onExec: async (cmd, args) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(files[CONFIG_PATH]);
        files[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
    onHc: async (_args, _opts, f) => {
      const curState = JSON.parse(f[STATE_PATH]);
      f[STATE_PATH] = JSON.stringify({ ...curState, phase: "LISTENING", beat: Date.now() / 1000 });
      return { code: 0, stdout: "", stderr: "" };
    },
  });

  let root = view.render(cx)[ELEMENT];

  // Backend switch -> Gemini
  findById(root, "vc-stt-gemini").handlers.on_click({}, cx);
  await settle();
  assert.equal(view.backend(), "gemini");
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"backend":"gemini"}'));

  // Capture switch -> VAD
  findById(root, "vc-cap-vad").handlers.on_click({}, cx);
  await settle();
  assert.equal(view.captureMode(), "vad");
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"capture_mode":"vad"}'));

  // TTS toggle -> true
  findById(root, "vc-tts-toggle").handlers.on_click({}, cx);
  await settle();
  assert.equal(view.ttsEnabled(), true);
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"tts_enabled":true}'));

  // Start listening when worker dead -> spawns worker via hc and runs --ctl start
  findById(root, "vc-start-stop").handlers.on_click({}, cx);
  await settle();
  assert.equal(sink.hcs.length, 1);
  assert.deepEqual(sink.hcs[0].args.slice(0, 6), ["run", "--bg", "--rm", "--no-parent", "--name", "voice-control"]);
  assert.ok(sink.execs.some((e) => e.args[2] === "start"));

  // Stop listening when active -> runs --ctl stop
  view.state = { ...view.state, phase: "LISTENING", beat: nowSec };
  root = view.render(cx)[ELEMENT];
  findById(root, "vc-start-stop").handlers.on_click({}, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[2] === "stop"));

  // Skip TTS when SPEAKING -> runs --ctl skip_tts
  view.state = { ...view.state, phase: "SPEAKING", beat: nowSec };
  root = view.render(cx)[ELEMENT];
  findById(root, "vc-skip-tts").handlers.on_click({}, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[2] === "skip_tts"));

  // Input submit -> runs --ctl run_text when worker alive
  files[STATE_PATH] = JSON.stringify({ ...view.state, phase: "OFF", beat: Date.now() / 1000 });
  const inputState = sink.inputStates[0];
  inputState.set_value("next tab");
  inputState.emit("change", {}, cx);
  inputState.emit("submit", {}, cx);
  await settle();
  const runTextCall = sink.execs.find((e) => e.args[2] === "run_text");
  assert.ok(runTextCall);
  assert.deepEqual(JSON.parse(runTextCall.args[4]), { text: "next tab", target: null, route_mode: "auto" });
  assert.equal(inputState.value(), "");

  // When worker dead, submit uses --run-text
  files[STATE_PATH] = JSON.stringify({ phase: "OFF", beat: 0 });
  view.state = { phase: "OFF", beat: 0 };
  inputState.set_value("open palette");
  inputState.emit("submit", {}, cx);
  await settle();
  const oneshotCall = sink.execs.find((e) => e.args[1] === "--run-text");
  assert.ok(oneshotCall);
  assert.equal(oneshotCall.args[2], "open palette");
});

test("keyboard shortcuts respect Input focus and Escape closes overlay only when unfocused", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx, sink, files, settle } = await boot({
    config: { backend: "local", capture_mode: "ptt", route_mode: "auto", tts_enabled: false },
    state: { phase: "OFF", beat: nowSec, log: [] },
    onExec: async (_cmd, args) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(files[CONFIG_PATH]);
        files[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
  });

  // Focused input ignores m/v/t/s/space and Escape blurs instead of closing
  sink.inputStates[0].emit("focus", {}, cx);
  assert.equal(view.inputFocused, true);
  view.onKey({ key: "m" }, cx);
  view.onKey({ key: "space" }, cx);
  await settle();
  assert.equal(sink.execs.length, 0);

  view.onKey({ key: "escape" }, cx);
  assert.equal(view.inputFocused, false);
  assert.equal(sink.inputStates[0].blurred, true);
  assert.equal(sink.closeOverlays.length, 0);

  // Unfocused shortcuts
  view.onKey({ key: "m" }, cx);
  view.onKey({ key: "v" }, cx);
  view.onKey({ key: "t" }, cx);
  view.onKey({ key: "s" }, cx);
  await settle();
  view.onKey({ key: "space" }, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"backend":"gemini"}'));
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"capture_mode":"vad"}'));
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"tts_enabled":true}'));
  assert.ok(sink.execs.some((e) => e.args[2] === "skip_tts"));
  assert.ok(sink.execs.some((e) => e.args[2] === "start"));

  // Modified key ignored
  const execCount = sink.execs.length;
  view.onKey({ key: "m", modifiers: { control: true } }, cx);
  await settle();
  assert.equal(sink.execs.length, execCount);

  // Escape closes overlay
  view.onKey({ key: "escape" }, cx);
  assert.deepEqual(sink.closeOverlays, ["ov-voice"]);
});

test("nextCommand() handles focus, toggle, switch_backend, and toggle_tts", async () => {
  const nowSec = Date.now() / 1000;
  const { sink } = await boot({
    config: { backend: "local", capture_mode: "ptt", route_mode: "auto", tts_enabled: false },
    state: { phase: "OFF", beat: nowSec, log: [] },
    commands: ["focus", "switch_backend", "toggle_tts", "toggle"],
    onExec: async (_cmd, args, _opts, f) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(f[CONFIG_PATH]);
        f[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
  });

  assert.ok(sink.focusCalls >= 2, "initial focus plus nextCommand focus");
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"backend":"gemini"}'));
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"tts_enabled":true}'));
  assert.ok(sink.execs.some((e) => e.args[2] === "start"));
});

test("element reuse invariant holds across renders and rejects reused children", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx } = await boot({
    config: { backend: "gemini", capture_mode: "vad", route_mode: "dictate", tts_enabled: true },
    state: {
      phase: "SPEAKING",
      beat: nowSec,
      level: 95,
      error: "boom",
      faster_whisper_installed: false,
      gemini_key_present: false,
      log: [{ kind: "ERR", ts: nowSec, text: "oops", target: "t1" }],
    },
    agents: [{ address: "t1", pane_name: "codex", space_name: "infra", space: "sp-2", pane: "p2" }],
  });
  view.setFlash(false, "Failed");
  view.pushLocalLog("ERR", "Local err");
  view.cycleTarget(cx);
  view.render(cx);

  // Confirm the harness itself rejects reusing a consumed element
  const parentA = globalThis.__vc.el("div");
  const parentB = globalThis.__vc.el("div");
  const sharedChild = globalThis.__vc.el("div");
  parentA.child(sharedChild);
  assert.throws(() => parentB.child(sharedChild), /element reused as a child/);
});

test("renders Jev controls, no key badge, Safe mode, CONFIRMING phase, and confirm banner", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx } = await boot({
    config: {
      backend: "local",
      capture_mode: "ptt",
      route_mode: "auto",
      tts_enabled: false,
      jev_enabled: true,
      confirm_destructive: true,
    },
    state: {
      phase: "CONFIRMING",
      beat: nowSec,
      level: 0,
      typesafe_key_present: false,
      pending_confirm: {
        id: "pc-1",
        intent: "command",
        command: "space.close",
        args: {},
        summary: "close space",
        transcript: "close this workspace",
        reason: "jev space.close",
      },
      log: [],
    },
  });

  let root = view.render(cx)[ELEMENT];
  let out = text(root);
  assert.ok(out.includes("CONFIRMING"));
  assert.ok(out.includes("Safe: Confirm"));

  const jevToggle = findById(root, "vc-jev-toggle");
  assert.ok(jevToggle);
  const jevText = text(jevToggle);
  assert.ok(jevText.includes("Jev: On"));
  assert.ok(jevText.includes("no key"));

  const banner = findById(root, "vc-confirm-banner");
  assert.ok(banner);
  const bannerText = text(banner);
  assert.ok(bannerText.includes("Confirm destructive action: close space"));
  assert.ok(bannerText.includes('"close this workspace"'));
  assert.ok(bannerText.includes("jev space.close"));
  assert.ok(findById(banner, "vc-confirm-yes"));
  assert.ok(findById(banner, "vc-confirm-no"));
  assert.ok(text(findById(root, "vc-footer")).includes("Y/N"));

  // Toggle to Jev Off (with key present) and Safe: Direct, and clear pending_confirm
  view.config = {
    ...view.config,
    jev_enabled: false,
    confirm_destructive: false,
  };
  view.state = {
    ...view.state,
    phase: "OFF",
    typesafe_key_present: true,
    pending_confirm: null,
  };
  root = view.render(cx)[ELEMENT];
  out = text(root);
  const jevOffText = text(findById(root, "vc-jev-toggle"));
  assert.ok(jevOffText.includes("Jev: Off"));
  assert.ok(!jevOffText.includes("no key"));
  assert.ok(out.includes("Safe: Direct"));
  assert.equal(findById(root, "vc-confirm-banner"), null);
});

test("clicks on Jev, confirm-mode, confirm-yes, and confirm-no dispatch expected ctl actions", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx, sink, files, settle } = await boot({
    config: {
      backend: "local",
      capture_mode: "ptt",
      route_mode: "auto",
      tts_enabled: false,
      jev_enabled: true,
      confirm_destructive: true,
    },
    state: {
      phase: "CONFIRMING",
      beat: nowSec,
      typesafe_key_present: true,
      pending_confirm: {
        id: "pc-click",
        intent: "command",
        command: "space.close",
        summary: "close space",
      },
      log: [],
    },
    onExec: async (_cmd, args, _opts, f) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(f[CONFIG_PATH]);
        f[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      } else if (args[1] === "--ctl" && (args[2] === "confirm" || args[2] === "cancel")) {
        const curState = JSON.parse(f[STATE_PATH]);
        f[STATE_PATH] = JSON.stringify({ ...curState, phase: "off", pending_confirm: null });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
  });

  let root = view.render(cx)[ELEMENT];
  findById(root, "vc-jev-toggle").handlers.on_click({}, cx);
  await settle();
  assert.equal(view.jevEnabled(), false);
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"jev_enabled":false}'));

  root = view.render(cx)[ELEMENT];
  findById(root, "vc-confirm-mode-toggle").handlers.on_click({}, cx);
  await settle();
  assert.equal(view.confirmDestructive(), false);
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"confirm_destructive":false}'));

  // Click vc-confirm-yes -> --ctl confirm
  root = view.render(cx)[ELEMENT];
  findById(root, "vc-confirm-yes").handlers.on_click({}, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[1] === "--ctl" && e.args[2] === "confirm"));
  assert.equal(view.pendingConfirm(), null);

  // Restore pending_confirm and click vc-confirm-no -> --ctl cancel
  const pending = { id: "pc-click-2", intent: "interrupt", summary: "interrupt codex" };
  files[STATE_PATH] = JSON.stringify({ phase: "CONFIRMING", beat: nowSec, pending_confirm: pending, log: [] });
  view.state = { ...view.state, phase: "CONFIRMING", pending_confirm: pending };
  root = view.render(cx)[ELEMENT];
  findById(root, "vc-confirm-no").handlers.on_click({}, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[1] === "--ctl" && e.args[2] === "cancel"));
  assert.equal(view.pendingConfirm(), null);
});

test("keyboard shortcuts handle j toggle and y/enter/n/escape while pending_confirm is active", async () => {
  const nowSec = Date.now() / 1000;
  const pending = { id: "pc-kbd", intent: "command", command: "pane.close", summary: "close pane" };
  const { view, cx, sink, files, settle } = await boot({
    config: {
      backend: "local",
      capture_mode: "ptt",
      route_mode: "auto",
      tts_enabled: false,
      jev_enabled: true,
      confirm_destructive: true,
    },
    state: {
      phase: "CONFIRMING",
      beat: nowSec,
      pending_confirm: pending,
      log: [],
    },
    onExec: async (_cmd, args, _opts, f) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(f[CONFIG_PATH]);
        f[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      } else if (args[1] === "--ctl" && (args[2] === "confirm" || args[2] === "cancel")) {
        const curState = JSON.parse(f[STATE_PATH]);
        f[STATE_PATH] = JSON.stringify({ ...curState, phase: "off", pending_confirm: null });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
  });

  // j toggles jev_enabled
  view.onKey({ key: "j" }, cx);
  await settle();
  assert.equal(view.jevEnabled(), false);
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"jev_enabled":false}'));

  // y confirms pending action
  view.onKey({ key: "y" }, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args[2] === "confirm").length, 1);
  assert.equal(view.pendingConfirm(), null);
  assert.equal(sink.closeOverlays.length, 0);

  // enter confirms pending action
  files[STATE_PATH] = JSON.stringify({ phase: "CONFIRMING", beat: nowSec, pending_confirm: pending, log: [] });
  view.state = { ...view.state, phase: "CONFIRMING", pending_confirm: pending };
  view.onKey({ key: "Return" }, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args[2] === "confirm").length, 2);
  assert.equal(view.pendingConfirm(), null);
  assert.equal(sink.closeOverlays.length, 0);

  // n cancels pending action without closing overlay
  files[STATE_PATH] = JSON.stringify({ phase: "CONFIRMING", beat: nowSec, pending_confirm: pending, log: [] });
  view.state = { ...view.state, phase: "CONFIRMING", pending_confirm: pending };
  view.onKey({ key: "n" }, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args[2] === "cancel").length, 1);
  assert.equal(view.pendingConfirm(), null);
  assert.equal(sink.closeOverlays.length, 0);

  // escape cancels pending action without closing overlay
  files[STATE_PATH] = JSON.stringify({ phase: "CONFIRMING", beat: nowSec, pending_confirm: pending, log: [] });
  view.state = { ...view.state, phase: "CONFIRMING", pending_confirm: pending };
  view.onKey({ key: "Escape" }, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args[2] === "cancel").length, 2);
  assert.equal(view.pendingConfirm(), null);
  assert.equal(sink.closeOverlays.length, 0);

  // escape closes overlay once pending_confirm is cleared
  view.onKey({ key: "Escape" }, cx);
  assert.deepEqual(sink.closeOverlays, ["ov-voice"]);
});

test("renders Workflow route mode, live stepper, question options, workflow confirm, and abort controls", async () => {
  const nowSec = Date.now() / 1000;
  const { view, cx, sink, settle } = await boot({
    config: {
      backend: "local",
      capture_mode: "ptt",
      route_mode: "workflow",
      tts_enabled: false,
      jev_enabled: true,
      confirm_destructive: true,
    },
    state: {
      phase: "AWAITING_ANSWER",
      beat: nowSec,
      typesafe_key_present: true,
      flash_key_present: true,
      pending_confirm: null,
      workflow: {
        id: "wf_abc123",
        goal: "fix failing CI and spawn a factory",
        status: "awaiting_answer",
        step_index: 1,
        max_steps: 8,
        provider: "opencode-go/deepseek-v4.1-flash",
        question: "Which repository should I spawn the factory in?",
        question_options: ["dotfiles", "kube-lvl47"],
        steps: [
          {
            index: 1,
            action: "observe.factory",
            summary: "observe factory",
            status: "done",
            jev: { gate: "auto_safe" },
            output: "2 active lanes, 1 failing release",
          },
        ],
      },
      log: [],
    },
    onExec: async (_cmd, args, _opts, f) => {
      if (args[1] === "--ctl" && args[2] === "set_config") {
        const patch = JSON.parse(args[4]);
        const cur = JSON.parse(f[CONFIG_PATH]);
        f[CONFIG_PATH] = JSON.stringify({ ...cur, ...patch });
      }
      return { code: 0, stdout: "ok", stderr: "" };
    },
  });

  let root = view.render(cx)[ELEMENT];
  assert.ok(findById(root, "vc-route-workflow"));
  assert.ok(findById(root, "vc-workflow-panel"));
  assert.ok(findById(root, "vc-workflow-step-1"));
  assert.ok(findById(root, "vc-workflow-question"));
  assert.ok(findById(root, "vc-workflow-abort"));

  const renderedText = text(root);
  assert.match(renderedText, /fix failing CI and spawn a factory/);
  assert.match(renderedText, /opencode-go\/deepseek-v4\.1-flash/);
  assert.match(renderedText, /Which repository should I spawn the factory in\?/);

  // Clicking quick option dispatches answer_workflow
  findById(root, "vc-workflow-opt-0").handlers.on_click({}, cx);
  await settle();
  assert.ok(
    sink.execs.some(
      (e) => e.args[1] === "--ctl" && e.args[2] === "answer_workflow" && e.args[4] === '{"answer":"dotfiles"}',
    ),
  );

  // Typing into input while awaiting_answer also dispatches answer_workflow
  view.inputState.set_value("kube-lvl47");
  view.submitTypedCommand(cx);
  await settle();
  assert.ok(
    sink.execs.some(
      (e) => e.args[1] === "--ctl" && e.args[2] === "answer_workflow" && e.args[4] === '{"answer":"kube-lvl47"}',
    ),
  );

  // 'a' shortcut aborts active workflow
  view.onKey({ key: "a" }, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[1] === "--ctl" && e.args[2] === "abort_workflow"));

  // 'w' shortcut toggles workflow <-> auto route mode
  view.onKey({ key: "w" }, cx);
  await settle();
  assert.equal(view.routeMode(), "auto");
  assert.ok(sink.execs.some((e) => e.args[2] === "set_config" && e.args[4] === '{"route_mode":"auto"}'));

  // Workflow step confirmation banner shows workflow-specific label
  view.state = {
    ...view.state,
    phase: "CONFIRMING",
    pending_confirm: {
      id: "pc-wf-1",
      intent: "workflow_step",
      summary: "decide alert-9 option 1",
      transcript: "approve alert-9",
      reason: "requires operator confirmation",
    },
    workflow: {
      ...view.state.workflow,
      status: "completed",
      question: "",
      question_options: [],
      summary: "Completed all stages",
    },
  };
  root = view.render(cx)[ELEMENT];
  assert.match(text(findById(root, "vc-confirm-banner")), /Confirm workflow step: decide alert-9 option 1/);
  assert.ok(findById(root, "vc-workflow-clear"));
  findById(root, "vc-workflow-clear").handlers.on_click({}, cx);
  await settle();
  assert.ok(sink.execs.some((e) => e.args[1] === "--ctl" && e.args[2] === "clear_workflow"));
});
