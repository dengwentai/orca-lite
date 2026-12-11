import { api, buildWsUrl } from "./api.js";
import { createAsideController } from "./chat_aside.js";
import { renderTodoDockHtml } from "./chat_cards.js";
import { ChatComposerController, PERMISSION_OPTIONS } from "./chat_composer.js";
import { closeActiveImageLightbox, openImageLightbox } from "./chat_media.js";
import { ChatTimelineController } from "./chat_timeline.js";
import { renderIcon } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import { copyTextToClipboard, createManagedWebSocket, getDocumentTheme } from "./ui_utils.js";

const SEND_ARROW_SVG = renderIcon("icon-send", { size: 14 });
const SHIELD_SVG = renderIcon("icon-shield", { size: 12, cls: "perm-shield-svg" });
const IMAGE_ICON_SVG = renderIcon("icon-image", { size: 14 });

function normalizeContextUsage(raw) {
  if (!raw || typeof raw !== "object") {
    return null;
  }
  const windowTokens = Number(raw.window_tokens ?? raw.context_window ?? 0);
  const usedTokens = Number(raw.used_tokens ?? raw.total_tokens ?? raw.input_tokens ?? 0);
  if (!Number.isFinite(windowTokens) || windowTokens <= 0) {
    return null;
  }
  const safeUsed = Number.isFinite(usedTokens) && usedTokens >= 0 ? usedTokens : 0;
  const rawPct =
    raw.percent !== undefined && raw.percent !== null && Number.isFinite(Number(raw.percent))
      ? Number(raw.percent)
      : (safeUsed / windowTokens) * 100;
  return { usedTokens: safeUsed, windowTokens, pct: Math.max(0, Math.min(100, Math.round(rawPct))) };
}

function formatTokenCount(n) {
  const num = Number(n || 0);
  return Number.isFinite(num) ? Math.round(num).toLocaleString("en-US") : "0";
}

function buildChatShellHtml() {
  const permOptionsHtml = PERMISSION_OPTIONS.map(
    (opt) =>
      `<button type="button" role="menuitemradio" class="chat-perm-option" data-action="pick-permission" data-perm-value="${escapeHtml(opt.value)}" aria-checked="false">
        <span class="chat-perm-option-main">
          <span class="chat-perm-option-title"><span class="chat-perm-option-dot" aria-hidden="true"></span><span>${escapeHtml(opt.label)}</span></span>
          <span class="chat-perm-option-desc">${escapeHtml(opt.description)}</span>
        </span>
        <span class="chat-perm-option-check" aria-hidden="true">✓</span>
      </button>`
  ).join("");

  return `
    <div class="chat-lineage-bar hidden" data-role="parent-bar" data-testid="chat-lineage-bar"></div>
    <div class="chat-body">
      <nav class="chat-turn-rail hidden" data-role="turn-rail" data-testid="chat-turn-rail" aria-label="Conversation turns">
        <div class="chat-turn-rail-inner">
          <div class="chat-turn-ticks" data-role="turn-ticks"></div>
          <div class="chat-turn-popover" data-role="turn-popover" data-testid="chat-turn-popover"></div>
        </div>
      </nav>
      <div class="chat-timeline" data-role="timeline" data-testid="chat-timeline"></div>
    </div>
    <div class="chat-composer-dock">
      <div class="chat-mention-menu hidden" data-role="mention-menu" data-testid="chat-mention-menu"></div>
      <div class="chat-slash-menu hidden" data-role="slash-menu" data-testid="chat-slash-menu"></div>
      <div class="chat-todo-dock-slot hidden" data-role="todo-dock"></div>
      <div class="chat-queue-dock-slot hidden" data-role="queue-dock" data-testid="chat-queue-dock"></div>
      <div class="chat-composer-card" data-role="composer-card">
        <div class="chat-attachment-strip hidden" data-role="attachment-strip" data-testid="chat-attachment-strip"></div>
        <textarea class="chat-composer-input" rows="1" placeholder="Ask anything, @ to mention files, / for commands..." data-testid="chat-composer-input"></textarea>
        <div class="chat-composer-toolbar">
          <div class="chat-toolbar-left">
            <button type="button" class="chat-tool-btn" data-action="trigger-mention" title="Mention file (@)" aria-label="Mention file">+</button>
            <button type="button" class="chat-tool-btn chat-slash-trigger-btn mono" data-action="trigger-slash" data-testid="chat-slash-btn" title="Available commands (/)" aria-label="Available commands">/</button>
            <button type="button" class="chat-tool-btn" data-action="attach-image" data-testid="chat-attach-image-btn" title="Attach image (PNG, JPEG, WEBP, GIF)" aria-label="Attach image">${IMAGE_ICON_SVG}</button>
            <input type="file" class="hidden" data-role="attachment-input" data-testid="chat-attachment-input" accept="image/png,image/jpeg,image/webp,image/gif" multiple />
            <div class="chat-perm-picker" data-role="permission-picker">
              <div class="chat-perm-menu hidden" role="menu" aria-label="Permission mode" data-role="permission-menu" data-testid="chat-permission-menu">${permOptionsHtml}</div>
              <button type="button" class="chat-perm-wrap" data-action="toggle-permission-menu" data-testid="chat-permission-select" data-perm="full" aria-haspopup="menu" aria-expanded="false" aria-label="Permission mode" title="Permission mode">${SHIELD_SVG}<span class="chat-perm-label" data-role="permission-label">Full Access</span><span class="chat-perm-caret" aria-hidden="true">▾</span></button>
            </div>
          </div>
          <div class="chat-toolbar-right">
            <span class="chat-context-pill hidden" data-role="context-usage" data-testid="chat-context-usage"></span>
            <div class="chat-model-picker">
              <div class="chat-model-menu hidden" data-role="model-menu" data-testid="chat-model-menu"></div>
              <button type="button" class="chat-model-btn" data-action="toggle-model-menu" data-testid="chat-model-btn" title="Switch model"><span class="chat-model-label" data-role="model-label">Default</span><span class="chat-model-caret" aria-hidden="true">▾</span></button>
            </div>
            <button type="button" class="chat-steer-btn hidden" data-action="steer" data-role="steer-btn" data-testid="chat-steer-btn" title="Steer mid-turn (Ctrl+Enter / ⌘+Enter)">Steer</button>
            <button type="button" class="chat-queue-btn hidden" data-action="queue" data-role="queue-btn" data-testid="chat-queue-btn" title="Queue next message (Enter)">Queue</button>
            <button type="button" class="chat-submit-btn" data-role="submit-btn" data-testid="chat-send-btn" title="Send message (Enter)" aria-label="Send message">${SEND_ARROW_SVG}</button>
          </div>
        </div>
      </div>
    </div>
  `;
}

