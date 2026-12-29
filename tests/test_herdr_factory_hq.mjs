import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { registerHooks } from "node:module";

const STUBS = {
  "gpui-kit": "export const div = () => globalThis.__hq.el('div'); export const svg = () => globalThis.__hq.el('svg'); export class View {}",
  "gpui-base": [
    "export const v_flex = () => globalThis.__hq.el('v_flex');",
    "export const h_flex = () => globalThis.__hq.el('h_flex');",
    "export const ScrollHandle = { new: () => ({}) };",
    "export const InputState = { new: (opts = {}) => { if (globalThis.__hq?.inRender) throw new Error('InputState.new(...) cannot run during render'); let val = opts.value ?? ''; const ls = new Map(); return { value: () => val, set_value: (v) => { if (globalThis.__hq?.inRender) throw new Error('InputState.set_value(...) cannot run during render'); val = String(v ?? ''); }, on: (ev, fn) => { ls.set(ev, fn); return true; }, emit: (ev, e, cx) => ls.get(ev)?.(e, cx), focus: () => {}, blur: () => { if (globalThis.__hq?.inRender) throw new Error('InputState.blur() cannot run during render'); } }; } };",
    "export const Input = { new: () => globalThis.__hq.el('input') };",
  ].join("\n"),
  herdr: [
    "exec", "home", "props", "theme", "run", "spaces", "panes", "agents", "terminals", "checking", "window", "nextCommand", "notify",
  ].map((n) => `export const ${n} = (...a) => globalThis.__hq.herdr.${n}(...a);`).join("\n"),
};

registerHooks({
  resolve(specifier, context, next) {
    if (Object.hasOwn(STUBS, specifier)) return { url: `data:text/javascript,${encodeURIComponent(STUBS[specifier])}`, shortCircuit: true };
    return next(specifier, context);
  },
});

const allowed = process.env.HQ_METHODS ? new Set(readFileSync(process.env.HQ_METHODS, "utf8").split(/\s+/).filter(Boolean)) : null;
const ELEMENT = Symbol("element");

function makeEl(kind, sink) {
  const node = { kind, id: null, children: [], handlers: {}, consumed: false, calls: [], callArgs: [] };
  const proxy = new Proxy(node, {
    get(target, prop) {
      if (prop === ELEMENT) return target;
      if (typeof prop === "symbol") return undefined;
      if (allowed && !allowed.has(prop)) throw new Error(`unknown gpui-kit method .${prop}() on ${kind}`);
      return (...args) => {
        target.calls.push(prop);
        target.callArgs.push([prop, args]);
        if (prop === "id") target.id = args[0];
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

function text(node) {
  if (typeof node === "string") return node;
  return node.children.map(text).join(" ");
}

const THEME = Object.fromEntries(
  ["background", "surface", "canvas", "chrome", "raised", "hover", "selected", "border", "foreground", "muted", "dim", "accent", "solid", "solid_foreground", "working", "blocked", "done", "idle"].map((k, i) => [k, `#${(0x101010 + i * 0x070707).toString(16).slice(0, 6)}`]),
);
for (let i = 0; i < 16; i++) THEME[`ansi${i}`] = `#${(0x202020 + i * 0x0a0a0a).toString(16).slice(0, 6)}`;

function harness(snapshot, overrides = {}) {
  const sink = { handlers: [], runs: [], execs: [], notifies: [] };
  globalThis.__hq = {
    el: (kind) => makeEl(kind, sink),
    herdr: {
      exec: async (cmd, args, opts) => {
        sink.execs.push({ cmd, args, opts });
        if (args[0] === "hq-snapshot") return { code: 0, stdout: JSON.stringify(snapshot), stderr: "" };
        return { code: 0, stdout: "ok", stderr: "" };
      },
      home: () => "/home/test",
      props: () => overrides.props ?? {},
      theme: () => THEME,
      run: (name, args) => sink.runs.push({ name, args }),
      spaces: () => overrides.spaces ?? [],
      panes: () => overrides.panes ?? [],
      agents: () => overrides.agents ?? [],
      terminals: () => overrides.terminals ?? [],
      checking: () => Boolean(overrides.checking),
      window: () => ({ visible: true }),
      nextCommand: () => Promise.reject(new Error("harness: no commands")),
      notify: (n) => sink.notifies.push(n),
    },
  };
  const tasks = [];
  const cx = {
    focus_handle: () => ({ focus() {} }),
    timer: { every() {} },
    spawn: (fn) => tasks.push(fn(cx)),
    notify() {},
    stop_propagation() {},
  };
  return { sink, cx, tasks, settle: async () => { while (tasks.length) await tasks.shift().catch((e) => { if (!/harness: no commands/.test(String(e))) throw e; }); } };
}

const NOW = Date.now() / 1000;
const lane = (id, extra = {}) => ({
  lane_id: id, issue_id: id, repo_root: "/r/demo", repo_name: "demo", worktree_path: `/w/${id}`, branch: `factory/${id}`, base_branch: "main", base_sha: "abcdef1234567890",
  delivery_mode: "deliver", delivery_style: "pr_ci", lane_count: 2, builder_model: "model-x", workspace_id: `sp-${id}`, orch_pane: null, brain_pane: `pb-${id}`, build_pane: `pd-${id}`,
  pi_run_id: null, stage: "implement", status: "RUN", repair_rounds: 1, finding_counts: { "KEY-1": 2 }, ceo_wakes: 1, human_escalations: 0, jev_overrides: 0, first_pass_accept: null,
  last_candidate_sha: null, last_ceo_wake_key: null, blocker_summary: null, pipeline_version: "v1", pipeline_meta: {}, failure_category: null, experiments: {}, prompt_variant: null,
  created_at: NOW - 3600, updated_at: NOW - 60, completed_at: null, active: true, panes: [], progress: null, attention: null, ...extra,
});
const SNAPSHOT = {
  schema: 1, generated_at: NOW, since: "all", max_lanes: 4,
  ceo: { blocked: true, detail: "needs approval" },
  kpis: { active_lanes: 2, max_lanes: 4, open_beads: 3, in_progress_beads: 1, blocked_beads: 1, open_alerts: 1, total_lanes: 5, completed_lanes: 3, completion_rate: 0.6, first_pass_rate: 0.5, avg_repair_rounds: 1.2, lead_time_p50: 4000, ceo_wakes: 4, human_escalations: 1, tokens_total: 1234567, cost_usd: 0.42, failure_rate: 0.1 },
  attention: [
    { severity: "alert", kind: "alert", target_id: "al-1", tab: "dash", label: "Human alert", detail: "look", sort_ts: NOW - 30 },
    { severity: "warn", kind: "lane", target_id: "demo-2", tab: "lanes", label: "STALE", detail: "", sort_ts: NOW - 300 },
    { severity: "warn", kind: "release", target_id: "rel-1", tab: "releases", label: "DEPLOY? v1", detail: "d=deploy", sort_ts: NOW - 90 },
  ],
  pipeline: { stages: ["plan", "implement", "review", "deliver", "closeout"], occupancy: { plan: 0, implement: 1, review: 0, deliver: 0, closeout: 1 } },
  lanes: [
    lane("demo-1", { progress: { source: "x", kind: "ansible", updated_at: NOW, phase: "apply", current_target: "host-a", completed: 2, total: 5, failed: 0, detail: "", items: [{ name: "host-a", status: "ok" }], status: "running", is_done: false, is_failed: false, count_label: "2/5" } }),
    lane("demo-2", { stage: "closeout", status: "BLOCKED", blocker_summary: "waiting for review", attention: "warn" }),
    lane("demo-3", { stage: "done", status: "CLEANED", active: false, completed_at: NOW - 100 }),
  ],
  releases: [
    { release_id: "rel-1", lane_id: "demo-1", issue_id: "demo-1", repo_root: "/r/demo", repo_name: "demo", repo_slug: "me/demo", base_branch: "main", commit_sha: "1234567890abcdef", pr_number: 3, pr_url: "https://forge/pr/3", tag: "v1", status: "await_deploy_approval", ci_state: "success", ci_checks: { build: "success" }, failed_checks: [], risk_flags: ["db"], stages: [{ name: "bay", cluster: "bay", images: ["demo"], auto_deploy: true }, { name: "vas", cluster: "vas", images: ["demo"], hold: true }], current_stage_idx: 0, deploy_mode: "manual", deploy_pid: null, deploy_log_path: null, kube_pr_number: null, kube_pr_url: null, rollout_detail: "ready", error_summary: null, rollback_cmd: "undo", created_at: NOW - 500, updated_at: NOW - 90, completed_at: null },
    { release_id: "rel-2", lane_id: null, issue_id: null, repo_root: "/r/demo", repo_name: "demo", repo_slug: null, base_branch: "main", commit_sha: "fedcba0987654321", pr_number: null, pr_url: null, tag: null, status: "ci_failed", ci_state: "failure", ci_checks: { build: "failure" }, failed_checks: ["build"], risk_flags: [], stages: [], current_stage_idx: 0, deploy_mode: "none", rollout_detail: null, error_summary: "build broke", created_at: NOW - 900, updated_at: NOW - 800, completed_at: null },
    { release_id: "rel-3", repo_root: "/r/demo", repo_name: "demo", base_branch: "main", commit_sha: "aaaaaaaabbbbbbbb", status: "deployed", ci_state: "success", ci_checks: {}, failed_checks: [], risk_flags: [], stages: [], current_stage_idx: 1, deploy_mode: "auto", created_at: NOW - 9000, updated_at: NOW - 8000 },
  ],
  beads: {
    repos_scanned: 3, repos_with_beads: 2, status_counts: { open: 3, in_progress: 1, blocked: 1, closed: 4 }, errors: { "/r/broken": "bd failed" },
    issues: [
      { id: "demo-9", title: "Ready work", status: "open", priority: 0, updated_at: "2026-12-01T10:00:00Z", created_at: "2026-12-01T10:00:00Z", description: "Do it", issue_type: "task", assignee: "", repo: "demo", repo_path: "/r/demo" },
      { id: "demo-1", title: "Busy work", status: "in_progress", priority: 2, updated_at: "", created_at: "", description: "", issue_type: "feature", assignee: "me", repo: "demo", repo_path: "/r/demo" },
      { id: "other-1", title: "Stuck", status: "blocked", priority: 1, updated_at: "", created_at: "", description: "", issue_type: "bug", assignee: "", repo: "other", repo_path: "/r/other" },
    ],
  },
  events: [
    { id: 2, lane_id: "demo-1", kind: "stage_transition", created_at: NOW - 50, text: "plan→impl", style: "normal" },
    { id: 1, lane_id: null, kind: "ceo_blocked", created_at: NOW - 70, text: "ceo blocked", style: "error" },
  ],
  alerts: [{ alert_id: "al-1", lane_id: null, source: "ceo", title: "Human alert", body: "look", sound: null, status: "open", created_at: NOW - 30, updated_at: NOW - 30, resolved_at: null, resolved_by: null }],
  stats: {
    filters: {},
    summary: { total_lanes: 5, completed_lanes: 3, completion_rate: 0.6, by_status: { CLEANED: 3, RUN: 2 }, by_delivery_mode: { deliver: 5 }, first_pass: { rate: 0.5 }, repairs: { total_rounds: 4, lanes_with_repairs: 2, avg_rounds: 1.2, top_findings: [{ key: "KEY-1", count: 3 }] }, escalations: { ceo_wakes: 4, human_escalations: 1 }, lead_time_seconds: { min: 100, median: 4000, mean: 5000, p90: 9000, max: 12000 } },
    stages: { plan: { visits: 3, total_seconds: 900, median_seconds: 300, p90_seconds: 500, max_seconds: 600 }, implement: { visits: 4, total_seconds: 9000, median_seconds: 2000, p90_seconds: 4000, max_seconds: 5000 } },
    verdicts: { total: 5, by_verdict: { PASS: 3, FIX: 2 }, cap_exceeded_count: 0 },
    failures: { terminal_failed_lanes: 1, currently_blocked_lanes: 1, failure_rate: 0.1, by_category: { infra: 1 }, by_stage: { deliver: 1 }, blocker_events_total: 2, recent_failures: [{ lane_id: "demo-x", category: "infra", stage: "deliver" }] },
    tokens: { by_scope: { lane_agent: { by_model: [{ model: "m1", runtime: "agy", observed_sessions: 2, unobserved_sessions: 1, total_tokens: 1000000, cost_usd: null }] } }, unobserved_total: 1 },
    timeseries: { granularity: "day", throughput: [{ label: "12-01", completed: 2, failed_blocked: 1, active: 0, total: 3 }, { label: "12-02", completed: 0, failed_blocked: 0, active: 0, total: 0 }], tokens_over_time: [{ label: "12-01", total_tokens: 500 }, { label: "12-02", total_tokens: 0 }] },
  },
  skills: {
    totals: { distinct_tasks: 2, distinct_attempts: 3, retries: 1, verified_passes: 2, evaluated_tasks: 2, unknown_outcomes: 0, observed_count: 1, unobserved_count: 2, input_tokens: 10, cache_read_tokens: 20, output_tokens: 5 },
    sources_summary: { live: { attempts: 3, observations: 4, evaluations: 0 } },
    skills: [{ skill_id: "work", skill_revision: "abc", skill_tier: "user", observed_loads: 2, total_reads: 3, repeated_reads: 0, denied_reads: 0, failed_reads: 0, advertised_count: 1, requested_count: 1, distinct_lanes: 1, distinct_tasks: 1, retries: 0, verified_passes: 1, evaluated_tasks: 1, coverage_status: "observed", median_elapsed_ms: 1200, median_tool_calls: 3, median_input_tokens: 10, median_output_tokens: 2, tier1: { status: "pass", finding_codes: [] }, tier2: { status: "not_run" }, tier3: { status: "fail" }, recommendation: { action: "keep" } }],
  },
  wiki_lock: { holder: "demo-1" },
  gates: { ci_failure: true, ceo_wake: false },
  errors: {},
};

const TABS = ["dash", "beads", "stats", "lanes", "graphs", "releases", "skills", "decisions", "repos", "config", "agents"];
const snapshotFile = process.env.HQ_SNAPSHOT;
const snapshots = { synthetic: SNAPSHOT, ...(snapshotFile ? { live: JSON.parse(readFileSync(snapshotFile, "utf8")) } : {}), empty: { schema: 1 } };
const { default: FactoryHq, orderBdErrorLines, parseCfgNumber, summarizeBdError } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");

async function boot(snapshot, overrides) {
  const h = harness(snapshot, overrides);
  const view = new FactoryHq();
  const origRender = view.render.bind(view);
  view.render = (...args) => {
    globalThis.__hq.inRender = true;
    try {
      return origRender(...args);
    } finally {
      globalThis.__hq.inRender = false;
    }
  };
  view.init(overrides?.props ?? {}, h.cx);
  await h.settle();
  return { view, ...h };
}

for (const [name, snap] of Object.entries(snapshots)) {
  test(`every tab renders collapsed and fully expanded (${name} snapshot)`, async () => {
    const { view, cx, sink } = await boot(snap, { spaces: [{ id: "sp-demo-1", tabs: [] }], panes: [{ pane: "pb-demo-1", tab: "t", status: "working", cwd: "/w/demo-1" }] });
    assert.ok(view.data, "snapshot loaded");
    assert.equal(view.error, null);
    assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-beads", "--no-stats", "--no-skills", "--cached"]);
    assert.deepEqual(sink.execs[1].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-skills", "--cached"]);
    for (const tab of TABS) {
      view.tab = tab;
      view.expanded = new Set();
      view.render(cx);
      const keys = new Set();
      for (const a of snap.attention ?? []) keys.add(`attention:${a.kind}:${a.target_id}`);
      for (const l of snap.lanes ?? []) keys.add(`lanes:${l.lane_id}`);
      for (const r of snap.releases ?? []) keys.add(`releases:${r.release_id}`);
      for (const i of snap.beads?.issues ?? []) keys.add(`beads:${i.repo}:${i.id}`);
      for (const k of snap.skills?.skills ?? []) keys.add(`skills:${k.skill_id}`);
      view.expanded = keys;
      view.lanesAll = true;
      view.releasesAll = true;
      view.beadStatus = "all";
      view.render(cx);
      view.lanesAll = false;
      view.releasesAll = false;
      view.beadStatus = "open";
    }
  });
}

const PAGE_TITLES = { dash: "Dash", beads: "Beads", stats: "Stats", lanes: "Lanes", graphs: "Graphs", releases: "Releases", skills: "Skills", decisions: "Decisions", repos: "Repos", config: "Config", agents: "Agents" };

test("every tab renders a page header with its title and consistent empty states, with and without data", async () => {
  const { palette } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");
  const c = palette(THEME);
  for (const [name, snap] of [["synthetic", SNAPSHOT], ["empty", { schema: 1 }]]) {
    const { view, cx } = await boot(snap);
    for (const tab of TABS) {
      view.tab = tab;
      view.render(cx);
      const body = view.body(THEME, c, cx)[ELEMENT];
      const header = body.children[0];
      assert.ok(typeof header !== "string" && text(header).includes(PAGE_TITLES[tab]), `${name}/${tab}: page header shows title`);
      const out = text(body);
      if (name === "empty") assert.ok(out.includes("—"), `${name}/${tab}: empty state carries a next-action hint`);
    }
  }
  const { view, cx } = await boot(SNAPSHOT);
  view.tab = "lanes";
  const lanesOut = text(view.body(THEME, c, cx)[ELEMENT]);
  for (const needle of ["f filter", "s sort", "LANE", "STATUS"]) assert.ok(lanesOut.includes(needle), `lanes toolbar/table shows ${needle}`);
  view.tab = "repos";
  assert.ok(text(view.body(THEME, c, cx)[ELEMENT]).includes("f filter"), "repos toolbar shows f filter key");
  view.data = null;
  assert.match(text(view.body(THEME, c, cx)[ELEMENT]), /Loading factory snapshot|No factory data/);
});

test("dash shows attention, KPIs and the blocked CEO", async () => {
  const { view, cx } = await boot(SNAPSHOT);
  const out = text(view.render(cx)[ELEMENT]);
  for (const needle of ["CEO blocked", "Human alert", "3 need you", "Pipeline", "Next up", "Ready work", "plan→impl", "1/4".replace("1/4", "2/4")]) assert.ok(out.includes(needle), `missing ${needle}`);
  assert.ok(!out.includes("Busy work"), "in-progress bead is not in Next up");
});

test("agents tab, dash online agents card, key 'a', filtering, and local/remote focus work", async () => {
  const snapWithAgents = {
    ...SNAPSHOT,
    agents: [
      { address: "t1", local_address: "t1", machine: "local", pane_id: "p1", name: "build-demo-1", role: "build-demo-1", kind: "agy", status: "working", status_kind: "", origin: "factory", lane_id: "demo-1", repo_name: "demo", stage: "implement", space: "demo-1", cwd: "/w/demo-1", parent: "" },
      { address: "archlinux/t7", local_address: "t7", machine: "archlinux", pane_id: "t7", name: "claude", role: "", kind: "claude", status: "idle", status_kind: "", origin: "personal", lane_id: "", repo_name: "", stage: "", space: "notes", cwd: "/home/linroot/notes", parent: "" },
    ],
    agent_summary: { online: 2, working: 1, blocked: 0, permission: 0, idle: 1, done: 0, factory: 1, factory_working: 1, personal: 1, personal_working: 0, hosts_online: 2 },
  };
  const { view, cx, sink } = await boot(snapWithAgents, {
    panes: [{ pane: "p1", tab: "tb1", terminal: "t1" }],
    agents: [{ address: "t1", pane: "p1", status: "working", space_name: "demo-1", pane_name: "build-demo-1" }],
  });
  const dashText = text(view.render(cx)[ELEMENT]);
  assert.ok(dashText.includes("Online Agents"), "dash shows Online Agents panel");
  assert.ok(dashText.includes("1 working"), "dash KPI shows working count");

  view.onKey({ key: "a" }, cx);
  assert.equal(view.tab, "agents");
  const agText = text(view.render(cx)[ELEMENT]);
  assert.ok(agText.includes("build-demo-1"));
  assert.ok(agText.includes("claude"));
  assert.ok(agText.includes("archlinux"));

  view.agentsFilter = "working";
  const fltText = text(view.render(cx)[ELEMENT]);
  assert.ok(fltText.includes("build-demo-1"));
  assert.ok(!fltText.includes("claude"));

  view.focusAgent(snapWithAgents.agents[0]);
  assert.deepEqual(sink.runs.at(-1), { name: "pane.focus", args: { pane: "p1" } });

  view.focusAgent(snapWithAgents.agents[1]);
  assert.deepEqual(sink.runs.at(-1), { name: "agent.focus", args: { terminal: "archlinux/t7" } });
});

test("focusAgent never focuses colliding local panes/agents for remote hosts", async () => {
  const remoteUnlisted = {
    address: "archlinux/t7",
    local_address: "t7",
    machine: "archlinux",
    pane_id: "t7",
    name: "claude",
    role: "",
    kind: "claude",
    status: "working",
    status_kind: "",
    origin: "personal",
    space: "notes",
    cwd: "/home/linroot/notes",
    parent: "",
  };
  const remoteColonPane = { ...remoteUnlisted, pane_id: "archlinux:p7" };
  const remoteInferredMach = { ...remoteUnlisted, machine: "", pane_id: "t7" };
  const localAndRemote = await boot(SNAPSHOT, {
    panes: [
      { pane: "p7", tab: "tb7", terminal: "t7" },
      { pane: "archlinux/p7", tab: "archlinux/tb7", terminal: "archlinux/t7" },
    ],
    agents: [
      { address: "t7", pane: "p7", status: "idle", space_name: "local-notes", pane_name: "local-claude" },
      { address: "archlinux/t7", pane: "archlinux/p7", status: "working", space_name: "notes", pane_name: "claude" },
    ],
  });
  localAndRemote.view.focusAgent(remoteColonPane);
  assert.deepEqual(localAndRemote.sink.runs.at(-1), { name: "pane.focus", args: { pane: "archlinux/p7" } });

  const localOnly = await boot(SNAPSHOT, {
    panes: [{ pane: "p7", tab: "tb7", terminal: "t7" }],
    agents: [{ address: "t7", pane: "p7", status: "idle", space_name: "local-notes", pane_name: "local-claude" }],
  });
  localOnly.view.focusAgent(remoteUnlisted);
  assert.deepEqual(localOnly.sink.runs.at(-1), { name: "agent.focus", args: { terminal: "archlinux/t7" } });
  localOnly.view.focusAgent(remoteColonPane);
  assert.deepEqual(localOnly.sink.runs.at(-1), { name: "agent.focus", args: { terminal: "archlinux/t7" } });
  localOnly.view.focusAgent(remoteInferredMach);
  assert.deepEqual(localOnly.sink.runs.at(-1), { name: "agent.focus", args: { terminal: "archlinux/t7" } });
  const runsBeforeMalformed = localOnly.sink.runs.length;
  localOnly.view.focusAgent({ ...remoteUnlisted, address: "t7", pane_id: "p7" });
  assert.equal(localOnly.sink.runs.length, runsBeforeMalformed);
});

test("destructive actions need a second click and call factory-ctl", async () => {
  const { view, cx, sink, settle } = await boot(SNAPSHOT);
  view.action("deploy-rel-1", "Deploy v1", ["release", "deploy", "rel-1"], cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args[0] === "release").length, 0, "first click only arms");
  view.action("deploy-rel-1", "Deploy v1", ["release", "deploy", "rel-1"], cx);
  await settle();
  const call = sink.execs.find((e) => e.args[0] === "release");
  assert.deepEqual(call.args, ["release", "deploy", "rel-1"]);
  assert.equal(call.cmd, "/home/test/.local/bin/factory-ctl");
  assert.equal(sink.notifies.at(-1).level, "success");
  assert.equal(sink.execs.at(-1).args[0], "hq-snapshot", "refreshes after the action");
});

test("remote machine and custom command props are honoured", async () => {
  const { sink } = await boot(SNAPSHOT, { props: { machine: "bay" } });
  assert.equal(sink.execs[0].cmd, "factory-ctl");
  assert.equal(sink.execs[0].opts.on, "bay");
  assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-beads", "--no-stats", "--no-skills", "--cached"]);
  assert.deepEqual(sink.execs[1].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-skills", "--cached"]);
  const custom = await boot(SNAPSHOT, { props: { command: "/opt/fctl" } });
  assert.equal(custom.sink.execs[0].cmd, "/opt/fctl");
  assert.ok(custom.sink.execs[0].args.includes("--no-sync-tokens"), "GUI polling never syncs tokens");
});

test("a failing snapshot surfaces the error without dropping old data", async () => {
  const { view, cx, settle } = await boot(SNAPSHOT);
  globalThis.__hq.herdr.exec = async () => ({ code: 1, stdout: "", stderr: "factory-ctl error: boom" });
  view.refresh(cx);
  await settle();
  assert.match(view.error, /boom/);
  assert.ok(view.data, "keeps last good snapshot");
  view.render(cx);
});

test("checking mode never runs factory-ctl", async () => {
  const { view, cx, sink } = await boot(SNAPSHOT, { checking: true });
  assert.equal(sink.execs.length, 0);
  view.render(cx);
});

test("keyboard digits switch tabs and lane rows open their herdr space", async () => {
  const { view, cx, sink } = await boot(SNAPSHOT, { spaces: [{ id: "sp-demo-1", tabs: [] }] });
  view.onKey({ key: "5" }, cx);
  assert.equal(view.tab, "releases");
  view.onKey({ key: "left" }, cx);
  assert.equal(view.tab, "graphs");
  view.tab = "lanes";
  view.render(cx);
  const open = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Open");
  assert.ok(open.length >= 1);
  open[0].fn({}, cx);
  assert.deepEqual(sink.runs.at(-1), { name: "space.select", args: { id: "sp-demo-1" } });
});

test("dash renders fleet strip and laneSpace resolves machine-qualified workspace ids", async () => {
  const fleetSnap = {
    ...SNAPSHOT,
    fleet: [
      { machine: "archlinux", ok: true, state: "connected", active_lanes: 1, blocked_lanes: 0, open_alerts: 0 },
      { machine: "asus-nix", ok: false, state: "unreachable", active_lanes: 0, blocked_lanes: 0, open_alerts: 0 },
    ],
    lanes: [
      {
        ...SNAPSHOT.lanes[0],
        lane_id: "archlinux:demo-1",
        workspace_id: "archlinux:sp-remote-1",
        machine: "archlinux",
      },
    ],
  };
  const { view, cx, sink } = await boot(fleetSnap, {
    spaces: [{ id: "archlinux/sp-remote-1", tabs: [] }],
  });
  const dashText = text(view.render(cx)[ELEMENT]);
  assert.ok(dashText.includes("FLEET"), "dash renders FLEET label");
  assert.ok(dashText.includes("archlinux · 1L"), "dash renders connected fleet host pill");
  assert.ok(dashText.includes("asus-nix (unreachable)"), "dash renders offline fleet host pill");
  view.tab = "lanes";
  view.render(cx);
  const open = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Open");
  assert.ok(open.length >= 1, "Open button rendered for machine-qualified lane workspace");
  open[0].fn({}, cx);
  assert.deepEqual(sink.runs.at(-1), { name: "space.select", args: { id: "archlinux/sp-remote-1" } });
});

test("lanesView renders wiki queue pills alongside wiki_lock pill", async () => {
  const wqSnap = {
    ...SNAPSHOT,
    wiki_lock: { holder: "legacy-lane" },
    wiki_queue: { pending: 2, pending_relay: 1, failed: 1, applied: 4 },
  };
  const { view, cx } = await boot(wqSnap);
  view.tab = "lanes";
  const lanesText = text(view.render(cx)[ELEMENT]);
  assert.ok(lanesText.includes("wiki lock: legacy-lane"), "renders wiki_lock pill");
  assert.ok(lanesText.includes("wiki queue: 3 pending"), "renders wiki queue pending pill");
  assert.ok(lanesText.includes("wiki queue: 1 failed"), "renders wiki queue failed pill");
});

test("attention rows render Spawn and Snooze 24h for bead alerts and proposals", async () => {
  const beadSnap = {
    ...SNAPSHOT,
    attention: [
      { severity: "alert", kind: "alert", target_id: "al-bead", tab: "dash", label: "Kube alert", detail: "Bead: demo-9 (demo)", sort_ts: NOW - 20 },
      { severity: "warn", kind: "proactive", target_id: "other-1", tab: "beads", label: "PROPOSE P1 other", detail: "Stuck", sort_ts: NOW - 40 },
    ],
    alerts: [
      {
        alert_id: "al-bead",
        lane_id: null,
        source: "kube_watch",
        title: "Kube alert",
        body: "Bead: demo-9 (demo)\nBroken",
        sound: "request",
        status: "open",
        issue_id: "demo-9",
        repo: "demo",
        repo_path: "/r/demo",
        created_at: NOW - 20,
        updated_at: NOW - 20,
        resolved_at: null,
        resolved_by: null,
      },
    ],
    proactive_proposals: [
      {
        dedupe_key: "archlinux/other:other-1",
        kind: "bead",
        issue_id: "other-1",
        title: "Stuck",
        priority: 1,
        repo: "other",
        repo_path: "archlinux:/r/other",
        machine: "archlinux",
        status: "pending",
        proposed_at: NOW - 40,
        updated_at: NOW - 40,
      },
    ],
  };
  const { view, cx, sink, settle } = await boot(beadSnap);
  const out = text(view.render(cx)[ELEMENT]);
  assert.ok(out.includes("Spawn"), "renders Spawn button on attention row");
  assert.ok(out.includes("Snooze 24h"), "renders Snooze 24h button on attention row");

  const spawnBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Spawn");
  assert.equal(spawnBtns.length, 2);
  // Click remote proposal Spawn twice to arm and execute with --on archlinux
  spawnBtns[1].fn({}, cx);
  await settle();
  spawnBtns[1].fn({}, cx);
  await settle();
  const spawnCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.ok(spawnCall, "executed factory-ctl spawn");
  assert.deepEqual(spawnCall.args, ["--on", "archlinux", "spawn", "--repo", "/r/other", "other-1", "--no-focus"]);
});

test("attention alerts and warnings expand inline with full info and remote ack routing", async () => {
  const alertSnap = {
    ...SNAPSHOT,
    attention: [
      { severity: "alert", kind: "alert", target_id: "archlinux:al-2", tab: "dash", label: "[archlinux] Kube alert", detail: "Pod crashlooping...", sort_ts: NOW - 20 },
      { severity: "warn", kind: "proactive", target_id: "other-1", tab: "beads", label: "PROPOSE P1 archlinux/other", detail: "Stuck", sort_ts: NOW - 40 },
      { severity: "warn", kind: "beads", target_id: "", tab: "beads", label: "BEADS SCAN 1 repo error(s)", detail: "/r/broken", sort_ts: NOW - 50 },
    ],
    alerts: [
      {
        alert_id: "archlinux:al-2",
        lane_id: null,
        source: "kube_watch",
        title: "[archlinux] Kube alert",
        body: "Line one: pod crashlooping\nLine two: check logs in namespace prod",
        sound: "request",
        status: "open",
        issue_id: "other-1",
        repo: "other",
        repo_path: "archlinux:/r/other",
        machine: "archlinux",
        dedupe_key: "kube:other-1",
        created_at: NOW - 20,
        updated_at: NOW - 20,
        resolved_at: null,
        resolved_by: null,
      },
    ],
    beads: {
      ...SNAPSHOT.beads,
      issues: [
        ...SNAPSHOT.beads.issues,
        { id: "other-1", title: "Remote stuck", status: "open", priority: 1, updated_at: "", created_at: "", description: "Remote desc", issue_type: "bug", assignee: "", repo: "archlinux/other", repo_path: "archlinux:/r/other" },
      ],
    },
    proactive_proposals: [
      {
        dedupe_key: "archlinux/other:other-1",
        kind: "bead",
        issue_id: "other-1",
        title: "Remote stuck",
        priority: 1,
        repo: "other",
        repo_path: "archlinux:/r/other",
        machine: "archlinux",
        recommended_model: "gemini-4-hydrogen-medium",
        tier_reason: "complex bug",
        status: "pending",
        proposed_at: NOW - 40,
        updated_at: NOW - 40,
      },
    ],
  };
  const { view, cx, sink, settle } = await boot(alertSnap);

  // Clicking alert row expands it inline on Dash with full multiline body and metadata.
  view.render(cx);
  const att0 = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).includes("[archlinux] Kube alert"));
  assert.ok(att0, "rendered alert attention row");
  att0.fn({}, cx);
  assert.ok(view.expanded.has("attention:alert:archlinux:al-2"));
  const expandedOut = text(view.render(cx)[ELEMENT]);
  assert.ok(expandedOut.includes("Line one: pod crashlooping"), "shows full body line 1");
  assert.ok(expandedOut.includes("Line two: check logs in namespace prod"), "shows full body line 2");
  assert.ok(expandedOut.includes("kube_watch"), "shows alert source");
  assert.ok(expandedOut.includes("Open bead"), "renders Open bead button inside expanded alert");

  // Clicking Ack on remote alert stops propagation and runs --on archlinux alert ack --id al-2.
  const ackBtn = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).trim() === "Ack");
  assert.ok(ackBtn, "rendered Ack button");
  let stopped = 0;
  const fakeCx = { ...cx, stop_propagation: () => { stopped += 1; } };
  ackBtn.fn({}, fakeCx);
  await settle();
  assert.equal(stopped, 1, "Ack button stops click propagation");
  assert.ok(view.expanded.has("attention:alert:archlinux:al-2"), "Ack does not collapse alert row");
  ackBtn.fn({}, fakeCx);
  await settle();
  const ackCall = sink.execs.find((e) => e.args.includes("ack"));
  assert.deepEqual(ackCall.args, ["--on", "archlinux", "alert", "ack", "--id", "al-2"]);

  // Clicking Snooze 24h on a federated alert records triage on HQ AND follows up with --on archlinux alert ack.
  sink.execs.length = 0;
  view.render(cx);
  const snoozeBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Snooze 24h");
  assert.ok(snoozeBtns.length >= 1, "rendered Snooze 24h button on federated alert");
  snoozeBtns[0].fn({}, fakeCx);
  await settle();
  snoozeBtns[0].fn({}, fakeCx);
  await settle();
  const snoozeTriageCall = sink.execs.find((e) => e.args.includes("proactive"));
  const snoozeAckCall = sink.execs.find((e) => e.args.includes("ack"));
  assert.ok(snoozeTriageCall, "ran proactive triage record on HQ");
  assert.deepEqual(snoozeTriageCall.args.slice(0, 3), ["proactive", "triage", "record"]);
  assert.ok(snoozeAckCall, "followed up with remote worker alert ack");
  assert.deepEqual(snoozeAckCall.args, ["--on", "archlinux", "alert", "ack", "--id", "al-2"]);

  // Clicking proactive warning expands inline, then clicking Open bead jumps to Beads with remote bead expanded.
  view.render(cx);
  const att1 = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).includes("PROPOSE P1 archlinux/other"));
  assert.ok(att1, "rendered proactive warning row");
  att1.fn({}, cx);
  assert.ok(view.expanded.has("attention:proactive:other-1"));
  const propOut = text(view.render(cx)[ELEMENT]);
  assert.ok(propOut.includes("complex bug"), "shows tier_reason when proactive warning expanded");
  const openBeadBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Open bead");
  assert.ok(openBeadBtns.length >= 2);
  openBeadBtns.at(-1).fn({}, fakeCx);
  assert.equal(view.tab, "beads");
  assert.ok(view.expanded.has("beads:archlinux/other:other-1"), "expands matching machine-qualified bead");

  // Clicking beads scan error warning on Dash expands full repo scan error.
  view.setTab("dash");
  view.render(cx);
  const att2 = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).includes("BEADS SCAN 1 repo error(s)"));
  assert.ok(att2, "rendered beads scan error row");
  att2.fn({}, cx);
  const scanOut = text(view.render(cx)[ELEMENT]);
  assert.ok(scanOut.includes("/r/broken: bd failed"), "shows full scan error detail when expanded");
});

