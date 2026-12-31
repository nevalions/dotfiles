import assert from "node:assert/strict";
import test from "node:test";
import { registerHooks } from "node:module";

const STUBS = {
  "gpui-kit": [
    "export const div = () => globalThis.__modTest.el('div');",
    "export const svg = () => globalThis.__modTest.el('svg');",
    "export const image = () => globalThis.__modTest.el('image');",
    "export class View {}",
  ].join(" "),
  "gpui-base": [
    "export const v_flex = () => globalThis.__modTest.el('v_flex');",
    "export const h_flex = () => globalThis.__modTest.el('h_flex');",
    "export const ScrollHandle = { new: () => ({ scroll_to_item() {} }) };",
  ].join(" "),
  herdr: [
    "agents", "terminals", "panes", "focused", "spaces", "machines", "run",
    "theme", "shared", "setShared", "setAgentOrder", "openOverlay", "closeOverlay",
    "props", "window", "layout", "exec", "hc", "watchFolder", "appHome",
    "readTextFile", "checking", "notify", "playSound", "settings",
  ].map((n) => `export const ${n} = (...a) => globalThis.__modTest.herdr.${n}(...a);`).join("\n"),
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

function makeEl(kind, sink) {
  const node = { kind, id: null, children: [], calls: [] };
  const proxy = new Proxy(node, {
    get(target, prop) {
      if (prop === ELEMENT) return target;
      if (typeof prop === "symbol") return undefined;
      return (...args) => {
        target.calls.push({ prop, args });
        if (prop === "id") target.id = args[0];
        if (prop === "child") addChild(target, args[0]);
        if (prop === "children") for (const ch of args[0]) addChild(target, ch);
        if (prop === "when") return args[0] ? args[1](proxy) ?? proxy : proxy;
        if (prop === "hover" || prop === "active") {
          args[0](makeEl("style", sink));
          return proxy;
        }
        return proxy;
      };
    },
  });
  return proxy;
}

function addChild(parent, ch) {
  if (ch == null || typeof ch === "string" || typeof ch === "number" || typeof ch === "boolean") {
    if (ch != null) parent.children.push(String(ch));
    return;
  }
  const inner = ch?.[ELEMENT];
  if (!inner) throw new Error(`invalid child: ${typeof ch}`);
  parent.children.push(inner);
}

function flattenText(node) {
  if (typeof node === "string") return node;
  return node.children.map(flattenText).join(" ");
}

function findNodes(node, pred, out = []) {
  if (!node || typeof node === "string") return out;
  if (pred(node)) out.push(node);
  for (const ch of node.children) findNodes(ch, pred, out);
  return out;
}

const THEME = Object.fromEntries(
  [
    "background", "surface", "canvas", "chrome", "popover", "raised", "hover",
    "selected", "border", "input", "foreground", "muted", "dim", "accent",
    "solid", "solid_foreground", "working", "blocked", "done", "idle", "unknown",
  ].map((k, i) => [k, `#${(0x111111 + i * 0x050505).toString(16).slice(0, 6)}`]),
);
for (let i = 0; i < 16; i += 1) THEME[`ansi${i}`] = `#${(0x202020 + i * 0x080808).toString(16).slice(0, 6)}`;
THEME.ansi6 = "#94e2d5";

function setupEnv(overrides = {}) {
  const storage = new Map();
  globalThis.localStorage = {
    getItem: (k) => (storage.has(k) ? storage.get(k) : null),
    setItem: (k, v) => storage.set(k, String(v)),
    removeItem: (k) => storage.delete(k),
  };
  const sharedState = { ...(overrides.shared ?? {}) };
  const sink = {
    sounds: [],
    closedOverlays: [],
    notifies: [],
    agentOrders: [],
    runs: [],
  };
  globalThis.__modTest = {
    el: (kind) => makeEl(kind, sink),
    herdr: {
      agents: () => overrides.agents ?? [],
      terminals: () => overrides.terminals ?? [],
      panes: () => overrides.panes ?? [],
      focused: () => overrides.focused ?? null,
      spaces: () => overrides.spaces ?? [],
      machines: () => overrides.machines ?? [],
      run: (name, args) => sink.runs.push({ name, args }),
      theme: () => THEME,
      shared: (k) => sharedState[k],
      setShared: (k, v) => { sharedState[k] = v; },
      setAgentOrder: (ord) => sink.agentOrders.push(ord),
      openOverlay: () => "ov-1",
      closeOverlay: (id) => { sink.closedOverlays.push(id); return null; },
      props: () => overrides.props ?? {},
      window: () => overrides.window ?? { visible: true, active: true, platform: "linux" },
      layout: () => ({ id: "root", children: [{ id: "sidebar", size: { px: overrides.sidebarWidth ?? 288 } }] }),
      exec: async () => ({ code: 1, stdout: "", stderr: "" }),
      hc: async () => ({ code: 0, stdout: JSON.stringify({ machines: [] }), stderr: "" }),
      watchFolder: () => {
        const p = new Promise(() => {});
        p.cancel = () => {};
        return p;
      },
      appHome: () => "/tmp/herdr-app-test",
      readTextFile: async () => overrides.readTextFile ? overrides.readTextFile() : null,
      checking: () => Boolean(overrides.checking),
      notify: (n) => { sink.notifies.push(n); return "notif-1"; },
      playSound: (s) => { sink.sounds.push(s); return null; },
      settings: () => overrides.settings ?? { sounds: { enabled: true, done: "sounds/silent.mp3" } },
    },
  };
  const timers = [];
  const cx = {
    timer: { every(ms, fn) { timers.push({ ms, fn }); }, after(_ms, fn) { fn(cx); } },
    spawn() {},
    notify() {},
    stop_propagation() {},
    write_to_clipboard() {},
  };
  return { sink, cx, sharedState, timers };
}

const { default: AgentsPlus, isFactoryTerminal, displayStatus, summarizeAgents } = await import("../herdr-app/.config/herdr-app/mods/agents-plus/main.js");
const { default: ToastPlus, classifyAgentDoneToast, classifyPermissionToast } = await import("../herdr-app/.config/herdr-app/mods/toast-plus/main.js");
const {
  default: SpacesPlus,
  aggregateAgents,
  MACHINE_LOCAL_COLOR,
  MACHINE_PALETTE,
  machineColorMap,
  aggregateMachine,
} = await import("../herdr-app/.config/herdr-app/mods/spaces-plus/main.js");

test("agents-plus puts factory working/done/idle under Factory work and keeps non-factory working/done separate", () => {
  const { cx, sink } = setupEnv({
    shared: { "agents.sort": "priority" },
    spaces: [
      { id: "sp-hq", name: "factory-hq", tabs: [{ id: "tb-hq", name: "1", named: false, active: true }] },
      { id: "sp-lane", name: "ansible-m8qu", tabs: [{ id: "tb-lane", name: "1", named: false, active: true }] },
      { id: "sp-user", name: "dotfiles", tabs: [{ id: "tb-user", name: "1", named: false, active: true }] },
    ],
    terminals: [
      { address: "bay-claw/t7", state: "live", labels: { "factory.agent": "ceo" } },
      { address: "t4v", state: "live", labels: { "factory.agent": "brain-ansible-m8qu" } },
      { address: "t4w", state: "live", labels: { "factory.agent": "build-ansible-m8qu" } },
      { address: "t4w-sub", state: "live", parent: "t4w", labels: {} },
      { address: "t98", state: "live", labels: {} },
      { address: "t99", state: "live", labels: {} },
    ],
    agents: [
      { address: "bay-claw/t7", pane: "p-hq", space: "sp-hq", space_name: "factory-hq", tab: "tb-hq", status: "done", seq: 5, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
      { address: "t4v", pane: "p-brain", space: "sp-lane", space_name: "ansible-m8qu", tab: "tb-lane", status: "working", seq: 6, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
      { address: "t4w", pane: "p-build", space: "sp-lane", space_name: "ansible-m8qu", tab: "tb-lane", status: "idle", seq: 4, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
      { address: "t98", pane: "p-user-w", space: "sp-user", space_name: "dotfiles", tab: "tb-user", status: "working", seq: 8, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
      { address: "t99", pane: "p-user", space: "sp-user", space_name: "dotfiles", tab: "tb-user", status: "done", seq: 7, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
    ],
  });

  const termMap = new Map(globalThis.__modTest.herdr.terminals().map((t) => [t.address, t]));
  assert.equal(isFactoryTerminal("t4w-sub", termMap), true);
  assert.equal(isFactoryTerminal("t99", termMap), false);
  assert.equal(displayStatus("working", true), "factory_working");
  assert.equal(displayStatus("done", true), "factory_idle");
  assert.equal(displayStatus("idle", true), "factory_idle");
  assert.equal(displayStatus("blocked", true), "blocked");
  assert.equal(displayStatus("working", false), "working");
  assert.equal(displayStatus("done", false), "done");

  const view = new AgentsPlus();
  view.init({}, cx);
  const tree = view.render(cx)[ELEMENT];
  const secDone = findNodes(tree, (n) => n.id === "sec-5");
  const secWorking = findNodes(tree, (n) => n.id === "sec-4");
  const secFactoryWorking = findNodes(tree, (n) => n.id === "sec-3");
  const secFactoryIdle = findNodes(tree, (n) => n.id === "sec-2");
  const secIdle = findNodes(tree, (n) => n.id === "sec-1");
  const summaryNode = findNodes(tree, (n) => n.id === "ag-summary");

  assert.equal(secDone.length, 1);
  assert.match(flattenText(secDone[0]), /Done 1/);
  assert.equal(secWorking.length, 1);
  assert.match(flattenText(secWorking[0]), /Working 1/);
  assert.equal(secFactoryWorking.length, 1);
  assert.match(flattenText(secFactoryWorking[0]), /Factory working 1/);
  assert.equal(secFactoryIdle.length, 1);
  assert.match(flattenText(secFactoryIdle[0]), /Factory idle 2/);
  assert.equal(secIdle.length, 0);
  assert.equal(summaryNode.length, 1);
  assert.match(flattenText(summaryNode[0]), /2 working · 5 online · 2 hosts/);

  // Order must place personal Done (t99) -> personal Working (t98) -> Factory working (t4v) -> Factory idle (bay-claw/t7 done, t4w idle)
  assert.deepEqual(sink.agentOrders.at(-1), ["t99", "t98", "t4v", "bay-claw/t7", "t4w"]);

  const rawAgents = globalThis.__modTest.herdr.agents();
  const s = summarizeAgents(rawAgents, termMap);
  assert.deepEqual(s, {
    online: 5,
    working: 2,
    blocked: 0,
    factory: 3,
    factoryWorking: 1,
    personal: 2,
    personalWorking: 1,
    hosts: 2,
  });
});

test("agents-plus grouped view renders Factory pill instead of done dot for factory agents", () => {
  const { cx } = setupEnv({
    shared: { "agents.sort": "grouped" },
    spaces: [{ id: "sp-hq", name: "factory-hq", tabs: [{ id: "tb-hq", name: "1", named: false, active: true }] }],
    terminals: [{ address: "bay-claw/t7", state: "live", labels: { "factory.agent": "ceo" } }],
    agents: [{ address: "bay-claw/t7", pane: "p-hq", space: "sp-hq", space_name: "factory-hq", tab: "tb-hq", status: "done", seq: 5, focused: false, pinned: false, program: { key: "agy", name: "agy" } }],
  });

  const view = new AgentsPlus();
  view.init({}, cx);
  const rendered = flattenText(view.render(cx)[ELEMENT]);
  assert.ok(rendered.includes("Factory"));
  assert.ok(!rendered.includes("Done"));
});

test("toast-plus suppresses factory finished toasts silently and plays done.mp3 for non-factory finished toasts", () => {
  const terminals = [
    { address: "t4v", state: "live", labels: { "factory.agent": "brain-ansible-m8qu" } },
    { address: "t99", state: "live", labels: {} },
  ];
  const agents = [
    { address: "t4v", pane: "p-brain", space_name: "ansible-m8qu", pane_name: "brain-ansible-m8qu", status: "done" },
    { address: "t99", pane: "p-user", space_name: "dotfiles", pane_name: null, status: "done" },
  ];

  // 1. Factory pipeline finished toast -> suppressed, no sound, overlay closed
  const factoryEnv = setupEnv({
    terminals,
    agents,
    props: {
      overlay: "ov-factory",
      level: "success",
      title: "ansible-m8qu finished",
      action: { name: "pane.focus", args: { pane: "p-brain" } },
    },
  });
  const factoryToast = new ToastPlus();
  factoryToast.init({}, factoryEnv.cx);
  assert.equal(factoryToast.suppressed, true);
  assert.ok(factoryEnv.sink.closedOverlays.includes("ov-factory"));
  assert.deepEqual(factoryEnv.sink.sounds, []);

  // 2. Non-factory finished toast -> plays sounds/done.mp3 once, renders toast
  const userEnv = setupEnv({
    terminals,
    agents,
    props: {
      overlay: "ov-user",
      level: "success",
      title: "dotfiles finished",
      action: { name: "pane.focus", args: { pane: "p-user" } },
    },
  });
  const userToast = new ToastPlus();
  userToast.init({}, userEnv.cx);
  assert.equal(userToast.suppressed, false);
  assert.deepEqual(userEnv.sink.closedOverlays, []);
  assert.deepEqual(userEnv.sink.sounds, ["sounds/done.mp3"]);
  assert.match(flattenText(userToast.render(userEnv.cx)[ELEMENT]), /dotfiles finished/);

  // 3. Blocked / Needs you toast for factory agent -> NOT suppressed
  const blockedClass = classifyAgentDoneToast(
    { level: "error", title: "ansible-m8qu needs you", action: { name: "pane.focus", args: { pane: "p-brain" } } },
    { agents, terminals, panes: [] },
  );
  assert.deepEqual(blockedClass, { isAutoDone: false, isFactory: false });
});

test("spaces-plus aggregates factory pipeline done/idle as factory instead of done", () => {
  const termMap = new Map([
    ["t4v", { address: "t4v", labels: { "factory.agent": "brain-1" } }],
    ["t99", { address: "t99", labels: {} }],
  ]);

  const factoryAgg = aggregateAgents(
    [{ address: "t4v", status: "done", space_name: "lane-1", pane_name: "brain-1" }],
    null,
    termMap,
  );
  assert.equal(factoryAgg.status, "factory");
  assert.equal(factoryAgg.done, 0);
  assert.equal(factoryAgg.factory, 1);
  assert.equal(factoryAgg.factoryDone, 1);

  const userAgg = aggregateAgents(
    [{ address: "t99", status: "done", space_name: "dotfiles", pane_name: null }],
    null,
    termMap,
  );
  assert.equal(userAgg.status, "done");
  assert.equal(userAgg.done, 1);
  assert.equal(userAgg.factory, 0);
});

test("spaces-plus backs off notification polling when hidden and when local metadata is watched", () => {
  const realNow = Date.now;
  let fakeNow = 1_000_000;
  Date.now = () => fakeNow;
  const bootSpaces = (overrides) => {
    const { cx, timers } = setupEnv(overrides);
    const view = new SpacesPlus();
    view.init({}, cx);
    const tick = timers.find((t) => t.ms === 3000);
    assert.ok(tick, "meta poll timer registered");
    const calls = { notif: 0, meta: 0 };
    view.refreshNotifications = () => { calls.notif += 1; };
    view.refreshMetadata = () => { calls.meta += 1; };
    return { view, cx, tick, calls };
  };
  try {
    const hidden = bootSpaces({ window: { visible: false } });
    for (let i = 0; i < 3; i += 1) {
      fakeNow += 3000;
      hidden.tick.fn(hidden.cx);
    }
    assert.equal(hidden.calls.notif, 0, "hidden window skips 3s notification polls");
    assert.equal(hidden.calls.meta, 0, "hidden window never refreshes metadata");
    fakeNow += 22000;
    hidden.tick.fn(hidden.cx);
    assert.equal(hidden.calls.notif, 1, "hidden window polls notifications at most every 30s");
    assert.equal(hidden.calls.meta, 0);

    fakeNow = 2_000_000;
    const watched = bootSpaces({});
    assert.ok(watched.view.metaWatch, "local metadata watch established");
    fakeNow += 3000;
    watched.tick.fn(watched.cx);
    assert.equal(watched.calls.notif, 0, "watched local-only skips the 3s poll");
    fakeNow += 12000;
    watched.tick.fn(watched.cx);
    assert.equal(watched.calls.notif, 1, "watched local-only polls every 15s");
    assert.equal(watched.calls.meta, 1);

    fakeNow = 3_000_000;
    const unwatched = bootSpaces({});
    unwatched.view.metaWatch = null;
    fakeNow += 3000;
    unwatched.tick.fn(unwatched.cx);
    assert.equal(unwatched.calls.notif, 1, "visible without watch keeps 3s polling");
    assert.equal(unwatched.calls.meta, 1);

    fakeNow = 4_000_000;
    const remote = bootSpaces({});
    remote.view.machines = [{ name: "bay", state: "connected" }];
    fakeNow += 3000;
    remote.tick.fn(remote.cx);
    assert.equal(remote.calls.notif, 1, "connected remote keeps 3s polling");
    assert.equal(remote.calls.meta, 1);
  } finally {
    Date.now = realNow;
  }
});

test("agents-plus lists separate factory-decisions session in Needs you when alert active and Factory work when clear", () => {
  const decSpace = { id: "bay-claw/sp-dec", name: "factory-decisions", machine: "bay-claw", active: false, tabs: [{ id: "bay-claw/tb-dec", name: "1", named: false, active: true }] };
  const decPane = { pane: "bay-claw/p-dec", tab: "bay-claw/tb-dec", terminal: "bay-claw/t121", focused: false };

  const alertEnv = setupEnv({
    spaces: [decSpace],
    panes: [decPane],
    shared: { "agents.sort": "priority", "spaces-plus.badges": { "bay-claw/sp-dec": { key: "factory_alert", text: "▲1 DECIDE" } } },
  });
  const alertView = new AgentsPlus();
  alertView.init({}, alertEnv.cx);
  const alertTree = alertView.render(alertEnv.cx)[ELEMENT];
  const alertText = flattenText(alertTree);
  assert.match(alertText, /Needs you/);
  assert.match(alertText, /factory-decisions/);
  assert.match(alertText, /▲1 DECIDE/);
  assert.deepEqual(alertEnv.sink.agentOrders.at(-1), [], "decision session does not hijack agent.select order");
  const clickNodes = findNodes(alertTree, (n) => n.id === "ag-bay-claw/t121");
  assert.equal(clickNodes.length, 1);
  const onClick = clickNodes[0].calls.find((c) => c.prop === "on_click")?.args?.[0];
  assert.equal(typeof onClick, "function");
  onClick({}, alertEnv.cx);
  assert.deepEqual(alertEnv.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/sp-dec" } });

  const clearEnv = setupEnv({
    spaces: [decSpace],
    panes: [decPane],
    shared: { "agents.sort": "priority", "spaces-plus.badges": { "bay-claw/sp-dec": { key: "factory_stats", text: "✓ clear" } } },
  });
  const clearView = new AgentsPlus();
  clearView.init({}, clearEnv.cx);
  const clearText = flattenText(clearView.render(clearEnv.cx)[ELEMENT]);
  assert.match(clearText, /Factory idle/);
  assert.match(clearText, /factory-decisions/);
  assert.match(clearText, /✓ clear/);
});

test("agents-plus puts physical permission factory panes in Needs permission above Needs you", () => {
  const { cx } = setupEnv({
    shared: {
      "agents.sort": "priority",
      "spaces-plus.badges": {
        "sp-lane": { key: "factory_perm", text: "🔑PERM:impl 2m" },
        "sp-dec": { key: "factory_alert", text: "▲1 DECIDE" },
      },
      "spaces-plus.permPanes": ["t4w"],
    },
    spaces: [
      { id: "sp-lane", name: "kube-impl-1", tabs: [{ id: "tb-lane", name: "1", named: false, active: true }] },
      { id: "sp-dec", name: "factory-decisions", tabs: [{ id: "tb-dec", name: "1", named: false, active: true }] },
    ],
    panes: [{ pane: "p-dec", tab: "tb-dec", terminal: "t-dec", focused: false }],
    terminals: [{ address: "t4w", state: "live", labels: { "factory.agent": "build-kube-impl-1" } }],
    agents: [
      { address: "t4w", pane: "p-build", space: "sp-lane", space_name: "kube-impl-1", tab: "tb-lane", status: "blocked", seq: 6, focused: false, pinned: false, program: { key: "agy", name: "agy" } },
    ],
  });

  assert.equal(displayStatus("blocked", true, true), "permission");
  assert.equal(displayStatus("blocked", true, false), "blocked");

  const view = new AgentsPlus();
  view.init({}, cx);
  const tree = view.render(cx)[ELEMENT];
  const secPerm = findNodes(tree, (n) => n.id === "sec-7");
  const secNeedsYou = findNodes(tree, (n) => n.id === "sec-6");
  assert.equal(secPerm.length, 1);
  assert.match(flattenText(secPerm[0]), /Needs permission 1/);
  assert.equal(secNeedsYou.length, 1);
  assert.match(flattenText(secNeedsYou[0]), /Needs you 1/);
});

test("toast-plus distinguishes physical permission toasts with PERM badge", () => {
  assert.deepEqual(classifyPermissionToast({ level: "warning", title: "Permission needed: kube-impl-1" }), { isPermission: true });
  assert.deepEqual(classifyPermissionToast({ level: "error", title: "Factory HQ chat needs input" }), { isPermission: false });

  const env = setupEnv({
    props: {
      overlay: "ov-perm",
      level: "warning",
      title: "Permission needed: kube-impl-1",
      body: "docker compose up",
      action: { name: "pane.focus", args: { pane: "p-build" } },
    },
  });
  const toast = new ToastPlus();
  toast.init({}, env.cx);
  assert.equal(toast.suppressed, false);
  const rendered = flattenText(toast.render(env.cx)[ELEMENT]);
  assert.match(rendered, /PERM/);
  assert.match(rendered, /Permission needed: kube-impl-1/);
});

test("agents-plus lists separate factory-deployments session in Needs you on failure and Factory work when approving/clear", () => {
  const depSpace = { id: "bay-claw/sp-dep", name: "factory-deployments", machine: "bay-claw", active: false, tabs: [{ id: "bay-claw/tb-dep", name: "1", named: false, active: true }] };
  const depPane = { pane: "bay-claw/p-dep", tab: "bay-claw/tb-dep", terminal: "bay-claw/t222", focused: false };

  const failEnv = setupEnv({
    spaces: [depSpace],
    panes: [depPane],
    shared: { "agents.sort": "priority", "spaces-plus.badges": { "bay-claw/sp-dep": { key: "factory_alert", text: "▲1 FAIL" } } },
  });
  const failView = new AgentsPlus();
  failView.init({}, failEnv.cx);
  const failTree = failView.render(failEnv.cx)[ELEMENT];
  const failText = flattenText(failTree);
  assert.match(failText, /Needs you/);
  assert.match(failText, /factory-deployments/);
  assert.match(failText, /▲1 FAIL/);
  assert.deepEqual(failEnv.sink.agentOrders.at(-1), [], "deployments session does not hijack agent.select order");
  const clickNodes = findNodes(failTree, (n) => n.id === "ag-bay-claw/t222");
  assert.equal(clickNodes.length, 1);
  clickNodes[0].calls.find((c) => c.prop === "on_click").args[0]({}, failEnv.cx);
  assert.deepEqual(failEnv.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/sp-dep" } });

  // Hover exposes GUI quick-open button targeting mod.open:factory-deployments.
  clickNodes[0].calls.find((c) => c.prop === "on_hover").args[0](true, failEnv.cx);
  const hoveredTree = failView.render(failEnv.cx)[ELEMENT];
  const guiBtns = findNodes(hoveredTree, (n) => n.id === "con-gui-bay-claw/sp-dep");
  assert.equal(guiBtns.length, 1);
  guiBtns[0].calls.find((c) => c.prop === "on_click").args[0]({}, failEnv.cx);
  assert.deepEqual(failEnv.sink.runs.at(-1), { name: "mod.open", args: { name: "factory-deployments" } });

  const warnEnv = setupEnv({
    spaces: [depSpace],
    panes: [depPane],
    shared: { "agents.sort": "priority", "spaces-plus.badges": { "bay-claw/sp-dep": { key: "factory_warn", text: "◌2 APPROVE" } } },
  });
  const warnView = new AgentsPlus();
  warnView.init({}, warnEnv.cx);
  const warnText = flattenText(warnView.render(warnEnv.cx)[ELEMENT]);
  assert.match(warnText, /Factory idle/);
  assert.match(warnText, /factory-deployments/);
  assert.match(warnText, /◌2 APPROVE/);
});

test("toast-plus suppresses auto-done toasts for factory-deployments and factory-decisions", () => {
  for (const spaceName of ["factory-deployments", "factory-decisions"]) {
    const env = setupEnv({
      terminals: [{ address: "t-1", state: "live", labels: {} }],
      agents: [{ address: "t-1", pane: "p-1", space_name: spaceName, pane_name: null, status: "done" }],
      props: {
        overlay: `ov-${spaceName}`,
        title: `${spaceName} finished`,
        level: "success",
        action: { name: "pane.focus", args: { pane: "p-1" } },
      },
    });
    const toast = new ToastPlus();
    toast.init({}, env.cx);
    assert.equal(toast.suppressed, true);
  }
});

function callOf(node, prop) {
  return node?.calls?.find((c) => c.prop === prop)?.args;
}

test("spaces-plus assigns distinct node header colors for local and up to 6 remote machines", () => {
  const remotes = ["bay-claw", "archlinux", "asus-nix", "node-d", "node-e", "node-f"];
  const map = machineColorMap(remotes);
  assert.equal(map.get(null).fg, MACHINE_LOCAL_COLOR);
  const remoteColors = remotes.map((name) => map.get(name).fg);
  assert.equal(new Set(remoteColors).size, MACHINE_PALETTE.length);
  assert.ok(!remoteColors.includes(MACHINE_LOCAL_COLOR));
  assert.equal(map.get("bay-claw").bg, `${map.get("bay-claw").fg}1f`);
  assert.equal(map.get("bay-claw").border, `${map.get("bay-claw").fg}52`);
});

test("spaces-plus renders high-contrast node header cards with state pills, counts, folded alerts, and accurate activeAt", () => {
  const env = setupEnv({
    spaces: [
      { id: "sp-local", name: "dotfiles", active: false, tabs: [] },
      { id: "sp-arch-1", name: "kube-lvl47", machine: "archlinux", active: true, tabs: [] },
      { id: "sp-arch-2", name: "ansible", machine: "archlinux", active: false, tabs: [] },
      { id: "sp-bay", name: "factory-hq", machine: "bay-claw", active: false, tabs: [] },
    ],
    agents: [
      { address: "bay-1", space: "sp-bay", status: "blocked", space_name: "factory-hq" },
      { address: "arch-1", space: "sp-arch-1", status: "working", space_name: "kube-lvl47" },
    ],
    machines: [
      { name: "archlinux", state: "connected" },
      { name: "bay-claw", state: "connected" },
      { name: "asus-nix", state: "unreachable" },
      { name: "edge-box", state: "needs_login" },
    ],
  });

  const view = new SpacesPlus();
  view.init({}, env.cx);
  view.machines = globalThis.__modTest.herdr.machines();
  view.folded = new Set(["bay-claw"]);
  view.meta = { "sp-bay": { factory_alert: "▲1 FAIL" } };

  const tree = view.render(env.cx)[ELEMENT];
  const localHead = findNodes(tree, (n) => n.id === "machine-local")[0];
  const archHead = findNodes(tree, (n) => n.id === "machine-archlinux")[0];
  const asusHead = findNodes(tree, (n) => n.id === "machine-asus-nix")[0];
  const bayHead = findNodes(tree, (n) => n.id === "machine-bay-claw")[0];
  const edgeHead = findNodes(tree, (n) => n.id === "machine-edge-box")[0];

  assert.ok(localHead && archHead && asusHead && bayHead && edgeHead);
  assert.equal(callOf(localHead, "h")[0], 30);
  assert.equal(callOf(localHead, "mt")[0], 2);
  assert.equal(callOf(archHead, "mt")[0], 10);
  assert.equal(callOf(localHead, "text_size")[0], 12);
  assert.equal(callOf(archHead, "border_1").length, 0);
  assert.notEqual(callOf(localHead, "bg")[0], callOf(archHead, "bg")[0]);
  assert.notEqual(callOf(archHead, "bg")[0], callOf(bayHead, "bg")[0]);
  assert.match(callOf(archHead, "tooltip")[0], /archlinux · connected · 2 spaces · 1 working/);

  const archCount = findNodes(tree, (n) => n.id === "machine-count-archlinux")[0];
  assert.equal(flattenText(archCount), "2");
  assert.match(flattenText(asusHead), /unreachable/);
  assert.match(flattenText(edgeHead), /login/);
  assert.match(callOf(edgeHead, "tooltip")[0], /hc machine login edge-box/);

  const bayUrgent = findNodes(tree, (n) => n.id === "machine-urgent-bay-claw")[0];
  assert.equal(flattenText(bayUrgent), "!2");
  assert.equal(findNodes(tree, (n) => n.id === "space-sp-bay").length, 0);

  // Order: localHead(0), sp-local(1), archHead(2), sp-arch-1(3, active), sp-arch-2(4), ...
  assert.equal(view.activeAt, 3);

  const summary = aggregateMachine(
    [{ w: { id: "sp-bay", status: null } }],
    new Map([["sp-bay", [{ address: "bay-1", status: "blocked" }]]]),
    new Map(),
    view.meta,
  );
  assert.equal(summary.urgent, 2);
  assert.deepEqual(summary.parts, ["1 space", "2 urgent"]);
});

test("spaces-plus hides node headers with no remotes and tints collapsed rail headers", () => {
  const soloEnv = setupEnv({
    spaces: [{ id: "sp-1", name: "dotfiles", active: true, tabs: [] }],
  });
  const soloView = new SpacesPlus();
  soloView.init({}, soloEnv.cx);
  const soloTree = soloView.render(soloEnv.cx)[ELEMENT];
  assert.equal(findNodes(soloTree, (n) => n.id === "machine-local").length, 0);
  assert.equal(soloView.activeAt, 0);

  const railEnv = setupEnv({
    sidebarWidth: 72,
    spaces: [
      { id: "sp-1", name: "dotfiles", active: false, tabs: [] },
      { id: "sp-2", name: "kube-lvl47", machine: "archlinux", active: true, tabs: [] },
    ],
    machines: [{ name: "archlinux", state: "connected" }],
  });
  const railView = new SpacesPlus();
  railView.init({}, railEnv.cx);
  railView.machines = [{ name: "archlinux", state: "connected" }];
  const railTree = railView.render(railEnv.cx)[ELEMENT];
  const localRail = findNodes(railTree, (n) => n.id === "machine-local")[0];
  const archRail = findNodes(railTree, (n) => n.id === "machine-archlinux")[0];
  assert.ok(localRail && archRail);
  assert.equal(callOf(localRail, "w")[0], 32);
  assert.equal(callOf(archRail, "mt")[0], 6);
  assert.notEqual(callOf(localRail, "bg")[0], callOf(archRail, "bg")[0]);
  assert.ok(callOf(archRail, "border_color")[0]);
});
