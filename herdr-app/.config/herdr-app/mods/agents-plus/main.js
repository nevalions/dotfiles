import { View, div, image, svg } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { agents, terminals, panes, focused, spaces, run, theme, shared, setShared, setAgentOrder, openOverlay, closeOverlay, props, window, layout } from "herdr";

function find(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = find(child, id);
    if (found) return found;
  }
  return null;
}

const narrow = () => (find(layout(), "sidebar")?.size?.px ?? Infinity) < 160;

function toggleSidebar() {
  const width = find(layout(), "sidebar")?.size?.px;
  if (!narrow()) setShared("sidebar.width", width);
  setShared("sidebar.collapsed", !narrow());
  run("layout.resize", { id: "sidebar", px: narrow() ? (shared("sidebar.width") ?? 268) : window()?.platform === "macos" ? 76 : 44 });
}

const clean = (s) => (s ?? "").replace(/^(?:\[ [!.] \] |[✋⏳]\uFE0F?(?=\s)|(?!(?:\p{Emoji}\uFE0F|[#*]\u20E3))[^\p{L}\p{N}\p{Ps}\p{Pi}\p{Emoji_Presentation}])+/u, "").trim();

const FACTORY_AGENT_NAME_RE = /^(?:brain|build|orch)-|^(?:ceo|proactive)$/i;
const FACTORY_SPACE_NAMES = new Set(["factory-hq", "factory-proactive", "factory-worker", "factory-decisions", "factory-deployments"]);
const FACTORY_CONSOLE_SESSIONS = {
  "factory-decisions": {
    paneName: "decisions",
    title: "Decisions CLI",
    glyph: "D",
    mod: "factory-decisions",
    guiTooltip: "Open Factory Decisions GUI",
    alertBadge: "DECIDE",
    idleBadge: "CLI",
  },
  "factory-deployments": {
    paneName: "deployments",
    title: "Deployments CLI",
    glyph: "R",
    mod: "factory-deployments",
    guiTooltip: "Open Factory Deployments GUI",
    alertBadge: "FAIL",
    idleBadge: "LIVE",
  },
};

export function isFactoryTerminal(addr, termMap, spaceName = null, paneName = null) {
  let cur = addr ? termMap.get(addr) : null;
  const seen = new Set();
  while (cur && !seen.has(cur.address)) {
    seen.add(cur.address);
    const labels = cur.labels;
    if (labels && (labels["factory.agent"] || labels["factory.pipeline"])) return true;
    const tName = cur.name ?? "";
    if (FACTORY_AGENT_NAME_RE.test(tName)) return true;
    if (!cur.parent) break;
    cur = termMap.get(cur.parent);
  }
  if (paneName && FACTORY_AGENT_NAME_RE.test(paneName)) return true;
  if (spaceName && FACTORY_SPACE_NAMES.has(spaceName)) return true;
  return false;
}

const PERM_COLOR = "#fab387";

export function displayStatus(rawStatus, isFactory, isPermission = false) {
  if (!isFactory) return rawStatus;
  if (rawStatus === "blocked" || rawStatus === "error") return isPermission ? "permission" : "blocked";
  if (rawStatus === "working") return "factory_working";
  if (rawStatus === "done" || rawStatus === "idle") return "factory_idle";
  return rawStatus;
}

function statusTone(t, st) {
  if (st === "permission") return PERM_COLOR;
  if (st === "factory_working" || st === "factory") return t.ansi6 ?? "#94e2d5";
  if (st === "factory_idle") return t.dim;
  return t[st] ?? t.dim;
}

export function summarizeAgents(rawAgents, termMap = new Map()) {
  const seen = new Set();
  const hosts = new Set();
  let working = 0;
  let blocked = 0;
  let factory = 0;
  let factoryWorking = 0;
  let personal = 0;
  let personalWorking = 0;
  const record = (addr, rawStatus, isFactory) => {
    if (!addr || seen.has(addr)) return;
    seen.add(addr);
    hosts.add(addr.includes("/") ? addr.split("/", 1)[0] : "local");
    const st = String(rawStatus ?? "").toLowerCase();
    const isWork = st === "working";
    const isBlk = st === "blocked" || st === "error";
    if (isWork) working += 1;
    if (isBlk) blocked += 1;
    if (isFactory) {
      factory += 1;
      if (isWork) factoryWorking += 1;
    } else {
      personal += 1;
      if (isWork) personalWorking += 1;
    }
  };
  for (const a of rawAgents ?? []) {
    if (!a || a.isFactoryConsole) continue;
    const isFac = Boolean(a.isFactory ?? isFactoryTerminal(a.address, termMap, a.space_name, a.pane_name));
    record(a.address, a.status, isFac);
  }
  const vals = termMap instanceof Map ? termMap.values() : [];
  for (const k of vals) {
    if (!k || !k.parent || k.state !== "live") continue;
    const st = String(k.status ?? "").toLowerCase();
    if (!["working", "idle", "done", "blocked", "error"].includes(st)) continue;
    const isFac = isFactoryTerminal(k.address, termMap, null, k.name);
    record(k.address, st, isFac);
  }
  return {
    online: seen.size,
    working,
    blocked,
    factory,
    factoryWorking,
    personal,
    personalWorking,
    hosts: hosts.size,
  };
}

function leadPanes(all) {
  const leads = new Map();
  for (const p of all) {
    if (!p.terminal) continue;
    const current = leads.get(p.tab);
    if (!current || (!current.program?.agent && (p.program?.agent || (!current.focused && p.focused)))) leads.set(p.tab, p);
  }
  return leads;
}

function title(tab, l) {
  const prog = l?.program?.name;
  const live = clean(l?.title);
  const path = /^[~/]|^[A-Za-z]:\\/.test((l?.title ?? "").replace(/^[^\p{L}\p{N}~/]+/u, ""));
  const telling = live && live !== (l?.terminal ?? l?.address) && live !== prog && !path && !live.includes("@") && live.toLowerCase() !== l?.program?.key;
  return (tab.name === prog || !tab.named) && telling ? live : tab.name;
}

const RANK = { permission: 7, blocked: 6, done: 5, working: 4, factory_working: 3, factory_idle: 2, idle: 1 };
const SUB_RANK = { working: 3, done: 2, idle: 1 };
const SORTS = [
  { id: "priority", label: "Priority", icon: "clock" },
  { id: "grouped", label: "Grouped by space", icon: "layers" },
];
const sortOf = () => SORTS.find((s) => s.id === shared("agents.sort")) ?? SORTS[0];
const SECTION = { 7: "Needs permission", 6: "Needs you", 5: "Done", 4: "Working", 3: "Factory working", 2: "Factory idle", 1: "Idle" };
const SECTION_STATUS = { 7: "permission", 6: "blocked", 5: "done", 4: "working", 3: "factory_working", 2: "factory_idle" };

const kidStatus = (k, listedEff, termMap) => {
  if (listedEff.has(k.address)) return listedEff.get(k.address);
  const s = k.status;
  if (s === "error") return "blocked";
  if (isFactoryTerminal(k.address, termMap, null, k.name)) {
    return displayStatus(s, true);
  }
  return s === "done" ? "idle" : s;
};

function duration(ms) {
  const m = Math.floor(ms / 60000);
  if (m < 1) return "<1m";
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  return h < 24 ? `${h}h` : `${Math.floor(h / 24)}d`;
}

function icon(p, size, color) {
  if (!p?.icon) return null;
  return p.tint ? svg(p.icon).size(size).flex_none().text_color(color) : image(p.icon).w(size).h(size).flex_none();
}

export default class AgentsPlus extends View {
  init(_props, cx) {
    if (props()?.sortMenu) return;
    this.folded = new Set();
    try { this.changed = JSON.parse(localStorage.getItem("changed") ?? "{}"); } catch { this.changed = {}; }
    if (!this.changed || typeof this.changed !== "object" || Array.isArray(this.changed)) this.changed = {};
    try { this.pendingPins = JSON.parse(localStorage.getItem("pins") ?? "[]"); } catch { this.pendingPins = []; }
    if (!Array.isArray(this.pendingPins)) this.pendingPins = [];
    if (!this.pendingPins.length) localStorage.removeItem("pins");
    this.migratingPins = new Set();
    cx.timer.every(30000, (cx) => cx.notify());
  }

  track(list, now) {
    let dirty = false;
    for (const a of list) {
      const s = a.status === "done" ? "idle" : a.status;
      if (this.changed[a.address]?.s === s) continue;
      this.changed[a.address] = { s, at: now };
      dirty = true;
    }
    if (!dirty) return;
    const listed = new Set(list.map((a) => a.address));
    for (const [k, c] of Object.entries(this.changed)) if (!listed.has(k) && now - c.at > 30 * 86400000) delete this.changed[k];
    localStorage.setItem("changed", JSON.stringify(this.changed));
  }

  migratePins(all) {
    const listed = new Map(all.filter((t) => t.state === "live").map((t) => [t.address, t]));
    const pending = this.pendingPins.filter((address) => {
      const terminal = listed.get(address);
      if (!terminal) return true;
      if (terminal.labels?.["herdr.pinned"]) return false;
      if (!this.migratingPins.has(address)) {
        this.migratingPins.add(address);
        run("terminal.pin", { terminal: address, pinned: true });
      }
      return true;
    });
    if (pending.length === this.pendingPins.length) return;
    this.pendingPins = pending;
    if (pending.length) localStorage.setItem("pins", JSON.stringify(pending));
    else localStorage.removeItem("pins");
  }

  since(a) {
    return this.changed[a.address]?.at ?? 0;
  }

  rank(a) {
    return RANK[a.effectiveStatus ?? a.status] ?? 0;
  }

  sortMenu(t) {
    const on = sortOf().id;
    return v_flex()
      .w_full()
      .p(5)
      .bg(t.popover)
      .text_size(12.8)
      .child(div().px(8).pt(4).pb(6).text_size(11).text_color(t.dim).child("Sort agents"))
      .children(SORTS.map((s) => h_flex()
        .id(`sort-${s.id}`)
        .h(31)
        .px(8)
        .gap(9)
        .rounded(7)
        .items_center()
        .text_color(t.foreground)
        .hover((el) => el.bg(t.hover))
        .on_click(() => {
          setShared("agents.sort", s.id);
          closeOverlay(props().overlay);
        })
        .child(svg(`mods/workspace-chrome/${s.icon}.svg`).size(14).flex_none().text_color(t.muted))
        .child(div().flex_1().child(s.label))
        .when(s.id === on, (el) => el.child(svg("mods/workspace-chrome/check.svg").size(14).flex_none().text_color(t.foreground)))));
  }

  peek(addr) {
    run("terminal.peek", { terminal: addr });
  }

  tree(all, addr, lead = []) {
    const kids = all.filter((k) => k.parent === addr && k.state === "live");
    return kids.flatMap((k, i) => {
      const last = i === kids.length - 1;
      return [
        { t: k, lines: [...lead, last ? "└" : "├"] },
        ...this.tree(all, k.address, [...lead, last ? "" : "│"]),
      ];
    });
  }

  subRow(t, s, shown, compact) {
    const k = s.t;
    const st = kidStatus(k, this.listedEff, this.termMap);
    const pic = icon(k.program, 14, t.foreground);
    const on = k.address === shown;
    return h_flex()
      .id(`sub-${k.address}`)
      .pl(39)
      .pr(8)
      .rounded(8)
      .h(26)
      .flex_none()
      .gap(0)
      .items_center()
      .text_size(12.5)
      .when(on, (el) => el.bg(t.raised))
      .hover((s) => s.bg(t.hover))
      .on_click(() => (this.listedEff.has(k.address) ? run("pane.focus", { terminal: k.address }) : this.peek(k.address)))
      .children(s.lines.map((l) => div().self_start().mt(-4).w(9).h(17).mr(4).flex_none()
        .when(Boolean(l), (el) => el.border_l(1.5).border_color(t.input))
        .when(l === "└" || l === "├", (el) => el.border_b(1.5).rounded_bl(6))))
      .when(Boolean(pic), (el) => el.child(div().mr(8).child(pic)))
      .child(div().flex_1().truncate().text_color(on ? t.foreground : t.muted).child(k.name || k.template || k.program?.name || k.address))
      .child(this.status(t, { status: k.status, effectiveStatus: st }, compact));
  }

  status(t, a, compact = false) {
    const eff = a.effectiveStatus ?? a.status;
    const color = statusTone(t, eff);
    if (eff === "working") return svg("mods/workspace-chrome/spinner.svg").size(12).mx(1).flex_none().text_color(t.working).spin(900);
    if (eff === "permission" && compact) return div().size(14).flex_none().rounded(4).bg(PERM_COLOR + "28").text_size(10.5).font_bold().text_color(PERM_COLOR).flex().items_center().justify_center().child("P");
    if (eff === "permission") return div().flex_none().px(6).h(18).rounded(5).bg(PERM_COLOR + "26").text_size(10.5).font_semibold().text_color(PERM_COLOR).flex().items_center().child("PERM");
    if (eff === "blocked" && a.isFactoryConsole && !compact) return div().flex_none().px(6).h(18).rounded(5).bg(t.blocked + "26").text_size(10.5).font_semibold().text_color(t.blocked).flex().items_center().child(a.consoleBadge || "ALERT");
    if (eff === "blocked" && compact) return div().size(14).flex_none().rounded(4).bg(t.blocked + "26").text_size(10.5).font_bold().text_color(t.blocked).flex().items_center().justify_center().child("!");
    if (eff === "blocked") return div().flex_none().px(6).h(18).rounded(5).bg(t.blocked + "26").text_size(10.5).font_semibold().text_color(t.blocked).flex().items_center().child(a.consoleBadge || "Needs you");
    if (eff === "factory_working" || eff === "factory_idle" || eff === "factory") {
      if (a.isFactoryConsole) {
        const conColor = a.consoleWarn ? (t.ansi3 ?? "#f9e2af") : (t.ansi6 ?? "#94e2d5");
        if (compact) return div().size(7).mx(3).flex_none().rounded(4).bg(conColor);
        return div().flex_none().px(6).h(18).rounded(5).bg(conColor + "20").text_size(10.5).font_medium().text_color(conColor).flex().items_center().child(a.consoleBadge || "CLI");
      }
      if (eff === "factory_working" || a.status === "working") {
        const spin = svg("mods/workspace-chrome/spinner.svg").size(12).mx(1).flex_none().text_color(t.working).spin(900);
        if (compact) return spin;
        return h_flex().flex_none().px(6).h(18).rounded(5).gap(4).bg(color + "20").text_size(10.5).font_medium().text_color(color).items_center()
          .child(svg("mods/workspace-chrome/spinner.svg").size(10).flex_none().text_color(t.working).spin(900))
          .child("Factory");
      }
      if (!compact) {
        return div().flex_none().px(6).h(18).rounded(5).bg((t.dim) + "20").text_size(10.5).font_medium().text_color(t.dim).flex().items_center().child("Factory");
      }
      if (a.status === "done") return div().size(7).mx(3).flex_none().rounded(4).bg(t.dim);
      return div().size(7).mx(3).flex_none().rounded(4).border(1.5).border_color(t.dim);
    }
    if (eff === "idle") return div().size(7).mx(3).flex_none().rounded(4).border(1.5).border_color(t.idle ?? t.dim);
    return div().size(7).mx(3).flex_none().rounded(4).bg(eff === "done" ? color : t.dim + "00");
  }

  render(cx) {
    const t = theme();
    if (props()?.sortMenu) return this.sortMenu(t);
    const collapsed = narrow();
    const sort = sortOf();
    const all = terminals();
    this.termMap = new Map(all.map((term) => [term.address, term]));
    const allSpaces = spaces();
    const allPanes = panes();
    const spaceBadges = shared("spaces-plus.badges") ?? {};
    const permPanesRaw = shared("spaces-plus.permPanes");
    const permPanes = new Set(Array.isArray(permPanesRaw) ? permPanesRaw : []);
    let list = agents().map((a) => {
      const factory = isFactoryTerminal(a.address, this.termMap, a.space_name, a.pane_name);
      const isPerm =
        factory &&
        (a.status === "blocked" || a.status === "error") &&
        (String(a.status_kind ?? "").toLowerCase() === "permission" ||
          permPanes.has(a.address) ||
          (a.pane && permPanes.has(a.pane)) ||
          spaceBadges[a.space]?.key === "factory_perm");
      return { ...a, isFactory: factory, isPermission: isPerm, effectiveStatus: displayStatus(a.status, factory, isPerm) };
    });
    const coveredSpaces = new Set(list.map((a) => a.space));
    for (const sp of allSpaces) {
      const spKey = String(sp?.name ?? "").trim().toLowerCase();
      const spec = FACTORY_CONSOLE_SESSIONS[spKey];
      if (!spec || coveredSpaces.has(sp.id)) continue;
      const tabIds = new Set((sp.tabs ?? []).map((tb) => tb.id));
      const conPane = allPanes.find((p) => tabIds.has(p.tab)) ?? null;
      const badge = spaceBadges[sp.id] ?? null;
      const isAlert = badge?.key === "factory_alert";
      const isWarn = badge?.key === "factory_warn";
      const mach = sp.machine || (String(sp.id ?? "").includes("/") ? String(sp.id).split("/", 1)[0] : null);
      const addr = conPane?.terminal || (mach ? `${mach}/${spec.paneName}` : spec.paneName);
      list.push({
        address: addr,
        pane: conPane?.pane ?? null,
        tab: conPane?.tab ?? sp.tabs?.[0]?.id ?? null,
        space: sp.id,
        space_name: sp.name || spKey,
        pane_name: spec.paneName,
        title: spec.title,
        status: isAlert ? "blocked" : "idle",
        effectiveStatus: isAlert ? "blocked" : "factory_idle",
        focused: Boolean(sp.active || conPane?.focused),
        pinned: false,
        seq: 0,
        isFactory: true,
        isFactoryConsole: true,
        consoleGlyph: spec.glyph,
        consoleMod: spec.mod,
        consoleGuiTooltip: spec.guiTooltip,
        consoleWarn: isWarn,
        consoleBadge: badge?.text || (isAlert ? spec.alertBadge : spec.idleBadge),
        program: null,
      });
    }
    this.listedEff = new Map(list.map((a) => [a.address, a.effectiveStatus]));
    const summary = summarizeAgents(list, this.termMap);
    const summaryText = summary.online
      ? `${summary.working} working · ${summary.online} online · ${summary.hosts} ${summary.hosts === 1 ? "host" : "hosts"}`
      : "0 online";
    const summaryTip = `Factory ${summary.factoryWorking}/${summary.factory} · Personal ${summary.personalWorking}/${summary.personal}${summary.blocked ? ` · ${summary.blocked} blocked` : ""}`;
    this.migratePins(all);
    const shown = focused()?.agent;
    const now = Date.now();
    this.track(list, now);
    const nested = new Set(collapsed ? [] : list.flatMap((a) => this.tree(all, a.address).map((s) => s.t.address)));
    list = list.filter((a) => a.pinned || !nested.has(a.address));
    const tabCounts = new Map();
    for (const a of list) tabCounts.set(a.tab, (tabCounts.get(a.tab) ?? 0) + 1);
    const byPriority = sort.id === "priority";
    const kidRank = (k) => {
      const s = kidStatus(k, this.listedEff, this.termMap);
      return RANK[s === "done" ? "idle" : s] ?? 0;
    };
    const urgency = new Map(list.map((a) => [a.address, Math.max(this.rank(a), ...this.tree(all, a.address).map((s) => kidRank(s.t)))]));
    const rankOf = (a) => urgency.get(a.address);
    const subRankOf = (a) => SUB_RANK[a.status] ?? 0;
    if (byPriority) list = [...list].sort((x, y) => rankOf(y) - rankOf(x) || subRankOf(y) - subRankOf(x) || this.since(y) - this.since(x) || y.seq - x.seq);
    const pinned = list.filter((a) => a.pinned);
    const rest = list.filter((a) => !a.pinned);
    list = [...pinned, ...rest];
    setAgentOrder(list.filter((a) => !a.isFactoryConsole).map((a) => a.address));

    const withKids = (a, i) => {
      const subs = collapsed ? [] : this.tree(all, a.address);
      const r = row(a, i, subs);
      if (this.folded.has(a.address)) return [r];
      return [r, ...subs.map((s) => this.subRow(t, s, shown, byPriority))];
    };

    const fold = (a, subs) => {
      const sts = subs.map((s) => kidStatus(s.t, this.listedEff, this.termMap));
      const top = sts.reduce((m, s) => ((RANK[s] ?? 0) > (RANK[m] ?? 0) ? s : m), null);
      const open = !this.folded.has(a.address);
      return div()
        .id(`fold-${a.address}`)
        .h(18)
        .px(3)
        .gap(3)
        .flex()
        .items_center()
        .rounded(4)
        .text_size(11)
        .text_color(open ? t.dim : statusTone(t, top))
        .cursor_pointer()
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
        .on_click((_e, cx) => {
          cx.stop_propagation();
          open ? this.folded.add(a.address) : this.folded.delete(a.address);
          cx.notify();
        })
        .child(svg(`mods/workspace-chrome/chevron-${open ? "down" : "right"}.svg`).size(11).flex_none())
        .when(!open, (el) => el.child(String(subs.length)));
    };

    const leads = leadPanes(allPanes);
    const tabs = new Map(allSpaces.flatMap((s) => s.tabs).map((tab) => [tab.id, tab]));
    const labels = new Map(list.map((a) => {
      const tab = tabs.get(a.tab);
      const many = tabCounts.get(a.tab) > 1;
      return [a.address, tab ? title(many ? { ...tab, named: false } : tab, many ? a : leads.get(a.tab)) : (a.title || a.program?.name || "")];
    }));
    const label = (a) => labels.get(a.address);
    const detail = new Map(list.map((a) => [a.address, /^\d+$/.test(label(a)) ? null : label(a)]));
    const seen = {};
    for (const a of list) { const k = `${a.space_name}\u0000${detail.get(a.address) ?? ""}`; seen[k] = (seen[k] ?? 0) + 1; }
    for (const a of list) {
      if (detail.get(a.address) == null && seen[`${a.space_name}\u0000`] > 1) detail.set(a.address, label(a));
    }

    const row = (a, i, subs = []) => {
      const pic = icon(a.program, 16, t.foreground);
      const more = detail.get(a.address);
      const machine = a.address.includes("/") ? a.address.split("/")[0] : null;
      if (collapsed) {
        return h_flex()
          .id(`ag-${a.address}`)
          .h(26)
          .mx(6)
          .px(2)
          .rounded(6)
          .flex_none()
          .items_center()
          .gap(4)
          .when(a.focused, (el) => el.bg(t.selected))
          .hover((s) => s.bg(t.hover))
          .on_click(() => run("pane.focus", { pane: a.pane }))
          .child(div().flex_1().min_w(0).whitespace_nowrap().text_right().text_color(a.focused ? t.foreground : t.muted).child(String(i + 1)))
          .child(h_flex().w(14).flex_none().items_center().justify_center().child(this.status(t, a, true)));
      }
      const when = this.since(a);
      const mutedRow = (a.effectiveStatus === "idle" || (a.effectiveStatus === "factory_idle" && a.status === "idle")) && !a.focused;
      const isPinned = a.pinned;
      const pin = div()
        .id(`pin-${a.address}`)
        .flex_none()
        .p(2)
        .rounded(4)
        .text_color(t.dim)
        .cursor_pointer()
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
        .tooltip(isPinned ? "Unpin" : "Pin to the top")
        .on_click((_e, cx) => {
          cx.stop_propagation();
          run("terminal.pin", { terminal: a.address, pinned: !isPinned });
          this.hovered = null;
          cx.notify();
        })
        .child(svg(`mods/workspace-chrome/${isPinned ? "pin-off" : "pin"}.svg`).size(13));
      const full = byPriority || isPinned;
      const name = full ? a.space_name || label(a) : more ?? (/^\d+$/.test(label(a)) ? a.program?.name || label(a) : label(a));
      return h_flex()
        .id(`ag-${a.address}`)
        .px(8)
        .h(30)
        .flex_none()
        .rounded(8)
        .items_center()
        .gap(9)
        .when(a.focused, (el) => el.bg(t.selected))
        .cursor_pointer()
        .hover((s) => s.bg(t.hover))
        .on_hover((on, cx) => {
          if (on) this.hovered = a.address;
          else if (this.hovered === a.address) this.hovered = null;
          cx.notify();
        })
        .on_click(() => (a.isFactoryConsole ? run("space.select", { id: a.space }) : run("pane.focus", { pane: a.pane })))
        .when(a.isFactoryConsole && !pic, (el) =>
          el.child(
            div()
              .size(16)
              .flex_none()
              .rounded(4)
              .bg((a.effectiveStatus === "blocked" ? t.blocked : a.consoleWarn ? (t.ansi3 ?? "#f9e2af") : (t.ansi6 ?? "#94e2d5")) + "28")
              .text_size(10)
              .font_bold()
              .text_color(a.effectiveStatus === "blocked" ? t.blocked : a.consoleWarn ? (t.ansi3 ?? "#f9e2af") : (t.ansi6 ?? "#94e2d5"))
              .flex()
              .items_center()
              .justify_center()
              .child(a.consoleGlyph || "D"),
          ),
        )
        .when(Boolean(pic), (el) => el.child(div().id(`agent-fold-${a.address}`)
          .when(subs.length > 0, (el) => el.on_click((_e, cx) => {
            cx.stop_propagation();
            this.folded.has(a.address) ? this.folded.delete(a.address) : this.folded.add(a.address);
            cx.notify();
          })).child(pic)))
        .child(h_flex().flex_1().min_w(0).gap(5).items_center()
          .child(div().min_w(0).max_w(full && more ? 120 : 200).truncate().text_color(mutedRow ? t.muted : t.foreground).child(name))
          .when(full && Boolean(more), (el) => el.child(div().flex_1().min_w(0).truncate().text_color(t.dim).child(`\u00b7 ${more}`))))
        .when(Boolean(machine), (el) => el.child(div().text_size(10).text_color(t.dim).child(machine)))
        .when(subs.length > 0, (el) => el.child(fold(a, subs)))
        .when(this.hovered === a.address && !a.isFactoryConsole, (el) => el.child(pin))
        .when(this.hovered === a.address && a.isFactoryConsole, (el) =>
          el.child(
            div()
              .id(`con-gui-${a.space}`)
              .flex_none()
              .px(5)
              .h(18)
              .rounded(4)
              .bg(t.raised)
              .text_size(10)
              .text_color(t.foreground)
              .flex()
              .items_center()
              .cursor_pointer()
              .hover((s) => s.bg(t.accent).text_color(t.solid_foreground ?? "#11111b"))
              .tooltip(a.consoleGuiTooltip || "Open GUI")
              .on_click((_e, cx) => {
                cx.stop_propagation();
                run("mod.open", { name: a.consoleMod || "factory-decisions" });
              })
              .child("GUI"),
          ),
        )
        .when(this.hovered !== a.address && Boolean(when) && !a.isFactoryConsole, (el) => el.child(div().flex_none().text_size(11).text_color(t.dim).child(duration(now - when))))
        .child(this.status(t, a, a.isFactoryConsole ? false : (byPriority && !isPinned)));
    };

    const groups = pinned.length ? [{ id: "pinned", label: "Pinned", status: null, members: pinned }] : [];
    for (const a of rest) {
      const r = rankOf(a) || RANK.idle;
      const id = byPriority ? `sec-${r}` : `sp-${a.space}`;
      if (groups.at(-1)?.id === id) groups.at(-1).members.push(a);
      else groups.push({ id, label: byPriority ? SECTION[r] : a.space_name || "", status: byPriority ? SECTION_STATUS[r] : null, members: [a] });
    }

    const header = (g) => {
      const open = !this.folded.has(g.id);
      const top = g.members.reduce((m, a) => ((RANK[a.effectiveStatus] ?? 0) > (RANK[m] ?? 0) ? a.effectiveStatus : m), null);
      const topRaw = g.members.reduce((m, a) => ((SUB_RANK[a.status] ?? 0) > (SUB_RANK[m] ?? 0) ? a.status : m), "idle");
      return h_flex()
        .id(g.id)
        .px(8)
        .pt(8)
        .h(30)
        .flex_none()
        .gap(6)
        .items_center()
        .text_size(11)
        .font_medium()
        .cursor_pointer()
        .hover((s) => s.text_color(t.foreground))
        .on_click((_e, cx) => {
          open ? this.folded.add(g.id) : this.folded.delete(g.id);
          cx.notify();
        })
        .child(div().truncate().text_color(statusTone(t, g.status)).child(g.label))
        .when(byPriority || !open, (el) => el.child(div().text_color(t.dim).child(String(g.members.length))))
        .child(div().flex_1())
        .when(!open, (el) => el
          .when(!byPriority && top && top !== "idle", (el) => el.child(this.status(t, { status: top === "factory_idle" || top === "factory_working" ? topRaw : top, effectiveStatus: top }, true)))
          .child(svg("mods/workspace-chrome/chevron-right.svg").size(11).flex_none().text_color(t.dim)));
    };
    const rows = collapsed
      ? list.flatMap(withKids)
      : groups.flatMap((g) => [header(g), ...(this.folded.has(g.id) ? [] : g.members.flatMap(withKids))]);

    return v_flex()
      .size_full()
      .min_h(0)
      .bg(t.chrome)
      .border_t(1)
      .border_color(t.border)
      .text_size(13)
      .when(!collapsed, (el) =>
        el.child(
          v_flex()
            .flex_none()
            .px(16)
            .pt(14)
            .pb(6)
            .gap(3)
            .child(
              h_flex()
                .h(22)
                .items_center()
                .justify_between()
                .child(div().text_size(11.5).font_medium().text_color(t.dim).child("Agents"))
                .child(
                  div()
                    .id("ag-sort")
                    .text_size(11)
                    .text_color(t.dim)
                    .hover((s) => s.text_color(t.foreground))
                    .on_click(() => openOverlay({ mod: "agents-plus", kind: "popup", width: 200, height: 140, props: { sortMenu: true } }))
                    .tooltip(`Sort agents: ${sort.label}`)
                    .child(svg(`mods/workspace-chrome/${sort.icon}.svg`).size(14)),
                ),
            )
            .child(
              div()
                .id("ag-summary")
                .min_w(0)
                .truncate()
                .text_size(10.5)
                .text_color(summary.blocked ? t.blocked : summary.working ? t.working : t.dim)
                .tooltip(summaryTip)
                .child(summaryText),
            ),
        ),
      )
      .when(list.length === 0 && !collapsed, (el) =>
        el.child(div().px(12).text_size(12).text_color(t.dim).child("No agent status yet. Agents show up here when they report their status. Older versions and agents inside tmux may not.")),
      )
      .child(v_flex().id("ag-list").flex_1().min_h(0).px(collapsed ? 0 : 8).overflow_y_scrollbar().mode("always").children(rows))
      .when(collapsed, (el) =>
        el.child(
          h_flex()
            .h(28)
            .items_center()
            .justify_center()
            .child(
              div()
                .id("collapse")
                .text_size(13)
                .text_color(t.dim)
                .hover((s) => s.text_color(t.foreground))
                .on_click(toggleSidebar)
                .child("»"),
            ),
        ),
      );
  }
}
