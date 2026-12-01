import { api, buildWsUrl, setUnauthorizedHandler } from "./api.js";
import { ChatManager } from "./chat_view.js";
import { bindInspectorEvents, escapeHtml, renderInspectorBody } from "./diff_review.js";
import { CodeViewerManager, createFileExplorerState } from "./file_viewer.js";
import { TerminalManager } from "./terminal.js";

const THEME_STORAGE_KEY = "orca_web_theme";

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
const IMPORT_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.5v7.5M5 7l3 3 3-3M2.8 11.5v1.3a1 1 0 0 0 1 1h8.4a1 1 0 0 0 1-1v-1.3"></path></svg>`;
const FILE_TAB_SVG = `<svg class="agent-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;

const state = {
  theme: document.documentElement.dataset.theme === "light" ? "light" : "dark",
  sidebarCollapsed: false,
  searchQuery: "",
  authLocked: false,
  health: {
    version: "0.2.0",
    tmux_available: false,
    detected_agents: [],
    cli_capabilities: {},
    gateway_env: {},
  },
  repos: [],
  activeWorktreeId: null,
  activeSessionId: null,
  activeItemId: null,
  openFilesByWorktree: new Map(),
  visibleIdsByWorktree: new Map(),
  renaming: null,
  importWorktreeId: null,
  rawCliMenuOpen: false,
  layoutMode: "single",
  visibleGridKey: "",
  inspectorOpen: true,
  inspector: {
    tab: "changes",
    diffMode: "unstaged",
    selectedFilePath: null,
    gitStatus: null,
    diffFiles: [],
    notes: [],
    loading: false,
    composer: null,
    targetSessionId: null,
    autoSubmit: false,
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
  fleetRefreshTimer: null,
};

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
  themeModeLabel: document.getElementById("theme-mode-label"),
  sidebarCollapseBtn: document.getElementById("sidebar-collapse-btn"),
  sidebarExpandBtn: document.getElementById("sidebar-expand-btn"),
  sidebarSearchInput: document.getElementById("sidebar-search-input"),
  addRepoBtn: document.getElementById("add-repo-btn"),
  refreshFleetBtn: document.getElementById("refresh-fleet-btn"),
  needsYouStrip: document.getElementById("needs-you-strip"),
  needsYouCount: document.getElementById("needs-you-count"),
  needsYouList: document.getElementById("needs-you-list"),
  repoList: document.getElementById("repo-list"),
  detectedAgentsRow: document.getElementById("detected-agents-row"),
  tmuxBadge: document.getElementById("tmux-badge"),
  envModalBtn: document.getElementById("env-modal-btn"),
  worktreeBreadcrumb: document.getElementById("worktree-breadcrumb"),
  agentLauncher: document.getElementById("agent-launcher"),
  launchCustomBtn: document.getElementById("launch-custom-btn"),
  rawCliToggle: document.getElementById("raw-cli-toggle"),
  rawCliMenu: document.getElementById("raw-cli-menu"),
  inspectorToggleBtn: document.getElementById("inspector-toggle-btn"),
  sessionTabs: document.getElementById("session-tabs"),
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
  inspectorBody: document.getElementById("inspector-body"),
  notesCountBadge: document.getElementById("notes-count-badge"),
  commitBar: document.getElementById("commit-bar"),
  commitMessageInput: document.getElementById("commit-message-input"),
  addRepoModal: document.getElementById("add-repo-modal"),
  addRepoForm: document.getElementById("add-repo-form"),
  repoPathInput: document.getElementById("repo-path-input"),
  worktreeModal: document.getElementById("worktree-modal"),
  worktreeModalTitle: document.getElementById("worktree-modal-title"),
  worktreeForm: document.getElementById("worktree-form"),
  wtRepoIdInput: document.getElementById("wt-repo-id-input"),
  wtRepoNameDisplay: document.getElementById("wt-repo-name-display"),
  wtBranchInput: document.getElementById("wt-branch-input"),
  wtBaseInput: document.getElementById("wt-base-input"),
  wtAgentSelect: document.getElementById("wt-agent-select"),
  customCmdModal: document.getElementById("custom-cmd-modal"),
  customCmdForm: document.getElementById("custom-cmd-form"),
  customCmdInput: document.getElementById("custom-cmd-input"),
  customTitleInput: document.getElementById("custom-title-input"),
  importCliModal: document.getElementById("import-cli-modal"),
  importCliSubtitle: document.getElementById("import-cli-subtitle"),
  importCliList: document.getElementById("import-cli-list"),
  envModal: document.getElementById("env-modal"),
  envModalContent: document.getElementById("env-modal-content"),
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
  onHandoffTerminal(sessionId) {
    handoffChatToTerminal(sessionId);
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

function formatCompactModel(model) {
  const raw = String(model || "").trim();
  if (!raw) {
    return "";
  }
  const claudeMatch = raw.match(/claude-([a-z]+)-(\d+)(?:-(\d+))?/i);
  if (claudeMatch) {
    const family = claudeMatch[1].toLowerCase();
    const ver = claudeMatch[3] ? `${claudeMatch[2]}.${claudeMatch[3]}` : claudeMatch[2];
    return `${family}-${ver}`;
  }
  return raw.length > 14 ? `${raw.slice(0, 12)}..` : raw;
}

function renderAgentIcon(agentType, size = 12) {
  const kind = String(agentType || "").toLowerCase();
  if (kind === "claude") {
    return `<svg class="agent-svg agent-claude" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M8 1.5v13M1.5 8h13M3.4 3.4l9.2 9.2M12.6 3.4l-9.2 9.2"></path></svg>`;
  }
  if (kind === "codex") {
    return `<svg class="agent-svg agent-codex" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="5.5"></circle><path d="M8 2.5a3 3 0 0 1 2.6 4.5L5.4 9a3 3 0 0 0 2.6 4.5"></path></svg>`;
  }
  if (kind === "opencode") {
    return `<svg class="agent-svg agent-opencode" viewBox="0 0 16 16" width="${size}" height="${size}" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5.5 4.5L2.2 8l3.3 3.5M10.5 4.5L13.8 8l-3.3 3.5M9 3.5L7 12.5"></path></svg>`;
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

function findSessionById(sessionId) {
  if (!sessionId) {
    return null;
  }
  for (const entry of getAllSessions()) {
    if (entry.session.id === sessionId) {
      return entry.session;
    }
  }
  return null;
}

function getActiveWorktreeSessions() {
  const ctx = getActiveContext();
  return ctx ? ctx.worktree.sessions || [] : [];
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

function closeRawCliMenu() {
  state.rawCliMenuOpen = false;
  dom.rawCliMenu.classList.add("hidden");
}

function openModal(modalId) {
  closeRawCliMenu();
  const el = document.getElementById(modalId);
  if (el) {
    el.classList.remove("hidden");
  }
}

function closeModal(modalId) {
  const el = document.getElementById(modalId);
  if (el) {
    el.classList.add("hidden");
  }
}

function closeAllModals() {
  closeRawCliMenu();
  for (const id of [
    "add-repo-modal",
    "worktree-modal",
    "custom-cmd-modal",
    "import-cli-modal",
    "env-modal",
  ]) {
    closeModal(id);
  }
}

function lockAuth(errorMessage = "") {
  const wasLocked = state.authLocked;
  state.authLocked = true;
  if (state.fleetRefreshTimer) {
    window.clearTimeout(state.fleetRefreshTimer);
    state.fleetRefreshTimer = null;
  }
  disconnectEventsSocket();
  terminalManager.disposeAll();
  chatManager.disposeAll();
  codeViewerManager.disposeAll();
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
  dom.authOverlay.classList.add("hidden");
  dom.authError.classList.add("hidden");
  dom.authTokenInput.value = "";
}

function renderHealth() {
  dom.appVersion.textContent = `v${state.health.version || "0.2.0"}`;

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
}

function renderNeedsYou() {
  const needing = getAllSessions().filter(({ session }) => session.status === "needs_input");
  dom.needsYouCount.textContent = String(needing.length);

  if (needing.length === 0) {
    dom.needsYouStrip.classList.add("hidden");
    dom.needsYouList.innerHTML = "";
    return;
  }

  dom.needsYouStrip.classList.remove("hidden");
  dom.needsYouList.innerHTML = needing
    .map(
      ({ repo, worktree, session }) => `
      <button
        type="button"
        class="needs-you-item"
        data-action="jump-session"
        data-worktree-id="${escapeHtml(worktree.id)}"
        data-session-id="${escapeHtml(session.id)}"
        data-testid="needs-you-item-${escapeHtml(session.id)}"
      >
        <div class="needs-you-main">
          <span class="needs-you-title">
            ${renderAgentIcon(session.agent_type, 11)}
            <span>${escapeHtml(session.title || session.agent_type)}</span>
          </span>
          <span class="needs-you-sub">${escapeHtml(repo.name)} · ${escapeHtml(worktree.branch)}</span>
        </div>
        <span class="needs-you-pill">Jump</span>
      </button>
    `
    )
    .join("");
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
            (s.title || "").toLowerCase().includes(needle) ||
            (s.agent_type || "").toLowerCase().includes(needle) ||
            (s.model || "").toLowerCase().includes(needle) ||
            (s.status || "").toLowerCase().includes(needle)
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

  dom.repoList.innerHTML = visibleRepos
    .map((repo) => {
      const worktreesHtml = (repo.worktrees || [])
        .map((wt) => {
          const isActiveWt = wt.id === state.activeWorktreeId;
          const activeClass = isActiveWt ? " active" : "";
          const sessions = wt.sessions || [];
          const wtStatus = resolveWorktreeStatus(sessions);
          const dirtyHtml =
            wt.dirty_count > 0
              ? `<span class="dirty-badge" title="${wt.dirty_count} modified files">${wt.dirty_count}</span>`
              : "";
          const importBtn = `<button type="button" class="icon-btn icon-btn-xs wt-import-btn" data-action="open-import-cli" data-worktree-id="${escapeHtml(wt.id)}" data-branch="${escapeHtml(wt.branch)}" data-testid="import-cli-btn" title="Import existing Claude / Codex CLI sessions">${IMPORT_SVG}</button>`;
          const deleteBtn = wt.is_main
            ? ""
            : `<button type="button" class="icon-btn icon-btn-xs icon-btn-danger wt-delete-btn" data-action="delete-worktree" data-worktree-id="${escapeHtml(wt.id)}" data-branch="${escapeHtml(wt.branch)}" data-testid="worktree-delete-btn-${escapeHtml(wt.id)}" title="Remove worktree">&times;</button>`;

          const nestedSessionsHtml =
            sessions.length > 0
              ? `<div class="worktree-sessions">
                  ${sessions
                    .map((s) => {
                      const isActiveSession = isActiveWt && s.id === state.activeItemId;
                      const sStatus = s.status || "idle";
                      const isRenaming =
                        state.renaming &&
                        state.renaming.sessionId === s.id &&
                        state.renaming.surface === "sidebar";
                      const compactModel = formatCompactModel(s.model);
                      const relTime = formatRelativeTime(s.updated_at || s.created_at);
                      const metaParts = [];
                      if (sStatus === "needs_input") {
                        metaParts.push(`<span class="status-text-needs_input">Needs You</span>`);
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
                      const metaBadge = `<span class="nested-session-meta" title="${escapeHtml(s.model || STATUS_LABEL[sStatus] || sStatus)}">${metaParts.join(" · ")}</span>`;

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
                          class="nested-session-row${isActiveSession ? " active" : ""}"
                          data-action="jump-session"
                          data-worktree-id="${escapeHtml(wt.id)}"
                          data-session-id="${escapeHtml(s.id)}"
                          data-testid="sidebar-session-${escapeHtml(s.id)}"
                        >
                          <div class="nested-session-top">
                            <span class="nested-session-left">
                              ${renderStatusGlyph(sStatus)}
                              ${renderAgentIcon(s.agent_type, 12)}
                              ${titlePart}
                            </span>
                            <button
                              type="button"
                              class="icon-btn icon-btn-xs session-rename-btn"
                              data-action="rename-session"
                              data-session-id="${escapeHtml(s.id)}"
                              data-surface="sidebar"
                              data-testid="rename-session-btn"
                              title="Rename session"
                            >${PENCIL_SVG}</button>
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
              class="worktree-card${activeClass}"
              data-action="select-worktree"
              data-worktree-id="${escapeHtml(wt.id)}"
              data-testid="worktree-item-${escapeHtml(wt.id)}"
            >
              <div class="worktree-row-top">
                <div class="worktree-info">
                  ${renderStatusGlyph(wtStatus)}
                  <span class="worktree-branch" title="${escapeHtml(wt.branch)}">${escapeHtml(wt.branch)}</span>
                  ${wt.is_main ? `<span class="main-tag">primary</span>` : ""}
                </div>
                <div class="worktree-meta">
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
        <div class="repo-block" data-testid="repo-item-${escapeHtml(repo.id)}">
          <div class="repo-header">
            <div class="repo-title-wrap">
              <svg class="repo-folder-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <path d="M2 4.2A1.2 1.2 0 0 1 3.2 3h3l1.4 1.5h5.2A1.2 1.2 0 0 1 14 5.7v6.1a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 11.8V4.2z"></path>
              </svg>
              <span class="repo-name" title="${escapeHtml(repo.path)}">${escapeHtml(repo.name)}</span>
            </div>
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
          <div class="worktree-list">${worktreesHtml}</div>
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

function renderSessionTabs() {
  const ctx = getActiveContext();
  const items = getActiveWorktreeItems();
  const visibleIds = new Set(getVisibleItems().map((it) => it.id));

  if (items.length === 0) {
    dom.sessionTabs.innerHTML = ctx
      ? `<span class="tabs-empty-hint">No open sessions or files</span>`
      : `<span class="tabs-empty-hint">Select or add a repository</span>`;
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
          class="session-tab${active}${visible}"
          data-action="select-item"
          data-item-id="${escapeHtml(s.id)}"
          data-testid="session-tab-${escapeHtml(s.id)}"
        >
          ${renderStatusGlyph(s.status || "idle")}
          ${renderAgentIcon(s.agent_type, 12)}
          ${titleHtml}
          <button
            type="button"
            class="tab-close-btn"
            data-action="close-session"
            data-session-id="${escapeHtml(s.id)}"
            data-testid="session-close-${escapeHtml(s.id)}"
            title="Close session"
          >&times;</button>
        </div>
      `;
    })
    .join("");

  dom.sessionTabs.innerHTML = `${tabsHtml}<button type="button" class="tab-add-btn" data-action="quick-new-session" title="New Claude Chat">+</button>`;
  focusInlineRenameInput();
  const activeTabEl = dom.sessionTabs.querySelector(".session-tab.active");
  if (activeTabEl && typeof activeTabEl.scrollIntoView === "function") {
    activeTabEl.scrollIntoView({ block: "nearest", inline: "nearest" });
  }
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
      const shortModel = formatCompactModel(session.model);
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
      const shortModel = formatCompactModel(session.model);
      const modePill = item.kind === "chat" ? `<span class="pane-mode-pill">Chat</span>` : `<span class="pane-mode-pill">PTY</span>`;

      paneEl.innerHTML = `
        <div class="pane-header">
          <div class="pane-title-group">
            ${renderStatusGlyph(status, { withDataAttr: true })}
            ${renderAgentIcon(session.agent_type, 12)}
            <span class="pane-title" data-pane-title title="${escapeHtml(session.title || session.agent_type)}">${escapeHtml(session.title || session.agent_type)}</span>
            ${modePill}
            <span class="pane-model-pill${shortModel ? "" : " hidden"}" data-pane-model>${escapeHtml(shortModel)}</span>
            <span class="pane-status-text status-text-${escapeHtml(status)}" data-pane-status>${escapeHtml(statusText)}</span>
            <span class="pane-status-text" data-pane-conn></span>
          </div>
          <button
            type="button"
            class="tab-close-btn"
            data-action="close-session"
            data-session-id="${escapeHtml(session.id)}"
            title="Close session"
          >&times;</button>
        </div>
        <div class="pane-body${item.kind === "chat" ? " pane-body-flush" : ""}"></div>
      `;
    }

    paneEl.addEventListener("mousedown", () => {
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
    state.inspector.targetSessionId = item.id;
  }
  ensureItemVisible(item.id, {
    companionId: item.kind === "file" ? state.activeSessionId : prevActiveId,
  });
  renderSidebarRepos();
  renderSessionTabs();
  renderTerminalStage();
  if (state.inspector.tab === "notes" || state.inspector.tab === "files") {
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

  if (state.activeWorktreeId !== targetWtId) {
    state.activeWorktreeId = targetWtId;
  }
  state.activeItemId = existing.id;
  ensureItemVisible(existing.id, { companionId: state.activeSessionId });
  renderSessionTabs();
  renderTerminalStage();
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
  renderSessionTabs();
  renderTerminalStage();
  if (state.inspector.tab === "files") {
    renderInspector();
  }
}

function mentionInChat(worktreeId, mentionText) {
  const wtId = worktreeId || state.activeWorktreeId;
  const ctx = getAllWorktrees().find((e) => e.worktree.id === wtId);
  const sessions = ctx ? ctx.worktree.sessions || [] : [];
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

  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(mentionText).catch(() => {});
  }
  showToast(`No Chat session open — copied ${mentionText} to clipboard`, "info");
}

function renderInspector() {
  const openCount = state.inspector.notes.filter((n) => n.status === "open").length;
  dom.notesCountBadge.textContent = String(openCount);

  for (const btn of dom.inspectorPanel.querySelectorAll(".tab-btn")) {
    btn.classList.toggle("active", btn.dataset.tab === state.inspector.tab);
  }

  const ctx = getActiveContext();
  renderInspectorBody(dom.inspectorBody, {
    activeWorktree: ctx ? ctx.worktree : null,
    inspectorState: state.inspector,
    fileExplorerState: state.fileExplorer,
    activeFilePath: getActiveFilePath(),
    worktreeSessions: getActiveWorktreeSessions(),
  });
}

function renderLayoutButtons() {
  for (const btn of document.querySelectorAll("[data-layout]")) {
    btn.classList.toggle("active", btn.dataset.layout === state.layoutMode);
  }
}

function renderAll() {
  renderHealth();
  renderNeedsYou();
  renderSidebarRepos();
  renderBreadcrumb();
  renderLayoutButtons();
  renderSessionTabs();
  renderTerminalStage();
  renderInspector();
}

function applySessionStatus(sessionId, status, exitCode) {
  let updated = false;
  for (const { session } of getAllSessions()) {
    if (session.id === sessionId) {
      session.status = status;
      session.exit_code = exitCode;
      updated = true;
      break;
    }
  }
  if (!updated) {
    return;
  }
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  updatePaneMetadataInPlace(getVisibleItems());
  if (state.inspector.tab === "notes") {
    renderInspector();
  }
}

function applySessionUpdated(incoming) {
  if (!incoming || !incoming.id) {
    return;
  }
  let matched = null;
  for (const { session } of getAllSessions()) {
    if (session.id === incoming.id) {
      Object.assign(session, incoming);
      matched = session;
      break;
    }
  }
  if (!matched) {
    scheduleFleetRefresh();
    return;
  }
  if (matched.mode === "chat") {
    chatManager.updateSession(matched);
  }
  renderNeedsYou();
  renderSidebarRepos();
  renderSessionTabs();
  updatePaneMetadataInPlace(getVisibleItems());
  if (state.inspector.tab === "notes") {
    renderInspector();
  }
}

function reconcileSelection() {
  const allWorktrees = getAllWorktrees();
  const validWtIds = new Set(allWorktrees.map((e) => e.worktree.id));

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
    terminalManager.disposeAll();
    chatManager.disposeAll();
    codeViewerManager.disposeAll();
    return;
  }

  if (!validWtIds.has(state.activeWorktreeId)) {
    state.activeWorktreeId = allWorktrees[0].worktree.id;
  }

  const allSessions = getAllSessions().map((item) => item.session);
  const termIds = allSessions.filter((s) => s.mode !== "chat").map((s) => s.id);
  const chatIds = allSessions.filter((s) => s.mode === "chat").map((s) => s.id);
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
  const data = await api.listRepos();
  state.repos = data.repos || [];
  reconcileSelection();
  renderAll();
  if (reloadInspector) {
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
    if (state.activeWorktreeId !== wtId) {
      return;
    }
    state.fileExplorer.dirEntries.set(relDir, res.entries || []);
    if (relDir === "") {
      state.fileExplorer.rootLoaded = true;
    }
  } catch (err) {
    showToast(err.message, "error");
  } finally {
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
  const ctx = getActiveContext();
  if (!ctx) {
    state.inspector.gitStatus = null;
    state.inspector.diffFiles = [];
    state.inspector.notes = [];
    renderInspector();
    return;
  }

  const wtId = ctx.worktree.id;
  state.inspector.loading = true;
  renderInspector();

  try {
    const [gitStatus, diffRes, notesRes] = await Promise.all([
      api.getGitStatus(wtId),
      api.getGitDiff(wtId, {
        path: state.inspector.selectedFilePath || "",
        staged: state.inspector.diffMode === "staged",
      }),
      api.listNotes(wtId),
    ]);

    if (state.activeWorktreeId !== wtId) {
      return;
    }

    state.inspector.gitStatus = gitStatus;
    state.inspector.diffFiles = diffRes.files || [];
    state.inspector.notes = notesRes.notes || [];
    ctx.worktree.dirty_count = (gitStatus.files || []).length;
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    state.inspector.loading = false;
    renderSidebarRepos();
    renderInspector();
  }
}

async function selectWorktree(worktreeId, preferredSessionId = null) {
  const changed = state.activeWorktreeId !== worktreeId;
  const prevActiveId = changed ? null : state.activeItemId;
  state.activeWorktreeId = worktreeId;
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
    state.inspector.composer = null;
    state.inspector.targetSessionId = state.activeSessionId;
    state.fileExplorer = createFileExplorerState();
    state.fileExplorer.worktreeId = worktreeId;
  } else if (preferredSessionId) {
    state.inspector.targetSessionId = state.activeSessionId;
  }

  if (state.activeItemId) {
    ensureItemVisible(state.activeItemId, { companionId: prevActiveId });
  }

  renderAll();
  if (state.activeItemId) {
    focusItem(state.activeItemId);
  }
  await refreshInspectorData();
  if (state.inspector.tab === "files") {
    await loadFileExplorerDir("", { force: true });
  }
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
      state.activeSessionId = created.id;
      state.activeItemId = created.id;
      state.inspector.targetSessionId = created.id;
      ensureItemVisible(created.id, { companionId: prevActiveId });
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

async function handoffChatToTerminal(sessionId) {
  try {
    const res = await api.handoffTerminal(sessionId);
    const created = res.session;
    await refreshFleet();
    if (created && created.id) {
      state.activeSessionId = created.id;
      state.activeItemId = created.id;
      state.inspector.targetSessionId = created.id;
      ensureItemVisible(created.id, { companionId: sessionId });
      renderSidebarRepos();
      renderSessionTabs();
      renderTerminalStage();
      focusItem(created.id);
      showToast("Opened conversation in companion CLI Terminal", "success");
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

async function closeSession(sessionId) {
  try {
    await api.deleteSession(sessionId, true);
    terminalManager.dispose(sessionId);
    chatManager.dispose(sessionId);
    await refreshFleet();
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function sendNotesToAgent({ sessionId, noteIds = null, submit = false }) {
  const ctx = getActiveContext();
  const sessions = getActiveWorktreeSessions();
  const effectiveSessionId =
    sessionId ||
    state.inspector.targetSessionId ||
    state.activeSessionId ||
    (sessions[0] ? sessions[0].id : "");

  if (!ctx || !effectiveSessionId) {
    showToast("Launch or select a target agent session first.", "error");
    return;
  }
  const targetSession = findSessionById(effectiveSessionId);
  try {
    const res = await api.sendNotes(ctx.worktree.id, {
      session_id: effectiveSessionId,
      note_ids: noteIds,
      submit,
    });
    const prevActiveId = state.activeItemId;
    state.activeSessionId = effectiveSessionId;
    state.activeItemId = effectiveSessionId;
    ensureItemVisible(effectiveSessionId, { companionId: prevActiveId });
    renderSidebarRepos();
    renderSessionTabs();
    renderTerminalStage();
    await refreshInspectorData();

    if (targetSession && targetSession.mode === "chat") {
      chatManager.ensure(targetSession);
      if (!submit && res.sent_text) {
        chatManager.insertText(effectiveSessionId, res.sent_text, { focus: true, newline: true });
        showToast("Inserted review notes into Chat composer — review and press Enter.", "success");
      } else {
        chatManager.focus(effectiveSessionId);
        showToast("Sent review notes to Native Chat session.", "success");
      }
      return;
    }

    terminalManager.focus(effectiveSessionId);
    showToast(
      submit
        ? "Sent review notes and pressed Enter in agent terminal."
        : "Pasted review notes into agent CLI input — inspect and press Enter.",
      "success"
    );
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function handleEventsFailedOpensCap() {
  if (state.authLocked) {
    return;
  }
  try {
    const authStatus = await api.getAuthStatus();
    if (authStatus.auth_required && !authStatus.authenticated) {
      lockAuth("Session expired. Enter your token to unlock.");
    }
  } catch {}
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
    didOpen = true;
    state.eventsAttempt = 0;
    state.eventsFailedOpens = 0;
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
        handleEventsFailedOpensCap();
        return;
      }
    }
    const delay = Math.min(800 * 2 ** state.eventsAttempt, 5000);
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
    state.repos = reposRes.repos || [];
    reconcileSelection();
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

function bindGlobalEvents() {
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

  dom.addRepoBtn.addEventListener("click", () => {
    dom.repoPathInput.value = "";
    openModal("add-repo-modal");
    dom.repoPathInput.focus();
  });

  dom.refreshFleetBtn.addEventListener("click", () => {
    refreshFleet({ reloadInspector: true }).catch((err) => showToast(err.message, "error"));
  });

  dom.envModalBtn.addEventListener("click", async () => {
    try {
      state.health = await api.getHealth();
      renderHealth();
    } catch {}
    renderEnvModal();
    openModal("env-modal");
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

  dom.rawCliToggle.addEventListener("click", (event) => {
    event.stopPropagation();
    state.rawCliMenuOpen = !state.rawCliMenuOpen;
    dom.rawCliMenu.classList.toggle("hidden", !state.rawCliMenuOpen);
  });

  dom.rawCliMenu.addEventListener("click", (event) => {
    const item = event.target.closest("[data-raw-agent]");
    if (!item) {
      return;
    }
    closeRawCliMenu();
    launchAgent(item.dataset.rawAgent, { mode: "terminal" });
  });

  dom.agentLauncher.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-agent]");
    if (btn) {
      closeRawCliMenu();
      launchAgent(btn.dataset.agent, { mode: btn.dataset.mode || defaultModeForAgent(btn.dataset.agent) });
    }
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
          await chatManager.sendText(activeSession.id, text);
        } else {
          chatManager.insertText(activeSession.id, text, { focus: true });
        }
        dom.quickSendInput.value = "";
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

  dom.needsYouList.addEventListener("click", (event) => {
    const btn = event.target.closest('[data-action="jump-session"]');
    if (!btn) {
      return;
    }
    selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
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

    if (action === "rename-session") {
      event.stopPropagation();
      startInlineRename(actionEl.dataset.sessionId, actionEl.dataset.surface || "sidebar");
      return;
    }

    if (action === "remove-repo") {
      event.stopPropagation();
      try {
        await api.removeRepo(actionEl.dataset.repoId);
        await refreshFleet({ reloadInspector: true });
        showToast(`Unregistered ${actionEl.dataset.repoName}`, "info");
      } catch (err) {
        showToast(err.message, "error");
      }
      return;
    }

    if (action === "delete-worktree") {
      event.stopPropagation();
      const wtId = actionEl.dataset.worktreeId;
      const branch = actionEl.dataset.branch;
      try {
        await api.removeWorktree(wtId, false);
        await refreshFleet({ reloadInspector: true });
        showToast(`Removed worktree ${branch}`, "info");
      } catch (err) {
        showToast(err.message, "error");
      }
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

  document.addEventListener("dblclick", (event) => {
    const titleEl = event.target.closest("[data-rename-dblclick]");
    if (!titleEl) {
      return;
    }
    event.stopPropagation();
    startInlineRename(titleEl.dataset.renameDblclick, titleEl.dataset.renameSurface || "sidebar");
  });

  document.addEventListener("keydown", (event) => {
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

  dom.sessionTabs.addEventListener("click", (event) => {
    if (event.target.matches('[data-testid="rename-session-input"]')) {
      event.stopPropagation();
      return;
    }
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      closeSession(closeBtn.dataset.sessionId);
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
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      closeSession(closeBtn.dataset.sessionId);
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
      state.inspector.selectedFilePath =
        state.inspector.selectedFilePath === path ? null : path;
      state.inspector.composer = null;
      await refreshInspectorData();
    },
    async onSetDiffMode(mode) {
      state.inspector.diffMode = mode;
      state.inspector.composer = null;
      await refreshInspectorData();
    },
    async onRefreshGit() {
      await refreshInspectorData();
    },
    onSwitchTab(tab) {
      state.inspector.tab = tab;
      renderInspector();
      if (tab === "files") {
        loadFileExplorerDir("");
      }
    },
    async onQuickSendNotes(noteIds) {
      await sendNotesToAgent({
        sessionId: state.inspector.targetSessionId || state.activeSessionId,
        noteIds,
        submit: state.inspector.autoSubmit,
      });
    },
    onOpenComposer({ filePath, lineNumber, side }) {
      state.inspector.composer = { filePath, lineNumber, side, draft: "" };
      renderInspector();
    },
    onCancelComposer() {
      state.inspector.composer = null;
      renderInspector();
    },
    async onSaveComposer(text) {
      const ctx = getActiveContext();
      const composer = state.inspector.composer;
      const body = text.trim();
      if (!ctx || !composer || !body) {
        return;
      }
      try {
        await api.createNote(ctx.worktree.id, {
          file_path: composer.filePath,
          line_number: composer.lineNumber,
          side: composer.side,
          body,
        });
        state.inspector.composer = null;
        await refreshInspectorData();
        showToast(`Added note on ${composer.filePath}:${composer.lineNumber}`, "success");
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    async onDeleteNote(noteId) {
      try {
        await api.deleteNote(noteId);
        await refreshInspectorData();
      } catch (err) {
        showToast(err.message, "error");
      }
    },
    onChangeTargetSession(sessionId) {
      state.inspector.targetSessionId = sessionId;
    },
    onToggleAutoSubmit(checked) {
      state.inspector.autoSubmit = checked;
    },
    async onSendFeedback({ sessionId, submit }) {
      await sendNotesToAgent({ sessionId, noteIds: null, submit });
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

  document.addEventListener("click", (event) => {
    if (state.rawCliMenuOpen && !event.target.closest(".raw-cli-dropdown")) {
      closeRawCliMenu();
    }
    const closeBtn = event.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal);
      return;
    }
    if (event.target.classList.contains("overlay") && event.target.id !== "auth-overlay") {
      closeModal(event.target.id);
    }
  });
}

async function init() {
  applyTheme(state.theme, { persist: false });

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
