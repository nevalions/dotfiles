import { View, div, image } from "gpui-kit";
import { v_flex, h_flex } from "gpui-base";
import { agents, checking, closeOverlay, panes, playSound, props, run, settings, terminals, theme } from "herdr";

const DOT = { error: "blocked", warning: "working", success: "done", info: "accent" };
const PERM_COLOR = "#fab387";
const FACTORY_AGENT_NAME_RE = /^(?:brain|build|orch)-|^(?:ceo|proactive)$/i;
const FACTORY_SPACE_NAMES = new Set(["factory-hq", "factory-proactive", "factory-worker", "factory-decisions", "factory-deployments"]);

export function classifyPermissionToast(p) {
  const level = String(p?.level ?? "").trim().toLowerCase();
  const title = String(p?.title ?? "").trim();
  const isPerm =
    level === "permission" ||
    /^(?:\[[^\]]+\]\s*)?(?:🔑\s*)?(?:permission needed\b|\[perm\]|.*\bneeds permission\b)/i.test(title);
  return { isPermission: isPerm };
}

function isFactoryTerminal(addr, termMap, spaceName = null, paneName = null) {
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

export function classifyAgentDoneToast(p, ctx = {}) {
  const actionName = p?.action?.name;
  const isAutoDone =
    p?.level === "success" &&
    (actionName === "pane.focus" || actionName === "agent.focus") &&
    /\bfinished\b/i.test(String(p?.title ?? ""));
  if (!isAutoDone) return { isAutoDone: false, isFactory: false };

  const args = p?.action?.args ?? {};
  const targetTerm = args.terminal;
  const targetPane = args.pane;
  const agList = ctx.agents ?? agents();
  const termList = ctx.terminals ?? terminals();
  const paneList = ctx.panes ?? panes();
  const termMap = new Map(termList.map((t) => [t.address, t]));
  const ag = agList.find((a) => (targetTerm && a.address === targetTerm) || (targetPane && a.pane === targetPane));
  const paneObj = targetPane ? paneList.find((pn) => pn.pane === targetPane) : null;
  const addr = ag?.address ?? targetTerm ?? paneObj?.terminal ?? null;
  const paneName = ag?.pane_name ?? paneObj?.name ?? null;
  const isFactory = isFactoryTerminal(addr, termMap, ag?.space_name ?? null, paneName);
  return { isAutoDone: true, isFactory };
}

export default class ToastPlus extends View {
  init(_props, cx) {
    this.suppressed = false;
    this.copied = false;
    const p = props() ?? {};
    const { isAutoDone, isFactory } = classifyAgentDoneToast(p);
    if (isAutoDone && isFactory) {
      this.suppressed = true;
      if (!checking() && p.overlay) {
        try {
          closeOverlay(p.overlay);
        } catch {}
        cx?.timer?.after?.(0, () => {
          try {
            closeOverlay(p.overlay);
          } catch {}
        });
      }
      return;
    }
    if (isAutoDone && !checking() && settings()?.sounds?.enabled !== false) {
      try {
        playSound("sounds/done.mp3");
      } catch {}
    }
  }

  render(_cx) {
    if (this.suppressed) return div();
    const t = theme();
    const p = props() ?? {};
    const login = /^([a-z0-9][a-z0-9_.-]{0,31}) needs login; run hc machine login \1$/.exec(p.body ?? "");
    const command = login ? `hc machine login ${login[1]}` : null;
    const { isPermission } = classifyPermissionToast(p);
    const text = (value) => (p.fitHeight
      ? div().child(value)
      : div().truncate().child(typeof value === "string" ? value.split("\n", 1)[0] : value));
    return h_flex()
      .id("toast")
      .when(p.fitHeight, (el) => el.w_full().min_h(70).flex_none().py(12))
      .when(!p.fitHeight, (el) => el.size_full())
      .px(18)
      .gap(12)
      .items_center()
      .bg(t.popover)
      .when(isPermission, (el) => el.border_l(3).border_color(PERM_COLOR))
      .cursor_pointer()
      .hover((s) => s.bg(t.hover))
      .on_click(() => {
        if (p.action?.name) run(p.action.name, p.action.args ?? {});
        closeOverlay(p.overlay);
      })
      .when(isPermission, (el) =>
        el.child(
          div()
            .flex_none()
            .px(6)
            .py(2)
            .rounded(5)
            .bg(PERM_COLOR + "28")
            .text_size(10)
            .font_bold()
            .text_color(PERM_COLOR)
            .child("PERM"),
        ),
      )
      .when(!isPermission, (el) =>
        el.child(p.icon ? image(p.icon).w(18).h(18).flex_none() : div().size(8).rounded(4).flex_none().bg(t[DOT[p.level] ?? "accent"])),
      )
      .child(
        v_flex()
          .flex_1()
          .overflow_hidden()
          .child(text(login ? `${login[1]} needs a login: run` : p.title ?? "").font_semibold().text_size(13).text_color(t.foreground))
          .when(!login && Boolean(p.body), (el) => el.child(text(p.body).text_size(12).text_color(t.muted)))
          .when(Boolean(login), (el) => el.child(h_flex().gap(8).items_center()
            .child(div().flex_1().min_w(0).truncate().tooltip(command).text_size(12).text_color(t.muted).child(command))
            .child(div().id("toast-login-copy").flex_none().px(6).py(3).rounded(4).bg(t.raised)
              .text_size(12).text_color(t.foreground).cursor_pointer().hover((s) => s.bg(t.hover))
              .on_click((_e, cx) => { cx.stop_propagation(); cx.write_to_clipboard(command); this.copied = true; cx.notify(); })
              .child(this.copied ? "Copied" : "Copy")))),
      );
  }
}
