from __future__ import annotations

from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit

from . import __version__, git_service
from .models import (
    DiffNote,
    NoteStatus,
    NotFoundError,
    OrcaError,
    SessionStatus,
    ValidationError,
)
from .pty_manager import DEFAULT_IDLE_THRESHOLD, PtyManager, detect_agents, format_pty_input
from .store import Store
from .websocket import EventHub, WebSocketError, accept_websocket, verify_origin

_MAX_BODY_BYTES = 2 * 1024 * 1024
_MUTATING_METHODS = frozenset({"POST", "DELETE", "PUT", "PATCH"})
_TOKEN_LOG_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)

_EXPOSED_GATEWAY_VARS = (
    "ANTHROPIC_BASE_URL",
    "OPENAI_BASE_URL",
    "OPENAI_API_BASE",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
)
_URL_GATEWAY_VARS = frozenset(
    {
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
    }
)
_REDACTED_GATEWAY_VARS = (
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
)

_MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".map": "application/json; charset=utf-8",
}


def _redact_url_userinfo(value: str) -> str:
    if not value:
        return ""
    parts = urlsplit(value)
    if "@" not in parts.netloc:
        return value
    hostport = parts.netloc.rsplit("@", 1)[1]
    return urlunsplit((parts.scheme, f"***@{hostport}", parts.path, parts.query, parts.fragment))


def inspect_gateway_env() -> Dict[str, str]:
    result: Dict[str, str] = {}
    for key in _EXPOSED_GATEWAY_VARS:
        raw_val = os.environ.get(key, "")
        result[key] = _redact_url_userinfo(raw_val) if key in _URL_GATEWAY_VARS else raw_val
    for key in _REDACTED_GATEWAY_VARS:
        result[key] = "***set***" if os.environ.get(key) else ""
    return result


def format_notes_block(notes: List[DiffNote]) -> str:
    lines = ["Review feedback:"]
    for note in notes:
        lines.append(f"- {note.file_path}:{note.line_number} ({note.side}): {note.body}")
    return "\n".join(lines)


def _parse_bool(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


class OrcaApp:
    def __init__(
        self,
        db_path: str,
        static_dir: str,
        auth_token: Optional[str] = None,
        auth_required: bool = True,
        use_tmux: Optional[bool] = None,
        idle_threshold: float = DEFAULT_IDLE_THRESHOLD,
        quiet: bool = False,
    ) -> None:
        self.store = Store(db_path)
        self.static_dir = Path(static_dir).resolve()
        self.auth_required = auth_required
        if auth_required:
            self.auth_token = auth_token or secrets.token_hex(16)
        else:
            self.auth_token = None
        self.quiet = quiet
        self.event_hub = EventHub()
        self.pty_manager = PtyManager(
            use_tmux=use_tmux,
            idle_threshold=idle_threshold,
            on_status_change=self._on_session_status,
        )

    def _on_session_status(
        self,
        session_id: str,
        worktree_id: str,
        status: SessionStatus,
        exit_code: Optional[int],
    ) -> None:
        self.event_hub.broadcast(
            {
                "type": "session_status",
                "session_id": session_id,
                "worktree_id": worktree_id,
                "status": status.value,
                "exit_code": exit_code,
            }
        )

    def broadcast_sessions_changed(self) -> None:
        self.event_hub.broadcast({"type": "sessions_changed"})

    def verify_token(self, candidate: Optional[str]) -> bool:
        if not self.auth_required:
            return True
        if not candidate or not self.auth_token:
            return False
        return hmac.compare_digest(candidate, self.auth_token)

    def hydrate_repo(self, repo_id: str) -> Dict[str, Any]:
        repo = self.store.get_repo(repo_id)
        if repo is None:
            raise NotFoundError(f"Repository not found: {repo_id}")
        if Path(repo.path).is_dir():
            try:
                live_wts = git_service.list_worktrees(repo.path)
                worktrees = self.store.sync_worktrees(repo.id, live_wts)
            except OrcaError:
                worktrees = self.store.list_worktrees(repo.id)
        else:
            worktrees = self.store.list_worktrees(repo.id)

        wt_dicts: List[Dict[str, Any]] = []
        for wt in worktrees:
            sessions = [
                self.pty_manager.summarize_record(rec)
                for rec in self.store.list_sessions(wt.id)
            ]
            item = wt.to_dict()
            item["dirty_count"] = git_service.get_dirty_count(wt.path)
            item["sessions"] = sessions
            wt_dicts.append(item)

        repo_dict = repo.to_dict()
        repo_dict["worktrees"] = wt_dicts
        return repo_dict

    def close(self) -> None:
        self.event_hub.close_all()
        self.pty_manager.shutdown_all()
        self.store.close()


class OrcaHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], app: OrcaApp) -> None:
        self.app = app
        super().__init__(server_address, OrcaRequestHandler)


class OrcaRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: OrcaHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        if not self.server.app.quiet:
            rendered = (format % args) if args else format
            scrubbed = _TOKEN_LOG_RE.sub(r"\1***", rendered)
            super().log_message("%s", scrubbed)

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def _app(self) -> OrcaApp:
        return self.server.app

    def _verify_origin(self) -> bool:
        return verify_origin(self.headers.get("Origin"), self.headers.get("Host"))

    def _extract_token(self, allow_query: bool, query: Dict[str, List[str]]) -> Optional[str]:
        header_token = self.headers.get("X-Orca-Token")
        if header_token:
            return header_token.strip()
        cookie_header = self.headers.get("Cookie")
        if cookie_header:
            cookie: SimpleCookie = SimpleCookie()
            try:
                cookie.load(cookie_header)
            except Exception:
                cookie = SimpleCookie()
            morsel = cookie.get("orca_session")
            if morsel is not None and morsel.value:
                return morsel.value
        if allow_query:
            tokens = query.get("token")
            if tokens and tokens[0]:
                return tokens[0]
        return None

    def _is_authenticated(self, allow_query: bool, query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if not app.auth_required:
            return True
        return app.verify_token(self._extract_token(allow_query, query))

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("Invalid Content-Length header") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValidationError("Request body size out of bounds")
        if length == 0:
            return {}
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValidationError("Content-Type must be application/json", status_code=415)
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError("Invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON body must be an object")
        return parsed

    def _serve_static(self, raw_path: str) -> None:
        static_root = self._app().static_dir
        decoded = unquote(raw_path)
        if "\x00" in decoded:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
            return
        if decoded in ("", "/"):
            rel = "index.html"
        else:
            rel = decoded.lstrip("/")
            if rel.startswith("static/"):
                rel = rel[len("static/"):]
            if not rel:
                rel = "index.html"
        segments = [seg for seg in rel.replace("\\", "/").split("/") if seg]
        if any(seg in (".", "..") for seg in segments):
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
            return

        candidate = (static_root / rel).resolve()
        if candidate != static_root and static_root not in candidate.parents:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        content = candidate.read_bytes()
        mime = _MIME_OVERRIDES.get(candidate.suffix.lower())
        if mime is None:
            guessed, _ = mimetypes.guess_type(str(candidate))
            mime = guessed or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _handle_ws_session(self, session_id: str) -> None:
        app = self._app()
        live = app.pty_manager.get(session_id)
        rec = app.store.get_session(session_id) if live is None else None
        if live is None and rec is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Session not found: {session_id}"})
            return
        if live is None and rec is not None:
            live = app.pty_manager.reattach_session(rec)
        try:
            ws = accept_websocket(
                self.connection,
                self.rfile,
                self.headers.get("Upgrade", ""),
                self.headers.get("Sec-WebSocket-Key", ""),
                origin=self.headers.get("Origin"),
                host=self.headers.get("Host"),
            )
        except WebSocketError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self.close_connection = True
        if live is None:
            ws.send_json({"type": "status", "status": SessionStatus.EXITED.value, "exit_code": None})
            try:
                while ws.recv_message() is not None:
                    pass
            finally:
                ws.close(1000)
            return

        live.subscribe(ws)
        try:
            while True:
                raw_msg = ws.recv_message()
                if raw_msg is None:
                    break
                try:
                    msg = json.loads(raw_msg)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_type = msg.get("type")
                if msg_type == "input":
                    data = msg.get("data")
                    if isinstance(data, str):
                        try:
                            live.write_input(data)
                        except ValidationError:
                            pass
                elif msg_type == "resize":
                    cols = msg.get("cols")
                    rows = msg.get("rows")
                    if (
                        isinstance(cols, int)
                        and not isinstance(cols, bool)
                        and isinstance(rows, int)
                        and not isinstance(rows, bool)
                    ):
                        live.resize(cols, rows)
        finally:
            live.unsubscribe(ws)
            ws.close(1000)

    def _handle_ws_events(self) -> None:
        app = self._app()
        try:
            ws = accept_websocket(
                self.connection,
                self.rfile,
                self.headers.get("Upgrade", ""),
                self.headers.get("Sec-WebSocket-Key", ""),
                origin=self.headers.get("Origin"),
                host=self.headers.get("Host"),
            )
        except WebSocketError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self.close_connection = True
        app.event_hub.subscribe(ws)
        try:
            while ws.recv_message() is not None:
                pass
        finally:
            app.event_hub.unsubscribe(ws)
            ws.close(1000)

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        query = parse_qs(parsed.query)
        app = self._app()

        if raw_path.startswith("/ws/"):
            if not self._verify_origin():
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin WebSocket forbidden"})
                return
            if method != "GET":
                self.close_connection = True
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                return
            if not self._is_authenticated(allow_query=True, query=query):
                self.close_connection = True
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return
            parts = [p for p in raw_path.split("/") if p]
            if parts == ["ws", "events"]:
                self._handle_ws_events()
                return
            if len(parts) == 3 and parts[0] == "ws" and parts[1] == "sessions":
                self._handle_ws_session(unquote(parts[2]))
                return
            self.close_connection = True
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            return

        if method in _MUTATING_METHODS and not self._verify_origin():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Cross-origin request forbidden"})
            return

        if not raw_path.startswith("/api/"):
            if method != "GET":
                self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "Method not allowed"})
                return
            self._serve_static(raw_path)
            return

        if raw_path == "/api/auth/status" and method == "GET":
            self._send_json(
                HTTPStatus.OK,
                {
                    "auth_required": app.auth_required,
                    "authenticated": self._is_authenticated(allow_query=False, query=query),
                },
            )
            return

        if raw_path == "/api/auth/login" and method == "POST":
            body = self._read_json_body()
            token = body.get("token")
            if app.auth_required:
                if not isinstance(token, str) or not app.verify_token(token):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid token"})
                    return
                cookie_val = f"orca_session={app.auth_token}; HttpOnly; SameSite=Strict; Path=/"
                self._send_json(HTTPStatus.OK, {"ok": True}, [("Set-Cookie", cookie_val)])
                return
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if not self._is_authenticated(allow_query=False, query=query):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
            return

        parts = [unquote(p) for p in raw_path.split("/") if p]
        self._dispatch_api(method, parts, query)

    def _dispatch_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> None:
        app = self._app()

        if parts == ["api", "health"] and method == "GET":
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "version": __version__,
                    "tmux_available": bool(app.pty_manager.use_tmux),
                    "detected_agents": [a.to_dict() for a in detect_agents()],
                    "gateway_env": inspect_gateway_env(),
                },
            )
            return

        if parts == ["api", "repos"] and method == "GET":
            repos = [app.hydrate_repo(r.id) for r in app.store.list_repos()]
            self._send_json(HTTPStatus.OK, {"repos": repos})
            return

        if parts == ["api", "repos"] and method == "POST":
            body = self._read_json_body()
            path = body.get("path")
            if not isinstance(path, str) or not path.strip():
                raise ValidationError("Repository path is required")
            info = git_service.inspect_repo(path)
            repo = app.store.upsert_repo(info["name"], info["path"], info["default_branch"])
            live_wts = git_service.list_worktrees(repo.path)
            app.store.sync_worktrees(repo.id, live_wts)
            self._send_json(HTTPStatus.CREATED, {"repo": app.hydrate_repo(repo.id)})
            return

        if len(parts) == 3 and parts[:2] == ["api", "repos"] and method == "DELETE":
            repo_id = parts[2]
            repo = app.store.get_repo(repo_id)
            if repo is None:
                raise NotFoundError(f"Repository not found: {repo_id}")
            for wt in app.store.list_worktrees(repo_id):
                for rec in app.store.list_sessions(wt.id):
                    app.pty_manager.terminate_session(
                        rec.id, kill_tmux=True, tmux_session=rec.tmux_session
                    )
                app.pty_manager.terminate_for_worktree(wt.id, kill_tmux=True)
            app.store.delete_repo(repo_id)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 4 and parts[:2] == ["api", "repos"] and parts[3] == "worktrees" and method == "POST":
            repo_id = parts[2]
            repo = app.store.get_repo(repo_id)
            if repo is None:
                raise NotFoundError(f"Repository not found: {repo_id}")
            body = self._read_json_body()
            branch = body.get("branch")
            if not isinstance(branch, str) or not branch.strip():
                raise ValidationError("Branch is required")
            base_ref = body.get("base_ref") if isinstance(body.get("base_ref"), str) else "HEAD"
            name = body.get("name") if isinstance(body.get("name"), str) else None
            created = git_service.create_worktree(repo.path, branch, base_ref=base_ref, name=name)
            wt = app.store.create_worktree_record(
                repo_id=repo.id,
                name=created["name"],
                path=created["path"],
                branch=created["branch"],
                is_main=False,
            )
            wt_dict = wt.to_dict()
            wt_dict["dirty_count"] = 0
            wt_dict["sessions"] = []
            self._send_json(HTTPStatus.CREATED, {"worktree": wt_dict})
            return

        if len(parts) == 3 and parts[:2] == ["api", "worktrees"] and method == "DELETE":
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            if wt.is_main:
                raise ValidationError("Cannot remove the main worktree")
            repo = app.store.get_repo(wt.repo_id)
            if repo is None:
                raise NotFoundError(f"Repository not found: {wt.repo_id}")
            force = _parse_bool(query.get("force", [None])[0], default=False)
            if not force and Path(wt.path).is_dir():
                if git_service.get_status(wt.path)["files"]:
                    raise ValidationError("Worktree has uncommitted changes; pass force=true to remove")
            for rec in app.store.list_sessions(wt.id):
                app.pty_manager.terminate_session(
                    rec.id, kill_tmux=True, tmux_session=rec.tmux_session
                )
            app.pty_manager.terminate_for_worktree(wt.id, kill_tmux=True)
            git_service.remove_worktree(repo.path, wt.path, force=force)
            app.store.delete_worktree(wt.id)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if parts == ["api", "sessions"] and method == "GET":
            sessions = [app.pty_manager.summarize_record(rec) for rec in app.store.list_sessions()]
            self._send_json(HTTPStatus.OK, {"sessions": sessions})
            return

        if parts == ["api", "sessions"] and method == "POST":
            body = self._read_json_body()
            wt_id = body.get("worktree_id")
            if not isinstance(wt_id, str) or not wt_id.strip():
                raise ValidationError("worktree_id is required")
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            agent_type = "shell" if body.get("agent_type") is None else body.get("agent_type")
            if not isinstance(agent_type, str):
                raise ValidationError("Invalid agent_type")
            command = body.get("command")
            if command is not None and not isinstance(command, str):
                raise ValidationError("command must be a string")
            title = body.get("title")
            if title is not None and not isinstance(title, str):
                raise ValidationError("title must be a string")
            cols = 120 if body.get("cols") is None else body.get("cols")
            rows = 36 if body.get("rows") is None else body.get("rows")
            if isinstance(cols, bool) or isinstance(rows, bool) or not isinstance(cols, int) or not isinstance(rows, int):
                raise ValidationError("cols and rows must be integers")
            env_overrides = body.get("env")
            if env_overrides is not None and not isinstance(env_overrides, dict):
                raise ValidationError("env must be an object")

            live = app.pty_manager.create_session(
                worktree_id=wt.id,
                cwd=wt.path,
                agent_type=agent_type,
                command_override=command,
                title=title,
                cols=cols,
                rows=rows,
                env_overrides=env_overrides,
            )
            try:
                app.store.create_session(live.record)
            except Exception:
                app.pty_manager.terminate_session(live.record.id, kill_tmux=True)
                raise
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.CREATED, {"session": live.summary()})
            return

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "DELETE":
            sid = parts[2]
            db_rec = app.store.get_session(sid)
            existed_live = app.pty_manager.get(sid) is not None
            if db_rec is None and not existed_live:
                raise NotFoundError(f"Session not found: {sid}")
            kill_tmux = _parse_bool(query.get("kill_tmux", [None])[0], default=True)
            app.pty_manager.terminate_session(
                sid,
                kill_tmux=kill_tmux,
                tmux_session=db_rec.tmux_session if db_rec is not None else None,
            )
            app.store.delete_session(sid)
            app.broadcast_sessions_changed()
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "input" and method == "POST":
            sid = parts[2]
            body = self._read_json_body()
            text = body.get("text")
            if not isinstance(text, str):
                raise ValidationError("text must be a string")
            submit = bool(body.get("submit", False))
            if app.pty_manager.get(sid) is None:
                rec = app.store.get_session(sid)
                if rec is not None:
                    app.pty_manager.reattach_session(rec)
            payload = format_pty_input(text, submit=submit)
            app.pty_manager.write_input(sid, payload)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        if len(parts) == 5 and parts[:2] == ["api", "worktrees"] and parts[3] == "git":
            wt_id = parts[2]
            action = parts[4]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")

            if action == "status" and method == "GET":
                self._send_json(HTTPStatus.OK, git_service.get_status(wt.path))
                return
            if action == "diff" and method == "GET":
                path_param = query.get("path", [None])[0]
                staged = _parse_bool(query.get("staged", [None])[0], default=False)
                self._send_json(
                    HTTPStatus.OK,
                    git_service.get_diff(wt.path, path=path_param, staged=staged),
                )
                return
            if action == "stage" and method == "POST":
                body = self._read_json_body()
                if body.get("all"):
                    git_service.stage_all(wt.path)
                else:
                    path_val = body.get("path")
                    if not isinstance(path_val, str) or not path_val.strip():
                        raise ValidationError("path is required unless all is true")
                    git_service.stage_file(wt.path, path_val)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if action == "unstage" and method == "POST":
                body = self._read_json_body()
                path_val = body.get("path")
                if not isinstance(path_val, str) or not path_val.strip():
                    raise ValidationError("path is required")
                git_service.unstage_file(wt.path, path_val)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if action == "commit" and method == "POST":
                body = self._read_json_body()
                message = body.get("message")
                if not isinstance(message, str) or not message.strip():
                    raise ValidationError("Commit message is required")
                commit_hash = git_service.commit(wt.path, message)
                self._send_json(HTTPStatus.OK, {"ok": True, "commit_hash": commit_hash})
                return

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "notes":
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            if method == "GET":
                notes = [n.to_dict() for n in app.store.list_notes(wt.id)]
                self._send_json(HTTPStatus.OK, {"notes": notes})
                return
            if method == "POST":
                body = self._read_json_body()
                file_path = body.get("file_path")
                line_number = body.get("line_number")
                side = "new" if body.get("side") is None else body.get("side")
                note_body = body.get("body")
                if not isinstance(file_path, str) or not file_path.strip():
                    raise ValidationError("file_path is required")
                clean_path = git_service.validate_worktree_path(wt.path, file_path)
                if not isinstance(line_number, int) or isinstance(line_number, bool) or line_number < 1:
                    raise ValidationError("line_number must be a positive integer")
                if side not in ("new", "old"):
                    raise ValidationError("side must be 'new' or 'old'")
                if not isinstance(note_body, str) or not note_body.strip():
                    raise ValidationError("body is required")
                note = app.store.create_note(wt.id, clean_path, line_number, side, note_body.strip())
                self._send_json(HTTPStatus.CREATED, {"note": note.to_dict()})
                return

        if (
            len(parts) == 5
            and parts[:2] == ["api", "worktrees"]
            and parts[3] == "notes"
            and parts[4] == "send"
            and method == "POST"
        ):
            wt_id = parts[2]
            wt = app.store.get_worktree(wt_id)
            if wt is None:
                raise NotFoundError(f"Worktree not found: {wt_id}")
            body = self._read_json_body()
            session_id = body.get("session_id")
            if not isinstance(session_id, str) or not session_id.strip():
                raise ValidationError("session_id is required")
            note_ids = body.get("note_ids")
            if note_ids is not None and not isinstance(note_ids, list):
                raise ValidationError("note_ids must be a list or null")
            submit = bool(body.get("submit", False))

            open_notes = [
                n for n in app.store.list_notes(wt.id) if n.status == NoteStatus.OPEN.value
            ]
            if note_ids is not None:
                wanted = {str(nid) for nid in note_ids}
                selected = [n for n in open_notes if n.id in wanted]
            else:
                selected = open_notes
            if not selected:
                raise ValidationError("No open notes to send")

            sent_text = format_notes_block(selected)
            if app.pty_manager.get(session_id) is None:
                rec = app.store.get_session(session_id)
                if rec is not None:
                    app.pty_manager.reattach_session(rec)
            payload = format_pty_input(sent_text, submit=submit)
            app.pty_manager.write_input(session_id, payload)
            app.store.mark_notes_sent([n.id for n in selected])
            self._send_json(HTTPStatus.OK, {"ok": True, "sent_text": sent_text})
            return

        if len(parts) == 3 and parts[:2] == ["api", "notes"] and method == "DELETE":
            note_id = parts[2]
            if not app.store.delete_note(note_id):
                raise NotFoundError(f"Note not found: {note_id}")
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _safe_handle(self, method: str) -> None:
        try:
            self._dispatch(method)
        except OrcaError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
        except BrokenPipeError:
            pass
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_GET(self) -> None:
        self._safe_handle("GET")

    def do_POST(self) -> None:
        self._safe_handle("POST")

    def do_PUT(self) -> None:
        self._safe_handle("PUT")

    def do_PATCH(self) -> None:
        self._safe_handle("PATCH")

    def do_DELETE(self) -> None:
        self._safe_handle("DELETE")
