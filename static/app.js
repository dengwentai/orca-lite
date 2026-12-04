import { api, buildWsUrl, setUnauthorizedHandler } from "./api.js";
import { closeActiveImageLightbox } from "./chat_media.js";
import { ChatManager } from "./chat_view.js";
import { bindInspectorEvents, renderInspectorBody } from "./diff_review.js";
import { CodeViewerManager, createFileExplorerState } from "./file_viewer.js";
import { STATUS_LABEL, renderAgentIcon, renderIcon, renderStatusGlyph } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import { createModalsController } from "./modals.js";
import { createNotificationsController } from "./notifications.js";
import { TerminalManager } from "./terminal.js";
import {
  compactModelLabel,
  copyTextToClipboard,
  createWsReconnectController,
  getDocumentTheme,
} from "./ui_utils.js";

const THEME_STORAGE_KEY = "orca_web_theme";
const INSPECTOR_WIDTH_STORAGE_KEY = "orca.inspectorWidth";
const SHOW_ARCHIVED_STORAGE_KEY = "orca_web_show_archived_v1";
const SIDEBAR_COLLAPSE_STORAGE_KEY = "orca_web_sidebar_collapse_v1";
const WORKING_STRIP_EXPANDED_STORAGE_KEY = "orca_web_working_strip_expanded_v1";
const INSPECTOR_MIN_WIDTH = 300;
const INSPECTOR_MAX_WIDTH = 780;

const LAYOUT_CAPACITY = {
  single: 1,
  split2: 2,
  grid4: 4,
};

const PENCIL_SVG = renderIcon("icon-pencil", { size: 11 });
const ARCHIVE_SVG = renderIcon("icon-archive", { size: 11 });
const UNARCHIVE_SVG = renderIcon("icon-unarchive", { size: 11 });
const IMPORT_SVG = renderIcon("icon-import", { size: 11 });
const SIDEBAR_CHEVRON_SVG = renderIcon("icon-chevron-down", { size: 11, cls: "sidebar-chevron-svg" });
const FILE_TAB_SVG = renderIcon("icon-file", { size: 12, cls: "agent-svg" });

const state = {
  theme: getDocumentTheme(),
  sidebarCollapsed: false,
  searchQuery: "",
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
  lastScrolledTabItemId: null,
  openFilesByWorktree: new Map(),
  visibleIdsByWorktree: new Map(),
  renaming: null,
  layoutMode: "single",
  visibleGridKey: "",
  inspectorOpen: true,
  inspector: {
    tab: "changes",
    diffMode: "unstaged",
    diffWrap: false,
    collapsedDiffFiles: new Set(),
    selectedFilePath: null,
    gitStatus: null,
    diffFiles: [],
    diffLoaded: false,
    loading: false,
    requestSeq: 0,
    lastChangesRenderKey: null,
  },
  fileExplorer: createFileExplorerState(),
  fileExplorerSeq: 0,
  fileExplorerReqSeq: new Map(),
  fileSearchTimer: null,
  fileSearchSeq: 0,
  quickSendOpen: false,
  quickSendPending: false,
  eventsWs: null,
  eventsHasOpenedOnce: false,
  fleetRefreshTimer: null,
  fleetRefreshSeq: 0,
  fleetLoaded: false,
  unreadDoneBySession: new Map(),
  unreadPopoverOpen: false,
  showArchived: false,
  workingStripExpanded: false,
  archivingSessionIds: new Set(),
  collapsedRepoIds: new Set(),
  collapsedWorktreeIds: new Set(),
};

function readBoolPref(key, fallback = false) {
  try {
    const raw = window.localStorage.getItem(key);
    return raw === null ? fallback : raw === "1";
  } catch {
    return fallback;
  }
}

function writeBoolPref(key, value) {
  try {
    window.localStorage.setItem(key, value ? "1" : "0");
  } catch {}
}

state.showArchived = readBoolPref(SHOW_ARCHIVED_STORAGE_KEY, false);
state.workingStripExpanded = readBoolPref(WORKING_STRIP_EXPANDED_STORAGE_KEY, false);

function loadSidebarCollapseStore() {
  try {
    const raw = window.localStorage.getItem(SIDEBAR_COLLAPSE_STORAGE_KEY);
    if (!raw) {
      return;
    }
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object") {
      if (Array.isArray(parsed.repos)) {
        for (const id of parsed.repos) {
          if (typeof id === "string" && id.trim()) {
            state.collapsedRepoIds.add(id.trim());
          }
        }
      }
      if (Array.isArray(parsed.worktrees)) {
        for (const id of parsed.worktrees) {
          if (typeof id === "string" && id.trim()) {
            state.collapsedWorktreeIds.add(id.trim());
          }
        }
      }
    }
  } catch {}
}

function saveSidebarCollapseStore() {
  try {
    const payload = {
      repos: Array.from(state.collapsedRepoIds),
      worktrees: Array.from(state.collapsedWorktreeIds),
    };
    window.localStorage.setItem(SIDEBAR_COLLAPSE_STORAGE_KEY, JSON.stringify(payload));
  } catch {}
}

function expandSidebarPath({ repoId = "", worktreeId = "", expandSessions = false } = {}) {
  let changed = false;
  if (repoId && state.collapsedRepoIds.delete(repoId)) {
    changed = true;
  }
  if (expandSessions && worktreeId && state.collapsedWorktreeIds.delete(worktreeId)) {
    changed = true;
  }
  if (changed) {
    saveSidebarCollapseStore();
  }
  return changed;
}

function pruneSidebarCollapseState(validRepoIds, validWtIds) {
  let changed = false;
  for (const repoId of Array.from(state.collapsedRepoIds)) {
    if (!validRepoIds.has(repoId)) {
      state.collapsedRepoIds.delete(repoId);
      changed = true;
    }
  }
  for (const wtId of Array.from(state.collapsedWorktreeIds)) {
    if (!validWtIds.has(wtId)) {
      state.collapsedWorktreeIds.delete(wtId);
      changed = true;
    }
  }
  if (changed) {
    saveSidebarCollapseStore();
  }
}

function restoreSidebarButtonFocus(selector) {
  const nextBtn = dom.repoList.querySelector(selector);
  if (nextBtn && typeof nextBtn.focus === "function") {
    nextBtn.focus();
  }
}

function toggleRepoCollapse(repoId, { restoreFocus = false } = {}) {
  if (!repoId || state.searchQuery.trim()) {
    return;
  }
  if (state.collapsedRepoIds.has(repoId)) {
    state.collapsedRepoIds.delete(repoId);
  } else {
    state.collapsedRepoIds.add(repoId);
  }
  saveSidebarCollapseStore();
  renderSidebarRepos();
  if (restoreFocus) {
    restoreSidebarButtonFocus(`[data-action="toggle-repo-collapse"][data-repo-id="${CSS.escape(repoId)}"]`);
  }
}

function toggleWorktreeCollapse(worktreeId, { restoreFocus = false } = {}) {
  if (!worktreeId || state.searchQuery.trim()) {
    return;
  }
  if (state.collapsedWorktreeIds.has(worktreeId)) {
    state.collapsedWorktreeIds.delete(worktreeId);
  } else {
    state.collapsedWorktreeIds.add(worktreeId);
  }
  saveSidebarCollapseStore();
  renderSidebarRepos();
  if (restoreFocus) {
    restoreSidebarButtonFocus(
      `[data-action="toggle-worktree-collapse"][data-worktree-id="${CSS.escape(worktreeId)}"]`
    );
  }
}

loadSidebarCollapseStore();

const dom = {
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

const terminalManager = new TerminalManager({
  onStatus(sessionId, status, exitCode) {
    applySessionStatus(sessionId, status, exitCode);
  },
  onConnectionState(sessionId, connState) {
    updatePaneConnectionHint(sessionId, connState);
  },
  onAuthExpired() {
    if (!state.authLocked) {
      lockAuth("Session expired. Enter your token to unlock.");
    }
  },
  onSessionMissing(sessionId) {
    terminalManager.dispose(sessionId);
    scheduleFleetRefresh();
  },
});

const chatManager = new ChatManager({
  getAvailableModels(agentType) {
    const catalog = state.health && state.health.available_models;
    return catalog && Array.isArray(catalog[agentType]) ? catalog[agentType] : [];
  },
  getSessionById(sessionId) {
    return findSessionById(sessionId);
  },
  isOrcaCtlEnabled() {
    return state.settings.orca_ctl_enabled !== false;
  },
  onOpenSession(sessionId) {
    openDispatchedSession(sessionId);
  },
  async onSessionForked(forkedSession) {
    if (!forkedSession || !forkedSession.id) {
      return;
    }
    await refreshFleet();
    await selectWorktree(forkedSession.worktree_id || state.activeWorktreeId, forkedSession.id);
    showToast(`Forked to "${forkedSession.title || forkedSession.agent_type}"`, "success");
  },
  onStatus(sessionId, status, exitCode) {
    applySessionStatus(sessionId, status, exitCode);
  },
  onConnectionState(sessionId, connState) {
    updatePaneConnectionHint(sessionId, connState);
  },
  onSessionUpdated(updatedSession) {
    applySessionUpdated(updatedSession);
  },
  onOpenFile(worktreeId, relPath, range) {
    openFileTab(worktreeId, relPath, range || {});
  },
  onToast(message, kind) {
    showToast(message, kind);
  },
  onAuthExpired() {
    if (!state.authLocked) {
      lockAuth("Session expired. Enter your token to unlock.");
    }
  },
  onSessionMissing(sessionId) {
    chatManager.dispose(sessionId);
    scheduleFleetRefresh();
  },
});

const codeViewerManager = new CodeViewerManager({
  onMentionInChat(worktreeId, mentionText) {
    mentionInChat(worktreeId, mentionText);
  },
  onSaved(worktreeId, path) {
    showToast(`Saved ${path}`, "success");
    if (state.activeWorktreeId === worktreeId) {
      refreshInspectorData();
    }
  },
  onToast(message, kind) {
    showToast(message, kind);
  },
});

const notifications = createNotificationsController({
  state,
  dom,
  callbacks: {
    getVisibleItems,
    findSessionById,
    getAllSessions,
    renderSidebarRepos,
    renderSessionTabs,
  },
});

const {
  loadUnreadStore,
  markSessionRead,
  markVisibleSessionsRead,
  markAllUnreadRead,
  handleChatCompletionTransition,
  syncUnreadWithFleet,
  closeUnreadPopover,
  renderNeedsYou,
} = notifications;

loadUnreadStore();

const modals = createModalsController({
  state,
  dom,
  api,
  callbacks: {
    findSessionById,
    getAllWorktrees,
    refreshFleet,
    refreshInspectorData,
    selectWorktree,
    launchAgent,
    defaultModeForAgent,
    formatRelativeTime,
    showToast,
    unlockAuth,
    bootstrapApp,
    disposeSession(sessionId) {
      terminalManager.dispose(sessionId);
      chatManager.dispose(sessionId);
    },
  },
});

const {
  openModal,
  closeAllModals,
  openImportCliModal,
  requestCloseSession,
  handleRemoveRepoAction,
  handleDeleteWorktreeAction,
  renderEnvModal,
  bindModalEvents,
  reconcilePendingCloseSession,
} = modals;

function defaultModeForAgent(agentType) {
  return agentType === "claude" || agentType === "codex" ? "chat" : "terminal";
}

function formatRelativeTime(timestamp) {
  if (!timestamp) {
    return "";
  }
  let ms = 0;
  if (typeof timestamp === "number") {
    ms = timestamp > 1e12 ? timestamp : timestamp * 1000;
  } else {
    ms = Date.parse(String(timestamp));
  }
  if (!Number.isFinite(ms) || ms <= 0) {
    return "";
  }
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 60) {
    return "now";
  }
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) {
    return `${mins}m`;
  }
  const hours = Math.floor(mins / 60);
  if (hours < 24) {
    return `${hours}h`;
  }
  const days = Math.floor(hours / 24);
  return `${days}d`;
}

