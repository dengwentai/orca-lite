export class ApiError extends Error {
  constructor(status, message, payload = null) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

let unauthorizedHandler = null;

export function setUnauthorizedHandler(fn) {
  unauthorizedHandler = fn;
}

export function buildWsUrl(path) {
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${window.location.host}${path}`;
}

async function request(path, options = {}) {
  const { method = "GET", body, skipAuthRedirect = false } = options;
  const headers = { Accept: "application/json" };
  let encodedBody;

  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    encodedBody = JSON.stringify(body);
  }

  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: encodedBody,
      credentials: "same-origin",
    });
  } catch (err) {
    throw new ApiError(0, `Network error: ${err.message || "server unreachable"}`);
  }

  const rawText = await response.text();
  let data = null;
  if (rawText) {
    try {
      data = JSON.parse(rawText);
    } catch {
      data = { error: rawText };
    }
  }

  if (!response.ok) {
    if (response.status === 401 && !skipAuthRedirect && unauthorizedHandler) {
      unauthorizedHandler();
    }
    const message =
      (data && (data.error || data.message || data.detail)) ||
      `Request failed (${response.status})`;
    throw new ApiError(response.status, message, data);
  }

  return data || {};
}

export const api = {
  getAuthStatus() {
    return request("/api/auth/status", { skipAuthRedirect: true });
  },

  login(token) {
    return request("/api/auth/login", {
      method: "POST",
      body: { token },
      skipAuthRedirect: true,
    });
  },

  getHealth() {
    return request("/api/health");
  },

  listRepos() {
    return request("/api/repos");
  },

  addRepo(path) {
    return request("/api/repos", {
      method: "POST",
      body: { path },
    });
  },

  removeRepo(repoId) {
    return request(`/api/repos/${encodeURIComponent(repoId)}`, {
      method: "DELETE",
    });
  },

  createWorktree(repoId, { branch, base_ref = "HEAD", name } = {}) {
    const body = { branch, base_ref };
    if (name) {
      body.name = name;
    }
    return request(`/api/repos/${encodeURIComponent(repoId)}/worktrees`, {
      method: "POST",
      body,
    });
  },

  removeWorktree(worktreeId, force = false) {
    const qs = force ? "?force=true" : "?force=false";
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}${qs}`, {
      method: "DELETE",
    });
  },

  listSessions() {
    return request("/api/sessions");
  },

  createSession({ worktree_id, agent_type, command, title, cols = 120, rows = 36, env } = {}) {
    const body = { worktree_id, agent_type, cols, rows };
    if (command) {
      body.command = command;
    }
    if (title) {
      body.title = title;
    }
    if (env && Object.keys(env).length > 0) {
      body.env = env;
    }
    return request("/api/sessions", {
      method: "POST",
      body,
    });
  },

  deleteSession(sessionId, killTmux = true) {
    const qs = killTmux ? "?kill_tmux=true" : "?kill_tmux=false";
    return request(`/api/sessions/${encodeURIComponent(sessionId)}${qs}`, {
      method: "DELETE",
    });
  },

  sendSessionInput(sessionId, text, submit = false) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/input`, {
      method: "POST",
      body: { text, submit },
    });
  },

  getGitStatus(worktreeId) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/git/status`);
  },

  getGitDiff(worktreeId, { path = "", staged = false } = {}) {
    const params = new URLSearchParams();
    if (path) {
      params.set("path", path);
    }
    params.set("staged", staged ? "true" : "false");
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/git/diff?${params.toString()}`);
  },

  stageFiles(worktreeId, { path = null, all = false } = {}) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/git/stage`, {
      method: "POST",
      body: { path, all },
    });
  },

  unstageFile(worktreeId, path) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/git/unstage`, {
      method: "POST",
      body: { path },
    });
  },

  commitChanges(worktreeId, message) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/git/commit`, {
      method: "POST",
      body: { message },
    });
  },

  listNotes(worktreeId) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/notes`);
  },

  createNote(worktreeId, { file_path, line_number, side = "new", body }) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/notes`, {
      method: "POST",
      body: { file_path, line_number, side, body },
    });
  },

  deleteNote(noteId) {
    return request(`/api/notes/${encodeURIComponent(noteId)}`, {
      method: "DELETE",
    });
  },

  sendNotes(worktreeId, { session_id, note_ids = null, submit = false }) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/notes/send`, {
      method: "POST",
      body: { session_id, note_ids, submit },
    });
  },
};
