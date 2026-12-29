import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input } from "gpui-base";
import { exec, home, props, theme, run, spaces, panes, agents, terminals, checking, window, nextCommand, notify } from "herdr";

const TABS = [
  { id: "dash", label: "Dash", key: "0" },
  { id: "beads", label: "Beads", key: "1" },
  { id: "stats", label: "Stats", key: "2" },
  { id: "lanes", label: "Lanes", key: "3" },
  { id: "graphs", label: "Graphs", key: "4" },
  { id: "releases", label: "Releases", key: "5" },
  { id: "skills", label: "Skills", key: "6" },
  { id: "decisions", label: "Decisions", key: "7" },
  { id: "repos", label: "Repos", key: "8" },
  { id: "config", label: "Config", key: "9" },
  { id: "agents", label: "Agents", key: "a" },
];
const AGENT_FILTERS = ["all", "working", "factory", "personal", "blocked"];
const FACTORY_AGENT_NAME_RE = /^(?:brain|build|orch)-|^(?:ceo|proactive)$/i;
const FACTORY_SPACE_NAMES = new Set(["factory-hq", "factory-proactive", "factory-worker", "factory-decisions", "factory-deployments"]);
const TAB_IDS = TABS.map((t) => t.id);
const SINCE = ["all", "30d", "7d", "24h", "today"];
const STAGES = ["plan", "implement", "review", "deliver", "closeout"];
const STAGE_SHORT = { plan: "plan", implement: "impl", review: "rev", deliver: "deliv", closeout: "close", done: "done" };
const RELEASE_FAILED = new Set(["ci_failed", "deploy_failed", "rollout_failed"]);
const RELEASE_SETTLED = new Set(["ci_green", "deployed", "skipped"]);
const LANE_TERMINAL = new Set(["DONE", "CLEANED", "CANCELLED"]);
const LANE_FILTERS = ["active", "attention", "running", "done", "all"];
const LANE_SORTS = ["urgency", "updated", "created", "stage", "elapsed", "lane"];
const BEAD_STATUSES = ["all", "open", "in_progress", "blocked", "closed"];
const REPO_FILTERS = ["all", "enabled", "prioritized", "disabled"];
const HQ_DOTFILES_ALERT_SOURCES = new Set([
  "ceo_blocked",
  "ceo_permission",
  "proactive_permission",
  "proactive_timeout",
  "proactive_fallback",
  "proactive_undelivered",
  "honcho_not_configured",
  "agy_watch",
  "agy_host_error",
  "agy_model_error",
  "agy_eligibility_error",
  "startup_blocked",
]);
const ALERT_BEAD_LINE_RE = /^(?:Beads?|Issue):\s*(.+)$/m;
const ALERT_PIPE_REPO_RE = /\|\s*Repo:\s*([A-Za-z0-9_.-]+)/;
const ALERT_REPO_LINE_RE = /^Repo:\s*([A-Za-z0-9_.-]+)/m;
const ALERT_IN_REPO_RE = /\bin\s+([A-Za-z0-9_.-]+)\s*$/;
const ALERT_PAREN_REPO_RE = /^[A-Za-z0-9_.-]+\s*\(([^)]+)\)/;
const ALERT_PROPOSAL_TITLE_RE = /^Proposal:\s*([A-Za-z0-9_.-]+)\b/;

function extractAlertBeadRefs(body, title = "") {
  const beadIds = [];
  let repo = "";
  const bodyStr = String(body ?? "");
  if (bodyStr) {
    const match = bodyStr.match(ALERT_BEAD_LINE_RE);
    if (match) {
      const line = match[1].trim();
      const pipeRepo = line.match(ALERT_PIPE_REPO_RE);
      let head = "";
      if (pipeRepo) {
        repo = pipeRepo[1].trim();
        head = line.slice(0, pipeRepo.index).trim();
      } else {
        const lineBeforePipe = line.split("|", 1)[0].trim();
        head = lineBeforePipe.split(/\.(?:\s|$)/, 2)[0].trim();
        const inRepo = head.match(ALERT_IN_REPO_RE);
        if (inRepo) {
          repo = inRepo[1].trim();
          head = head.slice(0, inRepo.index).trim();
        } else {
          const paren = head.match(ALERT_PAREN_REPO_RE);
          if (paren) {
            for (const seg of paren[1].split(",")) {
              const candRepo = seg.trim();
              if (candRepo && !candRepo.includes(" ") && !candRepo.includes(":") && !/^P[0-4]$/.test(candRepo)) {
                repo = candRepo;
                break;
              }
            }
          }
        }
      }
      const withoutParens = head.replace(/\([^)]*\)/g, "");
      for (const part of withoutParens.split(",")) {
        const tok = part.trim().replace(/[.:;]+$/, "");
        if (tok && /^[A-Za-z0-9_.-]+$/.test(tok) && !beadIds.includes(tok)) {
          beadIds.push(tok);
        }
      }
    }
    if (!repo) {
      const repoLine = bodyStr.match(ALERT_REPO_LINE_RE);
      if (repoLine) repo = repoLine[1].trim();
    }
  }
  if (beadIds.length === 0 && title) {
    const tmatch = String(title).trim().match(ALERT_PROPOSAL_TITLE_RE);
    if (tmatch) beadIds.push(tmatch[1].trim());
  }
  return { beadIds, repo };
}

function cfgNumeric(v) {
  return v !== null && v !== undefined && Number.isFinite(Number(v)) ? Number(v) : null;
}

const BD_WARN_LINE_RE = /^(?:warn(?:\[\d+\]|:|\s)|warning:)/i;
const BD_HINT_LINE_RE = /^(?:hint:|note:)/i;

export function orderBdErrorLines(raw) {
  const buckets = { error: [], other: [], warning: [], hint: [] };
  const seen = { error: new Set(), other: new Set(), warning: new Set(), hint: new Set() };
  let current = "other";
  for (const rawLine of String(raw ?? "").split(/\r?\n/)) {
    const trimmed = rawLine.trim();
    if (!trimmed) {
      current = "other";
      continue;
    }
    if (trimmed.toLowerCase().startsWith("note: bd --json output format will change")) continue;
    const isContinuation = /^\s/.test(rawLine);
    let bucket = current;
    if (!isContinuation) {
      if (/^error:/i.test(trimmed)) bucket = "error";
      else if (BD_WARN_LINE_RE.test(trimmed)) bucket = "warning";
      else if (BD_HINT_LINE_RE.test(trimmed)) bucket = "hint";
      else bucket = "other";
      current = bucket;
    }
    if (!seen[bucket].has(trimmed)) {
      seen[bucket].add(trimmed);
      buckets[bucket].push(trimmed);
    }
  }
  return [...buckets.error, ...buckets.other, ...buckets.warning, ...buckets.hint];
}

export function summarizeBdError(raw) {
  const ordered = orderBdErrorLines(raw);
  return ordered.length ? ordered[0] : "";
}

export function parseCfgNumber(raw, { min = 0, max = null, allowFloat = false } = {}) {
  const trimmed = String(raw ?? "").trim();
  if (!trimmed) return { ok: false, empty: true, value: null, error: "empty" };
  const normalized = allowFloat ? trimmed.replace(",", ".") : trimmed;
  const re = allowFloat ? /^-?\d+(?:\.\d+)?$/ : /^-?\d+$/;
  if (!re.test(normalized)) {
    return { ok: false, empty: false, value: null, error: allowFloat ? "number" : "integer" };
  }
  const n = Number(normalized);
  if (!Number.isFinite(n)) {
    return { ok: false, empty: false, value: null, error: "number" };
  }
  if (min !== null && min !== undefined && n < min) {
    return { ok: false, empty: false, value: null, error: `min ${min}` };
  }
  if (max !== null && max !== undefined && n > max) {
    return { ok: false, empty: false, value: null, error: `max ${max}` };
  }
  const value = n === 0 ? 0 : allowFloat ? n : Math.trunc(n);
  return { ok: true, empty: false, value, error: null };
}

