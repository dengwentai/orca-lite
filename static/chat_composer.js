import { api } from "./api.js";
import { ChatAutocompleteController } from "./chat_autocomplete.js";
import { ChatModelPickerController, patchSessionField } from "./chat_model_picker.js";
import { SPINNER_SVG, renderIcon } from "./icons.js";
import { escapeHtml } from "./markdown.js";

export { patchSessionField };

export const PERMISSION_OPTIONS = [
  { value: "full", label: "Full Access", description: "Edit files and run commands freely" },
  { value: "read_only", label: "Read Only", description: "Inspect code and plan without editing" },
];

const SEND_ARROW_SVG = renderIcon("icon-send", { size: 14 });
const STOP_SQUARE_SVG = renderIcon("icon-stop", { size: 12 });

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
const COMPOSER_RUNNING_PLACEHOLDER = "Enter to queue next, Ctrl+Enter / ⌘+Enter to steer mid-turn...";
const COMPOSER_APPROVAL_PLACEHOLDER = "Enter to queue behind approval, or resolve the approval above...";
const APPROVAL_BLOCKED_TOAST = "Resolve the pending approval or click Stop first";

function normalizeImageType(rawType) {
  const clean = String(rawType || "").trim().toLowerCase();
  return clean === "image/jpg" ? "image/jpeg" : clean;
}

function defaultFilenameForMediaType(mediaType) {
  return `pasted-image.${MEDIA_TYPE_EXT[mediaType] || "png"}`;
}

function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Failed to read image file"));
    reader.readAsDataURL(file);
  });
}

export class ChatComposerController {
  constructor(opts) {
    this.opts = opts;
    this.hostEl = opts.hostEl;
    this.sessionId = opts.sessionId;
    this.pendingAttachments = [];
    this.dragDepth = 0;
    this.permMenuOpen = false;
    this.submitting = false;

    const q = (sel) => this.hostEl.querySelector(sel);
    this.mentionMenuEl = q('[data-role="mention-menu"]');
    this.slashMenuEl = q('[data-role="slash-menu"]');
    this.slashBtn = q('[data-testid="chat-slash-btn"]');
    this.composerCardEl = q('[data-role="composer-card"]');
    this.attachmentStripEl = q('[data-role="attachment-strip"]');
    this.attachImageBtn = q('[data-testid="chat-attach-image-btn"]');
    this.attachmentInputEl = q('[data-role="attachment-input"]');
    this.composerInput = q('[data-testid="chat-composer-input"]');
    this.permissionBtnEl = q('[data-testid="chat-permission-select"]');
    this.permissionLabelEl = q('[data-role="permission-label"]');
    this.permissionMenuEl = q('[data-role="permission-menu"]');
    this.modelBtnEl = q('[data-testid="chat-model-btn"]');
    this.modelLabelEl = q('[data-role="model-label"]');
    this.modelMenuEl = q('[data-role="model-menu"]');
    this.steerBtn = q('[data-role="steer-btn"]');
    this.queueBtn = q('[data-role="queue-btn"]');
    this.submitBtn = q('[data-role="submit-btn"]');

    this.autocomplete = new ChatAutocompleteController({
      inputEl: this.composerInput,
      mentionMenuEl: this.mentionMenuEl,
      slashMenuEl: this.slashMenuEl,
      getSession: opts.getSession,
      isDisposed: opts.isDisposed,
      onResizeInput: () => this.autoResizeInput(),
    });

    this.modelPicker = new ChatModelPickerController({
      menuEl: this.modelMenuEl,
      btnEl: this.modelBtnEl,
      labelEl: this.modelLabelEl,
      getSession: opts.getSession,
      isBusy: opts.isBusy,
      isDisposed: opts.isDisposed,
      getAvailableModels: (agentType) =>
        typeof opts.getAvailableModels === "function" ? opts.getAvailableModels(agentType) || [] : [],
      onSessionUpdated: opts.onSessionUpdated,
      onToast: opts.onToast,
      onBeforeOpen: () => {
        this.autocomplete.closeAll();
        this.closePermissionMenu();
      },
      onSyncControls: () => this.syncControls(),
    });

    this.bindEvents();
  }

