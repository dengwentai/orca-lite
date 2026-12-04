import { STATUS_LABEL, renderIcon } from "./icons.js";
import { getDocumentTheme, readBoolPref, writeBoolPref } from "./ui_utils.js";

const THEME_STORAGE_KEY = "orca_lite_theme";
const INSPECTOR_WIDTH_STORAGE_KEY = "orca.inspectorWidth";
const SHOW_ARCHIVED_STORAGE_KEY = "orca_lite_show_archived_v1";
const INSPECTOR_MIN_WIDTH = 300;
const INSPECTOR_MAX_WIDTH = 780;

export const LAYOUT_CAPACITY = {
  single: 1,
  split2: 2,
  grid4: 4,
};

const ARCHIVE_SVG = renderIcon("icon-archive", { size: 11 });
const UNARCHIVE_SVG = renderIcon("icon-unarchive", { size: 11 });

export const state = {
  theme: getDocumentTheme(),
  sidebarCollapsed: false,
  authLocked: false,
  health: {
    version: "",
    tmux_available: false,
    detected_agents: [],
    cli_capabilities: {},
    gateway_env: {},
  },
  settings: {
    orca_ctl_enabled: true,
  },
  togglingOrcaCtl: false,
  repos: [],
  activeWorktreeId: null,
  activeSessionId: null,
  activeItemId: null,
  openFilesByWorktree: new Map(),
  visibleIdsByWorktree: new Map(),
  renaming: null,
  layoutMode: "single",
  inspectorOpen: true,
  fleetRefreshTimer: null,
  fleetRefreshSeq: 0,
  fleetLoaded: false,
  showArchived: readBoolPref(SHOW_ARCHIVED_STORAGE_KEY, false),
  archivingSessionIds: new Set(),
};