test("proxied hq_machine routes master alerts, snooze, and releases to Master HQ and worker items to worker", async () => {
  const proxiedSnap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    attention: [
      { severity: "alert", kind: "alert", target_id: "al-1", tab: "dash", label: "Master alert", detail: "check", sort_ts: NOW - 10 },
      { severity: "warn", kind: "proactive", target_id: "demo-9", tab: "beads", label: "PROPOSE P0 demo", detail: "Ready work", sort_ts: NOW - 20 },
    ],
    releases: [
      ...SNAPSHOT.releases,
      { ...SNAPSHOT.releases[0], release_id: "archlinux:rel-9", machine: "archlinux", status: "await_deploy_approval" },
    ],
  };
  const { view, cx, sink, settle } = await boot(proxiedSnap);
  view.render(cx);

  const ackBtn = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).trim() === "Ack");
  ackBtn.fn({}, cx);
  await settle();
  ackBtn.fn({}, cx);
  await settle();
  const ackCall = sink.execs.find((e) => e.args.includes("ack"));
  assert.deepEqual(ackCall.args, ["--on", "bay-claw", "alert", "ack", "--id", "al-1"]);

  const snoozeBtn = sink.handlers.findLast((h) => h.kind === "on_click" && text(h.node).trim() === "Snooze 24h");
  snoozeBtn.fn({}, cx);
  await settle();
  snoozeBtn.fn({}, cx);
  await settle();
  const snoozeCall = sink.execs.find((e) => e.args.includes("proactive"));
  assert.deepEqual(snoozeCall.args.slice(0, 4), ["--on", "bay-claw", "proactive", "triage"]);

  view.setTab("releases");
  view.render(cx);
  const deployBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node).trim() === "Deploy");
  // First deploy is master rel-1 -> --on bay-claw; last deploy is worker archlinux:rel-9 -> --on archlinux.
  deployBtns[0].fn({}, cx);
  await settle();
  deployBtns[0].fn({}, cx);
  await settle();
  deployBtns.at(-1).fn({}, cx);
  await settle();
  deployBtns.at(-1).fn({}, cx);
  await settle();
  const deployCalls = sink.execs.filter((e) => e.args.includes("deploy"));
  assert.deepEqual(deployCalls[0].args, ["--on", "bay-claw", "release", "deploy", "rel-1"]);
  assert.deepEqual(deployCalls[1].args, ["--on", "archlinux", "release", "deploy", "rel-9"]);
});

