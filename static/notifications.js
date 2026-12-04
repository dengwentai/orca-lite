import { renderAgentIcon } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import { dom, findSessionById, getAllSessions, getVisibleItems, state } from "./store.js";
import { readBoolPref, readJsonStorage, writeBoolPref, writeJsonStorage } from "./ui_utils.js";

const UNREAD_STORAGE_KEY = "orca_lite_unread_v1";
const WORKING_STRIP_EXPANDED_STORAGE_KEY = "orca_lite_working_strip_expanded_v1";
const BASE_DOCUMENT_TITLE = "Orca Lite — Offline Agentic IDE";

const unreadDoneBySession = new Map();

export function isSessionUnread(session) {
  return Boolean(
    session &&
      !session.archived &&
      session.mode === "chat" &&
      unreadDoneBySession.has(session.id) &&
      session.status !== "needs_input"
  );
}

export function createNotificationsController({ callbacks }) {
  const lastReadBySession = new Map();
  let unreadPopoverOpen = false;
  let workingStripExpanded = readBoolPref(WORKING_STRIP_EXPANDED_STORAGE_KEY, false);

  function loadUnreadStore() {
    const parsed = readJsonStorage(UNREAD_STORAGE_KEY);
    if (!parsed) {
      return;
    }
    if (parsed.unread && typeof parsed.unread === "object") {
      for (const [sid, ts] of Object.entries(parsed.unread)) {
        if (sid && Number.isFinite(Number(ts))) {
          unreadDoneBySession.set(sid, Number(ts));
        }
      }
    }
    if (parsed.lastRead && typeof parsed.lastRead === "object") {
      for (const [sid, ts] of Object.entries(parsed.lastRead)) {
        if (sid && Number.isFinite(Number(ts))) {
          lastReadBySession.set(sid, Number(ts));
        }
      }
    }
  }

  function saveUnreadStore() {
    writeJsonStorage(UNREAD_STORAGE_KEY, {
      unread: Object.fromEntries(unreadDoneBySession.entries()),
      lastRead: Object.fromEntries(lastReadBySession.entries()),
    });
  }

  function hasUnreadDone(sessionId) {
    return unreadDoneBySession.has(sessionId);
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
    const hadUnread = unreadDoneBySession.delete(sessionId);
    const prevRead = lastReadBySession.get(sessionId) || 0;
    const nextRead = Math.max(prevRead, timestamp, getSessionUpdatedMs(target));
    const readChanged = nextRead !== prevRead;
    if (readChanged) {
      lastReadBySession.set(sessionId, nextRead);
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
      const hadUnread = unreadDoneBySession.delete(item.id);
      const prevRead = lastReadBySession.get(item.id) || 0;
      const nextRead = Math.max(prevRead, now, getSessionUpdatedMs(item.session));
      if (hadUnread) {
        clearedAny = true;
        dirty = true;
      }
      if (nextRead > prevRead) {
        lastReadBySession.set(item.id, nextRead);
        dirty = true;
      }
    }
    if (dirty) {
      saveUnreadStore();
    }
    if (clearedAny && rerender) {
      renderNeedsYou();
      callbacks.renderSidebarRepos();
      callbacks.renderSessionTabs();
    }
    return clearedAny;
  }

  function markAllUnreadRead() {
    const now = Date.now();
    unreadDoneBySession.clear();
    for (const { session } of getAllSessions()) {
      if (session.mode === "chat") {
        const prevRead = lastReadBySession.get(session.id) || 0;
        lastReadBySession.set(session.id, Math.max(prevRead, now, getSessionUpdatedMs(session)));
      }
    }
    unreadPopoverOpen = false;
    saveUnreadStore();
    renderNeedsYou();
    callbacks.renderSidebarRepos();
    callbacks.renderSessionTabs();
  }

  function handleChatCompletionTransition(session, prevStatus, nextStatus) {
    if (!session || session.mode !== "chat" || session.archived) {
      return;
    }
    if (nextStatus === "running") {
      if (unreadDoneBySession.delete(session.id)) {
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
    unreadDoneBySession.set(session.id, Date.now());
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
        if (unreadDoneBySession.delete(session.id)) {
          dirty = true;
        }
        const prevRead = lastReadBySession.get(session.id) || 0;
        const updatedMs = getSessionUpdatedMs(session);
        const nextRead = Math.max(prevRead, now, updatedMs);
        if (nextRead > prevRead) {
          lastReadBySession.set(session.id, nextRead);
          dirty = true;
        }
        continue;
      }
      const updatedMs = getSessionUpdatedMs(session);
      if (prevStatusById && prevStatusById.has(session.id)) {
        handleChatCompletionTransition(session, prevStatusById.get(session.id), session.status);
      } else if (!lastReadBySession.has(session.id)) {
        lastReadBySession.set(session.id, Math.max(now, updatedMs));
        dirty = true;
      } else if (
        session.status === "idle" &&
        updatedMs > lastReadBySession.get(session.id) + 1500 &&
        !isSessionVisibleOnScreen(session.id)
      ) {
        if (!unreadDoneBySession.has(session.id)) {
          unreadDoneBySession.set(session.id, updatedMs);
          dirty = true;
        }
      }
      if (session.status === "running" && unreadDoneBySession.delete(session.id)) {
        dirty = true;
      }
    }

    for (const sid of Array.from(unreadDoneBySession.keys())) {
      if (!validChatIds.has(sid)) {
        unreadDoneBySession.delete(sid);
        dirty = true;
      }
    }
    for (const sid of Array.from(lastReadBySession.keys())) {
      if (!validChatIds.has(sid)) {
        lastReadBySession.delete(sid);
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
      .filter(({ session }) => isSessionUnread(session))
      .sort(
        (a, b) =>
          (unreadDoneBySession.get(b.session.id) || 0) -
          (unreadDoneBySession.get(a.session.id) || 0)
      );
  }

  function closeUnreadPopover() {
    if (!unreadPopoverOpen) {
      return;
    }
    unreadPopoverOpen = false;
    dom.workspaceUnreadPopover.classList.add("hidden");
    dom.workspaceUnreadPill.setAttribute("aria-expanded", "false");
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
      .filter(
        ({ session }) =>
          session.mode === "chat" && !session.archived && session.status === "running"
      )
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
      dom.needsYouList.innerHTML = needing
        .map((entry) => renderNotificationItemHtml(entry, "needs_you"))
        .join("");
    }

    dom.unreadDoneCount.textContent = String(unreadDone.length);
    if (unreadDone.length === 0) {
      dom.unreadDoneStrip.classList.add("hidden");
      dom.unreadDoneList.innerHTML = "";
    } else {
      dom.unreadDoneStrip.classList.remove("hidden");
      dom.unreadDoneList.innerHTML = unreadDone
        .map((entry) => renderNotificationItemHtml(entry, "done"))
        .join("");
    }

    dom.workingCount.textContent = String(working.length);
    if (working.length === 0) {
      dom.workingStrip.classList.add("hidden");
      dom.workingList.classList.add("hidden");
      dom.workingList.innerHTML = "";
    } else {
      const expanded = Boolean(workingStripExpanded);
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
      unreadPopoverOpen = false;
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
    dom.workspaceUnreadPill.setAttribute("aria-expanded", unreadPopoverOpen ? "true" : "false");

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
    dom.workspaceUnreadPopover.classList.toggle("hidden", !unreadPopoverOpen);
  }

  function bindEvents() {
    dom.needsYouList.addEventListener("click", (event) => {
      const btn = event.target.closest('[data-action="jump-session"]');
      if (!btn) {
        return;
      }
      callbacks.selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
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
        callbacks.selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
      }
    });

    dom.workingStrip.addEventListener("click", (event) => {
      const toggleBtn = event.target.closest('[data-action="toggle-working-strip"]');
      if (toggleBtn) {
        workingStripExpanded = !workingStripExpanded;
        writeBoolPref(WORKING_STRIP_EXPANDED_STORAGE_KEY, workingStripExpanded);
        renderNeedsYou();
        return;
      }
      const btn = event.target.closest('[data-action="jump-session"]');
      if (btn) {
        callbacks.selectWorktree(btn.dataset.worktreeId, btn.dataset.sessionId);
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
        callbacks.selectWorktree(jumpBtn.dataset.worktreeId, jumpBtn.dataset.sessionId);
        return;
      }
      const toggleBtn = event.target.closest('[data-action="toggle-unread-popover"]');
      if (toggleBtn) {
        event.stopPropagation();
        unreadPopoverOpen = !unreadPopoverOpen;
        dom.workspaceUnreadPopover.classList.toggle("hidden", !unreadPopoverOpen);
        dom.workspaceUnreadPill.setAttribute("aria-expanded", unreadPopoverOpen ? "true" : "false");
      }
    });

    document.addEventListener("mousedown", (event) => {
      if (unreadPopoverOpen && !dom.workspaceUnreadWrap.contains(event.target)) {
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
  }

  loadUnreadStore();

  return {
    loadUnreadStore,
    hasUnreadDone,
    markSessionRead,
    markVisibleSessionsRead,
    markAllUnreadRead,
    handleChatCompletionTransition,
    syncUnreadWithFleet,
    closeUnreadPopover,
    renderNeedsYou,
    bindEvents,
  };
}