export const dom = {
  authOverlay: document.getElementById("auth-overlay"),
  authForm: document.getElementById("auth-form"),
  authTokenInput: document.getElementById("auth-token-input"),
  authError: document.getElementById("auth-error"),
  authThemeBtn: document.getElementById("auth-theme-btn"),
  appShell: document.getElementById("app-shell"),
  appVersion: document.getElementById("app-version"),
  themeToggleBtn: document.getElementById("theme-toggle-btn"),
  footerThemeBtn: document.getElementById("footer-theme-btn"),
  footerOrcaCtlBtn: document.getElementById("footer-orca-ctl-btn"),
  themeModeLabel: document.getElementById("theme-mode-label"),
  sidebarCollapseBtn: document.getElementById("sidebar-collapse-btn"),
  sidebarExpandBtn: document.getElementById("sidebar-expand-btn"),
  sidebarSearchInput: document.getElementById("sidebar-search-input"),
  addRepoBtn: document.getElementById("add-repo-btn"),
  toggleArchivedBtn: document.getElementById("toggle-archived-btn"),
  archivedCountBadge: document.getElementById("archived-count-badge"),
  refreshFleetBtn: document.getElementById("refresh-fleet-btn"),
  needsYouStrip: document.getElementById("needs-you-strip"),
  needsYouCount: document.getElementById("needs-you-count"),
  needsYouList: document.getElementById("needs-you-list"),
  unreadDoneStrip: document.getElementById("unread-done-strip"),
  unreadDoneCount: document.getElementById("unread-done-count"),
  unreadDoneList: document.getElementById("unread-done-list"),
  workingStrip: document.getElementById("working-strip"),
  workingStripToggle: document.getElementById("working-strip-toggle"),
  workingCount: document.getElementById("working-count"),
  workingList: document.getElementById("working-list"),
  workspaceUnreadWrap: document.getElementById("workspace-unread-wrap"),
  workspaceUnreadPill: document.getElementById("workspace-unread-pill"),
  workspaceUnreadPopover: document.getElementById("workspace-unread-popover"),
  repoList: document.getElementById("repo-list"),
  detectedAgentsRow: document.getElementById("detected-agents-row"),
  tmuxBadge: document.getElementById("tmux-badge"),
  envModalBtn: document.getElementById("env-modal-btn"),
  worktreeBreadcrumb: document.getElementById("worktree-breadcrumb"),
  agentLauncher: document.getElementById("agent-launcher"),
  launchCustomBtn: document.getElementById("launch-custom-btn"),
  inspectorToggleBtn: document.getElementById("inspector-toggle-btn"),
  sessionTabs: document.getElementById("session-tabs"),
  sessionTabsScrollLeft: document.getElementById("session-tabs-scroll-left"),
  sessionTabsScrollRight: document.getElementById("session-tabs-scroll-right"),
  quickSendToggle: document.getElementById("quick-send-toggle"),
  terminalEmpty: document.getElementById("terminal-empty"),
  emptyStateTitle: document.getElementById("empty-state-title"),
  emptyStateDesc: document.getElementById("empty-state-desc"),
  emptyActions: document.getElementById("empty-actions"),
  terminalGrid: document.getElementById("terminal-grid"),
  quickSendBar: document.getElementById("quick-send-bar"),
  quickSendForm: document.getElementById("quick-send-form"),
  quickSendInput: document.getElementById("quick-send-input"),
  quickSendSubmitToggle: document.getElementById("quick-send-submit-toggle"),
  inspectorPanel: document.getElementById("inspector-panel"),
  inspectorResizer: document.getElementById("inspector-resizer"),
  inspectorBody: document.getElementById("inspector-body"),
  commitBar: document.getElementById("commit-bar"),
  commitMessageInput: document.getElementById("commit-message-input"),
  addRepoForm: document.getElementById("add-repo-form"),
  repoPathInput: document.getElementById("repo-path-input"),
  worktreeModalTitle: document.getElementById("worktree-modal-title"),
  worktreeForm: document.getElementById("worktree-form"),
  wtRepoIdInput: document.getElementById("wt-repo-id-input"),
  wtRepoNameDisplay: document.getElementById("wt-repo-name-display"),
  wtBranchInput: document.getElementById("wt-branch-input"),
  wtBaseInput: document.getElementById("wt-base-input"),
  wtAgentSelect: document.getElementById("wt-agent-select"),
  customCmdForm: document.getElementById("custom-cmd-form"),
  customCmdInput: document.getElementById("custom-cmd-input"),
  customTitleInput: document.getElementById("custom-title-input"),
  importCliSubtitle: document.getElementById("import-cli-subtitle"),
  importCliList: document.getElementById("import-cli-list"),
  envModalContent: document.getElementById("env-modal-content"),
  closeSessionModal: document.getElementById("close-session-modal"),
  closeSessionTarget: document.getElementById("close-session-target"),
  closeSessionWarning: document.getElementById("close-session-warning"),
  closeSessionCancelBtn: document.getElementById("close-session-cancel-btn"),
  closeSessionConfirmBtn: document.getElementById("close-session-confirm-btn"),
  closeSessionDismissBtn: document.getElementById("close-session-dismiss-btn"),
  confirmActionModal: document.getElementById("confirm-action-modal"),
  confirmActionTitle: document.getElementById("confirm-action-title"),
  confirmActionBody: document.getElementById("confirm-action-body"),
  confirmActionCancelBtn: document.getElementById("confirm-action-cancel-btn"),
  confirmActionOkBtn: document.getElementById("confirm-action-ok-btn"),
  confirmActionDismissBtn: document.getElementById("confirm-action-dismiss-btn"),
  toastContainer: document.getElementById("toast-container"),
};

export function defaultModeForAgent(agentType) {
  return agentType === "claude" || agentType === "codex" ? "chat" : "terminal";
}

export function setShowArchived(value) {
  state.showArchived = Boolean(value);
  writeBoolPref(SHOW_ARCHIVED_STORAGE_KEY, state.showArchived);
}

