import { escapeHtml } from "./markdown.js";
import { renderFileExplorer } from "./file_viewer.js";

export { escapeHtml };

function lineSideAndNumber(line) {
  if (line.type === "del") {
    return { side: "old", lineNumber: line.old_line || 1 };
  }
  return { side: "new", lineNumber: line.new_line || line.old_line || 1 };
}

function linePrefix(type) {
  if (type === "add") {
    return "+";
  }
  if (type === "del") {
    return "-";
  }
  return " ";
}

function groupNotesByAnchor(notes) {
  const map = new Map();
  for (const note of notes) {
    const key = `${note.file_path}::${note.side || "new"}::${note.line_number}`;
    const list = map.get(key) || [];
    list.push(note);
    map.set(key, list);
  }
  return map;
}

const SPARKLE_SVG = `<svg class="sparkle-icon" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2l1.3 3.7L13 7l-3.7 1.3L8 12l-1.3-3.7L3 7l3.7-1.3L8 2z"></path></svg>`;

const SEND_SVG = `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M14 2L7.2 8.8"></path><path d="M14 2L9.8 14 7.2 8.8 2 6.2 14 2z"></path></svg>`;

const TRASH_SVG = `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 4.2h11M5.8 4.2V2.8a.8.8 0 0 1 .8-.8h2.8a.8.8 0 0 1 .8.8v1.4M12 4.2l-.6 8.4a1 1 0 0 1-1 .9H5.6a1 1 0 0 1-1-.9L4 4.2"></path></svg>`;

