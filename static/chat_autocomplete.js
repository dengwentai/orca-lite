import { api } from "./api.js";
import { FILE_ICON_SVG } from "./chat_cards.js";
import { escapeHtml } from "./markdown.js";

const ORCA_CTL_SLASH_COMMAND = {
  name: "ctl",
  prefix: "/",
  insert_text: "/ctl",
  usage: "/ctl <instruction>",
  scope: "orca-ctl",
  description: "Hand off or control sessions via orca-ctl (worktree, repo, Claude <-> Codex)",
  argument_hint: "<instruction>",
};

export class ChatAutocompleteController {
  constructor({
    inputEl,
    mentionMenuEl,
    slashMenuEl,
    getSession,
    isOrcaCtlEnabled,
    isDisposed,
    onResizeInput,
  } = {}) {
    this.inputEl = inputEl || null;
    this.mentionMenuEl = mentionMenuEl || null;
    this.slashMenuEl = slashMenuEl || null;
    this.getSession = typeof getSession === "function" ? getSession : () => ({});
    this.isOrcaCtlEnabled = typeof isOrcaCtlEnabled === "function" ? isOrcaCtlEnabled : () => true;
    this.isDisposed = typeof isDisposed === "function" ? isDisposed : () => false;
    this.onResizeInput = typeof onResizeInput === "function" ? onResizeInput : () => {};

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

    this.bindMenuEvents();
  }

  bindMenuEvents() {
    if (this.mentionMenuEl) {
      this.mentionMenuEl.addEventListener("mousedown", (event) => {
        const item = event.target.closest('[data-action="pick-mention"]');
        if (item) {
          event.preventDefault();
          this.applyMentionSelection(item.dataset.path);
        }
      });
    }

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
  }

  isOpen() {
    return this.mentionState.open || this.slashState.open;
  }

  syncTriggers() {
    this.detectMentionTrigger();
    if (this.mentionState.open) {
      this.closeSlashMenu();
    } else {
      this.detectSlashTrigger();
    }
  }

  handleMenuKeydown(event, menuState, renderFn, selectFn, closeFn) {
    if (!menuState.open || event.isComposing) {
      return false;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const count = menuState.items.length;
      if (count > 0) {
        const delta = event.key === "ArrowDown" ? 1 : -1;
        menuState.selectedIndex = (menuState.selectedIndex + delta + count) % count;
        renderFn();
      }
      return true;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      const picked = menuState.items[menuState.selectedIndex];
      if (picked) {
        event.preventDefault();
        selectFn(picked);
        return true;
      }
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeFn();
      return true;
    }
    return false;
  }

  handleKeydown(event) {
    if (
      this.handleMenuKeydown(
        event,
        this.mentionState,
        () => this.renderMentionMenu(),
        (picked) => this.applyMentionSelection(picked.path),
        () => this.closeMentionMenu()
      )
    ) {
      return true;
    }
    return this.handleMenuKeydown(
      event,
      this.slashState,
      () => this.renderSlashMenu(),
      (picked) => this.applySlashSelection(picked),
      () => this.closeSlashMenu()
    );
  }

  triggerMention() {
    if (!this.inputEl) {
      return;
    }
    this.closeSlashMenu();
    this.inputEl.focus();
    const start = this.inputEl.selectionStart ?? this.inputEl.value.length;
    const before = this.inputEl.value.slice(0, start);
    const after = this.inputEl.value.slice(start);
    const prefix = before && !/\s$/.test(before) ? " @" : "@";
    this.inputEl.value = `${before}${prefix}${after}`;
    const caret = before.length + prefix.length;
    this.inputEl.selectionStart = caret;
    this.inputEl.selectionEnd = caret;
    this.onResizeInput();
    this.detectMentionTrigger();
  }

  triggerSlash() {
    if (!this.inputEl) {
      return;
    }
    const session = this.getSession();
    this.closeMentionMenu();
    this.inputEl.focus();
    const current = this.inputEl.value;
    const triggerChar = session.agent_type === "codex" && current.trim() ? "$" : "/";
    if (triggerChar === "/") {
      if (!/^\s*\//.test(current)) {
        this.inputEl.value = `/${current.replace(/^\s+/, "")}`;
      }
      const slashPos = this.inputEl.value.indexOf("/") + 1;
      this.inputEl.selectionStart = slashPos;
      this.inputEl.selectionEnd = slashPos;
    } else {
      const start = this.inputEl.selectionStart ?? current.length;
      const before = current.slice(0, start);
      const after = current.slice(start);
      const prefix = before && !/\s$/.test(before) ? " $" : "$";
      this.inputEl.value = `${before}${prefix}${after}`;
      const caret = before.length + prefix.length;
      this.inputEl.selectionStart = caret;
      this.inputEl.selectionEnd = caret;
    }
    this.onResizeInput();
    this.detectSlashTrigger();
  }