export function getArchiveButtonMeta(session) {
  const isArchived = Boolean(session && session.archived);
  const status = (session && session.status) || "idle";
  const isActiveTurn = status === "running" || status === "needs_input";
  const disabled = !isArchived && isActiveTurn;
  const title = isArchived
    ? "Unarchive session"
    : isActiveTurn
      ? "Stop the active session before archiving"
      : "Archive session";
  return {
    isArchived,
    disabled,
    title,
    icon: isArchived ? UNARCHIVE_SVG : ARCHIVE_SVG,
  };
}

export function getDisplaySessionStatus(session) {
  const raw = (session && session.status) || "idle";
  if (session && session.agent_type === "shell" && raw !== "exited") {
    return "idle";
  }
  return raw;
}

export function getPaneStatusLabel(session, status) {
  if (status === "exited") {
    return session && session.exit_code !== null && session.exit_code !== undefined
      ? `Exited (${session.exit_code})`
      : STATUS_LABEL.exited;
  }
  if (session && session.agent_type === "shell") {
    return "";
  }
  return STATUS_LABEL[status] || status;
}

export function resolveWorktreeStatus(sessions) {
  if (!sessions || sessions.length === 0) {
    return "empty";
  }
  const statuses = sessions.map((s) => getDisplaySessionStatus(s));
  if (statuses.includes("needs_input")) {
    return "needs_input";
  }
  if (statuses.includes("running")) {
    return "running";
  }
  if (statuses.includes("idle")) {
    return "idle";
  }
  return "exited";
}

export function applyTheme(theme, { persist = true } = {}) {
  const next = theme === "light" ? "light" : "dark";
  state.theme = next;
  document.documentElement.dataset.theme = next;
  if (persist) {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {}
  }
  const nextLabel = next === "dark" ? "Switch to Light theme" : "Switch to Dark theme";
  dom.themeToggleBtn.title = nextLabel;
  dom.footerThemeBtn.title = nextLabel;
  dom.themeModeLabel.textContent = next === "dark" ? "Dark" : "Light";
  return next;
}

export function clampInspectorWidth(width) {
  return Math.min(INSPECTOR_MAX_WIDTH, Math.max(INSPECTOR_MIN_WIDTH, Math.round(width)));
}

export function applyInspectorWidth(width, { persist = true } = {}) {
  const numeric = Number(width);
  if (!Number.isFinite(numeric)) {
    return;
  }
  const clamped = clampInspectorWidth(numeric);
  dom.appShell.style.setProperty("--inspector-width", `${clamped}px`);
  if (persist) {
    try {
      window.localStorage.setItem(INSPECTOR_WIDTH_STORAGE_KEY, String(clamped));
    } catch {}
  }
}

export function initInspectorWidth() {
  try {
    const saved = window.localStorage.getItem(INSPECTOR_WIDTH_STORAGE_KEY);
    if (saved !== null) {
      applyInspectorWidth(Number(saved), { persist: false });
    }
  } catch {}
}

export function setSidebarCollapsed(collapsed) {
  state.sidebarCollapsed = Boolean(collapsed);
  dom.appShell.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
  dom.sidebarExpandBtn.classList.toggle("hidden", !state.sidebarCollapsed);
}

export function showToast(message, kind = "info") {
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  dom.toastContainer.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, 3600);
}

export function getAllWorktrees() {
  const result = [];
  for (const repo of state.repos) {
    for (const wt of repo.worktrees || []) {
      result.push({ repo, worktree: wt });
    }
  }
  return result;
}

export function getActiveContext() {
  for (const entry of getAllWorktrees()) {
    if (entry.worktree.id === state.activeWorktreeId) {
      return entry;
    }
  }
  return null;
}

export function getAllSessions() {
  const sessions = [];
  for (const { repo, worktree } of getAllWorktrees()) {
    for (const session of worktree.sessions || []) {
      sessions.push({ repo, worktree, session });
    }
  }
  return sessions;
}

export function findSessionEntryById(sessionId) {
  if (!sessionId) {
    return null;
  }
  for (const entry of getAllSessions()) {
    if (entry.session.id === sessionId) {
      return entry;
    }
  }
  return null;
}