function getArchiveButtonMeta(session) {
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

function getDisplaySessionStatus(session) {
  const raw = (session && session.status) || "idle";
  if (session && session.agent_type === "shell" && raw !== "exited") {
    return "idle";
  }
  return raw;
}

function getPaneStatusLabel(session, status) {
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

function resolveWorktreeStatus(sessions) {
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

function applyTheme(theme, { persist = true } = {}) {
  const next = theme === "light" ? "light" : "dark";
  state.theme = next;
  document.documentElement.dataset.theme = next;
  if (persist) {
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch {}
  }
  terminalManager.setTheme(next);
  chatManager.setTheme(next);
  const nextLabel = next === "dark" ? "Switch to Light theme" : "Switch to Dark theme";
  dom.themeToggleBtn.title = nextLabel;
  dom.footerThemeBtn.title = nextLabel;
  dom.themeModeLabel.textContent = next === "dark" ? "Dark" : "Light";
}

function toggleTheme() {
  applyTheme(state.theme === "dark" ? "light" : "dark", { persist: true });
}

function fitVisibleTerminals() {
  const visibleTermIds = getVisibleItems()
    .filter((item) => item.kind === "terminal")
    .map((item) => item.id);
  terminalManager.fitVisible(visibleTermIds);
}

function clampInspectorWidth(width) {
  return Math.min(INSPECTOR_MAX_WIDTH, Math.max(INSPECTOR_MIN_WIDTH, Math.round(width)));
}

function applyInspectorWidth(width, { persist = true } = {}) {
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

function initInspectorWidth() {
  try {
    const saved = window.localStorage.getItem(INSPECTOR_WIDTH_STORAGE_KEY);
    if (saved !== null) {
      applyInspectorWidth(Number(saved), { persist: false });
    }
  } catch {}
}

function setSidebarCollapsed(collapsed) {
  state.sidebarCollapsed = Boolean(collapsed);
  dom.appShell.classList.toggle("sidebar-collapsed", state.sidebarCollapsed);
  dom.sidebarExpandBtn.classList.toggle("hidden", !state.sidebarCollapsed);
  fitVisibleTerminals();
}

function showToast(message, kind = "info") {
  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.textContent = message;
  dom.toastContainer.appendChild(el);
  window.setTimeout(() => {
    el.remove();
  }, 3600);
}

function getAllWorktrees() {
  const result = [];
  for (const repo of state.repos) {
    for (const wt of repo.worktrees || []) {
      result.push({ repo, worktree: wt });
    }
  }
  return result;
}

function getActiveContext() {
  for (const entry of getAllWorktrees()) {
    if (entry.worktree.id === state.activeWorktreeId) {
      return entry;
    }
  }
  return null;
}

function getAllSessions() {
  const sessions = [];
  for (const { repo, worktree } of getAllWorktrees()) {
    for (const session of worktree.sessions || []) {
      sessions.push({ repo, worktree, session });
    }
  }
  return sessions;
}

function findSessionEntryById(sessionId) {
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

function findSessionById(sessionId) {
  const entry = findSessionEntryById(sessionId);
  return entry ? entry.session : null;
}

function isSessionVisibleByFilter(session) {
  return Boolean(session) && (state.showArchived || !session.archived);
}

function getAllArchivedSessionCount() {
  let count = 0;
  for (const { session } of getAllSessions()) {
    if (session.archived) {
      count += 1;
    }
  }
  return count;
}

function getActiveWorktreeSessions() {
  const ctx = getActiveContext();
  return ctx ? (ctx.worktree.sessions || []).filter((s) => isSessionVisibleByFilter(s)) : [];
}

function getOpenFilesForWorktree(worktreeId) {
  if (!worktreeId) {
    return [];
  }
  return state.openFilesByWorktree.get(worktreeId) || [];
}

function getActiveWorktreeItems() {
  const sessions = getActiveWorktreeSessions().map((session) => ({
    id: session.id,
    kind: session.mode === "chat" ? "chat" : "terminal",
    session,
  }));
  const files = getOpenFilesForWorktree(state.activeWorktreeId);
  return [...sessions, ...files];
}

function getWorktreeVisibleIds(worktreeId, items, capacity) {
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

function ensureItemVisible(itemId, { companionId = null } = {}) {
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

function getVisibleItems() {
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

function getActiveFilePath() {
  const items = getOpenFilesForWorktree(state.activeWorktreeId);
  const found = items.find((f) => f.id === state.activeItemId);
  return found ? found.path : null;
}

function focusItem(itemId) {
  const items = getActiveWorktreeItems();
  const item = items.find((it) => it.id === itemId);
  if (!item) {
    return;
  }
  if (item.kind === "chat") {
    chatManager.focus(item.id);
  } else if (item.kind === "terminal") {
    terminalManager.focus(item.id);
  } else if (item.kind === "file") {
    codeViewerManager.focus(item.id);
  }
}

function lockAuth(errorMessage = "") {
  const wasLocked = state.authLocked;
  state.authLocked = true;
  state.fleetLoaded = false;
  if (state.fleetRefreshTimer) {
    window.clearTimeout(state.fleetRefreshTimer);
    state.fleetRefreshTimer = null;
  }
  if (state.fileSearchTimer) {
    window.clearTimeout(state.fileSearchTimer);
    state.fileSearchTimer = null;
  }
  closeActiveImageLightbox();
  disconnectEventsSocket();
  terminalManager.disposeAll();
  chatManager.disposeAll();
  codeViewerManager.disposeAll();
  closeAllModals({ force: true });
  state.visibleGridKey = "";
  dom.authOverlay.classList.remove("hidden");
  if (errorMessage) {
    dom.authError.textContent = errorMessage;
    dom.authError.classList.remove("hidden");
  } else if (!wasLocked) {
    dom.authError.classList.add("hidden");
  }
  dom.authTokenInput.focus();
}

function unlockAuth() {
  state.authLocked = false;
  eventsReconnect.reset();
  state.eventsHasOpenedOnce = false;
  dom.authOverlay.classList.add("hidden");
  dom.authError.classList.add("hidden");
  dom.authTokenInput.value = "";
}

function renderHealth() {
  if (state.health.version) {
    dom.appVersion.textContent = `v${state.health.version}`;
  }

  const agents = state.health.detected_agents || [];
  const availabilityById = new Map(agents.map((a) => [a.id, a]));

  dom.detectedAgentsRow.innerHTML = agents
    .map((agent) => {
      const cls = agent.available ? "available" : "missing";
      const dot = agent.available ? "status-idle" : "status-empty";
      return `<span class="agent-strip-item ${cls}" title="${escapeHtml(agent.path || "Not found on PATH")}">${renderAgentIcon(agent.id, 11)}<span>${escapeHtml(agent.id)}</span><span class="status-dot ${dot}"></span></span>`;
    })
    .join("");

  for (const btn of dom.agentLauncher.querySelectorAll("[data-agent]")) {
    const agentId = btn.dataset.agent;
    const mode = btn.dataset.mode || defaultModeForAgent(agentId);
    const info = availabilityById.get(agentId);
    if (info && !info.available) {
      btn.classList.add("agent-unavailable");
      btn.title = `${info.label || agentId} not detected on PATH`;
    } else {
      btn.classList.remove("agent-unavailable");
      const modeHint = mode === "chat" ? "Native Chat" : "Terminal";
      btn.title = info ? `Launch ${info.label} (${modeHint})` : `Launch ${agentId} (${modeHint})`;
    }
  }

  if (state.health.tmux_available) {
    dom.tmuxBadge.textContent = "tmux: on";
    dom.tmuxBadge.className = "meta-badge ok";
    dom.tmuxBadge.title = "Persistent tmux PTY backend active";
  } else {
    dom.tmuxBadge.textContent = "direct PTY";
    dom.tmuxBadge.className = "meta-badge warn";
    dom.tmuxBadge.title = "Direct PTY backend (tmux not found)";
  }

  renderOrcaCtlToggle();
}

function renderOrcaCtlToggle() {
  if (!dom.footerOrcaCtlBtn) {
    return;
  }
  const enabled = state.settings.orca_ctl_enabled !== false;
  dom.footerOrcaCtlBtn.textContent = enabled ? "orca-ctl: on" : "orca-ctl: off";
  dom.footerOrcaCtlBtn.classList.toggle("is-on", enabled);
  dom.footerOrcaCtlBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
  dom.footerOrcaCtlBtn.disabled = state.togglingOrcaCtl;
  dom.footerOrcaCtlBtn.title = enabled
    ? "orca-ctl enabled globally (applies to new/restarted sessions) — click to disable"
    : "orca-ctl disabled globally (applies to new/restarted sessions) — click to enable";
}

function applySettings(nextSettings) {
  if (nextSettings && typeof nextSettings === "object") {
    if (typeof nextSettings.orca_ctl_enabled === "boolean") {
      state.settings.orca_ctl_enabled = nextSettings.orca_ctl_enabled;
    }
  }
  renderOrcaCtlToggle();
  chatManager.refreshSlashMenus();
}

function renderArchivedFilterButton() {
  if (!dom.toggleArchivedBtn || !dom.archivedCountBadge) {
    return;
  }
  const archivedCount = getAllArchivedSessionCount();
  dom.toggleArchivedBtn.classList.toggle("is-active", state.showArchived);
  dom.toggleArchivedBtn.setAttribute("aria-pressed", state.showArchived ? "true" : "false");
  dom.archivedCountBadge.textContent = String(archivedCount);
  dom.archivedCountBadge.classList.toggle("hidden", archivedCount === 0);
  if (archivedCount === 0) {
    const label = state.showArchived
      ? "Showing archived sessions (none archived)"
      : "Show archived sessions (none archived)";
    dom.toggleArchivedBtn.title = label;
    dom.toggleArchivedBtn.setAttribute("aria-label", label);
  } else {
    const label = state.showArchived
      ? `Hide archived sessions (${archivedCount})`
      : `Show archived sessions (${archivedCount})`;
    dom.toggleArchivedBtn.title = label;
    dom.toggleArchivedBtn.setAttribute("aria-label", label);
  }
}

function toggleShowArchived() {
  state.showArchived = !state.showArchived;
  writeBoolPref(SHOW_ARCHIVED_STORAGE_KEY, state.showArchived);
  reconcileSelection();
  markVisibleSessionsRead({ rerender: false });
  renderAll();
}

function filterReposByQuery(repos, query) {
  const needle = query.trim().toLowerCase();
  if (!needle) {
    return repos;
  }
  const filtered = [];
  for (const repo of repos) {
    const repoMatch =
      (repo.name || "").toLowerCase().includes(needle) ||
      (repo.path || "").toLowerCase().includes(needle);
    if (repoMatch) {
      filtered.push(repo);
      continue;
    }
    const matchedWorktrees = (repo.worktrees || [])
      .map((wt) => {
        const wtMatch =
          (wt.branch || "").toLowerCase().includes(needle) ||
          (wt.path || "").toLowerCase().includes(needle);
        if (wtMatch) {
          return wt;
        }
        const matchedSessions = (wt.sessions || []).filter(
          (s) =>
            isSessionVisibleByFilter(s) &&
            ((s.title || "").toLowerCase().includes(needle) ||
              (s.agent_type || "").toLowerCase().includes(needle) ||
              (s.model || "").toLowerCase().includes(needle) ||
              (s.resolved_model || "").toLowerCase().includes(needle) ||
              (s.status || "").toLowerCase().includes(needle))
        );
        if (matchedSessions.length > 0) {
          return { ...wt, sessions: matchedSessions };
        }
        return null;
      })
      .filter(Boolean);
    if (matchedWorktrees.length > 0) {
      filtered.push({ ...repo, worktrees: matchedWorktrees });
    }
  }
  return filtered;
}

function renderSidebarRepos() {
  if (state.repos.length === 0) {
    dom.repoList.innerHTML = `
      <div class="repo-empty">
        <p>No repositories registered yet.</p>
        <button type="button" class="btn btn-primary btn-xs" data-action="open-add-repo">+ Add local repo</button>
      </div>
    `;
    return;
  }

  const visibleRepos = filterReposByQuery(state.repos, state.searchQuery);
  if (visibleRepos.length === 0) {
    dom.repoList.innerHTML = `
      <div class="repo-empty">
        <p>No matching worktrees or sessions.</p>
      </div>
    `;
    return;
  }

  const hasSearch = Boolean(state.searchQuery.trim());
  dom.repoList.innerHTML = visibleRepos
    .map((repo) => {
      const repoWorktrees = repo.worktrees || [];
      const isRepoCollapsed = !hasSearch && state.collapsedRepoIds.has(repo.id);
      const repoVisibleSessions = repoWorktrees.flatMap((wt) =>
        (wt.sessions || []).filter((s) => isSessionVisibleByFilter(s))
      );
      const repoHasUnread = repoVisibleSessions.some(
        (s) => !s.archived && s.mode === "chat" && state.unreadDoneBySession.has(s.id) && s.status !== "needs_input"
      );
      const repoStatus = resolveWorktreeStatus(repoVisibleSessions);
      const repoCollapsedStatusHtml =
        repoStatus === "needs_input" || repoStatus === "running"
          ? renderStatusGlyph(repoStatus)
          : repoHasUnread
            ? `<span class="unread-dot" title="Finished (unread)"></span>`
            : "";
      const repoCollapsedSummaryHtml = isRepoCollapsed
        ? `<span class="sidebar-collapse-meta" data-testid="repo-collapsed-meta-${escapeHtml(repo.id)}">${repoCollapsedStatusHtml}<span class="sidebar-collapse-count" title="${repoWorktrees.length} worktree(s) · ${repoVisibleSessions.length} session(s)">${repoWorktrees.length}</span></span>`
        : "";

      const worktreesHtml = isRepoCollapsed
        ? ""
        : repoWorktrees
            .map((wt) => {
              const isActiveWt = wt.id === state.activeWorktreeId;
              const activeClass = isActiveWt ? " active" : "";
              const sessions = (wt.sessions || []).filter((s) => isSessionVisibleByFilter(s));
              const hasSessions = sessions.length > 0;
              const isWtCollapsed = !hasSearch && hasSessions && state.collapsedWorktreeIds.has(wt.id);
              const wtStatus = resolveWorktreeStatus(sessions);
              const wtHasUnread = sessions.some(
                (s) =>
                  !s.archived && s.mode === "chat" && state.unreadDoneBySession.has(s.id) && s.status !== "needs_input"
              );
              const wtStatusGlyph =
                isWtCollapsed && wtStatus !== "needs_input" && wtStatus !== "running" && wtHasUnread
                  ? `<span class="unread-dot" title="Finished (unread)"></span>`
                  : renderStatusGlyph(wtStatus);
              const wtCollapseBtn = hasSessions
                ? `<button type="button" class="wt-collapse-btn${isWtCollapsed ? " is-collapsed" : ""}" data-action="toggle-worktree-collapse" data-worktree-id="${escapeHtml(wt.id)}" data-testid="worktree-collapse-btn-${escapeHtml(wt.id)}" aria-expanded="${isWtCollapsed ? "false" : "true"}" aria-label="${isWtCollapsed ? "Expand sessions" : "Collapse sessions"}" title="${isWtCollapsed ? "Expand sessions" : "Collapse sessions"}"${hasSearch ? " disabled" : ""}>${SIDEBAR_CHEVRON_SVG}</button>`
                : `<span class="wt-collapse-spacer" aria-hidden="true"></span>`;
              const wtSessionCountHtml = isWtCollapsed
                ? `<span class="wt-session-count" data-testid="worktree-session-count-${escapeHtml(wt.id)}" title="${sessions.length} session(s)">${sessions.length}</span>`
                : "";
              const dirtyHtml =
                wt.dirty_count > 0
                  ? `<span class="dirty-badge" title="${wt.dirty_count} modified files">${wt.dirty_count}</span>`
                  : "";
              const importBtn = `<button type="button" class="icon-btn icon-btn-xs wt-import-btn" data-action="open-import-cli" data-worktree-id="${escapeHtml(wt.id)}" data-branch="${escapeHtml(wt.branch)}" data-testid="import-cli-btn" title="Import existing Claude / Codex CLI sessions">${IMPORT_SVG}</button>`;
              const deleteBtn = wt.is_main
                ? ""
                : `<button type="button" class="icon-btn icon-btn-xs icon-btn-danger wt-delete-btn" data-action="delete-worktree" data-worktree-id="${escapeHtml(wt.id)}" data-branch="${escapeHtml(wt.branch)}" data-testid="worktree-delete-btn-${escapeHtml(wt.id)}" title="Remove worktree">&times;</button>`;

              const nestedSessionsHtml =
                hasSessions && !isWtCollapsed
                  ? `<div class="worktree-sessions">
                      ${sessions
                        .map((s) => {
                          const isActiveSession = isActiveWt && s.id === state.activeItemId;
                          const sStatus = getDisplaySessionStatus(s);
                          const archiveMeta = getArchiveButtonMeta(s);
                          const isArchived = archiveMeta.isArchived;
                          const isUnreadDone =
                            !isArchived &&
                            s.mode === "chat" &&
                            state.unreadDoneBySession.has(s.id) &&
                            sStatus !== "needs_input";
                          const isRenaming =
                            state.renaming &&
                            state.renaming.sessionId === s.id &&
                            state.renaming.surface === "sidebar";
                          const effectiveModel = s.model || s.resolved_model || "";
                          const compactModel = compactModelLabel(effectiveModel, { maxLen: 14, slug: true });
                          const relTime = formatRelativeTime(s.updated_at || s.created_at);
                          const metaParts = [];
                          if (isArchived) {
                            metaParts.push(`<span class="archived-tag">Archived</span>`);
                          } else if (sStatus === "needs_input") {
                            metaParts.push(`<span class="status-text-needs_input">Needs You</span>`);
                          } else if (isUnreadDone) {
                            metaParts.push(`<span class="status-text-done">Done</span>`);
                          }
                          if (compactModel) {
                            metaParts.push(escapeHtml(compactModel));
                          }
                          if (relTime) {
                            metaParts.push(escapeHtml(relTime));
                          }
                          if (metaParts.length === 0) {
                            metaParts.push(
                              `<span class="status-text-${escapeHtml(sStatus)}">${escapeHtml(STATUS_LABEL[sStatus] || sStatus)}</span>`
                            );
                          }
                          const metaBadge = `<span class="nested-session-meta" title="${escapeHtml(effectiveModel || STATUS_LABEL[sStatus] || sStatus)}">${metaParts.join(" · ")}</span>`;

                          const titlePart = isRenaming
                            ? `<input
                                type="text"
                                class="inline-rename-input"
                                value="${escapeHtml(s.title || s.agent_type)}"
                                data-rename-session-id="${escapeHtml(s.id)}"
                                data-testid="rename-session-input"
                              >`
                            : `<span
                                class="nested-session-title"
                                data-rename-dblclick="${escapeHtml(s.id)}"
                                data-rename-surface="sidebar"
                                title="${escapeHtml(s.title || s.agent_type)}"
                              >${escapeHtml(s.title || s.agent_type)}</span>`;

                          return `
                            <div
                              role="button"
                              tabindex="0"
                              class="nested-session-row${isActiveSession ? " active" : ""}${isUnreadDone ? " is-unread" : ""}${isArchived ? " is-archived" : ""}"
                              data-action="jump-session"
                              data-worktree-id="${escapeHtml(wt.id)}"
                              data-session-id="${escapeHtml(s.id)}"
                              data-testid="sidebar-session-${escapeHtml(s.id)}"
                            >
                              <div class="nested-session-top">
                                <span class="nested-session-left">
                                  ${isUnreadDone ? `<span class="unread-dot" data-testid="unread-dot-${escapeHtml(s.id)}" title="Finished (unread)"></span>` : renderStatusGlyph(sStatus)}
                                  ${renderAgentIcon(s.agent_type, 12)}
                                  ${titlePart}
                                </span>
                                <span class="nested-session-actions">
                                  <button
                                    type="button"
                                    class="icon-btn icon-btn-xs session-archive-btn"
                                    data-action="toggle-archive-session"
                                    data-session-id="${escapeHtml(s.id)}"
                                    data-archived="${isArchived ? "1" : "0"}"
                                    data-testid="sidebar-archive-session-${escapeHtml(s.id)}"
                                    title="${escapeHtml(archiveMeta.title)}"
                                    aria-label="${escapeHtml(archiveMeta.title)}"
                                    ${archiveMeta.disabled ? "disabled" : ""}
                                  >${archiveMeta.icon}</button>
                                  <button
                                    type="button"
                                    class="icon-btn icon-btn-xs session-rename-btn"
                                    data-action="rename-session"
                                    data-session-id="${escapeHtml(s.id)}"
                                    data-surface="sidebar"
                                    data-testid="rename-session-btn"
                                    title="Rename session"
                                  >${PENCIL_SVG}</button>
                                  <button
                                    type="button"
                                    class="icon-btn icon-btn-xs session-close-btn"
                                    data-action="close-session"
                                    data-session-id="${escapeHtml(s.id)}"
                                    data-testid="sidebar-close-session-${escapeHtml(s.id)}"
                                    title="Close and delete session"
                                    aria-label="Close and delete session"
                                  >&times;</button>
                                </span>
                              </div>
                              <div class="nested-session-sub">${metaBadge}</div>
                            </div>
                          `;
                        })
                        .join("")}
                    </div>`
                  : "";

              return `
                <div
                  class="worktree-card${activeClass}${isWtCollapsed ? " is-sessions-collapsed" : ""}"
                  data-action="select-worktree"
                  data-worktree-id="${escapeHtml(wt.id)}"
                  data-testid="worktree-item-${escapeHtml(wt.id)}"
                >
                  <div class="worktree-row-top">
                    <div class="worktree-info">
                      ${wtCollapseBtn}
                      ${wtStatusGlyph}
                      <span class="worktree-branch" title="${escapeHtml(wt.branch)}">${escapeHtml(wt.branch)}</span>
                      ${wt.is_main ? `<span class="main-tag">primary</span>` : ""}
                    </div>
                    <div class="worktree-meta">
                      ${wtSessionCountHtml}
                      ${dirtyHtml}
                      ${importBtn}
                      ${deleteBtn}
                    </div>
                  </div>
                  ${nestedSessionsHtml}
                </div>
              `;
            })
            .join("");

      return `
        <div class="repo-block${isRepoCollapsed ? " is-collapsed" : ""}" data-testid="repo-item-${escapeHtml(repo.id)}">
          <div class="repo-header">
            <button
              type="button"
              class="repo-title-btn${isRepoCollapsed ? " is-collapsed" : ""}"
              data-action="toggle-repo-collapse"
              data-repo-id="${escapeHtml(repo.id)}"
              data-testid="repo-collapse-btn-${escapeHtml(repo.id)}"
              aria-expanded="${isRepoCollapsed ? "false" : "true"}"
              title="${escapeHtml(repo.path)}"
              ${hasSearch ? "disabled" : ""}
            >
              ${SIDEBAR_CHEVRON_SVG}
              ${renderIcon("icon-folder", { size: 13, cls: "repo-folder-icon" })}
              <span class="repo-name">${escapeHtml(repo.name)}</span>
              ${repoCollapsedSummaryHtml}
            </button>
            <div class="repo-actions">
              <button
                type="button"
                class="icon-btn icon-btn-xs"
                data-action="open-new-worktree"
                data-repo-id="${escapeHtml(repo.id)}"
                data-repo-name="${escapeHtml(repo.name)}"
                data-testid="new-worktree-btn"
                title="Create worktree"
              >+</button>
              <button
                type="button"
                class="icon-btn icon-btn-xs icon-btn-danger"
                data-action="remove-repo"
                data-repo-id="${escapeHtml(repo.id)}"
                data-repo-name="${escapeHtml(repo.name)}"
                data-testid="repo-remove-btn-${escapeHtml(repo.id)}"
                title="Unregister repository"
              >&times;</button>
            </div>
          </div>
          ${isRepoCollapsed ? "" : `<div class="worktree-list">${worktreesHtml}</div>`}
        </div>
      `;
    })
    .join("");

  focusInlineRenameInput();
}

function renderBreadcrumb() {
  const ctx = getActiveContext();
  if (!ctx) {
    dom.worktreeBreadcrumb.innerHTML = `<span class="muted">No worktree</span>`;
    return;
  }
  dom.worktreeBreadcrumb.innerHTML = `
    <span class="crumb-pill" title="${escapeHtml(`${ctx.repo.name} · ${ctx.worktree.branch} (${ctx.worktree.path})`)}">
      ${renderIcon("icon-git-branch", { size: 11, cls: "branch-icon" })}
      <span class="crumb-branch">${escapeHtml(ctx.worktree.branch)}</span>
    </span>
  `;
}

function syncSessionTabsScrollButtons() {
  const el = dom.sessionTabs;
  const leftBtn = dom.sessionTabsScrollLeft;
  const rightBtn = dom.sessionTabsScrollRight;
  const overflows = el.scrollWidth > el.clientWidth + 1;
  leftBtn.classList.toggle("hidden", !overflows);
  rightBtn.classList.toggle("hidden", !overflows);
  if (overflows) {
    leftBtn.disabled = el.scrollLeft <= 1;
    rightBtn.disabled = el.scrollLeft + el.clientWidth >= el.scrollWidth - 1;
  }
}

function renderSessionTabs() {
  const ctx = getActiveContext();
  const items = getActiveWorktreeItems();
  const visibleIds = new Set(getVisibleItems().map((it) => it.id));
  const prevScrollLeft = dom.sessionTabs.scrollLeft;

  if (items.length === 0) {
    dom.sessionTabs.innerHTML = ctx
      ? `<span class="tabs-empty-hint">No open sessions or files</span>`
      : `<span class="tabs-empty-hint">Select or add a repository</span>`;
    state.lastScrolledTabItemId = null;
    syncSessionTabsScrollButtons();
    return;
  }

  const tabsHtml = items
    .map((item) => {
      const active = item.id === state.activeItemId ? " active" : "";
      const visible = visibleIds.has(item.id) ? " visible-in-grid" : "";

      if (item.kind === "file") {
        return `
          <div
            class="session-tab session-tab-file${active}${visible}"
            data-action="select-item"
            data-item-id="${escapeHtml(item.id)}"
            data-testid="file-tab-${escapeHtml(item.path)}"
            title="${escapeHtml(item.path)}"
          >
            ${FILE_TAB_SVG}
            <span class="session-tab-title">${escapeHtml(item.title)}</span>
            <button
              type="button"
              class="tab-close-btn"
              data-action="close-file-tab"
              data-item-id="${escapeHtml(item.id)}"
              title="Close file tab"
            >&times;</button>
          </div>
        `;
      }

      const s = item.session;
      const tabStatus = getDisplaySessionStatus(s);
      const isArchived = Boolean(s.archived);
      const isUnreadDone =
        !isArchived && s.mode === "chat" && state.unreadDoneBySession.has(s.id) && tabStatus !== "needs_input";
      const isRenaming =
        state.renaming &&
        state.renaming.sessionId === s.id &&
        state.renaming.surface === "tab";

      const titleHtml = isRenaming
        ? `<input
            type="text"
            class="inline-rename-input inline-rename-tab"
            value="${escapeHtml(s.title || s.agent_type)}"
            data-rename-session-id="${escapeHtml(s.id)}"
            data-testid="rename-session-input"
          >`
        : `<span
            class="session-tab-title"
            data-rename-dblclick="${escapeHtml(s.id)}"
            data-rename-surface="tab"
            title="${escapeHtml(s.title || s.agent_type)}"
          >${escapeHtml(s.title || s.agent_type)}</span>`;

      return `
        <div
          class="session-tab${active}${visible}${isUnreadDone ? " is-unread" : ""}${isArchived ? " is-archived" : ""}"
          data-action="select-item"
          data-item-id="${escapeHtml(s.id)}"
          data-testid="session-tab-${escapeHtml(s.id)}"
        >
          ${isUnreadDone ? `<span class="unread-dot" title="Finished (unread)"></span>` : renderStatusGlyph(tabStatus)}
          ${renderAgentIcon(s.agent_type, 12)}
          ${titleHtml}
          <button
            type="button"
            class="tab-close-btn"
            data-action="close-session"
            data-session-id="${escapeHtml(s.id)}"
            data-testid="session-close-${escapeHtml(s.id)}"
            title="Close and delete session"
            aria-label="Close and delete session"
          >&times;</button>
        </div>
      `;
    })
    .join("");

  dom.sessionTabs.innerHTML = `${tabsHtml}<button type="button" class="tab-add-btn" data-action="quick-new-session" title="New Claude Chat">+</button>`;
  dom.sessionTabs.scrollLeft = prevScrollLeft;
  focusInlineRenameInput();
  if (state.activeItemId !== state.lastScrolledTabItemId) {
    state.lastScrolledTabItemId = state.activeItemId;
    const activeTabEl = dom.sessionTabs.querySelector(".session-tab.active");
    if (activeTabEl && typeof activeTabEl.scrollIntoView === "function") {
      activeTabEl.scrollIntoView({ block: "nearest", inline: "nearest" });
    }
  }
  syncSessionTabsScrollButtons();
}

function focusInlineRenameInput() {
  if (!state.renaming) {
    return;
  }
  const input = document.querySelector('[data-testid="rename-session-input"]');
  if (input && document.activeElement !== input) {
    input.focus();
    input.select();
  }
}

function startInlineRename(sessionId, surface) {
  if (surface === "sidebar") {
    const entry = findSessionEntryById(sessionId);
    if (entry) {
      expandSidebarPath({
        repoId: entry.repo.id,
        worktreeId: entry.worktree.id,
        expandSessions: true,
      });
    }
  }
  state.renaming = { sessionId, surface, cancelling: false };
  renderSidebarRepos();
  renderSessionTabs();
}

async function commitInlineRename(inputEl) {
  if (!state.renaming || state.renaming.cancelling) {
    return;
  }
  const sessionId = inputEl.dataset.renameSessionId;
  const nextTitle = inputEl.value.trim();
  const existing = findSessionById(sessionId);
  state.renaming = null;

  if (!existing || !nextTitle || nextTitle === existing.title) {
    renderSidebarRepos();
    renderSessionTabs();
    return;
  }

  existing.title = nextTitle;
  existing.title_source = "user";
  renderSidebarRepos();
  renderSessionTabs();
  updatePaneMetadataInPlace(getVisibleItems());

  try {
    const res = await api.updateSession(sessionId, { title: nextTitle });
    if (res.session) {
      if (!state.unreadDoneBySession.has(sessionId)) {
        const ts = Math.max(Date.now(), Date.parse(res.session.updated_at || "") || 0);
        markSessionRead(sessionId, { persist: true, timestamp: ts });
      }
      applySessionUpdated(res.session);
    }
  } catch (err) {
    showToast(err.message, "error");
    await refreshFleet();
  }
}

function cancelInlineRename() {
  if (!state.renaming) {
    return;
  }
  state.renaming.cancelling = true;
  state.renaming = null;
  renderSidebarRepos();
  renderSessionTabs();
}

function updatePaneMetadataInPlace(visibleItems) {
  for (const item of visibleItems) {
    const paneEl = dom.terminalGrid.querySelector(`[data-item-id="${CSS.escape(item.id)}"]`);
    if (!paneEl) {
      continue;
    }
    paneEl.classList.toggle("focused", item.id === state.activeItemId);
    if (item.kind === "file") {
      continue;
    }
    const session = item.session;
    const titleEl = paneEl.querySelector("[data-pane-title]");
    if (titleEl) {
      const nextTitle = session.title || session.agent_type;
      titleEl.textContent = nextTitle;
      titleEl.title = nextTitle;
    }
    const modelEl = paneEl.querySelector("[data-pane-model]");
    if (modelEl) {
      const shortModel = compactModelLabel(session.model || session.resolved_model, { maxLen: 14, slug: true });
      modelEl.textContent = shortModel;
      modelEl.classList.toggle("hidden", !shortModel);
    }
    const dot = paneEl.querySelector("[data-pane-dot]");
    const label = paneEl.querySelector("[data-pane-status]");
    const status = getDisplaySessionStatus(session);
    const statusKey = status || "idle";
    const statusText = getPaneStatusLabel(session, status);
    if (dot && dot.dataset.statusKey !== statusKey) {
      const holder = document.createElement("span");
      holder.innerHTML = renderStatusGlyph(statusKey, { withDataAttr: true });
      if (holder.firstElementChild) {
        dot.replaceWith(holder.firstElementChild);
      }
    }
    if (label) {
      label.className = `pane-status-text status-text-${status}${statusText ? "" : " hidden"}`;
      label.textContent = statusText;
    }
    const archivedPill = paneEl.querySelector("[data-pane-archived]");
    if (archivedPill) {
      archivedPill.classList.toggle("hidden", !session.archived);
    }
    const archiveBtn = paneEl.querySelector('[data-action="toggle-archive-session"]');
    if (archiveBtn) {
      const archiveMeta = getArchiveButtonMeta(session);
      const nextFlag = archiveMeta.isArchived ? "1" : "0";
      if (archiveBtn.dataset.archived !== nextFlag) {
        archiveBtn.dataset.archived = nextFlag;
        archiveBtn.innerHTML = archiveMeta.icon;
      }
      archiveBtn.classList.toggle("is-archived", archiveMeta.isArchived);
      archiveBtn.disabled = archiveMeta.disabled;
      archiveBtn.title = archiveMeta.title;
      archiveBtn.setAttribute("aria-label", archiveMeta.title);
    }
  }
}

function updatePaneConnectionHint(sessionId, connState) {
  const paneEl = dom.terminalGrid.querySelector(`[data-item-id="${CSS.escape(sessionId)}"]`);
  if (!paneEl) {
    return;
  }
  const hint = paneEl.querySelector("[data-pane-conn]");
  if (!hint) {
    return;
  }
  if (connState === "reconnecting") {
    hint.textContent = "Reconnecting...";
  } else if (connState === "connecting") {
    hint.textContent = "Connecting...";
  } else if (connState === "closed") {
    const session = findSessionById(sessionId);
    hint.textContent = session && session.status === "exited" ? "" : "Disconnected";
  } else {
    hint.textContent = "";
  }
}

function renderTerminalStage() {
  const ctx = getActiveContext();
  const visibleItems = getVisibleItems();

  if (!ctx || visibleItems.length === 0) {
    state.visibleGridKey = "";
    dom.terminalGrid.classList.add("hidden");
    dom.terminalEmpty.classList.remove("hidden");

    if (!ctx) {
      dom.emptyStateTitle.textContent = "Welcome to Orca Web";
      dom.emptyStateDesc.textContent =
        "Register a local Git repository to spin up parallel worktrees with Native Claude Code & Codex Chat, Code Viewer tabs, and companion PTY terminals.";
      dom.emptyActions.innerHTML = `
        <button type="button" class="btn btn-primary" data-action="open-add-repo">+ Add local repository</button>
      `;
    } else {
      dom.emptyStateTitle.textContent = `${ctx.repo.name} · ${ctx.worktree.branch}`;
      dom.emptyStateDesc.textContent =
        "Start a Native Chat with Claude Code or Codex, import an existing CLI conversation, or open a raw Shell terminal.";
      dom.emptyActions.innerHTML = `
        <button type="button" class="btn btn-primary" data-action="launch-agent" data-agent="claude" data-mode="chat">${renderAgentIcon("claude", 13)} Claude Code</button>
        <button type="button" class="btn btn-secondary" data-action="launch-agent" data-agent="codex" data-mode="chat">${renderAgentIcon("codex", 13)} Codex</button>
        <button type="button" class="btn btn-secondary" data-action="launch-agent" data-agent="shell" data-mode="terminal">${renderAgentIcon("shell", 13)} Shell</button>
        <button type="button" class="btn btn-ghost" data-action="open-import-cli" data-worktree-id="${escapeHtml(ctx.worktree.id)}" data-branch="${escapeHtml(ctx.worktree.branch)}">${IMPORT_SVG} Import CLI</button>
      `;
    }
    return;
  }

  dom.terminalEmpty.classList.add("hidden");
  dom.terminalGrid.classList.remove("hidden");
  dom.terminalGrid.className = `terminal-grid layout-${state.layoutMode}`;

  const capacity = LAYOUT_CAPACITY[state.layoutMode] || 1;
  const nextGridKey = `${state.layoutMode}:${visibleItems.map((it) => `${it.kind}:${it.id}`).join(",")}`;

  if (nextGridKey === state.visibleGridKey) {
    updatePaneMetadataInPlace(visibleItems);
    return;
  }

  state.visibleGridKey = nextGridKey;
  dom.terminalGrid.replaceChildren();

  for (let i = 0; i < capacity; i += 1) {
    const item = visibleItems[i];
    if (!item) {
      const slot = document.createElement("div");
      slot.className = "terminal-slot-empty";
      slot.dataset.paneSlot = String(i);
      slot.innerHTML = `
        <span>Empty split pane</span>
        <div class="empty-slot-actions">
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="claude" data-mode="chat">${renderAgentIcon("claude", 11)} Claude</button>
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="codex" data-mode="chat">${renderAgentIcon("codex", 11)} Codex</button>
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="shell" data-mode="terminal">${renderAgentIcon("shell", 11)} Shell</button>
        </div>
      `;
      dom.terminalGrid.appendChild(slot);
      continue;
    }

    const paneEl = document.createElement("div");
    const kindClass =
      item.kind === "chat"
        ? " chat-pane"
        : item.kind === "file"
          ? " file-pane"
          : "";
    paneEl.className = `terminal-pane${kindClass}${item.id === state.activeItemId ? " focused" : ""}`;
    paneEl.dataset.itemId = item.id;
    paneEl.dataset.paneKind = item.kind;
    paneEl.dataset.paneSlot = String(i);

    if (item.kind === "file") {
      paneEl.dataset.testid = `file-pane-${item.path}`;
      paneEl.innerHTML = `
        <div class="pane-header">
          <div class="pane-title-group">
            ${FILE_TAB_SVG}
            <span class="pane-title mono" data-pane-title>${escapeHtml(item.path)}</span>
          </div>
          <button
            type="button"
            class="tab-close-btn"
            data-action="close-file-tab"
            data-item-id="${escapeHtml(item.id)}"
            title="Close file tab"
          >&times;</button>
        </div>
        <div class="pane-body pane-body-flush"></div>
      `;
    } else {
      const session = item.session;
      paneEl.dataset.sessionId = session.id;
      paneEl.dataset.testid =
        item.kind === "chat" ? `chat-pane-${session.id}` : `terminal-pane-${session.id}`;
      const status = getDisplaySessionStatus(session);
      const statusText = getPaneStatusLabel(session, status);
      const shortModel = compactModelLabel(session.model || session.resolved_model, { maxLen: 14, slug: true });
      const modePill = item.kind === "chat" ? `<span class="pane-mode-pill">Chat</span>` : `<span class="pane-mode-pill">PTY</span>`;
      const archiveMeta = getArchiveButtonMeta(session);

      paneEl.innerHTML = `
        <div class="pane-header">
          <div class="pane-title-group">
            ${renderStatusGlyph(status, { withDataAttr: true })}
            ${renderAgentIcon(session.agent_type, 12)}
            <span class="pane-title" data-pane-title title="${escapeHtml(session.title || session.agent_type)}">${escapeHtml(session.title || session.agent_type)}</span>
            ${modePill}
            <span class="archived-tag${archiveMeta.isArchived ? "" : " hidden"}" data-pane-archived>Archived</span>
            <span class="pane-model-pill${shortModel ? "" : " hidden"}" data-pane-model>${escapeHtml(shortModel)}</span>
            <span class="pane-status-text status-text-${escapeHtml(status)}${statusText ? "" : " hidden"}" data-pane-status>${escapeHtml(statusText)}</span>
            <span class="pane-status-text" data-pane-conn></span>
          </div>
          <div class="pane-header-actions">
            <button
              type="button"
              class="pane-archive-btn${archiveMeta.isArchived ? " is-archived" : ""}"
              data-action="toggle-archive-session"
              data-session-id="${escapeHtml(session.id)}"
              data-archived="${archiveMeta.isArchived ? "1" : "0"}"
              data-testid="pane-archive-session-${escapeHtml(session.id)}"
              title="${escapeHtml(archiveMeta.title)}"
              aria-label="${escapeHtml(archiveMeta.title)}"
              ${archiveMeta.disabled ? "disabled" : ""}
            >${archiveMeta.icon}</button>
            <button
              type="button"
              class="tab-close-btn"
              data-action="close-session"
              data-session-id="${escapeHtml(session.id)}"
              data-testid="pane-session-close-${escapeHtml(session.id)}"
              title="Close and delete session"
              aria-label="Close and delete session"
            >&times;</button>
          </div>
        </div>
        <div class="pane-body${item.kind === "chat" ? " pane-body-flush" : ""}"></div>
      `;
    }

    paneEl.addEventListener("mousedown", (event) => {
      if (event.target.closest(".pane-header-actions")) {
        return;
      }
      if (state.activeItemId !== item.id) {
        selectWorkspaceItem(item.id, { focus: false });
      }
    });

    dom.terminalGrid.appendChild(paneEl);
    const bodyEl = paneEl.querySelector(".pane-body");

    if (item.kind === "chat") {
      chatManager.mount(item.session, bodyEl);
    } else if (item.kind === "terminal") {
      terminalManager.mount(item.session.id, bodyEl);
    } else if (item.kind === "file") {
      codeViewerManager.mount(item, bodyEl);
    }
  }

  fitVisibleTerminals();
}

function selectWorkspaceItem(itemId, { focus = true } = {}) {
  const items = getActiveWorktreeItems();
  const item = items.find((it) => it.id === itemId);
  if (!item) {
    return;
  }
  const prevActiveId = state.activeItemId;
  state.activeItemId = item.id;
  if (item.kind !== "file") {
    state.activeSessionId = item.id;
  }
  ensureItemVisible(item.id, {
    companionId: item.kind === "file" ? state.activeSessionId : prevActiveId,
  });
  markVisibleSessionsRead({ rerender: false });
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  renderTerminalStage();
  if (state.inspector.tab === "files") {
    renderInspector();
  }
  if (focus) {
    focusItem(item.id);
  }
}

function openFileTab(worktreeId, relPath, { lineStart = null, lineEnd = null } = {}) {
  const targetWtId = worktreeId || state.activeWorktreeId;
  if (!targetWtId || !relPath) {
    return;
  }
  const targetEntry =
    getAllWorktrees().find((e) => e.worktree.id === targetWtId) || getActiveContext();
  let rawPath = String(relPath).trim();
  if (rawPath.toLowerCase().startsWith("file://")) {
    rawPath = rawPath.slice(7);
    try {
      rawPath = decodeURIComponent(rawPath);
    } catch {
      return;
    }
  }
  if (targetEntry && targetEntry.worktree && targetEntry.worktree.path) {
    const wtRoot = String(targetEntry.worktree.path).replace(/\/+$/, "");
    const roots = [wtRoot];
    if (wtRoot.startsWith("/private/")) {
      roots.push(wtRoot.slice("/private".length));
    } else if (wtRoot.startsWith("/")) {
      roots.push(`/private${wtRoot}`);
    }
    for (const root of roots) {
      const prefix = `${root}/`;
      if (root && rawPath.startsWith(prefix)) {
        rawPath = rawPath.slice(prefix.length);
        break;
      }
    }
  }
  const cleanPath = rawPath.replace(/^(?:\.\/)+/, "").replace(/^\/+/, "");
  if (!cleanPath) {
    return;
  }
  const fileId = `file:${targetWtId}:${cleanPath}`;
  const list = state.openFilesByWorktree.get(targetWtId) || [];
  let existing = list.find((f) => f.id === fileId);
  if (!existing) {
    const parts = cleanPath.split("/");
    existing = {
      id: fileId,
      kind: "file",
      worktreeId: targetWtId,
      path: cleanPath,
      title: parts[parts.length - 1] || cleanPath,
    };
    list.push(existing);
    state.openFilesByWorktree.set(targetWtId, list);
  }

  const switchedWorktree = state.activeWorktreeId !== targetWtId;
  if (switchedWorktree) {
    state.activeWorktreeId = targetWtId;
    const targetSessions = getActiveWorktreeSessions();
    if (!targetSessions.some((s) => s.id === state.activeSessionId)) {
      state.activeSessionId = targetSessions[0] ? targetSessions[0].id : null;
    }
    state.inspector.selectedFilePath = null;
    state.inspector.collapsedDiffFiles.clear();
    state.inspector.diffFiles = [];
    state.inspector.diffLoaded = false;
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = targetWtId;
  }
  state.activeItemId = existing.id;
  ensureItemVisible(existing.id, { companionId: state.activeSessionId });
  if (switchedWorktree) {
    markVisibleSessionsRead({ rerender: false });
    renderBreadcrumb();
  }
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  renderTerminalStage();
  if (switchedWorktree) {
    refreshInspectorData();
  }
  revealFileInExplorer(targetWtId, cleanPath);
  if (lineStart) {
    codeViewerManager.selectLines(existing.id, lineStart, lineEnd || lineStart);
  }
}

async function revealFileInExplorer(worktreeId, cleanPath) {
  if (state.activeWorktreeId !== worktreeId) {
    return;
  }
  if (state.fileExplorer.worktreeId !== worktreeId) {
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = worktreeId;
  }
  const parts = cleanPath.split("/");
  const parentDirs = [];
  for (let i = 0; i < parts.length - 1; i += 1) {
    const dir = parts.slice(0, i + 1).join("/");
    state.fileExplorer.expandedDirs.add(dir);
    parentDirs.push(dir);
  }
  if (state.inspector.tab === "files") {
    renderInspector();
    await loadFileExplorerDir("");
    for (const dir of parentDirs) {
      await loadFileExplorerDir(dir);
    }
  }
}

function closeFileTab(fileId) {
  const wtId = state.activeWorktreeId;
  if (!wtId) {
    return;
  }
  const list = state.openFilesByWorktree.get(wtId) || [];
  const next = list.filter((f) => f.id !== fileId);
  state.openFilesByWorktree.set(wtId, next);
  codeViewerManager.dispose(fileId);

  if (state.activeItemId === fileId) {
    const items = getActiveWorktreeItems();
    const fallback =
      items.find((it) => it.id === state.activeSessionId) ||
      items[0] ||
      null;
    state.activeItemId = fallback ? fallback.id : null;
  }
  markVisibleSessionsRead({ rerender: false });
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  renderTerminalStage();
  if (state.inspector.tab === "files") {
    renderInspector();
  }
}

function mentionInChat(worktreeId, mentionText) {
  const wtId = worktreeId || state.activeWorktreeId;
  const ctx = getAllWorktrees().find((e) => e.worktree.id === wtId);
  const sessions = ctx ? (ctx.worktree.sessions || []).filter((s) => isSessionVisibleByFilter(s)) : [];
  const visibleChat = getVisibleItems().find((it) => it.kind === "chat");
  const activeSession = sessions.find((s) => s.id === state.activeSessionId);
  const targetChat =
    (activeSession && activeSession.mode === "chat" && activeSession) ||
    (visibleChat && visibleChat.session) ||
    sessions.find((s) => s.mode === "chat") ||
    null;

  if (targetChat) {
    const visibleIds = new Set(getVisibleItems().map((it) => it.id));
    if (!visibleIds.has(targetChat.id)) {
      const prevActiveId = state.activeItemId;
      state.activeSessionId = targetChat.id;
      state.activeItemId = targetChat.id;
      ensureItemVisible(targetChat.id, { companionId: prevActiveId });
      markVisibleSessionsRead({ rerender: false });
      renderNeedsYou();
      renderSidebarRepos();
      renderSessionTabs();
      renderTerminalStage();
    } else {
      state.activeSessionId = targetChat.id;
    }
    chatManager.ensure(targetChat);
    chatManager.insertText(targetChat.id, `${mentionText} `, { focus: true });
    showToast(`Inserted ${mentionText} into ${targetChat.title || targetChat.agent_type}`, "info");
    return;
  }

  const targetTerm =
    (activeSession && activeSession.mode !== "chat" && activeSession) ||
    sessions.find((s) => s.mode !== "chat") ||
    null;
  if (targetTerm) {
    api
      .sendSessionInput(targetTerm.id, `${mentionText} `, false)
      .then(() => {
        showToast(`Inserted ${mentionText} into terminal`, "info");
      })
      .catch((err) => showToast(err.message, "error"));
    return;
  }

  copyTextToClipboard(mentionText);
  showToast(`No Chat session open — copied ${mentionText} to clipboard`, "info");
}

function renderInspector() {
  for (const btn of dom.inspectorPanel.querySelectorAll(".tab-btn")) {
    btn.classList.toggle("active", btn.dataset.tab === state.inspector.tab);
  }
  dom.commitBar.classList.toggle("hidden", state.inspector.tab !== "changes");

  const ctx = getActiveContext();
  const nextChangesKey =
    ctx && state.inspector.tab === "changes"
      ? `${ctx.worktree.id}\0${state.inspector.selectedFilePath || ""}\0${state.inspector.diffMode}`
      : null;

  let savedScroll = null;
  if (nextChangesKey && nextChangesKey === state.inspector.lastChangesRenderKey) {
    const prevDiffViewer = dom.inspectorBody.querySelector(".diff-viewer");
    const prevFileList = dom.inspectorBody.querySelector(".diff-file-list");
    savedScroll = {
      viewerTop: prevDiffViewer ? prevDiffViewer.scrollTop : 0,
      fileListTop: prevFileList ? prevFileList.scrollTop : 0,
    };
  }

  renderInspectorBody(dom.inspectorBody, {
    activeWorktree: ctx ? ctx.worktree : null,
    inspectorState: state.inspector,
    fileExplorerState: state.fileExplorer,
    activeFilePath: getActiveFilePath(),
  });

  state.inspector.lastChangesRenderKey = nextChangesKey;

  if (savedScroll) {
    const nextDiffViewer = dom.inspectorBody.querySelector(".diff-viewer");
    if (nextDiffViewer) {
      nextDiffViewer.scrollTop = savedScroll.viewerTop;
    }
    const nextFileList = dom.inspectorBody.querySelector(".diff-file-list");
    if (nextFileList) {
      nextFileList.scrollTop = savedScroll.fileListTop;
    }
  }
}

function renderLayoutButtons() {
  for (const btn of document.querySelectorAll("[data-layout]")) {
    btn.classList.toggle("active", btn.dataset.layout === state.layoutMode);
  }
}

function renderAll() {
  renderHealth();
  renderArchivedFilterButton();
  renderNeedsYou();
  renderSidebarRepos();
  renderBreadcrumb();
  renderLayoutButtons();
  renderSessionTabs();
  renderTerminalStage();
  renderInspector();
}

function applySessionStatus(sessionId, status, exitCode) {
  chatManager.syncDispatchCardStatus(sessionId, status);
  let matched = null;
  let prevStatus = null;
  for (const { session } of getAllSessions()) {
    if (session.id === sessionId) {
      prevStatus = session.status;
      session.status = status;
      session.exit_code = exitCode;
      matched = session;
      break;
    }
  }
  if (!matched) {
    return;
  }
  handleChatCompletionTransition(matched, prevStatus, status);
  if (matched.mode === "chat") {
    chatManager.updateSession(matched);
  }
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  updatePaneMetadataInPlace(getVisibleItems());
}

function applySessionUpdated(incoming) {
  if (!incoming || !incoming.id) {
    return;
  }
  if (incoming.status) {
    chatManager.syncDispatchCardStatus(incoming.id, incoming.status);
  }
  let matched = null;
  let prevStatus = null;
  let prevArchived = false;
  for (const { session } of getAllSessions()) {
    if (session.id === incoming.id) {
      prevStatus = session.status;
      prevArchived = Boolean(session.archived);
      Object.assign(session, incoming);
      matched = session;
      break;
    }
  }
  if (!matched) {
    scheduleFleetRefresh();
    return;
  }
  const archivedChanged = prevArchived !== Boolean(matched.archived);
  if (matched.archived) {
    markSessionRead(matched.id, { persist: true, session: matched });
  }
  handleChatCompletionTransition(matched, prevStatus, matched.status);
  if (
    matched.mode === "chat" &&
    !matched.archived &&
    prevStatus === "idle" &&
    matched.status === "idle" &&
    !state.unreadDoneBySession.has(matched.id)
  ) {
    markSessionRead(matched.id, { persist: true, session: matched });
  }
  if (matched.mode === "chat") {
    chatManager.updateSession(matched);
  }
  chatManager.syncAllLineage();
  if (archivedChanged) {
    reconcileSelection();
    markVisibleSessionsRead({ rerender: false });
    renderAll();
    return;
  }
  renderArchivedFilterButton();
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  updatePaneMetadataInPlace(getVisibleItems());
}

function reconcileSelection() {
  const allWorktrees = getAllWorktrees();
  const validRepoIds = new Set(state.repos.map((r) => r.id));
  const validWtIds = new Set(allWorktrees.map((e) => e.worktree.id));
  if (state.fleetLoaded) {
    pruneSidebarCollapseState(validRepoIds, validWtIds);
  }

  for (const wtId of Array.from(state.openFilesByWorktree.keys())) {
    if (!validWtIds.has(wtId)) {
      state.openFilesByWorktree.delete(wtId);
      codeViewerManager.disposeWorktree(wtId);
    }
  }

  for (const wtId of Array.from(state.visibleIdsByWorktree.keys())) {
    if (!validWtIds.has(wtId)) {
      state.visibleIdsByWorktree.delete(wtId);
    }
  }

  if (allWorktrees.length === 0) {
    state.activeWorktreeId = null;
    state.activeSessionId = null;
    state.activeItemId = null;
    state.inspector.collapsedDiffFiles.clear();
    state.inspector.diffFiles = [];
    state.inspector.diffLoaded = false;
    terminalManager.disposeAll();
    chatManager.disposeAll();
    codeViewerManager.disposeAll();
    return;
  }

  if (!validWtIds.has(state.activeWorktreeId)) {
    state.activeWorktreeId = allWorktrees[0].worktree.id;
    state.inspector.collapsedDiffFiles.clear();
    state.inspector.diffFiles = [];
    state.inspector.diffLoaded = false;
  }

  const visibleSessions = getAllSessions()
    .map((item) => item.session)
    .filter((s) => isSessionVisibleByFilter(s));
  const termIds = visibleSessions.filter((s) => s.mode !== "chat").map((s) => s.id);
  const chatIds = visibleSessions.filter((s) => s.mode === "chat").map((s) => s.id);
  terminalManager.prune(termIds);
  chatManager.prune(chatIds);

  const wtSessions = getActiveWorktreeSessions();
  if (!wtSessions.some((s) => s.id === state.activeSessionId)) {
    state.activeSessionId = wtSessions[0] ? wtSessions[0].id : null;
  }

  const wtItems = getActiveWorktreeItems();
  if (!wtItems.some((it) => it.id === state.activeItemId)) {
    state.activeItemId = state.activeSessionId || (wtItems[0] ? wtItems[0].id : null);
  }
}

async function refreshFleet({ reloadInspector = false } = {}) {
  const seq = ++state.fleetRefreshSeq;
  const data = await api.listRepos();
  if (seq !== state.fleetRefreshSeq) {
    return;
  }
  const prevActiveWorktreeId = state.activeWorktreeId;
  const prevStatusById = new Map(getAllSessions().map(({ session }) => [session.id, session.status]));
  state.repos = data.repos || [];
  state.fleetLoaded = true;
  reconcileSelection();
  syncUnreadWithFleet(prevStatusById);
  reconcilePendingCloseSession();
  renderAll();
  chatManager.syncAllDispatchCardStatuses();
  chatManager.syncAllLineage();
  const activeWorktreeChanged = prevActiveWorktreeId !== state.activeWorktreeId;
  if (reloadInspector || activeWorktreeChanged) {
    await refreshInspectorData();
    if (state.inspector.tab === "files") {
      await loadFileExplorerDir("", { force: true });
    }
  }
}

function scheduleFleetRefresh() {
  if (state.fleetRefreshTimer) {
    window.clearTimeout(state.fleetRefreshTimer);
  }
  state.fleetRefreshTimer = window.setTimeout(() => {
    state.fleetRefreshTimer = null;
    refreshFleet().catch(() => {});
  }, 150);
}

async function loadFileExplorerDir(relDir = "", { force = false, worktreeId = null } = {}) {
  const ctx = getActiveContext();
  if (!ctx) {
    return;
  }
  const wtId = worktreeId || ctx.worktree.id;
  if (state.activeWorktreeId !== wtId) {
    return;
  }
  if (state.fileExplorer.worktreeId !== wtId) {
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = wtId;
  }
  const explorer = state.fileExplorer;
  if (!force && explorer.dirEntries.has(relDir)) {
    return;
  }
  const reqKey = `${wtId}\0${relDir}`;
  const reqSeq = ++state.fileExplorerSeq;
  state.fileExplorerReqSeq.set(reqKey, reqSeq);
  if (relDir === "") {
    explorer.rootLoading = true;
  } else {
    explorer.loadingDirs.add(relDir);
  }
  if (state.inspector.tab === "files") {
    renderInspector();
  }
  const isCurrent = () =>
    state.activeWorktreeId === wtId &&
    state.fileExplorer === explorer &&
    state.fileExplorerReqSeq.get(reqKey) === reqSeq;
  try {
    const res = await api.listWorktreeFiles(wtId, { dir: relDir });
    if (!isCurrent()) {
      return;
    }
    explorer.dirEntries.set(relDir, res.entries || []);
  } catch (err) {
    if (isCurrent()) {
      showToast(err.message, "error");
    }
  } finally {
    if (isCurrent()) {
      if (relDir === "") {
        explorer.rootLoading = false;
      } else {
        explorer.loadingDirs.delete(relDir);
      }
      if (state.inspector.tab === "files") {
        renderInspector();
      }
    }
  }
}

function handleFileExplorerSearch(query) {
  state.fileExplorer.searchQuery = query;
  if (state.fileSearchTimer) {
    window.clearTimeout(state.fileSearchTimer);
    state.fileSearchTimer = null;
  }
  const trimmed = query.trim();
  if (!trimmed) {
    state.fileExplorer.searchResults = [];
    state.fileExplorer.searchLoading = false;
    renderInspector();
    return;
  }
  state.fileExplorer.searchLoading = true;
  renderInspector();
  const ctx = getActiveContext();
  if (!ctx) {
    return;
  }
  const wtId = ctx.worktree.id;
  const seq = ++state.fileSearchSeq;
  state.fileSearchTimer = window.setTimeout(async () => {
    state.fileSearchTimer = null;
    try {
      const res = await api.listWorktreeFiles(wtId, { q: trimmed });
      if (seq !== state.fileSearchSeq || state.activeWorktreeId !== wtId) {
        return;
      }
      state.fileExplorer.searchResults = res.entries || [];
    } catch {
      if (seq === state.fileSearchSeq) {
        state.fileExplorer.searchResults = [];
      }
    } finally {
      if (seq === state.fileSearchSeq) {
        state.fileExplorer.searchLoading = false;
        if (state.inspector.tab === "files") {
          renderInspector();
        }
      }
    }
  }, 120);
}

async function refreshInspectorData() {
  const reqSeq = ++state.inspector.requestSeq;
  const ctx = getActiveContext();
  if (!ctx) {
    state.inspector.gitStatus = null;
    state.inspector.diffFiles = [];
    state.inspector.diffLoaded = false;
    state.inspector.loading = false;
    renderInspector();
    return;
  }

  const wtId = ctx.worktree.id;
  state.inspector.loading = true;
  renderInspector();

  try {
    const [gitStatus, diffRes] = await Promise.all([
      api.getGitStatus(wtId),
      api.getGitDiff(wtId, {
        path: state.inspector.selectedFilePath || "",
        staged: state.inspector.diffMode === "staged",
      }),
    ]);

    if (reqSeq !== state.inspector.requestSeq || state.activeWorktreeId !== wtId) {
      return;
    }

    state.inspector.gitStatus = gitStatus;
    state.inspector.diffFiles = diffRes.files || [];
    state.inspector.diffLoaded = true;
    ctx.worktree.dirty_count = (gitStatus.files || []).length;
  } catch (err) {
    if (reqSeq === state.inspector.requestSeq && state.activeWorktreeId === wtId) {
      showToast(err.message, "error");
    }
  } finally {
    if (reqSeq === state.inspector.requestSeq && state.activeWorktreeId === wtId) {
      state.inspector.loading = false;
      renderSidebarRepos();
      renderInspector();
    }
  }
}

async function selectWorktree(worktreeId, preferredSessionId = null) {
  const changed = state.activeWorktreeId !== worktreeId;
  const prevActiveId = changed ? null : state.activeItemId;
  state.activeWorktreeId = worktreeId;
  const activeCtx = getActiveContext();
  if (activeCtx) {
    expandSidebarPath({
      repoId: activeCtx.repo.id,
      worktreeId,
      expandSessions: Boolean(preferredSessionId),
    });
  }
  const sessions = getActiveWorktreeSessions();

  if (preferredSessionId && sessions.some((s) => s.id === preferredSessionId)) {
    state.activeSessionId = preferredSessionId;
    state.activeItemId = preferredSessionId;
  } else if (changed || !sessions.some((s) => s.id === state.activeSessionId)) {
    state.activeSessionId = sessions[0] ? sessions[0].id : null;
    const items = getActiveWorktreeItems();
    state.activeItemId = state.activeSessionId || (items[0] ? items[0].id : null);
  }

  if (changed) {
    state.inspector.selectedFilePath = null;
    state.inspector.collapsedDiffFiles.clear();
    state.inspector.diffFiles = [];
    state.inspector.diffLoaded = false;
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = worktreeId;
  }

  if (state.activeItemId) {
    ensureItemVisible(state.activeItemId, { companionId: prevActiveId });
  }
  markVisibleSessionsRead({ rerender: false });

  renderAll();
  if (state.activeItemId) {
    focusItem(state.activeItemId);
  }
  await refreshInspectorData();
  if (state.inspector.tab === "files") {
    await loadFileExplorerDir("", { force: true });
  }
}

async function openDispatchedSession(sessionId) {
  if (!sessionId) {
    showToast("Session no longer exists", "error");
    return;
  }
  let entry = findSessionEntryById(sessionId);
  if (!entry) {
    try {
      await refreshFleet();
    } catch (err) {
      showToast(err.message || "Failed to refresh sessions", "error");
      return;
    }
    entry = findSessionEntryById(sessionId);
  }
  if (!entry) {
    showToast("Session no longer exists", "error");
    return;
  }
  if (entry.session.archived && !state.showArchived) {
    state.showArchived = true;
    writeBoolPref(SHOW_ARCHIVED_STORAGE_KEY, true);
  }
  await selectWorktree(entry.worktree.id, entry.session.id);
}

async function launchAgent(agentType, { mode = "", command = "", title = "" } = {}) {
  const ctx = getActiveContext();
  if (!ctx) {
    showToast("Add or select a repository worktree first.", "error");
    openModal("add-repo-modal");
    return;
  }

  const prevActiveId = state.activeItemId;
  const resolvedMode = mode || defaultModeForAgent(agentType);
  const dims = terminalManager.getEstimatedDimensions();
  try {
    const res = await api.createSession({
      worktree_id: ctx.worktree.id,
      agent_type: agentType,
      mode: resolvedMode,
      command: command || undefined,
      title: title || undefined,
      cols: dims.cols,
      rows: dims.rows,
    });
    const created = res.session;
    await refreshFleet();
    if (created && created.id) {
      expandSidebarPath({
        repoId: ctx.repo.id,
        worktreeId: ctx.worktree.id,
        expandSessions: true,
      });
      state.activeSessionId = created.id;
      state.activeItemId = created.id;
      ensureItemVisible(created.id, { companionId: prevActiveId });
      renderNeedsYou();
      renderSidebarRepos();
      renderSessionTabs();
      renderTerminalStage();
      renderInspector();
      focusItem(created.id);
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function toggleArchiveSession(sessionId) {
  if (!sessionId || state.archivingSessionIds.has(sessionId)) {
    return;
  }
  const session = findSessionById(sessionId);
  if (!session) {
    return;
  }
  const nextArchived = !session.archived;
  if (nextArchived && (session.status === "running" || session.status === "needs_input")) {
    showToast("Stop the active session before archiving", "info");
    return;
  }
  state.archivingSessionIds.add(sessionId);
  try {
    const res = await api.updateSession(sessionId, { archived: nextArchived });
    const liveSession = findSessionById(sessionId);
    if (liveSession) {
      if (res && res.session) {
        Object.assign(liveSession, res.session);
      } else {
        liveSession.archived = nextArchived;
      }
      if (nextArchived) {
        markSessionRead(sessionId, { persist: true, session: liveSession });
      }
    } else if (nextArchived) {
      markSessionRead(sessionId, { persist: true });
    }
    reconcileSelection();
    markVisibleSessionsRead({ rerender: false });
    renderAll();
    const targetForLabel = (res && res.session) || liveSession || session;
    const label = targetForLabel.title || targetForLabel.agent_type || "session";
    showToast(nextArchived ? `Archived "${label}"` : `Restored "${label}"`, "info");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    state.archivingSessionIds.delete(sessionId);
  }
}

const eventsReconnect = createWsReconnectController({
  isAborted: () => state.authLocked,
  onReconnect: () => connectEventsSocket(),
  onUnauthorized: () => lockAuth("Session expired. Enter your token to unlock."),
});

function connectEventsSocket() {
  if (state.authLocked) {
    return;
  }
  eventsReconnect.clearTimer();
  if (state.eventsWs && state.eventsWs.readyState <= WebSocket.OPEN) {
    return;
  }

  let didOpen = false;
  const ws = new WebSocket(buildWsUrl("/ws/events"));
  state.eventsWs = ws;

  ws.onopen = () => {
    if (state.authLocked || state.eventsWs !== ws) {
      ws.close();
      return;
    }
    const wasReconnect = state.eventsHasOpenedOnce;
    didOpen = true;
    state.eventsHasOpenedOnce = true;
    eventsReconnect.onOpen();
    if (wasReconnect) {
      scheduleFleetRefresh();
    }
  };

  ws.onmessage = (event) => {
    if (state.authLocked || state.eventsWs !== ws) {
      return;
    }
    let msg;
    try {
      msg = JSON.parse(event.data);
    } catch {
      return;
    }

    if (msg.type === "session_status" && msg.session_id) {
      applySessionStatus(msg.session_id, msg.status, msg.exit_code ?? null);
    } else if (msg.type === "session_updated" && msg.session) {
      applySessionUpdated(msg.session);
    } else if (msg.type === "sessions_changed") {
      scheduleFleetRefresh();
    } else if (msg.type === "settings_updated" && msg.settings) {
      applySettings(msg.settings);
    }
  };

  ws.onclose = (event) => {
    if (state.eventsWs !== ws) {
      return;
    }
    state.eventsWs = null;
    if (state.authLocked || event.code === 4001 || event.code === 1008) {
      return;
    }
    eventsReconnect.handleClose({ didOpen, code: event.code });
  };
}

function disconnectEventsSocket() {
  eventsReconnect.reset();
  if (state.eventsWs) {
    try {
      state.eventsWs.close(1000);
    } catch {}
    state.eventsWs = null;
  }
}

async function bootstrapApp() {
  try {
    const [health, reposRes] = await Promise.all([api.getHealth(), api.listRepos()]);
    state.health = health;
    if (health && health.settings) {
      applySettings(health.settings);
    }
    state.repos = reposRes.repos || [];
    state.fleetLoaded = true;
    reconcileSelection();
    syncUnreadWithFleet(null);
    renderAll();
    connectEventsSocket();
    await refreshInspectorData();
    if (state.inspector.tab === "files") {
      await loadFileExplorerDir("", { force: true });
    }
  } catch (err) {
    if (err.status !== 401) {
      showToast(err.message, "error");
    }
  }
}

function bindInspectorResizer() {
  const resizer = dom.inspectorResizer;
  let dragging = false;
  let pointerId = null;
  let startX = 0;
  let startWidth = 0;
  let currentWidth = 0;

  const onPointerMove = (event) => {
    currentWidth = clampInspectorWidth(startWidth + (startX - event.clientX));
    applyInspectorWidth(currentWidth, { persist: false });
  };

  const finishDrag = () => {
    if (!dragging) {
      return;
    }
    dragging = false;
    resizer.classList.remove("dragging");
    document.body.classList.remove("is-resizing-inspector");
    window.removeEventListener("pointermove", onPointerMove);
    window.removeEventListener("pointerup", finishDrag);
    window.removeEventListener("pointercancel", finishDrag);
    if (pointerId !== null) {
      try {
        resizer.releasePointerCapture(pointerId);
      } catch {}
    }
    pointerId = null;
    applyInspectorWidth(currentWidth, { persist: true });
    fitVisibleTerminals();
  };

  resizer.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) {
      return;
    }
    event.preventDefault();
    dragging = true;
    pointerId = event.pointerId;
    startX = event.clientX;
    startWidth = dom.inspectorPanel.getBoundingClientRect().width;
    currentWidth = clampInspectorWidth(startWidth);
    resizer.classList.add("dragging");
    document.body.classList.add("is-resizing-inspector");
    try {
      resizer.setPointerCapture(pointerId);
    } catch {}
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", finishDrag);
    window.addEventListener("pointercancel", finishDrag);
  });
}

function bindSidebarEvents() {
  dom.themeToggleBtn.addEventListener("click", toggleTheme);
  dom.footerThemeBtn.addEventListener("click", toggleTheme);
  dom.authThemeBtn.addEventListener("click", toggleTheme);

  dom.sidebarCollapseBtn.addEventListener("click", () => {
    setSidebarCollapsed(true);
  });

  dom.sidebarExpandBtn.addEventListener("click", () => {
    setSidebarCollapsed(false);
  });

  dom.sidebarSearchInput.addEventListener("input", () => {
    state.searchQuery = dom.sidebarSearchInput.value || "";
    renderSidebarRepos();
  });

  dom.addRepoBtn.addEventListener("click", () => {
    dom.repoPathInput.value = "";
    openModal("add-repo-modal");
    dom.repoPathInput.focus();
  });

  dom.toggleArchivedBtn.addEventListener("click", () => {
    toggleShowArchived();
  });

  dom.refreshFleetBtn.addEventListener("click", () => {
    refreshFleet({ reloadInspector: true }).catch((err) => showToast(err.message, "error"));
  });

  dom.envModalBtn.addEventListener("click", async () => {
    let refreshedHealth = null;
    try {
      refreshedHealth = await api.getHealth({ refresh: true });
    } catch (err) {
      showToast(err.message || "Failed to refresh environment info", "error");
    }
    if (refreshedHealth) {
      state.health = refreshedHealth;
      if (state.health.settings) {
        applySettings(state.health.settings);
      }
      renderHealth();
    }
    renderEnvModal();
    openModal("env-modal");
  });

  if (dom.footerOrcaCtlBtn) {
    dom.footerOrcaCtlBtn.addEventListener("click", async () => {
      if (state.togglingOrcaCtl) {
        return;
      }
      const nextVal = !(state.settings.orca_ctl_enabled !== false);
      state.togglingOrcaCtl = true;
      renderOrcaCtlToggle();
      try {
        const res = await api.updateSettings({ orca_ctl_enabled: nextVal });
        applySettings(res.settings || { orca_ctl_enabled: nextVal });
        showToast(
          nextVal
            ? "orca-ctl enabled (applies to new/restarted sessions)"
            : "orca-ctl disabled (applies to new/restarted sessions)",
          "info"
        );
      } catch (err) {
        showToast(err.message || "Failed to update settings", "error");
      } finally {
        state.togglingOrcaCtl = false;
        renderOrcaCtlToggle();
      }
    });
  }

  dom.needsYouList.addEventListener("click", (event) => {
    const btn = event.target.closest('[data-action="jump-session"]');
    if (!btn) {
      return;
    }
    selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
  });

  dom.unreadDoneStrip.addEventListener("click", (event) => {
    const clearBtn = event.target.closest('[data-action="mark-all-read"]');
    if (clearBtn) {
      event.stopPropagation();
      markAllUnreadRead();
      return;
    }
    const btn = event.target.closest('[data-action="jump-session"]');
    if (btn) {
      selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
    }
  });

  dom.workingStrip.addEventListener("click", (event) => {
    const toggleBtn = event.target.closest('[data-action="toggle-working-strip"]');
    if (toggleBtn) {
      state.workingStripExpanded = !state.workingStripExpanded;
      writeBoolPref(WORKING_STRIP_EXPANDED_STORAGE_KEY, state.workingStripExpanded);
      renderNeedsYou();
      return;
    }
    const btn = event.target.closest('[data-action="jump-session"]');
    if (btn) {
      selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
    }
  });

  dom.workspaceUnreadWrap.addEventListener("click", (event) => {
    const clearBtn = event.target.closest('[data-action="mark-all-read"]');
    if (clearBtn) {
      event.stopPropagation();
      markAllUnreadRead();
      return;
    }
    const jumpBtn = event.target.closest('[data-action="jump-session"]');
    if (jumpBtn) {
      event.stopPropagation();
      closeUnreadPopover();
      selectWorktree(jumpBtn.dataset.worktreeId, jumpBtn.dataset.sessionId);
      return;
    }
    const toggleBtn = event.target.closest('[data-action="toggle-unread-popover"]');
    if (toggleBtn) {
      event.stopPropagation();
      state.unreadPopoverOpen = !state.unreadPopoverOpen;
      dom.workspaceUnreadPopover.classList.toggle("hidden", !state.unreadPopoverOpen);
      dom.workspaceUnreadPill.setAttribute("aria-expanded", state.unreadPopoverOpen ? "true" : "false");
    }
  });

  document.addEventListener("mousedown", (event) => {
    if (state.unreadPopoverOpen && !dom.workspaceUnreadWrap.contains(event.target)) {
      closeUnreadPopover();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      markVisibleSessionsRead({ rerender: true });
    }
  });

  window.addEventListener("focus", () => {
    if (!document.hidden) {
      markVisibleSessionsRead({ rerender: true });
    }
  });

  dom.repoList.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") {
      return;
    }
    const row = event.target.closest(".nested-session-row");
    if (!row || event.target !== row) {
      return;
    }
    event.preventDefault();
    selectWorktree(row.dataset.worktreeId, row.dataset.sessionId);
  });

  dom.repoList.addEventListener("click", async (event) => {
    if (event.target.matches('[data-testid="rename-session-input"]')) {
      event.stopPropagation();
      return;
    }

    const actionEl = event.target.closest("[data-action]");
    if (!actionEl) {
      return;
    }
    const action = actionEl.dataset.action;

    if (action === "toggle-repo-collapse") {
      event.stopPropagation();
      toggleRepoCollapse(actionEl.dataset.repoId, {
        restoreFocus: document.activeElement === actionEl,
      });
      return;
    }

    if (action === "toggle-worktree-collapse") {
      event.stopPropagation();
      toggleWorktreeCollapse(actionEl.dataset.worktreeId, {
        restoreFocus: document.activeElement === actionEl,
      });
      return;
    }

    if (action === "open-add-repo") {
      openModal("add-repo-modal");
      dom.repoPathInput.focus();
      return;
    }

    if (action === "open-new-worktree") {
      event.stopPropagation();
      dom.wtRepoIdInput.value = actionEl.dataset.repoId;
      dom.worktreeModalTitle.textContent = "Create worktree";
      dom.wtRepoNameDisplay.textContent = actionEl.dataset.repoName || "Repository";
      dom.wtBranchInput.value = "";
      dom.wtBaseInput.value = "HEAD";
      dom.wtAgentSelect.value = "";
      openModal("worktree-modal");
      dom.wtBranchInput.focus();
      return;
    }

    if (action === "open-import-cli") {
      event.stopPropagation();
      openImportCliModal(actionEl.dataset.worktreeId, actionEl.dataset.branch || "");
      return;
    }

    if (action === "toggle-archive-session") {
      event.stopPropagation();
      if (!actionEl.disabled) {
        toggleArchiveSession(actionEl.dataset.sessionId);
      }
      return;
    }

    if (action === "rename-session") {
      event.stopPropagation();
      startInlineRename(actionEl.dataset.sessionId, actionEl.dataset.surface || "sidebar");
      return;
    }

    if (action === "close-session") {
      event.stopPropagation();
      requestCloseSession(actionEl.dataset.sessionId, actionEl);
      return;
    }

    if (action === "remove-repo") {
      event.stopPropagation();
      await handleRemoveRepoAction(actionEl.dataset.repoId, actionEl.dataset.repoName || "", actionEl);
      return;
    }

    if (action === "delete-worktree") {
      event.stopPropagation();
      await handleDeleteWorktreeAction(actionEl.dataset.worktreeId, actionEl.dataset.branch || "", actionEl);
      return;
    }

    if (action === "jump-session") {
      event.stopPropagation();
      await selectWorktree(actionEl.dataset.worktreeId, actionEl.dataset.sessionId);
      return;
    }

    if (action === "select-worktree") {
      await selectWorktree(actionEl.dataset.worktreeId);
    }
  });
}

function bindWorkspaceEvents() {
  bindInspectorResizer();

  dom.launchCustomBtn.addEventListener("click", () => {
    if (!getActiveContext()) {
      showToast("Add or select a repository worktree first.", "error");
      return;
    }
    dom.customCmdInput.value = "";
    dom.customTitleInput.value = "";
    openModal("custom-cmd-modal");
    dom.customCmdInput.focus();
  });

  dom.agentLauncher.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-agent]");
    if (btn) {
      launchAgent(btn.dataset.agent, { mode: btn.dataset.mode || defaultModeForAgent(btn.dataset.agent) });
    }
  });

  document.querySelector(".layout-switcher").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-layout]");
    if (!btn) {
      return;
    }
    state.layoutMode = btn.dataset.layout;
    if (state.activeItemId) {
      ensureItemVisible(state.activeItemId, {
        companionId:
          state.activeSessionId && state.activeSessionId !== state.activeItemId
            ? state.activeSessionId
            : null,
      });
    }
    markVisibleSessionsRead({ rerender: false });
    renderNeedsYou();
    renderSidebarRepos();
    renderLayoutButtons();
    renderSessionTabs();
    renderTerminalStage();
  });

  dom.inspectorToggleBtn.addEventListener("click", () => {
    state.inspectorOpen = !state.inspectorOpen;
    dom.appShell.classList.toggle("inspector-collapsed", !state.inspectorOpen);
    dom.inspectorToggleBtn.classList.toggle("active", state.inspectorOpen);
    fitVisibleTerminals();
  });

  dom.quickSendToggle.addEventListener("click", () => {
    state.quickSendOpen = !state.quickSendOpen;
    dom.quickSendBar.classList.toggle("hidden", !state.quickSendOpen);
    dom.quickSendToggle.classList.toggle("active", state.quickSendOpen);
    fitVisibleTerminals();
    if (state.quickSendOpen) {
      dom.quickSendInput.focus();
    }
  });

  dom.quickSendForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.quickSendPending) {
      return;
    }
    const text = dom.quickSendInput.value;
    if (!text) {
      return;
    }
    if (!state.activeSessionId) {
      showToast("No active session selected.", "error");
      return;
    }
    const submit = !dom.quickSendSubmitToggle.checked;
    const activeSession = findSessionById(state.activeSessionId);
    state.quickSendPending = true;
    try {
      if (activeSession && activeSession.mode === "chat") {
        chatManager.ensure(activeSession);
        if (submit) {
          if (activeSession.status === "needs_input") {
            showToast("Resolve the pending approval or click Stop first", "info");
            return;
          }
          const ok =
            activeSession.status === "running"
              ? await chatManager.steerText(activeSession.id, text)
              : await chatManager.sendText(activeSession.id, text);
          if (ok) {
            dom.quickSendInput.value = "";
          }
        } else {
          chatManager.insertText(activeSession.id, text, { focus: true });
          dom.quickSendInput.value = "";
        }
      } else {
        await api.sendSessionInput(state.activeSessionId, text, submit);
        dom.quickSendInput.value = "";
        terminalManager.focus(state.activeSessionId);
      }
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      state.quickSendPending = false;
    }
  });

  dom.sessionTabs.addEventListener(
    "wheel",
    (event) => {
      if (dom.sessionTabs.scrollWidth <= dom.sessionTabs.clientWidth + 1) {
        return;
      }
      if (Math.abs(event.deltaY) > Math.abs(event.deltaX)) {
        event.preventDefault();
        dom.sessionTabs.scrollLeft += event.deltaY;
      }
    },
    { passive: false }
  );

  dom.sessionTabs.addEventListener("scroll", syncSessionTabsScrollButtons, { passive: true });
  dom.sessionTabsScrollLeft.addEventListener("click", () => {
    dom.sessionTabs.scrollBy({ left: -200, behavior: "smooth" });
  });
  dom.sessionTabsScrollRight.addEventListener("click", () => {
    dom.sessionTabs.scrollBy({ left: 200, behavior: "smooth" });
  });
  if (typeof ResizeObserver === "function") {
    new ResizeObserver(syncSessionTabsScrollButtons).observe(dom.sessionTabs);
  }

  dom.sessionTabs.addEventListener("click", (event) => {
    if (event.target.matches('[data-testid="rename-session-input"]')) {
      event.stopPropagation();
      return;
    }
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      requestCloseSession(closeBtn.dataset.sessionId, closeBtn);
      return;
    }
    const closeFileBtn = event.target.closest('[data-action="close-file-tab"]');
    if (closeFileBtn) {
      event.stopPropagation();
      closeFileTab(closeFileBtn.dataset.itemId);
      return;
    }
    const addBtn = event.target.closest('[data-action="quick-new-session"]');
    if (addBtn) {
      event.stopPropagation();
      launchAgent("claude", { mode: "chat" });
      return;
    }
    const tab = event.target.closest('[data-action="select-item"]');
    if (tab) {
      selectWorkspaceItem(tab.dataset.itemId, { focus: true });
    }
  });

  dom.terminalEmpty.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-action]");
    if (!btn) {
      return;
    }
    if (btn.dataset.action === "open-add-repo") {
      openModal("add-repo-modal");
      dom.repoPathInput.focus();
    } else if (btn.dataset.action === "launch-agent") {
      launchAgent(btn.dataset.agent, {
        mode: btn.dataset.mode || defaultModeForAgent(btn.dataset.agent),
      });
    } else if (btn.dataset.action === "open-import-cli") {
      openImportCliModal(btn.dataset.worktreeId, btn.dataset.branch || "");
    }
  });

  dom.terminalGrid.addEventListener("click", (event) => {
    const archiveBtn = event.target.closest('[data-action="toggle-archive-session"]');
    if (archiveBtn) {
      event.stopPropagation();
      if (!archiveBtn.disabled) {
        toggleArchiveSession(archiveBtn.dataset.sessionId);
      }
      return;
    }
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      requestCloseSession(closeBtn.dataset.sessionId, closeBtn);
      return;
    }
    const closeFileBtn = event.target.closest('[data-action="close-file-tab"]');
    if (closeFileBtn) {
      event.stopPropagation();
      closeFileTab(closeFileBtn.dataset.itemId);
      return;
    }
    const launchBtn = event.target.closest('[data-action="launch-agent"]');
    if (launchBtn) {
      launchAgent(launchBtn.dataset.agent, {
        mode: launchBtn.dataset.mode || defaultModeForAgent(launchBtn.dataset.agent),
      });
    }
  });

  dom.inspectorPanel.querySelector(".inspector-tabs").addEventListener("click", (event) => {
    const btn = event.target.closest(".tab-btn");
    if (!btn) {
      return;
    }
    state.inspector.tab = btn.dataset.tab;
    renderInspector();
    if (state.inspector.tab === "files") {
      loadFileExplorerDir("");
    }
  });

  bindInspectorEvents(dom.inspectorBody, {
    async onToggleDir(dirPath) {
      if (state.fileExplorer.expandedDirs.has(dirPath)) {
        state.fileExplorer.expandedDirs.delete(dirPath);
        renderInspector();
        return;
      }
      state.fileExplorer.expandedDirs.add(dirPath);
      renderInspector();
      await loadFileExplorerDir(dirPath);
    },
    onOpenExplorerFile(relPath) {
      if (state.activeWorktreeId && relPath) {
        openFileTab(state.activeWorktreeId, relPath);
      }
    },
    onMentionFile(relPath) {
      if (state.activeWorktreeId && relPath) {
        mentionInChat(state.activeWorktreeId, `@${relPath}`);
      }
    },
    onFileSearch(query) {
      handleFileExplorerSearch(query);
    },
    async onRefreshFiles() {
      const ctx = getActiveContext();
      if (!ctx) {
        return;
      }
      const targetWorktreeId = ctx.worktree.id;
      const prevExpanded = new Set(state.fileExplorer.expandedDirs);
      const prevQuery = state.fileExplorer.searchQuery;
      const nextExplorer = createFileExplorerState();
      nextExplorer.worktreeId = targetWorktreeId;
      nextExplorer.expandedDirs = prevExpanded;
      nextExplorer.searchQuery = prevQuery;
      state.fileExplorer = nextExplorer;
      await loadFileExplorerDir("", { force: true, worktreeId: targetWorktreeId });
      if (state.activeWorktreeId !== targetWorktreeId || state.fileExplorer !== nextExplorer) {
        return;
      }
      for (const dirPath of prevExpanded) {
        if (state.activeWorktreeId !== targetWorktreeId || state.fileExplorer !== nextExplorer) {
          return;
        }
        await loadFileExplorerDir(dirPath, { force: true, worktreeId: targetWorktreeId });
      }
      if (state.activeWorktreeId !== targetWorktreeId || state.fileExplorer !== nextExplorer) {
        return;
      }
      if (prevQuery.trim()) {
        handleFileExplorerSearch(prevQuery);
      }
    },
    async onStageFile(path) {
      const ctx = getActiveContext();
      if (!ctx) {
        return;
      }
      try {
        await api.stageFiles(ctx.worktree.id, { path, all: false });
        await refreshInspectorData();
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    async onUnstageFile(path) {
      const ctx = getActiveContext();
      if (!ctx) {
        return;
      }
      try {
        await api.unstageFile(ctx.worktree.id, path);
        await refreshInspectorData();
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    async onStageAll() {
      const ctx = getActiveContext();
      if (!ctx) {
        return;
      }
      try {
        await api.stageFiles(ctx.worktree.id, { path: null, all: true });
        await refreshInspectorData();
        showToast("Staged all changes", "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    async onSelectFile(path) {
      const nextPath = state.inspector.selectedFilePath === path ? null : path;
      state.inspector.selectedFilePath = nextPath;
      if (nextPath) {
        const files = (state.inspector.gitStatus && state.inspector.gitStatus.files) || [];
        const file = files.find((f) => f.path === nextPath);
        if (file) {
          if (
            state.inspector.diffMode === "unstaged" &&
            file.staged &&
            !file.unstaged &&
            !file.untracked
          ) {
            state.inspector.diffMode = "staged";
          } else if (
            state.inspector.diffMode === "staged" &&
            !file.staged &&
            (file.unstaged || file.untracked)
          ) {
            state.inspector.diffMode = "unstaged";
          }
        }
      }
      await refreshInspectorData();
    },
    async onSetDiffMode(mode) {
      state.inspector.diffMode = mode;
      await refreshInspectorData();
    },
    onToggleDiffWrap() {
      state.inspector.diffWrap = !state.inspector.diffWrap;
      renderInspector();
    },
    onToggleDiffFile(path) {
      if (!path) {
        return;
      }
      if (state.inspector.collapsedDiffFiles.has(path)) {
        state.inspector.collapsedDiffFiles.delete(path);
      } else {
        state.inspector.collapsedDiffFiles.add(path);
      }
      renderInspector();
    },
    async onRefreshGit() {
      await refreshInspectorData();
    },
  });

  let committing = false;
  const commitSubmitBtn = dom.commitBar.querySelector('button[type="submit"]');
  dom.commitBar.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (committing) {
      return;
    }
    const ctx = getActiveContext();
    const message = dom.commitMessageInput.value.trim();
    if (!ctx) {
      showToast("Select a worktree first.", "error");
      return;
    }
    if (!message) {
      showToast("Enter a commit message.", "error");
      return;
    }
    const targetWorktreeId = ctx.worktree.id;
    committing = true;
    if (commitSubmitBtn) {
      commitSubmitBtn.disabled = true;
    }
    try {
      const res = await api.commitChanges(targetWorktreeId, message);
      if (state.activeWorktreeId === targetWorktreeId) {
        dom.commitMessageInput.value = "";
        await refreshInspectorData();
      }
      const shortHash = res.commit_hash ? ` (${res.commit_hash.slice(0, 7)})` : "";
      showToast(`Committed changes${shortHash}`, "success");
    } catch (err) {
      showToast(err.message, "error");
    } finally {
      committing = false;
      if (commitSubmitBtn) {
        commitSubmitBtn.disabled = false;
      }
    }
  });
}

function bindKeyboardEvents() {
  document.addEventListener("dblclick", (event) => {
    const titleEl = event.target.closest("[data-rename-dblclick]");
    if (!titleEl) {
      return;
    }
    event.stopPropagation();
    startInlineRename(titleEl.dataset.renameDblclick, titleEl.dataset.renameSurface || "sidebar");
  });

  document.addEventListener("keydown", (event) => {
    if (!dom.confirmActionModal.classList.contains("hidden") && event.key === "Tab") {
      const focusables = [
        dom.confirmActionDismissBtn,
        dom.confirmActionCancelBtn,
        dom.confirmActionOkBtn,
      ].filter((el) => el && !el.disabled);
      if (focusables.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const current = document.activeElement;
      if (event.shiftKey) {
        if (current === first || !focusables.includes(current)) {
          event.preventDefault();
          last.focus();
        }
      } else if (current === last || !focusables.includes(current)) {
        event.preventDefault();
        first.focus();
      }
      return;
    }
    if (!dom.closeSessionModal.classList.contains("hidden") && event.key === "Tab") {
      const focusables = [
        dom.closeSessionDismissBtn,
        dom.closeSessionCancelBtn,
        dom.closeSessionConfirmBtn,
      ].filter((el) => el && !el.disabled);
      if (focusables.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const current = document.activeElement;
      if (event.shiftKey) {
        if (current === first || !focusables.includes(current)) {
          event.preventDefault();
          last.focus();
        }
      } else if (current === last || !focusables.includes(current)) {
        event.preventDefault();
        first.focus();
      }
      return;
    }
    if (event.target.matches('[data-testid="rename-session-input"]')) {
      if (event.key === "Enter") {
        event.preventDefault();
        commitInlineRename(event.target);
      } else if (event.key === "Escape") {
        event.preventDefault();
        cancelInlineRename();
      }
      return;
    }
    if (event.key === "Escape") {
      closeUnreadPopover();
      closeAllModals();
    }
  });

  document.addEventListener(
    "blur",
    (event) => {
      if (event.target && event.target.matches && event.target.matches('[data-testid="rename-session-input"]')) {
        commitInlineRename(event.target);
      }
    },
    true
  );
}

function bindGlobalEvents() {
  bindSidebarEvents();
  bindModalEvents();
  bindWorkspaceEvents();
  bindKeyboardEvents();
}

async function init() {
  applyTheme(state.theme, { persist: false });
  initInspectorWidth();

  setUnauthorizedHandler(() => {
    lockAuth("Session expired. Enter your token to unlock.");
  });

  bindGlobalEvents();

  try {
    const authStatus = await api.getAuthStatus();
    if (authStatus.auth_required && !authStatus.authenticated) {
      lockAuth();
      return;
    }
    unlockAuth();
    await bootstrapApp();
  } catch (err) {
    showToast(err.message, "error");
  }
}

init();
