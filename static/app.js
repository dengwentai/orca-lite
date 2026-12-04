import { api, buildWsUrl, setUnauthorizedHandler } from "./api.js";
import { closeActiveImageLightbox } from "./chat_media.js";
import { ChatManager } from "./chat_view.js";
import { CodeViewerManager } from "./file_viewer.js";
import { createInspectorController } from "./inspector.js";
import { createModalsController } from "./modals.js";
import { createNotificationsController } from "./notifications.js";
import { createSidebarController } from "./sidebar.js";
import {
  applyTheme,
  defaultModeForAgent,
  dom,
  ensureItemVisible,
  findSessionById,
  findSessionEntryById,
  getActiveContext,
  getActiveWorktreeItems,
  getActiveWorktreeSessions,
  getAllSessions,
  getAllWorktrees,
  initInspectorWidth,
  isSessionVisibleByFilter,
  setShowArchived,
  showToast,
  state,
} from "./store.js";
import { TerminalManager } from "./terminal.js";
import { createManagedWebSocket } from "./ui_utils.js";
import { createWorkspaceStageController } from "./workspace_stage.js";

function handleAuthExpired() {
  if (!state.authLocked) {
    lockAuth("Session expired. Enter your token to unlock.");
  }
}

const terminalManager = new TerminalManager({
  onStatus: applySessionStatus,
  onConnectionState: (sid, connState) => workspaceStage.updatePaneConnectionHint(sid, connState),
  onAuthExpired: handleAuthExpired,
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
  getSessionById: findSessionById,
  isOrcaCtlEnabled: () => state.settings.orca_ctl_enabled !== false,
  onOpenSession: openDispatchedSession,
  async onSessionForked(forkedSession) {
    if (!forkedSession || !forkedSession.id) {
      return;
    }
    await refreshFleet();
    await selectWorktree(forkedSession.worktree_id || state.activeWorktreeId, forkedSession.id);
    showToast(`Forked to "${forkedSession.title || forkedSession.agent_type}"`, "success");
  },
  onStatus: applySessionStatus,
  onConnectionState: (sid, connState) => workspaceStage.updatePaneConnectionHint(sid, connState),
  onSessionUpdated: applySessionUpdated,
  onOpenFile: (wtId, relPath, range) => workspaceStage.openFileTab(wtId, relPath, range || {}),
  onToast: showToast,
  onAuthExpired: handleAuthExpired,
  onSessionMissing(sessionId) {
    chatManager.dispose(sessionId);
    scheduleFleetRefresh();
  },
});

const codeViewerManager = new CodeViewerManager({
  onMentionInChat: (wtId, text) => workspaceStage.mentionInChat(wtId, text),
  onSaved(worktreeId, path) {
    showToast(`Saved ${path}`, "success");
    if (state.activeWorktreeId === worktreeId) {
      inspector.refreshData();
    }
  },
  onToast: showToast,
});

const notifications = createNotificationsController({
  callbacks: {
    renderSidebarRepos: () => sidebar.renderRepos(),
    renderSessionTabs: () => workspaceStage.renderSessionTabs(),
    selectWorktree,
  },
});

const inspector = createInspectorController({
  callbacks: {
    renderSidebarRepos: () => sidebar.renderRepos(),
    fitVisibleTerminals: () => workspaceStage.fitVisibleTerminals(),
    openFileTab: (wtId, relPath) => workspaceStage.openFileTab(wtId, relPath),
    mentionInChat: (wtId, text) => workspaceStage.mentionInChat(wtId, text),
  },
});

const modals = createModalsController({
  callbacks: {
    refreshFleet,
    refreshInspectorData: () => inspector.refreshData(),
    selectWorktree,
    launchAgent,
    applySettings: (next) => sidebar.applySettings(next),
    renderHealth: () => sidebar.renderHealth(),
    unlockAuth,
    bootstrapApp,
    disposeSession(sessionId) {
      terminalManager.dispose(sessionId);
      chatManager.dispose(sessionId);
    },
  },
});

const sidebar = createSidebarController({
  notifications,
  modals,
  callbacks: {
    toggleTheme,
    fitVisibleTerminals: () => workspaceStage.fitVisibleTerminals(),
    onSettingsApplied: () => chatManager.refreshSlashMenus(),
    onToggleShowArchived() {
      reconcileSelection();
      notifications.markVisibleSessionsRead({ rerender: false });
      renderAll();
    },
    renderSessionTabs: () => workspaceStage.renderSessionTabs(),
    updatePaneMetadataInPlace: () => workspaceStage.updatePaneMetadataInPlace(),
    applySessionUpdated,
    refreshFleet,
    selectWorktree,
    toggleArchiveSession,
  },
});

