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
