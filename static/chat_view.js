import { api, buildWsUrl } from "./api.js";
import { groupMessagesIntoTurns, isSubagentToolMessage, summarizeFoldItems } from "./chat_turns.js";
import { escapeHtml, renderMarkdown, renderUserPrompt } from "./markdown.js";

const MAX_CONSECUTIVE_FAILED_OPENS = 3;

const PERMISSION_OPTIONS = [
  { value: "default", label: "Ask" },
  { value: "acceptEdits", label: "Accept Edits" },
  { value: "plan", label: "Plan" },
  { value: "full", label: "Full Access" },
];
const CUSTOM_MODELS_STORAGE_KEY = "orca_web_custom_models";

function loadSavedCustomModels(agentType) {
  try {
    const raw = window.localStorage.getItem(CUSTOM_MODELS_STORAGE_KEY);
    if (!raw) {
      return [];
    }
    const parsed = JSON.parse(raw);
    const list = parsed && Array.isArray(parsed[agentType]) ? parsed[agentType] : [];
    return list.filter((m) => typeof m === "string" && m.trim());
  } catch {
    return [];
  }
}

function saveCustomModel(agentType, model) {
  const clean = String(model || "").trim();
  if (!clean) {
    return;
  }
  try {
    const raw = window.localStorage.getItem(CUSTOM_MODELS_STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    const store = parsed && typeof parsed === "object" ? parsed : {};
    const prev = Array.isArray(store[agentType]) ? store[agentType] : [];
    const next = [clean, ...prev.filter((m) => m !== clean)].slice(0, 12);
    store[agentType] = next;
    window.localStorage.setItem(CUSTOM_MODELS_STORAGE_KEY, JSON.stringify(store));
  } catch {}
}

const SEND_ARROW_SVG = `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 12.5V3.5M4 7.5l4-4 4 4"></path></svg>`;
const SUBAGENT_ICON_SVG = `<svg class="tool-svg subagent-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4.5" cy="4.2" r="2"></circle><circle cx="11.5" cy="11.8" r="2"></circle><circle cx="11.5" cy="4.2" r="2"></circle><path d="M4.5 6.2v2.2c0 1.9 1.5 3.4 3.4 3.4h1.6M6.5 4.2h3"></path></svg>`;
const STOP_SQUARE_SVG = `<svg viewBox="0 0 16 16" width="12" height="12" fill="currentColor" aria-hidden="true"><rect x="3.5" y="3.5" width="9" height="9" rx="1.5"></rect></svg>`;
const SHIELD_SVG = `<svg class="perm-shield-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 1.8L3 3.8v3.9c0 3.2 2.1 5.6 5 6.5 2.9-.9 5-3.3 5-6.5V3.8L8 1.8z"></path><path d="M8 5.5v3M8 10.6h.01"></path></svg>`;
const CHEVRON_SVG = `<svg class="chat-chevron" viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"></path></svg>`;
const FILE_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;
const EDIT_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.2 2.5l2.3 2.3L6 12.3l-3 .7.7-3 7.5-7.5z"></path></svg>`;
const BASH_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5L6.5 8 3 11.5M8.5 11.5h4.5"></path></svg>`;
const SEARCH_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><circle cx="7" cy="7" r="4.2"></circle><path d="M10.2 10.2L13.5 13.5"></path></svg>`;
const SPINNER_SVG = `<svg class="chat-spinner-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M13 5.2A5.5 5.5 0 1 0 13.5 8"></path></svg>`;
const IMAGE_ICON_SVG = `<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="3" width="12" height="10" rx="1.6"></rect><circle cx="5.5" cy="6.2" r="1"></circle><path d="M2.5 11.4l3.1-3.1 2.2 2.2 2.3-2.3 3.4 3.2"></path></svg>`;
const FORK_ICON_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4.5" cy="3.5" r="1.6"></circle><circle cx="11.5" cy="3.5" r="1.6"></circle><circle cx="8" cy="12.5" r="1.6"></circle><path d="M4.5 5.1V7a2 2 0 0 0 2 2H8v1.9M11.5 5.1V7a2 2 0 0 1-2 2H8"></path></svg>`;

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

const MERMAID_SVG_CACHE = new Map();
const MERMAID_CACHE_MAX = 120;
let mermaidRenderSeq = 0;
let mermaidInitTheme = null;
let mermaidRenderChain = Promise.resolve();
let activeLightboxCleanup = null;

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

function closeImageLightbox() {
  if (activeLightboxCleanup) {
    activeLightboxCleanup();
    activeLightboxCleanup = null;
  }
}

function openImageLightbox(src, filename = "Image") {
  if (!src || typeof document === "undefined") {
    return;
  }
  closeImageLightbox();

  const overlay = document.createElement("div");
  overlay.className = "image-lightbox-overlay";
  overlay.dataset.testid = "image-lightbox";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.setAttribute("aria-label", filename || "Image preview");
  overlay.innerHTML = `
    <div class="image-lightbox-card">
      <div class="image-lightbox-header">
        <span class="image-lightbox-filename mono">${escapeHtml(filename || "Image")}</span>
        <button
          type="button"
          class="image-lightbox-close"
          data-action="close-lightbox"
          data-testid="image-lightbox-close"
          title="Close (Esc)"
          aria-label="Close preview"
        >&times;</button>
      </div>
      <div class="image-lightbox-body">
        <img src="${escapeHtml(src)}" alt="${escapeHtml(filename || "Image")}" class="image-lightbox-img">
      </div>
    </div>
  `;

  const onKeyDown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeImageLightbox();
    }
  };
  const onClick = (event) => {
    if (event.target === overlay || event.target.closest('[data-action="close-lightbox"]')) {
      closeImageLightbox();
    }
  };

  overlay.addEventListener("click", onClick);
  document.addEventListener("keydown", onKeyDown, true);
  document.body.appendChild(overlay);

  activeLightboxCleanup = () => {
    overlay.removeEventListener("click", onClick);
    document.removeEventListener("keydown", onKeyDown, true);
    overlay.remove();
  };
}

function getDocumentTheme() {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "light"
    ? "light"
    : "dark";
}

function setCachedMermaidSvg(key, svg) {
  if (MERMAID_SVG_CACHE.has(key)) {
    MERMAID_SVG_CACHE.delete(key);
  }
  MERMAID_SVG_CACHE.set(key, svg);
  while (MERMAID_SVG_CACHE.size > MERMAID_CACHE_MAX) {
    const oldestKey = MERMAID_SVG_CACHE.keys().next().value;
    MERMAID_SVG_CACHE.delete(oldestKey);
  }
}

function cleanupMermaidArtifacts(renderId) {
  if (typeof document === "undefined") {
    return;
  }
  for (const strayId of [renderId, `d${renderId}`]) {
    const stray = document.getElementById(strayId);
    if (stray && stray.parentElement === document.body) {
      stray.remove();
    }
  }
}

function formatDurationSeconds(msOrSec, isMs = true) {
  const totalSec = Math.max(0, Math.round(isMs ? Number(msOrSec || 0) / 1000 : Number(msOrSec || 0)));
  if (totalSec < 60) {
    return `${totalSec}s`;
  }
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
}

function compactModelLabel(model) {
  const raw = String(model || "").trim();
  if (!raw) {
    return "";
  }
  const claudeMatch = raw.match(/claude-([a-z]+)-(\d+)(?:-(\d+))?/i);
  if (claudeMatch) {
    const family = claudeMatch[1].charAt(0).toUpperCase() + claudeMatch[1].slice(1);
    const ver = claudeMatch[3] ? `${claudeMatch[2]}.${claudeMatch[3]}` : claudeMatch[2];
    return `${family} ${ver}`;
  }
  return raw.length > 22 ? `${raw.slice(0, 20)}..` : raw;
}

function safeJsonPretty(value) {
  if (value === null || value === undefined) {
    return "";
  }
  if (typeof value === "string") {
    return value;
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function extractFilePathFromTool(toolName, input, meta) {
  const candidate =
    (meta && (meta.file_path || meta.path)) ||
    (input && (input.file_path || input.path || input.target_file || input.filename)) ||
    "";
  if (typeof candidate === "string" && candidate.trim()) {
    return candidate.trim();
  }
  const lower = String(toolName || "").toLowerCase();
  if (lower.includes("file") || lower.includes("read") || lower.includes("edit") || lower.includes("write")) {
    const changes = input && Array.isArray(input.changes) ? input.changes : null;
    if (changes && changes[0] && typeof changes[0].path === "string") {
      return changes[0].path;
    }
  }
  return "";
}

function summarizeToolCall(msg) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const toolName = String(meta.tool_name || meta.name || "Tool");
  const lower = toolName.toLowerCase();
  const filePath = extractFilePathFromTool(toolName, input, meta);

  let verb = toolName;
  let icon = FILE_ICON_SVG;
  let target = filePath || "";
  let isFileLink = Boolean(filePath);

  if (lower === "read" || lower === "read_file" || lower.includes("read")) {
    verb = "Read";
    icon = FILE_ICON_SVG;
  } else if (
    lower === "edit" ||
    lower === "multiedit" ||
    lower === "write" ||
    lower === "write_file" ||
    lower === "filechange" ||
    lower === "file_change" ||
    lower.includes("edit") ||
    lower.includes("patch")
  ) {
    verb = lower === "write" || lower === "write_file" ? "Wrote" : "Edited";
    icon = EDIT_ICON_SVG;
  } else if (
    lower === "bash" ||
    lower === "commandexecution" ||
    lower === "command_execution" ||
    lower === "shell" ||
    lower.includes("exec")
  ) {
    verb = "Bash";
    icon = BASH_ICON_SVG;
    isFileLink = false;
    target = String(input.command || meta.command || msg.content || "").trim().split("\n")[0];
  } else if (lower === "grep" || lower === "glob" || lower.includes("search")) {
    verb = toolName;
    icon = SEARCH_ICON_SVG;
    isFileLink = false;
    target = String(input.pattern || input.query || filePath || msg.content || "").trim();
  } else if (!target) {
    target = String(msg.content || "").trim().split("\n")[0];
  }

  const additions = Number(meta.additions || 0);
  const deletions = Number(meta.deletions || 0);
  return {
    toolName,
    verb,
    icon,
    target,
    filePath,
    isFileLink,
    additions: Number.isFinite(additions) ? additions : 0,
    deletions: Number.isFinite(deletions) ? deletions : 0,
  };
}

function summarizeTurn(msg) {
  const meta = msg.metadata || {};
  let label = "";
  if (meta.duration_ms !== undefined && meta.duration_ms !== null) {
    label = `Worked for ${formatDurationSeconds(meta.duration_ms, true)}`;
  } else if (meta.duration_s !== undefined && meta.duration_s !== null) {
    label = `Worked for ${formatDurationSeconds(meta.duration_s, false)}`;
  } else if (msg.content && msg.content.trim()) {
    label = msg.content.trim();
  } else {
    label = "Turn completed";
  }

  const details = [];
  if (meta.model) {
    details.push(`Model: ${meta.model}`);
  }
  if (meta.cost_usd !== undefined && meta.cost_usd !== null) {
    details.push(`Cost: $${Number(meta.cost_usd).toFixed(4)}`);
  }
  const inputTokens = meta.usage?.input_tokens ?? meta.input_tokens;
  const outputTokens = meta.usage?.output_tokens ?? meta.output_tokens;
  if (inputTokens !== undefined || outputTokens !== undefined) {
    details.push(`Tokens: ${inputTokens ?? 0} in / ${outputTokens ?? 0} out`);
  }
  if (meta.num_turns !== undefined && meta.num_turns !== null) {
    details.push(`Steps: ${meta.num_turns}`);
  }
  if (msg.content && msg.content.trim() && msg.content.trim() !== label) {
    details.push(msg.content.trim());
  }
  return { label, details };
}

function copyTextToClipboard(text) {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(text).catch(() => {});
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } catch {}
  ta.remove();
  return Promise.resolve();
}