test("laneStatusMeta and lanesView provide intuitive statuses, summary pills, filters, and sorts", async () => {
  const { laneStatusMeta, sortAndFilterLanes, summarizeLanes } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");
  const c = { alert: "#f38ba8", warn: "#f9e2af", ok: "#a6e3a1", info: "#89b4fa", working: "#89b4fa", idle: "#6c7086" };
  const nowSec = 1700000500;
  const lanes = [
    { lane_id: "l-user", repo_name: "dotfiles", branch: "b1", stage: "review", status: "NEEDS_USER", active: true, created_at: nowSec - 100, updated_at: nowSec - 20, panes: [] },
    { lane_id: "l-work", repo_name: "dotfiles", branch: "b2", stage: "implement", status: "RUN", active: true, created_at: nowSec - 50, updated_at: nowSec - 5, panes: [{ role: "orch", status: "working" }] },
    { lane_id: "l-idle", repo_name: "infra", branch: "b3", stage: "plan", status: "RUNNING", active: true, created_at: nowSec - 200, updated_at: nowSec - 30, panes: [{ role: "orch", status: "idle" }] },
    { lane_id: "l-stall", repo_name: "infra", branch: "b4", stage: "deliver", status: "RUN", active: true, created_at: nowSec - 400, updated_at: nowSec - 300, panes: [], progress: { is_stalled: true, is_failed: false } },
    { lane_id: "l-hold", repo_name: "dotfiles", branch: "b5", stage: "done", status: "DONE", active: false, blocker_summary: "cleanup_hold: dirty", created_at: nowSec - 500, updated_at: nowSec - 400, panes: [] },
    { lane_id: "l-ready", repo_name: "dotfiles", branch: "b6", stage: "done", status: "DONE", active: false, created_at: nowSec - 600, updated_at: nowSec - 500, panes: [] },
    { lane_id: "l-clean", repo_name: "infra", branch: "b7", stage: "done", status: "CLEANED", active: false, created_at: nowSec - 700, updated_at: nowSec - 600, panes: [] },
  ];

  assert.equal(laneStatusMeta(lanes[0], c, nowSec).label, "Needs you");
  assert.equal(laneStatusMeta(lanes[1], c, nowSec).label, "Working");
  assert.equal(laneStatusMeta(lanes[2], c, nowSec).label, "Idle");
  assert.equal(laneStatusMeta(lanes[3], c, nowSec).label, "Stalled");
  assert.equal(laneStatusMeta(lanes[4], c, nowSec).label, "Cleanup hold");
  assert.equal(laneStatusMeta(lanes[5], c, nowSec).label, "Ready");
  assert.equal(laneStatusMeta(lanes[6], c, nowSec).label, "Cleaned");

  const summary = summarizeLanes(lanes, c, nowSec);
  assert.equal(summary.active, 4);
  assert.equal(summary.attention, 2);
  assert.equal(summary.waiting, 1);
  assert.equal(summary.working, 1);
  assert.equal(summary.idle, 1);
  assert.equal(summary.ready, 1);

  const attnOnly = sortAndFilterLanes(lanes, { filter: "attention", sort: "lane", c, nowSec });
  assert.deepEqual(attnOnly.map((l) => l.lane_id), ["l-hold", "l-user"]);

  const watcherSnap = {
    schema: 1,
    generated_at: nowSec,
    max_lanes: 6,
    ceo: { blocked: false, detail: "" },
    kpis: { active_lanes: 4, max_lanes: 6 },
    attention: [],
    pipeline: { stages: ["plan", "implement", "review", "deliver", "closeout"], occupancy: { plan: 1, implement: 1, review: 1, deliver: 1, closeout: 0 } },
    lanes,
    releases: [],
    beads: { issues: [], status_counts: {}, errors: {} },
    events: [],
    alerts: [],
    wiki_lock: null,
    wiki_queue: { pending: 0, pending_relay: 0, failed: 2 },
    gates: {},
    fleet: [],
    errors: {},
  };
  const { view, cx } = await boot(watcherSnap);
  view.setTab("lanes");
  const out = text(view.render(cx)[ELEMENT]);
  assert.match(out, /4\/6 active/);
  assert.match(out, /▲ 2 attention/);
  assert.match(out, /◌ 1 waiting/);
  assert.match(out, /● 1 working/);
  assert.match(out, /◌ 1 idle/);
  assert.match(out, /✓ 1 ready/);
  assert.match(out, /wiki queue: 2 failed/);
  assert.equal(view.lanesAll, false);
  view.lanesAll = true;
  assert.equal(view.lanesFilter, "all");
  const allOut = text(view.render(cx)[ELEMENT]);
  assert.match(allOut, /✓ Ready/);
  assert.match(allOut, /· Cleaned/);
});

test("decisions tab renders pending decisions, HELD status, native composer submission, and CLI launcher", async () => {
  const nowSec = Date.now() / 1000;
  const decSnap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    decisions: [
      {
        target: "alert-dec-1",
        kind: "alert",
        alert_id: "alert-dec-1",
        lane_id: "kube-lvl47-kube-qwzly",
        machine: "",
        issue_id: "kube-qwzly",
        repo: "kube-lvl47",
        source: "ceo_notify",
        lane_status: "NEEDS_USER",
        lane_stage: "deliver",
        title: "Semgrep vs Trivy deadlock",
        body: "Options:\n1) (Recommended) Pivot to .semgrepignore\n2) Full rebuild\nRecommended: Option 1",
        options: [
          { key: "1", label: "(Recommended) Pivot to .semgrepignore" },
          { key: "2", label: "Full rebuild" },
        ],
        recommended: "Option 1",
        recommended_key: "1",
        created_at: nowSec - 120,
      },
    ],
    recent_decisions: [
      {
        decision_id: "dec-old-1",
        lane_id: "demo-1",
        alert_id: "al-prev",
        option: "2",
        decision: "Option 2: Rebuild first",
        title: "Prior decision",
        actor: "operator",
        created_at: nowSec - 600,
        delivered: true,
        delivery_via: "direct",
      },
    ],
    lanes: [
      lane("kube-lvl47-kube-qwzly", { status: "NEEDS_USER", stage: "deliver", blocker_summary: "Semgrep deadlock" }),
      lane("kube-lvl47-kube-d25f", { status: "HELD", stage: "deliver", blocker_summary: "Held: waiting on kube-qwzly" }),
    ],
  };
  const { view, cx, sink, settle } = await boot(decSnap);

  // Switch via digit '7' to Decisions tab.
  view.onKey({ key: "7" }, cx);
  assert.equal(view.tab, "decisions");

  const out = text(view.render(cx)[ELEMENT]);
  assert.match(out, /Operator Decisions \(1 pending\)/);
  assert.match(out, /Semgrep vs Trivy deadlock/);
  assert.match(out, /Submit Option 1/);
  assert.match(out, /⏸ 1 held/);
  assert.match(out, /⏸ Held/);
  assert.match(out, /✓ direct/);
  assert.match(out, /Open CLI Session/);

  // summarizeLanes excludes HELD from active/waiting and counts held separately, while sortAndFilterLanes keeps HELD visible in active filter.
  const { sortAndFilterLanes, summarizeLanes } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");
  const sum = summarizeLanes(decSnap.lanes, null, nowSec);
  assert.equal(sum.active, 1);
  assert.equal(sum.held, 1);
  assert.equal(sum.waiting, 0);
  const filteredActive = sortAndFilterLanes(decSnap.lanes, { filter: "active", sort: "urgency", nowSec });
  assert.equal(filteredActive.length, 2);

  // Typing while input is focused must NOT switch tabs.
  view.decisionInputFocused = true;
  view.onKey({ key: "0" }, cx);
  assert.equal(view.tab, "decisions");
  view.onKey({ key: "escape" }, cx);
  assert.equal(view.decisionInputFocused, false);

  // Open CLI session button invokes terminal.open with factory-ctl decide --watch.
  const cliBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Open CLI Session");
  assert.ok(cliBtn, "Open CLI Session button present");
  cliBtn.fn({}, cx);
  assert.deepEqual(sink.runs.at(-1), {
    name: "terminal.open",
    args: { argv: ["factory-ctl", "decide", "--watch"], place: "tab", name: "Factory Decisions CLI" },
  });

  // Select Option 2, enter a note, and submit — routes via --on bay-claw.
  const opt2 = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Full rebuild"));
  assert.ok(opt2, "Option 2 card present");
  opt2.fn({}, cx);
  view.decisionInput.set_value("with follow-up bead");
  view.decisionNote = "with follow-up bead";
  view.render(cx);
  const submitBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Submit Option 2");
  assert.ok(submitBtn, "Submit Option 2 button present");
  submitBtn.fn({}, cx);
  await settle();

  const decExec = sink.execs.find((e) => e.args.includes("decide"));
  assert.ok(decExec, "factory-ctl decide executed");
  assert.deepEqual(decExec.args, ["--on", "bay-claw", "decide", "alert-dec-1", "--json", "--option", "2", "--note", "with follow-up bead"]);
});

test("standalone factory-decisions mod renders, submits decisions, and selects factory-decisions CLI space", async () => {
  const { default: FactoryDecisions } = await import("../herdr-app/.config/herdr-app/mods/factory-decisions/main.js");
  const nowSec = Date.now() / 1000;
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    decisions: [
      {
        target: "alert-solo-1",
        kind: "alert",
        alert_id: "alert-solo-1",
        lane_id: "kube-lvl47-kube-62erh",
        repo: "kube-lvl47",
        title: "Apply Gcore DNS CNAME",
        body: "Options:\n1) Apply now\n2) Hold\nRecommended: Option 1",
        options: [
          { key: "1", label: "Apply now" },
          { key: "2", label: "Hold" },
        ],
        recommended: "Option 1",
        recommended_key: "1",
        created_at: nowSec - 60,
      },
    ],
    recent_decisions: [],
  };
  const h = harness(snap, { spaces: [{ id: "bay-claw/sp-dec", name: "factory-decisions", tabs: [] }] });
  const view = new FactoryDecisions();
  view.init({}, h.cx);
  await h.settle();
  const out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Factory Decisions/);
  assert.match(out, /Apply Gcore DNS CNAME/);
  assert.match(out, /Submit Option 1/);

  const cliBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "CLI Session");
  assert.ok(cliBtn);
  cliBtn.fn({}, h.cx);
  assert.deepEqual(h.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/sp-dec" } });

  const subBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Submit Option 1");
  assert.ok(subBtn);
  subBtn.fn({}, h.cx);
  await h.settle();
  const decExec = h.sink.execs.find((e) => e.args.includes("decide"));
  assert.deepEqual(decExec.args, ["--on", "bay-claw", "decide", "alert-solo-1", "--json", "--option", "1"]);

  // Proactive-targeted decision renders → PROACTIVE pill cleanly.
  const proSnap = {
    ...snap,
    decisions: [
      {
        ...snap.decisions[0],
        alert_id: "alert-pro-1",
        target: "alert-pro-1",
        lane_id: null,
        source: "proactive_notify",
        target_agent: "proactive",
        title: "Schedule host reboot",
      },
    ],
  };
  const hp = harness(proSnap);
  const pv = new FactoryDecisions();
  pv.init({}, hp.cx);
  await hp.settle();
  const proOut = text(pv.render(hp.cx)[ELEMENT]);
  assert.match(proOut, /→ PROACTIVE/);

  // Release deploy approval decision renders → DEPLOY pill and submits release_id cleanly.
  const relSnap = {
    ...snap,
    decisions: [
      {
        ...snap.decisions[0],
        alert_id: null,
        release_id: "news-writer-801af2b6",
        target: "news-writer-801af2b6",
        kind: "release",
        lane_id: null,
        source: "await_deploy_approval",
        target_agent: "deploy",
        title: "Deploy news-writer v0.2.131 → prod-bay",
      },
    ],
  };
  const hr = harness(relSnap);
  const rv = new FactoryDecisions();
  rv.init({}, hr.cx);
  await hr.settle();
  const relOut = text(rv.render(hr.cx)[ELEMENT]);
  assert.match(relOut, /→ DEPLOY/);
  assert.match(relOut, /news-writer-801af2b6/);
});

test("factory-hq uses two-phase paint, lazy tab-scoped merging, since-only reload, and fresh manual refresh", async () => {
  const { view, cx, sink, settle } = await boot(SNAPSHOT, { props: { tab: "lanes" } });
  assert.equal(sink.execs.length, 1, "lightweight tab loads in a single fast call");
  assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-beads", "--no-stats", "--no-skills", "--cached"]);

  sink.execs.length = 0;
  view.setTab("skills", cx);
  await settle();
  assert.equal(sink.execs.length, 1);
  assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-beads", "--no-stats", "--cached"]);

  sink.execs.length = 0;
  view.setTab("beads", cx);
  await settle();
  assert.equal(sink.execs.length, 1);
  assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-stats", "--no-skills", "--cached"]);
  assert.ok(view.data.skills, "switching to beads preserves already-loaded skills");

  sink.execs.length = 0;
  view.setTab("stats", cx);
  await settle();
  assert.equal(sink.execs.length, 1);
  assert.deepEqual(sink.execs[0].args, ["hq-snapshot", "--since", "all", "--no-sync-tokens", "--no-beads", "--no-skills", "--cached"]);
  assert.ok(view.data.beads, "switching to stats preserves already-loaded beads");

  sink.execs.length = 0;
  view.onKey({ key: "r" }, cx);
  await settle();
  assert.equal(sink.execs.length, 1);
  assert.ok(sink.execs[0].args.includes("--fresh"), "manual r refresh bypasses cache");
  assert.ok(sink.execs[0].args.includes("--no-beads"), "manual r on stats still skips beads");
});

test("repos tab renders toggleable prioritized repo list, dash autospawn strip, and single-click toggle/priority commands", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "archlinux",
    proactive: {
      enabled: true,
      paused: false,
      mode: "propose_and_labeled",
      max_auto_lanes: 3,
      auto_spawn_work: true,
      allow_repos: [],
      disabled_repos: ["ansible"],
      repo_priority: ["kube-lvl47", "dotfiles"],
    },
    autospawn_repos: [
      {
        repo: "kube-lvl47",
        enabled: true,
        master_enabled: true,
        disabled: false,
        priority_rank: 1,
        open_beads: 4,
        p0_beads: 1,
        in_progress_beads: 1,
        blocked_beads: 0,
        active_lanes: 1,
        held_lanes: 0,
        machines: ["local", "worker1"],
        repo_paths: ["/home/linroot/code/kube-lvl47"],
      },
      {
        repo: "dotfiles",
        enabled: true,
        master_enabled: true,
        disabled: false,
        priority_rank: 2,
        open_beads: 2,
        p0_beads: 0,
        in_progress_beads: 0,
        blocked_beads: 0,
        active_lanes: 0,
        held_lanes: 0,
        machines: ["local"],
        repo_paths: ["/home/linroot/dotfiles"],
      },
      {
        repo: "ansible",
        enabled: false,
        master_enabled: false,
        disabled: true,
        priority_rank: null,
        open_beads: 1,
        p0_beads: 0,
        in_progress_beads: 0,
        blocked_beads: 0,
        active_lanes: 0,
        held_lanes: 0,
        machines: ["local"],
        repo_paths: ["/home/linroot/ansible"],
      },
    ],
  };

  const { view, cx, sink, settle } = await boot(snap, { props: { tab: "dash" } });
  const dashText = text(view.render(cx)[ELEMENT]);
  assert.match(dashText, /AUTOSPAWN/);
  assert.match(dashText, /2\/3 repos/);
  assert.match(dashText, /#1 kube-lvl47/);
  assert.match(dashText, /1 off/);

  // Switch to Repos tab via key 8.
  view.onKey({ key: "8" }, cx);
  await settle();
  assert.equal(view.tab, "repos");
  sink.handlers.length = 0;
  const reposOut = text(view.render(cx)[ELEMENT]);
  assert.match(reposOut, /Autospawn Repositories \(3\)/);
  assert.match(reposOut, /kube-lvl47/);
  assert.match(reposOut, /P0 ×1/);
  assert.match(reposOut, /ansible/);

  // Single-click toggle on ansible fires immediately (no double-click confirm needed) and routes to hq_machine.
  sink.execs.length = 0;
  const toggleBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node) === "○ OFF");
  assert.ok(toggleBtn, "expected ○ OFF toggle button for disabled repo");
  toggleBtn.fn({}, cx);
  await settle();
  const toggleCall = sink.execs.find((e) => e.args.includes("toggle"));
  assert.ok(toggleCall, "expected proactive repos toggle exec");
  assert.deepEqual(toggleCall.args, ["--on", "archlinux", "proactive", "repos", "toggle", "ansible"]);

  // Single-click Top on dotfiles pins it to #1.
  sink.handlers.length = 0;
  view.render(cx);
  sink.execs.length = 0;
  const topBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node) === "Top");
  assert.ok(topBtns.length >= 2, "expected clickable Top buttons for non-#1 repos");
  topBtns[0].fn({}, cx);
  await settle();
  const prioCall = sink.execs.find((e) => e.args.includes("prioritize"));
  assert.ok(prioCall, "expected proactive repos prioritize exec");
  assert.deepEqual(prioCall.args, ["--on", "archlinux", "proactive", "repos", "prioritize", "dotfiles", "--top"]);

  // Filter cycling via key 'f' narrows to disabled.
  view.onKey({ key: "f" }, cx);
  assert.equal(view.repoFilter, "enabled");
  view.onKey({ key: "f" }, cx);
  assert.equal(view.repoFilter, "prioritized");
  view.onKey({ key: "f" }, cx);
  assert.equal(view.repoFilter, "disabled");
  const disOut = text(view.render(cx)[ELEMENT]);
  assert.match(disOut, /Autospawn Repositories \(1\)/);
  assert.match(disOut, /ansible/);
});

test("config tab toggles autospawn work, adjusts per-host total/auto/work/held lanes, and toggles kube-watch & gates", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    proactive: {
      enabled: true,
      paused: false,
      mode: "propose_and_labeled",
      auto_spawn_work: true,
      auto_spawn_work_max_priority: 2,
      max_auto_lanes: 3,
    },
    config: {
      proactive: {
        enabled: true,
        paused: false,
        mode: "propose_and_labeled",
        auto_spawn_work: true,
        auto_spawn_work_max_priority: 2,
        max_auto_lanes: 3,
        master_spawn_policy: "always",
        master_max_auto_lanes: 2,
        master_max_work_lanes: 1,
        worker_max_auto_lanes: 1,
        worker_max_work_lanes: null,
        worker_auto_lanes: { archlinux: 2 },
        worker_work_lanes: { archlinux: 1 },
        preferred_worker: "archlinux",
        max_proposals_per_tick: 3,
        max_release_alerts_per_tick: 3,
        poll_interval_s: 300,
        cooldown_seconds: 3600,
        proposal_escalation_seconds: 900,
        min_free_ram_gb: 3,
        min_free_disk_gb: 10,
        max_held_lanes: null,
      },
      fleet: {
        role: "master",
        host_name: "bay-claw",
        auto_discover_hc: false,
        poll_timeout_s: 25,
        max_lanes: 2,
        resolved_max_lanes: 2,
        resolved_max_held_lanes: 2,
      },
      kube_watch: {
        enabled: true,
        paused: false,
        mode: "propose_and_renovate",
        clusters: ["bay", "vas"],
        watch_alerts: true,
        watch_renovate: true,
        watch_cves: true,
        auto_close_resolved_alerts: false,
        use_jev: true,
        use_flash: true,
        max_beads_per_tick: 5,
      },
      releases: {
        auto_deploy_dev: true,
        auto_deploy_prod: false,
        bypass_risk_gates: false,
      },
      gates: {
        intake: true,
        escalation: false,
      },
      hosts: [
        {
          host: "bay-claw",
          role: "master",
          is_local: true,
          online: true,
          state: "local",
          active_lanes: 0,
          held_lanes: 2,
          max_lanes: 2,
          max_held_lanes: 2,
          max_held_lanes_override: null,
          auto_lanes: 2,
          auto_lanes_override: 2,
          work_lanes: 1,
          work_lanes_override: 1,
        },
        {
          host: "archlinux",
          role: "worker",
          is_local: false,
          online: true,
          state: "connected",
          active_lanes: 1,
          held_lanes: 1,
          max_lanes: 3,
          max_held_lanes: 3,
          max_held_lanes_override: null,
          auto_lanes: 2,
          auto_lanes_override: 2,
          work_lanes: 1,
          work_lanes_override: 1,
        },
      ],
    },
  };

  const { view, cx, sink, settle } = await boot(snap, { props: { tab: "dash" } });
  const dashText = text(view.render(cx)[ELEMENT]);
  assert.match(dashText, /work ON ≤P2/);
  assert.match(dashText, /auto-deploy dev/);

  // Switch to Config tab via key 9.
  view.onKey({ key: "9" }, cx);
  await settle();
  assert.equal(view.tab, "config");
  sink.handlers.length = 0;
  const out = text(view.render(cx)[ELEMENT]);
  assert.match(out, /Autospawn & Proactive Settings/);
  assert.match(out, /Release Auto-Deploy/);
  assert.match(out, /Auto-deploy Dev: ON/);
  assert.match(out, /Auto-deploy Prod: OFF/);
  assert.match(out, /Hosts — Master HQ & Worker Lane Limits \(2\)/);
  assert.match(out, /bay-claw/);
  assert.match(out, /archlinux/);
  assert.match(out, /Kube-Watch Settings/);
  assert.match(out, /Jev Gates \(1\/2 active\)/);

  // Single-click toggle Autospawn Work OFF routes to hq_machine.
  sink.execs.length = 0;
  const workBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Autospawn Work: ON"));
  assert.ok(workBtn, "expected Autospawn Work toggle button");
  workBtn.fn({}, cx);
  await settle();
  const workCall = sink.execs.find((e) => e.args.includes("--auto-spawn-work"));
  assert.ok(workCall, "expected proactive --auto-spawn-work exec");
  assert.deepEqual(workCall.args, ["--on", "bay-claw", "config", "proactive", "--auto-spawn-work", "false"]);

  // Single-click gate toggle.
  sink.handlers.length = 0;
  view.render(cx);
  sink.execs.length = 0;
  const gateBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node) === "○ escalation");
  assert.ok(gateBtn, "expected escalation gate button");
  gateBtn.fn({}, cx);
  await settle();
  const gateCall = sink.execs.find((e) => e.args.includes("gate"));
  assert.ok(gateCall, "expected config gate exec");
  assert.deepEqual(gateCall.args, ["--on", "bay-claw", "config", "gate", "escalation", "toggle"]);

  // Single-click Auto-deploy Prod toggle and Bypass Risk Gates toggle.
  sink.handlers.length = 0;
  view.render(cx);
  sink.execs.length = 0;
  const prodBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Auto-deploy Prod: OFF"));
  assert.ok(prodBtn, "expected Auto-deploy Prod toggle button");
  prodBtn.fn({}, cx);
  await settle();
  const prodCall = sink.execs.find((e) => e.args.includes("releases") && e.args.includes("--prod"));
  assert.ok(prodCall, "expected config releases --prod exec");
  assert.deepEqual(prodCall.args, ["--on", "bay-claw", "config", "releases", "--prod", "true"]);

  sink.handlers.length = 0;
  view.render(cx);
  sink.execs.length = 0;
  const bypassBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Bypass Risk Gates: OFF"));
  assert.ok(bypassBtn, "expected Bypass Risk Gates toggle button");
  bypassBtn.fn({}, cx);
  await settle();
  const bypassCall = sink.execs.find((e) => e.args.includes("releases") && e.args.includes("--bypass-risk"));
  assert.ok(bypassCall, "expected config releases --bypass-risk exec");
  assert.deepEqual(bypassCall.args, ["--on", "bay-claw", "config", "releases", "--bypass-risk", "true"]);
});

