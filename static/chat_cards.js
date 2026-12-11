import {
  classifyToolCall,
  getSubagentActionVerb,
  getToolPairingKey,
  isSteeredUserMessage,
  isToolErrorResult,
  isWriteToolName,
} from "./chat_turns.js";
import { CHEVRON_SVG, FILE_ICON_SVG, SPINNER_SVG, renderIcon } from "./icons.js";
import { escapeHtml, renderMarkdown, renderUserPrompt } from "./markdown.js";
import { formatAgentLabel } from "./ui_utils.js";

const SUBAGENT_ICON_SVG = renderIcon("icon-subagent", { size: 13, cls: "tool-svg subagent-svg" });
const EDIT_ICON_SVG = renderIcon("icon-pencil", { size: 12, cls: "tool-svg" });
const BASH_ICON_SVG = renderIcon("icon-shell", { size: 12, cls: "tool-svg" });
const SEARCH_ICON_SVG = renderIcon("icon-search", { size: 12, cls: "tool-svg" });
const PLAN_ICON_SVG = renderIcon("icon-plan", { size: 13, cls: "tool-svg plan-svg" });
const MCP_ICON_SVG = renderIcon("icon-mcp", { size: 12, cls: "tool-svg" });
const CHECK_CIRCLE_SVG = renderIcon("icon-check-circle", { size: 13, cls: "chat-todo-check-svg" });
const PENDING_CIRCLE_SVG = renderIcon("icon-pending-circle", { size: 13, cls: "chat-todo-pending-svg" });
const DISPATCH_ICON_SVG = renderIcon("icon-dispatch", { size: 13, cls: "tool-svg dispatch-svg" });

const DISPATCH_STATUS_LABELS = {
  running: "Running",
  needs_input: "Needs input",
  idle: "Ready",
  exited: "Exited",
};

const DISPATCH_ACTION_LABELS = {
  dispatched: "Dispatched",
  sent: "Sent",
  queued: "Queued",
  steered: "Steered",
};

const SAFE_HTTP_URL_RE = new RegExp("^https?:" + String.fromCharCode(47, 47) + "[^\\s<>\"']+$", "i");

export function getDispatchStatusMeta(status) {
  const raw = String(status || "").trim().toLowerCase();
  if (!raw) {
    return null;
  }
  const safeStatus = raw.replace(/[^a-z0-9_-]/g, "") || "idle";
  return {
    status: safeStatus,
    label: DISPATCH_STATUS_LABELS[raw] || raw,
  };
}

