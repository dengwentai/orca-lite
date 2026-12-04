import { api } from "./api.js";

function fallbackCopyText(text) {
  if (typeof document === "undefined" || !document.body) {
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
  } catch {}
  ta.remove();
}

export function copyTextToClipboard(text) {
  const value = String(text ?? "");
  if (typeof navigator !== "undefined" && navigator.clipboard && navigator.clipboard.writeText) {
    return navigator.clipboard.writeText(value).catch(() => {
      fallbackCopyText(value);
    });
  }
  fallbackCopyText(value);
  return Promise.resolve();
}

export function readBoolPref(key, fallback = false) {
  try {
    const raw = window.localStorage.getItem(key);
    return raw === null ? fallback : raw === "1";
  } catch {
    return fallback;
  }
}

export function writeBoolPref(key, value) {
  try {
    window.localStorage.setItem(key, value ? "1" : "0");
  } catch {}
}

export function readJsonStorage(key, fallback = null) {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) {
      return fallback;
    }
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : fallback;
  } catch {
    return fallback;
  }
}

export function writeJsonStorage(key, value) {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {}
}

export function getDocumentTheme() {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "light"
    ? "light"
    : "dark";
}

export function compactModelLabel(modelId, { maxLen = 22, slug = false } = {}) {
  const raw = String(modelId || "").trim();
  if (!raw) {
    return "";
  }
  const claudeMatch = raw.match(/claude-([a-z]+)-(\d+)(?:-(\d+))?/i);
  if (claudeMatch) {
    const family = claudeMatch[1].toLowerCase();
    const ver = claudeMatch[3] ? `${claudeMatch[2]}.${claudeMatch[3]}` : claudeMatch[2];
    return slug
      ? `${family}-${ver}`
      : `${family.charAt(0).toUpperCase()}${family.slice(1)} ${ver}`;
  }
  return raw.length > maxLen ? `${raw.slice(0, Math.max(1, maxLen - 2))}..` : raw;
}

export function formatRelativeTime(timestamp) {
  if (!timestamp) {
    return "";
  }
  let ms = 0;
  if (typeof timestamp === "number") {
    ms = timestamp > 1e12 ? timestamp : timestamp * 1000;
  } else {
    ms = Date.parse(String(timestamp));
  }
  if (!Number.isFinite(ms) || ms <= 0) {
    return "";
  }
  const diffSec = Math.max(0, Math.floor((Date.now() - ms) / 1000));
  if (diffSec < 60) {
    return "now";
  }
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) {
    return `${mins}m`;
  }
  const hours = Math.floor(mins / 60);
  if (hours < 24) {
    return `${hours}h`;
  }
  const days = Math.floor(hours / 24);
  return `${days}d`;
}

export function formatAgentLabel(agentType, { full = false, fallback = "" } = {}) {
  const raw = String(agentType || "").trim();
  if (!raw) {
    return fallback;
  }
  const lower = raw.toLowerCase();
  if (lower === "claude") {
    return full ? "Claude Code" : "Claude";
  }
  if (lower === "codex") {
    return "Codex";
  }
  if (lower === "shell") {
    return "Shell";
  }
  return raw;
}

function computeWsBackoffMs(attempt, { baseMs = 1000, maxMs = 15000 } = {}) {
  const safeAttempt = Math.max(0, Number(attempt || 0));
  return Math.min(baseMs * 2 ** safeAttempt, maxMs);
}

async function probeWsFailureRecovery({
  isAborted = null,
  sessionId = "",
  apiClient = api,
} = {}) {
  const aborted = () => typeof isAborted === "function" && Boolean(isAborted());
  if (aborted() || !apiClient) {
    return { status: "aborted" };
  }
  let authStatus = null;
  try {
    authStatus = await apiClient.getAuthStatus();
  } catch (err) {
    if (err && err.status === 401) {
      return { status: "unauthorized" };
    }
    return { status: "unreachable" };
  }
  if (aborted()) {
    return { status: "aborted" };
  }
  if (authStatus && authStatus.auth_required && !authStatus.authenticated) {
    return { status: "unauthorized" };
  }
  if (sessionId && typeof apiClient.listSessions === "function") {
    let sessionsRes = null;
    try {
      sessionsRes = await apiClient.listSessions();
    } catch (err) {
      if (err && err.status === 401) {
        return { status: "unauthorized" };
      }
      return { status: "unreachable" };
    }
    if (aborted()) {
      return { status: "aborted" };
    }
    const exists = (sessionsRes.sessions || []).some((s) => s.id === sessionId);
    if (!exists) {
      return { status: "missing" };
    }
  }
  return { status: "ok" };
}

