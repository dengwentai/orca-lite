import { api } from "./api.js";
import { STATUS_LABEL, renderAgentIcon, renderIcon, renderStatusGlyph } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import { isSessionUnread } from "./notifications.js";
import {
  defaultModeForAgent,
  dom,
  findSessionById,
  findSessionEntryById,
  getAllArchivedSessionCount,
  getArchiveButtonMeta,
  getDisplaySessionStatus,
  isSessionVisibleByFilter,
  resolveWorktreeStatus,
  setShowArchived,
  setSidebarCollapsed,
  showToast,
  state,
} from "./store.js";
import {
  compactModelLabel,
  formatRelativeTime,
  readJsonStorage,
  writeJsonStorage,
} from "./ui_utils.js";

const SIDEBAR_COLLAPSE_STORAGE_KEY = "orca_lite_sidebar_collapse_v1";

const PENCIL_SVG = renderIcon("icon-pencil", { size: 11 });
const IMPORT_SVG = renderIcon("icon-import", { size: 11 });
const SIDEBAR_CHEVRON_SVG = renderIcon("icon-chevron-down", { size: 11, cls: "sidebar-chevron-svg" });

export function createSidebarController({ notifications, modals, callbacks }) {
  const collapsedRepoIds = new Set();
  const collapsedWorktreeIds = new Set();
  let searchQuery = "";

  function loadCollapseStore() {
    const parsed = readJsonStorage(SIDEBAR_COLLAPSE_STORAGE_KEY);
    if (!parsed) {
      return;
    }
    if (Array.isArray(parsed.repos)) {
      for (const id of parsed.repos) {
        if (typeof id === "string" && id.trim()) {
          collapsedRepoIds.add(id.trim());
        }
      }
    }
    if (Array.isArray(parsed.worktrees)) {
      for (const id of parsed.worktrees) {
        if (typeof id === "string" && id.trim()) {
          collapsedWorktreeIds.add(id.trim());
        }
      }
    }
  }

  function saveCollapseStore() {
    writeJsonStorage(SIDEBAR_COLLAPSE_STORAGE_KEY, {
      repos: Array.from(collapsedRepoIds),
      worktrees: Array.from(collapsedWorktreeIds),
    });
  }

  function expandPath({ repoId = "", worktreeId = "", expandSessions = false } = {}) {
    let changed = false;
    if (repoId && collapsedRepoIds.delete(repoId)) {
      changed = true;
    }
    if (expandSessions && worktreeId && collapsedWorktreeIds.delete(worktreeId)) {
      changed = true;
    }
    if (changed) {
      saveCollapseStore();
    }
    return changed;
  }

  function pruneCollapseState(validRepoIds, validWtIds) {
    let changed = false;
    for (const repoId of Array.from(collapsedRepoIds)) {
      if (!validRepoIds.has(repoId)) {
        collapsedRepoIds.delete(repoId);
        changed = true;
      }
    }
    for (const wtId of Array.from(collapsedWorktreeIds)) {
      if (!validWtIds.has(wtId)) {
        collapsedWorktreeIds.delete(wtId);
        changed = true;
      }
    }
    if (changed) {
      saveCollapseStore();
    }
  }

  function restoreButtonFocus(selector) {
    const nextBtn = dom.repoList.querySelector(selector);
    if (nextBtn && typeof nextBtn.focus === "function") {
      nextBtn.focus();
    }
  }

  function toggleRepoCollapse(repoId, { restoreFocus = false } = {}) {
    if (!repoId || searchQuery.trim()) {
      return;
    }
    if (collapsedRepoIds.has(repoId)) {
      collapsedRepoIds.delete(repoId);
    } else {
      collapsedRepoIds.add(repoId);
    }
    saveCollapseStore();
    renderRepos();
    if (restoreFocus) {
      restoreButtonFocus(`[data-action="toggle-repo-collapse"][data-repo-id="${CSS.escape(repoId)}"]`);
    }
  }

  function toggleWorktreeCollapse(worktreeId, { restoreFocus = false } = {}) {
    if (!worktreeId || searchQuery.trim()) {
      return;
    }
    if (collapsedWorktreeIds.has(worktreeId)) {
      collapsedWorktreeIds.delete(worktreeId);
    } else {
      collapsedWorktreeIds.add(worktreeId);
    }
    saveCollapseStore();
    renderRepos();
    if (restoreFocus) {
      restoreButtonFocus(
        `[data-action="toggle-worktree-collapse"][data-worktree-id="${CSS.escape(worktreeId)}"]`
      );
    }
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
    callbacks.onSettingsApplied();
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
    setShowArchived(!state.showArchived);
    callbacks.onToggleShowArchived();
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
        expandPath({
          repoId: entry.repo.id,
          worktreeId: entry.worktree.id,
          expandSessions: true,
        });
      }
    }
    state.renaming = { sessionId, surface, cancelling: false };
    renderRepos();
    callbacks.renderSessionTabs();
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
      renderRepos();
      callbacks.renderSessionTabs();
      return;
    }

    existing.title = nextTitle;
    existing.title_source = "user";
    renderRepos();
    callbacks.renderSessionTabs();
    callbacks.updatePaneMetadataInPlace();

    try {
      const res = await api.updateSession(sessionId, { title: nextTitle });
      if (res.session) {
        if (!notifications.hasUnreadDone(sessionId)) {
          const ts = Math.max(Date.now(), Date.parse(res.session.updated_at || "") || 0);
          notifications.markSessionRead(sessionId, { persist: true, timestamp: ts });
        }
        callbacks.applySessionUpdated(res.session);
      }
    } catch (err) {
      showToast(err.message, "error");
      await callbacks.refreshFleet();
    }
  }

  function cancelInlineRename() {
    if (!state.renaming) {
      return;
    }
    state.renaming.cancelling = true;
    state.renaming = null;
    renderRepos();
    callbacks.renderSessionTabs();
  }

  function handleRenameKeydown(event) {
    if (!event.target || !event.target.matches || !event.target.matches('[data-testid="rename-session-input"]')) {
      return false;
    }
    if (event.key === "Enter") {
      event.preventDefault();
      commitInlineRename(event.target);
    } else if (event.key === "Escape") {
      event.preventDefault();
      cancelInlineRename();
    }
    return true;
  }

  function renderRepos() {
    if (state.repos.length === 0) {
      dom.repoList.innerHTML = `
        <div class="repo-empty">
          <p>No repositories registered yet.</p>
          <button type="button" class="btn btn-primary btn-xs" data-action="open-add-repo">+ Add local repo</button>
        </div>
      `;
      return;
    }

    const visibleRepos = filterReposByQuery(state.repos, searchQuery);
    if (visibleRepos.length === 0) {
      dom.repoList.innerHTML = `
        <div class="repo-empty">
          <p>No matching worktrees or sessions.</p>
        </div>
      `;
      return;
    }

    const hasSearch = Boolean(searchQuery.trim());
    dom.repoList.innerHTML = visibleRepos
      .map((repo) => {
        const repoWorktrees = repo.worktrees || [];
        const isRepoCollapsed = !hasSearch && collapsedRepoIds.has(repo.id);
        const repoVisibleSessions = repoWorktrees.flatMap((wt) =>
          (wt.sessions || []).filter((s) => isSessionVisibleByFilter(s))
        );
        const repoHasUnread = repoVisibleSessions.some((s) => isSessionUnread(s));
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
                const isWtCollapsed = !hasSearch && hasSessions && collapsedWorktreeIds.has(wt.id);
                const wtStatus = resolveWorktreeStatus(sessions);
                const wtHasUnread = sessions.some((s) => isSessionUnread(s));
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
                            const isUnreadDone = isSessionUnread(s);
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

  function bindEvents() {
    dom.themeToggleBtn.addEventListener("click", callbacks.toggleTheme);
    dom.footerThemeBtn.addEventListener("click", callbacks.toggleTheme);
    dom.authThemeBtn.addEventListener("click", callbacks.toggleTheme);

    dom.sidebarCollapseBtn.addEventListener("click", () => {
      setSidebarCollapsed(true);
      callbacks.fitVisibleTerminals();
    });

    dom.sidebarExpandBtn.addEventListener("click", () => {
      setSidebarCollapsed(false);
      callbacks.fitVisibleTerminals();
    });

    dom.sidebarSearchInput.addEventListener("input", () => {
      searchQuery = dom.sidebarSearchInput.value || "";
      renderRepos();
    });

    dom.addRepoBtn.addEventListener("click", () => {
      modals.openAddRepoModal({ clearInput: true });
    });

    dom.toggleArchivedBtn.addEventListener("click", () => {
      toggleShowArchived();
    });

    dom.refreshFleetBtn.addEventListener("click", () => {
      callbacks.refreshFleet({ reloadInspector: true }).catch((err) => showToast(err.message, "error"));
    });

    dom.envModalBtn.addEventListener("click", () => {
      modals.openEnvModal();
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

    dom.repoList.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" && event.key !== " ") {
        return;
      }
      const row = event.target.closest(".nested-session-row");
      if (!row || event.target !== row) {
        return;
      }
      event.preventDefault();
      callbacks.selectWorktree(row.dataset.worktreeId, row.dataset.sessionId);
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
        modals.openAddRepoModal();
        return;
      }

      if (action === "open-new-worktree") {
        event.stopPropagation();
        modals.openNewWorktreeModal(actionEl.dataset.repoId, actionEl.dataset.repoName || "");
        return;
      }

      if (action === "open-import-cli") {
        event.stopPropagation();
        modals.openImportCliModal(actionEl.dataset.worktreeId, actionEl.dataset.branch || "");
        return;
      }

      if (action === "toggle-archive-session") {
        event.stopPropagation();
        if (!actionEl.disabled) {
          callbacks.toggleArchiveSession(actionEl.dataset.sessionId);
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
        modals.requestCloseSession(actionEl.dataset.sessionId, actionEl);
        return;
      }

      if (action === "remove-repo") {
        event.stopPropagation();
        await modals.handleRemoveRepoAction(
          actionEl.dataset.repoId,
          actionEl.dataset.repoName || "",
          actionEl
        );
        return;
      }

      if (action === "delete-worktree") {
        event.stopPropagation();
        await modals.handleDeleteWorktreeAction(
          actionEl.dataset.worktreeId,
          actionEl.dataset.branch || "",
          actionEl
        );
        return;
      }

      if (action === "jump-session") {
        event.stopPropagation();
        await callbacks.selectWorktree(actionEl.dataset.worktreeId, actionEl.dataset.sessionId);
        return;
      }

      if (action === "select-worktree") {
        await callbacks.selectWorktree(actionEl.dataset.worktreeId);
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

  loadCollapseStore();

  return {
    expandPath,
    pruneCollapseState,
    renderHealth,
    renderOrcaCtlToggle,
    applySettings,
    renderArchivedFilterButton,
    renderRepos,
    focusInlineRenameInput,
    handleRenameKeydown,
    bindEvents,
  };
}