test("factory-hq renders physical permission status separately from decisions and shows permission stats & candidates", async () => {
  const permSnap = {
    ...SNAPSHOT,
    ceo: { blocked: true, permission: true, detail: "Approve bash: factory-ctl fleet status" },
    decisions: [],
    permission_blocks: [
      {
        request_id: "perm-1",
        machine: "",
        workspace_id: "ws-lane-perm",
        space_name: "kube-perm-1",
        lane_id: "kube-perm-1",
        repo_name: "kube-lvl47",
        stage: "implement",
        role: "build",
        pane_id: "p-perm-build",
        agent_name: "build-kube-perm-1",
        tool_kind: "command",
        normalized_pattern: "command(docker compose up)",
        excerpt: "docker compose up -d",
        wait_seconds: 42,
      },
    ],
    lanes: [
      {
        ...SNAPSHOT.lanes[0],
        lane_id: "kube-perm-1",
        status: "NEEDS_USER",
        failure_category: "permission_blocked",
        blocker_summary: "Permission required: docker compose up -d",
      },
    ],
    stats: {
      ...SNAPSHOT.stats,
      permissions: {
        total_requests: 5,
        open_count: 1,
        by_outcome: { approved: 4, denied: 0, cancelled: 0, open: 1 },
        wait_seconds: { total: 120, avg: 30, median: 25, p95: 55 },
        top_patterns: [
          {
            pattern: "command(docker compose up)",
            roles: ["build"],
            repo: "kube-lvl47",
            count: 4,
            approved: 4,
            denied: 0,
            cancelled: 0,
            total_wait_s: 100,
          },
        ],
        candidate_rules: [
          {
            target_section: "repos.kube-lvl47.allow",
            rule: "command(docker compose up)",
            rationale: "Prompted 4x (4 approved, 0 denied, 100s waited) for build in kube-lvl47",
          },
        ],
      },
    },
  };

  const { view, cx, sink, settle } = await boot(permSnap, {
    props: { tab: "dash" },
    panes: [{ pane: "p-perm-build", tab: "tb-1", terminal: "t-perm-build", focused: false }],
  });
  const dashOut = text(view.render(cx)[ELEMENT]);
  assert.match(dashOut, /CEO perm/);
  assert.match(dashOut, /1 perm/);
  assert.match(dashOut, /Physical permissions needed \(not decisions\)/);
  assert.match(dashOut, /command\(docker compose up\)/);

  const focusBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node) === "Focus pane");
  assert.ok(focusBtn, "expected Focus pane button on Dash permission card");
  focusBtn.fn({ stop_propagation() {} }, cx);
  assert.deepEqual(sink.runs.at(-1), { name: "pane.focus", args: { pane: "p-perm-build" } });

  // Lanes tab labels it Needs perm with Focus pane (not Decide)
  view.setTab("lanes", cx);
  await settle();
  const lanesOut = text(view.render(cx)[ELEMENT]);
  assert.match(lanesOut, /Needs perm/);
  assert.match(lanesOut, /Focus pane/);

  // Stats tab renders Permission requests & allowlist candidates
  view.setTab("stats", cx);
  await settle();
  const statsOut = text(view.render(cx)[ELEMENT]);
  assert.match(statsOut, /Permission requests & allowlist candidates/);
  assert.match(statsOut, /repos\.kube-lvl47\.allow/);
  assert.match(statsOut, /command\(docker compose up\)/);
});

test("decisions tab displays stage hold pill and auto-deploy pause reason for held releases", async () => {
  const heldSnap = {
    ...SNAPSHOT,
    decisions: [
      {
        target: "archlinux:government-tenders-7945142d",
        kind: "release",
        alert_id: null,
        release_id: "archlinux:government-tenders-7945142d",
        lane_id: null,
        machine: "archlinux",
        issue_id: "",
        repo: "government-tenders",
        source: "await_deploy_approval",
        target_agent: "deploy",
        lane_status: "await_deploy_approval",
        lane_stage: "government-tenders-bay",
        stage_hold: true,
        auto_deploy_reason: "stage_on_hold",
        title: "Deploy government-tenders 7945142 → government-tenders-bay",
        body: [
          "Decision: Approve manual deployment of government-tenders 7945142 to government-tenders-bay?",
          "Commit: 7945142d9d7f (main)",
          "CI: success",
          "Hold: true (stage held in kube-lvl47 auto-deploy.yaml)",
          "Auto-deploy paused: stage_on_hold (hold: true in auto-deploy.yaml; bypass_risk_gates is OFF)",
          "Options:",
          "1) (Recommended) Deploy 7945142 to government-tenders-bay",
          "2) Skip release 7945142",
          "Recommended: Option 1",
        ].join("\n"),
        options: [
          { key: "1", label: "(Recommended) Deploy 7945142 to government-tenders-bay" },
          { key: "2", label: "Skip release 7945142" },
        ],
        recommended: "Option 1",
        recommended_key: "1",
        created_at: NOW - 45,
      },
    ],
  };

  const { view, cx } = await boot(heldSnap, { props: { tab: "decisions" } });
  const decOut = text(view.render(cx)[ELEMENT]);
  assert.match(decOut, /hold/);
  assert.match(decOut, /Hold: true \(stage held in kube-lvl47 auto-deploy\.yaml\)/);
  assert.match(decOut, /Auto-deploy paused: stage_on_hold/);
});

test("standalone factory-deployments mod renders pipeline, deploy log tail, auto-fix toggle, and spawns fix bead/lane", async () => {
  const { default: FactoryDeployments } = await import("../herdr-app/.config/herdr-app/mods/factory-deployments/main.js");
  const nowSec = Date.now() / 1000;
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    lanes: [
      {
        lane_id: "kube-lvl47-bd-fix1",
        workspace_id: "bay-claw:ws-fix1",
        machine: "bay-claw",
        status: "RUN",
        stage: "implement",
        active: true,
        held: false,
      },
    ],
    deployments: {
      counts: { total: 2, in_flight: 2, failed: 1, awaiting: 1, deploying: 0, verifying: 0, ci: 0, deployed: 0, skipped: 0, remediating: 1 },
      config: { auto_deploy_dev: true, auto_deploy_prod: false, bypass_risk_gates: false, auto_remediate_failures: false },
      recent_events: [
        { kind: "release_remediation_spawned", summary: "release_remediation_spawned news-writer", created_at: nowSec - 30 },
      ],
    },
    releases: [
      {
        release_id: "news-writer-801af2b6",
        repo_name: "news-writer",
        base_branch: "main",
        commit_sha: "801af2b61111",
        tag: "v0.2.131",
        status: "rollout_failed",
        ci_state: "success",
        deploy_mode: "manual",
        current_stage_idx: 0,
        stages: [{ name: "prod-bay", cluster: "bay", namespace: "news-writer", overlay: "news-writer/overlays/prod", images: ["news-writer-backend"] }],
        error_summary: "pod news-writer-backend CrashLoopBackOff",
        rollout_detail: "pod news-writer-backend CrashLoopBackOff",
        deploy_log_tail: "step 1 ok\nERROR: CrashLoopBackOff exit 137",
        remediation: {
          release_id: "news-writer-801af2b6",
          issue_id: "bd-fix1",
          lane_id: "kube-lvl47-bd-fix1",
          lane_status: "RUN",
          lane_stage: "implement",
          lane_active: true,
          workspace_id: "bay-claw:ws-fix1",
          target_repo_name: "kube-lvl47",
          target_kind: "kube",
          auto: true,
          attempts: 1,
        },
        updated_at: nowSec - 20,
      },
      {
        release_id: "statsboard-11223344",
        repo_name: "statsboard",
        base_branch: "main",
        commit_sha: "112233445566",
        tag: "v1.4.0",
        status: "await_deploy_approval",
        ci_state: "success",
        deploy_mode: "manual",
        current_stage_idx: 0,
        stages: [{ name: "prod-bay", cluster: "bay", namespace: "stats-prod", overlay: "stats/overlays/prod", images: ["statsboards-backend"] }],
        updated_at: nowSec - 40,
      },
    ],
  };

  const h = harness(snap, {
    spaces: [
      { id: "bay-claw/sp-dep", name: "factory-deployments", tabs: [] },
      { id: "bay-claw/ws-fix1", name: "kube-lvl47-bd-fix1", tabs: [] },
    ],
  });
  const view = new FactoryDeployments();
  view.init({}, h.cx);
  await h.settle();
  h.sink.handlers.length = 0;
  const out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Factory Deployments/);
  assert.match(out, /Active Persistent-Fix Factories \(1\)/);
  assert.match(out, /news-writer/);
  assert.match(out, /CrashLoopBackOff/);
  assert.match(out, /DEPLOY LOG TAIL/);
  assert.match(out, /Auto-Fix: off/);

  // CLI Session selects existing factory-deployments space.
  const cliBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "CLI Session");
  assert.ok(cliBtn);
  cliBtn.fn({}, h.cx);
  assert.deepEqual(h.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/sp-dep" } });

  // Open Fix Lane jumps straight to the linked remediation workspace.
  const openFixBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Open Fix Lane");
  assert.ok(openFixBtn);
  openFixBtn.fn({}, h.cx);
  assert.deepEqual(h.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/ws-fix1" } });

  // Toggle Auto-Fix calls config releases --auto-remediate true on HQ.
  h.sink.execs.length = 0;
  const autoFixBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Auto-Fix: off");
  assert.ok(autoFixBtn);
  autoFixBtn.fn({}, h.cx);
  assert.equal(h.sink.execs.length, 0, "enabling auto-fix must be confirmed");
  assert.match(text(view.render(h.cx)[ELEMENT]), /Enable auto-fix\?/);
  autoFixBtn.fn({}, h.cx);
  await h.settle();
  const cfgExec = h.sink.execs.find((e) => e.args.includes("--auto-remediate"));
  assert.deepEqual(cfgExec.args, ["--on", "bay-claw", "config", "releases", "--auto-remediate", "true", "--json"]);

  // Select kube-lvl47 target, type note, and spawn fresh fix bead/lane.
  h.sink.handlers.length = 0;
  view.render(h.cx);
  const kubeChip = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "kube-lvl47");
  assert.ok(kubeChip);
  kubeChip.fn({}, h.cx);
  view.fixInput?.set_value("bump memory limit to 512Mi");
  view.fixNote = "bump memory limit to 512Mi";
  h.sink.handlers.length = 0;
  h.sink.execs.length = 0;
  view.render(h.cx);
  assert.equal(h.sink.handlers.some((x) => x.kind === "on_click" && text(x.node).includes("Spawn Fix Lane")), false, "running fix lane must not offer a plain spawn");
  const spawnBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).includes("Force Fresh Fix"));
  assert.ok(spawnBtn);
  spawnBtn.fn({}, h.cx);
  assert.equal(h.sink.execs.length, 0, "forced duplicate fix must be confirmed");
  spawnBtn.fn({}, h.cx);
  await h.settle();
  const fixExec = h.sink.execs.find((e) => e.args.includes("fix"));
  assert.deepEqual(fixExec.args, [
    "--on",
    "bay-claw",
    "release",
    "fix",
    "news-writer-801af2b6",
    "--target",
    "kube",
    "--no-focus",
    "--json",
    "--note",
    "bump memory limit to 512Mi",
    "--force",
  ]);
});

test("standalone factory-decisions mod: keyboard select/option/submit, release busy key, ack confirm, stale options, CEO permission", async () => {
  const { default: FactoryDecisions, decisionTargetId, decisionBodyLines, bodyLineTone } = await import("../herdr-app/.config/herdr-app/mods/factory-decisions/main.js");
  const nowSec = Date.now() / 1000;
  const alertItem = {
    target: "al-9", kind: "alert", alert_id: "al-9", lane_id: "demo-1", repo: "demo", target_agent: "ceo",
    sibling_alert_ids: ["al-10"], title: "Apply DNS CNAME", body: "Options:\\n1) Apply now\\n2) Hold\nRecommended: Option 1",
    options: [{ key: "1", label: "Apply now" }, { key: "2", label: "Hold" }], recommended_key: "1", created_at: nowSec - 120,
  };
  const releaseItem = {
    target: "rel-x", kind: "release", alert_id: null, release_id: "rel-x", lane_id: null, repo: "statsboard", target_agent: "deploy",
    title: "DEPLOY? statsboard v1.4.0", body: "Hold: prod stage gated\n1) Deploy\n2) Skip\nRecommended: Option 1",
    options: [{ key: "1", label: "Deploy" }, { key: "2", label: "Skip" }], recommended_key: "1", created_at: nowSec - 60,
  };
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    ceo: { blocked: false, permission: false, detail: "" },
    lanes: [lane("demo-1", { status: "NEEDS_USER", workspace_id: "bay-claw:ws-demo1", machine: "bay-claw", blocker_summary: "Apply CNAME?" })],
    decisions: [alertItem, releaseItem],
    recent_decisions: [{ decision_id: "d-1", lane_id: "demo-0", option: "1", decision: "", delivered: true, delivery_via: "ceo", created_at: nowSec - 30 }],
  };

  assert.equal(decisionTargetId(releaseItem), "rel-x");
  assert.equal(decisionTargetId(alertItem), "al-9");
  assert.deepEqual(decisionBodyLines(alertItem.body), ["Options:", "1) Apply now", "2) Hold", "Recommended: Option 1"]);
  assert.equal(bodyLineTone("Hold: prod stage gated"), "warn");
  assert.equal(bodyLineTone("Risk: Low"), "warn");
  assert.equal(bodyLineTone("recommended: Option 2"), "ok");

  const h = harness(snap, { spaces: [{ id: "bay-claw/ws-demo1", name: "demo-1", tabs: [] }] });
  const view = new FactoryDecisions();
  view.init({}, h.cx);
  await h.settle();
  let out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Pending Operator Decisions \(2\)/);
  assert.match(out, /Apply DNS CNAME/);
  assert.match(out, /\+1 duplicate/);
  assert.match(out, /Submit Option 1/);
  assert.match(out, /CEO ok/);
  assert.match(out, /enter\s+submit/);

  const key = (k) => view.onKey({ key: k }, h.cx);

  // 1-9 picks an option on the active decision; Enter submits via the HQ with --on.
  key("2");
  out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Submit Option 2/);
  h.sink.execs.length = 0;
  key("enter");
  await h.settle();
  assert.deepEqual(h.sink.execs[0].args, ["--on", "bay-claw", "decide", "al-9", "--json", "--option", "2"]);
  assert.match(view.flash.text, /Decision al-9: sent/);

  // j moves to the release decision; busy state uses the same release id the submit targets.
  key("j");
  out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /→ DEPLOY/);
  h.sink.execs.length = 0;
  key("enter");
  assert.equal(view.busyAction, "submit-rel-x");
  out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Sending…/);
  await h.settle();
  assert.deepEqual(h.sink.execs[0].args, ["--on", "bay-claw", "decide", "rel-x", "--json", "--option", "1"]);

  // Ack requires a confirm press; release items have no alert so 'a' is a no-op there.
  h.sink.execs.length = 0;
  key("j");
  key("a");
  assert.equal(view.pending, null);
  assert.equal(h.sink.execs.length, 0);
  key("k");
  key("a");
  assert.equal(h.sink.execs.length, 0);
  out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Confirm ack only\?/);
  key("a");
  await h.settle();
  assert.deepEqual(h.sink.execs[0].args, ["--on", "bay-claw", "alert", "ack", "--id", "al-9"]);

  // 'o' opens the linked lane space.
  key("o");
  assert.deepEqual(h.sink.runs.at(-1), { name: "space.select", args: { id: "bay-claw/ws-demo1" } });

  // Stale option selections are ignored and an empty submit is refused.
  view.decisionOptionByTarget.set("al-9", "9");
  assert.equal(view.selectedDecisionOption(alertItem), null);
  h.sink.execs.length = 0;
  key("enter");
  assert.equal(h.sink.execs.length, 0);
  assert.match(view.flash.text, /Select an option or type a decision/);

  // Empty decisions + CEO permission state.
  const h2 = harness({ ...snap, decisions: [], ceo: { blocked: true, permission: true, detail: "approve tool use" } });
  const empty = new FactoryDecisions();
  empty.init({}, h2.cx);
  await h2.settle();
  out = text(empty.render(h2.cx)[ELEMENT]);
  assert.match(out, /All clear/);
  assert.match(out, /CEO permission/);
  assert.doesNotMatch(out, /enter\s+submit/);
});

test("factory-deployments keyboard flow: filters, selection, confirmed deploy, non-forced fix, prod confirm, hidden inspector on empty filter", async () => {
  const { default: FactoryDeployments, matchesFilter, releaseCounts } = await import("../herdr-app/.config/herdr-app/mods/factory-deployments/main.js");
  const nowSec = Date.now() / 1000;
  const rel = (id, status, extra = {}) => ({ release_id: id, repo_name: id.split("-")[0], base_branch: "main", commit_sha: "abcdef123456", tag: "v1", status, ci_state: "success", deploy_mode: "manual", current_stage_idx: 0, stages: [{ name: "prod", cluster: "bay", namespace: "ns" }], updated_at: nowSec - 10, ...extra });
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    lanes: [],
    deployments: { config: { auto_deploy_dev: false, auto_deploy_prod: false, bypass_risk_gates: false, auto_remediate_failures: false }, recent_events: [] },
    releases: [
      rel("alpha-1", "rollout_failed", { error_summary: "CrashLoopBackOff" }),
      rel("beta-2", "await_deploy_approval", { machine: "archlinux", release_id: "archlinux:beta-2" }),
      rel("gamma-3", "deployed", { updated_at: nowSec - 900 }),
    ],
  };
  assert.equal(matchesFilter({ status: "deployed" }, "in_flight"), false);
  assert.deepEqual(releaseCounts(snap.releases), { in_flight: 2, failed: 1, awaiting: 1, rolling: 0, all: 3, fixing: 0, ci_only: 0 });
  const ciOnly = { status: "ci_green", stages: [] };
  assert.equal(matchesFilter(ciOnly, "in_flight"), false, "CI-only releases with no deploy target are not in flight");
  assert.equal(matchesFilter({ status: "ci_green", stages: [{ name: "prod" }] }, "in_flight"), true);
  assert.equal(releaseCounts([ciOnly]).ci_only, 1);

  const h = harness(snap);
  const view = new FactoryDeployments();
  view.init({}, h.cx);
  await h.settle();
  const key = (k) => view.onKey({ key: k }, h.cx);
  let out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Inspector · alpha/);
  assert.match(out, /j\/k\s+select/);

  // j selects the awaiting remote release; d needs two presses and targets the release host.
  key("j");
  assert.equal(view.activeRelease().release_id, "archlinux:beta-2");
  h.sink.execs.length = 0;
  key("d");
  assert.equal(h.sink.execs.length, 0);
  key("d");
  await h.settle();
  assert.deepEqual(h.sink.execs[0].args, ["--on", "archlinux", "release", "deploy", "beta-2"]);

  // f on a failed release without an active fix lane spawns without --force (after confirm).
  key("k");
  h.sink.execs.length = 0;
  key("f");
  key("f");
  await h.settle();
  const fixExec = h.sink.execs.find((e) => e.args.includes("fix"));
  assert.deepEqual(fixExec.args, ["--on", "bay-claw", "release", "fix", "alpha-1", "--target", "auto", "--no-focus", "--json"]);

  // Enabling Prod auto-deploy needs confirmation.
  h.sink.handlers.length = 0;
  view.render(h.cx);
  const prodBtn = h.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Prod: off");
  h.sink.execs.length = 0;
  prodBtn.fn({}, h.cx);
  assert.equal(h.sink.execs.length, 0);
  prodBtn.fn({}, h.cx);
  await h.settle();
  assert.deepEqual(h.sink.execs[0].args, ["--on", "bay-claw", "config", "releases", "--prod", "true", "--json"]);

  // Left/right arrows cycle filters (wrapping).
  key("right");
  assert.equal(view.filter, "failed");
  key("left");
  key("left");
  assert.equal(view.filter, "all");
  key("right");
  assert.equal(view.filter, "in_flight");

  // Filter "awaiting" (3) then "failed" with nothing matching hides the inspector instead of showing a stale release.
  key("3");
  out = text(view.render(h.cx)[ELEMENT]);
  assert.match(out, /Inspector · beta/);
  const h2 = harness({ ...snap, releases: [rel("gamma-3", "deployed")] });
  const empty = new FactoryDeployments();
  empty.init({ release_id: "gamma-3" }, h2.cx);
  await h2.settle();
  empty.onKey({ key: "2" }, h2.cx);
  out = text(empty.render(h2.cx)[ELEMENT]);
  assert.match(out, /All clear — no failing deployments/);
  assert.doesNotMatch(out, /Inspector/);
});

