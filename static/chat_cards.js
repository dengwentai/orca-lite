import { isSteeredUserMessage, isSubagentToolMessage } from "./chat_turns.js";
import { escapeHtml, renderMarkdown, renderUserPrompt } from "./markdown.js";
import { compactModelLabel } from "./ui_utils.js";

const SUBAGENT_ICON_SVG = `<svg class="tool-svg subagent-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4.5" cy="4.2" r="2"></circle><circle cx="11.5" cy="11.8" r="2"></circle><circle cx="11.5" cy="4.2" r="2"></circle><path d="M4.5 6.2v2.2c0 1.9 1.5 3.4 3.4 3.4h1.6M6.5 4.2h3"></path></svg>`;
export const CHEVRON_SVG = `<svg class="chat-chevron" viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"></path></svg>`;
export const FILE_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 2h5.2L12.5 5.3V14H4z"></path><path d="M9 2v3.5h3.5"></path></svg>`;
const EDIT_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11.2 2.5l2.3 2.3L6 12.3l-3 .7.7-3 7.5-7.5z"></path></svg>`;
const BASH_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 4.5L6.5 8 3 11.5M8.5 11.5h4.5"></path></svg>`;
const SEARCH_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><circle cx="7" cy="7" r="4.2"></circle><path d="M10.2 10.2L13.5 13.5"></path></svg>`;
const PLAN_ICON_SVG = `<svg class="tool-svg plan-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="2.2" width="10" height="11.6" rx="1.6"></rect><path d="M5.6 5.6h4.8M5.6 8.2h4.8M5.6 10.8h3"></path></svg>`;
const MCP_ICON_SVG = `<svg class="tool-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2.5v3M10 2.5v3M4.5 5.5h7v2.4a3.5 3.5 0 0 1-7 0V5.5zM8 11.4V14"></path></svg>`;
export const SPINNER_SVG = `<svg class="chat-spinner-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M13 5.2A5.5 5.5 0 1 0 13.5 8"></path></svg>`;
export const FORK_ICON_SVG = `<svg viewBox="0 0 16 16" width="11" height="11" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="4.5" cy="3.5" r="1.6"></circle><circle cx="11.5" cy="3.5" r="1.6"></circle><circle cx="8" cy="12.5" r="1.6"></circle><path d="M4.5 5.1V7a2 2 0 0 0 2 2H8v1.9M11.5 5.1V7a2 2 0 0 1-2 2H8"></path></svg>`;
const CHECK_CIRCLE_SVG = `<svg class="chat-todo-check-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="5.8"></circle><path d="M5.5 8.1l1.7 1.7 3.4-3.6"></path></svg>`;
const PENDING_CIRCLE_SVG = `<svg class="chat-todo-pending-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><circle cx="8" cy="8" r="5.5"></circle></svg>`;
const DISPATCH_ICON_SVG = `<svg class="tool-svg dispatch-svg" viewBox="0 0 16 16" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 8h9M8.3 4.5L11.8 8l-3.5 3.5"></path><path d="M13.5 3.5v9"></path></svg>`;

const DISPATCH_STATUS_LABELS = {
  running: "Running",
  needs_input: "Needs input",
  idle: "Ready",
  exited: "Exited",
};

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

