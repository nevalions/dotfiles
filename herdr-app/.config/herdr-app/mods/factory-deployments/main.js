import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import { exec, home, props, theme, run, spaces, checking, window, nextCommand, notify } from "herdr";

const RELEASE_SETTLED = new Set(["deployed", "skipped"]);
const RELEASE_FAILED = new Set(["ci_failed", "deploy_failed", "rollout_failed"]);
const RELEASE_ROLLING = new Set(["deploying", "verifying_rollout", "watching_autodeploy"]);
const RELEASE_CI = new Set(["post_merge_ci", "ci_green"]);
const DEPLOYABLE = new Set(["await_deploy_approval", "deploy_failed"]);
const DEFAULT_INTERVAL_MS = 10000;
const CONFIRM_MS = 5000;
const FLASH_MS = 20000;
const PIPELINE_LIMIT = 60;
const EVENTS_LIMIT = 10;
const LOG_LINES = 14;
const SNAPSHOT_ARGS = ["hq-snapshot", "--no-beads", "--no-stats", "--no-skills", "--no-sync-tokens", "--active-only"];
const FIX_TARGETS = [
  { id: "auto", label: "Auto (recommended)" },
  { id: "app", label: "App repo" },
  { id: "kube", label: "kube-lvl47" },
];
const FILTERS = [
  { id: "in_flight", label: "In Flight" },
  { id: "failed", label: "Failed" },
  { id: "awaiting", label: "Awaiting" },
  { id: "all", label: "All" },
];
const KEY_HINTS = [
  ["j/k", "select"],
  ["←/→ 1-4", "filter"],
  ["d", "deploy"],
  ["s", "skip"],
  ["c", "recheck"],
  ["f", "spawn fix"],
  ["i", "hint"],
  ["o", "open fix lane"],
  ["t", "tick"],
  ["r", "refresh"],
];

function palette(t) {
  return {
    alert: t.ansi1 || t.blocked || "#f38ba8",
    warn: t.ansi3 || "#f9e2af",
    ok: t.ansi2 || t.done || "#a6e3a1",
    info: t.ansi4 || t.accent || "#89b4fa",
    violet: t.ansi5 || "#cba6f7",
    teal: t.ansi6 || "#94e2d5",
    working: t.working || t.ansi4 || "#89b4fa",
    blocked: t.blocked || t.ansi1 || "#f38ba8",
    idle: t.idle || t.dim || "#6c7086",
  };
}

function alpha(color, a) {
  if (typeof color !== "string" || !color.startsWith("#")) return color;
  const base = color.length === 9 ? color.slice(0, 7) : color.length === 4 ? `#${color[1]}${color[1]}${color[2]}${color[2]}${color[3]}${color[3]}` : color;
  const v = Math.max(0, Math.min(255, Math.round(a * 255)));
  return `${base}${v.toString(16).padStart(2, "0")}`;
}

function num(v, d = 0) {
  const n = Number(v);
  return Number.isFinite(n) ? n : d;
}