const OPEN_FILE_SVG = `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;

function renderFileList(gitStatus, selectedFilePath) {
  const files = (gitStatus && gitStatus.files) || [];
  if (files.length === 0) {
    return `<div class="inspector-empty">Working tree clean — no modified or untracked files.</div>`;
  }

  return files
    .map((file) => {
      const selected = selectedFilePath === file.path ? " selected" : "";
      const tags = [];
      if (file.staged) {
        tags.push(`<span class="file-status-tag tag-staged" title="Staged">S</span>`);
      }
      if (file.unstaged) {
        tags.push(`<span class="file-status-tag tag-modified" title="Unstaged changes">M</span>`);
      }
      if (file.untracked) {
        tags.push(`<span class="file-status-tag tag-untracked" title="Untracked">U</span>`);
      }
      if (tags.length === 0) {
        const label = escapeHtml((file.worktree_status || file.index_status || "?").trim() || "?");
        tags.push(`<span class="file-status-tag tag-modified">${label}</span>`);
      }

      const stageBtn =
        file.unstaged || file.untracked
          ? `<button type="button" class="icon-btn" data-action="stage-file" data-path="${escapeHtml(file.path)}" title="Stage file">+</button>`
          : "";
      const unstageBtn = file.staged
        ? `<button type="button" class="icon-btn" data-action="unstage-file" data-path="${escapeHtml(file.path)}" title="Unstage file">&minus;</button>`
        : "";

      return `
        <div class="diff-file-row${selected}" data-testid="diff-file-item" data-action="select-file" data-path="${escapeHtml(file.path)}">
          <div class="diff-file-main">
            ${tags.join("")}
            <span class="diff-file-path" title="${escapeHtml(file.path)}">${escapeHtml(file.path)}</span>
          </div>
          <div class="diff-file-actions">
            <button type="button" class="icon-btn" data-action="open-explorer-file" data-path="${escapeHtml(file.path)}" title="Open in Code Viewer">${OPEN_FILE_SVG}</button>
            ${stageBtn}
            ${unstageBtn}
          </div>
        </div>
      `;
    })
    .join("");
}

function renderInlineComposer(composer) {
  return `
    <tr class="inline-note-row">
      <td colspan="4">
        <div class="inline-composer" data-testid="note-composer">
          <div class="inline-composer-header">
            <span>Note</span>
            <span class="inline-note-meta">line ${composer.lineNumber} · ${escapeHtml(composer.side)}</span>
          </div>
          <textarea
            class="text-area"
            data-testid="note-composer-input"
            placeholder="Write feedback for the agent (e.g. handle empty input here)..."
          >${escapeHtml(composer.draft || "")}</textarea>
          <div class="inline-composer-actions">
            <button type="button" class="btn btn-ghost btn-xs" data-action="cancel-composer" data-testid="note-composer-cancel-btn">Cancel</button>
            <button type="button" class="btn btn-primary btn-xs" data-action="save-composer" data-testid="note-composer-save-btn">Save Note</button>
          </div>
        </div>
      </td>
    </tr>
  `;
}

function renderInlineNotes(notes) {
  return notes
    .map((note) => {
      const isOpen = note.status === "open";
      const statusText = isOpen ? "open" : "sent";
      const sendDisabled = isOpen ? "" : " disabled";
      return `
      <tr class="inline-note-row">
        <td colspan="4">
          <div class="inline-note-card${isOpen ? "" : " inline-note-sent"}">
            <div class="inline-note-header">
              <div class="inline-note-title">
                <strong>Note</strong>
                <span class="inline-note-meta">line ${note.line_number}</span>
                <span class="inline-note-status status-${statusText}">${statusText}</span>
              </div>
              <div class="inline-note-actions">
                <button
                  type="button"
                  class="inline-note-action-btn"
                  data-action="send-single-note"
                  data-note-id="${escapeHtml(note.id)}"
                  title="${isOpen ? "Send note to active agent" : "Already sent"}"
                  ${sendDisabled}
                >${SEND_SVG}</button>
                <button
                  type="button"
                  class="inline-note-action-btn danger"
                  data-action="delete-note"
                  data-note-id="${escapeHtml(note.id)}"
                  title="Delete note"
                >${TRASH_SVG}</button>
              </div>
            </div>
            <div class="inline-note-body">${escapeHtml(note.body)}</div>
          </div>
        </td>
      </tr>
    `;
    })
    .join("");
}

function renderDiffViewer(state) {
  const { diffFiles, diffMode, selectedFilePath, gitStatus, composer, notes, loading } = state;
  if (loading && diffFiles.length === 0) {
    return `<div class="inspector-empty">Loading diff...</div>`;
  }

  const notesByAnchor = groupNotesByAnchor(notes);

  if (diffFiles.length === 0) {
    const selectedFile =
      selectedFilePath &&
      gitStatus &&
      gitStatus.files &&
      gitStatus.files.find((f) => f.path === selectedFilePath);

    if (selectedFile && selectedFile.untracked && diffMode === "unstaged") {
      return `
        <div class="inspector-empty">
          <p><span class="mono">${escapeHtml(selectedFile.path)}</span> is an untracked file.</p>
          <button type="button" class="btn btn-secondary btn-xs" data-action="stage-file" data-path="${escapeHtml(selectedFile.path)}">
            Stage file to review diff
          </button>
        </div>
      `;
    }

    const modeLabel = diffMode === "staged" ? "staged" : "unstaged";
    return `<div class="inspector-empty">No ${modeLabel} diff hunks${selectedFilePath ? ` for ${escapeHtml(selectedFilePath)}` : ""}.</div>`;
  }

  return diffFiles
    .map((file) => {
      const hunksHtml = (file.hunks || [])
        .map((hunk) => {
          const rowsHtml = (hunk.lines || [])
            .map((line) => {
              const { side, lineNumber } = lineSideAndNumber(line);
              const rowClass =
                line.type === "add"
                  ? " diff-line-add"
                  : line.type === "del"
                    ? " diff-line-del"
                    : "";
              const anchorKey = `${file.path}::${side}::${lineNumber}`;
              const attachedNotes = notesByAnchor.get(anchorKey) || [];
              const composerMatch =
                composer &&
                composer.filePath === file.path &&
                composer.lineNumber === lineNumber &&
                composer.side === side;

              return `
                <tr
                  class="diff-line${rowClass}"
                  data-action="open-composer"
                  data-file-path="${escapeHtml(file.path)}"
                  data-line-number="${lineNumber}"
                  data-side="${side}"
                >
                  <td class="diff-gutter">${line.old_line ?? ""}</td>
                  <td class="diff-gutter">${line.new_line ?? ""}</td>
                  <td class="diff-action-cell">
                    <button
                      type="button"
                      class="diff-annotate-btn"
                      data-testid="diff-line-annotate-btn"
                      data-action="open-composer"
                      data-file-path="${escapeHtml(file.path)}"
                      data-line-number="${lineNumber}"
                      data-side="${side}"
                      title="Add review note on line ${lineNumber}"
                    >+</button>
                  </td>
                  <td class="diff-code"><span class="diff-prefix">${linePrefix(line.type)}</span>${escapeHtml(line.content)}</td>
                </tr>
                ${attachedNotes.length > 0 ? renderInlineNotes(attachedNotes) : ""}
                ${composerMatch ? renderInlineComposer(composer) : ""}
              `;
            })
            .join("");

          return `
            <div class="diff-hunk-header">${escapeHtml(hunk.header)}</div>
            <table class="diff-table"><tbody>${rowsHtml}</tbody></table>
          `;
        })
        .join("");

      return `
        <div class="diff-file-card">
          <div class="diff-file-card-header">
            <button
              type="button"
              class="diff-card-path-btn"
              data-action="open-explorer-file"
              data-path="${escapeHtml(file.path)}"
              title="Open ${escapeHtml(file.path)} in Code Viewer"
            >${escapeHtml(file.path)}</button>
            <span class="diff-stats">
              <span class="stat-add">+${file.additions || 0}</span>
              <span class="stat-del">-${file.deletions || 0}</span>
            </span>
          </div>
          ${hunksHtml || `<div class="inspector-empty">Binary or empty diff.</div>`}
        </div>
      `;
    })
    .join("");
}

function renderChangesTab(state) {
  const unstagedActive = state.diffMode === "unstaged" ? " active" : "";
  const stagedActive = state.diffMode === "staged" ? " active" : "";
  const clearFilterBtn = state.selectedFilePath
    ? `<button type="button" class="btn btn-ghost btn-xs" data-action="clear-file-filter">All files</button>`
    : "";
  const openCount = (state.notes || []).filter((n) => n.status === "open").length;
  const activePathLabel =
    state.selectedFilePath ||
    (state.diffFiles && state.diffFiles.length === 1 ? state.diffFiles[0].path : "All changed files");

  return `
    <div class="inspector-toolbar">
      <div class="layout-switcher">
        <button type="button" class="seg-btn${unstagedActive}" data-action="set-diff-mode" data-mode="unstaged" data-testid="diff-mode-unstaged">Unstaged</button>
        <button type="button" class="seg-btn${stagedActive}" data-action="set-diff-mode" data-mode="staged" data-testid="diff-mode-staged">Staged</button>
      </div>
      <div class="inspector-toolbar-actions">
        ${clearFilterBtn}
        <button type="button" class="btn btn-secondary btn-xs" data-action="stage-all" data-testid="stage-all-btn">Stage All</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="refresh-git" data-testid="refresh-git-btn">Refresh</button>
      </div>
    </div>
    <div class="diff-file-list" data-testid="diff-file-list">
      ${renderFileList(state.gitStatus, state.selectedFilePath)}
    </div>
    <div class="diff-context-strip">
      <span class="diff-context-path" title="${escapeHtml(activePathLabel)}">${escapeHtml(activePathLabel)}</span>
      <div class="diff-context-actions">
        <button type="button" class="ai-notes-pill" data-action="open-notes-tab" title="View AI review notes">
          ${SPARKLE_SVG}
          <span>AI notes</span>
          <span class="ai-notes-count">${openCount}</span>
        </button>
        <button
          type="button"
          class="icon-btn diff-quick-send-btn"
          data-action="quick-send-notes"
          title="Send open AI notes to active agent"
          ${openCount === 0 ? "disabled" : ""}
        >${SEND_SVG}</button>
      </div>
    </div>
    <div class="diff-viewer" data-testid="diff-viewer">
      ${renderDiffViewer(state)}
    </div>
  `;
}

function renderNotesTab(state, sessions) {
  const openNotes = state.notes.filter((n) => n.status === "open");
  const sentNotes = state.notes.filter((n) => n.status !== "open");
  const liveSessions = sessions.filter((s) => s.status !== "exited");
  const selectable = liveSessions.length > 0 ? liveSessions : sessions;
  const effectiveTarget =
    selectable.find((s) => s.id === state.targetSessionId)?.id ||
    (selectable[0] ? selectable[0].id : "");

  const sessionOptions =
    selectable.length > 0
      ? selectable
          .map((s) => {
            const modeTag = s.mode === "chat" ? "Chat" : "Terminal";
            return `<option value="${escapeHtml(s.id)}"${s.id === effectiveTarget ? " selected" : ""}>${escapeHtml(s.title || s.agent_type)} (${escapeHtml(modeTag)} · ${escapeHtml(s.status)})</option>`;
          })
          .join("")
      : `<option value="">No active agent session in worktree</option>`;

  const openNotesHtml =
    openNotes.length > 0
      ? openNotes
          .map(
            (note) => `
            <div class="note-card" data-testid="note-item-${escapeHtml(note.id)}">
              <div class="note-card-header">
                <span class="note-loc">${escapeHtml(note.file_path)}:${note.line_number}</span>
                <button
                  type="button"
                  class="icon-btn icon-btn-danger"
                  data-action="delete-note"
                  data-note-id="${escapeHtml(note.id)}"
                  data-testid="note-delete-btn-${escapeHtml(note.id)}"
                  title="Delete note"
                >${TRASH_SVG}</button>
              </div>
              <div class="note-body">${escapeHtml(note.body)}</div>
            </div>
          `
          )
          .join("")
      : `<div class="inspector-empty">Click any line in <strong>Diff</strong> to annotate AI output before sending feedback.</div>`;

  const sentNotesHtml =
    sentNotes.length > 0
      ? `
        <div class="section-heading section-heading-compact">Sent feedback (${sentNotes.length})</div>
        ${sentNotes
          .map(
            (note) => `
            <div class="note-card sent">
              <div class="note-card-header">
                <span class="note-loc">${escapeHtml(note.file_path)}:${note.line_number}</span>
                <button
                  type="button"
                  class="icon-btn icon-btn-danger"
                  data-action="delete-note"
                  data-note-id="${escapeHtml(note.id)}"
                  title="Remove"
                >${TRASH_SVG}</button>
              </div>
              <div class="note-body">${escapeHtml(note.body)}</div>
            </div>
          `
          )
          .join("")}
      `
      : "";

  const sendDisabled = openNotes.length === 0 || !effectiveTarget ? " disabled" : "";

  return `
    <div class="notes-panel">
      <div class="send-feedback-box">
        <label class="field-label" for="feedback-session-select">Target Agent Session</label>
        <select id="feedback-session-select" class="select-input" data-action="change-target-session" data-testid="feedback-session-select">
          ${sessionOptions}
        </select>
        <label class="checkbox-inline">
          <input
            type="checkbox"
            data-action="toggle-autosubmit"
            data-testid="feedback-autosubmit-checkbox"
            ${state.autoSubmit ? "checked" : ""}
          >
          <span>Auto-submit immediately</span>
        </label>
        <button
          type="button"
          class="btn btn-primary btn-full"
          data-action="send-feedback"
          data-testid="send-feedback-btn"
          ${sendDisabled}
        >
          Send Feedback to Agent (${openNotes.length})
        </button>
      </div>
      <div class="notes-list-stack" data-testid="notes-list">
        ${openNotesHtml}
        ${sentNotesHtml}
      </div>
    </div>
  `;
}

function renderCommitsTab(state) {
  const commits = (state.gitStatus && state.gitStatus.recent_commits) || [];
  if (commits.length === 0) {
    return `<div class="inspector-empty">No recent commits in this worktree.</div>`;
  }
  return `
    <div class="commits-list" data-testid="commits-list">
      ${commits
        .map(
          (commit) => `
          <div class="commit-item">
            <div class="commit-subject">${escapeHtml(commit.subject)}</div>
            <div class="commit-meta">
              <span class="commit-hash">${escapeHtml((commit.hash || "").slice(0, 8))}</span>
              <span>${escapeHtml(commit.author || "")}</span>
              <span>${escapeHtml(commit.date || "")}</span>
            </div>
          </div>
        `
        )
        .join("")}
    </div>
  `;
}

export function renderInspectorBody(
  container,
  { activeWorktree, inspectorState, fileExplorerState, activeFilePath, worktreeSessions }
) {
  if (!activeWorktree) {
    container.innerHTML = `<div class="inspector-empty">Select a worktree to browse files, inspect Git diffs, annotate code, and review commits.</div>`;
    return;
  }

  if (inspectorState.tab === "files") {
    renderFileExplorer(container, {
      activeWorktree,
      explorerState: fileExplorerState,
      activeFilePath,
    });
    return;
  }

  if (inspectorState.tab === "changes") {
    container.innerHTML = renderChangesTab(inspectorState);
    if (inspectorState.composer) {
      const textarea = container.querySelector('[data-testid="note-composer-input"]');
      if (textarea) {
        textarea.focus();
      }
    }
    return;
  }

  if (inspectorState.tab === "notes") {
    container.innerHTML = renderNotesTab(inspectorState, worktreeSessions);
    return;
  }

  container.innerHTML = renderCommitsTab(inspectorState);
}

export function bindInspectorEvents(container, handlers) {
  container.addEventListener("click", (event) => {
    const actionEl = event.target.closest("[data-action]");
    if (!actionEl) {
      return;
    }

    const action = actionEl.dataset.action;

    if (action === "mention-file") {
      event.stopPropagation();
      if (handlers.onMentionFile) {
        handlers.onMentionFile(actionEl.dataset.path);
      }
      return;
    }
    if (action === "open-explorer-file") {
      event.stopPropagation();
      if (handlers.onOpenExplorerFile) {
        handlers.onOpenExplorerFile(actionEl.dataset.path);
      }
      return;
    }
    if (action === "toggle-dir") {
      event.stopPropagation();
      if (handlers.onToggleDir) {
        handlers.onToggleDir(actionEl.dataset.path);
      }
      return;
    }
    if (action === "refresh-files") {
      if (handlers.onRefreshFiles) {
        handlers.onRefreshFiles();
      }
      return;
    }
    if (action === "stage-file") {
      event.stopPropagation();
      handlers.onStageFile(actionEl.dataset.path);
      return;
    }
    if (action === "unstage-file") {
      event.stopPropagation();
      handlers.onUnstageFile(actionEl.dataset.path);
      return;
    }
    if (action === "select-file") {
      handlers.onSelectFile(actionEl.dataset.path);
      return;
    }
    if (action === "clear-file-filter") {
      handlers.onSelectFile(null);
      return;
    }
    if (action === "set-diff-mode") {
      handlers.onSetDiffMode(actionEl.dataset.mode);
      return;
    }
    if (action === "stage-all") {
      handlers.onStageAll();
      return;
    }
    if (action === "refresh-git") {
      handlers.onRefreshGit();
      return;
    }
    if (action === "open-notes-tab") {
      if (handlers.onSwitchTab) {
        handlers.onSwitchTab("notes");
      }
      return;
    }
    if (action === "quick-send-notes") {
      if (handlers.onQuickSendNotes) {
        handlers.onQuickSendNotes(null);
      }
      return;
    }
    if (action === "send-single-note") {
      event.stopPropagation();
      if (handlers.onQuickSendNotes) {
        handlers.onQuickSendNotes([actionEl.dataset.noteId]);
      }
      return;
    }
    if (action === "open-composer") {
      event.stopPropagation();
      handlers.onOpenComposer({
        filePath: actionEl.dataset.filePath,
        lineNumber: Number(actionEl.dataset.lineNumber),
        side: actionEl.dataset.side || "new",
      });
      return;
    }
    if (action === "cancel-composer") {
      handlers.onCancelComposer();
      return;
    }
    if (action === "save-composer") {
      const textarea = container.querySelector('[data-testid="note-composer-input"]');
      handlers.onSaveComposer(textarea ? textarea.value : "");
      return;
    }
    if (action === "delete-note") {
      event.stopPropagation();
      handlers.onDeleteNote(actionEl.dataset.noteId);
      return;
    }
    if (action === "send-feedback") {
      const select = container.querySelector('[data-testid="feedback-session-select"]');
      const checkbox = container.querySelector('[data-testid="feedback-autosubmit-checkbox"]');
      handlers.onSendFeedback({
        sessionId: select ? select.value : "",
        submit: checkbox ? checkbox.checked : false,
      });
    }
  });

  container.addEventListener("input", (event) => {
    const target = event.target;
    if (target.dataset.action === "file-search-input" && handlers.onFileSearch) {
      handlers.onFileSearch(target.value);
    }
  });

  container.addEventListener("change", (event) => {
    const target = event.target;
    if (target.dataset.action === "change-target-session") {
      handlers.onChangeTargetSession(target.value);
    } else if (target.dataset.action === "toggle-autosubmit") {
      handlers.onToggleAutoSubmit(target.checked);
    }
  });

  container.addEventListener("keydown", (event) => {
    if (
      event.target.matches('[data-testid="note-composer-input"]') &&
      event.key === "Enter" &&
      (event.metaKey || event.ctrlKey)
    ) {
      event.preventDefault();
      handlers.onSaveComposer(event.target.value);
    } else if (
      event.target.matches('[data-testid="note-composer-input"]') &&
      event.key === "Escape"
    ) {
      event.preventDefault();
      handlers.onCancelComposer();
    }
  });
}
