import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import { exec, home, props, theme, run, spaces, panes, agents, checking, window, nextCommand, notify } from "herdr";

const STAGE_SHORT = { plan: "plan", implement: "impl", review: "rev", deliver: "deliv", closeout: "close", done: "done" };
const LANE_TERMINAL = new Set(["DONE", "CLEANED", "CANCELLED"]);
const DEFAULT_INTERVAL_MS = 10000;
const CONFIRM_MS = 5000;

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

function parseDecisionOptions(text) {
  const out = [];
  const seen = new Set();
  for (const raw of String(text ?? "").split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    const m = line.match(/^(?:[-*]\s+)?(?:option\s+)?([1-9]|[A-D])[.):]\s+(.+)$/i);
    if (!m) continue;
    const key = m[1].toUpperCase();
    const label = m[2].trim();
    if (!label || seen.has(key)) continue;
    seen.add(key);
    out.push({ key, label });
  }
  return out;
}

function extractRecommendedOption(text, options) {
  let recLine = "";
  for (const raw of String(text ?? "").split("\n")) {
    const m = raw.trim().match(/^recommended\s*:\s*(.+)$/i);
    if (m && m[1].trim()) {
      recLine = m[1].trim();
      break;
    }
  }
  let recKey = null;
  if (recLine && Array.isArray(options)) {
    const low = recLine.toLowerCase();
    for (const opt of options) {
      const kl = String(opt.key ?? "").toLowerCase();
      if (low.startsWith(`option ${kl}`) || low.startsWith(`${kl})`) || low.startsWith(`${kl}.`) || low === kl) {
        recKey = opt.key;
        break;
      }
    }
  }
  if (!recKey && Array.isArray(options)) {
    for (const opt of options) {
      const lbl = String(opt.label ?? "").toLowerCase();
      if (lbl.includes("(recommended)") || lbl.includes("[recommended]")) {
        recKey = opt.key;
        break;
      }
    }
  }
  return { recommended: recLine || null, recommended_key: recKey };
}

