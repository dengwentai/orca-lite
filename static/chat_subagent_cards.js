import { renderMessageItemHtml } from "./chat_cards.js";
import { getToolPairingKey, isSubagentToolMessage, isToolErrorResult } from "./chat_turns.js";
import { CHEVRON_SVG, SPINNER_SVG, renderIcon } from "./icons.js";
import { escapeHtml, renderMarkdown } from "./markdown.js";
import { compactModelLabel } from "./ui_utils.js";

const SUBAGENT_ICON_SVG = renderIcon("icon-subagent", { size: 13, cls: "tool-svg subagent-svg" });

function renderNestedItemHtml(
  msg,
  resultByToolUseId,
  state = {},
  { isIntermediate = true, subagentChildrenByParentId = null, depth = 0 } = {}
) {
  if (isSubagentToolMessage(msg) && depth < 4) {
    return renderSubagentCardHtml(msg, resultByToolUseId, subagentChildrenByParentId, state, { depth });
  }
  return renderMessageItemHtml(msg, resultByToolUseId, state, { isIntermediate });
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
  const keyStr = getToolPairingKey(meta);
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
        renderNestedItemHtml(child, resultByToolUseId, state, {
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

export function renderSubagentCardHtml(
  msg,
  resultByToolUseId,
  subagentChildrenByParentId,
  state,
  { depth = 0 } = {}
) {
  const meta = msg.metadata || {};
  const input = meta.input && typeof meta.input === "object" ? meta.input : {};
  const keyStr = getToolPairingKey(meta);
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
  const isErrorResult = isToolErrorResult(msg, pairedResult);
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

export function renderSubagentGroupHtml(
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
    const keyStr = getToolPairingKey(item.metadata);
    const pairedResult = keyStr && resultByToolUseId ? resultByToolUseId.get(keyStr) : null;
    if (item.status === "running") {
      runningCount += 1;
    }
    if (isToolErrorResult(item, pairedResult)) {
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
      renderNestedItemHtml(item, resultByToolUseId, state, {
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
          renderNestedItemHtml(run[0], resultByToolUseId, state, {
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
        renderNestedItemHtml(item, resultByToolUseId, state, {
          isIntermediate: true,
          subagentChildrenByParentId,
        })
      );
      idx += 1;
    }
  }

  return htmlParts.join("");
}
