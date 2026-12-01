import { api, buildWsUrl } from "./api.js";

const MAX_CONSECUTIVE_FAILED_OPENS = 3;

const DARK_TERM_THEME = {
  background: "#111111",
  foreground: "#ededed",
  cursor: "#ededed",
  cursorAccent: "#111111",
  selectionBackground: "rgba(255, 255, 255, 0.22)",
  selectionForeground: "#ffffff",
  black: "#171717",
  red: "#f87171",
  green: "#4ade80",
  yellow: "#facc15",
  blue: "#60a5fa",
  magenta: "#c084fc",
  cyan: "#22d3ee",
  white: "#e5e5e5",
  brightBlack: "#737373",
  brightRed: "#fca5a5",
  brightGreen: "#86efac",
  brightYellow: "#fde047",
  brightBlue: "#93c5fd",
  brightMagenta: "#d8b4fe",
  brightCyan: "#67e8f9",
  brightWhite: "#ffffff",
};

const LIGHT_TERM_THEME = {
  background: "#ffffff",
  foreground: "#171717",
  cursor: "#171717",
  cursorAccent: "#ffffff",
  selectionBackground: "rgba(23, 23, 23, 0.16)",
  selectionForeground: "#0a0a0a",
  black: "#171717",
  red: "#dc2626",
  green: "#15803d",
  yellow: "#a16207",
  blue: "#1d4ed8",
  magenta: "#7e22ce",
  cyan: "#0e7490",
  white: "#525252",
  brightBlack: "#737373",
  brightRed: "#ef4444",
  brightGreen: "#16a34a",
  brightYellow: "#ca8a04",
  brightBlue: "#2563eb",
  brightMagenta: "#9333ea",
  brightCyan: "#0891b2",
  brightWhite: "#0a0a0a",
};

function resolveTermTheme(themeName) {
  return themeName === "light" ? LIGHT_TERM_THEME : DARK_TERM_THEME;
}

function getDocumentTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function decodeBase64ToBytes(base64) {
  const binary = window.atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return bytes;
}

function createFitAddon() {
  const FitCtor = window.FitAddon && (window.FitAddon.FitAddon || window.FitAddon);
  if (typeof FitCtor !== "function") {
    throw new Error("FitAddon global is unavailable");
  }
  return new FitCtor();
}

export class TerminalPane {
  constructor(sessionId, { onStatus, onConnectionState, onAuthExpired, onSessionMissing, theme } = {}) {
    this.sessionId = sessionId;
    this.onStatus = onStatus || null;
    this.onConnectionState = onConnectionState || null;
    this.onAuthExpired = onAuthExpired || null;
    this.onSessionMissing = onSessionMissing || null;
    this.connectionState = "connecting";
    this.sessionStatus = "idle";
    this.disposed = false;
    this.opened = false;
    this.reconnectAttempt = 0;
    this.consecutiveFailedOpens = 0;
    this.reconnectTimer = null;
    this.fitTimer = null;
    this.resetBeforeNextOutput = false;
    this.lastCols = 0;
    this.lastRows = 0;
    this.ws = null;
    this.resizeObserver = null;

    this.hostEl = document.createElement("div");
    this.hostEl.className = "xterm-mount";

    if (typeof window.Terminal !== "function") {
      throw new Error("xterm Terminal global is unavailable");
    }

    this.term = new window.Terminal({
      theme: resolveTermTheme(theme || getDocumentTheme()),
      fontFamily: 'ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, "DejaVu Sans Mono", monospace',
      fontSize: 13,
      lineHeight: 1.28,
      scrollback: 5000,
      cursorBlink: false,
      cursorStyle: "block",
      convertEol: false,
      allowProposedApi: false,
    });

    this.fitAddon = createFitAddon();
    this.term.loadAddon(this.fitAddon);

    this.dataDisposable = this.term.onData((data) => {
      this.sendJson({ type: "input", data });
    });

    this.connect();
  }

  setTheme(themeName) {
    if (this.disposed || !this.term) {
      return;
    }
    this.term.options.theme = resolveTermTheme(themeName);
  }

  mount(container) {
    if (this.disposed || !container) {
      return;
    }

    if (this.hostEl.parentElement !== container) {
      container.replaceChildren(this.hostEl);
    }

    if (!this.opened) {
      this.term.open(this.hostEl);
      this.opened = true;
    }

    if (this.resizeObserver) {
      this.resizeObserver.disconnect();
    }

    this.resizeObserver = new ResizeObserver(() => {
      this.scheduleFit();
    });
    this.resizeObserver.observe(container);
    this.scheduleFit();
  }

  scheduleFit() {
    if (this.disposed) {
      return;
    }
    if (this.fitTimer) {
      window.clearTimeout(this.fitTimer);
    }
    this.fitTimer = window.setTimeout(() => {
      this.fitTimer = null;
      this.fit();
    }, 35);
  }