export function findSessionById(sessionId) {
  const entry = findSessionEntryById(sessionId);
  return entry ? entry.session : null;
}

export function isSessionVisibleByFilter(session) {
  return Boolean(session) && (state.showArchived || !session.archived);
}

export function getAllArchivedSessionCount() {
  let count = 0;
  for (const { session } of getAllSessions()) {
    if (session.archived) {
      count += 1;
    }
  }
  return count;
}

export function getActiveWorktreeSessions() {
  const ctx = getActiveContext();
  return ctx ? (ctx.worktree.sessions || []).filter((s) => isSessionVisibleByFilter(s)) : [];
}

export function getOpenFilesForWorktree(worktreeId) {
  if (!worktreeId) {
    return [];
  }
  return state.openFilesByWorktree.get(worktreeId) || [];
}

export function getActiveWorktreeItems() {
  const sessions = getActiveWorktreeSessions().map((session) => ({
    id: session.id,
    kind: session.mode === "chat" ? "chat" : "terminal",
    session,
  }));
  const files = getOpenFilesForWorktree(state.activeWorktreeId);
  return [...sessions, ...files];
}

export function getWorktreeVisibleIds(worktreeId, items, capacity) {
  const validIds = new Set(items.map((it) => it.id));
  const stored = state.visibleIdsByWorktree.get(worktreeId) || [];
  const next = [];
  for (const id of stored) {
    if (validIds.has(id) && !next.includes(id)) {
      next.push(id);
    }
    if (next.length >= capacity) {
      break;
    }
  }
  for (const item of items) {
    if (next.length >= capacity) {
      break;
    }
    if (!next.includes(item.id)) {
      next.push(item.id);
    }
  }
  return next;
}

export function ensureItemVisible(itemId, { companionId = null } = {}) {
  const wtId = state.activeWorktreeId;
  if (!wtId || !itemId) {
    return;
  }
  const items = getActiveWorktreeItems();
  if (!items.some((it) => it.id === itemId)) {
    return;
  }
  const capacity = LAYOUT_CAPACITY[state.layoutMode] || 1;
  const current = getWorktreeVisibleIds(wtId, items, capacity);

  if (current.includes(itemId)) {
    state.visibleIdsByWorktree.set(wtId, current);
    return;
  }

  if (capacity <= 1) {
    state.visibleIdsByWorktree.set(wtId, [itemId]);
    return;
  }

  if (current.length < capacity) {
    state.visibleIdsByWorktree.set(wtId, [...current, itemId]);
    return;
  }

  const next = [...current];
  let replaceIdx = next.length - 1;
  if (companionId && next[replaceIdx] === companionId) {
    for (let i = next.length - 1; i >= 0; i -= 1) {
      if (next[i] !== companionId) {
        replaceIdx = i;
        break;
      }
    }
  }
  next[replaceIdx] = itemId;
  state.visibleIdsByWorktree.set(wtId, next);
}

export function getVisibleItems() {
  const wtId = state.activeWorktreeId;
  const items = getActiveWorktreeItems();
  if (!wtId || items.length === 0) {
    return [];
  }
  const capacity = LAYOUT_CAPACITY[state.layoutMode] || 1;
  const byId = new Map(items.map((it) => [it.id, it]));
  let visibleIds = getWorktreeVisibleIds(wtId, items, capacity);
  if (state.activeItemId && byId.has(state.activeItemId) && !visibleIds.includes(state.activeItemId)) {
    ensureItemVisible(state.activeItemId, {
      companionId:
        state.activeSessionId && state.activeSessionId !== state.activeItemId
          ? state.activeSessionId
          : null,
    });
    visibleIds = getWorktreeVisibleIds(wtId, items, capacity);
  } else {
    state.visibleIdsByWorktree.set(wtId, visibleIds);
  }
  return visibleIds.map((id) => byId.get(id)).filter(Boolean);
}

export function getActiveFilePath() {
  const items = getOpenFilesForWorktree(state.activeWorktreeId);
  const found = items.find((f) => f.id === state.activeItemId);
  return found ? found.path : null;
}