test("factory-deployments surfaces hold and stalled badges and factory-hq/decisions expose Deployments handoff", async () => {
  const { default: FactoryDeployments } = await import("../herdr-app/.config/herdr-app/mods/factory-deployments/main.js");
  const { default: FactoryHq } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");
  const { default: FactoryDecisions } = await import("../herdr-app/.config/herdr-app/mods/factory-decisions/main.js");

  const stalledRel = {
    release_id: "archlinux:gt-1",
    repo_name: "government-tenders",
    commit_sha: "b53ad43b1111",
    tag: "v0.2.0",
    status: "await_deploy_approval",
    ci_state: "success",
    stage_hold: true,
    auto_deploy_reason: "stage_on_hold",
    approval_stalled: true,
    approval_wait_seconds: 2400,
    stages: [{ name: "prod", hold: true }],
    current_stage_idx: 0,
    machine: "archlinux",
  };
  const baseSnap = {
    schema_version: 1,
    generated_at: 1000,
    kpis: {},
    lanes: [],
    releases: [stalledRel],
    alerts: [],
    decisions: [],
    attention: [
      {
        severity: "warn",
        kind: "release",
        target_id: "archlinux:gt-1",
        tab: "releases",
        label: "DEPLOY? v0.2.0",
        detail: "[hold] · stalled 40m — d=deploy s=skip",
      },
    ],
    deployments_summary: { counts: { total: 1, in_flight: 1, failed: 0, awaiting: 1, stalled_approvals: 1, deploying: 0, verifying: 0, ci: 0, deployed: 0, skipped: 0, remediating: 0 }, config: {} },
    config: { releases: { auto_deploy_dev: false, auto_deploy_prod: false, bypass_risk_gates: false, auto_remediate_failures: false } },
  };

  const hDep = harness(baseSnap);
  const depView = new FactoryDeployments();
  depView.init({}, hDep.cx);
  await hDep.settle();
  const depOut = text(depView.render(hDep.cx)[ELEMENT]);
  assert.match(depOut, /HOLD/);
  assert.match(depOut, /⏱ stalled/);
  assert.match(depOut, /⏱ stalled 40m/);

  const hHq = harness(baseSnap);
  const hqView = new FactoryHq();
  hqView.init({}, hHq.cx);
  await hHq.settle();
  // Expanded Dash attention release item exposes Deployments handoff button (dash-att-dep-0).
  hqView.expanded.add("attention:release:archlinux:gt-1");
  hHq.sink.handlers.length = 0;
  hqView.render(hHq.cx);
  const dashDepBtn = hHq.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Deployments");
  assert.ok(dashDepBtn);
  hHq.sink.runs.length = 0;
  dashDepBtn.fn({ stop_propagation() {} }, hHq.cx);
  assert.deepEqual(hHq.sink.runs.at(-1), { name: "mod.open", args: { name: "factory-deployments" } });

  hqView.tab = "releases";
  hHq.sink.handlers.length = 0;
  hqView.render(hHq.cx);
  const openDepBtn = hHq.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Deployments");
  assert.ok(openDepBtn);
  hHq.sink.runs.length = 0;
  openDepBtn.fn({ stop_propagation() {} }, hHq.cx);
  assert.deepEqual(hHq.sink.runs.at(-1), { name: "mod.open", args: { name: "factory-deployments" } });

  const hDec = harness(baseSnap);
  const decView = new FactoryDecisions();
  decView.init({}, hDec.cx);
  await hDec.settle();
  hDec.sink.handlers.length = 0;
  decView.render(hDec.cx);
  const decDepBtn = hDec.sink.handlers.find((x) => x.kind === "on_click" && text(x.node).trim() === "Deployments");
  assert.ok(decDepBtn);
  hDec.sink.runs.length = 0;
  decDepBtn.fn({}, hDec.cx);
  assert.deepEqual(hDec.sink.runs.at(-1), { name: "mod.open", args: { name: "factory-deployments" } });
});

test("factory-decisions and factory-deployments GUI: focus recovery on Escape, Arrow/hjkl/backtab normalization, and auto-history view", async () => {
  const { default: FactoryDecisions, normalizeKey: normDec } = await import("../herdr-app/.config/herdr-app/mods/factory-decisions/main.js");
  const { default: FactoryDeployments, normalizeKey: normDep } = await import("../herdr-app/.config/herdr-app/mods/factory-deployments/main.js");

  assert.equal(normDec({ key: "ArrowRight" }), "right");
  assert.equal(normDec({ key: "Tab", shift: true }), "backtab");
  assert.equal(normDep({ key: "ArrowLeft" }), "left");
  assert.equal(normDep({ key: "Esc" }), "escape");

  // Decisions: single decision uses left/right/h/l to cycle options; Escape from input restores root focus.
  const oneDec = {
    ...SNAPSHOT,
    decisions: [
      {
        target: "al-1",
        kind: "alert",
        alert_id: "al-1",
        title: "Pick one",
        body: "1) A\n2) B",
        options: [{ key: "1", label: "A" }, { key: "2", label: "B" }],
        recommended_key: "1",
      },
    ],
  };
  let decFocusCalls = 0;
  const hDec = harness(oneDec);
  hDec.cx.focus_handle = () => ({ focus() { decFocusCalls += 1; } });
  const dec = new FactoryDecisions();
  dec.init({}, hDec.cx);
  await hDec.settle();
  assert.ok(decFocusCalls >= 1, "init should focus decisions root");
  dec.onKey({ key: "ArrowRight" }, hDec.cx);
  assert.equal(dec.selectedDecisionOption(dec.activeDecisionItem()), "2");
  dec.onKey({ key: "h" }, hDec.cx);
  assert.equal(dec.selectedDecisionOption(dec.activeDecisionItem()), "1");
  dec.decisionInputFocused = true;
  const beforeEsc = decFocusCalls;
  dec.onKey({ key: "Escape" }, hDec.cx);
  assert.equal(dec.decisionInputFocused, false);
  assert.ok(decFocusCalls > beforeEsc, "Escape from input must restore root focus");

  // Deployments: 0 in-flight + 2 settled releases auto-switches to 'all' so arrows/hjkl work immediately; Shift+Tab cycles backward.
  const settledOnly = {
    ...SNAPSHOT,
    releases: [
      { release_id: "r1", repo_name: "ansible", status: "ci_green", stages: [], updated_at: 200 },
      { release_id: "r2", repo_name: "kube-lvl47", status: "skipped", stages: [], updated_at: 100 },
    ],
  };
  let depFocusCalls = 0;
  const hDep = harness(settledOnly);
  hDep.cx.focus_handle = () => ({ focus() { depFocusCalls += 1; } });
  const dep = new FactoryDeployments();
  dep.init({}, hDep.cx);
  await hDep.settle();
  assert.equal(dep.filter, "all", "auto-switches to history when nothing is in flight");
  assert.equal(dep.activeRelease().release_id, "r1");
  dep.onKey({ key: "ArrowDown" }, hDep.cx);
  assert.equal(dep.activeRelease().release_id, "r2");
  dep.onKey({ key: "Tab", shift: true }, hDep.cx);
  assert.equal(dep.filter, "awaiting");
  dep.fixInputFocused = true;
  const depBeforeEsc = depFocusCalls;
  dep.onKey({ key: "Escape" }, hDep.cx);
  assert.equal(dep.fixInputFocused, false);
  assert.ok(depFocusCalls > depBeforeEsc, "Escape from fix input must restore root focus");
});

test("alert without issue_id renders New work, prefills composer, submits --new with --body/--note, and acks alert", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    autospawn_repos: [
      {
        repo: "kube-lvl47",
        enabled: true,
        repo_paths: ["/home/linroot/code/kube-lvl47"],
      },
      {
        repo: "dotfiles",
        enabled: true,
        repo_paths: ["archlinux:/home/linroot/dotfiles"],
      },
    ],
    attention: [
      {
        severity: "alert",
        kind: "alert",
        target_id: "al-unlinked",
        tab: "dash",
        label: "Pod OOMKilled in prod",
        detail: "news-writer-backend OOMKilled",
        sort_ts: NOW - 15,
      },
    ],
    alerts: [
      {
        alert_id: "al-unlinked",
        lane_id: null,
        source: "kube_watch",
        title: "Pod OOMKilled in prod",
        body: "Namespace: news-writer\nContainer killed with exit 137",
        repo: "kube-lvl47",
        repo_path: "",
        machine: "",
        status: "open",
        created_at: NOW - 15,
        updated_at: NOW - 15,
      },
    ],
  };

  const { view, cx, sink, settle } = await boot(snap);
  globalThis.__hq.herdr.exec = async (cmd, args, opts) => {
    sink.execs.push({ cmd, args, opts });
    if (args[0] === "hq-snapshot") return { code: 0, stdout: JSON.stringify(snap), stderr: "" };
    if (args.includes("spawn")) return { code: 0, stdout: JSON.stringify({ issue_id: "kube-999", lane_id: "kube-lvl47-kube-999" }), stderr: "" };
    return { code: 0, stdout: "ok", stderr: "" };
  };

  sink.handlers.length = 0;
  const dashOut = text(view.render(cx)[ELEMENT]);
  assert.ok(dashOut.includes("New work"), "unlinked alert renders New work button");

  const newWorkBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "New work");
  assert.ok(newWorkBtn, "New work button handler present");
  newWorkBtn.fn({}, cx);

  assert.ok(view.spawnDraft, "composer opened");
  assert.equal(view.spawnDraft.mode, "new");
  assert.equal(view.spawnDraft.title, "Pod OOMKilled in prod");
  assert.equal(view.spawnDraft.priority, 1);
  assert.equal(view.spawnDraft.repo, "kube-lvl47");
  assert.equal(view.spawnDraft.repoPath, "/home/linroot/code/kube-lvl47");
  assert.match(view.spawnDraft.alertContext, /Pod OOMKilled in prod/);
  assert.match(view.spawnDraft.alertContext, /Container killed with exit 137/);

  view.spawnNoteInput.set_value("Raise memory limit to 512Mi and verify pod stability");
  view.spawnNoteInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  const compOut = text(view.render(cx)[ELEMENT]);
  assert.match(compOut, /Start New Factory Work/);
  assert.match(compOut, /Alert details will be attached to the new bead description/);
  assert.match(compOut, /☐ Ack alert after start/);

  const ackChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Ack alert after start"));
  assert.ok(ackChip, "Ack alert toggle chip rendered");
  ackChip.fn({}, cx);
  assert.equal(view.spawnDraft.ackAlert, true);

  sink.handlers.length = 0;
  sink.execs.length = 0;
  view.render(cx);
  const submitBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Create Bead & Start Work");
  assert.ok(submitBtn, "Create Bead & Start Work button rendered");
  submitBtn.fn({}, cx);
  await settle();

  const spawnCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.ok(spawnCall, "factory-ctl spawn called");
  assert.deepEqual(spawnCall.args.slice(0, 7), [
    "--on",
    "bay-claw",
    "spawn",
    "--repo",
    "/home/linroot/code/kube-lvl47",
    "--new",
    "Pod OOMKilled in prod",
  ]);
  const priIdx = spawnCall.args.indexOf("--priority");
  assert.equal(spawnCall.args[priIdx + 1], "1");
  const bodyIdx = spawnCall.args.indexOf("--body");
  assert.ok(bodyIdx > 0 && spawnCall.args[bodyIdx + 1].includes("Container killed with exit 137"));
  const noteIdx = spawnCall.args.indexOf("--note");
  assert.equal(spawnCall.args[noteIdx + 1], "Raise memory limit to 512Mi and verify pod stability");
  assert.equal(spawnCall.args.at(-1), "--no-focus");

  const ackCall = sink.execs.find((e) => e.args.includes("ack"));
  assert.ok(ackCall, "follow-up alert ack executed");
  assert.deepEqual(ackCall.args, ["--on", "bay-claw", "alert", "ack", "--id", "al-unlinked"]);
  assert.equal(view.spawnDraft, null, "composer closes after successful spawn");
  assert.match(view.flash.text, /kube-999/);
  assert.match(view.flash.text, /lane kube-lvl47-kube-999/);
});

test("bead-linked alert renders Spawn and Start…, supports existing-bead note and switching to New bead mode", async () => {
  const snap = {
    ...SNAPSHOT,
    attention: [
      { severity: "alert", kind: "alert", target_id: "archlinux:al-linked", tab: "dash", label: "Kube alert", detail: "Bead: other-1 (other)", sort_ts: NOW - 20 },
    ],
    alerts: [
      {
        alert_id: "archlinux:al-linked",
        lane_id: null,
        source: "kube_watch",
        title: "Kube alert",
        body: "Bead: other-1 (other)\nDeployment degraded",
        issue_id: "other-1",
        repo: "other",
        repo_path: "archlinux:/r/other",
        machine: "archlinux",
        status: "open",
        created_at: NOW - 20,
        updated_at: NOW - 20,
      },
    ],
  };
  const { view, cx, sink, settle } = await boot(snap);
  sink.handlers.length = 0;
  const out = text(view.render(cx)[ELEMENT]);
  assert.ok(out.includes("Spawn"), "keeps existing quick Spawn button");
  assert.ok(out.includes("Start…"), "renders Start… button alongside Spawn");

  const startBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start…");
  assert.ok(startBtn);
  startBtn.fn({}, cx);

  assert.equal(view.spawnDraft.mode, "existing");
  assert.equal(view.spawnDraft.hasExisting, true);
  assert.equal(view.spawnDraft.issueId, "other-1");
  assert.equal(view.spawnDraft.machine, "archlinux");
  assert.equal(view.spawnDraft.repoPath, "/r/other");

  view.spawnNoteInput.set_value("Focus on helm rollout diff first");
  view.spawnNoteInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  sink.execs.length = 0;
  const compOut = text(view.render(cx)[ELEMENT]);
  assert.match(compOut, /Start Factory Work · other-1/);
  assert.match(compOut, /Existing bead other-1/);
  assert.match(compOut, /New bead/);

  const submitBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start Factory Work");
  assert.ok(submitBtn);
  submitBtn.fn({}, cx);
  await settle();

  const existingCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.deepEqual(existingCall.args, [
    "--on",
    "archlinux",
    "spawn",
    "--repo",
    "/r/other",
    "other-1",
    "--note",
    "Focus on helm rollout diff first",
    "--no-focus",
  ]);

  // Re-open via Start…, switch to "New bead" mode, and submit a fresh bead.
  sink.handlers.length = 0;
  view.render(cx);
  const startBtn2 = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start…");
  startBtn2.fn({}, cx);
  sink.handlers.length = 0;
  view.render(cx);
  const newModeChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "New bead");
  assert.ok(newModeChip, "New bead mode chip present");
  newModeChip.fn({}, cx);
  assert.equal(view.spawnDraft.mode, "new");

  view.spawnTitleInput.set_value("Follow-up hardening for deployment");
  view.spawnTitleInput.emit("change", {}, cx);
  view.spawnNoteInput.set_value("Separate follow-up from alert");
  view.spawnNoteInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  sink.execs.length = 0;
  view.render(cx);
  const submitNew = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Create Bead & Start Work");
  assert.ok(submitNew);
  submitNew.fn({}, cx);
  await settle();

  const newCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.equal(newCall.args[0], "--on");
  assert.equal(newCall.args[1], "archlinux");
  assert.ok(newCall.args.includes("--new"));
  assert.equal(newCall.args[newCall.args.indexOf("--new") + 1], "Follow-up hardening for deployment");
  assert.equal(newCall.args[newCall.args.indexOf("--note") + 1], "Separate follow-up from alert");
  assert.equal(newCall.args.at(-1), "--no-focus");
});

test("beads tab + New Work validates empty title then creates and spawns with chosen repo, priority, lanes, mode, and note", async () => {
  const snap = {
    ...SNAPSHOT,
    autospawn_repos: [
      { repo: "dotfiles", enabled: true, repo_paths: ["/home/linroot/dotfiles"] },
      { repo: "other", enabled: true, repo_paths: ["worker1:/r/other"] },
    ],
  };
  const { view, cx, sink, settle } = await boot(snap, { props: { tab: "beads" } });
  sink.handlers.length = 0;
  const out = text(view.render(cx)[ELEMENT]);
  assert.ok(out.includes("+ New Work"), "Beads header renders + New Work button");

  const newBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "+ New Work");
  assert.ok(newBtn);
  newBtn.fn({}, cx);
  assert.equal(view.spawnDraft.mode, "new");

  // Empty title is rejected without calling exec.
  sink.handlers.length = 0;
  sink.execs.length = 0;
  view.render(cx);
  const submitEmpty = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Create Bead & Start Work");
  submitEmpty.fn({}, cx);
  await settle();
  assert.equal(sink.execs.length, 0, "empty title does not execute factory-ctl");
  assert.match(view.flash.text, /Enter a bead title/);

  // Pick remote repo worker1/other, priority P0, lanes 3, mode pr, enter title and annotation.
  const allNodesChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "All nodes");
  assert.ok(allNodesChip, "All nodes toggle chip rendered");
  allNodesChip.fn({}, cx);
  sink.handlers.length = 0;
  view.render(cx);
  const repoChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "worker1/other");
  assert.ok(repoChip, "remote repo chip rendered");
  repoChip.fn({}, cx);
  const p0Chip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "P0");
  assert.ok(p0Chip);
  p0Chip.fn({}, cx);
  const lanes3Chip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "3");
  assert.ok(lanes3Chip);
  lanes3Chip.fn({}, cx);
  const prModeChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "pr");
  assert.ok(prModeChip);
  prModeChip.fn({}, cx);

  view.spawnTitleInput.set_value("Add graceful shutdown handler");
  view.spawnTitleInput.emit("change", {}, cx);
  view.spawnNoteInput.set_value("Keep backwards compatibility with existing CLI flags");
  view.spawnNoteInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  sink.execs.length = 0;
  view.render(cx);
  const submitBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Create Bead & Start Work");
  submitBtn.fn({}, cx);
  await settle();

  const spawnCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.deepEqual(spawnCall.args, [
    "--on",
    "worker1",
    "spawn",
    "--repo",
    "/r/other",
    "--new",
    "Add graceful shutdown handler",
    "--priority",
    "0",
    "--note",
    "Keep backwards compatibility with existing CLI flags",
    "--lanes",
    "3",
    "--mode",
    "pr",
    "--no-focus",
  ]);
});