  toast(message, kind) {
    if (this.opts.onToast) {
      this.opts.onToast(message, kind);
    }
  }

  focus() {
    if (!this.opts.isDisposed() && this.composerInput) {
      this.composerInput.focus();
    }
  }

  openAttachmentPicker() {
    if (!this.opts.isMutating() && this.attachmentInputEl) {
      this.attachmentInputEl.click();
    }
  }

  triggerSlash() {
    if (!this.opts.isMutating()) {
      this.autocomplete.triggerSlash();
    }
  }

  triggerMention() {
    if (!this.opts.isMutating()) {
      this.autocomplete.triggerMention();
    }
  }

  closePopovers() {
    if (this.modelPicker && this.modelPicker.isOpen()) {
      this.modelPicker.close();
    }
    if (this.permMenuOpen) {
      this.closePermissionMenu();
    }
    if (this.autocomplete && this.autocomplete.isOpen()) {
      this.autocomplete.closeAll();
    }
  }

  handleOutsideClick(target) {
    if (!this.hostEl.contains(target)) {
      this.closePopovers();
    }
  }

  handleHostClickCleanup(target) {
    if (this.modelPicker.isOpen() && !target.closest(".chat-model-picker")) {
      this.modelPicker.close();
    }
    if (this.permMenuOpen && !target.closest(".chat-perm-picker")) {
      this.closePermissionMenu();
    }
    if (this.autocomplete.isOpen() && !target.closest(".chat-composer-dock")) {
      this.autocomplete.closeAll();
    }
  }

  handleDocumentKeyDown(event) {
    if (event.key !== "Escape") {
      return;
    }
    if (this.permMenuOpen) {
      const shouldRefocus = this.permissionMenuEl?.contains(document.activeElement);
      this.closePermissionMenu();
      if (shouldRefocus) {
        this.permissionBtnEl?.focus();
      }
    }
    if (this.modelPicker?.isOpen()) {
      const shouldRefocus = this.modelMenuEl?.contains(document.activeElement);
      this.modelPicker.close();
      if (shouldRefocus) {
        this.modelBtnEl?.focus();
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
        return `<div class="chat-attachment-chip${uploadingClass}" data-testid="chat-attachment-chip" title="${filename}">
          <img src="${src}" alt="${filename}" class="chat-attachment-thumb" data-action="preview-image" data-src="${src}" data-filename="${filename}">
          ${spinnerHtml}
          <button type="button" class="chat-attachment-remove" data-action="remove-attachment" data-temp-id="${escapeHtml(att.tempId)}" data-attachment-id="${escapeHtml(att.id || "")}" data-testid="chat-attachment-remove" title="Remove ${filename}" aria-label="Remove ${filename}">&times;</button>
        </div>`;
      })
      .join("");
  }

