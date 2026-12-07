import { api } from "./api.js";
import { renderIcon } from "./icons.js";
import { escapeHtml, highlightCodeLines, normalizeLanguage } from "./markdown.js";
import { copyTextToClipboard } from "./ui_utils.js";

const DIR_FOLDER_SVG = renderIcon("icon-folder", { size: 13, cls: "dir-row-icon dir-folder-icon" });
const DIR_FILE_SVG = renderIcon("icon-file", { size: 13, cls: "dir-row-icon dir-file-icon" });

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

class CodeViewerPane {
  constructor({ id, worktreeId, path, scope = "worktree" }, callbacks = {}) {
    this.id = id;
    this.worktreeId = worktreeId;
    this.path = path;
    this.scope = scope === "external" ? "external" : "worktree";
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
    this.loadSeq = 0;
    this.imageActualSize = false;
    this.imageNonce = Date.now();
    this.imageDimensions = "";
    this.imageError = "";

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
    const seq = ++this.loadSeq;
    this.loading = true;
    this.error = "";
    this.imageError = "";
    this.imageDimensions = "";
    this.render();
    try {
      const data =
        this.scope === "external"
          ? await api.viewExternalPath(this.path)
          : await api.readWorktreeFile(this.worktreeId, this.path, { allowDir: true });
      if (this.disposed || seq !== this.loadSeq) {
        return;
      }
      if (this.scope === "external" && data && data.path && data.path !== this.path) {
        this.path = data.path;
        this.callbacks.onNavigatePath?.(this.id, this.path, { preserveAlias: true });
      }
      this.fileData = data;
      this.navigatedDir = Boolean(data && data.kind === "dir");
      if (
        data &&
        (data.truncated ||
          data.kind === "dir" ||
          data.kind === "image" ||
          this.scope === "external")
      ) {
        this.editing = false;
      }
      if (data && data.kind === "image") {
        this.imageNonce = Date.now();
      }
      this.draftContent = (data && data.content) || "";
      this.loading = false;
      this.render();
      if (this.selStart && (!data || !data.kind || data.kind === "file")) {
        this.scrollSelectionIntoView();
      }
    } catch (err) {
      if (this.disposed || seq !== this.loadSeq) {
        return;
      }
      this.loading = false;
      this.error = err.message || "Failed to read file";
      this.render();
    }
  }