function laneStatus(lane, c) {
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
    this.focus = cx.focus_handle();
    if (checking()) return;
    if (typeof InputState?.new === "function") {
      this.decisionInput = InputState.new({ placeholder: "Type custom decision or optional note for CEO…" });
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
      this.decisionInput.on("submit", (_e, cx) => {
        const cur = this.activeDecisionItem();
        if (cur) this.submitDecision(cur, cx);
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

  pendingDecisions() {
    const d = this.data;
    if (!d) return [];
    if (Array.isArray(d.decisions)) return d.decisions;
    const lanesById = new Map((d.lanes ?? []).map((l) => [l.lane_id, l]));
    const covered = new Set();
    const items = [];
    for (const al of d.alerts ?? []) {
      if (al.status && al.status !== "open") continue;
      if (al.source === "ceo_blocked" || al.source === "permission_blocked" || al.source === "ceo_permission" || al.source === "proactive_permission") continue;
      const ln = al.lane_id ? lanesById.get(al.lane_id) : null;
      if (al.lane_id) covered.add(al.lane_id);
      const body = String(al.body ?? "");
      const options = parseDecisionOptions(body);
      const { recommended, recommended_key } = extractRecommendedOption(body, options);
      items.push({
        target: al.alert_id,
        kind: "alert",
        alert_id: al.alert_id,
        lane_id: al.lane_id ?? null,
        machine: al.machine || ln?.machine || "",
        repo: al.repo || ln?.repo_name || "",
        lane_status: ln?.status || "",
        lane_stage: ln?.stage || "",
        title: al.title || al.alert_id,
        body,
        options,
        recommended,
        recommended_key,
        created_at: al.created_at ?? 0,
      });
    }
    return items;
  }

  recentDecisions() {
    return Array.isArray(this.data?.recent_decisions) ? this.data.recent_decisions : [];
  }

  activeDecisionItem() {
    const items = this.pendingDecisions();
    if (!items.length) return null;
    if (this.decisionTarget) {
      const hit = items.find((it) => it.target === this.decisionTarget || it.alert_id === this.decisionTarget || it.lane_id === this.decisionTarget);
      if (hit) return hit;
    }
    return items[0];
  }

  selectedDecisionOption(item) {
    if (!item) return null;
    if (this.decisionOptionByTarget.has(item.target)) return this.decisionOptionByTarget.get(item.target);
    return item.recommended_key ?? null;
  }

  laneSpace(lane) {
    const all = spaces();
    const wid = lane?.workspace_id;
    if (wid) {
      const rawWid = wid.includes(":") ? wid.split(":").slice(1).join(":") : wid;
      const mach = lane.machine || (wid.includes(":") ? wid.split(":", 1)[0] : null);
      const hit = all.find((s) => s.id === wid || s.id === rawWid || (mach && s.id === `${mach}/${rawWid}`) || s.id.endsWith(`/${rawWid}`));
      if (hit) return hit;
    }
    return null;
  }

  ceoState() {
    const d = this.data;
    if (d?.ceo?.blocked) return { blocked: true, detail: d.ceo.detail || "factory-hq needs input" };
    const ceo = agents().find((a) => String(a.pane_name ?? "").toLowerCase() === "ceo" || (a.space_name === "factory-hq" && /ceo/i.test(a.title ?? "")));
    if (ceo?.status === "blocked") return { blocked: true, detail: ceo.title || "CEO is waiting for you", address: ceo.address };
    return { blocked: false, status: ceo?.status ?? null, address: ceo?.address ?? null };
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

  ackAlert(alertId, cx) {
    const key = `ack-${alertId}`;
    const now = Date.now();
    if (!this.pending || this.pending.key !== key || now - this.pending.at > CONFIRM_MS) {
      this.pending = { key, at: now };
      cx.notify();
      return;
    }
    this.pending = null;
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), this.hqActionArgs(["alert", "ack", "--id", alertId]), { on: this.machine(), timeout: 60000 });
        const ok = r.code === 0;
        this.flash = { ok, text: `Ack ${alertId}: ${ok ? "done" : "failed"}`, at: Date.now() };
      } catch (e) {
        this.flash = { ok: false, text: `Ack ${alertId}: ${String(e?.message ?? e)}`, at: Date.now() };
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
    });
  }

  submitDecision(item, cx) {
    if (!item || this.busyAction) return;
    const target = item.release_id || item.alert_id || item.lane_id || item.target;
    const optionKey = this.selectedDecisionOption(item);
    const note = String(this.decisionInput ? this.decisionInput.value() : this.decisionNote ?? "").trim();
    if (!optionKey && !note) {
      this.flash = { ok: false, text: "Select an option or type a decision before submitting.", at: Date.now() };
      cx.notify();
      return;
    }
    const subArgs = ["decide", target, "--json"];
    if (optionKey) subArgs.push("--option", String(optionKey));
    if (note) subArgs.push("--note", note);
    const args = this.hqActionArgs(subArgs);
    const key = `submit-${target}`;
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout: 120000 });
        const ok = r.code === 0;
        let detail = String(ok ? r.stdout : r.stderr || r.stdout).trim();
        if (ok) {
          try {
            const parsed = JSON.parse(r.stdout);
            detail = `${parsed?.delivery || "recorded"} · ${parsed?.decision || note || `Option ${optionKey}`}`;
          } catch {
            detail = detail.split("\n").slice(-1)[0] ?? "";
          }
          this.decisionNote = "";
          this.decisionInput?.set_value("");
          this.decisionOptionByTarget.delete(item.target);
          if (this.decisionTarget === item.target) this.decisionTarget = null;
        } else {
          detail = detail.split("\n").slice(-1)[0] ?? `exit ${r.code}`;
        }
        this.flash = { ok, text: `Decision ${target}: ${ok ? "sent" : "failed"}${detail ? ` · ${clip(detail, 140)}` : ""}`, at: Date.now() };
        notify({ title: `Factory Decisions · ${target}`, body: clip(detail, 200) || undefined, level: ok ? "success" : "error" });
      } catch (e) {
        this.flash = { ok: false, text: `Decision ${target}: ${String(e?.message ?? e)}`, at: Date.now() };
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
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

  onKey(e, cx) {
    const key = String(e?.key ?? "");
    if (this.decisionInputFocused) {
      if (key === "escape") {
        this.decisionInput?.blur();
        this.decisionInputFocused = false;
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    if (key === "r") {
      this.refresh(cx, { fresh: true });
      cx.stop_propagation();
    }
  }

  render(cx) {
    const t = theme();
    const c = palette(t);
    const d = this.data;
    const ceo = this.ceoState();
    const items = this.pendingDecisions();
    const activeItem = this.activeDecisionItem();
    const allLanes = d?.lanes ?? [];
    const activeLanes = allLanes
      .filter((l) => !LANE_TERMINAL.has(String(l.status ?? "").toUpperCase()) || String(l.status ?? "").toUpperCase() === "HELD")
      .sort((a, b) => laneStatus(a, c).urgency - laneStatus(b, c).urgency || num(b.updated_at) - num(a.updated_at));
    const heldCount = allLanes.filter((l) => String(l.status ?? "").toUpperCase() === "HELD").length;
    const fleet = d?.fleet ?? [];
    const recent = this.recentDecisions();

    return v_flex()
      .id("factory-decisions")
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
              .bg(alpha(items.length ? c.alert : c.teal, 0.2))
              .border_1()
              .border_color(alpha(items.length ? c.alert : c.teal, 0.5))
              .flex()
              .items_center()
              .justify_center()
              .text_color(items.length ? c.alert : c.teal)
              .font_bold()
              .child("D"),
          )
          .child(
            v_flex()
              .child(div().text_size(14).font_semibold().child("Factory Decisions"))
              .child(div().text_size(10).text_color(t.dim).child(d ? `${items.length} pending · ${activeLanes.length} active/held lanes` : "factory-ctl hq-snapshot")),
          )
          .child(
            h_flex()
              .id("fd-ceo-pill")
              .gap(6)
              .items_center()
              .px(10)
              .h(26)
              .rounded(999)
              .bg(alpha(ceo.blocked ? c.alert : c.ok, 0.14))
              .border_1()
              .border_color(alpha(ceo.blocked ? c.alert : c.ok, 0.45))
              .when(Boolean(ceo.address), (el) => el.cursor_pointer().on_click(() => run("agent.focus", { terminal: ceo.address })))
              .child(dot(ceo.blocked ? c.alert : ceo.status === "working" ? c.working : c.ok))
              .child(div().text_size(11).font_medium().text_color(ceo.blocked ? c.alert : c.ok).child(ceo.blocked ? "CEO blocked" : "CEO ok")),
          )
          .when(heldCount > 0, (el) => el.child(pill(`⏸ ${heldCount} held`, c.warn)))
          .child(div().flex_1())
          .child(div().text_size(11).text_color(t.dim).child(this.loading ? "syncing…" : this.lastOk ? `updated ${fmtAgo(this.lastOk / 1000)} ago` : ""))
          .child(this.button(t, "fd-cli", "CLI Session", { tone: c.teal, onClick: () => this.openCliSession() }))
          .child(this.button(t, "fd-hq", "Factory HQ", { tone: c.violet, onClick: () => run("mod.open", { name: "factory-hq" }) }))
          .child(this.button(t, "fd-refresh", "Refresh", { onClick: (_e, cx) => this.refresh(cx, { fresh: true }), disabled: this.loading })),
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
          h_flex().id("fd-flash").mx(16).mt(10).px(12).py(6).gap(8).items_center().rounded(8)
            .bg(alpha(this.flash.ok ? c.ok : c.alert, 0.12)).cursor_pointer()
            .on_click((_e, cx) => { this.flash = null; cx.notify(); })
            .child(dot(this.flash.ok ? c.ok : c.alert))
            .child(div().flex_1().min_w(0).truncate().text_color(this.flash.ok ? c.ok : c.alert).child(this.flash.text)),
        ),
      )
      .child(
        v_flex()
          .id("fd-body")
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
                    const issues = num(h.open_alerts) + num(h.blocked_lanes);
                    const tone = !ok ? c.warn : issues > 0 ? c.alert : num(h.active_lanes) > 0 ? c.working : c.ok;
                    return pill(ok ? `${h.machine} · ${num(h.active_lanes)}L${issues ? ` · ▲${issues}` : ""}` : `${h.machine} (offline)`, tone, { size: 10 });
                  }),
                ),
            ),
          )
          .child(
            card(t, {
              title: `Pending Operator Decisions (${items.length})`,
              accent: items.length ? c.alert : c.ok,
              right: div().text_size(11).text_color(t.dim).child("Durable · delivered to CEO / Proactive even while busy/rotating"),
              body: !activeItem
                ? h_flex().gap(8).items_center().py(8).child(dot(c.ok)).child(div().text_color(t.muted).child("All clear — waiting for operator decisions."))
                : this.composer(t, c, items, activeItem, allLanes, cx),
            }),
          )
          .child(
            card(t, {
              title: `Live Lanes & Watchers (${activeLanes.length} active/held)`,
              accent: c.working,
              body: activeLanes.length
                ? v_flex().gap(5).children(
                    activeLanes.map((l) => {
                      const st = laneStatus(l, c);
                      const sp = this.laneSpace(l);
                      return h_flex()
                        .id(`fd-lane-${l.lane_id}`)
                        .gap(8)
                        .px(10)
                        .py(7)
                        .items_center()
                        .rounded(8)
                        .bg(t.raised)
                        .child(div().w(190).flex_none().font_semibold().truncate().child(l.lane_id))
                        .child(div().w(44).flex_none().text_size(10).text_color(t.dim).child(STAGE_SHORT[l.stage] ?? l.stage ?? ""))
                        .child(pill(`${st.icon} ${st.label}`, st.color, { size: 10 }))
                        .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(l.blocker_summary || l.repo_name || ""))
                        .when(Boolean(sp), (el) => el.child(this.button(t, `fd-sp-${l.lane_id}`, "Open", { onClick: () => run("space.select", { id: sp.id }) })));
                    }),
                  )
                : div().py(6).text_size(12).text_color(t.dim).child("No active or held lanes."),
            }),
          )
          .child(
            card(t, {
              title: `Recent Decisions (${recent.length})`,
              accent: c.violet,
              body: recent.length
                ? v_flex().gap(5).children(
                    recent.slice(0, 8).map((rd, idx) => {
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
                        .child(div().w(180).flex_none().text_size(11).font_medium().truncate().child(rd.lane_id || rd.alert_id || rd.decision_id || "?"))
                        .when(Boolean(rd.option), (el) => el.child(pill(`Opt ${rd.option}`, c.violet, { size: 10 })))
                        .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(rd.decision || rd.title || ""));
                    }),
                  )
                : div().py(6).text_size(12).text_color(t.dim).child("No operator decisions recorded yet."),
            }),
          ),
      );
  }

  composer(t, c, items, activeItem, allLanes, cx) {
    const selOpt = this.selectedDecisionOption(activeItem);
    const linkedLane = activeItem.lane_id ? allLanes.find((l) => l.lane_id === activeItem.lane_id) : null;
    const linkedSpace = linkedLane ? this.laneSpace(linkedLane) : null;
    const bodyLines = String(activeItem.body ?? "").replace(/\\r\\n/g, "\n").replace(/\\n/g, "\n").split("\n").map((ln) => ln.trimEnd()).filter((ln, i, arr) => ln.length > 0 || (i > 0 && arr[i - 1].length > 0));
    const busyKey = `submit-${activeItem.alert_id || activeItem.lane_id || activeItem.target}`;
    const isBusy = this.busyAction === busyKey;

    return v_flex()
      .gap(10)
      .when(items.length > 1, (el) =>
        el.child(
          h_flex().flex_wrap().gap(6).children(
            items.map((it, idx) => {
              const chosen = it.target === activeItem.target;
              return h_flex()
                .id(`fd-pick-${idx}`)
                .px(8)
                .h(24)
                .items_center()
                .rounded(6)
                .cursor_pointer()
                .bg(chosen ? alpha(c.violet, 0.22) : t.raised)
                .border_1()
                .border_color(chosen ? c.violet : t.border)
                .text_size(11)
                .text_color(chosen ? c.violet : t.muted)
                .on_click((_e, cx2) => { this.decisionTarget = it.target; cx2.notify(); })
                .child(`${idx + 1}. ${it.lane_id || it.target}`);
            }),
          ),
        ),
      )
      .child(
        h_flex().gap(8).items_center().flex_wrap()
          .child(pill(activeItem.release_id || activeItem.alert_id || activeItem.target, String(activeItem.target_agent || "").toLowerCase() === "deploy" ? c.ok : c.alert))
          .child(pill(`→ ${String(activeItem.target_agent || "ceo").toUpperCase()}`, String(activeItem.target_agent || "").toLowerCase() === "deploy" ? c.ok : String(activeItem.target_agent || "").toLowerCase() === "proactive" ? c.teal : c.violet))
          .when(Boolean(activeItem.lane_id), (el) => el.child(pill(activeItem.lane_id, c.info)))
          .when(Boolean(activeItem.repo), (el) => el.child(pill(activeItem.repo, t.muted)))
          .when(Boolean(activeItem.created_at), (el) => el.child(div().text_size(10).text_color(t.dim).child(`${fmtAgo(activeItem.created_at)} ago`)))
          .child(div().flex_1())
          .when(Boolean(linkedSpace), (el) => el.child(this.button(t, `fd-open-${activeItem.target}`, "Open space", { onClick: () => run("space.select", { id: linkedSpace.id }) })))
          .when(Boolean(activeItem.alert_id), (el) => el.child(this.button(t, `ack-${activeItem.alert_id}`, "Ack only", { tone: c.warn, confirm: true, onClick: (_e, cx2) => this.ackAlert(activeItem.alert_id, cx2) }))),
      )
      .child(div().text_size(13).font_semibold().child(activeItem.title || activeItem.target))
      .when(bodyLines.length > 0, (el) =>
        el.child(
          v_flex().p(10).gap(4).rounded(8).bg(t.raised).border_1().border_color(t.border).children(
            bodyLines.map((ln) => {
              const isRec = /^recommended\s*:/i.test(ln.trim());
              return div().text_size(12).text_color(isRec ? c.ok : t.foreground).when(isRec, (e2) => e2.font_medium()).child(ln);
            }),
          ),
        ),
      )
      .when(Array.isArray(activeItem.options) && activeItem.options.length > 0, (el) =>
        el.child(
          v_flex().gap(6).children(
            activeItem.options.map((opt) => {
              const chosen = selOpt === opt.key;
              const isRec = activeItem.recommended_key === opt.key;
              return h_flex()
                .id(`fd-opt-${activeItem.target}-${opt.key}`)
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
                .on_click((_e, cx2) => {
                  this.decisionOptionByTarget.set(activeItem.target, chosen ? null : opt.key);
                  cx2.notify();
                })
                .child(pill(chosen ? `● ${opt.key}` : opt.key, chosen ? c.violet : isRec ? c.ok : t.muted))
                .child(div().flex_1().min_w(0).text_size(12).child(opt.label))
                .when(isRec, (el2) => el2.child(pill("Recommended", c.ok, { size: 10 })));
            }),
          ),
        ),
      )
      .child(
        h_flex().gap(8).items_center()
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
            this.button(t, busyKey, isBusy ? "Sending…" : selOpt ? `Submit Option ${selOpt}` : "Submit Decision", {
              tone: c.ok,
              disabled: isBusy,
              onClick: (_e, cx2) => this.submitDecision(activeItem, cx2),
            }),
          ),
      );
  }
}