function formatDurationSeconds(ms) {
  const totalSec = Math.max(0, Math.round(Number(ms || 0) / 1000));
  if (totalSec < 60) {
    return `${totalSec}s`;
  }
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`;
}

export function safeJsonPretty(value) {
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

function isSafeHttpUrl(raw) {
  if (typeof raw !== "string") {
    return false;
  }
  const trimmed = raw.trim();
  if (!trimmed || !SAFE_HTTP_URL_RE.test(trimmed)) {
    return false;
  }
  if (typeof URL === "function") {
    try {
      const parsed = new URL(trimmed);
      return parsed.protocol === "http:" || parsed.protocol === "https:";
    } catch {
      return false;
    }
  }
  return true;
}

function countDiffStats(diffText) {
  let additions = 0;
  let deletions = 0;
  for (const line of String(diffText || "").split("\n")) {
    if (line.startsWith("+") && !line.startsWith("+++")) {
      additions += 1;
    } else if (line.startsWith("-") && !line.startsWith("---")) {
      deletions += 1;
    }
  }
  return { additions, deletions };
}

export function renderUnifiedDiffHtml(diffText) {
  const raw = String(diffText || "");
  if (!raw) {
    return "";
  }
  const lines = raw.split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") {
    lines.pop();
  }
  const rows = lines
    .map((line) => {
      let cls = "is-ctx";
      if (
        line.startsWith("@@") ||
        line.startsWith("+++") ||
        line.startsWith("---") ||
        line.startsWith("diff --git") ||
        line.startsWith("index ")
      ) {
        cls = "is-hunk";
      } else if (line.startsWith("+")) {
        cls = "is-add";
      } else if (line.startsWith("-")) {
        cls = "is-del";
      }
      return `<div class="chat-diff-line ${cls}">${escapeHtml(line || " ")}</div>`;
    })
    .join("");
  return `<div class="chat-diff-view" data-testid="chat-diff-view">${rows}</div>`;
}

export function buildEditPreviewDiff(input) {
  if (!input || typeof input !== "object") {
    return "";
  }
  const oldStr = typeof input.old_string === "string" ? input.old_string : null;
  const newStr = typeof input.new_string === "string" ? input.new_string : null;
  if (oldStr === null && newStr === null) {
    return "";
  }
  const out = [];
  const filePath = input.file_path || input.path || "";
  if (filePath) {
    out.push(`--- ${filePath}`);
    out.push(`+++ ${filePath}`);
  }
  if (oldStr) {
    for (const line of oldStr.split("\n")) {
      out.push(`-${line}`);
    }
  }
  if (newStr) {
    for (const line of newStr.split("\n")) {
      out.push(`+${line}`);
    }
  }
  return out.join("\n");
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

export function summarizeToolCall(msg) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const toolName = String(meta.tool_name || meta.name || "Tool");
  const lower = toolName.toLowerCase();
  const filePath = extractFilePathFromTool(toolName, input, meta);
  const serverName = typeof meta.server === "string" ? meta.server.trim() : "";
  const category = classifyToolCall(msg);

  let verb = toolName;
  let icon = FILE_ICON_SVG;
  let target = filePath || "";
  let isFileLink = Boolean(filePath);

  if (category === "mcp") {
    let cleanTool = toolName;
    const mcpPrefix = `mcp__${serverName}__`;
    if (cleanTool.toLowerCase().startsWith(mcpPrefix.toLowerCase())) {
      cleanTool = cleanTool.slice(mcpPrefix.length) || cleanTool;
    }
    verb = `${serverName} / ${cleanTool}`;
    icon = MCP_ICON_SVG;
    if (!target) {
      target = String(input.query || input.url || input.command || msg.content || "").trim().split("\n")[0];
    }
  } else if (category === "reads") {
    verb = lower === "imageview" ? toolName : "Read";
    icon = FILE_ICON_SVG;
  } else if (category === "edits") {
    verb = isWriteToolName(toolName) ? "Wrote" : "Edited";
    icon = EDIT_ICON_SVG;
  } else if (category === "commands") {
    verb = "Bash";
    icon = BASH_ICON_SVG;
    isFileLink = false;
    target = String(input.command || meta.command || msg.content || "").trim().split("\n")[0];
  } else if (category === "searches") {
    verb = toolName;
    icon = SEARCH_ICON_SVG;
    isFileLink = false;
    target = String(input.pattern || input.query || input.url || filePath || msg.content || "").trim();
  } else if (category === "subagent") {
    verb = getSubagentActionVerb(meta, input);
    icon = SUBAGENT_ICON_SVG;
    isFileLink = false;
    target = String(meta.subagent_title || msg.content || "").trim().split("\n")[0];
  } else if (!target) {
    target = String(msg.content || "").trim().split("\n")[0];
  }

  let additions = Number(meta.additions);
  let deletions = Number(meta.deletions);
  const hasExplicitStats =
    (meta.additions !== undefined && meta.additions !== null && Number.isFinite(additions)) ||
    (meta.deletions !== undefined && meta.deletions !== null && Number.isFinite(deletions));
  if (!hasExplicitStats && typeof meta.diff === "string" && meta.diff) {
    const computed = countDiffStats(meta.diff);
    additions = computed.additions;
    deletions = computed.deletions;
  }
  const exitCode =
    meta.exit_code !== undefined && meta.exit_code !== null && Number.isFinite(Number(meta.exit_code))
      ? Number(meta.exit_code)
      : null;

  return {
    toolName,
    verb,
    icon,
    target,
    filePath,
    isFileLink,
    additions: Number.isFinite(additions) && additions > 0 ? additions : 0,
    deletions: Number.isFinite(deletions) && deletions > 0 ? deletions : 0,
    exitCode,
    outputTruncated: Boolean(meta.output_truncated),
  };
}

export function summarizeTurn(msg) {
  const meta = msg.metadata || {};
  const isInterrupted = Boolean(meta.is_interrupted);
  let label = "";
  if (isInterrupted) {
    label =
      meta.duration_ms !== undefined && meta.duration_ms !== null
        ? `Interrupted after ${formatDurationSeconds(meta.duration_ms)}`
        : "Turn interrupted";
  } else if (meta.duration_ms !== undefined && meta.duration_ms !== null) {
    label = `Worked for ${formatDurationSeconds(meta.duration_ms)}`;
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
  const usage = meta.usage && typeof meta.usage === "object" ? meta.usage : null;
  if (usage) {
    const inTok = usage.input_tokens ?? usage.inputTokens;
    const outTok = usage.output_tokens ?? usage.outputTokens;
    const totalTok = usage.total_tokens ?? usage.totalTokens;
    if (inTok != null || outTok != null) {
      details.push(
        `Tokens: ${Number(inTok || 0).toLocaleString()} in / ${Number(outTok || 0).toLocaleString()} out`
      );
    } else if (totalTok != null) {
      details.push(`Tokens: ${Number(totalTok || 0).toLocaleString()} total`);
    }
  }
  if (meta.num_turns !== undefined && meta.num_turns !== null) {
    details.push(`Steps: ${meta.num_turns}`);
  }
  if (isInterrupted) {
    details.push("Interrupted");
  }
  if (msg.content && msg.content.trim() && msg.content.trim() !== label) {
    details.push(msg.content.trim());
  }
  return { label, details };
}

export function renderUserMessageHtml(
  msg,
  {
    isBusy = false,
    isTurnActive = false,
    rewinding = false,
    forking = false,
    armedRewindId = "",
    senderBadgeHtml = "",
  } = {}
) {
  const meta = msg.metadata || {};
  const isSteered = isSteeredUserMessage(msg);
  const rewindDisabled = isBusy;
  const isArmed = !rewindDisabled && armedRewindId === msg.id;
  const rewindTitle = isTurnActive
    ? "Stop the current turn before rewinding"
    : rewinding
      ? "Rewinding conversation..."
      : forking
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
            return `<button type="button" class="chat-msg-thumb-btn" data-action="preview-image" data-src="${url}" data-filename="${filename}" title="${filename}"><img src="${url}" alt="${filename}" class="chat-msg-thumb" loading="lazy"></button>`;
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
        ${senderBadgeHtml ? `<div class="chat-sender-row">${senderBadgeHtml}</div>` : ""}
        ${isSteered ? `<span class="chat-steered-tag" data-testid="chat-steered-tag">Steered</span>` : ""}
        ${attachmentsHtml}
        ${textHtml}
      </div>
    </div>
  `;
}

