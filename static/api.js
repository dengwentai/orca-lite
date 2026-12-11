class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.name = "ApiError";
    this.status = status;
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
    throw new ApiError(response.status, message);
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

  getHealth({ refresh = false } = {}) {
    return request(refresh ? "/api/health?refresh=1" : "/api/health");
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

  createSession({
    worktree_id,
    agent_type,
    mode,
    permission_mode,
    model,
    provider_session_id,
    command,
    title,
    cols = 120,
    rows = 36,
    env,
  } = {}) {
    const body = { worktree_id, agent_type, cols, rows };
    if (mode) {
      body.mode = mode;
    }
    if (permission_mode) {
      body.permission_mode = permission_mode;
    }
    if (model) {
      body.model = model;
    }
    if (provider_session_id) {
      body.provider_session_id = provider_session_id;
    }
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

  updateSession(
    sessionId,
    { title, permission_mode, model, reasoning_effort, archived } = {}
  ) {
    const body = {};
    if (title !== undefined) {
      body.title = title;
    }
    if (permission_mode !== undefined) {
      body.permission_mode = permission_mode;
    }
    if (model !== undefined) {
      body.model = model;
    }
    if (reasoning_effort !== undefined) {
      body.reasoning_effort = reasoning_effort;
    }
    if (archived !== undefined) {
      body.archived = Boolean(archived);
    }
    return request(`/api/sessions/${encodeURIComponent(sessionId)}`, {
      method: "PATCH",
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

  listSessionCommands(sessionId, { refresh = false } = {}) {
    const qs = refresh ? "?refresh=1" : "";
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/commands${qs}`);
  },

  sendChatMessage(sessionId, { text = "", permission_mode, model, attachment_ids, queue_if_busy = false } = {}) {
    const body = { text };
    if (permission_mode) {
      body.permission_mode = permission_mode;
    }
    if (model) {
      body.model = model;
    }
    if (Array.isArray(attachment_ids) && attachment_ids.length > 0) {
      body.attachment_ids = attachment_ids;
    }
    if (queue_if_busy) {
      body.queue_if_busy = true;
    }
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/messages`, {
      method: "POST",
      body,
    });
  },

  queueChatMessage(sessionId, { text = "", attachment_ids, immediate_if_idle = true } = {}) {
    const body = { text, immediate_if_idle: Boolean(immediate_if_idle) };
    if (Array.isArray(attachment_ids) && attachment_ids.length > 0) {
      body.attachment_ids = attachment_ids;
    }
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/queue`, {
      method: "POST",
      body,
    });
  },

  removeQueuedMessage(sessionId, itemId) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(itemId)}`, {
      method: "DELETE",
    });
  },

  steerQueuedMessage(sessionId, itemId) {
    return request(
      `/api/sessions/${encodeURIComponent(sessionId)}/queue/${encodeURIComponent(itemId)}/steer`,
      { method: "POST", body: {} }
    );
  },

  resumeSessionQueue(sessionId) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/queue/resume`, {
      method: "POST",
      body: {},
    });
  },

  uploadSessionAttachment(sessionId, { filename, media_type, data_base64 } = {}) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/attachments`, {
      method: "POST",
      body: { filename, media_type, data_base64 },
    });
  },

  deleteAttachment(attachmentId) {
    return request(`/api/attachments/${encodeURIComponent(attachmentId)}`, {
      method: "DELETE",
    });
  },

  interruptSession(sessionId) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/interrupt`, {
      method: "POST",
      body: {},
    });
  },

  resolveApproval(sessionId, requestId, decision, { message = "", answers = null } = {}) {
    const body = { decision };
    if (message) {
      body.message = message;
    }
    if (answers !== null && answers !== undefined) {
      body.answers = answers;
    }
    return request(
      `/api/sessions/${encodeURIComponent(sessionId)}/approvals/${encodeURIComponent(requestId)}`,
      {
        method: "POST",
        body,
      }
    );
  },

  steerChatMessage(sessionId, { text = "", attachment_ids } = {}) {
    const body = { text };
    if (Array.isArray(attachment_ids) && attachment_ids.length > 0) {
      body.attachment_ids = attachment_ids;
    }
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/steer`, {
      method: "POST",
      body,
    });
  },

  rewindChatSession(sessionId, { message_id } = {}) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/rewind`, {
      method: "POST",
      body: { message_id },
    });
  },

  forkChatSession(sessionId, { turn_message_id, title } = {}) {
    const body = {};
    if (turn_message_id) {
      body.turn_message_id = turn_message_id;
    }
    if (title) {
      body.title = title;
    }
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/fork`, {
      method: "POST",
      body,
    });
  },

  createChatAside(sessionId, { message_id, quote = "", prompt = "" } = {}) {
    return request(`/api/sessions/${encodeURIComponent(sessionId)}/asides`, {
      method: "POST",
      body: {
        message_id: message_id ?? "",
        quote,
        prompt,
      },
    });
  },

  sendChatAsideMessage(sessionId, asideId, text) {
    return request(
      `/api/sessions/${encodeURIComponent(sessionId)}/asides/${encodeURIComponent(asideId)}/messages`,
      {
        method: "POST",
        body: { text },
      }
    );
  },

  deleteChatAside(sessionId, asideId) {
    return request(
      `/api/sessions/${encodeURIComponent(sessionId)}/asides/${encodeURIComponent(asideId)}`,
      {
        method: "DELETE",
      }
    );
  },

  listNativeSessions(worktreeId) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/native-sessions`);
  },

  importNativeSession(worktreeId, { agent_type, provider_session_id, title } = {}) {
    const body = { agent_type, provider_session_id };
    if (title) {
      body.title = title;
    }
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/native-sessions/import`, {
      method: "POST",
      body,
    });
  },

  listWorktreeFiles(worktreeId, { dir = "", q = "" } = {}) {
    const params = new URLSearchParams();
    if (dir) {
      params.set("dir", dir);
    }
    if (q) {
      params.set("q", q);
    }
    const qs = params.toString();
    const suffix = qs ? `?${qs}` : "";
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/files${suffix}`);
  },

  readWorktreeFile(worktreeId, path, { allowDir = false } = {}) {
    const params = new URLSearchParams();
    params.set("path", path);
    if (allowDir) {
      params.set("allow_dir", "1");
    }
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/file?${params.toString()}`);
  },

  viewExternalPath(absPath) {
    return request(`/api/fs/view?path=${encodeURIComponent(absPath)}`);
  },

  externalRawUrl(absPath, cacheBust = "") {
    const params = new URLSearchParams();
    params.set("path", absPath);
    if (cacheBust !== "" && cacheBust !== null && cacheBust !== undefined) {
      params.set("t", String(cacheBust));
    }
    return `/api/fs/raw?${params.toString()}`;
  },

  worktreeRawUrl(worktreeId, relPath, cacheBust = "") {
    const params = new URLSearchParams();
    params.set("path", relPath);
    if (cacheBust !== "" && cacheBust !== null && cacheBust !== undefined) {
      params.set("t", String(cacheBust));
    }
    return `/api/worktrees/${encodeURIComponent(worktreeId)}/file/raw?${params.toString()}`;
  },

  writeWorktreeFile(worktreeId, path, content) {
    return request(`/api/worktrees/${encodeURIComponent(worktreeId)}/file`, {
      method: "PUT",
      body: { path, content },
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
};