function formatDispatchAgentLabel(agentType) {
  const raw = String(agentType || "").trim();
  if (!raw) {
    return "";
  }
  const lower = raw.toLowerCase();
  if (lower === "claude") {
    return "Claude";
  }
  if (lower === "codex") {
    return "Codex";
  }
  return raw;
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

const SAFE_HTTP_URL_RE = new RegExp("^https?:" + String.fromCharCode(47, 47) + "[^\\s<>\"']+$", "i");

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

function renderUnifiedDiffHtml(diffText) {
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

function buildEditPreviewDiff(input) {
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

function summarizeToolCall(msg) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const toolName = String(meta.tool_name || meta.name || "Tool");
  const lower = toolName.toLowerCase();
  const filePath = extractFilePathFromTool(toolName, input, meta);
  const serverName = typeof meta.server === "string" ? meta.server.trim() : "";

  let verb = toolName;
  let icon = FILE_ICON_SVG;
  let target = filePath || "";
  let isFileLink = Boolean(filePath);

  if (serverName) {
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
  } else if (lower === "read" || lower === "read_file" || lower.includes("read")) {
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
  } else if (lower === "collabagenttoolcall") {
    const act = String(meta.subagent_action || input.tool || "").trim().toLowerCase();
    if (act === "wait" || act === "wait_agent" || act === "waitagent") {
      verb = "Wait";
    } else if (act === "send" || act === "send_input" || act === "sendinput") {
      verb = "Message agent";
    } else if (act === "interrupt" || act === "interrupt_agent" || act === "interruptagent") {
      verb = "Interrupt agent";
    } else if (act === "close" || act === "close_agent" || act === "closeagent") {
      verb = "Close agent";
    } else if (act === "resume" || act === "resume_agent" || act === "resumeagent") {
      verb = "Resume agent";
    } else if (act === "list" || act === "list_agents" || act === "listagents") {
      verb = "List agents";
    } else {
      verb = String(meta.subagent_role || "Subagent").trim();
    }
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

export function renderSubagentBodyHtml(
  msg,
  resultByToolUseId,
  subagentChildrenByParentId,
  state,
  { depth = 0 } = {}
) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const key = meta.tool_use_id || meta.item_id;
  const keyStr = key ? String(key) : "";
  const pairedResult = keyStr && resultByToolUseId ? resultByToolUseId.get(keyStr) : null;
  const children =
    keyStr && subagentChildrenByParentId && depth < 4
      ? subagentChildrenByParentId.get(keyStr) || []
      : [];

  const promptText = String(meta.subagent_prompt || input.prompt || "").trim();
  const lastMessage = String(meta.subagent_last_message || "").trim();
  const resultText =
    (pairedResult ? String(pairedResult.content || "").trim() : String(meta.output || "").trim()) ||
    lastMessage;
  const states = Array.isArray(meta.subagent_states) ? meta.subagent_states : [];
  const hasBody = Boolean(promptText || states.length > 0 || children.length > 0 || resultText);
  if (!hasBody) {
    return "";
  }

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
        renderMessageItemHtml(child, resultByToolUseId, state, {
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
  return `<div class="chat-subagent-body" data-testid="chat-subagent-body">${sections.join("")}</div>`;
}

function renderSubagentCardHtml(
  msg,
  resultByToolUseId,
  subagentChildrenByParentId,
  state,
  { depth = 0 } = {}
) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const key = meta.tool_use_id || meta.item_id;
  const keyStr = key ? String(key) : "";
  const pairedResult = keyStr && resultByToolUseId ? resultByToolUseId.get(keyStr) : null;
  const children =
    keyStr && subagentChildrenByParentId && depth < 4
      ? subagentChildrenByParentId.get(keyStr) || []
      : [];
  const isOpen = state && typeof state.isExpanded === "function" ? state.isExpanded(msg.id, false) : false;
  if (!isOpen && state && typeof state.onHiddenMessage === "function") {
    for (const child of children) {
      state.onHiddenMessage(child, subagentChildrenByParentId, depth + 1);
    }
  }

  const rawRole = String(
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
    rawRole && rawTitle.toLowerCase().startsWith(`${rawRole.toLowerCase()}:`)
      ? rawTitle.slice(rawRole.length + 1).trim() || rawTitle
      : rawTitle;
  const roleMatchesTitle = rawRole && rawRole.toLowerCase() === cleanTitle.toLowerCase();
  const badgeLabel = roleMatchesTitle ? "Subagent" : rawRole || "Subagent";
  const displayTitle =
    roleMatchesTitle && cleanTitle.toLowerCase() === "subagent" ? "Subagent task" : cleanTitle;
  const subagentAction = String(meta.subagent_action || (input && input.tool) || "spawn").trim();
  const modelLabel = compactModelLabel(meta.subagent_model || input.model || "");
  const effortLabel = String(
    meta.subagent_effort || input.reasoning_effort || input.reasoningEffort || ""
  ).trim();
  const promptText = String(meta.subagent_prompt || input.prompt || "").trim();
  const lastMessage = String(meta.subagent_last_message || "").trim();
  const resultText =
    (pairedResult ? String(pairedResult.content || "").trim() : String(meta.output || "").trim()) ||
    lastMessage;
  const states = Array.isArray(meta.subagent_states) ? meta.subagent_states : [];
  const activity = String(meta.subagent_activity || "").trim();
  const currentOp = String(meta.subagent_current_op || "").trim();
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
  const bodyHtml =
    isOpen && hasBody
      ? renderSubagentBodyHtml(msg, resultByToolUseId, subagentChildrenByParentId, state, { depth })
      : "";
  const liveOpHtml =
    isRunning && currentOp
      ? `<div class="chat-subagent-live-op" data-testid="chat-subagent-live-op" title="${escapeHtml(currentOp)}">${escapeHtml(currentOp)}</div>`
      : "";
  const previewText = !isRunning && lastMessage ? lastMessage.replace(/\s+/g, " ").trim().slice(0, 180) : "";
  const previewHtml = previewText
    ? `<div class="chat-subagent-preview" data-testid="chat-subagent-preview" title="${escapeHtml(previewText)}">${escapeHtml(previewText)}</div>`
    : "";

  return `
    <div
      class="chat-subagent-card${isOpen ? " open" : ""}${isRunning ? " is-running" : ""}${isErrorResult ? " tool-error" : ""}"
      data-msg-id="${escapeHtml(msg.id)}"
      data-subagent-depth="${depth}"
      data-subagent-action="${escapeHtml(subagentAction)}"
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
          <span class="chat-subagent-badge">${escapeHtml(badgeLabel)}</span>
          <span class="chat-subagent-title" title="${escapeHtml(displayTitle)}">${escapeHtml(displayTitle)}</span>
          ${modelLabel ? `<span class="chat-subagent-model">${escapeHtml(modelLabel)}</span>` : ""}
          ${effortLabel ? `<span class="chat-subagent-effort-pill" data-testid="chat-subagent-effort">${escapeHtml(effortLabel)}</span>` : ""}
        </span>
        <span class="chat-subagent-right">
          ${isRunning ? SPINNER_SVG : ""}
          <span class="chat-subagent-status${isRunning ? " is-running" : ""}${isErrorResult ? " is-error" : ""}">${escapeHtml(statusText)}</span>
          ${hasBody ? CHEVRON_SVG : ""}
        </span>
      </button>
      ${liveOpHtml}
      ${previewHtml}
      ${bodyHtml}
    </div>
  `;
}

function renderSubagentGroupHtml(
  items,
  groupId,
  resultByToolUseId,
  state = {},
  { subagentChildrenByParentId = null, depth = 0 } = {}
) {
  const list = Array.isArray(items) ? items : [];
  const total = list.length;
  let runningCount = 0;
  let errorCount = 0;

  for (const item of list) {
    if (!item) {
      continue;
    }
    const meta = item.metadata || {};
    const key = meta.tool_use_id || meta.item_id;
    const pairedResult = key && resultByToolUseId ? resultByToolUseId.get(String(key)) : null;
    if (item.status === "running") {
      runningCount += 1;
    }
    const isErr = Boolean(
      (pairedResult && pairedResult.metadata && pairedResult.metadata.is_error) ||
        meta.is_error ||
        item.status === "error"
    );
    if (isErr) {
      errorCount += 1;
    }
  }

  const doneCount = total - runningCount;
  const defaultOpen = runningCount > 0;
  const isOpen =
    state && typeof state.isExpanded === "function"
      ? state.isExpanded(groupId, defaultOpen)
      : defaultOpen;
  const label =
    runningCount > 0
      ? `Kicked off ${total} subagents · ${runningCount} running${doneCount ? ` · ${doneCount} done` : ""}`
      : `Ran ${total} subagents · ${errorCount ? `${errorCount} ${errorCount === 1 ? "error" : "errors"}` : "Completed"}`;
  const cardsHtml = list
    .map((item) =>
      renderMessageItemHtml(item, resultByToolUseId, state, {
        isIntermediate: true,
        subagentChildrenByParentId,
        depth,
      })
    )
    .join("");

  return `
    <div
      class="chat-subagent-group${isOpen ? " open" : ""}${runningCount > 0 ? " is-running" : ""}${errorCount > 0 ? " has-error" : ""}"
      data-group-id="${escapeHtml(groupId)}"
      data-testid="chat-subagent-group"
    >
      <button
        type="button"
        class="chat-subagent-group-header"
        data-action="toggle-collapse"
        data-collapse-id="${escapeHtml(groupId)}"
        data-default-open="${defaultOpen ? "1" : "0"}"
        data-testid="chat-subagent-group-toggle"
        aria-expanded="${isOpen ? "true" : "false"}"
      >
        <span class="chat-subagent-group-main">
          ${SUBAGENT_ICON_SVG}
          <span class="chat-subagent-group-label">${escapeHtml(label)}</span>
        </span>
        <span class="chat-subagent-group-right">
          ${runningCount > 0 ? SPINNER_SVG : ""}
          ${CHEVRON_SVG}
        </span>
      </button>
      <div class="chat-subagent-group-body${isOpen ? "" : " hidden"}" data-testid="chat-subagent-group-body">
        ${cardsHtml}
      </div>
    </div>
  `;
}

export function renderGroupedIntermediateItemsHtml(
  items,
  resultByToolUseId,
  state = {},
  { subagentChildrenByParentId = null, groupPrefix = "" } = {}
) {
  const list = Array.isArray(items) ? items : [];
  const htmlParts = [];
  let idx = 0;

  while (idx < list.length) {
    const item = list[idx];
    if (isSubagentToolMessage(item)) {
      const run = [item];
      let nextIdx = idx + 1;
      while (nextIdx < list.length && isSubagentToolMessage(list[nextIdx])) {
        run.push(list[nextIdx]);
        nextIdx += 1;
      }
      if (run.length === 1) {
        htmlParts.push(
          renderMessageItemHtml(run[0], resultByToolUseId, state, {
            isIntermediate: true,
            subagentChildrenByParentId,
          })
        );
      } else {
        const groupId = `${groupPrefix ? `${groupPrefix}:` : ""}subagent-group:${run[0].id}`;
        htmlParts.push(
          renderSubagentGroupHtml(run, groupId, resultByToolUseId, state, {
            subagentChildrenByParentId,
          })
        );
      }
      idx = nextIdx;
    } else {
      htmlParts.push(
        renderMessageItemHtml(item, resultByToolUseId, state, {
          isIntermediate: true,
          subagentChildrenByParentId,
        })
      );
      idx += 1;
    }
  }

  return htmlParts.join("");
}

export function renderMessageItemHtml(
  msg,
  resultByToolUseId,
  state = {},
  { isIntermediate = false, subagentChildrenByParentId = null, depth = 0 } = {}
) {
  const isExpanded =
    state && typeof state.isExpanded === "function" ? state.isExpanded : () => false;

  if (msg.role === "user" && msg.kind === "text") {
    return renderUserMessageHtml(msg, state.userCtx || {});
  }

  if (isSubagentToolMessage(msg) && depth < 4) {
    return renderSubagentCardHtml(msg, resultByToolUseId, subagentChildrenByParentId, state, { depth });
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
    const agentLabel = formatDispatchAgentLabel(meta.agent_type);
    const title = String(meta.title || msg.content || "").trim();
    const targetSuffix = worktreeName || branch;
    const targetPath =
      repoName && targetSuffix ? `${repoName} / ${targetSuffix}` : repoName || targetSuffix;
    const childSession =
      childSessionId && state && typeof state.getSessionById === "function"
        ? state.getSessionById(childSessionId)
        : null;
    const statusMeta = childSession ? getDispatchStatusMeta(childSession.status) : null;
    const statusHtml = statusMeta
      ? `<span class="chat-dispatch-status status-${escapeHtml(statusMeta.status)}" data-role="dispatch-status" data-testid="dispatch-status-pill">${escapeHtml(statusMeta.label)}</span>`
      : "";
    return `
      <div
        class="chat-dispatch-card"
        data-msg-id="${escapeHtml(msg.id)}"
        data-child-session-id="${escapeHtml(childSessionId)}"
        data-testid="chat-dispatch-card"
      >
        <div class="chat-dispatch-main">
          ${DISPATCH_ICON_SVG}
          <span class="chat-dispatch-label">Dispatched</span>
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
    const key = meta.tool_use_id || meta.item_id;
    const pairedResult = key && resultByToolUseId ? resultByToolUseId.get(String(key)) : null;
    const isOpen = isExpanded(msg.id, false);
    const targetHtml = summary.isFileLink
      ? `<button type="button" class="chat-tool-file-btn" data-action="open-file" data-path="${escapeHtml(summary.filePath)}">${escapeHtml(summary.target)}</button>`
      : `<span class="chat-tool-target">${escapeHtml(summary.target)}</span>`;
    const statsHtml =
      summary.additions > 0 || summary.deletions > 0
        ? `<span class="chat-tool-stats">${summary.additions > 0 ? `<span class="stat-add">+${summary.additions}</span>` : ""}${summary.deletions > 0 ? `<span class="stat-del">-${summary.deletions}</span>` : ""}</span>`
        : "";
    const exitBadgeHtml =
      summary.exitCode !== null
        ? `<span class="chat-exit-badge ${summary.exitCode === 0 ? "is-ok" : "is-err"}" data-testid="chat-exit-badge">exit ${summary.exitCode}</span>`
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
    const isErrorResult = Boolean(
      (pairedResult && pairedResult.metadata && pairedResult.metadata.is_error) ||
        meta.is_error ||
        msg.status === "error" ||
        (summary.exitCode !== null && summary.exitCode !== 0)
    );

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
    return `
      <div class="chat-msg chat-msg-assistant${isIntermediate ? " is-intermediate" : ""}" data-msg-id="${escapeHtml(msg.id)}" data-testid="chat-msg-assistant">
        <div class="md-prose" data-role="prose">${renderMarkdown(msg.content || "")}</div>
      </div>
    `;
  }

  return "";
}

function renderApprovalCardHtml(ap, { busy = false, feedbackText = "" } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const input = ap.input && typeof ap.input === "object" ? ap.input : {};
  const diffSource =
    (typeof ap.diff === "string" && ap.diff.trim() ? ap.diff : "") ||
    (typeof input.diff === "string" && input.diff.trim() ? input.diff : "") ||
    buildEditPreviewDiff(input);
  const cmdSource =
    (typeof ap.command === "string" && ap.command.trim() ? ap.command.trim() : "") ||
    (typeof input.command === "string" && input.command.trim() ? input.command.trim() : "");

  let previewHtml = "";
  if (diffSource) {
    previewHtml = renderUnifiedDiffHtml(diffSource);
  } else if (cmdSource) {
    previewHtml = `<pre class="chat-approval-preview chat-approval-cmd">$ ${escapeHtml(cmdSource)}</pre>`;
  } else {
    const detailPreview = safeJsonPretty(ap.input);
    if (detailPreview) {
      previewHtml = `<pre class="chat-approval-preview">${escapeHtml(detailPreview)}</pre>`;
    }
  }

  const allowSessionBtnHtml =
    ap.allow_session_supported !== false
      ? `<button
          type="button"
          class="btn btn-secondary btn-xs"
          data-action="resolve-approval"
          data-request-id="${escapeHtml(reqId)}"
          data-decision="allow_session"
          data-testid="approval-allow-session-btn"
          ${disabledAttr}
        >Allow for session</button>`
      : "";

  return `
    <div class="chat-approval-card" data-request-id="${escapeHtml(reqId)}" data-testid="approval-card-${escapeHtml(reqId)}">
      <div class="chat-approval-top">
        <div class="chat-approval-title-row">
          <span class="status-dot status-needs_input"></span>
          <span class="chat-approval-badge">Needs You</span>
          <strong class="chat-approval-title">${escapeHtml(ap.title || ap.tool_name || "Approval Required")}</strong>
        </div>
        ${ap.tool_name ? `<span class="chat-approval-tool">${escapeHtml(ap.tool_name)}</span>` : ""}
      </div>
      ${ap.summary ? `<div class="chat-approval-summary">${escapeHtml(ap.summary)}</div>` : ""}
      ${previewHtml}
      <input
        type="text"
        class="chat-approval-feedback-input"
        data-role="deny-feedback"
        data-request-id="${escapeHtml(reqId)}"
        value="${escapeHtml(feedbackText)}"
        placeholder="Optional reason or instruction if denying..."
        ${disabledAttr}
      />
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
        ${allowSessionBtnHtml}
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

function getQuestionKey(q, idx) {
  if (q && typeof q.id === "string" && q.id.trim()) {
    return q.id.trim();
  }
  if (q && typeof q.question === "string" && q.question.trim()) {
    return q.question.trim();
  }
  return String(idx);
}

function getQuestionsFromApproval(ap) {
  if (ap && Array.isArray(ap.questions)) {
    return ap.questions;
  }
  if (ap && ap.input && Array.isArray(ap.input.questions)) {
    return ap.input.questions;
  }
  return [];
}

export function buildQuestionAnswers(ap, draft = {}) {
  const questions = getQuestionsFromApproval(ap);
  const safeDraft = draft && typeof draft === "object" ? draft : {};
  const answers = {};
  let hasAnyAnswer = questions.length === 0;

  for (let idx = 0; idx < questions.length; idx += 1) {
    const q = questions[idx];
    const qKey = getQuestionKey(q, idx);
    const entry = safeDraft[qKey] || { selected: [], otherSelected: false, otherText: "" };
    const multi = Boolean(q.multi_select ?? q.multiSelect);
    const options = Array.isArray(q.options) ? q.options : [];
    const otherText = String(entry.otherText || "").trim();
    let value = "";
    if (multi) {
      const chosen = Array.isArray(entry.selected) ? [...entry.selected] : [];
      if (entry.otherSelected && otherText) {
        chosen.push(otherText);
      }
      answers[qKey] = chosen;
      if (chosen.length > 0) {
        hasAnyAnswer = true;
      }
      continue;
    } else if (options.length === 0 || entry.otherSelected) {
      value = otherText;
    } else {
      value = (entry.selected && entry.selected[0]) || "";
    }
    answers[qKey] = value;
    if (value) {
      hasAnyAnswer = true;
    }
  }

  return { answers, hasAnyAnswer };
}

function renderQuestionCardHtml(ap, draftState = {}, { busy = false } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const questions = getQuestionsFromApproval(ap);
  const draft = draftState && typeof draftState === "object" ? draftState : {};

  const questionsHtml = questions
    .map((q, qIdx) => {
      const qKey = getQuestionKey(q, qIdx);
      const entry = draft[qKey] || { selected: [], otherSelected: false, otherText: "" };
      const selectedSet = new Set(Array.isArray(entry.selected) ? entry.selected : []);
      const multiSelect = Boolean(q.multi_select ?? q.multiSelect);
      const inputType = multiSelect ? "checkbox" : "radio";
      const options = Array.isArray(q.options) ? q.options : [];
      const allowOther = options.length === 0 || (q.allow_other !== false && q.isOther !== false);
      const isSecret = Boolean(q.is_secret ?? q.isSecret);
      const header = String(q.header || "").trim();
      const prompt = String(q.question || q.prompt || q.title || "").trim();
      const groupName = `chat-q-${reqId}-${qIdx}`;

      const optionsHtml = options
        .map((opt, optIdx) => {
          const optLabel = String(typeof opt === "string" ? opt : opt.label || opt.value || "").trim();
          const optDesc = typeof opt === "object" && opt ? String(opt.description || "").trim() : "";
          const checked = selectedSet.has(optLabel);
          return `
            <label class="chat-question-option${checked ? " is-selected" : ""}">
              <input
                type="${inputType}"
                name="${escapeHtml(groupName)}"
                value="${escapeHtml(optLabel)}"
                data-action="question-option"
                data-request-id="${escapeHtml(reqId)}"
                data-question-key="${escapeHtml(qKey)}"
                data-multi="${multiSelect ? "1" : "0"}"
                data-option-index="${optIdx}"
                ${checked ? "checked" : ""}
                ${disabledAttr}
              />
              <span class="chat-question-option-body">
                <span class="chat-question-option-label">${escapeHtml(optLabel)}</span>
                ${optDesc ? `<span class="chat-question-option-desc">${escapeHtml(optDesc)}</span>` : ""}
              </span>
            </label>
          `;
        })
        .join("");

      let otherHtml = "";
      if (allowOther && options.length > 0) {
        const otherChecked = Boolean(entry.otherSelected);
        otherHtml = `
          <div class="chat-question-other-row">
            <label class="chat-question-option${otherChecked ? " is-selected" : ""}">
              <input
                type="${inputType}"
                name="${escapeHtml(groupName)}"
                value="__other__"
                data-action="question-option"
                data-request-id="${escapeHtml(reqId)}"
                data-question-key="${escapeHtml(qKey)}"
                data-multi="${multiSelect ? "1" : "0"}"
                data-is-other="1"
                ${otherChecked ? "checked" : ""}
                ${disabledAttr}
              />
              <span class="chat-question-option-body">
                <span class="chat-question-option-label">Other</span>
              </span>
            </label>
            <input
              type="${isSecret ? "password" : "text"}"
              class="chat-question-other-input"
              data-action="question-other-input"
              data-request-id="${escapeHtml(reqId)}"
              data-question-key="${escapeHtml(qKey)}"
              data-multi="${multiSelect ? "1" : "0"}"
              value="${escapeHtml(entry.otherText || "")}"
              placeholder="Type a custom answer..."
              ${disabledAttr}
            />
          </div>
        `;
      } else if (options.length === 0) {
        otherHtml = `
          <input
            type="${isSecret ? "password" : "text"}"
            class="chat-question-other-input"
            data-action="question-other-input"
            data-request-id="${escapeHtml(reqId)}"
            data-question-key="${escapeHtml(qKey)}"
            data-multi="0"
            value="${escapeHtml(entry.otherText || "")}"
            placeholder="Type your answer..."
            ${disabledAttr}
          />
        `;
      }

      return `
        <div class="chat-question-block" data-question-key="${escapeHtml(qKey)}">
          ${header ? `<div class="chat-question-header">${escapeHtml(header)}</div>` : ""}
          ${prompt ? `<div class="chat-question-prompt">${escapeHtml(prompt)}</div>` : ""}
          ${options.length > 0 ? `<div class="chat-question-options">${optionsHtml}</div>` : ""}
          ${otherHtml}
        </div>
      `;
    })
    .join("");

  return `
    <div
      class="chat-approval-card chat-question-card"
      data-request-id="${escapeHtml(reqId)}"
      data-testid="chat-question-card"
    >
      <div class="chat-approval-top">
        <div class="chat-approval-title-row">
          <span class="status-dot status-needs_input"></span>
          <span class="chat-approval-badge">Question</span>
          <strong class="chat-approval-title">${escapeHtml(ap.title || "Input Needed")}</strong>
        </div>
      </div>
      ${ap.summary ? `<div class="chat-approval-summary">${escapeHtml(ap.summary)}</div>` : ""}
      <div class="chat-question-list">${questionsHtml}</div>
      <div class="chat-approval-actions">
        <button
          type="button"
          class="btn btn-primary btn-xs"
          data-action="submit-question"
          data-request-id="${escapeHtml(reqId)}"
          data-testid="question-submit-btn"
          ${disabledAttr}
        >Submit</button>
        <button
          type="button"
          class="btn btn-ghost btn-xs chat-deny-btn"
          data-action="deny-approval"
          data-request-id="${escapeHtml(reqId)}"
          data-testid="question-cancel-btn"
          ${disabledAttr}
        >Cancel</button>
      </div>
    </div>
  `;
}

function renderPlanApprovalCardHtml(ap, { busy = false, feedbackText = "" } = {}) {
  const reqId = ap.request_id;
  const disabledAttr = busy ? " disabled" : "";
  const input = ap.input && typeof ap.input === "object" ? ap.input : {};
  const planText = String(ap.plan_text || input.plan || input.plan_text || ap.summary || "").trim();

  return `
    <div
      class="chat-approval-card chat-plan-approval-card"
      data-request-id="${escapeHtml(reqId)}"
      data-testid="chat-plan-approval-card"
    >
      <div class="chat-approval-top">
        <div class="chat-approval-title-row">
          <span class="status-dot status-needs_input"></span>
          <span class="chat-approval-badge">Plan Approval</span>
          <strong class="chat-approval-title">${escapeHtml(ap.title || "Approve Execution Plan")}</strong>
        </div>
      </div>
      ${
        planText
          ? `<div class="chat-plan-preview md-prose" data-testid="chat-plan-preview">${renderMarkdown(planText)}</div>`
          : ""
      }
      <input
        type="text"
        class="chat-approval-feedback-input"
        data-role="deny-feedback"
        data-request-id="${escapeHtml(reqId)}"
        data-testid="plan-feedback-input"
        value="${escapeHtml(feedbackText)}"
        placeholder="Optional feedback when requesting changes..."
        ${disabledAttr}
      />
      <div class="chat-approval-actions">
        <button
          type="button"
          class="btn btn-primary btn-xs"
          data-action="resolve-approval"
          data-request-id="${escapeHtml(reqId)}"
          data-decision="allow"
          data-testid="plan-approve-btn"
          ${disabledAttr}
        >Approve &amp; Execute</button>
        <button
          type="button"
          class="btn btn-ghost btn-xs chat-deny-btn"
          data-action="resolve-approval"
          data-request-id="${escapeHtml(reqId)}"
          data-decision="deny"
          data-testid="plan-deny-btn"
          ${disabledAttr}
        >Request Changes</button>
      </div>
    </div>
  `;
}

export function renderPendingCardHtml(ap, { busy = false, questionDraft = null, feedbackText = "" } = {}) {
  if (!ap) {
    return "";
  }
  if (ap.kind === "question") {
    return renderQuestionCardHtml(ap, questionDraft || {}, { busy });
  }
  if (ap.kind === "plan") {
    return renderPlanApprovalCardHtml(ap, { busy, feedbackText });
  }
  return renderApprovalCardHtml(ap, { busy, feedbackText });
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
