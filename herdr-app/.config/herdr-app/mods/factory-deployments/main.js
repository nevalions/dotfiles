import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import { exec, home, props, theme, run, spaces, checking, window, nextCommand, notify } from "herdr";

const RELEASE_SETTLED = new Set(["deployed", "skipped"]);
const RELEASE_FAILED = new Set(["ci_failed", "deploy_failed", "rollout_failed"]);
const DEFAULT_INTERVAL_MS = 10000;
const CONFIRM_MS = 5000;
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
  const base =
    color.length === 9
      ? color.slice(0, 7)
      : color.length === 4
        ? `#${color[1]}${color[1]}${color[2]}${color[2]}${color[3]}${color[3]}`
        : color;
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

function card(t, { title, right, body, accent } = {}) {
  return v_flex()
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

function releaseTone(status, c) {
  if (RELEASE_FAILED.has(status)) return c.alert;
  if (status === "await_deploy_approval") return c.warn;
  if (status === "deployed") return c.ok;
  if (status === "skipped") return c.idle;
  return c.info;
}

function releaseUrgency(status) {
  if (RELEASE_FAILED.has(status)) return 0;
  if (status === "await_deploy_approval") return 1;
  if (status === "deploying" || status === "verifying_rollout" || status === "watching_autodeploy") return 2;
  if (status === "post_merge_ci" || status === "ci_green") return 3;
  if (status === "deployed") return 4;
  return 5;
}

function stripMachinePrefix(id, machine) {
  const s = String(id ?? "");
  if (machine && s.startsWith(`${machine}:`)) return s.slice(machine.length + 1);
  return s;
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
    this.filter = p0.filter ?? "in_flight";
    this.selectedReleaseId = p0.release_id ?? null;
    this.fixTarget = "auto";
    this.fixNote = "";
    this.fixInputFocused = false;
    this.fixInput = null;
    this.focus = cx.focus_handle();
    if (checking()) return;
    if (typeof InputState?.new === "function") {
      this.fixInput = InputState.new({ placeholder: "Optional hint for the fix factory (e.g., check probe timeout, image tag, or env var)…" });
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
      this.fixInput.on("submit", (_e, cx) => {
        const cur = this.activeRelease();
        if (cur) this.spawnFix(cur, cx);
      });
    }
    const every = Math.max(5000, num(p0.interval_ms, DEFAULT_INTERVAL_MS));
    cx.timer.every(every, (cx) => {
      if (window()?.visible === false) return;
      this.refresh(cx);
    });
    this.refresh(cx);
    cx.spawn(async (cx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") this.focus.focus();
        else if (cmd === "refresh") this.refresh(cx, { fresh: true });
        cx.notify();
      }
    });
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

  refresh(cx, { fresh = false } = {}) {
    if (this.loading) return;
    this.loading = true;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const args = ["hq-snapshot", "--no-beads", "--no-stats", "--no-skills", "--no-sync-tokens", "--active-only"];
        args.push(fresh ? "--fresh" : "--cached");
        const r = await exec(this.command(), args, {
          on: this.machine(),
          timeout: 30000,
        });
        if (r.code !== 0) throw new Error(String(r.stderr || r.stdout || `exit ${r.code}`).trim().split("\n").slice(-2).join(" "));
        const parsed = JSON.parse(r.stdout);
        if (!parsed || typeof parsed !== "object") throw new Error("hq-snapshot returned no object");
        this.data = parsed;
        this.error = null;
        this.lastOk = Date.now();
      } catch (e) {
        this.error = String(e?.message ?? e);
      } finally {
        this.loading = false;
        cx.notify();
      }
    });
  }

  allReleases() {
    const rels = Array.isArray(this.data?.releases) ? [...this.data.releases] : [];
    rels.sort((a, b) => releaseUrgency(a.status) - releaseUrgency(b.status) || num(b.updated_at || b.created_at) - num(a.updated_at || a.created_at));
    return rels;
  }

  filteredReleases() {
    const all = this.allReleases();
    if (this.filter === "failed") return all.filter((r) => RELEASE_FAILED.has(r.status));
    if (this.filter === "awaiting") return all.filter((r) => r.status === "await_deploy_approval");
    if (this.filter === "all") return all;
    return all.filter((r) => !RELEASE_SETTLED.has(r.status));
  }

  activeRelease() {
    const list = this.filteredReleases();
    if (!list.length) {
      const all = this.allReleases();
      if (this.selectedReleaseId) {
        const hit = all.find((r) => r.release_id === this.selectedReleaseId);
        if (hit) return hit;
      }
      return null;
    }
    if (this.selectedReleaseId) {
      const hit = list.find((r) => r.release_id === this.selectedReleaseId);
      if (hit) return hit;
    }
    return list[0];
  }

  releasesConfig() {
    return this.data?.deployments?.config ?? this.data?.config?.releases ?? {
      auto_deploy_dev: false,
      auto_deploy_prod: false,
      bypass_risk_gates: false,
      auto_remediate_failures: false,
    };
  }

  recentEvents() {
    if (Array.isArray(this.data?.deployments?.recent_events)) return this.data.deployments.recent_events;
    return (this.data?.events ?? []).filter((ev) => String(ev?.kind ?? "").startsWith("release_"));
  }

  findSpaceForWorkspace(workspaceId, machine = "") {
    if (!workspaceId) return null;
    const all = spaces();
    const rawWid = workspaceId.includes(":") ? workspaceId.split(":").slice(1).join(":") : workspaceId;
    const mach = machine || (workspaceId.includes(":") ? workspaceId.split(":", 1)[0] : null);
    return (
      all.find(
        (s) =>
          s.id === workspaceId ||
          s.id === rawWid ||
          (mach && s.id === `${mach}/${rawWid}`) ||
          s.id.endsWith(`/${rawWid}`),
      ) ?? null
    );
  }

  findSpaceForLane(laneId, workspaceId = null, machine = "") {
    if (workspaceId) {
      const hit = this.findSpaceForWorkspace(workspaceId, machine);
      if (hit) return hit;
    }
    if (!laneId) return null;
    const lane = (this.data?.lanes ?? []).find((l) => l.lane_id === laneId || stripMachinePrefix(l.lane_id, l.machine) === laneId);
    if (lane?.workspace_id) return this.findSpaceForWorkspace(lane.workspace_id, lane.machine || machine);
    return null;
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

  runAction(key, label, args, cx, { confirm = false, timeout = 90000, onSuccess = null } = {}) {
    if (this.busyAction) return;
    if (confirm) {
      const now = Date.now();
      if (!this.pending || this.pending.key !== key || now - this.pending.at > CONFIRM_MS) {
        this.pending = { key, at: now };
        cx.notify();
        return;
      }
      this.pending = null;
    }
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout });
        const ok = r.code === 0;
        let detail = String(ok ? r.stdout : r.stderr || r.stdout).trim();
        let parsed = null;
        if (ok) {
          try {
            parsed = JSON.parse(r.stdout);
          } catch {}
          if (onSuccess) {
            const custom = onSuccess(parsed);
            if (custom) detail = custom;
          } else if (parsed && typeof parsed === "object") {
            detail = parsed.status || parsed.action || detail.split("\n").slice(-1)[0] || "ok";
          } else {
            detail = detail.split("\n").slice(-1)[0] ?? "";
          }
        } else {
          detail = detail.split("\n").slice(-1)[0] ?? `exit ${r.code}`;
        }
        this.flash = { ok, text: `${label}: ${ok ? "done" : "failed"}${detail ? ` · ${clip(detail, 140)}` : ""}`, at: Date.now() };
        notify({ title: `Factory Deployments · ${label}`, body: clip(detail, 200) || undefined, level: ok ? "success" : "error" });
      } catch (e) {
        this.flash = { ok: false, text: `${label}: ${String(e?.message ?? e)}`, at: Date.now() };
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
    });
  }

  spawnFix(rel, cx, { force = false } = {}) {
    if (!rel || this.busyAction) return;
    const note = String(this.fixInput ? this.fixInput.value() : this.fixNote ?? "").trim();
    const sub = ["release", "fix", rel.release_id, "--target", this.fixTarget || "auto", "--no-focus", "--json"];
    if (note) sub.push("--note", note);
    if (force || Boolean(rel.remediation)) sub.push("--force");
    const args = this.hqActionArgs(sub);
    this.runAction(`fix-${rel.release_id}`, `Fix ${rel.repo_name}`, args, cx, {
      timeout: 120000,
      onSuccess: (parsed) => {
        this.fixNote = "";
        this.fixInput?.set_value("");
        if (!parsed) return "";
        if (parsed.action === "spawned") {
          return `spawned bead ${parsed.issue_id || "?"} -> lane ${parsed.lane_id || "?"} (${parsed.target_repo_name || parsed.target_kind || ""})`;
        }
        return `${parsed.action || "ok"} · bead ${parsed.issue_id || "?"} (${parsed.lane_id || ""})`;
      },
    });
  }

  button(t, id, label, { tone, onClick, disabled = false, confirm = false } = {}) {
    const c = tone ?? t.accent;
    const armed = confirm && this.pending?.key === id && Date.now() - this.pending.at <= CONFIRM_MS;
    const busy = this.busyAction === id;
    const text = busy ? "…" : armed ? `Confirm ${label.toLowerCase()}?` : label;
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
      .when(!disabled && !busy, (el) =>
        el
          .cursor_pointer()
          .hover((s) => s.bg(alpha(c, 0.28)))
          .on_click(onClick),
      )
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

  onKey(e, cx) {
    const key = String(e?.key ?? "");
    if (this.fixInputFocused) {
      if (key === "escape") {
        this.fixInput?.blur();
        this.fixInputFocused = false;
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    if (key === "r") {
      this.refresh(cx, { fresh: true });
      cx.stop_propagation();
    } else if (key === "t") {
      this.runAction("dep-tick", "Release tick", this.hqActionArgs(["release", "tick"]), cx);
      cx.stop_propagation();
    } else if (["1", "2", "3", "4"].includes(key)) {
      this.filter = FILTERS[Number(key) - 1].id;
      cx.stop_propagation();
      cx.notify();
    }
  }

  render(cx) {
    const t = theme();
    const c = palette(t);
    const d = this.data;
    const all = this.allReleases();
    const filtered = this.filteredReleases();
    const active = this.activeRelease();
    const cfg = this.releasesConfig();
    const fleet = d?.fleet ?? [];
    const events = this.recentEvents();

    const inFlightN = all.filter((r) => !RELEASE_SETTLED.has(r.status)).length;
    const failedN = all.filter((r) => RELEASE_FAILED.has(r.status)).length;
    const awaitN = all.filter((r) => r.status === "await_deploy_approval").length;
    const activeRemediations = all.filter((r) => r.remediation?.lane_active);
    const badgeColor = failedN > 0 ? c.alert : awaitN > 0 ? c.warn : inFlightN > 0 ? c.info : c.teal;

    const byStatus = {};
    for (const r of all) byStatus[r.status] = (byStatus[r.status] ?? 0) + 1;

    const filterCounts = {
      in_flight: inFlightN,
      failed: failedN,
      awaiting: awaitN,
      all: all.length,
    };

    return v_flex()
      .id("factory-deployments")
      .track_focus(this.focus)
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas ?? t.background)
      .text_color(t.foreground)
      .text_size(12)
      .child(
        h_flex()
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
              .child("R"),
          )
          .child(
            v_flex()
              .child(div().text_size(14).font_semibold().child("Factory Deployments"))
              .child(
                div()
                  .text_size(10)
                  .text_color(t.dim)
                  .child(
                    d
                      ? `${inFlightN} in flight · ${failedN} failed · ${awaitN} awaiting · ${activeRemediations.length} fix lane${activeRemediations.length === 1 ? "" : "s"}`
                      : "factory-ctl hq-snapshot",
                  ),
              ),
          )
          .child(
            this.button(t, "dep-autofix", `Auto-Fix: ${cfg.auto_remediate_failures ? "ON" : "off"}`, {
              tone: cfg.auto_remediate_failures ? c.ok : t.muted,
              onClick: (_e, cx2) =>
                this.runAction(
                  "dep-autofix",
                  `Auto-Fix ${cfg.auto_remediate_failures ? "OFF" : "ON"}`,
                  this.hqActionArgs(["config", "releases", "--auto-remediate", cfg.auto_remediate_failures ? "false" : "true", "--json"]),
                  cx2,
                ),
            }),
          )
          .child(
            this.button(t, "dep-autodev", `Dev: ${cfg.auto_deploy_dev ? "ON" : "off"}`, {
              tone: cfg.auto_deploy_dev ? c.teal : t.muted,
              onClick: (_e, cx2) =>
                this.runAction(
                  "dep-autodev",
                  `Auto-deploy Dev ${cfg.auto_deploy_dev ? "OFF" : "ON"}`,
                  this.hqActionArgs(["config", "releases", "--dev", cfg.auto_deploy_dev ? "false" : "true", "--json"]),
                  cx2,
                ),
            }),
          )
          .child(
            this.button(t, "dep-autoprod", `Prod: ${cfg.auto_deploy_prod ? "ON" : "off"}`, {
              tone: cfg.auto_deploy_prod ? c.warn : t.muted,
              onClick: (_e, cx2) =>
                this.runAction(
                  "dep-autoprod",
                  `Auto-deploy Prod ${cfg.auto_deploy_prod ? "OFF" : "ON"}`,
                  this.hqActionArgs(["config", "releases", "--prod", cfg.auto_deploy_prod ? "false" : "true", "--json"]),
                  cx2,
                ),
            }),
          )
          .child(div().flex_1())
          .child(div().text_size(11).text_color(t.dim).child(this.loading ? "syncing…" : this.lastOk ? `updated ${fmtAgo(this.lastOk / 1000)} ago` : ""))
          .child(this.button(t, "dep-tick", "Tick", { tone: c.info, onClick: (_e, cx2) => this.runAction("dep-tick", "Release tick", this.hqActionArgs(["release", "tick"]), cx2) }))
          .child(this.button(t, "dep-cli", "CLI Session", { tone: c.teal, onClick: () => this.openCliSession() }))
          .child(this.button(t, "dep-dec", "Decisions", { tone: c.warn, onClick: () => run("mod.open", { name: "factory-decisions" }) }))
          .child(this.button(t, "dep-hq", "Factory HQ", { tone: c.violet, onClick: () => run("mod.open", { name: "factory-hq" }) }))
          .child(this.button(t, "dep-refresh", "Refresh", { onClick: (_e, cx2) => this.refresh(cx2, { fresh: true }), disabled: this.loading })),
      )
      .when(Boolean(this.error), (el) =>
        el.child(
          h_flex().mx(16).mt(10).px(12).py(8).gap(8).items_center().rounded(8).bg(alpha(c.alert, 0.12)).border_1().border_color(alpha(c.alert, 0.4))
            .child(dot(c.alert))
            .child(div().flex_1().min_w(0).text_color(c.alert).truncate().child(this.error)),
        ),
      )
      .when(Boolean(this.flash) && Date.now() - (this.flash?.at ?? 0) < 20000, (el) =>
        el.child(
          h_flex().id("dep-flash").mx(16).mt(10).px(12).py(6).gap(8).items_center().rounded(8)
            .bg(alpha(this.flash.ok ? c.ok : c.alert, 0.12)).cursor_pointer()
            .on_click((_e, cx2) => { this.flash = null; cx2.notify(); })
            .child(dot(this.flash.ok ? c.ok : c.alert))
            .child(div().flex_1().min_w(0).truncate().text_color(this.flash.ok ? c.ok : c.alert).child(this.flash.text)),
        ),
      )
      .child(
        v_flex()
          .id("dep-body")
          .flex_1()
          .min_h(0)
          .overflow_y_scrollbar()
          .px(16)
          .py(14)
          .gap(12)
          .when(fleet.length > 0, (el) =>
            el.child(
              h_flex()
                .flex_wrap()
                .gap(6)
                .items_center()
                .child(div().text_size(10).font_semibold().text_color(t.dim).child("FLEET"))
                .children(
                  fleet.map((h) => {
                    const ok = Boolean(h.ok);
                    const tone = !ok ? c.warn : num(h.active_lanes) > 0 ? c.working : c.ok;
                    return pill(ok ? `${h.machine} · ${num(h.active_lanes)}L` : `${h.machine} (offline)`, tone, { size: 10 });
                  }),
                ),
            ),
          )
          .child(
            h_flex()
              .flex_wrap()
              .gap(6)
              .items_center()
              .children(
                FILTERS.map((f) =>
                  this.chip(
                    t,
                    `dep-f-${f.id}`,
                    `${f.label} (${filterCounts[f.id]})`,
                    this.filter === f.id,
                    (_e, cx2) => {
                      this.filter = f.id;
                      cx2.notify();
                    },
                    f.id === "failed" ? c.alert : f.id === "awaiting" ? c.warn : c.info,
                  ),
                ),
              )
              .child(div().flex_1())
              .children(
                Object.entries(byStatus).map(([st, count]) => pill(`${words(st)} ${count}`, releaseTone(st, c), { size: 10 })),
              ),
          )
          .when(activeRemediations.length > 0, (el) =>
            el.child(
              card(t, {
                title: `Active Persistent-Fix Factories (${activeRemediations.length})`,
                accent: c.teal,
                right: div().text_size(11).text_color(t.dim).child("Autonomous Git-backed remediation lanes"),
                body: v_flex().gap(6).children(
                  activeRemediations.map((r) => {
                    const rem = r.remediation;
                    const sp = this.findSpaceForLane(rem.lane_id, rem.workspace_id, rem.machine || r.machine);
                    return h_flex()
                      .id(`dep-rem-${r.release_id}`)
                      .gap(8)
                      .px(10)
                      .py(7)
                      .items_center()
                      .rounded(8)
                      .bg(t.raised)
                      .child(pill(rem.auto ? "⚙ AUTO FIX" : "⚙ FIX", c.teal, { size: 10 }))
                      .child(div().w(150).flex_none().font_semibold().truncate().child(r.repo_name))
                      .child(pill(rem.issue_id || "bead", c.violet, { size: 10 }))
                      .child(div().w(160).flex_none().text_size(11).truncate().child(rem.lane_id || ""))
                      .child(pill(`${rem.lane_stage || "?"} · ${rem.lane_status || "RUN"}`, c.working, { size: 10 }))
                      .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(rem.target_repo_name || rem.target_repo || ""))
                      .when(Boolean(sp), (el2) =>
                        el2.child(this.button(t, `dep-rem-open-${r.release_id}`, "Open Fix Lane", { tone: c.teal, onClick: () => run("space.select", { id: sp.id }) })),
                      );
                  }),
                ),
              }),
            ),
          )
          .child(
            card(t, {
              title: `Deployment Pipeline (${filtered.length})`,
              accent: failedN > 0 ? c.alert : awaitN > 0 ? c.warn : c.info,
              right: div().text_size(11).text_color(t.dim).child("Click any release to inspect stages, logs, and spawn a persistent-fix factory"),
              body: filtered.length
                ? v_flex().gap(5).children(filtered.map((r) => this.releaseRow(t, c, r, active?.release_id === r.release_id, cx)))
                : h_flex()
                    .gap(8)
                    .items_center()
                    .py(8)
                    .child(dot(c.ok))
                    .child(
                      div()
                        .text_color(t.muted)
                        .child(
                          this.filter === "failed"
                            ? "All clear — no failing deployments."
                            : this.filter === "awaiting"
                              ? "No releases awaiting manual deploy approval."
                              : "No releases match this filter — switch to All to view history.",
                        ),
                    ),
            }),
          )
          .when(Boolean(active), (el) => el.child(this.inspectorCard(t, c, active, cx)))
          .child(
            card(t, {
              title: `Recent Deployment & Remediation Events (${events.length})`,
              accent: c.violet,
              body: events.length
                ? v_flex().gap(5).children(
                    events.slice(0, 10).map((ev, idx) => {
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
                        .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(ev.summary || ev.lane_id || kind));
                    }),
                  )
                : div().py(6).text_size(12).text_color(t.dim).child("No recent deployment events recorded."),
            }),
          ),
      );
  }

  releaseRow(t, c, r, isSelected, cx) {
    const tone = releaseTone(r.status, c);
    const label = r.tag || String(r.commit_sha ?? "").slice(0, 8);
    const settled = RELEASE_SETTLED.has(r.status);
    const failed = RELEASE_FAILED.has(r.status);
    const awaiting = r.status === "await_deploy_approval";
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
      .on_click((_e, cx2) => {
        this.selectedReleaseId = r.release_id;
        cx2.notify();
      })
      .child(
        v_flex()
          .w(170)
          .flex_none()
          .min_w(0)
          .child(div().font_semibold().truncate().child(r.repo_name))
          .child(div().text_size(10).text_color(t.dim).truncate().child(`${label}${r.machine ? ` · ${r.machine}` : ""}`)),
      )
      .child(div().w(148).flex_none().child(pill(words(r.status), tone, { size: 10 })))
      .child(div().w(84).flex_none().child(pill(`ci ${r.ci_state ?? "?"}`, ciTone, { size: 10 })))
      .child(
        h_flex()
          .w(72)
          .flex_none()
          .gap(3)
          .children(
            (r.stages ?? []).map((_st, i) => {
              const done = i < num(r.current_stage_idx) || r.status === "deployed";
              const cur = i === num(r.current_stage_idx) && !settled;
              const col = done ? c.ok : cur && failed ? c.alert : cur ? c.info : t.hover;
              return div().w(14).h(6).rounded(3).bg(col);
            }),
          ),
      )
      .when(Boolean(rem), (el) =>
        el.child(pill(rem.lane_active ? `⚙ FIX ${rem.issue_id || ""}` : `fix ${rem.issue_id || ""}`, rem.lane_active ? c.teal : t.muted, { size: 10 })),
      )
      .child(div().flex_1().min_w(0).text_size(11).text_color(failed ? c.alert : t.muted).truncate().child(r.error_summary || r.rollout_detail || ""))
      .child(div().w(36).flex_none().text_right().text_size(10).text_color(t.dim).child(fmtAgo(r.updated_at || r.created_at)))
      .when(awaiting || r.status === "deploy_failed", (el) =>
        el.child(
          this.button(t, `dep-deploy-${r.release_id}`, r.status === "deploy_failed" ? "Retry" : "Deploy", {
            tone: c.ok,
            confirm: true,
            onClick: (e, cx2) => {
              cx2.stop_propagation();
              this.runAction(
                `dep-deploy-${r.release_id}`,
                `Deploy ${r.repo_name}`,
                this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "deploy", id]),
                cx2,
                { confirm: true },
              );
            },
          }),
        ),
      )
      .when(failed, (el) =>
        el.child(
          this.button(t, `dep-fixbtn-${r.release_id}`, "Fix", {
            tone: c.violet,
            onClick: (_e, cx2) => {
              cx2.stop_propagation();
              this.selectedReleaseId = r.release_id;
              this.spawnFix(r, cx2);
            },
          }),
        ),
      );
  }

  inspectorCard(t, c, r, cx) {
    const tone = releaseTone(r.status, c);
    const label = r.tag || String(r.commit_sha ?? "").slice(0, 10);
    const settled = RELEASE_SETTLED.has(r.status);
    const failed = RELEASE_FAILED.has(r.status);
    const awaiting = r.status === "await_deploy_approval";
    const checks = Object.entries(r.ci_checks ?? {});
    const rem = r.remediation;
    const remSpace = rem ? this.findSpaceForLane(rem.lane_id, rem.workspace_id, rem.machine || r.machine) : null;
    const logLines = String(r.deploy_log_tail ?? "")
      .split("\n")
      .filter((ln) => ln.trim().length > 0)
      .slice(-14);
    const fixBusy = this.busyAction === `fix-${r.release_id}`;

    return card(t, {
      title: `Inspector · ${r.repo_name} ${label}`,
      accent: tone,
      right: h_flex()
        .gap(6)
        .items_center()
        .when(awaiting || r.status === "deploy_failed", (el) =>
          el.child(
            this.button(t, `insp-deploy-${r.release_id}`, r.status === "deploy_failed" ? "Retry Deploy" : "Deploy", {
              tone: c.ok,
              confirm: true,
              onClick: (_e, cx2) =>
                this.runAction(
                  `insp-deploy-${r.release_id}`,
                  `Deploy ${r.repo_name}`,
                  this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "deploy", id]),
                  cx2,
                  { confirm: true },
                ),
            }),
          ),
        )
        .when(!settled, (el) =>
          el
            .child(
              this.button(t, `insp-recheck-${r.release_id}`, "Recheck", {
                tone: c.info,
                onClick: (_e, cx2) =>
                  this.runAction(
                    `insp-recheck-${r.release_id}`,
                    `Recheck ${r.repo_name}`,
                    this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "recheck", id, "--tick"]),
                    cx2,
                  ),
              }),
            )
            .child(
              this.button(t, `insp-skip-${r.release_id}`, "Skip", {
                tone: c.warn,
                confirm: true,
                onClick: (_e, cx2) =>
                  this.runAction(
                    `insp-skip-${r.release_id}`,
                    `Skip ${r.repo_name}`,
                    this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "skip", id]),
                    cx2,
                    { confirm: true },
                  ),
              }),
            ),
        ),
      body: v_flex()
        .gap(10)
        .child(
          h_flex()
            .flex_wrap()
            .gap(6)
            .items_center()
            .child(pill(r.release_id, tone))
            .child(pill(words(r.status), tone))
            .child(pill(`${r.base_branch || "main"} @ ${String(r.commit_sha ?? "").slice(0, 12)}`, t.muted))
            .child(pill(`mode: ${r.deploy_mode || "?"}`, c.info))
            .when(Boolean(r.machine), (el) => el.child(pill(`host: ${r.machine}`, c.violet)))
            .when(Boolean(r.auto_deploy_reason), (el) => el.child(pill(words(r.auto_deploy_reason), r.auto_deploy_eligible ? c.ok : c.warn))),
        )
        .when(Boolean(r.error_summary || r.rollout_detail || r.rollback_cmd), (el) =>
          el.child(
            v_flex()
              .p(10)
              .gap(4)
              .rounded(8)
              .bg(t.raised)
              .border_1()
              .border_color(failed ? alpha(c.alert, 0.45) : t.border)
              .when(Boolean(r.error_summary), (e2) => e2.child(div().text_size(12).font_medium().text_color(c.alert).child(`Error: ${r.error_summary}`)))
              .when(Boolean(r.rollout_detail) && r.rollout_detail !== r.error_summary, (e2) =>
                e2.child(div().text_size(11).text_color(t.foreground).child(`Detail: ${r.rollout_detail}`)),
              )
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
              .children(
                checks.map(([k, v]) => pill(`${k}: ${v}`, v === "success" ? c.ok : v === "failure" || v === "error" ? c.alert : c.info, { size: 10 })),
              )
              .children((r.failed_checks ?? []).map((fc) => pill(`✗ ${fc}`, c.alert, { size: 10 })))
              .children((r.risk_flags ?? []).map((rf) => pill(`◌ risk: ${rf}`, c.warn, { size: 10 }))),
          ),
        )
        .when((r.stages ?? []).length > 0, (el) =>
          el.child(
            v_flex()
              .gap(4)
              .child(div().text_size(11).font_semibold().text_color(t.dim).child("DEPLOY STAGES"))
              .children(
                r.stages.map((st, i) => {
                  const done = i < num(r.current_stage_idx) || r.status === "deployed";
                  const cur = i === num(r.current_stage_idx) && !settled;
                  const failedHere = cur && (r.status === "deploy_failed" || r.status === "rollout_failed");
                  const stTone = done ? c.ok : failedHere ? c.alert : cur ? c.info : t.dim;
                  const also = (st.also_verify ?? []).map((v) => `${v.cluster}/${v.namespace}`).join(", ");
                  return h_flex()
                    .gap(8)
                    .px(8)
                    .py(5)
                    .rounded(6)
                    .bg(t.raised)
                    .items_center()
                    .child(div().w(14).flex_none().font_bold().text_color(stTone).child(done ? "✓" : failedHere ? "✗" : cur ? "●" : "·"))
                    .child(div().w(150).flex_none().font_medium().truncate().child(st.name ?? `stage ${i + 1}`))
                    .child(pill(`${st.cluster ?? "?"}/${st.namespace ?? "?"}`, stTone, { size: 10 }))
                    .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(`${st.overlay ?? ""} · ${(st.images ?? []).join(", ")}${also ? ` · verify ${also}` : ""}`))
                    .when(Boolean(st.hold), (e2) => e2.child(pill("HOLD", c.warn, { size: 10 })))
                    .when(!st.hold && Boolean(st.auto_deploy), (e2) => e2.child(pill("auto", c.teal, { size: 10 })));
                }),
              ),
          ),
        )
        .when(logLines.length > 0, (el) =>
          el.child(
            v_flex()
              .gap(4)
              .child(div().text_size(11).font_semibold().text_color(t.dim).child("DEPLOY LOG TAIL"))
              .child(
                v_flex()
                  .p(10)
                  .gap(2)
                  .rounded(8)
                  .bg(t.background)
                  .border_1()
                  .border_color(t.border)
                  .children(logLines.map((ln) => div().text_size(11).text_color(t.muted).child(ln))),
              ),
          ),
        )
        .when(Boolean(rem), (el) =>
          el.child(
            h_flex()
              .p(10)
              .gap(8)
              .items_center()
              .rounded(8)
              .bg(alpha(rem.lane_active ? c.teal : c.violet, 0.12))
              .border_1()
              .border_color(alpha(rem.lane_active ? c.teal : c.violet, 0.4))
              .child(pill(rem.lane_active ? "⚙ FIX RUNNING" : `FIX ${String(rem.lane_status || "RECORDED").toUpperCase()}`, rem.lane_active ? c.teal : c.violet, { size: 10 }))
              .child(pill(rem.issue_id || "bead", c.violet, { size: 10 }))
              .child(div().flex_1().min_w(0).text_size(11).truncate().child(`${rem.lane_id || ""} · ${rem.target_repo_name || rem.target_repo || ""} · ${rem.auto ? "auto" : "manual"} · attempts: ${rem.attempts || 1}`))
              .when(Boolean(remSpace), (e2) =>
                e2.child(this.button(t, `insp-open-fix-${r.release_id}`, "Open Fix Lane", { tone: c.teal, onClick: () => run("space.select", { id: remSpace.id }) })),
              ),
          ),
        )
        .child(
          v_flex()
            .p(10)
            .gap(8)
            .rounded(8)
            .bg(t.raised)
            .border_1()
            .border_color(failed ? alpha(c.violet, 0.5) : t.border)
            .child(
              h_flex()
                .items_center()
                .gap(8)
                .child(div().text_size(12).font_semibold().text_color(c.violet).child("Spawn Persistent-Fix Factory (+ New Bead)"))
                .child(div().flex_1())
                .child(div().text_size(10).text_color(t.dim).child("Examines logs/cluster and delivers a Git-backed fix autonomously when safe")),
            )
            .child(
              h_flex()
                .flex_wrap()
                .gap(6)
                .items_center()
                .child(div().text_size(10).font_semibold().text_color(t.dim).child("TARGET REPO"))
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
                    : div()
                        .flex_1()
                        .min_w(0)
                        .h(32)
                        .px(10)
                        .rounded(8)
                        .border_1()
                        .border_color(t.border)
                        .bg(t.background)
                        .flex()
                        .items_center()
                        .text_color(t.dim)
                        .child(this.fixNote || "Optional hint for the fix factory…"),
                )
                .child(
                  this.button(
                    t,
                    `fix-${r.release_id}`,
                    fixBusy ? "Spawning…" : rem ? "Spawn Fresh Fix (+ New Bead)" : "Spawn Fix Lane (+ New Bead)",
                    {
                      tone: c.ok,
                      disabled: fixBusy,
                      onClick: (_e, cx2) => this.spawnFix(r, cx2, { force: Boolean(rem) }),
                    },
                  ),
                ),
            ),
        ),
    });
  }
}
