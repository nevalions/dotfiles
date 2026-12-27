import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import { exec, home, props, theme, run, spaces, agents, checking, window, nextCommand, notify } from "herdr";

const STAGE_SHORT = { plan: "plan", implement: "impl", review: "rev", deliver: "deliv", closeout: "close", done: "done" };
const LANE_TERMINAL = new Set(["DONE", "CLEANED", "CANCELLED"]);
const DEFAULT_INTERVAL_MS = 10000;
const CONFIRM_MS = 5000;
const FLASH_MS = 20000;
const RECENT_LIMIT = 8;
const SNAPSHOT_ARGS = ["hq-snapshot", "--no-beads", "--no-stats", "--no-skills", "--no-sync-tokens", "--active-only"];
const KEY_HINTS = [
  ["←/→ j/k", "select"],
  ["1-9", "option"],
  ["i", "note"],
  ["enter", "submit"],
  ["a", "ack"],
  ["o", "open space"],
  ["c", "CLI"],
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
    perm: "#fab387",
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

function emptyRow(t, text) {
  return div().py(6).text_size(12).text_color(t.dim).child(text);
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

export function decisionTargetId(item) {
  return String(item?.release_id || item?.alert_id || item?.lane_id || item?.target || "");
}

export function decisionBodyLines(body) {
  const lines = String(body ?? "")
    .replace(/\\r\\n/g, "\n")
    .replace(/\\n/g, "\n")
    .split("\n")
    .map((ln) => ln.trimEnd());
  return lines.filter((ln, i) => ln.length > 0 || (i > 0 && lines[i - 1].length > 0));
}

export function bodyLineTone(line) {
  const low = String(line ?? "").trim().toLowerCase();
  if (low.startsWith("recommended:")) return "ok";
  if (low.startsWith("auto-deploy paused:") || low.startsWith("hold:") || low.startsWith("risk flags:") || low.startsWith("risk:")) return "warn";
  return null;
}

export function agentTone(agent, c) {
  const a = String(agent || "ceo").toLowerCase();
  if (a === "deploy") return c.ok;
  if (a === "proactive") return c.teal;
  return c.violet;
}

export function laneStatus(lane, c) {
  const raw = String(lane?.status ?? "").trim().toUpperCase();
  const paneStates = (lane?.panes ?? []).map((p) => String(p?.status ?? "").toLowerCase());
  if (raw === "AWAIT_INTAKE") return { icon: "▲", label: "Needs intake", color: c.alert, urgency: 0 };
  if (raw === "NEEDS_USER") return { icon: "▲", label: "Needs you", color: c.alert, urgency: 0 };
  if (raw === "BLOCKED_LANE" || raw.includes("BLOCK") || raw.includes("FAIL")) return { icon: "▲", label: "Blocked", color: c.alert, urgency: 0 };
  if (raw === "HELD") return { icon: "⏸", label: "Held", color: c.warn, urgency: 1 };
  if (raw === "NEEDS_CEO") return { icon: "▲", label: "Needs CEO", color: c.warn, urgency: 1 };
  if (raw === "WAIT_WIKI_LOCK") return { icon: "⏱", label: "Wiki wait", color: c.warn, urgency: 1 };
  if (raw === "RUN" || raw === "RUNNING") {
    if (paneStates.includes("blocked")) return { icon: "▲", label: "Pane blocked", color: c.alert, urgency: 0 };
    if (paneStates.includes("working")) return { icon: "●", label: "Working", color: c.working, urgency: 2 };
    return { icon: "○", label: "Running", color: c.info, urgency: 2 };
  }
  if (raw === "DONE") return { icon: "✓", label: "Ready", color: c.ok, urgency: 3 };
  return { icon: "·", label: raw || "Done", color: c.idle, urgency: 4 };
}

export function liveLanes(lanes, c) {
  return (lanes ?? [])
    .filter((l) => {
      const st = String(l.status ?? "").toUpperCase();
      return !LANE_TERMINAL.has(st) || st === "HELD";
    })
    .map((l) => ({ lane: l, st: laneStatus(l, c) }))
    .sort((a, b) => a.st.urgency - b.st.urgency || num(b.lane.updated_at) - num(a.lane.updated_at));
}

export default class FactoryDecisions extends View {
  init(p, cx) {
    const p0 = p ?? {};
    this.data = null;
    this.error = null;
    this.loading = false;
    this.lastOk = 0;
    this.flash = null;
    this.busyAction = null;
    this.pending = null;
    this.decisionTarget = p0.target ?? null;
    this.decisionOptionByTarget = new Map();
    this.decisionNote = "";
    this.decisionInputFocused = false;
    this.decisionInput = null;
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
    this.decisionInput = InputState.new({ placeholder: "Type custom decision or optional note…" });
    this.decisionInput.on("change", (_e, cx) => {
      this.decisionNote = this.decisionInput.value();
      cx.notify();
    });
    this.decisionInput.on("focus", (_e, cx) => {
      this.decisionInputFocused = true;
      cx.notify();
    });
    this.decisionInput.on("blur", (_e, cx) => {
      this.decisionInputFocused = false;
      cx.notify();
    });
    this.decisionInput.on("submit", (_e, cx) => this.submitDecision(this.activeDecisionItem(), cx));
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
      } catch (e) {
        this.error = String(e?.message ?? e);
      } finally {
        this.loading = false;
        cx.notify();
      }
    });
  }

  pendingDecisions() {
    return Array.isArray(this.data?.decisions) ? this.data.decisions : [];
  }

  recentDecisions() {
    return Array.isArray(this.data?.recent_decisions) ? this.data.recent_decisions : [];
  }

  activeDecisionItem() {
    const items = this.pendingDecisions();
    if (!items.length) return null;
    const want = this.decisionTarget;
    if (want) {
      const hit = items.find((it) => it.target === want || decisionTargetId(it) === want || it.alert_id === want || it.lane_id === want);
      if (hit) return hit;
    }
    return items[0];
  }

  selectedDecisionOption(item) {
    if (!item) return null;
    const keys = new Set((item.options ?? []).map((o) => String(o.key)));
    const tid = decisionTargetId(item);
    if (this.decisionOptionByTarget.has(tid)) {
      const chosen = this.decisionOptionByTarget.get(tid);
      return chosen != null && keys.has(String(chosen)) ? chosen : null;
    }
    return item.recommended_key != null && keys.has(String(item.recommended_key)) ? item.recommended_key : null;
  }

  chooseOption(item, key, cx, { toggle = false } = {}) {
    if (!item) return;
    const tid = decisionTargetId(item);
    const cur = this.selectedDecisionOption(item);
    this.decisionOptionByTarget.set(tid, toggle && cur === key ? null : key);
    this.focus?.focus();
    cx.notify();
  }

  cycleOption(item, delta, cx) {
    const opts = item?.options ?? [];
    if (!opts.length) return;
    const cur = this.selectedDecisionOption(item);
    const idx = opts.findIndex((o) => String(o.key) === String(cur));
    const nextIdx = idx < 0 ? (delta > 0 ? 0 : opts.length - 1) : (idx + delta + opts.length) % opts.length;
    this.chooseOption(item, opts[nextIdx].key, cx);
  }

  selectDecision(item, cx) {
    if (!item) return;
    this.decisionTarget = decisionTargetId(item);
    this.pending = null;
    this.focus?.focus();
    cx.notify();
  }

  moveSelection(delta, cx) {
    const items = this.pendingDecisions();
    if (!items.length) return;
    const cur = this.activeDecisionItem();
    const idx = Math.max(0, items.indexOf(cur));
    this.selectDecision(items[(idx + delta + items.length) % items.length], cx);
  }

  findSpaceForLane(lane) {
    const wid = lane?.workspace_id;
    if (!wid) return null;
    const rawWid = wid.includes(":") ? wid.split(":").slice(1).join(":") : wid;
    const mach = lane.machine || (wid.includes(":") ? wid.split(":", 1)[0] : null);
    return spaces().find((s) => s.id === wid || s.id === rawWid || (mach && s.id === `${mach}/${rawWid}`) || s.id.endsWith(`/${rawWid}`)) ?? null;
  }

  linkedSpace(item) {
    if (!item?.lane_id) return null;
    const lane = (this.data?.lanes ?? []).find((l) => l.lane_id === item.lane_id);
    return lane ? this.findSpaceForLane(lane) : null;
  }

  ceoState() {
    const d = this.data;
    const ceo = agents().find((a) => String(a.pane_name ?? "").toLowerCase() === "ceo" || (a.space_name === "factory-hq" && /ceo/i.test(a.title ?? "")));
    const loc = { address: ceo?.address ?? null, pane: ceo?.pane ?? null };
    if (d?.ceo?.permission) return { blocked: true, permission: true, detail: d.ceo.detail || "CEO needs permission", ...loc };
    if (d?.ceo?.blocked) return { blocked: true, permission: false, detail: d.ceo.detail || "factory-hq needs input", ...loc };
    if (ceo?.status === "blocked") {
      const isPerm = String(ceo.status_kind ?? "").toLowerCase() === "permission";
      return { blocked: true, permission: isPerm, detail: ceo.title || (isPerm ? "CEO needs permission" : "CEO is waiting for you"), ...loc };
    }
    return { blocked: false, permission: false, status: ceo?.status ?? null, ...loc };
  }

  focusCeo(ceo) {
    if (ceo.pane) run("pane.focus", { pane: ceo.pane });
    else if (ceo.address) run("agent.focus", { terminal: ceo.address });
  }

  openCliSession() {
    const existing = spaces().find((s) => String(s.name ?? "").trim().toLowerCase() === "factory-decisions");
    if (existing) {
      run("space.select", { id: existing.id });
      return;
    }
    const mach = this.machine();
    const argv = mach ? ["factory-ctl", "--on", mach, "decide", "--watch"] : ["factory-ctl", "decide", "--watch"];
    run("terminal.open", { argv, place: "tab", name: "Factory Decisions CLI" });
  }

  armed(key) {
    return this.pending?.key === key && Date.now() - this.pending.at <= CONFIRM_MS;
  }

  runAction(key, args, cx, { timeout = 60000, label, onDone } = {}) {
    if (this.busyAction) return;
    this.pending = null;
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout });
        onDone?.(r);
      } catch (e) {
        this.setFlash(false, `${label}: ${String(e?.message ?? e)}`);
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
    });
  }

  ackAlert(alertId, cx) {
    if (!alertId) return;
    const key = `ack-${alertId}`;
    if (!this.armed(key)) {
      this.pending = { key, at: Date.now() };
      cx.notify();
      return;
    }
    this.runAction(key, this.hqActionArgs(["alert", "ack", "--id", alertId]), cx, {
      label: `Ack ${alertId}`,
      onDone: (r) => this.setFlash(r.code === 0, `Ack ${alertId}: ${r.code === 0 ? "done" : "failed"}`),
    });
  }

  decisionArgs(item) {
    const target = decisionTargetId(item);
    const optionKey = this.selectedDecisionOption(item);
    const note = String(this.decisionInput ? this.decisionInput.value() : this.decisionNote ?? "").trim();
    const subArgs = ["decide", target, "--json"];
    if (optionKey) subArgs.push("--option", String(optionKey));
    if (note) subArgs.push("--note", note);
    return { target, optionKey, note, args: this.hqActionArgs(subArgs) };
  }

  submitDecision(item, cx) {
    if (!item || this.busyAction) return;
    const { target, optionKey, note, args } = this.decisionArgs(item);
    if (!optionKey && !note) {
      this.setFlash(false, "Select an option or type a decision before submitting.");
      cx.notify();
      return;
    }
    this.runAction(`submit-${target}`, args, cx, {
      timeout: 120000,
      label: `Decision ${target}`,
      onDone: (r) => {
        const ok = r.code === 0;
        let detail = lastLine(ok ? r.stdout : r.stderr || r.stdout) || (ok ? "" : `exit ${r.code}`);
        if (ok) {
          try {
            const parsed = JSON.parse(r.stdout);
            detail = `${parsed?.delivery || "recorded"} · ${parsed?.decision || note || `Option ${optionKey}`}`;
          } catch {}
          this.decisionNote = "";
          this.decisionInput?.set_value("");
          this.decisionOptionByTarget.delete(target);
          if (this.decisionTarget === target || this.decisionTarget === item.target) this.decisionTarget = null;
        }
        this.setFlash(ok, `Decision ${target}: ${ok ? "sent" : "failed"}${detail ? ` · ${clip(detail, 140)}` : ""}`);
        notify({ title: `Factory Decisions · ${target}`, body: clip(detail, 200) || undefined, level: ok ? "success" : "error" });
      },
    });
  }

  onKey(e, cx) {
    const key = normalizeKey(e);
    if (!key) return;
    if (this.decisionInputFocused) {
      if (key === "escape") {
        this.decisionInput?.blur();
        this.decisionInputFocused = false;
        this.focus?.focus();
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    const items = this.pendingDecisions();
    const item = this.activeDecisionItem();
    if (key === "r") this.refresh(cx, { fresh: true });
    else if (key === "j" || key === "down") this.moveSelection(1, cx);
    else if (key === "k" || key === "up") this.moveSelection(-1, cx);
    else if (key === "right" || key === "l" || key === "tab") {
      if (items.length > 1) this.moveSelection(1, cx);
      else if (item?.options?.length) this.cycleOption(item, 1, cx);
      else return;
    } else if (key === "left" || key === "h" || key === "backtab") {
      if (items.length > 1) this.moveSelection(-1, cx);
      else if (item?.options?.length) this.cycleOption(item, -1, cx);
      else return;
    } else if (/^[1-9]$/.test(key) && item && (item.options ?? []).some((o) => String(o.key) === key)) this.chooseOption(item, key, cx);
    else if (key === "enter") this.submitDecision(item, cx);
    else if ((key === "i" || key === "/") && this.decisionInput) this.decisionInput.focus();
    else if (key === "a" && item?.alert_id) this.ackAlert(item.alert_id, cx);
    else if (key === "o" && this.linkedSpace(item)) run("space.select", { id: this.linkedSpace(item).id });
    else if (key === "c") this.openCliSession();
    else if (key === "escape" && (this.pending || this.flash)) {
      this.pending = null;
      this.flash = null;
    } else return;
    cx.stop_propagation();
    cx.notify();
  }

  button(t, id, label, { tone, onClick, disabled = false, confirm = false, busyLabel = "…" } = {}) {
    const c = tone ?? t.accent;
    const armed = confirm && this.armed(id);
    const busy = this.busyAction === id;
    const text = busy ? busyLabel : armed ? `Confirm ${label.toLowerCase()}?` : label;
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

  render(cx) {
    const t = theme();
    const c = palette(t);
    const items = this.pendingDecisions();
    const lanes = liveLanes(this.data?.lanes, c);
    return v_flex()
      .id("factory-decisions")
      .when(Boolean(this.focus), (el) => el.track_focus(this.focus))
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas ?? t.background)
      .text_color(t.foreground)
      .text_size(12)
      .child(this.header(t, c, items, lanes))
      .children(this.banners(t, c))
      .child(
        v_flex()
          .id("fd-body")
          .flex_1()
          .min_h(0)
          .overflow_y_scrollbar()
          .px(16)
          .py(14)
          .gap(12)
          .when((this.data?.fleet ?? []).length > 0, (el) => el.child(this.fleetStrip(t, c)))
          .child(this.pendingCard(t, c, items))
          .child(this.lanesCard(t, c, lanes))
          .child(this.recentCard(t, c)),
      )
      .child(this.footer(t, items));
  }

  header(t, c, items, lanes) {
    const ceo = this.ceoState();
    const ceoTone = ceo.permission ? c.perm : ceo.blocked ? c.alert : c.ok;
    const heldCount = lanes.filter(({ lane }) => String(lane.status ?? "").toUpperCase() === "HELD").length;
    const markTone = items.length ? c.alert : c.teal;
    return h_flex()
      .id("fd-header")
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
              .bg(alpha(markTone, 0.2))
              .border_1()
              .border_color(alpha(markTone, 0.5))
              .flex()
              .items_center()
              .justify_center()
              .text_color(markTone)
              .font_bold()
              .child(items.length ? String(items.length) : "D"),
          )
          .child(
            v_flex()
              .min_w(0)
              .child(div().text_size(14).font_semibold().whitespace_nowrap().child("Factory Decisions"))
              .child(
                div()
                  .text_size(10)
                  .text_color(t.dim)
                  .truncate()
                  .child(this.data ? `${items.length} pending · ${lanes.length} active/held lanes${this.data.hq_machine ? ` · HQ ${this.data.hq_machine}` : ""}` : "factory-ctl hq-snapshot"),
              ),
          )
          .child(
            h_flex()
              .id("fd-ceo-pill")
              .flex_none()
              .gap(6)
              .items_center()
              .px(10)
              .h(26)
              .rounded(999)
              .bg(alpha(ceoTone, 0.14))
              .border_1()
              .border_color(alpha(ceoTone, 0.45))
              .when(Boolean(ceo.pane || ceo.address), (el) => el.cursor_pointer().on_click(() => this.focusCeo(ceo)))
              .tooltip(ceo.blocked ? clip(ceo.detail, 200) : "CEO pane")
              .child(dot(ceo.blocked ? ceoTone : ceo.status === "working" ? c.working : c.ok))
              .child(div().text_size(11).font_medium().whitespace_nowrap().text_color(ceoTone).child(ceo.permission ? "CEO permission" : ceo.blocked ? "CEO blocked" : "CEO ok")),
          )
          .when(heldCount > 0, (el) => el.child(pill(`⏸ ${heldCount} held`, c.warn))),
      )
      .child(
        h_flex()
          .min_w(0)
          .flex_wrap()
          .gap(6)
          .items_center()
          .child(div().flex_none().text_size(11).text_color(t.dim).whitespace_nowrap().child(this.loading ? "syncing…" : this.lastOk ? `updated ${fmtAgo(this.lastOk / 1000)} ago` : ""))
          .child(this.button(t, "fd-cli", "CLI Session", { tone: c.teal, onClick: () => this.openCliSession() }))
          .child(this.button(t, "fd-deployments", "Deployments", { tone: c.teal, onClick: () => run("mod.open", { name: "factory-deployments" }) }))
          .child(this.button(t, "fd-hq", "Factory HQ", { tone: c.violet, onClick: () => run("mod.open", { name: "factory-hq" }) }))
          .child(this.button(t, "fd-refresh", "Refresh", { onClick: (_e, cx) => this.refresh(cx, { fresh: true }), disabled: this.loading })),
      );
  }

  banners(t, c) {
    const out = [];
    if (this.error) {
      out.push(
        h_flex()
          .id("fd-error")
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
          .id("fd-flash")
          .mx(16)
          .mt(10)
          .px(12)
          .py(6)
          .gap(8)
          .items_center()
          .rounded(8)
          .bg(alpha(tone, 0.12))
          .cursor_pointer()
          .on_click((_e, cx) => {
            this.flash = null;
            cx.notify();
          })
          .child(dot(tone))
          .child(div().flex_1().min_w(0).truncate().text_color(tone).child(this.flash.text)),
      );
    }
    return out;
  }

  fleetStrip(t, c) {
    return h_flex()
      .id("fd-fleet")
      .flex_wrap()
      .gap(6)
      .items_center()
      .child(div().text_size(10).font_semibold().text_color(t.dim).child("FLEET"))
      .children(
        (this.data?.fleet ?? []).map((h) => {
          const ok = Boolean(h.ok);
          const issues = num(h.open_alerts) + num(h.blocked_lanes);
          const held = num(h.held_lanes);
          const tone = !ok ? c.warn : issues > 0 ? c.alert : num(h.active_lanes) > 0 ? c.working : held > 0 ? c.warn : c.ok;
          const text = ok ? `${h.machine} · ${num(h.active_lanes)}L${held ? ` ⏸${held}` : ""}${issues ? ` · ▲${issues}` : ""}` : `${h.machine} (offline)`;
          return pill(text, tone, { size: 10 });
        }),
      );
  }

  pendingCard(t, c, items) {
    const active = this.activeDecisionItem();
    return card(t, {
      title: `Pending Operator Decisions (${items.length})`,
      accent: items.length ? c.alert : c.ok,
      right: div().text_size(11).text_color(t.dim).child("Durable · delivered to CEO / Proactive / Deploy even while busy"),
      body: active
        ? this.composer(t, c, items, active)
        : h_flex()
            .gap(8)
            .items_center()
            .py(8)
            .child(dot(c.ok))
            .child(div().text_color(t.muted).child(this.data ? "All clear — waiting for operator decisions." : "Loading decisions…")),
    });
  }

  decisionPicker(t, c, items, active) {
    const activeId = decisionTargetId(active);
    return h_flex()
      .id("fd-picker")
      .flex_wrap()
      .gap(6)
      .children(
        items.map((it, idx) => {
          const chosen = decisionTargetId(it) === activeId;
          const tone = agentTone(it.target_agent, c);
          return h_flex()
            .id(`fd-pick-${idx}`)
            .gap(6)
            .px(8)
            .h(24)
            .max_w(320)
            .items_center()
            .rounded(6)
            .cursor_pointer()
            .bg(chosen ? alpha(c.violet, 0.22) : t.raised)
            .border_1()
            .border_color(chosen ? c.violet : t.border)
            .text_size(11)
            .text_color(chosen ? c.violet : t.muted)
            .on_click((_e, cx2) => this.selectDecision(it, cx2))
            .child(dot(tone, 6))
            .child(div().flex_none().font_medium().child(`${idx + 1}.`))
            .child(div().min_w(0).truncate().child(clip(it.title || it.lane_id || decisionTargetId(it), 48)));
        }),
      );
  }

  composer(t, c, items, active) {
    const targetId = decisionTargetId(active);
    const selOpt = this.selectedDecisionOption(active);
    const linked = this.linkedSpace(active);
    const bodyLines = decisionBodyLines(active.body);
    const busyKey = `submit-${targetId}`;
    const tone = agentTone(active.target_agent, c);
    const siblings = Array.isArray(active.sibling_alert_ids) ? active.sibling_alert_ids.length : 0;
    const options = Array.isArray(active.options) ? active.options : [];

    return v_flex()
      .gap(10)
      .when(items.length > 1, (el) => el.child(this.decisionPicker(t, c, items, active)))
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .flex_wrap()
          .child(pill(targetId, String(active.target_agent || "").toLowerCase() === "deploy" ? c.ok : c.alert))
          .child(pill(`→ ${String(active.target_agent || "ceo").toUpperCase()}`, tone))
          .when(Boolean(active.lane_id) && active.lane_id !== targetId, (el) => el.child(pill(active.lane_id, c.info)))
          .when(Boolean(active.repo), (el) => el.child(pill(active.repo, t.muted)))
          .when(siblings > 0, (el) => el.child(pill(`+${siblings} duplicate${siblings === 1 ? "" : "s"}`, t.muted, { size: 10 })))
          .when(Boolean(active.created_at), (el) => el.child(div().text_size(10).text_color(t.dim).child(`${fmtAgo(active.created_at)} ago`)))
          .child(div().flex_1())
          .when(Boolean(linked), (el) => el.child(this.button(t, `fd-open-${targetId}`, "Open space", { onClick: () => run("space.select", { id: linked.id }) })))
          .when(Boolean(active.alert_id), (el) =>
            el.child(this.button(t, `ack-${active.alert_id}`, "Ack only", { tone: c.warn, confirm: true, onClick: (_e, cx2) => this.ackAlert(active.alert_id, cx2) })),
          ),
      )
      .child(div().text_size(13).font_semibold().child(active.title || targetId))
      .when(bodyLines.length > 0, (el) =>
        el.child(
          v_flex()
            .id("fd-detail")
            .p(10)
            .gap(4)
            .rounded(8)
            .bg(t.raised)
            .border_1()
            .border_color(t.border)
            .children(
              bodyLines.map((ln) => {
                const lt = bodyLineTone(ln);
                return div()
                  .text_size(12)
                  .text_color(lt ? c[lt] : t.foreground)
                  .when(Boolean(lt), (e2) => e2.font_medium())
                  .child(ln);
              }),
            ),
        ),
      )
      .when(options.length > 0, (el) => el.child(this.optionList(t, c, active, options, selOpt)))
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .child(
            this.decisionInput
              ? Input.new(this.decisionInput)
                  .flex_1()
                  .min_w(0)
                  .h(34)
                  .px(10)
                  .rounded(8)
                  .border_1()
                  .border_color(this.decisionInputFocused ? t.accent : t.border)
                  .bg(t.background)
                  .text_size(12)
                  .text_color(t.foreground)
              : div().flex_1().min_w(0).h(34).px(10).rounded(8).border_1().border_color(t.border).bg(t.background).flex().items_center().text_color(t.dim).child(this.decisionNote || "Type decision…"),
          )
          .child(
            this.button(t, busyKey, selOpt ? `Submit Option ${selOpt}` : "Submit Decision", {
              tone: c.ok,
              busyLabel: "Sending…",
              disabled: Boolean(this.busyAction),
              onClick: (_e, cx2) => this.submitDecision(active, cx2),
            }),
          ),
      );
  }

  optionList(t, c, active, options, selOpt) {
    const targetId = decisionTargetId(active);
    return v_flex()
      .id("fd-options")
      .gap(6)
      .children(
        options.map((opt) => {
          const chosen = selOpt === opt.key;
          const isRec = active.recommended_key === opt.key;
          return h_flex()
            .id(`fd-opt-${targetId}-${opt.key}`)
            .gap(10)
            .px(10)
            .py(8)
            .items_center()
            .rounded(8)
            .cursor_pointer()
            .bg(chosen ? alpha(c.violet, 0.18) : t.raised)
            .border_1()
            .border_color(chosen ? c.violet : isRec ? alpha(c.ok, 0.4) : t.border)
            .hover((s) => s.bg(alpha(c.violet, 0.14)))
            .on_click((_e, cx2) => this.chooseOption(active, opt.key, cx2, { toggle: true }))
            .child(pill(chosen ? `● ${opt.key}` : opt.key, chosen ? c.violet : isRec ? c.ok : t.muted))
            .child(div().flex_1().min_w(0).text_size(12).child(opt.label))
            .when(isRec, (el2) => el2.child(pill("Recommended", c.ok, { size: 10 })));
        }),
      );
  }

  lanesCard(t, c, lanes) {
    return card(t, {
      title: `Live Lanes & Watchers (${lanes.length} active/held)`,
      accent: c.working,
      body: lanes.length
        ? v_flex()
            .gap(5)
            .children(
              lanes.map(({ lane: l, st }) => {
                const sp = this.findSpaceForLane(l);
                return h_flex()
                  .id(`fd-lane-${l.lane_id}`)
                  .gap(8)
                  .px(10)
                  .py(7)
                  .items_center()
                  .rounded(8)
                  .bg(t.raised)
                  .child(div().w(140).flex_none().font_semibold().truncate().tooltip(String(l.lane_id ?? "")).child(l.lane_id))
                  .child(div().w(44).flex_none().text_size(10).text_color(t.dim).child(STAGE_SHORT[l.stage] ?? l.stage ?? ""))
                  .child(pill(`${st.icon} ${st.label}`, st.color, { size: 10 }))
                  .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().when(Boolean(l.blocker_summary || l.repo_name), (el) => el.tooltip(String(l.blocker_summary || l.repo_name))).child(l.blocker_summary || l.repo_name || ""))
                  .child(div().w(36).flex_none().text_size(10).text_color(t.dim).child(fmtAgo(l.updated_at || l.created_at)))
                  .when(Boolean(sp), (el) => el.child(this.button(t, `fd-sp-${l.lane_id}`, "Open", { onClick: () => run("space.select", { id: sp.id }) })));
              }),
            )
        : emptyRow(t, "No active or held lanes."),
    });
  }

  recentCard(t, c) {
    const recent = this.recentDecisions();
    return card(t, {
      title: `Recent Decisions (${recent.length})`,
      accent: c.violet,
      body: recent.length
        ? v_flex()
            .gap(5)
            .children(
              recent.slice(0, RECENT_LIMIT).map((rd, idx) => {
                const delivered = Boolean(rd.delivered);
                const via = rd.delivery_via || (delivered ? "delivered" : "queued");
                return h_flex()
                  .id(`fd-rec-${idx}`)
                  .gap(8)
                  .items_center()
                  .px(8)
                  .py(6)
                  .rounded(6)
                  .bg(t.raised)
                  .child(div().w(40).flex_none().text_size(10).text_color(t.dim).child(fmtAgo(rd.created_at)))
                  .child(pill(delivered ? `✓ ${via}` : `⏳ ${via}`, delivered ? c.ok : c.warn, { size: 10 }))
                  .child(div().w(140).flex_none().text_size(11).font_medium().truncate().tooltip(String(rd.lane_id || rd.alert_id || rd.decision_id || "?")).child(rd.lane_id || rd.alert_id || rd.decision_id || "?"))
                  .when(Boolean(rd.option), (el) => el.child(pill(`Opt ${rd.option}`, c.violet, { size: 10 })))
                  .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().when(Boolean(rd.decision || rd.title), (el) => el.tooltip(String(rd.decision || rd.title))).child(rd.decision || rd.title || ""));
              }),
            )
        : emptyRow(t, "No operator decisions recorded yet."),
    });
  }

  footer(t, items) {
    const hints = items.length ? KEY_HINTS : KEY_HINTS.filter(([k]) => k === "c" || k === "r");
    return h_flex()
      .id("fd-footer")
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
      .child(div().flex_none().text_size(11).font_semibold().text_color(t.accent).child("Decisions"))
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
}