class ChatPane {
  constructor(session, callbacks = {}) {
    this.sessionId = session.id;
    this.session = { ...session };
    this.callbacks = callbacks;
    this.messages = [];
    this.contextUsage = null;
    this.activity = typeof session.activity === "string" ? session.activity.trim() : "";
    this.todos = [];
    this.todosExplanation = "";
    this.todoDockExpanded = false;
    this.queue = { items: [], paused: false };
    this.connectionState = "connecting";
    this.theme = getDocumentTheme();
    this.disposed = false;

    this.hostEl = document.createElement("div");
    this.hostEl.className = "chat-pane-root";
    this.hostEl.dataset.sessionId = this.sessionId;
    this.hostEl.innerHTML = buildChatShellHtml();
    this.todoDockSlotEl = this.hostEl.querySelector('[data-role="todo-dock"]');
    this.queueDockSlotEl = this.hostEl.querySelector('[data-role="queue-dock"]');
    this.contextUsageEl = this.hostEl.querySelector('[data-role="context-usage"]');

    this.timeline = new ChatTimelineController({
      hostEl: this.hostEl,
      sessionId: this.sessionId,
      getSession: () => this.session,
      getMessages: () => this.messages,
      getActivity: () => this.activity,
      getTheme: () => this.theme || getDocumentTheme(),
      isTurnActive: () => this.isTurnActive(),
      isBusy: () => this.isBusy(),
      isDisposed: () => this.disposed,
      getSessionById: callbacks.getSessionById || null,
      renderMessageAsidesHtml: (msgId) => this.aside?.renderForMessage(msgId) || "",
      onAfterRenderTimeline: () => this.aside?.syncLayout(),
      onSessionForked: callbacks.onSessionForked || null,
      onRewindApplied: (res, opts) => this.handleRewindApplied(res, opts),
      onSyncControls: () => this.composer.syncControls(),
      onToast: callbacks.onToast || null,
    });

    this.aside = createAsideController({
      hostEl: this.hostEl,
      timelineEl: this.timeline.timelineEl,
      getSession: () => this.session,
      getMessages: () => this.messages,
      isTurnActive: () => this.isTurnActive(),
      onRenderTimeline: (opts) => this.timeline.renderTimeline(opts),
      onToast: callbacks.onToast || null,
      onRenderMermaid: (el) => this.timeline.media.renderMermaidBlocks(el),
    });

    this.composer = new ChatComposerController({
      hostEl: this.hostEl,
      sessionId: this.sessionId,
      getSession: () => this.session,
      isTurnActive: () => this.isTurnActive(),
      isBusy: () => this.isBusy(),
      isMutating: () => this.timeline.isMutating(),
      isRewinding: () => this.timeline.rewinding,
      isForking: () => this.timeline.forking,
      isDisposed: () => this.disposed,
      getAvailableModels: callbacks.getAvailableModels || null,
      onPinToBottom: () => {
        this.timeline.pinnedToBottom = true;
      },
      onSessionUpdated: callbacks.onSessionUpdated || null,
      onToast: callbacks.onToast || null,
    });

    this.wsClient = createManagedWebSocket({
      buildUrl: () => buildWsUrl(`/ws/chat/${encodeURIComponent(this.sessionId)}`),
      sessionId: this.sessionId,
      isDisposed: () => this.disposed,
      onMessage: (msg) => this.handleWsEvent(msg),
      onStateChange: (nextState) => this.setConnectionState(nextState),
      onUnauthorized: callbacks.onAuthExpired,
      onGone: callbacks.onSessionMissing,
      onClose: (event) => !(this.session.status === "exited" && event.code === 1000),
    });

    this.boundOutsideClick = (event) => {
      this.composer.handleOutsideClick(event.target);
      if (this.timeline.armedRewindId && !this.hostEl.contains(event.target)) {
        this.timeline.clearArmedRewind({ rerender: true });
      }
    };
    this.boundDocumentKeyDown = (event) => {
      this.composer.handleDocumentKeyDown(event);
      if (event.key === "Escape" && this.timeline.armedRewindId) {
        this.timeline.clearArmedRewind({ rerender: true });
      }
    };
    document.addEventListener("mousedown", this.boundOutsideClick);
    document.addEventListener("keydown", this.boundDocumentKeyDown);

    this.timeline.renderParentBreadcrumb();
    this.composer.syncControls();
    this.renderContextUsage();
    this.renderTodoDock();
    this.renderQueueDock();
    this.bindEvents();
    this.timeline.renderTimeline();
    this.wsClient.connect();
  }