export class ChatPane {
  constructor(session, callbacks = {}) {
    this.sessionId = session.id;
    this.session = { ...session };
    this.callbacks = callbacks;
    this.messages = [];
    this.pendingApprovals = new Map();
    this.submittingApprovals = new Set();
    this.pendingAttachments = [];
    this.dragDepth = 0;
    this.expandedIds = new Set();
    this.turnFoldOverrides = new Map();
    this.hiddenMessageIds = new Set();
    this.lastTurns = [];
    this.activeTurnId = "";
    this.lastRailSignature = "";
    this.programmaticScrollUntil = 0;
    this.wasLastTurnActive = false;
    this.lastActiveTurnId = "";
    this.scrollSpyRaf = null;
    this.highlightTimer = null;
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

    this.mentionState = {
      open: false,
      query: "",
      startIdx: -1,
      endIdx: -1,
      items: [],
      selectedIndex: 0,
      loading: false,
      debounceTimer: null,
      requestSeq: 0,
    };

    this.slashState = {
      open: false,
      trigger: "/",
      query: "",
      startIdx: -1,
      endIdx: -1,
      items: [],
      selectedIndex: 0,
      loading: false,
      loaded: false,
      allCommands: [],
      inFlightPromise: null,
      emptyRetryAfter: 0,
    };

    this.hostEl = document.createElement("div");
    this.hostEl.className = "chat-pane-root";
    this.hostEl.dataset.sessionId = this.sessionId;
    this.hostEl.innerHTML = this.buildShellHtml();

    this.turnRailEl = this.hostEl.querySelector('[data-role="turn-rail"]');
    this.turnTicksEl = this.hostEl.querySelector('[data-role="turn-ticks"]');
    this.turnPopoverEl = this.hostEl.querySelector('[data-role="turn-popover"]');
    this.timelineEl = this.hostEl.querySelector('[data-role="timeline"]');
    this.mentionMenuEl = this.hostEl.querySelector('[data-role="mention-menu"]');
    this.slashMenuEl = this.hostEl.querySelector('[data-role="slash-menu"]');
    this.slashBtn = this.hostEl.querySelector('[data-testid="chat-slash-btn"]');
    this.composerCardEl = this.hostEl.querySelector('[data-role="composer-card"]');
    this.attachmentStripEl = this.hostEl.querySelector('[data-role="attachment-strip"]');
    this.attachImageBtn = this.hostEl.querySelector('[data-testid="chat-attach-image-btn"]');
    this.attachmentInputEl = this.hostEl.querySelector('[data-role="attachment-input"]');
    this.composerInput = this.hostEl.querySelector('[data-testid="chat-composer-input"]');
    this.permissionSelect = this.hostEl.querySelector('[data-testid="chat-permission-select"]');
    this.modelBtnEl = this.hostEl.querySelector('[data-testid="chat-model-btn"]');
    this.modelLabelEl = this.hostEl.querySelector('[data-role="model-label"]');
    this.modelMenuEl = this.hostEl.querySelector('[data-role="model-menu"]');
    this.modelMenuOpen = false;
    this.boundOutsideClick = (event) => {
      if (this.modelMenuOpen && !this.hostEl.contains(event.target)) {
        this.closeModelMenu();
      }
      if (this.slashState.open && !this.hostEl.contains(event.target)) {
        this.closeSlashMenu();
      }
      if (this.mentionState.open && !this.hostEl.contains(event.target)) {
        this.closeMentionMenu();
      }
      if (this.armedRewindId && !this.hostEl.contains(event.target)) {
        this.clearArmedRewind({ rerender: true });
      }
    };
    this.boundDocumentKeyDown = (event) => {
      if (event.key === "Escape" && this.armedRewindId) {
        this.clearArmedRewind({ rerender: true });
      }
    };
    document.addEventListener("mousedown", this.boundOutsideClick);
    document.addEventListener("keydown", this.boundDocumentKeyDown);
    this.steerBtn = this.hostEl.querySelector('[data-role="steer-btn"]');
    this.submitBtn = this.hostEl.querySelector('[data-role="submit-btn"]');

    this.syncComposerControls();
    this.bindEvents();
    this.renderTimeline();
    this.connect();
  }