test("beads tab and blocked bead expose Start… and Start with note… to spawn existing bead with annotation", async () => {
  const { view, cx, sink, settle } = await boot(SNAPSHOT, { props: { tab: "beads" } });
  view.beadStatus = "blocked";
  view.expanded.add("beads:other:other-1");
  sink.handlers.length = 0;
  const out = text(view.render(cx)[ELEMENT]);
  assert.ok(out.includes("Start…"), "blocked bead row shows Start… button");
  assert.ok(out.includes("Start with note…"), "expanded blocked bead shows Start with note… button");

  const startWithNote = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start with note…");
  assert.ok(startWithNote);
  startWithNote.fn({}, cx);

  assert.equal(view.spawnDraft.mode, "existing");
  assert.equal(view.spawnDraft.issueId, "other-1");
  assert.equal(view.spawnDraft.repoPath, "/r/other");

  view.spawnNoteInput.set_value("Unblocked now — rerun migrations");
  view.spawnNoteInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  sink.execs.length = 0;
  view.render(cx);
  const submitBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start Factory Work");
  submitBtn.fn({}, cx);
  await settle();

  const spawnCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.deepEqual(spawnCall.args, [
    "spawn",
    "--repo",
    "/r/other",
    "other-1",
    "--note",
    "Unblocked now — rerun migrations",
    "--no-focus",
  ]);
});

test("spawn composer keyboard focus guard blocks hotkeys while typing, blurs on Escape, and closes on second Escape", async () => {
  const { view, cx, sink, settle } = await boot(SNAPSHOT, { props: { tab: "beads" } });
  let focusCalls = 0;
  view.focus = { focus: () => { focusCalls += 1; } };

  view.openNewBeadWork(cx);
  assert.ok(view.spawnDraft, "composer open");

  // While title input is focused, digit/refresh/nav keys must NOT switch tabs or refresh.
  sink.execs.length = 0;
  view.spawnTitleInput.emit("focus", {}, cx);
  assert.equal(view.spawnTitleFocused, true);
  view.onKey({ key: "0" }, cx);
  view.onKey({ key: "r" }, cx);
  view.onKey({ key: "l" }, cx);
  await settle();
  assert.equal(view.tab, "beads");
  assert.equal(sink.execs.length, 0);

  // First Escape blurs title input and restores root focus without closing composer.
  view.onKey({ key: "escape" }, cx);
  assert.equal(view.spawnTitleFocused, false);
  assert.ok(focusCalls >= 1, "Escape restores root focus");
  assert.ok(view.spawnDraft, "composer stays open after blurring input");

  // While note input is focused, hotkeys are also blocked; Escape blurs note input.
  view.spawnNoteInput.emit("focus", {}, cx);
  assert.equal(view.spawnNoteFocused, true);
  view.onKey({ key: "3" }, cx);
  assert.equal(view.tab, "beads");
  view.onKey({ key: "Escape" }, cx);
  assert.equal(view.spawnNoteFocused, false);
  assert.ok(view.spawnDraft, "composer stays open after blurring note input");

  // Second Escape with no input focused closes composer.
  view.onKey({ key: "escape" }, cx);
  assert.equal(view.spawnDraft, null, "second Escape closes spawn composer");
});

test("spawn composer handles leading-dash values with = syntax, resumed lane JSON, and resets title focus when switching to existing", async () => {
  const { view, cx, sink, settle } = await boot(SNAPSHOT, { props: { tab: "beads" } });
  const prevExec = globalThis.__hq.herdr.exec;
  globalThis.__hq.herdr.exec = async (cmd, args, opts) => {
    sink.execs.push({ cmd, args, opts });
    if (args.includes("spawn")) {
      return { code: 0, stdout: JSON.stringify({ action: "resumed_lane", lane: { lane_id: "demo-demo-9", issue_id: "demo-9" } }), stderr: "" };
    }
    return prevExec(cmd, args, opts);
  };

  view.openSpawnFromBead(SNAPSHOT.beads.issues[0], cx);
  view.spawnDraft.mode = "new";
  view.spawnTitleInput.emit("focus", {}, cx);
  assert.equal(view.spawnTitleFocused, true);

  sink.handlers.length = 0;
  view.render(cx);
  const existingChip = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Existing bead demo-9");
  assert.ok(existingChip);
  existingChip.fn({}, cx);
  assert.equal(view.spawnTitleFocused, false, "switching back to existing clears unmounted title input focus");

  view.spawnNoteInput.set_value("- leading dash annotation");
  view.spawnNoteInput.emit("change", {}, cx);
  sink.execs.length = 0;
  view.submitSpawnWork(cx);
  await settle();

  const spawnCall = sink.execs.find((e) => e.args.includes("spawn"));
  assert.ok(spawnCall.args.includes("--note=- leading dash annotation"), "leading-dash note uses --note= form");
  assert.match(view.flash.text, /demo-9 · lane demo-demo-9/, "extracts issue_id and lane_id from resumed_lane payload");
});

test("BEADS SCAN attention rows use safe sync actions and fail closed instead of falling back to catalog[0]", async () => {
  const multiErrSnap = {
    ...SNAPSHOT,
    autospawn_repos: [
      { repo: "government-tenders", repo_paths: ["/r/government-tenders"] },
      { repo: "thinker", repo_paths: ["/r/thinker"] },
    ],
    beads: {
      ...SNAPSHOT.beads,
      issues: [],
      errors: {
        "archlinux:thinker": "Error: no beads database found",
        "bay-claw:portfolio": "Error: no beads database found",
      },
    },
    attention: [
      {
        severity: "warn",
        kind: "beads",
        target_id: "",
        tab: "beads",
        label: "BEADS SCAN 2 repo error(s)",
        detail: "archlinux:thinker, bay-claw:portfolio",
        sort_ts: NOW - 30,
      },
    ],
  };

  const { view, cx, sink, settle } = await boot(multiErrSnap, { props: { tab: "dash" } });
  sink.handlers.length = 0;
  view.render(cx);

  const rowNewWork = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "New work");
  assert.equal(rowNewWork, undefined, "BEADS SCAN row does not render New work button");

  const rowDryRun = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Sync dry-run");
  assert.ok(rowDryRun, "BEADS SCAN row renders Sync dry-run button");
  sink.execs.length = 0;
  rowDryRun.fn({}, cx);
  await settle();
  assert.ok(
    sink.execs.some((e) => e.args.includes("fleet") && e.args.includes("sync-beads") && e.args.includes("--dry-run")),
    "row Sync dry-run invokes fleet sync-beads --dry-run",
  );

  const attItem = multiErrSnap.attention[0];
  assert.deepEqual(view.resolveRepoTargetForAlert(attItem, null, null, null, null), { repo: "", repoPath: "", machine: "" });
  view.openSpawnFromAlert(attItem, cx, { preferNew: true });
  assert.equal(view.spawnDraft, null, "openSpawnFromAlert fails closed on multi-repo BEADS SCAN");
  assert.ok(view.expanded.has("attention:beads:0"), "expands BEADS SCAN row when failing closed");
  assert.equal(view.flash.ok, false);
  assert.match(view.flash.text, /archlinux:thinker/);
  assert.match(view.flash.text, /sync-beads --dry-run/);

  sink.handlers.length = 0;
  view.render(cx);
  const startWithNote = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Start with note…");
  assert.equal(startWithNote, undefined, "hides Start with note… on multi-repo BEADS SCAN");

  const bootstrapBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Bootstrap sync");
  assert.ok(bootstrapBtn, "expanded BEADS SCAN detail renders Bootstrap sync button");
  sink.execs.length = 0;
  bootstrapBtn.fn({}, cx);
  await settle();
  assert.equal(sink.execs.length, 0, "first click arms confirmation for Bootstrap sync");
  sink.handlers.length = 0;
  view.render(cx);
  const confirmBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes("Confirm"));
  assert.ok(confirmBtn, "renders confirm button after first click");
  confirmBtn.fn({}, cx);
  await settle();
  assert.ok(
    sink.execs.some((e) => e.args.includes("fleet") && e.args.includes("sync-beads") && e.args.includes("--bootstrap")),
    "confirmed Bootstrap sync invokes fleet sync-beads --bootstrap",
  );
});

test("findRepoTarget and BEADS SCAN target remote machine:repo strictly without hijacking local repo", async () => {
  const remoteOnlySnap = {
    ...SNAPSHOT,
    autospawn_repos: [
      { repo: "government-tenders", repo_paths: ["/r/government-tenders"] },
      { repo: "thinker", repo_paths: ["/r/thinker"] },
    ],
    beads: {
      ...SNAPSHOT.beads,
      issues: [],
      errors: { "archlinux:thinker": "Error: no beads database found" },
    },
    attention: [
      {
        severity: "warn",
        kind: "beads",
        target_id: "",
        tab: "beads",
        label: "BEADS SCAN 1 repo error(s)",
        detail: "archlinux:thinker",
        sort_ts: NOW - 20,
      },
    ],
  };

  const { view, cx } = await boot(remoteOnlySnap, { props: { tab: "dash" } });
  const miss = view.findRepoTarget("archlinux:thinker", "", "", { fallbackFirst: false });
  assert.equal(miss.repoPath, "", "does not hijack local thinker for archlinux:thinker");
  const missDefault = view.findRepoTarget("nonexistent", "", "", { fallbackFirst: true });
  assert.equal(missDefault.repoPath, "", "unmatched explicit repo never falls back to catalog[0]");
  const noFallback = view.findRepoTarget("", "", "", { fallbackFirst: false });
  assert.equal(noFallback.repoPath, "", "fallbackFirst:false returns empty target");

  view.openSpawnFromAlert(remoteOnlySnap.attention[0], cx);
  assert.equal(view.spawnDraft, null, "unmatched remote beads scan fails closed");

  const resolvedSnap = {
    ...remoteOnlySnap,
    autospawn_repos: [
      { repo: "government-tenders", repo_paths: ["/r/government-tenders"] },
      { repo: "thinker", repo_paths: ["/r/thinker", "archlinux:/home/linroot/thinker"] },
    ],
  };
  const { view: view2, cx: cx2 } = await boot(resolvedSnap, { props: { tab: "dash" } });
  const hit = view2.findRepoTarget("archlinux:thinker", "", "", { fallbackFirst: false });
  assert.equal(hit.machine, "archlinux");
  assert.equal(hit.repoPath, "/home/linroot/thinker");
  view2.openSpawnFromAlert(resolvedSnap.attention[0], cx2);
  assert.ok(view2.spawnDraft, "opens spawn draft for unambiguous matching remote repo");
  assert.equal(view2.spawnDraft.machine, "archlinux");
  assert.equal(view2.spawnDraft.repoPath, "/home/linroot/thinker");

  const localMissingSnap = {
    ...remoteOnlySnap,
    autospawn_repos: [
      { repo: "government-tenders", repo_paths: ["/r/government-tenders"] },
      { repo: "portfolio", repo_paths: ["archlinux:/home/linroot/code/portfolio"] },
    ],
    beads: {
      ...SNAPSHOT.beads,
      issues: [],
      errors: { portfolio: "Error: no beads database found" },
    },
    attention: [
      {
        severity: "warn",
        kind: "beads",
        target_id: "",
        tab: "beads",
        label: "BEADS SCAN 1 repo error(s)",
        detail: "portfolio",
        sort_ts: NOW - 20,
      },
    ],
  };
  const { view: view3, cx: cx3 } = await boot(localMissingSnap, { props: { tab: "dash" } });
  const localResolved = view3.resolveRepoTargetForAlert(localMissingSnap.attention[0], null, null, null, null);
  assert.deepEqual(localResolved, { repo: "", repoPath: "", machine: "" }, "local error never hijacks remote same-named repo");
  view3.openSpawnFromAlert(localMissingSnap.attention[0], cx3);
  assert.equal(view3.spawnDraft, null, "local portfolio error fails closed when only archlinux/portfolio is in catalog");
  assert.ok(view3.expanded.has("attention:beads:0"), "expands BEADS SCAN row on local/remote mismatch fail-closed");
});

test("parseCfgNumber validates integers, floats, bounds, empty values, and invalid text", () => {
  assert.deepEqual(parseCfgNumber("12", { min: 1 }), { ok: true, empty: false, value: 12, error: null });
  assert.deepEqual(parseCfgNumber(" 0 ", { min: 0 }), { ok: true, empty: false, value: 0, error: null });
  assert.deepEqual(parseCfgNumber("-0", { min: 0 }), { ok: true, empty: false, value: 0, error: null });
  assert.deepEqual(parseCfgNumber("250", { min: 0 }), { ok: true, empty: false, value: 250, error: null });
  assert.deepEqual(parseCfgNumber("4.5", { min: 0, allowFloat: true }), { ok: true, empty: false, value: 4.5, error: null });
  assert.deepEqual(parseCfgNumber("4,5", { min: 0, allowFloat: true }), { ok: true, empty: false, value: 4.5, error: null });
  assert.deepEqual(parseCfgNumber("3.0", { min: 0, allowFloat: true }), { ok: true, empty: false, value: 3, error: null });
  assert.deepEqual(parseCfgNumber("", { min: 0 }), { ok: false, empty: true, value: null, error: "empty" });
  assert.deepEqual(parseCfgNumber("   ", { min: 0 }), { ok: false, empty: true, value: null, error: "empty" });
  assert.deepEqual(parseCfgNumber("1.5", { min: 0, allowFloat: false }), { ok: false, empty: false, value: null, error: "integer" });
  assert.deepEqual(parseCfgNumber("abc", { min: 0, allowFloat: false }), { ok: false, empty: false, value: null, error: "integer" });
  assert.deepEqual(parseCfgNumber("abc", { min: 0, allowFloat: true }), { ok: false, empty: false, value: null, error: "number" });
  assert.deepEqual(parseCfgNumber("1e3", { min: 0, allowFloat: true }), { ok: false, empty: false, value: null, error: "number" });
  assert.deepEqual(parseCfgNumber("0", { min: 1 }), { ok: false, empty: false, value: null, error: "min 1" });
  assert.deepEqual(parseCfgNumber("-1", { min: 0 }), { ok: false, empty: false, value: null, error: "min 0" });
  assert.deepEqual(parseCfgNumber("21", { min: 0, max: 20 }), { ok: false, empty: false, value: null, error: "max 20" });
});

