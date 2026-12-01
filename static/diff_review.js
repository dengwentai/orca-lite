export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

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

function groupOpenNotesByAnchor(notes) {
  const map = new Map();
  for (const note of notes) {
    if (note.status !== "open") {
      continue;
    }
    const key = `${note.file_path}::${note.side || "new"}::${note.line_number}`;
    const list = map.get(key) || [];
    list.push(note);
    map.set(key, list);
  }
  return map;
}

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
            Review note on ${escapeHtml(composer.filePath)}:${composer.lineNumber} (${escapeHtml(composer.side)})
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
    .map(
      (note) => `
      <tr class="inline-note-row">
        <td colspan="4">
          <div class="inline-note-card">
            <div>
              <strong>Note</strong>: ${escapeHtml(note.body)}
            </div>
            <button
              type="button"
              class="icon-btn icon-btn-danger"
              data-action="delete-note"
              data-note-id="${escapeHtml(note.id)}"
              title="Delete note"
            >&times;</button>
          </div>
        </td>
      </tr>
    `
    )
    .join("");
}

function renderDiffViewer(state) {
  const { diffFiles, diffMode, selectedFilePath, gitStatus, composer, notes, loading } = state;
  if (loading && diffFiles.length === 0) {
    return `<div class="inspector-empty">Loading diff...</div>`;
  }

  const notesByAnchor = groupOpenNotesByAnchor(notes);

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
            <span title="${escapeHtml(file.path)}">${escapeHtml(file.path)}</span>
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

  return `
    <div class="inspector-toolbar">
      <div class="layout-switcher">
        <button type="button" class="seg-btn${unstagedActive}" data-action="set-diff-mode" data-mode="unstaged" data-testid="diff-mode-unstaged">Unstaged</button>
        <button type="button" class="seg-btn${stagedActive}" data-action="set-diff-mode" data-mode="staged" data-testid="diff-mode-staged">Staged</button>
      </div>
      <div style="display:flex;gap:4px;align-items:center;">
        ${clearFilterBtn}
        <button type="button" class="btn btn-secondary btn-xs" data-action="stage-all" data-testid="stage-all-btn">Stage All</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="refresh-git" data-testid="refresh-git-btn">Refresh</button>
      </div>
    </div>
    <div class="diff-file-list" data-testid="diff-file-list">
      ${renderFileList(state.gitStatus, state.selectedFilePath)}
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
          .map(
            (s) =>
              `<option value="${escapeHtml(s.id)}"${s.id === effectiveTarget ? " selected" : ""}>${escapeHtml(s.title)} (${escapeHtml(s.agent_type)} · ${escapeHtml(s.status)})</option>`
          )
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
                >&times;</button>
              </div>
              <div class="note-body">${escapeHtml(note.body)}</div>
            </div>
          `
          )
          .join("")
      : `<div class="inspector-empty">Click any line in <strong>Changes &amp; Diff</strong> to annotate AI output before sending feedback.</div>`;

  const sentNotesHtml =
    sentNotes.length > 0
      ? `
        <div class="section-heading" style="padding:4px 0 0;">SENT FEEDBACK (${sentNotes.length})</div>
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
                >&times;</button>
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
        <label class="field-label" for="feedback-session-select">Target Native Agent Session</label>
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
          <span>Auto-submit (press Enter)</span>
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
      <div data-testid="notes-list" style="display:flex;flex-direction:column;gap:8px;">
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

export function renderInspectorBody(container, { activeWorktree, inspectorState, worktreeSessions }) {
  if (!activeWorktree) {
    container.innerHTML = `<div class="inspector-empty">Select a worktree to inspect Git changes, annotate diffs, and review commits.</div>`;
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
