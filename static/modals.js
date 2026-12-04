import { api } from "./api.js";
import { STATUS_LABEL, renderAgentIcon } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import {
  defaultModeForAgent,
  dom,
  findSessionById,
  getActiveContext,
  getAllWorktrees,
  showToast,
  state,
} from "./store.js";
import { formatRelativeTime } from "./ui_utils.js";

const ALL_MODAL_IDS = [
  "add-repo-modal",
  "worktree-modal",
  "custom-cmd-modal",
  "import-cli-modal",
  "env-modal",
  "close-session-modal",
  "confirm-action-modal",
];

function captureReturnFocus(triggerEl = null) {
  const sourceEl =
    triggerEl instanceof HTMLElement
      ? triggerEl
      : document.activeElement instanceof HTMLElement
        ? document.activeElement
        : null;
  if (!sourceEl) {
    return null;
  }
  return {
    el: sourceEl,
    testId:
      sourceEl.dataset && typeof sourceEl.dataset.testid === "string"
        ? sourceEl.dataset.testid
        : "",
  };
}

function restoreReturnFocus(ret) {
  if (!ret) {
    return;
  }
  let target = ret.el && ret.el.isConnected ? ret.el : null;
  if (!target && ret.testId) {
    target = document.querySelector(`[data-testid="${CSS.escape(ret.testId)}"]`);
  }
  if (target && typeof target.focus === "function") {
    target.focus();
  }
}

export function trapFocus(event, focusables) {
  const enabled = focusables.filter((el) => el && !el.disabled);
  if (enabled.length === 0) {
    event.preventDefault();
    return;
  }
  const first = enabled[0];
  const last = enabled[enabled.length - 1];
  const current = document.activeElement;
  if (event.shiftKey) {
    if (current === first || !enabled.includes(current)) {
      event.preventDefault();
      last.focus();
    }
  } else if (current === last || !enabled.includes(current)) {
    event.preventDefault();
    first.focus();
  }
}