  async attachImageFiles(rawFiles) {
    if (this.opts.isDisposed() || this.opts.isRewinding()) {
      return;
    }
    const files = Array.from(rawFiles || []).filter(Boolean);
    if (files.length === 0) {
      return;
    }
    for (const file of files) {
      if (this.pendingAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE) {
        this.toast(`Maximum ${MAX_ATTACHMENTS_PER_MESSAGE} images per message`, "info");
        break;
      }
      const mediaType = normalizeImageType(file.type);
      if (!ALLOWED_IMAGE_TYPES.has(mediaType)) {
        this.toast("Only PNG, JPEG, WEBP, or GIF images are supported", "error");
        continue;
      }
      if (file.size > MAX_ATTACHMENT_BYTES) {
        this.toast(`Image exceeds 10 MB limit (${file.name || "image"})`, "error");
        continue;
      }
      const filename =
        (typeof file.name === "string" && file.name.trim()) || defaultFilenameForMediaType(mediaType);
      const tempId = `att-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
      let dataUrl = "";
      try {
        dataUrl = await readFileAsDataUrl(file);
      } catch (err) {
        this.toast(err.message || "Failed to read image", "error");
        continue;
      }
      if (this.opts.isDisposed()) {
        return;
      }
      if (this.pendingAttachments.length >= MAX_ATTACHMENTS_PER_MESSAGE) {
        this.toast(`Maximum ${MAX_ATTACHMENTS_PER_MESSAGE} images per message`, "info");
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
      this.syncControls();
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
      if (this.opts.isDisposed() || !stillPending) {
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
      this.syncControls();
    } catch (err) {
      if (this.opts.isDisposed()) {
        return;
      }
      this.pendingAttachments = this.pendingAttachments.filter((a) => a.tempId !== entry.tempId);
      this.renderAttachmentStrip();
      this.syncControls();
      this.toast(err.message || "Failed to upload image", "error");
    }
  }

  removePendingAttachment(tempId) {
    const idx = this.pendingAttachments.findIndex((a) => a.tempId === tempId);
    if (idx === -1) {
      return;
    }
    const [removed] = this.pendingAttachments.splice(idx, 1);
    this.renderAttachmentStrip();
    this.syncControls();
    if (removed && removed.id) {
      api.deleteAttachment(removed.id).catch(() => {});
    }
  }

  openPermissionMenu() {
    if (this.opts.isDisposed() || this.opts.isBusy() || !this.permissionMenuEl || !this.permissionBtnEl) {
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
    await patchSessionField({
      getSession: this.opts.getSession,
      field: "permission_mode",
      value: nextMode,
      fallbackPrev: "full",
      isDisposed: this.opts.isDisposed,
      onSync: () => this.syncControls(),
      onSessionUpdated: this.opts.onSessionUpdated,
      onToast: this.opts.onToast,
    });
  }

  syncControls() {
    const session = this.opts.getSession();
    const rawMode = session.permission_mode || "full";
    const permOpt = PERMISSION_OPTIONS.find((o) => o.value === rawMode) || PERMISSION_OPTIONS[0];
    const mode = permOpt.value;
    if (this.permissionLabelEl && this.permissionLabelEl.textContent !== permOpt.label) {
      this.permissionLabelEl.textContent = permOpt.label;
    }
    const isRunning = session.status === "running";
    const isNeedsInput = session.status === "needs_input";
    const isTurnActive = this.opts.isTurnActive();
    const isBusy = this.opts.isBusy();
    const isMutating = this.opts.isMutating();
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
      rewinding: this.opts.isRewinding(),
      forking: this.opts.isForking(),
    });
    if (this.composerInput) {
      this.composerInput.disabled = isMutating;
      this.composerInput.placeholder = isRunning
        ? COMPOSER_RUNNING_PLACEHOLDER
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
      this.steerBtn.disabled = isMutating || isUploading || this.submitting;
    }
    if (this.queueBtn) {
      this.queueBtn.classList.toggle("hidden", !isTurnActive);
      this.queueBtn.disabled = isMutating || isUploading || this.submitting;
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
      this.submitBtn.disabled = isMutating || (!isTurnActive && (isUploading || this.submitting));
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
    this.setDraftText(next, { focus });
  }

  setDraftText(text, { focus = true } = {}) {
    if (!this.composerInput) {
      return;
    }
    this.composerInput.value = String(text ?? "");
    this.autoResizeInput();
    if (focus) {
      this.composerInput.focus();
      const end = this.composerInput.value.length;
      this.composerInput.selectionStart = end;
      this.composerInput.selectionEnd = end;
    }
  }

  restoreQueuedDraft(item, { focus = true } = {}) {
    const incomingText = String(item?.text || "");
    const existingText = this.composerInput ? this.composerInput.value : "";
    const nextText =
      incomingText && existingText.trim()
        ? `${incomingText}\n\n${existingText}`
        : incomingText || existingText;
    const rawAttachments = Array.isArray(item?.attachments) && item.attachments.length > 0
      ? item.attachments
      : Array.isArray(item?.attachment_ids)
        ? item.attachment_ids.map((id) => ({ id }))
        : [];
    if (rawAttachments.length > 0) {
      const seenIds = new Set(this.pendingAttachments.map((a) => a.id).filter(Boolean));
      const restored = [];
      for (const att of rawAttachments) {
        const id = typeof att?.id === "string" ? att.id.trim() : "";
        if (!id || seenIds.has(id)) {
          continue;
        }
        seenIds.add(id);
        restored.push({
          tempId: `queued-${id}`,
          id,
          filename: att.filename || "image",
          mediaType: att.media_type || "",
          url: att.url || `/api/attachments/${encodeURIComponent(id)}`,
          uploading: false,
        });
      }
      if (restored.length > 0) {
        this.pendingAttachments = [...restored, ...this.pendingAttachments];
        this.renderAttachmentStrip();
      }
    }
    this.setDraftText(nextText, { focus });
    this.syncControls();
  }

  async submitFromComposer(mode) {
    if (this.submitting || this.opts.isMutating()) {
      return false;
    }
    if (mode !== "queue" && this.opts.getSession().status === "needs_input") {
      this.toast(APPROVAL_BLOCKED_TOAST, "info");
      return false;
    }
    if (this.hasUploadingAttachments()) {
      this.toast("Wait for image upload to finish", "info");
      return false;
    }
    const prevRawText = this.composerInput ? this.composerInput.value : "";
    const text = prevRawText.trim();
    const attachmentIds = this.pendingAttachments
      .filter((a) => !a.uploading && a.id)
      .map((a) => a.id);
    if (!text && attachmentIds.length === 0) {
      this.composerInput?.focus();
      return false;
    }
    const prevAttachments = [...this.pendingAttachments];
    this.submitting = true;
    if (this.composerInput) {
      this.composerInput.value = "";
      this.autoResizeInput();
    }
    this.pendingAttachments = [];
    this.renderAttachmentStrip();
    this.syncControls();

    let ok = false;
    try {
      ok =
        mode === "steer"
          ? await this.steerText(text, { attachmentIds })
          : mode === "queue"
            ? await this.queueText(text, { attachmentIds })
            : await this.sendText(text, { attachmentIds });
    } finally {
      this.submitting = false;
      if (!ok && !this.opts.isDisposed()) {
        if (this.composerInput && !this.composerInput.value) {
          this.composerInput.value = prevRawText;
          this.autoResizeInput();
        }
        if (prevAttachments.length > 0) {
          const existingTempIds = new Set(this.pendingAttachments.map((a) => a.tempId));
          const restored = prevAttachments.filter((a) => !existingTempIds.has(a.tempId));
          this.pendingAttachments = [...restored, ...this.pendingAttachments];
          this.renderAttachmentStrip();
        }
      }
      if (!this.opts.isDisposed()) {
        this.syncControls();
      }
    }
    return ok;
  }

  async dispatchMessage(mode, rawText, { attachmentIds = [] } = {}) {
    const isSteer = mode === "steer";
    const isQueue = mode === "queue";
    if (this.opts.isMutating()) {
      return false;
    }
    const session = this.opts.getSession();
    if (!isQueue && session.status === "needs_input") {
      this.toast(APPROVAL_BLOCKED_TOAST, "info");
      return false;
    }
    if (isSteer && session.status !== "running") {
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
    if (ctlMatch && !(ctlMatch[1] || "").trim()) {
      this.toast("Usage: /ctl <instruction>", "error");
      return false;
    }
    this.autocomplete.closeAll();
    this.closePermissionMenu();
    if (typeof this.opts.onPinToBottom === "function") {
      this.opts.onPinToBottom();
    }
    const permission_mode = session.permission_mode || "full";
    try {
      const body = isSteer
        ? { text }
        : isQueue
          ? { text, immediate_if_idle: true }
          : { text, permission_mode, queue_if_busy: true };
      if (cleanAttachmentIds.length > 0) {
        body.attachment_ids = cleanAttachmentIds;
      }
      if (isSteer) {
        await api.steerChatMessage(this.sessionId, body);
      } else if (isQueue) {
        await api.queueChatMessage(this.sessionId, body);
      } else {
        await api.sendChatMessage(this.sessionId, body);
      }
      return true;
    } catch (err) {
      this.toast(
        err.message ||
          (isSteer ? "Failed to steer message" : isQueue ? "Failed to queue message" : "Failed to send message"),
        "error"
      );
      return false;
    }
  }

  sendText(rawText, options = {}) {
    return this.dispatchMessage("send", rawText, options);
  }

  steerText(rawText, options = {}) {
    return this.dispatchMessage("steer", rawText, options);
  }

  queueText(rawText, options = {}) {
    return this.dispatchMessage("queue", rawText, options);
  }

  async handleAction(action, el, event) {
    if (action === "remove-attachment") {
      event.stopPropagation();
      if (el.dataset.tempId) {
        this.removePendingAttachment(el.dataset.tempId);
      }
      return true;
    }
    if (action === "attach-image") {
      this.openAttachmentPicker();
      return true;
    }
    if (action === "trigger-slash") {
      this.triggerSlash();
      return true;
    }
    if (action === "trigger-mention") {
      this.triggerMention();
      return true;
    }
    if (action === "toggle-permission-menu") {
      event.stopPropagation();
      this.togglePermissionMenu();
      return true;
    }
    if (action === "pick-permission") {
      event.stopPropagation();
      await this.selectPermissionMode(el.dataset.permValue || "");
      return true;
    }
    if (action === "toggle-model-menu") {
      event.stopPropagation();
      this.modelPicker.toggle();
      return true;
    }
    if (action === "pick-model") {
      event.stopPropagation();
      await this.modelPicker.selectModel(el.dataset.model ?? "");
      return true;
    }
    if (action === "pick-effort") {
      event.stopPropagation();
      await this.modelPicker.selectReasoningEffort(el.dataset.effort ?? "");
      return true;
    }
    if (action === "apply-custom-model") {
      event.stopPropagation();
      await this.modelPicker.applyCustomModelFromInput();
      return true;
    }
    if (action === "steer") {
      if (!el.disabled) {
        await this.submitFromComposer("steer");
      }
      return true;
    }
    if (action === "queue") {
      if (!el.disabled) {
        await this.submitFromComposer("queue");
      }
      return true;
    }
    return false;
  }

  bindEvents() {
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
      for (const item of Array.from(data.items || [])) {
        if (item.kind === "file" && item.type && item.type.startsWith("image/")) {
          const file = item.getAsFile();
          if (file) {
            imageFiles.push(file);
          }
        }
      }
      if (imageFiles.length === 0) {
        for (const file of Array.from(data.files || [])) {
          if (file && file.type && file.type.startsWith("image/")) {
            imageFiles.push(file);
          }
        }
      }
      if (imageFiles.length === 0) {
        return;
      }
      if (!data.getData("text/plain")) {
        event.preventDefault();
      }
      this.attachImageFiles(imageFiles);
    });

    if (this.composerCardEl) {
      const hasFiles = (event) =>
        Boolean(event.dataTransfer && Array.from(event.dataTransfer.types || []).includes("Files"));
      this.composerCardEl.addEventListener("dragenter", (event) => {
        if (!hasFiles(event)) {
          return;
        }
        event.preventDefault();
        this.dragDepth += 1;
        this.composerCardEl.classList.add("is-drag-over");
      });
      this.composerCardEl.addEventListener("dragover", (event) => {
        if (!hasFiles(event)) {
          return;
        }
        event.preventDefault();
        event.dataTransfer.dropEffect = "copy";
        this.composerCardEl.classList.add("is-drag-over");
      });
      this.composerCardEl.addEventListener("dragleave", (event) => {
        if (!hasFiles(event)) {
          return;
        }
        this.dragDepth = Math.max(0, this.dragDepth - 1);
        if (this.dragDepth === 0) {
          this.composerCardEl.classList.remove("is-drag-over");
        }
      });
      this.composerCardEl.addEventListener("drop", (event) => {
        if (!hasFiles(event)) {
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
        const status = this.opts.getSession().status;
        if (status === "running") {
          this.submitFromComposer(event.ctrlKey || event.metaKey ? "steer" : "queue");
        } else if (status === "needs_input") {
          this.submitFromComposer("queue");
        } else {
          this.submitFromComposer("send");
        }
      }
    });
  }

  dispose() {
    for (const att of this.pendingAttachments) {
      if (att && att.id) {
        api.deleteAttachment(att.id).catch(() => {});
      }
    }
    this.pendingAttachments = [];
    this.closePermissionMenu();
    this.autocomplete?.dispose();
    this.modelPicker?.dispose();
  }
}
