import { api } from "./api.js";
import {
  applyNonOverlappingMarks,
  countQuoteOccurrencesBeforeRange,
  findQuoteSegments,
  measureSegmentTop,
  scrollVerticallyIntoView,
  unwrapAsideMarks,
} from "./chat_aside_marks.js";
import { summarizeToolCall } from "./chat_cards.js";
import { SPINNER_SVG } from "./icons.js";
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
  { asides = [], openAsideId = "", draft = null, submittingIds = null, followUpDrafts = null } = {}
) {
  if (!anchorMessageId) return "";
  const matching = (Array.isArray(asides) ? asides : []).filter((item) => item?.anchor_message_id === anchorMessageId);
  const hasDraft = Boolean(draft && draft.messageId === anchorMessageId);
  if (matching.length === 0 && !hasDraft) return "";

  const markerParts = [];
  let popoverHtml = "";

  for (const aside of matching) {
    const id = escapeHtml(aside.id);
    const isRunning = aside.status === "running";
    const isOpen = openAsideId === aside.id && !hasDraft;
    const isSubmitting = Boolean(submittingIds?.has(aside.id));
    const preview = derivePreviewSnippet(aside);
    const markerTitle = preview ? `Side chat: ${preview}` : "Side chat";
    const glyph = isRunning ? SPINNER_SVG : `<span class="chat-aside-marker-bar" aria-hidden="true"></span>`;

    markerParts.push(
      `<button type="button" class="chat-aside-marker${isOpen ? " is-active" : ""}${isRunning ? " is-running" : ""}" data-action="toggle-aside" data-aside-id="${id}" data-testid="chat-aside-marker" title="${escapeHtml(markerTitle)}" aria-label="${escapeHtml(markerTitle)}" aria-expanded="${isOpen ? "true" : "false"}">${glyph}</button>`
    );

    if (isOpen) {
      const followUpText = followUpDrafts ? String(followUpDrafts.get(aside.id) || "") : "";
      const quoteText = String(aside.quote || "").trim();
      popoverHtml = `<div class="chat-aside-popover chat-aside-card open${isRunning ? " is-running" : ""}" data-testid="chat-aside-card" data-aside-id="${id}"><div class="chat-aside-popover-head"><span class="chat-aside-label">Side chat</span>${isRunning ? `<span class="chat-aside-head-spinner">${SPINNER_SVG}</span>` : ""}<div class="chat-aside-head-actions"><button type="button" class="chat-aside-text-danger" data-action="delete-aside" data-aside-id="${id}" data-testid="chat-aside-delete-btn" title="Delete side chat"${isSubmitting ? " disabled" : ""}>Delete</button><button type="button" class="icon-btn icon-btn-xs chat-aside-close-btn" data-action="close-aside" data-aside-id="${id}" data-testid="chat-aside-close-btn" title="Close (Esc)" aria-label="Close side chat">&times;</button></div></div><div class="chat-aside-body" data-testid="chat-aside-body">${quoteText ? `<blockquote class="chat-aside-quote" title="${escapeHtml(quoteText)}">${escapeHtml(quoteText)}</blockquote>` : ""}<div class="chat-aside-messages">${renderAsideMessagesHtml(aside)}</div><div class="chat-aside-followup"><textarea class="chat-aside-input" rows="1" data-aside-followup-input="${id}" data-testid="chat-aside-followup-input" placeholder="Follow up..."${isSubmitting ? " disabled" : ""}>${escapeHtml(followUpText)}</textarea><button type="button" class="btn btn-secondary btn-xs chat-aside-send-btn" data-action="send-aside-followup" data-aside-id="${id}" data-testid="chat-aside-followup-send"${isRunning || isSubmitting ? " disabled" : ""}>${isSubmitting ? "..." : "Send"}</button></div></div></div>`;
    }
  }

  if (hasDraft) {
    const isDraftSubmitting = Boolean(submittingIds?.has(DRAFT_SUBMIT_KEY));
    const draftQuote = String(draft.quote || "").trim();
    const dis = isDraftSubmitting ? " disabled" : "";
    popoverHtml = `<div class="chat-aside-popover chat-aside-composer" data-testid="chat-aside-draft"><div class="chat-aside-popover-head"><span class="chat-aside-label">Side chat</span><div class="chat-aside-head-actions"><button type="button" class="icon-btn icon-btn-xs chat-aside-close-btn" data-action="cancel-aside-draft" data-testid="chat-aside-draft-close" title="Cancel (Esc)" aria-label="Cancel side chat"${dis}>&times;</button></div></div><div class="chat-aside-body">${draftQuote ? `<blockquote class="chat-aside-quote" title="${escapeHtml(draftQuote)}">${escapeHtml(draftQuote)}</blockquote>` : ""}<textarea class="chat-aside-input" rows="2" data-testid="chat-aside-draft-input" placeholder="Ask about this..."${dis}>${escapeHtml(draft.text || "")}</textarea><div class="chat-aside-composer-actions"><button type="button" class="btn btn-ghost btn-xs" data-action="cancel-aside-draft" data-testid="chat-aside-draft-cancel"${dis}>Cancel</button><button type="button" class="btn btn-primary btn-xs" data-action="submit-aside-draft" data-testid="chat-aside-draft-submit"${dis}>${isDraftSubmitting ? "Asking..." : "Ask"}</button></div></div></div>`;
  }

  return `<div class="chat-aside-layer" data-testid="chat-aside-stack">${markerParts.join("")}${popoverHtml}</div>`;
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
  let openAsideId = "";
  const deletedAsideIds = new Set();
  let draft = null;
  const followUpDrafts = new Map();
  const preferredOccurrences = new Map();
  const submittingIds = new Set();
  let pendingSelection = null;
  let pointerDownInsidePopover = false;
  let observedInnerEl = null;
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
    if (openAsideId === asideId) openAsideId = "";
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

  function observeTimelineInner() {
    if (!innerResizeObserver || !timelineEl) return;
    const nextInner = timelineEl.firstElementChild;
    if (nextInner === observedInnerEl) return;
    if (observedInnerEl) innerResizeObserver.unobserve(observedInnerEl);
    observedInnerEl = nextInner || null;
    if (observedInnerEl) innerResizeObserver.observe(observedInnerEl);
  }

  function syncLayout() {
    if (disposed || !timelineEl) return;
    observeTimelineInner();
    const tlRect = timelineEl.getBoundingClientRect();
    const tlWidth = timelineEl.clientWidth || tlRect.width;
    if (tlWidth <= 0) return;
    const tlRight = tlRect.left + tlWidth;

    const rows = timelineEl.querySelectorAll(".chat-msg-assistant.has-asides");
    for (const msgEl of rows) {
      const msgId = msgEl.dataset.msgId || "";
      const proseEl = msgEl.querySelector(':scope > .md-prose[data-role="prose"]');
      const layerEl = msgEl.querySelector(':scope > .chat-aside-layer');
      if (!proseEl || !layerEl) continue;

      const msgRect = msgEl.getBoundingClientRect();
      const proseRect = proseEl.getBoundingClientRect();
      if (proseRect.width <= 0) continue;

      const msgAsides = asides.filter((item) => item?.anchor_message_id === msgId);
      const hasDraftHere = Boolean(draft && draft.messageId === msgId);
      const hlKey = `${msgAsides.map((a) => `${a.id}:${a.id === openAsideId ? 1 : 0}:${a.quote || ""}`).join("\u001f")}|${hasDraftHere ? `${draft.occurrenceIndex ?? ""}:${draft.quote || ""}` : ""}`;

      const computedTops = new Map();
      let draftTop = null;

      if (proseEl.dataset.asideHlKey !== hlKey) {
        unwrapAsideMarks(proseEl);
        const markEntries = [];
        for (let i = 0; i < msgAsides.length; i += 1) {
          const aside = msgAsides[i];
          const occ = preferredOccurrences.has(aside.id) ? preferredOccurrences.get(aside.id) : null;
          const hit = findQuoteSegments(proseEl, aside.quote, occ);
          computedTops.set(aside.id, Math.max(0, measureSegmentTop(msgRect.top, hit)));
          if (hit?.segments) {
            const isActive = openAsideId === aside.id && !hasDraftHere;
            markEntries.push({
              segments: hit.segments,
              asideId: aside.id,
              isActive,
              isDraft: false,
              priority: isActive ? 1000 : i + 1,
            });
          }
        }
        if (hasDraftHere) {
          const occ = typeof draft.occurrenceIndex === "number" ? draft.occurrenceIndex : null;
          const hit = findQuoteSegments(proseEl, draft.quote, occ);
          draftTop = Math.max(0, measureSegmentTop(msgRect.top, hit));
          if (hit?.segments) {
            markEntries.push({
              segments: hit.segments,
              asideId: "",
              isActive: false,
              isDraft: true,
              priority: 2000,
            });
          }
        }
        applyNonOverlappingMarks(markEntries);
        proseEl.dataset.asideHlKey = hlKey;
      }

      const measureAsideTop = (asideId, quote, occ) => {
        if (asideId && computedTops.has(asideId)) return computedTops.get(asideId);
        if (!asideId && draftTop !== null) return draftTop;
        if (asideId) {
          const mark =
            proseEl.querySelector(`mark.chat-aside-hl[data-aside-id="${esc(asideId)}"]`) ||
            proseEl.querySelector(`mark.chat-aside-hl[data-aside-ids~="${esc(asideId)}"]`);
          if (mark) {
            const r = mark.getBoundingClientRect();
            if (r.width > 0 || r.height > 0) return Math.max(0, r.top - msgRect.top);
          }
        } else {
          const draftMark = proseEl.querySelector("mark.chat-aside-hl.is-draft");
          if (draftMark) {
            const r = draftMark.getBoundingClientRect();
            if (r.width > 0 || r.height > 0) return Math.max(0, r.top - msgRect.top);
          }
        }
        const hit = findQuoteSegments(proseEl, quote, occ);
        return Math.max(0, measureSegmentTop(msgRect.top, hit));
      };

      const markers = Array.from(layerEl.querySelectorAll(":scope > .chat-aside-marker"));
      const positionedMarkers = markers.map((el, idx) => {
        const asideId = el.dataset.asideId || "";
        const aside = findAside(asideId);
        const occ = aside && preferredOccurrences.has(aside.id) ? preferredOccurrences.get(aside.id) : null;
        return {
          el,
          idx,
          targetTop: aside ? measureAsideTop(aside.id, aside.quote, occ) : 0,
        };
      });
      positionedMarkers.sort((a, b) => a.targetTop - b.targetTop || a.idx - b.idx);

      const rightSpace = tlRight - msgRect.right;
      const markerInside = rightSpace < 18;
      let markerCursorY = -20;
      for (const item of positionedMarkers) {
        const top = Math.max(markerCursorY + 20, Math.round(item.targetTop));
        item.el.style.top = `${top}px`;
        item.el.classList.toggle("is-inside", markerInside);
        markerCursorY = top;
      }

      const popoverEl = layerEl.querySelector(":scope > .chat-aside-popover");
      if (!popoverEl) continue;

      const isDraftPopover = popoverEl.matches('[data-testid="chat-aside-draft"]');
      const popAsideId = isDraftPopover ? "" : popoverEl.dataset.asideId || "";
      const popAside = popAsideId ? findAside(popAsideId) : null;
      const popQuote = isDraftPopover ? draft?.quote || "" : popAside?.quote || "";
      const popOcc = isDraftPopover
        ? typeof draft?.occurrenceIndex === "number"
          ? draft.occurrenceIndex
          : null
        : popAside && preferredOccurrences.has(popAside.id)
          ? preferredOccurrences.get(popAside.id)
          : null;

      const popTop = Math.round(measureAsideTop(popAsideId, popQuote, popOcc));
      const inPureMargin = rightSpace >= 268;
      let cardW;
      let cardLeft;
      if (inPureMargin) {
        cardW = Math.min(320, Math.floor(rightSpace - 30));
        cardLeft = Math.round(msgRect.width + 22);
      } else {
        const pad = 10;
        cardW = Math.min(320, Math.max(160, Math.floor(tlWidth - pad * 2)));
        const rawLeft = tlRight - pad - cardW - msgRect.left;
        const minLeft = tlRect.left + pad - msgRect.left;
        cardLeft = Math.round(Math.max(minLeft, rawLeft));
      }
      popoverEl.style.top = `${popTop}px`;
      popoverEl.style.left = `${cardLeft}px`;
      popoverEl.style.width = `${cardW}px`;
      popoverEl.classList.toggle("is-overlay", !inPureMargin);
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
    if (openAsideId && !validIds.has(openAsideId)) openAsideId = "";
    for (const id of followUpDrafts.keys()) if (!validIds.has(id)) followUpDrafts.delete(id);
    for (const id of preferredOccurrences.keys()) if (!validIds.has(id)) preferredOccurrences.delete(id);
    if (draft && !getMessages().some((m) => m?.id === draft.messageId)) draft = null;
    hideTrigger();
  }

  function resolveEligibleProse(el, eligibleIds) {
    if (!el || !timelineEl?.contains(el) || el.closest(".chat-aside-layer")) return null;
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
    openAsideId = "";
    draft = {
      messageId: pendingSelection.messageId,
      quote: pendingSelection.quote,
      occurrenceIndex: pendingSelection.occurrenceIndex || 0,
      text: "",
    };
    hideTrigger();
    window.getSelection?.()?.removeAllRanges?.();
    rerender();
    const popEl = timelineEl?.querySelector('[data-testid="chat-aside-draft"]');
    scrollVerticallyIntoView(timelineEl, popEl);
    timelineEl?.querySelector('[data-testid="chat-aside-draft-input"]')?.focus({ preventScroll: true });
  }

  function openAsidePopover(asideId) {
    if (!asideId || !findAside(asideId)) return;
    draft = null;
    openAsideId = asideId;
    rerender();
    const cardEl = timelineEl?.querySelector(`[data-testid="chat-aside-card"][data-aside-id="${esc(asideId)}"]`);
    scrollVerticallyIntoView(timelineEl, cardEl);
  }

  function closeOpenPopover() {
    if (!openAsideId) return;
    openAsideId = "";
    rerender();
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
          if (saved) openAsideId = saved.id;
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
          if (saved) openAsideId = asideId;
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
          openAsideId = event.aside.id;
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
        if (openAsideId === aside.id) rerender();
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
        if (openAsideId === aside.id) {
          if (field === "content" && patchAssistantMsgDom(aside.id, msg)) return true;
          rerender();
        }
        return true;
      }
      case "aside_message_update": {
        if (!event.aside_id || !event.message) return false;
        const aside = findAside(event.aside_id);
        if (!aside) return true;
        const updated = upsertAsideMessage(aside, event.message);
        if (openAsideId === aside.id) {
          if (updated && patchAssistantMsgDom(aside.id, updated)) return true;
          rerender();
        }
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
      case "open-aside": {
        const sel = window.getSelection?.();
        if (sel && !sel.isCollapsed && String(sel.toString() || "").trim().length >= 2) return true;
        event?.stopPropagation?.();
        if (!asideId) return true;
        if (openAsideId === asideId && !draft) closeOpenPopover();
        else openAsidePopover(asideId);
        return true;
      }
      case "toggle-aside": {
        event?.stopPropagation?.();
        if (!asideId) return true;
        if (openAsideId === asideId && !draft) closeOpenPopover();
        else openAsidePopover(asideId);
        return true;
      }
      case "close-aside":
        event?.stopPropagation?.();
        closeOpenPopover();
        return true;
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
    el.style.height = "auto";
    el.style.height = `${Math.min(120, el.scrollHeight)}px`;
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
    if (target.matches("[data-aside-followup-input]")) {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeOpenPopover();
        return true;
      }
      if (isEnter) {
        event.preventDefault();
        event.stopPropagation();
        const asideId = target.dataset.asideFollowupInput;
        if (asideId) submitFollowUp(asideId);
        return true;
      }
    }
    return false;
  }

  function setMarkerHover(asideId, hovered) {
    if (!timelineEl || !asideId) return;
    for (const mark of timelineEl.querySelectorAll(
      `mark.chat-aside-hl[data-aside-id="${esc(asideId)}"], mark.chat-aside-hl[data-aside-ids~="${esc(asideId)}"]`
    )) {
      mark.classList.toggle("is-hover", hovered);
    }
  }

  const renderForMessage = (anchorMessageId) =>
    renderMessageAsidesHtml(anchorMessageId, { asides, openAsideId, draft, submittingIds, followUpDrafts });

  const listeners = [
    [triggerBtn, "mousedown", (e) => { e.preventDefault(); e.stopPropagation(); }],
    [triggerBtn, "click", (e) => { e.preventDefault(); e.stopPropagation(); openDraftFromPending(); }],
    [timelineEl, "mouseup", handleTimelineMouseUp],
    [timelineEl, "scroll", hideTrigger, { passive: true }],
    [timelineEl, "mouseover", (e) => {
      const marker = e.target?.closest?.(".chat-aside-marker");
      if (marker?.dataset?.asideId) setMarkerHover(marker.dataset.asideId, true);
    }],
    [timelineEl, "mouseout", (e) => {
      const marker = e.target?.closest?.(".chat-aside-marker");
      if (marker?.dataset?.asideId) setMarkerHover(marker.dataset.asideId, false);
    }],
    [document, "mousedown", (e) => {
      pointerDownInsidePopover = Boolean(e.target?.closest?.(".chat-aside-popover"));
      if (pendingSelection && !(e.target && (e.target === triggerBtn || triggerBtn.contains(e.target)))) {
        hideTrigger();
      }
    }],
    [document, "click", (e) => {
      const startedInPopover = pointerDownInsidePopover;
      pointerDownInsidePopover = false;
      if (startedInPopover || disposed || (!openAsideId && !draft)) return;
      const sel = window.getSelection?.();
      if (sel && !sel.isCollapsed && String(sel.toString() || "").trim().length >= 2) return;
      const target = e.target;
      if (
        target &&
        (target === triggerBtn ||
          triggerBtn.contains(target) ||
          target.closest?.(".chat-aside-popover, .chat-aside-marker, mark.chat-aside-hl"))
      ) {
        return;
      }
      if (openAsideId) {
        closeOpenPopover();
      } else if (draft && !String(draft.text || "").trim() && !submittingIds.has(DRAFT_SUBMIT_KEY)) {
        cancelDraft();
      }
    }],
    [document, "keydown", (e) => {
      if (e.key !== "Escape") return;
      if (pendingSelection) {
        hideTrigger();
      } else if (draft && !submittingIds.has(DRAFT_SUBMIT_KEY)) {
        cancelDraft();
      } else if (openAsideId) {
        closeOpenPopover();
      }
    }],
    [document, "selectionchange", () => {
      if (!pendingSelection) return;
      const sel = window.getSelection?.();
      if (!sel || sel.isCollapsed || String(sel.toString() || "").trim().length < 2) hideTrigger();
    }],
  ];
  for (const [el, evt, fn, opts] of listeners) el?.addEventListener(evt, fn, opts);

  let resizeObserver = null;
  let innerResizeObserver = null;
  if (timelineEl && typeof ResizeObserver === "function") {
    resizeObserver = new ResizeObserver(() => scheduleSyncLayout());
    resizeObserver.observe(timelineEl);
    innerResizeObserver = new ResizeObserver(() => scheduleSyncLayout());
  }

  function dispose() {
    disposed = true;
    if (layoutRafId && typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(layoutRafId);
      layoutRafId = 0;
    }
    resizeObserver?.disconnect();
    resizeObserver = null;
    innerResizeObserver?.disconnect();
    innerResizeObserver = null;
    observedInnerEl = null;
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