export function renderMessageItemHtml(
  msg,
  resultByToolUseId,
  state = {},
  { isIntermediate = false } = {}
) {
  const isExpanded =
    state && typeof state.isExpanded === "function" ? state.isExpanded : () => false;

  if (msg.role === "user" && msg.kind === "text") {
    return renderUserMessageHtml(msg, state.userCtx || {});
  }

  if (msg.kind === "thinking") {
    if (!String(msg.content || "").trim()) {
      return "";
    }
    const isOpen = isExpanded(msg.id, false);
    const heading = msg.status === "streaming" ? "Thinking..." : "Thought process";
    return `
      <div class="chat-activity-block${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
        <button
          type="button"
          class="chat-activity-toggle"
          data-action="toggle-collapse"
          data-collapse-id="${escapeHtml(msg.id)}"
          aria-expanded="${isOpen ? "true" : "false"}"
        >
          <span>${escapeHtml(heading)}</span>
          ${CHEVRON_SVG}
        </button>
        <div class="chat-thinking-body md-prose${isOpen ? "" : " hidden"}" data-role="thinking-body">${renderMarkdown(msg.content || "")}</div>
      </div>
    `;
  }

  if (msg.kind === "plan") {
    if (!String(msg.content || "").trim()) {
      return "";
    }
    const defaultOpen = !isIntermediate;
    const isOpen = isExpanded(msg.id, defaultOpen);
    const meta = msg.metadata || {};
    const title = String(meta.title || "Implementation Plan").trim();
    return `
      <div class="chat-plan-card${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-plan-card">
        <button
          type="button"
          class="chat-plan-header"
          data-action="toggle-collapse"
          data-collapse-id="${escapeHtml(msg.id)}"
          data-default-open="${defaultOpen ? "1" : "0"}"
          aria-expanded="${isOpen ? "true" : "false"}"
        >
          <span class="chat-plan-header-left">
            ${PLAN_ICON_SVG}
            <span class="chat-plan-badge">Plan</span>
            <span class="chat-plan-title">${escapeHtml(title)}</span>
          </span>
          ${CHEVRON_SVG}
        </button>
        <div class="chat-plan-body md-prose${isOpen ? "" : " hidden"}" data-role="plan-body">${renderMarkdown(msg.content || "")}</div>
      </div>
    `;
  }

  if (msg.kind === "dispatch") {
    const meta = msg.metadata || {};
    const childSessionId = String(meta.child_session_id || "").trim();
    const repoName = String(meta.repo_name || "").trim();
    const worktreeName = String(meta.worktree_name || "").trim();
    const branch = String(meta.branch || "").trim();
    const agentLabel = formatAgentLabel(meta.agent_type);
    const childSession =
      childSessionId && state && typeof state.getSessionById === "function"
        ? state.getSessionById(childSessionId)
        : null;
    const title = String((childSession && childSession.title) || meta.title || msg.content || "").trim();
    const actionKey = String(meta.action || "dispatched").trim().toLowerCase();
    const actionLabel = DISPATCH_ACTION_LABELS[actionKey] || "Dispatched";
    const targetSuffix = worktreeName || branch;
    const targetPath =
      repoName && targetSuffix ? `${repoName} / ${targetSuffix}` : repoName || targetSuffix;
    const statusMeta = childSession ? getDispatchStatusMeta(childSession.status) : null;
    const statusHtml = statusMeta
      ? `<span class="chat-dispatch-status status-${escapeHtml(statusMeta.status)}" data-role="dispatch-status" data-testid="dispatch-status-pill">${escapeHtml(statusMeta.label)}</span>`
      : "";
    return `
      <div
        class="chat-dispatch-card"
        data-msg-id="${escapeHtml(msg.id)}"
        data-child-session-id="${escapeHtml(childSessionId)}"
        data-dispatch-action="${escapeHtml(actionKey)}"
        data-testid="chat-dispatch-card"
      >
        <div class="chat-dispatch-main">
          ${DISPATCH_ICON_SVG}
          <span class="chat-dispatch-label">${escapeHtml(actionLabel)}</span>
          ${agentLabel ? `<span class="chat-dispatch-badge">${escapeHtml(agentLabel)}</span>` : ""}
          ${targetPath ? `<span class="chat-dispatch-target" title="${escapeHtml(targetPath)}">${escapeHtml(targetPath)}</span>` : ""}
          ${title ? `<span class="chat-dispatch-title" title="${escapeHtml(title)}">${escapeHtml(title)}</span>` : ""}
        </div>
        <div class="chat-dispatch-right">
          ${statusHtml}
          <button
            type="button"
            class="btn btn-xs chat-dispatch-open-btn"
            data-action="open-dispatched-session"
            data-session-id="${escapeHtml(childSessionId)}"
            data-testid="dispatch-open-btn"
            ${childSessionId ? "" : "disabled"}
          >Open</button>
        </div>
      </div>
    `;
  }

  if (msg.kind === "notice") {
    const meta = msg.metadata || {};
    const noticeKind = String(meta.notice_kind || "").trim().toLowerCase();
    const contentText = String(msg.content || "").trim();
    if (noticeKind === "compaction") {
      return `
        <div class="chat-notice-compaction" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-compaction-notice">
          <span class="chat-notice-compaction-line"></span>
          <span class="chat-notice-compaction-label">${escapeHtml(contentText || "Context compacted")}</span>
          <span class="chat-notice-compaction-line"></span>
        </div>
      `;
    }
    const isWarning = noticeKind === "retry" || noticeKind === "rate_limit";
    const fallbackText =
      noticeKind === "retry"
        ? "Retrying..."
        : noticeKind === "rate_limit"
          ? "Rate limited"
          : noticeKind === "interrupted"
            ? "Turn interrupted"
            : noticeKind || "Notice";
    return `
      <div class="chat-notice-row" data-msg-id="${escapeHtml(msg.id)}">
        <span
          class="chat-notice-pill ${isWarning ? "is-warning" : "is-muted"}"
          data-testid="chat-status-notice"
          data-notice-kind="${escapeHtml(noticeKind)}"
        >${escapeHtml(contentText || fallbackText)}</span>
      </div>
    `;
  }

  if (msg.kind === "turn_summary") {
    const isOpen = isExpanded(msg.id, false);
    const { label, details } = summarizeTurn(msg);
    const hasDetails = details.length > 0;
    return `
      <div class="chat-turn-summary${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
        <button
          type="button"
          class="chat-activity-toggle"
          data-action="toggle-collapse"
          data-collapse-id="${escapeHtml(msg.id)}"
          aria-expanded="${isOpen ? "true" : "false"}"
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
    const keyStr = getToolPairingKey(meta);
    const pairedResult = keyStr && resultByToolUseId ? resultByToolUseId.get(keyStr) : null;
    const isOpen = isExpanded(msg.id, false);
    const targetHtml = summary.isFileLink
      ? `<button type="button" class="chat-tool-file-btn" data-action="open-file" data-path="${escapeHtml(summary.filePath)}">${escapeHtml(summary.target)}</button>`
      : `<span class="chat-tool-target">${escapeHtml(summary.target)}</span>`;
    const statsHtml =
      summary.additions > 0 || summary.deletions > 0
        ? `<span class="chat-tool-stats">${summary.additions > 0 ? `<span class="stat-add">+${summary.additions}</span>` : ""}${summary.deletions > 0 ? `<span class="stat-del">-${summary.deletions}</span>` : ""}</span>`
        : "";
    const exitBadgeHtml =
      summary.exitCode !== null && summary.exitCode !== 0
        ? `<span class="chat-exit-badge is-err" data-testid="chat-exit-badge">exit ${summary.exitCode}</span>`
        : "";

    const diffText = typeof meta.diff === "string" && meta.diff.trim() ? meta.diff : "";
    const inputText = diffText
      ? ""
      : safeJsonPretty(meta.input || (msg.content && msg.content !== summary.target ? msg.content : ""));
    const resultText = pairedResult ? String(pairedResult.content || "") : String(meta.output || "");
    const rawSearchResults = Array.isArray(meta.search_results) ? meta.search_results : [];
    const safeSearchResults = rawSearchResults.filter((item) => item && isSafeHttpUrl(item.url));
    const isRunning = msg.status === "running";
    const hasDetail = Boolean(diffText || inputText || resultText || safeSearchResults.length > 0 || isRunning);
    const isErrorResult = isToolErrorResult(msg, pairedResult, { exitCode: summary.exitCode });

    const detailSections = [];
    if (diffText) {
      detailSections.push(`
        <div class="chat-tool-section">
          <div class="chat-tool-section-label">Diff</div>
          ${renderUnifiedDiffHtml(diffText)}
        </div>
      `);
    } else if (inputText) {
      detailSections.push(`
        <div class="chat-tool-section">
          <div class="chat-tool-section-label">Input</div>
          <pre class="chat-tool-pre">${escapeHtml(inputText)}</pre>
        </div>
      `);
    }
    if (safeSearchResults.length > 0) {
      const linksHtml = safeSearchResults
        .map((item) => {
          const url = String(item.url).trim();
          const title = String(item.title || url).trim();
          return `<a class="chat-search-result-link" href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(title)}</a>`;
        })
        .join("");
      detailSections.push(`
        <div class="chat-tool-section">
          <div class="chat-tool-section-label">Sources</div>
          <div class="chat-search-results" data-testid="chat-search-results">${linksHtml}</div>
        </div>
      `);
    }
    if (resultText || isRunning) {
      const truncatedNote = summary.outputTruncated
        ? `<div class="chat-tool-truncated" data-testid="chat-output-truncated">Output truncated (showing tail)</div>`
        : "";
      detailSections.push(`
        <div class="chat-tool-section" data-role="tool-output-section">
          <div class="chat-tool-section-label">Output</div>
          <pre class="chat-tool-pre" data-role="tool-output">${escapeHtml(resultText)}</pre>
          ${truncatedNote}
        </div>
      `);
    }

    return `
      <div class="chat-tool-card${isOpen ? " open" : ""}${isErrorResult ? " tool-error" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-tool-card">
        <div class="chat-tool-row" data-action="toggle-collapse" data-collapse-id="${escapeHtml(msg.id)}" aria-expanded="${isOpen ? "true" : "false"}">
          <div class="chat-tool-main">
            ${summary.icon}
            <span class="chat-tool-verb">${escapeHtml(summary.verb)}</span>
            ${targetHtml}
          </div>
          <div class="chat-tool-right">
            ${exitBadgeHtml}
            ${statsHtml}
            ${hasDetail ? CHEVRON_SVG : ""}
          </div>
        </div>
        ${
          hasDetail
            ? `<div class="chat-tool-detail${isOpen ? "" : " hidden"}">${detailSections.join("")}</div>`
            : ""
        }
      </div>
    `;
  }

  if (msg.kind === "tool_result") {
    const isOpen = isExpanded(msg.id, false);
    const preview = String(msg.content || "").trim().split("\n")[0].slice(0, 80);
    return `
      <div class="chat-tool-card${isOpen ? " open" : ""}" data-msg-id="${escapeHtml(msg.id)}">
        <div class="chat-tool-row" data-action="toggle-collapse" data-collapse-id="${escapeHtml(msg.id)}" aria-expanded="${isOpen ? "true" : "false"}">
          <div class="chat-tool-main">
            ${BASH_ICON_SVG}
            <span class="chat-tool-verb">Output</span>
            <span class="chat-tool-target">${escapeHtml(preview || "(empty)")}</span>
          </div>
          <div class="chat-tool-right">${CHEVRON_SVG}</div>
        </div>
        <div class="chat-tool-detail${isOpen ? "" : " hidden"}">
          <pre class="chat-tool-pre" data-role="tool-output">${escapeHtml(msg.content || "")}</pre>
        </div>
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
    const asidesHtml =
      state && typeof state.renderAsidesHtml === "function"
        ? state.renderAsidesHtml(msg.id)
        : "";
    return `
      <div class="chat-msg chat-msg-assistant${isIntermediate ? " is-intermediate" : ""}${asidesHtml ? " has-asides" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-msg-assistant">
        <div class="md-prose" data-role="prose">${renderMarkdown(msg.content || "")}</div>
        ${asidesHtml}
      </div>
    `;
  }

  return "";
}

