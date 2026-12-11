const HL_SKIP_SELECTOR = "a, button, .md-mermaid-block, .md-code-header";

export function normalizeMatchText(text) {
  return String(text || "").replace(/\s+/g, " ").trim().toLowerCase();
}

function pickMatch(list, occurrenceIndex) {
  if (!list.length) return null;
  if (typeof occurrenceIndex === "number" && Number.isInteger(occurrenceIndex) && occurrenceIndex >= 0) {
    return list[Math.min(occurrenceIndex, list.length - 1)];
  }
  return list[0];
}

function collectHighlightableTextNodes(rootEl) {
  const nodes = [];
  const walker = document.createTreeWalker(rootEl, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  while (node) {
    const parent = node.parentElement;
    if (parent && !parent.closest(HL_SKIP_SELECTOR) && (node.nodeValue || "").length > 0) {
      nodes.push(node);
    }
    node = walker.nextNode();
  }
  return nodes;
}

function buildNormalizedTextIndex(nodes) {
  let flat = "";
  const charMap = [];
  let prevSpace = true;
  for (const node of nodes) {
    const raw = node.nodeValue || "";
    for (let i = 0; i < raw.length; i += 1) {
      const ch = raw[i];
      if (/\s/.test(ch)) {
        if (!prevSpace) {
          flat += " ";
          charMap.push({ node, offset: i });
          prevSpace = true;
        }
      } else {
        const low = ch.toLowerCase();
        for (let j = 0; j < low.length; j += 1) {
          flat += low[j];
          charMap.push({ node, offset: i });
        }
        prevSpace = false;
      }
    }
  }
  return { flat, charMap };
}

function findNormalizedMatchesInRoot(rootEl, normNeedle) {
  if (!rootEl || !normNeedle) return [];
  const nodes = collectHighlightableTextNodes(rootEl);
  if (nodes.length === 0) return [];
  const { flat, charMap } = buildNormalizedTextIndex(nodes);
  if (!flat) return [];
  const hits = [];
  let from = 0;
  while (from <= flat.length - normNeedle.length) {
    const idx = flat.indexOf(normNeedle, from);
    if (idx === -1) break;
    const endIdx = idx + normNeedle.length - 1;
    const segs = [];
    for (let k = idx; k <= endIdx; k += 1) {
      const entry = charMap[k];
      const last = segs[segs.length - 1];
      if (last && last.node === entry.node && entry.offset <= last.end) {
        last.end = Math.max(last.end, entry.offset + 1);
      } else {
        segs.push({ node: entry.node, start: entry.offset, end: entry.offset + 1 });
      }
    }
    if (segs.length > 0) hits.push(segs);
    from = idx + Math.max(1, normNeedle.length);
  }
  return hits;
}

export function countQuoteOccurrencesBeforeRange(proseEl, range, quote) {
  if (!proseEl || !range) return 0;
  const firstLine = String(quote || "")
    .split("\n")
    .map((line) => line.trim())
    .find(Boolean);
  const needle = normalizeMatchText(firstLine || quote);
  if (needle.length < 2) return 0;
  const nodes = collectHighlightableTextNodes(proseEl);
  let prefixRaw = "";
  for (const node of nodes) {
    try {
      const cmpStart = range.comparePoint(node, 0);
      if (cmpStart >= 0) {
        if (node === range.startContainer && range.startOffset > 0) {
          prefixRaw += (node.nodeValue || "").slice(0, range.startOffset);
        }
        break;
      }
      const len = (node.nodeValue || "").length;
      const cmpEnd = range.comparePoint(node, len);
      if (cmpEnd < 0) {
        prefixRaw += node.nodeValue || "";
      } else {
        prefixRaw += (node.nodeValue || "").slice(0, node === range.startContainer ? range.startOffset : len);
        break;
      }
    } catch {
      break;
    }
  }
  const prefixNorm = normalizeMatchText(prefixRaw);
  let count = 0;
  let pos = 0;
  while (pos <= prefixNorm.length - needle.length) {
    const hit = prefixNorm.indexOf(needle, pos);
    if (hit === -1) break;
    count += 1;
    pos = hit + needle.length;
  }
  return count;
}

export function findQuoteSegments(proseEl, quote, occurrenceIndex = null) {
  if (!proseEl) return null;
  const rawLines = String(quote || "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
  const firstLine = rawLines[0] || "";
  const normFull = normalizeMatchText(quote);
  const normFirst = normalizeMatchText(firstLine);
  if (!normFirst) return null;

  const blocks = Array.from(
    proseEl.querySelectorAll("p, li, pre, blockquote, h1, h2, h3, h4, h5, h6, tr, .md-code-block")
  ).filter((el) => !el.closest(".md-mermaid-block, .md-code-header"));
  const probes = [normFull, normFirst, normFirst.slice(0, 48), normFirst.slice(0, 20)].filter(
    (p, i, arr) => p.length >= 2 && arr.indexOf(p) === i
  );
  for (const probe of probes) {
    const matched = blocks.filter((el) => normalizeMatchText(el.textContent).includes(probe));
    const leafMatches = matched.filter((el) => !matched.some((other) => other !== el && el.contains(other)));
    const allSegHits = [];
    for (const block of leafMatches) {
      for (const segs of findNormalizedMatchesInRoot(block, probe)) {
        allSegHits.push({ segments: segs, blockEl: block });
      }
    }
    const chosenSeg = pickMatch(allSegHits, occurrenceIndex);
    if (chosenSeg) return chosenSeg;
    const wholeHits = findNormalizedMatchesInRoot(proseEl, probe);
    const chosenWhole = pickMatch(wholeHits, occurrenceIndex);
    if (chosenWhole) return { segments: chosenWhole, blockEl: null };
  }
  return null;
}

export function measureSegmentTop(baseTop, hit) {
  if (!hit) return 0;
  if (Array.isArray(hit.segments) && hit.segments.length > 0) {
    const first = hit.segments[0];
    try {
      const range = document.createRange();
      range.setStart(first.node, first.start);
      range.setEnd(first.node, first.end);
      const rects = range.getClientRects();
      const rect = rects.length > 0 ? rects[0] : range.getBoundingClientRect();
      if (rect && (rect.width > 0 || rect.height > 0)) return Math.max(0, rect.top - baseTop);
    } catch {}
  }
  if (hit.blockEl) {
    const rect = hit.blockEl.getBoundingClientRect();
    if (rect && (rect.width > 0 || rect.height > 0)) return Math.max(0, rect.top - baseTop);
  }
  return 0;
}

export function applyNonOverlappingMarks(entries) {
  const byNode = new Map();
  for (const entry of entries) {
    if (!Array.isArray(entry.segments)) continue;
    for (const seg of entry.segments) {
      if (!seg?.node?.parentNode) continue;
      const len = (seg.node.nodeValue || "").length;
      const start = Math.max(0, Math.min(len, seg.start));
      const end = Math.max(0, Math.min(len, seg.end));
      if (end <= start) continue;
      if (!byNode.has(seg.node)) byNode.set(seg.node, []);
      byNode.get(seg.node).push({
        start,
        end,
        asideId: entry.asideId || "",
        isActive: Boolean(entry.isActive),
        isDraft: Boolean(entry.isDraft),
        priority: entry.priority || 0,
      });
    }
  }

  for (const [node, spans] of byNode.entries()) {
    if (!node.parentNode) continue;
    const points = new Set();
    for (const sp of spans) {
      points.add(sp.start);
      points.add(sp.end);
    }
    const sortedPts = Array.from(points).sort((a, b) => a - b);
    const pieces = [];
    for (let i = 0; i < sortedPts.length - 1; i += 1) {
      const a = sortedPts[i];
      const b = sortedPts[i + 1];
      if (b <= a) continue;
      const covering = spans.filter((sp) => sp.start <= a && sp.end >= b);
      if (covering.length === 0) continue;
      covering.sort((x, y) => y.priority - x.priority);
      const top = covering[0];
      const ids = Array.from(new Set(covering.map((c) => c.asideId).filter(Boolean)));
      pieces.push({
        start: a,
        end: b,
        asideId: top.asideId || ids[0] || "",
        allIds: ids,
        isActive: covering.some((c) => c.isActive),
        isDraft: covering.some((c) => c.isDraft),
      });
    }
    for (let i = pieces.length - 1; i >= 0; i -= 1) {
      const piece = pieces[i];
      try {
        const range = document.createRange();
        range.setStart(node, piece.start);
        range.setEnd(node, piece.end);
        const mark = document.createElement("mark");
        mark.className = `chat-aside-hl${piece.isActive ? " is-active" : ""}${piece.isDraft ? " is-draft" : ""}`;
        if (piece.asideId) {
          mark.dataset.action = "open-aside";
          mark.dataset.asideId = piece.asideId;
          mark.dataset.asideIds = piece.allIds.join(" ");
          mark.dataset.testid = "chat-aside-hl";
        } else if (piece.isDraft) {
          mark.dataset.testid = "chat-aside-hl-draft";
        }
        range.surroundContents(mark);
      } catch {}
    }
  }
}

export function unwrapAsideMarks(proseEl) {
  if (!proseEl) return;
  const marks = proseEl.querySelectorAll("mark.chat-aside-hl");
  if (marks.length === 0) return;
  for (const mark of marks) {
    const parent = mark.parentNode;
    if (!parent) continue;
    while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
    parent.removeChild(mark);
  }
  proseEl.normalize();
}

export function scrollVerticallyIntoView(container, el) {
  if (!container || !el) return;
  const cRect = container.getBoundingClientRect();
  const eRect = el.getBoundingClientRect();
  const pad = 12;
  if (eRect.bottom > cRect.bottom - pad) {
    container.scrollTop += eRect.bottom - (cRect.bottom - pad);
  } else if (eRect.top < cRect.top + pad) {
    container.scrollTop -= cRect.top + pad - eRect.top;
  }
}