  isTurnActive() {
    return this.session.status === "running" || this.session.status === "needs_input";
  }

  isBusy() {
    return this.isTurnActive() || this.timeline.isMutating();
  }

  mount(container) {
    if (this.disposed || !container) {
      return;
    }
    if (this.hostEl.parentElement !== container) {
      container.replaceChildren(this.hostEl);
    }
    this.timeline.onMount();
  }

  updateSession(nextSession) {
    if (!nextSession) {
      return;
    }
    const prevStatus = this.session.status;
    this.session = { ...this.session, ...nextSession };
    if (this.session.status === "idle" || this.session.status === "exited") {
      this.activity = "";
      if (this.timeline.pendingApprovals.size > 0) {
        this.timeline.clearPendingApprovals();
      }
    } else if (typeof nextSession.activity === "string") {
      this.activity = nextSession.activity.trim();
    }
    if (this.isTurnActive() || this.session.status === "exited") {
      this.aside.hideTrigger();
    }
    if (this.isTurnActive()) {
      this.timeline.clearArmedRewind();
    }
    this.timeline.renderParentBreadcrumb();
    this.composer.syncControls();
    if (prevStatus !== this.session.status) {
      this.renderQueueDock();
      this.timeline.renderTimeline();
    } else {
      this.timeline.patchWorkingActivityInPlace();
    }
  }

