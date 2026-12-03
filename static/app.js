import { api, buildWsUrl, setUnauthorizedHandler } from "./api.js";
import { closeActiveImageLightbox } from "./chat_media.js";
import { ChatManager } from "./chat_view.js";
import { bindInspectorEvents, renderInspectorBody } from "./diff_review.js";
import { CodeViewerManager, createFileExplorerState } from "./file_viewer.js";
import { escapeHtml } from "./markdown.js";
import { TerminalManager } from "./terminal.js";
import {
  checkWsFailureRecovery,
  compactModelLabel,
  computeWsBackoffMs,
  copyTextToClipboard,
  getDocumentTheme,
} from "./ui_utils.js";

const THEME_STORAGE_KEY = "orca_web_theme";
const INSPECTOR_WIDTH_STORAGE_KEY = "orca.inspectorWidth";
const UNREAD_STORAGE_KEY = "orca_web_unread_v1";
const SHOW_ARCHIVED_STORAGE_KEY = "orca_web_show_archived_v1";
const SIDEBAR_COLLAPSE_STORAGE_KEY = "orca_web_sidebar_collapse_v1";
const WORKING_STRIP_EXPANDED_STORAGE_KEY = "orca_web_working_strip_expanded_v1";
const BASE_DOCUMENT_TITLE = "Orca Web — Offline Agentic IDE";
const INSPECTOR_MIN_WIDTH = 300;
const INSPECTOR_MAX_WIDTH = 780;

const LAYOUT_CAPACITY = {
  single: 1,
  split2: 2,
  grid4: 4,
};

const STATUS_LABEL = {
  running: "Working",
  needs_input: "Needs You",
  idle: "Ready",
  exited: "Exited",
};

const MAX_EVENTS_FAILED_OPENS = 3;

const PENCIL_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.2 2.5l2.3 2.3L6 12.3l-3 .7.7-3 7.5-7.5z"></path></svg>`;
const ARCHIVE_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2.5" width="12" height="3" rx="1"></rect><path d="M3.2 5.5v7.2a1 1 0 0 0 1 1h7.6a1 1 0 0 0 1-1V5.5"></path><path d="M6.5 8.5h3"></path></svg>`;
const UNARCHIVE_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2.5" width="12" height="3" rx="1"></rect><path d="M3.2 5.5v7.2a1 1 0 0 0 1 1h7.6a1 1 0 0 0 1-1V5.5"></path><path d="M8 11.4V7.6M6.3 9.2L8 7.5l1.7 1.7"></path></svg>`;
const IMPORT_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.5v7.5M5 7l3 3 3-3M2.8 11.5v1.3a1 1 0 0 0 1 1h8.4a1 1 0 0 0 1-1v-1.3"></path></svg>`;
const SIDEBAR_CHEVRON_SVG = `<svg class="sidebar-chevron-svg" viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4.5 6.2L8 9.8l3.5-3.6"></path></svg>`;
const FILE_TAB_SVG = `<svg class="agent-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;

const state = {
  theme: getDocumentTheme(),
  sidebarCollapsed: false,
  searchQuery: "",
  authLocked: false,
  health: {
    version: "0.4.3",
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
  importWorktreeId: null,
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
  fileSearchTimer: null,
  fileSearchSeq: 0,
  quickSendOpen: false,
  quickSendPending: false,
  eventsWs: null,
  eventsReconnectTimer: null,
  eventsAttempt: 0,
  eventsFailedOpens: 0,
  eventsHasOpenedOnce: false,
  fleetRefreshTimer: null,
  fleetRefreshSeq: 0,
  fleetLoaded: false,
  unreadDoneBySession: new Map(),
  lastReadBySession: new Map(),
  unreadPopoverOpen: false,
  pendingCloseSessionId: null,
  closingSession: false,
  closeSessionReturnFocus: null,
  pendingConfirmAction: null,
  confirmActionReturnFocus: null,
  showArchived: false,
  workingStripExpanded: false,
  archivingSessionIds: new Set(),
  removingWorktreeIds: new Set(),
  removingRepoIds: new Set(),
  collapsedRepoIds: new Set(),
  collapsedWorktreeIds: new Set(),
};

function loadShowArchivedPref() {
  try {
    return window.localStorage.getItem(SHOW_ARCHIVED_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function saveShowArchivedPref(visible) {
  try {
    window.localStorage.setItem(SHOW_ARCHIVED_STORAGE_KEY, visible ? "1" : "0");
  } catch {}
}

state.showArchived = loadShowArchivedPref();

function loadWorkingStripExpandedPref() {
  try {
    return window.localStorage.getItem(WORKING_STRIP_EXPANDED_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

function saveWorkingStripExpandedPref(expanded) {
  try {
    window.localStorage.setItem(WORKING_STRIP_EXPANDED_STORAGE_KEY, expanded ? "1" : "0");
  } catch {}
}

state.workingStripExpanded = loadWorkingStripExpandedPref();

function loadUnreadStore() {
  try {
    const raw = window.localStorage.getItem(UNREAD_STORAGE_KEY);
    if (!raw) {
      return;
    }
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object") {
      if (parsed.unread && typeof parsed.unread === "object") {
        for (const [sid, ts] of Object.entries(parsed.unread)) {
          if (sid && Number.isFinite(Number(ts))) {
            state.unreadDoneBySession.set(sid, Number(ts));
          }
        }
      }
      if (parsed.lastRead && typeof parsed.lastRead === "object") {
        for (const [sid, ts] of Object.entries(parsed.lastRead)) {
          if (sid && Number.isFinite(Number(ts))) {
            state.lastReadBySession.set(sid, Number(ts));
          }
        }
      }
    }
  } catch {}
}

function saveUnreadStore() {
  try {
    const payload = {
      unread: Object.fromEntries(state.unreadDoneBySession.entries()),
      lastRead: Object.fromEntries(state.lastReadBySession.entries()),
    };
    window.localStorage.setItem(UNREAD_STORAGE_KEY, JSON.stringify(payload));
  } catch {}
}

loadUnreadStore();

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

function renderAgentIcon(agentType, size = 12) {
  const kind = String(agentType || "").toLowerCase();
  if (kind === "claude") {
    return `<svg class="agent-svg agent-claude" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M8 1.5v13M1.5 8h13M3.4 3.4l9.2 9.2M12.6 3.4l-9.2 9.2"></path></svg>`;
  }
  if (kind === "codex") {
    return `<svg class="agent-svg agent-codex" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="5.5"></circle><path d="M8 2.5a3 3 0 0 1 2.6 4.5L5.4 9a3 3 0 0 0 2.6 4.5"></path></svg>`;
  }
  if (kind === "shell") {
    return `<svg class="agent-svg agent-shell" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5L6.5 8 3 11.5M8.5 11.5h4.5"></path></svg>`;
  }
  return `<svg class="agent-svg agent-custom" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="3" width="11" height="10" rx="2"></rect><path d="M5.5 6.5L7.5 8l-2 1.5M9 9.5h2"></path></svg>`;
}

