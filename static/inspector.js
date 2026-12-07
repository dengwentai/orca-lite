import { api } from "./api.js";
import { renderChangesTab, renderCommitsTab } from "./diff_review.js";
import { renderIcon } from "./icons.js";
import { escapeHtml } from "./markdown.js";
import {
  applyInspectorWidth,
  clampInspectorWidth,
  dom,
  getActiveContext,
  getActiveFilePath,
  showToast,
  state,
} from "./store.js";

const FOLDER_CLOSED_SVG = renderIcon("icon-folder", { size: 13, cls: "tree-icon tree-folder-icon" });
const FILE_SVG = renderIcon("icon-file", { size: 13, cls: "tree-icon tree-file-icon" });
const CHEVRON_SVG = renderIcon("icon-chevron-right", { size: 11, cls: "tree-chevron" });

function createFileExplorerState() {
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

function isDirectPathQuery(query) {
  const trimmed = String(query || "").trim();
  return trimmed.startsWith("/") || trimmed.startsWith("~/") || trimmed === "~";
}

function renderSearchResults(explorerState, activeFilePath) {
  const trimmed = (explorerState.searchQuery || "").trim();
  if (isDirectPathQuery(trimmed)) {
    return `<div class="inspector-empty">Press Enter to open <span class="mono">${escapeHtml(trimmed)}</span></div>`;
  }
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

function renderFileExplorer(container, { activeWorktree, explorerState, activeFilePath }) {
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
          placeholder="Search files or open /path..."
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

export function createInspectorController({ callbacks }) {
  const inspectorState = {
    tab: "changes",
    diffMode: "unstaged",
    diffWrap: false,
    collapsedDiffFiles: new Set(),
    selectedFilePath: null,
    gitStatus: null,
    diffFiles: [],
    diffLoaded: false,
    loading: false,
    requestSeq: 0,
    lastChangesRenderKey: null,
  };

  let fileExplorer = createFileExplorerState();
  let fileExplorerSeq = 0;
  const fileExplorerReqSeq = new Map();
  let fileSearchTimer = null;
  let fileSearchSeq = 0;

  function clearSearchTimer() {
    if (fileSearchTimer) {
      window.clearTimeout(fileSearchTimer);
      fileSearchTimer = null;
    }
  }

  function resetDiffState() {
    inspectorState.collapsedDiffFiles.clear();
    inspectorState.diffFiles = [];
    inspectorState.diffLoaded = false;
  }

  function resetForWorktree(worktreeId) {
    inspectorState.selectedFilePath = null;
    resetDiffState();
    fileExplorer = createFileExplorerState();
    fileExplorer.worktreeId = worktreeId;
  }

  function render() {
    for (const btn of dom.inspectorPanel.querySelectorAll(".tab-btn")) {
      btn.classList.toggle("active", btn.dataset.tab === inspectorState.tab);
    }
    dom.commitBar.classList.toggle("hidden", inspectorState.tab !== "changes");

    const ctx = getActiveContext();
    const nextChangesKey =
      ctx && inspectorState.tab === "changes"
        ? `${ctx.worktree.id}\0${inspectorState.selectedFilePath || ""}\0${inspectorState.diffMode}`
        : null;

    let savedScroll = null;
    if (nextChangesKey && nextChangesKey === inspectorState.lastChangesRenderKey) {
      const prevDiffViewer = dom.inspectorBody.querySelector(".diff-viewer");
      const prevFileList = dom.inspectorBody.querySelector(".diff-file-list");
      savedScroll = {
        viewerTop: prevDiffViewer ? prevDiffViewer.scrollTop : 0,
        fileListTop: prevFileList ? prevFileList.scrollTop : 0,
      };
    }

    const activeWorktree = ctx ? ctx.worktree : null;
    if (!activeWorktree) {
      dom.inspectorBody.innerHTML = `<div class="inspector-empty">Select a worktree to browse files, inspect Git diffs, and review commits.</div>`;
    } else if (inspectorState.tab === "files") {
      renderFileExplorer(dom.inspectorBody, {
        activeWorktree,
        explorerState: fileExplorer,
        activeFilePath: getActiveFilePath(),
      });
    } else if (inspectorState.tab === "changes") {
      dom.inspectorBody.innerHTML = renderChangesTab(inspectorState);
    } else {
      dom.inspectorBody.innerHTML = renderCommitsTab(inspectorState);
    }

    inspectorState.lastChangesRenderKey = nextChangesKey;

    if (savedScroll) {
      const nextDiffViewer = dom.inspectorBody.querySelector(".diff-viewer");
      if (nextDiffViewer) {
        nextDiffViewer.scrollTop = savedScroll.viewerTop;
      }
      const nextFileList = dom.inspectorBody.querySelector(".diff-file-list");
      if (nextFileList) {
        nextFileList.scrollTop = savedScroll.fileListTop;
      }
    }
  }

  function renderIfFilesTab() {
    if (inspectorState.tab === "files") {
      render();
    }
  }

  async function loadFileExplorerDir(relDir = "", { force = false, worktreeId = null } = {}) {
    const ctx = getActiveContext();
    if (!ctx) {
      return;
    }
    const wtId = worktreeId || ctx.worktree.id;
    if (state.activeWorktreeId !== wtId) {
      return;
    }
    if (fileExplorer.worktreeId !== wtId) {
      fileExplorer = createFileExplorerState();
      fileExplorer.worktreeId = wtId;
    }
    const explorer = fileExplorer;
    if (!force && explorer.dirEntries.has(relDir)) {
      return;
    }
    const reqKey = `${wtId}\0${relDir}`;
    const reqSeq = ++fileExplorerSeq;
    fileExplorerReqSeq.set(reqKey, reqSeq);
    if (relDir === "") {
      explorer.rootLoading = true;
    } else {
      explorer.loadingDirs.add(relDir);
    }
    if (inspectorState.tab === "files") {
      render();
    }
    const isCurrent = () =>
      state.activeWorktreeId === wtId &&
      fileExplorer === explorer &&
      fileExplorerReqSeq.get(reqKey) === reqSeq;
    try {
      const res = await api.listWorktreeFiles(wtId, { dir: relDir });
      if (!isCurrent()) {
        return;
      }
      explorer.dirEntries.set(relDir, res.entries || []);
    } catch (err) {
      if (isCurrent()) {
        showToast(err.message, "error");
      }
    } finally {
      if (isCurrent()) {
        if (relDir === "") {
          explorer.rootLoading = false;
        } else {
          explorer.loadingDirs.delete(relDir);
        }
        if (inspectorState.tab === "files") {
          render();
        }
      }
    }
  }

  function handleFileExplorerSearch(query) {
    fileExplorer.searchQuery = query;
    clearSearchTimer();
    const trimmed = query.trim();
    if (!trimmed) {
      fileExplorer.searchResults = [];
      fileExplorer.searchLoading = false;
      render();
      return;
    }
    if (isDirectPathQuery(trimmed)) {
      fileSearchSeq += 1;
      fileExplorer.searchResults = [];
      fileExplorer.searchLoading = false;
      render();
      return;
    }
    fileExplorer.searchLoading = true;
    render();
    const ctx = getActiveContext();
    if (!ctx) {
      return;
    }
    const wtId = ctx.worktree.id;
    const seq = ++fileSearchSeq;
    fileSearchTimer = window.setTimeout(async () => {
      fileSearchTimer = null;
      try {
        const res = await api.listWorktreeFiles(wtId, { q: trimmed });
        if (seq !== fileSearchSeq || state.activeWorktreeId !== wtId) {
          return;
        }
        fileExplorer.searchResults = res.entries || [];
      } catch {
        if (seq === fileSearchSeq) {
          fileExplorer.searchResults = [];
        }
      } finally {
        if (seq === fileSearchSeq) {
          fileExplorer.searchLoading = false;
          if (inspectorState.tab === "files") {
            render();
          }
        }
      }
    }, 120);
  }

  async function revealFileInExplorer(worktreeId, cleanPath) {
    if (state.activeWorktreeId !== worktreeId) {
      return;
    }
    if (fileExplorer.worktreeId !== worktreeId) {
      fileExplorer = createFileExplorerState();
      fileExplorer.worktreeId = worktreeId;
    }
    const parts = cleanPath.split("/");
    const parentDirs = [];
    for (let i = 0; i < parts.length - 1; i += 1) {
      const dir = parts.slice(0, i + 1).join("/");
      fileExplorer.expandedDirs.add(dir);
      parentDirs.push(dir);
    }
    if (inspectorState.tab === "files") {
      render();
      await loadFileExplorerDir("");
      for (const dir of parentDirs) {
        await loadFileExplorerDir(dir);
      }
    }
  }

  async function refreshFiles() {
    const ctx = getActiveContext();
    if (!ctx) {
      return;
    }
    const targetWorktreeId = ctx.worktree.id;
    const prevExpanded = new Set(fileExplorer.expandedDirs);
    const prevQuery = fileExplorer.searchQuery;
    const nextExplorer = createFileExplorerState();
    nextExplorer.worktreeId = targetWorktreeId;
    nextExplorer.expandedDirs = prevExpanded;
    nextExplorer.searchQuery = prevQuery;
    fileExplorer = nextExplorer;
    await loadFileExplorerDir("", { force: true, worktreeId: targetWorktreeId });
    if (state.activeWorktreeId !== targetWorktreeId || fileExplorer !== nextExplorer) {
      return;
    }
    for (const dirPath of prevExpanded) {
      if (state.activeWorktreeId !== targetWorktreeId || fileExplorer !== nextExplorer) {
        return;
      }
      await loadFileExplorerDir(dirPath, { force: true, worktreeId: targetWorktreeId });
    }
    if (state.activeWorktreeId !== targetWorktreeId || fileExplorer !== nextExplorer) {
      return;
    }
    if (prevQuery.trim()) {
      handleFileExplorerSearch(prevQuery);
    }
  }

  async function refreshIfFilesTab() {
    if (inspectorState.tab === "files") {
      await loadFileExplorerDir("", { force: true });
    }
  }

  async function refreshData() {
    const reqSeq = ++inspectorState.requestSeq;
    const ctx = getActiveContext();
    if (!ctx) {
      inspectorState.gitStatus = null;
      inspectorState.diffFiles = [];
      inspectorState.diffLoaded = false;
      inspectorState.loading = false;
      render();
      return;
    }

    const wtId = ctx.worktree.id;
    inspectorState.loading = true;
    render();

    try {
      const [gitStatus, diffRes] = await Promise.all([
        api.getGitStatus(wtId),
        api.getGitDiff(wtId, {
          path: inspectorState.selectedFilePath || "",
          staged: inspectorState.diffMode === "staged",
        }),
      ]);

      if (reqSeq !== inspectorState.requestSeq || state.activeWorktreeId !== wtId) {
        return;
      }

      inspectorState.gitStatus = gitStatus;
      inspectorState.diffFiles = diffRes.files || [];
      inspectorState.diffLoaded = true;
      ctx.worktree.dirty_count = (gitStatus.files || []).length;
    } catch (err) {
      if (reqSeq === inspectorState.requestSeq && state.activeWorktreeId === wtId) {
        showToast(err.message, "error");
      }
    } finally {
      if (reqSeq === inspectorState.requestSeq && state.activeWorktreeId === wtId) {
        inspectorState.loading = false;
        callbacks.renderSidebarRepos();
        render();
      }
    }
  }

  function bindResizer() {
    const resizer = dom.inspectorResizer;
    let dragging = false;
    let pointerId = null;
    let startX = 0;
    let startWidth = 0;
    let currentWidth = 0;

    const onPointerMove = (event) => {
      currentWidth = clampInspectorWidth(startWidth + (startX - event.clientX));
      applyInspectorWidth(currentWidth, { persist: false });
    };

    const finishDrag = () => {
      if (!dragging) {
        return;
      }
      dragging = false;
      resizer.classList.remove("dragging");
      document.body.classList.remove("is-resizing-inspector");
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", finishDrag);
      window.removeEventListener("pointercancel", finishDrag);
      if (pointerId !== null) {
        try {
          resizer.releasePointerCapture(pointerId);
        } catch {}
      }
      pointerId = null;
      applyInspectorWidth(currentWidth, { persist: true });
      callbacks.fitVisibleTerminals();
    };

    resizer.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) {
        return;
      }
      event.preventDefault();
      dragging = true;
      pointerId = event.pointerId;
      startX = event.clientX;
      startWidth = dom.inspectorPanel.getBoundingClientRect().width;
      currentWidth = clampInspectorWidth(startWidth);
      resizer.classList.add("dragging");
      document.body.classList.add("is-resizing-inspector");
      try {
        resizer.setPointerCapture(pointerId);
      } catch {}
      window.addEventListener("pointermove", onPointerMove);
      window.addEventListener("pointerup", finishDrag);
      window.addEventListener("pointercancel", finishDrag);
    });
  }

  async function selectDiffFile(path) {
    const nextPath = inspectorState.selectedFilePath === path ? null : path;
    inspectorState.selectedFilePath = nextPath;
    if (nextPath) {
      const files = (inspectorState.gitStatus && inspectorState.gitStatus.files) || [];
      const file = files.find((f) => f.path === nextPath);
      if (file) {
        if (
          inspectorState.diffMode === "unstaged" &&
          file.staged &&
          !file.unstaged &&
          !file.untracked
        ) {
          inspectorState.diffMode = "staged";
        } else if (
          inspectorState.diffMode === "staged" &&
          !file.staged &&
          (file.unstaged || file.untracked)
        ) {
          inspectorState.diffMode = "unstaged";
        }
      }
    }
    await refreshData();
  }

  function bindEvents() {
    bindResizer();

    dom.inspectorToggleBtn.addEventListener("click", () => {
      state.inspectorOpen = !state.inspectorOpen;
      dom.appShell.classList.toggle("inspector-collapsed", !state.inspectorOpen);
      dom.inspectorToggleBtn.classList.toggle("active", state.inspectorOpen);
      callbacks.fitVisibleTerminals();
    });

    dom.inspectorPanel.querySelector(".inspector-tabs").addEventListener("click", (event) => {
      const btn = event.target.closest(".tab-btn");
      if (!btn) {
        return;
      }
      inspectorState.tab = btn.dataset.tab;
      render();
      if (inspectorState.tab === "files") {
        loadFileExplorerDir("");
      }
    });

    dom.inspectorBody.addEventListener("click", async (event) => {
      const actionEl = event.target.closest("[data-action]");
      if (!actionEl) {
        return;
      }
      const action = actionEl.dataset.action;

      if (action === "mention-file") {
        event.stopPropagation();
        if (state.activeWorktreeId && actionEl.dataset.path) {
          callbacks.mentionInChat(state.activeWorktreeId, `@${actionEl.dataset.path}`);
        }
        return;
      }
      if (action === "open-explorer-file") {
        event.stopPropagation();
        if (state.activeWorktreeId && actionEl.dataset.path) {
          callbacks.openFileTab(state.activeWorktreeId, actionEl.dataset.path);
        }
        return;
      }
      if (action === "toggle-dir") {
        event.stopPropagation();
        const dirPath = actionEl.dataset.path;
        if (fileExplorer.expandedDirs.has(dirPath)) {
          fileExplorer.expandedDirs.delete(dirPath);
          render();
          return;
        }
        fileExplorer.expandedDirs.add(dirPath);
        render();
        await loadFileExplorerDir(dirPath);
        return;
      }
      if (action === "refresh-files") {
        await refreshFiles();
        return;
      }
      if (action === "stage-file") {
        event.stopPropagation();
        const ctx = getActiveContext();
        if (!ctx) {
          return;
        }
        try {
          await api.stageFiles(ctx.worktree.id, { path: actionEl.dataset.path, all: false });
          await refreshData();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      if (action === "unstage-file") {
        event.stopPropagation();
        const ctx = getActiveContext();
        if (!ctx) {
          return;
        }
        try {
          await api.unstageFile(ctx.worktree.id, actionEl.dataset.path);
          await refreshData();
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      if (action === "select-file") {
        await selectDiffFile(actionEl.dataset.path);
        return;
      }
      if (action === "clear-file-filter") {
        await selectDiffFile(null);
        return;
      }
      if (action === "set-diff-mode") {
        inspectorState.diffMode = actionEl.dataset.mode;
        await refreshData();
        return;
      }
      if (action === "toggle-diff-wrap") {
        inspectorState.diffWrap = !inspectorState.diffWrap;
        render();
        return;
      }
      if (action === "toggle-diff-file") {
        const path = actionEl.dataset.path;
        if (!path) {
          return;
        }
        if (inspectorState.collapsedDiffFiles.has(path)) {
          inspectorState.collapsedDiffFiles.delete(path);
        } else {
          inspectorState.collapsedDiffFiles.add(path);
        }
        render();
        return;
      }
      if (action === "stage-all") {
        const ctx = getActiveContext();
        if (!ctx) {
          return;
        }
        try {
          await api.stageFiles(ctx.worktree.id, { path: null, all: true });
          await refreshData();
          showToast("Staged all changes", "success");
        } catch (err) {
          showToast(err.message, "error");
        }
        return;
      }
      if (action === "refresh-git") {
        await refreshData();
      }
    });

    dom.inspectorBody.addEventListener("input", (event) => {
      if (event.target.dataset.action === "file-search-input") {
        handleFileExplorerSearch(event.target.value);
      }
    });

    dom.inspectorBody.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.target.dataset.action !== "file-search-input") {
        return;
      }
      const trimmed = event.target.value.trim();
      if (!isDirectPathQuery(trimmed)) {
        return;
      }
      event.preventDefault();
      clearSearchTimer();
      fileSearchSeq += 1;
      fileExplorer.searchQuery = "";
      fileExplorer.searchResults = [];
      fileExplorer.searchLoading = false;
      render();
      if (state.activeWorktreeId) {
        callbacks.openFileTab(state.activeWorktreeId, trimmed);
      }
    });

    let committing = false;
    const commitSubmitBtn = dom.commitBar.querySelector('button[type="submit"]');
    dom.commitBar.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (committing) {
        return;
      }
      const ctx = getActiveContext();
      const message = dom.commitMessageInput.value.trim();
      if (!ctx) {
        showToast("Select a worktree first.", "error");
        return;
      }
      if (!message) {
        showToast("Enter a commit message.", "error");
        return;
      }
      const targetWorktreeId = ctx.worktree.id;
      committing = true;
      if (commitSubmitBtn) {
        commitSubmitBtn.disabled = true;
      }
      try {
        const res = await api.commitChanges(targetWorktreeId, message);
        if (state.activeWorktreeId === targetWorktreeId) {
          dom.commitMessageInput.value = "";
          await refreshData();
        }
        const shortHash = res.commit_hash ? ` (${res.commit_hash.slice(0, 7)})` : "";
        showToast(`Committed changes${shortHash}`, "success");
      } catch (err) {
        showToast(err.message, "error");
      } finally {
        committing = false;
        if (commitSubmitBtn) {
          commitSubmitBtn.disabled = false;
        }
      }
    });
  }

  async function refreshActiveWorktree() {
    await refreshData();
    await refreshIfFilesTab();
  }

  return {
    render,
    renderIfFilesTab,
    refreshData,
    refreshIfFilesTab,
    refreshActiveWorktree,
    resetDiffState,
    resetForWorktree,
    clearSearchTimer,
    revealFileInExplorer,
    bindEvents,
  };
}