  navigateTo(nextPath) {
    this.path = nextPath;
    this.fileData = null;
    this.navigatedDir = true;
    this.editing = false;
    this.selStart = null;
    this.selEnd = null;
    this.imageActualSize = false;
    this.callbacks.onNavigatePath?.(this.id, nextPath);
    this.load();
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

  getImageRawUrl() {
    return this.scope === "external"
      ? api.externalRawUrl(this.path, this.imageNonce)
      : api.worktreeRawUrl(this.worktreeId, this.path, this.imageNonce);
  }

  toggleImageZoom() {
    this.imageActualSize = !this.imageActualSize;
    const stage = this.hostEl.querySelector(".code-image-stage");
    if (stage) {
      stage.classList.toggle("is-actual", this.imageActualSize);
    }
    const btn = this.hostEl.querySelector('button[data-action="toggle-image-zoom"]');
    if (btn) {
      btn.textContent = this.imageActualSize ? "Fit" : "100%";
      btn.title = this.imageActualSize ? "Fit image to pane" : "View actual size (100%)";
    }
  }

  canEdit() {
    return Boolean(
      this.scope !== "external" &&
        this.fileData &&
        this.fileData.kind !== "dir" &&
        this.fileData.kind !== "image" &&
        !this.fileData.is_binary &&
        !this.fileData.truncated
    );
  }

  startEdit() {
    if (!this.canEdit()) {
      return;
    }
    this.editing = true;
    this.draftContent = this.fileData.content || "";
    this.render();
    this.focus();
  }

  async saveEdit() {
    if (this.saving || !this.editing || !this.canEdit()) {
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

  renderDirBreadcrumb() {
    const isExternal = this.scope === "external";
    const parts = String(this.path || "")
      .split("/")
      .filter(Boolean);
    const crumbs = [];

    if (isExternal) {
      const startsWithSlash = String(this.path || "").startsWith("/");
      if (startsWithSlash) {
        crumbs.push(
          `<button type="button" class="dir-crumb-btn${parts.length === 0 ? " is-current" : ""}" data-action="dir-navigate" data-path="/">/</button>`
        );
      }
      let acc = "";
      parts.forEach((part, idx) => {
        acc = startsWithSlash ? `${acc}/${part}` : acc ? `${acc}/${part}` : part;
        const isLast = idx === parts.length - 1;
        if (startsWithSlash || idx > 0) {
          crumbs.push(`<span class="dir-crumb-sep" aria-hidden="true">&#8250;</span>`);
        }
        crumbs.push(
          `<button type="button" class="dir-crumb-btn${isLast ? " is-current" : ""}" data-action="dir-navigate" data-path="${escapeHtml(acc)}">${escapeHtml(part)}</button>`
        );
      });
    } else {
      crumbs.push(
        `<button type="button" class="dir-crumb-btn${parts.length === 0 ? " is-current" : ""}" data-action="dir-navigate" data-path="">root</button>`
      );
      let acc = "";
      parts.forEach((part, idx) => {
        acc = acc ? `${acc}/${part}` : part;
        const isLast = idx === parts.length - 1;
        crumbs.push(`<span class="dir-crumb-sep" aria-hidden="true">&#8250;</span>`);
        crumbs.push(
          `<button type="button" class="dir-crumb-btn${isLast ? " is-current" : ""}" data-action="dir-navigate" data-path="${escapeHtml(acc)}">${escapeHtml(part)}</button>`
        );
      });
    }

    return `<nav class="dir-breadcrumb mono" aria-label="Directory path">${crumbs.join("")}</nav>`;
  }

  renderDirBody() {
    const entries = Array.isArray(this.fileData.entries) ? this.fileData.entries : [];
    const hasParent = this.fileData.parent !== null && this.fileData.parent !== undefined;
    const rows = [];

    if (hasParent) {
      rows.push(`
        <button type="button" class="dir-viewer-row is-dir is-parent" data-action="dir-navigate" data-path="${escapeHtml(this.fileData.parent)}" data-testid="dir-row-parent">
          ${DIR_FOLDER_SVG}
          <span class="dir-viewer-name mono">..</span>
        </button>
      `);
    }

    for (const entry of entries) {
      if (entry.type === "dir") {
        rows.push(`
          <button type="button" class="dir-viewer-row is-dir" data-action="dir-navigate" data-path="${escapeHtml(entry.path)}" title="${escapeHtml(entry.path)}">
            ${DIR_FOLDER_SVG}
            <span class="dir-viewer-name">${escapeHtml(entry.name)}/</span>
          </button>
        `);
      } else {
        rows.push(`
          <button type="button" class="dir-viewer-row is-file" data-action="dir-open-file" data-path="${escapeHtml(entry.path)}" title="${escapeHtml(entry.path)}">
            ${DIR_FILE_SVG}
            <span class="dir-viewer-name">${escapeHtml(entry.name)}</span>
            <span class="dir-viewer-size">${escapeHtml(formatBytes(entry.size))}</span>
          </button>
        `);
      }
    }

    const emptyHtml =
      entries.length === 0
        ? `<div class="code-viewer-placeholder muted">Empty directory</div>`
        : "";
    const truncatedHtml = this.fileData.truncated
      ? `<div class="dir-viewer-truncated">Showing first ${entries.length} entries.</div>`
      : "";

    return `
      <div class="dir-viewer-list" data-testid="dir-viewer-list">
        ${rows.join("")}
        ${emptyHtml}
        ${truncatedHtml}
      </div>
    `;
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

      if (action === "dir-navigate") {
        this.navigateTo(actionEl.dataset.path ?? "");
        return;
      }

      if (action === "dir-open-file") {
        const nextPath = actionEl.dataset.path;
        if (nextPath) {
          this.callbacks.onOpenFile?.(this.worktreeId, nextPath, { scope: this.scope });
        }
        return;
      }

      if (action === "toggle-image-zoom") {
        this.toggleImageZoom();
        return;
      }

      if (action === "copy-file-path") {
        const textToCopy = this.path || ".";
        copyTextToClipboard(textToCopy).then(() => {
          if (this.callbacks.onToast) {
            this.callbacks.onToast(`Copied ${textToCopy}`, "info");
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
    const prevScrollEl = this.hostEl.querySelector(".code-scroll, .dir-viewer-list");
    const preserveScroll = Boolean(prevScrollEl && this.lastRenderedPath === this.path);
    const prevScrollTop = preserveScroll ? prevScrollEl.scrollTop : 0;
    const prevScrollLeft = preserveScroll ? prevScrollEl.scrollLeft : 0;

    const isExternal = this.scope === "external";
    const readOnlyBadge = isExternal ? `<span class="meta-badge">Read-only</span>` : "";
    const kind = this.fileData ? this.fileData.kind || "file" : "file";
    const isDir = !this.loading && !this.error && Boolean(this.fileData && kind === "dir");
    const isImage = !this.loading && !this.error && Boolean(this.fileData && kind === "image");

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
    const canEdit = this.canEdit();
    const editControls = canEdit
      ? this.editing
        ? `
          <button type="button" class="btn btn-ghost btn-xs" data-action="cancel-edit" ${this.saving ? "disabled" : ""}>Cancel</button>
          <button type="button" class="btn btn-primary btn-xs" data-action="save-edit" data-testid="code-save-btn" ${this.saving ? "disabled" : ""}>${this.saving ? "Saving..." : "Save"}</button>
        `
        : `<button type="button" class="btn btn-secondary btn-xs" data-action="start-edit" data-testid="code-edit-btn">Edit</button>`
      : "";

    const truncatedBannerHtml =
      !this.loading &&
      !this.error &&
      !isDir &&
      !isImage &&
      this.fileData &&
      !this.fileData.is_binary &&
      isTruncated
        ? `<div class="code-truncated-banner" data-testid="code-truncated-banner">File truncated at 512 KB (read-only preview)</div>`
        : "";

    let headerMetaHtml = "";
    let headerActionsHtml = "";
    let bodyHtml = "";

    if (isDir) {
      headerMetaHtml = `
        ${this.renderDirBreadcrumb()}
        ${readOnlyBadge}
      `;
      headerActionsHtml = `
        <button type="button" class="btn btn-ghost btn-xs" data-action="copy-file-path" title="Copy directory path">Copy path</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="reload-file" title="Refresh directory">Refresh</button>
      `;
      bodyHtml = this.renderDirBody();
    } else if (isImage) {
      const imageStatText = `${this.imageDimensions ? `${this.imageDimensions} · ` : ""}${sizeText}`;
      const zoomLabel = this.imageActualSize ? "Fit" : "100%";
      const zoomTitle = this.imageActualSize ? "Fit image to pane" : "View actual size (100%)";
      headerMetaHtml = `
        <span class="code-viewer-path mono" title="${escapeHtml(this.path)}">${escapeHtml(this.path)}</span>
        ${readOnlyBadge}
        <span class="meta-badge">image</span>
        <span class="code-viewer-stat" data-role="image-stat">${escapeHtml(imageStatText)}</span>
      `;
      headerActionsHtml = `
        <button type="button" class="btn btn-secondary btn-xs" data-action="toggle-image-zoom" title="${escapeHtml(zoomTitle)}">${zoomLabel}</button>
        <button
          type="button"
          class="btn btn-secondary btn-xs"
          data-action="mention-selection"
          data-testid="send-selection-to-chat-btn"
          title="Insert file reference into active Chat composer"
        >@ Mention</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="copy-file-path" title="Copy file path">Copy path</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="reload-file" title="Refresh image">Refresh</button>
      `;
      if (this.imageError) {
        bodyHtml = `
          <div class="code-viewer-placeholder" data-testid="code-image-error">
            <p class="form-error">${escapeHtml(this.imageError)}</p>
            <button type="button" class="btn btn-secondary btn-xs" data-action="reload-file">Retry</button>
          </div>
        `;
      } else {
        const rawUrl = this.getImageRawUrl();
        bodyHtml = `
          <div class="code-image-stage${this.imageActualSize ? " is-actual" : ""}" data-testid="code-image-preview">
            <img class="code-image-el" data-action="toggle-image-zoom" src="${escapeHtml(rawUrl)}" alt="${escapeHtml(this.path)}">
          </div>
        `;
      }
    } else if (this.navigatedDir && (this.loading || this.error)) {
      const displayPath = this.path || ".";
      headerMetaHtml = `
        ${this.renderDirBreadcrumb()}
        ${readOnlyBadge}
      `;
      headerActionsHtml = `
        <button type="button" class="btn btn-ghost btn-xs" data-action="copy-file-path" title="Copy directory path">Copy path</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="reload-file" title="Refresh directory">Refresh</button>
      `;
      bodyHtml = this.loading
        ? `<div class="code-viewer-placeholder">Loading ${escapeHtml(displayPath)}...</div>`
        : `
          <div class="code-viewer-placeholder">
            <p class="form-error">${escapeHtml(this.error)}</p>
            <button type="button" class="btn btn-secondary btn-xs" data-action="reload-file">Retry</button>
          </div>
        `;
    } else {
      const displayPath = this.path || ".";
      headerMetaHtml = `
        <span class="code-viewer-path mono" title="${escapeHtml(displayPath)}">${escapeHtml(displayPath)}</span>
        ${readOnlyBadge}
        ${this.fileData ? `<span class="meta-badge">${escapeHtml(lang)}</span>` : ""}
        ${this.fileData && !this.fileData.is_binary ? `<span class="code-viewer-stat">${lineCount} lines · ${escapeHtml(sizeText)}</span>` : ""}
      `;
      headerActionsHtml = `
        <button
          type="button"
          class="btn ${hasSelection ? "btn-primary" : "btn-secondary"} btn-xs"
          data-action="mention-selection"
          data-testid="send-selection-to-chat-btn"
          title="Insert file reference into active Chat composer"
        >${escapeHtml(mentionLabel)}</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="copy-file-path" title="Copy file path">Copy path</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="reload-file" title="Reload file">Refresh</button>
        ${editControls}
      `;

      if (this.loading) {
        bodyHtml = `<div class="code-viewer-placeholder">Loading ${escapeHtml(displayPath)}...</div>`;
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
            <p class="muted">${escapeHtml(displayPath)} (${escapeHtml(sizeText)}) cannot be displayed as text.</p>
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
    }

    this.hostEl.innerHTML = `
      <div class="code-viewer-header">
        <div class="code-viewer-meta">${headerMetaHtml}</div>
        <div class="code-viewer-actions">${headerActionsHtml}</div>
      </div>
      ${truncatedBannerHtml}
      <div class="code-viewer-body">${bodyHtml}</div>
    `;

    if (isImage && !this.imageError) {
      const imgEl = this.hostEl.querySelector(".code-image-el");
      const imgSeq = this.loadSeq;
      if (imgEl) {
        const isCurrentImg = () =>
          !this.disposed &&
          imgSeq === this.loadSeq &&
          this.hostEl.querySelector(".code-image-el") === imgEl;
        const syncDims = () => {
          if (!isCurrentImg() || !imgEl.naturalWidth || !imgEl.naturalHeight) {
            return;
          }
          this.imageDimensions = `${imgEl.naturalWidth}×${imgEl.naturalHeight}`;
          const statEl = this.hostEl.querySelector('[data-role="image-stat"]');
          if (statEl) {
            statEl.textContent = `${this.imageDimensions} · ${sizeText}`;
          }
        };
        imgEl.addEventListener("load", syncDims);
        imgEl.addEventListener("error", () => {
          if (!isCurrentImg()) {
            return;
          }
          this.imageError = "Failed to load image preview.";
          this.render();
        });
        if (imgEl.complete && imgEl.naturalWidth) {
          syncDims();
        }
      }
    }

    this.lastRenderedPath = this.path;
    if (preserveScroll) {
      const nextScrollEl = this.hostEl.querySelector(".code-scroll, .dir-viewer-list");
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
