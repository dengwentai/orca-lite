import { escapeHtml } from "./markdown.js";
import { getDocumentTheme } from "./ui_utils.js";

const MERMAID_SVG_CACHE = new Map();
const MERMAID_CACHE_MAX = 120;
let mermaidRenderSeq = 0;
let mermaidInitTheme = null;
let mermaidRenderChain = Promise.resolve();
let activeLightboxCleanup = null;
let activeLightboxOwner = null;

function setCachedMermaidSvg(key, svg) {
  if (MERMAID_SVG_CACHE.has(key)) {
    MERMAID_SVG_CACHE.delete(key);
  }
  MERMAID_SVG_CACHE.set(key, svg);
  while (MERMAID_SVG_CACHE.size > MERMAID_CACHE_MAX) {
    const oldestKey = MERMAID_SVG_CACHE.keys().next().value;
    MERMAID_SVG_CACHE.delete(oldestKey);
  }
}

function cleanupMermaidArtifacts(renderId) {
  if (typeof document === "undefined") {
    return;
  }
  for (const strayId of [renderId, `d${renderId}`]) {
    const stray = document.getElementById(strayId);
    if (stray && stray.parentElement === document.body) {
      stray.remove();
    }
  }
}

export function closeActiveImageLightbox(ownerId = null) {
  if (!activeLightboxCleanup) {
    return;
  }
  if (ownerId !== null && ownerId !== undefined && activeLightboxOwner !== ownerId) {
    return;
  }
  activeLightboxCleanup();
  activeLightboxCleanup = null;
  activeLightboxOwner = null;
}

export function openImageLightbox(src, filename = "Image", ownerId = null) {
  if (!src || typeof document === "undefined") {
    return;
  }
  closeActiveImageLightbox();

  const overlay = document.createElement("div");
  overlay.className = "image-lightbox-overlay";
  overlay.dataset.testid = "image-lightbox";
  overlay.setAttribute("role", "dialog");
  overlay.setAttribute("aria-modal", "true");
  overlay.setAttribute("aria-label", filename || "Image preview");
  overlay.innerHTML = `
    <div class="image-lightbox-card">
      <div class="image-lightbox-header">
        <span class="image-lightbox-filename mono">${escapeHtml(filename || "Image")}</span>
        <button
          type="button"
          class="image-lightbox-close"
          data-action="close-lightbox"
          data-testid="image-lightbox-close"
          title="Close (Esc)"
          aria-label="Close preview"
        >&times;</button>
      </div>
      <div class="image-lightbox-body">
        <img src="${escapeHtml(src)}" alt="${escapeHtml(filename || "Image")}" class="image-lightbox-img">
      </div>
    </div>
  `;

  const onKeyDown = (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeActiveImageLightbox();
    }
  };
  const onClick = (event) => {
    if (event.target === overlay || event.target.closest('[data-action="close-lightbox"]')) {
      closeActiveImageLightbox();
    }
  };

  overlay.addEventListener("click", onClick);
  document.addEventListener("keydown", onKeyDown, true);
  document.body.appendChild(overlay);

  activeLightboxOwner = ownerId ?? null;
  activeLightboxCleanup = () => {
    overlay.removeEventListener("click", onClick);
    document.removeEventListener("keydown", onKeyDown, true);
    overlay.remove();
  };
}

export class ChatMediaController {
  constructor({ getTheme, isDisposed, onRendered } = {}) {
    this.getTheme = typeof getTheme === "function" ? getTheme : () => getDocumentTheme();
    this.isDisposed = typeof isDisposed === "function" ? isDisposed : () => false;
    this.onRendered = typeof onRendered === "function" ? onRendered : null;
  }

  toggleMermaidSource(toggleBtn) {
    const block = toggleBtn ? toggleBtn.closest(".md-mermaid-block") : null;
    if (!block) {
      return;
    }
    const canvas = block.querySelector('[data-role="mermaid-canvas"]');
    const sourceEl = block.querySelector('[data-role="mermaid-source"]');
    if (!canvas || !sourceEl) {
      return;
    }
    const showingSource = !sourceEl.classList.contains("hidden");
    sourceEl.classList.toggle("hidden", showingSource);
    canvas.classList.toggle("hidden", !showingSource);
    toggleBtn.textContent = showingSource ? "Source" : "Diagram";
  }

