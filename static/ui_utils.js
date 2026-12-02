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

export function computeWsBackoffMs(attempt, { baseMs = 500, maxMs = 5000 } = {}) {
  const safeAttempt = Math.max(0, Number(attempt || 0));
  return Math.min(baseMs * 2 ** safeAttempt, maxMs);
}

export async function checkWsFailureRecovery(
  failedOpens,
  maxOpens,
  onUnauthorized,
  { isAborted = null, sessionId = "", onSessionMissing = null, apiClient = api } = {}
) {
  if (failedOpens < maxOpens) {
    return false;
  }
  const aborted = () => typeof isAborted === "function" && Boolean(isAborted());
  if (aborted() || !apiClient) {
    return true;
  }
  try {
    const authStatus = await apiClient.getAuthStatus();
    if (aborted()) {
      return true;
    }
    if (authStatus && authStatus.auth_required && !authStatus.authenticated) {
      if (typeof onUnauthorized === "function") {
        onUnauthorized();
      }
      return true;
    }
  } catch {
    return true;
  }
  if (sessionId && typeof onSessionMissing === "function" && typeof apiClient.listSessions === "function") {
    try {
      const sessionsRes = await apiClient.listSessions();
      if (aborted()) {
        return true;
      }
      const exists = (sessionsRes.sessions || []).some((s) => s.id === sessionId);
      if (!exists) {
        onSessionMissing(sessionId);
      }
    } catch {}
  }
  return true;
}