  detectMentionTrigger() {
    if (!this.inputEl) {
      return;
    }
    const val = this.inputEl.value;
    const caret = this.inputEl.selectionStart ?? val.length;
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
      if (this.isDisposed()) {
        return;
      }
      const reqId = ++this.mentionState.requestSeq;
      const session = this.getSession();
      try {
        const res = await api.listWorktreeFiles(session.worktree_id, { q: query || "" });
        if (this.isDisposed() || reqId !== this.mentionState.requestSeq || !this.mentionState.open) {
          return;
        }
        const entries = (res.entries || []).filter((e) => e.type !== "dir").slice(0, 12);
        this.mentionState.items = entries;
        this.mentionState.selectedIndex = 0;
      } catch {
        if (!this.isDisposed() && reqId === this.mentionState.requestSeq) {
          this.mentionState.items = [];
        }
      } finally {
        if (!this.isDisposed() && reqId === this.mentionState.requestSeq) {
          this.mentionState.loading = false;
          this.renderMentionMenu();
        }
      }
    }, 90);
  }

  renderMentionMenu() {
    if (!this.mentionMenuEl) {
      return;
    }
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
    if (!this.inputEl) {
      return;
    }
    const val = this.inputEl.value;
    const before = val.slice(0, this.mentionState.startIdx);
    const after = val.slice(this.mentionState.endIdx);
    const inserted = `@${filePath} `;
    this.inputEl.value = `${before}${inserted}${after}`;
    const nextCaret = before.length + inserted.length;
    this.inputEl.focus();
    this.inputEl.selectionStart = nextCaret;
    this.inputEl.selectionEnd = nextCaret;
    this.onResizeInput();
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
    if (!this.inputEl || !this.slashMenuEl) {
      return;
    }
    const session = this.getSession();
    const val = this.inputEl.value;
    const caret = this.inputEl.selectionStart ?? val.length;
    const beforeCaret = val.slice(0, caret);
    const slashMatch = beforeCaret.match(/^\s*\/([^\s/]*)$/);
    const dollarMatch =
      !slashMatch && session.agent_type === "codex"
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
    const session = this.getSession();
    this.slashState.loading = true;
    const req = api
      .listSessionCommands(session.id)
      .then((res) => {
        if (this.isDisposed()) {
          return;
        }
        const list = res && Array.isArray(res.commands) ? res.commands : [];
        this.slashState.allCommands = list;
        this.slashState.loaded = true;
        this.slashState.emptyRetryAfter = list.length > 0 ? 0 : Date.now() + 15000;
      })
      .catch(() => {
        if (this.isDisposed()) {
          return;
        }
        this.slashState.allCommands = [];
        this.slashState.loaded = true;
        this.slashState.emptyRetryAfter = Date.now() + 15000;
      })
      .finally(() => {
        this.slashState.inFlightPromise = null;
        this.slashState.loading = false;
        if (!this.isDisposed() && this.slashState.open) {
          this.updateSlashMatches();
        }
      });
    this.slashState.inFlightPromise = req;
  }

  getAvailableSlashCommands() {
    const base = Array.isArray(this.slashState.allCommands) ? this.slashState.allCommands : [];
    const includeCtl = this.slashState.trigger === "/" && Boolean(this.isOrcaCtlEnabled());
    if (!includeCtl) {
      return base;
    }
    const filtered = base.filter(
      (cmd) => !((cmd.prefix || "/") === "/" && String(cmd.name || "").toLowerCase() === "ctl")
    );
    return [ORCA_CTL_SLASH_COMMAND, ...filtered];
  }

  refreshSlashMenuIfOpen() {
    if (this.slashState.open) {
      this.updateSlashMatches();
    }
  }

  updateSlashMatches() {
    const needle = String(this.slashState.query || "").trim().toLowerCase();
    const all = this.getAvailableSlashCommands();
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
    const session = this.getSession();
    const agentLabel =
      session.agent_type === "claude"
        ? "Claude"
        : session.agent_type === "codex"
          ? "Codex"
          : session.agent_type || "Agent";

    if (this.slashState.loading && this.slashState.items.length === 0) {
      this.slashMenuEl.innerHTML = `<div class="chat-mention-empty">Loading available ${escapeHtml(agentLabel)} commands...</div>`;
      return;
    }
    if (this.slashState.items.length === 0) {
      const typed = `${this.slashState.trigger}${this.slashState.query || ""}`;
      const noun = session.agent_type === "codex" ? "skill" : "command";
      this.slashMenuEl.innerHTML = `<div class="chat-mention-empty" data-testid="chat-slash-empty">No matching ${escapeHtml(noun)} for "${escapeHtml(typed)}" in this ${escapeHtml(agentLabel)} environment</div>`;
      return;
    }

    const heading =
      session.agent_type === "codex"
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
    if (!cmd || !this.inputEl) {
      return;
    }
    const val = this.inputEl.value;
    const before = val.slice(0, this.slashState.startIdx);
    const after = val.slice(this.slashState.endIdx);
    const token = cmd.insert_text || `${cmd.prefix || "/"}${cmd.name}`;
    const inserted = `${token} `;
    this.inputEl.value = `${before}${inserted}${after}`;
    const nextCaret = before.length + inserted.length;
    this.inputEl.focus();
    this.inputEl.selectionStart = nextCaret;
    this.inputEl.selectionEnd = nextCaret;
    this.onResizeInput();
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

  closeAll() {
    this.closeMentionMenu();
    this.closeSlashMenu();
  }

  dispose() {
    this.closeAll();
  }
}