export function renderTodoDockHtml(todos, expanded = false, explanation = "") {
  const list = Array.isArray(todos) ? todos : [];
  if (list.length === 0) {
    return "";
  }
  const total = list.length;
  let completed = 0;
  let activeItem = null;
  for (const item of list) {
    const status = String((item && item.status) || "pending").toLowerCase();
    if (status === "completed") {
      completed += 1;
    } else if (status === "in_progress" && !activeItem) {
      activeItem = item;
    }
  }
  const activeText = activeItem
    ? String(activeItem.activeForm || activeItem.active_form || activeItem.content || activeItem.step || "").trim()
    : "";
  const cleanExpl = String(explanation || "").trim();

  const rowsHtml = list
    .map((item) => {
      const status = String((item && item.status) || "pending").toLowerCase();
      const label = String((item && (item.content || item.step || item.text || item.title)) || "").trim();
      const iconHtml =
        status === "completed"
          ? CHECK_CIRCLE_SVG
          : status === "in_progress"
            ? SPINNER_SVG
            : PENDING_CIRCLE_SVG;
      const cls =
        status === "completed"
          ? "is-completed"
          : status === "in_progress"
            ? "is-in-progress"
            : "is-pending";
      return `
        <div class="chat-todo-item ${cls}" data-status="${escapeHtml(status)}">
          <span class="chat-todo-icon">${iconHtml}</span>
          <span class="chat-todo-text">${escapeHtml(label)}</span>
        </div>
      `;
    })
    .join("");

  return `
    <div class="chat-todo-dock${expanded ? " open" : ""}" data-testid="chat-todo-dock">
      <button
        type="button"
        class="chat-todo-header"
        data-action="toggle-todo-dock"
        data-testid="chat-todo-toggle"
        aria-expanded="${expanded ? "true" : "false"}"
        ${cleanExpl ? `title="${escapeHtml(cleanExpl)}"` : ""}
      >
        <span class="chat-todo-header-left">
          <span class="chat-todo-icon">${activeItem ? SPINNER_SVG : CHECK_CIRCLE_SVG}</span>
          <span class="chat-todo-summary">Tasks · ${completed}/${total} completed</span>
          ${activeText ? `<span class="chat-todo-active">${escapeHtml(activeText)}</span>` : ""}
        </span>
        ${CHEVRON_SVG}
      </button>
      <div class="chat-todo-list${expanded ? "" : " hidden"}" data-testid="chat-todo-list">
        ${cleanExpl ? `<div class="chat-todo-explanation">${escapeHtml(cleanExpl)}</div>` : ""}
        ${rowsHtml}
      </div>
    </div>
  `;
}