const workspaceStage = createWorkspaceStageController({
  terminalManager,
  chatManager,
  codeViewerManager,
  notifications,
  inspector,
  modals,
  sidebar,
  callbacks: {
    launchAgent,
    toggleArchiveSession,
  },
});

const eventsSocket = createManagedWebSocket({
  buildUrl: () => buildWsUrl("/ws/events"),
  isDisposed: () => state.authLocked,
  onOpen({ wasOpenedOnce }) {
    if (wasOpenedOnce) {
      scheduleFleetRefresh();
    }
  },
  onMessage(msg) {
    if (msg.type === "session_status" && msg.session_id) {
      applySessionStatus(msg.session_id, msg.status, msg.exit_code ?? null);
    } else if (msg.type === "session_updated" && msg.session) {
      applySessionUpdated(msg.session);
    } else if (msg.type === "sessions_changed") {
      scheduleFleetRefresh();
    } else if (msg.type === "settings_updated" && msg.settings) {
      sidebar.applySettings(msg.settings);
    }
  },
  onUnauthorized: handleAuthExpired,
});

function applyAppTheme(theme, { persist = true } = {}) {
  const next = applyTheme(theme, { persist });
  terminalManager.setTheme(next);
  chatManager.setTheme(next);
}

function toggleTheme() {
  applyAppTheme(state.theme === "dark" ? "light" : "dark", { persist: true });
}

function lockAuth(errorMessage = "") {
  const wasLocked = state.authLocked;
  state.authLocked = true;
  state.fleetLoaded = false;
  if (state.fleetRefreshTimer) {
    window.clearTimeout(state.fleetRefreshTimer);
    state.fleetRefreshTimer = null;
  }
  inspector.clearSearchTimer();
  closeActiveImageLightbox();
  eventsSocket.disconnect();
  terminalManager.disposeAll();
  chatManager.disposeAll();
  codeViewerManager.disposeAll();
  modals.closeAllModals({ force: true });
  workspaceStage.resetVisibleGridKey();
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
  eventsSocket.reset();
  dom.authOverlay.classList.add("hidden");
  dom.authError.classList.add("hidden");
  dom.authTokenInput.value = "";
}

function renderSessionSurfaces() {
  notifications.renderNeedsYou();
  sidebar.renderRepos();
  workspaceStage.renderSessionTabs();
  workspaceStage.updatePaneMetadataInPlace();
}

function renderAll() {
  sidebar.renderHealth();
  sidebar.renderArchivedFilterButton();
  notifications.renderNeedsYou();
  sidebar.renderRepos();
  workspaceStage.renderBreadcrumb();
  workspaceStage.renderLayoutButtons();
  workspaceStage.renderSessionTabs();
  workspaceStage.renderTerminalStage();
  inspector.render();
}

function applySessionStatus(sessionId, status, exitCode) {
  chatManager.syncDispatchCardStatus(sessionId, status);
  const matched = findSessionById(sessionId);
  if (!matched) {
    return;
  }
  const prevStatus = matched.status;
  matched.status = status;
  matched.exit_code = exitCode;
  notifications.handleChatCompletionTransition(matched, prevStatus, status);
  if (matched.mode === "chat") {
    chatManager.updateSession(matched);
  }
  renderSessionSurfaces();
}

function applySessionUpdated(incoming) {
  if (!incoming || !incoming.id) {
    return;
  }
  if (incoming.status) {
    chatManager.syncDispatchCardStatus(incoming.id, incoming.status);
  }
  const matched = findSessionById(incoming.id);
  if (!matched) {
    scheduleFleetRefresh();
    return;
  }
  const prevStatus = matched.status;
  const prevArchived = Boolean(matched.archived);
  Object.assign(matched, incoming);
  const archivedChanged = prevArchived !== Boolean(matched.archived);
  if (matched.archived) {
    notifications.markSessionRead(matched.id, { persist: true, session: matched });
  }
  notifications.handleChatCompletionTransition(matched, prevStatus, matched.status);
  if (
    matched.mode === "chat" &&
    !matched.archived &&
    prevStatus === "idle" &&
    matched.status === "idle" &&
    !notifications.hasUnreadDone(matched.id)
  ) {
    notifications.markSessionRead(matched.id, { persist: true, session: matched });
  }
  if (matched.mode === "chat") {
    chatManager.updateSession(matched);
  }
  chatManager.syncAllLineage();
  if (archivedChanged) {
    reconcileSelection();
    notifications.markVisibleSessionsRead({ rerender: false });
    renderAll();
    return;
  }
  sidebar.renderArchivedFilterButton();
  renderSessionSurfaces();
}