  handleRewindApplied(res, { restoreDraftText = null } = {}) {
    if (restoreDraftText !== null) {
      this.composer.setDraftText(restoreDraftText, { focus: true });
      return null;
    }
    if (!res) return null;
    this.activity = "";
    if (res.session) {
      this.session = { ...this.session, ...res.session };
      this.callbacks.onSessionUpdated?.(this.session);
    }
    if (Array.isArray(res.messages)) this.messages = res.messages.map((m) => ({ ...m }));
    if (Array.isArray(res.asides)) {
      this.aside.setSnapshotAsides(res.asides);
    }
    if (res.todos !== undefined) {
      this.todos = Array.isArray(res.todos) ? res.todos : [];
      this.todosExplanation = "";
      this.renderTodoDock();
    }
    if (res.context_usage !== undefined) {
      this.contextUsage = normalizeContextUsage(res.context_usage);
      this.renderContextUsage();
    }
    return res.rewound_text != null ? String(res.rewound_text) : null;
  }

  renderContextUsage() {
    if (!this.contextUsageEl) {
      return;
    }
    const cu = this.contextUsage;
    if (!cu || cu.windowTokens <= 0) {
      this.contextUsageEl.classList.add("hidden");
      this.contextUsageEl.classList.remove("is-warn", "is-danger");
      this.contextUsageEl.textContent = "";
      this.contextUsageEl.removeAttribute("title");
      return;
    }
    this.contextUsageEl.classList.remove("hidden");
    this.contextUsageEl.classList.toggle("is-danger", cu.pct >= 90);
    this.contextUsageEl.classList.toggle("is-warn", cu.pct >= 75 && cu.pct < 90);
    this.contextUsageEl.textContent = `${cu.pct}%`;
    this.contextUsageEl.title = `Context: ${formatTokenCount(cu.usedTokens)} / ${formatTokenCount(cu.windowTokens)} tokens (${cu.pct}%)`;
  }

  renderTodoDock() {
    if (!this.todoDockSlotEl) {
      return;
    }
    if (!Array.isArray(this.todos) || this.todos.length === 0) {
      this.todoDockSlotEl.classList.add("hidden");
      this.todoDockSlotEl.innerHTML = "";
      return;
    }
    this.todoDockSlotEl.classList.remove("hidden");
    this.todoDockSlotEl.innerHTML = renderTodoDockHtml(
      this.todos,
      this.todoDockExpanded,
      this.todosExplanation
    );
  }

  renderQueueDock() {
    if (!this.queueDockSlotEl) {
      return;
    }
    const items = Array.isArray(this.queue?.items) ? this.queue.items : [];
    const paused = Boolean(this.queue?.paused);
    if (items.length === 0) {
      this.queueDockSlotEl.classList.add("hidden");
      this.queueDockSlotEl.innerHTML = "";
      return;
    }
    const isRunning = this.session.status === "running";
    const pausedHtml = paused
      ? `<span class="chat-queue-paused">Paused</span><button type="button" class="btn btn-primary btn-xs" data-action="resume-queue" data-testid="queue-resume-btn">Send next</button>`
      : "";
    const rowsHtml = items
      .map((item, idx) => {
        const raw = String(item.text || "").replace(/\s+/g, " ").trim() || "(Attachment)";
        const preview = raw.length > 96 ? `${raw.slice(0, 95)}…` : raw;
        const steerBtn = isRunning
          ? `<button type="button" class="btn btn-ghost btn-xs" data-action="steer-queued" data-queue-id="${escapeHtml(item.id)}" data-testid="queue-steer-${escapeHtml(item.id)}" title="Steer mid-turn now">Steer</button>`
          : "";
        return `
          <div class="chat-queue-item" data-testid="queue-item-${escapeHtml(item.id)}">
            <span class="chat-queue-idx">${idx + 1}.</span>
            <span class="chat-queue-item-text" title="${escapeHtml(item.text || "")}">${escapeHtml(preview)}</span>
            <span class="chat-queue-item-actions">
              ${steerBtn}
              <button type="button" class="btn btn-ghost btn-xs" data-action="edit-queued" data-queue-id="${escapeHtml(item.id)}" data-testid="queue-edit-${escapeHtml(item.id)}" title="Move back to input">Edit</button>
              <button type="button" class="icon-btn icon-btn-xs" data-action="remove-queued" data-queue-id="${escapeHtml(item.id)}" data-testid="queue-remove-${escapeHtml(item.id)}" title="Cancel queued message">&times;</button>
            </span>
          </div>
        `;
      })
      .join("");
    this.queueDockSlotEl.classList.remove("hidden");
    this.queueDockSlotEl.innerHTML = `
      <div class="chat-queue-dock">
        <div class="chat-queue-head">
          <span class="chat-queue-title">Queued (${items.length})</span>
          <span class="chat-queue-head-actions">${pausedHtml}<button type="button" class="btn btn-ghost btn-xs" data-action="clear-queue" data-testid="queue-clear-btn">Clear</button></span>
        </div>
        <div class="chat-queue-list">${rowsHtml}</div>
      </div>
    `;
  }