  buildShellHtml() {
    const permOptionsHtml = PERMISSION_OPTIONS.map(
      (opt) => `<option value="${escapeHtml(opt.value)}">${escapeHtml(opt.label)}</option>`
    ).join("");

    return `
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
              <label class="chat-perm-wrap" title="Permission mode">
                ${SHIELD_SVG}
                <select
                  class="chat-perm-select"
                  data-testid="chat-permission-select"
                  aria-label="Permission mode"
                >${permOptionsHtml}</select>
              </label>
            </div>
            <div class="chat-toolbar-right">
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
    if (this.pinnedToBottom) {
      this.scrollToBottom();
    }
    this.scheduleScrollSpy();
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
    if (this.isTurnActive()) {
      this.clearArmedRewind();
    }
    this.syncComposerControls();
    if (prevStatus !== this.session.status) {
      this.renderTimeline();
    }
  }

  isTurnActive() {
    return this.session.status === "running" || this.session.status === "needs_input";
  }

  isBusy() {
    return this.isTurnActive() || this.rewinding || this.forking;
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

  syncComposerControls() {
    const mode = this.session.permission_mode || "default";
    if (this.permissionSelect && this.permissionSelect.value !== mode) {
      this.permissionSelect.value = PERMISSION_OPTIONS.some((o) => o.value === mode) ? mode : "default";
    }
    if (this.permissionSelect) {
      const wrap = this.permissionSelect.closest(".chat-perm-wrap");
      if (wrap) {
        wrap.dataset.perm = mode;
      }
    }
    const configuredModel = String(this.session.model || "").trim();
    const resolvedModel = String(this.session.resolved_model || "").trim();
    if (this.modelLabelEl) {
      let shortModel = "Default";
      if (configuredModel) {
        const modelEntry = this.findModelEntry(configuredModel);
        shortModel = (modelEntry && modelEntry.display_name) || compactModelLabel(configuredModel) || configuredModel;
      } else if (resolvedModel) {
        const resolvedEntry = this.findModelEntry(resolvedModel);
        const resolvedLabel = (resolvedEntry && resolvedEntry.display_name) || compactModelLabel(resolvedModel);
        shortModel = resolvedLabel ? `Default (${resolvedLabel})` : "Default";
      }
      const effort = String(this.session.reasoning_effort || "").trim();
      this.modelLabelEl.textContent = effort ? `${shortModel} · ${effort}` : shortModel;
    }
    const isRunning = this.session.status === "running";
    const isNeedsInput = this.session.status === "needs_input";
    const isTurnActive = this.isTurnActive();
    const isBusy = this.isBusy();
    const isMutating = this.rewinding || this.forking;
    const isUploading = this.hasUploadingAttachments();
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
    if (this.modelBtnEl) {
      this.modelBtnEl.disabled = isBusy;
      const effortNote = this.session.reasoning_effort ? ` · effort: ${this.session.reasoning_effort}` : "";
      this.modelBtnEl.title = this.rewinding
        ? "Rewinding conversation..."
        : this.forking
          ? "Forking conversation..."
          : isTurnActive
            ? "Wait for current turn to finish or Stop to switch model"
            : configuredModel
              ? `Model: ${configuredModel}${effortNote} (click to configure)`
              : resolvedModel
                ? `Using CLI default (${resolvedModel})${effortNote} (click to configure)`
                : `Using CLI default model${effortNote} (click to configure)`;
      if (isBusy && this.modelMenuOpen) {
        this.closeModelMenu();
      }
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

  async sendText(rawText, { attachmentIds = [] } = {}) {
    if (this.rewinding || this.forking) {
      return false;
    }
    if (this.session.status === "needs_input") {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(APPROVAL_BLOCKED_TOAST, "info");
      }
      return false;
    }
    if (this.session.status === "running") {
      return false;
    }
    const text = String(rawText ?? "").trim();
    const cleanAttachmentIds = Array.isArray(attachmentIds)
      ? attachmentIds.filter((id) => typeof id === "string" && id.trim())
      : [];
    if (!text && cleanAttachmentIds.length === 0) {
      return false;
    }
    this.closeMentionMenu();
    this.closeSlashMenu();
    this.pinnedToBottom = true;
    const permission_mode = this.permissionSelect ? this.permissionSelect.value : this.session.permission_mode;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        const payload = { type: "send", text, permission_mode };
        if (cleanAttachmentIds.length > 0) {
          payload.attachment_ids = cleanAttachmentIds;
        }
        this.ws.send(JSON.stringify(payload));
        return true;
      } catch (err) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(err.message || "Failed to send message", "error");
        }
        return false;
      }
    }
    try {
      const body = { text, permission_mode };
      if (cleanAttachmentIds.length > 0) {
        body.attachment_ids = cleanAttachmentIds;
      }
      await api.sendChatMessage(this.sessionId, body);
      return true;
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
      return false;
    }
  }

  async steerText(rawText, { attachmentIds = [] } = {}) {
    if (this.rewinding || this.forking) {
      return false;
    }
    if (this.session.status === "needs_input") {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(APPROVAL_BLOCKED_TOAST, "info");
      }
      return false;
    }
    if (this.session.status !== "running") {
      return false;
    }
    const text = String(rawText ?? "").trim();
    const cleanAttachmentIds = Array.isArray(attachmentIds)
      ? attachmentIds.filter((id) => typeof id === "string" && id.trim())
      : [];
    if (!text && cleanAttachmentIds.length === 0) {
      return false;
    }
    this.closeMentionMenu();
    this.closeSlashMenu();
    this.pinnedToBottom = true;
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      try {
        const payload = { type: "steer", text };
        if (cleanAttachmentIds.length > 0) {
          payload.attachment_ids = cleanAttachmentIds;
        }
        this.ws.send(JSON.stringify(payload));
        return true;
      } catch (err) {
        if (this.callbacks.onToast) {
          this.callbacks.onToast(err.message || "Failed to steer message", "error");
        }
        return false;
      }
    }
    try {
      const body = { text };
      if (cleanAttachmentIds.length > 0) {
        body.attachment_ids = cleanAttachmentIds;
      }
      await api.steerChatMessage(this.sessionId, body);
      return true;
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
      return false;
    }
  }

  async rewindToMessage(messageId) {
    if (!messageId || this.isBusy()) {
      return;
    }
    const targetMsg = this.messages.find((m) => m.id === messageId);
    if (targetMsg && targetMsg.metadata && (targetMsg.metadata.steered || targetMsg.metadata.is_steered || targetMsg.metadata.steer)) {
      return;
    }
    this.rewinding = true;
    this.syncComposerControls();
    this.renderTimeline();
    let rewoundText = null;
    try {
      const res = await api.rewindChatSession(this.sessionId, { message_id: messageId });
      if (res.session) {
        this.session = { ...this.session, ...res.session };
        if (this.callbacks.onSessionUpdated) {
          this.callbacks.onSessionUpdated(this.session);
        }
      }
      if (Array.isArray(res.messages)) {
        this.messages = res.messages.map((m) => ({ ...m }));
      }
      if (res.rewound_text !== undefined && res.rewound_text !== null) {
        rewoundText = String(res.rewound_text);
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast("Rewound conversation — edit and resend", "info");
      }
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    } finally {
      this.rewinding = false;
      this.syncComposerControls();
      this.renderTimeline();
    }
    if (rewoundText !== null && this.composerInput) {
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
      if (res && res.session && this.callbacks.onSessionForked) {
        await this.callbacks.onSessionForked(res.session);
      }
    } catch (err) {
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

  async resolveApproval(requestId, decision) {
    if (!requestId || this.submittingApprovals.has(requestId)) {
      return;
    }
    this.submittingApprovals.add(requestId);
    this.renderTimeline();
    try {
      await api.resolveApproval(this.sessionId, requestId, { decision });
      this.pendingApprovals.delete(requestId);
    } catch (err) {
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    } finally {
      this.submittingApprovals.delete(requestId);
      this.renderTimeline();
    }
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

  bindEvents() {
    const cancelProgrammaticScroll = () => {
      this.programmaticScrollUntil = 0;
    };
    this.timelineEl.addEventListener("wheel", cancelProgrammaticScroll, { passive: true });
    this.timelineEl.addEventListener("touchstart", cancelProgrammaticScroll, { passive: true });
    this.timelineEl.addEventListener("pointerdown", cancelProgrammaticScroll, { passive: true });

    this.timelineEl.addEventListener("scroll", () => {
      if (performance.now() < this.programmaticScrollUntil) {
        return;
      }
      this.pinnedToBottom = this.checkNearBottom();
      this.scheduleScrollSpy();
    });

    this.timelineEl.addEventListener("click", (event) => {
      const mermaidToggle = event.target.closest('[data-action="toggle-mermaid-source"]');
      if (mermaidToggle) {
        const block = mermaidToggle.closest(".md-mermaid-block");
        if (block) {
          const canvas = block.querySelector('[data-role="mermaid-canvas"]');
          const sourceEl = block.querySelector('[data-role="mermaid-source"]');
          if (canvas && sourceEl) {
            const showingSource = !sourceEl.classList.contains("hidden");
            sourceEl.classList.toggle("hidden", showingSource);
            canvas.classList.toggle("hidden", !showingSource);
            mermaidToggle.textContent = showingSource ? "Source" : "Diagram";
          }
        }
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

      const fileBtn = event.target.closest('[data-action="open-file"]');
      if (fileBtn) {
        event.stopPropagation();
        if (this.armedRewindId) {
          this.clearArmedRewind({ rerender: true });
        }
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
          const wasOpen = turnStepsToggle.getAttribute("aria-expanded") === "true";
          this.turnFoldOverrides.set(foldId, !wasOpen);
          this.renderTimeline({ preserveScroll: true });
        }
        return;
      }

      const toggleBtn = event.target.closest('[data-action="toggle-collapse"]');
      if (toggleBtn) {
        const id = toggleBtn.dataset.collapseId;
        if (id) {
          if (this.expandedIds.has(id)) {
            this.expandedIds.delete(id);
          } else {
            this.expandedIds.add(id);
          }
          this.renderTimeline({ preserveScroll: true });
        }
        return;
      }

      const approvalBtn = event.target.closest('[data-action="resolve-approval"]');
      if (approvalBtn) {
        const reqId = approvalBtn.dataset.requestId;
        const decision = approvalBtn.dataset.decision;
        if (reqId && decision) {
          this.resolveApproval(reqId, decision);
        }
      }
    });

    const syncComposerTriggers = () => {
      this.detectMentionTrigger();
      if (this.mentionState.open) {
        this.closeSlashMenu();
      } else {
        this.detectSlashTrigger();
      }
    };

    this.composerInput.addEventListener("input", () => {
      this.autoResizeInput();
      syncComposerTriggers();
    });

    this.composerInput.addEventListener("click", () => {
      if (this.mentionState.open || this.slashState.open) {
        syncComposerTriggers();
      }
    });

    this.composerInput.addEventListener("keyup", (event) => {
      if (
        (this.mentionState.open || this.slashState.open) &&
        (event.key === "ArrowLeft" || event.key === "ArrowRight" || event.key === "Home" || event.key === "End")
      ) {
        syncComposerTriggers();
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
      if (this.mentionState.open && !event.isComposing) {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          const count = this.mentionState.items.length;
          if (count > 0) {
            this.mentionState.selectedIndex = (this.mentionState.selectedIndex + 1) % count;
            this.renderMentionMenu();
          }
          return;
        }
        if (event.key === "ArrowUp") {
          event.preventDefault();
          const count = this.mentionState.items.length;
          if (count > 0) {
            this.mentionState.selectedIndex = (this.mentionState.selectedIndex - 1 + count) % count;
            this.renderMentionMenu();
          }
          return;
        }
        if (event.key === "Enter" || event.key === "Tab") {
          const picked = this.mentionState.items[this.mentionState.selectedIndex];
          if (picked) {
            event.preventDefault();
            this.applyMentionSelection(picked.path);
            return;
          }
        }
        if (event.key === "Escape") {
          event.preventDefault();
          this.closeMentionMenu();
          return;
        }
      }

      if (this.slashState.open && !event.isComposing) {
        if (event.key === "ArrowDown") {
          event.preventDefault();
          const count = this.slashState.items.length;
          if (count > 0) {
            this.slashState.selectedIndex = (this.slashState.selectedIndex + 1) % count;
            this.renderSlashMenu();
          }
          return;
        }
        if (event.key === "ArrowUp") {
          event.preventDefault();
          const count = this.slashState.items.length;
          if (count > 0) {
            this.slashState.selectedIndex = (this.slashState.selectedIndex - 1 + count) % count;
            this.renderSlashMenu();
          }
          return;
        }
        if (event.key === "Enter" || event.key === "Tab") {
          const picked = this.slashState.items[this.slashState.selectedIndex];
          if (picked) {
            event.preventDefault();
            this.applySlashSelection(picked);
            return;
          }
        }
        if (event.key === "Escape") {
          event.preventDefault();
          this.closeSlashMenu();
          return;
        }
      }

      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        this.submitFromComposer(this.session.status === "running" ? "steer" : "send");
      }
    });

    this.mentionMenuEl.addEventListener("mousedown", (event) => {
      const item = event.target.closest('[data-action="pick-mention"]');
      if (item) {
        event.preventDefault();
        this.applyMentionSelection(item.dataset.path);
      }
    });

    if (this.slashMenuEl) {
      this.slashMenuEl.addEventListener("mousedown", (event) => {
        const item = event.target.closest('[data-action="pick-slash"]');
        if (item) {
          event.preventDefault();
          const idx = Number(item.dataset.index);
          const picked = this.slashState.items[idx];
          if (picked) {
            this.applySlashSelection(picked);
          }
        }
      });
    }

    this.hostEl.addEventListener("click", async (event) => {
      const shouldDisarmRewind = Boolean(
        this.armedRewindId && !event.target.closest('[data-action="rewind-message"]')
      );
      try {
        const jumpTurnBtn = event.target.closest('[data-action="jump-turn"]');
        if (jumpTurnBtn) {
          event.stopPropagation();
          const turnId = jumpTurnBtn.dataset.turnId;
          if (turnId) {
            this.jumpToTurn(turnId);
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
            openImageLightbox(src, filename);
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
          this.closeMentionMenu();
          this.composerInput.focus();
          const current = this.composerInput.value;
          const triggerChar = this.session.agent_type === "codex" && current.trim() ? "$" : "/";
          if (triggerChar === "/") {
            if (!/^\s*\//.test(current)) {
              this.composerInput.value = `/${current.replace(/^\s+/, "")}`;
            }
            const slashPos = this.composerInput.value.indexOf("/") + 1;
            this.composerInput.selectionStart = slashPos;
            this.composerInput.selectionEnd = slashPos;
          } else {
            const start = this.composerInput.selectionStart ?? current.length;
            const before = current.slice(0, start);
            const after = current.slice(start);
            const prefix = before && !/\s$/.test(before) ? " $" : "$";
            this.composerInput.value = `${before}${prefix}${after}`;
            const caret = before.length + prefix.length;
            this.composerInput.selectionStart = caret;
            this.composerInput.selectionEnd = caret;
          }
          this.autoResizeInput();
          this.detectSlashTrigger();
          return;
        }

        const triggerBtn = event.target.closest('[data-action="trigger-mention"]');
        if (triggerBtn) {
          if (this.rewinding || this.forking) {
            return;
          }
          this.closeSlashMenu();
          this.composerInput.focus();
          const start = this.composerInput.selectionStart ?? this.composerInput.value.length;
          const before = this.composerInput.value.slice(0, start);
          const after = this.composerInput.value.slice(start);
          const prefix = before && !/\s$/.test(before) ? " @" : "@";
          this.composerInput.value = `${before}${prefix}${after}`;
          const caret = before.length + prefix.length;
          this.composerInput.selectionStart = caret;
          this.composerInput.selectionEnd = caret;
          this.autoResizeInput();
          this.detectMentionTrigger();
          return;
        }

        const modelToggle = event.target.closest('[data-action="toggle-model-menu"]');
        if (modelToggle) {
          event.stopPropagation();
          if (this.modelMenuOpen) {
            this.closeModelMenu();
          } else {
            this.openModelMenu();
          }
          return;
        }

        const pickModelBtn = event.target.closest('[data-action="pick-model"]');
        if (pickModelBtn) {
          event.stopPropagation();
          const chosen = pickModelBtn.dataset.model ?? "";
          await this.selectModel(chosen);
          return;
        }

        const pickEffortBtn = event.target.closest('[data-action="pick-effort"]');
        if (pickEffortBtn) {
          event.stopPropagation();
          const chosenEffort = pickEffortBtn.dataset.effort ?? "";
          await this.selectReasoningEffort(chosenEffort);
          return;
        }

        const applyCustomModelBtn = event.target.closest('[data-action="apply-custom-model"]');
        if (applyCustomModelBtn) {
          event.stopPropagation();
          const customInput = this.modelMenuEl.querySelector('[data-testid="chat-model-custom-input"]');
          const chosen = customInput ? customInput.value.trim() : "";
          if (chosen) {
            saveCustomModel(this.session.agent_type, chosen);
            await this.selectModel(chosen);
          }
          return;
        }

        if (this.modelMenuOpen && !event.target.closest(".chat-model-picker")) {
          this.closeModelMenu();
        }
        if (this.slashState.open && !event.target.closest(".chat-composer-dock")) {
          this.closeSlashMenu();
        }
        if (this.mentionState.open && !event.target.closest(".chat-composer-dock")) {
          this.closeMentionMenu();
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
        if (shouldDisarmRewind && this.armedRewindId) {
          this.clearArmedRewind({ rerender: true });
        }
      }
    });

    this.modelMenuEl.addEventListener("keydown", async (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        this.closeModelMenu();
        return;
      }
      if (event.key === "Enter" && event.target.matches('[data-testid="chat-model-custom-input"]')) {
        event.preventDefault();
        const chosen = event.target.value.trim();
        if (chosen) {
          saveCustomModel(this.session.agent_type, chosen);
          await this.selectModel(chosen);
        }
      }
    });

    this.permissionSelect.addEventListener("change", async () => {
      const nextMode = this.permissionSelect.value;
      const prevMode = this.session.permission_mode || "default";
      this.session.permission_mode = nextMode;
      this.syncComposerControls();
      try {
        const res = await api.updateSession(this.sessionId, { permission_mode: nextMode });
        if (res.session && this.callbacks.onSessionUpdated) {
          this.callbacks.onSessionUpdated(res.session);
        }
      } catch (err) {
        this.session.permission_mode = prevMode;
        this.syncComposerControls();
        if (this.callbacks.onToast) {
          this.callbacks.onToast(err.message, "error");
        }
      }
    });
  }

  detectMentionTrigger() {
    const val = this.composerInput.value;
    const caret = this.composerInput.selectionStart ?? val.length;
    const beforeCaret = val.slice(0, caret);
    const match = beforeCaret.match(/(?:^|\s)@([^\s@]*)$/);
    if (!match) {
      this.closeMentionMenu();
      return;
    }
    const query = match[1];
    const startIdx = caret - query.length - 1;
    this.mentionState.open = true;
    this.mentionState.query = query;
    this.mentionState.startIdx = startIdx;
    this.mentionState.endIdx = caret;
    this.mentionState.selectedIndex = 0;
    this.scheduleMentionQuery(query);
  }

  scheduleMentionQuery(query) {
    if (this.mentionState.debounceTimer) {
      window.clearTimeout(this.mentionState.debounceTimer);
    }
    this.mentionState.loading = true;
    this.renderMentionMenu();
    this.mentionState.debounceTimer = window.setTimeout(async () => {
      this.mentionState.debounceTimer = null;
      const reqId = ++this.mentionState.requestSeq;
      try {
        const res = await api.listWorktreeFiles(this.session.worktree_id, { q: query || "" });
        if (this.disposed || reqId !== this.mentionState.requestSeq || !this.mentionState.open) {
          return;
        }
        const entries = (res.entries || []).filter((e) => e.type !== "dir").slice(0, 12);
        this.mentionState.items = entries;
        this.mentionState.selectedIndex = 0;
      } catch {
        if (reqId === this.mentionState.requestSeq) {
          this.mentionState.items = [];
        }
      } finally {
        if (reqId === this.mentionState.requestSeq) {
          this.mentionState.loading = false;
          this.renderMentionMenu();
        }
      }
    }, 90);
  }

  renderMentionMenu() {
    if (!this.mentionState.open) {
      this.mentionMenuEl.classList.add("hidden");
      this.mentionMenuEl.innerHTML = "";
      return;
    }
    this.mentionMenuEl.classList.remove("hidden");
    if (this.mentionState.loading && this.mentionState.items.length === 0) {
      this.mentionMenuEl.innerHTML = `<div class="chat-mention-empty">Searching worktree files...</div>`;
      return;
    }
    if (this.mentionState.items.length === 0) {
      this.mentionMenuEl.innerHTML = `<div class="chat-mention-empty">No matching files</div>`;
      return;
    }
    this.mentionMenuEl.innerHTML = this.mentionState.items
      .map((entry, idx) => {
        const active = idx === this.mentionState.selectedIndex ? " active" : "";
        return `
          <button
            type="button"
            class="chat-mention-item${active}"
            data-action="pick-mention"
            data-path="${escapeHtml(entry.path)}"
          >
            ${FILE_ICON_SVG}
            <span class="chat-mention-path">${escapeHtml(entry.path)}</span>
          </button>
        `;
      })
      .join("");
  }

  applyMentionSelection(filePath) {
    const val = this.composerInput.value;
    const before = val.slice(0, this.mentionState.startIdx);
    const after = val.slice(this.mentionState.endIdx);
    const inserted = `@${filePath} `;
    this.composerInput.value = `${before}${inserted}${after}`;
    const nextCaret = before.length + inserted.length;
    this.composerInput.focus();
    this.composerInput.selectionStart = nextCaret;
    this.composerInput.selectionEnd = nextCaret;
    this.autoResizeInput();
    this.closeMentionMenu();
  }

  closeMentionMenu() {
    this.mentionState.open = false;
    this.mentionState.items = [];
    if (this.mentionState.debounceTimer) {
      window.clearTimeout(this.mentionState.debounceTimer);
      this.mentionState.debounceTimer = null;
    }
    if (this.mentionMenuEl) {
      this.mentionMenuEl.classList.add("hidden");
      this.mentionMenuEl.innerHTML = "";
    }
  }

  detectSlashTrigger() {
    if (!this.composerInput || !this.slashMenuEl) {
      return;
    }
    const val = this.composerInput.value;
    const caret = this.composerInput.selectionStart ?? val.length;
    const beforeCaret = val.slice(0, caret);
    const slashMatch = beforeCaret.match(/^\s*\/([^\s/]*)$/);
    const dollarMatch =
      !slashMatch && this.session.agent_type === "codex"
        ? beforeCaret.match(/(?:^|\s)\$([^\s$]*)$/)
        : null;

    let trigger = "/";
    let query = "";
    if (slashMatch) {
      trigger = "/";
      query = slashMatch[1];
    } else if (dollarMatch) {
      trigger = "$";
      query = dollarMatch[1];
    } else {
      this.closeSlashMenu();
      return;
    }

    const startIdx = caret - query.length - 1;
    this.slashState.open = true;
    this.slashState.trigger = trigger;
    this.slashState.query = query;
    this.slashState.startIdx = startIdx;
    this.slashState.endIdx = caret;
    this.slashState.selectedIndex = 0;
    this.ensureSlashCommandsLoaded();
    this.updateSlashMatches();
  }

  ensureSlashCommandsLoaded() {
    const now = Date.now();
    if (
      this.slashState.loaded &&
      (this.slashState.allCommands.length > 0 || now < this.slashState.emptyRetryAfter)
    ) {
      return;
    }
    if (this.slashState.inFlightPromise) {
      return;
    }
    this.slashState.loading = true;
    const req = api
      .listSessionCommands(this.sessionId)
      .then((res) => {
        if (this.disposed) {
          return;
        }
        const list = res && Array.isArray(res.commands) ? res.commands : [];
        this.slashState.allCommands = list;
        this.slashState.loaded = true;
        this.slashState.emptyRetryAfter = list.length > 0 ? 0 : Date.now() + 15000;
      })
      .catch(() => {
        if (this.disposed) {
          return;
        }
        this.slashState.allCommands = [];
        this.slashState.loaded = true;
        this.slashState.emptyRetryAfter = Date.now() + 15000;
      })
      .finally(() => {
        this.slashState.inFlightPromise = null;
        this.slashState.loading = false;
        if (!this.disposed && this.slashState.open) {
          this.updateSlashMatches();
        }
      });
    this.slashState.inFlightPromise = req;
  }

  updateSlashMatches() {
    const needle = String(this.slashState.query || "").trim().toLowerCase();
    const all = this.slashState.allCommands || [];
    let matched = [];
    if (!needle) {
      matched = all.slice(0, 48);
    } else {
      const scored = [];
      for (const cmd of all) {
        const name = String(cmd.name || "").toLowerCase();
        const aliases = Array.isArray(cmd.aliases)
          ? cmd.aliases.map((a) => String(a || "").toLowerCase())
          : [];
        const desc = String(cmd.description || "").toLowerCase();
        let rank = -1;
        if (name.startsWith(needle) || aliases.some((a) => a.startsWith(needle))) {
          rank = 0;
        } else if (name.includes(needle) || aliases.some((a) => a.includes(needle))) {
          rank = 1;
        } else if (desc.includes(needle)) {
          rank = 2;
        }
        if (rank >= 0) {
          scored.push({ rank, cmd });
        }
      }
      scored.sort((a, b) => a.rank - b.rank || String(a.cmd.name).localeCompare(String(b.cmd.name)));
      matched = scored.slice(0, 24).map((s) => s.cmd);
    }
    this.slashState.items = matched;
    if (this.slashState.selectedIndex >= matched.length) {
      this.slashState.selectedIndex = 0;
    }
    this.renderSlashMenu();
  }

  renderSlashMenu() {
    if (!this.slashMenuEl) {
      return;
    }
    if (!this.slashState.open) {
      this.slashMenuEl.classList.add("hidden");
      this.slashMenuEl.innerHTML = "";
      return;
    }
    this.slashMenuEl.classList.remove("hidden");
    const agentLabel =
      this.session.agent_type === "claude"
        ? "Claude"
        : this.session.agent_type === "codex"
          ? "Codex"
          : this.session.agent_type || "Agent";

    if (this.slashState.loading && this.slashState.allCommands.length === 0) {
      this.slashMenuEl.innerHTML = `<div class="chat-mention-empty">Loading available ${escapeHtml(agentLabel)} commands...</div>`;
      return;
    }
    if (this.slashState.items.length === 0) {
      const typed = `${this.slashState.trigger}${this.slashState.query || ""}`;
      const noun = this.session.agent_type === "codex" ? "skill" : "command";
      this.slashMenuEl.innerHTML = `<div class="chat-mention-empty" data-testid="chat-slash-empty">No matching ${escapeHtml(noun)} for "${escapeHtml(typed)}" in this ${escapeHtml(agentLabel)} environment</div>`;
      return;
    }

    const heading =
      this.session.agent_type === "codex"
        ? `Codex Skills (${this.slashState.items.length})`
        : `Claude Commands (${this.slashState.items.length})`;
    const itemsHtml = this.slashState.items
      .map((cmd, idx) => {
        const active = idx === this.slashState.selectedIndex ? " active" : "";
        const token = cmd.insert_text || `${cmd.prefix || "/"}${cmd.name}`;
        const hintHtml = cmd.argument_hint
          ? `<span class="chat-slash-hint">${escapeHtml(cmd.argument_hint)}</span>`
          : "";
        const scopeHtml =
          cmd.scope && cmd.scope !== "builtin"
            ? `<span class="chat-slash-scope">${escapeHtml(cmd.scope)}</span>`
            : "";
        const descHtml = cmd.description
          ? `<div class="chat-slash-desc">${escapeHtml(cmd.description)}</div>`
          : "";
        return `
          <button
            type="button"
            class="chat-slash-item${active}"
            data-action="pick-slash"
            data-index="${idx}"
            data-command="${escapeHtml(cmd.name)}"
            data-testid="chat-slash-item"
          >
            <div class="chat-slash-item-top">
              <span class="chat-slash-cmd">${escapeHtml(token)}</span>
              ${hintHtml}
              ${scopeHtml}
            </div>
            ${descHtml}
          </button>
        `;
      })
      .join("");

    this.slashMenuEl.innerHTML = `
      <div class="chat-slash-header">
        <span>${escapeHtml(heading)}</span>
        <span class="mono">Tab / Enter</span>
      </div>
      ${itemsHtml}
    `;

    const activeEl = this.slashMenuEl.querySelector(".chat-slash-item.active");
    if (activeEl && typeof activeEl.scrollIntoView === "function") {
      activeEl.scrollIntoView({ block: "nearest" });
    }
  }

  applySlashSelection(cmd) {
    if (!cmd || !this.composerInput) {
      return;
    }
    const val = this.composerInput.value;
    const before = val.slice(0, this.slashState.startIdx);
    const after = val.slice(this.slashState.endIdx);
    const token = cmd.insert_text || `${cmd.prefix || "/"}${cmd.name}`;
    const inserted = `${token} `;
    this.composerInput.value = `${before}${inserted}${after}`;
    const nextCaret = before.length + inserted.length;
    this.composerInput.focus();
    this.composerInput.selectionStart = nextCaret;
    this.composerInput.selectionEnd = nextCaret;
    this.autoResizeInput();
    this.closeSlashMenu();
  }

  closeSlashMenu() {
    this.slashState.open = false;
    this.slashState.items = [];
    if (this.slashMenuEl) {
      this.slashMenuEl.classList.add("hidden");
      this.slashMenuEl.innerHTML = "";
    }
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
          this.handleFailedOpensCap();
          return;
        }
      }

      const delay = Math.min(500 * 2 ** this.reconnectAttempt, 5000);
      this.reconnectAttempt += 1;
      this.setConnectionState("reconnecting");
      this.reconnectTimer = window.setTimeout(() => {
        this.connect();
      }, delay);
    };
  }

  async handleFailedOpensCap() {
    this.setConnectionState("closed");
    if (this.disposed) {
      return;
    }
    try {
      const authStatus = await api.getAuthStatus();
      if (this.disposed) {
        return;
      }
      if (authStatus.auth_required && !authStatus.authenticated) {
        if (this.callbacks.onAuthExpired) {
          this.callbacks.onAuthExpired();
        }
        return;
      }
    } catch {
      return;
    }
    try {
      const sessionsRes = await api.listSessions();
      if (this.disposed) {
        return;
      }
      const exists = (sessionsRes.sessions || []).some((s) => s.id === this.sessionId);
      if (!exists && this.callbacks.onSessionMissing) {
        this.callbacks.onSessionMissing(this.sessionId);
      }
    } catch {}
  }

  handleWsEvent(event) {
    if (event.type === "snapshot") {
      this.clearArmedRewind();
      if (event.session) {
        this.session = { ...this.session, ...event.session };
        this.syncComposerControls();
        if (this.callbacks.onSessionUpdated) {
          this.callbacks.onSessionUpdated(this.session);
        }
      }
      this.messages = Array.isArray(event.messages) ? event.messages.map((m) => ({ ...m })) : [];
      this.pendingApprovals.clear();
      for (const ap of event.pending_approvals || []) {
        if (ap && ap.request_id && ap.status !== "resolved") {
          this.pendingApprovals.set(ap.request_id, ap);
        }
      }
      this.renderTimeline();
      return;
    }

    if (event.type === "message_added" && event.message) {
      const incoming = { ...event.message };
      const idx = this.messages.findIndex((m) => m.id === incoming.id);
      if (idx >= 0) {
        this.messages[idx] = incoming;
      } else {
        this.messages.push(incoming);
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
        target.metadata[field] = `${target.metadata[field] || ""}${event.delta || ""}`;
      }
      if (!this.patchMessageInPlace(target)) {
        this.renderTimeline();
      } else if (this.pinnedToBottom) {
        this.scrollToBottom();
      }
      return;
    }

    if (event.type === "message_updated" && event.message) {
      const incoming = { ...event.message };
      const idx = this.messages.findIndex((m) => m.id === incoming.id);
      if (idx >= 0) {
        this.messages[idx] = incoming;
      } else {
        this.messages.push(incoming);
      }
      this.renderTimeline();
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
      this.renderTimeline();
      return;
    }

    if (event.type === "status") {
      this.session.status = event.status || "idle";
      this.session.exit_code = event.exit_code ?? null;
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
        this.renderMermaidBlocks(prose);
        return true;
      }
    }
    if (msg.kind === "thinking") {
      const body = el.querySelector('[data-role="thinking-body"]');
      if (body) {
        body.textContent = msg.content || "";
        return true;
      }
    }
    return false;
  }

  renderApprovalCard(ap) {
    const reqId = ap.request_id;
    const busy = this.submittingApprovals.has(reqId);
    const disabledAttr = busy ? " disabled" : "";
    const detailPreview = safeJsonPretty(ap.input);
    return `
      <div class="chat-approval-card" data-testid="approval-card-${escapeHtml(reqId)}">
        <div class="chat-approval-top">
          <div class="chat-approval-title-row">
            <span class="status-dot status-needs_input"></span>
            <span class="chat-approval-badge">Needs You</span>
            <strong class="chat-approval-title">${escapeHtml(ap.title || ap.tool_name || "Approval Required")}</strong>
          </div>
          ${ap.tool_name ? `<span class="chat-approval-tool">${escapeHtml(ap.tool_name)}</span>` : ""}
        </div>
        ${ap.summary ? `<div class="chat-approval-summary">${escapeHtml(ap.summary)}</div>` : ""}
        ${detailPreview ? `<pre class="chat-approval-preview">${escapeHtml(detailPreview)}</pre>` : ""}
        <div class="chat-approval-actions">
          <button
            type="button"
            class="btn btn-primary btn-xs"
            data-action="resolve-approval"
            data-request-id="${escapeHtml(reqId)}"
            data-decision="allow"
            data-testid="approval-allow-btn"
            ${disabledAttr}
          >Allow</button>
          <button
            type="button"
            class="btn btn-secondary btn-xs"
            data-action="resolve-approval"
            data-request-id="${escapeHtml(reqId)}"
            data-decision="allow_session"
            data-testid="approval-allow-session-btn"
            ${disabledAttr}
          >Allow for session</button>
          <button
            type="button"
            class="btn btn-ghost btn-xs chat-deny-btn"
            data-action="resolve-approval"
            data-request-id="${escapeHtml(reqId)}"
            data-decision="deny"
            data-testid="approval-deny-btn"
            ${disabledAttr}
          >Deny</button>
        </div>
      </div>
    `;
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

  setActiveTurnHighlight(turnId) {
    this.activeTurnId = turnId || "";
    if (!this.turnRailEl) {
      return;
    }
    const ticks = this.turnRailEl.querySelectorAll(".chat-turn-tick");
    for (const tick of ticks) {
      const isActive = tick.dataset.turnId === this.activeTurnId;
      tick.classList.toggle("active", isActive);
      tick.setAttribute("aria-current", isActive ? "true" : "false");
    }
    const items = this.turnRailEl.querySelectorAll(".chat-turn-anchor-item");
    for (const item of items) {
      const isActive = item.dataset.turnId === this.activeTurnId;
      item.classList.toggle("active", isActive);
      item.setAttribute("aria-current", isActive ? "true" : "false");
    }
  }

  scheduleScrollSpy() {
    if (this.disposed || this.scrollSpyRaf !== null) {
      return;
    }
    this.scrollSpyRaf = window.requestAnimationFrame(() => {
      this.scrollSpyRaf = null;
      this.syncActiveTurnFromScroll();
    });
  }

  syncActiveTurnFromScroll() {
    if (this.disposed || !this.timelineEl || this.lastTurns.length === 0) {
      return;
    }
    if (performance.now() < this.programmaticScrollUntil) {
      return;
    }
    const turnEls = this.timelineEl.querySelectorAll(".chat-turn[data-turn-id]");
    if (turnEls.length === 0) {
      return;
    }
    const distanceFromBottom =
      this.timelineEl.scrollHeight - this.timelineEl.scrollTop - this.timelineEl.clientHeight;
    let activeId = turnEls[0].dataset.turnId || "";
    if (distanceFromBottom <= 16 && this.timelineEl.scrollTop > 0) {
      activeId = turnEls[turnEls.length - 1].dataset.turnId || activeId;
    } else {
      const timelineTop = this.timelineEl.getBoundingClientRect().top;
      for (const el of turnEls) {
        const topDelta = el.getBoundingClientRect().top - timelineTop;
        if (topDelta <= 56) {
          activeId = el.dataset.turnId || activeId;
        } else {
          break;
        }
      }
    }
    if (activeId !== this.activeTurnId) {
      this.setActiveTurnHighlight(activeId);
    }
  }

  jumpToTurn(turnId) {
    if (!this.timelineEl || !turnId) {
      return;
    }
    const targetEl = this.timelineEl.querySelector(`.chat-turn[data-turn-id="${CSS.escape(turnId)}"]`);
    if (!targetEl) {
      return;
    }
    const timelineRect = this.timelineEl.getBoundingClientRect();
    const targetRect = targetEl.getBoundingClientRect();
    const maxScroll = Math.max(0, this.timelineEl.scrollHeight - this.timelineEl.clientHeight);
    const targetTop = Math.min(
      maxScroll,
      Math.max(0, this.timelineEl.scrollTop + (targetRect.top - timelineRect.top) - 12)
    );
    this.pinnedToBottom = maxScroll - targetTop < 24;
    this.programmaticScrollUntil = performance.now() + 700;
    this.timelineEl.scrollTo({ top: targetTop, behavior: "smooth" });
    this.setActiveTurnHighlight(turnId);

    for (const prev of this.timelineEl.querySelectorAll(".chat-turn.is-turn-highlight")) {
      prev.classList.remove("is-turn-highlight");
    }
    targetEl.classList.add("is-turn-highlight");
    if (this.highlightTimer) {
      window.clearTimeout(this.highlightTimer);
    }
    this.highlightTimer = window.setTimeout(() => {
      this.highlightTimer = null;
      targetEl.classList.remove("is-turn-highlight");
    }, 950);
  }

  renderTurnRail(turns) {
    if (!this.turnRailEl || !this.turnTicksEl || !this.turnPopoverEl) {
      return;
    }
    if (!Array.isArray(turns) || turns.length === 0) {
      this.turnRailEl.classList.add("hidden");
      this.turnTicksEl.innerHTML = "";
      this.turnPopoverEl.innerHTML = "";
      this.activeTurnId = "";
      this.lastRailSignature = "";
      return;
    }

    this.turnRailEl.classList.remove("hidden");
    const validIds = new Set(turns.map((t) => t.id));
    if (!this.activeTurnId || !validIds.has(this.activeTurnId)) {
      this.activeTurnId = turns[turns.length - 1].id;
    }

    let totalFoldable = 0;
    let expandedFoldable = 0;
    for (const turn of turns) {
      for (const fid of turn.foldableIds) {
        totalFoldable += 1;
        if (this.isFoldOpen(fid, turn.isActiveTurn)) {
          expandedFoldable += 1;
        }
      }
    }

    const railSignature = [
      totalFoldable > 0 ? (expandedFoldable > 0 ? "c" : "e") : "n",
      ...turns.map(
        (t) => `${t.id}\x1f${t.index}\x1f${t.anchorLabel}\x1f${t.isActiveTurn ? 1 : 0}\x1f${t.totalIntermediateSteps}`
      ),
    ].join("\x1e");

    if (railSignature === this.lastRailSignature) {
      this.setActiveTurnHighlight(this.activeTurnId);
      return;
    }
    this.lastRailSignature = railSignature;

    const prevListEl = this.turnPopoverEl.querySelector(".chat-turn-popover-list");
    const prevListScrollTop = prevListEl ? prevListEl.scrollTop : 0;
    const prevTicksScrollTop = this.turnTicksEl.scrollTop;
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    const restoreToggleAllFocus = Boolean(
      activeEl &&
        this.turnPopoverEl.contains(activeEl) &&
        activeEl.matches('[data-action="toggle-all-turn-steps"]')
    );

    const toggleAllBtnHtml =
      totalFoldable > 0
        ? `<button
            type="button"
            class="chat-turn-popover-action"
            data-action="toggle-all-turn-steps"
            data-expand="${expandedFoldable > 0 ? "0" : "1"}"
            data-testid="chat-turn-toggle-all-btn"
          >${expandedFoldable > 0 ? "Collapse all" : "Expand all"}</button>`
        : "";

    this.turnTicksEl.innerHTML = turns
      .map((turn) => {
        const isActive = turn.id === this.activeTurnId;
        const statusCls = turn.isActiveTurn ? " is-running" : "";
        const title = `#${turn.index} ${turn.anchorLabel}`;
        return `
          <button
            type="button"
            class="chat-turn-tick${isActive ? " active" : ""}${statusCls}"
            data-action="jump-turn"
            data-turn-id="${escapeHtml(turn.id)}"
            data-turn-index="${turn.index}"
            data-testid="chat-turn-tick"
            title="${escapeHtml(title)}"
            aria-label="${escapeHtml(title)}"
            aria-current="${isActive ? "true" : "false"}"
          ><span class="chat-turn-tick-bar"></span></button>
        `;
      })
      .join("");

    const listHtml = turns
      .map((turn) => {
        const isActive = turn.id === this.activeTurnId;
        const metaText = turn.isActiveTurn
          ? "Running"
          : turn.totalIntermediateSteps > 0
            ? `${turn.totalIntermediateSteps} ${turn.totalIntermediateSteps === 1 ? "step" : "steps"}`
            : "";
        return `
          <button
            type="button"
            class="chat-turn-anchor-item${isActive ? " active" : ""}${turn.isActiveTurn ? " is-running" : ""}"
            data-action="jump-turn"
            data-turn-id="${escapeHtml(turn.id)}"
            data-turn-index="${turn.index}"
            data-testid="chat-turn-anchor-item"
            aria-current="${isActive ? "true" : "false"}"
          >
            <span class="chat-turn-anchor-num mono">${turn.index}</span>
            <span class="chat-turn-anchor-label">${escapeHtml(turn.anchorLabel)}</span>
            ${metaText ? `<span class="chat-turn-anchor-meta">${escapeHtml(metaText)}</span>` : ""}
          </button>
        `;
      })
      .join("");

    this.turnPopoverEl.innerHTML = `
      <div class="chat-turn-popover-header">
        <span class="chat-turn-popover-title">Turns (${turns.length})</span>
        ${toggleAllBtnHtml}
      </div>
      <div class="chat-turn-popover-list">${listHtml}</div>
    `;

    this.turnTicksEl.scrollTop = prevTicksScrollTop;
    const nextListEl = this.turnPopoverEl.querySelector(".chat-turn-popover-list");
    if (nextListEl && prevListScrollTop > 0) {
      nextListEl.scrollTop = prevListScrollTop;
    }
    if (restoreToggleAllFocus) {
      const nextBtn = this.turnPopoverEl.querySelector('[data-action="toggle-all-turn-steps"]');
      if (nextBtn) {
        nextBtn.focus();
      }
    }
  }

  renderUserMessageHtml(msg) {
    const meta = msg.metadata || {};
    const isSteered = Boolean(meta.steered || meta.is_steered || meta.steer);
    const rewindDisabled = this.isBusy();
    const isArmed = !rewindDisabled && this.armedRewindId === msg.id;
    const rewindTitle = this.isTurnActive()
      ? "Stop the current turn before rewinding"
      : this.rewinding
        ? "Rewinding conversation..."
        : this.forking
          ? "Forking conversation..."
          : isArmed
            ? "Click again to confirm rewind (deletes this and later turns; files on disk stay untouched)"
            : "Rewind conversation to this message";
    const actionsHtml = isSteered
      ? ""
      : `<div class="chat-user-actions${isArmed ? " is-armed" : ""}">
          <button
            type="button"
            class="chat-rewind-btn${isArmed ? " is-armed" : ""}"
            data-action="rewind-message"
            data-message-id="${escapeHtml(msg.id)}"
            data-armed="${isArmed ? "1" : "0"}"
            data-testid="chat-rewind-btn"
            title="${escapeHtml(rewindTitle)}"
            ${rewindDisabled ? "disabled" : ""}
          >${isArmed ? "Confirm?" : "↺ Rewind"}</button>
        </div>`;
    const attachments = Array.isArray(meta.attachments) ? meta.attachments : [];
    const attachmentsHtml =
      attachments.length > 0
        ? `<div class="chat-msg-attachments" data-testid="chat-msg-attachments">${attachments
            .map((att) => {
              const url = escapeHtml(att.url || "");
              const filename = escapeHtml(att.filename || "image");
              return `<button type="button" class="chat-msg-thumb-btn" data-action="preview-image" data-src="${url}" data-filename="${filename}" title="${filename}"><img src="${url}" alt="${filename}" class="chat-msg-thumb" data-action="preview-image" data-src="${url}" data-filename="${filename}" loading="lazy"></button>`;
            })
            .join("")}</div>`
        : "";
    const hasTextContent = Boolean(String(msg.content || "").trim());
    const textHtml =
      hasTextContent || attachments.length === 0
        ? `<div class="chat-user-content">${renderUserPrompt(msg.content || "")}</div>`
        : "";
    return `
      <div class="chat-msg chat-msg-user${isSteered ? " is-steered" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-msg-user">
        ${actionsHtml}
        <div class="chat-user-bubble">
          ${isSteered ? `<span class="chat-steered-tag" data-testid="chat-steered-tag">Steered</span>` : ""}
          ${attachmentsHtml}
          ${textHtml}
        </div>
      </div>
    `;
  }

  collectNestedHiddenIds(msg, subagentChildrenByParentId, depth = 0) {
    if (!msg) {
      return;
    }
    this.hiddenMessageIds.add(msg.id);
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
      this.collectNestedHiddenIds(child, subagentChildrenByParentId, depth + 1);
    }
  }

  renderSubagentCardHtml(msg, resultByToolUseId, subagentChildrenByParentId, { depth = 0 } = {}) {
    const meta = msg.metadata || {};
    const input = meta.input && typeof meta.input === "object" ? meta.input : {};
    const key = meta.tool_use_id || meta.item_id;
    const keyStr = key ? String(key) : "";
    const pairedResult = keyStr ? resultByToolUseId.get(keyStr) : null;
    const children =
      keyStr && subagentChildrenByParentId && depth < 4
        ? subagentChildrenByParentId.get(keyStr) || []
        : [];
    const isOpen = this.expandedIds.has(msg.id);
    if (!isOpen) {
      for (const child of children) {
        this.collectNestedHiddenIds(child, subagentChildrenByParentId, depth + 1);
      }
    }

    const roleLabel = String(
      meta.subagent_role ||
        input.subagent_type ||
        input.role ||
        input.name ||
        meta.subagent_action ||
        "Subagent"
    ).trim();
    const rawTitle = String(
      meta.subagent_title || input.description || input.title || msg.content || "Subagent task"
    ).trim();
    const cleanTitle =
      roleLabel && rawTitle.toLowerCase().startsWith(`${roleLabel.toLowerCase()}:`)
        ? rawTitle.slice(roleLabel.length + 1).trim() || rawTitle
        : rawTitle;
    const modelLabel = compactModelLabel(meta.subagent_model || input.model || "");
    const promptText = String(meta.subagent_prompt || input.prompt || "").trim();
    const resultText = pairedResult
      ? String(pairedResult.content || "").trim()
      : String(meta.output || "").trim();
    const states = Array.isArray(meta.subagent_states) ? meta.subagent_states : [];
    const activity = String(meta.subagent_activity || "").trim();
    const isErrorResult = Boolean(
      (pairedResult && pairedResult.metadata && pairedResult.metadata.is_error) ||
        meta.is_error ||
        msg.status === "error"
    );
    const isRunning = msg.status === "running";

    const stepCount = children.length;
    const statusParts = [];
    if (isRunning) {
      statusParts.push(activity ? activity : "Running");
    } else if (isErrorResult) {
      statusParts.push("Failed");
    } else {
      statusParts.push("Done");
    }
    if (stepCount > 0) {
      statusParts.push(`${stepCount} ${stepCount === 1 ? "step" : "steps"}`);
    } else if (states.length > 0) {
      statusParts.push(`${states.length} ${states.length === 1 ? "agent" : "agents"}`);
    }
    const statusText = statusParts.join(" · ");
    const hasBody = Boolean(promptText || states.length > 0 || children.length > 0 || resultText);

    let bodyHtml = "";
    if (isOpen && hasBody) {
      const sections = [];
      if (promptText) {
        sections.push(`
          <div class="chat-subagent-section">
            <div class="chat-tool-section-label">Task</div>
            <div class="chat-subagent-prompt">${escapeHtml(promptText)}</div>
          </div>
        `);
      }
      if (states.length > 0) {
        const stateRows = states
          .map((st) => {
            const stStatus = String(st.status || "done");
            const stMsg = String(st.message || st.thread_id || "").trim();
            return `
              <div class="chat-subagent-state-row">
                <span class="chat-subagent-state-pill status-${escapeHtml(stStatus.toLowerCase())}">${escapeHtml(stStatus)}</span>
                <span class="chat-subagent-state-msg">${escapeHtml(stMsg)}</span>
              </div>
            `;
          })
          .join("");
        sections.push(`
          <div class="chat-subagent-section">
            <div class="chat-tool-section-label">Agents</div>
            <div class="chat-subagent-states">${stateRows}</div>
          </div>
        `);
      }
      if (children.length > 0) {
        const childHtml = children
          .map((child) =>
            this.renderMessageItemHtml(child, resultByToolUseId, {
              isIntermediate: true,
              subagentChildrenByParentId,
              depth: depth + 1,
            })
          )
          .join("");
        sections.push(`
          <div class="chat-subagent-section">
            <div class="chat-tool-section-label">Steps (${children.length})</div>
            <div class="chat-subagent-steps" data-testid="chat-subagent-steps">${childHtml}</div>
          </div>
        `);
      }
      if (resultText) {
        sections.push(`
          <div class="chat-subagent-section">
            <div class="chat-tool-section-label">Result</div>
            <div class="md-prose chat-subagent-result" data-testid="chat-subagent-result">${renderMarkdown(resultText)}</div>
          </div>
        `);
      }
      bodyHtml = `<div class="chat-subagent-body" data-testid="chat-subagent-body">${sections.join("")}</div>`;
    }

    return `
      <div
        class="chat-subagent-card${isOpen ? " open" : ""}${isRunning ? " is-running" : ""}${isErrorResult ? " tool-error" : ""}"
        data-msg-id="${escapeHtml(msg.id)}"
        data-testid="chat-subagent-card"
      >
        <button
          type="button"
          class="chat-subagent-row"
          data-action="toggle-collapse"
          data-collapse-id="${escapeHtml(msg.id)}"
          data-testid="chat-subagent-toggle"
          aria-expanded="${isOpen ? "true" : "false"}"
        >
          <span class="chat-subagent-main">
            ${SUBAGENT_ICON_SVG}
            <span class="chat-subagent-badge">${escapeHtml(roleLabel)}</span>
            <span class="chat-subagent-title" title="${escapeHtml(cleanTitle)}">${escapeHtml(cleanTitle)}</span>
            ${modelLabel ? `<span class="chat-subagent-model">${escapeHtml(modelLabel)}</span>` : ""}
          </span>
          <span class="chat-subagent-right">
            ${isRunning ? SPINNER_SVG : ""}
            <span class="chat-subagent-status${isRunning ? " is-running" : ""}${isErrorResult ? " is-error" : ""}">${escapeHtml(statusText)}</span>
            ${hasBody ? CHEVRON_SVG : ""}
          </span>
        </button>
        ${bodyHtml}
      </div>
    `;
  }

  renderMessageItemHtml(
    msg,
    resultByToolUseId,
    { isIntermediate = false, subagentChildrenByParentId = null, depth = 0 } = {}
  ) {
    if (msg.role === "user" && msg.kind === "text") {
      return this.renderUserMessageHtml(msg);
    }

    if (isSubagentToolMessage(msg) && depth < 4) {
      return this.renderSubagentCardHtml(msg, resultByToolUseId, subagentChildrenByParentId, { depth });
    }

    if (msg.kind === "thinking") {
      const isOpen = this.expandedIds.has(msg.id);
      const heading = msg.status === "streaming" ? "Thinking..." : "Thought process";
      return `
        <div class="chat-activity-block${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
          <button
            type="button"
            class="chat-activity-toggle"
            data-action="toggle-collapse"
            data-collapse-id="${escapeHtml(msg.id)}"
          >
            <span>${escapeHtml(heading)}</span>
            ${CHEVRON_SVG}
          </button>
          <div class="chat-thinking-body${isOpen ? "" : " hidden"}" data-role="thinking-body">${escapeHtml(msg.content || "")}</div>
        </div>
      `;
    }

    if (msg.kind === "turn_summary") {
      const isOpen = this.expandedIds.has(msg.id);
      const { label, details } = summarizeTurn(msg);
      const hasDetails = details.length > 0;
      return `
        <div class="chat-turn-summary${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
          <button
            type="button"
            class="chat-activity-toggle"
            data-action="toggle-collapse"
            data-collapse-id="${escapeHtml(msg.id)}"
          >
            <span>${escapeHtml(label)}</span>
            ${hasDetails ? CHEVRON_SVG : ""}
          </button>
          ${
            hasDetails
              ? `<div class="chat-summary-details${isOpen ? "" : " hidden"}">${details.map((d) => `<span>${escapeHtml(d)}</span>`).join("")}</div>`
              : ""
          }
        </div>
      `;
    }

    if (msg.kind === "tool_use") {
      const summary = summarizeToolCall(msg);
      const meta = msg.metadata || {};
      const key = meta.tool_use_id || meta.item_id;
      const pairedResult = key ? resultByToolUseId.get(String(key)) : null;
      const isOpen = this.expandedIds.has(msg.id);
      const targetHtml = summary.isFileLink
        ? `<button type="button" class="chat-tool-file-btn" data-action="open-file" data-path="${escapeHtml(summary.filePath)}">${escapeHtml(summary.target)}</button>`
        : `<span class="chat-tool-target">${escapeHtml(summary.target)}</span>`;
      const statsHtml =
        summary.additions > 0 || summary.deletions > 0
          ? `<span class="chat-tool-stats">${summary.additions > 0 ? `<span class="stat-add">+${summary.additions}</span>` : ""}${summary.deletions > 0 ? `<span class="stat-del">-${summary.deletions}</span>` : ""}</span>`
          : "";
      const inputText = safeJsonPretty(meta.input || (msg.content && msg.content !== summary.target ? msg.content : ""));
      const resultText = pairedResult
        ? String(pairedResult.content || "")
        : String(meta.output || "");
      const hasDetail = Boolean(inputText || resultText);
      const isErrorResult = Boolean(
        (pairedResult && pairedResult.metadata && pairedResult.metadata.is_error) ||
          meta.is_error ||
          msg.status === "error"
      );

      return `
        <div class="chat-tool-card${isOpen ? " open" : ""}${isErrorResult ? " tool-error" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-tool-card">
          <div class="chat-tool-row" data-action="toggle-collapse" data-collapse-id="${escapeHtml(msg.id)}">
            <div class="chat-tool-main">
              ${summary.icon}
              <span class="chat-tool-verb">${escapeHtml(summary.verb)}</span>
              ${targetHtml}
            </div>
            <div class="chat-tool-right">
              ${statsHtml}
              ${hasDetail ? CHEVRON_SVG : ""}
            </div>
          </div>
          ${
            hasDetail
              ? `<div class="chat-tool-detail${isOpen ? "" : " hidden"}">
                  ${inputText ? `<div class="chat-tool-section"><div class="chat-tool-section-label">Input</div><pre class="chat-tool-pre">${escapeHtml(inputText)}</pre></div>` : ""}
                  ${resultText ? `<div class="chat-tool-section"><div class="chat-tool-section-label">Output</div><pre class="chat-tool-pre">${escapeHtml(resultText)}</pre></div>` : ""}
                </div>`
              : ""
          }
        </div>
      `;
    }

    if (msg.kind === "tool_result") {
      const isOpen = this.expandedIds.has(msg.id);
      const preview = String(msg.content || "").trim().split("\n")[0].slice(0, 80);
      return `
        <div class="chat-tool-card${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
          <div class="chat-tool-row" data-action="toggle-collapse" data-collapse-id="${escapeHtml(msg.id)}">
            <div class="chat-tool-main">
              ${BASH_ICON_SVG}
              <span class="chat-tool-verb">Output</span>
              <span class="chat-tool-target">${escapeHtml(preview || "(empty)")}</span>
            </div>
            <div class="chat-tool-right">${CHEVRON_SVG}</div>
          </div>
          <div class="chat-tool-detail${isOpen ? "" : " hidden"}">
            <pre class="chat-tool-pre">${escapeHtml(msg.content || "")}</pre>
          </div>
        </div>
      `;
    }

    if (msg.kind === "approval") {
      const meta = msg.metadata || {};
      const decision = meta.decision || msg.status || "";
      return `
        <div class="chat-approval-resolved" data-msg-id="${escapeHtml(msg.id)}">
          <span class="chat-approval-resolved-label">${escapeHtml(meta.title || meta.tool_name || "Approval")}</span>
          <span class="chat-approval-decision">${escapeHtml(decision || "resolved")}</span>
        </div>
      `;
    }

    if (msg.kind === "error") {
      return `
        <div class="chat-error-card" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-error-card">
          ${escapeHtml(msg.content || "An error occurred.")}
        </div>
      `;
    }

    if (msg.role === "assistant" && msg.kind === "text") {
      return `
        <div class="chat-msg chat-msg-assistant${isIntermediate ? " is-intermediate" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-msg-assistant">
          <div class="md-prose" data-role="prose">${renderMarkdown(msg.content || "")}</div>
        </div>
      `;
    }

    return "";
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
      this.wasLastTurnActive = false;
      this.lastActiveTurnId = "";
      this.turnFoldOverrides.clear();
      this.renderTurnRail([]);
      const agentName =
        this.session.agent_type === "claude"
          ? "Claude Code"
          : this.session.agent_type === "codex"
            ? "Codex"
            : this.session.agent_type || "Agent";
      const runningHtml =
        this.session.status === "running"
          ? `<div class="chat-working-row">${SPINNER_SVG}<span>Working...</span></div>`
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
      {
        isActiveSession: this.isTurnActive(),
        pendingApprovalIds: new Set(this.pendingApprovals.keys()),
      }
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
    this.hiddenMessageIds.clear();

    const parts = [];

    for (let turnIdx = 0; turnIdx < turns.length; turnIdx += 1) {
      const turn = turns[turnIdx];
      const isLastTurn = turnIdx === turns.length - 1;
      const turnParts = [];
      if (turn.userMessage) {
        turnParts.push(this.renderUserMessageHtml(turn.userMessage));
      }

      for (const seg of turn.segments) {
        if (seg.steeredUser) {
          turnParts.push(this.renderUserMessageHtml(seg.steeredUser));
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
              this.collectNestedHiddenIds(item, subagentChildrenByParentId, 0);
            }
          }
          const bodyHtml = isOpen
            ? `<div class="chat-turn-steps-body" data-testid="chat-turn-steps-body">
                ${seg.intermediateItems
                  .map((item) =>
                    this.renderMessageItemHtml(item, resultByToolUseId, {
                      isIntermediate: true,
                      subagentChildrenByParentId,
                    })
                  )
                  .join("")}
                ${
                  foldInfo.details.length > 0
                    ? `<div class="chat-summary-details">${foldInfo.details.map((d) => `<span>${escapeHtml(d)}</span>`).join("")}</div>`
                    : ""
                }
              </div>`
            : "";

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

        for (const finalMsg of seg.finalMessages) {
          turnParts.push(
            this.renderMessageItemHtml(finalMsg, resultByToolUseId, { subagentChildrenByParentId })
          );
        }
        for (const errMsg of seg.errors) {
          turnParts.push(this.renderMessageItemHtml(errMsg, resultByToolUseId));
        }
        for (const sumMsg of seg.standaloneSummaries) {
          turnParts.push(this.renderMessageItemHtml(sumMsg, resultByToolUseId));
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
      parts.push(this.renderApprovalCard(ap));
    }

    if (this.session.status === "running" && approvalsList.length === 0) {
      parts.push(`<div class="chat-working-row" data-testid="chat-working-indicator">${SPINNER_SVG}<span>Working...</span></div>`);
    }

    this.timelineEl.innerHTML = `<div class="chat-timeline-inner">${parts.join("")}</div>`;
    this.renderTurnRail(turns);
    this.renderMermaidBlocks();

    if (preserveScroll) {
      this.timelineEl.scrollTop = prevScrollTop;
      this.pinnedToBottom = this.checkNearBottom();
    } else if (shouldStick) {
      this.scrollToBottom();
    }
    this.scheduleScrollSpy();
  }

  setTheme(themeName) {
    this.theme = themeName === "light" ? "light" : "dark";
    this.renderMermaidBlocks();
  }

  renderMermaidBlocks(rootEl = this.timelineEl) {
    if (!rootEl || this.disposed) {
      return;
    }
    const currentTheme = this.theme || getDocumentTheme();
    const mermaidApi =
      typeof window !== "undefined" &&
      window.mermaid &&
      typeof window.mermaid.render === "function"
        ? window.mermaid
        : null;
    const blocks = rootEl.querySelectorAll(".md-mermaid-block");
    if (blocks.length === 0) {
      return;
    }

    const pending = [];
    for (const block of blocks) {
      if (block.dataset.mermaidIncomplete === "1") {
        continue;
      }
      if (block.dataset.mermaidTheme === currentTheme && block.dataset.mermaidRendered === "1") {
        continue;
      }
      const source = block.dataset.mermaidSource || "";
      const canvas = block.querySelector('[data-role="mermaid-canvas"]');
      if (!canvas) {
        continue;
      }
      if (!source.trim()) {
        canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code></code></pre>`;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      const cacheKey = `${currentTheme}\0${source}`;
      const cachedSvg = MERMAID_SVG_CACHE.get(cacheKey);
      if (cachedSvg) {
        canvas.innerHTML = cachedSvg;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      if (!mermaidApi) {
        canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code>${escapeHtml(source)}</code></pre>`;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      pending.push({ block, canvas, source, cacheKey, currentTheme });
    }

    if (pending.length > 0) {
      this.renderMermaidPending(mermaidApi, pending);
    }
  }

  renderMermaidPending(mermaidApi, pending) {
    mermaidRenderChain = mermaidRenderChain
      .then(async () => {
        for (const item of pending) {
          if (this.disposed || !item.block.isConnected) {
            continue;
          }
          const activeTheme = this.theme || getDocumentTheme();
          if (activeTheme !== item.currentTheme) {
            continue;
          }
          const cachedSvg = MERMAID_SVG_CACHE.get(item.cacheKey);
          if (cachedSvg) {
            item.canvas.innerHTML = cachedSvg;
            item.block.dataset.mermaidTheme = item.currentTheme;
            item.block.dataset.mermaidRendered = "1";
            continue;
          }
          const mermaidTheme = item.currentTheme === "light" ? "default" : "dark";
          if (mermaidInitTheme !== mermaidTheme && typeof mermaidApi.initialize === "function") {
            mermaidApi.initialize({
              startOnLoad: false,
              securityLevel: "strict",
              theme: mermaidTheme,
            });
            mermaidInitTheme = mermaidTheme;
          }
          const renderId = `orca-mmd-${++mermaidRenderSeq}`;
          try {
            const result = await mermaidApi.render(renderId, item.source);
            const svg = typeof result === "string" ? result : result && result.svg;
            if (!svg) {
              throw new Error("Empty mermaid SVG");
            }
            setCachedMermaidSvg(item.cacheKey, svg);
            if (!this.disposed && item.block.isConnected && (this.theme || getDocumentTheme()) === item.currentTheme) {
              item.canvas.innerHTML = svg;
              item.block.dataset.mermaidTheme = item.currentTheme;
              item.block.dataset.mermaidRendered = "1";
              if (this.pinnedToBottom) {
                this.scrollToBottom();
              }
            }
          } catch {
            cleanupMermaidArtifacts(renderId);
            if (!this.disposed && item.block.isConnected) {
              item.canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code>${escapeHtml(item.source)}</code></pre>`;
            }
          }
        }
      })
      .catch(() => {});
  }

  getModelEntries() {
    const agentType = this.session.agent_type;
    const rawServer =
      this.callbacks.getAvailableModels ? this.callbacks.getAvailableModels(agentType) || [] : [];
    const savedCustom = loadSavedCustomModels(agentType);
    const seenKeys = new Set();
    const merged = [];
    const pushEntry = (raw) => {
      const entry =
        typeof raw === "string"
          ? {
              id: raw.trim(),
              display_name: raw.trim(),
              resolved_model: "",
              description: "",
              supported_efforts: [],
              default_effort: "",
              is_default: false,
            }
          : raw && typeof raw === "object"
            ? {
                id: String(raw.id || "").trim(),
                display_name: String(raw.display_name || raw.id || "").trim(),
                resolved_model: String(raw.resolved_model || "").trim(),
                description: String(raw.description || "").trim(),
                supported_efforts: Array.isArray(raw.supported_efforts) ? raw.supported_efforts : [],
                default_effort: String(raw.default_effort || "").trim(),
                is_default: Boolean(raw.is_default),
              }
            : null;
      if (!entry || !entry.id) {
        return;
      }
      if (seenKeys.has(entry.id) || (entry.resolved_model && seenKeys.has(entry.resolved_model))) {
        return;
      }
      seenKeys.add(entry.id);
      if (entry.resolved_model) {
        seenKeys.add(entry.resolved_model);
      }
      merged.push(entry);
    };
    for (const m of rawServer) {
      pushEntry(m);
    }
    for (const m of savedCustom) {
      pushEntry(m);
    }
    if (this.session.model) {
      pushEntry(this.session.model);
    }
    return merged;
  }

  findModelEntry(modelId) {
    const target = String(modelId || "").trim();
    if (!target) {
      return null;
    }
    const entries = this.getModelEntries();
    return entries.find((m) => m.id === target) || entries.find((m) => m.resolved_model === target) || null;
  }

  getSupportedEfforts(entries) {
    const currentEntry =
      this.findModelEntry(this.session.model) || this.findModelEntry(this.session.resolved_model);
    if (currentEntry && currentEntry.supported_efforts.length > 0) {
      return currentEntry.supported_efforts;
    }
    const defaultEntry = entries.find((m) => m.is_default && m.supported_efforts.length > 0);
    if (defaultEntry) {
      return defaultEntry.supported_efforts;
    }
    const union = [];
    const seen = new Set();
    for (const entry of entries) {
      for (const eff of entry.supported_efforts || []) {
        if (eff && !seen.has(eff)) {
          seen.add(eff);
          union.push(eff);
        }
      }
    }
    return union;
  }

  renderModelMenu() {
    if (!this.modelMenuEl) {
      return;
    }
    const current = String(this.session.model || "").trim();
    const resolvedModel = String(this.session.resolved_model || "").trim();
    const currentEffort = String(this.session.reasoning_effort || "").trim();
    const entries = this.getModelEntries();
    const supportedEfforts = this.getSupportedEfforts(entries);

    let activeEntryIdx = -1;
    if (current) {
      activeEntryIdx = entries.findIndex((entry) => entry.id === current);
      if (activeEntryIdx === -1) {
        activeEntryIdx = entries.findIndex((entry) => entry.resolved_model === current);
      }
    }

    const itemsHtml = [
      `<button type="button" class="chat-model-option ${!current ? "active" : ""}" data-action="pick-model" data-model="" data-testid="model-option-default">
        <span class="chat-model-opt-label">
          <span class="chat-model-opt-name">Default (CLI config)</span>
          ${!current && resolvedModel ? `<span class="chat-model-opt-raw mono">${escapeHtml(resolvedModel)}</span>` : ""}
        </span>
        <span class="chat-model-opt-check">${!current ? "✓" : ""}</span>
      </button>`,
      ...entries.map((entry, idx) => {
        const isCurrent = Boolean(current) && idx === activeEntryIdx;
        const subParts = [];
        if (entry.resolved_model && entry.resolved_model !== entry.display_name) {
          subParts.push(entry.resolved_model);
        } else if (entry.id !== entry.display_name) {
          subParts.push(entry.id);
        }
        if (entry.is_default) {
          subParts.push("default");
        }
        const subText = subParts.join(" · ");
        return `<button type="button" class="chat-model-option ${isCurrent ? "active" : ""}" data-action="pick-model" data-model="${escapeHtml(entry.id)}" title="${escapeHtml(entry.description || entry.id)}">
          <span class="chat-model-opt-label">
            <span class="chat-model-opt-name">${escapeHtml(entry.display_name)}</span>
            ${subText ? `<span class="chat-model-opt-raw mono">${escapeHtml(subText)}</span>` : ""}
          </span>
          <span class="chat-model-opt-check">${isCurrent ? "✓" : ""}</span>
        </button>`;
      }),
    ].join("");

    let effortSectionHtml = "";
    if (supportedEfforts.length > 0) {
      const effortButtons = [
        `<button type="button" class="chat-effort-pill ${!currentEffort ? "active" : ""}" data-action="pick-effort" data-effort="" data-testid="effort-option-default">Default</button>`,
        ...supportedEfforts.map(
          (level) =>
            `<button type="button" class="chat-effort-pill ${currentEffort === level ? "active" : ""}" data-action="pick-effort" data-effort="${escapeHtml(level)}" data-testid="effort-option-${escapeHtml(level)}">${escapeHtml(level)}</button>`
        ),
      ].join("");
      effortSectionHtml = `
        <div class="chat-effort-section">
          <div class="chat-model-menu-header">Reasoning Effort</div>
          <div class="chat-effort-pills">${effortButtons}</div>
        </div>
      `;
    }

    this.modelMenuEl.innerHTML = `
      <div class="chat-model-menu-header">Model (${escapeHtml(this.session.agent_type)})</div>
      <div class="chat-model-list">${itemsHtml}</div>
      ${effortSectionHtml}
      <div class="chat-model-custom-row">
        <input type="text" class="chat-model-custom-input mono" data-testid="chat-model-custom-input" placeholder="Custom model ID..." />
        <button type="button" class="btn btn-sm" data-action="apply-custom-model" data-testid="chat-model-custom-apply">Use</button>
      </div>
    `;
  }

  openModelMenu() {
    if (!this.modelMenuEl || this.isBusy()) {
      return;
    }
    this.closeMentionMenu();
    this.closeSlashMenu();
    this.modelMenuOpen = true;
    this.renderModelMenu();
    this.modelMenuEl.classList.remove("hidden");
  }

  closeModelMenu() {
    this.modelMenuOpen = false;
    if (this.modelMenuEl) {
      this.modelMenuEl.classList.add("hidden");
    }
  }

  async selectModel(nextModel) {
    if (this.isBusy()) {
      this.closeModelMenu();
      return;
    }
    const clean = String(nextModel || "").trim();
    const prevModel = this.session.model || "";
    if (clean === prevModel) {
      this.closeModelMenu();
      return;
    }
    this.session.model = clean;
    this.syncComposerControls();
    if (this.modelMenuOpen) {
      this.renderModelMenu();
    }
    try {
      const res = await api.updateSession(this.sessionId, { model: clean });
      if (res.session && this.callbacks.onSessionUpdated) {
        this.callbacks.onSessionUpdated(res.session);
      }
      if (this.callbacks.onToast) {
        const entry = this.findModelEntry(clean);
        const label = clean ? (entry && entry.display_name) || clean : "CLI default";
        this.callbacks.onToast(`Model switched to ${label}`, "success");
      }
      this.closeModelMenu();
    } catch (err) {
      this.session.model = prevModel;
      this.syncComposerControls();
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    }
  }

  async selectReasoningEffort(nextEffort) {
    if (this.isBusy()) {
      this.closeModelMenu();
      return;
    }
    const clean = String(nextEffort || "").trim();
    const prevEffort = this.session.reasoning_effort || "";
    if (clean === prevEffort) {
      return;
    }
    this.session.reasoning_effort = clean;
    this.syncComposerControls();
    if (this.modelMenuOpen) {
      this.renderModelMenu();
    }
    try {
      const res = await api.updateSession(this.sessionId, { reasoning_effort: clean });
      if (res.session && this.callbacks.onSessionUpdated) {
        this.callbacks.onSessionUpdated(res.session);
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast(
          clean ? `Reasoning effort set to ${clean}` : "Reasoning effort reset to CLI default",
          "success"
        );
      }
    } catch (err) {
      this.session.reasoning_effort = prevEffort;
      this.syncComposerControls();
      if (this.modelMenuOpen) {
        this.renderModelMenu();
      }
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    }
  }

  dispose() {
    this.disposed = true;
    this.clearArmedRewind();
    this.closeMentionMenu();
    this.closeSlashMenu();
    this.closeModelMenu();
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
    if (this.scrollSpyRaf !== null) {
      window.cancelAnimationFrame(this.scrollSpyRaf);
      this.scrollSpyRaf = null;
    }
    if (this.highlightTimer) {
      window.clearTimeout(this.highlightTimer);
      this.highlightTimer = null;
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
    for (const pane of this.panes.values()) {
      pane.dispose();
    }
    this.panes.clear();
  }
}