export function createModalsController({ callbacks }) {
  let pendingCloseSessionId = null;
  let closingSession = false;
  let closeSessionReturnFocus = null;
  let pendingConfirmAction = null;
  let confirmActionReturnFocus = null;
  let importWorktreeId = null;
  const removingRepoIds = new Set();
  const removingWorktreeIds = new Set();

  function openModal(modalId) {
    const el = document.getElementById(modalId);
    if (el) {
      el.classList.remove("hidden");
    }
  }

  function closeModal(modalId, { force = false, restoreFocus = false } = {}) {
    if (modalId === "close-session-modal" && closingSession && !force) {
      return;
    }
    const el = document.getElementById(modalId);
    if (el) {
      el.classList.add("hidden");
    }
    if (modalId === "close-session-modal") {
      pendingCloseSessionId = null;
      const ret = closeSessionReturnFocus;
      closeSessionReturnFocus = null;
      if (restoreFocus) {
        restoreReturnFocus(ret);
      }
    }
    if (modalId === "confirm-action-modal") {
      const pending = pendingConfirmAction;
      pendingConfirmAction = null;
      const ret = confirmActionReturnFocus;
      confirmActionReturnFocus = null;
      if (pending) {
        pending.resolve(false);
      }
      if (restoreFocus) {
        restoreReturnFocus(ret);
      }
    }
  }

  function closeAllModals({ force = false } = {}) {
    for (const id of ALL_MODAL_IDS) {
      closeModal(id, { force, restoreFocus: !force });
    }
  }

  function handleFocusTrap(event) {
    if (event.key !== "Tab") {
      return false;
    }
    if (!dom.confirmActionModal.classList.contains("hidden")) {
      trapFocus(event, [
        dom.confirmActionDismissBtn,
        dom.confirmActionCancelBtn,
        dom.confirmActionOkBtn,
      ]);
      return true;
    }
    if (!dom.closeSessionModal.classList.contains("hidden")) {
      trapFocus(event, [
        dom.closeSessionDismissBtn,
        dom.closeSessionCancelBtn,
        dom.closeSessionConfirmBtn,
      ]);
      return true;
    }
    return false;
  }

  function handleEscape(event) {
    if (event.key !== "Escape") {
      return false;
    }
    closeAllModals();
    return true;
  }

  function openAddRepoModal({ clearInput = false, focus = true } = {}) {
    if (clearInput) {
      dom.repoPathInput.value = "";
    }
    openModal("add-repo-modal");
    if (focus) {
      dom.repoPathInput.focus();
    }
  }

  function openNewWorktreeModal(repoId, repoName = "Repository") {
    dom.wtRepoIdInput.value = repoId;
    dom.worktreeModalTitle.textContent = "Create worktree";
    dom.wtRepoNameDisplay.textContent = repoName || "Repository";
    dom.wtBranchInput.value = "";
    dom.wtBaseInput.value = "HEAD";
    dom.wtAgentSelect.value = "";
    openModal("worktree-modal");
    dom.wtBranchInput.focus();
  }

  function openCustomCmdModal() {
    if (!getActiveContext()) {
      showToast("Add or select a repository worktree first.", "error");
      return;
    }
    dom.customCmdInput.value = "";
    dom.customTitleInput.value = "";
    openModal("custom-cmd-modal");
    dom.customCmdInput.focus();
  }

  async function openEnvModal() {
    let refreshedHealth = null;
    try {
      refreshedHealth = await api.getHealth({ refresh: true });
    } catch (err) {
      showToast(err.message || "Failed to refresh environment info", "error");
    }
    if (refreshedHealth) {
      state.health = refreshedHealth;
      if (state.health.settings) {
        callbacks.applySettings(state.health.settings);
      }
      callbacks.renderHealth();
    }
    renderEnvModal();
    openModal("env-modal");
  }

  function reconcilePendingCloseSession() {
    if (pendingCloseSessionId && !closingSession && !findSessionById(pendingCloseSessionId)) {
      closeModal("close-session-modal");
    }
  }

  async function openImportCliModal(worktreeId, branchLabel = "") {
    if (!worktreeId) {
      return;
    }
    importWorktreeId = worktreeId;
    dom.importCliSubtitle.textContent = branchLabel
      ? `Existing local Claude Code & Codex conversations for ${branchLabel}`
      : "Existing local Claude Code & Codex conversations for this worktree.";
    dom.importCliList.innerHTML = `<div class="inspector-empty">Scanning local ~/.claude and ~/.codex history...</div>`;
    openModal("import-cli-modal");

    try {
      const res = await api.listNativeSessions(worktreeId);
      const sessions = res.sessions || [];
      if (importWorktreeId !== worktreeId) {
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

  function requestCloseSession(sessionId, triggerEl = null) {
    if (!sessionId || closingSession) {
      return;
    }
    const session = findSessionById(sessionId);
    if (!session) {
      callbacks.refreshFleet().catch(() => {});
      return;
    }
    pendingCloseSessionId = session.id;
    closeSessionReturnFocus = captureReturnFocus(triggerEl);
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
        <p>Closing this session will <strong>permanently delete</strong> its chat history and uploaded attachments from Orca Lite. This action cannot be undone.</p>
        ${activeWarning}
        <p class="confirm-session-note">Files in your Git worktree and any native CLI transcript on disk are not deleted.</p>
      `;
    } else {
      dom.closeSessionWarning.innerHTML = `
        <p>Closing this session will <strong>terminate</strong> the running terminal process and permanently remove its session record and scrollback from Orca Lite.</p>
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

  async function closeSession(sessionId) {
    try {
      await api.deleteSession(sessionId, true);
      callbacks.disposeSession(sessionId);
      await callbacks.refreshFleet().catch(() => {});
      return true;
    } catch (err) {
      if (err && err.status === 404) {
        callbacks.disposeSession(sessionId);
        await callbacks.refreshFleet().catch(() => {});
        return true;
      }
      showToast(err.message, "error");
      return false;
    }
  }

  async function confirmCloseSession() {
    const sessionId = pendingCloseSessionId;
    if (!sessionId || closingSession) {
      return;
    }
    closingSession = true;
    dom.closeSessionConfirmBtn.disabled = true;
    dom.closeSessionConfirmBtn.textContent = "Deleting...";
    dom.closeSessionCancelBtn.disabled = true;
    dom.closeSessionDismissBtn.disabled = true;
    let shouldClose = false;
    try {
      shouldClose = await closeSession(sessionId);
    } finally {
      closingSession = false;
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
    if (pendingConfirmAction) {
      const prev = pendingConfirmAction;
      pendingConfirmAction = null;
      prev.resolve(false);
    }
    if (state.authLocked) {
      return Promise.resolve(false);
    }
    confirmActionReturnFocus = captureReturnFocus(triggerEl);
    dom.confirmActionTitle.textContent = title;
    const alertHtml = alert ? `<div class="confirm-session-alert">${escapeHtml(alert)}</div>` : "";
    const detailHtml = detail ? `<p class="confirm-session-note">${escapeHtml(detail)}</p>` : "";
    dom.confirmActionBody.innerHTML = `<p>${escapeHtml(message)}</p>${alertHtml}${detailHtml}`;
    dom.confirmActionCancelBtn.textContent = cancelLabel;
    dom.confirmActionOkBtn.textContent = confirmLabel;
    dom.confirmActionOkBtn.classList.toggle("btn-danger", Boolean(danger));
    dom.confirmActionOkBtn.classList.toggle("btn-primary", !danger);
    return new Promise((resolve) => {
      pendingConfirmAction = { resolve };
      openModal("confirm-action-modal");
      dom.confirmActionCancelBtn.focus();
    });
  }

  function resolveConfirmAction(confirmed) {
    const pending = pendingConfirmAction;
    pendingConfirmAction = null;
    const ret = confirmActionReturnFocus;
    confirmActionReturnFocus = null;
    dom.confirmActionModal.classList.add("hidden");
    if (pending) {
      pending.resolve(Boolean(confirmed));
    }
    restoreReturnFocus(ret);
  }

  async function handleRemoveRepoAction(repoId, fallbackName, triggerEl) {
    if (!repoId || removingRepoIds.has(repoId)) {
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

    removingRepoIds.add(repoId);
    try {
      const confirmed = await requestConfirmAction({
        title: `Unregister "${repoName}"?`,
        message:
          totalSessions > 0
            ? `Unregistering this repository will stop and permanently delete ${totalSessions} Orca Lite ${sessionWord} (including chat history and attachments) across ${repoWorktrees.length} ${wtWord}.`
            : `Unregister "${repoName}" from Orca Lite?`,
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
      await callbacks.refreshFleet({ reloadInspector: true });
      showToast(`Unregistered ${repoName}`, "info");
    } catch (err) {
      if (err && err.status === 404) {
        await callbacks.refreshFleet({ reloadInspector: true }).catch(() => {});
        return;
      }
      showToast(err.message || "Failed to unregister repository", "error");
    } finally {
      removingRepoIds.delete(repoId);
    }
  }

  async function handleDeleteWorktreeAction(wtId, fallbackBranch, triggerEl) {
    if (!wtId || removingWorktreeIds.has(wtId)) {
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

    removingWorktreeIds.add(wtId);
    try {
      const confirmed = await requestConfirmAction({
        title: `Remove worktree "${branch}"?`,
        message:
          totalSessions > 0
            ? `Removing this worktree will delete its directory on disk and permanently terminate and delete ${totalSessions} attached ${sessionWord} (including chat history and attachments) from Orca Lite.`
            : "Removing this worktree will delete its directory on disk from Orca Lite.",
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
      await callbacks.refreshFleet({ reloadInspector: true });
      showToast(`Removed worktree ${branch}`, "info");
    } catch (err) {
      if (err && err.status === 404) {
        await callbacks.refreshFleet({ reloadInspector: true }).catch(() => {});
        return;
      }
      showToast(err.message || "Failed to remove worktree", "error");
    } finally {
      removingWorktreeIds.delete(wtId);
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

  function bindModalEvents() {
    dom.authForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const token = dom.authTokenInput.value.trim();
      if (!token) {
        return;
      }
      try {
        await api.login(token);
        callbacks.unlockAuth();
        await callbacks.bootstrapApp();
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
        await callbacks.refreshFleet();
        const firstWt = res.repo && res.repo.worktrees && res.repo.worktrees[0];
        if (firstWt) {
          await callbacks.selectWorktree(firstWt.id);
        } else {
          await callbacks.refreshInspectorData();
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
        await callbacks.refreshFleet();
        if (res.worktree && res.worktree.id) {
          await callbacks.selectWorktree(res.worktree.id);
          if (selectedAgent) {
            await callbacks.launchAgent(selectedAgent, {
              mode: defaultModeForAgent(selectedAgent),
            });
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
      await callbacks.launchAgent("custom", {
        mode: "terminal",
        command,
        title: title || command.split(/\s+/)[0],
      });
    });

    dom.importCliList.addEventListener("click", async (event) => {
      const btn = event.target.closest('[data-action="import-native-session"]');
      if (!btn || !importWorktreeId) {
        return;
      }
      const wtId = importWorktreeId;
      btn.disabled = true;
      try {
        const res = await api.importNativeSession(wtId, {
          agent_type: btn.dataset.agentType,
          provider_session_id: btn.dataset.providerSessionId,
          title: btn.dataset.title || undefined,
        });
        closeModal("import-cli-modal");
        await callbacks.refreshFleet();
        if (res.session && res.session.id) {
          await callbacks.selectWorktree(wtId, res.session.id);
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

  return {
    openModal,
    closeAllModals,
    openAddRepoModal,
    openNewWorktreeModal,
    openCustomCmdModal,
    openEnvModal,
    openImportCliModal,
    requestCloseSession,
    handleRemoveRepoAction,
    handleDeleteWorktreeAction,
    renderEnvModal,
    handleFocusTrap,
    handleEscape,
    bindModalEvents,
    reconcilePendingCloseSession,
  };
}