test("config tab numeric inputs support direct entry, apply button, focus guard, validation, refresh safety, and offline gating", async () => {
  const makeSnap = (overrides = {}) => ({
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    proactive: {
      enabled: true,
      paused: false,
      mode: "propose_and_labeled",
      auto_spawn_work: true,
      auto_spawn_work_max_priority: 2,
      max_auto_lanes: 3,
      ...(overrides.proactive ?? {}),
    },
    config: {
      proactive: {
        enabled: true,
        paused: false,
        mode: "propose_and_labeled",
        auto_spawn_work: true,
        auto_spawn_work_max_priority: 2,
        max_auto_lanes: 3,
        master_spawn_policy: "always",
        master_max_auto_lanes: 2,
        master_max_work_lanes: 1,
        worker_max_auto_lanes: 1,
        worker_max_work_lanes: null,
        worker_auto_lanes: { archlinux: 2 },
        worker_work_lanes: { archlinux: 1 },
        preferred_worker: "archlinux",
        max_proposals_per_tick: 3,
        max_release_alerts_per_tick: 3,
        poll_interval_s: 300,
        cooldown_seconds: 3600,
        proposal_escalation_seconds: 900,
        min_free_ram_gb: 3,
        min_free_disk_gb: 10,
        max_held_lanes: null,
        ...(overrides.proactive ?? {}),
      },
      fleet: { role: "master", host_name: "bay-claw", auto_discover_hc: false, poll_timeout_s: 25, max_lanes: 2, resolved_max_lanes: 2 },
      kube_watch: {
        enabled: true,
        paused: false,
        mode: "propose_and_renovate",
        clusters: ["bay", "vas"],
        watch_alerts: true,
        watch_renovate: true,
        watch_cves: true,
        auto_close_resolved_alerts: false,
        use_jev: true,
        use_flash: true,
        max_beads_per_tick: 5,
        ...(overrides.kube_watch ?? {}),
      },
      releases: { auto_deploy_dev: true, auto_deploy_prod: false, bypass_risk_gates: false },
      gates: { intake: true },
      hosts: overrides.hosts ?? [
        {
          host: "archlinux",
          role: "worker",
          is_local: false,
          online: true,
          state: "connected",
          active_lanes: 1,
          held_lanes: 1,
          max_lanes: 3,
          max_held_lanes: 0,
          max_held_lanes_override: 0,
          auto_lanes: 2,
          auto_lanes_override: 2,
          work_lanes: 1,
          work_lanes_override: 1,
        },
        {
          host: "offline-box",
          role: "worker",
          is_local: false,
          online: false,
          state: "offline",
          active_lanes: 0,
          held_lanes: 0,
          max_lanes: 2,
          max_held_lanes: 2,
          max_held_lanes_override: null,
          auto_lanes: 1,
          auto_lanes_override: null,
          work_lanes: null,
          work_lanes_override: null,
        },
      ],
    },
  });

  const countInputs = (node) => {
    if (typeof node === "string") return 0;
    return (node.kind === "input" ? 1 : 0) + node.children.reduce((acc, ch) => acc + countInputs(ch), 0);
  };

  let currentSnap = makeSnap();
  let failConfigExec = false;
  const { view, cx, sink, settle } = await boot(currentSnap, { props: { tab: "config" } });
  globalThis.__hq.herdr.exec = async (cmd, args, opts) => {
    sink.execs.push({ cmd, args, opts });
    if (args[0] === "hq-snapshot") return { code: 0, stdout: JSON.stringify(currentSnap), stderr: "" };
    if (failConfigExec && args.includes("config")) return { code: 1, stdout: "", stderr: "rejected" };
    return { code: 0, stdout: "ok", stderr: "" };
  };

  sink.handlers.length = 0;
  const root = view.render(cx)[ELEMENT];
  const expectedIds = [
    "host-archlinux-max",
    "host-archlinux-auto",
    "host-archlinux-work",
    "host-archlinux-held",
    "host-offline-box-max",
    "host-offline-box-auto",
    "host-offline-box-work",
    "host-offline-box-held",
    "cfg-max-auto",
    "cfg-def-w-auto",
    "cfg-def-w-work",
    "cfg-held-ov",
    "cfg-props",
    "cfg-rel-al",
    "cfg-ram",
    "cfg-disk",
    "cfg-kw-beads",
  ];
  for (const id of expectedIds) {
    assert.ok(view.cfgInputs.has(id), `expected InputState for ${id}`);
  }
  assert.equal(view.cfgInputs.get("host-archlinux-held").state.value(), "0", "held cap 0 populates numeric 0");
  assert.equal(view.cfgInputs.get("cfg-def-w-work").state.value(), "", "nullable auto field keeps empty value for placeholder");
  assert.equal(view.cfgInputs.get("cfg-held-ov").state.value(), "", "nullable global held cap keeps empty value for placeholder");
  assert.equal(countInputs(root), 15, "offline host disables max and held inputs while keeping auto/work editable");

  const maxAuto = view.cfgInputs.get("cfg-max-auto");
  maxAuto.state.emit("focus", {}, cx);
  maxAuto.state.set_value("8");
  maxAuto.state.emit("change", {}, cx);
  assert.equal(view.cfgFocusedId, "cfg-max-auto");
  assert.equal(maxAuto.dirty, true);

  for (const k of ["1", "2", "r", "h", "l", "tab"]) {
    view.onKey({ key: k }, cx);
    assert.equal(view.tab, "config", `key ${k} must not switch tabs while cfg input is focused`);
  }

  view.onKey({ key: "escape" }, cx);
  assert.equal(view.cfgFocusedId, null);
  assert.equal(maxAuto.dirty, false);
  assert.equal(maxAuto.state.value(), "3");

  view.onKey({ key: "1" }, cx);
  assert.equal(view.tab, "beads", "escape restores normal tab shortcuts");
  view.onKey({ key: "9" }, cx);
  assert.equal(view.tab, "config");

  sink.execs.length = 0;
  maxAuto.state.emit("focus", {}, cx);
  maxAuto.state.set_value("3");
  maxAuto.state.emit("change", {}, cx);
  maxAuto.state.emit("submit", {}, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 0, "no-op submit skips exec");

  const defWork = view.cfgInputs.get("cfg-def-w-work");
  defWork.state.emit("focus", {}, cx);
  defWork.state.set_value("");
  defWork.state.emit("submit", {}, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 0, "empty submit skips exec");

  const hostMax = view.cfgInputs.get("host-archlinux-max");
  hostMax.state.emit("focus", {}, cx);
  hostMax.state.set_value("0");
  hostMax.state.emit("change", {}, cx);
  hostMax.state.emit("submit", {}, cx);
  await settle();
  assert.equal(hostMax.error, "min 1");
  assert.equal(view.flash.ok, false);
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 0, "below-min submit skips exec");

  hostMax.state.set_value("1.5");
  hostMax.state.emit("change", {}, cx);
  hostMax.state.emit("submit", {}, cx);
  await settle();
  assert.equal(hostMax.error, "integer");
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 0, "float on int field skips exec");

  hostMax.state.set_value("6");
  hostMax.state.emit("change", {}, cx);
  hostMax.state.emit("submit", {}, cx);
  await settle();
  const hostMaxCall = sink.execs.find((e) => e.args.includes("--max-lanes"));
  assert.deepEqual(hostMaxCall.args, ["--on", "bay-claw", "config", "host", "archlinux", "--max-lanes", "6"]);

  sink.execs.length = 0;
  const ramInput = view.cfgInputs.get("cfg-ram");
  ramInput.state.emit("focus", {}, cx);
  ramInput.state.set_value("4,5");
  ramInput.state.emit("change", {}, cx);
  ramInput.state.emit("submit", {}, cx);
  await settle();
  const ramCall = sink.execs.find((e) => e.args.includes("--min-free-ram"));
  assert.deepEqual(ramCall.args, ["--on", "bay-claw", "config", "proactive", "--min-free-ram", "4.5"]);

  sink.execs.length = 0;
  const diskInput = view.cfgInputs.get("cfg-disk");
  diskInput.state.emit("focus", {}, cx);
  diskInput.state.set_value("250");
  diskInput.state.emit("change", {}, cx);
  diskInput.state.emit("submit", {}, cx);
  await settle();
  const diskCall = sink.execs.find((e) => e.args.includes("--min-free-disk"));
  assert.deepEqual(diskCall.args, ["--on", "bay-claw", "config", "proactive", "--min-free-disk", "250"]);

  sink.execs.length = 0;
  const kwInput = view.cfgInputs.get("cfg-kw-beads");
  kwInput.state.emit("focus", {}, cx);
  kwInput.state.set_value("12");
  kwInput.state.emit("change", {}, cx);
  kwInput.state.emit("blur", {}, cx);
  assert.equal(view.cfgFocusedId, null, "blur releases keyboard focus guard");
  assert.equal(kwInput.dirty, true, "blur preserves dirty draft for inline apply button");
  sink.handlers.length = 0;
  view.render(cx);
  const applyBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node) === "✓");
  assert.ok(applyBtn, "expected inline ✓ apply button while dirty");
  applyBtn.fn({}, cx);
  await settle();
  const kwCall = sink.execs.find((e) => e.args.includes("--max-beads"));
  assert.deepEqual(kwCall.args, ["--on", "bay-claw", "config", "kube-watch", "--max-beads", "12"]);

  maxAuto.state.emit("focus", {}, cx);
  maxAuto.state.set_value("9");
  maxAuto.state.emit("change", {}, cx);
  maxAuto.state.emit("blur", {}, cx);
  currentSnap = makeSnap({ proactive: { max_auto_lanes: 5, max_proposals_per_tick: 7 } });
  view.refresh(cx, { fresh: true });
  await settle();
  view.render(cx);
  assert.equal(maxAuto.state.value(), "9", "refresh does not clobber dirty draft");
  assert.equal(view.cfgInputs.get("cfg-props").state.value(), "7", "refresh updates clean unfocused inputs");

  sink.execs.length = 0;
  sink.handlers.length = 0;
  view.render(cx);
  const decBtns = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node) === "−");
  assert.ok(decBtns[0], "expected cfg-max-auto − button");
  decBtns[0].fn({}, cx);
  await settle();
  assert.equal(maxAuto.dirty, false, "clicking − clears pending dirty draft");
  assert.deepEqual(sink.execs.find((e) => e.args.includes("config")).args, ["--on", "bay-claw", "config", "proactive", "--max-auto-lanes", "4"]);

  const propsInput = view.cfgInputs.get("cfg-props");
  propsInput.state.emit("focus", {}, cx);
  propsInput.state.set_value("99");
  propsInput.state.emit("change", {}, cx);
  view.setTab("dash", cx);
  assert.equal(view.cfgFocusedId, null, "setTab blurs active config input");
  view.setTab("config", cx);

  sink.execs.length = 0;
  view.render(cx);
  const stepMaxAuto = view.cfgInputs.get("cfg-max-auto");
  stepMaxAuto.state.emit("focus", {}, cx);
  stepMaxAuto.state.set_value("14");
  stepMaxAuto.state.emit("change", {}, cx);
  failConfigExec = true;
  stepMaxAuto.state.emit("submit", {}, cx);
  await settle();
  view.render(cx);
  assert.equal(stepMaxAuto.state.value(), "5", "failed commit reverts input to refreshed snapshot value");

  hostMax.state.emit("focus", {}, cx);
  hostMax.state.set_value("15");
  hostMax.state.emit("change", {}, cx);
  currentSnap = makeSnap({
    proactive: { max_auto_lanes: 5, min_free_ram_gb: 4.5, min_free_disk_gb: 12.5 },
    hosts: [
      {
        host: "archlinux",
        role: "worker",
        is_local: false,
        online: false,
        state: "offline",
        active_lanes: 0,
        held_lanes: 0,
        max_lanes: 4,
        max_held_lanes: 2,
        max_held_lanes_override: null,
        auto_lanes: 2,
        auto_lanes_override: 2,
        work_lanes: 1,
        work_lanes_override: 1,
      },
    ],
  });
  view.refresh(cx, { fresh: true });
  await settle();
  view.busyAction = "test-busy";
  const busyText = text(view.render(cx)[ELEMENT]);
  view.busyAction = null;
  assert.equal(hostMax.dirty, false, "going offline clears stale dirty draft");
  assert.equal(hostMax.state.value(), "4", "going offline syncs refreshed value");
  assert.match(busyText, /4\.5/, "float RAM fallback text preserves decimal");
  assert.match(busyText, /12\.5/, "float Disk fallback text preserves decimal");

  sink.execs.length = 0;
  failConfigExec = false;
  sink.handlers.length = 0;
  view.render(cx);
  const allInc = sink.handlers.filter((h) => h.kind === "on_click" && text(h.node) === "+");
  const maxAutoInc = allInc[0];
  assert.ok(maxAutoInc);
  stepMaxAuto.state.emit("focus", {}, cx);
  stepMaxAuto.state.set_value("17");
  stepMaxAuto.state.emit("change", {}, cx);
  maxAutoInc.fn({}, cx);
  await settle();
  assert.equal(stepMaxAuto.dirty, false, "clicking + clears pending dirty draft");
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 1, "clicking + fires only one config exec");
  assert.deepEqual(sink.execs.find((e) => e.args.includes("config")).args, ["--on", "bay-claw", "config", "proactive", "--max-auto-lanes", "6"]);
});

function findById(node, id) {
  if (!node || typeof node === "string") return null;
  if (node.id === id) return node;
  for (const ch of node.children) {
    const hit = findById(ch, id);
    if (hit) return hit;
  }
  return null;
}

function findAll(node, pred, out = []) {
  if (!node || typeof node === "string") return out;
  if (pred(node)) out.push(node);
  for (const ch of node.children) findAll(ch, pred, out);
  return out;
}

function callArg(node, name) {
  const hit = node.callArgs.find(([p]) => p === name);
  return hit ? hit[1][0] : undefined;
}

test("factory-hq header, tabbar, and footer wrap cleanly without clipping at narrow widths", async () => {
  const { view, cx } = await boot(SNAPSHOT);
  view.tab = "dash";
  const dashTree = view.render(cx)[ELEMENT];

  const tabbar = findById(dashTree, "factory-hq-tabbar");
  assert.ok(tabbar, "factory-hq-tabbar rendered");
  assert.ok(tabbar.calls.includes("flex_wrap"), "tabbar uses flex_wrap");
  assert.ok(!tabbar.calls.includes("overflow_hidden"), "tabbar does not clip with overflow_hidden");
  assert.ok(!tabbar.calls.includes("h"), "tabbar does not fix height with h()");
  assert.ok(tabbar.calls.includes("min_h"), "tabbar sets min_h");
  const expectedTabLabels = ["Dash", "Beads", "Stats", "Lanes", "Graphs", "Releases", "Skills", "Decisions", "Repos", "Config", "Agents"];
  for (const tabId of TABS) {
    assert.ok(findById(tabbar, `tab-${tabId}`), `tab-${tabId} present in tabbar`);
  }
  const tabbarText = text(tabbar);
  for (const label of expectedTabLabels) {
    assert.ok(tabbarText.includes(label), `tabbar displays ${label}`);
  }

  const header = findById(dashTree, "factory-hq-header");
  assert.ok(header, "factory-hq-header rendered");
  assert.ok(header.calls.includes("flex_wrap"), "header uses flex_wrap");
  assert.ok(!header.calls.includes("h"), "header does not fix height with h()");
  assert.ok(findById(header, "since-all"), "dash header shows since-all chip");
  const cliBtn = findById(header, "btn-open-cli-decisions");
  assert.ok(cliBtn, "open-cli-decisions button rendered");
  assert.equal(text(cliBtn).trim(), "Decisions CLI");

  const footer = findById(dashTree, "factory-hq-footer");
  assert.ok(footer, "factory-hq-footer rendered");
  assert.ok(footer.calls.includes("flex_wrap"), "footer uses flex_wrap");
  assert.ok(!footer.calls.includes("overflow_hidden"), "footer does not clip with overflow_hidden");
  assert.ok(!footer.calls.includes("h"), "footer does not fix height with h()");

  for (const tab of ["lanes", "beads", "repos", "config", "agents", "stats"]) {
    view.tab = tab;
    const tree = view.render(cx)[ELEMENT];
    const hdr = findById(tree, "factory-hq-header");
    assert.equal(findById(hdr, "since-all"), null, `${tab} header omits duplicate since-all chips`);
    if (tab === "stats") {
      assert.ok(findById(tree, "stats-since-all"), "stats keeps toolbar stats-since-all chip");
    }
  }
});

test("factory-hq normalizeKey and onKey support backtab navigation and leave escape unconsumed when idle", async () => {
  const { normalizeKey } = await import("../herdr-app/.config/herdr-app/mods/factory-hq/main.js");
  assert.equal(normalizeKey({ key: "Tab", shift: true }), "backtab");
  assert.equal(normalizeKey({ key: "Tab", modifiers: { shift: true } }), "backtab");
  assert.equal(normalizeKey({ key: "Tab" }), "tab");
  assert.equal(normalizeKey({ key: "ArrowLeft" }), "left");
  assert.equal(normalizeKey({ key: "ArrowRight" }), "right");
  assert.equal(normalizeKey({ key: "Esc" }), "escape");
  assert.equal(normalizeKey({ key: "Return" }), "enter");

  const { view, cx } = await boot(SNAPSHOT);
  let stopped = 0;
  const trackCx = { ...cx, stop_propagation: () => { stopped += 1; } };

  view.tab = "beads";
  view.onKey({ key: "Tab", shift: true }, trackCx);
  assert.equal(view.tab, "dash", "Shift+Tab moves to previous tab");
  assert.equal(stopped, 1);

  view.onKey({ key: "Tab", modifiers: { shift: true } }, trackCx);
  assert.equal(view.tab, "agents", "modifiers.shift Tab wraps backward to agents");
  assert.equal(stopped, 2);

  view.onKey({ key: "Escape" }, trackCx);
  assert.equal(stopped, 2, "Escape is left unconsumed when no input or spawnDraft is active");

  view.onKey({ key: "Esc" }, trackCx);
  assert.equal(stopped, 2, "Esc alias is left unconsumed when idle");
});

test("factory-hq table headers and rows align with gap(6) and fit within 736px dialog body width", async () => {
  const { view, cx } = await boot(SNAPSHOT);
  const bodyBudget = 736;
  const cases = [
    { tab: "beads", firstHeader: "PRI", rowId: "bead-demo-demo-9-f" },
    { tab: "lanes", firstHeader: "LANE", rowId: "lane-demo-1-f" },
    { tab: "releases", firstHeader: "RELEASE", rowId: "rel-rel-1-f" },
  ];
  for (const tc of cases) {
    view.tab = tc.tab;
    view.expanded = new Set();
    const tree = view.render(cx)[ELEMENT];
    const row = findById(tree, tc.rowId);
    assert.ok(row, `${tc.tab}: row ${tc.rowId} rendered`);
    assert.equal(callArg(row, "gap"), 6, `${tc.tab}: row uses gap(6)`);
    assert.ok(row.calls.includes("overflow_hidden"), `${tc.tab}: row uses overflow_hidden`);

    const hdrs = findAll(tree, (n) => n.calls.includes("border_b") && text(n).includes(tc.firstHeader) && n.children.length === row.children.length);
    assert.equal(hdrs.length, 1, `${tc.tab}: matched tableHeader for ${tc.firstHeader}`);
    const hdr = hdrs[0];
    assert.equal(callArg(hdr, "gap"), 6, `${tc.tab}: tableHeader uses gap(6)`);
    assert.ok(hdr.calls.includes("overflow_hidden"), `${tc.tab}: tableHeader uses overflow_hidden`);

    const hdrCells = hdr.children.slice(1);
    const rowCells = row.children.slice(1);
    assert.equal(hdrCells.length, rowCells.length, `${tc.tab}: header and row column counts match`);
    let fixedSum = 0;
    hdrCells.forEach((hc, idx) => {
      const hw = callArg(hc, "w");
      const rw = callArg(rowCells[idx], "w");
      if (hw !== undefined) {
        assert.equal(rw, hw, `${tc.tab} col ${idx}: row width ${rw} matches header width ${hw}`);
        fixedSum += hw;
      } else {
        assert.ok(hc.calls.includes("flex_1"), `${tc.tab} col ${idx}: flex header cell uses flex_1`);
        assert.ok(rowCells[idx].calls.includes("flex_1"), `${tc.tab} col ${idx}: flex row cell uses flex_1`);
      }
    });
    const overhead = hdrCells.length * 6 + 19;
    const total = fixedSum + overhead;
    assert.ok(total < bodyBudget, `${tc.tab}: fixed+overhead ${total}px fits strictly inside ${bodyBudget}px (headroom ${bodyBudget - total}px)`);
  }
});

test("factory-decisions and factory-deployments headers and footers wrap cleanly without fixed height or footer clipping", async () => {
  const { default: FactoryDecisions } = await import("../herdr-app/.config/herdr-app/mods/factory-decisions/main.js");
  const { default: FactoryDeployments } = await import("../herdr-app/.config/herdr-app/mods/factory-deployments/main.js");

  const hDec = harness(SNAPSHOT);
  const decView = new FactoryDecisions();
  decView.init({}, hDec.cx);
  await hDec.settle();
  const decTree = decView.render(hDec.cx)[ELEMENT];
  const fdHeader = findById(decTree, "fd-header");
  const fdFooter = findById(decTree, "fd-footer");
  assert.ok(fdHeader && fdHeader.calls.includes("flex_wrap"), "fd-header uses flex_wrap");
  assert.ok(!fdHeader.calls.includes("h"), "fd-header omits fixed h()");
  assert.ok(fdFooter && fdFooter.calls.includes("flex_wrap"), "fd-footer uses flex_wrap");
  assert.ok(!fdFooter.calls.includes("overflow_hidden"), "fd-footer omits overflow_hidden");
  assert.ok(!fdFooter.calls.includes("h"), "fd-footer omits fixed h()");

  const hDep = harness(SNAPSHOT);
  const depView = new FactoryDeployments();
  depView.init({}, hDep.cx);
  await hDep.settle();
  const depTree = depView.render(hDep.cx)[ELEMENT];
  const depHeader = findById(depTree, "dep-header");
  const depFooter = findById(depTree, "dep-footer");
  assert.ok(depHeader && depHeader.calls.includes("flex_wrap"), "dep-header uses flex_wrap");
  assert.ok(!depHeader.calls.includes("h"), "dep-header omits fixed h()");
  assert.ok(depFooter && depFooter.calls.includes("flex_wrap"), "dep-footer uses flex_wrap");
  assert.ok(!depFooter.calls.includes("overflow_hidden"), "dep-footer omits overflow_hidden");
  assert.ok(!depFooter.calls.includes("h"), "dep-footer omits fixed h()");
});

test("attentionBeadContext, local prefix normalization, and resolveRepoTargetForAlert resolve repos automatically", async () => {
  const snap = {
    ...SNAPSHOT,
    autospawn_repos: [
      { repo: "dotfiles", repo_paths: ["local:/home/linroot/dotfiles", "archlinux:/home/linroot/dotfiles"] },
      { repo: "agent-ui", repo_paths: ["/home/linroot/code/agent-ui", "archlinux:/home/linroot/code/agent-ui"] },
      { repo: "purpleflow", repo_paths: ["/home/linroot/code/purpleflow"] },
      { repo: "news-writer", repo_paths: ["/home/linroot/code/news-writer"] },
      { repo: "news-writer-backend", repo_paths: ["/home/linroot/code/news-writer-backend"] },
      { repo: "kube-lvl47", repo_paths: ["/home/linroot/code/kube-lvl47", "archlinux:/home/linroot/code/kube-lvl47"] },
    ],
    beads: {
      ...SNAPSHOT.beads,
      issues: [
        {
          id: "kube-vgq8o.6",
          title: "Fix cert alert",
          status: "open",
          priority: 1,
          repo: "kube-lvl47",
          repo_path: "/home/linroot/code/kube-lvl47",
          machine: "archlinux",
        },
      ],
    },
    alerts: [
      {
        alert_id: "al-bead-ref",
        source: "proactive_notify",
        title: "Alert referencing bead",
        body: "Bead: kube-vgq8o.6 (kube-lvl47)\nSee logs",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "al-issue-pipe",
        source: "human_notify",
        title: "Escalation",
        body: "Issue: missing-1 | Repo: purpleflow\nAction needed",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "alert-9158409efb4c",
        source: "git_freshness",
        title: "2 local repo(s) auto-pull blocked",
        body: "Automatic fast-forward pull blocked on: agent-ui (dirty_conflict: edit); purpleflow (diverged: ahead 1).",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "al-bound",
        source: "human_notify",
        title: "Check rollout",
        body: "Failure in news-writer-backend pod",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "al-title-wins",
        source: "human_notify",
        title: "Regression in kube-lvl47",
        body: "See news-writer for comparison",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "al-qual",
        source: "human_notify",
        title: "Inspect archlinux:kube-lvl47",
        body: "Mentioned news-writer",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
      {
        alert_id: "al-hq",
        source: "proactive_permission",
        title: "Permission waiting",
        body: "No repo mentioned here",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
    ],
  };

  const { view } = await boot(snap, { props: { tab: "dash" } });

  const localDf = view.findRepoTarget("local:dotfiles", "", "", { fallbackFirst: false });
  assert.equal(localDf.machine, "");
  assert.equal(localDf.repoPath, "/home/linroot/dotfiles");

  const catalog = view.spawnRepoCatalog();
  assert.ok(catalog.some((r) => r.repo === "dotfiles" && r.machine === ""), "local: prefix normalized to empty machine");

  const beadCtx = view.attentionBeadContext({ kind: "alert", target_id: "al-bead-ref", label: "Alert referencing bead" });
  assert.equal(beadCtx.issueId, "kube-vgq8o.6");
  assert.equal(beadCtx.machine, "archlinux", "attentionBeadContext copies hit.machine when repo_path lacks prefix");

  const issuePipe = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "al-issue-pipe", label: "Escalation", detail: "" },
    null,
    snap.alerts[1],
    null,
    null,
  );
  assert.equal(issuePipe.repo, "purpleflow");
  assert.equal(issuePipe.machine, "");

  const fresh = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "alert-9158409efb4c", label: "2 local repo(s) auto-pull blocked", detail: "" },
    null,
    snap.alerts[2],
    null,
    null,
  );
  assert.equal(fresh.repo, "agent-ui");
  assert.equal(fresh.machine, "");

  const bound = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "al-bound", label: "Check rollout", detail: "" },
    null,
    snap.alerts[3],
    null,
    null,
  );
  assert.equal(bound.repo, "news-writer-backend");

  const titleWins = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "al-title-wins", label: "Regression in kube-lvl47", detail: "" },
    null,
    snap.alerts[4],
    null,
    null,
  );
  assert.equal(titleWins.repo, "kube-lvl47");
  assert.equal(titleWins.machine, "");

  const qual = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "al-qual", label: "Inspect archlinux:kube-lvl47", detail: "" },
    null,
    snap.alerts[5],
    null,
    null,
  );
  assert.equal(qual.repo, "kube-lvl47");
  assert.equal(qual.machine, "archlinux");

  const hq = view.resolveRepoTargetForAlert(
    { kind: "alert", target_id: "al-hq", label: "Permission waiting", detail: "" },
    null,
    snap.alerts[6],
    null,
    null,
  );
  assert.equal(hq.repo, "dotfiles");
  assert.equal(hq.machine, "");

  const ceoHit = view.resolveRepoTargetForAlert({ kind: "ceo", target_id: "ceo", label: "CEO blocked", detail: "" }, null, null, null, null);
  assert.equal(ceoHit.repo, "dotfiles");

  const noDfSnap = {
    ...snap,
    autospawn_repos: [{ repo: "agent-ui", repo_paths: ["/home/linroot/code/agent-ui"] }],
  };
  const { view: viewNoDf } = await boot(noDfSnap, { props: { tab: "dash" } });
  const ceoMiss = viewNoDf.resolveRepoTargetForAlert({ kind: "ceo", target_id: "ceo", label: "CEO blocked", detail: "" }, null, null, null, null);
  assert.deepEqual(ceoMiss, { repo: "", repoPath: "", machine: "" });
});