  async interruptTurn() {
    if (this.wsClient.sendJson({ type: "interrupt" })) {
      return;
    }
    try {
      await api.interruptSession(this.sessionId);
    } catch (err) {
      this.callbacks.onToast?.(err.message, "error");
    }
  }

  async runQueueAction(actionFn, fallbackError) {
    try {
      const res = await actionFn();
      if (res && res.queue) {
        this.queue = res.queue;
        this.renderQueueDock();
      }
      return true;
    } catch (err) {
      this.callbacks.onToast?.(err.message || fallbackError, "error");
      return false;
    }
  }

  async handleActionClick(el, event, { shouldDisarmRewind, onRewindDisarmed }) {
    const action = el.dataset.action;
    switch (action) {
      case "toggle-mermaid-source":
        this.timeline.media.toggleMermaidSource(el);
        return;
      case "copy-code": {
        const block = el.closest(".md-code-block, .md-mermaid-block");
        const codeEl = block?.querySelector("code");
        const textToCopy =
          block && block.dataset.mermaidSource !== undefined
            ? block.dataset.mermaidSource
            : codeEl
              ? codeEl.textContent || ""
              : null;
        if (textToCopy !== null) {
          copyTextToClipboard(textToCopy).then(() => {
            el.textContent = "Copied";
            window.setTimeout(() => {
              el.textContent = "Copy";
            }, 1400);
          });
        }
        return;
      }
      case "rewind-message":
        if (!el.disabled) {
          this.timeline.handleRewindClick(el.dataset.messageId);
        }
        return;
      case "fork-turn":
        if (el.dataset.turnMessageId && !el.disabled) {
          this.timeline.forkFromTurn(el.dataset.turnMessageId);
        }
        return;
      case "open-parent-session":
      case "open-sender-session":
      case "open-dispatched-session": {
        event.stopPropagation();
        const targetId =
          el.dataset.sessionId || (action === "open-parent-session" ? this.session.parent_session_id : "");
        if (targetId) {
          this.callbacks.onOpenSession?.(targetId);
        }
        return;
      }
      case "open-file": {
        event.stopPropagation();
        const lineStart = el.dataset.lineStart ? Number(el.dataset.lineStart) : null;
        const lineEnd = el.dataset.lineEnd ? Number(el.dataset.lineEnd) : lineStart;
        if (el.dataset.path) {
          this.callbacks.onOpenFile?.(this.session.worktree_id, el.dataset.path, { lineStart, lineEnd });
        }
        return;
      }
      case "toggle-turn-steps":
        if (el.dataset.foldId) {
          this.timeline.toggleTurnStepsLocal(el.dataset.foldId, el);
        }
        return;
      case "toggle-collapse":
        if (el.dataset.collapseId) {
          this.timeline.toggleCardCollapseLocal(el.dataset.collapseId, el);
        }
        return;
      case "toggle-todo-dock":
        this.todoDockExpanded = !this.todoDockExpanded;
        this.renderTodoDock();
        return;
      case "resume-queue":
        await this.runQueueAction(() => api.resumeSessionQueue(this.sessionId), "Failed to resume queue");
        return;
      case "clear-queue":
        await this.runQueueAction(() => api.removeQueuedMessage(this.sessionId, "*"), "Failed to clear queue");
        return;
      case "remove-queued": {
        const qid = el.dataset.queueId;
        if (qid) {
          await this.runQueueAction(
            () => api.removeQueuedMessage(this.sessionId, qid),
            "Failed to remove queued message"
          );
        }
        return;
      }
      case "edit-queued": {
        const qid = el.dataset.queueId;
        const found = (this.queue?.items || []).find((it) => it.id === qid);
        if (!found) return;
        const ok = await this.runQueueAction(
          () => api.removeQueuedMessage(this.sessionId, qid),
          "Failed to edit queued message"
        );
        if (ok) {
          this.composer.restoreQueuedDraft(found, { focus: true });
        }
        return;
      }
      case "steer-queued": {
        const qid = el.dataset.queueId;
        if (qid) {
          await this.runQueueAction(
            () => api.steerQueuedMessage(this.sessionId, qid),
            "Failed to steer queued message"
          );
        }
        return;
      }
      case "submit-question":
        if (el.dataset.requestId && !el.disabled) {
          await this.timeline.submitQuestionApproval(el.dataset.requestId);
        }
        return;
      case "deny-approval":
        if (el.dataset.requestId && !el.disabled) {
          await this.timeline.resolveApproval(el.dataset.requestId, "deny", {
            message: "Cancelled by user",
          });
        }
        return;
      case "resolve-approval": {
        const reqId = el.dataset.requestId;
        const decision = el.dataset.decision;
        if (reqId && decision && !el.disabled) {
          const message = decision === "deny" ? this.timeline.getApprovalFeedback(reqId, el) : "";
          await this.timeline.resolveApproval(reqId, decision, { message });
        }
        return;
      }
      case "jump-turn":
        event.stopPropagation();
        if (shouldDisarmRewind && this.timeline.armedRewindId) {
          this.timeline.clearArmedRewind({ rerender: true });
          onRewindDisarmed();
        }
        if (el.dataset.turnId) {
          this.timeline.turnRail.jumpToTurn(el.dataset.turnId);
          el.blur?.();
        }
        return;
      case "toggle-all-turn-steps":
        event.stopPropagation();
        this.timeline.toggleAllTurnSteps(el.dataset.expand === "1");
        return;
      case "preview-image": {
        event.stopPropagation();
        const src = el.dataset.src || el.getAttribute("src") || "";
        const filename = el.dataset.filename || el.getAttribute("alt") || "Image";
        if (src) {
          openImageLightbox(src, filename, this.sessionId);
        }
        return;
      }
      default:
        if (await this.aside.handleAction(action, el, event)) {
          return;
        }
        await this.composer.handleAction(action, el, event);
        return;
    }
  }

