export function isSteeredUserMessage(msg) {
  return Boolean(
    msg &&
      msg.role === "user" &&
      msg.kind === "text" &&
      msg.metadata &&
      msg.metadata.steered
  );
}

export function isSubagentToolMessage(msg) {
  if (!msg || msg.kind !== "tool_use") {
    return false;
  }
  const meta = msg.metadata || {};
  if (meta.is_subagent) {
    return true;
  }
  const name = String(meta.tool_name || meta.name || "").trim().toLowerCase();
  return name === "agent" || name === "task" || name === "collabagenttoolcall";
}

function isEmptyStreamMessage(msg) {
  if (!msg) {
    return true;
  }
  if (msg.kind === "thinking" || msg.kind === "plan") {
    return !String(msg.content || "").trim();
  }
  if (msg.role === "assistant" && msg.kind === "text") {
    return !String(msg.content || "").trim();
  }
  return false;
}

export function extractTurnAnchorLabel(turn) {
  const index = turn && Number.isFinite(turn.index) ? turn.index : 1;
  const userMsg = turn ? turn.userMessage : null;
  if (userMsg) {
    const clean = String(userMsg.content || "")
      .replace(/\s+/g, " ")
      .trim();
    if (clean) {
      return clean.length > 54 ? `${clean.slice(0, 53)}…` : clean;
    }
    const attachments =
      userMsg.metadata && Array.isArray(userMsg.metadata.attachments)
        ? userMsg.metadata.attachments
        : [];
    if (attachments.length === 1) {
      const name = String(attachments[0].filename || "image").trim();
      const label = `[Image] ${name}`;
      return label.length > 54 ? `${label.slice(0, 53)}…` : label;
    }
    if (attachments.length > 1) {
      return `[${attachments.length} images]`;
    }
  }
  return `Turn ${index}`;
}

export function summarizeFoldItems(items, turnSummaries, summarizeTurnFn, { isActive = false } = {}) {
  let subagents = 0;
  let tools = 0;
  let thoughts = 0;
  let updates = 0;
  let plans = 0;

  for (const item of items || []) {
    if (!item) {
      continue;
    }
    if (isSubagentToolMessage(item)) {
      subagents += 1;
    } else if (item.kind === "tool_use" || item.kind === "tool_result") {
      tools += 1;
    } else if (item.kind === "thinking") {
      thoughts += 1;
    } else if (item.kind === "plan") {
      plans += 1;
    } else if (item.role === "assistant" && item.kind === "text") {
      updates += 1;
    }
  }

  let primaryLabel = "";
  const details = [];
  if (Array.isArray(turnSummaries) && turnSummaries.length > 0 && typeof summarizeTurnFn === "function") {
    const lastSummary = turnSummaries[turnSummaries.length - 1];
    const parsed = summarizeTurnFn(lastSummary);
    if (parsed && parsed.label) {
      primaryLabel = parsed.label;
    }
    for (const ts of turnSummaries) {
      const info = summarizeTurnFn(ts);
      if (info && Array.isArray(info.details)) {
        for (const d of info.details) {
          if (d && !details.includes(d)) {
            details.push(d);
          }
        }
      }
    }
  }

  const countParts = [];
  if (subagents > 0) {
    countParts.push(`${subagents} ${subagents === 1 ? "subagent" : "subagents"}`);
  }
  if (tools > 0) {
    countParts.push(`${tools} ${tools === 1 ? "tool" : "tools"}`);
  }
  if (thoughts > 0) {
    countParts.push(`${thoughts} ${thoughts === 1 ? "thought" : "thoughts"}`);
  }
  if (plans > 0) {
    countParts.push(`${plans} ${plans === 1 ? "plan" : "plans"}`);
  }
  if (updates > 0) {
    countParts.push(`${updates} ${updates === 1 ? "update" : "updates"}`);
  }

  const labelParts = [];
  if (primaryLabel) {
    labelParts.push(primaryLabel);
  } else if (isActive) {
    labelParts.push("Working");
  }
  if (countParts.length > 0) {
    labelParts.push(...countParts);
  }
  if (labelParts.length === 0) {
    const total = Array.isArray(items) ? items.length : 0;
    labelParts.push(`${total} ${total === 1 ? "step" : "steps"}`);
  }

  return {
    label: labelParts.join(" · "),
    totalSteps: (items || []).length,
    subagents,
    tools,
    thoughts,
    plans,
    updates,
    details,
  };
}

