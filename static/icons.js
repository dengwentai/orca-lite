import { escapeHtml } from "./markdown.js";

export const STATUS_LABEL = {
  running: "Working",
  needs_input: "Needs You",
  idle: "Ready",
  exited: "Exited",
};

export function renderIcon(id, { size = 14, cls = "" } = {}) {
  const classAttr = cls ? ` class="${cls}"` : "";
  return `<svg${classAttr} width="${size}" height="${size}" aria-hidden="true"><use href="./icons.svg#${id}"></use></svg>`;
}

export function renderAgentIcon(agentType, size = 12) {
  const kind = String(agentType || "").toLowerCase();
  if (kind === "claude") {
    return renderIcon("icon-claude", { size, cls: "agent-svg agent-claude" });
  }
  if (kind === "codex") {
    return renderIcon("icon-codex", { size, cls: "agent-svg agent-codex" });
  }
  if (kind === "shell") {
    return renderIcon("icon-shell", { size, cls: "agent-svg agent-shell" });
  }
  return renderIcon("icon-custom", { size, cls: "agent-svg agent-custom" });
}

export function renderStatusGlyph(status, { withDataAttr = false } = {}) {
  const normalized = status || "idle";
  const attr = withDataAttr ? ` data-pane-dot data-status-key="${escapeHtml(normalized)}"` : "";
  if (normalized === "running") {
    return `<span class="status-glyph status-running" title="Working"${attr}>${renderIcon("icon-spinner", { size: 11 })}</span>`;
  }
  return `<span class="status-dot status-${escapeHtml(normalized)}" title="${escapeHtml(STATUS_LABEL[normalized] || normalized)}"${attr}></span>`;
}

export const FILE_ICON_SVG = renderIcon("icon-file", { size: 12, cls: "tool-svg" });
export const CHEVRON_SVG = renderIcon("icon-chevron-right", { size: 11, cls: "chat-chevron" });
export const SPINNER_SVG = renderIcon("icon-spinner", { size: 13, cls: "chat-spinner-svg" });
export const FORK_ICON_SVG = renderIcon("icon-fork", { size: 11 });
