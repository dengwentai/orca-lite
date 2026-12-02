import { escapeHtml } from "./markdown.js";

export class TurnRailController {
  constructor({ railEl, ticksEl, popoverEl, timelineEl, isFoldOpen, onPinnedChange } = {}) {
    this.railEl = railEl || null;
    this.ticksEl = ticksEl || null;
    this.popoverEl = popoverEl || null;
    this.timelineEl = timelineEl || null;
    this.isFoldOpen = typeof isFoldOpen === "function" ? isFoldOpen : () => false;
    this.onPinnedChange = typeof onPinnedChange === "function" ? onPinnedChange : null;

    this.turns = [];
    this.activeTurnId = "";
    this.lastRailSignature = "";
    this.programmaticScrollUntil = 0;
    this.scrollSpyRaf = null;
    this.highlightTimer = null;
    this.disposed = false;

    this.cancelProgrammaticScroll = () => {
      this.programmaticScrollUntil = 0;
    };
    if (this.timelineEl) {
      this.timelineEl.addEventListener("wheel", this.cancelProgrammaticScroll, { passive: true });
      this.timelineEl.addEventListener("touchstart", this.cancelProgrammaticScroll, { passive: true });
      this.timelineEl.addEventListener("pointerdown", this.cancelProgrammaticScroll, { passive: true });
    }
  }

  isProgrammaticScrolling() {
    return performance.now() < this.programmaticScrollUntil;
  }

  setActiveTurnHighlight(turnId) {
    this.activeTurnId = turnId || "";
    if (!this.railEl) {
      return;
    }
    const ticks = this.railEl.querySelectorAll(".chat-turn-tick");
    for (const tick of ticks) {
      const isActive = tick.dataset.turnId === this.activeTurnId;
      tick.classList.toggle("active", isActive);
      tick.setAttribute("aria-current", isActive ? "true" : "false");
    }
    const items = this.railEl.querySelectorAll(".chat-turn-anchor-item");
    for (const item of items) {
      const isActive = item.dataset.turnId === this.activeTurnId;
      item.classList.toggle("active", isActive);
      item.setAttribute("aria-current", isActive ? "true" : "false");
    }
  }

  scheduleScrollSpy() {
    if (this.disposed || this.scrollSpyRaf !== null) {
      return;
    }
    this.scrollSpyRaf = window.requestAnimationFrame(() => {
      this.scrollSpyRaf = null;
      this.syncActiveTurnFromScroll();
    });
  }

  syncActiveTurnFromScroll() {
    if (this.disposed || !this.timelineEl || this.turns.length === 0) {
      return;
    }
    if (this.isProgrammaticScrolling()) {
      return;
    }
    const turnEls = this.timelineEl.querySelectorAll(".chat-turn[data-turn-id]");
    if (turnEls.length === 0) {
      return;
    }
    const distanceFromBottom =
      this.timelineEl.scrollHeight - this.timelineEl.scrollTop - this.timelineEl.clientHeight;
    let activeId = turnEls[0].dataset.turnId || "";
    if (distanceFromBottom <= 16 && this.timelineEl.scrollTop > 0) {
      activeId = turnEls[turnEls.length - 1].dataset.turnId || activeId;
    } else {
      const timelineTop = this.timelineEl.getBoundingClientRect().top;
      for (const el of turnEls) {
        const topDelta = el.getBoundingClientRect().top - timelineTop;
        if (topDelta <= 56) {
          activeId = el.dataset.turnId || activeId;
        } else {
          break;
        }
      }
    }
    if (activeId !== this.activeTurnId) {
      this.setActiveTurnHighlight(activeId);
    }
  }

  jumpToTurn(turnId) {
    if (this.disposed || !this.timelineEl || !turnId) {
      return;
    }
    const targetEl = this.timelineEl.querySelector(`.chat-turn[data-turn-id="${CSS.escape(turnId)}"]`);
    if (!targetEl) {
      return;
    }
    const timelineRect = this.timelineEl.getBoundingClientRect();
    const targetRect = targetEl.getBoundingClientRect();
    const maxScroll = Math.max(0, this.timelineEl.scrollHeight - this.timelineEl.clientHeight);
    const targetTop = Math.min(
      maxScroll,
      Math.max(0, this.timelineEl.scrollTop + (targetRect.top - timelineRect.top) - 12)
    );
    if (this.onPinnedChange) {
      this.onPinnedChange(maxScroll - targetTop < 24);
    }
    this.programmaticScrollUntil = performance.now() + 700;
    this.timelineEl.scrollTo({ top: targetTop, behavior: "smooth" });
    this.setActiveTurnHighlight(turnId);

    for (const prev of this.timelineEl.querySelectorAll(".chat-turn.is-turn-highlight")) {
      prev.classList.remove("is-turn-highlight");
    }
    targetEl.classList.add("is-turn-highlight");
    if (this.highlightTimer) {
      window.clearTimeout(this.highlightTimer);
    }
    this.highlightTimer = window.setTimeout(() => {
      this.highlightTimer = null;
      targetEl.classList.remove("is-turn-highlight");
    }, 950);
  }

