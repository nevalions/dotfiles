import { View, div, svg } from "gpui-kit";
import { v_flex, h_flex, ScrollHandle } from "gpui-base";
import {
  spaces,
  machines,
  panes,
  agents,
  terminals,
  settings,
  run,
  openOverlay,
  exec,
  hc,
  theme,
  shared,
  setShared,
  watchFolder,
  window,
  layout,
  appHome,
  readTextFile,
  checking,
  notify,
  playSound,
} from "herdr";

function find(node, id) {
  if (node?.id === id) return node;
  for (const child of node?.children ?? []) {
    const found = find(child, id);
    if (found) return found;
  }
  return null;
}

const narrow = () => (find(layout(), "sidebar")?.size?.px ?? Infinity) < 160;

function place(s, ps) {
  const tabs = new Set((s.tabs ?? []).map((c) => c.id));
  return ps.find((p) => tabs.has(p.tab) && p.cwd)?.cwd || s.folder;
}

const RAIL_CELL = 32;
const SIDE_MIN = 48;
const railCell = (el) => h_flex().flex_none().justify_center().child(el);
const where = (s, ps) => JSON.stringify([s.machine ?? null, place(s, ps)]);
const base = (path) => path.replace(/\/+$/, "").split("/").pop();
const repoName = (common) => {
  if (common.endsWith("/.git")) return base(common.slice(0, -5));
  const own = base(common);
  return own === ".bare" ? base(common.slice(0, -own.length - 1)) : own.replace(/\.git$/, "");
};

const FALLBACK = 30000;
const AT_ONCE = 6;
const META_POLL_MS = 3000;

const FACTORY_COLORS = {
  factory_perm: { fg: "#fab387", bg: "#fab38724", bold: true },
  factory_alert: { fg: "#f38ba8", bg: "#f38ba822", bold: true },
  factory_warn: { fg: "#f9e2af", bg: "#f9e2af20", bold: true },
  factory_stats: { fg: "#94e2d5", bg: "#94e2d51a", bold: false },
};

async function both(a, b) {
  const done = await Promise.allSettled([a, b]);
  const failed = done.find((d) => d.status === "rejected");
  if (failed) throw failed.reason;
  return done.map((d) => d.value);
}

const MARK = {
  ansi6: "#22a99a",
  ansi3: "#e3814f",
  ansi4: "#5b8def",
  ansi5: "#8b7cf6",
  ansi2: "#3fae6a",
  ansi1: "#d9649a",
};

