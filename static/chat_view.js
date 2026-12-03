import { api, buildWsUrl } from "./api.js";
import { ChatAutocompleteController } from "./chat_autocomplete.js";
import {
  buildQuestionAnswers,
  getDispatchStatusMeta,
  renderGroupedIntermediateItemsHtml,
  renderMessageItemHtml,
  renderPendingCardHtml,
  renderSubagentBodyHtml,
  renderTodoDockHtml,
  renderUserMessageHtml,
  summarizeTurn,
} from "./chat_cards.js";
import {
  ChatMediaController,
  closeActiveImageLightbox,
  openImageLightbox,
} from "./chat_media.js";
import { ChatModelPickerController } from "./chat_model_picker.js";
import { TurnRailController } from "./chat_rail.js";
import { groupMessagesIntoTurns, isSteeredUserMessage, summarizeFoldItems } from "./chat_turns.js";
import { CHEVRON_SVG, FORK_ICON_SVG, SPINNER_SVG, renderIcon } from "./icons.js";
import { escapeHtml, renderMarkdown } from "./markdown.js";
import {
  checkWsFailureRecovery,
  computeWsBackoffMs,
  copyTextToClipboard,
  getDocumentTheme,
} from "./ui_utils.js";

const MAX_CONSECUTIVE_FAILED_OPENS = 3;

const PERMISSION_OPTIONS = [
  {
    value: "full",
    label: "Full Access",
    description: "Edit files and run commands freely",
  },
  {
    value: "read_only",
    label: "Read Only",
    description: "Inspect code and plan without editing",
  },
];

const SEND_ARROW_SVG = renderIcon("icon-send", { size: 14 });
const STOP_SQUARE_SVG = renderIcon("icon-stop", { size: 12 });
const SHIELD_SVG = renderIcon("icon-shield", { size: 12, cls: "perm-shield-svg" });
const IMAGE_ICON_SVG = renderIcon("icon-image", { size: 14 });

const MAX_ATTACHMENTS_PER_MESSAGE = 6;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;
const ALLOWED_IMAGE_TYPES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
const MEDIA_TYPE_EXT = {
  "image/png": "png",
  "image/jpeg": "jpg",
  "image/webp": "webp",
  "image/gif": "gif",
};

const COMPOSER_IDLE_PLACEHOLDER = "Ask anything, @ to mention files, / for commands...";
const COMPOSER_STEER_PLACEHOLDER = "Steer agent mid-turn (Enter to steer)...";
const COMPOSER_APPROVAL_PLACEHOLDER = "Resolve the pending approval or click Stop first...";
const APPROVAL_BLOCKED_TOAST = "Resolve the pending approval or click Stop first";

function normalizeImageType(rawType) {
  const clean = String(rawType || "").trim().toLowerCase();
  if (clean === "image/jpg") {
    return "image/jpeg";
  }
  return clean;
}

function defaultFilenameForMediaType(mediaType) {
  const ext = MEDIA_TYPE_EXT[mediaType] || "png";
  return `pasted-image.${ext}`;
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Failed to read image file"));
    reader.readAsDataURL(file);
  });
}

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
  const pct = Math.max(0, Math.min(100, Math.round(rawPct)));
  return { usedTokens: safeUsed, windowTokens, pct };
}

function formatTokenCount(n) {
  const num = Number(n || 0);
  if (!Number.isFinite(num)) {
    return "0";
  }
  return Math.round(num).toLocaleString("en-US");
}

class ChatPane {
  constructor(session, callbacks = {}) {
    this.sessionId = session.id;
    this.session = { ...session };
    this.callbacks = callbacks;
    this.messages = [];
    this.pendingApprovals = new Map();
    this.submittingApprovals = new Set();
    this.questionDrafts = new Map();
    this.approvalFeedbackDrafts = new Map();
    this.contextUsage = null;
    this.activity = typeof session.activity === "string" ? session.activity.trim() : "";
    this.todos = [];
    this.todosExplanation = "";
    this.todoDockExpanded = false;
    this.pendingAttachments = [];
    this.dragDepth = 0;
    this.collapseState = new Map();
    this.turnFoldOverrides = new Map();
    this.hiddenMessageIds = new Set();
    this.lastTurns = [];
    this.lastResultByToolUseId = new Map();
    this.lastSubagentChildrenByParentId = new Map();
    this.wasLastTurnActive = false;
    this.lastActiveTurnId = "";
    this.connectionState = "connecting";
    this.theme = getDocumentTheme();
    this.rewinding = false;
    this.forking = false;
    this.armedRewindId = "";
    this.armedRewindTimer = null;
    this.disposed = false;
    this.reconnectAttempt = 0;
    this.consecutiveFailedOpens = 0;
    this.reconnectTimer = null;
    this.ws = null;
    this.pinnedToBottom = true;
    this.permMenuOpen = false;

    this.hostEl = document.createElement("div");
    this.hostEl.className = "chat-pane-root";
    this.hostEl.dataset.sessionId = this.sessionId;
    this.hostEl.innerHTML = this.buildShellHtml();

    this.parentBarEl = this.hostEl.querySelector('[data-role="parent-bar"]');
    this.timelineEl = this.hostEl.querySelector('[data-role="timeline"]');
    this.media = new ChatMediaController({
      getTheme: () => this.theme || getDocumentTheme(),
      isDisposed: () => this.disposed,
      onRendered: () => {
        if (this.pinnedToBottom) {
          this.scrollToBottom();
        }
      },
    });
    this.turnRail = new TurnRailController({
      railEl: this.hostEl.querySelector('[data-role="turn-rail"]'),
      ticksEl: this.hostEl.querySelector('[data-role="turn-ticks"]'),
      popoverEl: this.hostEl.querySelector('[data-role="turn-popover"]'),
      timelineEl: this.timelineEl,
      isFoldOpen: (foldId, isActiveTurn) => this.isFoldOpen(foldId, isActiveTurn),
      onPinnedChange: (pinned) => {
        this.pinnedToBottom = pinned;
      },
    });
    this.todoDockSlotEl = this.hostEl.querySelector('[data-role="todo-dock"]');
    this.contextUsageEl = this.hostEl.querySelector('[data-role="context-usage"]');
    this.mentionMenuEl = this.hostEl.querySelector('[data-role="mention-menu"]');
    this.slashMenuEl = this.hostEl.querySelector('[data-role="slash-menu"]');
    this.slashBtn = this.hostEl.querySelector('[data-testid="chat-slash-btn"]');
    this.composerCardEl = this.hostEl.querySelector('[data-role="composer-card"]');
    this.attachmentStripEl = this.hostEl.querySelector('[data-role="attachment-strip"]');
    this.attachImageBtn = this.hostEl.querySelector('[data-testid="chat-attach-image-btn"]');
    this.attachmentInputEl = this.hostEl.querySelector('[data-role="attachment-input"]');
    this.composerInput = this.hostEl.querySelector('[data-testid="chat-composer-input"]');
    this.permissionBtnEl = this.hostEl.querySelector('[data-testid="chat-permission-select"]');
    this.permissionLabelEl = this.hostEl.querySelector('[data-role="permission-label"]');
    this.permissionMenuEl = this.hostEl.querySelector('[data-role="permission-menu"]');
    this.modelBtnEl = this.hostEl.querySelector('[data-testid="chat-model-btn"]');
    this.modelLabelEl = this.hostEl.querySelector('[data-role="model-label"]');
    this.modelMenuEl = this.hostEl.querySelector('[data-role="model-menu"]');
    this.autocomplete = new ChatAutocompleteController({
      inputEl: this.composerInput,
      mentionMenuEl: this.mentionMenuEl,
      slashMenuEl: this.slashMenuEl,
      getSession: () => this.session,
      isOrcaCtlEnabled: () => this.isOrcaCtlEnabled(),
      isDisposed: () => this.disposed,
      onResizeInput: () => this.autoResizeInput(),
    });
    this.modelPicker = new ChatModelPickerController({
      menuEl: this.modelMenuEl,
      btnEl: this.modelBtnEl,
      labelEl: this.modelLabelEl,
      getSession: () => this.session,
      isBusy: () => this.isBusy(),
      isDisposed: () => this.disposed,
      getAvailableModels: (agentType) =>
        this.callbacks.getAvailableModels ? this.callbacks.getAvailableModels(agentType) || [] : [],
      onSessionUpdated: (session) => {
        if (this.callbacks.onSessionUpdated) {
          this.callbacks.onSessionUpdated(session);
        }
      },
      onToast: (message, kind) => {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(message, kind);
        }
      },
      onBeforeOpen: () => {
        this.autocomplete.closeAll();
        this.closePermissionMenu();
      },
      onSyncControls: () => {
        this.syncComposerControls();
      },
    });
    this.boundOutsideClick = (event) => {
      if (this.modelPicker.isOpen() && !this.hostEl.contains(event.target)) {
        this.modelPicker.close();
      }
      if (this.permMenuOpen && !this.hostEl.contains(event.target)) {
        this.closePermissionMenu();
      }
      if (this.autocomplete.isOpen() && !this.hostEl.contains(event.target)) {
        this.autocomplete.closeAll();
      }
      if (this.armedRewindId && !this.hostEl.contains(event.target)) {
        this.clearArmedRewind({ rerender: true });
      }
    };
    this.boundDocumentKeyDown = (event) => {
      if (event.key === "Escape") {
        if (this.permMenuOpen) {
          const shouldRefocus = this.permissionMenuEl?.contains(document.activeElement);
          this.closePermissionMenu();
          if (shouldRefocus) {
            this.permissionBtnEl?.focus();
          }
        }
        if (this.armedRewindId) {
          this.clearArmedRewind({ rerender: true });
        }
      }
    };
    document.addEventListener("mousedown", this.boundOutsideClick);
    document.addEventListener("keydown", this.boundDocumentKeyDown);
    this.steerBtn = this.hostEl.querySelector('[data-role="steer-btn"]');
    this.submitBtn = this.hostEl.querySelector('[data-role="submit-btn"]');

