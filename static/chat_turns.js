const READ_TOOL_NAMES = new Set(["read", "notebookread", "imageview", "read_file"]);
const SEARCH_TOOL_NAMES = new Set([
  "grep",
  "glob",
  "search",
  "websearch",
  "webfetch",
  "web_search",
  "web_fetch",
]);
const EDIT_TOOL_NAMES = new Set([
  "edit",
  "write",
  "multiedit",
  "notebookedit",
  "filechange",
  "file_change",
  "write_file",
  "apply_patch",
]);
const WRITE_TOOL_NAMES = new Set(["write", "write_file"]);
const COMMAND_TOOL_NAMES = new Set(["bash", "commandexecution", "command_execution", "shell"]);
const SUBAGENT_ACTION_VERBS = {
  wait: "Wait",
  wait_agent: "Wait",
  waitagent: "Wait",
  send: "Message agent",
  send_input: "Message agent",
  sendinput: "Message agent",
  interrupt: "Interrupt agent",
  interrupt_agent: "Interrupt agent",
  interruptagent: "Interrupt agent",
  close: "Close agent",
  close_agent: "Close agent",
  closeagent: "Close agent",
  resume: "Resume agent",
  resume_agent: "Resume agent",
  resumeagent: "Resume agent",
  list: "List agents",
  list_agents: "List agents",
  listagents: "List agents",
};

export function getToolPairingKey(meta) {
  const key = meta && (meta.tool_use_id || meta.item_id);
  return key ? String(key) : "";
}

export function isToolErrorResult(msg, pairedResult = null, { exitCode = null } = {}) {
  const meta = (msg && msg.metadata) || {};
  return Boolean(
    (pairedResult && pairedResult.metadata && pairedResult.metadata.is_error) ||
      meta.is_error ||
      (msg && msg.status === "error") ||
      (exitCode !== null && exitCode !== 0)
  );
}

export function isWriteToolName(name) {
  return WRITE_TOOL_NAMES.has(String(name || "").trim().toLowerCase());
}

export function getSubagentActionVerb(meta, input = {}) {
  const act = String((meta && meta.subagent_action) || (input && input.tool) || "")
    .trim()
    .toLowerCase();
  if (act && SUBAGENT_ACTION_VERBS[act]) {
    return SUBAGENT_ACTION_VERBS[act];
  }
  return String((meta && meta.subagent_role) || "Subagent").trim();
}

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
  if (meta.is_subagent === false) {
    return false;
  }
  const name = String(meta.tool_name || meta.name || "").trim().toLowerCase();
  if (name === "collabagenttoolcall") {
    const act = String(meta.subagent_action || (meta.input && meta.input.tool) || "")
      .trim()
      .toLowerCase();
    if (act) {
      return act === "spawn" || act === "spawnagent" || act === "spawn_agent";
    }
    return meta.is_subagent === true;
  }
  if (meta.is_subagent === true) {
    return true;
  }
  return name === "agent" || name === "task" || name === "subagentactivity";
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

function extractTurnAnchorLabel(turn) {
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

export function classifyToolCall(item, { useCommandActions = false } = {}) {
  if (!item || item.kind !== "tool_use") {
    return "otherTools";
  }
  const meta = item.metadata || {};
  const serverName = typeof meta.server === "string" ? meta.server.trim() : "";
  if (serverName) {
    return "mcp";
  }
  if (useCommandActions) {
    const rawActions = Array.isArray(meta.command_actions) ? meta.command_actions : [];
    if (rawActions.length > 0) {
      const types = rawActions
        .map((a) =>
          String(
            typeof a === "string" ? a : (a && (a.type || a.kind || a.action)) || ""
          )
            .trim()
            .toLowerCase()
        )
        .filter(Boolean);
      if (types.length > 0) {
        const allReadOrList = types.every(
          (t) => t === "read" || t === "listfiles" || t === "list_files"
        );
        if (allReadOrList) {
          return "reads";
        }
        const allSearch = types.every((t) => t === "search");
        if (allSearch) {
          return "searches";
        }
        const allReadOrSearch = types.every(
          (t) => t === "read" || t === "listfiles" || t === "list_files" || t === "search"
        );
        if (allReadOrSearch) {
          return types.includes("search") ? "searches" : "reads";
        }
      }
    }
  }
  const name = String(meta.tool_name || meta.name || "").trim().toLowerCase();
  if (!useCommandActions && name === "collabagenttoolcall") {
    return "subagent";
  }
  if (READ_TOOL_NAMES.has(name) || (!useCommandActions && name.includes("read"))) {
    return "reads";
  }
  if (
    EDIT_TOOL_NAMES.has(name) ||
    (!useCommandActions && (name.includes("edit") || name.includes("patch")))
  ) {
    return "edits";
  }
  if (COMMAND_TOOL_NAMES.has(name) || (!useCommandActions && name.includes("exec"))) {
    return "commands";
  }
  if (SEARCH_TOOL_NAMES.has(name) || (!useCommandActions && name.includes("search"))) {
    return "searches";
  }
  return "otherTools";
}

export function summarizeFoldItems(items, turnSummaries, summarizeTurnFn, { isActive = false } = {}) {
  let subagents = 0;
  let reads = 0;
  let searches = 0;
  let edits = 0;
  let commands = 0;
  let otherTools = 0;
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
      const cat = classifyToolCall(item, { useCommandActions: true });
      if (cat === "reads") {
        reads += 1;
      } else if (cat === "searches") {
        searches += 1;
      } else if (cat === "edits") {
        edits += 1;
      } else if (cat === "commands") {
        commands += 1;
      } else {
        otherTools += 1;
      }
    } else if (item.kind === "thinking") {
      thoughts += 1;
    } else if (item.kind === "plan") {
      plans += 1;
    } else if (item.role === "assistant" && item.kind === "text") {
      updates += 1;
    }
  }

  const tools = reads + searches + edits + commands + otherTools;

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
  if (reads > 0) {
    countParts.push(`read ${reads} ${reads === 1 ? "file" : "files"}`);
  }
  if (searches > 0) {
    countParts.push(`searched ${searches} ${searches === 1 ? "time" : "times"}`);
  }
  if (edits > 0) {
    countParts.push(`edited ${edits} ${edits === 1 ? "file" : "files"}`);
  }
  if (commands > 0) {
    countParts.push(`ran ${commands} ${commands === 1 ? "command" : "commands"}`);
  }
  if (otherTools > 0) {
    countParts.push(`${otherTools} ${otherTools === 1 ? "tool" : "tools"}`);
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
      const key = getToolPairingKey(msg.metadata);
      if (key) {
        resultByToolUseId.set(key, msg);
      }
    } else if (isSubagentToolMessage(msg)) {
      const key = getToolPairingKey(msg.metadata);
      if (key) {
        toolUseIds.add(key);
      }
    }
  }

  for (const msg of list) {
    if (msg && msg.kind === "tool_use") {
      const key = getToolPairingKey(msg.metadata);
      if (key) {
        const paired = resultByToolUseId.get(key);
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
      const dispatches = [];
      const notices = [];
      const errors = [];
      const summaries = [];

      for (const item of chunk.items) {
        if (item.kind === "error") {
          errors.push(item);
        } else if (item.kind === "dispatch") {
          dispatches.push(item);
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
        dispatches,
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