export function groupMessagesIntoTurns(messages, { isActiveSession = false } = {}) {
  const list = Array.isArray(messages) ? messages : [];
  const resultByToolUseId = new Map();
  const pairedResultIds = new Set();
  const toolUseIds = new Set();
  const subagentChildrenByParentId = new Map();
  const nestedChildIds = new Set();

  for (const msg of list) {
    if (!msg) {
      continue;
    }
    if (msg.kind === "tool_result") {
      const key = msg.metadata && (msg.metadata.tool_use_id || msg.metadata.item_id);
      if (key) {
        resultByToolUseId.set(String(key), msg);
      }
    } else if (isSubagentToolMessage(msg)) {
      const key = msg.metadata && (msg.metadata.tool_use_id || msg.metadata.item_id);
      if (key) {
        toolUseIds.add(String(key));
      }
    }
  }

  for (const msg of list) {
    if (msg && msg.kind === "tool_use") {
      const key = msg.metadata && (msg.metadata.tool_use_id || msg.metadata.item_id);
      if (key) {
        const paired = resultByToolUseId.get(String(key));
        if (paired) {
          pairedResultIds.add(paired.id);
        }
      }
    }
  }

  for (const msg of list) {
    if (!msg) {
      continue;
    }
    if (msg.kind === "tool_result" && pairedResultIds.has(msg.id)) {
      continue;
    }
    const parentKey =
      msg.metadata && typeof msg.metadata.parent_tool_use_id === "string"
        ? msg.metadata.parent_tool_use_id.trim()
        : "";
    if (!parentKey || !toolUseIds.has(parentKey)) {
      continue;
    }
    if (isEmptyStreamMessage(msg)) {
      nestedChildIds.add(msg.id);
      continue;
    }
    let bucket = subagentChildrenByParentId.get(parentKey);
    if (!bucket) {
      bucket = [];
      subagentChildrenByParentId.set(parentKey, bucket);
    }
    bucket.push(msg);
    nestedChildIds.add(msg.id);
  }

  const rawTurns = [];
  for (const msg of list) {
    if (!msg) {
      continue;
    }
    if (nestedChildIds.has(msg.id)) {
      continue;
    }
    if (msg.kind === "tool_result" && pairedResultIds.has(msg.id)) {
      continue;
    }
    if (isEmptyStreamMessage(msg)) {
      continue;
    }

    const hasParentSubagent = Boolean(
      msg.metadata && typeof msg.metadata.parent_tool_use_id === "string" && msg.metadata.parent_tool_use_id.trim()
    );
    if (msg.role === "user" && msg.kind === "text" && !isSteeredUserMessage(msg) && !hasParentSubagent) {
      rawTurns.push({
        id: String(msg.id),
        index: rawTurns.length + 1,
        userMessage: msg,
        rawItems: [],
      });
      continue;
    }

    if (rawTurns.length === 0) {
      rawTurns.push({
        id: String(msg.id),
        index: 1,
        userMessage: null,
        rawItems: [],
      });
    }
    rawTurns[rawTurns.length - 1].rawItems.push(msg);
  }

  const turns = rawTurns.map((turn, turnIdx) => {
    const isLastTurn = turnIdx === rawTurns.length - 1;
    const isActiveTurn = Boolean(isLastTurn && isActiveSession);

    const chunks = [{ steeredUser: null, items: [] }];
    for (const item of turn.rawItems) {
      if (isSteeredUserMessage(item)) {
        chunks.push({ steeredUser: item, items: [] });
      } else {
        chunks[chunks.length - 1].items.push(item);
      }
    }

    const segments = [];
    const allTurnSummaries = [];

    for (let subIdx = 0; subIdx < chunks.length; subIdx += 1) {
      const chunk = chunks[subIdx];
      const isFinalSub = subIdx === chunks.length - 1;
      const workItems = [];
      const notices = [];
      const errors = [];
      const summaries = [];

      for (const item of chunk.items) {
        if (item.kind === "error") {
          errors.push(item);
        } else if (item.kind === "notice") {
          notices.push(item);
        } else if (item.kind === "turn_summary") {
          summaries.push(item);
          allTurnSummaries.push(item);
        } else {
          workItems.push(item);
        }
      }

      let intermediateItems = [];
      let finalMessages = [];

      if (!isFinalSub) {
        intermediateItems = workItems;
      } else {
        let lastActivityIdx = -1;
        for (let i = 0; i < workItems.length; i += 1) {
          const w = workItems[i];
          const isSubagentChild = Boolean(
            w.metadata && typeof w.metadata.parent_tool_use_id === "string" && w.metadata.parent_tool_use_id.trim()
          );
          const isVisibleOutput =
            !isSubagentChild && ((w.role === "assistant" && w.kind === "text") || w.kind === "plan");
          if (!isVisibleOutput) {
            lastActivityIdx = i;
          }
        }
        if (lastActivityIdx === -1) {
          finalMessages = workItems;
        } else {
          intermediateItems = workItems.slice(0, lastActivityIdx + 1);
          finalMessages = workItems.slice(lastActivityIdx + 1);
        }
      }

      segments.push({
        foldId: `${turn.id}:steps:${subIdx}`,
        steeredUser: chunk.steeredUser,
        intermediateItems,
        finalMessages,
        notices,
        errors,
        turnSummaries: [],
        standaloneSummaries: summaries,
      });
    }

    let lastFoldSegment = null;
    for (let i = segments.length - 1; i >= 0; i -= 1) {
      if (segments[i].intermediateItems.length > 0) {
        lastFoldSegment = segments[i];
        break;
      }
    }
    if (lastFoldSegment && allTurnSummaries.length > 0) {
      for (const seg of segments) {
        seg.standaloneSummaries = [];
      }
      lastFoldSegment.turnSummaries = allTurnSummaries;
    }

    const foldableIds = segments
      .filter((seg) => seg.intermediateItems.length > 0)
      .map((seg) => seg.foldId);
    const totalIntermediateSteps = segments.reduce(
      (sum, seg) => sum + seg.intermediateItems.length,
      0
    );

    return {
      id: turn.id,
      index: turn.index,
      userMessage: turn.userMessage,
      isActiveTurn,
      segments,
      foldableIds,
      totalIntermediateSteps,
      anchorLabel: extractTurnAnchorLabel(turn),
    };
  });

  return { turns, resultByToolUseId, subagentChildrenByParentId };
}