const EMOJI = /^(?:[#*0-9]\uFE0F?\u20E3|\p{Regional_Indicator}{2}|(?:\p{Emoji_Presentation}|(?=[\u{1F000}-\u{1FFFF}])\p{Extended_Pictographic}|\p{Extended_Pictographic}(?=\uFE0F)|\p{Emoji_Modifier_Base}(?=\p{Emoji_Modifier}))\uFE0F?[\p{Emoji_Modifier}\u{E0020}-\u{E007F}]*(?:\u200D\p{Extended_Pictographic}\uFE0F?\p{Emoji_Modifier}?)*)(?![\p{Grapheme_Extend}\p{Emoji_Modifier}\u200D])/u;

function spaceAvatar(name) {
  return EMOJI.exec(name)?.[0] ?? ([...name][0]?.toUpperCase() ?? "?");
}

function parsePorcelainV2(stdout) {
  let branch = "(detached)";
  let oid = "";
  let ahead = 0;
  let behind = 0;
  let staged = 0;
  let modified = 0;
  let untracked = 0;
  let conflicts = 0;

  for (const line of String(stdout ?? "").split("\n")) {
    if (!line) continue;
    if (line.startsWith("# branch.head ")) {
      branch = line.slice(14).trim() || "(detached)";
    } else if (line.startsWith("# branch.oid ")) {
      oid = line.slice(13).trim();
    } else if (line.startsWith("# branch.ab ")) {
      const m = /\+(\d+)\s+-(\d+)/.exec(line.slice(12));
      if (m) {
        ahead = Number(m[1]) || 0;
        behind = Number(m[2]) || 0;
      }
    } else if (line.startsWith("1 ") || line.startsWith("2 ")) {
      const xy = line.slice(2, 4);
      if (xy[0] && xy[0] !== ".") staged += 1;
      if (xy[1] && xy[1] !== ".") modified += 1;
    } else if (line.startsWith("u ")) {
      conflicts += 1;
    } else if (line.startsWith("? ")) {
      untracked += 1;
    }
  }

  if (branch === "(detached)" && oid && oid !== "(initial)") {
    branch = `@${oid.slice(0, 7)}`;
  }

  return { branch, ahead, behind, staged, modified, untracked, conflicts };
}

function normalizeMetaWorkspaces(raw, nowMs) {
  if (!raw || typeof raw !== "object" || typeof raw.workspaces !== "object" || !raw.workspaces) {
    return {};
  }
  const out = {};
  for (const [wsId, wsEntry] of Object.entries(raw.workspaces)) {
    const sources = wsEntry?.sources;
    if (!sources || typeof sources !== "object") continue;
    const merged = {};
    for (const srcEntry of Object.values(sources)) {
      if (!srcEntry || typeof srcEntry !== "object") continue;
      const exp = srcEntry.expires_at_ms;
      if (typeof exp === "number" && exp <= nowMs) continue;
      const tokens = srcEntry.tokens;
      if (!tokens || typeof tokens !== "object") continue;
      for (const [k, v] of Object.entries(tokens)) {
        if (typeof v === "string" && v.length > 0) merged[k] = v;
      }
    }
    if (Object.keys(merged).length > 0) out[wsId] = merged;
  }
  return out;
}

function activeFactoryBadge(tokens) {
  if (!tokens) return null;
  for (const key of ["factory_perm", "factory_alert", "factory_warn", "factory_stats"]) {
    if (tokens[key]) return { key, text: tokens[key], style: FACTORY_COLORS[key] };
  }
  return null;
}

const FACTORY_AGENT_NAME_RE = /^(?:brain|build|orch)-|^(?:ceo|proactive)$/i;
const FACTORY_SPACE_NAMES = new Set(["factory-hq", "factory-proactive", "factory-worker", "factory-decisions", "factory-deployments"]);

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

export function aggregateAgents(list, fallbackStatus, termMap = new Map()) {
  let blocked = 0;
  let working = 0;
  let done = 0;
  let factory = 0;
  let factoryDone = 0;
  let idle = 0;
  for (const a of list) {
    const isFactory = isFactoryTerminal(a.address, termMap, a.space_name, a.pane_name);
    if (a.status === "blocked") blocked += 1;
    else if (a.status === "working") working += 1;
    else if (isFactory && (a.status === "done" || a.status === "idle")) {
      factory += 1;
      if (a.status === "done") factoryDone += 1;
    } else if (a.status === "done") done += 1;
    else idle += 1;
  }
  const total = list.length;
  let status = null;
  if (blocked > 0) status = "blocked";
  else if (done > 0) status = "done";
  else if (working > 0) status = "working";
  else if (factory > 0) status = "factory";
  else if (total > 0) status = "idle";
  else if (fallbackStatus) status = fallbackStatus;
  return { total, blocked, working, done, factory, factoryDone, idle, status };
}

export function glyph(status) {
  return status === "blocked" || status === "done" ? "●" : "·";
}

export function tone(t, status) {
  if (status === "factory") return t.ansi6 ?? "#94e2d5";
  return t[status] ?? t.unknown;
}

export const MACHINE_LOCAL_COLOR = "#89b4fa";

export const MACHINE_PALETTE = [
  "#cba6f7",
  "#94e2d5",
  "#f9e2af",
  "#f5c2e7",
  "#74c7ec",
  "#b4befe",
];

function machineHash(name) {
  let h = 2166136261;
  for (let i = 0; i < name.length; i += 1) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
}

export function machineTone(hex) {
  return {
    fg: hex,
    bg: `${hex}1f`,
    hoverBg: `${hex}30`,
    border: `${hex}52`,
    chip: `${hex}2b`,
  };
}

export function machineColorMap(remoteNames) {
  const map = new Map();
  map.set(null, machineTone(MACHINE_LOCAL_COLOR));
  const used = new Set();
  const sorted = [...new Set((remoteNames ?? []).filter(Boolean))].sort();
  for (const name of sorted) {
    let slot = machineHash(name) % MACHINE_PALETTE.length;
    if (used.size < MACHINE_PALETTE.length) {
      while (used.has(slot)) slot = (slot + 1) % MACHINE_PALETTE.length;
      used.add(slot);
    }
    map.set(name, machineTone(MACHINE_PALETTE[slot]));
  }
  return map;
}

export function aggregateMachine(mine, bySpace, termMap, metaMap) {
  let urgent = 0;
  let working = 0;
  let done = 0;
  let factory = 0;
  for (const r of mine) {
    const agg = aggregateAgents(bySpace.get(r.w.id) ?? [], r.w.status, termMap);
    const badge = activeFactoryBadge(metaMap?.[r.w.id]);
    urgent += agg.blocked;
    if (badge?.key === "factory_perm" || badge?.key === "factory_alert") urgent += 1;
    working += agg.working;
    done += agg.done;
    factory += agg.factory;
  }
  const parts = [`${mine.length} ${mine.length === 1 ? "space" : "spaces"}`];
  if (urgent > 0) parts.push(`${urgent} urgent`);
  if (working > 0) parts.push(`${working} working`);
  if (done > 0) parts.push(`${done} done`);
  if (factory > 0) parts.push(`${factory} factory work`);
  return { spaces: mine.length, urgent, working, done, factory, parts };
}

export default class SpacesPlus extends View {
  init(_props, cx) {
    this.git = {};
    this.checked = {};
    this.unsure = new Set();
    this.pending = new Set();
    this.busy = {};
    this.ready = {};
    this.at = {};
    this.watching = new Map();
    this.meta = {};
    this.metaDigest = "";
    this.metaBusy = false;
    this.metaWatch = null;
    this.notifBusy = false;
    this.notifStartedAt = Date.now();
    this.lastNotifPoll = Date.now();
    this.paused = false;
    this.shown = new Set(spaces().map((s) => s.id));
    this.born = {};
    this.pressed = null;
    this.over = null;
    this.scroll = ScrollHandle.new();
    this.activeAt = -1;
    this.machines = [];

    try {
      this.reconnecting = JSON.parse(localStorage.getItem("machines.reconnecting") ?? "{}");
      if (!this.reconnecting || typeof this.reconnecting !== "object" || Array.isArray(this.reconnecting)) {
        this.reconnecting = {};
      }
      for (const state of Object.values(this.reconnecting)) state.busy = false;
    } catch {
      this.reconnecting = {};
    }
    try {
      this.folded = new Set(JSON.parse(localStorage.getItem("machines.folded") ?? "[]"));
    } catch {
      this.folded = new Set();
    }

    if (checking()) return;

    this.refreshMachines(cx);
    this.refreshMetadata(cx);
    this.refreshNotifications(cx);
    this.watchMetadata(cx);
    cx.timer.every(15000, (cx) => {
      if (window()?.visible === false) return;
      this.refreshMachines(cx);
    });
    cx.timer.every(250, (cx) => {
      if (window()?.visible === false) {
        this.paused = true;
        return;
      }
      if (this.paused) {
        this.paused = false;
        this.refreshMetadata(cx);
      }
      this.checkNew(cx);
    });
    cx.timer.every(META_POLL_MS, (cx) => {
      const now = Date.now();
      const hidden = window()?.visible === false;
      const remotes = this.connectedRemoteMachines();
      const interval = hidden ? 30000 : (this.metaWatch && remotes.length === 0 ? 15000 : META_POLL_MS);
      if (now - this.lastNotifPoll < interval) return;
      this.lastNotifPoll = now;
      this.refreshNotifications(cx);
      if (!hidden) this.refreshMetadata(cx);
    });
  }

  async close() {
    for (const pending of this.watching.values()) {
      try {
        pending.cancel();
      } catch {}
    }
    this.watching.clear();
    if (this.metaWatch) {
      try {
        this.metaWatch.cancel();
      } catch {}
      this.metaWatch = null;
    }
  }

  metaDir() {
    return `${appHome()}/workspace-metadata`;
  }

  metaPath() {
    return `${this.metaDir()}/spaces.json`;
  }

  notificationsPath() {
    return `${this.metaDir()}/notifications.json`;
  }

  connectedRemoteMachines() {
    return (this.machines ?? [])
      .filter((m) => m && !m.temporary && typeof m.name === "string" && m.name && m.state === "connected")
      .map((m) => m.name);
  }

  refreshNotifications(cx) {
    if (this.notifBusy) return;
    this.notifBusy = true;
    const remotes = this.connectedRemoteMachines();
    cx.spawn(async () => {
      try {
        const sources = [
          { machine: null, promise: readTextFile(this.notificationsPath()) },
          ...remotes.map((m) => ({
            machine: m,
            promise: readTextFile(".config/herdr-app/workspace-metadata/notifications.json", { on: m }),
          })),
        ];
        const settled = await Promise.allSettled(sources.map((s) => s.promise));
        const nowMs = Date.now();
        const prevSeen = shared("spaces-plus.seenNotifIds");
        const seen = new Set(Array.isArray(prevSeen) ? prevSeen : []);
        let changed = false;

        for (let idx = 0; idx < sources.length; idx += 1) {
          const outcome = settled[idx];
          if (!outcome || outcome.status !== "fulfilled" || !outcome.value) continue;
          const machine = sources[idx].machine;
          let parsed;
          try {
            parsed = JSON.parse(outcome.value);
          } catch {
            continue;
          }
          const entries = Array.isArray(parsed?.notifications) ? parsed.notifications : [];
          for (const entry of entries) {
            const rawId = typeof entry?.id === "string" ? entry.id : "";
            const ts = typeof entry?.ts_ms === "number" ? entry.ts_ms : 0;
            if (!rawId) continue;
            const id = machine ? `${machine}:${rawId}` : rawId;
            if (seen.has(id)) continue;
            seen.add(id);
            changed = true;
            if (ts <= 0 || nowMs - ts > 300000 || ts < this.notifStartedAt - 2000) {
              continue;
            }
            try {
              const targetName =
                typeof entry.space_name === "string" && entry.space_name ? entry.space_name : "factory-hq";
              const rawLevel = typeof entry.level === "string" ? entry.level.toLowerCase() : "info";
              const isPermNotif = rawLevel === "permission" || String(entry.sound ?? "").toLowerCase() === "permission";
              const normLevel =
                isPermNotif || rawLevel === "warn"
                  ? "warning"
                  : ["info", "success", "warning", "error"].includes(rawLevel)
                    ? rawLevel
                    : "info";
              const rawTitle = String(entry.title ?? "Factory");
              const title = machine && !rawTitle.includes(machine) ? `[${machine}] ${rawTitle}` : rawTitle;
              const match = spaces().find(
                (s) => (s.machine ?? null) === machine && s.name === targetName,
              );
              let action = match ? { name: "space.select", args: { id: match.id } } : undefined;
              const rawPane = typeof entry.pane_id === "string" ? entry.pane_id.trim() : "";
              if (rawPane) {
                const qualifiedPane = machine && !rawPane.startsWith(`${machine}/`) ? `${machine}/${rawPane}` : rawPane;
                const matchedPane = panes().find(
                  (p) => p.pane === qualifiedPane || p.pane === rawPane || p.terminal === qualifiedPane || p.terminal === rawPane,
                );
                if (matchedPane?.pane) {
                  action = { name: "pane.focus", args: { pane: matchedPane.pane } };
                } else {
                  const matchedAgent = agents().find(
                    (a) => a.address === qualifiedPane || a.address === rawPane || a.pane === qualifiedPane || a.pane === rawPane,
                  );
                  if (matchedAgent?.pane) {
                    action = { name: "pane.focus", args: { pane: matchedAgent.pane } };
                  } else if (matchedAgent?.address) {
                    action = { name: "agent.focus", args: { terminal: matchedAgent.address } };
                  }
                }
              }
              notify({
                title,
                body: entry.body ? String(entry.body) : undefined,
                level: normLevel,
                action,
              });
            } catch {}
            if (
              typeof entry.sound === "string" &&
              entry.sound &&
              entry.sound !== "none" &&
              entry.sound !== "off" &&
              settings()?.sounds?.enabled !== false
            ) {
              const mapped =
                entry.sound === "permission"
                  ? (settings()?.sounds?.permission ?? "blocked")
                  : entry.sound === "request"
                    ? "blocked"
                    : entry.sound;
              const targetSound = mapped === "done" ? "sounds/done.mp3" : mapped;
              try {
                playSound(targetSound);
              } catch {}
            }
          }
        }
        if (changed) {
          setShared("spaces-plus.seenNotifIds", [...seen].slice(-200));
        }
      } catch {
      } finally {
        this.notifBusy = false;
      }
    });
  }

  refreshMetadata(cx) {
    if (this.metaBusy) return;
    this.metaBusy = true;
    const remotes = this.connectedRemoteMachines();
    cx.spawn(async (cx) => {
      let next = {};
      try {
        const nowMs = Date.now();
        const sources = [
          { machine: null, promise: readTextFile(this.metaPath()) },
          ...remotes.map((m) => ({
            machine: m,
            promise: readTextFile(".config/herdr-app/workspace-metadata/spaces.json", { on: m }),
          })),
        ];
        const settled = await Promise.allSettled(sources.map((s) => s.promise));
        for (let idx = 0; idx < sources.length; idx += 1) {
          const outcome = settled[idx];
          if (!outcome || outcome.status !== "fulfilled" || !outcome.value) continue;
          const machine = sources[idx].machine;
          try {
            const parsed = JSON.parse(outcome.value);
            const normalized = normalizeMetaWorkspaces(parsed, nowMs);
            if (!machine && !this.metaWatch) this.watchMetadata(cx);
            for (const [wsId, tokens] of Object.entries(normalized)) {
              const key = machine && !wsId.startsWith(`${machine}/`) ? `${machine}/${wsId}` : wsId;
              next[key] = tokens;
            }
          } catch {}
        }
      } catch {
      } finally {
        this.metaBusy = false;
      }
      const digest = JSON.stringify(next);
      if (digest !== this.metaDigest) {
        this.meta = next;
        this.metaDigest = digest;
        const badges = {};
        const permPanes = new Set();
        for (const [wsId, tokens] of Object.entries(next)) {
          const b = activeFactoryBadge(tokens);
          if (b) badges[wsId] = b;
          const rawPerm = tokens?.factory_perm_panes;
          if (typeof rawPerm === "string" && rawPerm.trim()) {
            const machPrefix = wsId.includes("/") ? wsId.split("/", 1)[0] : null;
            for (const part of rawPerm.split(",")) {
              const pid = part.trim();
              if (!pid) continue;
              permPanes.add(pid);
              if (machPrefix && !pid.startsWith(`${machPrefix}/`)) {
                permPanes.add(`${machPrefix}/${pid}`);
              }
            }
          }
        }
        setShared("spaces-plus.badges", badges);
        setShared("spaces-plus.permPanes", [...permPanes]);
        cx.notify();
      }
    });
  }

  watchMetadata(cx) {
    if (this.metaWatch) return;
    let pending;
    try {
      pending = watchFolder(this.metaDir());
    } catch {
      return;
    }
    this.metaWatch = pending;
    cx.spawn(async (cx) => {
      let current = pending;
      try {
        for (;;) {
          await current;
          if (this.metaWatch !== current) return;
          this.refreshMetadata(cx);
          this.refreshNotifications(cx);
          current = watchFolder(this.metaDir());
          this.metaWatch = current;
        }
      } catch {}
      if (this.metaWatch === current) this.metaWatch = null;
    });
  }

  checkNew(cx) {
    const now = Date.now();
    const sp = spaces();
    for (const s of sp) if (!this.shown.has(s.id)) this.born[s.id] ??= now;
    const due = this.due(now, sp, panes());
    if (due.size) this.refreshGit(due, cx);
    if (sp.some((s) => !this.shown.has(s.id)) || this.orderingDue(now)) cx.notify();
  }

  due(now, sp, ps) {
    const at = {};
    for (const s of sp) at[s.id] = where(s, ps);
    const keys = new Set(Object.values(at).filter((k) => JSON.parse(k)[1]));
    for (const k of Object.keys(this.git)) {
      if (!keys.has(k)) {
        delete this.git[k];
        delete this.checked[k];
        this.unsure.delete(k);
      }
    }
    const repos = new Set(Object.values(this.git).filter(Boolean).map((g) => g.repo));
    for (const [repo, pending] of this.watching) {
      if (!repos.has(JSON.stringify([null, repo]))) {
        this.watching.delete(repo);
        pending.cancel();
      }
    }
    const due = new Set([...keys].filter((k) => !(k in this.git)));
    for (const [id, k] of Object.entries(at)) {
      if (this.at[id] && this.at[id] !== k && keys.has(k)) due.add(k);
    }
    this.at = at;
    const spaceOf = {};
    for (const s of sp) for (const t of s.tabs ?? []) spaceOf[t.id] = s;
    const busy = {};
    for (const p of ps) {
      if (!p.terminal || !spaceOf[p.tab]) continue;
      busy[p.pane] = p.status === "working" || !(p.program?.shell || p.program?.agent);
      if (this.busy[p.pane] && !busy[p.pane]) {
        this.sameRepo(at[spaceOf[p.tab].id], keys).forEach((k) => due.add(k));
      }
    }
    this.busy = busy;
    for (const m of machines()) {
      const ready = m.layout === "ready";
      if (ready && this.ready[m.name] === false) {
        for (const k of keys) if (JSON.parse(k)[0] === m.name) due.add(k);
      }
      this.ready[m.name] = ready;
    }
    if (window()?.visible !== false && window()?.active) {
      for (const k of keys) {
        const asks = this.git[k] || this.unsure.has(k);
        if (asks && !this.folded.has(JSON.parse(k)[0]) && now - (this.checked[k] ?? 0) > FALLBACK) {
          due.add(k);
        }
      }
    }
    return due;
  }

  sameRepo(key, keys) {
    const repo = this.git[key]?.repo;
    return [key, ...(repo ? [...keys].filter((k) => this.git[k]?.repo === repo) : [])];
  }

  refreshMachines(cx) {
    cx.spawn(async (cx) => {
      try {
        const r = await hc(["machine", "ls", "--json"]);
        if (r.code === 0) {
          this.machines = (JSON.parse(r.stdout).machines ?? []).filter((m) => !m.temporary);
          this.refreshMetadata(cx);
          this.refreshNotifications(cx);
        }
      } catch {}
      cx.notify();
    });
  }

  rebuilt(machine) {
    return machine?.state === "unreachable" && /^a different core answers there \("[^"]+"\)$/.test(machine.why ?? "");
  }

  reconnect(machine, cx) {
    const name = machine.name;
    if (this.reconnecting[name]?.busy) return;
    const state = (this.reconnecting[name] ??= { machine, removed: false });
    state.busy = true;
    state.error = null;
    localStorage.setItem("machines.reconnecting", JSON.stringify(this.reconnecting));
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const ask = async (args) => {
          const r = await hc([...args, "--json"]);
          if (r.code !== 0) {
            let error;
            try {
              error = JSON.parse(r.stdout || r.stderr).error?.message;
            } catch {}
            throw new Error(error || r.stderr || r.stdout || "Couldn't connect.");
          }
        };
        if (!state.removed) {
          await ask(["machine", "rm", name]);
          state.removed = true;
          localStorage.setItem("machines.reconnecting", JSON.stringify(this.reconnecting));
        }
        const args = ["machine", "add"];
        if (machine.via) args.push("--via", machine.target);
        else args.push(machine.target);
        args.push("--name", name);
        if (machine.session) args.push("--session", machine.session);
        if (machine.temporary) args.push("--temp");
        await ask(args);
        this.folded.delete(name);
        localStorage.setItem("machines.folded", JSON.stringify([...this.folded]));
        delete this.reconnecting[name];
      } catch (e) {
        state.error = String(e.message ?? e);
        state.busy = false;
      }
      localStorage.setItem("machines.reconnecting", JSON.stringify(this.reconnecting));
      this.refreshMachines(cx);
      cx.notify();
    });
  }

  refreshGit(keys, cx) {
    for (const k of keys) this.pending.add(k);
    if (this.refreshing) return;
    this.refreshing = true;
    cx.spawn(async (cx) => {
      while (this.pending.size) {
        const batch = [...this.pending];
        this.pending.clear();
        let next = 0;
        await Promise.all(
          Array.from({ length: Math.min(AT_ONCE, batch.length) }, async () => {
            while (next < batch.length) await this.check(batch[next++], cx);
          }),
        );
      }
      this.refreshing = false;
      cx.notify();
    });
  }

  async check(key, cx) {
    const [on, cwd] = JSON.parse(key);
    this.checked[key] = Date.now();
    this.unsure.delete(key);
    try {
      const [r, common] = await both(
        exec("git", ["rev-parse", "--path-format=absolute", "--show-toplevel"], { cwd, on }),
        exec("git", ["rev-parse", "--path-format=absolute", "--git-common-dir"], { cwd, on }),
      );
      if (r.code !== 0 || common.code !== 0) {
        if (!/not a git repository/i.test(r.code !== 0 ? r.stderr : common.stderr)) {
          this.unsure.add(key);
          this.git[key] ??= null;
        } else {
          this.git[key] = null;
        }
        return;
      }
      const top = r.stdout.replace(/\n$/, "");
      const repo = common.stdout.replace(/\n$/, "");
      const statusRes = await exec("git", ["status", "--porcelain=v2", "--branch"], { cwd, on });
      const parsed = statusRes.code === 0
        ? parsePorcelainV2(statusRes.stdout)
        : { branch: "(unknown)", ahead: 0, behind: 0, staged: 0, modified: 0, untracked: 0, conflicts: 0 };
      const name = repoName(repo);
      this.git[key] = {
        name,
        ...parsed,
        repo: JSON.stringify([on, repo]),
        linked: repo !== `${top}/.git`,
      };
      if (!on) this.watch(repo, cx);
    } catch {
      this.git[key] ??= null;
      this.unsure.add(key);
    }
  }

  watch(repo, cx) {
    if (this.watching.has(repo)) return;
    let pending;
    try {
      pending = watchFolder(repo);
    } catch {
      return;
    }
    this.watching.set(repo, pending);
    cx.spawn(async (cx) => {
      let current = pending;
      try {
        for (;;) {
          await current;
          if (this.watching.get(repo) !== current) return;
          const mine = JSON.stringify([null, repo]);
          const keys = Object.keys(this.git).filter((k) => this.git[k]?.repo === mine);
          if (!keys.length) break;
          this.refreshGit(keys, cx);
          current = watchFolder(repo);
          this.watching.set(repo, current);
        }
      } catch {}
      if (this.watching.get(repo) === current) this.watching.delete(repo);
    });
  }

  menu(w) {
    openOverlay({ mod: "menu", kind: "popup", width: 200, height: 260, props: { tab: "space", target: { id: w.id } } });
  }

  orderingDue(now) {
    return (
      this.ordering &&
      now - this.ordering.at >= 1000 &&
      this.ordering.machines.every((name) => machines().some((m) => m.name === name && m.layout === "ready"))
    );
  }

  ordered() {
    const sp = spaces();
    const ps = panes();
    const ready = (w) =>
      this.shown.has(w.id) || where(w, ps) in this.git || Date.now() - (this.born[w.id] ??= Date.now()) > 1500;
    for (const w of sp) if (!this.shown.has(w.id) && ready(w)) this.shown.add(w.id);
    const list = sp.map((w, i) => ({ w, i, g: this.git[where(w, ps)] ?? null }));
    const mains = new Set(list.filter((r) => r.g && !r.g.linked).map((r) => r.g.repo));
    const nested = (r) => r.g?.linked && mains.has(r.g.repo);
    const out = [];
    const placed = new Set();
    for (const r of list) {
      if (nested(r)) continue;
      out.push({ ...r, tree: null });
      if (!r.g || r.g.linked || placed.has(r.g.repo)) continue;
      placed.add(r.g.repo);
      const kids = list.filter((k) => nested(k) && k.g.repo === r.g.repo);
      kids.forEach((k, n) => out.push({ ...k, tree: n === kids.length - 1 ? "└─" : "├─" }));
    }
    const order = sp.map((w) => w.id);
    const target = out.map((r) => r.w.id);
    const key = JSON.stringify([order, target, machines()]);
    if (order.every((id, i) => id === target[i])) {
      this.ordering = null;
    } else if (this.ordering?.key !== key || this.orderingDue(Date.now())) {
      const moved = new Set();
      this.ordering = { key, at: Date.now(), machines: [] };
      for (let i = 0; i < out.length; i++) {
        const from = order.indexOf(out[i].w.id);
        if (from === i) continue;
        run("space.move", { id: out[i].w.id, index: i + 1 });
        moved.add(out[i].w.machine ?? null);
        order.splice(i, 0, order.splice(from, 1)[0]);
      }
      this.ordering.machines = [...moved];
    }
    return out.filter((r) => this.shown.has(r.w.id));
  }

  agentsBySpace() {
    const map = new Map();
    for (const a of agents()) {
      const list = map.get(a.space);
      if (list) list.push(a);
      else map.set(a.space, [a]);
    }
    return map;
  }

  grouped(t, collapsed) {
    const rows = this.ordered();
    const bySpace = this.agentsBySpace();
    const termMap = new Map((terminals() ?? []).map((term) => [term.address, term]));
    const draw = (r) => {
      const agg = aggregateAgents(bySpace.get(r.w.id) ?? [], r.w.status, termMap);
      const badge = activeFactoryBadge(this.meta[r.w.id]);
      return collapsed ? this.compact(r, agg, badge, t) : this.row(r, agg, badge, t);
    };

    this.activeAt = -1;
    let before = 0;
    const remote = [
      ...new Set([
        ...rows.map((r) => r.w.machine).filter(Boolean),
        ...this.machines.map((m) => m.name),
        ...Object.keys(this.reconnecting),
      ]),
    ].sort();

    const loading = (m) => {
      const mLayout = machines().find((k) => k.name === m)?.layout;
      return (
        mLayout === "loading" ||
        (!mLayout && this.machines.some((k) => k.name === m && k.state === "connected")) ||
        spaces().some((s) => (s.machine ?? null) === m && !this.shown.has(s.id))
      );
    };
    const loadingRow = (m) =>
      h_flex()
        .id(`machine-loading-${m ?? "local"}`)
        .h(28)
        .flex_none()
        .px(collapsed ? 0 : 8)
        .items_center()
        .when(collapsed, (el) => el.justify_center())
        .text_size(12)
        .text_color(t.dim)
        .child(collapsed ? "…" : "Loading…");

    if (!remote.length) {
      if (loading(null) && !rows.length) return [loadingRow(null)];
      this.activeAt = rows.findIndex((r) => r.w.active);
      return rows.map(draw);
    }

    const machineNames = [null, ...remote];
    const colorMap = machineColorMap(remote);
    return machineNames.flatMap((m, mIdx) => {
      const mine = rows.filter((r) => (r.w.machine ?? null) === m);
      const repair = this.reconnecting[m];
      const machine = this.machines.find((k) => k.name === m) ?? repair?.machine;
      const connected = !m || machine?.state === "connected";
      const rebuilt = this.rebuilt(machine) || !!repair;
      const login = machine?.state === "needs_login" ? `hc machine login ${m}` : null;
      const folded = this.folded.has(m);
      const nodeTone = colorMap.get(m ?? null);
      const isAlertState = Boolean(login || rebuilt);
      const stateLabel = login ? "needs login" : (machine?.state ?? "asleep").replace(/_/g, " ");
      const summary = aggregateMachine(mine, bySpace, termMap, this.meta);
      const cardBg = isAlertState ? "#f38ba818" : connected ? nodeTone.bg : "#45475a38";
      const cardBorder = isAlertState ? "#f38ba85c" : connected ? nodeTone.border : t.border;
      const cardHoverBg = isAlertState ? "#f38ba829" : connected ? nodeTone.hoverBg : "#585b7050";
      const accentColor = isAlertState ? t.blocked : connected ? nodeTone.fg : t.dim;
      const titleColor = connected || isAlertState ? t.foreground : t.muted;
      const dotColor = isAlertState ? t.blocked : connected ? t.ansi2 : t.dim;
      const tooltipText = login
        ? `${m} needs a login: run ${login}. Click ${collapsed ? "for Copy." : "to toggle."}`
        : [
            m ?? "This computer",
            m ? (connected ? "connected" : stateLabel) : "local",
            ...summary.parts,
          ].join(" · ");
      const icon = svg(`mods/workspace-chrome/${m ? "server" : "monitor"}.svg`)
        .size(14)
        .flex_none()
        .text_color(accentColor);
      const dotBadge = div()
        .absolute()
        .right(-3)
        .bottom(-2)
        .size(7)
        .rounded(3.5)
        .border_1()
        .border_color(t.chrome)
        .bg(dotColor);

      const head = h_flex()
        .id(`machine-${m ?? "local"}`)
        .relative()
        .flex_none()
        .items_center()
        .rounded(7)
        .bg(cardBg)
        .border_1()
        .border_color(cardBorder)
        .tooltip(tooltipText)
        .when(!collapsed, (el) =>
          el
            .h(30)
            .mt(mIdx > 0 ? 10 : 2)
            .pl(11)
            .pr(7)
            .gap(6)
            .text_size(12)
            .text_color(titleColor)
            .child(div().absolute().left(3).top(5).bottom(5).w(3).rounded(2).bg(accentColor)),
        )
        .when(collapsed, (el) =>
          el
            .h(26)
            .mt(mIdx > 0 ? 6 : 4)
            .w(RAIL_CELL)
            .justify_center()
            .rounded(6),
        )
        .cursor_pointer()
        .hover((s) => s.bg(cardHoverBg))
        .on_click((_e, cx) => {
          if (collapsed && login) {
            run("app.settings", { section: "machines" });
            return;
          }
          folded ? this.folded.delete(m) : this.folded.add(m);
          localStorage.setItem("machines.folded", JSON.stringify([...this.folded]));
          cx.notify();
        })
        .when(machine?.keeps_running_after_logout === false, (el) =>
          el.child(
            div()
              .id(`machine-logout-${m}`)
              .flex_none()
              .text_color(t.blocked)
              .tooltip("Agents stop when you disconnect. Click for the fix.")
              .on_click((_e, cx) => {
                cx.stop_propagation();
                openOverlay({ mod: "machine-add", kind: "dialog", width: 560 });
              })
              .child("⚠"),
          ),
        )
        .when(!collapsed, (el) => el.child(icon))
        .when(collapsed, (el) =>
          el.child(div().relative().flex_none().child(icon).when(Boolean(m), (el) => el.child(dotBadge))),
        )
        .when(!collapsed, (el) =>
          el
            .child(div().flex_1().min_w(0).truncate().font_bold().text_color(titleColor).child(m ?? "This computer"))
            .when(folded && !rebuilt && summary.urgent > 0, (el) =>
              el.child(
                div()
                  .id(`machine-urgent-${m ?? "local"}`)
                  .flex_none()
                  .px(5)
                  .py(1)
                  .rounded(4)
                  .bg("#f38ba829")
                  .text_size(10)
                  .font_bold()
                  .text_color(t.blocked)
                  .whitespace_nowrap()
                  .child(`!${summary.urgent}`),
              ),
            )
            .when(folded && !rebuilt && summary.urgent === 0 && summary.working > 0, (el) =>
              el.child(
                div()
                  .id(`machine-working-${m ?? "local"}`)
                  .flex_none()
                  .px(5)
                  .py(1)
                  .rounded(4)
                  .bg("#89b4fa26")
                  .text_size(10)
                  .font_bold()
                  .text_color(t.working)
                  .whitespace_nowrap()
                  .child(String(summary.working)),
              ),
            )
            .when(!connected && !rebuilt && !login, (el) =>
              el.child(
                div()
                  .flex_none()
                  .px(5)
                  .py(1)
                  .rounded(999)
                  .bg("#585b7048")
                  .text_size(10)
                  .font_semibold()
                  .text_color(t.muted)
                  .whitespace_nowrap()
                  .child(stateLabel),
              ),
            )
            .when(Boolean(login) && !rebuilt, (el) =>
              el.child(
                div()
                  .flex_none()
                  .px(5)
                  .py(1)
                  .rounded(999)
                  .bg("#f38ba824")
                  .text_size(10)
                  .font_semibold()
                  .text_color(t.blocked)
                  .whitespace_nowrap()
                  .child("login"),
              ),
            )
            .when(!rebuilt && mine.length > 0, (el) =>
              el.child(
                div()
                  .id(`machine-count-${m ?? "local"}`)
                  .flex_none()
                  .px(5)
                  .py(1)
                  .rounded(999)
                  .bg(connected ? nodeTone.chip : "#585b7040")
                  .text_size(10)
                  .font_semibold()
                  .text_color(connected ? nodeTone.fg : t.muted)
                  .child(String(mine.length)),
              ),
            )
            .when(rebuilt, (el) =>
              el.child(
                h_flex()
                  .flex_none()
                  .gap(3)
                  .items_center()
                  .child(div().max_w(140).min_w(0).truncate().text_size(11).text_color(t.muted).child(repair?.error || "rebuilt ·"))
                  .child(
                    div()
                      .id(`machine-connect-${m}`)
                      .text_size(11)
                      .font_semibold()
                      .text_color(repair?.error ? t.blocked : t.foreground)
                      .hover((s) => s.text_color(t.accent))
                      .tooltip(repair?.error || "This machine was rebuilt or replaced. Click to connect to the new one.")
                      .on_click((_e, cx) => {
                        cx.stop_propagation();
                        this.reconnect(machine, cx);
                      })
                      .child(repair?.busy ? "Connecting…" : "Connect"),
                  ),
              ),
            )
            .when(connected, (el) =>
              el.child(
                div()
                  .id(`machine-add-${m ?? "local"}`)
                  .flex_none()
                  .px(4)
                  .rounded(4)
                  .text_color(t.muted)
                  .hover((s) => s.bg(t.hover).text_color(t.foreground))
                  .on_click((_e, cx) => {
                    cx.stop_propagation();
                    run("space.new", { machine: m ?? "" });
                  })
                  .child("+"),
              ),
            )
            .child(div().size(8).rounded(4).flex_none().bg(dotColor))
            .child(svg(`mods/workspace-chrome/chevron-${folded ? "right" : "down"}.svg`).size(12).flex_none().text_color(t.muted)),
        );

      const empty = h_flex()
        .id(`machine-new-${m ?? "local"}`)
        .h(28)
        .flex_none()
        .px(collapsed ? 0 : 8)
        .gap(7)
        .items_center()
        .rounded(7)
        .text_size(12)
        .text_color(t.dim)
        .hover((s) => s.bg(t.hover).text_color(t.foreground))
        .on_click(() => run("space.new", { machine: m ?? "" }))
        .when(collapsed, (el) =>
          el
            .w(RAIL_CELL)
            .rounded(6)
            .justify_center()
            .tooltip(`New space on ${m ?? "this computer"}`)
            .child(
              h_flex()
                .size(18)
                .rounded(5)
                .border_1()
                .border_color(t.dim)
                .items_center()
                .justify_center()
                .child(svg("mods/workspace-chrome/plus.svg").size(10)),
            ),
        )
        .when(!collapsed, (el) => el.child(svg("mods/workspace-chrome/plus.svg").size(12)).child("New space there"));

      if (!collapsed && rebuilt) {
        before += 1;
        return [head];
      }
      const cell = collapsed ? railCell : (el) => el;
      const guidance =
        !collapsed && login
          ? [
              v_flex()
                .px(8)
                .pb(6)
                .gap(3)
                .flex_none()
                .child(div().text_size(11).text_color(t.blocked).child("needs a login: run"))
                .child(
                  h_flex()
                    .gap(5)
                    .items_center()
                    .child(div().flex_1().min_w(0).truncate().tooltip(login).text_size(11).text_color(t.muted).child(login))
                    .child(
                      div()
                        .id(`machine-login-copy-${m}`)
                        .flex_none()
                        .px(5)
                        .py(2)
                        .rounded(4)
                        .text_size(11)
                        .text_color(t.foreground)
                        .bg(t.raised)
                        .cursor_pointer()
                        .hover((s) => s.bg(t.hover))
                        .on_click((_e, cx) => {
                          cx.stop_propagation();
                          cx.write_to_clipboard(login);
                          this.copiedLogin = login;
                          cx.notify();
                        })
                        .child(this.copiedLogin === login ? "Copied" : "Copy"),
                    ),
                ),
            ]
          : [];
      const items = [
        cell(head),
        ...guidance,
        ...(folded ? [] : mine.length ? mine.map(draw) : [loading(m) ? loadingRow(m) : cell(empty)]),
      ];
      const first = folded ? -1 : mine.findIndex((r) => r.w.active);
      if (first >= 0) this.activeAt = before + 1 + guidance.length + first;
      before += items.length;
      return items;
    });
  }

  accentColor(w, agg, badge, t) {
    if (badge?.key === "factory_perm") return FACTORY_COLORS.factory_perm.fg;
    if (badge?.key === "factory_alert") return FACTORY_COLORS.factory_alert.fg;
    if (agg.status === "blocked") return t.blocked;
    if (badge?.key === "factory_warn") return FACTORY_COLORS.factory_warn.fg;
    if (agg.status === "done") return t.done;
    if (agg.status === "working") return t.working;
    if (agg.status === "factory") return t.ansi6 ?? "#94e2d5";
    if (w.active) return t.accent;
    return null;
  }

  statusIndicator(agg, t) {
    if (agg.status === "working") {
      return svg("mods/workspace-chrome/spinner.svg").size(12).flex_none().text_color(t.working).spin(900);
    }
    if (agg.status === "blocked") {
      return h_flex()
        .size(13)
        .flex_none()
        .rounded(6.5)
        .bg(t.blocked)
        .items_center()
        .justify_center()
        .text_size(9)
        .font_bold()
        .text_color("#11111b")
        .child("!");
    }
    if (agg.status === "done") {
      return div().size(7).rounded(3.5).flex_none().bg(t.done);
    }
    if (agg.status === "factory") {
      const fc = t.ansi6 ?? "#94e2d5";
      return agg.factoryDone > 0
        ? div().size(7).rounded(3.5).flex_none().bg(fc)
        : div().size(6).rounded(3).flex_none().border_1().border_color(fc);
    }
    if (agg.status === "idle" && agg.total > 0) {
      return div().size(6).rounded(3).flex_none().border_1().border_color(t.idle);
    }
    return null;
  }

  agentPills(agg, t) {
    if (agg.total === 0) return null;
    const pills = [];
    if (agg.blocked > 0) {
      pills.push(
        div()
          .px(4)
          .py(1)
          .rounded(4)
          .bg("#f38ba822")
          .text_size(10)
          .font_bold()
          .text_color(t.blocked)
          .child(`!${agg.blocked}`),
      );
    }
    if (agg.working > 0) {
      pills.push(
        div()
          .px(4)
          .py(1)
          .rounded(4)
          .bg("#89b4fa20")
          .text_size(10)
          .font_bold()
          .text_color(t.working)
          .child(`${agg.working}`),
      );
    }
    if (agg.done > 0) {
      pills.push(
        div()
          .px(4)
          .py(1)
          .rounded(4)
          .bg("#a6e3a120")
          .text_size(10)
          .text_color(t.done)
          .child(`✓${agg.done}`),
      );
    }
    if (agg.factory > 0) {
      const fc = t.ansi6 ?? "#94e2d5";
      pills.push(
        div()
          .px(4)
          .py(1)
          .rounded(4)
          .bg("#94e2d520")
          .text_size(10)
          .text_color(fc)
          .child(`F${agg.factory}`),
      );
    }
    if (agg.idle > 0 && agg.blocked === 0 && agg.working === 0 && agg.done === 0 && agg.factory === 0) {
      pills.push(
        div()
          .px(4)
          .py(1)
          .rounded(4)
          .text_size(10)
          .text_color(t.dim)
          .child(`${agg.idle}`),
      );
    }
    if (!pills.length) return null;
    return h_flex().flex_none().gap(3).items_center().children(pills);
  }

  gitRow(g, tree, t) {
    const indent = tree ? 34 : 26;
    return h_flex()
      .pl(indent)
      .gap(6)
      .items_center()
      .text_size(11)
      .child(
        h_flex()
          .flex_1()
          .min_w(0)
          .gap(4)
          .items_center()
          .text_color(t.muted)
          .child(svg("mods/workspace-chrome/branch.svg").size(10).flex_none().text_color(t.dim))
          .child(div().min_w(0).truncate().child(g.branch ?? "(detached)")),
      )
      .child(
        h_flex()
          .flex_none()
          .gap(4)
          .items_center()
          .when(g.conflicts > 0, (el) => el.child(div().text_color(t.blocked).font_bold().child(`!${g.conflicts}`)))
          .when(g.staged > 0, (el) => el.child(div().text_color(t.ansi2).child(`+${g.staged}`)))
          .when(g.modified > 0, (el) => el.child(div().text_color(t.ansi3).child(`~${g.modified}`)))
          .when(g.untracked > 0, (el) => el.child(div().text_color(t.dim).child(`?${g.untracked}`)))
          .when(g.ahead > 0, (el) => el.child(div().text_color(t.ansi2).child(`↑${g.ahead}`)))
          .when(g.behind > 0, (el) => el.child(div().text_color(t.ansi1).child(`↓${g.behind}`))),
      );
  }

  factoryRow(badge, tree) {
    const indent = tree ? 34 : 26;
    return h_flex()
      .pl(indent)
      .items_center()
      .child(
        h_flex()
          .min_w(0)
          .max_w_full()
          .px(5)
          .py(1)
          .rounded(4)
          .bg(badge.style.bg)
          .text_size(10.5)
          .text_color(badge.style.fg)
          .when(badge.style.bold, (el) => el.font_bold())
          .tooltip(badge.text)
          .child(div().min_w(0).truncate().child(badge.text)),
      );
  }

  spaceTooltip(w, g, agg, badge) {
    const parts = [w.name];
    if (g) {
      const gitBits = [g.branch];
      if (g.conflicts > 0) gitBits.push(`!${g.conflicts}`);
      if (g.staged > 0) gitBits.push(`+${g.staged}`);
      if (g.modified > 0) gitBits.push(`~${g.modified}`);
      if (g.untracked > 0) gitBits.push(`?${g.untracked}`);
      if (g.ahead > 0) gitBits.push(`↑${g.ahead}`);
      if (g.behind > 0) gitBits.push(`↓${g.behind}`);
      parts.push(gitBits.join(" "));
    }
    if (agg.total > 0) {
      const agentBits = [];
      if (agg.blocked > 0) agentBits.push(`${agg.blocked} blocked`);
      if (agg.working > 0) agentBits.push(`${agg.working} working`);
      if (agg.done > 0) agentBits.push(`${agg.done} done`);
      if (agg.factory > 0) agentBits.push(`${agg.factory} factory work`);
      if (agg.idle > 0) agentBits.push(`${agg.idle} idle`);
      parts.push(`agents: ${agentBits.join(", ")}`);
    }
    if (badge) parts.push(badge.text);
    return parts.join(" · ");
  }

  row({ w, i, g, tree }, agg, badge, t) {
    const on = w.active;
    const fromIndex = this.pressed === null ? -1 : spaces().findIndex((s) => s.id === this.pressed);
    const colors = shared("space.colors") ?? {};
    const color = colors[w.id] ?? "ansi6";
    const fill = color.startsWith("#") ? color : (MARK[color] ?? t[color]);
    const barColor = this.accentColor(w, agg, badge, t);
    const indicator = this.statusIndicator(agg, t);
    const pills = this.agentPills(agg, t);

    return v_flex()
      .relative()
      .id(`space-${w.id}`)
      .px(8)
      .py(5)
      .gap(2)
      .flex_none()
      .rounded(8)
      .tooltip(this.spaceTooltip(w, g, agg, badge))
      .when(on, (el) => el.bg(t.selected))
      .when(!on, (el) => el.hover((s) => s.bg(t.hover)))
      .when(this.pressed === w.id && this.over !== w.id, (el) => el.opacity(0.5))
      .when(this.pressed !== null && this.over === w.id && this.pressed !== w.id, (el) =>
        el.child(
          div()
            .absolute()
            .left(0)
            .right(0)
            .h(2)
            .bg(t.accent)
            .when(fromIndex < i, (line) => line.bottom(0))
            .when(fromIndex > i, (line) => line.top(0)),
        ),
      )
      .when(Boolean(barColor), (el) =>
        el.child(div().absolute().left(2).top(4).bottom(4).w(2).rounded(1).bg(barColor)),
      )
      .on_mouse_down("left", () => {
        this.pressed = w.id;
        this.over = w.id;
      })
      .on_mouse_move((_e, cx) => {
        const source = spaces().find((s) => s.id === this.pressed);
        const over = source && (source.machine ?? null) === (w.machine ?? null) ? w.id : null;
        if (this.pressed !== null && this.over !== over) {
          this.over = over;
          cx.notify();
        }
      })
      .on_mouse_up("left", (_e, cx) => {
        const from = this.pressed;
        const over = this.over;
        this.pressed = null;
        this.over = null;
        if (from !== null && over === w.id && from !== w.id) {
          const index = spaces().findIndex((s) => s.id === w.id);
          if (index !== -1) run("space.move", { id: from, index: index + 1 });
        } else if (from === w.id) {
          run("space.select", { id: w.id });
        }
        cx.notify();
      })
      .on_mouse_down("right", () => this.menu(w))
      .child(
        h_flex()
          .gap(7)
          .items_center()
          .when(Boolean(tree), (el) =>
            el.pl(14).child(svg("mods/workspace-chrome/branch.svg").size(12).flex_none().text_color(t.dim)),
          )
          .when(!tree, (el) =>
            el.child(
              h_flex()
                .size(18)
                .flex_none()
                .rounded(5)
                .bg(fill)
                .items_center()
                .justify_center()
                .text_size(10.5)
                .font_bold()
                .text_color("#ffffff")
                .child(spaceAvatar(w.name)),
            ),
          )
          .when(Boolean(indicator), (el) => el.child(indicator))
          .child(div().flex_1().min_w(SIDE_MIN).truncate().text_color(t.foreground).child(w.name))
          .when(Boolean(pills), (el) => el.child(pills)),
      )
      .when(Boolean(g), (el) => el.child(this.gitRow(g, tree, t)))
      .when(Boolean(badge), (el) => el.child(this.factoryRow(badge, tree)));
  }

  compact({ w, i, g }, agg, badge, t) {
    let dotColor = tone(t, agg.status ?? w.status);
    let dotGlyph = glyph(agg.status ?? w.status);
    if (badge?.key === "factory_perm") {
      dotColor = FACTORY_COLORS.factory_perm.fg;
      dotGlyph = "●";
    } else if (badge?.key === "factory_alert") {
      dotColor = FACTORY_COLORS.factory_alert.fg;
      dotGlyph = "●";
    } else if (agg.status === "blocked") {
      dotColor = t.blocked;
      dotGlyph = "●";
    } else if (badge?.key === "factory_warn") {
      dotColor = FACTORY_COLORS.factory_warn.fg;
      dotGlyph = "●";
    } else if (agg.status === "factory") {
      dotColor = t.ansi6 ?? "#94e2d5";
      dotGlyph = agg.factoryDone > 0 ? "●" : "·";
    } else if (badge?.key === "factory_stats" && !agg.status) {
      dotColor = FACTORY_COLORS.factory_stats.fg;
      dotGlyph = "●";
    }
    return railCell(
      h_flex()
        .id(`space-${w.id}`)
        .relative()
        .w(RAIL_CELL)
        .h(28)
        .rounded(6)
        .justify_center()
        .items_center()
        .tooltip(this.spaceTooltip(w, g, agg, badge))
        .when(w.active, (el) => el.bg(t.selected))
        .when(!w.active, (el) => el.hover((s) => s.bg(t.hover)))
        .on_click(() => run("space.select", { id: w.id }))
        .child(div().text_color(w.active ? t.foreground : t.muted).child(String(i + 1)))
        .child(div().absolute().right(5).text_color(dotColor).child(dotGlyph)),
    );
  }

  render() {
    const t = theme();
    const collapsed = narrow();
    const palette = ["ansi6", "ansi3", "ansi4", "ansi5", "ansi2", "ansi1"];
    const sp = spaces();
    const ids = new Set(sp.map((p) => p.id));
    const kept = Object.fromEntries(Object.entries(shared("space.colors") ?? {}).filter(([id]) => ids.has(id)));
    let changed = Object.keys(kept).length !== Object.keys(shared("space.colors") ?? {}).length;
    for (const p of sp) {
      if (kept[p.id] || p.name === "~") continue;
      const uses = (c) => Object.values(kept).filter((v) => v === c).length;
      kept[p.id] = palette.reduce((best, c) => (uses(c) < uses(best) ? c : best));
      changed = true;
    }
    if (changed) setShared("space.colors", kept);
    const list = this.grouped(t, collapsed);
    const active = sp.find((p) => p.active)?.id;
    if (active !== this.revealed || this.activeAt !== this.revealedAt) {
      this.revealed = active;
      this.revealedAt = this.activeAt;
      if (this.activeAt >= 0) this.scroll.scroll_to_item(this.activeAt);
    }
    return v_flex()
      .size_full()
      .min_h(0)
      .bg(t.chrome)
      .text_size(13)
      .child(
        h_flex()
          .h(31)
          .pl(16)
          .pr(10)
          .items_center()
          .justify_between()
          .text_size(11.5)
          .text_color(t.dim)
          .when(collapsed, (el) => el.pl(0).pr(0).justify_center())
          .when(!collapsed, (el) => el.child("Spaces"))
          .child(
            div()
              .id("space-new")
              .size(26)
              .flex_none()
              .flex()
              .items_center()
              .justify_center()
              .rounded(6)
              .hover((s) => s.bg(t.hover).text_color(t.foreground))
              .on_click(() => run("space.new"))
              .child(svg("mods/workspace-chrome/plus.svg").size(14)),
          ),
      )
      .child(
        v_flex()
          .flex_1()
          .min_h(0)
          .px(collapsed ? 0 : 8)
          .pb(14)
          .gap(2)
          .overflow_y_scrollbar()
          .mode("always")
          .track_scroll(this.scroll)
          .on_size_change((_size, cx) => {
            if (this.activeAt >= 0) {
              this.scroll.scroll_to_item(this.activeAt);
              cx.notify();
            }
          })
          .on_mouse_up("left", (_e, cx) => {
            this.pressed = null;
            cx.notify();
          })
          .children(list),
      );
  }
}