function renderStatusGlyph(status, { withDataAttr = false } = {}) {
  const normalized = status || "idle";
  const attr = withDataAttr ? " data-pane-dot" : "";
  if (normalized === "running") {
    return `<span class="status-glyph status-running" title="Working"${attr}><svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12.8 5.2A5.5 5.5 0 1 0 13.5 8"></path></svg></span>`;
  }
  return `<span class="status-dot status-${escapeHtml(normalized)}" title="${escapeHtml(STATUS_LABEL[normalized] || normalized)}"${attr}></span>`;
}

function resolveWorktreeStatus(sessions) {
  if (!sessions || sessions.length === 0) {
    return "empty";
  }
  if (sessions.some((s) => s.status === "needs_input")) {
    return "needs_input";
  }
  if (sessions.some((s) => s.status === "running")) {
    return "running";
  }
  if (sessions.some((s) => s.status === "idle")) {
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

function openModal(modalId) {
  const el = document.getElementById(modalId);
  if (el) {
    el.classList.remove("hidden");
  }
}

function closeModal(modalId, { force = false, restoreFocus = false } = {}) {
  if (modalId === "close-session-modal" && state.closingSession && !force) {
    return;
  }
  const el = document.getElementById(modalId);
  if (el) {
    el.classList.add("hidden");
  }
  if (modalId === "close-session-modal") {
    state.pendingCloseSessionId = null;
    const ret = state.closeSessionReturnFocus;
    state.closeSessionReturnFocus = null;
    if (restoreFocus && ret) {
      let target = ret.el && ret.el.isConnected ? ret.el : null;
      if (!target && ret.testId) {
        target = document.querySelector(`[data-testid="${ret.testId}"]`);
      }
      if (target && typeof target.focus === "function") {
        target.focus();
      }
    }
  }
  if (modalId === "confirm-action-modal") {
    const pending = state.pendingConfirmAction;
    state.pendingConfirmAction = null;
    const ret = state.confirmActionReturnFocus;
    state.confirmActionReturnFocus = null;
    if (pending) {
      pending.resolve(false);
    }
    if (restoreFocus && ret) {
      let target = ret.el && ret.el.isConnected ? ret.el : null;
      if (!target && ret.testId) {
        target = document.querySelector(`[data-testid="${CSS.escape(ret.testId)}"]`);
      }
      if (target && typeof target.focus === "function") {
        target.focus();
      }
    }
  }
}

function closeAllModals({ force = false } = {}) {
  for (const id of [
    "add-repo-modal",
    "worktree-modal",
    "custom-cmd-modal",
    "import-cli-modal",
    "env-modal",
    "close-session-modal",
    "confirm-action-modal",
  ]) {
    closeModal(id, { force, restoreFocus: !force });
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
  state.eventsAttempt = 0;
  state.eventsFailedOpens = 0;
  state.eventsHasOpenedOnce = false;
  dom.authOverlay.classList.add("hidden");
  dom.authError.classList.add("hidden");
  dom.authTokenInput.value = "";
}

function renderHealth() {
  dom.appVersion.textContent = `v${state.health.version || "0.4.3"}`;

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

function isSessionVisibleOnScreen(sessionId) {
  if (!sessionId || document.hidden) {
    return false;
  }
  return getVisibleItems().some((it) => it.kind === "chat" && it.id === sessionId);
}

function getSessionUpdatedMs(session) {
  if (!session) {
    return 0;
  }
  return Date.parse(session.updated_at || session.created_at || "") || 0;
}

function markSessionRead(sessionId, { persist = true, timestamp = Date.now(), session = null } = {}) {
  if (!sessionId) {
    return false;
  }
  const target = session || findSessionById(sessionId);
  const hadUnread = state.unreadDoneBySession.delete(sessionId);
  const prevRead = state.lastReadBySession.get(sessionId) || 0;
  const nextRead = Math.max(prevRead, timestamp, getSessionUpdatedMs(target));
  const readChanged = nextRead !== prevRead;
  if (readChanged) {
    state.lastReadBySession.set(sessionId, nextRead);
  }
  if (persist && (hadUnread || readChanged)) {
    saveUnreadStore();
  }
  return hadUnread;
}

function markVisibleSessionsRead({ rerender = true } = {}) {
  if (document.hidden) {
    return false;
  }
  const now = Date.now();
  let clearedAny = false;
  let dirty = false;
  for (const item of getVisibleItems()) {
    if (item.kind !== "chat") {
      continue;
    }
    const hadUnread = state.unreadDoneBySession.delete(item.id);
    const prevRead = state.lastReadBySession.get(item.id) || 0;
    const nextRead = Math.max(prevRead, now, getSessionUpdatedMs(item.session));
    if (hadUnread) {
      clearedAny = true;
      dirty = true;
    }
    if (nextRead > prevRead) {
      state.lastReadBySession.set(item.id, nextRead);
      dirty = true;
    }
  }
  if (dirty) {
    saveUnreadStore();
  }
  if (clearedAny && rerender) {
    renderNeedsYou();
    renderSidebarRepos();
    renderSessionTabs();
  }
  return clearedAny;
}

function markAllUnreadRead() {
  const now = Date.now();
  state.unreadDoneBySession.clear();
  for (const { session } of getAllSessions()) {
    if (session.mode === "chat") {
      const prevRead = state.lastReadBySession.get(session.id) || 0;
      state.lastReadBySession.set(session.id, Math.max(prevRead, now, getSessionUpdatedMs(session)));
    }
  }
  state.unreadPopoverOpen = false;
  saveUnreadStore();
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
}

function handleChatCompletionTransition(session, prevStatus, nextStatus) {
  if (!session || session.mode !== "chat" || session.archived) {
    return;
  }
  if (nextStatus === "running") {
    if (state.unreadDoneBySession.delete(session.id)) {
      saveUnreadStore();
    }
    return;
  }
  const wasActive = prevStatus === "running" || prevStatus === "needs_input";
  const isFinished = nextStatus === "idle" || nextStatus === "exited";
  if (!wasActive || !isFinished) {
    return;
  }
  if (isSessionVisibleOnScreen(session.id)) {
    markSessionRead(session.id, { persist: true });
    return;
  }
  state.unreadDoneBySession.set(session.id, Date.now());
  saveUnreadStore();
}

function syncUnreadWithFleet(prevStatusById = null) {
  const validChatIds = new Set();
  const now = Date.now();
  let dirty = false;

  for (const { session } of getAllSessions()) {
    if (session.mode !== "chat") {
      continue;
    }
    validChatIds.add(session.id);
    if (session.archived) {
      if (state.unreadDoneBySession.delete(session.id)) {
        dirty = true;
      }
      const prevRead = state.lastReadBySession.get(session.id) || 0;
      const updatedMs = Date.parse(session.updated_at || session.created_at || "") || 0;
      const nextRead = Math.max(prevRead, now, updatedMs);
      if (nextRead > prevRead) {
        state.lastReadBySession.set(session.id, nextRead);
        dirty = true;
      }
      continue;
    }
    const updatedMs = Date.parse(session.updated_at || session.created_at || "") || 0;
    if (prevStatusById && prevStatusById.has(session.id)) {
      handleChatCompletionTransition(session, prevStatusById.get(session.id), session.status);
    } else if (!state.lastReadBySession.has(session.id)) {
      state.lastReadBySession.set(session.id, Math.max(now, updatedMs));
      dirty = true;
    } else if (
      session.status === "idle" &&
      updatedMs > state.lastReadBySession.get(session.id) + 1500 &&
      !isSessionVisibleOnScreen(session.id)
    ) {
      if (!state.unreadDoneBySession.has(session.id)) {
        state.unreadDoneBySession.set(session.id, updatedMs);
        dirty = true;
      }
    }
    if (session.status === "running" && state.unreadDoneBySession.delete(session.id)) {
      dirty = true;
    }
  }

  for (const sid of Array.from(state.unreadDoneBySession.keys())) {
    if (!validChatIds.has(sid)) {
      state.unreadDoneBySession.delete(sid);
      dirty = true;
    }
  }
  for (const sid of Array.from(state.lastReadBySession.keys())) {
    if (!validChatIds.has(sid)) {
      state.lastReadBySession.delete(sid);
      dirty = true;
    }
  }

  if (dirty) {
    saveUnreadStore();
  }
  markVisibleSessionsRead({ rerender: false });
}

function getUnreadDoneEntries() {
  return getAllSessions()
    .filter(
      ({ session }) =>
        session.mode === "chat" &&
        !session.archived &&
        state.unreadDoneBySession.has(session.id) &&
        session.status !== "needs_input"
    )
    .sort(
      (a, b) =>
        (state.unreadDoneBySession.get(b.session.id) || 0) -
        (state.unreadDoneBySession.get(a.session.id) || 0)
    );
}

function closeUnreadPopover() {
  if (!state.unreadPopoverOpen) {
    return;
  }
  state.unreadPopoverOpen = false;
  if (dom.workspaceUnreadPopover) {
    dom.workspaceUnreadPopover.classList.add("hidden");
  }
  if (dom.workspaceUnreadPill) {
    dom.workspaceUnreadPill.setAttribute("aria-expanded", "false");
  }
}

function renderNotificationItemHtml({ repo, worktree, session }, variant) {
  const isDone = variant === "done";
  const itemCls = isDone ? "needs-you-item unread-done-item" : "needs-you-item";
  const pillCls = isDone ? "needs-you-pill unread-done-pill" : "needs-you-pill";
  const testPrefix = isDone ? "unread-done-item" : "needs-you-item";
  return `
    <button
      type="button"
      class="${itemCls}"
      data-action="jump-session"
      data-worktree-id="${escapeHtml(worktree.id)}"
      data-session-id="${escapeHtml(session.id)}"
      data-testid="${testPrefix}-${escapeHtml(session.id)}"
    >
      <div class="needs-you-main">
        <span class="needs-you-title">
          ${renderAgentIcon(session.agent_type, 11)}
          <span>${escapeHtml(session.title || session.agent_type)}</span>
        </span>
        <span class="needs-you-sub">${escapeHtml(repo.name)} · ${escapeHtml(worktree.branch)}</span>
      </div>
      <span class="${pillCls}">Jump</span>
    </button>
  `;
}

function renderWorkingItemHtml({ repo, worktree, session }) {
  const isActive = worktree.id === state.activeWorktreeId && session.id === state.activeItemId;
  return `
    <button
      type="button"
      class="working-item${isActive ? " active" : ""}"
      data-action="jump-session"
      data-worktree-id="${escapeHtml(worktree.id)}"
      data-session-id="${escapeHtml(session.id)}"
      data-testid="working-item-${escapeHtml(session.id)}"
    >
      <span class="working-item-top">
        ${renderAgentIcon(session.agent_type, 11)}
        <span class="working-item-title">${escapeHtml(session.title || session.agent_type)}</span>
      </span>
      <span class="working-item-sub">${escapeHtml(repo.name)} · ${escapeHtml(worktree.branch)}</span>
    </button>
  `;
}

function renderNeedsYou() {
  const allSessions = getAllSessions();
  const needing = allSessions.filter(
    ({ session }) => !session.archived && session.status === "needs_input"
  );
  const unreadDone = getUnreadDoneEntries();
  const working = allSessions
    .filter(({ session }) => !session.archived && session.status === "running")
    .sort((a, b) =>
      String(b.session.updated_at || b.session.created_at || "").localeCompare(
        String(a.session.updated_at || a.session.created_at || "")
      )
    );

  dom.needsYouCount.textContent = String(needing.length);
  if (needing.length === 0) {
    dom.needsYouStrip.classList.add("hidden");
    dom.needsYouList.innerHTML = "";
  } else {
    dom.needsYouStrip.classList.remove("hidden");
    dom.needsYouList.innerHTML = needing.map((entry) => renderNotificationItemHtml(entry, "needs_you")).join("");
  }

  dom.unreadDoneCount.textContent = String(unreadDone.length);
  if (unreadDone.length === 0) {
    dom.unreadDoneStrip.classList.add("hidden");
    dom.unreadDoneList.innerHTML = "";
  } else {
    dom.unreadDoneStrip.classList.remove("hidden");
    dom.unreadDoneList.innerHTML = unreadDone.map((entry) => renderNotificationItemHtml(entry, "done")).join("");
  }

  dom.workingCount.textContent = String(working.length);
  if (working.length === 0) {
    dom.workingStrip.classList.add("hidden");
    dom.workingList.classList.add("hidden");
    dom.workingList.innerHTML = "";
  } else {
    const expanded = Boolean(state.workingStripExpanded);
    dom.workingStrip.classList.remove("hidden");
    dom.workingStripToggle.classList.toggle("is-collapsed", !expanded);
    dom.workingStripToggle.setAttribute("aria-expanded", expanded ? "true" : "false");
    dom.workingList.classList.toggle("hidden", !expanded);
    dom.workingList.innerHTML = expanded
      ? working.map((entry) => renderWorkingItemHtml(entry)).join("")
      : "";
  }

  const totalAlerts = needing.length + unreadDone.length;
  document.title = totalAlerts > 0 ? `(${totalAlerts}) ${BASE_DOCUMENT_TITLE}` : BASE_DOCUMENT_TITLE;

  if (totalAlerts === 0) {
    state.unreadPopoverOpen = false;
    dom.workspaceUnreadWrap.classList.add("hidden");
    dom.workspaceUnreadPill.innerHTML = "";
    dom.workspaceUnreadPill.setAttribute("aria-expanded", "false");
    dom.workspaceUnreadPopover.classList.add("hidden");
    dom.workspaceUnreadPopover.innerHTML = "";
    return;
  }

  dom.workspaceUnreadWrap.classList.remove("hidden");
  dom.workspaceUnreadPill.classList.toggle("has-needs-you", needing.length > 0);
  dom.workspaceUnreadPill.classList.toggle("has-done-only", needing.length === 0 && unreadDone.length > 0);

  const pillParts = [];
  if (needing.length > 0) {
    pillParts.push(
      `<span class="workspace-unread-seg"><span class="status-dot status-needs_input"></span><span>${needing.length} Needs You</span></span>`
    );
  }
  if (unreadDone.length > 0) {
    pillParts.push(
      `<span class="workspace-unread-seg"><span class="unread-dot-inline"></span><span>${unreadDone.length} Done</span></span>`
    );
  }
  dom.workspaceUnreadPill.innerHTML = pillParts.join(`<span class="workspace-unread-sep">·</span>`);
  dom.workspaceUnreadPill.setAttribute("aria-expanded", state.unreadPopoverOpen ? "true" : "false");

  const popSections = [];
  if (needing.length > 0) {
    popSections.push(`
      <div class="workspace-unread-section">
        <div class="workspace-unread-section-head is-amber">
          <span class="status-dot status-needs_input"></span>
          <span>Needs You (${needing.length})</span>
        </div>
        ${needing.map((entry) => renderNotificationItemHtml(entry, "needs_you")).join("")}
      </div>
    `);
  }
  if (unreadDone.length > 0) {
    popSections.push(`
      <div class="workspace-unread-section">
        <div class="workspace-unread-section-head is-green">
          <span class="unread-dot-inline"></span>
          <span>Finished (${unreadDone.length})</span>
          <button
            type="button"
            class="strip-clear-btn"
            data-action="mark-all-read"
            data-testid="mark-all-read-btn"
          >Mark all read</button>
        </div>
        ${unreadDone.map((entry) => renderNotificationItemHtml(entry, "done")).join("")}
      </div>
    `);
  }
  dom.workspaceUnreadPopover.innerHTML = popSections.join("");
  dom.workspaceUnreadPopover.classList.toggle("hidden", !state.unreadPopoverOpen);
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
  saveShowArchivedPref(state.showArchived);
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
                          const sStatus = s.status || "idle";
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
              <svg class="repo-folder-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M2 4.2A1.2 1.2 0 0 1 3.2 3h3l1.4 1.5h5.2A1.2 1.2 0 0 1 14 5.7v6.1a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 11.8V4.2z"></path>
              </svg>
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
      <svg class="branch-icon" viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
        <circle cx="4.5" cy="3.5" r="1.6"></circle>
        <circle cx="4.5" cy="12.5" r="1.6"></circle>
        <circle cx="11.5" cy="6" r="1.6"></circle>
        <path d="M4.5 5.1v5.8M4.5 6c0 2 7 .5 7 1.6"></path>
      </svg>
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
      const isArchived = Boolean(s.archived);
      const isUnreadDone =
        !isArchived && s.mode === "chat" && state.unreadDoneBySession.has(s.id) && (s.status || "idle") !== "needs_input";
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
          ${isUnreadDone ? `<span class="unread-dot" title="Finished (unread)"></span>` : renderStatusGlyph(s.status || "idle")}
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
      titleEl.textContent = session.title || session.agent_type;
    }
    const modelEl = paneEl.querySelector("[data-pane-model]");
    if (modelEl) {
      const shortModel = compactModelLabel(session.model || session.resolved_model, { maxLen: 14, slug: true });
      modelEl.textContent = shortModel;
      modelEl.classList.toggle("hidden", !shortModel);
    }
    const dot = paneEl.querySelector("[data-pane-dot]");
    const label = paneEl.querySelector("[data-pane-status]");
    const status = session.status || "idle";
    if (dot) {
      const holder = document.createElement("span");
      holder.innerHTML = renderStatusGlyph(status, { withDataAttr: true });
      if (holder.firstElementChild) {
        dot.replaceWith(holder.firstElementChild);
      }
    }
    if (label) {
      label.className = `pane-status-text status-text-${status}`;
      label.textContent =
        status === "exited" && session.exit_code !== null && session.exit_code !== undefined
          ? `Exited (${session.exit_code})`
          : STATUS_LABEL[status] || status;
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
      const status = session.status || "idle";
      const statusText =
        status === "exited" && session.exit_code !== null && session.exit_code !== undefined
          ? `Exited (${session.exit_code})`
          : STATUS_LABEL[status] || status;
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
            <span class="pane-status-text status-text-${escapeHtml(status)}" data-pane-status>${escapeHtml(statusText)}</span>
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
  if (state.pendingCloseSessionId && !state.closingSession && !findSessionById(state.pendingCloseSessionId)) {
    closeModal("close-session-modal");
  }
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

async function loadFileExplorerDir(relDir = "", { force = false } = {}) {
  const ctx = getActiveContext();
  if (!ctx) {
    return;
  }
  const wtId = ctx.worktree.id;
  if (state.fileExplorer.worktreeId !== wtId) {
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = wtId;
  }
  if (!force && state.fileExplorer.dirEntries.has(relDir)) {
    return;
  }
  if (relDir === "") {
    state.fileExplorer.rootLoading = true;
  } else {
    state.fileExplorer.loadingDirs.add(relDir);
  }
  if (state.inspector.tab === "files") {
    renderInspector();
  }
  try {
    const res = await api.listWorktreeFiles(wtId, { dir: relDir });
    if (state.activeWorktreeId !== wtId || state.fileExplorer.worktreeId !== wtId) {
      return;
    }
    state.fileExplorer.dirEntries.set(relDir, res.entries || []);
  } catch (err) {
    if (state.activeWorktreeId === wtId) {
      showToast(err.message, "error");
    }
  } finally {
    if (state.activeWorktreeId === wtId && state.fileExplorer.worktreeId === wtId) {
      if (relDir === "") {
        state.fileExplorer.rootLoading = false;
      } else {
        state.fileExplorer.loadingDirs.delete(relDir);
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
    } catch {}
    entry = findSessionEntryById(sessionId);
  }
  if (!entry) {
    showToast("Session no longer exists", "error");
    return;
  }
  if (entry.session.archived && !state.showArchived) {
    state.showArchived = true;
    saveShowArchivedPref(true);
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

async function openImportCliModal(worktreeId, branchLabel = "") {
  if (!worktreeId) {
    return;
  }
  state.importWorktreeId = worktreeId;
  dom.importCliSubtitle.textContent = branchLabel
    ? `Existing local Claude Code & Codex conversations for ${branchLabel}`
    : "Existing local Claude Code & Codex conversations for this worktree.";
  dom.importCliList.innerHTML = `<div class="inspector-empty">Scanning local ~/.claude and ~/.codex history...</div>`;
  openModal("import-cli-modal");

  try {
    const res = await api.listNativeSessions(worktreeId);
    const sessions = res.sessions || [];
    if (state.importWorktreeId !== worktreeId) {
      return;
    }
    if (sessions.length === 0) {
      dom.importCliList.innerHTML = `
        <div class="inspector-empty">
          No existing local Claude Code or Codex sessions found for this worktree directory.
        </div>
      `;
      return;
    }
    dom.importCliList.innerHTML = sessions
      .map((item) => {
        const rel = formatRelativeTime(item.updated_at);
        const msgCount = item.message_count ? `${item.message_count} msgs` : "";
        return `
          <div class="import-cli-row" data-testid="native-session-item">
            <div class="import-cli-info">
              <div class="import-cli-title-row">
                ${renderAgentIcon(item.agent_type, 13)}
                <strong class="import-cli-title">${escapeHtml(item.title || item.provider_session_id)}</strong>
              </div>
              <div class="import-cli-meta">
                <span class="mono">${escapeHtml(item.agent_type)}</span>
                ${msgCount ? `<span>${escapeHtml(msgCount)}</span>` : ""}
                ${rel ? `<span>${escapeHtml(rel)}</span>` : ""}
              </div>
            </div>
            <button
              type="button"
              class="btn btn-primary btn-xs"
              data-action="import-native-session"
              data-agent-type="${escapeHtml(item.agent_type)}"
              data-provider-session-id="${escapeHtml(item.provider_session_id)}"
              data-title="${escapeHtml(item.title || "")}"
              data-testid="import-native-session-btn"
            >Import</button>
          </div>
        `;
      })
      .join("");
  } catch (err) {
    dom.importCliList.innerHTML = `<div class="form-error">${escapeHtml(err.message)}</div>`;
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

function requestCloseSession(sessionId, triggerEl = null) {
  if (!sessionId || state.closingSession) {
    return;
  }
  const session = findSessionById(sessionId);
  if (!session) {
    refreshFleet().catch(() => {});
    return;
  }
  state.pendingCloseSessionId = session.id;
  const focusOrigin = triggerEl || document.activeElement;
  state.closeSessionReturnFocus = focusOrigin
    ? {
        el: focusOrigin,
        testId:
          focusOrigin.dataset && typeof focusOrigin.dataset.testid === "string"
            ? focusOrigin.dataset.testid
            : "",
      }
    : null;
  const isChat = session.mode === "chat";
  const status = session.status || "idle";
  const isActive = status === "running" || status === "needs_input";
  const title = session.title || session.agent_type || "Session";
  const modeLabel = isChat ? "Chat" : "PTY";
  const statusBadge = isActive
    ? `<span class="pane-status-text status-text-${escapeHtml(status)}">${escapeHtml(STATUS_LABEL[status] || status)}</span>`
    : "";

  dom.closeSessionTarget.innerHTML = `
    ${renderAgentIcon(session.agent_type, 14)}
    <span class="confirm-session-title" title="${escapeHtml(title)}">${escapeHtml(title)}</span>
    <span class="pane-mode-pill">${modeLabel}</span>
    ${statusBadge}
  `;

  if (isChat) {
    const activeWarning = isActive
      ? `<div class="confirm-session-alert">This session is currently active and will be stopped immediately.</div>`
      : "";
    dom.closeSessionWarning.innerHTML = `
      <p>Closing this session will <strong>permanently delete</strong> its chat history and uploaded attachments from Orca Web. This action cannot be undone.</p>
      ${activeWarning}
      <p class="confirm-session-note">Files in your Git worktree and any native CLI transcript on disk are not deleted.</p>
    `;
  } else {
    dom.closeSessionWarning.innerHTML = `
      <p>Closing this session will <strong>terminate</strong> the running terminal process and permanently remove its session record and scrollback from Orca Web.</p>
      <p class="confirm-session-note">Files in your Git worktree are not affected.</p>
    `;
  }

  dom.closeSessionConfirmBtn.disabled = false;
  dom.closeSessionConfirmBtn.textContent = "Delete session";
  dom.closeSessionCancelBtn.disabled = false;
  dom.closeSessionDismissBtn.disabled = false;
  openModal("close-session-modal");
  dom.closeSessionCancelBtn.focus();
}

async function confirmCloseSession() {
  const sessionId = state.pendingCloseSessionId;
  if (!sessionId || state.closingSession) {
    return;
  }
  state.closingSession = true;
  dom.closeSessionConfirmBtn.disabled = true;
  dom.closeSessionConfirmBtn.textContent = "Deleting...";
  dom.closeSessionCancelBtn.disabled = true;
  dom.closeSessionDismissBtn.disabled = true;
  let shouldClose = false;
  try {
    shouldClose = await closeSession(sessionId);
  } finally {
    state.closingSession = false;
    dom.closeSessionConfirmBtn.disabled = false;
    dom.closeSessionConfirmBtn.textContent = "Delete session";
    dom.closeSessionCancelBtn.disabled = false;
    dom.closeSessionDismissBtn.disabled = false;
    if (shouldClose) {
      closeModal("close-session-modal", { force: true });
    } else if (!dom.closeSessionModal.classList.contains("hidden")) {
      dom.closeSessionCancelBtn.focus();
    }
  }
}

async function closeSession(sessionId) {
  try {
    await api.deleteSession(sessionId, true);
    terminalManager.dispose(sessionId);
    chatManager.dispose(sessionId);
    await refreshFleet().catch(() => {});
    return true;
  } catch (err) {
    if (err && err.status === 404) {
      terminalManager.dispose(sessionId);
      chatManager.dispose(sessionId);
      await refreshFleet().catch(() => {});
      return true;
    }
    showToast(err.message, "error");
    return false;
  }
}

function requestConfirmAction({
  title = "Confirm",
  message = "",
  alert = "",
  detail = "",
  confirmLabel = "Continue",
  cancelLabel = "Cancel",
  danger = false,
  triggerEl = null,
} = {}) {
  if (state.pendingConfirmAction) {
    const prev = state.pendingConfirmAction;
    state.pendingConfirmAction = null;
    prev.resolve(false);
  }
  if (state.authLocked) {
    return Promise.resolve(false);
  }
  const sourceEl =
    triggerEl instanceof HTMLElement
      ? triggerEl
      : document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
  state.confirmActionReturnFocus = sourceEl
    ? {
        el: sourceEl,
        testId: sourceEl.dataset && sourceEl.dataset.testid ? sourceEl.dataset.testid : "",
      }
    : null;
  dom.confirmActionTitle.textContent = title;
  const alertHtml = alert ? `<div class="confirm-session-alert">${escapeHtml(alert)}</div>` : "";
  const detailHtml = detail ? `<p class="confirm-session-note">${escapeHtml(detail)}</p>` : "";
  dom.confirmActionBody.innerHTML = `<p>${escapeHtml(message)}</p>${alertHtml}${detailHtml}`;
  dom.confirmActionCancelBtn.textContent = cancelLabel;
  dom.confirmActionOkBtn.textContent = confirmLabel;
  dom.confirmActionOkBtn.classList.toggle("btn-danger", Boolean(danger));
  dom.confirmActionOkBtn.classList.toggle("btn-primary", !danger);
  return new Promise((resolve) => {
    state.pendingConfirmAction = { resolve };
    openModal("confirm-action-modal");
    dom.confirmActionCancelBtn.focus();
  });
}

function resolveConfirmAction(confirmed) {
  const pending = state.pendingConfirmAction;
  state.pendingConfirmAction = null;
  const ret = state.confirmActionReturnFocus;
  state.confirmActionReturnFocus = null;
  const el = dom.confirmActionModal;
  if (el) {
    el.classList.add("hidden");
  }
  if (pending) {
    pending.resolve(Boolean(confirmed));
  }
  if (ret) {
    let target = ret.el && ret.el.isConnected ? ret.el : null;
    if (!target && ret.testId) {
      target = document.querySelector(`[data-testid="${CSS.escape(ret.testId)}"]`);
    }
    if (target && typeof target.focus === "function") {
      target.focus();
    }
  }
}

async function handleRemoveRepoAction(repoId, fallbackName, triggerEl) {
  if (!repoId || state.removingRepoIds.has(repoId)) {
    return;
  }
  const repo = state.repos.find((r) => r.id === repoId);
  const repoName = (repo && repo.name) || fallbackName || "repository";
  const repoWorktrees = (repo && repo.worktrees) || [];
  const allSessions = repoWorktrees.flatMap((wt) => wt.sessions || []);
  const totalSessions = allSessions.length;
  const activeCount = allSessions.filter((s) => s.status === "running" || s.status === "needs_input").length;
  const sessionWord = totalSessions === 1 ? "session" : "sessions";
  const wtWord = repoWorktrees.length === 1 ? "worktree" : "worktrees";

  state.removingRepoIds.add(repoId);
  try {
    const confirmed = await requestConfirmAction({
      title: `Unregister "${repoName}"?`,
      message:
        totalSessions > 0
          ? `Unregistering this repository will stop and permanently delete ${totalSessions} Orca Web ${sessionWord} (including chat history and attachments) across ${repoWorktrees.length} ${wtWord}.`
          : `Unregister "${repoName}" from Orca Web?`,
      alert:
        activeCount > 0
          ? `${activeCount} active ${activeCount === 1 ? "session" : "sessions"} will be stopped immediately.`
          : "",
      detail: "Your local Git repository and worktree files on disk are not deleted.",
      confirmLabel: "Unregister repository",
      cancelLabel: "Cancel",
      danger: true,
      triggerEl,
    });
    if (!confirmed) {
      return;
    }
    await api.removeRepo(repoId);
    await refreshFleet({ reloadInspector: true });
    showToast(`Unregistered ${repoName}`, "info");
  } catch (err) {
    if (err && err.status === 404) {
      await refreshFleet({ reloadInspector: true }).catch(() => {});
      return;
    }
    showToast(err.message || "Failed to unregister repository", "error");
  } finally {
    state.removingRepoIds.delete(repoId);
  }
}

async function handleDeleteWorktreeAction(wtId, fallbackBranch, triggerEl) {
  if (!wtId || state.removingWorktreeIds.has(wtId)) {
    return;
  }
  const entry = getAllWorktrees().find((e) => e.worktree.id === wtId);
  const wt = entry ? entry.worktree : null;
  const branch = (wt && wt.branch) || fallbackBranch || "worktree";
  const wtSessions = (wt && wt.sessions) || [];
  const totalSessions = wtSessions.length;
  const activeCount = wtSessions.filter((s) => s.status === "running" || s.status === "needs_input").length;
  const dirtyCount = wt ? Number(wt.dirty_count || 0) : 0;
  const sessionWord = totalSessions === 1 ? "session" : "sessions";
  const alertParts = [];
  if (dirtyCount > 0) {
    alertParts.push(
      `${dirtyCount} uncommitted ${dirtyCount === 1 ? "file" : "files"} in this worktree will be permanently discarded.`
    );
  }
  if (activeCount > 0) {
    alertParts.push(
      `${activeCount} active ${activeCount === 1 ? "session" : "sessions"} will be stopped immediately.`
    );
  }

  state.removingWorktreeIds.add(wtId);
  try {
    const confirmed = await requestConfirmAction({
      title: `Remove worktree "${branch}"?`,
      message:
        totalSessions > 0
          ? `Removing this worktree will delete its directory on disk and permanently terminate and delete ${totalSessions} attached ${sessionWord} (including chat history and attachments) from Orca Web.`
          : "Removing this worktree will delete its directory on disk from Orca Web.",
      alert: alertParts.join(" "),
      detail: `The Git branch "${branch}" and native CLI transcripts on disk are not deleted.`,
      confirmLabel: dirtyCount > 0 ? "Force remove" : "Remove worktree",
      cancelLabel: "Cancel",
      danger: true,
      triggerEl,
    });
    if (!confirmed) {
      return;
    }
    try {
      await api.removeWorktree(wtId, dirtyCount > 0);
    } catch (err) {
      const needsForce =
        dirtyCount <= 0 &&
        err &&
        err.status === 400 &&
        /uncommitted changes|force=true/i.test(err.message || "");
      if (!needsForce) {
        throw err;
      }
      const forceConfirmed = await requestConfirmAction({
        title: `Force remove "${branch}"?`,
        message: `Worktree "${branch}" has uncommitted changes on disk that were not yet synced.`,
        alert: "Force removing will permanently discard all uncommitted changes in this worktree directory.",
        detail: `The Git branch "${branch}" and native CLI transcripts on disk are not deleted.`,
        confirmLabel: "Force remove",
        cancelLabel: "Cancel",
        danger: true,
        triggerEl,
      });
      if (!forceConfirmed) {
        return;
      }
      await api.removeWorktree(wtId, true);
    }
    await refreshFleet({ reloadInspector: true });
    showToast(`Removed worktree ${branch}`, "info");
  } catch (err) {
    if (err && err.status === 404) {
      await refreshFleet({ reloadInspector: true }).catch(() => {});
      return;
    }
    showToast(err.message || "Failed to remove worktree", "error");
  } finally {
    state.removingWorktreeIds.delete(wtId);
  }
}

function connectEventsSocket() {
  if (state.authLocked) {
    return;
  }
  if (state.eventsReconnectTimer) {
    window.clearTimeout(state.eventsReconnectTimer);
    state.eventsReconnectTimer = null;
  }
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
    state.eventsAttempt = 0;
    state.eventsFailedOpens = 0;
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
    if (!didOpen && event.code === 1006) {
      state.eventsFailedOpens += 1;
      if (state.eventsFailedOpens >= MAX_EVENTS_FAILED_OPENS) {
        checkWsFailureRecovery(
          state.eventsFailedOpens,
          MAX_EVENTS_FAILED_OPENS,
          () => lockAuth("Session expired. Enter your token to unlock."),
          { isAborted: () => state.authLocked }
        );
        return;
      }
    }
    const delay = computeWsBackoffMs(state.eventsAttempt, { baseMs: 800 });
    state.eventsAttempt += 1;
    state.eventsReconnectTimer = window.setTimeout(() => {
      connectEventsSocket();
    }, delay);
  };
}

function disconnectEventsSocket() {
  state.eventsAttempt = 0;
  state.eventsFailedOpens = 0;
  if (state.eventsReconnectTimer) {
    window.clearTimeout(state.eventsReconnectTimer);
    state.eventsReconnectTimer = null;
  }
  if (state.eventsWs) {
    try {
      state.eventsWs.close(1000);
    } catch {}
    state.eventsWs = null;
  }
}

function renderEnvModal() {
  const envEntries = Object.entries(state.health.gateway_env || {});
  const agents = state.health.detected_agents || [];
  const caps = state.health.cli_capabilities || {};

  const envRows =
    envEntries.length > 0
      ? envEntries
          .map(([key, value]) => {
            const isSet = Boolean(value);
            return `
              <tr>
                <td>${escapeHtml(key)}</td>
                <td class="${isSet ? "env-val-set" : "env-val-empty"}">${isSet ? escapeHtml(value) : "(not set)"}</td>
              </tr>
            `;
          })
          .join("")
      : `<tr><td colspan="2" class="muted">No gateway environment variables reported.</td></tr>`;

  const agentRows = agents
    .map((a) => {
      const cap = caps[a.id];
      const capLabel = cap
        ? [cap.version, cap.stream_json ? "stream-json" : "", cap.app_server ? "app-server" : ""]
            .filter(Boolean)
            .join(" · ")
        : "";
      return `
      <tr>
        <td>${escapeHtml(a.label || a.id)}</td>
        <td>${escapeHtml(capLabel || a.command || "")}</td>
        <td class="${a.available ? "env-val-set" : "env-val-empty"}">${a.available ? escapeHtml(a.path || "available") : "not found"}</td>
      </tr>
    `;
    })
    .join("");

  dom.envModalContent.innerHTML = `
    <p class="field-hint">
      Native Chat adapters and companion PTYs inherit your shell environment directly (including corporate LLM gateways and proxies). Secret tokens are redacted below.
    </p>
    <table class="env-table" data-testid="env-table">
      <thead>
        <tr>
          <th>Environment Variable</th>
          <th>Inherited Value</th>
        </tr>
      </thead>
      <tbody>${envRows}</tbody>
    </table>
    <table class="env-table">
      <thead>
        <tr>
          <th>Agent CLI</th>
          <th>Protocol / Command</th>
          <th>Resolved Path</th>
        </tr>
      </thead>
      <tbody>${agentRows}</tbody>
    </table>
  `;
}

async function bootstrapApp() {
  try {
    const [health, reposRes] = await Promise.all([api.getHealth(), api.listRepos()]);
    state.health = health;
    if (health && health.settings) {
      applySettings(health.settings);
    }
    state.repos = reposRes.repos || [];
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
    try {
      state.health = await api.getHealth({ refresh: true });
      if (state.health && state.health.settings) {
        applySettings(state.health.settings);
      }
      renderHealth();
    } catch {}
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
      saveWorkingStripExpandedPref(state.workingStripExpanded);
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

function bindModalEvents() {
  dom.authForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const token = dom.authTokenInput.value.trim();
    if (!token) {
      return;
    }
    try {
      await api.login(token);
      unlockAuth();
      await bootstrapApp();
    } catch (err) {
      dom.authError.textContent = err.message || "Invalid session token";
      dom.authError.classList.remove("hidden");
    }
  });

  dom.addRepoForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const repoPath = dom.repoPathInput.value.trim();
    if (!repoPath) {
      return;
    }
    try {
      const res = await api.addRepo(repoPath);
      closeModal("add-repo-modal");
      await refreshFleet();
      const firstWt = res.repo && res.repo.worktrees && res.repo.worktrees[0];
      if (firstWt) {
        await selectWorktree(firstWt.id);
      } else {
        await refreshInspectorData();
      }
      showToast(`Registered ${res.repo ? res.repo.name : repoPath}`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  dom.worktreeForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const repoId = dom.wtRepoIdInput.value;
    const branch = dom.wtBranchInput.value.trim();
    const baseRef = dom.wtBaseInput.value.trim() || "HEAD";
    const selectedAgent = dom.wtAgentSelect.value;
    if (!repoId || !branch) {
      return;
    }
    try {
      const res = await api.createWorktree(repoId, { branch, base_ref: baseRef });
      closeModal("worktree-modal");
      await refreshFleet();
      if (res.worktree && res.worktree.id) {
        await selectWorktree(res.worktree.id);
        if (selectedAgent) {
          await launchAgent(selectedAgent, { mode: defaultModeForAgent(selectedAgent) });
        }
      }
      showToast(`Created worktree ${branch}`, "success");
    } catch (err) {
      showToast(err.message, "error");
    }
  });

  dom.customCmdForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const command = dom.customCmdInput.value.trim();
    const title = dom.customTitleInput.value.trim();
    if (!command) {
      return;
    }
    closeModal("custom-cmd-modal");
    await launchAgent("custom", {
      mode: "terminal",
      command,
      title: title || command.split(/\s+/)[0],
    });
  });

  dom.importCliList.addEventListener("click", async (event) => {
    const btn = event.target.closest('[data-action="import-native-session"]');
    if (!btn || !state.importWorktreeId) {
      return;
    }
    btn.disabled = true;
    try {
      const res = await api.importNativeSession(state.importWorktreeId, {
        agent_type: btn.dataset.agentType,
        provider_session_id: btn.dataset.providerSessionId,
        title: btn.dataset.title || undefined,
      });
      closeModal("import-cli-modal");
      const wtId = state.importWorktreeId;
      await refreshFleet();
      if (res.session && res.session.id) {
        await selectWorktree(wtId, res.session.id);
        showToast(`Imported "${res.session.title || res.session.agent_type}"`, "success");
      }
    } catch (err) {
      btn.disabled = false;
      showToast(err.message, "error");
    }
  });

  dom.closeSessionConfirmBtn.addEventListener("click", () => {
    confirmCloseSession();
  });

  dom.confirmActionOkBtn.addEventListener("click", () => {
    resolveConfirmAction(true);
  });

  document.addEventListener("click", (event) => {
    const closeBtn = event.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal, { restoreFocus: true });
      return;
    }
    if (event.target.classList.contains("overlay") && event.target.id !== "auth-overlay") {
      closeModal(event.target.id, { restoreFocus: true });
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
      const prevExpanded = new Set(state.fileExplorer.expandedDirs);
      const prevQuery = state.fileExplorer.searchQuery;
      state.fileExplorer = createFileExplorerState();
      state.fileExplorer.worktreeId = ctx.worktree.id;
      state.fileExplorer.expandedDirs = prevExpanded;
      state.fileExplorer.searchQuery = prevQuery;
      await loadFileExplorerDir("", { force: true });
      for (const dirPath of prevExpanded) {
        await loadFileExplorerDir(dirPath, { force: true });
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

  dom.commitBar.addEventListener("submit", async (event) => {
    event.preventDefault();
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
    try {
      const res = await api.commitChanges(ctx.worktree.id, message);
      dom.commitMessageInput.value = "";
      await refreshInspectorData();
      const shortHash = res.commit_hash ? ` (${res.commit_hash.slice(0, 7)})` : "";
      showToast(`Committed changes${shortHash}`, "success");
    } catch (err) {
      showToast(err.message, "error");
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
