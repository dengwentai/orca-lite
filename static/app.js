import { api, buildWsUrl, setUnauthorizedHandler } from "./api.js";
import { bindInspectorEvents, escapeHtml, renderInspectorBody } from "./diff_review.js";
import { TerminalManager } from "./terminal.js";

const LAYOUT_CAPACITY = {
  single: 1,
  split2: 2,
  grid4: 4,
};

const STATUS_LABEL = {
  running: "Running",
  needs_input: "Needs You",
  idle: "Idle",
  exited: "Exited",
};

const MAX_EVENTS_FAILED_OPENS = 3;

const state = {
  authLocked: false,
  health: {
    version: "0.1.0",
    tmux_available: false,
    detected_agents: [],
    gateway_env: {},
  },
  repos: [],
  activeWorktreeId: null,
  activeSessionId: null,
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
  appShell: document.getElementById("app-shell"),
  appVersion: document.getElementById("app-version"),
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
  wtBranchInput: document.getElementById("wt-branch-input"),
  wtBaseInput: document.getElementById("wt-base-input"),
  customCmdModal: document.getElementById("custom-cmd-modal"),
  customCmdForm: document.getElementById("custom-cmd-form"),
  customCmdInput: document.getElementById("custom-cmd-input"),
  customTitleInput: document.getElementById("custom-title-input"),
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

function getActiveWorktreeSessions() {
  const ctx = getActiveContext();
  return ctx ? ctx.worktree.sessions || [] : [];
}

function getVisibleSessions() {
  const sessions = getActiveWorktreeSessions();
  if (sessions.length === 0) {
    return [];
  }
  const capacity = LAYOUT_CAPACITY[state.layoutMode] || 1;
  const firstSlice = sessions.slice(0, capacity);
  if (!state.activeSessionId || firstSlice.some((s) => s.id === state.activeSessionId)) {
    return firstSlice;
  }
  const active = sessions.find((s) => s.id === state.activeSessionId);
  if (!active) {
    return firstSlice;
  }
  return [active, ...sessions.filter((s) => s.id !== active.id).slice(0, capacity - 1)];
}

function openModal(modalId) {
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
  for (const id of ["add-repo-modal", "worktree-modal", "custom-cmd-modal", "env-modal"]) {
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
  dom.appVersion.textContent = `v${state.health.version || "0.1.0"}`;

  const agents = state.health.detected_agents || [];
  const availabilityById = new Map(agents.map((a) => [a.id, a]));

  dom.detectedAgentsRow.innerHTML = agents
    .map((agent) => {
      const cls = agent.available ? "available" : "missing";
      const dot = agent.available ? "status-running" : "status-exited";
      return `<span class="agent-detect-pill ${cls}" title="${escapeHtml(agent.path || "Not found on PATH")}"><span class="status-dot ${dot}"></span>${escapeHtml(agent.id)}</span>`;
    })
    .join("");

  for (const btn of dom.agentLauncher.querySelectorAll("[data-agent]")) {
    const agentId = btn.dataset.agent;
    const info = availabilityById.get(agentId);
    if (info && !info.available) {
      btn.classList.add("agent-unavailable");
      btn.title = `${info.label || agentId} not detected on PATH`;
    } else {
      btn.classList.remove("agent-unavailable");
      btn.title = info ? `Launch native ${info.label} (${info.command})` : `Launch ${agentId}`;
    }
  }

  if (state.health.tmux_available) {
    dom.tmuxBadge.textContent = "tmux: persistent";
    dom.tmuxBadge.className = "meta-badge ok";
  } else {
    dom.tmuxBadge.textContent = "tmux: direct PTY";
    dom.tmuxBadge.className = "meta-badge warn";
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
          <span class="needs-you-title">${escapeHtml(session.title || session.agent_type)}</span>
          <span class="needs-you-sub">${escapeHtml(repo.name)} · ${escapeHtml(worktree.branch)}</span>
        </div>
        <span class="agent-badge">${escapeHtml(session.agent_type)}</span>
      </button>
    `
    )
    .join("");
}

function renderSidebarRepos() {
  if (state.repos.length === 0) {
    dom.repoList.innerHTML = `
      <div class="repo-empty">
        <p>No repositories registered yet.</p>
        <button type="button" class="btn btn-primary btn-xs" data-action="open-add-repo">+ Add Local Git Repo</button>
      </div>
    `;
    return;
  }

  dom.repoList.innerHTML = state.repos
    .map((repo) => {
      const worktreesHtml = (repo.worktrees || [])
        .map((wt) => {
          const active = wt.id === state.activeWorktreeId ? " active" : "";
          const sessions = wt.sessions || [];
          const dotsHtml = sessions
            .map(
              (s) =>
                `<span class="status-dot status-${escapeHtml(s.status || "idle")}" title="${escapeHtml(s.title || s.agent_type)}: ${escapeHtml(STATUS_LABEL[s.status] || s.status || "Idle")}"></span>`
            )
            .join("");
          const dirtyHtml =
            wt.dirty_count > 0
              ? `<span class="dirty-badge" title="${wt.dirty_count} modified files">${wt.dirty_count}</span>`
              : "";
          const deleteBtn = wt.is_main
            ? ""
            : `<button type="button" class="icon-btn icon-btn-danger" data-action="delete-worktree" data-worktree-id="${escapeHtml(wt.id)}" data-branch="${escapeHtml(wt.branch)}" data-testid="worktree-delete-btn-${escapeHtml(wt.id)}" title="Remove worktree">&times;</button>`;

          return `
            <div
              class="worktree-row${active}"
              data-action="select-worktree"
              data-worktree-id="${escapeHtml(wt.id)}"
              data-testid="worktree-item-${escapeHtml(wt.id)}"
            >
              <div class="worktree-info">
                <svg class="branch-icon" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
                  <circle cx="4.5" cy="3.5" r="1.7"></circle>
                  <circle cx="4.5" cy="12.5" r="1.7"></circle>
                  <circle cx="11.5" cy="6" r="1.7"></circle>
                  <path d="M4.5 5.2v5.6M4.5 6c0 2 7 .5 7 1.7"></path>
                </svg>
                <span class="worktree-branch" title="${escapeHtml(wt.branch)}">${escapeHtml(wt.branch)}</span>
                ${wt.is_main ? `<span class="main-tag">main</span>` : ""}
              </div>
              <div class="worktree-meta">
                ${dotsHtml ? `<span class="session-dots">${dotsHtml}</span>` : ""}
                ${dirtyHtml}
                ${deleteBtn}
              </div>
            </div>
          `;
        })
        .join("");

      return `
        <div class="repo-block" data-testid="repo-item-${escapeHtml(repo.id)}">
          <div class="repo-header">
            <div class="repo-title-wrap">
              <div class="repo-name" title="${escapeHtml(repo.name)}">${escapeHtml(repo.name)}</div>
              <div class="repo-path" title="${escapeHtml(repo.path)}">${escapeHtml(repo.path)}</div>
            </div>
            <div class="repo-actions">
              <button
                type="button"
                class="icon-btn"
                data-action="open-new-worktree"
                data-repo-id="${escapeHtml(repo.id)}"
                data-repo-name="${escapeHtml(repo.name)}"
                data-testid="new-worktree-btn"
                title="Create parallel worktree"
              >+</button>
              <button
                type="button"
                class="icon-btn icon-btn-danger"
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
}

function renderBreadcrumb() {
  const ctx = getActiveContext();
  if (!ctx) {
    dom.worktreeBreadcrumb.innerHTML = `<span class="muted">Select or add a local Git repository</span>`;
    return;
  }
  dom.worktreeBreadcrumb.innerHTML = `
    <span class="crumb-repo">${escapeHtml(ctx.repo.name)}</span>
    <span class="crumb-sep">/</span>
    <span class="crumb-branch">${escapeHtml(ctx.worktree.branch)}</span>
    <span class="crumb-path" title="${escapeHtml(ctx.worktree.path)}">${escapeHtml(ctx.worktree.path)}</span>
  `;
}

function renderSessionTabs() {
  const sessions = getActiveWorktreeSessions();
  const visibleIds = new Set(getVisibleSessions().map((s) => s.id));

  if (sessions.length === 0) {
    dom.sessionTabs.innerHTML = `<span class="muted" style="font-size:11.5px;padding-left:4px;">No active terminals in this worktree</span>`;
    return;
  }

  dom.sessionTabs.innerHTML = sessions
    .map((s) => {
      const active = s.id === state.activeSessionId ? " active" : "";
      const visible = visibleIds.has(s.id) ? " visible-in-grid" : "";
      return `
        <div
          class="session-tab${active}${visible}"
          data-action="select-session"
          data-session-id="${escapeHtml(s.id)}"
          data-testid="session-tab-${escapeHtml(s.id)}"
        >
          <span class="status-dot status-${escapeHtml(s.status || "idle")}"></span>
          <span class="agent-badge">${escapeHtml(s.agent_type)}</span>
          <span>${escapeHtml(s.title || s.agent_type)}</span>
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
}

function updatePaneMetadataInPlace(visibleSessions) {
  for (const session of visibleSessions) {
    const paneEl = dom.terminalGrid.querySelector(`[data-session-id="${CSS.escape(session.id)}"]`);
    if (!paneEl) {
      continue;
    }
    paneEl.classList.toggle("focused", session.id === state.activeSessionId);
    const dot = paneEl.querySelector("[data-pane-dot]");
    const label = paneEl.querySelector("[data-pane-status]");
    const status = session.status || "idle";
    if (dot) {
      dot.className = `status-dot status-${status}`;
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
  const paneEl = dom.terminalGrid.querySelector(`[data-session-id="${CSS.escape(sessionId)}"]`);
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
    const entry = getAllSessions().find(({ session }) => session.id === sessionId);
    hint.textContent = entry && entry.session.status === "exited" ? "" : "Disconnected";
  } else {
    hint.textContent = "";
  }
}

function renderTerminalStage() {
  const ctx = getActiveContext();
  const visibleSessions = getVisibleSessions();

  if (!ctx || visibleSessions.length === 0) {
    state.visibleGridKey = "";
    dom.terminalGrid.classList.add("hidden");
    dom.terminalEmpty.classList.remove("hidden");

    if (!ctx) {
      dom.emptyStateTitle.textContent = "Welcome to Orca Web";
      dom.emptyStateDesc.textContent =
        "Register a local Git repository to spin up isolated parallel worktrees and native Claude Code, Codex, OpenCode, or Shell terminals.";
      dom.emptyActions.innerHTML = `
        <button type="button" class="btn btn-primary" data-action="open-add-repo">+ Add Local Git Repository</button>
      `;
    } else {
      dom.emptyStateTitle.textContent = `${ctx.repo.name} · ${ctx.worktree.branch}`;
      dom.emptyStateDesc.textContent =
        "Launch a native CLI agent directly inside this worktree PTY with zero prompt wrapping.";
      dom.emptyActions.innerHTML = `
        <button type="button" class="btn btn-primary" data-action="launch-agent" data-agent="claude">Launch Claude Code</button>
        <button type="button" class="btn btn-secondary" data-action="launch-agent" data-agent="codex">Launch Codex</button>
        <button type="button" class="btn btn-secondary" data-action="launch-agent" data-agent="opencode">Launch OpenCode</button>
        <button type="button" class="btn btn-secondary" data-action="launch-agent" data-agent="shell">Open Shell</button>
      `;
    }
    return;
  }

  dom.terminalEmpty.classList.add("hidden");
  dom.terminalGrid.classList.remove("hidden");
  dom.terminalGrid.className = `terminal-grid layout-${state.layoutMode}`;

  const capacity = LAYOUT_CAPACITY[state.layoutMode] || 1;
  const nextGridKey = `${state.layoutMode}:${visibleSessions.map((s) => s.id).join(",")}`;

  if (nextGridKey === state.visibleGridKey) {
    updatePaneMetadataInPlace(visibleSessions);
    return;
  }

  state.visibleGridKey = nextGridKey;
  dom.terminalGrid.replaceChildren();

  for (let i = 0; i < capacity; i += 1) {
    const session = visibleSessions[i];
    if (!session) {
      const slot = document.createElement("div");
      slot.className = "terminal-slot-empty";
      slot.dataset.paneSlot = String(i);
      slot.innerHTML = `
        <span>Empty split pane</span>
        <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:center;">
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="claude">+ Claude</button>
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="codex">+ Codex</button>
          <button type="button" class="btn btn-secondary btn-xs" data-action="launch-agent" data-agent="shell">+ Shell</button>
        </div>
      `;
      dom.terminalGrid.appendChild(slot);
      continue;
    }

    const paneEl = document.createElement("div");
    paneEl.className = `terminal-pane${session.id === state.activeSessionId ? " focused" : ""}`;
    paneEl.dataset.sessionId = session.id;
    paneEl.dataset.paneSlot = String(i);
    paneEl.dataset.testid = `terminal-pane-${session.id}`;

    const status = session.status || "idle";
    const statusText =
      status === "exited" && session.exit_code !== null && session.exit_code !== undefined
        ? `Exited (${session.exit_code})`
        : STATUS_LABEL[status] || status;

    paneEl.innerHTML = `
      <div class="pane-header">
        <div class="pane-title-group">
          <span class="status-dot status-${escapeHtml(status)}" data-pane-dot></span>
          <span class="agent-badge">${escapeHtml(session.agent_type)}</span>
          <span class="pane-title">${escapeHtml(session.title || session.agent_type)}</span>
          <span class="pane-status-text status-text-${escapeHtml(status)}" data-pane-status>${escapeHtml(statusText)}</span>
          <span class="pane-status-text" data-pane-conn></span>
        </div>
        <button
          type="button"
          class="tab-close-btn"
          data-action="close-session"
          data-session-id="${escapeHtml(session.id)}"
          title="Close terminal"
        >&times;</button>
      </div>
      <div class="pane-body"></div>
    `;

    paneEl.addEventListener("mousedown", () => {
      if (state.activeSessionId !== session.id) {
        state.activeSessionId = session.id;
        state.inspector.targetSessionId = session.id;
        renderSessionTabs();
        updatePaneMetadataInPlace(visibleSessions);
        if (state.inspector.tab === "notes") {
          renderInspector();
        }
      }
    });

    dom.terminalGrid.appendChild(paneEl);
    const bodyEl = paneEl.querySelector(".pane-body");
    terminalManager.mount(session.id, bodyEl);
  }

  terminalManager.fitVisible(visibleSessions.map((s) => s.id));
  if (state.activeSessionId) {
    terminalManager.focus(state.activeSessionId);
  }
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
  updatePaneMetadataInPlace(getVisibleSessions());
  if (state.inspector.tab === "notes") {
    renderInspector();
  }
}

function reconcileSelection() {
  const allWorktrees = getAllWorktrees();
  if (allWorktrees.length === 0) {
    state.activeWorktreeId = null;
    state.activeSessionId = null;
    terminalManager.disposeAll();
    return;
  }

  if (!allWorktrees.some((e) => e.worktree.id === state.activeWorktreeId)) {
    state.activeWorktreeId = allWorktrees[0].worktree.id;
  }

  const allSessionIds = getAllSessions().map((item) => item.session.id);
  terminalManager.prune(allSessionIds);

  const wtSessions = getActiveWorktreeSessions();
  if (!wtSessions.some((s) => s.id === state.activeSessionId)) {
    state.activeSessionId = wtSessions[0] ? wtSessions[0].id : null;
  }
}

async function refreshFleet({ reloadInspector = false } = {}) {
  const data = await api.listRepos();
  state.repos = data.repos || [];
  reconcileSelection();
  renderAll();
  if (reloadInspector) {
    await refreshInspectorData();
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
  state.activeWorktreeId = worktreeId;
  const sessions = getActiveWorktreeSessions();

  if (preferredSessionId && sessions.some((s) => s.id === preferredSessionId)) {
    state.activeSessionId = preferredSessionId;
  } else if (changed || !sessions.some((s) => s.id === state.activeSessionId)) {
    state.activeSessionId = sessions[0] ? sessions[0].id : null;
  }

  if (changed) {
    state.inspector.selectedFilePath = null;
    state.inspector.composer = null;
    state.inspector.targetSessionId = state.activeSessionId;
  }

  renderAll();
  await refreshInspectorData();
}

async function launchAgent(agentType, { command = "", title = "" } = {}) {
  const ctx = getActiveContext();
  if (!ctx) {
    showToast("Add or select a repository worktree first.", "error");
    openModal("add-repo-modal");
    return;
  }

  const dims = terminalManager.getEstimatedDimensions();
  try {
    const res = await api.createSession({
      worktree_id: ctx.worktree.id,
      agent_type: agentType,
      command: command || undefined,
      title: title || undefined,
      cols: dims.cols,
      rows: dims.rows,
    });
    const created = res.session;
    await refreshFleet();
    if (created && created.id) {
      state.activeSessionId = created.id;
      state.inspector.targetSessionId = created.id;
      renderSessionTabs();
      renderTerminalStage();
      renderInspector();
      terminalManager.focus(created.id);
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

async function closeSession(sessionId) {
  try {
    await api.deleteSession(sessionId, true);
    terminalManager.dispose(sessionId);
    await refreshFleet();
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
    .map(
      (a) => `
      <tr>
        <td>${escapeHtml(a.label || a.id)}</td>
        <td>${escapeHtml(a.command || "")}</td>
        <td class="${a.available ? "env-val-set" : "env-val-empty"}">${a.available ? escapeHtml(a.path || "available") : "not found"}</td>
      </tr>
    `
    )
    .join("");

  dom.envModalContent.innerHTML = `
    <p class="field-hint">
      Native agent PTYs inherit your shell environment directly (including corporate LLM gateways and proxies). Secret tokens are redacted below.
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
          <th>Command</th>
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
  } catch (err) {
    if (err.status !== 401) {
      showToast(err.message, "error");
    }
  }
}

function bindGlobalEvents() {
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
    if (!repoId || !branch) {
      return;
    }
    try {
      const res = await api.createWorktree(repoId, { branch, base_ref: baseRef });
      closeModal("worktree-modal");
      await refreshFleet();
      if (res.worktree && res.worktree.id) {
        await selectWorktree(res.worktree.id);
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
    await launchAgent("custom", { command, title: title || command.split(/\s+/)[0] });
  });

  dom.agentLauncher.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-agent]");
    if (btn) {
      launchAgent(btn.dataset.agent);
    }
  });

  document.querySelector(".layout-switcher").addEventListener("click", (event) => {
    const btn = event.target.closest("[data-layout]");
    if (!btn) {
      return;
    }
    state.layoutMode = btn.dataset.layout;
    renderLayoutButtons();
    renderSessionTabs();
    renderTerminalStage();
  });

  dom.inspectorToggleBtn.addEventListener("click", () => {
    state.inspectorOpen = !state.inspectorOpen;
    dom.appShell.classList.toggle("inspector-collapsed", !state.inspectorOpen);
    terminalManager.fitVisible(getVisibleSessions().map((s) => s.id));
  });

  dom.quickSendToggle.addEventListener("click", () => {
    state.quickSendOpen = !state.quickSendOpen;
    dom.quickSendBar.classList.toggle("hidden", !state.quickSendOpen);
    terminalManager.fitVisible(getVisibleSessions().map((s) => s.id));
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
      showToast("No active terminal session selected.", "error");
      return;
    }
    const submit = !dom.quickSendSubmitToggle.checked;
    state.quickSendPending = true;
    try {
      await api.sendSessionInput(state.activeSessionId, text, submit);
      dom.quickSendInput.value = "";
      terminalManager.focus(state.activeSessionId);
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
      dom.worktreeModalTitle.textContent = `New Worktree · ${actionEl.dataset.repoName}`;
      dom.wtBranchInput.value = "";
      dom.wtBaseInput.value = "HEAD";
      openModal("worktree-modal");
      dom.wtBranchInput.focus();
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

    if (action === "select-worktree") {
      await selectWorktree(actionEl.dataset.worktreeId);
    }
  });

  dom.sessionTabs.addEventListener("click", (event) => {
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      closeSession(closeBtn.dataset.sessionId);
      return;
    }
    const tab = event.target.closest('[data-action="select-session"]');
    if (tab) {
      state.activeSessionId = tab.dataset.sessionId;
      state.inspector.targetSessionId = state.activeSessionId;
      renderSessionTabs();
      renderTerminalStage();
      if (state.inspector.tab === "notes") {
        renderInspector();
      }
      terminalManager.focus(state.activeSessionId);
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
      launchAgent(btn.dataset.agent);
    }
  });

  dom.terminalGrid.addEventListener("click", (event) => {
    const closeBtn = event.target.closest('[data-action="close-session"]');
    if (closeBtn) {
      event.stopPropagation();
      closeSession(closeBtn.dataset.sessionId);
      return;
    }
    const launchBtn = event.target.closest('[data-action="launch-agent"]');
    if (launchBtn) {
      launchAgent(launchBtn.dataset.agent);
    }
  });

  dom.inspectorPanel.querySelector(".inspector-tabs").addEventListener("click", (event) => {
    const btn = event.target.closest(".tab-btn");
    if (!btn) {
      return;
    }
    state.inspector.tab = btn.dataset.tab;
    renderInspector();
  });

  bindInspectorEvents(dom.inspectorBody, {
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
      const ctx = getActiveContext();
      if (!ctx || !sessionId) {
        showToast("Select a target agent session first.", "error");
        return;
      }
      try {
        await api.sendNotes(ctx.worktree.id, {
          session_id: sessionId,
          note_ids: null,
          submit,
        });
        state.activeSessionId = sessionId;
        renderSessionTabs();
        renderTerminalStage();
        await refreshInspectorData();
        terminalManager.focus(sessionId);
        showToast(
          submit
            ? "Sent review notes and pressed Enter in agent terminal."
            : "Pasted review notes into agent CLI input — inspect and press Enter.",
          "success"
        );
      } catch (err) {
        showToast(err.message, "error");
      }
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
    const closeBtn = event.target.closest("[data-close-modal]");
    if (closeBtn) {
      closeModal(closeBtn.dataset.closeModal);
      return;
    }
    if (event.target.classList.contains("overlay") && event.target.id !== "auth-overlay") {
      closeModal(event.target.id);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeAllModals();
    }
  });
}

async function init() {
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