  render(turns) {
    this.turns = Array.isArray(turns) ? turns : [];
    if (!this.railEl || !this.ticksEl || !this.popoverEl) {
      return;
    }
    if (this.turns.length === 0) {
      this.railEl.classList.add("hidden");
      this.ticksEl.innerHTML = "";
      this.popoverEl.innerHTML = "";
      this.activeTurnId = "";
      this.lastRailSignature = "";
      return;
    }

    this.railEl.classList.remove("hidden");
    const validIds = new Set(this.turns.map((t) => t.id));
    if (!this.activeTurnId || !validIds.has(this.activeTurnId)) {
      this.activeTurnId = this.turns[this.turns.length - 1].id;
    }

    let totalFoldable = 0;
    let expandedFoldable = 0;
    for (const turn of this.turns) {
      for (const fid of turn.foldableIds) {
        totalFoldable += 1;
        if (this.isFoldOpen(fid, turn.isActiveTurn)) {
          expandedFoldable += 1;
        }
      }
    }

    const railSignature = [
      totalFoldable > 0 ? (expandedFoldable > 0 ? "c" : "e") : "n",
      ...this.turns.map(
        (t) => `${t.id}\x1f${t.index}\x1f${t.anchorLabel}\x1f${t.isActiveTurn ? 1 : 0}\x1f${t.totalIntermediateSteps}`
      ),
    ].join("\x1e");

    if (railSignature === this.lastRailSignature) {
      this.setActiveTurnHighlight(this.activeTurnId);
      return;
    }
    this.lastRailSignature = railSignature;

    const prevListEl = this.popoverEl.querySelector(".chat-turn-popover-list");
    const prevListScrollTop = prevListEl ? prevListEl.scrollTop : 0;
    const prevTicksScrollTop = this.ticksEl.scrollTop;
    const activeEl = typeof document !== "undefined" ? document.activeElement : null;
    const restoreToggleAllFocus = Boolean(
      activeEl &&
        this.popoverEl.contains(activeEl) &&
        activeEl.matches('[data-action="toggle-all-turn-steps"]')
    );

    const toggleAllBtnHtml =
      totalFoldable > 0
        ? `<button
            type="button"
            class="chat-turn-popover-action"
            data-action="toggle-all-turn-steps"
            data-expand="${expandedFoldable > 0 ? "0" : "1"}"
            data-testid="chat-turn-toggle-all-btn"
          >${expandedFoldable > 0 ? "Collapse all" : "Expand all"}</button>`
        : "";

    this.ticksEl.innerHTML = this.turns
      .map((turn) => {
        const isActive = turn.id === this.activeTurnId;
        const statusCls = turn.isActiveTurn ? " is-running" : "";
        const title = `#${turn.index} ${turn.anchorLabel}`;
        return `
          <button
            type="button"
            class="chat-turn-tick${isActive ? " active" : ""}${statusCls}"
            data-action="jump-turn"
            data-turn-id="${escapeHtml(turn.id)}"
            data-turn-index="${turn.index}"
            data-testid="chat-turn-tick"
            title="${escapeHtml(title)}"
            aria-label="${escapeHtml(title)}"
            aria-current="${isActive ? "true" : "false"}"
          ><span class="chat-turn-tick-bar"></span></button>
        `;
      })
      .join("");

    const listHtml = this.turns
      .map((turn) => {
        const isActive = turn.id === this.activeTurnId;
        const metaText = turn.isActiveTurn
          ? "Running"
          : turn.totalIntermediateSteps > 0
            ? `${turn.totalIntermediateSteps} ${turn.totalIntermediateSteps === 1 ? "step" : "steps"}`
            : "";
        return `
          <button
            type="button"
            class="chat-turn-anchor-item${isActive ? " active" : ""}${turn.isActiveTurn ? " is-running" : ""}"
            data-action="jump-turn"
            data-turn-id="${escapeHtml(turn.id)}"
            data-turn-index="${turn.index}"
            data-testid="chat-turn-anchor-item"
            aria-current="${isActive ? "true" : "false"}"
          >
            <span class="chat-turn-anchor-num mono">${turn.index}</span>
            <span class="chat-turn-anchor-label">${escapeHtml(turn.anchorLabel)}</span>
            ${metaText ? `<span class="chat-turn-anchor-meta">${escapeHtml(metaText)}</span>` : ""}
          </button>
        `;
      })
      .join("");

    this.popoverEl.innerHTML = `
      <div class="chat-turn-popover-header">
        <span class="chat-turn-popover-title">Turns (${this.turns.length})</span>
        ${toggleAllBtnHtml}
      </div>
      <div class="chat-turn-popover-list">${listHtml}</div>
    `;

    this.ticksEl.scrollTop = prevTicksScrollTop;
    const nextListEl = this.popoverEl.querySelector(".chat-turn-popover-list");
    if (nextListEl && prevListScrollTop > 0) {
      nextListEl.scrollTop = prevListScrollTop;
    }
    if (restoreToggleAllFocus) {
      const nextBtn = this.popoverEl.querySelector('[data-action="toggle-all-turn-steps"]');
      if (nextBtn) {
        nextBtn.focus();
      }
    }
  }

  dispose() {
    this.disposed = true;
    if (this.timelineEl && this.cancelProgrammaticScroll) {
      this.timelineEl.removeEventListener("wheel", this.cancelProgrammaticScroll);
      this.timelineEl.removeEventListener("touchstart", this.cancelProgrammaticScroll);
      this.timelineEl.removeEventListener("pointerdown", this.cancelProgrammaticScroll);
    }
    if (this.scrollSpyRaf !== null) {
      window.cancelAnimationFrame(this.scrollSpyRaf);
      this.scrollSpyRaf = null;
    }
    if (this.highlightTimer) {
      window.clearTimeout(this.highlightTimer);
      this.highlightTimer = null;
    }
  }
}