  bindEvents() {
    this.hostEl.addEventListener("change", (event) => {
      const optionInput = event.target.closest('input[data-action="question-option"]');
      if (optionInput) {
        this.timeline.handleQuestionOptionChange(optionInput);
      }
    });

    this.hostEl.addEventListener("input", (event) => {
      if (this.aside.handleInput(event.target)) {
        return;
      }
      const otherInput = event.target.closest('[data-action="question-other-input"]');
      if (otherInput) {
        this.timeline.handleQuestionOtherInput(otherInput);
        return;
      }
      const feedbackInput = event.target.closest('[data-role="deny-feedback"]');
      if (feedbackInput) {
        this.timeline.handleFeedbackInput(feedbackInput);
      }
    });

    this.hostEl.addEventListener("keydown", (event) => {
      this.aside.handleKeyDown(event);
    });

    this.hostEl.addEventListener("click", async (event) => {
      const target = event.target;
      const shouldDisarmRewind = Boolean(
        this.timeline.armedRewindId && !target.closest('[data-action="rewind-message"]')
      );
      this.composer.handleHostClickCleanup(target);
      let rewindDisarmed = false;
      try {
        const actionEl = target.closest("[data-action]");
        if (actionEl) {
          await this.handleActionClick(actionEl, event, {
            shouldDisarmRewind,
            onRewindDisarmed: () => {
              rewindDisarmed = true;
            },
          });
          return;
        }
        const submitBtn = target.closest('[data-role="submit-btn"]');
        if (submitBtn && !this.timeline.isMutating() && !submitBtn.disabled) {
          if (this.isTurnActive()) {
            await this.interruptTurn();
          } else {
            await this.composer.submitFromComposer("send");
          }
        }
      } finally {
        if (shouldDisarmRewind && !rewindDisarmed && this.timeline.armedRewindId) {
          this.timeline.clearArmedRewind({ rerender: true });
        }
      }
    });
  }

  setConnectionState(nextState) {
    this.connectionState = nextState;
    this.callbacks.onConnectionState?.(this.sessionId, nextState);
  }