    this.renderParentBreadcrumb();
    this.syncComposerControls();
    this.renderContextUsage();
    this.renderTodoDock();
    this.bindEvents();
    this.renderTimeline();
    this.connect();
  }

  getSessionInfo(sessionId) {
    const cleanId = String(sessionId || "").trim();
    if (!cleanId || typeof this.callbacks.getSessionById !== "function") {
      return null;
    }
    const found = this.callbacks.getSessionById(cleanId);
    if (!found) {
      return null;
    }
    return {
      id: found.id,
      title: found.title || found.agent_type || found.id,
    };
  }

  renderParentBreadcrumb() {
    if (!this.parentBarEl) {
      return;
    }
    const parentId =
      typeof this.session.parent_session_id === "string"
        ? this.session.parent_session_id.trim()
        : "";
    if (!parentId) {
      this.parentBarEl.classList.add("hidden");
      this.parentBarEl.innerHTML = "";
      return;
    }
    const parentInfo = this.getSessionInfo(parentId);
    this.parentBarEl.classList.remove("hidden");
    if (parentInfo) {
      const parentTitle = parentInfo.title || parentId.slice(0, 8);
      this.parentBarEl.innerHTML = `<button type="button" class="chat-parent-link" data-action="open-parent-session" data-session-id="${escapeHtml(parentId)}" data-testid="chat-parent-link" title="Jump to parent session">← From: ${escapeHtml(parentTitle)}</button>`;
    } else {
      const shortId = parentId.length > 12 ? parentId.slice(0, 8) : parentId;
      this.parentBarEl.innerHTML = `<span class="chat-parent-link is-missing" data-testid="chat-parent-link" title="Parent session no longer exists">From: ${escapeHtml(shortId)}</span>`;
    }
  }

  buildSenderBadgeHtml(msg) {
    const meta = msg && msg.metadata && typeof msg.metadata === "object" ? msg.metadata : null;
    const fromSessionId =
      meta && typeof meta.from_session_id === "string" ? meta.from_session_id.trim() : "";
    if (!fromSessionId) {
      return "";
    }
    const senderInfo = this.getSessionInfo(fromSessionId);
    const metaTitle =
      typeof meta.from_session_title === "string" ? meta.from_session_title.trim() : "";
    const label = (senderInfo && senderInfo.title) || metaTitle || fromSessionId;
    if (senderInfo) {
      return `<button type="button" class="chat-sender-badge is-clickable" data-action="open-sender-session" data-session-id="${escapeHtml(fromSessionId)}" data-testid="msg-sender-badge" title="Jump to sender session">Sent by ${escapeHtml(label)}</button>`;
    }
    return `<span class="chat-sender-badge" data-session-id="${escapeHtml(fromSessionId)}" data-testid="msg-sender-badge">Sent by ${escapeHtml(label)}</span>`;
  }

  syncLineage() {
    this.renderParentBreadcrumb();
    if (!this.timelineEl) {
      return;
    }
    const badges = this.timelineEl.querySelectorAll('[data-testid="msg-sender-badge"]');
    if (badges.length === 0) {
      return;
    }
    for (const badgeEl of badges) {
      const msgEl = badgeEl.closest("[data-msg-id]");
      const msgId = msgEl ? msgEl.dataset.msgId : "";
      const msg = msgId ? this.messages.find((m) => m.id === msgId) : null;
      if (!msg) {
        continue;
      }
      const nextHtml = this.buildSenderBadgeHtml(msg);
      if (!nextHtml) {
        continue;
      }
      const holder = document.createElement("div");
      holder.innerHTML = nextHtml;
      if (holder.firstElementChild) {
        badgeEl.replaceWith(holder.firstElementChild);
      }
    }
  }

  isOrcaCtlEnabled() {
    return typeof this.callbacks.isOrcaCtlEnabled === "function"
      ? Boolean(this.callbacks.isOrcaCtlEnabled())
      : true;
  }

  refreshSlashMenu() {
    if (this.autocomplete) {
      this.autocomplete.refreshSlashMenuIfOpen();
    }
  }

  buildShellHtml() {
    const permOptionsHtml = PERMISSION_OPTIONS.map(
      (opt) => `
        <button
          type="button"
          role="menuitemradio"
          class="chat-perm-option"
          data-action="pick-permission"
          data-perm-value="${escapeHtml(opt.value)}"
          aria-checked="false"
        >
          <span class="chat-perm-option-main">
            <span class="chat-perm-option-title">
              <span class="chat-perm-option-dot" aria-hidden="true"></span>
              <span>${escapeHtml(opt.label)}</span>
            </span>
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
        <div class="chat-composer-card" data-role="composer-card">
          <div class="chat-attachment-strip hidden" data-role="attachment-strip" data-testid="chat-attachment-strip"></div>
          <textarea
            class="chat-composer-input"
            rows="1"
            placeholder="Ask anything, @ to mention files, / for commands..."
            data-testid="chat-composer-input"
          ></textarea>
          <div class="chat-composer-toolbar">
            <div class="chat-toolbar-left">
              <button
                type="button"
                class="chat-tool-btn"
                data-action="trigger-mention"
                title="Mention file (@)"
                aria-label="Mention file"
              >+</button>
              <button
                type="button"
                class="chat-tool-btn chat-slash-trigger-btn mono"
                data-action="trigger-slash"
                data-testid="chat-slash-btn"
                title="Available commands (/)"
                aria-label="Available commands"
              >/</button>
              <button
                type="button"
                class="chat-tool-btn"
                data-action="attach-image"
                data-testid="chat-attach-image-btn"
                title="Attach image (PNG, JPEG, WEBP, GIF)"
                aria-label="Attach image"
              >${IMAGE_ICON_SVG}</button>
              <input
                type="file"
                class="hidden"
                data-role="attachment-input"
                data-testid="chat-attachment-input"
                accept="image/png,image/jpeg,image/webp,image/gif"
                multiple
              />
              <div class="chat-perm-picker" data-role="permission-picker">
                <div
                  class="chat-perm-menu hidden"
                  role="menu"
                  aria-label="Permission mode"
                  data-role="permission-menu"
                  data-testid="chat-permission-menu"
                >${permOptionsHtml}</div>
                <button
                  type="button"
                  class="chat-perm-wrap"
                  data-action="toggle-permission-menu"
                  data-testid="chat-permission-select"
                  data-perm="full"
                  aria-haspopup="menu"
                  aria-expanded="false"
                  aria-label="Permission mode"
                  title="Permission mode"
                >
                  ${SHIELD_SVG}
                  <span class="chat-perm-label" data-role="permission-label">Full Access</span>
                  <span class="chat-perm-caret" aria-hidden="true">▾</span>
                </button>
              </div>
            </div>
            <div class="chat-toolbar-right">
              <span
                class="chat-context-pill hidden"
                data-role="context-usage"
                data-testid="chat-context-usage"
              ></span>
              <div class="chat-model-picker">
                <div class="chat-model-menu hidden" data-role="model-menu" data-testid="chat-model-menu"></div>
                <button
                  type="button"
                  class="chat-model-btn"
                  data-action="toggle-model-menu"
                  data-testid="chat-model-btn"
                  title="Switch model"
                >
                  <span class="chat-model-label" data-role="model-label">Default</span>
                  <span class="chat-model-caret" aria-hidden="true">▾</span>
                </button>
              </div>
              <button
                type="button"
                class="chat-steer-btn hidden"
                data-action="steer"
                data-role="steer-btn"
                data-testid="chat-steer-btn"
                title="Steer agent mid-turn (Enter)"
              >Steer</button>
              <button
                type="button"
                class="chat-submit-btn"
                data-role="submit-btn"
                data-testid="chat-send-btn"
                title="Send message (Enter)"
                aria-label="Send message"
              >${SEND_ARROW_SVG}</button>
            </div>
          </div>
        </div>
      </div>
    `;
  }

  mount(container) {
    if (this.disposed || !container) {
      return;
    }
    if (this.hostEl.parentElement !== container) {
      container.replaceChildren(this.hostEl);
    }
    this.media.renderMermaidBlocks(this.timelineEl);
    if (this.pinnedToBottom) {
      this.scrollToBottom();
    }
    this.turnRail.scheduleScrollSpy();
  }

  focus() {
    if (!this.disposed && this.composerInput) {
      this.composerInput.focus();
    }
  }

  updateSession(nextSession) {
    if (!nextSession) {
      return;
    }
    const prevStatus = this.session.status;
    this.session = { ...this.session, ...nextSession };
    if (this.session.status === "idle" || this.session.status === "exited") {
      this.activity = "";
    } else if (typeof nextSession.activity === "string") {
      this.activity = nextSession.activity.trim();
    }
    if (this.isTurnActive()) {
      this.clearArmedRewind();
    }
    this.renderParentBreadcrumb();
    this.syncComposerControls();
    if (prevStatus !== this.session.status) {
      this.renderTimeline();
    } else {
      this.patchWorkingActivityInPlace();
    }
  }

  isTurnActive() {
    return this.session.status === "running" || this.session.status === "needs_input";
  }

  isBusy() {
    return this.isTurnActive() || this.rewinding || this.forking;
  }

  isCardExpanded(id, defaultOpen = false) {
    if (this.collapseState.has(id)) {
      return Boolean(this.collapseState.get(id));
    }
    return Boolean(defaultOpen);
  }

  getUserCardContext() {
    return {
      isBusy: this.isBusy(),
      isTurnActive: this.isTurnActive(),
      rewinding: this.rewinding,
      forking: this.forking,
      armedRewindId: this.armedRewindId,
    };
  }

  createCardRenderState() {
    return {
      isExpanded: (id, defaultOpen = false) => this.isCardExpanded(id, defaultOpen),
      onHiddenMessage: (msg, childrenMap, depth) =>
        this.setNestedHiddenIds(msg, childrenMap, true, depth),
      userCtx: this.getUserCardContext(),
      getSessionById: this.callbacks.getSessionById || null,
    };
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

  clearArmedRewind({ rerender = false } = {}) {
    const hadArmed = Boolean(this.armedRewindId);
    this.armedRewindId = "";
    if (this.armedRewindTimer) {
      window.clearTimeout(this.armedRewindTimer);
      this.armedRewindTimer = null;
    }
    if (rerender && hadArmed && !this.disposed) {
      this.renderTimeline({ preserveScroll: true });
    }
  }

  armRewind(messageId) {
    if (!messageId || this.isBusy()) {
      return;
    }
    const activeEl = document.activeElement;
    const shouldRestoreFocus = Boolean(
      activeEl &&
        typeof activeEl.closest === "function" &&
        activeEl.closest('[data-action="rewind-message"]')
    );
    this.clearArmedRewind();
    this.armedRewindId = messageId;
    this.armedRewindTimer = window.setTimeout(() => {
      this.armedRewindTimer = null;
      if (this.armedRewindId === messageId) {
        this.armedRewindId = "";
        if (!this.disposed) {
          this.renderTimeline({ preserveScroll: true });
        }
      }
    }, 3000);
    this.renderTimeline({ preserveScroll: true });
    if (shouldRestoreFocus && this.timelineEl) {
      const buttons = this.timelineEl.querySelectorAll('[data-action="rewind-message"]');
      for (const btn of buttons) {
        if (btn.dataset.messageId === messageId) {
          btn.focus({ preventScroll: true });
          break;
        }
      }
    }
  }

  hasUploadingAttachments() {
    return this.pendingAttachments.some((att) => att.uploading);
  }

  renderAttachmentStrip() {
    if (!this.attachmentStripEl) {
      return;
    }
    if (this.pendingAttachments.length === 0) {
      this.attachmentStripEl.classList.add("hidden");
      this.attachmentStripEl.innerHTML = "";
      return;
    }
    this.attachmentStripEl.classList.remove("hidden");
    this.attachmentStripEl.innerHTML = this.pendingAttachments
      .map((att) => {
        const src = escapeHtml(att.url || att.previewUrl || "");
        const filename = escapeHtml(att.filename || "image");
        const uploadingClass = att.uploading ? " is-uploading" : "";
        const spinnerHtml = att.uploading
          ? `<span class="chat-attachment-uploading" aria-label="Uploading">${SPINNER_SVG}</span>`
          : "";
        return `
          <div class="chat-attachment-chip${uploadingClass}" data-testid="chat-attachment-chip" title="${filename}">
            <img
              src="${src}"
              alt="${filename}"
              class="chat-attachment-thumb"
              data-action="preview-image"
              data-src="${src}"
              data-filename="${filename}"
            >
            ${spinnerHtml}
            <button
              type="button"
              class="chat-attachment-remove"
              data-action="remove-attachment"
              data-temp-id="${escapeHtml(att.tempId)}"
              data-attachment-id="${escapeHtml(att.id || "")}"
              data-testid="chat-attachment-remove"
              title="Remove ${filename}"
              aria-label="Remove ${filename}"
            >&times;</button>
          </div>
        `;
      })
      .join("");
  }

  async attachImageFiles(rawFiles) {
    if (this.disposed || this.rewinding) {
      return;
    }
    const files = Array.from(rawFiles || []).filter(Boolean);
    if (files.length === 0) {
      return;
    }
    for (const file of files) {
      if (this.pendingAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(`Maximum ${MAX_ATTACHMENTS_PER_MESSAGE} images per message`, "info");
        }
        break;
      }
      const mediaType = normalizeImageType(file.type);
      if (!ALLOWED_IMAGE_TYPES.has(mediaType)) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast("Only PNG, JPEG, WEBP, or GIF images are supported", "error");
        }
        continue;
      }
      if (file.size > MAX_ATTACHMENT_BYTES) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(`Image exceeds 10 MB limit (${file.name || "image"})`, "error");
        }
        continue;
      }
      const filename =
        (typeof file.name === "string" && file.name.trim()) || defaultFilenameForMediaType(mediaType);
      const tempId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      let dataUrl = "";
      try {
        dataUrl = await readFileAsDataUrl(file);
      } catch (err) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(err.message || "Failed to read image", "error");
        }
        continue;
      }
      if (this.disposed) {
        return;
      }
      if (this.pendingAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(`Maximum ${MAX_ATTACHMENTS_PER_MESSAGE} images per message`, "info");
        }
        break;
      }
      const commaIdx = dataUrl.indexOf(",");
      const dataBase64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl;
      const entry = {
        tempId,
        id: "",
        filename,
        media_type: mediaType,
        size: file.size || 0,
        url: "",
        previewUrl: dataUrl,
        uploading: true,
      };
      this.pendingAttachments.push(entry);
      this.renderAttachmentStrip();
      this.syncComposerControls();
      this.uploadPendingAttachment(entry, dataBase64);
    }
  }

  async uploadPendingAttachment(entry, dataBase64) {
    try {
      const res = await api.uploadSessionAttachment(this.sessionId, {
        filename: entry.filename,
        media_type: entry.media_type,
        data_base64: dataBase64,
      });
      const uploaded = (res && (res.attachment || res)) || {};
      const stillPending = this.pendingAttachments.find((a) => a.tempId === entry.tempId);
      if (this.disposed || !stillPending) {
        if (uploaded.id) {
          api.deleteAttachment(uploaded.id).catch(() => {});
        }
        return;
      }
      stillPending.id = String(uploaded.id || "");
      stillPending.filename = uploaded.filename || stillPending.filename;
      stillPending.media_type = uploaded.media_type || stillPending.media_type;
      stillPending.size = uploaded.size ?? stillPending.size;
      stillPending.url = uploaded.url || stillPending.previewUrl;
      stillPending.uploading = false;
      this.renderAttachmentStrip();
      this.syncComposerControls();
    } catch (err) {
      if (this.disposed) {
        return;
      }
      this.pendingAttachments = this.pendingAttachments.filter((a) => a.tempId !== entry.tempId);
      this.renderAttachmentStrip();
      this.syncComposerControls();
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message || "Failed to upload image", "error");
      }
    }
  }

  removePendingAttachment(tempId) {
    const idx = this.pendingAttachments.findIndex((a) => a.tempId === tempId);
    if (idx === -1) {
      return;
    }
    const [removed] = this.pendingAttachments.splice(idx, 1);
    this.renderAttachmentStrip();
    this.syncComposerControls();
    if (removed && removed.id) {
      api.deleteAttachment(removed.id).catch(() => {});
    }
  }

  openPermissionMenu() {
    if (this.disposed || this.isBusy() || !this.permissionMenuEl || !this.permissionBtnEl) {
      return;
    }
    this.modelPicker.close();
    this.autocomplete.closeAll();
    this.permMenuOpen = true;
    this.permissionMenuEl.classList.remove("hidden");
    this.permissionBtnEl.classList.add("is-open");
    this.permissionBtnEl.setAttribute("aria-expanded", "true");
  }

  closePermissionMenu() {
    if (!this.permMenuOpen) {
      return;
    }
    this.permMenuOpen = false;
    this.permissionMenuEl?.classList.add("hidden");
    this.permissionBtnEl?.classList.remove("is-open");
    this.permissionBtnEl?.setAttribute("aria-expanded", "false");
  }

  togglePermissionMenu() {
    if (this.permMenuOpen) {
      this.closePermissionMenu();
    } else {
      this.openPermissionMenu();
    }
  }

  async selectPermissionMode(nextMode) {
    this.closePermissionMenu();
    if (!PERMISSION_OPTIONS.some((opt) => opt.value === nextMode)) {
      return;
    }
    const prevMode = this.session.permission_mode || "full";
    if (nextMode === prevMode) {
      return;
    }
    this.session.permission_mode = nextMode;
    this.syncComposerControls();
    try {
      const res = await api.updateSession(this.sessionId, { permission_mode: nextMode });
      if (this.disposed) {
        return;
      }
      if (res.session && this.callbacks.onSessionUpdated) {
        this.callbacks.onSessionUpdated(res.session);
      }
    } catch (err) {
      if (this.disposed) {
        return;
      }
      this.session.permission_mode = prevMode;
      this.syncComposerControls();
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    }
  }

  syncComposerControls() {
    const rawMode = this.session.permission_mode || "full";
    const permOpt = PERMISSION_OPTIONS.find((o) => o.value === rawMode) || PERMISSION_OPTIONS[0];
    const mode = permOpt.value;
    if (this.permissionLabelEl && this.permissionLabelEl.textContent !== permOpt.label) {
      this.permissionLabelEl.textContent = permOpt.label;
    }
    const isRunning = this.session.status === "running";
    const isNeedsInput = this.session.status === "needs_input";
    const isTurnActive = this.isTurnActive();
    const isBusy = this.isBusy();
    const isMutating = this.rewinding || this.forking;
    const isUploading = this.hasUploadingAttachments();
    if (isBusy && this.permMenuOpen) {
      this.closePermissionMenu();
    }
    if (this.permissionBtnEl) {
      this.permissionBtnEl.dataset.perm = mode;
      this.permissionBtnEl.disabled = isBusy;
      this.permissionBtnEl.classList.toggle("is-disabled", isBusy);
    }
    if (this.permissionMenuEl) {
      for (const optEl of this.permissionMenuEl.querySelectorAll('[data-action="pick-permission"]')) {
        const isActive = optEl.dataset.permValue === mode;
        optEl.classList.toggle("active", isActive);
        optEl.setAttribute("aria-checked", isActive ? "true" : "false");
      }
    }
    this.modelPicker.syncButton({
      isTurnActive,
      isBusy,
      rewinding: this.rewinding,
      forking: this.forking,
    });
    if (this.composerInput) {
      this.composerInput.disabled = isMutating;
      this.composerInput.placeholder = isRunning
        ? COMPOSER_STEER_PLACEHOLDER
        : isNeedsInput
          ? COMPOSER_APPROVAL_PLACEHOLDER
          : COMPOSER_IDLE_PLACEHOLDER;
    }
    if (this.attachImageBtn) {
      this.attachImageBtn.disabled = isMutating;
    }
    if (this.slashBtn) {
      this.slashBtn.disabled = isMutating;
    }
    if (this.steerBtn) {
      this.steerBtn.classList.toggle("hidden", !isRunning);
      this.steerBtn.disabled = isMutating || isUploading;
    }
    if (this.submitBtn) {
      this.submitBtn.classList.toggle("is-stop", isTurnActive);
      this.submitBtn.dataset.testid = isTurnActive ? "chat-stop-btn" : "chat-send-btn";
      this.submitBtn.title = isTurnActive
        ? "Stop current turn"
        : isUploading
          ? "Uploading image..."
          : "Send message (Enter)";
      this.submitBtn.setAttribute("aria-label", isTurnActive ? "Stop current turn" : "Send message");
      this.submitBtn.innerHTML = isTurnActive ? STOP_SQUARE_SVG : SEND_ARROW_SVG;
      this.submitBtn.disabled = isMutating || (!isTurnActive && isUploading);
    }
  }

  autoResizeInput() {
    if (!this.composerInput) {
      return;
    }
    this.composerInput.style.height = "auto";
    const nextHeight = Math.min(Math.max(this.composerInput.scrollHeight, 24), 160);
    this.composerInput.style.height = `${nextHeight}px`;
  }

  insertText(text, { focus = true, newline = false } = {}) {
    if (!this.composerInput || !text) {
      return;
    }
    const current = this.composerInput.value;
    let next = "";
    if (!current.trim()) {
      next = text;
    } else if (newline) {
      next = `${current.replace(/\s+$/, "")}\n\n${text}`;
    } else {
      const spacer = /\s$/.test(current) ? "" : " ";
      next = `${current}${spacer}${text}`;
    }
    this.composerInput.value = next;
    this.autoResizeInput();
    if (focus) {
      this.composerInput.focus();
      this.composerInput.selectionStart = next.length;
      this.composerInput.selectionEnd = next.length;
    }
  }

  async submitFromComposer(mode) {
    if (this.rewinding || this.forking) {
      return false;
    }
    if (this.session.status === "needs_input") {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(APPROVAL_BLOCKED_TOAST, "info");
      }
      return false;
    }
    if (this.hasUploadingAttachments()) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast("Wait for image upload to finish", "info");
      }
      return false;
    }
    const prevRawText = this.composerInput ? this.composerInput.value : "";
    const text = prevRawText.trim();
    const readyAttachments = this.pendingAttachments.filter((a) => !a.uploading && a.id);
    const attachmentIds = readyAttachments.map((a) => a.id);
    if (!text && attachmentIds.length === 0) {
      if (this.composerInput) {
        this.composerInput.focus();
      }
      return false;
    }
    const prevAttachments = [...this.pendingAttachments];
    if (this.composerInput) {
      this.composerInput.value = "";
      this.autoResizeInput();
    }
    this.pendingAttachments = [];
    this.renderAttachmentStrip();
    this.syncComposerControls();

    const ok =
      mode === "steer"
        ? await this.steerText(text, { attachmentIds })
        : await this.sendText(text, { attachmentIds });

    if (!ok && !this.disposed) {
      if (this.composerInput && !this.composerInput.value) {
        this.composerInput.value = prevRawText;
        this.autoResizeInput();
      }
      if (prevAttachments.length > 0) {
        const existingTempIds = new Set(this.pendingAttachments.map((a) => a.tempId));
        const restored = prevAttachments.filter((a) => !existingTempIds.has(a.tempId));
        this.pendingAttachments = [...restored, ...this.pendingAttachments];
        this.renderAttachmentStrip();
        this.syncComposerControls();
      }
    }
    return ok;
  }

  async dispatchMessage(mode, rawText, { attachmentIds = [] } = {}) {
    const isSteer = mode === "steer";
    if (this.rewinding || this.forking) {
      return false;
    }
    if (this.session.status === "needs_input") {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(APPROVAL_BLOCKED_TOAST, "info");
      }
      return false;
    }
    if (isSteer ? this.session.status !== "running" : this.session.status === "running") {
      return false;
    }
    const text = String(rawText ?? "").trim();
    const cleanAttachmentIds = Array.isArray(attachmentIds)
      ? attachmentIds.filter((id) => typeof id === "string" && id.trim())
      : [];
    if (!text && cleanAttachmentIds.length === 0) {
      return false;
    }
    const ctlMatch = text.match(/^\s*\/ctl(?:\s+([\s\S]*))?$/i);
    if (ctlMatch) {
      if (!this.isOrcaCtlEnabled()) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(
            "orca-ctl is disabled globally; enable orca-ctl in the bottom-left sidebar to use /ctl",
            "error"
          );
        }
        return false;
      }
      if (!(ctlMatch[1] || "").trim()) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast("Usage: /ctl <instruction>", "error");
        }
        return false;
      }
    }
    this.autocomplete.closeAll();
    this.closePermissionMenu();
    this.pinnedToBottom = true;
    const permission_mode = this.session.permission_mode || "full";
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        const payload = isSteer
          ? { type: "steer", text }
          : { type: "send", text, permission_mode };
        if (cleanAttachmentIds.length > 0) {
          payload.attachment_ids = cleanAttachmentIds;
        }
        this.ws.send(JSON.stringify(payload));
        return true;
      } catch (err) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(
            err.message || (isSteer ? "Failed to steer message" : "Failed to send message"),
            "error"
          );
        }
        return false;
      }
    }
    try {
      const body = isSteer ? { text } : { text, permission_mode };
      if (cleanAttachmentIds.length > 0) {
        body.attachment_ids = cleanAttachmentIds;
      }
      if (isSteer) {
        await api.steerChatMessage(this.sessionId, body);
      } else {
        await api.sendChatMessage(this.sessionId, body);
      }
      return true;
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
      return false;
    }
  }

  sendText(rawText, options = {}) {
    return this.dispatchMessage("send", rawText, options);
  }

  steerText(rawText, options = {}) {
    return this.dispatchMessage("steer", rawText, options);
  }

  async rewindToMessage(messageId) {
    if (!messageId || this.isBusy()) {
      return;
    }
    const targetMsg = this.messages.find((m) => m.id === messageId);
    if (isSteeredUserMessage(targetMsg)) {
      return;
    }
    this.rewinding = true;
    this.activity = "";
    this.syncComposerControls();
    this.renderTimeline();
    let rewoundText = null;
    try {
      const res = await api.rewindChatSession(this.sessionId, { message_id: messageId });
      if (this.disposed) {
        return;
      }
      if (res.session) {
        this.session = { ...this.session, ...res.session };
        if (this.callbacks.onSessionUpdated) {
          this.callbacks.onSessionUpdated(this.session);
        }
      }
      if (Array.isArray(res.messages)) {
        this.messages = res.messages.map((m) => ({ ...m }));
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
      if (res.rewound_text !== undefined && res.rewound_text !== null) {
        rewoundText = String(res.rewound_text);
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast("Rewound conversation — edit and resend", "info");
      }
    } catch (err) {
      if (this.disposed) {
        return;
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    } finally {
      this.rewinding = false;
      if (!this.disposed) {
        this.syncComposerControls();
        this.renderTimeline();
      }
    }
    if (!this.disposed && rewoundText !== null && this.composerInput) {
      this.composerInput.value = rewoundText;
      this.autoResizeInput();
      this.composerInput.focus();
      const end = this.composerInput.value.length;
      this.composerInput.selectionStart = end;
      this.composerInput.selectionEnd = end;
    }
  }

  async forkFromTurn(turnMessageId) {
    if (!turnMessageId || this.isBusy()) {
      return;
    }
    this.clearArmedRewind();
    this.forking = true;
    this.syncComposerControls();
    this.renderTimeline({ preserveScroll: true });
    try {
      const res = await api.forkChatSession(this.sessionId, { turn_message_id: turnMessageId });
      if (this.disposed) {
        return;
      }
      if (res && res.session && this.callbacks.onSessionForked) {
        await this.callbacks.onSessionForked(res.session);
      }
    } catch (err) {
      if (this.disposed) {
        return;
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message || "Failed to fork conversation", "error");
      }
    } finally {
      this.forking = false;
      if (!this.disposed) {
        this.syncComposerControls();
        this.renderTimeline({ preserveScroll: true });
      }
    }
  }

  async interruptTurn() {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({ type: "interrupt" }));
      return;
    }
    try {
      await api.interruptSession(this.sessionId);
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    }
  }

  async resolveApproval(requestId, decision, { message = "", answers = null } = {}) {
    if (!requestId || this.submittingApprovals.has(requestId)) {
      return;
    }
    this.submittingApprovals.add(requestId);
    this.renderTimeline({ preserveScroll: true });
    try {
      await api.resolveApproval(this.sessionId, requestId, decision, { message, answers });
      if (this.disposed) {
        return;
      }
      this.pendingApprovals.delete(requestId);
      this.questionDrafts.delete(requestId);
      this.approvalFeedbackDrafts.delete(requestId);
    } catch (err) {
      if (this.disposed) {
        return;
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    } finally {
      this.submittingApprovals.delete(requestId);
      if (!this.disposed) {
        this.renderTimeline({ preserveScroll: true });
      }
    }
  }

  getQuestionDraftEntry(requestId, questionKey) {
    let draft = this.questionDrafts.get(requestId);
    if (!draft) {
      draft = {};
      this.questionDrafts.set(requestId, draft);
    }
    if (!draft[questionKey]) {
      draft[questionKey] = { selected: [], otherSelected: false, otherText: "" };
    }
    return draft[questionKey];
  }

  syncQuestionBlockSelectionClasses(blockEl, entry) {
    if (!blockEl) {
      return;
    }
    const selectedSet = new Set(Array.isArray(entry.selected) ? entry.selected : []);
    const inputs = blockEl.querySelectorAll('input[data-action="question-option"]');
    for (const input of inputs) {
      const isOther = input.dataset.isOther === "1";
      const isChecked = isOther ? Boolean(entry.otherSelected) : selectedSet.has(input.value);
      input.checked = isChecked;
      const optLabel = input.closest(".chat-question-option");
      if (optLabel) {
        optLabel.classList.toggle("is-selected", isChecked);
      }
    }
  }

  handleQuestionOptionChange(inputEl) {
    const reqId = inputEl.dataset.requestId;
    const qKey = inputEl.dataset.questionKey;
    if (!reqId || !qKey) {
      return;
    }
    const multi = inputEl.dataset.multi === "1";
    const isOther = inputEl.dataset.isOther === "1";
    const entry = this.getQuestionDraftEntry(reqId, qKey);
    if (multi) {
      if (isOther) {
        entry.otherSelected = Boolean(inputEl.checked);
      } else {
        const set = new Set(entry.selected);
        if (inputEl.checked) {
          set.add(inputEl.value);
        } else {
          set.delete(inputEl.value);
        }
        entry.selected = Array.from(set);
      }
    } else if (isOther) {
      entry.selected = [];
      entry.otherSelected = Boolean(inputEl.checked);
    } else {
      entry.selected = inputEl.checked ? [inputEl.value] : [];
      entry.otherSelected = false;
    }
    const blockEl = inputEl.closest(".chat-question-block");
    this.syncQuestionBlockSelectionClasses(blockEl, entry);
    if (isOther && entry.otherSelected && blockEl) {
      const otherInput = blockEl.querySelector('[data-action="question-other-input"]');
      if (otherInput) {
        otherInput.focus();
      }
    }
  }

  handleQuestionOtherInput(inputEl) {
    const reqId = inputEl.dataset.requestId;
    const qKey = inputEl.dataset.questionKey;
    if (!reqId || !qKey) {
      return;
    }
    const multi = inputEl.dataset.multi === "1";
    const entry = this.getQuestionDraftEntry(reqId, qKey);
    entry.otherText = inputEl.value;
    const hasText = Boolean(inputEl.value.trim());
    if (multi) {
      entry.otherSelected = hasText;
    } else if (hasText) {
      entry.selected = [];
      entry.otherSelected = true;
    }
    const blockEl = inputEl.closest(".chat-question-block");
    this.syncQuestionBlockSelectionClasses(blockEl, entry);
  }

  async submitQuestionApproval(requestId) {
    const ap = this.pendingApprovals.get(requestId);
    if (!ap || this.submittingApprovals.has(requestId)) {
      return;
    }
    const { answers, hasAnyAnswer } = buildQuestionAnswers(ap, this.questionDrafts.get(requestId) || {});
    if (!hasAnyAnswer) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast("Please select or enter an answer before submitting", "info");
      }
      return;
    }
    await this.resolveApproval(requestId, "allow", { answers });
  }

  checkNearBottom() {
    if (!this.timelineEl) {
      return true;
    }
    const distance =
      this.timelineEl.scrollHeight - this.timelineEl.scrollTop - this.timelineEl.clientHeight;
    return distance < 72;
  }

  scrollToBottom() {
    if (!this.timelineEl) {
      return;
    }
    this.timelineEl.scrollTop = this.timelineEl.scrollHeight;
  }

  toggleCardCollapseLocal(id, toggleBtn) {
    const groupEl = toggleBtn ? toggleBtn.closest(".chat-subagent-group") : null;
    if (groupEl && toggleBtn.closest(".chat-subagent-group-header")) {
      const wasOpen = groupEl.classList.contains("open");
      const nextOpen = !wasOpen;
      this.collapseState.set(id, nextOpen);
      groupEl.classList.toggle("open", nextOpen);
      toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      const bodyEl = groupEl.querySelector(":scope > .chat-subagent-group-body");
      if (bodyEl) {
        bodyEl.classList.toggle("hidden", !nextOpen);
        if (nextOpen) {
          this.media.renderMermaidBlocks(bodyEl);
        }
      }
      return;
    }

    const cardEl = toggleBtn ? toggleBtn.closest("[data-msg-id]") : null;
    if (!cardEl) {
      return;
    }
    const wasOpen = cardEl.classList.contains("open");
    const nextOpen = !wasOpen;

    if (cardEl.classList.contains("chat-subagent-card")) {
      const msg = this.messages.find((m) => m.id === id);
      const depth = Number(cardEl.dataset.subagentDepth || 0);
      const existingBody = cardEl.querySelector(":scope > .chat-subagent-body");
      if (nextOpen && !toggleBtn.querySelector(".chat-chevron")) {
        return;
      }
      this.collapseState.set(id, nextOpen);
      cardEl.classList.toggle("open", nextOpen);
      toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      if (existingBody) {
        existingBody.remove();
      }
      const key = msg && msg.metadata && (msg.metadata.tool_use_id || msg.metadata.item_id);
      const children = key ? this.lastSubagentChildrenByParentId.get(String(key)) || [] : [];
      if (nextOpen && msg) {
        for (const child of children) {
          this.setNestedHiddenIds(child, this.lastSubagentChildrenByParentId, false, depth + 1);
        }
        const bodyHtml = renderSubagentBodyHtml(
          msg,
          this.lastResultByToolUseId,
          this.lastSubagentChildrenByParentId,
          this.createCardRenderState(),
          { depth }
        );
        if (bodyHtml) {
          cardEl.insertAdjacentHTML("beforeend", bodyHtml);
          this.media.renderMermaidBlocks(cardEl);
        }
      } else {
        for (const child of children) {
          this.setNestedHiddenIds(child, this.lastSubagentChildrenByParentId, true, depth + 1);
        }
      }
      return;
    }

    const bodyEl = cardEl.querySelector(
      ':scope > .chat-tool-detail, :scope > [data-role="thinking-body"], :scope > [data-role="plan-body"], :scope > .chat-summary-details'
    );
    if (!bodyEl) {
      return;
    }
    this.collapseState.set(id, nextOpen);
    cardEl.classList.toggle("open", nextOpen);
    toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
    bodyEl.classList.toggle("hidden", !nextOpen);
    if (nextOpen) {
      this.media.renderMermaidBlocks(bodyEl);
      if (cardEl.classList.contains("chat-tool-card")) {
        const msg = this.messages.find((m) => m.id === id);
        if (msg && msg.kind === "tool_use" && msg.metadata && msg.metadata.output !== undefined) {
          this.patchToolOutputInPlace(msg);
        }
      }
    }
  }

  toggleTurnStepsLocal(foldId, toggleBtn) {
    const foldEl = toggleBtn ? toggleBtn.closest(".chat-turn-steps") : null;
    const wasOpen = toggleBtn && toggleBtn.getAttribute("aria-expanded") === "true";
    const nextOpen = !wasOpen;
    this.turnFoldOverrides.set(foldId, nextOpen);

    let matchedTurn = null;
    let matchedSeg = null;
    for (const turn of this.lastTurns) {
      for (const seg of turn.segments) {
        if (seg.foldId === foldId) {
          matchedTurn = turn;
          matchedSeg = seg;
          break;
        }
      }
      if (matchedSeg) {
        break;
      }
    }

    if (!foldEl || !matchedSeg || !matchedTurn) {
      this.renderTimeline({ preserveScroll: true });
      return;
    }

    foldEl.classList.toggle("open", nextOpen);
    toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
    const existingBody = foldEl.querySelector(":scope > .chat-turn-steps-body");
    if (existingBody) {
      existingBody.remove();
    }

    if (nextOpen) {
      for (const item of matchedSeg.intermediateItems) {
        this.setNestedHiddenIds(item, this.lastSubagentChildrenByParentId, false, 0);
      }
      const foldInfo = summarizeFoldItems(
        matchedSeg.intermediateItems,
        matchedSeg.turnSummaries,
        summarizeTurn,
        { isActive: matchedTurn.isActiveTurn }
      );
      const bodyHtml = this.renderFoldBodyHtml(matchedSeg, foldInfo);
      foldEl.insertAdjacentHTML("beforeend", bodyHtml);
      this.media.renderMermaidBlocks(foldEl);
    } else {
      for (const item of matchedSeg.intermediateItems) {
        this.setNestedHiddenIds(item, this.lastSubagentChildrenByParentId, true, 0);
      }
    }
    this.turnRail.render(this.lastTurns);
  }

  bindEvents() {
    this.timelineEl.addEventListener("scroll", () => {
      if (this.turnRail.isProgrammaticScrolling()) {
        return;
      }
      this.pinnedToBottom = this.checkNearBottom();
      this.turnRail.scheduleScrollSpy();
    });

    this.composerInput.addEventListener("input", () => {
      this.autoResizeInput();
      this.autocomplete.syncTriggers();
    });

    this.composerInput.addEventListener("click", () => {
      if (this.autocomplete.isOpen()) {
        this.autocomplete.syncTriggers();
      }
    });

    this.composerInput.addEventListener("keyup", (event) => {
      if (
        this.autocomplete.isOpen() &&
        (event.key === "ArrowLeft" || event.key === "ArrowRight" || event.key === "Home" || event.key === "End")
      ) {
        this.autocomplete.syncTriggers();
      }
    });

    this.composerInput.addEventListener("paste", (event) => {
      const data = event.clipboardData;
      if (!data) {
        return;
      }
      const imageFiles = [];
      if (data.items && data.items.length > 0) {
        for (const item of Array.from(data.items)) {
          if (item.kind === "file" && item.type && item.type.startsWith("image/")) {
            const file = item.getAsFile();
            if (file) {
              imageFiles.push(file);
            }
          }
        }
      }
      if (imageFiles.length === 0 && data.files && data.files.length > 0) {
        for (const file of Array.from(data.files)) {
          if (file && file.type && file.type.startsWith("image/")) {
            imageFiles.push(file);
          }
        }
      }
      if (imageFiles.length === 0) {
        return;
      }
      const plainText = data.getData("text/plain");
      if (!plainText) {
        event.preventDefault();
      }
      this.attachImageFiles(imageFiles);
    });

    if (this.composerCardEl) {
      const hasDraggedFiles = (event) =>
        Boolean(event.dataTransfer && Array.from(event.dataTransfer.types || []).includes("Files"));

      this.composerCardEl.addEventListener("dragenter", (event) => {
        if (!hasDraggedFiles(event)) {
          return;
        }
        event.preventDefault();
        this.dragDepth += 1;
        this.composerCardEl.classList.add("is-drag-over");
      });

      this.composerCardEl.addEventListener("dragover", (event) => {
        if (!hasDraggedFiles(event)) {
          return;
        }
        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
        this.composerCardEl.classList.add("is-drag-over");
      });

      this.composerCardEl.addEventListener("dragleave", (event) => {
        if (!hasDraggedFiles(event)) {
          return;
        }
        this.dragDepth = Math.max(0, this.dragDepth - 1);
        if (this.dragDepth === 0) {
          this.composerCardEl.classList.remove("is-drag-over");
        }
      });

      this.composerCardEl.addEventListener("drop", (event) => {
        if (!hasDraggedFiles(event)) {
          return;
        }
        event.preventDefault();
        this.dragDepth = 0;
        this.composerCardEl.classList.remove("is-drag-over");
        const droppedFiles = event.dataTransfer ? Array.from(event.dataTransfer.files || []) : [];
        if (droppedFiles.length > 0) {
          this.attachImageFiles(droppedFiles);
        }
      });
    }

    if (this.attachmentInputEl) {
      this.attachmentInputEl.addEventListener("change", () => {
        const picked = Array.from(this.attachmentInputEl.files || []);
        this.attachmentInputEl.value = "";
        if (picked.length > 0) {
          this.attachImageFiles(picked);
        }
      });
    }

    this.composerInput.addEventListener("keydown", (event) => {
      if (this.autocomplete.handleKeydown(event)) {
        return;
      }
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        this.submitFromComposer(this.session.status === "running" ? "steer" : "send");
      }
    });

    this.hostEl.addEventListener("change", (event) => {
      const optionInput = event.target.closest('input[data-action="question-option"]');
      if (optionInput) {
        this.handleQuestionOptionChange(optionInput);
      }
    });

    this.hostEl.addEventListener("input", (event) => {
      const otherInput = event.target.closest('[data-action="question-other-input"]');
      if (otherInput) {
        this.handleQuestionOtherInput(otherInput);
        return;
      }
      const feedbackInput = event.target.closest('[data-role="deny-feedback"]');
      if (feedbackInput && feedbackInput.dataset.requestId) {
        this.approvalFeedbackDrafts.set(feedbackInput.dataset.requestId, feedbackInput.value);
      }
    });

    this.hostEl.addEventListener("click", async (event) => {
      const shouldDisarmRewind = Boolean(
        this.armedRewindId && !event.target.closest('[data-action="rewind-message"]')
      );
      if (this.modelPicker.isOpen() && !event.target.closest(".chat-model-picker")) {
        this.modelPicker.close();
      }
      if (this.permMenuOpen && !event.target.closest(".chat-perm-picker")) {
        this.closePermissionMenu();
      }
      if (this.autocomplete.isOpen() && !event.target.closest(".chat-composer-dock")) {
        this.autocomplete.closeAll();
      }
      let rewindDisarmed = false;
      try {
        const mermaidToggle = event.target.closest('[data-action="toggle-mermaid-source"]');
        if (mermaidToggle) {
          this.media.toggleMermaidSource(mermaidToggle);
          return;
        }

        const copyBtn = event.target.closest('[data-action="copy-code"]');
        if (copyBtn) {
          const block = copyBtn.closest(".md-code-block, .md-mermaid-block");
          const codeEl = block ? block.querySelector("code") : null;
          const textToCopy =
            block && block.dataset.mermaidSource !== undefined
              ? block.dataset.mermaidSource
              : codeEl
                ? codeEl.textContent || ""
                : null;
          if (textToCopy !== null) {
            copyTextToClipboard(textToCopy).then(() => {
              copyBtn.textContent = "Copied";
              window.setTimeout(() => {
                copyBtn.textContent = "Copy";
              }, 1400);
            });
          }
          return;
        }

        const rewindBtn = event.target.closest('[data-action="rewind-message"]');
        if (rewindBtn) {
          const msgId = rewindBtn.dataset.messageId;
          if (msgId && !rewindBtn.disabled) {
            if (this.armedRewindId === msgId) {
              this.clearArmedRewind();
              this.rewindToMessage(msgId);
            } else {
              this.armRewind(msgId);
            }
          }
          return;
        }

        const forkBtn = event.target.closest('[data-action="fork-turn"]');
        if (forkBtn) {
          const turnMsgId = forkBtn.dataset.turnMessageId;
          if (turnMsgId && !forkBtn.disabled) {
            this.forkFromTurn(turnMsgId);
          }
          return;
        }

        const openParentBtn = event.target.closest('[data-action="open-parent-session"]');
        if (openParentBtn) {
          event.stopPropagation();
          const parentSessionId = openParentBtn.dataset.sessionId || this.session.parent_session_id;
          if (parentSessionId && this.callbacks.onOpenSession) {
            this.callbacks.onOpenSession(parentSessionId);
          }
          return;
        }

        const openSenderBtn = event.target.closest('[data-action="open-sender-session"]');
        if (openSenderBtn) {
          event.stopPropagation();
          const senderSessionId = openSenderBtn.dataset.sessionId;
          if (senderSessionId && this.callbacks.onOpenSession) {
            this.callbacks.onOpenSession(senderSessionId);
          }
          return;
        }

        const openDispatchBtn = event.target.closest('[data-action="open-dispatched-session"]');
        if (openDispatchBtn) {
          event.stopPropagation();
          const childSessionId = openDispatchBtn.dataset.sessionId;
          if (childSessionId && this.callbacks.onOpenSession) {
            this.callbacks.onOpenSession(childSessionId);
          }
          return;
        }

        const fileBtn = event.target.closest('[data-action="open-file"]');
        if (fileBtn) {
          event.stopPropagation();
          const filePath = fileBtn.dataset.path;
          const lineStart = fileBtn.dataset.lineStart ? Number(fileBtn.dataset.lineStart) : null;
          const lineEnd = fileBtn.dataset.lineEnd ? Number(fileBtn.dataset.lineEnd) : lineStart;
          if (filePath && this.callbacks.onOpenFile) {
            this.callbacks.onOpenFile(this.session.worktree_id, filePath, { lineStart, lineEnd });
          }
          return;
        }

        const turnStepsToggle = event.target.closest('[data-action="toggle-turn-steps"]');
        if (turnStepsToggle) {
          const foldId = turnStepsToggle.dataset.foldId;
          if (foldId) {
            this.toggleTurnStepsLocal(foldId, turnStepsToggle);
          }
          return;
        }

        const toggleBtn = event.target.closest('[data-action="toggle-collapse"]');
        if (toggleBtn) {
          const id = toggleBtn.dataset.collapseId;
          if (id) {
            this.toggleCardCollapseLocal(id, toggleBtn);
          }
          return;
        }

        const todoToggle = event.target.closest('[data-action="toggle-todo-dock"]');
        if (todoToggle) {
          this.todoDockExpanded = !this.todoDockExpanded;
          this.renderTodoDock();
          return;
        }

        const submitQuestionBtn = event.target.closest('[data-action="submit-question"]');
        if (submitQuestionBtn) {
          const reqId = submitQuestionBtn.dataset.requestId;
          if (reqId && !submitQuestionBtn.disabled) {
            await this.submitQuestionApproval(reqId);
          }
          return;
        }

        const denyApprovalBtn = event.target.closest('[data-action="deny-approval"]');
        if (denyApprovalBtn) {
          const reqId = denyApprovalBtn.dataset.requestId;
          if (reqId && !denyApprovalBtn.disabled) {
            await this.resolveApproval(reqId, "deny", { message: "Cancelled by user" });
          }
          return;
        }

        const approvalBtn = event.target.closest('[data-action="resolve-approval"]');
        if (approvalBtn) {
          const reqId = approvalBtn.dataset.requestId;
          const decision = approvalBtn.dataset.decision;
          if (reqId && decision && !approvalBtn.disabled) {
            let feedback = "";
            if (decision === "deny") {
              const card = approvalBtn.closest(".chat-approval-card");
              const feedbackEl = card ? card.querySelector('[data-role="deny-feedback"]') : null;
              feedback = feedbackEl
                ? feedbackEl.value.trim()
                : String(this.approvalFeedbackDrafts.get(reqId) || "").trim();
            }
            await this.resolveApproval(reqId, decision, { message: feedback });
          }
          return;
        }

        const jumpTurnBtn = event.target.closest('[data-action="jump-turn"]');
        if (jumpTurnBtn) {
          event.stopPropagation();
          if (shouldDisarmRewind && this.armedRewindId) {
            this.clearArmedRewind({ rerender: true });
            rewindDisarmed = true;
          }
          const turnId = jumpTurnBtn.dataset.turnId;
          if (turnId) {
            this.turnRail.jumpToTurn(turnId);
            if (typeof jumpTurnBtn.blur === "function") {
              jumpTurnBtn.blur();
            }
          }
          return;
        }

        const toggleAllBtn = event.target.closest('[data-action="toggle-all-turn-steps"]');
        if (toggleAllBtn) {
          event.stopPropagation();
          const shouldExpand = toggleAllBtn.dataset.expand === "1";
          this.toggleAllTurnSteps(shouldExpand);
          return;
        }

        const previewImg = event.target.closest('[data-action="preview-image"]');
        if (previewImg) {
          event.stopPropagation();
          const src = previewImg.dataset.src || previewImg.getAttribute("src") || "";
          const filename = previewImg.dataset.filename || previewImg.getAttribute("alt") || "Image";
          if (src) {
            openImageLightbox(src, filename, this.sessionId);
          }
          return;
        }

        const removeAttBtn = event.target.closest('[data-action="remove-attachment"]');
        if (removeAttBtn) {
          event.stopPropagation();
          const tempId = removeAttBtn.dataset.tempId;
          if (tempId) {
            this.removePendingAttachment(tempId);
          }
          return;
        }

        const attachBtn = event.target.closest('[data-action="attach-image"]');
        if (attachBtn) {
          if (!this.rewinding && !this.forking && this.attachmentInputEl) {
            this.attachmentInputEl.click();
          }
          return;
        }

        const slashTriggerBtn = event.target.closest('[data-action="trigger-slash"]');
        if (slashTriggerBtn) {
          if (this.rewinding || this.forking) {
            return;
          }
          this.autocomplete.triggerSlash();
          return;
        }

        const triggerBtn = event.target.closest('[data-action="trigger-mention"]');
        if (triggerBtn) {
          if (this.rewinding || this.forking) {
            return;
          }
          this.autocomplete.triggerMention();
          return;
        }

        const permToggle = event.target.closest('[data-action="toggle-permission-menu"]');
        if (permToggle) {
          event.stopPropagation();
          this.togglePermissionMenu();
          return;
        }

        const pickPermBtn = event.target.closest('[data-action="pick-permission"]');
        if (pickPermBtn) {
          event.stopPropagation();
          await this.selectPermissionMode(pickPermBtn.dataset.permValue || "");
          return;
        }

        const modelToggle = event.target.closest('[data-action="toggle-model-menu"]');
        if (modelToggle) {
          event.stopPropagation();
          this.modelPicker.toggle();
          return;
        }

        const pickModelBtn = event.target.closest('[data-action="pick-model"]');
        if (pickModelBtn) {
          event.stopPropagation();
          await this.modelPicker.selectModel(pickModelBtn.dataset.model ?? "");
          return;
        }

        const pickEffortBtn = event.target.closest('[data-action="pick-effort"]');
        if (pickEffortBtn) {
          event.stopPropagation();
          await this.modelPicker.selectReasoningEffort(pickEffortBtn.dataset.effort ?? "");
          return;
        }

        const applyCustomModelBtn = event.target.closest('[data-action="apply-custom-model"]');
        if (applyCustomModelBtn) {
          event.stopPropagation();
          await this.modelPicker.applyCustomModelFromInput();
          return;
        }

        const steerBtn = event.target.closest('[data-action="steer"]');
        if (steerBtn) {
          if (steerBtn.disabled) {
            return;
          }
          await this.submitFromComposer("steer");
          return;
        }

        const submitBtn = event.target.closest('[data-role="submit-btn"]');
        if (submitBtn) {
          if (this.rewinding || this.forking || submitBtn.disabled) {
            return;
          }
          if (this.isTurnActive()) {
            await this.interruptTurn();
            return;
          }
          await this.submitFromComposer("send");
        }
      } finally {
        if (shouldDisarmRewind && !rewindDisarmed && this.armedRewindId) {
          this.clearArmedRewind({ rerender: true });
        }
      }
    });
  }

  setConnectionState(nextState) {
    this.connectionState = nextState;
    if (this.callbacks.onConnectionState) {
      this.callbacks.onConnectionState(this.sessionId, nextState);
    }
  }

  connect() {
    if (this.disposed) {
      return;
    }
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }

    const isReconnect = this.reconnectAttempt > 0;
    this.setConnectionState(isReconnect ? "reconnecting" : "connecting");

    let didOpen = false;
    const ws = new WebSocket(buildWsUrl(`/ws/chat/${encodeURIComponent(this.sessionId)}`));
    this.ws = ws;

    ws.onopen = () => {
      if (this.disposed || this.ws !== ws) {
        ws.close();
        return;
      }
      didOpen = true;
      this.reconnectAttempt = 0;
      this.consecutiveFailedOpens = 0;
      this.setConnectionState("connected");
    };

    ws.onmessage = (event) => {
      if (this.disposed || this.ws !== ws) {
        return;
      }
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      this.handleWsEvent(msg);
    };

    ws.onerror = () => {};

    ws.onclose = (event) => {
      if (this.disposed || this.ws !== ws) {
        return;
      }
      this.ws = null;

      if (event.code === 4001 || event.code === 4004 || event.code === 1008) {
        this.setConnectionState("closed");
        return;
      }
      if (this.session.status === "exited" && event.code === 1000) {
        this.setConnectionState("closed");
        return;
      }

      if (!didOpen && event.code === 1006) {
        this.consecutiveFailedOpens += 1;
        if (this.consecutiveFailedOpens >= MAX_CONSECUTIVE_FAILED_OPENS) {
          this.setConnectionState("closed");
          checkWsFailureRecovery(
            this.consecutiveFailedOpens,
            MAX_CONSECUTIVE_FAILED_OPENS,
            this.callbacks.onAuthExpired,
            {
              isAborted: () => this.disposed,
              sessionId: this.sessionId,
              onSessionMissing: this.callbacks.onSessionMissing,
            }
          );
          return;
        }
      }

      const delay = computeWsBackoffMs(this.reconnectAttempt);
      this.reconnectAttempt += 1;
      this.setConnectionState("reconnecting");
      this.reconnectTimer = window.setTimeout(() => {
        this.connect();
      }, delay);
    };
  }

  upsertMessage(incoming) {
    const next = { ...incoming };
    const existingIdx = this.messages.findIndex((m) => m.id === next.id);
    const nextSeq = Number(next.seq);
    const hasNextSeq = next.seq !== undefined && next.seq !== null && Number.isFinite(nextSeq);
    if (existingIdx >= 0) {
      const prev = this.messages[existingIdx];
      const prevSeq = Number(prev.seq);
      const sameOrder =
        !hasNextSeq ||
        (prev.seq !== undefined && prev.seq !== null && Number.isFinite(prevSeq) && prevSeq === nextSeq);
      if (sameOrder) {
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
      if (prev.seq !== undefined && prev.seq !== null && Number.isFinite(prevSeq) && prevSeq > nextSeq) {
        insertAt -= 1;
      } else {
        break;
      }
    }
    this.messages.splice(insertAt, 0, next);
  }

  handleWsEvent(event) {
    if (event.type === "snapshot") {
      this.clearArmedRewind();
      if (event.session) {
        this.session = { ...this.session, ...event.session };
      }
      this.messages = Array.isArray(event.messages) ? event.messages.map((m) => ({ ...m })) : [];
      this.pendingApprovals.clear();
      const activeReqIds = new Set();
      for (const ap of event.pending_approvals || []) {
        if (ap && ap.request_id && ap.status !== "resolved") {
          this.pendingApprovals.set(ap.request_id, ap);
          activeReqIds.add(ap.request_id);
        }
      }
      for (const reqId of Array.from(this.questionDrafts.keys())) {
        if (!activeReqIds.has(reqId)) {
          this.questionDrafts.delete(reqId);
        }
      }
      for (const reqId of Array.from(this.approvalFeedbackDrafts.keys())) {
        if (!activeReqIds.has(reqId)) {
          this.approvalFeedbackDrafts.delete(reqId);
        }
      }
      this.contextUsage = normalizeContextUsage(event.context_usage);
      this.activity =
        this.session.status === "idle" || this.session.status === "exited"
          ? ""
          : typeof event.activity === "string"
            ? event.activity.trim()
            : "";
      this.todos = Array.isArray(event.todos) ? event.todos : [];
      this.todosExplanation = typeof event.todos_explanation === "string" ? event.todos_explanation : "";
      this.renderParentBreadcrumb();
      this.syncComposerControls();
      this.renderContextUsage();
      this.renderTodoDock();
      this.renderTimeline();
      if (event.session && this.callbacks.onSessionUpdated) {
        this.callbacks.onSessionUpdated(this.session);
      }
      return;
    }

    if (event.type === "activity") {
      this.activity = String(event.activity || "").trim();
      this.patchWorkingActivityInPlace();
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
        this.syncComposerControls();
      }
      this.renderTimeline();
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
        this.patchToolOutputInPlace(target);
        if (this.pinnedToBottom) {
          this.scrollToBottom();
        }
        return;
      }
      if (!this.patchMessageInPlace(target)) {
        this.renderTimeline();
      } else if (this.pinnedToBottom) {
        this.scrollToBottom();
      }
      return;
    }

    if (event.type === "approval_request" && event.approval && event.approval.request_id) {
      this.pendingApprovals.set(event.approval.request_id, event.approval);
      this.renderTimeline();
      return;
    }

    if (event.type === "approval_resolved" && event.request_id) {
      this.pendingApprovals.delete(event.request_id);
      this.submittingApprovals.delete(event.request_id);
      this.questionDrafts.delete(event.request_id);
      this.approvalFeedbackDrafts.delete(event.request_id);
      this.renderTimeline();
      return;
    }

    if (event.type === "status") {
      this.session.status = event.status || "idle";
      this.session.exit_code = event.exit_code ?? null;
      if (this.session.status === "idle" || this.session.status === "exited") {
        this.activity = "";
      }
      if (this.isTurnActive()) {
        this.clearArmedRewind();
      }
      this.syncComposerControls();
      if (this.callbacks.onStatus) {
        this.callbacks.onStatus(this.sessionId, this.session.status, this.session.exit_code);
      }
      this.renderTimeline();
      return;
    }

    if (event.type === "session_updated" && event.session) {
      this.session = { ...this.session, ...event.session };
      this.renderParentBreadcrumb();
      this.syncComposerControls();
      if (this.callbacks.onSessionUpdated) {
        this.callbacks.onSessionUpdated(this.session);
      }
      return;
    }

    if (event.type === "error" && event.error && this.callbacks.onToast) {
      this.callbacks.onToast(String(event.error), "error");
    }
  }

  patchWorkingActivityInPlace() {
    if (!this.timelineEl) {
      return;
    }
    const labelEl = this.timelineEl.querySelector('.chat-working-row [data-role="working-label"]');
    if (labelEl) {
      labelEl.textContent = this.activity || "Working...";
    }
  }

  syncDispatchCardStatus(childSessionId, status) {
    if (!this.timelineEl || !childSessionId) {
      return;
    }
    const cards = this.timelineEl.querySelectorAll(
      `.chat-dispatch-card[data-child-session-id="${CSS.escape(childSessionId)}"]`
    );
    if (cards.length === 0) {
      return;
    }
    const meta = status ? getDispatchStatusMeta(status) : null;
    for (const card of cards) {
      const rightEl = card.querySelector(".chat-dispatch-right");
      if (!rightEl) {
        continue;
      }
      let pillEl = rightEl.querySelector(".chat-dispatch-status");
      if (!meta) {
        if (pillEl) {
          pillEl.remove();
        }
        continue;
      }
      if (!pillEl) {
        pillEl = document.createElement("span");
        pillEl.dataset.role = "dispatch-status";
        pillEl.dataset.testid = "dispatch-status-pill";
        const openBtn = rightEl.querySelector(".chat-dispatch-open-btn");
        if (openBtn) {
          rightEl.insertBefore(pillEl, openBtn);
        } else {
          rightEl.appendChild(pillEl);
        }
      }
      pillEl.className = `chat-dispatch-status status-${meta.status}`;
      pillEl.textContent = meta.label;
    }
  }

  syncAllDispatchCardStatuses() {
    if (!this.timelineEl || typeof this.callbacks.getSessionById !== "function") {
      return;
    }
    const cards = this.timelineEl.querySelectorAll(".chat-dispatch-card[data-child-session-id]");
    for (const card of cards) {
      const childId = card.dataset.childSessionId;
      if (!childId) {
        continue;
      }
      const childSession = this.callbacks.getSessionById(childId);
      this.syncDispatchCardStatus(childId, childSession ? childSession.status : null);
    }
  }

  patchToolOutputInPlace(msg) {
    if (!this.timelineEl || this.hiddenMessageIds.has(msg.id)) {
      return;
    }
    const cardEl = this.timelineEl.querySelector(`[data-msg-id="${CSS.escape(msg.id)}"]`);
    if (!cardEl || !cardEl.classList.contains("open")) {
      return;
    }
    const outputText = String((msg.metadata && msg.metadata.output) || "");
    let outputEl = cardEl.querySelector('[data-role="tool-output"]');
    if (!outputEl) {
      if (cardEl.classList.contains("chat-subagent-card")) {
        const resultEl = cardEl.querySelector(":scope > .chat-subagent-body .chat-subagent-result");
        if (resultEl) {
          resultEl.innerHTML = renderMarkdown(outputText);
          this.media.renderMermaidBlocks(resultEl);
        }
        return;
      }
      const detailEl = cardEl.querySelector(":scope > .chat-tool-detail");
      if (!detailEl) {
        return;
      }
      const section = document.createElement("div");
      section.className = "chat-tool-section";
      section.dataset.role = "tool-output-section";
      section.innerHTML = `<div class="chat-tool-section-label">Output</div><pre class="chat-tool-pre" data-role="tool-output"></pre>`;
      detailEl.appendChild(section);
      outputEl = section.querySelector('[data-role="tool-output"]');
    }
    if (outputEl) {
      outputEl.textContent = outputText;
      if (msg.metadata && msg.metadata.output_truncated) {
        const sectionEl = outputEl.closest('[data-role="tool-output-section"]') || outputEl.parentElement;
        if (sectionEl && !sectionEl.querySelector(".chat-tool-truncated")) {
          const note = document.createElement("div");
          note.className = "chat-tool-truncated";
          note.dataset.testid = "chat-output-truncated";
          note.textContent = "Output truncated (showing tail)";
          sectionEl.appendChild(note);
        }
      }
    }
  }

  patchMessageInPlace(msg) {
    if (!this.timelineEl) {
      return false;
    }
    if (this.hiddenMessageIds.has(msg.id)) {
      return true;
    }
    const selector = `[data-msg-id="${CSS.escape(msg.id)}"]`;
    const el = this.timelineEl.querySelector(selector);
    if (!el) {
      return false;
    }
    if (msg.kind === "text" && msg.role === "assistant") {
      const prose = el.querySelector('[data-role="prose"]');
      if (prose) {
        prose.innerHTML = renderMarkdown(msg.content || "");
        this.media.renderMermaidBlocks(prose);
        return true;
      }
    }
    if (msg.kind === "thinking") {
      const body = el.querySelector('[data-role="thinking-body"]');
      if (body) {
        body.innerHTML = renderMarkdown(msg.content || "");
        this.media.renderMermaidBlocks(body);
        return true;
      }
    }
    if (msg.kind === "plan") {
      const body = el.querySelector('[data-role="plan-body"]');
      if (body) {
        body.innerHTML = renderMarkdown(msg.content || "");
        this.media.renderMermaidBlocks(body);
        return true;
      }
    }
    return false;
  }

  isFoldOpen(foldId, isActiveTurn) {
    if (this.turnFoldOverrides.has(foldId)) {
      return Boolean(this.turnFoldOverrides.get(foldId));
    }
    return Boolean(isActiveTurn);
  }

  toggleAllTurnSteps(shouldExpand) {
    for (const turn of this.lastTurns) {
      for (const fid of turn.foldableIds) {
        this.turnFoldOverrides.set(fid, Boolean(shouldExpand));
      }
    }
    this.renderTimeline({ preserveScroll: true });
  }

  setNestedHiddenIds(msg, subagentChildrenByParentId, hidden, depth = 0) {
    if (!msg) {
      return;
    }
    if (hidden) {
      this.hiddenMessageIds.add(msg.id);
    } else {
      this.hiddenMessageIds.delete(msg.id);
    }
    if (!subagentChildrenByParentId || depth >= 4) {
      return;
    }
    const meta = msg.metadata || {};
    const key = meta.tool_use_id || meta.item_id;
    if (!key) {
      return;
    }
    const children = subagentChildrenByParentId.get(String(key));
    if (!Array.isArray(children)) {
      return;
    }
    for (const child of children) {
      this.setNestedHiddenIds(child, subagentChildrenByParentId, hidden, depth + 1);
    }
  }

  renderFoldBodyHtml(seg, foldInfo) {
    const cardState = this.createCardRenderState();
    return `<div class="chat-turn-steps-body" data-testid="chat-turn-steps-body">
      ${renderGroupedIntermediateItemsHtml(
        seg.intermediateItems,
        this.lastResultByToolUseId,
        cardState,
        {
          subagentChildrenByParentId: this.lastSubagentChildrenByParentId,
          groupPrefix: seg.foldId,
        }
      )}
      ${
        foldInfo.details.length > 0
          ? `<div class="chat-summary-details">${foldInfo.details.map((d) => `<span>${escapeHtml(d)}</span>`).join("")}</div>`
          : ""
      }
    </div>`;
  }

  renderTimeline({ preserveScroll = false } = {}) {
    if (!this.timelineEl) {
      return;
    }
    const prevScrollTop = this.timelineEl.scrollTop;
    const shouldStick = !preserveScroll && this.pinnedToBottom;
    const approvalsList = Array.from(this.pendingApprovals.values());

    if (this.messages.length === 0 && approvalsList.length === 0) {
      this.hiddenMessageIds.clear();
      this.lastTurns = [];
      this.lastResultByToolUseId = new Map();
      this.lastSubagentChildrenByParentId = new Map();
      this.wasLastTurnActive = false;
      this.lastActiveTurnId = "";
      this.turnFoldOverrides.clear();
      this.turnRail.render([]);
      const agentName =
        this.session.agent_type === "claude"
          ? "Claude Code"
          : this.session.agent_type === "codex"
            ? "Codex"
            : this.session.agent_type || "Agent";
      const runningHtml =
        this.session.status === "running"
          ? `<div class="chat-working-row" data-testid="chat-working-indicator">${SPINNER_SVG}<span data-role="working-label">${escapeHtml(this.activity || "Working...")}</span></div>`
          : "";
      this.timelineEl.innerHTML = `
        <div class="chat-empty-state">
          <div class="chat-empty-title">${escapeHtml(this.session.title || agentName)}</div>
          <p class="chat-empty-desc">
            Native ${escapeHtml(agentName)} structured chat. Ask a question or type <code>@</code> to reference worktree files.
          </p>
          ${runningHtml}
        </div>
      `;
      return;
    }

    const { turns, resultByToolUseId, subagentChildrenByParentId } = groupMessagesIntoTurns(
      this.messages,
      { isActiveSession: this.isTurnActive() }
    );

    const lastTurn = turns.length > 0 ? turns[turns.length - 1] : null;
    const nowLastTurnActive = Boolean(lastTurn && lastTurn.isActiveTurn);
    if (
      this.wasLastTurnActive &&
      this.lastActiveTurnId &&
      (!nowLastTurnActive || !lastTurn || lastTurn.id !== this.lastActiveTurnId)
    ) {
      const completedPrefix = `${this.lastActiveTurnId}:steps:`;
      for (const [fid, val] of Array.from(this.turnFoldOverrides.entries())) {
        if (fid.startsWith(completedPrefix) && val === true) {
          this.turnFoldOverrides.delete(fid);
        }
      }
    }
    this.wasLastTurnActive = nowLastTurnActive;
    this.lastActiveTurnId = nowLastTurnActive && lastTurn ? lastTurn.id : "";

    const validFoldIds = new Set();
    for (const turn of turns) {
      for (const fid of turn.foldableIds) {
        validFoldIds.add(fid);
      }
    }
    for (const fid of Array.from(this.turnFoldOverrides.keys())) {
      if (!validFoldIds.has(fid)) {
        this.turnFoldOverrides.delete(fid);
      }
    }

    this.lastTurns = turns;
    this.lastResultByToolUseId = resultByToolUseId;
    this.lastSubagentChildrenByParentId = subagentChildrenByParentId;
    this.hiddenMessageIds.clear();

    const userCtx = this.getUserCardContext();
    const cardState = this.createCardRenderState();
    const parts = [];

    for (let turnIdx = 0; turnIdx < turns.length; turnIdx += 1) {
      const turn = turns[turnIdx];
      const isLastTurn = turnIdx === turns.length - 1;
      const turnParts = [];
      if (turn.userMessage) {
        turnParts.push(
          renderUserMessageHtml(turn.userMessage, {
            ...userCtx,
            senderBadgeHtml: this.buildSenderBadgeHtml(turn.userMessage),
          })
        );
      }

      for (const seg of turn.segments) {
        if (seg.steeredUser) {
          turnParts.push(
            renderUserMessageHtml(seg.steeredUser, {
              ...userCtx,
              senderBadgeHtml: this.buildSenderBadgeHtml(seg.steeredUser),
            })
          );
        }

        if (seg.intermediateItems.length > 0) {
          const isOpen = this.isFoldOpen(seg.foldId, turn.isActiveTurn);
          const foldInfo = summarizeFoldItems(
            seg.intermediateItems,
            seg.turnSummaries,
            summarizeTurn,
            { isActive: turn.isActiveTurn }
          );
          if (!isOpen) {
            for (const item of seg.intermediateItems) {
              this.setNestedHiddenIds(item, subagentChildrenByParentId, true, 0);
            }
          }
          const bodyHtml = isOpen ? this.renderFoldBodyHtml(seg, foldInfo) : "";

          turnParts.push(`
            <div class="chat-turn-steps${isOpen ? " open" : ""}" data-fold-id="${escapeHtml(seg.foldId)}" data-testid="chat-turn-steps">
              <button
                type="button"
                class="chat-turn-steps-toggle"
                data-action="toggle-turn-steps"
                data-fold-id="${escapeHtml(seg.foldId)}"
                data-testid="chat-turn-steps-toggle"
                aria-expanded="${isOpen ? "true" : "false"}"
              >
                ${CHEVRON_SVG}
                <span class="chat-turn-steps-label">${escapeHtml(foldInfo.label)}</span>
              </button>
              ${bodyHtml}
            </div>
          `);
        }

        for (const dispatchMsg of seg.dispatches || []) {
          turnParts.push(renderMessageItemHtml(dispatchMsg, resultByToolUseId, cardState));
        }
        for (const finalMsg of seg.finalMessages) {
          turnParts.push(
            renderMessageItemHtml(finalMsg, resultByToolUseId, cardState, { subagentChildrenByParentId })
          );
        }
        for (const noticeMsg of seg.notices || []) {
          turnParts.push(renderMessageItemHtml(noticeMsg, resultByToolUseId, cardState));
        }
        for (const errMsg of seg.errors) {
          turnParts.push(renderMessageItemHtml(errMsg, resultByToolUseId, cardState));
        }
        for (const sumMsg of seg.standaloneSummaries) {
          turnParts.push(renderMessageItemHtml(sumMsg, resultByToolUseId, cardState));
        }
      }

      if (turn.userMessage && !turn.isActiveTurn) {
        const forkDisabled = this.isBusy();
        const forkTitle = this.isTurnActive()
          ? "Stop the current turn before forking"
          : this.forking
            ? "Forking conversation..."
            : this.rewinding
              ? "Rewinding conversation..."
              : "Fork a new session from after this turn";
        turnParts.push(`
          <div class="chat-turn-footer${isLastTurn ? " is-latest" : ""}">
            <button
              type="button"
              class="chat-fork-btn"
              data-action="fork-turn"
              data-turn-message-id="${escapeHtml(turn.userMessage.id)}"
              data-testid="chat-fork-btn"
              title="${escapeHtml(forkTitle)}"
              ${forkDisabled ? "disabled" : ""}
            >${FORK_ICON_SVG}<span>${this.forking ? "Forking..." : "Fork"}</span></button>
          </div>
        `);
      }

      parts.push(`
        <section
          class="chat-turn${turn.isActiveTurn ? " is-active-turn" : ""}"
          data-turn-id="${escapeHtml(turn.id)}"
          data-turn-index="${turn.index}"
          data-testid="chat-turn"
        >
          ${turnParts.join("")}
        </section>
      `);
    }

    for (const ap of approvalsList) {
      parts.push(
        renderPendingCardHtml(ap, {
          busy: this.submittingApprovals.has(ap.request_id),
          questionDraft: this.questionDrafts.get(ap.request_id) || null,
          feedbackText: this.approvalFeedbackDrafts.get(ap.request_id) || "",
        })
      );
    }

    if (this.session.status === "running" && approvalsList.length === 0) {
      parts.push(
        `<div class="chat-working-row" data-testid="chat-working-indicator">${SPINNER_SVG}<span data-role="working-label">${escapeHtml(this.activity || "Working...")}</span></div>`
      );
    }

    this.timelineEl.innerHTML = `<div class="chat-timeline-inner">${parts.join("")}</div>`;
    this.turnRail.render(turns);
    this.media.renderMermaidBlocks(this.timelineEl);

    if (preserveScroll) {
      this.timelineEl.scrollTop = prevScrollTop;
      this.pinnedToBottom = this.checkNearBottom();
    } else if (shouldStick) {
      this.scrollToBottom();
    }
    this.turnRail.scheduleScrollSpy();
  }

  setTheme(themeName) {
    this.theme = themeName === "light" ? "light" : "dark";
    this.media.renderMermaidBlocks(this.timelineEl);
  }

  dispose() {
    this.disposed = true;
    closeActiveImageLightbox(this.sessionId);
    this.clearArmedRewind();
    if (this.autocomplete) {
      this.autocomplete.dispose();
    }
    if (this.modelPicker) {
      this.modelPicker.dispose();
    }
    if (this.turnRail) {
      this.turnRail.dispose();
    }
    if (this.boundOutsideClick) {
      document.removeEventListener("mousedown", this.boundOutsideClick);
      this.boundOutsideClick = null;
    }
    if (this.boundDocumentKeyDown) {
      document.removeEventListener("keydown", this.boundDocumentKeyDown);
      this.boundDocumentKeyDown = null;
    }
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.ws) {
      try {
        this.ws.close(1000);
      } catch {}
      this.ws = null;
    }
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
    for (const pane of this.panes.values()) {
      pane.setTheme(this.theme);
    }
  }

  mount(session, container) {
    const pane = this.ensure(session);
    pane.mount(container);
    return pane;
  }

  updateSession(session) {
    const pane = this.panes.get(session.id);
    if (pane) {
      pane.updateSession(session);
    }
  }

  syncDispatchCardStatus(childSessionId, status) {
    for (const pane of this.panes.values()) {
      pane.syncDispatchCardStatus(childSessionId, status);
    }
  }

  syncAllDispatchCardStatuses() {
    for (const pane of this.panes.values()) {
      pane.syncAllDispatchCardStatuses();
    }
  }

  syncAllLineage() {
    for (const pane of this.panes.values()) {
      pane.syncLineage();
    }
  }

  refreshSlashMenus() {
    for (const pane of this.panes.values()) {
      pane.refreshSlashMenu();
    }
  }

  focus(sessionId) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      pane.focus();
    }
  }

  insertText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      pane.insertText(text, options);
      return true;
    }
    return false;
  }

  sendText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      return pane.sendText(text, options);
    }
    return Promise.resolve(false);
  }

  steerText(sessionId, text, options = {}) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      return pane.steerText(text, options);
    }
    return Promise.resolve(false);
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
      if (!keep.has(sid)) {
        this.dispose(sid);
      }
    }
  }

  disposeAll() {
    closeActiveImageLightbox();
    for (const pane of this.panes.values()) {
      pane.dispose();
    }
    this.panes.clear();
  }
}