export function createWsReconnectController({
  baseDelayMs = 1000,
  maxDelayMs = 15000,
  probeAfterAttempts = 3,
  sessionId = "",
  apiClient = api,
  isAborted = null,
  onReconnect,
  onSchedule = null,
  onUnauthorized = null,
  onSessionMissing = null,
  onStop = null,
}) {
  let attempt = 0;
  let consecutiveFailedOpens = 0;
  let timerId = null;
  let disposed = false;
  let generation = 0;

  const isStopped = () => disposed || (typeof isAborted === "function" && Boolean(isAborted()));

  const clearTimer = () => {
    if (timerId !== null) {
      window.clearTimeout(timerId);
      timerId = null;
    }
  };

  const scheduleNext = (gen) => {
    if (isStopped() || gen !== generation) {
      return;
    }
    const delay = computeWsBackoffMs(attempt, { baseMs: baseDelayMs, maxMs: maxDelayMs });
    attempt += 1;
    if (typeof onSchedule === "function") {
      onSchedule(delay, attempt);
    }
    clearTimer();
    timerId = window.setTimeout(() => {
      timerId = null;
      if (isStopped() || gen !== generation) {
        return;
      }
      onReconnect();
    }, delay);
  };

  return {
    get attempt() {
      return attempt;
    },
    clearTimer,
    onOpen() {
      generation += 1;
      attempt = 0;
      consecutiveFailedOpens = 0;
      clearTimer();
    },
    reset() {
      generation += 1;
      attempt = 0;
      consecutiveFailedOpens = 0;
      clearTimer();
    },
    dispose() {
      disposed = true;
      generation += 1;
      attempt = 0;
      consecutiveFailedOpens = 0;
      clearTimer();
    },
    async handleClose({ didOpen = false, code = 1006 } = {}) {
      if (isStopped()) {
        return;
      }
      const gen = generation;
      const didIncrement = !didOpen && code !== 1000;
      if (didIncrement) {
        consecutiveFailedOpens += 1;
      }
      const shouldProbe =
        didIncrement &&
        probeAfterAttempts > 0 &&
        consecutiveFailedOpens >= probeAfterAttempts &&
        consecutiveFailedOpens % probeAfterAttempts === 0;
      if (shouldProbe) {
        if (typeof onSchedule === "function") {
          onSchedule(null, attempt);
        }
        const outcome = await probeWsFailureRecovery({
          isAborted: () => isStopped() || gen !== generation,
          sessionId,
          apiClient,
        });
        if (isStopped() || gen !== generation || outcome.status === "aborted") {
          return;
        }
        if (outcome.status === "unauthorized") {
          clearTimer();
          if (typeof onStop === "function") {
            onStop("unauthorized");
          }
          if (typeof onUnauthorized === "function") {
            onUnauthorized();
          }
          return;
        }
        if (outcome.status === "missing") {
          clearTimer();
          if (typeof onStop === "function") {
            onStop("missing");
          }
          if (typeof onSessionMissing === "function") {
            onSessionMissing(sessionId);
          }
          return;
        }
      }
      scheduleNext(gen);
    },
  };
}

export function createManagedWebSocket({
  buildUrl,
  onOpen = null,
  onMessage = null,
  onClose = null,
  onStateChange = null,
  onUnauthorized = null,
  onGone = null,
  isDisposed = null,
  maxFailedOpens = 3,
  sessionId = "",
  apiClient = api,
  baseDelayMs = 1000,
  maxDelayMs = 15000,
}) {
  let ws = null;
  let disposed = false;
  let hasOpenedOnce = false;

  const isAborted = () => disposed || (typeof isDisposed === "function" && Boolean(isDisposed()));

  const setState = (nextState) => {
    if (typeof onStateChange === "function") {
      onStateChange(nextState);
    }
  };

  const reconnect = createWsReconnectController({
    baseDelayMs,
    maxDelayMs,
    probeAfterAttempts: maxFailedOpens,
    sessionId,
    apiClient,
    isAborted,
    onReconnect: () => connect(),
    onSchedule: () => setState("reconnecting"),
    onUnauthorized,
    onSessionMissing: onGone,
    onStop: () => setState("closed"),
  });

  function connect() {
    if (isAborted()) {
      return;
    }
    reconnect.clearTimer();
    if (ws && ws.readyState <= WebSocket.OPEN) {
      return;
    }

    const isReconnect = reconnect.attempt > 0;
    setState(isReconnect ? "reconnecting" : "connecting");

    let didOpen = false;
    const url = typeof buildUrl === "function" ? buildUrl() : String(buildUrl || "");
    const socket = new WebSocket(url);
    ws = socket;

    socket.onopen = () => {
      if (isAborted() || ws !== socket) {
        socket.close();
        return;
      }
      const wasOpenedOnce = hasOpenedOnce;
      didOpen = true;
      hasOpenedOnce = true;
      reconnect.onOpen();
      setState("connected");
      if (typeof onOpen === "function") {
        onOpen({ isReconnect, wasOpenedOnce });
      }
    };

    socket.onmessage = (event) => {
      if (isAborted() || ws !== socket) {
        return;
      }
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch {
        return;
      }
      if (typeof onMessage === "function") {
        onMessage(msg);
      }
    };

    socket.onerror = () => {};

    socket.onclose = (event) => {
      if (ws !== socket) {
        return;
      }
      ws = null;
      if (isAborted()) {
        return;
      }
      if (event.code === 4001 || event.code === 1008) {
        setState("closed");
        if (typeof onUnauthorized === "function") {
          onUnauthorized(event);
        }
        return;
      }
      if (event.code === 4004) {
        setState("closed");
        if (typeof onGone === "function") {
          onGone(sessionId || event);
        }
        return;
      }
      if (typeof onClose === "function" && onClose(event, { didOpen }) === false) {
        setState("closed");
        return;
      }
      reconnect.handleClose({ didOpen, code: event.code });
    };
  }

  function sendJson(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }

  function disconnect() {
    reconnect.reset();
    hasOpenedOnce = false;
    if (ws) {
      const socket = ws;
      ws = null;
      try {
        socket.close(1000);
      } catch {}
    }
  }

  function dispose() {
    disposed = true;
    reconnect.dispose();
    if (ws) {
      const socket = ws;
      ws = null;
      try {
        socket.close(1000);
      } catch {}
    }
  }

  function reset() {
    reconnect.reset();
    hasOpenedOnce = false;
  }

  return {
    connect,
    disconnect,
    dispose,
    reset,
    sendJson,
    isOpen: () => Boolean(ws && ws.readyState === WebSocket.OPEN),
  };
}