  upsertMessage(incoming) {
    const next = { ...incoming };
    const existingIdx = this.messages.findIndex((m) => m.id === next.id);
    const nextSeq = Number(next.seq);
    const hasNextSeq = next.seq != null && Number.isFinite(nextSeq);
    if (existingIdx >= 0) {
      const prev = this.messages[existingIdx];
      const prevSeq = Number(prev.seq);
      if (!hasNextSeq || (prev.seq != null && Number.isFinite(prevSeq) && prevSeq === nextSeq)) {
        this.messages[existingIdx] = next;
        return;
      }
      this.messages.splice(existingIdx, 1);
    }
    if (!hasNextSeq || this.messages.length === 0) {
      this.messages.push(next);
      return;
    }
    let insertAt = this.messages.length;
    while (insertAt > 0) {
      const prev = this.messages[insertAt - 1];
      const prevSeq = Number(prev.seq);
      if (prev.seq != null && Number.isFinite(prevSeq) && prevSeq > nextSeq) {
        insertAt -= 1;
      } else {
        break;
      }
    }
    this.messages.splice(insertAt, 0, next);
  }

  handleWsEvent(event) {
    if (event.type === "snapshot") {
      this.timeline.clearArmedRewind();
      if (event.session) {
        this.session = { ...this.session, ...event.session };
      }
      this.messages = Array.isArray(event.messages) ? event.messages.map((m) => ({ ...m })) : [];
      this.aside.setSnapshotAsides(event.asides || []);
      this.timeline.applySnapshotApprovals(event.pending_approvals || []);
      this.contextUsage = normalizeContextUsage(event.context_usage);
      this.activity =
        this.session.status === "idle" || this.session.status === "exited"
          ? ""
          : typeof event.activity === "string"
            ? event.activity.trim()
            : "";
      this.todos = Array.isArray(event.todos) ? event.todos : [];
      this.todosExplanation = typeof event.todos_explanation === "string" ? event.todos_explanation : "";
      this.queue =
        event.queue && typeof event.queue === "object"
          ? { items: Array.isArray(event.queue.items) ? event.queue.items : [], paused: Boolean(event.queue.paused) }
          : { items: [], paused: false };
      this.timeline.renderParentBreadcrumb();
      this.composer.syncControls();
      this.renderContextUsage();
      this.renderTodoDock();
      this.renderQueueDock();
      this.timeline.renderTimeline();
      if (event.session) {
        this.callbacks.onSessionUpdated?.(this.session);
      }
      return;
    }

    if (event.type === "activity") {
      this.activity = String(event.activity || "").trim();
      this.timeline.patchWorkingActivityInPlace();
      return;
    }

    if (event.type === "context_usage") {
      this.contextUsage = normalizeContextUsage(event.context_usage || event);
      this.renderContextUsage();
      return;
    }

    if (event.type === "todos_updated") {
      this.todos = Array.isArray(event.todos) ? event.todos : [];
      this.todosExplanation = typeof event.explanation === "string" ? event.explanation : "";
      this.renderTodoDock();
      return;
    }

    if ((event.type === "message_added" || event.type === "message_updated") && event.message) {
      const prevLen = this.messages.length;
      this.upsertMessage(event.message);
      if (prevLen === 0 && this.messages.length > 0) {
        this.composer.syncControls();
      }
      this.timeline.renderTimeline();
      return;
    }

    if (event.type === "message_delta" && event.message_id) {
      const target = this.messages.find((m) => m.id === event.message_id);
      if (!target) {
        return;
      }
      const field = event.field || "content";
      if (field === "content") {
        target.content = `${target.content || ""}${event.delta || ""}`;
      } else {
        target.metadata = { ...(target.metadata || {}) };
        let nextVal = `${target.metadata[field] || ""}${event.delta || ""}`;
        if (field === "output" && nextVal.length > 131072) {
          nextVal = nextVal.slice(-131072);
          target.metadata.output_truncated = true;
        }
        target.metadata[field] = nextVal;
      }
      if (field === "output") {
        this.timeline.patchToolOutputInPlace(target);
        if (this.timeline.pinnedToBottom) {
          this.timeline.scrollToBottom();
        }
        return;
      }
      if (!this.timeline.patchMessageInPlace(target)) {
        this.timeline.renderTimeline();
      } else if (this.timeline.pinnedToBottom) {
        this.timeline.scrollToBottom();
      }
      return;
    }

    if (event.type === "approval_request" && event.approval && event.approval.request_id) {
      this.timeline.addApproval(event.approval);
      return;
    }

    if (event.type === "approval_resolved" && event.request_id) {
      this.timeline.removeApproval(event.request_id);
      return;
    }

    if (event.type === "queue_updated" && event.queue) {
      this.queue = {
        items: Array.isArray(event.queue.items) ? event.queue.items : [],
        paused: Boolean(event.queue.paused),
      };
      this.renderQueueDock();
      return;
    }

    if (this.aside.handleWsEvent(event)) {
      return;
    }

    if (event.type === "status") {
      this.session.status = event.status || "idle";
      this.session.exit_code = event.exit_code ?? null;
      if (this.session.status === "idle" || this.session.status === "exited") {
        this.activity = "";
        if (this.timeline.pendingApprovals.size > 0) {
          this.timeline.clearPendingApprovals();
        }
      }
      if (this.isTurnActive() || this.session.status === "exited") {
        this.aside.hideTrigger();
      }
      if (this.isTurnActive()) {
        this.timeline.clearArmedRewind();
      }
      this.composer.syncControls();
      this.renderQueueDock();
      this.callbacks.onStatus?.(this.sessionId, this.session.status, this.session.exit_code);
      this.timeline.renderTimeline();
      return;
    }

    if (event.type === "session_updated" && event.session) {
      this.session = { ...this.session, ...event.session };
      this.timeline.renderParentBreadcrumb();
      this.composer.syncControls();
      this.callbacks.onSessionUpdated?.(this.session);
      return;
    }

    if (event.type === "error" && event.error) {
      this.callbacks.onToast?.(String(event.error), "error");
    }
  }