function fmtAgo(epochSeconds, nowMs = Date.now()) {
  if (!epochSeconds) return "";
  const s = Math.max(0, nowMs / 1000 - Number(epochSeconds));
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

function clip(s, n) {
  const str = String(s ?? "").replace(/\s+/g, " ").trim();
  return str.length > n ? `${str.slice(0, n - 1)}…` : str;
}

function words(s) {
  return String(s ?? "").replace(/_/g, " ");
}

function lastLine(s) {
  return String(s ?? "").trim().split("\n").slice(-1)[0] ?? "";
}

function dot(color, size = 8) {
  return div().w(size).h(size).rounded(size).bg(color).flex_none();
}

function pill(text, color, { size = 11 } = {}) {
  return div()
    .flex_none()
    .px(7)
    .py(2)
    .rounded(999)
    .bg(alpha(color, 0.16))
    .border_1()
    .border_color(alpha(color, 0.35))
    .text_size(size)
    .font_medium()
    .text_color(color)
    .whitespace_nowrap()
    .child(text);
}

function card(t, { id, title, right, body, accent } = {}) {
  return v_flex()
    .when(Boolean(id), (el) => el.id(id))
    .rounded(10)
    .bg(t.surface)
    .border_1()
    .border_color(accent ? alpha(accent, 0.4) : t.border)
    .p(14)
    .gap(10)
    .when(Boolean(title || right), (el) =>
      el.child(
        h_flex()
          .items_center()
          .gap(8)
          .when(Boolean(title), (e) => e.child(div().text_size(12).font_semibold().text_color(accent || t.foreground).child(title)))
          .child(div().flex_1())
          .when(Boolean(right), (e) => e.child(right)),
      ),
    )
    .child(body);
}

function sectionLabel(t, text) {
  return div().text_size(10).font_semibold().text_color(t.dim).child(text);
}

export function normalizeKey(e) {
  const raw = String(e?.key ?? "").trim();
  if (!raw) return "";
  const low = raw.toLowerCase();
  if (low === "tab" && (e?.shift || e?.modifiers?.shift)) return "backtab";
  if (low === "arrowleft") return "left";
  if (low === "arrowright") return "right";
  if (low === "arrowup") return "up";
  if (low === "arrowdown") return "down";
  if (low === "esc") return "escape";
  if (low === "return") return "enter";
  return low;
}

export function isCiOnly(rel) {
  return rel?.status === "ci_green" && !(rel?.stages ?? []).length;
}

export function isSettled(rel) {
  return RELEASE_SETTLED.has(rel?.status) || isCiOnly(rel);
}

function statusLabel(rel) {
  return isCiOnly(rel) ? "ci-only (no target)" : words(rel?.status);
}

export function releaseTone(status, c) {
  if (RELEASE_FAILED.has(status)) return c.alert;
  if (status === "await_deploy_approval") return c.warn;
  if (status === "deployed") return c.ok;
  if (status === "skipped") return c.idle;
  return c.info;
}

function toneFor(rel, c) {
  return isCiOnly(rel) ? c.idle : releaseTone(rel.status, c);
}

export function releaseUrgency(status, rel = null) {
  if (RELEASE_FAILED.has(status)) return 0;
  if (status === "await_deploy_approval") return 1;
  if (RELEASE_ROLLING.has(status)) return 2;
  if (rel && isSettled(rel)) return 4;
  if (RELEASE_CI.has(status)) return 3;
  if (status === "deployed") return 4;
  return 4;
}

export function matchesFilter(rel, filter) {
  if (filter === "failed") return RELEASE_FAILED.has(rel.status);
  if (filter === "awaiting") return rel.status === "await_deploy_approval";
  if (filter === "all") return true;
  return !isSettled(rel);
}

export function releaseCounts(rels) {
  const active = new Set();
  for (const r of rels) if (r.remediation?.lane_active && r.remediation?.lane_id) active.add(r.remediation.lane_id);
  return {
    in_flight: rels.filter((r) => !isSettled(r)).length,
    failed: rels.filter((r) => RELEASE_FAILED.has(r.status)).length,
    awaiting: rels.filter((r) => r.status === "await_deploy_approval").length,
    rolling: rels.filter((r) => RELEASE_ROLLING.has(r.status)).length,
    all: rels.length,
    fixing: active.size,
    ci_only: rels.filter(isCiOnly).length,
  };
}

function stripMachinePrefix(id, machine) {
  const s = String(id ?? "");
  if (machine && s.startsWith(`${machine}:`)) return s.slice(machine.length + 1);
  return s;
}

function releaseLabel(r, n = 10) {
  return r.tag || String(r.commit_sha ?? "").slice(0, n) || r.release_id;
}

export default class FactoryDeployments extends View {
  init(p, cx) {
    const p0 = p ?? {};
    this.data = null;
    this.error = null;
    this.loading = false;
    this.lastOk = 0;
    this.flash = null;
    this.busyAction = null;
    this.pending = null;
    this.filter = FILTERS.some((f) => f.id === p0.filter) ? p0.filter : "in_flight";
    this.filterUserSet = FILTERS.some((f) => f.id === p0.filter);
    this.selectedReleaseId = p0.release_id ?? null;
    this.fixTarget = "auto";
    this.fixNote = "";
    this.fixInputFocused = false;
    this.fixInput = null;
    this.focus = cx.focus_handle?.() ?? null;
    if (checking()) return;
    this.initInput();
    this.focus?.focus();
    const every = Math.max(5000, num(p0.interval_ms, DEFAULT_INTERVAL_MS));
    cx.timer.every(every, (cx) => {
      if (window()?.visible === false) return;
      this.refresh(cx);
    });
    this.refresh(cx);
    cx.spawn(async (cx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") this.focus?.focus();
        else if (cmd === "refresh") this.refresh(cx, { fresh: true });
        cx.notify();
      }
    });
  }

  initInput() {
    if (typeof InputState?.new !== "function") return;
    this.fixInput = InputState.new({ placeholder: "Optional hint for the fix factory (e.g., probe timeout, image tag, env var)…" });
    this.fixInput.on("change", (_e, cx) => {
      this.fixNote = this.fixInput.value();
      cx.notify();
    });
    this.fixInput.on("focus", (_e, cx) => {
      this.fixInputFocused = true;
      cx.notify();
    });
    this.fixInput.on("blur", (_e, cx) => {
      this.fixInputFocused = false;
      cx.notify();
    });
    this.fixInput.on("submit", (_e, cx) => this.spawnFix(this.activeRelease(), cx));
  }

  machine() {
    return props()?.machine ?? null;
  }

  command() {
    const own = props()?.command;
    if (own) return own;
    return this.machine() ? "factory-ctl" : `${home()}/.local/bin/factory-ctl`;
  }

  hqActionArgs(subArgs) {
    const hq = !this.machine() ? this.data?.hq_machine : "";
    return hq ? ["--on", hq, ...subArgs] : subArgs;
  }

  machineActionArgs(id, itemMachine, build) {
    const m = itemMachine || (!this.machine() ? this.data?.hq_machine : "") || "";
    const sub = build(stripMachinePrefix(id, itemMachine));
    return m ? ["--on", m, ...sub] : sub;
  }

  setFlash(ok, text) {
    this.flash = { ok, text, at: Date.now() };
  }

  refresh(cx, { fresh = false } = {}) {
    if (this.loading) return;
    this.loading = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), [...SNAPSHOT_ARGS, fresh ? "--fresh" : "--cached"], { on: this.machine(), timeout: 30000 });
        if (r.code !== 0) throw new Error(String(r.stderr || r.stdout || `exit ${r.code}`).trim().split("\n").slice(-2).join(" "));
        const parsed = JSON.parse(r.stdout);
        if (!parsed || typeof parsed !== "object") throw new Error("hq-snapshot returned no object");
        this.data = parsed;
        this.error = null;
        this.lastOk = Date.now();
        this.syncAutoFilter();
      } catch (e) {
        this.error = String(e?.message ?? e);
      } finally {
        this.loading = false;
        cx.notify();
      }
    });
  }

  syncAutoFilter() {
    if (this.filterUserSet) return;
    const all = this.allReleases();
    const want = !all.length || all.some((r) => !isSettled(r)) ? "in_flight" : "all";
    if (want !== this.filter) this.filter = want;
  }

  allReleases() {
    const rels = Array.isArray(this.data?.releases) ? [...this.data.releases] : [];
    rels.sort((a, b) => releaseUrgency(a.status, a) - releaseUrgency(b.status, b) || num(b.updated_at || b.created_at) - num(a.updated_at || a.created_at));
    return rels;
  }

  filteredReleases() {
    return this.allReleases().filter((r) => matchesFilter(r, this.filter));
  }

  activeRelease() {
    const list = this.filteredReleases();
    if (!list.length) return null;
    return list.find((r) => r.release_id === this.selectedReleaseId) ?? list[0];
  }

  releasesConfig() {
    return (
      this.data?.deployments?.config ??
      this.data?.config?.releases ?? { auto_deploy_dev: false, auto_deploy_prod: false, bypass_risk_gates: false, auto_remediate_failures: false }
    );
  }

  recentEvents() {
    if (Array.isArray(this.data?.deployments?.recent_events)) return this.data.deployments.recent_events;
    return (this.data?.events ?? []).filter((ev) => String(ev?.kind ?? "").startsWith("release_"));
  }

  findSpaceForWorkspace(workspaceId, machine = "") {
    if (!workspaceId) return null;
    const rawWid = workspaceId.includes(":") ? workspaceId.split(":").slice(1).join(":") : workspaceId;
    const mach = machine || (workspaceId.includes(":") ? workspaceId.split(":", 1)[0] : null);
    return spaces().find((s) => s.id === workspaceId || s.id === rawWid || (mach && s.id === `${mach}/${rawWid}`) || s.id.endsWith(`/${rawWid}`)) ?? null;
  }

  findSpaceForLane(laneId, workspaceId = null, machine = "") {
    if (workspaceId) {
      const hit = this.findSpaceForWorkspace(workspaceId, machine);
      if (hit) return hit;
    }
    if (!laneId) return null;
    const lane = (this.data?.lanes ?? []).find((l) => l.lane_id === laneId || stripMachinePrefix(l.lane_id, l.machine) === laneId);
    return lane?.workspace_id ? this.findSpaceForWorkspace(lane.workspace_id, lane.machine || machine) : null;
  }

  fixSpace(r) {
    const rem = r?.remediation;
    return rem ? this.findSpaceForLane(rem.lane_id, rem.workspace_id, rem.machine || r.machine) : null;
  }

  openCliSession() {
    const existing = spaces().find((s) => String(s.name ?? "").trim().toLowerCase() === "factory-deployments");
    if (existing) {
      run("space.select", { id: existing.id });
      return;
    }
    const mach = this.machine();
    const argv = mach ? ["factory-ctl", "--on", mach, "deployments", "--watch"] : ["factory-ctl", "deployments", "--watch"];
    run("terminal.open", { argv, place: "tab", name: "Factory Deployments CLI" });
  }

  armed(key) {
    return this.pending?.key === key && Date.now() - this.pending.at <= CONFIRM_MS;
  }

  runAction(key, label, args, cx, { confirm = false, timeout = 90000, onSuccess = null } = {}) {
    if (this.busyAction) return;
    if (confirm && !this.armed(key)) {
      this.pending = { key, at: Date.now() };
      cx.notify();
      return;
    }
    this.pending = null;
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout });
        const ok = r.code === 0;
        let detail = ok ? "" : lastLine(r.stderr || r.stdout) || `exit ${r.code}`;
        if (ok) {
          let parsed = null;
          try {
            parsed = JSON.parse(r.stdout);
          } catch {}
          const custom = onSuccess ? onSuccess(parsed) : null;
          detail = custom || (parsed && typeof parsed === "object" ? parsed.status || parsed.action || "ok" : lastLine(r.stdout));
        }
        this.setFlash(ok, `${label}: ${ok ? "done" : "failed"}${detail ? ` · ${clip(detail, 140)}` : ""}`);
        notify({ title: `Factory Deployments · ${label}`, body: clip(detail, 200) || undefined, level: ok ? "success" : "error" });
      } catch (e) {
        this.setFlash(false, `${label}: ${String(e?.message ?? e)}`);
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
    });
  }

  deployRelease(r, cx) {
    if (!r || !DEPLOYABLE.has(r.status)) return;
    this.runAction(`deploy-${r.release_id}`, `Deploy ${r.repo_name}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "deploy", id]), cx, { confirm: true });
  }

  skipRelease(r, cx) {
    if (!r || isSettled(r)) return;
    this.runAction(`skip-${r.release_id}`, `Skip ${r.repo_name}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "skip", id]), cx, { confirm: true });
  }

  recheckRelease(r, cx) {
    if (!r || isSettled(r)) return;
    this.runAction(`recheck-${r.release_id}`, `Recheck ${r.repo_name}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "recheck", id, "--tick"]), cx);
  }

  tick(cx) {
    this.runAction("dep-tick", "Release tick", this.hqActionArgs(["release", "tick"]), cx);
  }

  fixArgs(r, { force = false } = {}) {
    const note = String(this.fixInput ? this.fixInput.value() : this.fixNote ?? "").trim();
    const sub = ["release", "fix", r.release_id, "--target", this.fixTarget || "auto", "--no-focus", "--json"];
    if (note) sub.push("--note", note);
    if (force) sub.push("--force");
    return this.hqActionArgs(sub);
  }

  spawnFix(r, cx, { force = false } = {}) {
    if (!r || this.busyAction) return;
    const key = force ? `fixforce-${r.release_id}` : `fix-${r.release_id}`;
    this.runAction(key, `Fix ${r.repo_name}`, this.fixArgs(r, { force }), cx, {
      confirm: true,
      timeout: 120000,
      onSuccess: (parsed) => {
        this.fixNote = "";
        this.fixInput?.set_value("");
        if (!parsed) return "";
        if (parsed.action === "spawned") return `spawned bead ${parsed.issue_id || "?"} -> lane ${parsed.lane_id || "?"} (${parsed.target_repo_name || parsed.target_kind || ""})`;
        if (parsed.action === "already_active") return `fix lane already running · bead ${parsed.issue_id || "?"} (${parsed.lane_id || ""})`;
        return `${parsed.action || "ok"} · bead ${parsed.issue_id || "?"} (${parsed.lane_id || ""})`;
      },
    });
  }

  togglePolicy(cx, { key, label, flag, enabled, confirmEnable }) {
    const next = !enabled;
    this.runAction(key, `${label} ${next ? "ON" : "OFF"}`, this.hqActionArgs(["config", "releases", flag, next ? "true" : "false", "--json"]), cx, {
      confirm: next && confirmEnable,
    });
  }

  selectRelease(r, cx) {
    if (!r) return;
    this.selectedReleaseId = r.release_id;
    this.pending = null;
    this.focus?.focus();
    cx.notify();
  }

  moveSelection(delta, cx) {
    const list = this.filteredReleases();
    if (!list.length) return;
    const idx = Math.max(0, list.indexOf(this.activeRelease()));
    this.selectRelease(list[Math.max(0, Math.min(list.length - 1, idx + delta))], cx);
  }

  cycleFilter(delta, cx) {
    const idx = Math.max(0, FILTERS.findIndex((f) => f.id === this.filter));
    this.setFilter(FILTERS[(idx + delta + FILTERS.length) % FILTERS.length].id, cx);
  }

  setFilter(id, cx) {
    this.filter = id;
    this.filterUserSet = true;
    this.pending = null;
    this.focus?.focus();
    cx.notify();
  }

  onKey(e, cx) {
    const key = normalizeKey(e);
    if (!key) return;
    if (this.fixInputFocused) {
      if (key === "escape") {
        this.fixInput?.blur();
        this.fixInputFocused = false;
        this.focus?.focus();
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    const r = this.activeRelease();
    const list = this.filteredReleases();
    if (key === "r") this.refresh(cx, { fresh: true });
    else if (key === "t") this.tick(cx);
    else if (["1", "2", "3", "4"].includes(key)) this.setFilter(FILTERS[Number(key) - 1].id, cx);
    else if (key === "right" || key === "left" || key === "l" || key === "h" || key === "tab" || key === "backtab") {
      this.cycleFilter(key === "left" || key === "h" || key === "backtab" ? -1 : 1, cx);
    } else if (key === "j" || key === "down") this.moveSelection(1, cx);
    else if (key === "k" || key === "up") this.moveSelection(-1, cx);
    else if ((key === "g" || key === "home") && list.length) this.selectRelease(list[0], cx);
    else if (key === "end" && list.length) this.selectRelease(list[list.length - 1], cx);
    else if (key === "d" && r && DEPLOYABLE.has(r.status)) this.deployRelease(r, cx);
    else if (key === "s" && r && !isSettled(r)) this.skipRelease(r, cx);
    else if (key === "c" && r && !isSettled(r)) this.recheckRelease(r, cx);
    else if (key === "f" && r) this.spawnFix(r, cx);
    else if ((key === "i" || key === "/") && this.fixInput) this.fixInput.focus();
    else if (key === "o" && this.fixSpace(r)) run("space.select", { id: this.fixSpace(r).id });
    else if (key === "escape" && (this.pending || this.flash)) {
      this.pending = null;
      this.flash = null;
    } else return;
    cx.stop_propagation();
    cx.notify();
  }

  button(t, id, label, { tone, onClick, disabled = false, confirm = false, busyLabel = "…", confirmLabel = null } = {}) {
    const c = tone ?? t.accent;
    const armed = confirm && this.armed(id);
    const busy = this.busyAction === id;
    const text = busy ? busyLabel : armed ? confirmLabel ?? `Confirm ${label.toLowerCase()}?` : label;
    return h_flex()
      .id(`btn-${id}`)
      .flex_none()
      .h(26)
      .px(10)
      .items_center()
      .rounded(6)
      .text_size(11)
      .font_medium()
      .bg(alpha(c, armed ? 0.3 : 0.16))
      .border_1()
      .border_color(alpha(c, armed ? 0.8 : 0.45))
      .text_color(c)
      .when(!disabled && !busy, (el) => el.cursor_pointer().hover((s) => s.bg(alpha(c, 0.28))).on_click(onClick))
      .when(disabled || busy, (el) => el.opacity(0.5))
      .child(text);
  }

  chip(t, id, label, active, onClick, tone = null) {
    const c = tone ?? t.accent;
    return h_flex()
      .id(id)
      .flex_none()
      .h(24)
      .px(9)
      .items_center()
      .rounded(999)
      .text_size(11)
      .font_medium()
      .cursor_pointer()
      .bg(active ? alpha(c, 0.22) : t.raised)
      .border_1()
      .border_color(active ? c : t.border)
      .text_color(active ? c : t.muted)
      .hover((s) => s.bg(alpha(c, 0.18)))
      .on_click(onClick)
      .child(label);
  }

  render(cx) {
    const t = theme();
    const c = palette(t);
    const all = this.allReleases();
    const counts = releaseCounts(all);
    const filtered = all.filter((r) => matchesFilter(r, this.filter));
    const active = this.activeRelease();
    return v_flex()
      .id("factory-deployments")
      .when(Boolean(this.focus), (el) => el.track_focus(this.focus))
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas ?? t.background)
      .text_color(t.foreground)
      .text_size(12)
      .child(this.header(t, c, counts))
      .children(this.banners(t, c))
      .child(
        v_flex()
          .id("dep-body")
          .flex_1()
          .min_h(0)
          .overflow_y_scrollbar()
          .px(16)
          .py(14)
          .gap(12)
          .child(this.controlStrip(t, c, counts))
          .when(counts.fixing > 0, (el) => el.child(this.fixFactoriesCard(t, c, all)))
          .child(this.pipelineCard(t, c, filtered, counts, active))
          .when(Boolean(active), (el) => el.child(this.inspectorCard(t, c, active)))
          .child(this.eventsCard(t, c)),
      )
      .child(this.footer(t));
  }

  header(t, c, counts) {
    const badgeColor = counts.failed > 0 ? c.alert : counts.awaiting > 0 ? c.warn : counts.in_flight > 0 ? c.info : c.teal;
    const badgeText = counts.failed > 0 ? String(counts.failed) : counts.awaiting > 0 ? String(counts.awaiting) : "R";
    return h_flex()
      .id("dep-header")
      .flex_none()
      .min_h(48)
      .py(8)
      .px(14)
      .gap(8)
      .flex_wrap()
      .items_center()
      .justify_between()
      .bg(t.chrome ?? t.surface)
      .border_b(1)
      .border_color(t.border)
      .child(
        h_flex()
          .min_w(0)
          .flex_wrap()
          .gap(8)
          .items_center()
          .child(
            div()
              .flex_none()
              .w(28)
              .h(28)
              .rounded(8)
              .bg(alpha(badgeColor, 0.2))
              .border_1()
              .border_color(alpha(badgeColor, 0.5))
              .flex()
              .items_center()
              .justify_center()
              .text_color(badgeColor)
              .font_bold()
              .child(badgeText),
          )
          .child(
            v_flex()
              .min_w(0)
              .child(div().text_size(14).font_semibold().whitespace_nowrap().child("Factory Deployments"))
              .child(
                div()
                  .text_size(10)
                  .text_color(t.dim)
                  .truncate()
                  .child(
                    this.data
                      ? `${counts.in_flight} in flight · ${counts.failed} failed · ${counts.awaiting} awaiting · ${counts.fixing} fix lane${counts.fixing === 1 ? "" : "s"}${this.data.hq_machine ? ` · HQ ${this.data.hq_machine}` : ""}`
                      : "factory-ctl hq-snapshot",
                  ),
              ),
          ),
      )
      .child(
        h_flex()
          .min_w(0)
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(div().flex_none().text_size(11).text_color(t.dim).whitespace_nowrap().child(this.loading ? "syncing…" : this.lastOk ? `updated ${fmtAgo(this.lastOk / 1000)} ago` : ""))
          .child(this.button(t, "dep-tick", "Tick", { tone: c.info, onClick: (_e, cx2) => this.tick(cx2) }))
          .child(this.button(t, "dep-cli", "CLI Session", { tone: c.teal, onClick: () => this.openCliSession() }))
          .child(this.button(t, "dep-dec", "Decisions", { tone: c.warn, onClick: () => run("mod.open", { name: "factory-decisions" }) }))
          .child(this.button(t, "dep-hq", "Factory HQ", { tone: c.violet, onClick: () => run("mod.open", { name: "factory-hq" }) }))
          .child(this.button(t, "dep-refresh", "Refresh", { onClick: (_e, cx2) => this.refresh(cx2, { fresh: true }), disabled: this.loading })),
      );
  }

  banners(t, c) {
    const out = [];
    if (this.error) {
      out.push(
        h_flex()
          .id("dep-error")
          .mx(16)
          .mt(10)
          .px(12)
          .py(8)
          .gap(8)
          .items_center()
          .rounded(8)
          .bg(alpha(c.alert, 0.12))
          .border_1()
          .border_color(alpha(c.alert, 0.4))
          .child(dot(c.alert))
          .child(div().flex_1().min_w(0).text_color(c.alert).truncate().child(this.error)),
      );
    }
    if (this.flash && Date.now() - this.flash.at < FLASH_MS) {
      const tone = this.flash.ok ? c.ok : c.alert;
      out.push(
        h_flex()
          .id("dep-flash")
          .mx(16)
          .mt(10)
          .px(12)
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
          .child(dot(tone))
          .child(div().flex_1().min_w(0).truncate().text_color(tone).child(this.flash.text)),
      );
    }
    return out;
  }

  controlStrip(t, c, counts) {
    const cfg = this.releasesConfig();
    const fleet = this.data?.fleet ?? [];
    const toggle = (key, label, flag, enabled, onTone, confirmEnable) =>
      this.button(t, key, `${label}: ${enabled ? "ON" : "off"}`, {
        tone: enabled ? onTone : t.muted,
        confirm: confirmEnable && !enabled,
        confirmLabel: `Enable ${label.toLowerCase()}?`,
        onClick: (_e, cx2) => this.togglePolicy(cx2, { key, label, flag, enabled, confirmEnable }),
      });
    return v_flex()
      .id("dep-controls")
      .gap(8)
      .child(
        h_flex()
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(sectionLabel(t, "POLICY"))
          .child(toggle("dep-autofix", "Auto-Fix", "--auto-remediate", Boolean(cfg.auto_remediate_failures), c.ok, true))
          .child(toggle("dep-autodev", "Dev", "--dev", Boolean(cfg.auto_deploy_dev), c.teal, false))
          .child(toggle("dep-autoprod", "Prod", "--prod", Boolean(cfg.auto_deploy_prod), c.warn, true))
          .when(Boolean(cfg.bypass_risk_gates), (el) => el.child(pill("risk gates bypassed", c.alert, { size: 10 })))
          .when(fleet.length > 0, (el) =>
            el
              .child(div().w(12))
              .child(sectionLabel(t, "FLEET"))
              .children(
                fleet.map((h) => {
                  const ok = Boolean(h.ok);
                  const issues = num(h.open_alerts) + num(h.blocked_lanes);
                  const tone = !ok ? c.warn : issues > 0 ? c.alert : num(h.active_lanes) > 0 ? c.working : c.ok;
                  return pill(ok ? `${h.machine} · ${num(h.active_lanes)}L${issues ? ` · ▲${issues}` : ""}` : `${h.machine} (offline)`, tone, { size: 10 });
                }),
              ),
          ),
      )
      .child(
        h_flex()
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(sectionLabel(t, "VIEW"))
          .children(
            FILTERS.map((f, i) =>
              this.chip(
                t,
                `dep-f-${f.id}`,
                `${i + 1} · ${f.label} (${counts[f.id]})`,
                this.filter === f.id,
                (_e, cx2) => this.setFilter(f.id, cx2),
                f.id === "failed" ? c.alert : f.id === "awaiting" ? c.warn : c.info,
              ),
            ),
          )
          .when(counts.rolling > 0, (el) => el.child(pill(`● ${counts.rolling} rolling out`, c.info, { size: 10 }))),
      );
  }

  fixFactoriesCard(t, c, all) {
    const rows = all.filter((r) => r.remediation?.lane_active);
    return card(t, {
      id: "dep-fixes",
      title: `Active Persistent-Fix Factories (${rows.length})`,
      accent: c.teal,
      right: div().text_size(11).text_color(t.dim).child("Autonomous Git-backed remediation lanes"),
      body: v_flex()
        .gap(6)
        .children(
          rows.map((r) => {
            const rem = r.remediation;
            const sp = this.fixSpace(r);
            return h_flex()
              .id(`dep-rem-${r.release_id}`)
              .gap(8)
              .px(10)
              .py(7)
              .items_center()
              .rounded(8)
              .bg(t.raised)
              .cursor_pointer()
              .on_click((_e, cx2) => this.selectRelease(r, cx2))
              .child(pill(rem.auto ? "⚙ AUTO FIX" : "⚙ FIX", c.teal, { size: 10 }))
              .child(div().w(150).flex_none().font_semibold().truncate().child(r.repo_name))
              .child(pill(rem.issue_id || "bead", c.violet, { size: 10 }))
              .child(div().w(160).flex_none().text_size(11).truncate().child(rem.lane_id || ""))
              .child(pill(`${rem.lane_stage || "?"} · ${rem.lane_status || "RUN"}`, c.working, { size: 10 }))
              .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(rem.target_repo_name || rem.target_repo || ""))
              .when(Boolean(sp), (el2) => el2.child(this.button(t, `dep-rem-open-${r.release_id}`, "Open Fix Lane", { tone: c.teal, onClick: () => run("space.select", { id: sp.id }) })));
          }),
        ),
    });
  }

  pipelineCard(t, c, filtered, counts, active) {
    const shown = filtered.slice(0, PIPELINE_LIMIT);
    const emptyText =
      this.filter === "failed"
        ? "All clear — no failing deployments."
        : this.filter === "awaiting"
          ? "No releases awaiting manual deploy approval."
          : this.filter === "in_flight"
            ? `Nothing in flight — ←/→ or 4 for history (${counts.all} releases${counts.ci_only ? `, ${counts.ci_only} CI-only with no deploy target` : ""}).`
            : "No tracked releases yet — merged lanes with deploy targets appear here.";
    return card(t, {
      id: "dep-pipeline",
      title: `Deployment Pipeline (${filtered.length})`,
      accent: counts.failed > 0 ? c.alert : counts.awaiting > 0 ? c.warn : c.info,
      right: div().text_size(11).text_color(t.dim).child("Select a release to inspect stages and logs"),
      body: filtered.length
        ? v_flex()
            .gap(5)
            .children(shown.map((r) => this.releaseRow(t, c, r, active?.release_id === r.release_id)))
            .when(filtered.length > shown.length, (el) => el.child(div().py(4).text_size(11).text_color(t.dim).child(`+${filtered.length - shown.length} older releases not shown`)))
        : h_flex().gap(8).items_center().py(8).child(dot(c.ok)).child(div().text_color(t.muted).child(this.data ? emptyText : "Loading releases…")),
    });
  }

  stageBar(t, c, r, { w = 14, h = 6 } = {}) {
    const settled = isSettled(r);
    const failed = RELEASE_FAILED.has(r.status);
    return (r.stages ?? []).map((_st, i) => {
      const done = i < num(r.current_stage_idx) || r.status === "deployed";
      const cur = i === num(r.current_stage_idx) && !settled;
      return div().w(w).h(h).rounded(3).bg(done ? c.ok : cur && failed ? c.alert : cur ? c.info : t.hover);
    });
  }

  releaseRow(t, c, r, isSelected) {
    const tone = toneFor(r, c);
    const failed = RELEASE_FAILED.has(r.status);
    const ciTone = r.ci_state === "success" ? c.ok : r.ci_state === "failure" ? c.alert : c.info;
    const rem = r.remediation;
    return h_flex()
      .id(`dep-row-${r.release_id}`)
      .gap(8)
      .px(10)
      .py(8)
      .items_center()
      .rounded(8)
      .cursor_pointer()
      .bg(isSelected ? alpha(tone, 0.16) : t.raised)
      .border_1()
      .border_color(isSelected ? tone : failed ? alpha(c.alert, 0.35) : t.border)
      .hover((s) => s.bg(alpha(tone, 0.12)))
      .on_click((_e, cx2) => this.selectRelease(r, cx2))
      .child(
        v_flex()
          .w(170)
          .flex_none()
          .min_w(0)
          .child(div().font_semibold().truncate().child(r.repo_name))
          .child(div().text_size(10).text_color(t.dim).truncate().child(`${releaseLabel(r, 8)}${r.machine ? ` · ${r.machine}` : ""}`)),
      )
      .child(div().w(148).flex_none().child(pill(statusLabel(r), tone, { size: 10 })))
      .child(div().w(84).flex_none().child(pill(`ci ${r.ci_state ?? "?"}`, ciTone, { size: 10 })))
      .child(h_flex().w(72).flex_none().gap(3).children(this.stageBar(t, c, r)))
      .when(r.status === "await_deploy_approval" && (r.stage_hold || r.auto_deploy_reason), (el) =>
        el.child(pill(r.stage_hold || r.auto_deploy_reason === "stage_on_hold" ? "HOLD" : words(r.auto_deploy_reason), c.warn, { size: 10 })),
      )
      .when(Boolean(r.approval_stalled), (el) => el.child(pill("⏱ stalled", c.alert, { size: 10 })))
      .when(Boolean(rem), (el) => el.child(pill(rem.lane_active ? `⚙ FIX ${rem.issue_id || ""}` : `fix ${rem.issue_id || ""}`, rem.lane_active ? c.teal : t.muted, { size: 10 })))
      .child(div().flex_1().min_w(0).text_size(11).text_color(failed ? c.alert : t.muted).truncate().child(r.error_summary || r.rollout_detail || ""))
      .child(div().w(36).flex_none().text_right().text_size(10).text_color(t.dim).child(fmtAgo(r.updated_at || r.created_at)));
  }

  inspectorActions(t, c, r) {
    const settled = isSettled(r);
    return h_flex()
      .gap(6)
      .items_center()
      .when(DEPLOYABLE.has(r.status), (el) =>
        el.child(
          this.button(t, `deploy-${r.release_id}`, r.status === "deploy_failed" ? "Retry Deploy" : "Deploy", {
            tone: c.ok,
            confirm: true,
            busyLabel: "Deploying…",
            onClick: (_e, cx2) => this.deployRelease(r, cx2),
          }),
        ),
      )
      .when(!settled, (el) =>
        el
          .child(this.button(t, `recheck-${r.release_id}`, "Recheck", { tone: c.info, busyLabel: "Rechecking…", onClick: (_e, cx2) => this.recheckRelease(r, cx2) }))
          .child(this.button(t, `skip-${r.release_id}`, "Skip", { tone: c.warn, confirm: true, onClick: (_e, cx2) => this.skipRelease(r, cx2) })),
      );
  }

  inspectorCard(t, c, r) {
    const tone = toneFor(r, c);
    const failed = RELEASE_FAILED.has(r.status);
    const settled = isSettled(r);
    const checks = Object.entries(r.ci_checks ?? {});
    const logLines = String(r.deploy_log_tail ?? "")
      .split("\n")
      .filter((ln) => ln.trim().length > 0)
      .slice(-LOG_LINES);
    return card(t, {
      id: "dep-inspector",
      title: `Inspector · ${r.repo_name} ${releaseLabel(r)}`,
      accent: tone,
      right: this.inspectorActions(t, c, r),
      body: v_flex()
        .gap(10)
        .child(
          h_flex()
            .flex_wrap()
            .gap(6)
            .items_center()
            .child(pill(r.release_id, tone))
            .child(pill(statusLabel(r), tone))
            .child(pill(`${r.base_branch || "main"} @ ${String(r.commit_sha ?? "").slice(0, 12)}`, t.muted))
            .child(pill(`mode: ${r.deploy_mode || "?"}`, c.info))
            .when(Boolean(r.issue_id), (el) => el.child(pill(`bead ${r.issue_id}`, c.violet)))
            .when(Boolean(r.machine), (el) => el.child(pill(`host: ${r.machine}`, c.violet)))
            .when(Boolean(r.auto_deploy_reason), (el) => el.child(pill(words(r.auto_deploy_reason), r.auto_deploy_eligible ? c.ok : c.warn)))
            .when(Boolean(r.approval_stalled), (el) => {
              const waitMin = Math.max(1, Math.round(Number(r.approval_wait_seconds || 0) / 60));
              return el.child(pill(`⏱ stalled ${waitMin}m`, c.warn));
            }),
        )
        .when(Boolean(r.error_summary || r.rollout_detail || r.rollback_cmd || r.pr_url || r.kube_pr_url), (el) =>
          el.child(
            v_flex()
              .p(10)
              .gap(4)
              .rounded(8)
              .bg(t.raised)
              .border_1()
              .border_color(failed ? alpha(c.alert, 0.45) : t.border)
              .when(Boolean(r.error_summary), (e2) => e2.child(div().text_size(12).font_medium().text_color(c.alert).child(`Error: ${r.error_summary}`)))
              .when(Boolean(r.rollout_detail) && r.rollout_detail !== r.error_summary, (e2) => e2.child(div().text_size(11).text_color(t.foreground).child(`Detail: ${r.rollout_detail}`)))
              .when(Boolean(r.pr_url), (e2) => e2.child(div().text_size(11).text_color(t.dim).child(`App PR: ${r.pr_url}`)))
              .when(Boolean(r.kube_pr_url), (e2) => e2.child(div().text_size(11).text_color(t.dim).child(`Kube PR: ${r.kube_pr_url}`)))
              .when(Boolean(r.rollback_cmd), (e2) => e2.child(div().text_size(11).text_color(c.warn).child(`Rollback: ${r.rollback_cmd}`))),
          ),
        )
        .when(checks.length > 0 || (r.failed_checks ?? []).length > 0 || (r.risk_flags ?? []).length > 0, (el) =>
          el.child(
            h_flex()
              .flex_wrap()
              .gap(6)
              .children(checks.map(([k, v]) => pill(`${k}: ${v}`, v === "success" ? c.ok : v === "failure" || v === "error" ? c.alert : c.info, { size: 10 })))
              .children((r.failed_checks ?? []).map((fc) => pill(`✗ ${fc}`, c.alert, { size: 10 })))
              .children((r.risk_flags ?? []).map((rf) => pill(`◌ risk: ${rf}`, c.warn, { size: 10 }))),
          ),
        )
        .when((r.stages ?? []).length > 0, (el) => el.child(this.stagesList(t, c, r, settled)))
        .when(logLines.length > 0, (el) =>
          el.child(
            v_flex()
              .gap(4)
              .child(sectionLabel(t, "DEPLOY LOG TAIL"))
              .child(
                v_flex()
                  .id("dep-log")
                  .p(10)
                  .gap(2)
                  .rounded(8)
                  .bg(t.background)
                  .border_1()
                  .border_color(t.border)
                  .children(logLines.map((ln) => div().text_size(11).text_color(/error|fail|crashloop|backoff/i.test(ln) ? c.alert : t.muted).child(ln))),
              ),
          ),
        )
        .child(this.fixPanel(t, c, r)),
    });
  }

  stagesList(t, c, r, settled) {
    return v_flex()
      .gap(4)
      .child(sectionLabel(t, "DEPLOY STAGES"))
      .children(
        r.stages.map((st, i) => {
          const done = i < num(r.current_stage_idx) || r.status === "deployed";
          const cur = i === num(r.current_stage_idx) && !settled;
          const failedHere = cur && (r.status === "deploy_failed" || r.status === "rollout_failed");
          const stTone = done ? c.ok : failedHere ? c.alert : cur ? c.info : t.dim;
          const also = (st.also_verify ?? []).map((v) => `${v.cluster}/${v.namespace}`).join(", ");
          const stageName = st.name ?? `stage ${i + 1}`;
          const stageDetail = `${st.overlay ?? ""} · ${(st.images ?? []).join(", ")}${also ? ` · verify ${also}` : ""}`;
          return h_flex()
            .gap(8)
            .px(8)
            .py(5)
            .rounded(6)
            .bg(t.raised)
            .items_center()
            .child(div().w(14).flex_none().font_bold().text_color(stTone).child(done ? "✓" : failedHere ? "✗" : cur ? "●" : "·"))
            .child(div().w(124).flex_none().font_medium().truncate().tooltip(String(stageName)).child(stageName))
            .child(pill(`${st.cluster ?? "?"}/${st.namespace ?? "?"}`, stTone, { size: 10 }))
            .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().tooltip(stageDetail).child(stageDetail))
            .when(Boolean(st.hold), (e2) => e2.child(pill("HOLD", c.warn, { size: 10 })))
            .when(!st.hold && Boolean(st.auto_deploy), (e2) => e2.child(pill("auto", c.teal, { size: 10 })));
        }),
      );
  }

  fixPanel(t, c, r) {
    const rem = r.remediation;
    const running = Boolean(rem?.lane_active);
    const sp = this.fixSpace(r);
    const failed = RELEASE_FAILED.has(r.status);
    return v_flex()
      .id("dep-fix-panel")
      .p(10)
      .gap(8)
      .rounded(8)
      .bg(t.raised)
      .border_1()
      .border_color(running ? alpha(c.teal, 0.5) : failed ? alpha(c.violet, 0.5) : t.border)
      .child(
        h_flex()
          .flex_wrap()
          .items_center()
          .gap(8)
          .child(div().text_size(12).font_semibold().text_color(c.violet).child("Persistent-Fix Factory"))
          .when(Boolean(rem), (el) =>
            el
              .child(pill(running ? "⚙ FIX RUNNING" : `FIX ${String(rem.lane_status || "RECORDED").toUpperCase()}`, running ? c.teal : c.violet, { size: 10 }))
              .child(pill(rem.issue_id || "bead", c.violet, { size: 10 }))
              .child(div().min_w(0).text_size(11).text_color(t.muted).truncate().child(`${rem.lane_id || ""} · ${rem.target_repo_name || rem.target_repo || ""} · ${rem.auto ? "auto" : "manual"} · attempts ${rem.attempts || 1}`)),
          )
          .child(div().flex_1())
          .when(Boolean(sp), (el) => el.child(this.button(t, `open-fix-${r.release_id}`, "Open Fix Lane", { tone: c.teal, onClick: () => run("space.select", { id: sp.id }) }))),
      )
      .when(!running, (el) =>
        el.child(div().text_size(10).text_color(t.dim).child("Creates a new P1 bead and spawns an autonomous lane that examines logs/cluster and delivers a Git-backed fix.")),
      )
      .child(
        h_flex()
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(sectionLabel(t, "TARGET REPO"))
          .children(
            FIX_TARGETS.map((ft) =>
              this.chip(
                t,
                `dep-tgt-${ft.id}`,
                ft.label,
                this.fixTarget === ft.id,
                (_e, cx2) => {
                  this.fixTarget = ft.id;
                  cx2.notify();
                },
                c.violet,
              ),
            ),
          ),
      )
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .child(
            this.fixInput
              ? Input.new(this.fixInput)
                  .flex_1()
                  .min_w(0)
                  .h(32)
                  .px(10)
                  .rounded(8)
                  .border_1()
                  .border_color(this.fixInputFocused ? t.accent : t.border)
                  .bg(t.background)
                  .text_size(12)
                  .text_color(t.foreground)
              : div().flex_1().min_w(0).h(32).px(10).rounded(8).border_1().border_color(t.border).bg(t.background).flex().items_center().text_color(t.dim).child(this.fixNote || "Optional hint for the fix factory…"),
          )
          .child(
            running
              ? this.button(t, `fixforce-${r.release_id}`, "Force Fresh Fix", {
                  tone: c.alert,
                  confirm: true,
                  confirmLabel: "Spawn duplicate fix lane?",
                  busyLabel: "Spawning…",
                  disabled: Boolean(this.busyAction),
                  onClick: (_e, cx2) => this.spawnFix(r, cx2, { force: true }),
                })
              : this.button(t, `fix-${r.release_id}`, rem ? "Spawn New Fix Lane" : "Spawn Fix Lane (+ New Bead)", {
                  tone: c.ok,
                  confirm: true,
                  busyLabel: "Spawning…",
                  disabled: Boolean(this.busyAction),
                  onClick: (_e, cx2) => this.spawnFix(r, cx2),
                }),
          ),
      );
  }

  eventsCard(t, c) {
    const events = this.recentEvents();
    return card(t, {
      id: "dep-events",
      title: `Recent Deployment & Remediation Events (${events.length})`,
      accent: c.violet,
      body: events.length
        ? v_flex()
            .gap(5)
            .children(
              events.slice(0, EVENTS_LIMIT).map((ev, idx) => {
                const kind = String(ev.kind ?? "");
                const tone = kind.includes("fail") ? c.alert : kind.includes("remediation") || kind.includes("recover") ? c.ok : c.info;
                return h_flex()
                  .id(`dep-ev-${idx}`)
                  .gap(8)
                  .items_center()
                  .px(8)
                  .py(6)
                  .rounded(6)
                  .bg(t.raised)
                  .child(div().w(40).flex_none().text_size(10).text_color(t.dim).child(fmtAgo(ev.created_at)))
                  .child(pill(words(kind.replace(/^release_/, "")), tone, { size: 10 }))
                  .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(String(ev.text || ev.summary || ev.lane_id || kind).replace(/^release /, "")));
              }),
            )
        : div().py(6).text_size(12).text_color(t.dim).child("No recent deployment events recorded."),
    });
  }

  footer(t) {
    return h_flex()
      .id("dep-footer")
      .flex_none()
      .min_h(26)
      .px(14)
      .py(4)
      .gap(10)
      .flex_wrap()
      .items_center()
      .bg(t.chrome ?? t.surface)
      .border_t(1)
      .border_color(t.border)
      .child(div().flex_none().text_size(11).font_semibold().text_color(t.accent).child("Deployments"))
      .children(
        KEY_HINTS.map(([k, label]) =>
          h_flex()
            .flex_none()
            .gap(5)
            .items_center()
            .child(div().px(5).rounded(4).bg(alpha(t.dim, 0.18)).text_size(10).font_semibold().text_color(t.foreground).child(k))
            .child(div().text_size(10).text_color(t.dim).whitespace_nowrap().child(label)),
        ),
      );
  }
}
