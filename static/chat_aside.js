import { api } from "./api.js";
import { summarizeToolCall } from "./chat_cards.js";
import { CHEVRON_SVG, SPINNER_SVG } from "./icons.js";
import { escapeHtml, renderMarkdown, renderUserPrompt } from "./markdown.js";

const DRAFT_SUBMIT_KEY = "__draft__";

const esc = (val) =>
  typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(String(val))
    : String(val).replace(/["\\]/g, "\\$&");

const isSettledMsgStatus = (status) => status === "done" || status === "error";
const isActiveMsgStatus = (status) => status === "streaming" || status === "running";
const nodeToElement = (node) => (!node ? null : node.nodeType === 1 ? node : node.parentElement || null);

const cloneMessage = (msg) =>
  msg && typeof msg === "object"
    ? { ...msg, metadata: msg.metadata && typeof msg.metadata === "object" ? { ...msg.metadata } : {} }
    : null;

const cloneAside = (aside) =>
  aside && typeof aside === "object"
    ? { ...aside, messages: Array.isArray(aside.messages) ? aside.messages.map(cloneMessage).filter(Boolean) : [] }
    : null;

function truncateInline(text, maxLen) {
  const clean = String(text || "").replace(/\s+/g, " ").trim();
  return !clean ? "" : clean.length > maxLen ? `${clean.slice(0, maxLen - 1)}…` : clean;
}

function derivePreviewSnippet(aside) {
  const rawQuote = String(aside?.quote || "").trim();
  if (!rawQuote) return "";
  const firstLine = rawQuote.split("\n").find((line) => line.trim()) || rawQuote;
  return truncateInline(firstLine, 72);
}

function normalizeMatchText(text) {
  return String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
}

function pickMatchOffset(offsets, occurrenceIndex) {
  if (!offsets.length) return null;
  if (typeof occurrenceIndex === "number" && Number.isInteger(occurrenceIndex) && occurrenceIndex >= 0) {
    return offsets[Math.min(occurrenceIndex, offsets.length - 1)];
  }
  return offsets[0];
}

function countQuoteOccurrencesBeforeRange(proseEl, range, quote) {
  if (!proseEl || !range) return 0;
  const firstLine = String(quote || "")
    .split("\n")
    .map((line) => line.trim())
    .find(Boolean);
  const needle = normalizeMatchText(firstLine || quote);
  if (needle.length < 2) return 0;
  try {
    const prefixRange = document.createRange();
    prefixRange.selectNodeContents(proseEl);
    prefixRange.setEnd(range.startContainer, range.startOffset);
    const prefixNorm = normalizeMatchText(prefixRange.toString());
    let count = 0;
    let pos = 0;
    while (pos <= prefixNorm.length - needle.length) {
      const hit = prefixNorm.indexOf(needle, pos);
      if (hit === -1) break;
      count += 1;
      pos = hit + needle.length;
    }
    return count;
  } catch {
    return 0;
  }
}

function findTextRangeOffsetTop(proseEl, proseTop, needle, occurrenceIndex) {
  const lowerNeedle = needle.toLowerCase();
  if (!lowerNeedle || lowerNeedle.length !== needle.length) return null;
  const matches = [];
  const walker = document.createTreeWalker(proseEl, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    const raw = node.nodeValue || "";
    const lowerRaw = raw.toLowerCase();
    if (lowerRaw.length !== raw.length) {
      node = walker.nextNode();
      continue;
    }
    let searchFrom = 0;
    while (searchFrom <= lowerRaw.length - lowerNeedle.length) {
      const idx = lowerRaw.indexOf(lowerNeedle, searchFrom);
      if (idx === -1) break;
      const end = Math.min(raw.length, idx + lowerNeedle.length);
      if (idx >= 0 && end > idx && end <= raw.length) {
        try {
          const range = document.createRange();
          range.setStart(node, idx);
          range.setEnd(node, end);
          const rects = range.getClientRects();
          const rect = rects.length > 0 ? rects[0] : range.getBoundingClientRect();
          if (rect && (rect.width > 0 || rect.height > 0)) {
            matches.push(Math.max(0, rect.top - proseTop));
          }
        } catch {}
      }
      searchFrom = idx + Math.max(1, lowerNeedle.length);
    }
    node = walker.nextNode();
  }
  return pickMatchOffset(matches, occurrenceIndex);
}

function findQuoteOffsetTop(proseEl, quote, occurrenceIndex = null) {
  if (!proseEl) return 0;
  const proseRect = proseEl.getBoundingClientRect();
  const rawLines = String(quote || "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const firstLine = rawLines[0] || "";
  const normFull = normalizeMatchText(quote);
  const normFirst = normalizeMatchText(firstLine);
  if (!normFirst) return 0;

  const directNeedle = firstLine.slice(0, 48).trim();
  if (directNeedle.length >= 2) {
    const exactOffset = findTextRangeOffsetTop(proseEl, proseRect.top, directNeedle, occurrenceIndex);
    if (exactOffset !== null) return exactOffset;
  }

  const blocks = Array.from(
    proseEl.querySelectorAll("p, li, pre, blockquote, h1, h2, h3, h4, h5, h6, tr, .md-code-block")
  );
  const probes = [normFull, normFirst, normFirst.slice(0, 40), normFirst.slice(0, 18)].filter(
    (p, i, arr) => p.length >= 2 && arr.indexOf(p) === i
  );
  for (const probe of probes) {
    const matched = blocks.filter((el) => normalizeMatchText(el.textContent).includes(probe));
    const leafMatches = matched.filter((el) => !matched.some((other) => other !== el && el.contains(other)));
    const offsets = [];
    for (const el of leafMatches) {
      const rect = el.getBoundingClientRect();
      if (rect.height > 0 || rect.width > 0) offsets.push(Math.max(0, rect.top - proseRect.top));
    }
    const chosen = pickMatchOffset(offsets, occurrenceIndex);
    if (chosen !== null) return chosen;
  }
  return 0;
}

function hasSettledReplyAfterLatestUser(messages) {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const msg = messages[i];
    if (!msg) continue;
    if (msg.role === "user") return false;
    if ((msg.role === "assistant" && isSettledMsgStatus(msg.status)) || msg.kind === "error") return true;
  }
  return false;
}

function renderAsideMessagesHtml(aside) {
  const parts = [];
  for (const msg of Array.isArray(aside?.messages) ? aside.messages : []) {
    if (!msg) continue;
    const msgId = escapeHtml(msg.id);
    if (msg.role === "user" && msg.kind === "text") {
      parts.push(`<div class="chat-aside-msg-user" data-aside-msg-id="${msgId}">${renderUserPrompt(msg.content || "")}</div>`);
    } else if (msg.role === "assistant" && msg.kind === "text") {
      const content = String(msg.content || "");
      if (!content.trim() && !isActiveMsgStatus(msg.status)) continue;
      parts.push(`<div class="chat-aside-md md-prose" data-aside-msg-id="${msgId}">${renderMarkdown(content)}</div>`);
    } else if (msg.kind === "tool_use") {
      const summary = summarizeToolCall(msg);
      const target = truncateInline(summary.target, 120);
      const label = target ? `${summary.verb} ${target}` : summary.verb;
      parts.push(
        `<div class="chat-aside-tool-line" data-aside-msg-id="${msgId}" title="${escapeHtml(label)}">${summary.icon}<span class="chat-aside-tool-verb">${escapeHtml(summary.verb)}</span>${target ? `<span class="chat-aside-tool-target">${escapeHtml(target)}</span>` : ""}</div>`
      );
    } else if (msg.kind === "error") {
      parts.push(
        `<div class="chat-aside-msg-error" data-aside-msg-id="${msgId}">${escapeHtml(msg.content || "An error occurred.")}</div>`
      );
    } else if (
      msg.kind === "turn_summary" &&
      (msg.status === "error" || (msg.metadata && msg.metadata.is_error))
    ) {
      const errDetail = msg.content || (msg.metadata && msg.metadata.subtype) || "Turn failed.";
      parts.push(
        `<div class="chat-aside-msg-error" data-aside-msg-id="${msgId}">${escapeHtml(errDetail)}</div>`
      );
    }
  }
  if (aside?.status === "running") {
    parts.push(
      `<div class="chat-aside-running" data-aside-activity-id="${escapeHtml(aside.id)}">${SPINNER_SVG}<span>${escapeHtml(aside.activity || "Thinking...")}</span></div>`
    );
  }
  return parts.join("");
}

function renderMessageAsidesHtml(
  anchorMessageId,
  { asides = [], expandedIds = null, draft = null, submittingIds = null, followUpDrafts = null } = {}
) {
  if (!anchorMessageId) return "";
  const matching = (Array.isArray(asides) ? asides : []).filter((item) => item?.anchor_message_id === anchorMessageId);
  const hasDraft = Boolean(draft && draft.messageId === anchorMessageId);
  if (matching.length === 0 && !hasDraft) return "";

  const parts = [];
  for (const aside of matching) {
    const id = escapeHtml(aside.id);
    const isRunning = aside.status === "running";
    const isExpanded = Boolean(expandedIds?.has(aside.id) || isRunning);
    const isSubmitting = Boolean(submittingIds?.has(aside.id));
    const preview = derivePreviewSnippet(aside);
    const followUpText = followUpDrafts ? String(followUpDrafts.get(aside.id) || "") : "";
    const quoteText = String(aside.quote || "").trim();

    const bodyHtml = isExpanded
      ? `<div class="chat-aside-body" data-testid="chat-aside-body">${quoteText ? `<blockquote class="chat-aside-quote" title="${escapeHtml(quoteText)}">${escapeHtml(quoteText)}</blockquote>` : ""}<div class="chat-aside-messages">${renderAsideMessagesHtml(aside)}</div><div class="chat-aside-followup"><textarea class="chat-aside-input" rows="1" data-aside-followup-input="${id}" data-testid="chat-aside-followup-input" placeholder="Follow up..."${isSubmitting ? " disabled" : ""}>${escapeHtml(followUpText)}</textarea><button type="button" class="btn btn-secondary btn-xs chat-aside-send-btn" data-action="send-aside-followup" data-aside-id="${id}" data-testid="chat-aside-followup-send"${isRunning || isSubmitting ? " disabled" : ""}>${isSubmitting ? "..." : "Send"}</button></div></div>`
      : "";

    const headContent = isExpanded
      ? `<span class="chat-aside-label">Side chat</span>`
      : preview
        ? `<span class="chat-aside-preview">${escapeHtml(preview)}</span>`
        : `<span class="chat-aside-label">Side chat</span>`;

    parts.push(
      `<div class="chat-aside-card${isExpanded ? " open" : ""}${isRunning ? " is-running" : ""}" data-testid="chat-aside-card" data-aside-id="${id}"><div class="chat-aside-row"><button type="button" class="chat-aside-toggle" data-action="toggle-aside" data-aside-id="${id}" title="Side chat" aria-expanded="${isExpanded ? "true" : "false"}">${CHEVRON_SVG}${headContent}${isRunning ? `<span class="chat-aside-head-spinner">${SPINNER_SVG}</span>` : ""}</button><div class="chat-aside-row-right"><button type="button" class="icon-btn icon-btn-xs icon-btn-danger chat-aside-delete-btn" data-action="delete-aside" data-aside-id="${id}" data-testid="chat-aside-delete-btn" title="Delete side chat" aria-label="Delete side chat"${isSubmitting ? " disabled" : ""}>&times;</button></div></div>${bodyHtml}</div>`
    );
  }

  if (hasDraft) {
    const isDraftSubmitting = Boolean(submittingIds?.has(DRAFT_SUBMIT_KEY));
    const draftQuote = String(draft.quote || "").trim();
    const dis = isDraftSubmitting ? " disabled" : "";
    parts.push(
      `<div class="chat-aside-composer" data-testid="chat-aside-draft"><div class="chat-aside-composer-head"><span class="chat-aside-label">Side chat</span></div>${draftQuote ? `<blockquote class="chat-aside-quote" title="${escapeHtml(draftQuote)}">${escapeHtml(draftQuote)}</blockquote>` : ""}<textarea class="chat-aside-input" rows="2" data-testid="chat-aside-draft-input" placeholder="Ask about this..."${dis}>${escapeHtml(draft.text || "")}</textarea><div class="chat-aside-composer-actions"><button type="button" class="btn btn-ghost btn-xs" data-action="cancel-aside-draft" data-testid="chat-aside-draft-cancel"${dis}>Cancel</button><button type="button" class="btn btn-primary btn-xs" data-action="submit-aside-draft" data-testid="chat-aside-draft-submit"${dis}>${isDraftSubmitting ? "Asking..." : "Ask"}</button></div></div>`
    );
  }

  return `<div class="chat-aside-stack" data-testid="chat-aside-stack">${parts.join("")}</div>`;
}

function mergeMessages(existingList, incomingList, { fromHttp = false } = {}) {
  const byId = new Map();
  const order = [];
  for (const item of existingList || []) {
    if (item?.id) {
      byId.set(item.id, cloneMessage(item));
      order.push(item.id);
    }
  }
  for (const raw of incomingList || []) {
    const next = cloneMessage(raw);
    if (!next?.id) continue;
    const prev = byId.get(next.id);
    if (!prev) {
      byId.set(next.id, next);
      order.push(next.id);
      continue;
    }
    const keepStatus = isSettledMsgStatus(prev.status) && isActiveMsgStatus(next.status);
    const keepContent = fromHttp && String(prev.content || "").length > String(next.content || "").length;
    byId.set(next.id, {
      ...next,
      status: keepStatus ? prev.status : next.status,
      content: keepContent ? prev.content : next.content,
    });
  }
  return order.map((id) => byId.get(id)).filter(Boolean);
}

export function createAsideController({
  hostEl,
  timelineEl,
  getSession = () => null,
  getMessages = () => [],
  isTurnActive = () => false,
  onRenderTimeline,
  onToast,
  onRenderMermaid,
} = {}) {
  let asides = [];
  const expandedIds = new Set();
  const deletedAsideIds = new Set();
  let draft = null;
  const followUpDrafts = new Map();
  const preferredOccurrences = new Map();
  const submittingIds = new Set();
  let pendingSelection = null;
  let layoutRafId = 0;
  let disposed = false;

  const triggerBtn = document.createElement("button");
  triggerBtn.type = "button";
  triggerBtn.className = "chat-aside-trigger hidden";
  triggerBtn.dataset.testid = "chat-aside-trigger";
  triggerBtn.textContent = "Side chat";
  hostEl?.appendChild(triggerBtn);

  const findAside = (id) => asides.find((item) => item.id === id) || null;
  const rerender = () => onRenderTimeline?.({ preserveScroll: true });

  function removeAside(asideId) {
    deletedAsideIds.add(asideId);
    asides = asides.filter((item) => item.id !== asideId);
    expandedIds.delete(asideId);
    followUpDrafts.delete(asideId);
    preferredOccurrences.delete(asideId);
    submittingIds.delete(asideId);
  }

  function applyAsideStatus(aside, status, activity) {
    const nextStatus = status || aside.status;
    aside.status = nextStatus;
    aside.activity =
      nextStatus === "idle" || nextStatus === "exited"
        ? ""
        : typeof activity === "string"
          ? activity.trim()
          : aside.activity || "";
    if (nextStatus === "running") expandedIds.add(aside.id);
  }

  function patchAssistantMsgDom(asideId, msg) {
    if (!timelineEl || !msg || msg.role !== "assistant" || msg.kind !== "text") return false;
    const msgEl = timelineEl.querySelector(
      `[data-aside-id="${esc(asideId)}"] [data-aside-msg-id="${esc(msg.id)}"]`
    );
    if (!msgEl) return false;
    msgEl.innerHTML = renderMarkdown(msg.content || "");
    onRenderMermaid?.(msgEl);
    scheduleSyncLayout();
    return true;
  }

  async function withSubmitting(key, fn) {
    if (submittingIds.has(key)) return;
    submittingIds.add(key);
    rerender();
    try {
      await fn();
    } finally {
      submittingIds.delete(key);
      if (!disposed) rerender();
    }
  }

  function hideTrigger() {
    pendingSelection = null;
    triggerBtn.classList.add("hidden");
  }

  function getEligibleAnchorMessageIds() {
    const ids = new Set();
    const session = getSession();
    if (!session || session.status === "exited" || isTurnActive()) return ids;
    for (const msg of getMessages()) {
      if (!msg || msg.role !== "assistant" || msg.kind !== "text" || isActiveMsgStatus(msg.status)) continue;
      const parentToolId =
        typeof msg.metadata?.parent_tool_use_id === "string" ? msg.metadata.parent_tool_use_id.trim() : "";
      if (parentToolId || !String(msg.content || "").trim()) continue;
      ids.add(String(msg.id));
    }
    return ids;
  }

  function syncLayout() {
    if (disposed || !timelineEl) return;
    const rows = timelineEl.querySelectorAll(".chat-turn > .chat-msg-assistant.has-asides");
    for (const msgEl of rows) {
      const proseEl = msgEl.querySelector(':scope > .md-prose[data-role="prose"]');
      const stackEl = msgEl.querySelector(':scope > .chat-aside-stack');
      if (!proseEl || !stackEl) continue;
      const children = Array.from(stackEl.children);
      if (children.length === 0) continue;

      const proseRect = proseEl.getBoundingClientRect();
      const stackRect = stackEl.getBoundingClientRect();
      const isSideBySide =
        proseRect.width > 0 && stackRect.width > 0 && stackRect.left >= proseRect.right - 2;
      if (!isSideBySide) {
        for (const el of children) {
          el.style.marginTop = "";
          el.style.order = "";
        }
        continue;
      }

      for (const el of children) {
        el.style.marginTop = "";
      }

      const items = children.map((el, idx) => {
        const asideId = el.dataset.asideId || "";
        const aside = asideId ? findAside(asideId) : null;
        const quote = aside ? aside.quote : draft?.quote || "";
        const occ = aside
          ? preferredOccurrences.has(aside.id)
            ? preferredOccurrences.get(aside.id)
            : null
          : typeof draft?.occurrenceIndex === "number"
            ? draft.occurrenceIndex
            : null;
        return {
          el,
          idx,
          targetTop: findQuoteOffsetTop(proseEl, quote, occ),
        };
      });

      items.sort((a, b) => a.targetTop - b.targetTop || a.idx - b.idx);
      let cursorY = 0;
      for (let i = 0; i < items.length; i += 1) {
        const item = items[i];
        item.el.style.order = String(i);
        const minTop = i === 0 ? 0 : cursorY + 8;
        const desiredTop = Math.max(minTop, Math.round(item.targetTop));
        const mt = desiredTop - cursorY;
        item.el.style.marginTop = mt > 0 ? `${mt}px` : "";
        cursorY = desiredTop + item.el.offsetHeight;
      }
    }
  }

  function scheduleSyncLayout() {
    if (disposed || layoutRafId) return;
    if (typeof requestAnimationFrame !== "function") {
      syncLayout();
      return;
    }
    layoutRafId = requestAnimationFrame(() => {
      layoutRafId = 0;
      syncLayout();
    });
  }

  function upsertAside(rawAside, { fromHttp = false } = {}) {
    const next = cloneAside(rawAside);
    if (!next?.id) return null;
    if (fromHttp && deletedAsideIds.has(next.id)) return null;
    const idx = asides.findIndex((item) => item.id === next.id);
    if (idx === -1) {
      asides.push(next);
      return next;
    }
    const prev = asides[idx];
    const mergedMessages = mergeMessages(prev.messages, next.messages, { fromHttp });
    const merged = { ...prev, ...next, messages: mergedMessages };
    if (fromHttp && (prev.status === "idle" || prev.status === "exited") && next.status === "running") {
      const lastMerged = mergedMessages[mergedMessages.length - 1];
      const alreadySettled =
        hasSettledReplyAfterLatestUser(mergedMessages) ||
        (prev.messages.length >= next.messages.length &&
          Boolean(lastMerged && lastMerged.role !== "user" && isSettledMsgStatus(lastMerged.status)));
      if (alreadySettled) {
        merged.status = prev.status;
        merged.activity = prev.activity || "";
      }
    }
    asides[idx] = merged;
    return merged;
  }

  function upsertAsideMessage(aside, rawMessage) {
    const next = cloneMessage(rawMessage);
    if (!aside || !next?.id) return null;
    if (!Array.isArray(aside.messages)) aside.messages = [];
    const idx = aside.messages.findIndex((m) => m?.id === next.id);
    if (idx === -1) aside.messages.push(next);
    else aside.messages[idx] = next;
    return next;
  }

  function setSnapshotAsides(list) {
    deletedAsideIds.clear();
    asides = Array.isArray(list) ? list.map(cloneAside).filter((a) => a?.id) : [];
    const validIds = new Set(asides.map((a) => a.id));
    for (const id of expandedIds) if (!validIds.has(id)) expandedIds.delete(id);
    for (const id of followUpDrafts.keys()) if (!validIds.has(id)) followUpDrafts.delete(id);
    for (const id of preferredOccurrences.keys()) if (!validIds.has(id)) preferredOccurrences.delete(id);
    if (draft && !getMessages().some((m) => m?.id === draft.messageId)) draft = null;
    hideTrigger();
  }

  function resolveEligibleProse(el, eligibleIds) {
    if (!el || !timelineEl?.contains(el) || el.closest(".chat-aside-stack")) return null;
    const proseEl = el.closest('.md-prose[data-role="prose"]');
    const msgEl = proseEl?.closest("[data-msg-id]");
    const msgId = msgEl?.dataset?.msgId || "";
    if (!msgId || !eligibleIds.has(msgId)) return null;
    return { msgId, proseEl };
  }

  function positionTriggerForSelection(sel, fallbackEl) {
    if (!hostEl) return;
    const range = sel.getRangeAt(0);
    let rect = range.getBoundingClientRect();
    if (!rect || (rect.width === 0 && rect.height === 0)) {
      const rects = range.getClientRects();
      rect = rects?.length > 0 ? rects[0] : fallbackEl?.getBoundingClientRect();
    }
    if (!rect) {
      hideTrigger();
      return;
    }
    const hostRect = hostEl.getBoundingClientRect();
    triggerBtn.classList.remove("hidden");
    const btnW = triggerBtn.offsetWidth || 84;
    const btnH = triggerBtn.offsetHeight || 28;
    let left = rect.left - hostRect.left + rect.width / 2 - btnW / 2;
    let top = rect.top - hostRect.top - btnH - 8;
    if (top < 8) top = rect.bottom - hostRect.top + 8;
    left = Math.max(8, Math.min(left, Math.max(8, hostRect.width - btnW - 8)));
    top = Math.max(8, Math.min(top, Math.max(8, hostRect.height - btnH - 8)));
    triggerBtn.style.left = `${Math.round(left)}px`;
    triggerBtn.style.top = `${Math.round(top)}px`;
  }

  function handleTimelineMouseUp(event) {
    if (disposed || event.target?.closest?.('[data-testid="chat-aside-trigger"]')) return;
    const eligibleIds = getEligibleAnchorMessageIds();
    if (eligibleIds.size === 0) return hideTrigger();
    const sel = window.getSelection?.();
    const trimmed = String(sel?.toString() || "").trim();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0 || trimmed.length < 2) return hideTrigger();
    const range = sel.getRangeAt(0);
    const anchorEl = nodeToElement(sel.anchorNode || range.startContainer);
    const focusEl = nodeToElement(sel.focusNode || range.endContainer);
    const anchorHit = resolveEligibleProse(anchorEl, eligibleIds);
    const focusHit = resolveEligibleProse(focusEl, eligibleIds);
    if (!anchorHit || !focusHit || anchorHit.msgId !== focusHit.msgId) {
      return hideTrigger();
    }
    const quote = trimmed.slice(0, 2000);
    const occurrenceIndex = countQuoteOccurrencesBeforeRange(anchorHit.proseEl, range, quote);
    pendingSelection = {
      messageId: anchorHit.msgId,
      quote,
      occurrenceIndex,
    };
    positionTriggerForSelection(sel, anchorEl);
  }

  function openDraftFromPending() {
    if (!pendingSelection) return hideTrigger();
    draft = {
      messageId: pendingSelection.messageId,
      quote: pendingSelection.quote,
      occurrenceIndex: pendingSelection.occurrenceIndex || 0,
      text: "",
    };
    hideTrigger();
    window.getSelection?.()?.removeAllRanges?.();
    rerender();
    const inputEl = timelineEl?.querySelector('[data-testid="chat-aside-draft-input"]');
    if (inputEl) {
      inputEl.focus({ preventScroll: true });
      inputEl.scrollIntoView?.({ block: "nearest" });
    }
  }

  function cancelDraft() {
    if (!draft) return;
    draft = null;
    rerender();
  }

  async function submitDraft() {
    if (!draft || submittingIds.has(DRAFT_SUBMIT_KEY)) return;
    const prompt = String(draft.text || "").trim();
    if (!prompt) {
      timelineEl?.querySelector('[data-testid="chat-aside-draft-input"]')?.focus();
      return;
    }
    const session = getSession();
    if (!session?.id) return;
    const { messageId, quote, occurrenceIndex } = draft;
    await withSubmitting(DRAFT_SUBMIT_KEY, async () => {
      try {
        const res = await api.createChatAside(session.id, { message_id: messageId, quote, prompt });
        if (disposed) return;
        draft = null;
        if (res?.aside?.id) {
          if (typeof occurrenceIndex === "number") preferredOccurrences.set(res.aside.id, occurrenceIndex);
          const saved = upsertAside(res.aside, { fromHttp: true });
          if (saved) expandedIds.add(saved.id);
        }
      } catch (err) {
        if (!disposed) onToast?.(err.message || "Failed to create side chat", "error");
      }
    });
  }

  async function submitFollowUp(asideId) {
    if (!asideId || submittingIds.has(asideId)) return;
    const aside = findAside(asideId);
    if (!aside || aside.status === "running") return;
    const text = String(followUpDrafts.get(asideId) || "").trim();
    if (!text) {
      timelineEl?.querySelector(`[data-aside-followup-input="${esc(asideId)}"]`)?.focus();
      return;
    }
    const session = getSession();
    if (!session?.id) return;
    await withSubmitting(asideId, async () => {
      try {
        const res = await api.sendChatAsideMessage(session.id, asideId, text);
        if (disposed) return;
        followUpDrafts.delete(asideId);
        if (res?.aside) {
          const saved = upsertAside(res.aside, { fromHttp: true });
          if (saved) expandedIds.add(asideId);
        }
      } catch (err) {
        if (!disposed) onToast?.(err.message || "Failed to send side chat message", "error");
      }
    });
  }

  async function deleteAside(asideId) {
    if (!asideId || submittingIds.has(asideId)) return;
    const session = getSession();
    if (!session?.id) return;
    await withSubmitting(asideId, async () => {
      try {
        await api.deleteChatAside(session.id, asideId);
        if (!disposed) removeAside(asideId);
      } catch (err) {
        if (err?.status === 404) removeAside(asideId);
        else if (!disposed) onToast?.(err.message || "Failed to delete side chat", "error");
      }
    });
  }

  function handleWsEvent(event) {
    if (!event || typeof event.type !== "string" || !event.type.startsWith("aside_")) return false;
    switch (event.type) {
      case "aside_created": {
        if (!event.aside?.id) return false;
        if (submittingIds.has(DRAFT_SUBMIT_KEY) && draft?.messageId === event.aside.anchor_message_id) {
          if (typeof draft.occurrenceIndex === "number") preferredOccurrences.set(event.aside.id, draft.occurrenceIndex);
          draft = null;
          expandedIds.add(event.aside.id);
        } else if (event.aside.status === "running") {
          expandedIds.add(event.aside.id);
        }
        upsertAside(event.aside);
        rerender();
        return true;
      }
      case "aside_status": {
        if (!event.aside_id) return false;
        const aside = findAside(event.aside_id);
        if (!aside) return true;
        const prevStatus = aside.status;
        applyAsideStatus(aside, event.status, event.activity);
        if (prevStatus === aside.status && aside.status === "running" && timelineEl) {
          const labelEl = timelineEl.querySelector(`[data-aside-activity-id="${esc(aside.id)}"] span`);
          if (labelEl) {
            labelEl.textContent = aside.activity || "Thinking...";
            return true;
          }
        }
        rerender();
        return true;
      }
      case "aside_message": {
        if (!event.aside_id || !event.message) return false;
        const aside = findAside(event.aside_id);
        if (!aside) return true;
        upsertAsideMessage(aside, event.message);
        rerender();
        return true;
      }
      case "aside_delta": {
        if (!event.aside_id || !event.message_id) return false;
        const aside = findAside(event.aside_id);
        const msg = aside?.messages?.find((m) => m?.id === event.message_id);
        if (!msg) return true;
        const field = event.field || "content";
        if (field === "content") {
          msg.content = `${msg.content || ""}${event.delta || ""}`;
        } else {
          msg.metadata = { ...(msg.metadata || {}) };
          msg.metadata[field] = `${msg.metadata[field] || ""}${event.delta || ""}`;
        }
        if (field === "content" && patchAssistantMsgDom(aside.id, msg)) return true;
        if (expandedIds.has(aside.id) || aside.status === "running") rerender();
        return true;
      }
      case "aside_message_update": {
        if (!event.aside_id || !event.message) return false;
        const aside = findAside(event.aside_id);
        if (!aside) return true;
        const updated = upsertAsideMessage(aside, event.message);
        if (updated && patchAssistantMsgDom(aside.id, updated)) return true;
        rerender();
        return true;
      }
      case "aside_sync": {
        if (!event.aside_id) return false;
        const aside = findAside(event.aside_id);
        if (!aside) return true;
        if (Array.isArray(event.messages)) {
          aside.messages = event.messages.map(cloneMessage).filter(Boolean);
        }
        applyAsideStatus(aside, event.status, event.activity);
        rerender();
        return true;
      }
      case "aside_deleted": {
        if (!event.aside_id) return false;
        removeAside(event.aside_id);
        rerender();
        return true;
      }
      default:
        return false;
    }
  }

  async function handleAction(action, el, event) {
    const asideId = el?.dataset?.asideId;
    switch (action) {
      case "toggle-aside": {
        event?.stopPropagation?.();
        if (!asideId) return true;
        if (findAside(asideId)?.status === "running") {
          expandedIds.add(asideId);
          return true;
        }
        if (expandedIds.has(asideId)) expandedIds.delete(asideId);
        else expandedIds.add(asideId);
        rerender();
        return true;
      }
      case "delete-aside":
        event?.stopPropagation?.();
        if (asideId && !el.disabled) await deleteAside(asideId);
        return true;
      case "cancel-aside-draft":
        event?.stopPropagation?.();
        cancelDraft();
        return true;
      case "submit-aside-draft":
        event?.stopPropagation?.();
        if (!el?.disabled) await submitDraft();
        return true;
      case "send-aside-followup":
        event?.stopPropagation?.();
        if (asideId && !el.disabled) await submitFollowUp(asideId);
        return true;
      default:
        return false;
    }
  }

  function autoSizeTextarea(el) {
    if (!el) return;
    const prev = el.offsetHeight;
    el.style.height = "auto";
    el.style.height = `${Math.min(120, el.scrollHeight)}px`;
    if (el.offsetHeight !== prev) scheduleSyncLayout();
  }

  function handleInput(target) {
    if (!target || typeof target.matches !== "function") return false;
    if (target.matches('[data-testid="chat-aside-draft-input"]')) {
      if (draft) draft.text = target.value;
      autoSizeTextarea(target);
      return true;
    }
    if (target.matches("[data-aside-followup-input]")) {
      const asideId = target.dataset.asideFollowupInput;
      if (asideId) followUpDrafts.set(asideId, target.value);
      autoSizeTextarea(target);
      return true;
    }
    return false;
  }

  function handleKeyDown(event) {
    const target = event?.target;
    if (!target || typeof target.matches !== "function") return false;
    const isEnter = event.key === "Enter" && !event.shiftKey && !event.isComposing;
    if (target.matches('[data-testid="chat-aside-draft-input"]')) {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancelDraft();
        return true;
      }
      if (isEnter) {
        event.preventDefault();
        event.stopPropagation();
        submitDraft();
        return true;
      }
      return false;
    }
    if (target.matches("[data-aside-followup-input]") && isEnter) {
      event.preventDefault();
      event.stopPropagation();
      const asideId = target.dataset.asideFollowupInput;
      if (asideId) submitFollowUp(asideId);
      return true;
    }
    return false;
  }

  const renderForMessage = (anchorMessageId) =>
    renderMessageAsidesHtml(anchorMessageId, { asides, expandedIds, draft, submittingIds, followUpDrafts });

  const listeners = [
    [triggerBtn, "mousedown", (e) => { e.preventDefault(); e.stopPropagation(); }],
    [triggerBtn, "click", (e) => { e.preventDefault(); e.stopPropagation(); openDraftFromPending(); }],
    [timelineEl, "mouseup", handleTimelineMouseUp],
    [timelineEl, "scroll", hideTrigger, { passive: true }],
    [document, "mousedown", (e) => {
      if (pendingSelection && !(e.target && (e.target === triggerBtn || triggerBtn.contains(e.target)))) {
        hideTrigger();
      }
    }],
    [document, "keydown", (e) => { if (e.key === "Escape" && pendingSelection) hideTrigger(); }],
    [document, "selectionchange", () => {
      if (!pendingSelection) return;
      const sel = window.getSelection?.();
      if (!sel || sel.isCollapsed || String(sel.toString() || "").trim().length < 2) hideTrigger();
    }],
  ];
  for (const [el, evt, fn, opts] of listeners) el?.addEventListener(evt, fn, opts);

  let resizeObserver = null;
  if (timelineEl && typeof ResizeObserver === "function") {
    resizeObserver = new ResizeObserver(() => scheduleSyncLayout());
    resizeObserver.observe(timelineEl);
  }

  function dispose() {
    disposed = true;
    if (layoutRafId && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(layoutRafId);
      layoutRafId = 0;
    }
    resizeObserver?.disconnect();
    resizeObserver = null;
    hideTrigger();
    for (const [el, evt, fn, opts] of listeners) el?.removeEventListener(evt, fn, opts);
    triggerBtn.remove();
  }

  return {
    setSnapshotAsides,
    handleWsEvent,
    handleAction,
    handleInput,
    handleKeyDown,
    renderForMessage,
    syncLayout,
    hideTrigger,
    dispose,
  };
}