  setTheme(themeName) {
    this.theme = themeName === "light" ? "light" : "dark";
    this.timeline.media.renderMermaidBlocks(this.timeline.timelineEl);
  }

  dispose() {
    this.disposed = true;
    closeActiveImageLightbox(this.sessionId);
    this.aside?.dispose();
    this.timeline.dispose();
    this.composer.dispose();
    if (this.boundOutsideClick) {
      document.removeEventListener("mousedown", this.boundOutsideClick);
      this.boundOutsideClick = null;
    }
    if (this.boundDocumentKeyDown) {
      document.removeEventListener("keydown", this.boundDocumentKeyDown);
      this.boundDocumentKeyDown = null;
    }
    this.wsClient.dispose();
    this.hostEl.remove();
  }
}

export class ChatManager {
  constructor(callbacks = {}) {
    this.callbacks = callbacks;
    this.panes = new Map();
    this.theme = getDocumentTheme();
  }

  ensure(session) {
    let pane = this.panes.get(session.id);
    if (!pane) {
      pane = new ChatPane(session, this.callbacks);
      pane.theme = this.theme;
      this.panes.set(session.id, pane);
    } else {
      pane.updateSession(session);
    }
    return pane;
  }

  setTheme(themeName) {
    this.theme = themeName === "light" ? "light" : "dark";
    for (const pane of this.panes.values()) pane.setTheme(this.theme);
  }

  mount(session, container) {
    const pane = this.ensure(session);
    pane.mount(container);
    return pane;
  }

  updateSession(session) {
    this.panes.get(session.id)?.updateSession(session);
  }

  syncDispatchCardStatus(childSessionId, status) {
    for (const pane of this.panes.values()) pane.timeline.syncDispatchCardStatus(childSessionId, status);
  }

  syncAllDispatchCardStatuses() {
    for (const pane of this.panes.values()) pane.timeline.syncAllDispatchCardStatuses();
  }

  syncAllLineage() {
    for (const pane of this.panes.values()) pane.timeline.syncLineage();
  }

  focus(sessionId) {
    this.panes.get(sessionId)?.composer.focus();
  }

  insertText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    if (!pane) return false;
    pane.composer.insertText(text, options);
    return true;
  }

  sendText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    return pane ? pane.composer.sendText(text, options) : Promise.resolve(false);
  }

  steerText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    return pane ? pane.composer.steerText(text, options) : Promise.resolve(false);
  }

  dispose(sessionId) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      pane.dispose();
      this.panes.delete(sessionId);
    }
  }

  prune(validSessionIds) {
    const keep = new Set(validSessionIds);
    for (const sid of Array.from(this.panes.keys())) {
      if (!keep.has(sid)) this.dispose(sid);
    }
  }

  disposeAll() {
    closeActiveImageLightbox();
    for (const pane of this.panes.values()) pane.dispose();
    this.panes.clear();
  }
}
