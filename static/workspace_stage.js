import { api } from "./api.js";
import { renderAgentIcon, renderIcon, renderStatusGlyph } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import { isSessionUnread } from "./notifications.js";
import {
  LAYOUT_CAPACITY,
  defaultModeForAgent,
  dom,
  ensureItemVisible,
  findSessionById,
  getActiveContext,
  getActiveWorktreeItems,
  getActiveWorktreeSessions,
  getAllWorktrees,
  getArchiveButtonMeta,
  getDisplaySessionStatus,
  getPaneStatusLabel,
  getVisibleItems,
  isSessionVisibleByFilter,
  showToast,
  state,
} from "./store.js";
import { compactModelLabel, copyTextToClipboard } from "./ui_utils.js";

const IMPORT_SVG = renderIcon("icon-import", { size: 11 });
const FILE_TAB_SVG = renderIcon("icon-file", { size: 12, cls: "agent-svg" });

export function createWorkspaceStageController({
  terminalManager,
  chatManager,
  codeViewerManager,
  notifications,
  inspector,
  modals,
  sidebar,
  callbacks,
}) {
  let lastScrolledTabItemId = null;
  let visibleGridKey = "";
  let quickSendOpen = false;
  let quickSendPending = false;

  function resetVisibleGridKey() {
    visibleGridKey = "";
  }

  function fitVisibleTerminals() {
    const visibleTermIds = getVisibleItems()
      .filter((item) => item.kind === "terminal")
      .map((item) => item.id);
    terminalManager.fitVisible(visibleTermIds);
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

  function renderLayoutButtons() {
    for (const btn of document.querySelectorAll("[data-layout]")) {
      btn.classList.toggle("active", btn.dataset.layout === state.layoutMode);
    }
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
      lastScrolledTabItemId = null;
      syncSessionTabsScrollButtons();
      return;
    }

    const tabsHtml = items
      .map((item) => {
        const active = item.id === state.activeItemId ? " active" : "";
        const visible = visibleIds.has(item.id) ? " visible-in-grid" : "";

        if (item.kind === "file") {
          const pathLabel = item.path || item.title;
          return `
            <div
              class="session-tab session-tab-file${active}${visible}"
              data-action="select-item"
              data-item-id="${escapeHtml(item.id)}"
              data-testid="file-tab-${escapeHtml(item.path)}"
              title="${escapeHtml(pathLabel)}"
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
        const isUnreadDone = isSessionUnread(s);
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
    sidebar.focusInlineRenameInput();
    if (state.activeItemId !== lastScrolledTabItemId) {
      lastScrolledTabItemId = state.activeItemId;
      const activeTabEl = dom.sessionTabs.querySelector(".session-tab.active");
      if (activeTabEl && typeof activeTabEl.scrollIntoView === "function") {
        activeTabEl.scrollIntoView({ block: "nearest", inline: "nearest" });
      }
    }
    syncSessionTabsScrollButtons();
  }

  function updatePaneMetadataInPlace(visibleItems = getVisibleItems()) {
    for (const item of visibleItems) {
      const paneEl = dom.terminalGrid.querySelector(`[data-item-id="${CSS.escape(item.id)}"]`);
      if (!paneEl) {
        continue;
      }
      paneEl.classList.toggle("focused", item.id === state.activeItemId);
      if (item.kind === "file") {
        paneEl.dataset.testid = `file-pane-${item.path}`;
        const titleEl = paneEl.querySelector("[data-pane-title]");
        if (titleEl) {
          const label = item.path || item.title;
          titleEl.textContent = label;
          titleEl.title = label;
        }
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
      visibleGridKey = "";
      dom.terminalGrid.classList.add("hidden");
      dom.terminalEmpty.classList.remove("hidden");

      if (!ctx) {
        dom.emptyStateTitle.textContent = "Welcome to Orca Lite";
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

    if (nextGridKey === visibleGridKey) {
      updatePaneMetadataInPlace(visibleItems);
      return;
    }

    visibleGridKey = nextGridKey;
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
        const pathLabel = item.path || item.title;
        paneEl.dataset.testid = `file-pane-${item.path}`;
        paneEl.innerHTML = `
          <div class="pane-header">
            <div class="pane-title-group">
              ${FILE_TAB_SVG}
              <span class="pane-title mono" data-pane-title title="${escapeHtml(pathLabel)}">${escapeHtml(pathLabel)}</span>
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
    notifications.markVisibleSessionsRead({ rerender: false });
    notifications.renderNeedsYou();
    sidebar.renderRepos();
    renderSessionTabs();
    renderTerminalStage();
    inspector.renderIfFilesTab();
    if (focus) {
      focusItem(item.id);
    }
  }

  function normalizePosixAbsPath(rawPath) {
    const stack = [];
    for (const part of String(rawPath || "").split("/")) {
      if (!part || part === ".") {
        continue;
      }
      if (part === "..") {
        stack.pop();
      } else {
        stack.push(part);
      }
    }
    return `/${stack.join("/")}`;
  }

  function matchWorktreePath(entry, absPath) {
    if (!entry || !entry.worktree || !entry.worktree.path) {
      return null;
    }
    const wtRoot = normalizePosixAbsPath(String(entry.worktree.path));
    const roots = [wtRoot];
    if (wtRoot.startsWith("/private/")) {
      roots.push(wtRoot.slice("/private".length));
    } else if (wtRoot.startsWith("/")) {
      roots.push(`/private${wtRoot}`);
    }
    const normalized = normalizePosixAbsPath(absPath);
    for (const root of roots) {
      if (normalized === root) {
        return "";
      }
      const prefix = `${root}/`;
      if (normalized.startsWith(prefix)) {
        return normalized.slice(prefix.length);
      }
    }
    return null;
  }

  function formatFileTabTitle(scope, path, worktreeId) {
    if (scope === "external") {
      if (!path || path === "/") {
        return "/";
      }
      if (path === "~") {
        return "~";
      }
      const parts = path.split("/").filter(Boolean);
      return parts[parts.length - 1] || path;
    }
    if (!path) {
      const entry = getAllWorktrees().find((e) => e.worktree.id === worktreeId);
      return (entry && (entry.worktree.name || entry.worktree.branch || entry.repo.name)) || "/";
    }
    const parts = path.split("/").filter(Boolean);
    return parts[parts.length - 1] || path;
  }

  function openFileTab(worktreeId, relPath, { lineStart = null, lineEnd = null, scope = null } = {}) {
    const targetWtId = worktreeId || state.activeWorktreeId;
    if (!targetWtId || relPath === null || relPath === undefined) {
      return;
    }
    let rawPath = String(relPath).trim();
    if (!rawPath && scope !== "worktree") {
      return;
    }
    if (rawPath.toLowerCase().startsWith("file://")) {
      rawPath = rawPath.slice(7);
      try {
        rawPath = decodeURIComponent(rawPath);
      } catch {
        return;
      }
    }

    const isAbsoluteOrTilde =
      rawPath.startsWith("/") || rawPath.startsWith("~/") || rawPath === "~";
    if (rawPath.startsWith("/")) {
      rawPath = normalizePosixAbsPath(rawPath);
    }

    let matched = null;
    if (scope !== "external" && rawPath.startsWith("/")) {
      const candidates = getAllWorktrees()
        .slice()
        .sort((a, b) => {
          const lenDiff =
            String((b.worktree && b.worktree.path) || "").length -
            String((a.worktree && a.worktree.path) || "").length;
          if (lenDiff !== 0) {
            return lenDiff;
          }
          if (a.worktree && a.worktree.id === targetWtId) {
            return -1;
          }
          if (b.worktree && b.worktree.id === targetWtId) {
            return 1;
          }
          return 0;
        });
      for (const entry of candidates) {
        const matchedRel = matchWorktreePath(entry, rawPath);
        if (matchedRel !== null) {
          matched = { entry, relPath: matchedRel };
          break;
        }
      }
    }

    let resolvedScope = "worktree";
    let resolvedWtId = targetWtId;
    let resolvedPath = "";

    if (matched) {
      resolvedScope = "worktree";
      resolvedWtId = matched.entry.worktree.id;
      resolvedPath = matched.relPath;
    } else if (scope === "external" || isAbsoluteOrTilde) {
      resolvedScope = "external";
      resolvedWtId = targetWtId;
      if (rawPath.length > 1) {
        const stripped = rawPath.replace(/\/+$/, "");
        resolvedPath = stripped || (rawPath.startsWith("/") ? "/" : "~");
      } else {
        resolvedPath = rawPath;
      }
    } else {
      resolvedScope = "worktree";
      resolvedWtId = targetWtId;
      resolvedPath = rawPath.replace(/^(?:\.\/)+/, "").replace(/^\/+/, "").replace(/\/+$/, "");
      if (!resolvedPath && scope !== "worktree") {
        return;
      }
    }

    const list = state.openFilesByWorktree.get(resolvedWtId) || [];
    let existing = list.find(
      (f) =>
        (f.scope || "worktree") === resolvedScope &&
        (f.path === resolvedPath || (f.aliasPath && f.aliasPath === resolvedPath))
    );
    if (!existing) {
      const baseId =
        resolvedScope === "external"
          ? `extfile:${resolvedWtId}:${resolvedPath}`
          : `file:${resolvedWtId}:${resolvedPath}`;
      let fileId = baseId;
      let suffix = 1;
      while (list.some((f) => f.id === fileId)) {
        fileId = `${baseId}#${suffix}`;
        suffix += 1;
      }
      existing = {
        id: fileId,
        kind: "file",
        scope: resolvedScope,
        worktreeId: resolvedWtId,
        path: resolvedPath,
        aliasPath: resolvedScope === "external" && resolvedPath.startsWith("~") ? resolvedPath : null,
        title: formatFileTabTitle(resolvedScope, resolvedPath, resolvedWtId),
      };
      list.push(existing);
      state.openFilesByWorktree.set(resolvedWtId, list);
    }

    const switchedWorktree = state.activeWorktreeId !== resolvedWtId;
    if (switchedWorktree) {
      state.activeWorktreeId = resolvedWtId;
      const targetSessions = getActiveWorktreeSessions();
      if (!targetSessions.some((s) => s.id === state.activeSessionId)) {
        state.activeSessionId = targetSessions[0] ? targetSessions[0].id : null;
      }
      inspector.resetForWorktree(resolvedWtId);
    }
    state.activeItemId = existing.id;
    ensureItemVisible(existing.id, { companionId: state.activeSessionId });
    if (switchedWorktree) {
      notifications.markVisibleSessionsRead({ rerender: false });
      renderBreadcrumb();
    }
    notifications.renderNeedsYou();
    sidebar.renderRepos();
    renderSessionTabs();
    renderTerminalStage();
    if (switchedWorktree) {
      inspector.refreshData();
    }
    if (resolvedScope === "worktree" && resolvedPath) {
      inspector.revealFileInExplorer(resolvedWtId, resolvedPath);
    }
    if (lineStart) {
      codeViewerManager.selectLines(existing.id, lineStart, lineEnd || lineStart);
    }
  }

  function navigateFileTab(tabId, nextPath, { preserveAlias = false } = {}) {
    let updatedTab = null;
    for (const [wtId, list] of state.openFilesByWorktree.entries()) {
      const found = list.find((f) => f.id === tabId);
      if (found) {
        found.path = nextPath;
        if (!preserveAlias) {
          found.aliasPath = null;
        }
        found.title = formatFileTabTitle(found.scope || "worktree", nextPath, wtId);
        updatedTab = found;
        break;
      }
    }
    if (!updatedTab) {
      return;
    }
    renderSessionTabs();
    updatePaneMetadataInPlace();
    inspector.renderIfFilesTab();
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
    notifications.markVisibleSessionsRead({ rerender: false });
    notifications.renderNeedsYou();
    sidebar.renderRepos();
    renderSessionTabs();
    renderTerminalStage();
    inspector.renderIfFilesTab();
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
        notifications.markVisibleSessionsRead({ rerender: false });
        notifications.renderNeedsYou();
        sidebar.renderRepos();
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

  function bindEvents() {
    dom.launchCustomBtn.addEventListener("click", () => {
      modals.openCustomCmdModal();
    });

    dom.agentLauncher.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-agent]");
      if (btn) {
        callbacks.launchAgent(btn.dataset.agent, {
          mode: btn.dataset.mode || defaultModeForAgent(btn.dataset.agent),
        });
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
      notifications.markVisibleSessionsRead({ rerender: false });
      notifications.renderNeedsYou();
      sidebar.renderRepos();
      renderLayoutButtons();
      renderSessionTabs();
      renderTerminalStage();
    });

    dom.quickSendToggle.addEventListener("click", () => {
      quickSendOpen = !quickSendOpen;
      dom.quickSendBar.classList.toggle("hidden", !quickSendOpen);
      dom.quickSendToggle.classList.toggle("active", quickSendOpen);
      fitVisibleTerminals();
      if (quickSendOpen) {
        dom.quickSendInput.focus();
      }
    });

    dom.quickSendForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (quickSendPending) {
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
      quickSendPending = true;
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
        quickSendPending = false;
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
        modals.requestCloseSession(closeBtn.dataset.sessionId, closeBtn);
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
        callbacks.launchAgent("claude", { mode: "chat" });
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
        modals.openAddRepoModal();
      } else if (btn.dataset.action === "launch-agent") {
        callbacks.launchAgent(btn.dataset.agent, {
          mode: btn.dataset.mode || defaultModeForAgent(btn.dataset.agent),
        });
      } else if (btn.dataset.action === "open-import-cli") {
        modals.openImportCliModal(btn.dataset.worktreeId, btn.dataset.branch || "");
      }
    });

    dom.terminalGrid.addEventListener("click", (event) => {
      const archiveBtn = event.target.closest('[data-action="toggle-archive-session"]');
      if (archiveBtn) {
        event.stopPropagation();
        if (!archiveBtn.disabled) {
          callbacks.toggleArchiveSession(archiveBtn.dataset.sessionId);
        }
        return;
      }
      const closeBtn = event.target.closest('[data-action="close-session"]');
      if (closeBtn) {
        event.stopPropagation();
        modals.requestCloseSession(closeBtn.dataset.sessionId, closeBtn);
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
        callbacks.launchAgent(launchBtn.dataset.agent, {
          mode: launchBtn.dataset.mode || defaultModeForAgent(launchBtn.dataset.agent),
        });
      }
    });
  }

  return {
    resetVisibleGridKey,
    fitVisibleTerminals,
    focusItem,
    renderBreadcrumb,
    renderLayoutButtons,
    renderSessionTabs,
    updatePaneMetadataInPlace,
    updatePaneConnectionHint,
    renderTerminalStage,
    selectWorkspaceItem,
    openFileTab,
    navigateFileTab,
    closeFileTab,
    mentionInChat,
    bindEvents,
  };
}
