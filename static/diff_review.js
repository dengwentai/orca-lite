import { escapeHtml } from "./markdown.js";
import { renderFileExplorer } from "./file_viewer.js";

export { escapeHtml };

function linePrefix(type) {
  if (type === "add") {
    return "+";
  }
  if (type === "del") {
    return "-";
  }
  return " ";
}

const OPEN_FILE_SVG = `<svg viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;
const CHEVRON_SVG = `<svg class="diff-collapse-chevron" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"></path></svg>`;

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

function renderDiffViewer(state) {
  const {
    diffFiles,
    diffMode,
    selectedFilePath,
    gitStatus,
    loading,
    diffLoaded,
    collapsedDiffFiles,
  } = state;
  if (loading && !diffLoaded) {
    return `<div class="inspector-empty">Loading diff...</div>`;
  }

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
      const isCollapsed = collapsedDiffFiles.has(file.path);
      let bodyHtml = "";
      if (!isCollapsed) {
        const hunksHtml = (file.hunks || [])
          .map((hunk) => {
            const rowsHtml = (hunk.lines || [])
              .map((line) => {
                const rowClass =
                  line.type === "add"
                    ? " diff-line-add"
                    : line.type === "del"
                      ? " diff-line-del"
                      : "";

                return `
                  <tr class="diff-line${rowClass}">
                    <td class="diff-gutter">${line.old_line ?? ""}</td>
                    <td class="diff-gutter">${line.new_line ?? ""}</td>
                    <td class="diff-code"><span class="diff-prefix">${linePrefix(line.type)}</span>${escapeHtml(line.content)}</td>
                  </tr>
                `;
              })
              .join("");

            return `
              <div class="diff-hunk-header">${escapeHtml(hunk.header)}</div>
              <div class="diff-table-wrap"><table class="diff-table"><tbody>${rowsHtml}</tbody></table></div>
            `;
          })
          .join("");

        bodyHtml = `<div class="diff-file-body">${hunksHtml || `<div class="inspector-empty">Binary or empty diff.</div>`}</div>`;
      }

      const stageActionBtn =
        diffMode === "staged"
          ? `<button type="button" class="icon-btn icon-btn-xs" data-action="unstage-file" data-path="${escapeHtml(file.path)}" title="Unstage file">&minus;</button>`
          : `<button type="button" class="icon-btn icon-btn-xs" data-action="stage-file" data-path="${escapeHtml(file.path)}" title="Stage file">+</button>`;

      return `
        <div class="diff-file-card${isCollapsed ? " collapsed" : ""}">
          <div class="diff-file-card-header">
            <div class="diff-card-header-left">
              <button
                type="button"
                class="icon-btn icon-btn-xs"
                data-action="toggle-diff-file"
                data-path="${escapeHtml(file.path)}"
                data-testid="diff-file-collapse-btn"
                aria-expanded="${isCollapsed ? "false" : "true"}"
                title="${isCollapsed ? "Expand diff" : "Collapse diff"}"
              >${CHEVRON_SVG}</button>
              <button
                type="button"
                class="diff-card-path-btn"
                data-action="open-explorer-file"
                data-path="${escapeHtml(file.path)}"
                title="Open ${escapeHtml(file.path)} in Code Viewer"
              >${escapeHtml(file.path)}</button>
            </div>
            <div class="diff-card-header-right">
              <span class="diff-stats">
                <span class="stat-add">+${file.additions || 0}</span>
                <span class="stat-del">-${file.deletions || 0}</span>
              </span>
              ${stageActionBtn}
            </div>
          </div>
          ${bodyHtml}
        </div>
      `;
    })
    .join("");
}

function renderChangesTab(state) {
  const unstagedActive = state.diffMode === "unstaged" ? " active" : "";
  const stagedActive = state.diffMode === "staged" ? " active" : "";
  const wrapActive = state.diffWrap ? " active" : "";
  const wrapPressed = state.diffWrap ? "true" : "false";
  const diffViewerClass = state.diffWrap ? "diff-viewer diff-wrap" : "diff-viewer";
  const clearFilterBtn = state.selectedFilePath
    ? `<button type="button" class="btn btn-ghost btn-xs" data-action="clear-file-filter">All files</button>`
    : "";

  return `
    <div class="inspector-toolbar">
      <div class="layout-switcher">
        <button type="button" class="seg-btn${unstagedActive}" data-action="set-diff-mode" data-mode="unstaged" data-testid="diff-mode-unstaged">Unstaged</button>
        <button type="button" class="seg-btn${stagedActive}" data-action="set-diff-mode" data-mode="staged" data-testid="diff-mode-staged">Staged</button>
      </div>
      <div class="inspector-toolbar-actions">
        ${clearFilterBtn}
        <button type="button" class="btn btn-ghost btn-xs diff-wrap-btn${wrapActive}" data-action="toggle-diff-wrap" data-testid="diff-wrap-toggle" aria-pressed="${wrapPressed}" title="Toggle line wrapping">Wrap</button>
        <button type="button" class="btn btn-secondary btn-xs" data-action="stage-all" data-testid="stage-all-btn">Stage All</button>
        <button type="button" class="btn btn-ghost btn-xs" data-action="refresh-git" data-testid="refresh-git-btn">Refresh</button>
      </div>
    </div>
    <div class="diff-file-list" data-testid="diff-file-list">
      ${renderFileList(state.gitStatus, state.selectedFilePath)}
    </div>
    <div class="${diffViewerClass}" data-testid="diff-viewer">
      ${renderDiffViewer(state)}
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
  { activeWorktree, inspectorState, fileExplorerState, activeFilePath }
) {
  if (!activeWorktree) {
    container.innerHTML = `<div class="inspector-empty">Select a worktree to browse files, inspect Git diffs, and review commits.</div>`;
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
    if (action === "toggle-diff-wrap") {
      handlers.onToggleDiffWrap();
      return;
    }
    if (action === "toggle-diff-file") {
      handlers.onToggleDiffFile(actionEl.dataset.path);
      return;
    }
    if (action === "stage-all") {
      handlers.onStageAll();
      return;
    }
    if (action === "refresh-git") {
      handlers.onRefreshGit();
    }
  });

  container.addEventListener("input", (event) => {
    const target = event.target;
    if (target.dataset.action === "file-search-input" && handlers.onFileSearch) {
      handlers.onFileSearch(target.value);
    }
  });
}
