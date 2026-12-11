import { api } from "./api.js";
import { buildQuestionAnswers, renderPendingCardHtml } from "./chat_approval_cards.js";
import {
  getDispatchStatusMeta,
  renderMessageItemHtml,
  renderUserMessageHtml,
  summarizeTurn,
} from "./chat_cards.js";
import { ChatMediaController } from "./chat_media.js";
import { TurnRailController } from "./chat_rail.js";
import { renderGroupedIntermediateItemsHtml, renderSubagentBodyHtml } from "./chat_subagent_cards.js";
import {
  getToolPairingKey,
  groupMessagesIntoTurns,
  isSteeredUserMessage,
  summarizeFoldItems,
} from "./chat_turns.js";
import { CHEVRON_SVG, FORK_ICON_SVG, SPINNER_SVG } from "./icons.js";
import { escapeHtml, renderMarkdown } from "./markdown.js";
import { formatAgentLabel, getDocumentTheme } from "./ui_utils.js";

export class ChatTimelineController {
  constructor(opts) {
    this.opts = opts;
    this.hostEl = opts.hostEl;
    this.sessionId = opts.sessionId;
    this.pendingApprovals = new Map();
    this.submittingApprovals = new Set();
    this.questionDrafts = new Map();
    this.approvalFeedbackDrafts = new Map();
    this.collapseState = new Map();
    this.turnFoldOverrides = new Map();
    this.hiddenMessageIds = new Set();
    this.lastTurns = [];
    this.lastResultByToolUseId = new Map();
    this.lastSubagentChildrenByParentId = new Map();
    this.wasLastTurnActive = false;
    this.lastActiveTurnId = "";
    this.pinnedToBottom = true;
    this.lastScrollTop = 0;
    this.rewinding = false;
    this.forking = false;
    this.armedRewindId = "";
    this.armedRewindTimer = null;

    this.parentBarEl = this.hostEl.querySelector('[data-role="parent-bar"]');
    this.timelineEl = this.hostEl.querySelector('[data-role="timeline"]');
    this.media = new ChatMediaController({
      getTheme: () => (typeof opts.getTheme === "function" ? opts.getTheme() : getDocumentTheme()),
      isDisposed: opts.isDisposed,
      onRendered: () => {
        this.opts.onAfterRenderTimeline?.();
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
    this.timelineEl?.addEventListener("scroll", () => {
      if (!this.timelineEl.isConnected || this.timelineEl.clientHeight === 0) {
        return;
      }
      this.lastScrollTop = this.timelineEl.scrollTop;
      if (this.turnRail.isProgrammaticScrolling()) {
        return;
      }
      this.pinnedToBottom = this.checkNearBottom();
      this.turnRail.scheduleScrollSpy();
    });
  }

  toast(message, kind) {
    this.opts.onToast?.(message, kind);
  }

  isMutating() {
    return this.rewinding || this.forking;
  }

  onMount() {
    this.opts.onAfterRenderTimeline?.();
    this.media.renderMermaidBlocks(this.timelineEl);
    if (this.pinnedToBottom) {
      this.scrollToBottom();
    } else if (this.timelineEl) {
      const maxScroll = Math.max(0, this.timelineEl.scrollHeight - this.timelineEl.clientHeight);
      this.timelineEl.scrollTop =
        this.timelineEl.scrollHeight > 0
          ? Math.max(0, Math.min(this.lastScrollTop, maxScroll))
          : Math.max(0, this.lastScrollTop);
    }
    this.turnRail.scheduleScrollSpy();
  }

  getSessionInfo(sessionId) {
    const cleanId = String(sessionId || "").trim();
    const found = cleanId && typeof this.opts.getSessionById === "function"
      ? this.opts.getSessionById(cleanId)
      : null;
    return found ? { id: found.id, title: found.title || found.agent_type || found.id } : null;
  }

  renderParentBreadcrumb() {
    if (!this.parentBarEl) {
      return;
    }
    const session = this.opts.getSession();
    const parentId = typeof session.parent_session_id === "string" ? session.parent_session_id.trim() : "";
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
    const fromSessionId = meta && typeof meta.from_session_id === "string" ? meta.from_session_id.trim() : "";
    if (!fromSessionId) {
      return "";
    }
    const senderInfo = this.getSessionInfo(fromSessionId);
    const metaTitle = typeof meta.from_session_title === "string" ? meta.from_session_title.trim() : "";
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
    for (const card of this.timelineEl.querySelectorAll(".chat-dispatch-card[data-child-session-id]")) {
      const childInfo = this.getSessionInfo(card.dataset.childSessionId);
      const titleEl = card.querySelector(".chat-dispatch-title");
      if (childInfo && childInfo.title && titleEl) {
        titleEl.textContent = childInfo.title;
        titleEl.title = childInfo.title;
      }
    }
    const badges = this.timelineEl.querySelectorAll('[data-testid="msg-sender-badge"]');
    if (badges.length === 0) {
      return;
    }
    const messages = this.opts.getMessages();
    for (const badgeEl of badges) {
      const msgId = badgeEl.closest("[data-msg-id]")?.dataset.msgId || "";
      const msg = msgId ? messages.find((m) => m.id === msgId) : null;
      const nextHtml = msg ? this.buildSenderBadgeHtml(msg) : "";
      if (!nextHtml) {
        continue;
      }
      const holder = document.createElement("div");
      holder.innerHTML = nextHtml;
      holder.firstElementChild && badgeEl.replaceWith(holder.firstElementChild);
    }
  }

  isCardExpanded(id, defaultOpen = false) {
    return this.collapseState.has(id) ? Boolean(this.collapseState.get(id)) : Boolean(defaultOpen);
  }

  getUserCardContext() {
    return {
      isBusy: this.opts.isBusy(),
      isTurnActive: this.opts.isTurnActive(),
      rewinding: this.rewinding,
      forking: this.forking,
      armedRewindId: this.armedRewindId,
    };
  }

  createCardRenderState() {
    return {
      isExpanded: (id, defaultOpen = false) => this.isCardExpanded(id, defaultOpen),
      onHiddenMessage: (msg, childrenMap, depth) => this.setNestedHiddenIds(msg, childrenMap, true, depth),
      userCtx: this.getUserCardContext(),
      getSessionById: this.opts.getSessionById || null,
      renderAsidesHtml: (msgId) => this.opts.renderMessageAsidesHtml?.(msgId) || "",
    };
  }

  clearArmedRewind({ rerender = false } = {}) {
    const hadArmed = Boolean(this.armedRewindId);
    this.armedRewindId = "";
    if (this.armedRewindTimer) {
      window.clearTimeout(this.armedRewindTimer);
      this.armedRewindTimer = null;
    }
    if (rerender && hadArmed && !this.opts.isDisposed()) {
      this.renderTimeline({ preserveScroll: true });
    }
  }

  armRewind(messageId) {
    if (!messageId || this.opts.isBusy()) {
      return;
    }
    const activeEl = document.activeElement;
    const shouldRestoreFocus = Boolean(
      activeEl && typeof activeEl.closest === "function" && activeEl.closest('[data-action="rewind-message"]')
    );
    this.clearArmedRewind();
    this.armedRewindId = messageId;
    this.armedRewindTimer = window.setTimeout(() => {
      this.armedRewindTimer = null;
      if (this.armedRewindId === messageId) {
        this.armedRewindId = "";
        if (!this.opts.isDisposed()) {
          this.renderTimeline({ preserveScroll: true });
        }
      }
    }, 3000);
    this.renderTimeline({ preserveScroll: true });
    if (shouldRestoreFocus && this.timelineEl) {
      for (const btn of this.timelineEl.querySelectorAll('[data-action="rewind-message"]')) {
        if (btn.dataset.messageId === messageId) {
          btn.focus({ preventScroll: true });
          break;
        }
      }
    }
  }

  handleRewindClick(messageId) {
    if (!messageId) {
      return;
    }
    if (this.armedRewindId === messageId) {
      this.clearArmedRewind();
      this.rewindToMessage(messageId);
    } else {
      this.armRewind(messageId);
    }
  }

  async rewindToMessage(messageId) {
    if (!messageId || this.opts.isBusy()) {
      return;
    }
    const targetMsg = this.opts.getMessages().find((m) => m.id === messageId);
    if (isSteeredUserMessage(targetMsg)) {
      return;
    }
    this.rewinding = true;
    this.opts.onSyncControls();
    this.renderTimeline();
    let rewoundText = null;
    try {
      const res = await api.rewindChatSession(this.sessionId, { message_id: messageId });
      if (this.opts.isDisposed()) {
        return;
      }
      rewoundText = this.opts.onRewindApplied?.(res) ?? null;
      this.toast("Rewound conversation — edit and resend", "info");
    } catch (err) {
      if (!this.opts.isDisposed()) {
        this.toast(err.message, "error");
      }
    } finally {
      this.rewinding = false;
      if (!this.opts.isDisposed()) {
        this.opts.onSyncControls();
        this.renderTimeline();
      }
    }
    if (!this.opts.isDisposed() && rewoundText !== null) {
      this.opts.onRewindApplied?.(null, { restoreDraftText: rewoundText });
    }
  }

  async forkFromTurn(turnMessageId) {
    if (!turnMessageId || this.opts.isBusy()) {
      return;
    }
    this.clearArmedRewind();
    this.forking = true;
    this.opts.onSyncControls();
    this.renderTimeline({ preserveScroll: true });
    try {
      const res = await api.forkChatSession(this.sessionId, { turn_message_id: turnMessageId });
      if (!this.opts.isDisposed() && res && res.session && this.opts.onSessionForked) {
        await this.opts.onSessionForked(res.session);
      }
    } catch (err) {
      if (!this.opts.isDisposed()) {
        this.toast(err.message || "Failed to fork conversation", "error");
      }
    } finally {
      this.forking = false;
      if (!this.opts.isDisposed()) {
        this.opts.onSyncControls();
        this.renderTimeline({ preserveScroll: true });
      }
    }
  }

  applySnapshotApprovals(pendingList) {
    this.pendingApprovals.clear();
    const activeReqIds = new Set();
    for (const ap of pendingList || []) {
      if (ap && ap.request_id && ap.status !== "resolved") {
        this.pendingApprovals.set(ap.request_id, ap);
        activeReqIds.add(ap.request_id);
      }
    }
    for (const map of [this.questionDrafts, this.approvalFeedbackDrafts]) {
      for (const reqId of Array.from(map.keys())) {
        if (!activeReqIds.has(reqId)) {
          map.delete(reqId);
        }
      }
    }
  }

  addApproval(approval) {
    if (approval && approval.request_id) {
      this.pendingApprovals.set(approval.request_id, approval);
      this.renderTimeline();
    }
  }

  clearPendingApprovals() {
    this.pendingApprovals.clear();
    this.submittingApprovals.clear();
    this.questionDrafts.clear();
    this.approvalFeedbackDrafts.clear();
  }

  removeApproval(requestId) {
    if (!requestId) {
      return;
    }
    this.pendingApprovals.delete(requestId);
    this.submittingApprovals.delete(requestId);
    this.questionDrafts.delete(requestId);
    this.approvalFeedbackDrafts.delete(requestId);
    this.renderTimeline();
  }

  getApprovalFeedback(reqId, btnEl) {
    const feedbackEl = btnEl?.closest(".chat-approval-card")?.querySelector('[data-role="deny-feedback"]');
    return feedbackEl
      ? feedbackEl.value.trim()
      : String(this.approvalFeedbackDrafts.get(reqId) || "").trim();
  }

  async resolveApproval(requestId, decision, { message = "", answers = null } = {}) {
    if (!requestId || this.submittingApprovals.has(requestId)) {
      return;
    }
    this.submittingApprovals.add(requestId);
    this.renderTimeline({ preserveScroll: true });
    try {
      await api.resolveApproval(this.sessionId, requestId, decision, { message, answers });
      if (this.opts.isDisposed()) {
        return;
      }
      this.pendingApprovals.delete(requestId);
      this.questionDrafts.delete(requestId);
      this.approvalFeedbackDrafts.delete(requestId);
    } catch (err) {
      if (err && err.status === 404) {
        this.pendingApprovals.delete(requestId);
        this.questionDrafts.delete(requestId);
        this.approvalFeedbackDrafts.delete(requestId);
      }
      if (!this.opts.isDisposed()) {
        this.toast(err.message, "error");
      }
    } finally {
      this.submittingApprovals.delete(requestId);
      if (!this.opts.isDisposed()) {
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
    for (const input of blockEl.querySelectorAll('input[data-action="question-option"]')) {
      const isChecked =
        input.dataset.isOther === "1" ? Boolean(entry.otherSelected) : selectedSet.has(input.value);
      input.checked = isChecked;
      input.closest(".chat-question-option")?.classList.toggle("is-selected", isChecked);
    }
  }

  handleQuestionOptionChange(inputEl) {
    const { requestId: reqId, questionKey: qKey } = inputEl.dataset;
    if (!reqId || !qKey) return;
    const multi = inputEl.dataset.multi === "1";
    const isOther = inputEl.dataset.isOther === "1";
    const entry = this.getQuestionDraftEntry(reqId, qKey);
    if (multi) {
      if (isOther) {
        entry.otherSelected = Boolean(inputEl.checked);
      } else {
        const set = new Set(entry.selected);
        inputEl.checked ? set.add(inputEl.value) : set.delete(inputEl.value);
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
    if (isOther && entry.otherSelected) {
      blockEl?.querySelector('[data-action="question-other-input"]')?.focus();
    }
  }

  handleQuestionOtherInput(inputEl) {
    const { requestId: reqId, questionKey: qKey } = inputEl.dataset;
    if (!reqId || !qKey) return;
    const entry = this.getQuestionDraftEntry(reqId, qKey);
    entry.otherText = inputEl.value;
    const hasText = Boolean(inputEl.value.trim());
    if (inputEl.dataset.multi === "1") {
      entry.otherSelected = hasText;
    } else if (hasText) {
      entry.selected = [];
      entry.otherSelected = true;
    }
    this.syncQuestionBlockSelectionClasses(inputEl.closest(".chat-question-block"), entry);
  }

  handleFeedbackInput(inputEl) {
    if (inputEl?.dataset.requestId) {
      this.approvalFeedbackDrafts.set(inputEl.dataset.requestId, inputEl.value);
    }
  }

  async submitQuestionApproval(requestId) {
    const ap = this.pendingApprovals.get(requestId);
    if (!ap || this.submittingApprovals.has(requestId)) return;
    const { answers, hasAnyAnswer } = buildQuestionAnswers(ap, this.questionDrafts.get(requestId) || {});
    if (!hasAnyAnswer) {
      this.toast("Please select or enter an answer before submitting", "info");
      return;
    }
    await this.resolveApproval(requestId, "allow", { answers });
  }

  checkNearBottom() {
    if (!this.timelineEl || !this.timelineEl.isConnected || this.timelineEl.clientHeight === 0) {
      return this.pinnedToBottom;
    }
    return this.timelineEl.scrollHeight - this.timelineEl.scrollTop - this.timelineEl.clientHeight < 72;
  }

  scrollToBottom() {
    if (this.timelineEl) {
      this.timelineEl.scrollTop = this.timelineEl.scrollHeight;
      if (this.timelineEl.isConnected && this.timelineEl.clientHeight > 0) {
        this.lastScrollTop = this.timelineEl.scrollTop;
      }
    }
  }

  captureFocusedInput() {
    if (!this.timelineEl || typeof document === "undefined") {
      return null;
    }
    const active = document.activeElement;
    if (!active || !this.timelineEl.contains(active)) {
      return null;
    }
    const isAsideDraft = active.dataset?.testid === "chat-aside-draft-input";
    const asideFollowupId = active.dataset?.asideFollowupInput || "";
    if (isAsideDraft || asideFollowupId) {
      return {
        kind: isAsideDraft ? "aside-draft" : "aside-followup",
        asideId: asideFollowupId,
        selectionStart: typeof active.selectionStart === "number" ? active.selectionStart : null,
        selectionEnd: typeof active.selectionEnd === "number" ? active.selectionEnd : null,
      };
    }
    const isFeedback = active.dataset?.role === "deny-feedback";
    const isQuestionOther = active.dataset?.action === "question-other-input";
    if (!isFeedback && !isQuestionOther) {
      return null;
    }
    const requestId = active.dataset?.requestId || "";
    if (!requestId) {
      return null;
    }
    return {
      kind: isFeedback ? "deny-feedback" : "question-other-input",
      requestId,
      questionKey: active.dataset?.questionKey || "",
      selectionStart: typeof active.selectionStart === "number" ? active.selectionStart : null,
      selectionEnd: typeof active.selectionEnd === "number" ? active.selectionEnd : null,
    };
  }

  restoreFocusedInput(focusState) {
    if (!focusState || !this.timelineEl) {
      return;
    }
    const esc = (val) =>
      typeof CSS !== "undefined" && typeof CSS.escape === "function"
        ? CSS.escape(val)
        : String(val).replace(/["\\]/g, "\\$&");
    let selector = "";
    if (focusState.kind === "aside-draft") {
      selector = '[data-testid="chat-aside-draft-input"]';
    } else if (focusState.kind === "aside-followup") {
      selector = `[data-aside-followup-input="${esc(focusState.asideId)}"]`;
    } else if (focusState.kind === "deny-feedback") {
      selector = `[data-role="deny-feedback"][data-request-id="${esc(focusState.requestId)}"]`;
    } else if (focusState.kind === "question-other-input") {
      selector = `[data-action="question-other-input"][data-request-id="${esc(focusState.requestId)}"][data-question-key="${esc(focusState.questionKey)}"]`;
    }
    const nextEl = selector ? this.timelineEl.querySelector(selector) : null;
    if (!nextEl || nextEl.disabled) {
      return;
    }
    nextEl.focus({ preventScroll: true });
    if (
      focusState.selectionStart !== null &&
      focusState.selectionEnd !== null &&
      typeof nextEl.setSelectionRange === "function"
    ) {
      try {
        nextEl.setSelectionRange(focusState.selectionStart, focusState.selectionEnd);
      } catch {}
    }
  }

  toggleCardCollapseLocal(id, toggleBtn) {
    const groupEl = toggleBtn?.closest(".chat-subagent-group");
    if (groupEl && toggleBtn.closest(".chat-subagent-group-header")) {
      const nextOpen = !groupEl.classList.contains("open");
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

    const cardEl = toggleBtn?.closest("[data-msg-id]");
    if (!cardEl) {
      return;
    }
    const nextOpen = !cardEl.classList.contains("open");
    const messages = this.opts.getMessages();

    if (cardEl.classList.contains("chat-subagent-card")) {
      if (nextOpen && !toggleBtn.querySelector(".chat-chevron")) {
        return;
      }
      const msg = messages.find((m) => m.id === id);
      const depth = Number(cardEl.dataset.subagentDepth || 0);
      this.collapseState.set(id, nextOpen);
      cardEl.classList.toggle("open", nextOpen);
      toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
      cardEl.querySelector(":scope > .chat-subagent-body")?.remove();
      const keyStr = msg ? getToolPairingKey(msg.metadata) : "";
      const children = keyStr ? this.lastSubagentChildrenByParentId.get(keyStr) || [] : [];
      for (const child of children) {
        this.setNestedHiddenIds(child, this.lastSubagentChildrenByParentId, !nextOpen, depth + 1);
      }
      if (nextOpen && msg) {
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
        const msg = messages.find((m) => m.id === id);
        if (msg && msg.kind === "tool_use" && msg.metadata && msg.metadata.output !== undefined) {
          this.patchToolOutputInPlace(msg);
        }
      }
    }
  }

  toggleTurnStepsLocal(foldId, toggleBtn) {
    const foldEl = toggleBtn?.closest(".chat-turn-steps");
    const nextOpen = !(toggleBtn && toggleBtn.getAttribute("aria-expanded") === "true");
    this.turnFoldOverrides.set(foldId, nextOpen);

    let matchedTurn = null;
    let matchedSeg = null;
    for (const turn of this.lastTurns) {
      matchedSeg = turn.segments.find((seg) => seg.foldId === foldId) || null;
      if (matchedSeg) {
        matchedTurn = turn;
        break;
      }
    }
    if (!foldEl || !matchedSeg || !matchedTurn) {
      this.renderTimeline({ preserveScroll: true });
      return;
    }

    foldEl.classList.toggle("open", nextOpen);
    toggleBtn.setAttribute("aria-expanded", nextOpen ? "true" : "false");
    foldEl.querySelector(":scope > .chat-turn-steps-body")?.remove();
    for (const item of matchedSeg.intermediateItems) {
      this.setNestedHiddenIds(item, this.lastSubagentChildrenByParentId, !nextOpen, 0);
    }
    if (nextOpen) {
      const foldInfo = summarizeFoldItems(
        matchedSeg.intermediateItems,
        matchedSeg.turnSummaries,
        summarizeTurn,
        { isActive: matchedTurn.isActiveTurn }
      );
      foldEl.insertAdjacentHTML("beforeend", this.renderFoldBodyHtml(matchedSeg, foldInfo));
      this.media.renderMermaidBlocks(foldEl);
    }
    this.opts.onAfterRenderTimeline?.();
    this.turnRail.render(this.lastTurns);
  }

  patchWorkingActivityInPlace() {
    const labelEl = this.timelineEl?.querySelector('.chat-working-row [data-role="working-label"]');
    if (labelEl) {
      labelEl.textContent = this.opts.getActivity() || "Working...";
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
        pillEl?.remove();
        continue;
      }
      if (!pillEl) {
        pillEl = document.createElement("span");
        pillEl.dataset.role = "dispatch-status";
        pillEl.dataset.testid = "dispatch-status-pill";
        const openBtn = rightEl.querySelector(".chat-dispatch-open-btn");
        openBtn ? rightEl.insertBefore(pillEl, openBtn) : rightEl.appendChild(pillEl);
      }
      pillEl.className = `chat-dispatch-status status-${meta.status}`;
      pillEl.textContent = meta.label;
    }
  }

  syncAllDispatchCardStatuses() {
    if (!this.timelineEl || typeof this.opts.getSessionById !== "function") {
      return;
    }
    for (const card of this.timelineEl.querySelectorAll(".chat-dispatch-card[data-child-session-id]")) {
      const childId = card.dataset.childSessionId;
      if (childId) {
        const childSession = this.opts.getSessionById(childId);
        this.syncDispatchCardStatus(childId, childSession ? childSession.status : null);
      }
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
    if (!outputEl) {
      return;
    }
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

  patchMessageInPlace(msg) {
    if (!this.timelineEl) {
      return false;
    }
    if (this.hiddenMessageIds.has(msg.id)) {
      return true;
    }
    const el = this.timelineEl.querySelector(`[data-msg-id="${CSS.escape(msg.id)}"]`);
    if (!el) {
      return false;
    }
    const role =
      msg.kind === "text" && msg.role === "assistant"
        ? "prose"
        : msg.kind === "thinking"
          ? "thinking-body"
          : msg.kind === "plan"
            ? "plan-body"
            : "";
    const body = role ? el.querySelector(`[data-role="${role}"]`) : null;
    if (!body) {
      return false;
    }
    body.innerHTML = renderMarkdown(msg.content || "");
    this.media.renderMermaidBlocks(body);
    return true;
  }

  isFoldOpen(foldId, isActiveTurn) {
    return this.turnFoldOverrides.has(foldId)
      ? Boolean(this.turnFoldOverrides.get(foldId))
      : Boolean(isActiveTurn);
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
    hidden ? this.hiddenMessageIds.add(msg.id) : this.hiddenMessageIds.delete(msg.id);
    if (!subagentChildrenByParentId || depth >= 4) {
      return;
    }
    const keyStr = getToolPairingKey(msg.metadata);
    const children = keyStr ? subagentChildrenByParentId.get(keyStr) : null;
    if (Array.isArray(children)) {
      for (const child of children) {
        this.setNestedHiddenIds(child, subagentChildrenByParentId, hidden, depth + 1);
      }
    }
  }

  renderFoldBodyHtml(seg, foldInfo) {
    const cardState = this.createCardRenderState();
    const detailsHtml =
      foldInfo.details.length > 0
        ? `<div class="chat-summary-details">${foldInfo.details.map((d) => `<span>${escapeHtml(d)}</span>`).join("")}</div>`
        : "";
    return `<div class="chat-turn-steps-body" data-testid="chat-turn-steps-body">${renderGroupedIntermediateItemsHtml(
      seg.intermediateItems,
      this.lastResultByToolUseId,
      cardState,
      { subagentChildrenByParentId: this.lastSubagentChildrenByParentId, groupPrefix: seg.foldId }
    )}${detailsHtml}</div>`;
  }

  renderTurnHtml(turn, isLastTurn, userCtx, cardState) {
    const turnParts = [];
    const pushUser = (msg) => {
      turnParts.push(renderUserMessageHtml(msg, { ...userCtx, senderBadgeHtml: this.buildSenderBadgeHtml(msg) }));
    };
    if (turn.userMessage) pushUser(turn.userMessage);
    for (const seg of turn.segments) {
      if (seg.steeredUser) pushUser(seg.steeredUser);
      if (seg.intermediateItems.length > 0) {
        const isOpen = this.isFoldOpen(seg.foldId, turn.isActiveTurn);
        const foldInfo = summarizeFoldItems(seg.intermediateItems, seg.turnSummaries, summarizeTurn, {
          isActive: turn.isActiveTurn,
        });
        if (!isOpen) {
          for (const item of seg.intermediateItems) {
            this.setNestedHiddenIds(item, this.lastSubagentChildrenByParentId, true, 0);
          }
        }
        const bodyHtml = isOpen ? this.renderFoldBodyHtml(seg, foldInfo) : "";
        turnParts.push(`<div class="chat-turn-steps${isOpen ? " open" : ""}" data-fold-id="${escapeHtml(seg.foldId)}" data-testid="chat-turn-steps">
          <button type="button" class="chat-turn-steps-toggle" data-action="toggle-turn-steps" data-fold-id="${escapeHtml(seg.foldId)}" data-testid="chat-turn-steps-toggle" aria-expanded="${isOpen ? "true" : "false"}">${CHEVRON_SVG}<span class="chat-turn-steps-label">${escapeHtml(foldInfo.label)}</span></button>
          ${bodyHtml}
        </div>`);
      }
      for (const group of [seg.dispatches, seg.finalMessages, seg.notices, seg.errors, seg.standaloneSummaries]) {
        for (const item of group || []) {
          turnParts.push(renderMessageItemHtml(item, this.lastResultByToolUseId, cardState));
        }
      }
    }
    if (turn.userMessage && !turn.isActiveTurn) {
      const forkTitle = this.opts.isTurnActive()
        ? "Stop the current turn before forking"
        : this.forking
          ? "Forking conversation..."
          : this.rewinding
            ? "Rewinding conversation..."
            : "Fork a new session from after this turn";
      turnParts.push(`<div class="chat-turn-footer${isLastTurn ? " is-latest" : ""}">
        <button type="button" class="chat-fork-btn" data-action="fork-turn" data-turn-message-id="${escapeHtml(turn.userMessage.id)}" data-testid="chat-fork-btn" title="${escapeHtml(forkTitle)}" ${this.opts.isBusy() ? "disabled" : ""}>${FORK_ICON_SVG}<span>${this.forking ? "Forking..." : "Fork"}</span></button>
      </div>`);
    }
    return `<section class="chat-turn${turn.isActiveTurn ? " is-active-turn" : ""}" data-turn-id="${escapeHtml(turn.id)}" data-turn-index="${turn.index}" data-testid="chat-turn">${turnParts.join("")}</section>`;
  }

  renderTimeline({ preserveScroll = false } = {}) {
    if (!this.timelineEl) return;
    const isConnected = Boolean(this.timelineEl.isConnected && this.timelineEl.clientHeight > 0);
    if (isConnected) {
      this.lastScrollTop = this.timelineEl.scrollTop;
    }
    const prevScrollTop = isConnected ? this.timelineEl.scrollTop : this.lastScrollTop;
    const focusedInput = this.captureFocusedInput();
    const shouldStick = !preserveScroll && this.pinnedToBottom;
    const approvalsList = Array.from(this.pendingApprovals.values());
    const messages = this.opts.getMessages();
    const session = this.opts.getSession();
    const activity = this.opts.getActivity();

    if (messages.length === 0 && approvalsList.length === 0) {
      this.hiddenMessageIds.clear();
      this.lastTurns = [];
      this.lastResultByToolUseId = new Map();
      this.lastSubagentChildrenByParentId = new Map();
      this.wasLastTurnActive = false;
      this.lastActiveTurnId = "";
      this.turnFoldOverrides.clear();
      this.turnRail.render([]);
      const agentName = formatAgentLabel(session.agent_type, { full: true, fallback: "Agent" });
      const runningHtml =
        session.status === "running"
          ? `<div class="chat-working-row" data-testid="chat-working-indicator">${SPINNER_SVG}<span data-role="working-label">${escapeHtml(activity || "Working...")}</span></div>`
          : "";
      this.timelineEl.innerHTML = `<div class="chat-empty-state"><div class="chat-empty-title">${escapeHtml(session.title || agentName)}</div><p class="chat-empty-desc">Native ${escapeHtml(agentName)} structured chat. Ask a question or type <code>@</code> to reference worktree files.</p>${runningHtml}</div>`;
      return;
    }

    const { turns, resultByToolUseId, subagentChildrenByParentId } = groupMessagesIntoTurns(
      messages,
      { isActiveSession: this.opts.isTurnActive() }
    );
    const lastTurn = turns[turns.length - 1] || null;
    const nowLastTurnActive = Boolean(lastTurn && lastTurn.isActiveTurn);
    if (
      this.wasLastTurnActive &&
      this.lastActiveTurnId &&
      (!nowLastTurnActive || !lastTurn || lastTurn.id !== this.lastActiveTurnId)
    ) {
      const completedPrefix = `${this.lastActiveTurnId}:steps:`;
      for (const [fid, val] of Array.from(this.turnFoldOverrides.entries())) {
        if (fid.startsWith(completedPrefix) && val === true) this.turnFoldOverrides.delete(fid);
      }
    }
    this.wasLastTurnActive = nowLastTurnActive;
    this.lastActiveTurnId = nowLastTurnActive && lastTurn ? lastTurn.id : "";

    const validFoldIds = new Set(turns.flatMap((t) => t.foldableIds));
    for (const fid of Array.from(this.turnFoldOverrides.keys())) {
      if (!validFoldIds.has(fid)) this.turnFoldOverrides.delete(fid);
    }

    this.lastTurns = turns;
    this.lastResultByToolUseId = resultByToolUseId;
    this.lastSubagentChildrenByParentId = subagentChildrenByParentId;
    this.hiddenMessageIds.clear();

    const userCtx = this.getUserCardContext();
    const cardState = this.createCardRenderState();
    const parts = turns.map((turn, idx) => this.renderTurnHtml(turn, idx === turns.length - 1, userCtx, cardState));
    for (const ap of approvalsList) {
      parts.push(
        renderPendingCardHtml(ap, {
          busy: this.submittingApprovals.has(ap.request_id),
          questionDraft: this.questionDrafts.get(ap.request_id) || null,
          feedbackText: this.approvalFeedbackDrafts.get(ap.request_id) || "",
        })
      );
    }
    if (session.status === "running" && approvalsList.length === 0) {
      parts.push(
        `<div class="chat-working-row" data-testid="chat-working-indicator">${SPINNER_SVG}<span data-role="working-label">${escapeHtml(activity || "Working...")}</span></div>`
      );
    }

    this.timelineEl.innerHTML = `<div class="chat-timeline-inner">${parts.join("")}</div>`;
    const innerEl = this.timelineEl.firstElementChild;
    if (innerEl) {
      innerEl.classList.toggle(
        "has-asides",
        Boolean(innerEl.querySelector(".chat-turn > .chat-msg-assistant.has-asides"))
      );
    }
    this.opts.onAfterRenderTimeline?.();
    this.turnRail.render(turns);
    this.media.renderMermaidBlocks(this.timelineEl);

    if (preserveScroll) {
      if (isConnected) {
        this.timelineEl.scrollTop = prevScrollTop;
        this.lastScrollTop = this.timelineEl.scrollTop;
        this.pinnedToBottom = this.checkNearBottom();
      }
    } else if (shouldStick) {
      this.scrollToBottom();
    } else if (isConnected) {
      const maxScroll = Math.max(0, this.timelineEl.scrollHeight - this.timelineEl.clientHeight);
      this.timelineEl.scrollTop = Math.max(0, Math.min(prevScrollTop, maxScroll));
      this.lastScrollTop = this.timelineEl.scrollTop;
    }
    this.restoreFocusedInput(focusedInput);
    this.turnRail.scheduleScrollSpy();
  }

  dispose() {
    this.clearArmedRewind();
    this.turnRail?.dispose();
  }
}