function reconcileSelection() {
  const allWorktrees = getAllWorktrees();
  const validRepoIds = new Set(state.repos.map((r) => r.id));
  const validWtIds = new Set(allWorktrees.map((e) => e.worktree.id));
  if (state.fleetLoaded) {
    sidebar.pruneCollapseState(validRepoIds, validWtIds);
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
    inspector.resetDiffState();
    terminalManager.disposeAll();
    chatManager.disposeAll();
    codeViewerManager.disposeAll();
    return;
  }

  if (!validWtIds.has(state.activeWorktreeId)) {
    state.activeWorktreeId = allWorktrees[0].worktree.id;
    inspector.resetDiffState();
  }

  const visibleSessions = getAllSessions()
    .map((item) => item.session)
    .filter((s) => isSessionVisibleByFilter(s));
  terminalManager.prune(visibleSessions.filter((s) => s.mode !== "chat").map((s) => s.id));
  chatManager.prune(visibleSessions.filter((s) => s.mode === "chat").map((s) => s.id));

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
  notifications.syncUnreadWithFleet(prevStatusById);
  modals.reconcilePendingCloseSession();
  renderAll();
  chatManager.syncAllDispatchCardStatuses();
  chatManager.syncAllLineage();
  if (reloadInspector || prevActiveWorktreeId !== state.activeWorktreeId) {
    await inspector.refreshActiveWorktree();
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

async function selectWorktree(worktreeId, preferredSessionId = null) {
  const changed = state.activeWorktreeId !== worktreeId;
  const prevActiveId = changed ? null : state.activeItemId;
  state.activeWorktreeId = worktreeId;
  const activeCtx = getActiveContext();
  if (activeCtx) {
    sidebar.expandPath({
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
    inspector.resetForWorktree(worktreeId);
  }
  if (state.activeItemId) {
    ensureItemVisible(state.activeItemId, { companionId: prevActiveId });
  }
  notifications.markVisibleSessionsRead({ rerender: false });
  renderAll();
  if (state.activeItemId) {
    workspaceStage.focusItem(state.activeItemId);
  }
  await inspector.refreshActiveWorktree();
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
    setShowArchived(true);
  }
  await selectWorktree(entry.worktree.id, entry.session.id);
}

async function launchAgent(agentType, { mode = "", command = "", title = "" } = {}) {
  const ctx = getActiveContext();
  if (!ctx) {
    showToast("Add or select a repository worktree first.", "error");
    modals.openModal("add-repo-modal");
    return;
  }

  const prevActiveId = state.activeItemId;
  const dims = terminalManager.getEstimatedDimensions();
  try {
    const res = await api.createSession({
      worktree_id: ctx.worktree.id,
      agent_type: agentType,
      mode: mode || defaultModeForAgent(agentType),
      command: command || undefined,
      title: title || undefined,
      cols: dims.cols,
      rows: dims.rows,
    });
    const created = res.session;
    await refreshFleet();
    if (created && created.id) {
      sidebar.expandPath({
        repoId: ctx.repo.id,
        worktreeId: ctx.worktree.id,
        expandSessions: true,
      });
      state.activeSessionId = created.id;
      state.activeItemId = created.id;
      ensureItemVisible(created.id, { companionId: prevActiveId });
      notifications.renderNeedsYou();
      sidebar.renderRepos();
      workspaceStage.renderSessionTabs();
      workspaceStage.renderTerminalStage();
      inspector.render();
      workspaceStage.focusItem(created.id);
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
        notifications.markSessionRead(sessionId, { persist: true, session: liveSession });
      }
    } else if (nextArchived) {
      notifications.markSessionRead(sessionId, { persist: true });
    }
    reconcileSelection();
    notifications.markVisibleSessionsRead({ rerender: false });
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

async function bootstrapApp() {
  try {
    const [health, reposRes] = await Promise.all([api.getHealth(), api.listRepos()]);
    state.health = health;
    if (health && health.settings) {
      sidebar.applySettings(health.settings);
    }
    state.repos = reposRes.repos || [];
    state.fleetLoaded = true;
    reconcileSelection();
    notifications.syncUnreadWithFleet(null);
    renderAll();
    eventsSocket.connect();
    await inspector.refreshActiveWorktree();
  } catch (err) {
    if (err.status !== 401) {
      showToast(err.message, "error");
    }
  }
}

function bindKeyboardEvents() {
  document.addEventListener("keydown", (event) => {
    if (modals.handleFocusTrap(event) || sidebar.handleRenameKeydown(event)) {
      return;
    }
    if (event.key === "Escape") {
      notifications.closeUnreadPopover();
      modals.handleEscape(event);
    }
  });
}

async function init() {
  applyAppTheme(state.theme, { persist: false });
  initInspectorWidth();
  setUnauthorizedHandler(handleAuthExpired);

  sidebar.bindEvents();
  notifications.bindEvents();
  modals.bindModalEvents();
  workspaceStage.bindEvents();
  inspector.bindEvents();
  bindKeyboardEvents();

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