  renderMermaidBlocks(rootEl) {
    if (!rootEl || this.isDisposed()) {
      return;
    }
    const currentTheme = this.getTheme() || getDocumentTheme();
    const mermaidApi =
      typeof window !== "undefined" &&
      window.mermaid &&
      typeof window.mermaid.render === "function"
        ? window.mermaid
        : null;
    const blocks = rootEl.querySelectorAll(".md-mermaid-block");
    if (blocks.length === 0) {
      return;
    }

    const pending = [];
    for (const block of blocks) {
      if (block.dataset.mermaidIncomplete === "1") {
        continue;
      }
      if (block.dataset.mermaidTheme === currentTheme && block.dataset.mermaidRendered === "1") {
        continue;
      }
      const source = block.dataset.mermaidSource || "";
      const canvas = block.querySelector('[data-role="mermaid-canvas"]');
      if (!canvas) {
        continue;
      }
      if (!source.trim()) {
        canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code></code></pre>`;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      const cacheKey = `${currentTheme}\0${source}`;
      const cachedSvg = MERMAID_SVG_CACHE.get(cacheKey);
      if (cachedSvg) {
        canvas.innerHTML = cachedSvg;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      if (!mermaidApi) {
        canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code>${escapeHtml(source)}</code></pre>`;
        block.dataset.mermaidTheme = currentTheme;
        block.dataset.mermaidRendered = "1";
        continue;
      }
      pending.push({ block, canvas, source, cacheKey, currentTheme });
    }

    if (pending.length > 0) {
      this.renderMermaidPending(mermaidApi, pending);
    }
  }

  renderMermaidPending(mermaidApi, pending) {
    mermaidRenderChain = mermaidRenderChain
      .then(async () => {
        for (const item of pending) {
          if (this.isDisposed() || !item.block.isConnected) {
            continue;
          }
          const activeTheme = this.getTheme() || getDocumentTheme();
          if (activeTheme !== item.currentTheme) {
            continue;
          }
          const cachedSvg = MERMAID_SVG_CACHE.get(item.cacheKey);
          if (cachedSvg) {
            item.canvas.innerHTML = cachedSvg;
            item.block.dataset.mermaidTheme = item.currentTheme;
            item.block.dataset.mermaidRendered = "1";
            continue;
          }
          const mermaidTheme = item.currentTheme === "light" ? "default" : "dark";
          if (mermaidInitTheme !== mermaidTheme && typeof mermaidApi.initialize === "function") {
            mermaidApi.initialize({
              startOnLoad: false,
              securityLevel: "strict",
              theme: mermaidTheme,
            });
            mermaidInitTheme = mermaidTheme;
          }
          const renderId = `orca-mmd-${++mermaidRenderSeq}`;
          try {
            const result = await mermaidApi.render(renderId, item.source);
            const svg = typeof result === "string" ? result : result && result.svg;
            if (!svg) {
              throw new Error("Empty mermaid SVG");
            }
            setCachedMermaidSvg(item.cacheKey, svg);
            if (
              !this.isDisposed() &&
              item.block.isConnected &&
              (this.getTheme() || getDocumentTheme()) === item.currentTheme
            ) {
              item.canvas.innerHTML = svg;
              item.block.dataset.mermaidTheme = item.currentTheme;
              item.block.dataset.mermaidRendered = "1";
              if (this.onRendered) {
                this.onRendered();
              }
            }
          } catch {
            cleanupMermaidArtifacts(renderId);
            if (!this.isDisposed() && item.block.isConnected) {
              item.canvas.innerHTML = `<pre class="md-pre md-mermaid-fallback"><code>${escapeHtml(item.source)}</code></pre>`;
              item.block.dataset.mermaidTheme = item.currentTheme;
              item.block.dataset.mermaidRendered = "1";
            }
          }
        }
      })
      .catch(() => {});
  }
}