  fit() {
    if (this.disposed || !this.opened) {
      return;
    }
    const rect = this.hostEl.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) {
      return;
    }
    try {
      this.fitAddon.fit();
    } catch {
      return;
    }
    const cols = this.term.cols;
    const rows = this.term.rows;
    if (cols > 0 && rows > 0 && (cols !== this.lastCols || rows !== this.lastRows)) {
      this.lastCols = cols;
      this.lastRows = rows;
      this.sendJson({ type: "resize", cols, rows });
    }
  }

  focus() {
    if (!this.disposed && this.opened) {
      this.term.focus();
    }
  }

  setConnectionState(nextState) {
    this.connectionState = nextState;
    if (this.onConnectionState) {
      this.onConnectionState(this.sessionId, nextState);
    }
  }

  sendJson(payload) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(payload));
    }
  }

  connect() {
    if (this.disposed) {
      return;
    }
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }

    const isReconnect = this.reconnectAttempt > 0;
    this.setConnectionState(isReconnect ? "reconnecting" : "connecting");

    let didOpen = false;
    const ws = new WebSocket(buildWsUrl(`/ws/sessions/${encodeURIComponent(this.sessionId)}`));
    this.ws = ws;

    ws.onopen = () => {
      if (this.disposed || this.ws !== ws) {
        ws.close();
        return;
      }
      didOpen = true;
      this.resetBeforeNextOutput = isReconnect;
      this.reconnectAttempt = 0;
      this.consecutiveFailedOpens = 0;
      this.setConnectionState("connected");
      if (this.opened) {
        this.lastCols = 0;
        this.lastRows = 0;
        this.fit();
      }
    };

    ws.onmessage = (event) => {
      if (this.disposed || this.ws !== ws) {
        return;
      }
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }

      if (msg.type === "output" && typeof msg.data === "string") {
        if (this.resetBeforeNextOutput) {
          this.term.reset();
          this.resetBeforeNextOutput = false;
        }
        try {
          const bytes = decodeBase64ToBytes(msg.data);
          this.term.write(bytes);
        } catch {
          this.term.write(msg.data);
        }
        return;
      }

      if (msg.type === "status") {
        this.sessionStatus = msg.status || "idle";
        if (this.onStatus) {
          this.onStatus(this.sessionId, this.sessionStatus, msg.exit_code ?? null);
        }
      }
    };

    ws.onerror = () => {};

    ws.onclose = (event) => {
      if (this.disposed || this.ws !== ws) {
        return;
      }
      this.ws = null;

      if (event.code === 4001 || event.code === 4004 || event.code === 1008) {
        this.setConnectionState("closed");
        return;
      }
      if (this.sessionStatus === "exited" && event.code === 1000) {
        this.setConnectionState("closed");
        return;
      }

      if (!didOpen && event.code === 1006) {
        this.consecutiveFailedOpens += 1;
        if (this.consecutiveFailedOpens >= MAX_CONSECUTIVE_FAILED_OPENS) {
          this.handleFailedOpensCap();
          return;
        }
      }

      const delay = Math.min(500 * 2 ** this.reconnectAttempt, 5000);
      this.reconnectAttempt += 1;
      this.setConnectionState("reconnecting");
      this.reconnectTimer = window.setTimeout(() => {
        this.connect();
      }, delay);
    };
  }

  async handleFailedOpensCap() {
    this.setConnectionState("closed");
    if (this.disposed) {
      return;
    }
    try {
      const authStatus = await api.getAuthStatus();
      if (this.disposed) {
        return;
      }
      if (authStatus.auth_required && !authStatus.authenticated) {
        if (this.onAuthExpired) {
          this.onAuthExpired();
        }
        return;
      }
    } catch {
      return;
    }
    try {
      const sessionsRes = await api.listSessions();
      if (this.disposed) {
        return;
      }
      const exists = (sessionsRes.sessions || []).some((s) => s.id === this.sessionId);
      if (!exists && this.onSessionMissing) {
        this.onSessionMissing(this.sessionId);
      }
    } catch {}
  }

  dispose() {
    this.disposed = true;
    if (this.reconnectTimer) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.fitTimer) {
      window.clearTimeout(this.fitTimer);
      this.fitTimer = null;
    }
    if (this.resizeObserver) {
      this.resizeObserver.disconnect();
      this.resizeObserver = null;
    }
    if (this.ws) {
      try {
        this.ws.close(1000);
      } catch {}
      this.ws = null;
    }
    if (this.dataDisposable) {
      this.dataDisposable.dispose();
    }
    this.term.dispose();
    this.hostEl.remove();
  }
}

export class TerminalManager {
  constructor(callbacks = {}) {
    this.callbacks = callbacks;
    this.panes = new Map();
    this.theme = getDocumentTheme();
  }

  setTheme(themeName) {
    const next = themeName === "light" ? "light" : "dark";
    this.theme = next;
    for (const pane of this.panes.values()) {
      pane.setTheme(next);
    }
  }

  ensure(sessionId) {
    let pane = this.panes.get(sessionId);
    if (!pane) {
      pane = new TerminalPane(sessionId, { ...this.callbacks, theme: this.theme });
      this.panes.set(sessionId, pane);
    }
    return pane;
  }

  mount(sessionId, container) {
    const pane = this.ensure(sessionId);
    pane.mount(container);
    return pane;
  }

  focus(sessionId) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      pane.focus();
    }
  }

  fitVisible(sessionIds) {
    for (const sid of sessionIds) {
      const pane = this.panes.get(sid);
      if (pane) {
        pane.scheduleFit();
      }
    }
  }

  getEstimatedDimensions() {
    for (const pane of this.panes.values()) {
      if (pane.opened && pane.term.cols > 0 && pane.term.rows > 0) {
        return { cols: pane.term.cols, rows: pane.term.rows };
      }
    }
    return { cols: 120, rows: 36 };
  }

  dispose(sessionId) {
    const pane = this.panes.get(sessionId);
    if (pane) {
      pane.dispose();
      this.panes.delete(sessionId);
    }
  }

  prune(validSessionIds) {
    const keep = new Set(validSessionIds);
    for (const sid of Array.from(this.panes.keys())) {
      if (!keep.has(sid)) {
        this.dispose(sid);
      }
    }
  }

  disposeAll() {
    for (const pane of this.panes.values()) {
      pane.dispose();
    }
    this.panes.clear();
  }
}