export function palette(t) {
  return {
    perm: "#fab387",
    alert: t.ansi1 || t.blocked || "#f38ba8",
    warn: t.ansi3 || "#f9e2af",
    ok: t.ansi2 || t.done || "#a6e3a1",
    info: t.ansi4 || t.accent || "#89b4fa",
    violet: t.ansi5 || "#cba6f7",
    teal: t.ansi6 || "#94e2d5",
    working: t.working || t.ansi4 || "#89b4fa",
    blocked: t.blocked || t.ansi1 || "#f38ba8",
    done: t.done || t.ansi2 || "#a6e3a1",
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

function pct(rate) {
  if (rate === null || rate === undefined || !Number.isFinite(Number(rate))) return "n/a";
  return `${Math.round(Number(rate) * 100)}%`;
}

function fmtDur(seconds) {
  if (seconds === null || seconds === undefined || !Number.isFinite(Number(seconds))) return "n/a";
  let s = Math.max(0, Math.round(Number(seconds)));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m${String(s % 60).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h}h${String(m % 60).padStart(2, "0")}m`;
  return `${Math.floor(h / 24)}d${h % 24}h`;
}

function fmtAgo(epochSeconds, nowMs = Date.now()) {
  if (!epochSeconds) return "";
  const s = Math.max(0, nowMs / 1000 - Number(epochSeconds));
  if (s < 60) return `${Math.round(s)}s`;
  if (s < 3600) return `${Math.round(s / 60)}m`;
  if (s < 86400) return `${Math.round(s / 3600)}h`;
  return `${Math.round(s / 86400)}d`;
}

function fmtIsoAgo(iso, nowMs = Date.now()) {
  const ms = Date.parse(iso || "");
  return Number.isFinite(ms) ? fmtAgo(ms / 1000, nowMs) : "";
}

function fmtTokens(n) {
  const v = num(n);
  if (v >= 1e9) return `${(v / 1e9).toFixed(2)}B`;
  if (v >= 1e6) return `${(v / 1e6).toFixed(1)}M`;
  if (v >= 1e3) return `${(v / 1e3).toFixed(1)}k`;
  return String(Math.round(v));
}

function fmtCost(usd) {
  if (usd === null || usd === undefined) return "";
  const v = num(usd);
  return v >= 1 ? `$${v.toFixed(2)}` : `$${v.toFixed(3)}`;
}

function words(s) {
  return String(s ?? "").replace(/_/g, " ");
}

function clip(s, n) {
  const str = String(s ?? "").replace(/\s+/g, " ").trim();
  return str.length > n ? `${str.slice(0, n - 1)}…` : str;
}

function laneActive(lane) {
  return !LANE_TERMINAL.has(String(lane?.status ?? "")) && lane?.stage !== "done";
}

function releaseTone(status, c) {
  if (RELEASE_FAILED.has(status)) return c.alert;
  if (status === "await_deploy_approval") return c.warn;
  if (status === "deployed" || status === "ci_green") return c.ok;
  if (status === "skipped") return c.idle;
  return c.info;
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

function isCleanupHold(blocker) {
  return String(blocker ?? "").toLowerCase().includes("cleanup_hold:");
}

function isProgressStalled(prog, nowSec = Date.now() / 1000) {
  if (!prog) return false;
  if (prog.is_stalled !== undefined && prog.is_stalled !== null) return Boolean(prog.is_stalled);
  const updated = num(prog.updated_at, 0);
  const ttl = num(prog.heartbeat_ttl_s, 0);
  return updated > 0 && ttl > 0 && nowSec - updated > ttl;
}

export function laneStatusMeta(lane, c, nowSec = Date.now() / 1000) {
  const raw = String(lane?.status ?? "").trim().toUpperCase();
  const paneList = Array.isArray(lane?.panes) ? lane.panes : [];
  const paneStates = paneList.map((p) => String(p?.status ?? "").trim().toLowerCase()).filter(Boolean);
  const prog = lane?.progress ?? null;
  const toneColor = (tone) => c?.[tone] ?? c?.info ?? "#89b4fa";
  const make = (code, label, short, icon, tone, urgency, bucket) => ({
    code,
    label,
    short,
    icon,
    tone,
    color: toneColor(tone),
    urgency,
    bucket,
  });

  if (raw === "AWAIT_INTAKE") return make("needs_intake", "Needs intake", "intake", "▲", "alert", 0, "attention");
  if (raw === "NEEDS_USER" && String(lane?.failure_category ?? "").trim().toLowerCase() === "permission_blocked") {
    return make("permission", "Needs perm", "perm", "🔑", "perm", 0, "attention");
  }
  if (raw === "NEEDS_USER") return make("needs_user", "Needs you", "user", "▲", "alert", 0, "attention");
  if ((raw === "RUN" || raw === "RUNNING") && paneStates.includes("blocked")) {
    return make("pane_blocked", "Pane blocked", "blocked", "▲", "alert", 0, "attention");
  }
  if (raw === "BLOCKED_LANE" || raw.includes("BLOCK") || raw.includes("FAIL")) {
    return make("blocked", "Blocked", "blocked", "▲", "alert", 0, "attention");
  }
  if (raw === "DONE" && isCleanupHold(lane?.blocker_summary)) {
    return make("cleanup_hold", "Cleanup hold", "hold", "▲", "alert", 0, "attention");
  }
  if (raw === "DONE" && String(lane?.blocker_summary ?? "").trim().startsWith("deploy_failed:")) {
    return make("deploy_failed", "Deploy fail", "depfail", "▲", "alert", 0, "attention");
  }
  if (raw === "DONE" && String(lane?.blocker_summary ?? "").trim().startsWith("awaiting_deploy:")) {
    return make("deploying", "Deploying", "deploy", "●", "working", 2, "waiting");
  }
  if ((raw === "RUN" || raw === "RUNNING") && prog?.is_failed) {
    return make("failed", "Failed", "failed", "✗", "alert", 0, "attention");
  }
  if (raw === "NEEDS_CEO") return make("needs_ceo", "Needs CEO", "ceo", "▲", "warn", 1, "waiting");
  if (raw === "HELD") return make("held", "Held", "held", "⏸", "warn", 1, "waiting");
  if (raw === "WAIT_WIKI_LOCK") return make("wiki_wait", "Wiki wait", "wiki", "◌", "warn", 1, "waiting");
  if ((raw === "RUN" || raw === "RUNNING") && isProgressStalled(prog, nowSec)) {
    return make("stalled", "Stalled", "stalled", "◌", "warn", 1, "waiting");
  }
  if (raw === "DONE") return make("ready", "Ready", "ready", "✓", "ok", 3, "done");
  if (raw === "CLEANED") return make("cleaned", "Cleaned", "cleaned", "·", "idle", 4, "done");
  if (raw === "CANCELLED") return make("cancelled", "Cancelled", "cancel", "·", "idle", 4, "done");
  if (raw === "RUN" || raw === "RUNNING") {
    if (paneStates.includes("working")) return make("working", "Working", "working", "●", "working", 2, "running");
    if (paneStates.length > 0) return make("idle", "Idle", "idle", "◌", "idle", 2, "running");
    return make("running", "Running", "running", "●", "working", 2, "running");
  }
  if (lane?.active ?? !LANE_TERMINAL.has(raw)) {
    return make("running", words(raw) || "Running", "running", "●", "info", 2, "running");
  }
  return make("done", words(raw) || "Done", "done", "·", "idle", 4, "done");
}

export function summarizeLanes(lanes, c, nowSec = Date.now() / 1000) {
  const stage_occupancy = Object.fromEntries(STAGES.map((st) => [st, 0]));
  const out = { total: lanes.length, active: 0, held: 0, attention: 0, waiting: 0, working: 0, idle: 0, ready: 0, done: 0, stage_occupancy };
  for (const l of lanes) {
    const raw = String(l?.status ?? "").toUpperCase();
    const isHeld = Boolean(l?.held) || raw === "HELD";
    const active = !isHeld && Boolean(l?.active ?? !LANE_TERMINAL.has(raw));
    if (isHeld) {
      out.held += 1;
    } else if (active) {
      out.active += 1;
      if (l?.stage in stage_occupancy) stage_occupancy[l.stage] += 1;
    }
    const meta = laneStatusMeta(l, c, nowSec);
    if (meta.code === "held") continue;
    if (meta.bucket === "attention") out.attention += 1;
    else if (meta.bucket === "waiting") out.waiting += 1;
    else if (meta.bucket === "running") {
      if (meta.code === "idle") out.idle += 1;
      else out.working += 1;
    } else if (meta.bucket === "done") {
      out.done += 1;
      if (meta.code === "ready") out.ready += 1;
    }
  }
  return out;
}

export function sortAndFilterLanes(lanes, { filter = "active", sort = "urgency", repo = null, c = null, nowSec = Date.now() / 1000 } = {}) {
  const f = LANE_FILTERS.includes(filter) ? filter : "all";
  const s = LANE_SORTS.includes(sort) ? sort : "urgency";
  const withMeta = [];
  for (const l of lanes) {
    if (repo && l.repo_name !== repo) continue;
    const raw = String(l?.status ?? "").toUpperCase();
    const isHeld = Boolean(l?.held) || raw === "HELD";
    const meta = laneStatusMeta(l, c, nowSec);
    const active = !isHeld && Boolean(l?.active ?? !LANE_TERMINAL.has(raw));
    const open = active || isHeld;
    if (f === "active" && !open) continue;
    if (f === "attention" && meta.bucket !== "attention") continue;
    if (f === "running" && meta.bucket !== "running") continue;
    if (f === "done" && meta.bucket !== "done") continue;
    withMeta.push({ l, meta, active: open });
  }
  withMeta.sort((a, b) => {
    if (s === "updated") {
      if (a.active !== b.active) return a.active ? -1 : 1;
      return num(b.l.updated_at) - num(a.l.updated_at) || String(a.l.lane_id).localeCompare(String(b.l.lane_id));
    }
    if (s === "created") {
      return num(b.l.created_at) - num(a.l.created_at) || String(a.l.lane_id).localeCompare(String(b.l.lane_id));
    }
    if (s === "stage") {
      const ia = STAGES.includes(a.l.stage) ? STAGES.indexOf(a.l.stage) : 99;
      const ib = STAGES.includes(b.l.stage) ? STAGES.indexOf(b.l.stage) : 99;
      return ia - ib || a.meta.urgency - b.meta.urgency || num(b.l.created_at) - num(a.l.created_at) || String(a.l.lane_id).localeCompare(String(b.l.lane_id));
    }
    if (s === "elapsed") {
      if (a.active !== b.active) return a.active ? -1 : 1;
      const ea = (a.l.completed_at ?? nowSec) - num(a.l.created_at);
      const eb = (b.l.completed_at ?? nowSec) - num(b.l.created_at);
      return eb - ea || String(a.l.lane_id).localeCompare(String(b.l.lane_id));
    }
    if (s === "lane") {
      return String(a.l.lane_id).toLowerCase().localeCompare(String(b.l.lane_id).toLowerCase()) || num(b.l.created_at) - num(a.l.created_at);
    }
    return a.meta.urgency - b.meta.urgency || num(b.l.created_at) - num(a.l.created_at) || String(a.l.lane_id).localeCompare(String(b.l.lane_id));
  });
  return withMeta.map((x) => x.l);
}

function laneTone(lane, c) {
  return laneStatusMeta(lane, c).color;
}

function priorityTone(p, c) {
  return num(p, 2) <= 1 ? c.warn : c.idle;
}

function beadTone(status, c) {
  return { open: c.idle, in_progress: c.info, blocked: c.alert, closed: c.ok, deferred: c.warn }[status] ?? c.idle;
}

function paneTone(status, c) {
  return { working: c.working, blocked: c.blocked, done: c.done, idle: c.idle }[status] ?? c.idle;
}

function evalTone(status, c) {
  const s = String(status ?? "");
  if (s === "pass" || s === "passed" || s === "ok") return c.ok;
  if (s === "fail" || s === "failed" || s === "error") return c.alert;
  if (s === "warn" || s === "partial" || s === "blocked") return c.warn;
  return c.idle;
}

function pill(text, color, { solid = false, size = 11 } = {}) {
  return div()
    .flex_none()
    .px(7)
    .py(1)
    .rounded(999)
    .bg(alpha(color, solid ? 0.9 : 0.16))
    .text_color(color)
    .text_size(size)
    .font_medium()
    .whitespace_nowrap()
    .child(String(text));
}

function dot(color, size = 8) {
  return div().flex_none().w(size).h(size).rounded(999).bg(color);
}

function card(t, { title, right, body, accent, grow = false }) {
  const head = h_flex()
    .items_center()
    .justify_between()
    .gap(8)
    .child(
      h_flex()
        .items_center()
        .gap(8)
        .when(Boolean(accent), (el) => el.child(div().w(3).h(14).rounded(2).bg(accent)))
        .child(div().text_size(12).font_semibold().text_color(t.foreground).child(title)),
    )
    .when(right !== undefined && right !== null, (el) => el.child(right));
  return v_flex()
    .when(grow, (el) => el.flex_1())
    .min_w(0)
    .p(14)
    .gap(10)
    .rounded(12)
    .bg(t.surface)
    .border_1()
    .border_color(t.border)
    .child(head)
    .child(body);
}

function tile(t, label, value, { tone, sub } = {}) {
  return v_flex()
    .flex_1()
    .min_w(118)
    .px(12)
    .py(10)
    .gap(2)
    .rounded(10)
    .bg(t.raised)
    .border_1()
    .border_color(alpha(tone ?? t.border, tone ? 0.35 : 1))
    .child(div().text_size(10).font_medium().text_color(t.dim).child(label.toUpperCase()))
    .child(div().text_size(20).font_semibold().text_color(tone ?? t.foreground).truncate().child(String(value)))
    .when(Boolean(sub), (el) => el.child(div().text_size(11).text_color(t.muted).truncate().child(sub)));
}

function meter(t, value, max, color, { height = 6 } = {}) {
  const share = max > 0 ? Math.max(0, Math.min(1, value / max)) : 0;
  return h_flex()
    .w_full()
    .h(height)
    .rounded(height)
    .bg(t.hover)
    .overflow_hidden()
    .child(div().h_full().w(`${(share * 100).toFixed(1)}%`).rounded(height).bg(color));
}

function stacked(t, parts, { height = 10 } = {}) {
  const total = parts.reduce((a, p) => a + num(p.value), 0);
  return h_flex()
    .w_full()
    .h(height)
    .rounded(height)
    .bg(t.hover)
    .overflow_hidden()
    .children(
      total > 0
        ? parts.filter((p) => num(p.value) > 0).map((p) => div().h_full().w(`${((num(p.value) / total) * 100).toFixed(2)}%`).bg(p.color))
        : [],
    );
}

function stageTrack(t, c, stage, { width = 14 } = {}) {
  const cur = STAGES.indexOf(stage);
  const idx = stage === "done" ? STAGES.length : cur;
  return h_flex()
    .gap(3)
    .items_center()
    .children(
      STAGES.map((st, i) =>
        div()
          .w(width)
          .h(6)
          .rounded(3)
          .bg(i < idx ? c.ok : i === idx ? c.working : t.hover)
          .when(i === idx, (el) => el.loop("opacity", { from: 0.45, to: 1, period: 1400 })),
      ),
    );
}

function legend(t, items) {
  return h_flex()
    .gap(12)
    .flex_wrap()
    .children(items.map(([label, color]) => h_flex().gap(5).items_center().child(dot(color, 7)).child(div().text_size(11).text_color(t.muted).child(label))));
}

function columns(t, buckets, series, { height = 150, labelEvery } = {}) {
  const totals = buckets.map((b) => series.reduce((a, s) => a + num(b[s.key]), 0));
  const max = Math.max(1, ...totals);
  const every = labelEvery ?? Math.max(1, Math.ceil(buckets.length / 10));
  return v_flex()
    .w_full()
    .gap(4)
    .child(
      h_flex()
        .w_full()
        .h(height)
        .items_end()
        .gap(3)
        .px(2)
        .border_b(1)
        .border_color(t.border)
        .children(
          buckets.map((b, i) =>
            v_flex()
              .id(`col-${series[0]?.key ?? "s"}-${i}`)
              .flex_1()
              .min_w(2)
              .h_full()
              .justify_end()
              .tooltip(`${b.label ?? i}: ${series.map((s) => `${s.label} ${s.fmt ? s.fmt(num(b[s.key])) : num(b[s.key])}`).join(" · ")}`)
              .children(
                series
                  .slice()
                  .reverse()
                  .filter((s) => num(b[s.key]) > 0)
                  .map((s) => div().w_full().h(Math.max(2, (num(b[s.key]) / max) * (height - 8))).bg(s.color).rounded(2)),
              ),
          ),
        ),
    )
    .child(
      h_flex()
        .w_full()
        .gap(3)
        .px(2)
        .children(
          buckets.map((b, i) =>
            div()
              .flex_1()
              .min_w(2)
              .text_size(9)
              .text_color(t.dim)
              .overflow_hidden()
              .whitespace_nowrap()
              .child(i % every === 0 ? String(b.label ?? "") : ""),
          ),
        ),
    );
}

function statusMeta(status, c, t) {
  const s = String(status ?? "").toLowerCase();
  const has = (...ws) => ws.some((w) => s.includes(w));
  if (!s || has("not_run", "skip", "cancel", "disabled", "n/a", "none")) return { tone: t.dim, icon: "·" };
  if (has("held", "hold", "paused")) return { tone: c.warn, icon: "⏸" };
  if (has("fail", "error", "reject")) return { tone: c.alert, icon: "✗" };
  if (has("block", "needs_user", "needs_intake", "offline", "unreachable")) return { tone: c.alert, icon: "▲" };
  if (has("wait", "stale", "await", "pending", "partial", "warn", "queued", "unobserved", "deferred", "stall", "unknown")) return { tone: c.warn, icon: "◌" };
  if (has("done", "deployed", "green", "success", "pass", "enabled", "healthy", "connected", "observed", "closed", "ready", "cleaned") || s === "ok" || s === "local") {
    return { tone: c.ok, icon: "✓" };
  }
  if (has("run", "work", "progress")) return { tone: c.info, icon: "●" };
  return { tone: t.muted, icon: "·" };
}

function statusPill(t, c, status, { label = null, tone = null, size = 11 } = {}) {
  const m = statusMeta(status, c, t);
  return pill(`${m.icon} ${label ?? words(status)}`, tone ?? m.tone, { size });
}

function ago(rel) {
  return rel ? `${rel} ago` : "—";
}

function keyCap(t, k) {
  return div().flex_none().px(5).rounded(4).bg(alpha(t.dim, 0.18)).text_size(10).font_semibold().text_color(t.foreground).whitespace_nowrap().child(String(k));
}

function summaryLine(t, parts) {
  const items = parts.filter((p) => p !== null && p !== undefined && p !== false && p !== "");
  const out = [];
  items.forEach((p, i) => {
    if (i > 0) out.push(div().flex_none().text_size(11).text_color(t.dim).child("·"));
    const [label, color] = Array.isArray(p) ? p : [p, null];
    out.push(
      div()
        .flex_none()
        .text_size(11)
        .whitespace_nowrap()
        .text_color(color ?? t.muted)
        .when(Boolean(color), (el) => el.font_medium())
        .child(String(label)),
    );
  });
  return h_flex().min_w(0).gap(6).items_center().flex_wrap().children(out);
}

function pageHeader(t, { title, summary = [], tone = null, right = [] } = {}) {
  return h_flex()
    .flex_none()
    .flex_wrap()
    .gap(8)
    .items_center()
    .justify_between()
    .child(
      h_flex()
        .min_w(0)
        .gap(10)
        .items_center()
        .child(div().flex_none().w(3).h(18).rounded(2).bg(tone ?? t.accent))
        .child(div().flex_none().text_size(15).font_semibold().text_color(t.foreground).child(title)),
    )
    .child(
      h_flex()
        .min_w(0)
        .flex_wrap()
        .gap(8)
        .items_center()
        .child(summaryLine(t, summary))
        .children(right.filter(Boolean)),
    );
}

function chipGroup(t, { label, key = null, chips = [] }) {
  return h_flex()
    .gap(5)
    .items_center()
    .flex_wrap()
    .when(Boolean(key), (el) => el.child(keyCap(t, key)))
    .child(div().flex_none().text_size(11).text_color(t.dim).whitespace_nowrap().child(label))
    .children(chips.filter(Boolean));
}

function toolbar(t, groups, right = []) {
  const gs = groups.filter(Boolean);
  const rs = right.filter(Boolean);
  const nodes = [];
  gs.forEach((g, i) => {
    if (i > 0) nodes.push(div().flex_none().w(1).h(16).bg(t.border));
    nodes.push(chipGroup(t, g));
  });
  return h_flex()
    .flex_none()
    .flex_wrap()
    .gap(8)
    .items_center()
    .px(10)
    .py(6)
    .rounded(10)
    .bg(t.surface)
    .border_1()
    .border_color(t.border)
    .children(nodes)
    .when(rs.length > 0, (el) => el.child(div().flex_1()).children(rs));
}

function emptyState(t, text, hint = "", { tone = null, error = false } = {}) {
  return h_flex()
    .flex_wrap()
    .gap(8)
    .items_center()
    .py(10)
    .px(4)
    .child(dot(tone ?? t.dim, 7))
    .child(div().flex_none().text_size(12).text_color(error && tone ? tone : t.muted).child(text))
    .when(Boolean(hint), (el) => el.child(div().min_w(0).text_size(11).text_color(t.dim).truncate().tooltip(String(hint)).child(`— ${hint}`)));
}

function tableHeader(t, cols) {
  return h_flex()
    .flex_none()
    .gap(6)
    .pl(7)
    .pr(9)
    .pb(5)
    .items_center()
    .overflow_hidden()
    .border_b(1)
    .border_color(t.border)
    .child(div().flex_none().w(3))
    .children(
      cols.map((col) => {
        const el = div().text_size(10).font_medium().text_color(t.dim).whitespace_nowrap().overflow_hidden().child(String(col.label ?? "").toUpperCase());
        return (col.flex ? el.flex_1().min_w(0) : el.flex_none().w(col.w ?? 60)).when(Boolean(col.right), (e2) => e2.text_right());
      }),
    );
}

function rowShell(t, { id, tone = null, open = false, compact = false, tint = false, onClick = null } = {}) {
  const tinted = tint && Boolean(tone);
  return h_flex()
    .id(id)
    .gap(6)
    .pl(6)
    .pr(8)
    .py(compact ? 5 : 7)
    .items_center()
    .overflow_hidden()
    .rounded(8)
    .border_1()
    .border_color(open ? alpha(t.accent, 0.55) : tinted ? alpha(tone, 0.3) : alpha(t.border, 0))
    .bg(open ? alpha(t.accent, 0.12) : tinted ? alpha(tone, 0.07) : alpha(t.accent, 0))
    .when(typeof onClick === "function", (el) =>
      el
        .cursor_pointer()
        .hover((s) => s.bg(open ? alpha(t.accent, 0.18) : tinted ? alpha(tone, 0.14) : t.hover))
        .on_click(onClick),
    )
    .child(div().flex_none().w(3).h(compact ? 18 : 26).rounded(2).bg(open ? t.accent : tone ?? alpha(t.border, 0)));
}

function ageCell(t, rel, w = 56) {
  return div().w(w).flex_none().text_size(10).text_color(t.dim).text_right().whitespace_nowrap().child(ago(rel));
}

function factGrid(t, facts, { labelW = 110 } = {}) {
  const rows = facts.filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "");
  return v_flex()
    .gap(3)
    .children(
      rows.map(([k, v]) =>
        h_flex()
          .gap(10)
          .child(div().w(labelW).flex_none().text_size(11).text_color(t.dim).child(k))
          .child(div().flex_1().min_w(0).text_size(11).text_color(t.foreground).truncate().tooltip(String(v)).child(String(v))),
      ),
    );
}

function detailPanel(t, tone = null) {
  return v_flex()
    .ml(19)
    .mt(2)
    .mb(6)
    .px(12)
    .py(10)
    .gap(8)
    .rounded(8)
    .bg(t.raised)
    .border_1()
    .border_color(tone ? alpha(tone, 0.3) : t.border);
}

function cardRight(t, text) {
  return div().text_size(11).text_color(t.dim).whitespace_nowrap().child(text);
}

const LANE_ACT_W = 112;
const LANE_COLS = [
  { label: "Lane", w: 144 },
  { label: "Stage", w: 70 },
  { label: "Status", w: 106 },
  { label: "Panes", w: 34 },
  { label: "Detail", flex: true },
  { label: "Repairs · time", w: 96, right: true },
  { label: "", w: LANE_ACT_W },
];
const BEAD_COLS = [
  { label: "Pri", w: 24 },
  { label: "Status", w: 94 },
  { label: "ID", w: 112 },
  { label: "Title", flex: true },
  { label: "Type", w: 54 },
  { label: "Repo", w: 100 },
  { label: "Updated", w: 48, right: true },
  { label: "", w: 64 },
];
const RELEASE_ACT_W = 124;
const RELEASE_COLS = [
  { label: "Release", w: 140 },
  { label: "Status", w: 134 },
  { label: "CI", w: 76 },
  { label: "Stages", w: 60 },
  { label: "Detail", flex: true },
  { label: "Updated", w: 48, right: true },
  { label: "", w: RELEASE_ACT_W },
];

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

const DEFAULT_INTERVAL_MS = 15000;
const CONFIRM_MS = 5000;
const BEAD_LIMIT = 150;

export default class FactoryHq extends View {
  init(p, cx) {
    const p0 = p ?? {};
    this.tab = TAB_IDS.includes(p0.tab) ? p0.tab : "dash";
    this.since = SINCE.includes(p0.since) ? p0.since : "all";
    this.data = null;
    this.error = null;
    this.loading = false;
    this.lastOk = 0;
    this.loaded = { core: false, beads: false, stats: false, skills: false };
    this.loadedSince = { stats: null, skills: null };
    this.pendingRefresh = null;
    this.expanded = new Set();
    this.beadStatus = "open";
    this.beadRepo = null;
    this.repoFilter = "all";
    this.agentsFilter = "all";
    this.agentsHost = "all";
    this.lanesFilter = "active";
    this.lanesSort = "urgency";
    this.lanesRepo = null;
    this.releasesAll = false;
    this.pending = null;
    this.flash = null;
    this.busyAction = null;
    this.decisionTarget = p0.target ?? null;
    this.decisionOptionByTarget = new Map();
    this.decisionNote = "";
    this.decisionInputFocused = false;
    this.decisionInput = null;
    this.spawnDraft = null;
    this.spawnTitleFocused = false;
    this.spawnNoteFocused = false;
    this.spawnRepoPickerOpen = false;
    this.spawnRepoAllNodes = false;
    this.spawnRepoQuery = "";
    this.spawnRepoFilterFocused = false;
    this.spawnTitleInput = null;
    this.spawnNoteInput = null;
    this.spawnRepoFilterInput = null;
    this.cfgInputs = new Map();
    this.cfgFocusedId = null;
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
      this.spawnTitleInput = InputState.new({ placeholder: "New bead title for factory work…" });
      this.spawnTitleInput.on("change", (_e, cx) => {
        if (this.spawnDraft) this.spawnDraft.title = this.spawnTitleInput.value();
        cx.notify();
      });
      this.spawnTitleInput.on("focus", (_e, cx) => {
        this.spawnTitleFocused = true;
        cx.notify();
      });
      this.spawnTitleInput.on("blur", (_e, cx) => {
        this.spawnTitleFocused = false;
        cx.notify();
      });
      this.spawnTitleInput.on("submit", (_e, cx) => {
        if (!this.spawnDraft) return;
        if (this.spawnNoteInput) this.spawnNoteInput.focus?.();
        else this.submitSpawnWork(cx);
      });
      this.spawnNoteInput = InputState.new({ placeholder: "Annotation or description for agent work (optional)…" });
      this.spawnNoteInput.on("change", (_e, cx) => {
        if (this.spawnDraft) this.spawnDraft.note = this.spawnNoteInput.value();
        cx.notify();
      });
      this.spawnNoteInput.on("focus", (_e, cx) => {
        this.spawnNoteFocused = true;
        cx.notify();
      });
      this.spawnNoteInput.on("blur", (_e, cx) => {
        this.spawnNoteFocused = false;
        cx.notify();
      });
      this.spawnNoteInput.on("submit", (_e, cx) => {
        if (this.spawnDraft) this.submitSpawnWork(cx);
      });
      this.spawnRepoFilterInput = InputState.new({ placeholder: "Filter repos (name, node, or path)…" });
      this.spawnRepoFilterInput.on("change", (_e, cx) => {
        this.spawnRepoQuery = this.spawnRepoFilterInput.value();
        cx.notify();
      });
      this.spawnRepoFilterInput.on("focus", (_e, cx) => {
        this.spawnRepoFilterFocused = true;
        cx.notify();
      });
      this.spawnRepoFilterInput.on("blur", (_e, cx) => {
        this.spawnRepoFilterFocused = false;
        cx.notify();
      });
      this.spawnRepoFilterInput.on("submit", (_e, cx) => {
        const d = this.spawnDraft;
        if (!d) return;
        const catalog = this.spawnRepoCatalog();
        const selectedKey = d.repoPath ? `${d.machine || ""}:${d.repoPath}` : "";
        const { choices } = this.spawnRepoPickerChoices(catalog, selectedKey);
        if (choices.length === 1) {
          const hit = choices[0];
          d.repo = hit.repo;
          d.repoPath = hit.repoPath;
          d.machine = hit.machine;
          d.repoAutoMatched = false;
          this.spawnRepoPickerOpen = false;
          this.spawnRepoQuery = "";
          this.spawnRepoFilterFocused = false;
          this.spawnRepoFilterInput?.set_value?.("");
          if (d.title) this.spawnNoteInput?.focus?.();
          else this.spawnTitleInput?.focus?.();
          cx.notify();
        }
      });
      this.syncCfgInputs();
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
        else if (TAB_IDS.includes(cmd)) this.setTab(cmd, cx);
        cx.notify();
      }
    });
  }

  get lanesAll() {
    return this.lanesFilter === "all";
  }

  set lanesAll(value) {
    this.lanesFilter = value ? "all" : "active";
  }

  machine() {
    return props()?.machine ?? null;
  }

  command() {
    const own = props()?.command;
    if (own) return own;
    return this.machine() ? "factory-ctl" : `${home()}/.local/bin/factory-ctl`;
  }

  tabNeeds(tab = this.tab) {
    if (tab === "dash") return { beads: true, stats: true, skills: false };
    if (tab === "beads" || tab === "repos") return { beads: true, stats: false, skills: false };
    if (tab === "stats" || tab === "graphs") return { beads: false, stats: true, skills: false };
    if (tab === "skills") return { beads: false, stats: false, skills: true };
    return { beads: false, stats: false, skills: false };
  }

  snapshotArgs({ beads = false, stats = false, skills = false, cached = true, fresh = false } = {}) {
    const args = ["hq-snapshot", "--since", this.since, "--no-sync-tokens"];
    if (!beads) args.push("--no-beads");
    if (!stats) args.push("--no-stats");
    if (!skills) args.push("--no-skills");
    if (fresh) args.push("--fresh");
    else if (cached) args.push("--cached");
    return args;
  }

  mergeSnapshot(parsed, { beads = false, stats = false, skills = false } = {}) {
    const prev = this.data;
    if (!prev) {
      this.data = parsed;
    } else {
      const merged = { ...parsed };
      const prevKpis = prev.kpis ?? {};
      const nextKpis = { ...(parsed.kpis ?? {}) };
      if (!beads && this.loaded.beads && prev.beads) {
        merged.beads = prev.beads;
        nextKpis.open_beads = prevKpis.open_beads;
        nextKpis.in_progress_beads = prevKpis.in_progress_beads;
        nextKpis.blocked_beads = prevKpis.blocked_beads;
      }
      if (!stats && this.loaded.stats && prev.stats) {
        merged.stats = prev.stats;
        for (const k of [
          "total_lanes",
          "completed_lanes",
          "completion_rate",
          "first_pass_rate",
          "avg_repair_rounds",
          "lead_time_p50",
          "ceo_wakes",
          "human_escalations",
          "tokens_total",
          "cost_usd",
          "failure_rate",
        ]) {
          if (prevKpis[k] !== undefined) nextKpis[k] = prevKpis[k];
        }
      }
      if (!skills && this.loaded.skills && prev.skills) {
        merged.skills = prev.skills;
      }
      if (!prev.proactive && parsed.proactive) merged.proactive = parsed.proactive;
      else if (!parsed.proactive && prev.proactive) merged.proactive = prev.proactive;
      if (!parsed.config && prev.config) merged.config = prev.config;
      if (!beads && this.loaded.beads && Array.isArray(prev.autospawn_repos) && prev.autospawn_repos.length > 0 && (!Array.isArray(parsed.autospawn_repos) || parsed.autospawn_repos.length === 0)) {
        merged.autospawn_repos = prev.autospawn_repos;
      }
      if (!parsed.wiki_hub && prev.wiki_hub) merged.wiki_hub = prev.wiki_hub;
      merged.kpis = nextKpis;
      this.data = merged;
    }
    this.loaded.core = true;
    if (beads) this.loaded.beads = true;
    if (stats) {
      this.loaded.stats = true;
      this.loadedSince.stats = this.since;
    }
    if (skills) {
      this.loaded.skills = true;
      this.loadedSince.skills = this.since;
    }
    this.syncCfgInputs();
  }

  async _fetchSection(opts) {
    const args = this.snapshotArgs(opts);
    const r = await exec(this.command(), args, { on: this.machine(), timeout: 120000 });
    if (r.code !== 0) throw new Error(String(r.stderr || r.stdout || `exit ${r.code}`).trim().split("\n").slice(-2).join(" "));
    const parsed = JSON.parse(r.stdout);
    if (!parsed || typeof parsed !== "object") throw new Error("hq-snapshot returned no object");
    this.mergeSnapshot(parsed, opts);
    this.error = null;
    this.lastOk = Date.now();
  }

  refresh(cx, { fresh = false, sections = null } = {}) {
    if (this.loading) {
      this.pendingRefresh = { fresh: Boolean(fresh || this.pendingRefresh?.fresh), sections: sections ?? this.pendingRefresh?.sections ?? null };
      return;
    }
    this.loading = true;
    this.pendingRefresh = null;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const needs = sections ?? this.tabNeeds(this.tab);
        const wantsHeavy = Boolean(needs.beads || needs.stats || needs.skills);
        if (!this.data && wantsHeavy) {
          await this._fetchSection({ beads: false, stats: false, skills: false, cached: !fresh, fresh: false });
          cx.notify();
          await this._fetchSection({ ...needs, cached: !fresh, fresh });
        } else {
          await this._fetchSection({ ...needs, cached: !fresh, fresh });
        }
      } catch (e) {
        this.error = String(e?.message ?? e);
      } finally {
        this.loading = false;
        cx.notify();
        if (this.pendingRefresh) {
          const next = this.pendingRefresh;
          this.pendingRefresh = null;
          this.refresh(cx, next);
        }
      }
    });
  }

  action(key, label, args, cx, { followUpArgs = null, confirm = true } = {}) {
    if (this.busyAction) return;
    if (confirm) {
      const now = Date.now();
      if (!this.pending || this.pending.key !== key || now - this.pending.at > CONFIRM_MS) {
        this.pending = { key, at: now };
        cx.notify();
        return;
      }
    }
    this.pending = null;
    this.busyAction = key;
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout: 120000 });
        let ok = r.code === 0;
        let out = String(ok ? r.stdout : r.stderr || r.stdout).trim().split("\n").slice(-1)[0] ?? "";
        if (ok && Array.isArray(followUpArgs) && followUpArgs.length > 0) {
          const r2 = await exec(this.command(), followUpArgs, { on: this.machine(), timeout: 120000 });
          if (r2.code !== 0) {
            ok = false;
            out = String(r2.stderr || r2.stdout || `exit ${r2.code}`).trim().split("\n").slice(-1)[0] ?? "";
          }
        }
        this.flash = { ok, text: `${label}: ${ok ? "done" : "failed"}${out ? ` · ${clip(out, 140)}` : ""}`, at: Date.now() };
        notify({ title: `Factory HQ · ${label}`, body: clip(out, 200) || undefined, level: ok ? "success" : "error" });
      } catch (e) {
        this.flash = { ok: false, text: `${label}: ${String(e?.message ?? e)}`, at: Date.now() };
      } finally {
        this.busyAction = null;
        cx.notify();
        this.refresh(cx, { fresh: true });
      }
    });
  }

  setTab(id, cx = null) {
    if (id !== "config" && this.cfgFocusedId) {
      const entry = this.cfgInputs.get(this.cfgFocusedId);
      if (entry) {
        entry.focused = false;
        entry.state?.blur?.();
      }
      this.cfgFocusedId = null;
    }
    this.tab = id;
    this.pending = null;
    if (id === "config") this.syncCfgInputs();
    if (!cx || !this.data) return;
    const needs = this.tabNeeds(id);
    const missingBeads = needs.beads && !this.loaded.beads;
    const missingStats = needs.stats && (!this.loaded.stats || this.loadedSince.stats !== this.since);
    const missingSkills = needs.skills && (!this.loaded.skills || this.loadedSince.skills !== this.since);
    if (missingBeads || missingStats || missingSkills) {
      this.refresh(cx, {
        fresh: false,
        sections: { beads: missingBeads, stats: missingStats, skills: missingSkills },
      });
    }
  }

  toggle(key) {
    if (this.expanded.has(key)) this.expanded.delete(key);
    else this.expanded.add(key);
  }

  laneSpace(lane) {
    const all = spaces();
    const wid = lane.workspace_id;
    if (wid) {
      const rawWid = wid.includes(":") ? wid.split(":").slice(1).join(":") : wid;
      const mach = lane.machine || (wid.includes(":") ? wid.split(":", 1)[0] : null);
      const hit = all.find(
        (s) =>
          s.id === wid ||
          s.id === rawWid ||
          (mach && s.id === `${mach}/${rawWid}`) ||
          s.id.endsWith(`/${rawWid}`),
      );
      if (hit) return hit;
    }
    const wt = lane.worktree_path;
    if (!wt) return null;
    const ps = panes();
    return all.find((s) => {
      const tabs = new Set((s.tabs ?? []).map((tb) => tb.id));
      return ps.some((pn) => tabs.has(pn.tab) && typeof pn.cwd === "string" && pn.cwd.startsWith(wt));
    }) ?? null;
  }

  lanePanes(lane) {
    if (Array.isArray(lane.panes) && lane.panes.length) return lane.panes;
    const byId = new Map(panes().map((pn) => [pn.pane, pn]));
    const out = [];
    for (const [role, id] of [["orch", lane.orch_pane], ["brain", lane.brain_pane], ["build", lane.build_pane]]) {
      if (!id) continue;
      const rawId = id.includes(":") ? id.split(":").slice(1).join(":") : id;
      const pn = byId.get(id) ?? byId.get(rawId) ?? [...byId.values()].find((x) => x.pane.endsWith(`/${rawId}`));
      if (pn?.status) out.push({ role, status: pn.status });
    }
    return out;
  }

  ceoState() {
    const d = this.data;
    const ceo = agents().find((a) => String(a.pane_name ?? "").toLowerCase() === "ceo" || (a.space_name === "factory-hq" && /ceo/i.test(a.title ?? "")));
    if (d?.ceo?.permission) return { blocked: true, permission: true, detail: d.ceo.detail || "CEO needs permission", address: ceo?.address ?? null, pane: ceo?.pane ?? null };
    if (d?.ceo?.blocked) return { blocked: true, permission: false, detail: d.ceo.detail || "factory-hq needs input", address: ceo?.address ?? null, pane: ceo?.pane ?? null };
    if (ceo?.status === "blocked") {
      const isPerm = String(ceo.status_kind ?? "").toLowerCase() === "permission";
      return { blocked: true, permission: isPerm, detail: ceo.title || (isPerm ? "CEO needs permission" : "CEO is waiting for you"), address: ceo.address, pane: ceo.pane ?? null };
    }
    return { blocked: false, permission: false, status: ceo?.status ?? null, address: ceo?.address ?? null, pane: ceo?.pane ?? null };
  }

  permissionBlocks() {
    return Array.isArray(this.data?.permission_blocks) ? this.data.permission_blocks : [];
  }

  onlineAgents() {
    const snapAgents = Array.isArray(this.data?.agents) ? this.data.agents : [];
    const liveList = Array.isArray(agents()) ? agents() : [];
    const termList = Array.isArray(terminals()) ? terminals() : [];
    const termMap = new Map(termList.map((tm) => [tm.address, tm]));
    const isFacTerm = (addr, spaceName, paneName) => {
      let cur = addr ? termMap.get(addr) : null;
      const seen = new Set();
      while (cur && !seen.has(cur.address)) {
        seen.add(cur.address);
        if (cur.labels && (cur.labels["factory.agent"] || cur.labels["factory.pipeline"])) return true;
        if (FACTORY_AGENT_NAME_RE.test(String(cur.name ?? ""))) return true;
        if (!cur.parent) break;
        cur = termMap.get(cur.parent);
      }
      if (paneName && FACTORY_AGENT_NAME_RE.test(String(paneName))) return true;
      const baseSp = String(spaceName ?? "").split(" / ", 1)[0].trim().toLowerCase();
      return Boolean(baseSp && FACTORY_SPACE_NAMES.has(baseSp));
    };
    const byAddr = new Map();
    for (const s of snapAgents) {
      if (!s || !s.address) continue;
      byAddr.set(String(s.address), { ...s });
    }
    for (const a of liveList) {
      if (!a || !a.address) continue;
      const addr = String(a.address);
      const prev = byAddr.get(addr) ?? {};
      const tm = termMap.get(addr);
      const mach = addr.includes("/") ? addr.split("/", 1)[0] : "local";
      const localAddr = addr.includes("/") ? addr.slice(mach.length + 1) : addr;
      const statusRaw = typeof a.status === "object" && a.status ? String(a.status.state ?? "") : String(a.status ?? prev.status ?? "idle");
      const statusKind = typeof a.status === "object" && a.status ? String(a.status.kind ?? "") : String(a.status_kind ?? prev.status_kind ?? "");
      const spName = String(a.space_name ?? prev.space ?? "");
      const pName = String(a.pane_name ?? tm?.name ?? "");
      const origin = prev.origin || (isFacTerm(addr, spName, pName) ? "factory" : "personal");
      byAddr.set(addr, {
        ...prev,
        address: addr,
        local_address: prev.local_address || localAddr,
        machine: prev.machine || mach,
        pane_id: a.pane ?? prev.pane_id ?? "",
        name: pName || prev.name || a.title || localAddr,
        role: prev.role || (tm?.labels?.["factory.agent"] ?? ""),
        kind: prev.kind || a.program?.key || a.program?.name || tm?.labels?.["factory.kind"] || "agent",
        status: statusRaw || "idle",
        status_kind: statusKind,
        origin,
        space: spName || prev.space || "",
        cwd: prev.cwd || tm?.cwd || "",
        parent: String(tm?.parent ?? prev.parent ?? ""),
      });
    }
    for (const tm of termList) {
      if (!tm || !tm.address || !tm.parent || tm.state !== "live") continue;
      const addr = String(tm.address);
      if (byAddr.has(addr)) continue;
      const st = typeof tm.status === "object" && tm.status ? String(tm.status.state ?? "") : String(tm.status ?? "");
      if (!["working", "idle", "done", "blocked", "error"].includes(st.toLowerCase())) continue;
      const mach = addr.includes("/") ? addr.split("/", 1)[0] : "local";
      const localAddr = addr.includes("/") ? addr.slice(mach.length + 1) : addr;
      byAddr.set(addr, {
        address: addr,
        local_address: localAddr,
        machine: mach,
        pane_id: "",
        name: String(tm.name || tm.template || localAddr),
        role: String(tm.labels?.["factory.agent"] ?? ""),
        kind: String(tm.labels?.["factory.kind"] || tm.program?.key || tm.program?.name || "subagent"),
        status: st,
        status_kind: typeof tm.status === "object" && tm.status ? String(tm.status.kind ?? "") : "",
        origin: isFacTerm(addr, tm.labels?.["herdr.space"], tm.name) ? "factory" : "personal",
        space: String(tm.labels?.["herdr.space"] ?? ""),
        cwd: String(tm.cwd ?? ""),
        parent: String(tm.parent ?? ""),
      });
    }
    const rank = (ag) => {
      const st = String(ag.status ?? "").toLowerCase();
      const sk = String(ag.status_kind ?? "").toLowerCase();
      if (st === "blocked" || st === "error") return sk === "permission" ? 5 : 4;
      if (st === "working") return 3;
      if (st === "done") return 2;
      return 1;
    };
    return [...byAddr.values()].sort(
      (x, y) =>
        rank(y) - rank(x) ||
        (x.machine === "local" ? "" : x.machine).localeCompare(y.machine === "local" ? "" : y.machine) ||
        String(x.name ?? "").localeCompare(String(y.name ?? "")),
    );
  }

  agentSummary(list = null) {
    const items = list ?? this.onlineAgents();
    if (!items.length && this.data?.agent_summary && num(this.data.agent_summary.online) > 0) {
      return this.data.agent_summary;
    }
    const byHostMap = new Map();
    let working = 0;
    let blocked = 0;
    let permission = 0;
    let idle = 0;
    let done = 0;
    let factory = 0;
    let factory_working = 0;
    let personal = 0;
    let personal_working = 0;
    for (const ag of items) {
      const st = String(ag.status ?? "").toLowerCase();
      const sk = String(ag.status_kind ?? "").toLowerCase();
      const isPerm = (st === "blocked" || st === "error") && sk === "permission";
      const bucket = st === "working" ? "working" : st === "blocked" || st === "error" ? "blocked" : st === "done" ? "done" : "idle";
      if (bucket === "working") working += 1;
      else if (bucket === "blocked") {
        blocked += 1;
        if (isPerm) permission += 1;
      } else if (bucket === "done") done += 1;
      else idle += 1;
      const orig = String(ag.origin ?? "").toLowerCase() === "factory" ? "factory" : "personal";
      if (orig === "factory") {
        factory += 1;
        if (bucket === "working") factory_working += 1;
      } else {
        personal += 1;
        if (bucket === "working") personal_working += 1;
      }
      const mach = String(ag.machine || "local");
      let h = byHostMap.get(mach);
      if (!h) {
        h = { machine: mach, online: 0, working: 0, blocked: 0, factory: 0, personal: 0 };
        byHostMap.set(mach, h);
      }
      h.online += 1;
      if (bucket === "working") h.working += 1;
      if (bucket === "blocked") h.blocked += 1;
      if (orig === "factory") h.factory += 1;
      else h.personal += 1;
    }
    const by_host = [...byHostMap.values()].sort((a, b) => (a.machine === "local" ? "" : a.machine).localeCompare(b.machine === "local" ? "" : b.machine));
    return {
      online: items.length,
      working,
      blocked,
      permission,
      idle,
      done,
      factory,
      factory_working,
      personal,
      personal_working,
      hosts_online: by_host.length,
      by_host,
    };
  }

  focusAgent(ag) {
    if (!ag) return;
    const rawAddr = String(ag.address ?? "").trim();
    const rawPane = String(ag.pane_id ?? "").trim();
    const addrMach = rawAddr.includes("/") ? rawAddr.split("/", 1)[0].trim() : "";
    const mach = String(ag.machine ?? "").trim() || addrMach;
    const isRemote = Boolean(mach && mach !== "local");
    const barePane = rawPane.includes(":") ? rawPane.split(":").slice(1).join(":") : rawPane;
    const slashPane = isRemote && barePane && !barePane.startsWith(`${mach}/`) ? `${mach}/${barePane}` : barePane;
    const qualifiedPane = isRemote && rawPane.startsWith(`${mach}/`) ? rawPane : "";
    const qualifiedAddr = isRemote ? (rawAddr.startsWith(`${mach}/`) ? rawAddr : "") : rawAddr;
    const paneIds = new Set(
      (isRemote ? [slashPane, qualifiedPane] : [rawPane, barePane, slashPane]).filter(Boolean),
    );
    const rawPanes = panes();
    const rawAgents = agents();
    const allPanes = Array.isArray(rawPanes) ? rawPanes : [];
    const allAgents = Array.isArray(rawAgents) ? rawAgents : [];
    const pMatch = allPanes.find(
      (p) => (p.pane && paneIds.has(p.pane)) || (p.terminal && paneIds.has(p.terminal)) || (qualifiedAddr && p.terminal === qualifiedAddr),
    );
    if (pMatch?.pane) {
      run("pane.focus", { pane: pMatch.pane });
      return;
    }
    const aMatch = allAgents.find(
      (a) => (qualifiedAddr && a.address === qualifiedAddr) || (a.pane && paneIds.has(a.pane)) || (a.address && paneIds.has(a.address)),
    );
    if (aMatch?.pane) {
      run("pane.focus", { pane: aMatch.pane });
      return;
    }
    if (aMatch?.address) {
      run("agent.focus", { terminal: aMatch.address });
      return;
    }
    if (qualifiedAddr) {
      run("agent.focus", { terminal: qualifiedAddr });
      return;
    }
    const spName = String(ag.space || ag.lane_id || "").split(" / ", 1)[0].trim();
    const rawSpaces = spaces();
    const sp = (Array.isArray(rawSpaces) ? rawSpaces : []).find((s) => spName && s.name === spName);
    if (sp?.id) run("space.select", { id: sp.id });
  }

  focusPermissionBlock(pb) {
    if (!pb) return;
    const rawPane = String(pb.pane_id ?? "").trim();
    const mach = String(pb.machine ?? "").trim();
    const barePane = rawPane.includes(":") ? rawPane.split(":").slice(1).join(":") : rawPane;
    const slashPane = mach && barePane && !barePane.startsWith(`${mach}/`) ? `${mach}/${barePane}` : barePane;
    const allPanes = panes();
    const allAgents = agents();
    if (barePane) {
      const pMatch = allPanes.find(
        (p) => p.pane === rawPane || p.pane === barePane || p.pane === slashPane || p.terminal === barePane || p.terminal === slashPane,
      );
      if (pMatch?.pane) {
        run("pane.focus", { pane: pMatch.pane });
        return;
      }
      const aMatch = allAgents.find(
        (a) => a.address === rawPane || a.address === barePane || a.address === slashPane || a.pane === barePane || a.pane === slashPane,
      );
      if (aMatch?.pane) {
        run("pane.focus", { pane: aMatch.pane });
        return;
      }
      if (aMatch?.address) {
        run("agent.focus", { terminal: aMatch.address });
        return;
      }
    }
    const targetName = String(pb.agent_name || pb.role || "").trim().toLowerCase();
    if (targetName) {
      const aByName = allAgents.find((a) => String(a.pane_name ?? "").trim().toLowerCase() === targetName);
      if (aByName?.pane) {
        run("pane.focus", { pane: aByName.pane });
        return;
      }
      if (aByName?.address) {
        run("agent.focus", { terminal: aByName.address });
        return;
      }
    }
    const spName = String(pb.space_name || pb.lane_id || "").trim();
    const spId = String(pb.workspace_id || "").trim();
    const sp = spaces().find(
      (s) => (spId && (s.id === spId || s.id.endsWith(`/${spId}`))) || (spName && s.name === spName),
    );
    if (sp?.id) run("space.select", { id: sp.id });
  }

  button(t, id, label, { tone, onClick, disabled = false, confirm = false } = {}) {
    const c = tone ?? t.accent;
    const armed = confirm && this.pending?.key === id && Date.now() - this.pending.at <= CONFIRM_MS;
    const busy = this.busyAction === id;
    const text = busy ? "…" : armed ? `Confirm ${label.toLowerCase()}?` : label;
    return h_flex()
      .id(`btn-${id}`)
      .flex_none()
      .h(24)
      .px(10)
      .items_center()
      .rounded(6)
      .text_size(11)
      .font_medium()
      .border_1()
      .border_color(alpha(c, armed ? 0.9 : 0.4))
      .bg(alpha(c, armed ? 0.28 : 0.1))
      .text_color(c)
      .when(!disabled && !busy, (el) => el.cursor_pointer().hover((s) => s.bg(alpha(c, 0.22))).on_click((e, cx) => onClick?.(e, cx)))
      .when(disabled, (el) => el.opacity(0.45))
      .child(text);
  }

  chip(t, id, label, active, onClick, tone) {
    const c = tone ?? t.accent;
    return h_flex()
      .id(id)
      .flex_none()
      .h(22)
      .px(9)
      .items_center()
      .rounded(999)
      .text_size(11)
      .cursor_pointer()
      .bg(active ? alpha(c, 0.2) : t.raised)
      .text_color(active ? c : t.muted)
      .border_1()
      .border_color(active ? alpha(c, 0.5) : t.border)
      .hover((s) => s.text_color(t.foreground))
      .on_click((e, cx) => {
        onClick(e, cx);
        cx.notify();
      })
      .child(label);
  }

  setSince(s, cx) {
    if (this.since === s) return;
    this.since = s;
    const needs = this.tabNeeds(this.tab);
    this.refresh(cx, {
      fresh: false,
      sections: { beads: false, stats: needs.stats || this.tab === "dash", skills: needs.skills },
    });
  }

  sinceChips(t, prefix) {
    return SINCE.map((s) => this.chip(t, `${prefix}-${s}`, s, this.since === s, (_e, cx) => this.setSince(s, cx)));
  }

  render(cx) {
    const t = theme();
    const c = palette(t);
    return v_flex()
      .id("factory-hq")
      .track_focus(this.focus)
      .on_key_down((e, cx) => this.onKey(e, cx))
      .size_full()
      .min_h(0)
      .bg(t.canvas ?? t.background)
      .text_color(t.foreground)
      .text_size(12)
      .child(this.header(t, c, cx))
      .child(this.tabBar(t, c))
      .when(Boolean(this.error), (el) =>
        el.child(
          h_flex()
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
        ),
      )
      .when(Boolean(this.flash) && Date.now() - (this.flash?.at ?? 0) < 20000, (el) =>
        el.child(
          h_flex()
            .id("flash")
            .mx(16)
            .mt(10)
            .px(12)
            .py(6)
            .gap(8)
            .items_center()
            .rounded(8)
            .bg(alpha(this.flash.ok ? c.ok : c.alert, 0.12))
            .cursor_pointer()
            .on_click((_e, cx) => {
              this.flash = null;
              cx.notify();
            })
            .child(dot(this.flash.ok ? c.ok : c.alert))
            .child(div().flex_1().min_w(0).truncate().text_color(this.flash.ok ? c.ok : c.alert).child(this.flash.text)),
        ),
      )
      .child(
        v_flex()
          .id(`body-${this.tab}`)
          .flex_1()
          .min_h(0)
          .overflow_y_scrollbar()
          .px(16)
          .py(14)
          .gap(14)
          .child(this.body(t, c, cx)),
      )
      .child(this.footer(t));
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
    if (this.spawnTitleFocused || this.spawnNoteFocused || this.spawnRepoFilterFocused) {
      if (key === "escape") {
        if (this.spawnTitleFocused) {
          this.spawnTitleInput?.blur?.();
          this.spawnTitleFocused = false;
        }
        if (this.spawnNoteFocused) {
          this.spawnNoteInput?.blur?.();
          this.spawnNoteFocused = false;
        }
        if (this.spawnRepoFilterFocused) {
          this.spawnRepoFilterInput?.blur?.();
          this.spawnRepoFilterFocused = false;
        }
        this.focus?.focus();
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    if (this.cfgFocusedId) {
      if (key === "escape") {
        this.revertCfgInput(this.cfgFocusedId, { blur: true });
        this.focus?.focus();
        cx.stop_propagation();
        cx.notify();
      }
      return;
    }
    if (this.spawnDraft && key === "escape") {
      this.closeSpawnWork();
      cx.stop_propagation();
      cx.notify();
      return;
    }
    const tab = TABS.find((x) => x.key === key);
    if (tab) this.setTab(tab.id, cx);
    else if (key === "r") this.refresh(cx, { fresh: true });
    else if (this.tab === "lanes" && key === "f") {
      const idx = LANE_FILTERS.indexOf(this.lanesFilter);
      this.lanesFilter = LANE_FILTERS[(idx + 1) % LANE_FILTERS.length];
    } else if (this.tab === "repos" && key === "f") {
      const idx = REPO_FILTERS.indexOf(this.repoFilter);
      this.repoFilter = REPO_FILTERS[(idx + 1) % REPO_FILTERS.length];
    } else if (this.tab === "agents" && key === "f") {
      const idx = AGENT_FILTERS.indexOf(this.agentsFilter);
      this.agentsFilter = AGENT_FILTERS[(idx + 1) % AGENT_FILTERS.length];
    } else if (this.tab === "lanes" && key === "s") {
      const idx = LANE_SORTS.indexOf(this.lanesSort);
      this.lanesSort = LANE_SORTS[(idx + 1) % LANE_SORTS.length];
    } else if (key === "right" || key === "l" || key === "tab") this.setTab(TAB_IDS[(TAB_IDS.indexOf(this.tab) + 1) % TAB_IDS.length], cx);
    else if (key === "left" || key === "h" || key === "backtab") this.setTab(TAB_IDS[(TAB_IDS.indexOf(this.tab) + TAB_IDS.length - 1) % TAB_IDS.length], cx);
    else return;
    cx.stop_propagation();
    cx.notify();
  }

  header(t, c, cx) {
    const d = this.data;
    const ceo = this.ceoState();
    const attention = d?.attention?.length ?? 0;
    const status = this.loading
      ? div().flex_none().text_size(11).text_color(t.muted).frames(["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"], 90)
      : div().flex_none().text_size(11).text_color(t.dim).whitespace_nowrap().child(this.lastOk ? `updated ${fmtAgo(this.lastOk / 1000)} ago` : "no data yet");
    return h_flex()
      .id("factory-hq-header")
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
            h_flex()
              .min_w(0)
              .gap(10)
              .items_center()
              .child(
                div()
                  .flex_none()
                  .w(28)
                  .h(28)
                  .rounded(8)
                  .bg(alpha(c.violet, 0.2))
                  .border_1()
                  .border_color(alpha(c.violet, 0.5))
                  .flex()
                  .items_center()
                  .justify_center()
                  .text_color(c.violet)
                  .font_bold()
                  .child("HQ"),
              )
              .child(
                v_flex()
                  .min_w(0)
                  .child(div().text_size(14).font_semibold().whitespace_nowrap().child("Factory HQ"))
                  .child(div().text_size(10).text_color(t.dim).truncate().child(d ? `${num(d.kpis?.active_lanes)}/${num(d.kpis?.max_lanes, 4)} lanes${num(d.kpis?.held_lanes) > 0 ? ` · ${num(d.kpis?.held_lanes)} held` : ""} · ${num(d.kpis?.open_beads)} open beads` : "factory-ctl hq-snapshot")),
              ),
          )
          .child(
            h_flex()
              .id("ceo-pill")
              .flex_none()
              .gap(6)
              .items_center()
              .px(10)
              .h(26)
              .rounded(999)
              .bg(alpha(ceo.permission ? c.perm : ceo.blocked ? c.alert : c.ok, 0.14))
              .border_1()
              .border_color(alpha(ceo.permission ? c.perm : ceo.blocked ? c.alert : c.ok, 0.45))
              .when(Boolean(ceo.pane || ceo.address), (el) =>
                el.cursor_pointer().on_click(() => (ceo.pane ? run("pane.focus", { pane: ceo.pane }) : run("agent.focus", { terminal: ceo.address }))),
              )
              .tooltip(ceo.blocked ? clip(ceo.detail, 200) : "CEO pane")
              .child(
                dot(ceo.permission ? c.perm : ceo.blocked ? c.alert : ceo.status === "working" ? c.working : c.ok).when(ceo.blocked, (el) =>
                  el.loop("opacity", { from: 0.3, to: 1, period: 900 }),
                ),
              )
              .child(
                div()
                  .text_size(11)
                  .font_medium()
                  .whitespace_nowrap()
                  .text_color(ceo.permission ? c.perm : ceo.blocked ? c.alert : c.ok)
                  .child(ceo.permission ? "CEO perm" : ceo.blocked ? "CEO blocked" : "CEO ok"),
              ),
          )
          .when(this.permissionBlocks().length > 0, (el) => {
            const perms = this.permissionBlocks();
            return el.child(
              h_flex()
                .id("header-perm-pill")
                .flex_none()
                .gap(6)
                .items_center()
                .px(10)
                .h(26)
                .rounded(999)
                .bg(alpha(c.perm, 0.18))
                .border_1()
                .border_color(alpha(c.perm, 0.55))
                .cursor_pointer()
                .tooltip(clip(perms[0]?.excerpt || perms[0]?.normalized_pattern || "Physical permission approval needed in pane", 200))
                .on_click((_e, cx) => {
                  if (perms.length === 1) this.focusPermissionBlock(perms[0]);
                  else {
                    this.setTab("dash");
                    cx.notify();
                  }
                })
                .child(dot(c.perm).loop("opacity", { from: 0.3, to: 1, period: 900 }))
                .child(div().text_size(11).font_semibold().whitespace_nowrap().text_color(c.perm).child(`${perms.length} perm`)),
            );
          })
          .when(attention > 0, (el) =>
            el.child(
              div()
                .id("header-attention-pill")
                .flex_none()
                .cursor_pointer()
                .on_click((_e, cx) => {
                  this.setTab(this.pendingDecisions().length ? "decisions" : "dash");
                  cx.notify();
                })
                .child(pill(`${attention} need you`, c.warn)),
            ),
          ),
      )
      .child(
        h_flex()
          .min_w(0)
          .flex_wrap()
          .gap(6)
          .items_center()
          .when(this.tab === "dash", (el) => el.child(h_flex().gap(4).flex_wrap().children(this.sinceChips(t, "since"))))
          .child(status)
          .child(this.button(t, "open-cli-decisions", "Decisions CLI", { tone: c.teal, onClick: () => this.openDecisionsCli() }).tooltip("Open Factory Decisions CLI session"))
          .child(this.button(t, "refresh", "Refresh", { onClick: (_e, cx) => this.refresh(cx, { fresh: true }), disabled: this.loading })),
      );
  }

  tabBar(t, c) {
    const d = this.data;
    const pendingDecisionsCount = this.pendingDecisions().length;
    const reposList = this.autospawnRepos();
    const enabledReposCount = reposList.filter((r) => r.enabled).length;
    const agSum = this.agentSummary();
    const counts = {
      dash: d?.attention?.length ?? 0,
      beads: num(d?.kpis?.open_beads),
      lanes: num(d?.kpis?.active_lanes),
      releases: (d?.releases ?? []).filter((r) => !RELEASE_SETTLED.has(r.status)).length,
      decisions: pendingDecisionsCount,
      repos: reposList.length ? (enabledReposCount < reposList.length ? `${enabledReposCount}/${reposList.length}` : reposList.length) : 0,
      agents: num(agSum.online) ? (num(agSum.working) > 0 ? `${num(agSum.working)}/${num(agSum.online)}` : num(agSum.online)) : 0,
    };
    const releaseFailed = (d?.releases ?? []).some((r) => RELEASE_FAILED.has(r.status));
    const toneFor = (id, n) => {
      if (!n) return t.dim;
      if (id === "decisions") return c.alert;
      if (id === "dash") return c.warn;
      if (id === "releases") return releaseFailed ? c.alert : c.info;
      if (id === "lanes") return c.working;
      if (id === "agents") return num(agSum.working) > 0 ? c.working : t.muted;
      return t.muted;
    };
    return h_flex()
      .id("factory-hq-tabbar")
      .flex_none()
      .min_h(40)
      .px(12)
      .py(6)
      .gap(4)
      .flex_wrap()
      .items_center()
      .bg(t.chrome ?? t.surface)
      .border_b(1)
      .border_color(t.border)
      .children(
        TABS.map((tb) => {
          const active = this.tab === tb.id;
          const n = counts[tb.id];
          const tone = toneFor(tb.id, n);
          return h_flex()
            .id(`tab-${tb.id}`)
            .flex_none()
            .h(28)
            .px(7)
            .gap(4)
            .items_center()
            .rounded(8)
            .whitespace_nowrap()
            .cursor_pointer()
            .border_1()
            .border_color(active ? alpha(t.accent, 0.7) : alpha(t.border, 0))
            .bg(active ? alpha(t.accent, 0.2) : alpha(t.accent, 0))
            .text_color(active ? t.foreground : t.muted)
            .when(!active, (el) => el.hover((s) => s.bg(t.raised ?? alpha(t.accent, 0.08)).text_color(t.foreground)))
            .tooltip(`${tb.label} (${tb.key})`)
            .on_click((_e, cx) => {
              this.setTab(tb.id, cx);
              cx.notify();
            })
            .child(
              div()
                .flex_none()
                .w(16)
                .h(16)
                .rounded(4)
                .flex()
                .items_center()
                .justify_center()
                .text_size(10)
                .font_bold()
                .bg(active ? t.accent : alpha(t.dim, 0.18))
                .text_color(active ? (t.canvas ?? t.background) : t.dim)
                .child(tb.key),
            )
            .child(div().text_size(12).when(active, (el) => el.font_semibold()).when(!active, (el) => el.font_medium()).child(tb.label))
            .when(Boolean(n), (el) =>
              el.child(div().px(6).rounded(999).bg(alpha(tone, active ? 0.3 : 0.18)).text_size(10).font_semibold().text_color(tone).child(String(n))),
            );
        }),
      );
  }

  footer(t) {
    const hints = [["0-9, a", "tabs"], ["←/→, Tab/S-Tab", "prev/next"], ["r", "refresh"]];
    if (this.tab === "lanes") hints.push(["f", `filter: ${this.lanesFilter}`], ["s", `sort: ${this.lanesSort}`]);
    if (this.tab === "repos") hints.push(["f", `filter: ${this.repoFilter}`]);
    if (this.tab === "agents") hints.push(["f", `filter: ${this.agentsFilter}`]);
    const active = TABS.find((tb) => tb.id === this.tab);
    return h_flex()
      .id("factory-hq-footer")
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
      .child(div().flex_none().text_size(11).font_semibold().text_color(t.accent).child(active?.label ?? ""))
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

  body(t, c, cx) {
    if (!this.data) {
      return v_flex()
        .py(40)
        .items_center()
        .gap(8)
        .child(div().text_size(14).text_color(t.muted).child(this.loading || checking() ? "Loading factory snapshot…" : "No factory data"))
        .child(div().text_size(11).text_color(t.dim).child(`${this.command()} hq-snapshot --since ${this.since} --no-sync-tokens`));
    }
    let tabBody;
    switch (this.tab) {
      case "beads":
        tabBody = this.beadsView(t, c);
        break;
      case "stats":
        tabBody = this.statsView(t, c);
        break;
      case "lanes":
        tabBody = this.lanesView(t, c);
        break;
      case "graphs":
        tabBody = this.graphsView(t, c);
        break;
      case "releases":
        tabBody = this.releasesView(t, c);
        break;
      case "skills":
        tabBody = this.skillsView(t, c);
        break;
      case "decisions":
        tabBody = this.decisionsView(t, c, cx);
        break;
      case "repos":
        tabBody = this.reposView(t, c);
        break;
      case "config":
        tabBody = this.configView(t, c);
        break;
      case "agents":
        tabBody = this.agentsView(t, c);
        break;
      default:
        tabBody = this.dashView(t, c);
        break;
    }
    if (!this.spawnDraft) return tabBody;
    return v_flex().gap(12).child(this.spawnComposer(t, c, cx)).child(tabBody);
  }

  kpiTiles(t, c) {
    const k = this.data.kpis ?? {};
    const agSum = this.agentSummary();
    const fp = k.first_pass_rate;
    const fpTone = fp === null || fp === undefined ? undefined : fp >= 0.7 ? c.ok : fp >= 0.4 ? c.warn : c.alert;
    const hostWord = num(agSum.hosts_online) === 1 ? "host" : "hosts";
    return h_flex()
      .flex_wrap()
      .gap(8)
      .child(tile(t, "Active", `${num(k.active_lanes)}/${num(k.max_lanes, 4)}`, { tone: k.active_lanes ? c.working : undefined, sub: num(k.held_lanes) > 0 ? `${num(k.held_lanes)} held` : "lanes running" }))
      .child(tile(t, "Agents", `${num(agSum.working)} working`, { tone: num(agSum.blocked) > 0 ? c.alert : num(agSum.working) > 0 ? c.working : undefined, sub: `${num(agSum.online)} online · ${num(agSum.hosts_online)} ${hostWord}` }))
      .child(tile(t, "Beads", num(k.open_beads), { sub: `${num(k.in_progress_beads)} wip · ${num(k.blocked_beads)} blocked` }))
      .child(tile(t, "Done", `${num(k.completed_lanes)}/${num(k.total_lanes)}`, { sub: pct(k.completion_rate) }))
      .child(tile(t, "1st pass", pct(fp), { tone: fpTone, sub: `avg repairs ${k.avg_repair_rounds === null || k.avg_repair_rounds === undefined ? "n/a" : num(k.avg_repair_rounds).toFixed(1)}` }))
      .child(tile(t, "Lead p50", fmtDur(k.lead_time_p50), { sub: `fail ${pct(k.failure_rate)}` }))
      .child(tile(t, "Escalations", `${num(k.ceo_wakes)}/${num(k.human_escalations)}`, { tone: k.human_escalations ? c.warn : undefined, sub: "ceo / human" }))
      .child(tile(t, "Tokens", fmtTokens(k.tokens_total), { sub: fmtCost(k.cost_usd) || "cost unknown" }));
  }

  splitMachineRepo(rawPath, explicitMachine) {
    const raw = String(rawPath ?? "").trim();
    const idx = raw.indexOf(":");
    if (idx > 0 && raw.slice(idx + 1).startsWith("/")) {
      return { machine: explicitMachine || raw.slice(0, idx), repoPath: raw.slice(idx + 1) };
    }
    return { machine: explicitMachine || "", repoPath: raw };
  }

  splitMachineId(rawId, explicitMachine) {
    const id = String(rawId ?? "").trim();
    const mach = String(explicitMachine ?? "").trim();
    if (mach && id.startsWith(`${mach}:`)) {
      return { machine: mach, rawId: id.slice(mach.length + 1) };
    }
    const idx = id.indexOf(":");
    if (idx > 0 && idx < id.length - 1) {
      return { machine: mach || id.slice(0, idx), rawId: id.slice(idx + 1) };
    }
    return { machine: mach, rawId: id };
  }

  hqActionArgs(subArgs) {
    const hq = !this.machine() ? this.data?.hq_machine : "";
    return hq ? ["--on", hq, ...subArgs] : subArgs;
  }

  machineActionArgs(rawId, explicitMachine, buildSubArgs) {
    const { machine, rawId: id } = this.splitMachineId(rawId, explicitMachine);
    const subArgs = buildSubArgs(id);
    return machine ? ["--on", machine, ...subArgs] : this.hqActionArgs(subArgs);
  }

  ackAlertArgs(al, targetId) {
    return this.machineActionArgs(al?.alert_id ?? targetId, al?.machine, (id) => ["alert", "ack", "--id", id]);
  }

  ackLaneArgs(lane) {
    return this.machineActionArgs(lane?.lane_id, lane?.machine, (id) => ["alert", "ack", "--lane", id]);
  }

  attentionBeadContext(a) {
    const d = this.data ?? {};
    let issueId = "";
    let repo = "";
    let repoPath = "";
    let machine = "";
    if (a.kind === "alert") {
      const al = (d.alerts ?? []).find((x) => x.alert_id === a.target_id);
      if (al) {
        issueId = String(al.issue_id ?? "");
        repo = String(al.repo ?? "");
        repoPath = String(al.repo_path ?? "");
        machine = String(al.machine ?? "");
        if (!issueId && al.body) {
          const m = String(al.body).match(/^Bead:\s*([A-Za-z0-9_.-]+)(?:\s*\(([^)]+)\))?/m);
          if (m) {
            issueId = m[1] ?? "";
            if (!repo && m[2]) repo = m[2].trim();
          }
        }
      }
    } else if (a.kind === "proactive") {
      const prop = (d.proactive_proposals ?? []).find((p) => p.issue_id === a.target_id);
      if (prop) {
        issueId = String(prop.issue_id ?? "");
        repo = String(prop.repo ?? "");
        repoPath = String(prop.repo_path ?? "");
        machine = String(prop.machine ?? "");
      } else {
        issueId = String(a.target_id ?? "");
      }
    }
    let beadRepo = "";
    const splitPre = this.splitMachineRepo(repoPath, machine);
    const barePre = repo.includes("/") && splitPre.machine && repo.startsWith(`${splitPre.machine}/`) ? repo.slice(splitPre.machine.length + 1) : repo;
    if (issueId) {
      const issues = d.beads?.issues ?? [];
      const hit =
        (splitPre.machine && barePre
          ? issues.find((i) => i.id === issueId && (i.repo === `${splitPre.machine}/${barePre}` || String(i.repo_path ?? "").startsWith(`${splitPre.machine}:`)))
          : null) ??
        issues.find((i) => i.id === issueId && (!repo || i.repo === repo || i.repo?.endsWith(`/${repo}`)));
      if (hit) {
        beadRepo = String(hit.repo ?? "");
        repo = repo || beadRepo;
        repoPath = repoPath || String(hit.repo_path ?? "");
        machine = machine || String(hit.machine ?? "");
      }
    }
    if (!issueId) return null;
    const split = this.splitMachineRepo(repoPath, machine);
    const bareRepo = repo.includes("/") && split.machine && repo.startsWith(`${split.machine}/`) ? repo.slice(split.machine.length + 1) : repo;
    return { issueId, repo: bareRepo || repo, rawRepo: repo, beadRepo: beadRepo || repo, repoPath: split.repoPath, machine: split.machine };
  }

  beadActionArgs(ctx, subArgs) {
    return ctx.machine ? ["--on", ctx.machine, ...subArgs] : subArgs;
  }

  bareRepoName(rawRepo, machine, repoPath = "") {
    let r = String(rawRepo ?? "").trim();
    const mach = String(machine ?? "").trim();
    if (mach && r.startsWith(`${mach}/`)) r = r.slice(mach.length + 1);
    if (!r && repoPath) {
      const parts = String(repoPath).replace(/\/+$/, "").split("/").filter(Boolean);
      r = parts.at(-1) ?? "";
    }
    return r;
  }

  spawnRepoCatalog() {
    const d = this.data ?? {};
    const byKey = new Map();
    const add = (rawRepo, rawPath, explicitMachine = "") => {
      const split = this.splitMachineRepo(rawPath, explicitMachine);
      const repoPath = String(split.repoPath ?? "").trim();
      if (!repoPath) return;
      const rawMach = String(split.machine ?? "").trim();
      const machine = rawMach === "local" ? "" : rawMach;
      const key = `${machine}:${repoPath}`;
      if (byKey.has(key)) return;
      const repo = this.bareRepoName(rawRepo, machine, repoPath);
      const label = machine ? `${machine}/${repo}` : repo;
      byKey.set(key, { key, repo, repoPath, machine, label });
    };
    for (const r of d.autospawn_repos ?? []) {
      for (const p of r.repo_paths ?? []) add(r.repo, p, "");
    }
    for (const i of d.beads?.issues ?? []) {
      add(i.repo, i.repo_path, i.machine || "");
    }
    for (const l of d.lanes ?? []) {
      add(l.repo_name, l.repo_root, l.machine || "");
    }
    for (const al of d.alerts ?? []) {
      add(al.repo, al.repo_path, al.machine || "");
    }
    for (const rel of d.releases ?? []) {
      add(rel.repo_name, rel.repo_root, rel.machine || "");
    }
    return [...byKey.values()].sort((a, b) => {
      const aRemote = a.machine ? 1 : 0;
      const bRemote = b.machine ? 1 : 0;
      return aRemote - bRemote || a.label.localeCompare(b.label) || a.repoPath.localeCompare(b.repoPath);
    });
  }

  parseBeadsErrorKey(rawKey) {
    const key = String(rawKey ?? "").trim();
    if (!key) return { machine: "", repoPath: "", repo: "" };
    if (key.startsWith("/")) return { machine: "", repoPath: key, repo: "" };
    const colonIdx = key.indexOf(":");
    if (colonIdx > 0) {
      const machRaw = key.slice(0, colonIdx).trim();
      const machine = machRaw === "local" ? "" : machRaw;
      const rest = key.slice(colonIdx + 1).trim();
      if (rest.startsWith("/")) return { machine, repoPath: rest, repo: "" };
      return { machine, repoPath: "", repo: rest };
    }
    return { machine: "", repoPath: "", repo: key };
  }

  findRepoTarget(preferredRepo = "", preferredPath = "", preferredMachine = "", { fallbackFirst = true } = {}) {
    const catalog = this.spawnRepoCatalog();
    const split = this.splitMachineRepo(preferredPath, preferredMachine);
    const prefPath = String(split.repoPath ?? "").trim();
    const rawPrefMach = String(split.machine ?? "").trim();
    const prefMach = rawPrefMach === "local" ? "" : rawPrefMach;
    const rawRepo = String(preferredRepo ?? "").trim();
    let repoMach = prefMach;
    let bareSource = rawRepo;
    if (!prefMach && !rawRepo.startsWith("/")) {
      const colonIdx = rawRepo.indexOf(":");
      const slashIdx = rawRepo.indexOf("/");
      if (colonIdx > 0 && (slashIdx < 0 || colonIdx < slashIdx)) {
        const machRaw = rawRepo.slice(0, colonIdx).trim();
        repoMach = machRaw === "local" ? "" : machRaw;
        bareSource = rawRepo.slice(colonIdx + 1).trim();
      } else if (slashIdx > 0) {
        const machRaw = rawRepo.slice(0, slashIdx).trim();
        repoMach = machRaw === "local" ? "" : machRaw;
        bareSource = rawRepo.slice(slashIdx + 1).trim();
      }
    }
    const bareRepo = this.bareRepoName(bareSource, repoMach, prefPath);
    const emptyTarget = { key: "", repo: "", repoPath: "", machine: "", label: "" };

    if (prefPath) {
      const exact = catalog.find((x) => x.repoPath === prefPath && x.machine === prefMach);
      if (exact) return exact;
      if (!prefMach) {
        const byPath = catalog.find((x) => x.repoPath === prefPath);
        if (byPath) return byPath;
      }
      const repo = bareRepo || this.bareRepoName("", prefMach, prefPath);
      return {
        key: `${prefMach}:${prefPath}`,
        repo,
        repoPath: prefPath,
        machine: prefMach,
        label: prefMach ? `${prefMach}/${repo}` : repo,
      };
    }
    if (rawRepo) {
      if (repoMach && bareRepo) {
        const byMachRepo = catalog.find((x) => x.machine === repoMach && x.repo === bareRepo);
        if (byMachRepo) return byMachRepo;
        return emptyTarget;
      }
      const exactLabel = catalog.find((x) => x.label === rawRepo && (!prefMach || x.machine === prefMach));
      if (exactLabel) return exactLabel;
      if (bareRepo) {
        const localHit = catalog.find((x) => !x.machine && x.repo === bareRepo);
        if (localHit) return localHit;
        const anyHit = catalog.find((x) => x.repo === bareRepo);
        if (anyHit) return anyHit;
      }
      return emptyTarget;
    }
    if (prefMach) {
      const machHit = catalog.find((x) => x.machine === prefMach);
      if (machHit) return machHit;
      return emptyTarget;
    }
    if (!fallbackFirst) return emptyTarget;
    return catalog[0] ?? emptyTarget;
  }

  inferRepoFromText(catalog, primaryText, secondaryText, preferredMachine = "") {
    const empty = { repo: "", repoPath: "", machine: "" };
    if (!Array.isArray(catalog) || catalog.length === 0) return empty;
    const rawPref = String(preferredMachine ?? "").trim();
    const prefMach = rawPref === "local" ? "" : rawPref;
    const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const matchBounds = (text, token) => {
      const re = new RegExp(`(?:^|[^A-Za-z0-9_-])${esc(token)}(?=$|[^A-Za-z0-9_-])`, "i");
      const m = re.exec(text);
      if (!m) return -1;
      const offset = m[0].length - token.length;
      return m.index + Math.max(0, offset);
    };
    const pickBestForRepo = (repoLower) => {
      const matches = catalog.filter((item) => item.repo && item.repo.toLowerCase() === repoLower);
      if (matches.length === 0) return null;
      if (prefMach) {
        const prefHit = matches.find((item) => (item.machine || "") === prefMach);
        if (prefHit) return prefHit;
      }
      const localHit = matches.find((item) => !item.machine);
      return localHit ?? matches[0];
    };
    const seenRepos = new Map();
    for (const item of catalog) {
      if (item.repo && item.repo.length >= 3) {
        const lower = item.repo.toLowerCase();
        if (!seenRepos.has(lower)) seenRepos.set(lower, item.repo);
      }
    }
    for (const raw of [primaryText, secondaryText]) {
      const text = String(raw ?? "");
      if (!text.trim()) continue;
      let bestQual = null;
      for (const item of catalog) {
        if (!item.machine || !item.repo) continue;
        for (const sep of ["/", ":"]) {
          const idx = matchBounds(text, `${item.machine}${sep}${item.repo}`);
          if (idx < 0) continue;
          const len = item.repo.length;
          if (!bestQual || idx < bestQual.idx || (idx === bestQual.idx && len > bestQual.len)) {
            bestQual = { idx, len, item };
          }
        }
      }
      if (bestQual) return bestQual.item;
      let bestPlain = null;
      for (const [lower, repoName] of seenRepos.entries()) {
        const idx = matchBounds(text, repoName);
        if (idx < 0) continue;
        const len = repoName.length;
        if (!bestPlain || idx < bestPlain.idx || (idx === bestPlain.idx && len > bestPlain.len)) {
          bestPlain = { idx, len, lower };
        }
      }
      if (bestPlain) {
        const hit = pickBestForRepo(bestPlain.lower);
        if (hit) return hit;
      }
    }
    return empty;
  }

  resolveRepoTargetForAlert(a, ctx, al, rel, lane) {
    if (a?.kind === "beads") {
      const rawErrors = this.data?.beads?.errors ?? {};
      const errKeys = Object.keys(rawErrors).map((k) => String(k).trim()).filter(Boolean).sort();
      const keys = errKeys.length
        ? errKeys
        : String(a.detail ?? "").split(",").map((k) => k.trim()).filter(Boolean);
      if (keys.length !== 1) return { repo: "", repoPath: "", machine: "" };
      const parsed = this.parseBeadsErrorKey(keys[0]);
      const hit = this.findRepoTarget(parsed.repo, parsed.repoPath, parsed.machine, { fallbackFirst: false });
      if (!hit?.repoPath) return { repo: "", repoPath: "", machine: "" };
      if ((hit.machine || "") !== (parsed.machine || "")) return { repo: "", repoPath: "", machine: "" };
      return hit;
    }
    if (ctx?.repoPath) {
      return {
        repo: this.bareRepoName(ctx.repo, ctx.machine, ctx.repoPath),
        repoPath: ctx.repoPath,
        machine: ctx.machine || "",
      };
    }
    if (al?.repo_path || al?.repo) {
      return this.findRepoTarget(al.repo, al.repo_path, al.machine, { fallbackFirst: false });
    }
    if (al?.lane_id) {
      const { rawId } = this.splitMachineId(al.lane_id, al.machine);
      const ln = (this.data?.lanes ?? []).find((x) => x.lane_id === al.lane_id || (rawId && x.lane_id === rawId));
      if (ln && (ln.repo_root || ln.repo_name)) {
        return this.findRepoTarget(ln.repo_name, ln.repo_root, ln.machine, { fallbackFirst: false });
      }
    }
    if (rel && (rel.repo_root || rel.repo_name)) {
      return this.findRepoTarget(rel.repo_name, rel.repo_root, rel.machine, { fallbackFirst: false });
    }
    if (lane && (lane.repo_root || lane.repo_name)) {
      return this.findRepoTarget(lane.repo_name, lane.repo_root, lane.machine, { fallbackFirst: false });
    }
    if (ctx?.repo) {
      return this.findRepoTarget(ctx.repo, "", ctx.machine, { fallbackFirst: false });
    }
    const refs = extractAlertBeadRefs(al?.body, al?.title);
    if (refs.repo) {
      const refTarget = this.findRepoTarget(refs.repo, "", al?.machine || "", { fallbackFirst: false });
      if (refTarget?.repoPath) return refTarget;
    }
    const catalog = this.spawnRepoCatalog();
    const inferred = this.inferRepoFromText(
      catalog,
      `${al?.title ?? ""} ${a?.label ?? ""}`,
      `${al?.body ?? ""} ${a?.detail ?? ""}`,
      al?.machine || lane?.machine || rel?.machine || "",
    );
    if (inferred?.repoPath) return inferred;
    const src = String(al?.source ?? "").trim().toLowerCase();
    if (a?.kind === "ceo" || HQ_DOTFILES_ALERT_SOURCES.has(src)) {
      const hqHit = this.findRepoTarget("dotfiles", "", "", { fallbackFirst: false });
      if (hqHit?.repoPath) return hqHit;
    }
    return { repo: "", repoPath: "", machine: "" };
  }

  spawnRepoPickerChoices(catalog, selectedKey) {
    const query = String(this.spawnRepoQuery ?? "").trim().toLowerCase();
    const seenRepoCount = new Map();
    for (const item of catalog) {
      const k = String(item.repo || item.label || "").toLowerCase();
      seenRepoCount.set(k, (seenRepoCount.get(k) ?? 0) + 1);
    }
    const hasMultiNodeDupes = [...seenRepoCount.values()].some((cnt) => cnt > 1);
    let base = catalog;
    if (!this.spawnRepoAllNodes && hasMultiNodeDupes) {
      const byRepo = new Map();
      for (const item of catalog) {
        const k = String(item.repo || item.label || "").toLowerCase();
        const prev = byRepo.get(k);
        if (!prev) {
          byRepo.set(k, item);
        } else if (selectedKey && item.key === selectedKey) {
          byRepo.set(k, item);
        } else if (selectedKey && prev.key === selectedKey) {
          continue;
        } else if (prev.machine && !item.machine) {
          byRepo.set(k, item);
        }
      }
      base = [...byRepo.values()];
    }
    if (query) {
      const matches = (r) => `${r.label} ${r.repo} ${r.machine} ${r.machine ? `${r.machine}:${r.repo}` : ""} ${r.repoPath}`.toLowerCase().includes(query);
      const targetsQualifier =
        query.includes("/") || query.includes(":") || catalog.some((r) => r.machine && r.machine.toLowerCase().includes(query));
      const pool = this.spawnRepoAllNodes || targetsQualifier ? catalog : base;
      let choices = pool.filter(matches);
      let totalCount = pool.length;
      if (choices.length === 0 && pool !== catalog) {
        choices = catalog.filter(matches);
        totalCount = catalog.length;
      }
      return { choices, totalCount, hiddenCount: 0, hasMultiNodeDupes };
    }
    const limit = 24;
    let choices = base.slice(0, limit);
    if (selectedKey && !choices.some((r) => r.key === selectedKey)) {
      const hit = base.find((r) => r.key === selectedKey);
      if (hit) choices = [hit, ...choices.slice(0, limit - 1)];
    }
    return { choices, totalCount: base.length, hiddenCount: Math.max(0, base.length - choices.length), hasMultiNodeDupes };
  }

  closeSpawnWork(cx = null) {
    this.spawnDraft = null;
    this.spawnTitleFocused = false;
    this.spawnNoteFocused = false;
    this.spawnRepoPickerOpen = false;
    this.spawnRepoAllNodes = false;
    this.spawnRepoQuery = "";
    this.spawnRepoFilterFocused = false;
    this.spawnTitleInput?.set_value?.("");
    this.spawnNoteInput?.set_value?.("");
    this.spawnRepoFilterInput?.set_value?.("");
    cx?.notify?.();
  }

  syncSpawnInputs(draft) {
    this.spawnTitleFocused = false;
    this.spawnNoteFocused = false;
    this.spawnRepoFilterFocused = false;
    this.spawnRepoQuery = "";
    this.spawnRepoAllNodes = false;
    this.spawnRepoPickerOpen = !draft?.repoPath || (draft?.source === "beads-new" && !draft?.repoAutoMatched);
    this.spawnTitleInput?.set_value?.(draft?.title || "");
    this.spawnNoteInput?.set_value?.(draft?.note || "");
    this.spawnRepoFilterInput?.set_value?.("");
  }

  openSpawnFromAlert(a, cx, { preferNew = false } = {}) {
    const d = this.data ?? {};
    const ctx = this.attentionBeadContext(a);
    const info = this.attentionDetails(a, ctx);
    const al = info?.al ?? (a.kind === "alert" ? (d.alerts ?? []).find((x) => x.alert_id === a.target_id) : null);
    const rel = info?.rel ?? (a.kind === "release" ? (d.releases ?? []).find((x) => x.release_id === a.target_id) : null);
    const lane = info?.lane ?? (a.kind === "lane" ? (d.lanes ?? []).find((x) => x.lane_id === a.target_id) : null);

    const ctxParts = [];
    const kindTag = a.kind === "alert" ? "Alert" : `Attention (${a.kind})`;
    ctxParts.push(`${kindTag}: ${a.label || info?.title || a.target_id || "item"}`);
    if (a.target_id) ctxParts.push(`Target: ${a.target_id}`);
    if (al?.source) ctxParts.push(`Source: ${al.source}`);
    if (Array.isArray(info?.lines) && info.lines.length > 0) {
      ctxParts.push("", ...info.lines);
    }
    let alertContext = ctxParts.join("\n").trim();
    if (alertContext.length > 800) alertContext = `${alertContext.slice(0, 799)}…`;

    const hasExisting = Boolean(ctx?.issueId && ctx?.repoPath);
    const mode = !preferNew && hasExisting ? "existing" : "new";
    const target = this.resolveRepoTargetForAlert(a, ctx, al, rel, lane);
    if (a?.kind === "beads" && !target.repoPath) {
      const rawErrors = d.beads?.errors ?? {};
      const errKeys = Object.keys(rawErrors).map((k) => String(k).trim()).filter(Boolean).sort();
      const affected = errKeys.length ? errKeys.join(", ") : (a.detail || "unknown");
      const attList = d.attention ?? [];
      let attIdx = attList.indexOf(a);
      if (attIdx < 0) {
        attIdx = attList.findIndex((x) => x.kind === a.kind && x.target_id === a.target_id && x.label === a.label);
      }
      this.spawnDraft = null;
      this.expanded.add(`attention:${a.kind}:${a.target_id || (attIdx >= 0 ? attIdx : 0)}`);
      this.flash = {
        ok: false,
        text: `Beads scan affects ${affected}; cannot auto-target a single repo. Run: factory-ctl fleet sync-beads --dry-run (or --bootstrap)`,
        at: Date.now(),
      };
      cx?.notify?.();
      return;
    }
    const title = String(al?.title || info?.title || a.label || "").trim();

    this.spawnDraft = {
      mode,
      hasExisting,
      source: "alert",
      sourceLabel: a.target_id ? `${a.kind === "alert" ? "alert" : a.kind} ${a.target_id}` : a.label || a.kind,
      issueId: ctx?.issueId || "",
      issueTitle: info?.title || a.label || "",
      repo: target.repo || "",
      repoPath: target.repoPath || "",
      machine: target.machine || "",
      repoAutoMatched: Boolean(target.repoPath),
      existingRepo: ctx?.repo || target.repo || "",
      existingRepoPath: ctx?.repoPath || target.repoPath || "",
      existingMachine: ctx?.machine || target.machine || "",
      title,
      priority: a.severity === "alert" ? 1 : 2,
      alertContext,
      note: "",
      alertId: a.kind === "alert" ? (al?.alert_id ?? a.target_id ?? "") : "",
      alertObj: al ?? null,
      ackAlert: false,
      lanes: "auto",
      modeOpt: "auto",
    };
    this.syncSpawnInputs(this.spawnDraft);
    if (mode === "existing" || title) this.spawnNoteInput?.focus?.();
    else this.spawnTitleInput?.focus?.();
    cx?.notify?.();
  }

  openSpawnFromBead(i, cx) {
    const split = this.splitMachineRepo(i.repo_path, i.machine || "");
    const target = this.findRepoTarget(i.repo, split.repoPath, split.machine);
    this.spawnDraft = {
      mode: "existing",
      hasExisting: Boolean(i.id && target.repoPath),
      source: "bead",
      sourceLabel: `bead ${i.id}`,
      issueId: String(i.id || ""),
      issueTitle: String(i.title || ""),
      repo: target.repo || String(i.repo || ""),
      repoPath: target.repoPath || "",
      machine: target.machine || "",
      repoAutoMatched: Boolean(target.repoPath),
      existingRepo: target.repo || String(i.repo || ""),
      existingRepoPath: target.repoPath || "",
      existingMachine: target.machine || "",
      title: String(i.title || ""),
      priority: num(i.priority, 2),
      alertContext: "",
      note: "",
      alertId: "",
      alertObj: null,
      ackAlert: false,
      lanes: "auto",
      modeOpt: "auto",
    };
    this.syncSpawnInputs(this.spawnDraft);
    this.spawnNoteInput?.focus?.();
    cx?.notify?.();
  }

  openNewBeadWork(cx, { repo = null } = {}) {
    const target = this.findRepoTarget(repo || this.beadRepo || "", "", "");
    this.spawnDraft = {
      mode: "new",
      hasExisting: false,
      source: "beads-new",
      sourceLabel: "new factory work",
      issueId: "",
      issueTitle: "",
      repo: target.repo || "",
      repoPath: target.repoPath || "",
      machine: target.machine || "",
      repoAutoMatched: Boolean((repo || this.beadRepo) && target.repoPath),
      existingRepo: "",
      existingRepoPath: "",
      existingMachine: "",
      title: "",
      priority: 2,
      alertContext: "",
      note: "",
      alertId: "",
      alertObj: null,
      ackAlert: false,
      lanes: "auto",
      modeOpt: "auto",
    };
    this.syncSpawnInputs(this.spawnDraft);
    this.spawnTitleInput?.focus?.();
    cx?.notify?.();
  }

  submitSpawnWork(cx) {
    const d = this.spawnDraft;
    if (!d || this.busyAction) return;
    const title = String(this.spawnTitleInput ? this.spawnTitleInput.value() : d.title ?? "").trim();
    const note = String(this.spawnNoteInput ? this.spawnNoteInput.value() : d.note ?? "").trim();
    d.title = title;
    d.note = note;
    if (!d.repoPath) {
      this.flash = { ok: false, text: "Select a target repository before starting work", at: Date.now() };
      cx.notify();
      return;
    }
    if (d.mode === "new" && !title) {
      this.flash = { ok: false, text: "Enter a bead title before starting new factory work", at: Date.now() };
      cx.notify();
      return;
    }
    if (d.mode === "existing" && !d.issueId) {
      this.flash = { ok: false, text: "Missing bead ID for existing-bead spawn", at: Date.now() };
      cx.notify();
      return;
    }
    const pushFlag = (arr, flag, val) => {
      if (String(val).startsWith("-")) arr.push(`${flag}=${val}`);
      else arr.push(flag, val);
    };
    const subArgs = d.mode === "existing" ? ["spawn", "--repo", d.repoPath, d.issueId] : ["spawn", "--repo", d.repoPath];
    if (d.mode === "new") {
      pushFlag(subArgs, "--new", title);
      subArgs.push("--priority", String(num(d.priority, 2)));
      if (d.alertContext) pushFlag(subArgs, "--body", d.alertContext);
    }
    if (note) pushFlag(subArgs, "--note", note);
    if (d.lanes && d.lanes !== "auto") subArgs.push("--lanes", String(d.lanes));
    if (d.modeOpt && d.modeOpt !== "auto") subArgs.push("--mode", String(d.modeOpt));
    subArgs.push("--no-focus");

    const args = d.machine ? ["--on", d.machine, ...subArgs] : this.hqActionArgs(subArgs);
    const followUpArgs = d.ackAlert && d.alertId ? this.ackAlertArgs(d.alertObj, d.alertId) : null;
    const label = d.mode === "new" ? `Start ${d.repo || "new work"}` : `Start ${d.issueId}`;

    this.busyAction = "spawn-composer";
    cx.notify();
    cx.spawn(async (cx2) => {
      try {
        const r = await exec(this.command(), args, { on: this.machine(), timeout: 120000 });
        let ok = r.code === 0;
        let detail = "";
        if (ok) {
          try {
            const parsed = JSON.parse(r.stdout);
            const laneObj = parsed?.lane && typeof parsed.lane === "object" ? parsed.lane : null;
            const parts = [];
            const issueId = parsed?.issue_id || laneObj?.issue_id;
            const laneId = parsed?.lane_id || laneObj?.lane_id;
            if (issueId) parts.push(issueId);
            if (laneId) parts.push(`lane ${laneId}`);
            detail = parts.join(" · ");
          } catch {
            detail = String(r.stdout ?? "").trim().split("\n").slice(-1)[0] ?? "";
          }
          if (Array.isArray(followUpArgs) && followUpArgs.length > 0) {
            const r2 = await exec(this.command(), followUpArgs, { on: this.machine(), timeout: 120000 });
            if (r2.code !== 0) {
              const ackErr = String(r2.stderr || r2.stdout || `exit ${r2.code}`).trim().split("\n").slice(-1)[0] ?? "";
              detail = detail ? `${detail} (alert ack failed: ${ackErr})` : `alert ack failed: ${ackErr}`;
            } else {
              detail = detail ? `${detail} · alert acked` : "alert acked";
            }
          }
          if (this.spawnDraft === d) this.closeSpawnWork();
        } else {
          detail = String(r.stderr || r.stdout || `exit ${r.code}`).trim().split("\n").slice(-1)[0] ?? "";
        }
        this.flash = { ok, text: `${label}: ${ok ? "started" : "failed"}${detail ? ` · ${clip(detail, 140)}` : ""}`, at: Date.now() };
        notify({ title: `Factory HQ · ${label}`, body: clip(detail, 200) || undefined, level: ok ? "success" : "error" });
      } catch (e) {
        this.flash = { ok: false, text: `${label}: ${String(e?.message ?? e)}`, at: Date.now() };
      } finally {
        this.busyAction = null;
        cx2.notify();
        this.refresh(cx2, { fresh: true });
      }
    });
  }

  spawnComposer(t, c, cx) {
    const d = this.spawnDraft;
    if (!d) return div();
    const busy = this.busyAction === "spawn-composer";
    const catalog = this.spawnRepoCatalog();
    const selectedKey = d.repoPath ? `${d.machine || ""}:${d.repoPath}` : "";
    const pickerOpen = !d.repoPath || this.spawnRepoPickerOpen;
    const { choices: repoChoices, hiddenCount, hasMultiNodeDupes } = this.spawnRepoPickerChoices(catalog, selectedKey);
    const ctxLines = d.alertContext
      ? String(d.alertContext)
          .split("\n")
          .map((s) => s.trim())
          .filter(Boolean)
          .slice(0, 2)
      : [];
    const repoLabel = d.machine ? `${d.machine}/${d.repo || d.repoPath}` : d.repo || d.repoPath || "none";
    const primaryLabel = busy ? "Starting…" : d.mode === "new" ? "Create Bead & Start Work" : "Start Factory Work";

    return card(t, {
      title: d.mode === "existing" ? `Start Factory Work · ${d.issueId}` : "Start New Factory Work",
      accent: d.mode === "new" ? c.violet : c.ok,
      right: h_flex()
        .gap(6)
        .items_center()
        .when(Boolean(d.sourceLabel), (el) => el.child(pill(d.sourceLabel, d.source === "alert" ? c.warn : c.info, { size: 10 })))
        .child(
          this.button(t, "spawn-close", "Close", {
            tone: t.muted,
            disabled: busy,
            onClick: (_e, cx2) => {
              cx2.stop_propagation();
              this.closeSpawnWork(cx2);
            },
          }),
        ),
      body: v_flex()
        .id("spawn-composer")
        .gap(10)
        .when(Boolean(d.hasExisting), (el) =>
          el.child(
            chipGroup(t, {
              label: "target",
              chips: [
                this.chip(
                  t,
                  "spawn-mode-existing",
                  `Existing bead ${d.issueId}`,
                  d.mode === "existing",
                  () => {
                    d.mode = "existing";
                    this.spawnTitleFocused = false;
                    this.spawnRepoFilterInput?.blur?.();
                    this.spawnRepoFilterFocused = false;
                    if (d.existingRepoPath) {
                      d.repo = d.existingRepo;
                      d.repoPath = d.existingRepoPath;
                      d.machine = d.existingMachine;
                    }
                  },
                  c.info,
                ),
                this.chip(
                  t,
                  "spawn-mode-new",
                  "New bead",
                  d.mode === "new",
                  () => {
                    d.mode = "new";
                    if (!d.title && d.issueTitle) {
                      d.title = d.issueTitle;
                      this.spawnTitleInput?.set_value?.(d.title);
                    }
                  },
                  c.violet,
                ),
              ],
            }),
          ),
        )
        .when(d.mode === "existing", (el) =>
          el.child(
            h_flex()
              .gap(8)
              .items_center()
              .flex_wrap()
              .px(10)
              .py(7)
              .rounded(8)
              .bg(t.raised)
              .border_1()
              .border_color(t.border)
              .child(pill(`Bead ${d.issueId}`, c.info, { size: 10 }))
              .child(pill(`Repo ${repoLabel}`, c.teal, { size: 10 }))
              .when(Boolean(d.issueTitle), (el2) => el2.child(div().flex_1().min_w(0).text_size(12).text_color(t.foreground).truncate().child(d.issueTitle))),
          ),
        )
        .when(d.mode === "new", (el) =>
          el
            .child(
              v_flex()
                .gap(5)
                .child(div().text_size(11).text_color(t.muted).child("New bead title:"))
                .child(
                  this.spawnTitleInput
                    ? Input.new(this.spawnTitleInput)
                        .w_full()
                        .h(34)
                        .px(10)
                        .rounded(8)
                        .border_1()
                        .border_color(this.spawnTitleFocused ? t.accent : t.border)
                        .bg(t.background)
                        .text_size(12)
                        .text_color(t.foreground)
                    : div()
                        .w_full()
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
                        .child(d.title || "New bead title for factory work…"),
                ),
            )
            .child(
              v_flex()
                .gap(6)
                .child(
                  h_flex()
                    .gap(6)
                    .items_center()
                    .flex_wrap()
                    .child(div().text_size(11).text_color(t.muted).child("Target repo:"))
                    .child(pill(d.repoPath ? repoLabel : "select repo", d.repoPath ? c.teal : c.warn, { size: 10 }))
                    .when(Boolean(d.repoAutoMatched && d.repoPath), (el2) => el2.child(pill("auto", c.ok, { size: 10 })))
                    .when(catalog.length > 0, (el2) =>
                      el2.child(
                        this.button(t, "spawn-repo-toggle", pickerOpen ? "Hide repos" : "Change repo", {
                          tone: pickerOpen ? t.muted : c.info,
                          disabled: busy,
                          onClick: (_e, cx2) => {
                            cx2.stop_propagation();
                            const nextOpen = !pickerOpen;
                            this.spawnRepoPickerOpen = nextOpen;
                            if (!nextOpen) {
                              this.spawnRepoFilterInput?.blur?.();
                              this.spawnRepoFilterFocused = false;
                            }
                            cx2.notify();
                          },
                        }),
                      ),
                    ),
                )
                .when(pickerOpen, (el2) =>
                  el2.child(
                    v_flex()
                      .gap(6)
                      .px(10)
                      .py(8)
                      .rounded(8)
                      .bg(t.raised)
                      .border_1()
                      .border_color(t.border)
                      .when(catalog.length > 0, (el3) =>
                        el3.child(
                          h_flex()
                            .gap(6)
                            .items_center()
                            .child(
                              this.spawnRepoFilterInput
                                ? Input.new(this.spawnRepoFilterInput)
                                    .flex_1()
                                    .min_w(0)
                                    .h(30)
                                    .px(9)
                                    .rounded(7)
                                    .border_1()
                                    .border_color(this.spawnRepoFilterFocused ? t.accent : t.border)
                                    .bg(t.background)
                                    .text_size(11)
                                    .text_color(t.foreground)
                                : div()
                                    .flex_1()
                                    .min_w(0)
                                    .h(30)
                                    .px(9)
                                    .rounded(7)
                                    .border_1()
                                    .border_color(t.border)
                                    .bg(t.background)
                                    .flex()
                                    .items_center()
                                    .text_size(11)
                                    .text_color(t.dim)
                                    .child(this.spawnRepoQuery || "Filter repos (name, node, or path)…"),
                            )
                            .when(hasMultiNodeDupes, (el4) =>
                              el4.child(
                                this.chip(
                                  t,
                                  "spawn-repo-all-nodes",
                                  "All nodes",
                                  this.spawnRepoAllNodes,
                                  () => {
                                    this.spawnRepoAllNodes = !this.spawnRepoAllNodes;
                                  },
                                  c.info,
                                ),
                              ),
                            ),
                        ),
                      )
                      .child(
                        repoChoices.length > 0
                          ? chipGroup(t, {
                              label: "repo",
                              chips: repoChoices.map((r, idx) =>
                                this.chip(
                                  t,
                                  `spawn-repo-${idx}`,
                                  r.label,
                                  selectedKey === r.key,
                                  () => {
                                    d.repo = r.repo;
                                    d.repoPath = r.repoPath;
                                    d.machine = r.machine;
                                    d.repoAutoMatched = false;
                                    this.spawnRepoPickerOpen = false;
                                    this.spawnRepoQuery = "";
                                    this.spawnRepoFilterInput?.blur?.();
                                    this.spawnRepoFilterFocused = false;
                                    this.spawnRepoFilterInput?.set_value?.("");
                                  },
                                  c.teal,
                                ),
                              ),
                            })
                          : div()
                              .text_size(11)
                              .text_color(t.dim)
                              .child(
                                catalog.length > 0
                                  ? `No repos match "${this.spawnRepoQuery.trim()}"`
                                  : "No target repositories discovered yet — wait for bead scan or press r to refresh.",
                              ),
                      )
                      .when(hiddenCount > 0, (el3) =>
                        el3.child(div().text_size(10).text_color(t.dim).child(`+${hiddenCount} more — type to filter`)),
                      ),
                  ),
                ),
            )
            .child(
              chipGroup(t, {
                label: "priority",
                chips: [0, 1, 2, 3, 4].map((pr) =>
                  this.chip(t, `spawn-pri-${pr}`, `P${pr}`, num(d.priority, 2) === pr, () => (d.priority = pr), priorityTone(pr, c)),
                ),
              }),
            )
            .when(ctxLines.length > 0, (el2) =>
              el2.child(
                v_flex()
                  .px(10)
                  .py(7)
                  .gap(2)
                  .rounded(8)
                  .bg(t.raised)
                  .border_1()
                  .border_color(t.border)
                  .child(div().text_size(10).font_medium().text_color(t.dim).child("Alert details will be attached to the new bead description:"))
                  .children(ctxLines.map((ln) => div().text_size(11).text_color(t.muted).truncate().child(clip(ln, 140)))),
              ),
            ),
        )
        .child(
          v_flex()
            .gap(5)
            .child(div().text_size(11).text_color(t.muted).child("Annotation / description for agent work (optional — passed to .factory/task.json & agents):"))
            .child(
              this.spawnNoteInput
                ? Input.new(this.spawnNoteInput)
                    .w_full()
                    .h(34)
                    .px(10)
                    .rounded(8)
                    .border_1()
                    .border_color(this.spawnNoteFocused ? t.accent : t.border)
                    .bg(t.background)
                    .text_size(12)
                    .text_color(t.foreground)
                : div()
                    .w_full()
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
                    .child(d.note || "Annotation or description for agent work (optional)…"),
            ),
        )
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .flex_wrap()
            .child(
              chipGroup(t, {
                label: "lanes",
                chips: ["auto", "2", "3"].map((v) => this.chip(t, `spawn-lanes-${v}`, v, String(d.lanes || "auto") === v, () => (d.lanes = v), c.info)),
              }),
            )
            .child(
              chipGroup(t, {
                label: "mode",
                chips: ["auto", "deliver", "pr", "commit-only", "local-only"].map((v) =>
                  this.chip(t, `spawn-modeopt-${v}`, v, String(d.modeOpt || "auto") === v, () => (d.modeOpt = v), c.violet),
                ),
              }),
            )
            .when(Boolean(d.alertId), (el) =>
              el.child(
                this.chip(
                  t,
                  "spawn-ack-alert",
                  d.ackAlert ? "☑ Ack alert after start" : "☐ Ack alert after start",
                  Boolean(d.ackAlert),
                  () => (d.ackAlert = !d.ackAlert),
                  c.warn,
                ),
              ),
            )
            .child(div().flex_1())
            .child(
              this.button(t, "spawn-cancel", "Cancel", {
                tone: t.muted,
                disabled: busy,
                onClick: (_e, cx2) => {
                  cx2.stop_propagation();
                  this.closeSpawnWork(cx2);
                },
              }),
            )
            .child(
              this.button(t, "spawn-submit", primaryLabel, {
                tone: c.ok,
                disabled: busy,
                onClick: (_e, cx2) => {
                  cx2.stop_propagation();
                  this.submitSpawnWork(cx2);
                },
              }),
            ),
        ),
    });
  }

  openBeadInTab(ctx) {
    const issues = this.data?.beads?.issues ?? [];
    const hit =
      (ctx.machine && ctx.repo
        ? issues.find((i) => i.id === ctx.issueId && (i.repo === `${ctx.machine}/${ctx.repo}` || String(i.repo_path ?? "").startsWith(`${ctx.machine}:`)))
        : null) ??
      issues.find((i) => i.id === ctx.issueId && (!ctx.beadRepo || i.repo === ctx.beadRepo || i.repo === ctx.rawRepo || i.repo?.endsWith(`/${ctx.repo}`)));
    const targetRepo = hit?.repo || ctx.beadRepo || ctx.rawRepo || ctx.repo;
    if (hit && this.beadStatus !== "all" && this.beadStatus !== hit.status) this.beadStatus = "all";
    if (this.beadRepo && targetRepo && this.beadRepo !== targetRepo) this.beadRepo = null;
    this.setTab("beads");
    if (targetRepo && ctx.issueId) this.expanded.add(`beads:${targetRepo}:${ctx.issueId}`);
  }

  attentionDetails(a, ctx) {
    const d = this.data ?? {};
    const splitLines = (raw) =>
      String(raw ?? "")
        .split(/\r?\n/)
        .map((s) => s.trimEnd())
        .filter((s) => s.trim().length > 0);
    const pushUnique = (out, text) => {
      for (const ln of splitLines(text)) if (!out.includes(ln)) out.push(ln);
    };
    const cleanFacts = (pairs) => pairs.filter(([, v]) => v !== null && v !== undefined && String(v).trim() !== "");

    if (a.kind === "alert") {
      const al = (d.alerts ?? []).find((x) => x.alert_id === a.target_id);
      const lines = [];
      pushUnique(lines, al?.body || a.detail || "");
      return {
        al,
        title: al?.title || a.label,
        lines,
        facts: cleanFacts([
          ["alert", al?.alert_id ?? a.target_id],
          ["source", al?.source],
          ["machine", al?.machine],
          ["repo", al?.repo_path || al?.repo],
          ["issue", al?.issue_id || ctx?.issueId],
          ["lane", al?.lane_id],
          ["dedupe", al?.dedupe_key],
          ["created", al?.created_at ? `${fmtAgo(al.created_at)} ago` : ""],
        ]),
        laneId: al?.lane_id ?? "",
      };
    }
    if (a.kind === "ceo") {
      const ceo = this.ceoState();
      const lines = [];
      pushUnique(lines, ceo.detail || a.detail || "");
      return {
        ceo,
        title: a.label,
        lines,
        facts: cleanFacts([
          ["status", ceo.blocked ? "blocked" : ceo.status || "ok"],
          ["pane", ceo.address],
        ]),
      };
    }
    if (a.kind === "lane") {
      const lane = (d.lanes ?? []).find((x) => x.lane_id === a.target_id);
      const lines = [];
      pushUnique(lines, lane?.blocker_summary);
      pushUnique(lines, lane?.progress?.detail);
      if (!lines.length) pushUnique(lines, a.detail);
      return {
        lane,
        title: `${a.target_id} · ${a.label}`,
        lines,
        facts: cleanFacts([
          ["lane", a.target_id],
          ["stage / status", lane ? `${lane.stage} · ${lane.status}` : ""],
          ["machine", lane?.machine],
          ["repo", lane?.repo_name],
          ["branch", lane?.branch],
          ["updated", lane?.updated_at ? `${fmtAgo(lane.updated_at)} ago` : ""],
        ]),
        laneId: a.target_id,
      };
    }
    if (a.kind === "release") {
      const rel = (d.releases ?? []).find((x) => x.release_id === a.target_id);
      const lines = [];
      pushUnique(lines, rel?.error_summary);
      pushUnique(lines, rel?.rollout_detail);
      if (!lines.length) pushUnique(lines, a.detail);
      return {
        rel,
        title: `${a.target_id} · ${a.label}`,
        lines,
        facts: cleanFacts([
          ["release", a.target_id],
          ["repo", rel?.repo_slug || rel?.repo_name || rel?.repo_root],
          ["status", rel?.status],
          ["ci", rel?.ci_state],
          ["failed checks", (rel?.failed_checks ?? []).join(", ")],
          ["risk flags", (rel?.risk_flags ?? []).join(", ")],
          ["pr", rel?.pr_url || rel?.kube_pr_url],
        ]),
        releaseId: a.target_id,
      };
    }
    if (a.kind === "proactive") {
      const prop = (d.proactive_proposals ?? []).find((p) => p.issue_id === a.target_id);
      const lines = [];
      pushUnique(lines, prop?.title);
      pushUnique(lines, prop?.reason);
      pushUnique(lines, prop?.tier_reason);
      if (!lines.length) pushUnique(lines, a.detail);
      return {
        prop,
        title: prop?.title ? `${a.target_id} · ${prop.title}` : a.label,
        lines,
        facts: cleanFacts([
          ["issue", prop?.issue_id ?? a.target_id],
          ["priority", prop ? `P${prop.priority}` : ""],
          ["machine", prop?.machine],
          ["repo", prop?.repo_path || prop?.repo],
          ["model", prop?.recommended_model],
          ["proposed", prop?.proposed_at ? `${fmtAgo(prop.proposed_at)} ago` : ""],
        ]),
      };
    }
    if (a.kind === "beads") {
      const errs = Object.entries(d.beads?.errors ?? {});
      const lines = [];
      if (errs.length) {
        for (const [r, e] of errs) {
          const ordered = orderBdErrorLines(e);
          if (ordered.length) {
            lines.push(`${r}: ${ordered[0]}`);
            for (const extra of ordered.slice(1)) {
              if (!lines.includes(extra)) lines.push(extra);
            }
          } else {
            lines.push(`${r}: ${e}`);
          }
        }
      } else {
        pushUnique(lines, a.detail);
      }
      return {
        title: a.label,
        lines,
        facts: cleanFacts([["repos with errors", errs.length ? String(errs.length) : ""]]),
      };
    }
    return {
      title: a.label,
      lines: splitLines(a.detail),
      facts: cleanFacts([["kind", a.kind], ["target", a.target_id]]),
    };
  }

  attentionList(t, c) {
    const items = this.data.attention ?? [];
    if (!items.length) {
      return emptyState(t, "All clear — nothing needs a human", "new alerts and NEEDS_USER lanes appear here", { tone: c.ok });
    }
    return v_flex().gap(4).children(
      items.map((a, i) => {
        const tone = a.severity === "alert" ? c.alert : c.warn;
        const ctx = this.attentionBeadContext(a);
        const key = `attention:${a.kind}:${a.target_id || i}`;
        const open = this.expanded.has(key);
        const info = open ? this.attentionDetails(a, ctx) : null;
        const al = info?.al ?? (a.kind === "alert" ? (this.data.alerts ?? []).find((x) => x.alert_id === a.target_id) : null);
        const row = rowShell(t, {
          id: `att-${i}`,
          tone,
          open,
          tint: true,
          onClick: (_e, cx) => {
            this.toggle(key);
            cx.notify();
          },
        })
          .child(div().w(10).flex_none().text_size(10).text_color(t.dim).child(open ? "▾" : "▸"))
          .child(div().w(84).flex_none().child(pill(words(a.kind).toUpperCase(), tone, { size: 10 })))
          .child(
            v_flex()
              .flex_1()
              .min_w(0)
              .child(div().font_semibold().truncate().child(`${a.target_id && a.kind !== "ceo" ? `${a.target_id} · ` : ""}${a.label}`))
              .when(Boolean(a.detail), (el) => el.child(div().text_size(11).text_color(t.muted).truncate().child(a.detail))),
          )
          .child(ageCell(t, fmtAgo(a.sort_ts)))
          .when(Boolean(ctx?.issueId && ctx?.repoPath), (el) =>
            el
              .child(
                this.button(t, `spawn-${a.kind}-${a.target_id}`, "Spawn", {
                  tone: c.info,
                  confirm: true,
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    this.action(
                      `spawn-${a.kind}-${a.target_id}`,
                      `Spawn ${ctx.issueId}`,
                      this.beadActionArgs(ctx, ["spawn", "--repo", ctx.repoPath, ctx.issueId, "--no-focus"]),
                      cx,
                    );
                  },
                }),
              )
              .child(
                this.button(t, `start-${a.kind}-${a.target_id}`, "Start…", {
                  tone: c.ok,
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    this.openSpawnFromAlert(a, cx);
                  },
                }),
              ),
          )
          .when(!(ctx?.issueId && ctx?.repoPath) && (a.kind === "alert" || a.kind === "release"), (el) =>
            el.child(
              this.button(t, `new-work-${a.kind}-${a.target_id || i}`, "New work", {
                tone: c.ok,
                onClick: (_e, cx) => {
                  cx.stop_propagation();
                  this.openSpawnFromAlert(a, cx, { preferNew: true });
                },
              }),
            ),
          )
          .when(a.kind === "beads", (el) =>
            el.child(
              this.button(t, `beads-sync-dry-run-${a.target_id || i}`, "Sync dry-run", {
                tone: c.info,
                onClick: (_e, cx) => {
                  cx.stop_propagation();
                  this.action(
                    `beads-sync-dry-run-${a.target_id || i}`,
                    "Beads sync dry-run",
                    this.hqActionArgs(["fleet", "sync-beads", "--dry-run"]),
                    cx,
                    { confirm: false },
                  );
                },
              }),
            ),
          )
          .when(Boolean(ctx?.issueId && ctx?.repo), (el) =>
            el.child(
              this.button(t, `snooze-${a.kind}-${a.target_id}`, "Snooze 24h", {
                tone: t.muted,
                confirm: true,
                onClick: (_e, cx) => {
                  cx.stop_propagation();
                  const alertTarget = a.kind === "alert" ? this.splitMachineId(al?.alert_id ?? a.target_id, al?.machine) : null;
                  const followUpArgs = alertTarget?.machine ? this.ackAlertArgs(al, a.target_id) : null;
                  this.action(
                    `snooze-${a.kind}-${a.target_id}`,
                    `Snooze ${ctx.issueId}`,
                    this.hqActionArgs(["proactive", "triage", "record", "--repo", ctx.rawRepo || ctx.repo, "--issue", ctx.issueId, "--verdict", "manual_decision", "--reason", "Snoozed from factory-hq", "--snooze-hours", "24"]),
                    cx,
                    { followUpArgs },
                  );
                },
              }),
            ),
          )
          .when(a.kind === "alert" || a.kind === "lane", (el) =>
            el.child(
              this.button(t, `decide-${a.kind}-${a.target_id}`, "Decide", {
                tone: c.violet,
                onClick: (_e, cx) => {
                  cx.stop_propagation();
                  this.openDecisionFor(a.target_id, cx);
                },
              }),
            ),
          )
          .when(a.kind === "alert", (el) =>
            el.child(
              this.button(t, `ack-${a.target_id}`, "Ack", {
                tone,
                confirm: true,
                onClick: (_e, cx) => {
                  cx.stop_propagation();
                  this.action(`ack-${a.target_id}`, "Ack alert", this.ackAlertArgs(al, a.target_id), cx);
                },
              }),
            ),
          );
        if (!open || !info) return row;
        const beadsTarget = a.kind === "beads" ? this.resolveRepoTargetForAlert(a, ctx, null, null, null) : null;
        const canSpawnFromDetail =
          a.kind === "alert" ||
          a.kind === "proactive" ||
          a.kind === "release" ||
          a.kind === "lane" ||
          (a.kind === "beads" && Boolean(beadsTarget?.repoPath));
        return v_flex()
          .gap(0)
          .child(row)
          .child(
            detailPanel(t, tone)
              .when(Boolean(info.title), (el) => el.child(div().text_size(12).font_semibold().text_color(t.foreground).child(info.title)))
              .when(info.lines.length > 0, (el) =>
                el.child(v_flex().gap(3).children(info.lines.map((ln) => div().text_size(12).text_color(t.foreground).child(ln)))),
              )
              .when(info.lines.length === 0, (el) => el.child(div().text_size(11).text_color(t.dim).child("No additional details.")))
              .when(info.facts.length > 0, (el) => el.child(factGrid(t, info.facts)))
              .when(Boolean(info.ceo?.address || info.laneId || info.releaseId || ctx?.issueId || canSpawnFromDetail || a.kind === "beads"), (el) =>
                el.child(
                  h_flex()
                    .gap(6)
                    .pt(2)
                    .flex_wrap()
                    .when(Boolean(info.ceo?.address), (el2) =>
                      el2.child(
                        this.button(t, `att-focus-ceo-${i}`, "Focus CEO", {
                          tone: c.alert,
                          onClick: (_e, cx) => {
                            cx.stop_propagation();
                            run("agent.focus", { terminal: info.ceo.address });
                          },
                        }),
                      ),
                    )
                    .when(Boolean(info.laneId), (el2) =>
                      el2.child(
                        this.button(t, `att-open-lane-${i}`, "Open lane", {
                          tone: c.info,
                          onClick: (_e, cx) => {
                            cx.stop_propagation();
                            const ln = (this.data?.lanes ?? []).find((x) => x.lane_id === info.laneId);
                            if (ln && !ln.active) this.lanesAll = true;
                            this.setTab("lanes");
                            this.expanded.add(`lanes:${info.laneId}`);
                            cx.notify();
                          },
                        }),
                      ),
                    )
                    .when(Boolean(info.releaseId), (el2) =>
                      el2
                        .child(
                          this.button(t, `att-open-rel-${i}`, "Open release", {
                            tone: c.info,
                            onClick: (_e, cx) => {
                              cx.stop_propagation();
                              if (info.rel && RELEASE_SETTLED.has(info.rel.status)) this.releasesAll = true;
                              this.setTab("releases");
                              this.expanded.add(`releases:${info.releaseId}`);
                              cx.notify();
                            },
                          }),
                        )
                        .child(
                          this.button(t, `dash-att-dep-${i}`, "Deployments", {
                            tone: c.teal,
                            onClick: (_e, cx) => {
                              cx.stop_propagation();
                              run("mod.open", { name: "factory-deployments" });
                            },
                          }),
                        ),
                    )
                    .when(Boolean(ctx?.issueId), (el2) =>
                      el2.child(
                        this.button(t, `att-open-bead-${i}`, "Open bead", {
                          tone: c.info,
                          onClick: (_e, cx) => {
                            cx.stop_propagation();
                            this.openBeadInTab(ctx);
                            cx.notify();
                          },
                        }),
                      ),
                    )
                    .when(a.kind === "beads", (el2) =>
                      el2
                        .child(
                          this.button(t, `att-open-beads-${i}`, "Open beads", {
                            tone: c.info,
                            onClick: (_e, cx) => {
                              cx.stop_propagation();
                              this.setTab("beads");
                              cx.notify();
                            },
                          }),
                        )
                        .child(
                          this.button(t, `att-beads-sync-dry-run-${i}`, "Sync dry-run", {
                            tone: c.info,
                            onClick: (_e, cx) => {
                              cx.stop_propagation();
                              this.action(
                                `att-beads-sync-dry-run-${i}`,
                                "Beads sync dry-run",
                                this.hqActionArgs(["fleet", "sync-beads", "--dry-run"]),
                                cx,
                                { confirm: false },
                              );
                            },
                          }),
                        )
                        .child(
                          this.button(t, `att-beads-bootstrap-${i}`, "Bootstrap sync", {
                            tone: c.warn,
                            confirm: true,
                            onClick: (_e, cx) => {
                              cx.stop_propagation();
                              this.action(
                                `att-beads-bootstrap-${i}`,
                                "Beads bootstrap sync",
                                this.hqActionArgs(["fleet", "sync-beads", "--bootstrap"]),
                                cx,
                              );
                            },
                          }),
                        ),
                    )
                    .when(canSpawnFromDetail, (el2) =>
                      el2.child(
                        this.button(t, `att-start-note-${i}`, "Start with note…", {
                          tone: c.ok,
                          onClick: (_e, cx) => {
                            cx.stop_propagation();
                            this.openSpawnFromAlert(a, cx);
                          },
                        }),
                      ),
                    )
                    .when(Boolean(ctx?.issueId) && canSpawnFromDetail, (el2) =>
                      el2.child(
                        this.button(t, `att-new-bead-${i}`, "New bead from alert", {
                          tone: c.violet,
                          onClick: (_e, cx) => {
                            cx.stop_propagation();
                            this.openSpawnFromAlert(a, cx, { preferNew: true });
                          },
                        }),
                      ),
                    ),
                ),
              ),
          );
      }),
    );
  }

  pipeline(t, c) {
    const d = this.data;
    const occ = d.pipeline?.occupancy ?? {};
    const active = (d.lanes ?? []).filter((l) => l.active && !l.held && String(l.status ?? "").toUpperCase() !== "HELD");
    const held = (d.lanes ?? []).filter((l) => l.held || String(l.status ?? "").toUpperCase() === "HELD");
    const visible = [...active, ...held];
    return v_flex()
      .gap(10)
      .child(
        h_flex()
          .gap(6)
          .children(
            STAGES.map((st) => {
              const n = num(occ[st]);
              return v_flex()
                .flex_1()
                .items_center()
                .py(8)
                .rounded(8)
                .bg(n ? alpha(c.info, 0.14) : t.raised)
                .border_1()
                .border_color(n ? alpha(c.info, 0.4) : t.border)
                .child(div().text_size(18).font_semibold().text_color(n ? c.info : t.dim).child(String(n)))
                .child(div().text_size(10).text_color(t.muted).child(STAGE_SHORT[st] ?? st));
            }),
          ),
      )
      .child(
        visible.length
          ? v_flex().gap(2).children(visible.map((l) => this.laneRow(t, c, l, { compact: true })))
          : emptyState(t, "Idle — no lanes running", "the CEO pane spawns new work; press 3 for lane history"),
      );
  }

  nextUp(t, c, limit) {
    const d = this.data;
    const busy = new Set((d.lanes ?? []).filter((l) => l.active || l.held || String(l.status ?? "").toUpperCase() === "HELD").map((l) => `${l.repo_name}:${l.issue_id}`));
    const ready = (d.beads?.issues ?? [])
      .filter((i) => i.status === "open" && !busy.has(`${i.repo}:${i.id}`))
      .sort((a, b) => num(a.priority, 2) - num(b.priority, 2) || String(b.created_at).localeCompare(String(a.created_at)))
      .slice(0, limit);
    if (!ready.length) return emptyState(t, "No ready beads", this.loaded.beads ? "press 1 to triage beads" : "bead scan still loading");
    return v_flex().gap(1).children(ready.map((i) => this.beadRow(t, c, i, { compact: true })));
  }

  activity(t, c, limit) {
    const evs = (this.data.events ?? []).slice(0, limit);
    if (!evs.length) return emptyState(t, "No events in the last 7 days", "lane transitions and CEO wakes appear here");
    const tone = (s) => ({ error: c.alert, warn: c.warn, accent: c.ok, header: c.info, muted: t.dim })[s] ?? t.muted;
    return v_flex().gap(3).children(
      evs.map((ev) =>
        h_flex()
          .gap(8)
          .px(4)
          .items_center()
          .child(div().w(52).flex_none().text_size(10).text_color(t.dim).text_right().whitespace_nowrap().child(ago(fmtAgo(ev.created_at))))
          .child(dot(tone(ev.style), 6))
          .child(div().w(130).flex_none().text_size(11).text_color(t.muted).truncate().child(ev.lane_id ?? "hq"))
          .child(div().flex_1().min_w(0).text_size(11).text_color(tone(ev.style) === t.dim || tone(ev.style) === t.muted ? t.foreground : tone(ev.style)).truncate().child(ev.text)),
      ),
    );
  }

  fleetStrip(t, c) {
    const hosts = this.data?.fleet ?? [];
    if (!hosts.length) return null;
    return toolbar(t, [
      {
        label: "FLEET",
        chips: hosts.map((h) => {
          const name = h.machine || h.host_name || "?";
          const ok = Boolean(h.ok);
          const active = num(h.active_lanes);
          const held = num(h.held_lanes);
          const issues = num(h.open_alerts) + num(h.blocked_lanes);
          const tone = !ok ? c.warn : issues > 0 ? c.alert : active > 0 ? c.info : c.ok;
          const heldBit = held > 0 ? ` · ⏸${held}` : "";
          const label = !ok
            ? `${name} (${h.state || "offline"})`
            : issues > 0
              ? `▲ ${name} · ${active}L${heldBit} · ${issues}!`
              : `● ${name} · ${active}L${heldBit}`;
          return pill(label, tone);
        }),
      },
    ]);
  }

  proactivePolicy(pOverride = null) {
    const pTop = this.data?.proactive ?? {};
    const pCfg = this.data?.config?.proactive ?? {};
    const src = pOverride && typeof pOverride === "object" ? pOverride : {};
    const mode = String(src.mode ?? pTop.mode ?? pCfg.mode ?? "propose_and_labeled");
    const pickList = (key) => {
      if (Array.isArray(src[key])) return src[key];
      if (Array.isArray(pTop[key])) return pTop[key];
      if (Array.isArray(pCfg[key])) return pCfg[key];
      return [];
    };
    const allow = pickList("allow_repos").map((r) => String(r ?? "").trim()).filter(Boolean);
    const masterAllow = pickList("master_allow_repos").map((r) => String(r ?? "").trim()).filter(Boolean);
    return { mode, allow, masterAllow };
  }

  emptyAutoSpawnAllowlistInfo(pOverride = null) {
    const { mode, allow, masterAllow } = this.proactivePolicy(pOverride);
    if (mode !== "auto_spawn" || allow.length > 0) return null;
    const masterCount = masterAllow.length;
    if (masterCount > 0) {
      return {
        masterCount,
        short: `⚠ allow_repos empty · workers off (${masterCount} master-only)`,
        detail: `mode=auto_spawn treats allow_repos as a strict fail-closed allowlist: allow_repos is empty so all worker repos are disabled while master_allow_repos (${masterCount} repo(s)) still allows Master HQ local fallback. Enable repos via "factory-ctl proactive repos enable <repo>" or toggle them ON below, or switch back to propose_and_labeled.`,
      };
    }
    return {
      masterCount: 0,
      short: "⚠ allow_repos empty · all repos off",
      detail: `mode=auto_spawn treats allow_repos as a strict fail-closed allowlist: allow_repos and master_allow_repos are both empty so all worker and Master HQ repos are disabled. Enable repos via "factory-ctl proactive repos enable <repo>" or toggle them ON below, or switch back to propose_and_labeled.`,
    };
  }

  autospawnRepos() {
    const d = this.data;
    if (!d) return [];
    if (Array.isArray(d.autospawn_repos)) return d.autospawn_repos;
    const p = d.proactive ?? {};
    const { mode, allow: rawAllow, masterAllow: rawMasterAllow } = this.proactivePolicy(p);
    const canonRepo = (raw) => {
      const s = String(raw ?? "").trim();
      if (!s) return "";
      const stripSlash = (v) => v.replace(/\/+$/, "");
      if (s.startsWith("/") || s.startsWith("~")) {
        const cleaned = stripSlash(s);
        const parts = cleaned.split("/");
        return parts[parts.length - 1] || cleaned || s;
      }
      const colonIdx = s.indexOf(":");
      if (colonIdx >= 0) {
        const remainder = s.slice(colonIdx + 1);
        if (remainder.startsWith("/") || remainder.startsWith("~")) {
          const cleaned = stripSlash(remainder);
          const parts = cleaned.split("/");
          return parts[parts.length - 1] || cleaned || remainder;
        }
      }
      const slashIdx = s.indexOf("/");
      if (slashIdx >= 0) {
        const rest = stripSlash(s.slice(slashIdx + 1).trim());
        return rest || s;
      }
      return s;
    };
    const disabled = new Set((Array.isArray(p.disabled_repos) ? p.disabled_repos : []).map(canonRepo).filter(Boolean));
    const allow = rawAllow.map(canonRepo).filter(Boolean);
    const masterAllow = rawMasterAllow.map(canonRepo).filter(Boolean);
    const prio = (Array.isArray(p.repo_priority) ? p.repo_priority : []).map(canonRepo).filter(Boolean);
    const map = new Map();
    const ensure = (raw) => {
      const name = canonRepo(raw);
      if (!name) return null;
      if (!map.has(name)) {
        map.set(name, {
          repo: name,
          open_beads: 0,
          p0_beads: 0,
          in_progress_beads: 0,
          blocked_beads: 0,
          active_lanes: 0,
          held_lanes: 0,
          machines: [],
          repo_paths: [],
        });
      }
      return map.get(name);
    };
    for (const i of d.beads?.issues ?? []) {
      const row = ensure(i.repo);
      if (!row) continue;
      if (i.status === "open" || i.status === "ready") {
        row.open_beads += 1;
        if (num(i.priority, 2) === 0) row.p0_beads += 1;
      } else if (i.status === "in_progress") row.in_progress_beads += 1;
      else if (i.status === "blocked") row.blocked_beads += 1;
    }
    for (const l of d.lanes ?? []) {
      const row = ensure(l.repo_name);
      if (!row) continue;
      const st = String(l.status ?? "").toUpperCase();
      if (st === "HELD") row.held_lanes += 1;
      else if (!LANE_TERMINAL.has(st)) row.active_lanes += 1;
    }
    for (const r of [...allow, ...masterAllow, ...disabled, ...prio]) ensure(r);
    const masterEffAllow = masterAllow.length > 0 ? masterAllow : allow;
    const out = [...map.values()].map((row) => {
      const isDis = disabled.has(row.repo);
      const isEn = !isDis && (mode === "auto_spawn" ? allow.includes(row.repo) : allow.length === 0 || allow.includes(row.repo));
      const isMasterEn = !isDis && (mode === "auto_spawn" ? masterEffAllow.includes(row.repo) : masterEffAllow.length === 0 || masterEffAllow.includes(row.repo));
      const idx = prio.indexOf(row.repo);
      return { ...row, enabled: isEn, master_enabled: isMasterEn, disabled: isDis, priority_rank: idx >= 0 ? idx + 1 : null };
    });
    out.sort((a, b) => (a.enabled === b.enabled ? 0 : a.enabled ? -1 : 1) || ((a.priority_rank ?? 9999) - (b.priority_rank ?? 9999)) || a.repo.localeCompare(b.repo));
    return out;
  }

  autospawnStrip(t, c) {
    const p = this.data?.proactive;
    const repos = this.autospawnRepos();
    if (!p && repos.length === 0) return null;
    const emptyInfo = this.emptyAutoSpawnAllowlistInfo(p);
    const enabledRepos = repos.filter((r) => r.enabled);
    const disabledCount = repos.length - enabledRepos.length;
    const prioritized = enabledRepos.filter((r) => r.priority_rank !== null && r.priority_rank !== undefined);
    const engineLabel = !p ? "autospawn" : !p.enabled ? "OFF" : p.paused ? "⏸ PAUSED" : `✓ ON · ${words(p.mode || "propose_and_labeled")}`;
    const engineTone = !p ? t.muted : !p.enabled ? t.dim : p.paused ? c.warn : c.ok;
    const workOn = Boolean(p?.auto_spawn_work);
    const workMaxP = num(p?.auto_spawn_work_max_priority, 2);
    const relCfg = this.data?.config?.releases ?? {};
    const relDev = Boolean(relCfg.auto_deploy_dev);
    const relProd = Boolean(relCfg.auto_deploy_prod);
    const relTag = relDev && relProd ? "auto-deploy dev+prod" : relProd ? "auto-deploy prod" : relDev ? "auto-deploy dev" : null;
    const goRepos = (_e, cx) => {
      this.setTab("repos", cx);
      cx.notify();
    };
    const chips = [
      pill(engineLabel, engineTone),
      emptyInfo ? div().id("dash-autospawn-empty-allowlist").cursor_pointer().on_click(goRepos).child(pill(emptyInfo.short, c.warn)) : null,
      p
        ? div()
            .id("dash-autospawn-work-pill")
            .cursor_pointer()
            .on_click((_e, cx) => {
              this.setTab("config", cx);
              cx.notify();
            })
            .child(pill(workOn ? `work ON ≤P${workMaxP}` : "work OFF", workOn ? c.info : t.dim))
        : null,
      relTag
        ? div()
            .id("dash-autodeploy-pill")
            .cursor_pointer()
            .on_click((_e, cx) => {
              this.setTab("config", cx);
              cx.notify();
            })
            .child(pill(relTag, relProd ? c.warn : c.ok))
        : null,
      repos.length > 0
        ? div().id("dash-autospawn-summary").cursor_pointer().on_click(goRepos).child(pill(`${enabledRepos.length}/${repos.length} repos`, enabledRepos.length ? c.ok : c.warn))
        : null,
      ...prioritized.slice(0, 4).map((r) => div().id(`dash-prio-${r.repo}`).cursor_pointer().on_click(goRepos).child(pill(`#${r.priority_rank} ${r.repo}`, c.violet))),
      disabledCount > 0 ? pill(`${disabledCount} off`, t.dim) : null,
    ];
    return toolbar(t, [{ label: "AUTOSPAWN", chips }], [
      this.button(t, "dash-manage-repos", "Manage repos", { tone: c.teal, onClick: goRepos }),
      this.button(t, "dash-open-config", "Config", {
        tone: t.muted,
        onClick: (_e, cx) => {
          this.setTab("config", cx);
          cx.notify();
        },
      }),
    ]).id("dash-autospawn-strip");
  }

  dashView(t, c) {
    const d = this.data;
    const k = d.kpis ?? {};
    const att = d.attention ?? [];
    const perms = this.permissionBlocks();
    const alertN = att.filter((a) => a.severity === "alert").length;
    const permN = perms.length;
    const attTone = permN ? c.perm : att.length ? (alertN ? c.alert : c.warn) : c.ok;
    const relAll = (d.releases ?? []).filter((r) => !RELEASE_SETTLED.has(r.status));
    const rel = relAll.slice(0, 5);
    const relFailed = relAll.filter((r) => RELEASE_FAILED.has(r.status)).length;
    const lanes = d.lanes ?? [];
    const isHeld = (l) => Boolean(l.held) || String(l.status ?? "").toUpperCase() === "HELD";
    const activeN = lanes.filter((l) => l.active && !isHeld(l)).length;
    const heldN = lanes.filter(isHeld).length;
    const fleet = this.fleetStrip(t, c);
    const autospawn = this.autospawnStrip(t, c);
    const agList = this.onlineAgents();
    const agSum = this.agentSummary(agList);
    const agPreview = agList.slice(0, 6);
    const agTone = num(agSum.blocked) > 0 ? c.alert : num(agSum.working) > 0 ? c.working : t.dim;
    const hostWord = num(agSum.hosts_online) === 1 ? "host" : "hosts";
    return v_flex()
      .gap(14)
      .child(
        pageHeader(t, {
          title: "Dash",
          tone: attTone,
          summary: [
            permN ? [`🔑 ${permN} perm`, c.perm] : null,
            att.length ? [`▲ ${att.length} need you`, alertN ? c.alert : c.warn] : !permN ? ["✓ all clear", c.ok] : null,
            num(agSum.online) > 0 ? [`${num(agSum.working)} working / ${num(agSum.online)} online`, agTone] : null,
            `${activeN}/${num(k.max_lanes, 4)} lanes`,
            heldN ? [`⏸ ${heldN} held`, c.warn] : null,
            `${num(k.open_beads)} open beads`,
            relAll.length ? [`${relAll.length} release${relAll.length === 1 ? "" : "s"} in flight`, relFailed ? c.alert : c.info] : null,
          ],
        }),
      )
      .when(Boolean(fleet), (el) => el.child(fleet))
      .when(Boolean(autospawn), (el) => el.child(autospawn))
      .when(permN > 0, (el) =>
        el.child(
          card(t, {
            title: "Physical permissions needed (not decisions)",
            accent: c.perm,
            right: cardRight(t, `${permN} waiting in terminal pane`),
            body: v_flex().gap(6).children(
              perms.map((pb, idx) =>
                h_flex()
                  .id(`perm-block-${idx}`)
                  .px(10)
                  .py(7)
                  .rounded(8)
                  .gap(10)
                  .items_center()
                  .bg(alpha(c.perm, 0.08))
                  .border_1()
                  .border_color(alpha(c.perm, 0.35))
                  .child(pill(`${String(pb.role || "pane").toUpperCase()}`, c.perm, { size: 10 }))
                  .child(
                    v_flex()
                      .flex_1()
                      .min_w(0)
                      .gap(2)
                      .child(
                        div()
                          .text_size(11.5)
                          .font_semibold()
                          .text_color(t.foreground)
                          .truncate()
                          .child(
                            `${pb.lane_id || pb.space_name || pb.role || "factory"}${pb.repo_name ? ` · ${pb.repo_name}` : ""}${pb.stage ? ` (${pb.stage})` : ""}${pb.machine ? ` @ ${pb.machine}` : ""}`,
                          ),
                      )
                      .child(
                        div()
                          .text_size(11)
                          .text_color(c.perm)
                          .truncate()
                          .child(clip(pb.normalized_pattern || pb.excerpt || pb.requested_action || "Interactive permission prompt", 140)),
                      ),
                  )
                  .child(div().flex_none().text_size(10).text_color(t.dim).child(fmtDur(pb.wait_seconds)))
                  .child(
                    this.button(t, `focus-perm-${idx}`, "Focus pane", {
                      tone: c.perm,
                      onClick: (_e, cx) => {
                        cx.stop_propagation();
                        this.focusPermissionBlock(pb);
                      },
                    }),
                  ),
              ),
            ),
          }),
        ),
      )
      .child(
        card(t, {
          title: "Attention",
          accent: attTone,
          right: cardRight(t, att.length ? `${alertN} alert · ${att.length - alertN} warn` : "0 items"),
          body: this.attentionList(t, c),
        }),
      )
      .child(this.kpiTiles(t, c))
      .child(
        card(t, {
          title: "Online Agents",
          accent: agTone,
          right: h_flex()
            .gap(8)
            .items_center()
            .child(cardRight(t, `${num(agSum.working)} working · ${num(agSum.online)} online · ${num(agSum.hosts_online)} ${hostWord} (factory ${num(agSum.factory_working)}/${num(agSum.factory)}, personal ${num(agSum.personal_working)}/${num(agSum.personal)})`))
            .child(
              this.button(t, "dash-all-agents", "All agents →", {
                onClick: (_e, cx) => {
                  this.setTab("agents", cx);
                  cx.notify();
                },
              }),
            ),
          body: agPreview.length
            ? v_flex().gap(4).children(
                agPreview.map((ag, idx) => {
                  const st = String(ag.status ?? "idle").toLowerCase();
                  const isPerm = (st === "blocked" || st === "error") && String(ag.status_kind ?? "").toLowerCase() === "permission";
                  const stTone = isPerm ? c.perm : st === "blocked" || st === "error" ? c.alert : st === "working" ? c.working : st === "done" ? c.ok : t.dim;
                  const orig = String(ag.origin ?? "").toLowerCase() === "factory" ? "factory" : "personal";
                  const ctx = ag.lane_id ? `${ag.lane_id}${ag.stage ? ` (${ag.stage})` : ""}` : (ag.space || ag.cwd || "");
                  return h_flex()
                    .id(`dash-agent-${idx}`)
                    .px(8)
                    .py(5)
                    .rounded(6)
                    .gap(8)
                    .items_center()
                    .cursor_pointer()
                    .hover((s) => s.bg(t.raised ?? alpha(t.accent, 0.08)))
                    .on_click(() => this.focusAgent(ag))
                    .child(pill(isPerm ? "PERM" : st.toUpperCase(), stTone, { size: 9.5 }))
                    .child(pill(orig, orig === "factory" ? c.teal : t.muted, { size: 9.5 }))
                    .child(div().flex_none().text_size(11.5).font_semibold().text_color(t.foreground).child(ag.parent ? `└ ${ag.name}` : ag.name))
                    .child(div().flex_none().text_size(10.5).text_color(t.dim).child(`${ag.kind || "agent"} @ ${ag.machine || "local"}`))
                    .child(div().flex_1().min_w(0).text_size(10.5).text_color(t.muted).truncate().child(ctx));
                }),
              )
            : emptyState(t, "No agents online", "press a to open Agents"),
        }),
      )
      .child(
        h_flex()
          .gap(14)
          .items_start()
          .child(
            v_flex()
              .flex_1()
              .min_w(0)
              .gap(14)
              .child(card(t, { title: "Pipeline", accent: activeN ? c.info : t.dim, right: cardRight(t, heldN > 0 ? `${activeN} active · ${heldN} held` : `${activeN} active`), body: this.pipeline(t, c) }))
              .child(card(t, { title: "Next up", accent: t.accent, right: cardRight(t, "open · by priority"), body: this.nextUp(t, c, 8) })),
          )
          .child(
            v_flex()
              .flex_1()
              .min_w(0)
              .gap(14)
              .child(
                card(t, {
                  title: "Releases",
                  accent: relFailed ? c.alert : relAll.length ? c.info : t.dim,
                  right: cardRight(t, relAll.length > rel.length ? `${rel.length} of ${relAll.length} in flight` : `${relAll.length} in flight`),
                  body: rel.length ? v_flex().gap(2).children(rel.map((r) => this.releaseRow(t, c, r, { compact: true }))) : emptyState(t, "No releases in flight", "press 5 for release history"),
                }),
              )
              .child(card(t, { title: "Activity", accent: t.accent, right: cardRight(t, "last 7 days"), body: this.activity(t, c, 18) })),
          ),
      );
  }

  agentsView(t, c) {
    const all = this.onlineAgents();
    const summary = this.agentSummary(all);
    const hosts = (summary.by_host ?? []).map((h) => h.machine);
    const activeHost = hosts.includes(this.agentsHost) ? this.agentsHost : "all";
    const filterCounts = {
      all: all.length,
      working: all.filter((a) => String(a.status ?? "").toLowerCase() === "working").length,
      factory: all.filter((a) => String(a.origin ?? "").toLowerCase() === "factory").length,
      personal: all.filter((a) => String(a.origin ?? "").toLowerCase() !== "factory").length,
      blocked: all.filter((a) => ["blocked", "error"].includes(String(a.status ?? "").toLowerCase())).length,
    };
    const shown = all.filter((a) => {
      if (activeHost !== "all" && String(a.machine || "local") !== activeHost) return false;
      const st = String(a.status ?? "").toLowerCase();
      const orig = String(a.origin ?? "").toLowerCase() === "factory" ? "factory" : "personal";
      if (this.agentsFilter === "working") return st === "working";
      if (this.agentsFilter === "blocked") return st === "blocked" || st === "error";
      if (this.agentsFilter === "factory" || this.agentsFilter === "personal") return orig === this.agentsFilter;
      return true;
    });
    const hostWord = num(summary.hosts_online) === 1 ? "host" : "hosts";
    const agTone = num(summary.blocked) > 0 ? c.alert : num(summary.working) > 0 ? c.working : t.dim;
    const tbGroups = [
      {
        label: "filter",
        key: "f",
        chips: AGENT_FILTERS.map((f) =>
          this.chip(t, `agents-filter-${f}`, `${f} ${filterCounts[f] ?? 0}`, this.agentsFilter === f, () => (this.agentsFilter = f), f === "blocked" ? c.alert : undefined),
        ),
      },
    ];
    if (hosts.length > 1) {
      tbGroups.push({
        label: "host",
        chips: ["all", ...hosts].map((h) => this.chip(t, `agents-host-${h}`, h, activeHost === h, () => (this.agentsHost = h))),
      });
    }
    return v_flex()
      .gap(14)
      .child(
        pageHeader(t, {
          title: "Agents",
          tone: agTone,
          summary: [
            [`${num(summary.working)} working`, num(summary.working) > 0 ? c.working : t.muted],
            `${num(summary.online)} online`,
            `${num(summary.hosts_online)} ${hostWord}`,
            num(summary.blocked) > 0 ? [`${num(summary.blocked)} blocked`, c.alert] : null,
            `factory ${num(summary.factory_working)}/${num(summary.factory)}`,
            `personal ${num(summary.personal_working)}/${num(summary.personal)}`,
          ],
        }),
      )
      .child(toolbar(t, tbGroups))
      .when((summary.by_host ?? []).length > 0, (el) =>
        el.child(
          h_flex()
            .flex_wrap()
            .gap(8)
            .children(
              (summary.by_host ?? []).map((h) =>
                div()
                  .px(10)
                  .py(6)
                  .rounded(8)
                  .bg(t.chrome ?? t.surface)
                  .border_1()
                  .border_color(t.border)
                  .text_size(11)
                  .text_color(t.muted)
                  .child(`${h.machine} · ${num(h.working)} working / ${num(h.online)} online · ${num(h.factory)} fac / ${num(h.personal)} usr`),
              ),
            ),
        ),
      )
      .child(
        card(t, {
          title: "Online & Working Agents",
          accent: agTone,
          right: cardRight(t, `${shown.length} shown`),
          body: shown.length
            ? v_flex().gap(4).children(
                shown.map((ag, idx) => {
                  const st = String(ag.status ?? "idle").toLowerCase();
                  const isPerm = (st === "blocked" || st === "error") && String(ag.status_kind ?? "").toLowerCase() === "permission";
                  const stTone = isPerm ? c.perm : st === "blocked" || st === "error" ? c.alert : st === "working" ? c.working : st === "done" ? c.ok : t.dim;
                  const orig = String(ag.origin ?? "").toLowerCase() === "factory" ? "factory" : "personal";
                  const ctx = ag.lane_id
                    ? `${ag.lane_id}${ag.repo_name ? ` · ${ag.repo_name}` : ""}${ag.stage ? ` (${ag.stage})` : ""}`
                    : (ag.space || ag.cwd || "");
                  return h_flex()
                    .id(`agent-row-${idx}`)
                    .px(10)
                    .py(7)
                    .rounded(8)
                    .gap(8)
                    .items_center()
                    .bg(alpha(stTone, st === "working" || st === "blocked" || st === "error" ? 0.08 : 0.03))
                    .border_1()
                    .border_color(alpha(stTone, st === "blocked" || st === "error" ? 0.35 : 0.16))
                    .child(pill(isPerm ? "PERM" : st.toUpperCase(), stTone, { size: 10 }))
                    .child(pill(orig, orig === "factory" ? c.teal : t.muted, { size: 10 }))
                    .child(div().flex_none().w(160).text_size(11.5).font_semibold().text_color(t.foreground).truncate().child(ag.parent ? `└ ${ag.name}` : ag.name))
                    .child(div().flex_none().w(80).text_size(10.5).text_color(t.muted).truncate().child(ag.kind || "agent"))
                    .child(div().flex_none().w(96).text_size(10.5).text_color(t.dim).truncate().child(ag.machine || "local"))
                    .child(div().flex_1().min_w(0).text_size(10.5).text_color(t.muted).truncate().child(ctx))
                    .child(
                      this.button(t, `focus-agent-${idx}`, "Focus", {
                        tone: stTone,
                        onClick: (_e, cx) => {
                          cx.stop_propagation();
                          this.focusAgent(ag);
                        },
                      }),
                    );
                }),
              )
            : emptyState(t, "No agents online", "press f to cycle filters"),
        }),
      );
  }

  beadRow(t, c, i, { compact = false } = {}) {
    const key = `beads:${i.repo}:${i.id}`;
    const open = this.expanded.has(key);
    const pt = priorityTone(i.priority, c);
    const split = this.splitMachineRepo(i.repo_path, i.machine || "");
    const canStart = (i.status === "open" || i.status === "ready" || i.status === "blocked") && Boolean(split.repoPath);
    const startBtn = () =>
      this.button(t, `bead-start-${i.repo}-${i.id}-${compact ? "c" : "f"}`, "Start…", {
        tone: c.ok,
        onClick: (_e, cx) => {
          cx.stop_propagation();
          this.openSpawnFromBead(i, cx);
        },
      });
    const row = rowShell(t, {
      id: `bead-${i.repo}-${i.id}-${compact ? "c" : "f"}`,
      tone: beadTone(i.status, c),
      open,
      compact: true,
      onClick: (_e, cx) => {
        this.toggle(key);
        cx.notify();
      },
    })
      .child(div().w(24).flex_none().text_size(10).font_bold().text_color(pt).child(`P${num(i.priority, 2)}`))
      .when(!compact, (el) => el.child(div().w(94).flex_none().child(statusPill(t, c, i.status, { tone: beadTone(i.status, c), size: 10 }))))
      .child(div().w(compact ? 96 : 112).flex_none().text_size(11).text_color(t.muted).truncate().tooltip(String(i.id ?? "")).child(i.id))
      .child(div().flex_1().min_w(0).truncate().tooltip(String(i.title ?? "")).child(i.title))
      .when(!compact, (el) => el.child(div().w(54).flex_none().text_size(10).text_color(t.dim).truncate().child(i.issue_type || "—")))
      .child(div().w(compact ? 84 : 100).flex_none().text_size(10).text_color(t.dim).truncate().tooltip(String(i.repo ?? "")).child(i.repo))
      .child(ageCell(t, fmtIsoAgo(i.updated_at || i.created_at), 48))
      .when(!compact, (el) => el.child(h_flex().w(64).flex_none().justify_end().when(canStart, (el2) => el2.child(startBtn()))))
      .when(compact && canStart, (el) => el.child(startBtn()));
    if (!open) return row;
    const canAct = (i.status === "open" || i.status === "ready") && Boolean(split.repoPath);
    const ctx = { issueId: i.id, repo: i.repo, rawRepo: i.repo, repoPath: split.repoPath, machine: split.machine };
    return v_flex()
      .child(row)
      .child(
        detailPanel(t)
          .child(
            factGrid(
              t,
              [
                ["status", words(i.status)],
                ["priority", `P${num(i.priority, 2)}`],
                ["type", i.issue_type],
                ["repo", i.repo_path || i.repo],
                ["assignee", i.assignee],
                ["created", i.created_at ? ago(fmtIsoAgo(i.created_at)) : ""],
                ["updated", i.updated_at ? ago(fmtIsoAgo(i.updated_at)) : ""],
              ],
              { labelW: 90 },
            ),
          )
          .child(div().text_size(12).text_color(i.description ? t.foreground : t.dim).child(i.description || "No description."))
          .when(canAct || canStart, (el2) =>
            el2.child(
              h_flex()
                .gap(6)
                .pt(2)
                .when(canAct, (el3) =>
                  el3.child(
                    this.button(t, `bead-spawn-${i.repo}-${i.id}`, "Spawn", {
                      tone: c.info,
                      confirm: true,
                      onClick: (_e, cx) =>
                        this.action(
                          `bead-spawn-${i.repo}-${i.id}`,
                          `Spawn ${i.id}`,
                          this.beadActionArgs(ctx, ["spawn", "--repo", ctx.repoPath, i.id, "--no-focus"]),
                          cx,
                        ),
                    }),
                  ),
                )
                .when(canStart, (el3) =>
                  el3.child(
                    this.button(t, `bead-start-note-${i.repo}-${i.id}`, "Start with note…", {
                      tone: c.ok,
                      onClick: (_e, cx) => {
                        cx.stop_propagation();
                        this.openSpawnFromBead(i, cx);
                      },
                    }),
                  ),
                )
                .when(canAct, (el3) =>
                  el3.child(
                    this.button(t, `bead-snooze-${i.repo}-${i.id}`, "Snooze 24h", {
                      tone: t.muted,
                      confirm: true,
                      onClick: (_e, cx) =>
                        this.action(
                          `bead-snooze-${i.repo}-${i.id}`,
                          `Snooze ${i.id}`,
                          this.hqActionArgs(["proactive", "triage", "record", "--repo", i.repo, "--issue", i.id, "--verdict", "manual_decision", "--reason", "Snoozed from factory-hq", "--snooze-hours", "24"]),
                          cx,
                        ),
                    }),
                  ),
                ),
            ),
          ),
      );
  }

  beadsView(t, c) {
    const b = this.data.beads ?? {};
    const issues = b.issues ?? [];
    const counts = b.status_counts ?? {};
    const repos = new Map();
    for (const i of issues) if (this.beadStatus === "all" || i.status === this.beadStatus) repos.set(i.repo, (repos.get(i.repo) ?? 0) + 1);
    const topRepos = [...repos.entries()].sort((a, b2) => b2[1] - a[1]).slice(0, 12);
    const filtered = issues
      .filter((i) => (this.beadStatus === "all" || i.status === this.beadStatus) && (!this.beadRepo || i.repo === this.beadRepo))
      .sort((a, b2) => num(a.priority, 2) - num(b2.priority, 2) || String(b2.updated_at || b2.created_at).localeCompare(String(a.updated_at || a.created_at)));
    const shown = filtered.slice(0, BEAD_LIMIT);
    const errs = Object.entries(b.errors ?? {});
    const statusLabel = this.beadStatus === "all" ? "All" : words(this.beadStatus).replace(/^./, (ch) => ch.toUpperCase());
    const loadingBeads = !this.loaded.beads && this.loading;
    return v_flex()
      .gap(12)
      .child(
        pageHeader(t, {
          title: "Beads",
          tone: num(counts.blocked) ? c.alert : t.accent,
          summary: [
            `${num(counts.open)} open`,
            num(counts.in_progress) ? [`● ${num(counts.in_progress)} in progress`, c.info] : null,
            num(counts.blocked) ? [`▲ ${num(counts.blocked)} blocked`, c.alert] : null,
            num(counts.closed) ? [`✓ ${num(counts.closed)} closed`, c.ok] : null,
            `${num(b.repos_with_beads)}/${num(b.repos_scanned)} repos`,
            errs.length ? [`✗ ${errs.length} scan error${errs.length === 1 ? "" : "s"}`, c.alert] : null,
          ],
          right: [
            this.button(t, "beads-new-work", "+ New Work", {
              tone: c.ok,
              onClick: (_e, cx) => this.openNewBeadWork(cx),
            }),
          ],
        }),
      )
      .child(
        toolbar(t, [
          {
            label: "status",
            chips: BEAD_STATUSES.map((s) =>
              this.chip(t, `bs-${s}`, `${words(s)}${s !== "all" && counts[s] ? ` ${counts[s]}` : ""}`, this.beadStatus === s, () => {
                this.beadStatus = s;
                this.beadRepo = null;
              }, s === "all" ? undefined : beadTone(s, c)),
            ),
          },
          {
            label: "repo",
            chips: [
              this.chip(t, "br-all", "all repos", !this.beadRepo, () => (this.beadRepo = null)),
              ...topRepos.map(([r, n]) => this.chip(t, `br-${r}`, `${r} ${n}`, this.beadRepo === r, () => (this.beadRepo = this.beadRepo === r ? null : r))),
            ],
          },
        ]),
      )
      .when(errs.length > 0, (el) =>
        el.child(
          card(t, {
            title: "Scan errors",
            accent: c.alert,
            right: cardRight(t, `${errs.length} repo${errs.length === 1 ? "" : "s"}`),
            body: v_flex().gap(3).children(errs.map(([r, e]) => h_flex().gap(8).child(div().text_size(11).text_color(c.alert).child("✗")).child(div().w(200).flex_none().text_size(11).text_color(t.muted).truncate().child(r)).child(div().flex_1().min_w(0).text_size(11).text_color(c.alert).truncate().child(summarizeBdError(e))))),
          }),
        ),
      )
      .child(
        card(t, {
          title: `${statusLabel} beads${this.beadRepo ? ` · ${this.beadRepo}` : ""}`,
          accent: beadTone(this.beadStatus, c),
          right: cardRight(t, filtered.length > shown.length ? `showing ${shown.length} of ${filtered.length}` : `${filtered.length}`),
          body: shown.length
            ? v_flex().gap(1).child(tableHeader(t, BEAD_COLS)).children(shown.map((i) => this.beadRow(t, c, i)))
            : loadingBeads
              ? emptyState(t, "Scanning beads…", "first scan of all repos can take a few seconds")
              : emptyState(t, `No ${this.beadStatus === "all" ? "" : `${words(this.beadStatus)} `}beads${this.beadRepo ? ` in ${this.beadRepo}` : ""}`, "pick another status or repo chip above"),
        }),
      );
  }

  statsView(t, c) {
    const s = this.data.stats;
    const k = this.data.kpis ?? {};
    const fp = k.first_pass_rate;
    const fpTone = fp === null || fp === undefined ? null : fp >= 0.7 ? c.ok : fp >= 0.4 ? c.warn : c.alert;
    const header = pageHeader(t, {
      title: "Stats",
      tone: t.accent,
      summary: [
        `window ${this.since}`,
        `${num(k.total_lanes)} lanes`,
        `${pct(k.completion_rate)} done`,
        [`1st pass ${pct(fp)}`, fpTone],
        num(k.human_escalations) ? [`${num(k.human_escalations)} human escalations`, c.warn] : null,
        fmtCost(k.cost_usd) || null,
      ],
    });
    const bar = toolbar(t, [{ label: "window", chips: this.sinceChips(t, "stats-since") }]);
    if (!s) {
      return v_flex()
        .gap(12)
        .child(header)
        .child(bar)
        .child(card(t, { title: "Factory stats", accent: t.dim, body: emptyState(t, this.loading ? "Loading stats…" : "Stats unavailable", this.loading ? "computing lane metrics" : "press r to refresh or pick another window") }));
    }
    const sum = s.summary ?? {};
    const ver = s.verdicts ?? {};
    const fail = s.failures ?? {};
    const lead = sum.lead_time_seconds ?? {};
    const stages = Object.entries(s.stages ?? {});
    const stageMax = Math.max(1, ...stages.map(([, v]) => num(v.p90_seconds)));
    const findings = (sum.repairs?.top_findings ?? []).slice(0, 10);
    const findMax = Math.max(1, ...findings.map((f) => num(f.count)));
    const byVerdict = Object.entries(ver.by_verdict ?? {});
    const verdictTone = (v) => (v === "PASS" ? c.ok : v === "FIX" ? c.warn : v === "BLOCK" || v === "FAIL" ? c.alert : c.info);
    const models = [];
    for (const [scope, entry] of Object.entries(s.tokens?.by_scope ?? {})) for (const m of entry?.by_model ?? []) models.push({ scope, ...m });
    models.sort((a, b) => num(b.total_tokens) - num(a.total_tokens));
    const tokMax = Math.max(1, ...models.map((m) => num(m.total_tokens)));
    const kv = (obj, toneFn) =>
      h_flex().gap(6).flex_wrap().children(Object.entries(obj ?? {}).sort((a, b) => num(b[1]) - num(a[1])).map(([key, v]) => pill(`${words(key)} ${v}`, toneFn ? toneFn(key) : t.muted)));
    const failRows = (fail.recent_failures ?? []).slice(0, 6);
    return v_flex()
      .gap(14)
      .child(header)
      .child(bar)
      .child(this.kpiTiles(t, c))
      .child(
        h_flex()
          .gap(14)
          .items_start()
          .child(
            v_flex()
              .flex_1()
              .min_w(0)
              .gap(14)
              .child(
                card(t, {
                  title: "Review verdicts",
                  accent: t.accent,
                  right: cardRight(t, `${num(ver.total)} total · cap hit ${num(ver.cap_exceeded_count)}`),
                  body: byVerdict.length
                    ? v_flex()
                        .gap(8)
                        .child(stacked(t, byVerdict.map(([key, v]) => ({ value: v, color: verdictTone(key) })), { height: 12 }))
                        .child(legend(t, byVerdict.map(([key, v]) => [`${key} ${v}`, verdictTone(key)])))
                    : emptyState(t, "No review verdicts in window", "widen the window above"),
                }),
              )
              .child(
                card(t, {
                  title: "Stage timings",
                  accent: c.info,
                  right: legend(t, [["median", c.info], ["p90", alpha(c.info, 0.35)]]),
                  body: stages.length
                    ? v_flex().gap(8).children(
                        stages.map(([name, v]) =>
                          v_flex()
                            .gap(3)
                            .child(
                              h_flex()
                                .justify_between()
                                .child(div().font_medium().child(name))
                                .child(div().text_size(11).text_color(t.muted).text_right().child(`p50 ${fmtDur(v.median_seconds)} · p90 ${fmtDur(v.p90_seconds)} · max ${fmtDur(v.max_seconds)} · ${num(v.visits)} visits`)),
                            )
                            .child(
                              div()
                                .relative()
                                .w_full()
                                .h(8)
                                .child(div().absolute().top(0).left(0).h(8).w(`${((Math.min(num(v.p90_seconds), stageMax) / stageMax) * 100).toFixed(1)}%`).rounded(4).bg(alpha(c.info, 0.35)))
                                .child(div().absolute().top(0).left(0).h(8).w(`${((Math.min(num(v.median_seconds), stageMax) / stageMax) * 100).toFixed(1)}%`).rounded(4).bg(c.info)),
                            ),
                        ),
                      )
                    : emptyState(t, "No stage timings in window", "widen the window above"),
                }),
              )
              .child(
                card(t, {
                  title: "Lead time",
                  accent: t.accent,
                  body: h_flex()
                    .flex_wrap()
                    .gap(8)
                    .child(tile(t, "min", fmtDur(lead.min)))
                    .child(tile(t, "p50", fmtDur(lead.median)))
                    .child(tile(t, "mean", fmtDur(lead.mean)))
                    .child(tile(t, "p90", fmtDur(lead.p90)))
                    .child(tile(t, "max", fmtDur(lead.max))),
                }),
              ),
          )
          .child(
            v_flex()
              .flex_1()
              .min_w(0)
              .gap(14)
              .child(
                card(t, {
                  title: "Top repair findings",
                  accent: c.warn,
                  right: cardRight(t, `${num(sum.repairs?.total_rounds)} rounds · ${num(sum.repairs?.lanes_with_repairs)} lanes`),
                  body: findings.length
                    ? v_flex().gap(6).children(
                        findings.map((f) =>
                          v_flex()
                            .gap(2)
                            .child(h_flex().gap(8).justify_between().child(div().flex_1().min_w(0).text_size(11).truncate().child(f.key)).child(div().flex_none().text_size(11).text_color(t.muted).text_right().child(String(f.count))))
                            .child(meter(t, num(f.count), findMax, c.warn, { height: 5 })),
                        ),
                      )
                    : emptyState(t, "No repair findings", "first-pass reviews found nothing to fix", { tone: c.ok }),
                }),
              )
              .child(
                card(t, {
                  title: "Failures",
                  accent: num(fail.terminal_failed_lanes) || num(fail.currently_blocked_lanes) ? c.alert : c.ok,
                  right: cardRight(t, `rate ${pct(fail.failure_rate)} · ${num(fail.blocker_events_total)} blocker events`),
                  body: v_flex()
                    .gap(8)
                    .child(
                      h_flex()
                        .gap(8)
                        .child(pill(`✗ terminal ${num(fail.terminal_failed_lanes)}`, fail.terminal_failed_lanes ? c.alert : t.dim))
                        .child(pill(`▲ blocked now ${num(fail.currently_blocked_lanes)}`, fail.currently_blocked_lanes ? c.alert : t.dim)),
                    )
                    .when(Object.keys(fail.by_category ?? {}).length > 0, (el) => el.child(chipGroup(t, { label: "category", chips: [kv(fail.by_category, () => c.alert)] })))
                    .when(Object.keys(fail.by_stage ?? {}).length > 0, (el) => el.child(chipGroup(t, { label: "stage", chips: [kv(fail.by_stage, () => c.alert)] })))
                    .when(failRows.length > 0, (el) =>
                      el.child(
                        v_flex().gap(2).children(
                          failRows.map((r) =>
                            h_flex()
                              .gap(8)
                              .child(div().flex_none().text_size(11).text_color(c.alert).child("✗"))
                              .child(div().flex_1().min_w(0).text_size(11).text_color(t.muted).truncate().child(typeof r === "string" ? r : `${r.lane_id ?? ""} · ${words(r.category ?? r.failure_category ?? "")} · ${r.stage ?? ""}`)),
                          ),
                        ),
                      ),
                    ),
                }),
              )
              .child(
                card(t, {
                  title: "Lanes by status",
                  accent: t.accent,
                  body: v_flex()
                    .gap(8)
                    .child(chipGroup(t, { label: "status", chips: [kv(sum.by_status, (key) => statusMeta(key, c, t).tone)] }))
                    .child(chipGroup(t, { label: "delivery", chips: [kv(sum.by_delivery_mode)] })),
                }),
              ),
          ),
      )
      .child(
        card(t, {
          title: "Tokens by model",
          accent: t.accent,
          right: cardRight(t, `${num(s.tokens?.unobserved_total)} unobserved sessions`),
          body: models.length
            ? v_flex()
                .gap(4)
                .child(
                  tableHeader(t, [
                    { label: "Scope", w: 80 },
                    { label: "Model", w: 220 },
                    { label: "Runtime", w: 46 },
                    { label: "Share", flex: true },
                    { label: "Tokens", w: 60, right: true },
                    { label: "Observed", w: 70, right: true },
                    { label: "Cost", w: 54, right: true },
                  ]),
                )
                .children(
                  models.slice(0, 12).map((m, i) =>
                    rowShell(t, { id: `tok-${i}`, compact: true })
                      .child(div().w(80).flex_none().text_size(10).text_color(t.dim).truncate().child(words(m.scope)))
                      .child(div().w(220).flex_none().text_size(11).truncate().child(m.model ?? "?"))
                      .child(div().w(46).flex_none().text_size(10).text_color(t.dim).truncate().child(m.runtime ?? ""))
                      .child(div().flex_1().min_w(40).child(meter(t, num(m.total_tokens), tokMax, [c.violet, c.info, c.teal, c.ok][i % 4], { height: 6 })))
                      .child(div().w(60).flex_none().text_size(11).text_right().child(fmtTokens(m.total_tokens)))
                      .child(div().w(70).flex_none().text_size(10).text_color(t.dim).text_right().child(`${num(m.observed_sessions)}/${num(m.observed_sessions) + num(m.unobserved_sessions)} obs`))
                      .child(div().w(54).flex_none().text_size(10).text_color(t.muted).text_right().child(fmtCost(m.cost_usd) || "—")),
                  ),
                )
            : emptyState(t, "No token data", "run factory-ctl stats --sync-tokens to import usage"),
        }),
      )
      .child(this.modelPerfCard(t, c, s))
      .child(this.permissionsStatsCard(t, c, s.permissions));
  }

  modelPerfCard(t, c, s) {
    const laneModels = Array.isArray(s?.model_breakdown)
      ? s.model_breakdown
      : Array.isArray(s?.breakdowns?.model)
        ? s.breakdowns.model
        : [];
    const roleModels = Object.entries(s?.agent_tasks?.by_role_model ?? {}).map(([key, v]) => ({ key, ...(v ?? {}) }));
    roleModels.sort((a, b) => num(b.total) - num(a.total));
    const maxLanes = Math.max(1, ...laneModels.map((m) => num(m.total_lanes)));
    const maxTasks = Math.max(1, ...roleModels.map((m) => num(m.total)));
    return card(t, {
      title: "Model performance (retries & time)",
      accent: c.info,
      right: cardRight(t, `${laneModels.length} lane models · ${roleModels.length} role:model groups`),
      body:
        laneModels.length || roleModels.length
          ? v_flex()
              .gap(10)
              .when(laneModels.length > 0, (el) =>
                el.child(
                  v_flex()
                    .gap(4)
                    .child(
                      tableHeader(t, [
                        { label: "Builder model", w: 230 },
                        { label: "Lanes", w: 50, right: true },
                        { label: "Share", flex: true },
                        { label: "1st-pass", w: 62, right: true },
                        { label: "Avg retries", w: 72, right: true },
                        { label: "Lead med", w: 68, right: true },
                      ]),
                    )
                    .children(
                      laneModels.slice(0, 12).map((m, i) =>
                        rowShell(t, { id: `mperf-${i}`, compact: true })
                          .child(div().w(230).flex_none().text_size(11).truncate().child(m.key ?? "?"))
                          .child(div().w(50).flex_none().text_size(11).text_right().child(String(num(m.total_lanes))))
                          .child(div().flex_1().min_w(40).child(meter(t, num(m.total_lanes), maxLanes, [c.info, c.teal, c.violet, c.ok][i % 4], { height: 6 })))
                          .child(div().w(62).flex_none().text_size(11).text_right().child(m.first_pass_rate == null ? "—" : pct(m.first_pass_rate)))
                          .child(div().w(72).flex_none().text_size(11).text_right().text_color(num(m.avg_repair_rounds) > 0.2 ? c.warn : t.fg).child(m.avg_repair_rounds == null ? "—" : Number(m.avg_repair_rounds).toFixed(2)))
                          .child(div().w(68).flex_none().text_size(11).text_right().text_color(t.muted).child(fmtDur(m.median_lead_time_seconds))),
                      ),
                    ),
                ),
              )
              .when(roleModels.length > 0, (el) =>
                el.child(
                  v_flex()
                    .gap(4)
                    .child(
                      tableHeader(t, [
                        { label: "Role : Model", w: 280 },
                        { label: "Tasks", w: 50, right: true },
                        { label: "Share", flex: true },
                        { label: "Done%", w: 62, right: true },
                        { label: "Blocked", w: 62, right: true },
                        { label: "Med dur", w: 68, right: true },
                      ]),
                    )
                    .children(
                      roleModels.slice(0, 12).map((m, i) =>
                        rowShell(t, { id: `mtask-${i}`, compact: true })
                          .child(div().w(280).flex_none().text_size(11).truncate().child(m.key ?? "?"))
                          .child(div().w(50).flex_none().text_size(11).text_right().child(String(num(m.total))))
                          .child(div().flex_1().min_w(40).child(meter(t, num(m.total), maxTasks, [c.teal, c.info, c.violet, c.ok][i % 4], { height: 6 })))
                          .child(div().w(62).flex_none().text_size(11).text_right().child(m.completion_rate == null ? "—" : pct(m.completion_rate)))
                          .child(div().w(62).flex_none().text_size(11).text_right().text_color(num(m.blocked) > 0 ? c.warn : t.dim).child(String(num(m.blocked))))
                          .child(div().w(68).flex_none().text_size(11).text_right().text_color(t.muted).child(fmtDur(m.median_duration_seconds))),
                      ),
                    ),
                ),
              )
          : emptyState(t, "No per-model timing data", "complete lanes to compare retries and duration"),
    });
  }

  permissionsStatsCard(t, c, perms) {
    const p = perms ?? {};
    const total = num(p.total_requests);
    const openN = num(p.open_count);
    const out = p.by_outcome ?? {};
    const waits = p.wait_seconds ?? {};
    const top = Array.isArray(p.top_patterns) ? p.top_patterns : [];
    const cands = Array.isArray(p.candidate_rules) ? p.candidate_rules : [];
    return card(t, {
      title: "Permission requests & allowlist candidates",
      accent: openN > 0 ? c.perm : c.teal,
      right: cardRight(t, `${total} total · ${num(out.approved)} appr · ${num(out.denied) + num(out.cancelled)} denied · wait ${fmtDur(waits.total)}`),
      body: total === 0
        ? emptyState(t, "No permission prompts recorded yet", "interactive prompts across lanes, CEO, and proactive are logged automatically")
        : v_flex()
            .gap(10)
            .child(
              h_flex()
                .flex_wrap()
                .gap(8)
                .child(pill(`open ${openN}`, openN ? c.perm : t.dim))
                .child(pill(`approved ${num(out.approved)}`, num(out.approved) ? c.ok : t.dim))
                .child(pill(`denied/cancel ${num(out.denied) + num(out.cancelled)}`, num(out.denied) + num(out.cancelled) ? c.alert : t.dim))
                .child(pill(`median wait ${fmtDur(waits.median)}`, t.muted)),
            )
            .when(top.length > 0, (el) =>
              el.child(
                v_flex()
                  .gap(3)
                  .child(
                    tableHeader(t, [
                      { label: "Count", w: 46, right: true },
                      { label: "Pattern", flex: true },
                      { label: "Roles", w: 110 },
                      { label: "Repo", w: 110 },
                      { label: "Appr/Deny", w: 72, right: true },
                      { label: "Wait", w: 56, right: true },
                    ]),
                  )
                  .children(
                    top.slice(0, 10).map((row, idx) =>
                      rowShell(t, { id: `perm-pat-${idx}`, compact: true })
                        .child(div().w(46).flex_none().text_size(11).font_semibold().text_color(c.perm).text_right().child(`${num(row.count)}x`))
                        .child(div().flex_1().min_w(0).text_size(11).truncate().child(row.pattern || "?"))
                        .child(div().w(110).flex_none().text_size(10).text_color(t.muted).truncate().child((row.roles ?? []).join(",")))
                        .child(div().w(110).flex_none().text_size(10).text_color(t.dim).truncate().child(row.repo || "(hq)"))
                        .child(div().w(72).flex_none().text_size(10).text_color(t.muted).text_right().child(`${num(row.approved)}/${num(row.denied) + num(row.cancelled)}`))
                        .child(div().w(56).flex_none().text_size(10).text_color(t.dim).text_right().child(fmtDur(row.total_wait_s))),
                    ),
                  ),
              ),
            )
            .when(cands.length > 0, (el) =>
              el.child(
                v_flex()
                  .gap(4)
                  .pt(4)
                  .border_t(1)
                  .border_color(t.border)
                  .child(div().text_size(11).font_semibold().text_color(c.ok).child("Propose-only permissions.json allowlist candidates"))
                  .children(
                    cands.slice(0, 8).map((cand, idx) =>
                      h_flex()
                        .id(`perm-cand-${idx}`)
                        .gap(8)
                        .items_center()
                        .child(pill(cand.target_section || "lane.allow", c.teal, { size: 10 }))
                        .child(div().text_size(11).font_semibold().text_color(t.foreground).child(cand.rule || ""))
                        .child(div().flex_1().min_w(0).text_size(10).text_color(t.dim).truncate().child(cand.rationale || "")),
                    ),
                  ),
              ),
            ),
    });
  }

  laneRow(t, c, l, { compact = false } = {}) {
    const key = `lanes:${l.lane_id}`;
    const open = !compact && this.expanded.has(key);
    const nowSec = Date.now() / 1000;
    const meta = laneStatusMeta(l, c, nowSec);
    const tone = meta.color;
    const attention = meta.bucket === "attention";
    const prog = l.progress && !l.progress.is_done ? l.progress : null;
    const space = this.laneSpace(l);
    const lp = this.lanePanes(l);
    const elapsed = fmtDur((l.completed_at ?? nowSec) - num(l.created_at));
    const createdAgo = fmtAgo(l.created_at);
    const createdSuffix = createdAgo ? ` · ${createdAgo}` : "";
    const decisionText = l.decision ? `${l.decision.label}${fmtAgo(l.decision.decided_at) ? ` ${fmtAgo(l.decision.decided_at)} ago` : ""}${l.decision.decision ? ` · ${l.decision.decision}` : ""}` : "";
    const progText = prog ? `${prog.count_label || ""} ${prog.current_target || prog.phase || ""}`.trim() : "";
    const isPerm = meta.code === "permission";
    const canDecide = !compact && !isPerm && (meta.code === "needs_user" || meta.code === "needs_intake" || meta.code === "blocked");
    const row = rowShell(t, {
      id: `lane-${l.lane_id}-${compact ? "c" : "f"}`,
      tone,
      open,
      compact,
      tint: attention || Boolean(l.attention),
      onClick: (_e, cx) => {
        if (compact) {
          this.setTab("lanes");
          this.expanded.add(key);
        } else this.toggle(key);
        cx.notify();
      },
    })
      .child(
        v_flex()
          .w(compact ? 132 : 144)
          .flex_none()
          .min_w(0)
          .child(div().font_semibold().truncate().tooltip(String(l.lane_id ?? "")).child(l.lane_id))
          .child(div().text_size(10).text_color(t.dim).truncate().child(compact ? l.repo_name : `${l.repo_name} · ${l.branch}`)),
      )
      .child(v_flex().w(70).flex_none().gap(3).child(stageTrack(t, c, l.stage)).child(div().text_size(10).text_color(t.muted).child(STAGE_SHORT[l.stage] ?? l.stage)))
      .child(div().w(106).flex_none().child(pill(`${meta.icon} ${meta.label}`, tone)))
      .child(
        h_flex()
          .w(34)
          .flex_none()
          .gap(3)
          .children(
            lp.map((pn) =>
              dot(paneTone(pn.status, c), 7)
                .tooltip(`${pn.role}: ${pn.status}`)
                .when(pn.status === "working", (el) => el.loop("opacity", { from: 0.35, to: 1, period: 1100 })),
            ),
          ),
      )
      .child(
        v_flex()
          .flex_1()
          .min_w(0)
          .gap(3)
          .when(Boolean(l.decision), (el) =>
            el.child(
              div()
                .text_size(11)
                .text_color(l.decision.state === "queued" ? c.warn : l.decision.state === "in_work" ? c.info : c.ok)
                .truncate()
                .tooltip(decisionText)
                .child(decisionText),
            ),
          )
          .when(Boolean(prog), (el) =>
            el
              .child(div().text_size(11).text_color(t.muted).truncate().tooltip(progText).child(progText))
              .when(prog.total !== null && prog.total !== undefined && num(prog.total) > 0, (el2) => el2.child(meter(t, num(prog.completed), num(prog.total), prog.is_failed ? c.alert : c.info, { height: 4 }))),
          )
          .when(!prog && Boolean(l.blocker_summary), (el) => el.child(div().text_size(11).text_color(attention ? c.alert : c.warn).truncate().tooltip(String(l.blocker_summary)).child(l.blocker_summary)))
          .when(!prog && !l.blocker_summary && !compact && [l.delivery_mode, l.delivery_style, l.builder_model].some(Boolean), (el) => el.child(div().text_size(11).text_color(t.dim).truncate().child([l.delivery_mode, l.delivery_style, l.builder_model].filter(Boolean).join(" · ")))),
      )
      .child(div().w(compact ? 80 : 96).flex_none().text_size(10).text_color(t.dim).text_right().whitespace_nowrap().child(compact ? `R${num(l.repair_rounds)} · ${elapsed}` : `R${num(l.repair_rounds)} · ${elapsed}${createdSuffix}`))
      .when(!compact, (el) =>
        el.child(
          h_flex()
            .w(LANE_ACT_W)
            .flex_none()
            .gap(4)
            .justify_end()
            .when(!compact && isPerm, (el2) =>
              el2.child(
                this.button(t, `perm-lane-${l.lane_id}`, "Focus pane", {
                  tone: c.perm,
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    const hit = this.permissionBlocks().find((pb) => pb.lane_id === l.lane_id);
                    if (hit) this.focusPermissionBlock(hit);
                    else if (space?.id) run("space.select", { id: space.id });
                  },
                }),
              ),
            )
            .when(canDecide, (el2) =>
              el2.child(
                this.button(t, `decide-lane-${l.lane_id}`, "Decide", {
                  tone: c.violet,
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    this.openDecisionFor(l.lane_id, cx);
                  },
                }),
              ),
            )
            .when(Boolean(space), (el2) =>
              el2.child(
                this.button(t, `open-${l.lane_id}`, "Open", {
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    run("space.select", { id: space.id });
                  },
                }),
              ),
            ),
        ),
      );
    if (!open) return row;
    const facts = [
      ["raw status", `${l.status} (${meta.label})`],
      ["issue", l.issue_id],
      ["worktree", l.worktree_path],
      ["base", `${l.base_branch} @ ${String(l.base_sha ?? "").slice(0, 8)}`],
      ["candidate", l.last_candidate_sha ? String(l.last_candidate_sha).slice(0, 12) : "—"],
      ["model", l.builder_model],
      ["delivery", `${l.delivery_mode} / ${l.delivery_style}`],
      ["pipeline", l.pipeline_version ?? "—"],
      ["escalations", `ceo ${num(l.ceo_wakes)} · human ${num(l.human_escalations)} · jev overrides ${num(l.jev_overrides)}`],
      ["first pass", l.first_pass_accept === null || l.first_pass_accept === undefined ? "—" : l.first_pass_accept ? "yes" : "no"],
      ["updated", ago(fmtAgo(l.updated_at))],
    ];
    if (l.decision) facts.push(["decision", `${l.decision.label} · via ${l.decision.via} · ${l.decision.option ? `Opt ${l.decision.option} · ` : ""}${l.decision.decision || l.decision.decision_id}`]);
    const findings = Object.entries(l.finding_counts ?? {});
    return v_flex()
      .gap(0)
      .child(row)
      .child(
        detailPanel(t, attention ? tone : null)
          .child(factGrid(t, facts, { labelW: 90 }))
          .when(findings.length > 0, (el) => el.child(chipGroup(t, { label: "findings", chips: findings.map(([fk, v]) => pill(`${fk} ×${v}`, c.warn, { size: 10 })) })))
          .when(Boolean(l.blocker_summary), (el) => el.child(div().text_size(11).text_color(attention ? c.alert : c.warn).child(l.blocker_summary)))
          .when(Array.isArray(l.progress?.items) && l.progress.items.length > 0, (el) =>
            el.child(v_flex().gap(2).children(l.progress.items.slice(0, 12).map((it) => h_flex().gap(6).items_center().child(dot(evalTone(it.status, c), 6)).child(div().text_size(11).text_color(t.muted).truncate().child(`${it.name ?? it.target ?? it.id ?? ""} ${it.status ?? ""}`))))),
          )
          .child(
            h_flex()
              .gap(6)
              .pt(2)
              .child(this.button(t, `ack-lane-${l.lane_id}`, "Ack alerts", { tone: c.warn, confirm: true, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`ack-lane-${l.lane_id}`, `Ack ${l.lane_id}`, this.ackLaneArgs(l), cx); } }))
              .when(l.stage === "closeout" || l.status === "DONE", (el) =>
                el.child(this.button(t, `approve-${l.lane_id}`, "Approve done", { tone: c.ok, confirm: true, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`approve-${l.lane_id}`, `Approve ${l.lane_id}`, this.machineActionArgs(l.lane_id, l.machine, (id) => ["approve-done", id]), cx); } })),
              ),
          ),
      );
  }

  laneTable(t, c, lanes) {
    return v_flex()
      .gap(2)
      .child(tableHeader(t, LANE_COLS))
      .children(lanes.map((l) => this.laneRow(t, c, l)));
  }

  lanesView(t, c) {
    const lanes = this.data.lanes ?? [];
    const nowSec = Date.now() / 1000;
    const summary = summarizeLanes(lanes, c, nowSec);
    const maxLanes = num(this.data.max_lanes, 6);
    const repos = [...new Set(lanes.map((l) => l.repo_name).filter(Boolean))].sort();
    const shown = sortAndFilterLanes(lanes, { filter: this.lanesFilter, sort: this.lanesSort, repo: this.lanesRepo, c, nowSec });
    const gates = Object.entries(this.data.gates ?? {});
    const lock = this.data.wiki_lock;
    const wq = this.data.wiki_queue;
    const wqPending = Number(wq?.pending ?? 0) + Number(wq?.pending_relay ?? 0);
    const wqFailed = Number(wq?.failed ?? 0);
    const fleet = this.data.fleet ?? [];
    const occ = summary.stage_occupancy;
    const closedCount = Math.max(0, summary.done - summary.ready);
    const lockHolder = lock?.holder ?? lock?.owner ?? lock?.held;
    const filterCounts = {
      active: summary.active + summary.held,
      attention: summary.attention,
      running: summary.working + summary.idle,
      done: summary.done,
      all: summary.total,
    };
    const sortLabels = { urgency: "urgency", updated: "updated", created: "created", stage: "stage", elapsed: "elapsed", lane: "lane" };
    const wikiChips = [
      lockHolder ? pill(`wiki lock: ${lock.holder ?? lock.owner ?? "held"}`, c.warn) : null,
      wqPending > 0 ? pill(`wiki queue: ${wqPending} pending`, c.warn) : null,
      wqFailed > 0 ? pill(`wiki queue: ${wqFailed} failed`, c.alert) : null,
    ].filter(Boolean);
    const filterTitle = { active: "Active lanes", attention: "Lanes needing attention", running: "Running lanes", done: "Finished lanes", all: "All lanes" }[this.lanesFilter] ?? "Lanes";
    return v_flex()
      .gap(12)
      .child(
        pageHeader(t, {
          title: "Lanes",
          tone: summary.attention ? c.alert : summary.waiting || summary.held ? c.warn : summary.active ? c.info : t.dim,
          summary: [
            [`${summary.active}/${maxLanes} active`, summary.active >= maxLanes ? c.warn : c.info],
            summary.attention ? [`▲ ${summary.attention} attention`, c.alert] : null,
            summary.held ? [`⏸ ${summary.held} held`, c.warn] : null,
            summary.waiting ? [`◌ ${summary.waiting} waiting`, c.warn] : null,
            summary.working ? [`● ${summary.working} working`, c.info] : null,
            summary.idle ? [`◌ ${summary.idle} idle`, null] : null,
            summary.ready ? [`✓ ${summary.ready} ready`, c.ok] : null,
            closedCount ? `${closedCount} done` : null,
          ],
        }),
      )
      .child(
        toolbar(t, [
          { label: "filter", key: "f", chips: LANE_FILTERS.map((f) => this.chip(t, `lanes-filter-${f}`, `${f} ${filterCounts[f] ?? 0}`, this.lanesFilter === f, () => (this.lanesFilter = f), f === "attention" ? c.alert : undefined)) },
          { label: "sort", key: "s", chips: LANE_SORTS.map((s) => this.chip(t, `lanes-sort-${s}`, sortLabels[s] ?? s, this.lanesSort === s, () => (this.lanesSort = s))) },
          repos.length > 1
            ? {
                label: "repo",
                chips: [this.chip(t, "lanes-repo-all", "all", !this.lanesRepo, () => (this.lanesRepo = null)), ...repos.map((r) => this.chip(t, `lanes-repo-${r}`, r, this.lanesRepo === r, () => (this.lanesRepo = r)))],
              }
            : null,
        ]),
      )
      .child(
        toolbar(t, [
          { label: "stages", chips: STAGES.map((st) => pill(`${STAGE_SHORT[st] ?? st} ${occ[st] ?? 0}`, (occ[st] ?? 0) > 0 ? c.info : t.dim, { size: 10 })) },
          wikiChips.length ? { label: "wiki", chips: wikiChips } : null,
          gates.length ? { label: "gates", chips: gates.map(([g, on]) => pill(`${on ? "✓" : "·"} ${words(g)}`, on ? c.ok : t.dim, { size: 10 })) } : null,
          fleet.length ? { label: "fleet", chips: fleet.map((h) => pill(`${h.machine || h.host_name || "?"}:${num(h.active_lanes)}L${num(h.held_lanes) > 0 ? ` ⏸${num(h.held_lanes)}` : ""}`, h.ok ? c.ok : c.warn, { size: 10 })) } : null,
        ]),
      )
      .child(
        card(t, {
          title: `${filterTitle}${this.lanesRepo ? ` · ${this.lanesRepo}` : ""}`,
          accent: this.lanesFilter === "attention" ? c.alert : t.accent,
          right: cardRight(t, `${shown.length} of ${summary.total} · sorted by ${this.lanesSort}`),
          body: shown.length
            ? this.laneTable(t, c, shown)
            : lanes.length === 0
              ? emptyState(t, "No lanes recorded", "the CEO pane spawns new work")
              : emptyState(t, `No lanes match filter "${this.lanesFilter}"`, "press f to cycle filters — all shows history"),
        }),
      );
  }

  graphsView(t, c) {
    const s = this.data.stats;
    const ts = s?.timeseries ?? {};
    const thr = ts.throughput ?? [];
    const tok = ts.tokens_over_time ?? [];
    const stages = Object.entries(s?.stages ?? {});
    const stageTotal = Math.max(1, ...stages.map(([, v]) => num(v.total_seconds)));
    const lanesTotal = thr.reduce((a, b) => a + num(b.total), 0);
    const failedTotal = thr.reduce((a, b) => a + num(b.failed_blocked), 0);
    const tokTotal = tok.reduce((a, b) => a + num(b.total_tokens), 0);
    const header = pageHeader(t, {
      title: "Graphs",
      tone: t.accent,
      summary: [
        `window ${this.since}`,
        s ? `${lanesTotal} lanes` : null,
        failedTotal ? [`✗ ${failedTotal} failed/blocked`, c.alert] : null,
        s ? `${fmtTokens(tokTotal)} tokens` : null,
        s && ts.granularity ? `per ${ts.granularity}` : null,
      ],
    });
    const bar = toolbar(t, [{ label: "window", chips: this.sinceChips(t, "graphs-since") }]);
    if (!s) {
      return v_flex()
        .gap(12)
        .child(header)
        .child(bar)
        .child(card(t, { title: "Factory graphs", accent: t.dim, body: emptyState(t, this.loading ? "Loading stats…" : "Stats unavailable", this.loading ? "computing time series" : "press r to refresh or pick another window") }));
    }
    const stageColors = [c.info, c.teal, c.warn, c.violet, c.ok, c.alert];
    return v_flex()
      .gap(14)
      .child(header)
      .child(bar)
      .child(
        card(t, {
          title: `Throughput per ${ts.granularity ?? "bucket"}`,
          accent: t.accent,
          right: legend(t, [["completed", c.ok], ["failed/blocked", c.alert], ["active", c.info]]),
          body: thr.length
            ? v_flex()
                .gap(6)
                .child(columns(t, thr, [
                  { key: "completed", label: "completed", color: c.ok },
                  { key: "failed_blocked", label: "failed", color: c.alert },
                  { key: "active", label: "active", color: c.info },
                ]))
                .child(div().text_size(11).text_color(t.dim).child(`${lanesTotal} lanes in window`))
            : emptyState(t, "No throughput data", "widen the window above"),
        }),
      )
      .child(
        card(t, {
          title: "Tokens over time",
          accent: t.accent,
          right: cardRight(t, `${fmtTokens(tokTotal)} total`),
          body: tok.length ? columns(t, tok, [{ key: "total_tokens", label: "tokens", color: c.violet, fmt: fmtTokens }]) : emptyState(t, "No token data", "run factory-ctl graphs --sync-tokens to import usage"),
        }),
      )
      .child(
        card(t, {
          title: "Where time goes (total per stage)",
          accent: t.accent,
          body: stages.length
            ? v_flex()
                .gap(10)
                .child(stacked(t, stages.map(([, v], i) => ({ value: num(v.total_seconds), color: stageColors[i % stageColors.length] })), { height: 14 }))
                .child(
                  v_flex()
                    .gap(4)
                    .child(
                      tableHeader(t, [
                        { label: "", w: 8 },
                        { label: "Stage", w: 90 },
                        { label: "Share", flex: true },
                        { label: "Total", w: 80, right: true },
                        { label: "Visits", w: 70, right: true },
                      ]),
                    )
                    .children(
                      stages.map(([name, v], i) =>
                        rowShell(t, { id: `graph-stage-${name}`, compact: true })
                          .child(dot(stageColors[i % stageColors.length], 8))
                          .child(div().w(90).flex_none().truncate().child(name))
                          .child(div().flex_1().min_w(0).child(meter(t, num(v.total_seconds), stageTotal, stageColors[i % stageColors.length], { height: 8 })))
                          .child(div().w(80).flex_none().text_size(11).text_right().child(fmtDur(v.total_seconds)))
                          .child(div().w(70).flex_none().text_size(10).text_color(t.dim).text_right().child(`${num(v.visits)}`)),
                      ),
                    ),
                )
            : emptyState(t, "No stage data", "widen the window above"),
        }),
      );
  }

  releaseRow(t, c, r, { compact = false } = {}) {
    const key = `releases:${r.release_id}`;
    const open = !compact && this.expanded.has(key);
    const tone = releaseTone(r.status, c);
    const label = r.tag || String(r.commit_sha ?? "").slice(0, 8);
    const settled = RELEASE_SETTLED.has(r.status);
    const failed = RELEASE_FAILED.has(r.status);
    const awaiting = r.status === "await_deploy_approval";
    const ciTone = r.ci_state === "success" ? c.ok : r.ci_state === "failure" ? c.alert : c.info;
    const row = rowShell(t, {
      id: `rel-${r.release_id}-${compact ? "c" : "f"}`,
      tone,
      open,
      compact,
      tint: failed || awaiting,
      onClick: (_e, cx) => {
        if (compact) {
          this.setTab("releases");
          this.expanded.add(key);
        } else this.toggle(key);
        cx.notify();
      },
    })
      .child(
        v_flex()
          .w(compact ? 120 : 140)
          .flex_none()
          .min_w(0)
          .child(div().font_semibold().truncate().tooltip(String(r.repo_name ?? "")).child(r.repo_name))
          .child(div().text_size(10).text_color(t.dim).truncate().child(`${label}${r.issue_id ? ` · ${r.issue_id}` : ""}`)),
      )
      .child(div().w(134).flex_none().tooltip(words(r.status)).child(statusPill(t, c, r.status, { tone, size: 10 })))
      .when(!compact, (el) => el.child(div().w(76).flex_none().child(pill(`ci ${r.ci_state ?? "?"}`, ciTone, { size: 10 }))))
      .when(!compact, (el) =>
        el.child(
          h_flex()
            .w(60)
            .flex_none()
            .gap(3)
            .children((r.stages ?? []).map((_st, i) => div().w(10).h(6).rounded(3).bg(i < num(r.current_stage_idx) ? c.ok : i === num(r.current_stage_idx) && !settled ? c.info : t.hover))),
        ),
      )
      .child(
        div()
          .flex_1()
          .min_w(0)
          .text_size(11)
          .text_color(failed ? c.alert : t.muted)
          .truncate()
          .when(Boolean(r.error_summary || r.rollout_detail), (el) => el.tooltip(String(r.error_summary || r.rollout_detail)))
          .child(r.error_summary || r.rollout_detail || ""),
      )
      .child(ageCell(t, fmtAgo(r.updated_at || r.created_at), 48))
      .when(!compact, (el) =>
        el.child(
          h_flex()
            .w(RELEASE_ACT_W)
            .flex_none()
            .gap(4)
            .justify_end()
            .when(awaiting, (el2) =>
              el2
                .child(this.button(t, `deploy-${r.release_id}`, "Deploy", { tone: c.ok, confirm: true, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`deploy-${r.release_id}`, `Deploy ${label}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "deploy", id]), cx); } }))
                .child(this.button(t, `skip-${r.release_id}`, "Skip", { tone: t.muted, confirm: true, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`skip-${r.release_id}`, `Skip ${label}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "skip", id]), cx); } })),
            )
            .when(failed, (el2) =>
              el2
                .child(this.button(t, `recheck-${r.release_id}`, "Recheck", { tone: c.warn, confirm: true, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`recheck-${r.release_id}`, `Recheck ${label}`, this.machineActionArgs(r.release_id, r.machine, (id) => ["release", "recheck", id, "--tick"]), cx); } }))
                .child(this.button(t, `fix-${r.release_id}`, "Fix", { tone: c.violet, onClick: (_e, cx) => { cx.stop_propagation(); this.action(`fix-${r.release_id}`, `Fix ${r.repo_name}`, this.hqActionArgs(["release", "fix", r.release_id, "--target", "auto", "--no-focus", "--json"]), cx); } })),
            ),
        ),
      );
    if (!open) return row;
    const checks = Object.entries(r.ci_checks ?? {});
    const checkTone = (v) => (v === "success" ? c.ok : v === "failure" || v === "error" ? c.alert : c.info);
    return v_flex()
      .child(row)
      .child(
        detailPanel(t, failed ? c.alert : null)
          .child(
            factGrid(
              t,
              [
                ["repo", r.repo_slug ?? r.repo_root],
                ["commit", `${r.base_branch} @ ${String(r.commit_sha ?? "").slice(0, 12)}`],
                ["deploy mode", r.deploy_mode],
                ["PR", r.pr_url],
                ["kube PR", r.kube_pr_url],
                ["error", r.error_summary],
                ["rollout", r.rollout_detail],
                ["rollback", r.rollback_cmd],
              ],
              { labelW: 90 },
            ),
          )
          .when(checks.length > 0, (el) => el.child(chipGroup(t, { label: "checks", chips: checks.map(([k, v]) => pill(`${k}: ${v}`, checkTone(v), { size: 10 })) })))
          .when((r.failed_checks ?? []).length > 0, (el) => el.child(chipGroup(t, { label: "failed", chips: r.failed_checks.map((k) => pill(`✗ ${k}`, c.alert, { size: 10 })) })))
          .when((r.risk_flags ?? []).length > 0, (el) => el.child(chipGroup(t, { label: "risk", chips: r.risk_flags.map((k) => pill(`◌ ${k}`, c.warn, { size: 10 })) })))
          .when((r.stages ?? []).length > 0, (el) =>
            el.child(
              v_flex().gap(3).children(
                r.stages.map((st, i) => {
                  const done = i < num(r.current_stage_idx);
                  const cur = i === num(r.current_stage_idx) && !settled;
                  const stTone = done ? c.ok : cur ? c.info : t.dim;
                  return h_flex()
                    .gap(8)
                    .items_center()
                    .child(div().w(12).flex_none().text_size(11).text_color(stTone).child(done ? "✓" : cur ? "●" : "·"))
                    .child(div().w(200).flex_none().text_size(11).truncate().child(st.name ?? `stage ${i + 1}`))
                    .child(div().flex_1().min_w(0).text_size(10).text_color(t.dim).truncate().child(`${st.cluster ?? ""} ${st.namespace ?? ""} ${(st.images ?? []).join(", ")}${st.hold ? " · hold" : st.auto_deploy ? " · auto" : ""}`));
                }),
              ),
            ),
          ),
      );
  }

  releasesView(t, c) {
    const rels = this.data.releases ?? [];
    const active = rels.filter((r) => !RELEASE_SETTLED.has(r.status));
    const shown = this.releasesAll ? rels : active;
    const byStatus = {};
    for (const r of rels) byStatus[r.status] = (byStatus[r.status] ?? 0) + 1;
    const failedN = rels.filter((r) => RELEASE_FAILED.has(r.status)).length;
    const awaitN = rels.filter((r) => r.status === "await_deploy_approval").length;
    const deployedN = num(byStatus.deployed);
    return v_flex()
      .gap(12)
      .child(
        pageHeader(t, {
          title: "Releases",
          tone: failedN ? c.alert : awaitN ? c.warn : active.length ? c.info : t.dim,
          summary: [
            `${active.length} in flight`,
            failedN ? [`✗ ${failedN} failed`, c.alert] : null,
            awaitN ? [`◌ ${awaitN} awaiting approval`, c.warn] : null,
            deployedN ? [`✓ ${deployedN} deployed`, c.ok] : null,
            `${rels.length} tracked`,
          ],
          right: [
            this.button(t, "hq-open-deployments", "Deployments", {
              tone: c.teal,
              onClick: () => run("mod.open", { name: "factory-deployments" }),
            }),
          ],
        }),
      )
      .child(
        toolbar(t, [
          {
            label: "show",
            chips: [
              this.chip(t, "rel-active", `in flight ${active.length}`, !this.releasesAll, () => (this.releasesAll = false)),
              this.chip(t, "rel-all", `all ${rels.length}`, this.releasesAll, () => (this.releasesAll = true)),
            ],
          },
          Object.keys(byStatus).length ? { label: "status", chips: Object.entries(byStatus).map(([s, n]) => statusPill(t, c, s, { label: `${words(s)} ${n}`, tone: releaseTone(s, c), size: 10 })) } : null,
        ]),
      )
      .child(
        card(t, {
          title: this.releasesAll ? "All releases" : "Releases in flight",
          accent: failedN ? c.alert : t.accent,
          right: cardRight(t, `${shown.length}`),
          body: shown.length
            ? v_flex().gap(2).child(tableHeader(t, RELEASE_COLS)).children(shown.map((r) => this.releaseRow(t, c, r)))
            : this.releasesAll
              ? emptyState(t, "No releases tracked", "merged lanes with deploy targets appear here")
              : emptyState(t, "No releases in flight", rels.length ? "click all to see release history" : "merged lanes with deploy targets appear here"),
        }),
      );
  }

  skillsView(t, c) {
    const s = this.data.skills;
    const bar = toolbar(t, [
      { label: "window", chips: this.sinceChips(t, "skills-since") },
      s && Object.keys(s.sources_summary ?? {}).length
        ? {
            label: "sources",
            chips: Object.entries(s.sources_summary ?? {}).map(([k, v]) => pill(`${k}: ${num(v.attempts)} att · ${num(v.observations)} obs · ${num(v.evaluations)} eval`, k === "live" ? c.info : t.muted, { size: 10 })),
          }
        : null,
    ]);
    if (!s) {
      return v_flex()
        .gap(12)
        .child(pageHeader(t, { title: "Skills", tone: t.dim, summary: [`window ${this.since}`, "no report"] }))
        .child(bar)
        .child(
          card(t, {
            title: "Skill telemetry",
            accent: t.dim,
            body: this.loading
              ? emptyState(t, "Loading skills report…", "collecting telemetry")
              : emptyState(t, "Skills report unavailable", "opt in via ~/.config/factory/skills.json or FACTORY_SKILL_TELEMETRY=1"),
          }),
        );
    }
    const tot = s.totals ?? {};
    const skills = (s.skills ?? []).slice().sort((a, b) => num(b.observed_loads) + num(b.total_reads) - (num(a.observed_loads) + num(a.total_reads)) || String(a.skill_id).localeCompare(String(b.skill_id)));
    const maxReads = Math.max(1, ...skills.map((k) => num(k.total_reads) + num(k.observed_loads)));
    const rec = (r) => (r === null || r === undefined ? "" : typeof r === "string" ? r : r.action ?? r.summary ?? r.verdict ?? r.reason ?? "");
    const tierDot = (label, tr) => h_flex().gap(3).items_center().child(dot(evalTone(tr?.status, c), 7)).child(div().text_size(9).text_color(t.dim).child(label));
    const failingEvals = skills.filter((k) => [k.tier1, k.tier2, k.tier3].some((tr) => evalTone(tr?.status, c) === c.alert)).length;
    return v_flex()
      .gap(14)
      .child(
        pageHeader(t, {
          title: "Skills",
          tone: failingEvals ? c.alert : t.accent,
          summary: [
            `${skills.length} skills`,
            `${num(tot.distinct_tasks)} tasks`,
            num(tot.retries) ? [`◌ ${num(tot.retries)} retries`, c.warn] : null,
            [`✓ ${num(tot.verified_passes)}/${num(tot.evaluated_tasks)} verified`, c.ok],
            failingEvals ? [`✗ ${failingEvals} failing evals`, c.alert] : null,
          ],
        }),
      )
      .child(bar)
      .child(
        h_flex()
          .flex_wrap()
          .gap(8)
          .child(tile(t, "Tasks", num(tot.distinct_tasks), { sub: `${num(tot.distinct_attempts)} attempts` }))
          .child(tile(t, "Retries", num(tot.retries), { tone: tot.retries ? c.warn : undefined }))
          .child(tile(t, "Verified", `${num(tot.verified_passes)}/${num(tot.evaluated_tasks)}`, { tone: c.ok, sub: `${num(tot.unknown_outcomes)} unknown` }))
          .child(tile(t, "Observed", `${num(tot.observed_count)}/${num(tot.observed_count) + num(tot.unobserved_count)}`, { sub: "sessions with telemetry" }))
          .child(tile(t, "Tokens in", fmtTokens(num(tot.input_tokens) + num(tot.cache_read_tokens)), { sub: `${fmtTokens(tot.cache_read_tokens)} cached` }))
          .child(tile(t, "Tokens out", fmtTokens(tot.output_tokens))),
      )
      .child(
        card(t, {
          title: "Skills",
          accent: t.accent,
          right: cardRight(t, `${skills.length} skills · by usage`),
          body: skills.length
            ? v_flex()
                .gap(1)
                .child(
                  tableHeader(t, [
                    { label: "Skill", w: 200 },
                    { label: "Tier", w: 62 },
                    { label: "Usage", w: 120 },
                    { label: "Loads · reads", w: 80, right: true },
                    { label: "Pass", w: 70, right: true },
                    { label: "Coverage", w: 96 },
                    { label: "Evals", w: 110 },
                    { label: "Recommendation", flex: true },
                  ]),
                )
                .children(
                  skills.map((k) => {
                    const key = `skills:${k.skill_id}`;
                    const open = this.expanded.has(key);
                    const use = num(k.total_reads) + num(k.observed_loads);
                    const covTone = k.coverage_status === "observed" ? c.ok : c.warn;
                    const row = rowShell(t, {
                      id: `skill-${k.skill_id}`,
                      tone: covTone,
                      open,
                      compact: true,
                      onClick: (_e, cx) => {
                        this.toggle(key);
                        cx.notify();
                      },
                    })
                      .child(div().w(200).flex_none().truncate().font_medium().child(k.skill_id))
                      .child(div().w(62).flex_none().child(pill(k.skill_tier ?? "?", k.skill_tier === "builtin" ? t.dim : t.muted, { size: 10 })))
                      .child(div().w(120).flex_none().child(meter(t, use, maxReads, c.info, { height: 5 })))
                      .child(div().w(80).flex_none().text_size(10).text_color(t.muted).text_right().child(`${num(k.observed_loads)} · ${num(k.total_reads)}`))
                      .child(div().w(70).flex_none().text_size(10).text_color(t.muted).text_right().child(`${num(k.verified_passes)}/${num(k.evaluated_tasks)}`))
                      .child(div().w(96).flex_none().child(statusPill(t, c, k.coverage_status ?? "unknown", { tone: covTone, size: 10 })))
                      .child(h_flex().w(110).flex_none().gap(8).child(tierDot("T1", k.tier1)).child(tierDot("T2", k.tier2)).child(tierDot("T3", k.tier3)))
                      .child(div().flex_1().min_w(0).text_size(11).text_color(t.dim).truncate().child(clip(rec(k.recommendation), 120)));
                    if (!open) return row;
                    return v_flex()
                      .child(row)
                      .child(
                        detailPanel(t)
                          .child(
                            factGrid(
                              t,
                              [
                                ["revision", k.skill_revision ?? "?"],
                                ["usage", `lanes ${num(k.distinct_lanes)} · tasks ${num(k.distinct_tasks)} · retries ${num(k.retries)}`],
                                ["reads", `repeated ${num(k.repeated_reads)} · denied ${num(k.denied_reads)} · failed ${num(k.failed_reads)} · advertised ${num(k.advertised_count)} · requested ${num(k.requested_count)}`],
                                ["median", `${k.median_elapsed_ms === null || k.median_elapsed_ms === undefined ? "n/a" : fmtDur(num(k.median_elapsed_ms) / 1000)} · ${k.median_tool_calls ?? "n/a"} tool calls · ${fmtTokens(k.median_input_tokens)} in / ${fmtTokens(k.median_output_tokens)} out`],
                                ["tier 1", `${k.tier1?.status ?? "?"} (${(k.tier1?.finding_codes ?? []).join(", ") || "no findings"})`],
                                ["tier 2", k.tier2?.status ?? "?"],
                                ["tier 3", k.tier3?.status ?? "?"],
                              ],
                              { labelW: 80 },
                            ),
                          )
                          .when(Boolean(rec(k.recommendation)), (el2) => el2.child(div().text_size(12).text_color(t.foreground).child(rec(k.recommendation)))),
                      );
                  }),
                )
            : emptyState(t, "No skills observed", "skills appear after lanes load them with telemetry enabled"),
        }),
      );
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
        issue_id: al.issue_id || ln?.issue_id || "",
        repo: al.repo || ln?.repo_name || "",
        source: al.source || "alert",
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
    for (const ln of d.lanes ?? []) {
      const st = String(ln.status ?? "").toUpperCase();
      if ((st !== "NEEDS_USER" && st !== "AWAIT_INTAKE") || covered.has(ln.lane_id)) continue;
      const body = String(ln.blocker_summary ?? "");
      const options = parseDecisionOptions(body);
      const { recommended, recommended_key } = extractRecommendedOption(body, options);
      items.push({
        target: ln.lane_id,
        kind: "lane",
        alert_id: null,
        lane_id: ln.lane_id,
        machine: ln.machine || "",
        issue_id: ln.issue_id || "",
        repo: ln.repo_name || "",
        source: st.toLowerCase(),
        lane_status: ln.status,
        lane_stage: ln.stage,
        title: `${ln.lane_id} (${ln.status})`,
        body,
        options,
        recommended,
        recommended_key,
        created_at: ln.updated_at || ln.created_at || 0,
      });
    }
    items.sort((a, b) => (a.lane_id ? 0 : 1) - (b.lane_id ? 0 : 1) || num(b.created_at) - num(a.created_at));
    return items;
  }

  recentDecisions() {
    const d = this.data;
    return Array.isArray(d?.recent_decisions) ? d.recent_decisions : [];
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

  openDecisionFor(target, cx) {
    this.setTab("decisions");
    if (target) this.decisionTarget = target;
    this.decisionInput?.focus();
    cx.notify();
  }

  openDecisionsCli() {
    const mach = this.machine();
    const argv = mach
      ? ["factory-ctl", "--on", mach, "decide", "--watch"]
      : ["factory-ctl", "decide", "--watch"];
    run("terminal.open", { argv, place: "tab", name: "Factory Decisions CLI" });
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
    const key = `submit-decision-${target}`;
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
            const deliv = parsed?.delivery || "recorded";
            const summary = parsed?.decision || note || `Option ${optionKey}`;
            detail = `${deliv} · ${summary}`;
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

  decisionsView(t, c, cx) {
    const d = this.data;
    const items = this.pendingDecisions();
    const activeItem = this.activeDecisionItem();
    const nowSec = Date.now() / 1000;
    const allLanes = d.lanes ?? [];
    const laneSum = summarizeLanes(allLanes, c, nowSec);
    const heldCount = allLanes.filter((l) => String(l.status ?? "").toUpperCase() === "HELD").length;
    const fleet = this.fleetStrip(t, c);
    const activeLanes = allLanes
      .filter((l) => l.active || String(l.status ?? "").toUpperCase() === "HELD")
      .sort((a, b) => laneStatusMeta(a, c, nowSec).urgency - laneStatusMeta(b, c, nowSec).urgency || num(b.updated_at) - num(a.updated_at));
    const recent = this.recentDecisions();

    const headerTone = items.length ? c.alert : c.ok;

    let composerBody;
    if (!activeItem) {
      composerBody = emptyState(t, "All clear — no pending human decisions", "CEO escalations and NEEDS_USER blockers appear here automatically", { tone: c.ok });
    } else {
      const selOpt = this.selectedDecisionOption(activeItem);
      const linkedLane = activeItem.lane_id ? allLanes.find((l) => l.lane_id === activeItem.lane_id) : null;
      const linkedSpace = linkedLane ? this.laneSpace(linkedLane) : null;
      const linkedAlert = activeItem.alert_id ? (d.alerts ?? []).find((x) => x.alert_id === activeItem.alert_id) : null;
      const bodyLines = String(activeItem.body ?? "")
        .replace(/\\r\\n/g, "\n")
        .replace(/\\n/g, "\n")
        .split("\n")
        .map((ln) => ln.trimEnd())
        .filter((ln, idx, arr) => ln.length > 0 || (idx > 0 && arr[idx - 1].length > 0));
      const busyKey = `submit-decision-${activeItem.alert_id || activeItem.lane_id || activeItem.target}`;
      const isBusy = this.busyAction === busyKey;

      composerBody = v_flex()
        .gap(10)
        .when(items.length > 1, (el) =>
          el.child(
            chipGroup(t, {
              label: "queue",
              chips: items.map((it, idx) => {
                const chosen = it.target === activeItem.target;
                const lbl = `${idx + 1}. ${it.lane_id || it.target}`;
                return this.chip(t, `dec-pick-${idx}`, lbl, chosen, (_e, cx2) => {
                  this.decisionTarget = it.target;
                  cx2.notify();
                }, c.alert);
              }),
            }),
          ),
        )
        .child(
          h_flex()
            .gap(8)
            .items_center()
            .flex_wrap()
            .child(pill(activeItem.release_id || activeItem.alert_id || activeItem.target, String(activeItem.target_agent || "").toLowerCase() === "deploy" ? c.ok : c.alert))
            .child(pill(`→ ${String(activeItem.target_agent || "ceo").toUpperCase()}`, String(activeItem.target_agent || "").toLowerCase() === "deploy" ? c.ok : String(activeItem.target_agent || "").toLowerCase() === "proactive" ? c.teal : c.violet))
            .when(Boolean(activeItem.lane_id), (el) => el.child(pill(activeItem.lane_id, t.muted)))
            .when(Boolean(activeItem.repo), (el) => el.child(pill(activeItem.repo, t.muted)))
            .when(Boolean(activeItem.lane_status), (el) => el.child(statusPill(t, c, activeItem.lane_status, { label: `${activeItem.lane_status}${activeItem.lane_stage ? ` · ${activeItem.lane_stage}` : ""}` })))
            .when(Boolean(activeItem.stage_hold), (el) => el.child(pill("hold", c.warn)))
            .when(Boolean(activeItem.created_at), (el) => el.child(div().text_size(10).text_color(t.dim).child(ago(fmtAgo(activeItem.created_at)))))
            .child(div().flex_1())
            .when(Boolean(linkedSpace), (el) =>
              el.child(
                this.button(t, `dec-open-space-${activeItem.target}`, "Open space", {
                  onClick: () => run("space.select", { id: linkedSpace.id }),
                }),
              ),
            )
            .when(Boolean(activeItem.alert_id), (el) =>
              el.child(
                this.button(t, `dec-ack-${activeItem.alert_id}`, "Ack only", {
                  tone: c.warn,
                  confirm: true,
                  onClick: (_e, cx2) => {
                    this.action(`dec-ack-${activeItem.alert_id}`, "Ack alert", this.ackAlertArgs(linkedAlert, activeItem.alert_id), cx2);
                  },
                }),
              ),
            ),
        )
        .child(div().text_size(13).font_semibold().text_color(t.foreground).child(activeItem.title || activeItem.target))
        .when(bodyLines.length > 0, (el) =>
          el.child(
            v_flex()
              .p(10)
              .gap(4)
              .rounded(8)
              .bg(t.raised)
              .border_1()
              .border_color(t.border)
              .children(
                bodyLines.map((ln) => {
                  const trimmed = ln.trim();
                  const isRec = /^recommended\s*:/i.test(trimmed);
                  const isWarn = /^(auto-deploy paused|hold|risk flags|risk)\s*:/i.test(trimmed);
                  return div()
                    .text_size(12)
                    .text_color(isRec ? c.ok : isWarn ? c.warn : t.foreground)
                    .when(isRec || isWarn, (e2) => e2.font_medium())
                    .child(ln);
                }),
              ),
          ),
        )
        .when(Array.isArray(activeItem.options) && activeItem.options.length > 0, (el) =>
          el.child(
            v_flex()
              .gap(6)
              .child(div().text_size(11).font_medium().text_color(t.muted).child("Choose an option (click again to clear and send custom text only):"))
              .children(
                activeItem.options.map((opt) => {
                  const chosen = selOpt === opt.key;
                  const isRec = activeItem.recommended_key === opt.key;
                  return h_flex()
                    .id(`dec-opt-${activeItem.target}-${opt.key}`)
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
                    .child(div().flex_1().min_w(0).text_size(12).text_color(t.foreground).child(opt.label))
                    .when(isRec, (el2) => el2.child(pill("Recommended", c.ok, { size: 10 })));
                }),
              ),
          ),
        )
        .child(
          v_flex()
            .gap(6)
            .child(
              div()
                .text_size(11)
                .text_color(t.muted)
                .child(selOpt ? `Optional note to include with Option ${selOpt} (Enter to submit):` : "Decision text for CEO (Enter to submit):"),
            )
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
                        .child(this.decisionNote || "Type custom decision or optional note for CEO…"),
                )
                .child(
                  this.button(t, busyKey, isBusy ? "Sending…" : selOpt ? `Submit Option ${selOpt}` : "Submit Decision", {
                    tone: c.ok,
                    disabled: isBusy,
                    onClick: (_e, cx2) => this.submitDecision(activeItem, cx2),
                  }),
                ),
            ),
        );
    }

    return v_flex()
      .gap(12)
      .child(
        pageHeader(t, {
          title: "Decisions",
          tone: headerTone,
          summary: [
            items.length ? [`▲ ${items.length} pending`, c.alert] : ["✓ none pending", c.ok],
            `${laneSum.active}/${num(d.kpis?.max_lanes, 4)} active`,
            heldCount > 0 ? [`⏸ ${heldCount} held`, c.warn] : null,
            laneSum.working > 0 ? [`● ${laneSum.working} working`, c.info] : null,
            laneSum.waiting > 0 ? [`◌ ${laneSum.waiting} waiting`, c.warn] : null,
          ],
          right: [this.button(t, "decisions-open-cli", "Open CLI Session", { tone: c.teal, onClick: () => this.openDecisionsCli() })],
        }),
      )
      .when(Boolean(fleet), (el) => el.child(fleet))
      .child(
        card(t, {
          title: `Operator Decisions (${items.length} pending)`,
          accent: headerTone,
          right: cardRight(t, "recorded durably · delivered to CEO / Proactive even while busy"),
          body: composerBody,
        }),
      )
      .child(
        card(t, {
          title: `Live Lanes & Watchers (${activeLanes.length} active/held)`,
          accent: laneSum.attention ? c.alert : t.accent,
          right: cardRight(t, `${laneSum.attention} attn · ${heldCount} held · ${laneSum.working} working · ${laneSum.ready} ready`),
          body: activeLanes.length
            ? this.laneTable(t, c, activeLanes)
            : emptyState(t, "No active or held lanes right now", "press 3 for lane history"),
        }),
      )
      .child(
        card(t, {
          title: `Recent Operator Decisions (${recent.length})`,
          accent: t.accent,
          body: recent.length
            ? v_flex().gap(2).children(
                recent.slice(0, 8).map((rd, idx) => {
                  const delivered = Boolean(rd.delivered);
                  const via = rd.delivery_via || (delivered ? "delivered" : "queued");
                  return rowShell(t, { id: `recent-dec-${idx}`, tone: delivered ? c.ok : c.warn, compact: true })
                    .child(div().w(110).flex_none().child(pill(delivered ? `✓ ${via}` : `◌ ${via}`, delivered ? c.ok : c.warn, { size: 10 })))
                    .child(div().w(180).flex_none().text_size(11).font_medium().truncate().child(rd.lane_id || rd.alert_id || rd.decision_id || "?"))
                    .child(div().w(56).flex_none().child(rd.option ? pill(`Opt ${rd.option}`, t.muted, { size: 10 }) : div()))
                    .child(div().flex_1().min_w(0).text_size(11).text_color(t.foreground).truncate().child(rd.decision || rd.title || ""))
                    .child(ageCell(t, fmtAgo(rd.created_at)));
                }),
              )
            : emptyState(t, "No operator decisions recorded yet", "submitted decisions are listed here with delivery status"),
        }),
      );
  }

  repoRow(t, c, r) {
    const key = `repos:${r.repo}`;
    const open = this.expanded.has(key);
    const enabled = Boolean(r.enabled);
    const rank = r.priority_rank !== null && r.priority_rank !== undefined ? num(r.priority_rank) : null;
    const tone = enabled ? c.ok : t.dim;
    const machinesText = Array.isArray(r.machines) && r.machines.length ? r.machines.join(" · ") : "configured";
    const toggleId = `repo-toggle-${r.repo}`;
    const isBusy = Boolean(this.busyAction);
    const prioAction = (id, label, flag) => (_e, cx) => {
      cx.stop_propagation();
      this.action(id, label, this.hqActionArgs(["proactive", "repos", "prioritize", r.repo, flag]), cx, { confirm: false });
    };
    const row = rowShell(t, {
      id: `repo-row-${r.repo}`,
      tone,
      open,
      onClick: (_e, cx) => {
        this.toggle(key);
        cx.notify();
      },
    })
      .child(
        div()
          .w(64)
          .flex_none()
          .child(
            this.button(t, toggleId, enabled ? "● ON" : "○ OFF", {
              tone: enabled ? c.ok : t.dim,
              disabled: isBusy,
              onClick: (_e, cx) => {
                cx.stop_propagation();
                this.action(toggleId, `${enabled ? "Disable" : "Enable"} ${r.repo}`, this.hqActionArgs(["proactive", "repos", "toggle", r.repo]), cx, { confirm: false });
              },
            }),
          ),
      )
      .child(
        div()
          .w(68)
          .flex_none()
          .child(rank !== null ? pill(enabled ? `#${rank}` : `off #${rank}`, enabled ? c.violet : t.dim, { size: 11 }) : pill(enabled ? "default" : "off", t.dim, { size: 10 })),
      )
      .child(
        v_flex()
          .flex_1()
          .min_w(140)
          .child(div().font_semibold().text_color(enabled ? t.foreground : t.muted).truncate().child(r.repo))
          .child(div().text_size(10).text_color(t.dim).truncate().child(machinesText)),
      )
      .child(
        h_flex()
          .w(240)
          .flex_none()
          .gap(4)
          .justify_end()
          .flex_wrap()
          .when(num(r.p0_beads) > 0, (el) => el.child(pill(`P0 ×${num(r.p0_beads)}`, c.warn, { size: 10 })))
          .child(pill(`${num(r.open_beads)} open`, num(r.open_beads) > 0 ? t.muted : t.dim, { size: 10 }))
          .when(num(r.active_lanes) > 0, (el) => el.child(pill(`● ${num(r.active_lanes)} wip`, c.info, { size: 10 })))
          .when(num(r.held_lanes) > 0, (el) => el.child(pill(`⏸ ${num(r.held_lanes)}`, c.warn, { size: 10 })))
          .when(Boolean(r.enabled) !== Boolean(r.master_enabled), (el) => el.child(pill(r.master_enabled ? "master only" : "workers only", c.warn, { size: 10 }))),
      )
      .child(
        h_flex()
          .w(150)
          .flex_none()
          .gap(4)
          .justify_end()
          .items_center()
          .child(this.button(t, `repo-top-${r.repo}`, "Top", { tone: c.violet, disabled: isBusy || rank === 1, onClick: prioAction(`repo-top-${r.repo}`, `Pin ${r.repo} #1`, "--top") }))
          .child(this.button(t, `repo-up-${r.repo}`, "▲", { tone: c.info, disabled: isBusy || rank === 1, onClick: prioAction(`repo-up-${r.repo}`, `Raise ${r.repo}`, "--up") }))
          .child(this.button(t, `repo-down-${r.repo}`, "▼", { tone: t.muted, disabled: isBusy || rank === null, onClick: prioAction(`repo-down-${r.repo}`, `Lower ${r.repo}`, "--down") }))
          .when(rank !== null, (el) => el.child(this.button(t, `repo-clear-${r.repo}`, "×", { tone: t.dim, disabled: isBusy, onClick: prioAction(`repo-clear-${r.repo}`, `Clear rank ${r.repo}`, "--clear") }))),
      );
    if (!open) return row;
    const paths = Array.isArray(r.repo_paths) && r.repo_paths.length ? r.repo_paths.join(", ") : "—";
    const emptyInfo = this.emptyAutoSpawnAllowlistInfo();
    return v_flex()
      .gap(0)
      .child(row)
      .child(
        detailPanel(t)
          .child(
            factGrid(
              t,
              [
                ["autospawn", enabled ? "enabled" : !r.disabled && emptyInfo ? "disabled (auto_spawn allow_repos empty)" : "disabled"],
                ["master fallback", r.master_enabled ? "enabled" : "disabled"],
                ["priority", rank !== null ? `#${rank}` : "default"],
                ["beads", `${num(r.open_beads)} open (${num(r.p0_beads)} P0) · ${num(r.in_progress_beads)} in progress · ${num(r.blocked_beads)} blocked`],
                ["lanes", `${num(r.active_lanes)} active · ${num(r.held_lanes)} held`],
                ["machines", machinesText],
                ["paths", paths],
              ],
              { labelW: 110 },
            ),
          )
          .child(
            h_flex()
              .gap(6)
              .pt(2)
              .child(
                this.button(t, `repo-open-beads-${r.repo}`, "View beads", {
                  tone: c.info,
                  onClick: (_e, cx) => {
                    cx.stop_propagation();
                    const issues = this.data?.beads?.issues ?? [];
                    const hit = issues.find((i) => i.repo === r.repo || String(i.repo ?? "").endsWith(`/${r.repo}`));
                    this.beadStatus = "open";
                    this.beadRepo = hit ? hit.repo : r.repo;
                    this.setTab("beads", cx);
                    cx.notify();
                  },
                }),
              ),
          ),
      );
  }

  reposView(t, c) {
    const p = this.data?.proactive ?? {};
    const repos = this.autospawnRepos();
    const enabledCount = repos.filter((r) => r.enabled).length;
    const disabledCount = repos.length - enabledCount;
    const prioritizedCount = repos.filter((r) => r.priority_rank !== null && r.priority_rank !== undefined).length;
    const filterCounts = {
      all: repos.length,
      enabled: enabledCount,
      prioritized: prioritizedCount,
      disabled: disabledCount,
    };
    const shown = repos.filter((r) => {
      if (this.repoFilter === "enabled") return Boolean(r.enabled);
      if (this.repoFilter === "disabled") return !r.enabled;
      if (this.repoFilter === "prioritized") return r.priority_rank !== null && r.priority_rank !== undefined;
      return true;
    });
    const engineOn = Boolean(p.enabled) && !p.paused;
    const engineLabel = !p.enabled ? "Disabled" : p.paused ? "Paused" : "Active";
    const engineTone = !p.enabled ? t.dim : p.paused ? c.warn : c.ok;
    const modeLabel = words(p.mode || "propose_and_labeled");
    const policy = this.proactivePolicy(p);
    const emptyInfo = this.emptyAutoSpawnAllowlistInfo(p);
    const enabledTileSub =
      policy.mode === "auto_spawn"
        ? policy.allow.length === 0
          ? "strict allowlist (empty)"
          : "strict allowlist"
        : policy.allow.length > 0
          ? "allowlist active"
          : "opt-out default";
    return v_flex()
      .gap(12)
      .child(
        pageHeader(t, {
          title: "Repos",
          tone: engineTone,
          summary: [
            [`proactive ${engineLabel.toLowerCase()}`, engineTone],
            [`${enabledCount}/${repos.length} enabled`, enabledCount ? c.ok : c.warn],
            prioritizedCount ? `${prioritizedCount} prioritized` : null,
            disabledCount ? `${disabledCount} off` : null,
            modeLabel,
          ],
        }),
      )
      .child(
        h_flex()
          .flex_wrap()
          .gap(8)
          .child(tile(t, "Proactive", engineLabel, { tone: engineTone, sub: modeLabel }))
          .child(tile(t, "Enabled", `${enabledCount}/${repos.length}`, { tone: enabledCount ? c.ok : c.warn, sub: enabledTileSub }))
          .child(tile(t, "Prioritized", prioritizedCount, { tone: prioritizedCount ? c.violet : undefined, sub: "P0 first · then #1..#N" }))
          .child(tile(t, "Disabled", disabledCount, { sub: "skipped on autospawn" }))
          .child(tile(t, "Max lanes", num(p.max_auto_lanes, 2), { sub: p.auto_spawn_work ? "work autospawn on" : "labeled & easy_fix" })),
      )
      .when(Boolean(emptyInfo), (el) =>
        el.child(
          h_flex()
            .id("repos-empty-allowlist-warning")
            .gap(10)
            .p(10)
            .items_center()
            .flex_wrap()
            .rounded(8)
            .border_1()
            .border_color(alpha(c.warn, 0.5))
            .bg(alpha(c.warn, 0.12))
            .child(div().flex_1().min_w(220).text_size(11).text_color(c.warn).child(emptyInfo.detail))
            .child(
              this.button(t, "repos-switch-propose-labeled", "Switch to propose_and_labeled", {
                tone: c.warn,
                disabled: Boolean(this.busyAction),
                onClick: (_e, cx) =>
                  this.cfgAction(
                    "repos-switch-propose-labeled",
                    "Mode propose_and_labeled",
                    ["config", "proactive", "--mode", "propose_and_labeled"],
                    cx,
                  ),
              }),
            ),
        ),
      )
      .child(
        toolbar(
          t,
          [{ label: "filter", key: "f", chips: REPO_FILTERS.map((f) => this.chip(t, `repos-filter-${f}`, `${f} ${filterCounts[f] ?? 0}`, this.repoFilter === f, () => (this.repoFilter = f))) }],
          [
            p.enabled
              ? this.button(t, "proactive-pause-toggle", p.paused ? "Resume proactive" : "Pause proactive", {
                  tone: p.paused ? c.ok : c.warn,
                  confirm: true,
                  onClick: (_e, cx) => {
                    const verb = p.paused ? "resume" : "pause";
                    this.action("proactive-pause-toggle", `${p.paused ? "Resume" : "Pause"} proactive`, this.hqActionArgs(["proactive", verb]), cx);
                  },
                })
              : null,
            prioritizedCount > 0
              ? this.button(t, "repos-reset-priority", "Reset priority", {
                  tone: c.warn,
                  confirm: true,
                  onClick: (_e, cx) => this.action("repos-reset-priority", "Reset repo priority", this.hqActionArgs(["proactive", "repos", "set-priority", "--clear"]), cx),
                })
              : null,
          ],
        ),
      )
      .child(
        card(t, {
          title: `Autospawn Repositories (${shown.length})`,
          accent: engineOn ? c.ok : c.warn,
          right: cardRight(t, "P0 first (by rank) → #1..#N → other enabled"),
          body: shown.length
            ? v_flex()
                .gap(2)
                .child(
                  tableHeader(t, [
                    { label: "Autospawn", w: 64 },
                    { label: "Rank", w: 68 },
                    { label: "Repo", flex: true },
                    { label: "Load", w: 240, right: true },
                    { label: "Priority", w: 150, right: true },
                  ]),
                )
                .children(shown.map((r) => this.repoRow(t, c, r)))
            : repos.length === 0
              ? emptyState(t, "No repositories discovered yet", this.loaded.beads ? "repos appear once a bead scan finds them" : "bead scan still loading")
              : emptyState(t, `No repositories match filter "${this.repoFilter}"`, "press f to cycle filters"),
        }),
      );
  }

  configData() {
    const d = this.data ?? {};
    const cfg = d.config;
    if (cfg && typeof cfg === "object") return cfg;
    const p = d.proactive ?? {};
    const hosts = [];
    for (const h of d.fleet ?? []) {
      const name = h.machine || h.host_name || "";
      if (!name) continue;
      hosts.push({
        host: name,
        role: h.role || "worker",
        is_local: false,
        online: Boolean(h.ok),
        state: h.state || (h.ok ? "connected" : "offline"),
        active_lanes: num(h.active_lanes),
        held_lanes: num(h.held_lanes),
        max_lanes: h.max_lanes ?? null,
        max_held_lanes: h.max_held_lanes ?? null,
        max_held_lanes_override: h.max_held_lanes ?? null,
        auto_lanes: p.worker_auto_lanes?.[name] ?? p.worker_max_auto_lanes ?? null,
        auto_lanes_override: p.worker_auto_lanes?.[name] ?? null,
        work_lanes: p.worker_work_lanes?.[name] ?? p.worker_max_work_lanes ?? p.worker_auto_lanes?.[name] ?? p.worker_max_auto_lanes ?? null,
        work_lanes_override: p.worker_work_lanes?.[name] ?? null,
      });
    }
    return {
      proactive: p,
      fleet: { max_lanes: d.max_lanes ?? 4, resolved_max_lanes: d.max_lanes ?? 4 },
      kube_watch: null,
      niche_research: null,
      releases: { auto_deploy_dev: false, auto_deploy_prod: false, bypass_risk_gates: false, auto_remediate_failures: false },
      gates: d.gates ?? {},
      hosts,
    };
  }

  formatCfgNumber(v, allowFloat = false) {
    if (v === null || v === undefined || !Number.isFinite(Number(v))) return "";
    const n = Number(v);
    return allowFloat ? String(n === 0 ? 0 : n) : String(Math.round(n === 0 ? 0 : n));
  }

  revertCfgInput(id, { blur = false } = {}) {
    const entry = this.cfgInputs.get(id);
    if (!entry) return;
    const restored = entry.lastSynced ?? "";
    entry.suppressChange = true;
    try {
      entry.state?.set_value?.(restored);
    } finally {
      entry.suppressChange = false;
    }
    entry.draft = restored;
    entry.dirty = false;
    entry.error = null;
    if (blur) {
      entry.focused = false;
      if (this.cfgFocusedId === id) this.cfgFocusedId = null;
      entry.state?.blur?.();
    }
  }

  commitCfgInput(id, cx) {
    const entry = this.cfgInputs.get(id);
    if (!entry || entry.disabled || this.busyAction || typeof entry.onCommit !== "function") return;
    const raw = String(entry.state?.value?.() ?? entry.draft ?? "");
    const parsed = parseCfgNumber(raw, { min: entry.min, max: entry.max, allowFloat: entry.allowFloat });
    if (parsed.empty) {
      this.revertCfgInput(id, { blur: true });
      this.focus?.focus();
      cx.notify();
      return;
    }
    if (!parsed.ok) {
      entry.error = parsed.error;
      this.flash = { ok: false, text: `${entry.label}: ${parsed.error}`, at: Date.now() };
      cx.notify();
      return;
    }
    if (entry.numericValue !== null && parsed.value === entry.numericValue) {
      this.revertCfgInput(id, { blur: true });
      this.focus?.focus();
      cx.notify();
      return;
    }
    const formatted = this.formatCfgNumber(parsed.value, entry.allowFloat);
    entry.dirty = false;
    entry.error = null;
    entry.focused = false;
    if (this.cfgFocusedId === id) this.cfgFocusedId = null;
    entry.draft = formatted;
    entry.lastSynced = formatted;
    entry.suppressChange = true;
    try {
      entry.state?.set_value?.(formatted);
    } finally {
      entry.suppressChange = false;
    }
    entry.state?.blur?.();
    this.focus?.focus();
    entry.onCommit(parsed.value, cx);
    cx.notify();
  }

  cfgInputSpecs() {
    const cfg = this.configData();
    const p = cfg.proactive ?? {};
    const kw = cfg.kube_watch ?? null;
    const hosts = Array.isArray(cfg.hosts) ? cfg.hosts : [];
    const hasData = Boolean(this.data);
    const specs = [
      { id: "cfg-max-auto", label: "Fleet auto lanes", numericValue: hasData ? num(p.max_auto_lanes, 2) : null, placeholder: "", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-def-w-auto", label: "Def worker auto", numericValue: hasData ? cfgNumeric(p.worker_max_auto_lanes) : null, placeholder: "∞", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-def-w-work", label: "Def worker work", numericValue: hasData ? cfgNumeric(p.worker_max_work_lanes) : null, placeholder: "auto", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-held-ov", label: "Global held cap", numericValue: hasData ? cfgNumeric(p.max_held_lanes) : null, placeholder: "auto", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-props", label: "Proposals/tick", numericValue: hasData ? num(p.max_proposals_per_tick, 3) : null, placeholder: "", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-rel-al", label: "Rel alerts/tick", numericValue: hasData ? num(p.max_release_alerts_per_tick, 3) : null, placeholder: "", min: 0, allowFloat: false, disabled: false },
      { id: "cfg-ram", label: "Min RAM GiB", numericValue: hasData ? num(p.min_free_ram_gb, 3) : null, placeholder: "", min: 0, allowFloat: true, disabled: false },
      { id: "cfg-disk", label: "Min Disk GiB", numericValue: hasData ? num(p.min_free_disk_gb, 10) : null, placeholder: "", min: 0, allowFloat: true, disabled: false },
      { id: "cfg-kw-beads", label: "Max beads/tick", numericValue: hasData && kw ? num(kw.max_beads_per_tick, 5) : null, placeholder: "", min: 1, allowFloat: false, disabled: false },
    ];
    for (const h of hosts) {
      if (!h?.host) continue;
      const remoteOffline = !h.is_local && !Boolean(h.online);
      const heldOver = h.max_held_lanes_override;
      specs.push(
        { id: `host-${h.host}-max`, label: "Total lanes", numericValue: cfgNumeric(h.max_lanes), placeholder: "?", min: 1, allowFloat: false, disabled: remoteOffline },
        { id: `host-${h.host}-auto`, label: "Auto lanes", numericValue: cfgNumeric(h.auto_lanes), placeholder: "∞", min: 0, allowFloat: false, disabled: false },
        { id: `host-${h.host}-work`, label: "Work lanes", numericValue: cfgNumeric(h.work_lanes), placeholder: "∞", min: 0, allowFloat: false, disabled: false },
        { id: `host-${h.host}-held`, label: "Held cap", numericValue: heldOver === 0 ? 0 : cfgNumeric(h.max_held_lanes), placeholder: "auto", min: 0, allowFloat: false, disabled: remoteOffline },
      );
    }
    return specs;
  }

  syncCfgInputs() {
    if (checking() || typeof InputState?.new !== "function") return;
    for (const spec of this.cfgInputSpecs()) {
      const entry = this.ensureCfgInput(spec.id, {
        label: spec.label,
        numericValue: spec.numericValue,
        placeholder: spec.placeholder,
        min: spec.min,
        allowFloat: spec.allowFloat,
        disabled: spec.disabled,
      });
      if (!entry) continue;
      if (spec.disabled) {
        if (entry.focused) {
          entry.focused = false;
          if (this.cfgFocusedId === spec.id) this.cfgFocusedId = null;
          entry.state?.blur?.();
        }
        if (entry.dirty || entry.error) {
          entry.dirty = false;
          entry.error = null;
        }
      }
      if (!entry.focused && !entry.dirty) {
        const syncedText = this.formatCfgNumber(entry.numericValue, spec.allowFloat);
        if (entry.lastSynced !== syncedText) {
          entry.suppressChange = true;
          try {
            entry.state.set_value(syncedText);
          } finally {
            entry.suppressChange = false;
          }
          entry.draft = syncedText;
          entry.lastSynced = syncedText;
          entry.error = null;
        }
      }
    }
  }

  ensureCfgInput(id, { label, numericValue, placeholder, min = 0, max = null, allowFloat = false, disabled = false, onCommit = null }) {
    if (checking() || typeof InputState?.new !== "function") return null;
    let entry = this.cfgInputs.get(id);
    if (!entry) {
      const state = InputState.new({ placeholder: String(placeholder ?? "") });
      entry = {
        id,
        state,
        focused: false,
        dirty: false,
        draft: "",
        lastSynced: null,
        suppressChange: false,
        error: null,
        label,
        numericValue: null,
        min,
        max,
        allowFloat,
        disabled,
        onCommit,
      };
      state.on("change", (_e, cx) => {
        if (entry.suppressChange) return;
        const val = String(entry.state.value() ?? "");
        entry.draft = val;
        entry.dirty = val !== (entry.lastSynced ?? "");
        entry.error = null;
        cx.notify();
      });
      state.on("focus", (_e, cx) => {
        entry.focused = true;
        this.cfgFocusedId = id;
        cx.notify();
      });
      state.on("blur", (_e, cx) => {
        entry.focused = false;
        if (this.cfgFocusedId === id) this.cfgFocusedId = null;
        cx.notify();
      });
      state.on("submit", (_e, cx) => {
        this.commitCfgInput(id, cx);
      });
      this.cfgInputs.set(id, entry);
    }
    entry.label = label;
    entry.min = min;
    entry.max = max;
    entry.allowFloat = allowFloat;
    entry.disabled = disabled;
    if (typeof onCommit === "function") entry.onCommit = onCommit;
    entry.numericValue = cfgNumeric(numericValue);
    return entry;
  }

  cfgStepper(
    t,
    c,
    id,
    label,
    valueText,
    {
      onDec,
      onInc,
      onReset = null,
      onCommit = null,
      inputValue = undefined,
      placeholder = null,
      min = 0,
      max = null,
      allowFloat = false,
      inputDisabled = false,
      decDisabled = false,
      incDisabled = false,
      sub = "",
      tone = null,
    } = {},
  ) {
    const busy = Boolean(this.busyAction);
    const accent = tone ?? t.foreground;
    const rawNum =
      inputValue !== undefined
        ? inputValue
        : typeof valueText === "number"
          ? valueText
          : /^-?\d+(?:\.\d+)?$/.test(String(valueText))
            ? Number(valueText)
            : null;
    const entry = this.cfgInputs.get(id) ?? null;
    if (entry) {
      entry.label = label;
      entry.min = min;
      entry.max = max;
      entry.allowFloat = allowFloat;
      entry.disabled = inputDisabled;
      if (typeof onCommit === "function") entry.onCommit = onCommit;
      entry.numericValue = cfgNumeric(rawNum);
    }
    const editable = Boolean(entry && typeof onCommit === "function" && !inputDisabled && !busy);
    const statusText = entry?.error ? entry.error : entry?.focused ? "enter ↵" : entry?.dirty ? "unsaved" : sub;
    const statusTone = entry?.error ? c.alert : entry?.focused ? t.accent : entry?.dirty ? c.warn : t.muted;
    const wrapStep = (fn) => (e, cx) => {
      this.revertCfgInput(id, { blur: true });
      fn?.(e, cx);
    };
    return v_flex()
      .min_w(156)
      .px(10)
      .py(7)
      .gap(4)
      .rounded(8)
      .bg(t.raised)
      .border_1()
      .border_color(entry?.error ? alpha(c.alert, 0.7) : entry?.dirty ? alpha(c.warn, 0.65) : t.border)
      .child(
        h_flex()
          .justify_between()
          .items_center()
          .gap(6)
          .child(div().text_size(10).font_medium().text_color(t.dim).child(label.toUpperCase()))
          .when(Boolean(statusText), (el) => el.child(div().text_size(9).text_color(statusTone).child(statusText))),
      )
      .child(
        h_flex()
          .gap(4)
          .items_center()
          .child(this.button(t, `${id}-dec`, "−", { tone: t.muted, disabled: busy || decDisabled, onClick: wrapStep(onDec) }))
          .child(
            editable
              ? Input.new(entry.state)
                  .flex_1()
                  .min_w(44)
                  .h(24)
                  .px(6)
                  .rounded(6)
                  .border_1()
                  .border_color(entry.error ? c.alert : entry.focused ? t.accent : entry.dirty ? c.warn : t.border)
                  .bg(t.background)
                  .text_size(12)
                  .text_color(entry.error ? c.alert : accent)
              : div()
                  .flex_1()
                  .min_w(44)
                  .text_center()
                  .text_size(12)
                  .font_semibold()
                  .text_color(accent)
                  .when(!entry && typeof onCommit === "function" && !inputDisabled && !busy, (el) =>
                    el.cursor_pointer().on_click((_e, cx) => {
                      this.syncCfgInputs();
                      this.cfgInputs.get(id)?.state?.focus?.();
                      cx.notify();
                    }),
                  )
                  .child(String(valueText)),
          )
          .child(this.button(t, `${id}-inc`, "+", { tone: c.info, disabled: busy || incDisabled, onClick: wrapStep(onInc) }))
          .when(editable && entry.dirty, (el) =>
            el.child(this.button(t, `${id}-apply`, "✓", { tone: c.ok, disabled: busy, onClick: (_e, cx) => this.commitCfgInput(id, cx) })),
          )
          .when(typeof onReset === "function", (el) =>
            el.child(this.button(t, `${id}-rst`, "×", { tone: t.dim, disabled: busy, onClick: wrapStep(onReset) })),
          ),
      );
  }

  cfgAction(key, label, subArgs, cx, { confirm = false } = {}) {
    this.action(key, label, this.hqActionArgs(subArgs), cx, { confirm });
  }

  hostConfigRow(t, c, h) {
    const isMaster = h.role === "master" || h.is_local;
    const online = Boolean(h.online);
    const remoteOffline = !h.is_local && !online;
    const maxLanes = h.max_lanes !== null && h.max_lanes !== undefined ? num(h.max_lanes) : null;
    const heldCap = h.max_held_lanes !== null && h.max_held_lanes !== undefined ? num(h.max_held_lanes) : null;
    const heldOver = h.max_held_lanes_override;
    const autoLanes = h.auto_lanes !== null && h.auto_lanes !== undefined ? num(h.auto_lanes) : null;
    const autoOver = h.auto_lanes_override;
    const workLanes = h.work_lanes !== null && h.work_lanes !== undefined ? num(h.work_lanes) : null;
    const workOver = h.work_lanes_override;
    const tone = !online ? c.warn : isMaster ? c.violet : c.info;

    const totalText = maxLanes === null ? "?" : String(maxLanes);
    const autoText = autoLanes === null ? "∞" : String(autoLanes);
    const autoSub = isMaster ? "master" : autoOver !== null && autoOver !== undefined ? "custom" : "default";
    const workText = workLanes === null ? "∞" : String(workLanes);
    const workSub = workOver !== null && workOver !== undefined ? "custom" : "inherit";
    const heldText = heldOver === 0 ? "off" : heldCap === null ? "auto" : String(heldCap);
    const heldSub = heldOver !== null && heldOver !== undefined ? (heldOver === 0 ? "disabled" : "custom") : "auto";

    return v_flex()
      .id(`cfg-host-${h.host}`)
      .p(10)
      .gap(8)
      .rounded(8)
      .bg(t.surface)
      .border_1()
      .border_color(alpha(tone, online ? 0.35 : 0.25))
      .child(
        h_flex()
          .gap(8)
          .items_center()
          .flex_wrap()
          .child(dot(online ? c.ok : c.warn, 8))
          .child(div().text_size(13).font_semibold().text_color(t.foreground).child(h.host))
          .child(pill(String(h.role || "worker").toUpperCase(), isMaster ? c.violet : c.info, { size: 10 }))
          .child(pill(h.state || (online ? "connected" : "offline"), online ? c.ok : c.warn, { size: 10 }))
          .child(div().flex_1())
          .child(pill(`${num(h.active_lanes)}/${totalText} active`, num(h.active_lanes) > 0 ? c.info : t.dim, { size: 10 }))
          .when(num(h.held_lanes) > 0, (el) => el.child(pill(`⏸ ${num(h.held_lanes)} held`, c.warn, { size: 10 }))),
      )
      .child(
        h_flex()
          .gap(8)
          .flex_wrap()
          .child(
            this.cfgStepper(t, c, `host-${h.host}-max`, "Total lanes", totalText, {
              sub: remoteOffline ? "offline" : "fleet.json",
              tone: c.info,
              inputValue: maxLanes,
              placeholder: "?",
              min: 1,
              inputDisabled: remoteOffline,
              decDisabled: remoteOffline || maxLanes === null || maxLanes <= 1,
              incDisabled: remoteOffline || (maxLanes !== null && maxLanes >= 16),
              onCommit: (v, cx) =>
                this.cfgAction(
                  `host-${h.host}-max-set`,
                  `${h.host} max_lanes ${v}`,
                  ["config", "host", h.host, "--max-lanes", String(v)],
                  cx,
                ),
              onDec: (_e, cx) =>
                this.cfgAction(
                  `host-${h.host}-max-dec`,
                  `${h.host} max_lanes ${Math.max(1, (maxLanes ?? 2) - 1)}`,
                  ["config", "host", h.host, "--max-lanes", String(Math.max(1, (maxLanes ?? 2) - 1))],
                  cx,
                ),
              onInc: (_e, cx) =>
                this.cfgAction(
                  `host-${h.host}-max-inc`,
                  `${h.host} max_lanes ${(maxLanes ?? 2) + 1}`,
                  ["config", "host", h.host, "--max-lanes", String((maxLanes ?? 2) + 1)],
                  cx,
                ),
            }),
          )
          .child(
            this.cfgStepper(t, c, `host-${h.host}-auto`, "Auto lanes", autoText, {
              sub: autoSub,
              tone: c.ok,
              inputValue: autoLanes,
              placeholder: "∞",
              min: 0,
              decDisabled: autoLanes !== null && autoLanes <= 0,
              incDisabled: autoLanes !== null && autoLanes >= 16,
              onCommit: (v, cx) =>
                this.cfgAction(`host-${h.host}-auto-set`, `${h.host} auto_lanes ${v}`, ["config", "host", h.host, "--auto-lanes", String(v)], cx),
              onDec: (_e, cx) => {
                const next = autoLanes === null ? 1 : Math.max(0, autoLanes - 1);
                this.cfgAction(`host-${h.host}-auto-dec`, `${h.host} auto_lanes ${next}`, ["config", "host", h.host, "--auto-lanes", String(next)], cx);
              },
              onInc: (_e, cx) => {
                const next = autoLanes === null ? 1 : autoLanes + 1;
                this.cfgAction(`host-${h.host}-auto-inc`, `${h.host} auto_lanes ${next}`, ["config", "host", h.host, "--auto-lanes", String(next)], cx);
              },
              onReset: !isMaster && autoOver !== null && autoOver !== undefined
                ? (_e, cx) => this.cfgAction(`host-${h.host}-auto-rst`, `${h.host} auto_lanes default`, ["config", "host", h.host, "--auto-lanes", "-1"], cx)
                : null,
            }),
          )
          .child(
            this.cfgStepper(t, c, `host-${h.host}-work`, "Work lanes", workText, {
              sub: workSub,
              tone: workLanes === 0 ? c.warn : c.violet,
              inputValue: workLanes,
              placeholder: "∞",
              min: 0,
              decDisabled: workLanes !== null && workLanes <= 0,
              incDisabled: workLanes !== null && workLanes >= 16,
              onCommit: (v, cx) =>
                this.cfgAction(`host-${h.host}-work-set`, `${h.host} work_lanes ${v}`, ["config", "host", h.host, "--work-lanes", String(v)], cx),
              onDec: (_e, cx) => {
                const base = workLanes !== null ? workLanes : autoLanes !== null ? autoLanes : 1;
                const next = Math.max(0, base - 1);
                this.cfgAction(`host-${h.host}-work-dec`, `${h.host} work_lanes ${next}`, ["config", "host", h.host, "--work-lanes", String(next)], cx);
              },
              onInc: (_e, cx) => {
                const base = workLanes !== null ? workLanes : autoLanes !== null ? autoLanes : 0;
                const next = base + 1;
                this.cfgAction(`host-${h.host}-work-inc`, `${h.host} work_lanes ${next}`, ["config", "host", h.host, "--work-lanes", String(next)], cx);
              },
              onReset: workOver !== null && workOver !== undefined
                ? (_e, cx) => this.cfgAction(`host-${h.host}-work-rst`, `${h.host} work_lanes inherit`, ["config", "host", h.host, "--work-lanes", "-1"], cx)
                : null,
            }),
          )
          .child(
            this.cfgStepper(t, c, `host-${h.host}-held`, "Held cap", heldText, {
              sub: remoteOffline ? "offline" : heldSub,
              tone: heldOver === 0 ? t.dim : c.warn,
              inputValue: heldOver === 0 ? 0 : heldCap,
              placeholder: "auto",
              min: 0,
              inputDisabled: remoteOffline,
              decDisabled: remoteOffline || heldOver === 0,
              incDisabled: remoteOffline || (heldCap !== null && heldCap >= 16),
              onCommit: (v, cx) =>
                this.cfgAction(`host-${h.host}-held-set`, `${h.host} max_held_lanes ${v}`, ["config", "host", h.host, "--max-held-lanes", String(v)], cx),
              onDec: (_e, cx) => {
                const base = heldOver !== null && heldOver !== undefined ? heldOver : heldCap ?? 2;
                const next = Math.max(0, base - 1);
                this.cfgAction(`host-${h.host}-held-dec`, `${h.host} max_held_lanes ${next}`, ["config", "host", h.host, "--max-held-lanes", String(next)], cx);
              },
              onInc: (_e, cx) => {
                const base = heldOver !== null && heldOver !== undefined ? heldOver : heldCap ?? 1;
                const next = base + 1;
                this.cfgAction(`host-${h.host}-held-inc`, `${h.host} max_held_lanes ${next}`, ["config", "host", h.host, "--max-held-lanes", String(next)], cx);
              },
              onReset: !remoteOffline && heldOver !== null && heldOver !== undefined
                ? (_e, cx) => this.cfgAction(`host-${h.host}-held-rst`, `${h.host} max_held_lanes auto`, ["config", "host", h.host, "--max-held-lanes", "-1"], cx)
                : null,
            }),
          ),
      );
  }

  configView(t, c) {
    const cfg = this.configData();
    const p = cfg.proactive ?? {};
    const fl = cfg.fleet ?? {};
    const kw = cfg.kube_watch ?? null;
    const rel = cfg.releases ?? {};
    const gates = cfg.gates ?? {};
    const hosts = Array.isArray(cfg.hosts) ? cfg.hosts : [];
    const workers = hosts.filter((h) => !h.is_local);
    const gateEntries = Object.entries(gates).sort((a, b) => a[0].localeCompare(b[0]));
    const activeGateCount = gateEntries.filter(([, on]) => Boolean(on)).length;
    const busy = Boolean(this.busyAction);

    const relDev = Boolean(rel.auto_deploy_dev);
    const relProd = Boolean(rel.auto_deploy_prod);
    const relBypass = Boolean(rel.bypass_risk_gates);
    const relRemediate = Boolean(rel.auto_remediate_failures);
    const relLabel = relDev && relProd ? "Dev + Prod" : relProd ? "Prod" : relDev ? "Dev" : "OFF";
    const relTone = relProd ? c.warn : relDev || relRemediate ? c.ok : t.dim;

    const pEnabled = Boolean(p.enabled);
    const pPaused = Boolean(p.paused);
    const pWork = Boolean(p.auto_spawn_work);
    const pWorkMaxP = num(p.auto_spawn_work_max_priority, 2);
    const pMode = String(p.mode || "propose_and_labeled");
    const policy = this.proactivePolicy(p);
    const emptyInfo = this.emptyAutoSpawnAllowlistInfo(p);
    const autoSpawnArmed = this.pending?.key === "cfg-mode-auto_spawn" && Date.now() - this.pending.at <= CONFIRM_MS;
    const pMasterSpawn = String(p.master_spawn_policy || "when_no_workers");
    const pPrefWorker = String(p.preferred_worker || "");
    const pMaxAuto = num(p.max_auto_lanes, 2);
    const pWorkerAuto = p.worker_max_auto_lanes !== null && p.worker_max_auto_lanes !== undefined ? num(p.worker_max_auto_lanes) : null;
    const pWorkerWork = p.worker_max_work_lanes !== null && p.worker_max_work_lanes !== undefined ? num(p.worker_max_work_lanes) : null;
    const pMaxHeld = p.max_held_lanes !== null && p.max_held_lanes !== undefined ? num(p.max_held_lanes) : null;
    const pProposals = num(p.max_proposals_per_tick, 3);
    const pRelAlerts = num(p.max_release_alerts_per_tick, 3);
    const pPoll = num(p.poll_interval_s, 300);
    const pCooldown = num(p.cooldown_seconds, 3600);
    const pEscalation = num(p.proposal_escalation_seconds, 900);
    const pMinRam = num(p.min_free_ram_gb, 3);
    const pMinDisk = num(p.min_free_disk_gb, 10);

    const engineLabel = !pEnabled ? "Disabled" : pPaused ? "Paused" : "Active";
    const engineTone = !pEnabled ? t.dim : pPaused ? c.warn : c.ok;
    const kwLabel = !kw ? "n/a" : !kw.enabled ? "Disabled" : kw.paused ? "Paused" : "Active";
    const kwTone = !kw ? t.dim : !kw.enabled ? t.dim : kw.paused ? c.warn : c.ok;
    const nr = this.data?.niche_research ?? null;
    const nrCfg = nr?.config ?? cfg.niche_research ?? null;
    const nrEnabled = Boolean(nr?.enabled ?? nrCfg?.enabled);
    const nrPaused = Boolean(nr?.paused ?? nrCfg?.paused);
    const nrPresent = Boolean(nr || nrCfg);
    const nrLabel = !nrPresent ? "n/a" : !nrEnabled ? "Disabled" : nrPaused ? "Paused" : "Active";
    const nrTone = !nrPresent ? t.dim : !nrEnabled ? t.dim : nrPaused ? c.warn : c.ok;
    const nrCrawl = nr?.last_crawl && typeof nr.last_crawl === "object" ? nr.last_crawl : null;
    const nrCrawlHealth = String(nrCrawl?.source_health || "");
    const nrCrawlTone = nrCrawlHealth === "healthy" ? c.ok : nrCrawlHealth === "degraded" ? c.warn : nrCrawlHealth === "failed" ? c.alert : t.dim;
    const nrSourcesOk = Array.isArray(nrCrawl?.sources_ok) ? nrCrawl.sources_ok : [];
    const nrCrawlErrors = Array.isArray(nrCrawl?.crawl_errors) ? nrCrawl.crawl_errors : [];
    const nrPromos = nr?.promotions && typeof nr.promotions === "object" ? nr.promotions : { total: 0, recent: [] };
    const nrPromoRecent = Array.isArray(nrPromos.recent) ? nrPromos.recent.slice(0, 5) : [];
    const nrRecentJobs = Array.isArray(nr?.recent_jobs) ? nr.recent_jobs.slice(0, 5) : [];
    const nrRegion = String(nrCfg?.default_region || "RU");
    const nrNextFire = String(nr?.next_scheduled_run_local || nr?.next_scheduled_run_utc || "—");
    const nrCron = nrCfg?.schedule_cron ? `${nrCfg.schedule_cron}${nrCfg.schedule_tz ? ` ${nrCfg.schedule_tz}` : ""}` : "—";
    const nrTokenOk = nr?.token_configured === true;
    const nrSub = nrCrawlHealth ? `crawl ${nrCrawlHealth}` : nrCfg ? nrRegion : "not loaded";

    const toggleBtn = (id, label, on, subArgs, { onTone = c.ok, offTone = t.dim, confirm = false } = {}) =>
      this.button(t, id, `${on ? "●" : "○"} ${label}: ${on ? "ON" : "OFF"}`, {
        tone: on ? onTone : offTone,
        disabled: busy,
        confirm,
        onClick: (_e, cx) => this.cfgAction(id, `${label} ${on ? "off" : "on"}`, subArgs, cx, { confirm }),
      });

    return v_flex()
      .gap(14)
      .child(
        pageHeader(t, {
          title: "Config",
          tone: engineTone,
          summary: [
            [`proactive ${engineLabel.toLowerCase()}`, engineTone],
            pWork ? [`work ≤P${pWorkMaxP}`, c.info] : "work off",
            [`auto-deploy ${relLabel.toLowerCase()}`, relTone],
            `${hosts.length} host${hosts.length === 1 ? "" : "s"}`,
            [`kube-watch ${kwLabel.toLowerCase()}`, kw ? kwTone : null],
            [`niche-research ${nrLabel.toLowerCase()}`, nrPresent ? nrTone : null],
            `gates ${activeGateCount}/${gateEntries.length}`,
            busy ? ["applying…", c.info] : null,
          ],
        }),
      )
      .child(
        h_flex()
          .flex_wrap()
          .gap(8)
          .child(tile(t, "Proactive", engineLabel, { tone: engineTone, sub: words(pMode) }))
          .child(tile(t, "Autospawn work", pWork ? `ON ≤P${pWorkMaxP}` : "OFF", { tone: pWork ? c.info : t.dim, sub: "idle-slot work beads" }))
          .child(tile(t, "Auto-deploy", relLabel, { tone: relTone, sub: relBypass ? "risk bypass ON" : "risk gates ON" }))
          .child(tile(t, "Fleet auto cap", pMaxAuto, { sub: `${hosts.length} host${hosts.length === 1 ? "" : "s"}` }))
          .child(tile(t, "Kube-Watch", kwLabel, { tone: kwTone, sub: kw ? words(kw.mode || "propose") : "not loaded" }))
          .child(tile(t, "Niche Research", nrLabel, { tone: nrTone, sub: nrSub }))
          .child(tile(t, "Jev gates", `${activeGateCount}/${gateEntries.length}`, { tone: activeGateCount ? c.ok : t.dim, sub: "active in gates.json" })),
      )
      .child(
        card(t, {
          title: "Autospawn & Proactive Settings",
          accent: engineTone,
          right: cardRight(t, "~/.config/factory/proactive.json · applied on next tick"),
          body: v_flex()
            .gap(10)
            .child(
              h_flex()
                .gap(8)
                .flex_wrap()
                .items_center()
                .child(toggleBtn("cfg-p-enabled", "Proactive", pEnabled, ["config", "proactive", "--enabled", pEnabled ? "false" : "true"]))
                .child(
                  this.button(t, "cfg-p-paused", pPaused ? "⏸ Paused (click to resume)" : "▶ Running (click to pause)", {
                    tone: pPaused ? c.warn : c.ok,
                    disabled: busy,
                    onClick: (_e, cx) =>
                      this.cfgAction("cfg-p-paused", pPaused ? "Resume proactive" : "Pause proactive", ["config", "proactive", "--paused", pPaused ? "false" : "true"], cx),
                  }),
                )
                .child(toggleBtn("cfg-p-work", "Autospawn Work", pWork, ["config", "proactive", "--auto-spawn-work", pWork ? "false" : "true"], { onTone: c.info })),
            )
            .child(
              h_flex()
                .gap(6)
                .flex_wrap()
                .items_center()
                .child(div().text_size(11).text_color(t.dim).child("work max priority"))
                .children(
                  [0, 1, 2, 3, 4].map((pr) =>
                    this.chip(
                      t,
                      `cfg-work-p${pr}`,
                      `≤ P${pr}`,
                      pWorkMaxP === pr,
                      (_e, cx) => this.cfgAction(`cfg-work-p${pr}`, `Work max priority P${pr}`, ["config", "proactive", "--work-max-priority", String(pr)], cx),
                      priorityTone(pr, c),
                    ),
                  ),
                )
                .child(div().w(10))
                .child(div().text_size(11).text_color(t.dim).child("mode"))
                .children(
                  ["propose", "propose_and_labeled", "auto_spawn"].map((m) => {
                    const needsGuard = m === "auto_spawn" && pMode !== "auto_spawn" && policy.allow.length === 0;
                    const armed = needsGuard && autoSpawnArmed;
                    return this.chip(
                      t,
                      `cfg-mode-${m}`,
                      armed ? "Confirm auto spawn? (0 worker repos)" : words(m),
                      pMode === m || armed,
                      (_e, cx) => {
                        if (needsGuard) {
                          if (!armed) {
                            this.pending = { key: "cfg-mode-auto_spawn", at: Date.now() };
                            this.flash = {
                              ok: false,
                              text:
                                policy.masterAllow.length > 0
                                  ? `allow_repos is empty: switching to auto_spawn disables all worker repos (${policy.masterAllow.length} master-only fallback repo(s) remain). Click again to confirm or enable repos first.`
                                  : "allow_repos is empty: switching to auto_spawn disables all worker and Master HQ repos. Click again to confirm or enable repos first.",
                              at: Date.now(),
                            };
                            cx.notify();
                            return;
                          }
                          this.pending = null;
                          this.cfgAction(
                            "cfg-mode-auto_spawn",
                            "Mode auto_spawn",
                            ["config", "proactive", "--mode", "auto_spawn", "--allow-empty-allowlist"],
                            cx,
                          );
                          return;
                        }
                        if (this.pending?.key === "cfg-mode-auto_spawn") this.pending = null;
                        if (pMode === m) return;
                        this.cfgAction(`cfg-mode-${m}`, `Mode ${m}`, ["config", "proactive", "--mode", m], cx);
                      },
                      armed ? c.warn : c.violet,
                    );
                  }),
                ),
            )
            .when(autoSpawnArmed, (el) =>
              el.child(
                div()
                  .id("cfg-mode-autospawn-guardrail")
                  .p(8)
                  .rounded(6)
                  .border_1()
                  .border_color(alpha(c.warn, 0.5))
                  .bg(alpha(c.warn, 0.12))
                  .text_size(11)
                  .text_color(c.warn)
                  .child(
                    policy.masterAllow.length > 0
                      ? `allow_repos is empty: switching to auto_spawn treats allow_repos as a strict fail-closed allowlist and disables all worker repos (${policy.masterAllow.length} repo(s) remain master-only fallback). Click "Confirm auto spawn? (0 worker repos)" to proceed with --allow-empty-allowlist, or enable repos first.`
                      : `allow_repos is empty: switching to auto_spawn treats allow_repos as a strict fail-closed allowlist and disables all worker and Master HQ repos. Click "Confirm auto spawn? (0 worker repos)" to proceed with --allow-empty-allowlist, or enable repos first.`,
                  ),
              ),
            )
            .when(!autoSpawnArmed && Boolean(emptyInfo), (el) =>
              el.child(
                div()
                  .id("cfg-empty-allowlist-warning")
                  .p(8)
                  .rounded(6)
                  .border_1()
                  .border_color(alpha(c.warn, 0.5))
                  .bg(alpha(c.warn, 0.12))
                  .text_size(11)
                  .text_color(c.warn)
                  .child(emptyInfo.detail),
              ),
            )
            .child(
              h_flex()
                .gap(6)
                .flex_wrap()
                .items_center()
                .child(div().text_size(11).text_color(t.dim).child("master HQ spawn"))
                .children(
                  ["never", "when_no_workers", "always"].map((ms) =>
                    this.chip(
                      t,
                      `cfg-ms-${ms}`,
                      words(ms),
                      pMasterSpawn === ms,
                      (_e, cx) => this.cfgAction(`cfg-ms-${ms}`, `Master spawn ${ms}`, ["config", "proactive", "--master-spawn", ms], cx),
                      c.info,
                    ),
                  ),
                )
                .when(workers.length > 0, (el) =>
                  el
                    .child(div().w(10))
                    .child(div().text_size(11).text_color(t.dim).child("preferred worker"))
                    .child(
                      this.chip(
                        t,
                        "cfg-pw-none",
                        "none",
                        !pPrefWorker,
                        (_e, cx) => this.cfgAction("cfg-pw-none", "Clear preferred worker", ["config", "proactive", "--preferred-worker", "none"], cx),
                      ),
                    )
                    .children(
                      workers.map((w) =>
                        this.chip(
                          t,
                          `cfg-pw-${w.host}`,
                          w.host,
                          pPrefWorker === w.host,
                          (_e, cx) => this.cfgAction(`cfg-pw-${w.host}`, `Preferred worker ${w.host}`, ["config", "proactive", "--preferred-worker", w.host], cx),
                          c.teal,
                        ),
                      ),
                    ),
                ),
            )
            .child(
              h_flex()
                .gap(8)
                .flex_wrap()
                .child(
                  this.cfgStepper(t, c, "cfg-max-auto", "Fleet auto lanes", pMaxAuto, {
                    sub: "total",
                    tone: c.ok,
                    inputValue: pMaxAuto,
                    min: 0,
                    decDisabled: pMaxAuto <= 0,
                    incDisabled: pMaxAuto >= 20,
                    onCommit: (v, cx) => this.cfgAction("cfg-max-auto-set", `Fleet max auto lanes ${v}`, ["config", "proactive", "--max-auto-lanes", String(v)], cx),
                    onDec: (_e, cx) => this.cfgAction("cfg-max-auto-dec", `Fleet max auto lanes ${Math.max(0, pMaxAuto - 1)}`, ["config", "proactive", "--max-auto-lanes", String(Math.max(0, pMaxAuto - 1))], cx),
                    onInc: (_e, cx) => this.cfgAction("cfg-max-auto-inc", `Fleet max auto lanes ${pMaxAuto + 1}`, ["config", "proactive", "--max-auto-lanes", String(pMaxAuto + 1)], cx),
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-def-w-auto", "Def worker auto", pWorkerAuto === null ? "∞" : pWorkerAuto, {
                    sub: "fallback",
                    tone: c.info,
                    inputValue: pWorkerAuto,
                    placeholder: "∞",
                    min: 0,
                    decDisabled: pWorkerAuto !== null && pWorkerAuto <= 0,
                    incDisabled: pWorkerAuto !== null && pWorkerAuto >= 16,
                    onCommit: (v, cx) => this.cfgAction("cfg-def-w-auto-set", `Default worker auto ${v}`, ["config", "proactive", "--worker-max-lanes", String(v)], cx),
                    onDec: (_e, cx) => {
                      const next = pWorkerAuto === null ? 1 : Math.max(0, pWorkerAuto - 1);
                      this.cfgAction("cfg-def-w-auto-dec", `Default worker auto ${next}`, ["config", "proactive", "--worker-max-lanes", String(next)], cx);
                    },
                    onInc: (_e, cx) => {
                      const next = pWorkerAuto === null ? 1 : pWorkerAuto + 1;
                      this.cfgAction("cfg-def-w-auto-inc", `Default worker auto ${next}`, ["config", "proactive", "--worker-max-lanes", String(next)], cx);
                    },
                    onReset: pWorkerAuto !== null
                      ? (_e, cx) => this.cfgAction("cfg-def-w-auto-rst", "Default worker auto unlimited", ["config", "proactive", "--worker-max-lanes", "-1"], cx)
                      : null,
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-def-w-work", "Def worker work", pWorkerWork === null ? "auto" : pWorkerWork, {
                    sub: "fallback",
                    tone: c.violet,
                    inputValue: pWorkerWork,
                    placeholder: "auto",
                    min: 0,
                    decDisabled: pWorkerWork !== null && pWorkerWork <= 0,
                    incDisabled: pWorkerWork !== null && pWorkerWork >= 16,
                    onCommit: (v, cx) => this.cfgAction("cfg-def-w-work-set", `Default worker work ${v}`, ["config", "proactive", "--worker-work-lanes", String(v)], cx),
                    onDec: (_e, cx) => {
                      const next = pWorkerWork === null ? Math.max(0, (pWorkerAuto ?? 1) - 1) : Math.max(0, pWorkerWork - 1);
                      this.cfgAction("cfg-def-w-work-dec", `Default worker work ${next}`, ["config", "proactive", "--worker-work-lanes", String(next)], cx);
                    },
                    onInc: (_e, cx) => {
                      const next = pWorkerWork === null ? (pWorkerAuto ?? 0) + 1 : pWorkerWork + 1;
                      this.cfgAction("cfg-def-w-work-inc", `Default worker work ${next}`, ["config", "proactive", "--worker-work-lanes", String(next)], cx);
                    },
                    onReset: pWorkerWork !== null
                      ? (_e, cx) => this.cfgAction("cfg-def-w-work-rst", "Default worker work inherit", ["config", "proactive", "--worker-work-lanes", "-1"], cx)
                      : null,
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-held-ov", "Global held cap", pMaxHeld === null ? "auto" : pMaxHeld === 0 ? "off" : pMaxHeld, {
                    sub: pMaxHeld === null ? "per-host" : pMaxHeld === 0 ? "off" : "override",
                    tone: c.warn,
                    inputValue: pMaxHeld,
                    placeholder: "auto",
                    min: 0,
                    decDisabled: pMaxHeld === 0,
                    incDisabled: pMaxHeld !== null && pMaxHeld >= 16,
                    onCommit: (v, cx) => this.cfgAction("cfg-held-ov-set", `Global held cap ${v}`, ["config", "proactive", "--max-held-lanes", String(v)], cx),
                    onDec: (_e, cx) => {
                      const next = pMaxHeld === null ? 2 : Math.max(0, pMaxHeld - 1);
                      this.cfgAction("cfg-held-ov-dec", `Global held cap ${next}`, ["config", "proactive", "--max-held-lanes", String(next)], cx);
                    },
                    onInc: (_e, cx) => {
                      const next = pMaxHeld === null ? 3 : pMaxHeld + 1;
                      this.cfgAction("cfg-held-ov-inc", `Global held cap ${next}`, ["config", "proactive", "--max-held-lanes", String(next)], cx);
                    },
                    onReset: pMaxHeld !== null
                      ? (_e, cx) => this.cfgAction("cfg-held-ov-rst", "Global held cap auto", ["config", "proactive", "--max-held-lanes", "-1"], cx)
                      : null,
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-props", "Proposals/tick", pProposals, {
                    inputValue: pProposals,
                    min: 0,
                    decDisabled: pProposals <= 0,
                    incDisabled: pProposals >= 10,
                    onCommit: (v, cx) => this.cfgAction("cfg-props-set", `Proposals/tick ${v}`, ["config", "proactive", "--max-proposals", String(v)], cx),
                    onDec: (_e, cx) => this.cfgAction("cfg-props-dec", `Proposals/tick ${Math.max(0, pProposals - 1)}`, ["config", "proactive", "--max-proposals", String(Math.max(0, pProposals - 1))], cx),
                    onInc: (_e, cx) => this.cfgAction("cfg-props-inc", `Proposals/tick ${pProposals + 1}`, ["config", "proactive", "--max-proposals", String(pProposals + 1)], cx),
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-rel-al", "Rel alerts/tick", pRelAlerts, {
                    inputValue: pRelAlerts,
                    min: 0,
                    decDisabled: pRelAlerts <= 0,
                    incDisabled: pRelAlerts >= 10,
                    onCommit: (v, cx) => this.cfgAction("cfg-rel-al-set", `Release alerts/tick ${v}`, ["config", "proactive", "--max-release-alerts", String(v)], cx),
                    onDec: (_e, cx) => this.cfgAction("cfg-rel-al-dec", `Release alerts/tick ${Math.max(0, pRelAlerts - 1)}`, ["config", "proactive", "--max-release-alerts", String(Math.max(0, pRelAlerts - 1))], cx),
                    onInc: (_e, cx) => this.cfgAction("cfg-rel-al-inc", `Release alerts/tick ${pRelAlerts + 1}`, ["config", "proactive", "--max-release-alerts", String(pRelAlerts + 1)], cx),
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-ram", "Min RAM GiB", this.formatCfgNumber(pMinRam, true), {
                    sub: "master",
                    inputValue: pMinRam,
                    min: 0,
                    allowFloat: true,
                    decDisabled: pMinRam <= 0,
                    incDisabled: pMinRam >= 32,
                    onCommit: (v, cx) => this.cfgAction("cfg-ram-set", `Min RAM ${v} GiB`, ["config", "proactive", "--min-free-ram", String(v)], cx),
                    onDec: (_e, cx) => this.cfgAction("cfg-ram-dec", `Min RAM ${Math.max(0, pMinRam - 1)} GiB`, ["config", "proactive", "--min-free-ram", String(Math.max(0, pMinRam - 1))], cx),
                    onInc: (_e, cx) => this.cfgAction("cfg-ram-inc", `Min RAM ${pMinRam + 1} GiB`, ["config", "proactive", "--min-free-ram", String(pMinRam + 1)], cx),
                  }),
                )
                .child(
                  this.cfgStepper(t, c, "cfg-disk", "Min Disk GiB", this.formatCfgNumber(pMinDisk, true), {
                    sub: "master",
                    inputValue: pMinDisk,
                    min: 0,
                    allowFloat: true,
                    decDisabled: pMinDisk <= 0,
                    incDisabled: pMinDisk >= 100,
                    onCommit: (v, cx) => this.cfgAction("cfg-disk-set", `Min Disk ${v} GiB`, ["config", "proactive", "--min-free-disk", String(v)], cx),
                    onDec: (_e, cx) => this.cfgAction("cfg-disk-dec", `Min Disk ${Math.max(0, pMinDisk - 5)} GiB`, ["config", "proactive", "--min-free-disk", String(Math.max(0, pMinDisk - 5))], cx),
                    onInc: (_e, cx) => this.cfgAction("cfg-disk-inc", `Min Disk ${pMinDisk + 5} GiB`, ["config", "proactive", "--min-free-disk", String(pMinDisk + 5)], cx),
                  }),
                ),
            )
            .child(
              h_flex()
                .gap(6)
                .flex_wrap()
                .items_center()
                .child(div().text_size(11).text_color(t.dim).child("poll"))
                .children(
                  [[60, "1m"], [120, "2m"], [300, "5m"], [600, "10m"]].map(([secs, lbl]) =>
                    this.chip(t, `cfg-poll-${secs}`, lbl, Math.round(pPoll) === secs, (_e, cx) => this.cfgAction(`cfg-poll-${secs}`, `Poll ${lbl}`, ["config", "proactive", "--poll-interval", String(secs)], cx)),
                  ),
                )
                .child(div().w(8))
                .child(div().text_size(11).text_color(t.dim).child("cooldown"))
                .children(
                  [[900, "15m"], [1800, "30m"], [3600, "1h"], [7200, "2h"]].map(([secs, lbl]) =>
                    this.chip(t, `cfg-cd-${secs}`, lbl, Math.round(pCooldown) === secs, (_e, cx) => this.cfgAction(`cfg-cd-${secs}`, `Cooldown ${lbl}`, ["config", "proactive", "--cooldown", String(secs)], cx)),
                  ),
                )
                .child(div().w(8))
                .child(div().text_size(11).text_color(t.dim).child("escalate"))
                .children(
                  [[300, "5m"], [900, "15m"], [1800, "30m"], [3600, "1h"]].map(([secs, lbl]) =>
                    this.chip(t, `cfg-esc-${secs}`, lbl, Math.round(pEscalation) === secs, (_e, cx) => this.cfgAction(`cfg-esc-${secs}`, `Escalation ${lbl}`, ["config", "proactive", "--proposal-escalation", String(secs)], cx)),
                  ),
                ),
            ),
        }),
      )
      .child(
        card(t, {
          title: "Release Auto-Deploy",
          accent: relTone,
          right: cardRight(t, "~/.config/factory/releases.json · synced to workers"),
          body: v_flex()
            .gap(8)
            .child(
              h_flex()
                .gap(8)
                .flex_wrap()
                .items_center()
                .child(toggleBtn("cfg-rel-dev", "Auto-deploy Dev", relDev, ["config", "releases", "--dev", relDev ? "false" : "true"], { onTone: c.ok }))
                .child(toggleBtn("cfg-rel-prod", "Auto-deploy Prod", relProd, ["config", "releases", "--prod", relProd ? "false" : "true"], { onTone: c.warn }))
                .child(toggleBtn("cfg-rel-bypass", "Bypass Risk Gates", relBypass, ["config", "releases", "--bypass-risk", relBypass ? "false" : "true"], { onTone: c.alert }))
                .child(toggleBtn("cfg-rel-remediate", "Auto-Remediate Failures", relRemediate, ["config", "releases", "--auto-remediate", relRemediate ? "false" : "true"], { onTone: c.teal })),
            )
            .child(
              div()
                .text_size(11)
                .text_color(t.dim)
                .child("Automatically runs kube-lvl47 bump-image.sh when post-merge CI is green instead of asking HQ approval. Risk gates pause on db-migration, env-or-config, or hold:true unless bypassed."),
            ),
        }),
      )
      .child(
        card(t, {
          title: `Hosts — Master HQ & Worker Lane Limits (${hosts.length})`,
          accent: hosts.some((h) => !h.online) ? c.warn : t.accent,
          right: cardRight(t, "Total (fleet.json) ≥ Auto ≥ Work (idle-slot) · Held cap"),
          body: v_flex()
            .gap(8)
            .child(
              hosts.length
                ? v_flex().gap(8).children(hosts.map((h) => this.hostConfigRow(t, c, h)))
                : emptyState(t, "No fleet hosts configured", "run factory-ctl fleet init to register workers"),
            )
            .child(
              h_flex()
                .gap(8)
                .flex_wrap()
                .items_center()
                .pt(4)
                .child(div().text_size(11).text_color(t.dim).child("HQ fleet"))
                .child(
                  toggleBtn(
                    "cfg-fl-disc",
                    "Auto-discover hc",
                    Boolean(fl.auto_discover_hc),
                    ["config", "fleet", "--auto-discover", fl.auto_discover_hc ? "false" : "true"],
                    { onTone: c.info },
                  ),
                )
                .child(div().w(6))
                .child(div().text_size(11).text_color(t.dim).child("poll timeout"))
                .children(
                  [10, 15, 25, 45].map((secs) =>
                    this.chip(
                      t,
                      `cfg-flt-${secs}`,
                      `${secs}s`,
                      Math.round(num(fl.poll_timeout_s, 10)) === secs,
                      (_e, cx) => this.cfgAction(`cfg-flt-${secs}`, `Fleet poll timeout ${secs}s`, ["config", "fleet", "--poll-timeout", String(secs)], cx),
                    ),
                  ),
                ),
            ),
        }),
      )
      .child(
        h_flex()
          .gap(14)
          .items_start()
          .child(
            card(t, {
              title: "Kube-Watch Settings",
              accent: kwTone,
              grow: true,
              right: kw && Array.isArray(kw.clusters) && kw.clusters.length ? cardRight(t, `clusters: ${kw.clusters.join(", ")}`) : null,
              body: kw
                ? v_flex()
                    .gap(10)
                    .child(
                      h_flex()
                        .gap(6)
                        .flex_wrap()
                        .child(toggleBtn("cfg-kw-en", "Enabled", Boolean(kw.enabled), ["config", "kube-watch", "--enabled", kw.enabled ? "false" : "true"]))
                        .child(toggleBtn("cfg-kw-pa", "Paused", Boolean(kw.paused), ["config", "kube-watch", "--paused", kw.paused ? "false" : "true"], { onTone: c.warn }))
                        .child(toggleBtn("cfg-kw-al", "Alerts", Boolean(kw.watch_alerts), ["config", "kube-watch", "--watch-alerts", kw.watch_alerts ? "false" : "true"], { onTone: c.info }))
                        .child(toggleBtn("cfg-kw-rn", "Renovate", Boolean(kw.watch_renovate), ["config", "kube-watch", "--watch-renovate", kw.watch_renovate ? "false" : "true"], { onTone: c.info }))
                        .child(toggleBtn("cfg-kw-cv", "CVEs", Boolean(kw.watch_cves), ["config", "kube-watch", "--watch-cves", kw.watch_cves ? "false" : "true"], { onTone: c.info }))
                        .child(toggleBtn("cfg-kw-ac", "Auto-close", Boolean(kw.auto_close_resolved_alerts), ["config", "kube-watch", "--auto-close", kw.auto_close_resolved_alerts ? "false" : "true"], { onTone: c.ok }))
                        .child(toggleBtn("cfg-kw-jv", "Use Jev", Boolean(kw.use_jev), ["config", "kube-watch", "--use-jev", kw.use_jev ? "false" : "true"], { onTone: c.violet }))
                        .child(toggleBtn("cfg-kw-fl", "Use Flash", Boolean(kw.use_flash), ["config", "kube-watch", "--use-flash", kw.use_flash ? "false" : "true"], { onTone: c.teal })),
                    )
                    .child(
                      h_flex()
                        .gap(6)
                        .flex_wrap()
                        .items_center()
                        .child(div().text_size(11).text_color(t.dim).child("mode"))
                        .children(
                          ["propose", "propose_and_renovate", "auto_safe"].map((m) =>
                            this.chip(
                              t,
                              `cfg-kwm-${m}`,
                              words(m),
                              kw.mode === m,
                              (_e, cx) => this.cfgAction(`cfg-kwm-${m}`, `Kube-watch mode ${m}`, ["config", "kube-watch", "--mode", m], cx),
                              c.teal,
                            ),
                          ),
                        )
                        .child(div().w(8))
                        .child(
                          this.cfgStepper(t, c, "cfg-kw-beads", "Max beads/tick", num(kw.max_beads_per_tick, 5), {
                            inputValue: num(kw.max_beads_per_tick, 5),
                            min: 1,
                            decDisabled: num(kw.max_beads_per_tick, 5) <= 1,
                            incDisabled: num(kw.max_beads_per_tick, 5) >= 20,
                            onCommit: (v, cx) =>
                              this.cfgAction("cfg-kw-beads-set", `Kube-watch max beads ${v}`, ["config", "kube-watch", "--max-beads", String(v)], cx),
                            onDec: (_e, cx) =>
                              this.cfgAction("cfg-kw-beads-dec", `Kube-watch max beads ${Math.max(1, num(kw.max_beads_per_tick, 5) - 1)}`, ["config", "kube-watch", "--max-beads", String(Math.max(1, num(kw.max_beads_per_tick, 5) - 1))], cx),
                            onInc: (_e, cx) =>
                              this.cfgAction("cfg-kw-beads-inc", `Kube-watch max beads ${num(kw.max_beads_per_tick, 5) + 1}`, ["config", "kube-watch", "--max-beads", String(num(kw.max_beads_per_tick, 5) + 1)], cx),
                          }),
                        ),
                    )
                : emptyState(t, "Kube-Watch config unavailable", "run factory-ctl kube-watch init to create it"),
            }),
          )
          .child(
            card(t, {
              title: `Jev Gates (${activeGateCount}/${gateEntries.length} active)`,
              accent: activeGateCount ? c.ok : t.dim,
              grow: true,
              right: cardRight(t, "~/.config/factory/gates.json"),
              body: gateEntries.length
                ? h_flex()
                    .gap(6)
                    .flex_wrap()
                    .children(
                      gateEntries.map(([name, on]) =>
                        this.button(t, `cfg-gate-${name}`, `${on ? "●" : "○"} ${words(name)}`, {
                          tone: on ? c.ok : t.dim,
                          disabled: busy,
                          onClick: (_e, cx) => this.cfgAction(`cfg-gate-${name}`, `Gate ${name} ${on ? "off" : "on"}`, ["config", "gate", name, "toggle"], cx),
                        }),
                      ),
                    )
                : emptyState(t, "No Jev gates reported", "gates are read from ~/.config/factory/gates.json"),
            }),
          ),
      )
      .child(
        card(t, {
          title: "Niche Researcher",
          accent: nrPresent ? (nrCrawlHealth ? nrCrawlTone : nrTone) : t.dim,
          right: cardRight(t, nrCfg?.base_url ? String(nrCfg.base_url) : "~/.config/factory/niche-researcher.json"),
          body: nrPresent
            ? v_flex()
                .gap(10)
                .child(
                  h_flex()
                    .gap(6)
                    .flex_wrap()
                    .items_center()
                    .child(toggleBtn("cfg-nr-en", "Enabled", nrEnabled, ["niche-research", "init", nrEnabled ? "--disabled" : "--enable"]))
                    .child(toggleBtn("cfg-nr-pa", "Paused", nrPaused, ["niche-research", nrPaused ? "resume" : "pause"], { onTone: c.warn }))
                    .child(
                      this.button(t, "cfg-nr-tick", "Tick now", {
                        tone: c.info,
                        disabled: busy,
                        onClick: (_e, cx) => this.cfgAction("cfg-nr-tick", "Niche research tick", ["niche-research", "tick"], cx),
                      }),
                    )
                    .child(div().w(6))
                    .child(pill(`region ${nrRegion}`, c.info, { size: 10 }))
                    .child(pill(nrTokenOk ? "token ok" : "token missing", nrTokenOk ? c.ok : c.warn, { size: 10 }))
                    .when(Boolean(nr?.wake_pending), (el) => el.child(pill("wake pending", c.violet, { size: 10 }))),
                )
                .child(
                  h_flex()
                    .gap(12)
                    .flex_wrap()
                    .items_center()
                    .text_size(11)
                    .child(div().text_color(t.dim).child(`cron: ${nrCron}`))
                    .child(div().text_color(t.foreground).child(`next: ${nrNextFire}`))
                    .when(Boolean(nr?.last_run_at), (el) =>
                      el.child(div().text_color(t.dim).child(`last run: ${fmtIsoAgo(nr.last_run_at)}`)),
                    )
                    .when(Boolean(nr?.worker_id), (el) => el.child(div().text_color(t.dim).child(`worker: ${nr.worker_id}`))),
                )
                .child(
                  v_flex()
                    .p(8)
                    .gap(6)
                    .rounded(6)
                    .bg(t.raised)
                    .border_1()
                    .border_color(t.border)
                    .child(
                      h_flex()
                        .gap(8)
                        .flex_wrap()
                        .items_center()
                        .child(div().text_size(10).font_medium().text_color(t.dim).child("LAST CRAWL HEALTH"))
                        .when(Boolean(nrCrawl), (el) =>
                          el
                            .child(pill(nrCrawlHealth || "unknown", nrCrawlTone, { size: 10 }))
                            .child(div().text_size(11).text_color(t.foreground).child(`${num(nrCrawl.signals_crawled)} signals`))
                            .child(div().text_size(11).text_color(t.dim).child(`${num(nrCrawl.keywords_added)} keywords`))
                            .child(div().text_size(11).text_color(t.dim).child(`${num(nrCrawl.competitors_added)} competitors`))
                            .child(div().text_size(11).text_color(c.ok).child(`${num(nrCrawl.sources_ok_count, nrSourcesOk.length)} ok`))
                            .child(
                              div()
                                .text_size(11)
                                .text_color(num(nrCrawl.crawl_errors_count, nrCrawlErrors.length) > 0 ? c.warn : t.dim)
                                .child(`${num(nrCrawl.crawl_errors_count, nrCrawlErrors.length)} err`),
                            )
                            .when(nrCrawl.duration_ms !== undefined && nrCrawl.duration_ms !== null, (e2) =>
                              e2.child(div().text_size(11).text_color(t.dim).child(`${num(nrCrawl.duration_ms)} ms`)),
                            ),
                        )
                        .when(!nrCrawl, (el) => el.child(div().text_size(11).text_color(t.dim).child("No crawl telemetry recorded yet"))),
                    )
                    .when(nrSourcesOk.length > 0, (el) =>
                      el.child(div().text_size(10).text_color(t.dim).child(`sources ok: ${nrSourcesOk.join(", ")}`)),
                    )
                    .when(nrCrawlErrors.length > 0, (el) =>
                      el.child(
                        div()
                          .text_size(10)
                          .text_color(c.warn)
                          .child(`errors: ${nrCrawlErrors.slice(0, 3).map((err) => String(err).slice(0, 140)).join(" · ")}`),
                      ),
                    ),
                )
                .child(
                  h_flex()
                    .gap(12)
                    .items_start()
                    .flex_wrap()
                    .child(
                      v_flex()
                        .flex_1()
                        .min_w(220)
                        .gap(4)
                        .child(
                          h_flex()
                            .gap(6)
                            .items_center()
                            .child(div().text_size(10).font_medium().text_color(t.dim).child("PROMOTIONS"))
                            .child(pill(`${num(nrPromos.total)} total`, num(nrPromos.total) > 0 ? c.violet : t.dim, { size: 10 })),
                        )
                        .when(nrPromoRecent.length === 0, (el) =>
                          el.child(div().text_size(11).text_color(t.dim).child("No promotions recorded yet")),
                        )
                        .children(
                          nrPromoRecent.map((pr, idx) =>
                            h_flex()
                              .id(`cfg-nr-promo-${idx}`)
                              .gap(6)
                              .text_size(11)
                              .child(div().text_color(c.violet).child(String(pr.issue_id || pr.cluster_id || "promo")))
                              .when(Boolean(pr.repo), (el) => el.child(div().text_color(t.dim).child(String(pr.repo))))
                              .child(div().text_color(t.foreground).child(String(pr.title || pr.idempotency_key || ""))),
                          ),
                        ),
                    )
                    .child(
                      v_flex()
                        .flex_1()
                        .min_w(260)
                        .gap(4)
                        .child(div().text_size(10).font_medium().text_color(t.dim).child("RECENT JOBS"))
                        .when(nrRecentJobs.length === 0, (el) =>
                          el.child(div().text_size(11).text_color(t.dim).child("No recent jobs recorded")),
                        )
                        .children(
                          nrRecentJobs.map((job, idx) => {
                            const jOk = Boolean(job.ok);
                            const jErrCnt = num(job.crawl_errors_count);
                            const jOkCnt = num(job.sources_ok_count);
                            return h_flex()
                              .id(`cfg-nr-job-${idx}`)
                              .gap(6)
                              .flex_wrap()
                              .text_size(11)
                              .child(pill(jOk ? "ok" : "err", jOk ? c.ok : c.alert, { size: 9 }))
                              .child(div().text_color(t.foreground).child(String(job.region_code || "—")))
                              .child(div().text_color(t.dim).child(`${num(job.opportunities_created)} opps`))
                              .when(job.sources_ok_count !== undefined || job.crawl_errors_count !== undefined, (el) =>
                                el.child(div().text_color(jErrCnt > 0 ? c.warn : t.dim).child(`${jOkCnt} src / ${jErrCnt} err`)),
                              )
                              .when(Boolean(job.job_id), (el) => el.child(div().text_color(t.dim).child(String(job.job_id))))
                              .when(Boolean(job.error), (el) => el.child(div().text_color(c.warn).child(String(job.error).slice(0, 80))));
                          }),
                        ),
                    ),
                )
            : emptyState(t, "Niche Researcher config unavailable", "run factory-ctl niche-research init to create it"),
        }),
      );
  }
}
