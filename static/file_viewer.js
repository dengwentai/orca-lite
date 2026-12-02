import { api } from "./api.js";
import { escapeHtml, highlightCodeLines, normalizeLanguage } from "./markdown.js";
import { copyTextToClipboard } from "./ui_utils.js";

const FOLDER_CLOSED_SVG = `<svg class="tree-icon tree-folder-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 4.2A1.2 1.2 0 0 1 3.2 3h3l1.4 1.5h5.2A1.2 1.2 0 0 1 14 5.7v6.1a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 11.8V4.2z"></path></svg>`;
const FILE_SVG = `<svg class="tree-icon tree-file-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;
const CHEVRON_SVG = `<svg class="tree-chevron" viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"></path></svg>`;

function formatBytes(size) {
  const bytes = Number(size || 0);
  if (!Number.isFinite(bytes) || bytes < 1024) {
    return `${Math.max(0, Math.round(bytes))} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function createFileExplorerState() {
  return {
    worktreeId: null,
    searchQuery: "",
    searchResults: [],
    searchLoading: false,
    rootLoading: false,
    expandedDirs: new Set(),
    dirEntries: new Map(),
    loadingDirs: new Set(),
  };
}

function renderTreeNodes(dirPath, depth, explorerState, activeFilePath) {
  const entries = explorerState.dirEntries.get(dirPath) || [];
  if (entries.length === 0) {
    if (dirPath === "" && explorerState.rootLoading) {
      return `<div class="inspector-empty">Loading files...</div>`;
    }
    if (dirPath === "") {
      return `<div class="inspector-empty">No files found in worktree.</div>`;
    }
    return `<div class="file-tree-empty-dir" style="padding-left:${depth * 14 + 26}px">(empty)</div>`;
  }

  return entries
    .map((entry) => {
      const padLeft = 8 + depth * 14;
      if (entry.type === "dir") {
        const isOpen = explorerState.expandedDirs.has(entry.path);
        const isLoading = explorerState.loadingDirs.has(entry.path);
        const childrenHtml = isOpen
          ? isLoading
            ? `<div class="file-tree-empty-dir" style="padding-left:${(depth + 1) * 14 + 26}px">Loading...</div>`
            : renderTreeNodes(entry.path, depth + 1, explorerState, activeFilePath)
          : "";
        return `
          <div class="file-tree-branch">
            <div
              class="file-tree-row file-tree-dir${isOpen ? " expanded" : ""}"
              style="padding-left:${padLeft}px"
              data-action="toggle-dir"
              data-path="${escapeHtml(entry.path)}"
              data-testid="file-tree-dir-${escapeHtml(entry.path)}"
            >
              ${CHEVRON_SVG}
              ${FOLDER_CLOSED_SVG}
              <span class="file-tree-name" title="${escapeHtml(entry.path)}">${escapeHtml(entry.name)}</span>
            </div>
            ${childrenHtml}
          </div>
        `;
      }

      const isActive = activeFilePath === entry.path;
      return `
        <div
          class="file-tree-row file-tree-file${isActive ? " selected" : ""}"
          style="padding-left:${padLeft + 15}px"
          data-action="open-explorer-file"
          data-path="${escapeHtml(entry.path)}"
          data-testid="file-tree-item"
        >
          ${FILE_SVG}
          <span class="file-tree-name" title="${escapeHtml(entry.path)}">${escapeHtml(entry.name)}</span>
          <button
            type="button"
            class="file-mention-btn"
            data-action="mention-file"
            data-path="${escapeHtml(entry.path)}"
            title="Insert @${escapeHtml(entry.path)} into Chat"
          >@</button>
        </div>
      `;
    })
    .join("");
}

function renderSearchResults(explorerState, activeFilePath) {
  if (explorerState.searchLoading && explorerState.searchResults.length === 0) {
    return `<div class="inspector-empty">Searching files...</div>`;
  }
  if (explorerState.searchResults.length === 0) {
    return `<div class="inspector-empty">No files matching "${escapeHtml(explorerState.searchQuery)}".</div>`;
  }
  return explorerState.searchResults
    .filter((entry) => entry.type !== "dir")
    .map((entry) => {
      const isActive = activeFilePath === entry.path;
      return `
        <div
          class="file-tree-row file-tree-file file-search-result${isActive ? " selected" : ""}"
          data-action="open-explorer-file"
          data-path="${escapeHtml(entry.path)}"
          data-testid="file-search-result"
        >
          ${FILE_SVG}
          <span class="file-tree-name mono" title="${escapeHtml(entry.path)}">${escapeHtml(entry.path)}</span>
          <button
            type="button"
            class="file-mention-btn"
            data-action="mention-file"
            data-path="${escapeHtml(entry.path)}"
            title="Insert @${escapeHtml(entry.path)} into Chat"
          >@</button>
        </div>
      `;
    })
    .join("");
}

export function renderFileExplorer(container, { activeWorktree, explorerState, activeFilePath }) {
  if (!activeWorktree) {
    container.innerHTML = `<div class="inspector-empty">Select a worktree to browse files.</div>`;
    return;
  }

  const prevInput = container.querySelector('[data-testid="file-search-input"]');
  const hadFocus = prevInput && document.activeElement === prevInput;
  const selStart = hadFocus ? prevInput.selectionStart : null;
  const selEnd = hadFocus ? prevInput.selectionEnd : null;

  const isSearching = Boolean((explorerState.searchQuery || "").trim());
  const prevScrollEl = container.querySelector(".file-tree-scroll");
  const preserveTreeScroll = Boolean(
    prevScrollEl &&
      prevScrollEl.dataset.worktreeId === String(activeWorktree.id) &&
      prevScrollEl.dataset.searching === (isSearching ? "1" : "0")
  );
  const prevTreeScrollTop = preserveTreeScroll ? prevScrollEl.scrollTop : 0;

  const listHtml = isSearching
    ? renderSearchResults(explorerState, activeFilePath)
    : renderTreeNodes("", 0, explorerState, activeFilePath);

  container.innerHTML = `
    <div class="file-explorer-panel" data-testid="file-explorer">
      <div class="file-explorer-toolbar">
        <input
          type="search"
          class="file-search-input"
          placeholder="Search files in worktree..."
          autocomplete="off"
          value="${escapeHtml(explorerState.searchQuery || "")}"
          data-action="file-search-input"
          data-testid="file-search-input"
        >
        <button
          type="button"
          class="btn btn-ghost btn-xs"
          data-action="refresh-files"
          title="Refresh file tree"
        >Refresh</button>
      </div>
      <div
        class="file-tree-scroll"
        data-testid="file-tree-list"
        data-worktree-id="${escapeHtml(activeWorktree.id)}"
        data-searching="${isSearching ? "1" : "0"}"
      >
        ${listHtml}
      </div>
    </div>
  `;

  if (preserveTreeScroll) {
    const nextScrollEl = container.querySelector(".file-tree-scroll");
    if (nextScrollEl) {
      nextScrollEl.scrollTop = prevTreeScrollTop;
    }
  }

  if (hadFocus) {
    const nextInput = container.querySelector('[data-testid="file-search-input"]');
    if (nextInput) {
      nextInput.focus();
      if (selStart !== null && selEnd !== null) {
        nextInput.setSelectionRange(selStart, selEnd);
      }
    }
  }
}

export class CodeViewerPane {
  constructor({ id, worktreeId, path }, callbacks = {}) {
    this.id = id;
    this.worktreeId = worktreeId;
    this.path = path;
    this.callbacks = callbacks;
    this.disposed = false;
    this.loading = true;
    this.saving = false;
    this.error = "";
    this.fileData = null;
    this.editing = false;
    this.draftContent = "";
    this.selStart = null;
    this.selEnd = null;
    this.lastRenderedPath = "";

    this.hostEl = document.createElement("div");
    this.hostEl.className = "code-viewer-root";
    this.hostEl.dataset.fileId = this.id;
    this.bindEvents();
    this.render();
    this.load();
  }

  mount(container) {
    if (this.disposed || !container) {
      return;
    }
    if (this.hostEl.parentElement !== container) {
      container.replaceChildren(this.hostEl);
    }
  }

  focus() {
    if (this.editing) {
      const ta = this.hostEl.querySelector('[data-testid="code-editor-textarea"]');
      if (ta) {
        ta.focus();
      }
    }
  }

  async load() {
    this.loading = true;
    this.error = "";
    this.render();
    try {
      const data = await api.readWorktreeFile(this.worktreeId, this.path);
      if (this.disposed) {
        return;
      }
      this.fileData = data;
      if (data && data.truncated) {
        this.editing = false;
      }
      this.draftContent = data.content || "";
      this.loading = false;
      this.render();
      if (this.selStart) {
        this.scrollSelectionIntoView();
      }
    } catch (err) {
      if (this.disposed) {
        return;
      }
      this.loading = false;
      this.error = err.message || "Failed to read file";
      this.render();
    }
  }

  setSelection(lineStart, lineEnd = lineStart) {
    if (!lineStart || !Number.isFinite(Number(lineStart))) {
      this.selStart = null;
      this.selEnd = null;
    } else {
      const a = Math.max(1, Number(lineStart));
      const b = Math.max(1, Number(lineEnd || lineStart));
      this.selStart = Math.min(a, b);
      this.selEnd = Math.max(a, b);
    }
    this.render();
    this.scrollSelectionIntoView();
  }

  scrollSelectionIntoView() {
    if (!this.selStart) {
      return;
    }
    const row = this.hostEl.querySelector(`[data-code-line="${this.selStart}"]`);
    if (row && typeof row.scrollIntoView === "function") {
      row.scrollIntoView({ block: "center" });
    }
  }

  formatMention() {
    if (this.selStart && this.selEnd) {
      const start = Math.min(this.selStart, this.selEnd);
      const end = Math.max(this.selStart, this.selEnd);
      if (start === end) {
        return `@${this.path}:L${start}`;
      }
      return `@${this.path}:L${start}-L${end}`;
    }
    return `@${this.path}`;
  }

  startEdit() {
    if (!this.fileData || this.fileData.is_binary || this.fileData.truncated) {
      return;
    }
    this.editing = true;
    this.draftContent = this.fileData.content || "";
    this.render();
    this.focus();
  }

  async saveEdit() {
    if (
      this.saving ||
      !this.editing ||
      !this.fileData ||
      this.fileData.is_binary ||
      this.fileData.truncated
    ) {
      return;
    }
    const ta = this.hostEl.querySelector('[data-testid="code-editor-textarea"]');
    const content = ta ? ta.value : this.draftContent;
    this.saving = true;
    this.render();
    try {
      const res = await api.writeWorktreeFile(this.worktreeId, this.path, content);
      if (this.disposed) {
        return;
      }
      this.fileData = {
        ...(this.fileData || {}),
        content,
        size: res.size ?? content.length,
        line_count: res.line_count ?? content.split("\n").length,
      };
      this.draftContent = content;
      this.editing = false;
      this.saving = false;
      this.render();
      if (this.callbacks.onSaved) {
        this.callbacks.onSaved(this.worktreeId, this.path);
      }
    } catch (err) {
      if (this.disposed) {
        return;
      }
      this.saving = false;
      this.render();
      if (this.callbacks.onToast) {
        this.callbacks.onToast(err.message, "error");
      }
    }
  }

  bindEvents() {
    this.hostEl.addEventListener("click", (event) => {
      const lineBtn = event.target.closest('[data-action="select-code-line"]');
      if (lineBtn) {
        const lineNum = Number(lineBtn.dataset.line);
        if (event.shiftKey && this.selStart !== null) {
          this.selEnd = lineNum;
        } else if (this.selStart === lineNum && (this.selEnd === null || this.selEnd === lineNum)) {
          this.selStart = null;
          this.selEnd = null;
        } else {
          this.selStart = lineNum;
          this.selEnd = lineNum;
        }
        this.render();
        return;
      }

      const actionEl = event.target.closest("[data-action]");
      if (!actionEl) {
        return;
      }
      const action = actionEl.dataset.action;

      if (action === "copy-file-path") {
        copyTextToClipboard(this.path).then(() => {
          if (this.callbacks.onToast) {
            this.callbacks.onToast(`Copied ${this.path}`, "info");
          }
        });
        return;
      }

      if (action === "mention-selection") {
        const mention = this.formatMention();
        if (this.callbacks.onMentionInChat) {
          this.callbacks.onMentionInChat(this.worktreeId, mention);
        }
        return;
      }

      if (action === "reload-file") {
        this.editing = false;
        this.load();
        return;
      }

      if (action === "start-edit") {
        this.startEdit();
        return;
      }

      if (action === "cancel-edit") {
        this.editing = false;
        this.draftContent = this.fileData ? this.fileData.content || "" : "";
        this.render();
        return;
      }

      if (action === "save-edit") {
        this.saveEdit();
      }
    });

    this.hostEl.addEventListener("input", (event) => {
      if (event.target.matches('[data-testid="code-editor-textarea"]')) {
        this.draftContent = event.target.value;
      }
    });

    this.hostEl.addEventListener("keydown", (event) => {
      if (
        this.editing &&
        (event.metaKey || event.ctrlKey) &&
        event.key.toLowerCase() === "s"
      ) {
        event.preventDefault();
        this.saveEdit();
      }
    });
  }

  render() {
    const prevScrollEl = this.hostEl.querySelector(".code-scroll");
    const preserveScroll = Boolean(prevScrollEl && this.lastRenderedPath === this.path);
    const prevScrollTop = preserveScroll ? prevScrollEl.scrollTop : 0;
    const prevScrollLeft = preserveScroll ? prevScrollEl.scrollLeft : 0;

    const lang = this.fileData ? normalizeLanguage(this.fileData.language) : "text";
    const lineCount = this.fileData ? this.fileData.line_count ?? 0 : 0;
    const sizeText = this.fileData ? formatBytes(this.fileData.size) : "";
    const minLine = this.selStart !== null ? Math.min(this.selStart, this.selEnd ?? this.selStart) : null;
    const maxLine = this.selStart !== null ? Math.max(this.selStart, this.selEnd ?? this.selStart) : null;
    const hasSelection = minLine !== null;
    const mentionLabel = hasSelection
      ? `Send ${this.formatMention()} to Chat`
      : "@ Mention";

    const isTruncated = Boolean(this.fileData && this.fileData.truncated);
    const canEdit = Boolean(this.fileData && !this.fileData.is_binary && !isTruncated);
    const editControls = canEdit
      ? this.editing
        ? `
          <button type="button" class="btn btn-ghost btn-xs" data-action="cancel-edit" ${this.saving ? "disabled" : ""}>Cancel</button>
          <button type="button" class="btn btn-primary btn-xs" data-action="save-edit" data-testid="code-save-btn" ${this.saving ? "disabled" : ""}>${this.saving ? "Saving..." : "Save"}</button>
        `
        : `<button type="button" class="btn btn-secondary btn-xs" data-action="start-edit" data-testid="code-edit-btn">Edit</button>`
      : "";

    const truncatedBannerHtml =
      !this.loading && !this.error && this.fileData && !this.fileData.is_binary && isTruncated
        ? `<div class="code-truncated-banner" data-testid="code-truncated-banner">File truncated at 512 KB (read-only preview)</div>`
        : "";

    let bodyHtml = "";
    if (this.loading) {
      bodyHtml = `<div class="code-viewer-placeholder">Loading ${escapeHtml(this.path)}...</div>`;
    } else if (this.error) {
      bodyHtml = `
        <div class="code-viewer-placeholder">
          <p class="form-error">${escapeHtml(this.error)}</p>
          <button type="button" class="btn btn-secondary btn-xs" data-action="reload-file">Retry</button>
        </div>
      `;
    } else if (this.fileData && this.fileData.is_binary) {
      bodyHtml = `
        <div class="code-viewer-placeholder" data-testid="code-binary-placeholder">
          <strong>Binary file</strong>
          <p class="muted">${escapeHtml(this.path)} (${escapeHtml(sizeText)}) cannot be displayed as text.</p>
        </div>
      `;
    } else if (this.editing && canEdit) {
      bodyHtml = `
        <textarea
          class="code-editor-textarea"
          spellcheck="false"
          data-testid="code-editor-textarea"
        >${escapeHtml(this.draftContent)}</textarea>
      `;
    } else {
      const highlightedLines = highlightCodeLines(this.fileData ? this.fileData.content || "" : "", lang);
      const rowsHtml = highlightedLines
        .map((lineHtml, idx) => {
          const lineNum = idx + 1;
          const selected = hasSelection && lineNum >= minLine && lineNum <= maxLine ? " selected" : "";
          return `
            <tr class="code-line${selected}" data-code-line="${lineNum}">
              <td class="code-gutter" data-action="select-code-line" data-line="${lineNum}" title="Click to select line ${lineNum} (Shift-click for range)">${lineNum}</td>
              <td class="code-cell">${lineHtml || " "}</td>
            </tr>
          `;
        })
        .join("");
      bodyHtml = `
        <div class="code-scroll" data-testid="code-viewer-content">
          <table class="code-table"><tbody>${rowsHtml}</tbody></table>
        </div>
      `;
    }

    this.hostEl.innerHTML = `
      <div class="code-viewer-header">
        <div class="code-viewer-meta">
          <span class="code-viewer-path mono" title="${escapeHtml(this.path)}">${escapeHtml(this.path)}</span>
          ${this.fileData ? `<span class="meta-badge">${escapeHtml(lang)}</span>` : ""}
          ${this.fileData && !this.fileData.is_binary ? `<span class="code-viewer-stat">${lineCount} lines · ${escapeHtml(sizeText)}</span>` : ""}
        </div>
        <div class="code-viewer-actions">
          <button
            type="button"
            class="btn ${hasSelection ? "btn-primary" : "btn-secondary"} btn-xs"
            data-action="mention-selection"
            data-testid="send-selection-to-chat-btn"
            title="Insert file reference into active Chat composer"
          >${escapeHtml(mentionLabel)}</button>
          <button type="button" class="btn btn-ghost btn-xs" data-action="copy-file-path" title="Copy relative file path">Copy path</button>
          ${editControls}
        </div>
      </div>
      ${truncatedBannerHtml}
      <div class="code-viewer-body">${bodyHtml}</div>
    `;

    this.lastRenderedPath = this.path;
    if (preserveScroll) {
      const nextScrollEl = this.hostEl.querySelector(".code-scroll");
      if (nextScrollEl) {
        nextScrollEl.scrollTop = prevScrollTop;
        nextScrollEl.scrollLeft = prevScrollLeft;
      }
    }
  }

  dispose() {
    this.disposed = true;
    this.hostEl.remove();
  }
}

export class CodeViewerManager {
  constructor(callbacks = {}) {
    this.callbacks = callbacks;
    this.panes = new Map();
  }

  ensure(fileTab) {
    let pane = this.panes.get(fileTab.id);
    if (!pane) {
      pane = new CodeViewerPane(fileTab, this.callbacks);
      this.panes.set(fileTab.id, pane);
    }
    return pane;
  }

  mount(fileTab, container) {
    const pane = this.ensure(fileTab);
    pane.mount(container);
    return pane;
  }

  focus(fileId) {
    const pane = this.panes.get(fileId);
    if (pane) {
      pane.focus();
    }
  }

  selectLines(fileId, lineStart, lineEnd) {
    const pane = this.panes.get(fileId);
    if (pane) {
      pane.setSelection(lineStart, lineEnd);
    }
  }

  dispose(fileId) {
    const pane = this.panes.get(fileId);
    if (pane) {
      pane.dispose();
      this.panes.delete(fileId);
    }
  }

  disposeWorktree(worktreeId) {
    for (const [id, pane] of Array.from(this.panes.entries())) {
      if (pane.worktreeId === worktreeId) {
        pane.dispose();
        this.panes.delete(id);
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