test("spawnComposer collapses auto-matched repo, deduplicates nodes, and filters past index 16 without render mutations", async () => {
  const manyRepos = [];
  for (let i = 0; i < 26; i += 1) {
    const name = `repo-${String(i).padStart(2, "0")}`;
    manyRepos.push({ repo: name, repo_paths: [`/home/linroot/code/${name}`, `archlinux:/home/linroot/code/${name}`] });
  }
  const snap = {
    ...SNAPSHOT,
    autospawn_repos: manyRepos,
    alerts: [
      {
        alert_id: "al-auto",
        source: "git_freshness",
        title: "repo-25 auto-pull blocked",
        body: "Automatic fast-forward pull blocked on: repo-25 (dirty)",
        status: "open",
        machine: "",
        issue_id: "",
        repo: "",
        repo_path: "",
      },
    ],
    attention: [
      {
        severity: "warn",
        kind: "alert",
        target_id: "al-auto",
        tab: "dash",
        label: "repo-25 auto-pull blocked",
        detail: "Automatic fast-forward pull blocked on: repo-25 (dirty)",
        sort_ts: NOW - 10,
      },
    ],
  };

  const { view, cx, sink } = await boot(snap, { props: { tab: "dash" } });
  view.openSpawnFromAlert(snap.attention[0], cx, { preferNew: true });
  assert.equal(view.spawnDraft.repo, "repo-25");
  assert.equal(view.spawnDraft.repoAutoMatched, true);
  assert.equal(view.spawnRepoPickerOpen, false);

  sink.handlers.length = 0;
  const collapsedText = text(view.render(cx)[ELEMENT]);
  assert.match(collapsedText, /auto/);
  assert.match(collapsedText, /Change repo/);
  assert.equal(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "repo-00"),
    false,
    "auto-matched composer hides flat repo chips by default",
  );

  const toggleBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Change repo");
  assert.ok(toggleBtn);
  toggleBtn.fn({ stop_propagation: () => {} }, cx);
  assert.equal(view.spawnRepoPickerOpen, true);

  sink.handlers.length = 0;
  const openText = text(view.render(cx)[ELEMENT]);
  assert.match(openText, /All nodes/);
  assert.match(openText, /\+4 more — type to filter/);
  assert.equal(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "archlinux/repo-00"),
    false,
    "deduplicates remote duplicate when All nodes is off",
  );

  view.spawnRepoFilterInput.emit("focus", {}, cx);
  assert.equal(view.spawnRepoFilterFocused, true);
  view.onKey({ key: "1" }, cx);
  assert.equal(view.tab, "dash", "typing in repo filter does not switch tabs");
  view.spawnRepoFilterInput.set_value("archlinux");
  view.spawnRepoFilterInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  view.render(cx);
  assert.ok(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "archlinux/repo-00"),
    "filtering by machine name finds remote duplicates without toggling All nodes",
  );
  assert.ok(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "archlinux/repo-24"),
    "filtering by machine name reveals remote repos past index 16",
  );

  view.spawnRepoFilterInput.set_value("archlinux/repo-24");
  view.spawnRepoFilterInput.emit("change", {}, cx);
  sink.handlers.length = 0;
  view.render(cx);
  assert.ok(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "archlinux/repo-24"),
    "filtering by machine/repo finds remote duplicate without toggling All nodes",
  );

  view.spawnRepoFilterInput.set_value("archlinux:repo-24");
  view.spawnRepoFilterInput.emit("change", {}, cx);
  sink.handlers.length = 0;
  view.render(cx);
  assert.ok(
    sink.handlers.some((h) => h.kind === "on_click" && text(h.node).trim() === "archlinux/repo-24"),
    "filtering by machine:repo finds remote duplicate without toggling All nodes",
  );

  view.spawnRepoFilterInput.set_value("repo-24");
  view.spawnRepoFilterInput.emit("change", {}, cx);

  sink.handlers.length = 0;
  view.render(cx);
  const chip24 = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "repo-24");
  assert.ok(chip24, "filtering reveals repo past index 16");
  chip24.fn({}, cx);

  assert.equal(view.spawnDraft.repo, "repo-24");
  assert.equal(view.spawnDraft.repoAutoMatched, false);
  assert.equal(view.spawnRepoPickerOpen, false);
  assert.equal(view.spawnRepoFilterFocused, false);
  assert.equal(view.spawnRepoQuery, "");
  assert.equal(view.spawnRepoFilterInput.value(), "");

  sink.handlers.length = 0;
  view.render(cx);
  const reopenBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Change repo");
  assert.ok(reopenBtn);
  reopenBtn.fn({ stop_propagation: () => {} }, cx);
  view.spawnRepoFilterInput.emit("focus", {}, cx);
  assert.equal(view.spawnRepoFilterFocused, true);

  sink.handlers.length = 0;
  view.render(cx);
  const hideBtn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).trim() === "Hide repos");
  assert.ok(hideBtn);
  hideBtn.fn({ stop_propagation: () => {} }, cx);
  assert.equal(view.spawnRepoPickerOpen, false);
  assert.equal(view.spawnRepoFilterFocused, false);

  view.onKey({ key: "Escape" }, cx);
  assert.equal(view.spawnDraft, null, "Escape closes spawn modal on first press after collapsing repo picker");
});

test("autospawnRepos fallback honors master_allow_repos, disabled precedence, and canonical names", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    proactive: {
      enabled: true,
      paused: false,
      mode: "auto_spawn",
      allow_repos: [],
      master_allow_repos: ["bay-claw/dotfiles", "/home/linroot/kube-lvl47/"],
      disabled_repos: ["bay-claw:/home/linroot/kube-lvl47"],
      repo_priority: [],
    },
    beads: {
      ...SNAPSHOT.beads,
      issues: [
        { id: "ansible-1", repo: "bay-claw/ansible", status: "open", priority: 2 },
      ],
    },
  };
  delete snap.autospawn_repos;

  const { view, cx } = await boot(snap, { props: { tab: "repos" } });
  const repos = view.autospawnRepos();
  const byRepo = Object.fromEntries(repos.map((r) => [r.repo, r]));
  assert.equal(byRepo.dotfiles.enabled, false);
  assert.equal(byRepo.dotfiles.master_enabled, true);
  assert.equal(byRepo["kube-lvl47"].enabled, false);
  assert.equal(byRepo["kube-lvl47"].master_enabled, false);
  assert.equal(byRepo["kube-lvl47"].disabled, true);
  assert.equal(byRepo.ansible.enabled, false);
  assert.equal(byRepo.ansible.master_enabled, false);

  const reposText = text(view.render(cx)[ELEMENT]);
  assert.match(reposText, /master only/);

  const snapAutoFallback = {
    ...snap,
    proactive: { ...snap.proactive, mode: "auto_spawn", allow_repos: ["dotfiles"], master_allow_repos: [], disabled_repos: [] },
  };
  const { view: vAuto } = await boot(snapAutoFallback, { props: { tab: "repos" } });
  const autoByRepo = Object.fromEntries(vAuto.autospawnRepos().map((r) => [r.repo, r]));
  assert.equal(autoByRepo.dotfiles.enabled, true);
  assert.equal(autoByRepo.dotfiles.master_enabled, true);
  assert.equal(autoByRepo.ansible.enabled, false);
  assert.equal(autoByRepo.ansible.master_enabled, false);

  const snapProposeFallback = {
    ...snap,
    proactive: { ...snap.proactive, mode: "propose_and_labeled", allow_repos: [], master_allow_repos: [], disabled_repos: [] },
  };
  const { view: vProp } = await boot(snapProposeFallback, { props: { tab: "repos" } });
  const propByRepo = Object.fromEntries(vProp.autospawnRepos().map((r) => [r.repo, r]));
  assert.equal(propByRepo.ansible.enabled, true);
  assert.equal(propByRepo.ansible.master_enabled, true);
});

test("empty auto_spawn allow_repos renders warnings across Dash, Repos, and Config tabs", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    proactive: {
      enabled: true,
      paused: false,
      mode: "auto_spawn",
      allow_repos: [],
      master_allow_repos: ["dotfiles"],
      disabled_repos: [],
      repo_priority: [],
    },
  };
  delete snap.autospawn_repos;

  const { view, cx, sink, settle } = await boot(snap, { props: { tab: "dash" } });
  const dashTree = view.render(cx)[ELEMENT];
  const dashPill = findById(dashTree, "dash-autospawn-empty-allowlist");
  assert.ok(dashPill, "expected dash empty allow_repos warning pill");
  assert.match(text(dashPill), /workers off \(1 master-only\)/);

  view.setTab("repos", cx);
  sink.handlers.length = 0;
  const reposTree = view.render(cx)[ELEMENT];
  const reposWarn = findById(reposTree, "repos-empty-allowlist-warning");
  assert.ok(reposWarn, "expected repos empty allow_repos warning banner");
  assert.match(text(reposWarn), /strict fail-closed allowlist/);
  const reposText = text(reposTree);
  assert.match(reposText, /strict allowlist \(empty\)/);
  assert.doesNotMatch(reposText, /opt-out default/);

  sink.execs.length = 0;
  const switchBtn = sink.handlers.find((h) => h.kind === "on_click" && h.node.id === "btn-repos-switch-propose-labeled");
  assert.ok(switchBtn, "expected Switch to propose_and_labeled button");
  switchBtn.fn({}, cx);
  await settle();
  const switchCall = sink.execs.find((e) => e.args.includes("config"));
  assert.ok(switchCall);
  assert.deepEqual(switchCall.args, ["--on", "bay-claw", "config", "proactive", "--mode", "propose_and_labeled"]);

  view.setTab("config", cx);
  const cfgTree = view.render(cx)[ELEMENT];
  const cfgWarn = findById(cfgTree, "cfg-empty-allowlist-warning");
  assert.ok(cfgWarn, "expected config empty allow_repos warning banner");
  assert.match(text(cfgWarn), /strict fail-closed allowlist/);
});

test("config tab guards switching to auto_spawn when allow_repos is empty", async () => {
  const makeSnap = (allowRepos) => ({
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    proactive: {
      enabled: true,
      paused: false,
      mode: "propose_and_labeled",
      allow_repos: allowRepos,
      master_allow_repos: ["dotfiles"],
      disabled_repos: [],
      repo_priority: [],
    },
    config: {
      proactive: {
        enabled: true,
        paused: false,
        mode: "propose_and_labeled",
        allow_repos: allowRepos,
        master_allow_repos: ["dotfiles"],
      },
      fleet: { role: "master", host_name: "bay-claw", max_lanes: 2 },
      hosts: [],
      releases: {},
      gates: {},
    },
  });

  const { view, cx, sink, settle } = await boot(makeSnap([]), { props: { tab: "config" } });
  sink.handlers.length = 0;
  view.render(cx);
  sink.execs.length = 0;

  const chip1 = sink.handlers.find((h) => h.kind === "on_click" && h.node.id === "cfg-mode-auto_spawn");
  assert.ok(chip1, "expected cfg-mode-auto_spawn chip");
  chip1.fn({}, cx);
  await settle();
  assert.equal(sink.execs.filter((e) => e.args.includes("config")).length, 0, "first click must not execute");
  assert.equal(view.pending?.key, "cfg-mode-auto_spawn");
  assert.equal(view.flash?.ok, false);
  assert.match(view.flash?.text ?? "", /allow_repos is empty/);

  sink.handlers.length = 0;
  const armedTree = view.render(cx)[ELEMENT];
  assert.ok(findById(armedTree, "cfg-mode-autospawn-guardrail"), "expected inline guardrail banner when armed");
  const chip2 = sink.handlers.find((h) => h.kind === "on_click" && h.node.id === "cfg-mode-auto_spawn");
  assert.ok(chip2);
  assert.match(text(chip2.node), /Confirm auto spawn\? \(0 worker repos\)/);
  chip2.fn({}, cx);
  await settle();
  const cfgCall = sink.execs.find((e) => e.args.includes("config"));
  assert.ok(cfgCall, "second click should dispatch config proactive");
  assert.deepEqual(cfgCall.args, [
    "--on",
    "bay-claw",
    "config",
    "proactive",
    "--mode",
    "auto_spawn",
    "--allow-empty-allowlist",
  ]);

  const { view: v2, cx: cx2, sink: s2, settle: settle2 } = await boot(makeSnap(["dotfiles"]), { props: { tab: "config" } });
  s2.handlers.length = 0;
  v2.render(cx2);
  s2.execs.length = 0;
  const okChip = s2.handlers.find((h) => h.kind === "on_click" && h.node.id === "cfg-mode-auto_spawn");
  assert.ok(okChip);
  okChip.fn({}, cx2);
  await settle2();
  const okCall = s2.execs.find((e) => e.args.includes("config"));
  assert.ok(okCall, "non-empty allow_repos should switch in one click");
  assert.deepEqual(okCall.args, ["--on", "bay-claw", "config", "proactive", "--mode", "auto_spawn"]);
});

test("summarizeBdError and beadsView surface Error line over leading bd Warning lines", async () => {
  const rawErr = [
    "Warning: /home/linroot/code/cluster-agent/.beads has permissions 0755 (recommended: 0700). Run: chmod 700 /home/linroot/code/cluster-agent/.beads",
    "Warning: /home/linroot/code/cluster-agent/.beads has permissions 0755 (recommended: 0700). Run: chmod 700 /home/linroot/code/cluster-agent/.beads",
    "Error: no beads database found",
    "Hint: run 'bd where' to inspect the resolved workspace",
    "      or set BEADS_DIR to point to your .beads directory",
  ].join("\n");

  assert.equal(summarizeBdError(rawErr), "Error: no beads database found");
  const ordered = orderBdErrorLines(rawErr);
  assert.equal(ordered[0], "Error: no beads database found");
  assert.equal(ordered.filter((ln) => ln.includes("permissions 0755")).length, 1);

  const snap = {
    ...SNAPSHOT,
    beads: {
      ...SNAPSHOT.beads,
      errors: { "cluster-agent": rawErr },
    },
    attention: [
      {
        severity: "warn",
        kind: "beads",
        target_id: "",
        tab: "beads",
        label: "BEADS SCAN 1 repo error(s)",
        detail: "cluster-agent",
        sort_ts: NOW - 10,
      },
    ],
  };

  const { view, cx } = await boot(snap, { props: { tab: "beads" } });
  const beadsTree = view.render(cx)[ELEMENT];
  const beadsText = text(beadsTree);
  assert.match(beadsText, /cluster-agent\s+Error: no beads database found/);
  assert.doesNotMatch(beadsText, /Warning: \/home\/linroot/);

  const info = view.attentionDetails(snap.attention[0], null);
  assert.equal(info.lines[0], "cluster-agent: Error: no beads database found");
  assert.ok(info.lines.some((ln) => ln.includes("permissions 0755")), "expanded attention keeps chmod warning context");
});

test("config tab renders Niche Researcher telemetry, promotions, recent jobs, actions, and empty state", async () => {
  const snap = {
    ...SNAPSHOT,
    hq_machine: "bay-claw",
    niche_research: {
      enabled: true,
      paused: false,
      worker_id: "worker-bay",
      token_configured: true,
      wake_pending: true,
      next_scheduled_run_local: "2026-12-30 06:00 MSK",
      next_scheduled_run_utc: "2026-12-30T03:00:00Z",
      last_run_at: new Date(NOW * 1000 - 120000).toISOString(),
      last_job_id: "nr-99",
      last_ok: true,
      config: {
        enabled: true,
        paused: false,
        base_url: "https://niches.butakov.su",
        default_region: "ES",
        schedule_cron: "0 6 * * *",
        schedule_tz: "Europe/Moscow",
      },
      last_crawl: {
        job_id: "nr-99",
        region_code: "ES",
        source_health: "degraded",
        signals_crawled: 17,
        keywords_added: 5,
        competitors_added: 3,
        sources_ok: ["reddit_es", "meneame_es"],
        sources_ok_count: 2,
        crawl_errors: ["hn_benchmark:TimeoutError:slow"],
        crawl_errors_count: 1,
        duration_ms: 920,
      },
      promotions: {
        total: 2,
        recent: [
          { issue_id: "nf-202", repo: "niche-finder", title: "VeriFactu SMB" },
        ],
      },
      recent_jobs: [
        {
          job_id: "nr-99",
          region_code: "ES",
          ok: true,
          opportunities_created: 3,
          sources_ok_count: 2,
          crawl_errors_count: 1,
        },
      ],
    },
  };

  const { view, cx, sink, settle } = await boot(snap, { props: { tab: "config" } });
  sink.handlers.length = 0;
  const out = text(view.render(cx)[ELEMENT]);
  assert.match(out, /Niche Researcher/);
  assert.match(out, /niche-research active/);
  assert.match(out, /2026-12-30 06:00 MSK/);
  assert.match(out, /wake pending/);
  assert.match(out, /degraded/);
  assert.match(out, /17 signals/);
  assert.match(out, /reddit_es, meneame_es/);
  assert.match(out, /hn_benchmark:TimeoutError:slow/);
  assert.match(out, /2 total/);
  assert.match(out, /nf-202/);
  assert.match(out, /VeriFactu SMB/);
  assert.match(out, /nr-99/);

  const clickAndCheck = async (labelPart, expectedArgs) => {
    sink.handlers.length = 0;
    view.render(cx);
    sink.execs.length = 0;
    const btn = sink.handlers.find((h) => h.kind === "on_click" && text(h.node).includes(labelPart));
    assert.ok(btn, `expected button matching ${labelPart}`);
    btn.fn({}, cx);
    await settle();
    const call = sink.execs.find((e) => e.args.includes("niche-research"));
    assert.ok(call, `expected niche-research exec for ${labelPart}`);
    assert.deepEqual(call.args, expectedArgs);
  };

  await clickAndCheck("Tick now", ["--on", "bay-claw", "niche-research", "tick"]);
  const nrEnBtn = sink.handlers.find((h) => h.kind === "on_click" && h.node?.id === "btn-cfg-nr-en");
  assert.ok(nrEnBtn, "expected cfg-nr-en button");
  sink.execs.length = 0;
  nrEnBtn.fn({}, cx);
  await settle();
  assert.deepEqual(sink.execs.find((e) => e.args.includes("niche-research"))?.args, [
    "--on",
    "bay-claw",
    "niche-research",
    "init",
    "--disabled",
  ]);
  const nrPaBtn = sink.handlers.find((h) => h.kind === "on_click" && h.node?.id === "btn-cfg-nr-pa");
  assert.ok(nrPaBtn, "expected cfg-nr-pa button");
  sink.execs.length = 0;
  nrPaBtn.fn({}, cx);
  await settle();
  assert.deepEqual(sink.execs.find((e) => e.args.includes("niche-research"))?.args, [
    "--on",
    "bay-claw",
    "niche-research",
    "pause",
  ]);

  const emptySnap = { ...SNAPSHOT, niche_research: null };
  const bootedEmpty = await boot(emptySnap, { props: { tab: "config" } });
  const emptyOut = text(bootedEmpty.view.render(bootedEmpty.cx)[ELEMENT]);
  assert.match(emptyOut, /Niche Researcher config unavailable/);
});
