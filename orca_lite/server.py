from __future__ import annotations

import hashlib
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__, file_service, git_service
from .app import OrcaApp, inspect_gateway_env, parse_bool
from .attachments import MAX_ATTACHMENT_BODY_BYTES
from .chat import discover_native_sessions, discover_slash_commands
from .models import (
    OrcaError,
    SessionStatus,
    ValidationError,
    normalize_permission_mode,
    validate_attachment_ids,
    validate_model,
    validate_provider_session_id,
    validate_reasoning_effort,
)
from .websocket import WebSocketConnection, WebSocketError, accept_websocket, verify_origin

__all__ = [
    "OrcaApp",
    "OrcaHTTPServer",
    "OrcaRequestHandler",
    "inspect_gateway_env",
]

_MAX_JSON_BODY_BYTES = 1 * 1024 * 1024
_MUTATING_METHODS = frozenset({"POST", "DELETE", "PUT", "PATCH"})
_TOKEN_LOG_RE = re.compile(r"([?&]token=)[^&\s\"']+", re.IGNORECASE)
_RAW_IMAGE_HEADERS = [
    ("X-Content-Type-Options", "nosniff"),
    ("Content-Security-Policy", "default-src 'none'; sandbox"),
]

_MIME_OVERRIDES = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".map": "application/json; charset=utf-8",
}


def _etag_matches(header_value: Optional[str], current_etag: str) -> bool:
    if not header_value:
        return False
    for raw_tag in header_value.split(","):
        tag = raw_tag.strip()
        if not tag:
            continue
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == current_etag:
            return True
    return False


def _req_str(
    body: Dict[str, Any],
    key: str,
    *,
    error: Optional[str] = None,
    strip: bool = False,
) -> str:
    val = body.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValidationError(error or f"{key} is required")
    return val.strip() if strip else val


def _opt_str(
    body: Dict[str, Any],
    key: str,
    *,
    default: Optional[str] = None,
    error: Optional[str] = None,
    strip: bool = False,
) -> Optional[str]:
    val = body.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValidationError(error or f"{key} must be a string")
    return val.strip() if strip else val


def _opt_bool(body: Dict[str, Any], key: str, *, default: bool = False) -> bool:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValidationError(f"{key} must be a boolean")
    return val


def _opt_no_null_str(
    body: Dict[str, Any],
    key: str,
    *,
    default: Optional[str] = None,
    strip: bool = False,
    non_empty: bool = False,
) -> Optional[str]:
    val = body.get(key)
    if val is None:
        return default
    if not isinstance(val, str) or "\x00" in val or (non_empty and not val.strip()):
        qualifier = "non-empty string" if non_empty else "string"
        raise ValidationError(f"{key} must be a {qualifier} without null bytes")
    return val.strip() if strip else val


def _validate_approval_answers(raw: Any) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValidationError("answers must be an object")
    cleaned: Dict[str, Any] = {}
    for key, val in raw.items():
        if not isinstance(key, str):
            raise ValidationError("answers keys must be strings")
        if val is None:
            continue
        if isinstance(val, str):
            cleaned[key] = val
        elif isinstance(val, list):
            items: List[str] = []
            for item in val:
                if item is None:
                    continue
                if not isinstance(item, str):
                    raise ValidationError("answers list items must be strings")
                items.append(item)
            cleaned[key] = items
        else:
            raise ValidationError("answers values must be strings or arrays of strings")
    return cleaned


def _parse_chat_input(
    payload: Dict[str, Any],
    *,
    require_non_empty: bool = True,
) -> Optional[Tuple[str, Optional[List[str]]]]:
    text = _opt_str(payload, "text", default="")
    assert text is not None
    attachment_ids = validate_attachment_ids(payload.get("attachment_ids"))
    if not text.strip() and not attachment_ids:
        if require_non_empty:
            raise ValidationError("text or attachment_ids is required")
        return None
    return text, (attachment_ids or None)


class OrcaHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], app: OrcaApp) -> None:
        self.app = app
        super().__init__(server_address, OrcaRequestHandler)
        bound_host, bound_port = self.server_address[:2]
        app.set_server_url(bound_host, bound_port)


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
            except CookieError:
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

    def _has_unread_request_body(self) -> bool:
        if self.headers.get("Transfer-Encoding"):
            return True
        if getattr(self, "_request_body_consumed", False):
            return False
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return False
        try:
            return int(raw_len) > 0
        except ValueError:
            return True

    def _send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send_bytes(
            body,
            "application/json; charset=utf-8",
            "no-store",
            extra_headers,
            status=status,
        )

    def _read_json_body(self, max_bytes: int = _MAX_JSON_BODY_BYTES) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._request_body_consumed = True
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("Invalid Content-Length header") from exc
        if length < 0 or length > max_bytes:
            raise ValidationError("Request body size out of bounds")
        if length == 0:
            self._request_body_consumed = True
            return {}
        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValidationError("Content-Type must be application/json", status_code=415)
        raw = self.rfile.read(length)
        self._request_body_consumed = True
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValidationError("Invalid JSON body") from exc
        if not isinstance(parsed, dict):
            raise ValidationError("JSON body must be an object")
        return parsed

    def _send_bytes(
        self,
        content: bytes,
        content_type: str,
        cache_control: str = "no-cache",
        extra_headers: Optional[List[Tuple[str, str]]] = None,
        status: int = HTTPStatus.OK,
    ) -> None:
        if self._has_unread_request_body():
            self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", cache_control)
        if self.close_connection:
            self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers:
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(content)

    def _send_not_modified(self, etag: str, cache_control: str) -> None:
        if self._has_unread_request_body():
            self.close_connection = True
        self.send_response(HTTPStatus.NOT_MODIFIED)
        self.send_header("ETag", etag)
        self.send_header("Cache-Control", cache_control)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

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
        if segments == ["index.html"]:
            content = content.replace(b"__ORCA_VERSION__", __version__.encode("utf-8"))
        etag = f'"{hashlib.sha256(content).hexdigest()[:32]}"'
        cache_control = "public, max-age=604800" if (segments and segments[0] == "vendor") else "no-cache"
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self._send_not_modified(etag, cache_control)
            return
        mime = _MIME_OVERRIDES.get(candidate.suffix.lower())
        if mime is None:
            guessed, _ = mimetypes.guess_type(str(candidate))
            mime = guessed or "application/octet-stream"
        self._send_bytes(content, mime, cache_control, extra_headers=[("ETag", etag)])

    def _upgrade_ws(self) -> Optional[WebSocketConnection]:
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
            return None
        self.close_connection = True
        return ws

    def _handle_ws_session(self, session_id: str) -> None:
        app = self._app()
        live = app.pty_manager.get(session_id)
        rec = app.store.get_session(session_id) if live is None else None
        if live is None and (rec is None or rec.aside_anchor_session_id):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Session not found: {session_id}"})
            return
        if live is None and rec is not None:
            live = app.pty_manager.reattach_session(rec)
        ws = self._upgrade_ws()
        if ws is None:
            return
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

    def _handle_ws_chat(self, session_id: str) -> None:
        app = self._app()
        try:
            chat_session = app.chat_manager.get_or_load(session_id)
        except OrcaError as exc:
            self._send_json(exc.status_code, {"error": str(exc)})
            return
        ws = self._upgrade_ws()
        if ws is None:
            return
        chat_session.subscribe(ws)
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
                try:
                    if msg_type == "send":
                        parsed_in = _parse_chat_input(msg, require_non_empty=False)
                        if parsed_in is None:
                            continue
                        text, attachment_ids = parsed_in
                        raw_perm = msg.get("permission_mode")
                        perm = normalize_permission_mode(raw_perm) if raw_perm is not None else None
                        raw_model = msg.get("model")
                        model = validate_model(raw_model) if raw_model is not None else None
                        app.chat_manager.send_message(
                            session_id,
                            text,
                            permission_mode=perm,
                            model=model,
                            attachment_ids=attachment_ids,
                        )
                    elif msg_type == "steer":
                        parsed_in = _parse_chat_input(msg, require_non_empty=False)
                        if parsed_in is None:
                            continue
                        text, attachment_ids = parsed_in
                        app.chat_manager.steer_message(session_id, text, attachment_ids=attachment_ids)
                    elif msg_type == "rewind":
                        message_id = msg.get("message_id")
                        if not isinstance(message_id, str) or not message_id.strip():
                            continue
                        app.chat_manager.rewind_session(session_id, message_id.strip())
                    elif msg_type == "interrupt":
                        app.chat_manager.interrupt(session_id)
                    elif msg_type == "approval":
                        req_id = msg.get("request_id")
                        decision = msg.get("decision")
                        note = msg.get("message")
                        raw_answers = _validate_approval_answers(msg.get("answers"))
                        if isinstance(req_id, str) and isinstance(decision, str):
                            app.chat_manager.resolve_approval(
                                session_id,
                                req_id,
                                decision,
                                message=note if isinstance(note, str) else "",
                                answers=raw_answers,
                            )
                except OrcaError as exc:
                    ws.send_json({"type": "error", "error": str(exc)})
        finally:
            chat_session.unsubscribe(ws)
            ws.close(1000)

    def _handle_ws_events(self) -> None:
        app = self._app()
        ws = self._upgrade_ws()
        if ws is None:
            return
        app.event_hub.subscribe(ws)
        try:
            while ws.recv_message() is not None:
                pass
        finally:
            app.event_hub.unsubscribe(ws)
            ws.close(1000)

    def _handle_auth_api(self, method: str, raw_path: str, query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if raw_path == "/api/auth/status" and method == "GET":
            self._send_json(
                HTTPStatus.OK,
                {
                    "auth_required": app.auth_required,
                    "authenticated": self._is_authenticated(allow_query=False, query=query),
                },
            )
            return True
        if raw_path == "/api/auth/login" and method == "POST":
            body = self._read_json_body()
            token = body.get("token")
            if app.auth_required:
                if not isinstance(token, str) or not app.verify_token(token):
                    self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Invalid token"})
                    return True
                cookie_val = f"orca_session={app.auth_token}; HttpOnly; SameSite=Strict; Path=/"
                self._send_json(HTTPStatus.OK, {"ok": True}, [("Set-Cookie", cookie_val)])
                return True
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True
        return False

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        raw_path = parsed.path
        query = parse_qs(parsed.query)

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
            if len(parts) == 3 and parts[0] == "ws" and parts[1] == "chat":
                self._handle_ws_chat(unquote(parts[2]))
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

        if self._handle_auth_api(method, raw_path, query):
            return

        if not self._is_authenticated(allow_query=False, query=query):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
            return

        parts = [unquote(p) for p in raw_path.split("/") if p]
        self._dispatch_api(method, parts, query)

    def _handle_repos_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if parts == ["api", "repos"] and method == "GET":
            include_git_status = parse_bool(query.get("include_git_status", [None])[0], default=True)
            self._send_json(HTTPStatus.OK, {"repos": app.list_repos(include_git_status=include_git_status)})
            return True

        if parts == ["api", "repos"] and method == "POST":
            body = self._read_json_body()
            path = _req_str(body, "path", error="Repository path is required")
            init_flag = _opt_bool(body, "init", default=False)
            default_branch = _opt_no_null_str(body, "default_branch", default="main", strip=True) or "main"
            repo = app.add_repo(path, init=init_flag, default_branch=default_branch)
            self._send_json(HTTPStatus.CREATED, {"repo": repo})
            return True

        if len(parts) == 3 and parts[:2] == ["api", "repos"] and method == "DELETE":
            app.delete_repo(parts[2])
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 4 and parts[:2] == ["api", "repos"] and parts[3] == "worktrees" and method == "POST":
            repo = app.require_repo(parts[2])
            body = self._read_json_body()
            branch = _req_str(body, "branch", error="Branch is required")
            base_ref = body.get("base_ref") if isinstance(body.get("base_ref"), str) else "HEAD"
            name = body.get("name") if isinstance(body.get("name"), str) else None
            wt_dict = app.create_worktree(repo, branch, base_ref=base_ref, name=name)
            self._send_json(HTTPStatus.CREATED, {"worktree": wt_dict})
            return True
        return False

    def _handle_files_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "files" and method == "GET":
            wt = app.require_worktree(parts[2])
            rel_dir = query.get("dir", [""])[0]
            search_q = query.get("q", [""])[0]
            raw_limit = query.get("limit", [None])[0]
            limit = 60
            if raw_limit is not None:
                try:
                    limit = int(raw_limit)
                except ValueError as exc:
                    raise ValidationError("limit must be an integer") from exc
            if search_q.strip():
                result = file_service.search_files(wt.path, query=search_q, limit=limit)
            else:
                result = file_service.list_directory(wt.path, rel_dir=rel_dir)
            self._send_json(HTTPStatus.OK, result)
            return True

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "file":
            wt = app.require_worktree(parts[2])
            if method == "GET":
                allow_dir = parse_bool(query.get("allow_dir", [None])[0], default=False)
                rel_path = query.get("path", ["" if allow_dir else None])[0]
                if not isinstance(rel_path, str) or (not allow_dir and not rel_path.strip()):
                    raise ValidationError("path query parameter is required")
                self._send_json(HTTPStatus.OK, file_service.read_file(wt.path, rel_path, allow_dir=allow_dir))
                return True
            if method == "PUT":
                body = self._read_json_body()
                rel_path = _req_str(body, "path")
                content = body.get("content")
                if not isinstance(content, str):
                    raise ValidationError("content must be a string")
                self._send_json(HTTPStatus.OK, file_service.write_file(wt.path, rel_path, content))
                return True

        if (
            len(parts) == 5
            and parts[:2] == ["api", "worktrees"]
            and parts[3] == "file"
            and parts[4] == "raw"
            and method == "GET"
        ):
            wt = app.require_worktree(parts[2])
            rel_path = query.get("path", [None])[0]
            if not isinstance(rel_path, str) or not rel_path.strip():
                raise ValidationError("path query parameter is required")
            mime, data = file_service.read_worktree_image(wt.path, rel_path)
            self._send_bytes(data, mime, "no-store", _RAW_IMAGE_HEADERS)
            return True

        if parts == ["api", "fs", "view"] and method == "GET":
            raw_path = query.get("path", [None])[0]
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValidationError("path query parameter is required")
            self._send_json(HTTPStatus.OK, file_service.view_external_path(raw_path))
            return True

        if parts == ["api", "fs", "raw"] and method == "GET":
            raw_path = query.get("path", [None])[0]
            if not isinstance(raw_path, str) or not raw_path.strip():
                raise ValidationError("path query parameter is required")
            mime, data = file_service.read_external_image(raw_path)
            self._send_bytes(data, mime, "no-store", _RAW_IMAGE_HEADERS)
            return True
        return False

    def _handle_git_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        if not (len(parts) == 5 and parts[:2] == ["api", "worktrees"] and parts[3] == "git"):
            return False
        wt = self._app().require_worktree(parts[2])
        action = parts[4]
        if action == "status" and method == "GET":
            self._send_json(HTTPStatus.OK, git_service.get_status(wt.path))
            return True
        if action == "diff" and method == "GET":
            path_param = query.get("path", [None])[0]
            staged = parse_bool(query.get("staged", [None])[0], default=False)
            self._send_json(HTTPStatus.OK, git_service.get_diff(wt.path, path=path_param, staged=staged))
            return True
        if action == "stage" and method == "POST":
            body = self._read_json_body()
            if body.get("all"):
                git_service.stage_all(wt.path)
            else:
                path_val = _req_str(body, "path", error="path is required unless all is true")
                git_service.stage_file(wt.path, path_val)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True
        if action == "unstage" and method == "POST":
            body = self._read_json_body()
            path_val = _req_str(body, "path")
            git_service.unstage_file(wt.path, path_val)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True
        if action == "commit" and method == "POST":
            body = self._read_json_body()
            message = _req_str(body, "message", error="Commit message is required")
            commit_hash = git_service.commit(wt.path, message)
            self._send_json(HTTPStatus.OK, {"ok": True, "commit_hash": commit_hash})
            return True
        return False

    def _handle_worktrees_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if len(parts) == 3 and parts[:2] == ["api", "worktrees"] and method == "DELETE":
            force = parse_bool(query.get("force", [None])[0], default=False)
            app.delete_worktree(parts[2], force=force)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 4 and parts[:2] == ["api", "worktrees"] and parts[3] == "native-sessions" and method == "GET":
            wt = app.require_worktree(parts[2])
            self._send_json(HTTPStatus.OK, {"sessions": discover_native_sessions(wt.path)})
            return True

        if (
            len(parts) == 5
            and parts[:2] == ["api", "worktrees"]
            and parts[3] == "native-sessions"
            and parts[4] == "import"
            and method == "POST"
        ):
            wt = app.require_worktree(parts[2])
            body = self._read_json_body()
            agent_type = _req_str(body, "agent_type", strip=True)
            provider_sid = validate_provider_session_id(_req_str(body, "provider_session_id", strip=True))
            title = _opt_str(body, "title")
            summary = app.import_native_session(
                wt,
                agent_type=agent_type,
                provider_session_id=provider_sid,
                title=title,
            )
            self._send_json(HTTPStatus.CREATED, {"session": summary})
            return True
        return False

    def _handle_create_session(self) -> None:
        app = self._app()
        body = self._read_json_body()
        wt_id = _req_str(body, "worktree_id")
        agent_type = _opt_str(body, "agent_type", default="shell", error="Invalid agent_type")
        assert agent_type is not None
        command = _opt_str(body, "command")
        title = _opt_no_null_str(body, "title")
        env_overrides = body.get("env")
        if env_overrides is not None and not isinstance(env_overrides, dict):
            raise ValidationError("env must be an object")
        permission_mode = normalize_permission_mode(body.get("permission_mode"))
        raw_model = _opt_no_null_str(body, "model", default="")
        raw_effort = _opt_no_null_str(body, "reasoning_effort", default="")
        raw_provider_sid = _opt_no_null_str(body, "provider_session_id", default="")
        assert raw_model is not None and raw_effort is not None and raw_provider_sid is not None
        model = validate_model(raw_model)
        reasoning_effort = validate_reasoning_effort(raw_effort)
        provider_sid = validate_provider_session_id(raw_provider_sid)

        summary = app.create_session(
            worktree_id=wt_id,
            agent_type=agent_type,
            command=command,
            title=title,
            env_overrides=env_overrides,
            raw_mode=body.get("mode"),
            permission_mode=permission_mode,
            model=model,
            reasoning_effort=reasoning_effort,
            provider_session_id=provider_sid,
            raw_cols=body.get("cols"),
            raw_rows=body.get("rows"),
        )
        self._send_json(HTTPStatus.CREATED, {"session": summary})

    def _handle_patch_session(self, sid: str) -> None:
        app = self._app()
        existing = app.require_session(sid)
        body = self._read_json_body()
        fields: Dict[str, Any] = {}
        new_title = _opt_no_null_str(body, "title", strip=True, non_empty=True)
        if new_title is not None:
            fields["title"] = new_title
            fields["title_source"] = "user"
        if body.get("permission_mode") is not None:
            fields["permission_mode"] = normalize_permission_mode(body["permission_mode"])
        model_val = _opt_no_null_str(body, "model", strip=True)
        if model_val is not None:
            fields["model"] = validate_model(model_val)
        effort_val = _opt_str(body, "reasoning_effort")
        if effort_val is not None:
            fields["reasoning_effort"] = validate_reasoning_effort(effort_val)
        if body.get("archived") is not None:
            archived_val = body["archived"]
            if not isinstance(archived_val, bool):
                raise ValidationError("archived must be a boolean")
            fields["archived"] = archived_val

        summary = app.update_session(existing, fields)
        self._send_json(HTTPStatus.OK, {"session": summary})

    def _handle_sessions_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> bool:
        app = self._app()
        if parts == ["api", "sessions"] and method == "GET":
            self._send_json(HTTPStatus.OK, {"sessions": app.list_sessions()})
            return True

        if parts == ["api", "sessions"] and method == "POST":
            self._handle_create_session()
            return True

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "PATCH":
            self._handle_patch_session(parts[2])
            return True

        if len(parts) == 3 and parts[:2] == ["api", "sessions"] and method == "DELETE":
            kill_tmux = parse_bool(query.get("kill_tmux", [None])[0], default=True)
            app.delete_session(parts[2], kill_tmux=kill_tmux)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 3 and parts[:2] == ["api", "attachments"]:
            att_id = parts[2]
            if method == "GET":
                att, data = app.attachments.read_attachment_bytes(att_id)
                self._send_bytes(
                    data,
                    att.media_type,
                    "private, max-age=3600",
                    [("X-Content-Type-Options", "nosniff")],
                )
                return True
            if method == "DELETE":
                app.attachments.delete_attachment(att_id)
                self._send_json(HTTPStatus.OK, {"ok": True})
                return True
            return False

        if not (len(parts) >= 4 and parts[:2] == ["api", "sessions"]):
            return False

        sid = parts[2]
        action = parts[3]

        if len(parts) == 4 and action == "attachments" and method == "POST":
            app.require_session(sid)
            body = self._read_json_body(max_bytes=MAX_ATTACHMENT_BODY_BYTES)
            media_type = _req_str(body, "media_type")
            data_base64 = _req_str(body, "data_base64")
            filename = _opt_str(body, "filename")
            att = app.create_attachment(
                session_id=sid,
                media_type=media_type,
                data_base64=data_base64,
                filename=filename,
            )
            self._send_json(HTTPStatus.CREATED, {"attachment": att.to_public_dict()})
            return True

        if len(parts) == 4 and action == "commands" and method == "GET":
            rec = app.require_session(sid)
            refresh = parse_bool(query.get("refresh", [None])[0], default=False)
            commands = discover_slash_commands(rec.agent_type, cwd=rec.cwd, force_refresh=refresh)
            self._send_json(HTTPStatus.OK, {"agent_type": rec.agent_type, "commands": commands})
            return True

        if len(parts) == 4 and action == "messages":
            if method == "GET":
                self._send_json(HTTPStatus.OK, app.get_session_messages_snapshot(sid))
                return True
            if method == "POST":
                body = self._read_json_body()
                parsed_in = _parse_chat_input(body, require_non_empty=True)
                assert parsed_in is not None
                text, attachment_ids = parsed_in
                raw_perm = body.get("permission_mode")
                perm = normalize_permission_mode(raw_perm) if raw_perm is not None else None
                raw_model = _opt_str(body, "model")
                model_val = validate_model(raw_model) if raw_model is not None else None
                from_sid = _opt_str(body, "from_session_id")
                sender_meta = app.build_sender_metadata(from_sid)
                if _opt_bool(body, "queue_if_busy", default=False):
                    updates: Dict[str, Any] = {}
                    if perm is not None:
                        updates["permission_mode"] = perm
                    if model_val is not None:
                        updates["model"] = model_val
                    res = app.chat_manager.get_or_load(sid).enqueue_message(
                        text,
                        attachment_ids=attachment_ids,
                        setting_updates=updates or None,
                        extra_metadata=sender_meta,
                        immediate_if_idle=True,
                    )
                    app.record_cross_session_link(
                        from_sid,
                        sid,
                        action="queued" if res.get("queued") else "sent",
                        target_summary=res.get("session"),
                    )
                    self._send_json(HTTPStatus.ACCEPTED, res)
                    return True
                user_msg, summary = app.chat_manager.send_message(
                    sid,
                    text,
                    permission_mode=perm,
                    model=model_val,
                    attachment_ids=attachment_ids,
                    extra_metadata=sender_meta,
                )
                app.record_cross_session_link(from_sid, sid, action="sent", target_summary=summary)
                self._send_json(HTTPStatus.ACCEPTED, {"message": user_msg.to_dict(), "session": summary})
                return True
            return False

        if action == "queue":
            sess = app.chat_manager.get_or_load(sid)
            if len(parts) == 4 and method == "POST":
                body = self._read_json_body()
                parsed_in = _parse_chat_input(body, require_non_empty=True)
                assert parsed_in is not None
                text, attachment_ids = parsed_in
                from_sid = _opt_str(body, "from_session_id")
                sender_meta = app.build_sender_metadata(from_sid)
                res = sess.enqueue_message(
                    text,
                    attachment_ids=attachment_ids,
                    extra_metadata=sender_meta,
                    immediate_if_idle=_opt_bool(body, "immediate_if_idle", default=True),
                )
                app.record_cross_session_link(
                    from_sid,
                    sid,
                    action="queued" if res.get("queued") else "sent",
                    target_summary=res.get("session"),
                )
                self._send_json(HTTPStatus.ACCEPTED, res)
                return True
            if len(parts) == 5 and parts[4] == "resume" and method == "POST":
                self._read_json_body()
                self._send_json(HTTPStatus.OK, sess.resume_queue())
                return True
            if len(parts) == 5 and method == "DELETE":
                self._send_json(HTTPStatus.OK, sess.remove_queued_message(parts[4]))
                return True
            if len(parts) == 6 and parts[5] == "steer" and method == "POST":
                self._read_json_body()
                self._send_json(HTTPStatus.ACCEPTED, sess.steer_queued_message(parts[4]))
                return True
            return False

        if len(parts) == 4 and action == "steer" and method == "POST":
            body = self._read_json_body()
            parsed_in = _parse_chat_input(body, require_non_empty=True)
            assert parsed_in is not None
            text, attachment_ids = parsed_in
            from_sid = _opt_str(body, "from_session_id")
            sender_meta = app.build_sender_metadata(from_sid)
            user_msg, summary = app.chat_manager.steer_message(
                sid,
                text,
                attachment_ids=attachment_ids,
                extra_metadata=sender_meta,
            )
            app.record_cross_session_link(from_sid, sid, action="steered", target_summary=summary)
            self._send_json(HTTPStatus.ACCEPTED, {"message": user_msg.to_dict(), "session": summary})
            return True

        if len(parts) == 4 and action == "rewind" and method == "POST":
            body = self._read_json_body()
            message_id = _req_str(body, "message_id", strip=True)
            self._send_json(HTTPStatus.OK, app.chat_manager.rewind_session(sid, message_id))
            return True

        if len(parts) == 4 and action == "fork" and method == "POST":
            body = self._read_json_body()
            turn_message_id = _opt_str(body, "turn_message_id")
            title = _opt_str(body, "title")
            result = app.fork_session(sid, turn_message_id=turn_message_id, title=title)
            self._send_json(HTTPStatus.CREATED, result)
            return True

        if len(parts) == 4 and action == "interrupt" and method == "POST":
            self._read_json_body()
            app.chat_manager.interrupt(sid)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if len(parts) == 5 and action == "approvals" and method == "POST":
            req_id = parts[4]
            body = self._read_json_body()
            decision = _req_str(body, "decision", strip=True)
            message = _opt_str(body, "message", default="") or ""
            answers = _validate_approval_answers(body.get("answers"))
            app.chat_manager.resolve_approval(
                sid,
                req_id,
                decision,
                message=message,
                answers=answers,
            )
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        if action == "asides":
            if len(parts) == 4 and method == "POST":
                body = self._read_json_body()
                aside = app.chat_manager.asides.create_aside(
                    sid, body.get("message_id"), body.get("quote"), body.get("prompt")
                )
                self._send_json(HTTPStatus.CREATED, {"aside": aside})
                return True
            if len(parts) == 6 and parts[5] == "messages" and method == "POST":
                body = self._read_json_body()
                result = app.chat_manager.asides.send_aside_message(sid, parts[4], body.get("text"))
                self._send_json(HTTPStatus.OK, result)
                return True
            if len(parts) == 5 and method == "DELETE":
                app.chat_manager.asides.delete_aside(sid, parts[4])
                self._send_json(HTTPStatus.OK, {"ok": True})
                return True
            return False

        if len(parts) == 4 and action == "input" and method == "POST":
            body = self._read_json_body()
            text = body.get("text")
            if not isinstance(text, str):
                raise ValidationError("text must be a string")
            submit = bool(body.get("submit", False))
            app.send_pty_input(sid, text, submit=submit)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return True

        return False

    def _handle_dispatch_api(self, method: str, parts: List[str]) -> bool:
        if parts != ["api", "dispatch"] or method != "POST":
            return False
        app = self._app()
        body = self._read_json_body()
        parent_sid = _opt_str(body, "parent_session_id", default="", strip=True)
        source_wt_id = _opt_str(body, "source_worktree_id", default="", strip=True)
        repo_ref = _opt_str(body, "repo", default="", strip=True)
        prompt = _req_str(body, "prompt", error="prompt is required and must be a non-empty string")
        wt_ref = _opt_str(body, "worktree", default="", strip=True)
        new_wt_ref = _opt_str(body, "new_worktree", default="", strip=True)
        raw_branch = _opt_str(body, "branch")
        raw_base = _opt_str(body, "base_branch")
        if raw_base is None:
            raw_base = _opt_str(body, "base_ref", error="base_branch must be a string")
        raw_model = _opt_no_null_str(body, "model")
        if raw_model is not None:
            raw_model = validate_model(raw_model)
        raw_effort = _opt_no_null_str(body, "reasoning_effort")
        if raw_effort is not None:
            raw_effort = validate_reasoning_effort(raw_effort)
        title = _opt_no_null_str(body, "title")
        assert (
            parent_sid is not None
            and source_wt_id is not None
            and repo_ref is not None
            and wt_ref is not None
            and new_wt_ref is not None
        )
        result = app.dispatch_session(
            parent_session_id=parent_sid,
            source_worktree_id=source_wt_id,
            repo_ref=repo_ref,
            prompt=prompt,
            wt_ref=wt_ref,
            new_wt_ref=new_wt_ref,
            raw_branch=raw_branch,
            raw_base=raw_base,
            raw_permission_mode=body.get("permission_mode"),
            raw_agent=body.get("agent_type"),
            raw_model=raw_model,
            raw_effort=raw_effort,
            title=title,
        )
        self._send_json(HTTPStatus.CREATED, result)
        return True

    def _dispatch_api(self, method: str, parts: List[str], query: Dict[str, List[str]]) -> None:
        app = self._app()
        if parts == ["api", "health"] and method == "GET":
            refresh = parse_bool(query.get("refresh", [None])[0], default=False)
            self._send_json(HTTPStatus.OK, app.health_status(refresh=refresh))
            return

        if self._handle_dispatch_api(method, parts):
            return
        if self._handle_repos_api(method, parts, query):
            return
        if self._handle_worktrees_api(method, parts, query):
            return
        if self._handle_files_api(method, parts, query):
            return
        if self._handle_git_api(method, parts, query):
            return
        if self._handle_sessions_api(method, parts, query):
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def _safe_handle(self, method: str) -> None:
        self._request_body_consumed = False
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
